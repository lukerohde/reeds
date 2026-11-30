#!/usr/bin/env python3
"""YouTube transcript service — runs on the Pi, published through Tailscale Funnel.

Why this exists: YouTube blocks transcript requests from cloud IP ranges, so the
reeds Lambda can never fetch captions even though the video is public. The Pi sits
on a residential IP, so it can — but only politely. A burst of requests trips an
IP-wide `IpBlocked` for minutes (measured: 14 rapid fetches from the same home IP
blocked the Pi *and* every other machine on that connection), so this service is
the single paced client: one upstream call at a time, a minimum interval between
them, a disk cache, and a global cool-off once YouTube says no.

    GET /health                      -> {"ok": true, "cached": N, "blocked_for": s}
    GET /transcript/<video_id>       -> {"video_id","lang","chars","text"}
                                        404 no captions · 503 rate-blocked (retry)

Auth: Authorization: Bearer <token> (or X-Api-Key). /health is unauthenticated.
Only YouTube video IDs are accepted — this is not an open proxy.
"""
import hmac
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE  = Path(__file__).resolve().parent
TOKEN = (BASE / 'token').read_text().strip()
CACHE = BASE / 'cache'
CACHE.mkdir(exist_ok=True)
STATE = BASE / 'blocked_until'

PORT              = int(os.environ.get('PORT', '8787'))
HIT_TTL_DAYS      = 30      # a fetched transcript never changes
MISS_TTL_SECONDS  = 6 * 3600   # really no captions (disabled / none published)
BLOCK_COOLOFF     = int(os.environ.get('BLOCK_COOLOFF', str(30 * 60)))
MIN_INTERVAL      = float(os.environ.get('MIN_INTERVAL', '20'))  # seconds between upstream calls
VIDEO_ID_RE       = re.compile(r'^[A-Za-z0-9_-]{11}$')

try:
    from youtube_transcript_api._errors import IpBlocked as _UpstreamIpBlocked
except Exception:                                    # library layout changed
    class _UpstreamIpBlocked(Exception):
        pass

from youtube_transcript_api import YouTubeTranscriptApi  # noqa: E402


class NoTranscript(Exception):
    """The video genuinely has no captions we can use."""


class UpstreamBlocked(Exception):
    """YouTube is rate-limiting this IP; back off and try again later."""


# ── upstream pacing ───────────────────────────────────────────────────────────

_pace_lock = threading.Lock()
_last_call = [0.0]


def _pace():
    """Serialise upstream calls and keep at least MIN_INTERVAL between them."""
    with _pace_lock:
        wait = _last_call[0] + MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _blocked_until():
    try:
        return float(STATE.read_text().strip())
    except Exception:
        return 0.0


def _set_blocked(seconds=BLOCK_COOLOFF):
    STATE.write_text(str(time.time() + seconds))


# ── cache ─────────────────────────────────────────────────────────────────────

def _cache_path(video_id):
    return CACHE / f'{video_id}.json'


def _read_cache(video_id):
    p = _cache_path(video_id)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text())
    except Exception:
        return None
    age = time.time() - d.get('fetched_at', 0)
    ttl = HIT_TTL_DAYS * 86400 if d.get('text') else d.get('miss_ttl', MISS_TTL_SECONDS)
    return d if age < ttl else None


def _write_cache(video_id, payload, miss_ttl=MISS_TTL_SECONDS):
    payload['fetched_at'] = time.time()
    payload['miss_ttl'] = miss_ttl
    tmp = _cache_path(video_id).with_suffix('.tmp')
    tmp.write_text(json.dumps(payload))
    tmp.replace(_cache_path(video_id))


# ── fetch ─────────────────────────────────────────────────────────────────────

def _fetch(video_id):
    """Return (text, lang). Raises NoTranscript or UpstreamBlocked."""
    api = YouTubeTranscriptApi()
    snippets = None
    lang = 'en'

    try:
        snippets = api.fetch(video_id)          # 1.x: best match
        lang = getattr(snippets, 'language_code', None) or 'en'
    except _UpstreamIpBlocked as e:
        raise UpstreamBlocked(str(e)[:200])
    except Exception:
        snippets = None                          # fall through to explicit listing

    if snippets is None:
        try:
            listing = list(api.list(video_id))
        except _UpstreamIpBlocked as e:
            raise UpstreamBlocked(str(e)[:200])
        except Exception as e:
            raise NoTranscript(f'{type(e).__name__}: {str(e)[:150]}')
        if not listing:
            raise NoTranscript('no transcripts listed')
        chosen = next((t for t in listing if (t.language_code or '').startswith('en')), listing[0])
        try:
            snippets = chosen.fetch()
        except _UpstreamIpBlocked as e:
            raise UpstreamBlocked(str(e)[:200])
        except Exception as e:
            raise NoTranscript(f'{type(e).__name__}: {str(e)[:150]}')
        lang = chosen.language_code

    text = ' '.join(s.text for s in snippets).replace('\n', ' ').strip()
    if not text:
        raise NoTranscript('empty transcript')
    return text, lang


# ── http ──────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = 'reeds-transcripts/1.1'

    def log_message(self, format, *args):
        sys.stderr.write('%s %s\n' % (self.address_string(), format % args))

    def _send(self, code, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self):
        auth = self.headers.get('Authorization', '')
        supplied = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
        if not supplied:
            supplied = (self.headers.get('X-Api-Key') or '').strip()
        return bool(supplied) and hmac.compare_digest(supplied, TOKEN)

    def do_GET(self):
        path = self.path.split('?')[0]

        if path == '/health':
            return self._send(200, {'ok': True,
                                    'cached': len(list(CACHE.glob('*.json'))),
                                    'blocked_for': max(0, int(_blocked_until() - time.time()))})

        if not self._authorised():
            return self._send(401, {'error': 'unauthorised'})

        m = re.match(r'^/transcript/([A-Za-z0-9_-]+)$', path)
        if not m:
            return self._send(404, {'error': 'not found'})
        video_id = m.group(1)
        if not VIDEO_ID_RE.match(video_id):
            return self._send(400, {'error': 'not a YouTube video id'})

        cached = _read_cache(video_id)
        if cached:
            if cached.get('text'):
                return self._send(200, {'video_id': video_id, 'lang': cached.get('lang'),
                                        'chars': cached.get('chars'), 'text': cached['text']})
            return self._send(404, {'error': cached.get('error', 'no transcript')})

        remaining = int(_blocked_until() - time.time())
        if remaining > 0:
            return self._send(503, {'error': 'rate limited by YouTube', 'retry_after': remaining},
                              {'Retry-After': str(remaining)})

        t0 = time.time()
        try:
            _pace()
            text, lang = _fetch(video_id)
        except UpstreamBlocked as e:
            _set_blocked()
            return self._send(503, {'error': 'rate limited by YouTube',
                                    'detail': str(e), 'retry_after': BLOCK_COOLOFF},
                              {'Retry-After': str(BLOCK_COOLOFF)})
        except NoTranscript as e:
            _write_cache(video_id, {'video_id': video_id, 'text': '', 'error': str(e)[:200]})
            return self._send(404, {'error': 'no transcript', 'detail': str(e)[:200]})

        payload = {'video_id': video_id, 'lang': lang, 'chars': len(text), 'text': text}
        _write_cache(video_id, payload)
        self.log_message('fetched %s %d chars in %.1fs', video_id, len(text), time.time() - t0)
        return self._send(200, payload)


if __name__ == '__main__':
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    print(f'transcript-api listening on 127.0.0.1:{PORT}', flush=True)
    srv.serve_forever()
