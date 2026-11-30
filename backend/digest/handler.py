import os
import re
import json
import time
import hashlib
from html import escape as html_escape
import yaml
import boto3
import requests
import anthropic
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from boto3.dynamodb.conditions import Attr

_cfg = yaml.safe_load((Path(__file__).parent / 'config.yaml').read_text())

DISCOVERY_POOL           = _cfg['settings'].get('discovery_pool', _cfg['settings'].get('candidates_pool', 30))
CURATION_POOL            = _cfg['settings'].get('curation_pool', 30)
MAX_PER_AUTHOR           = _cfg['settings'].get('max_per_author', 0)
DIGEST_SIZE              = _cfg['settings']['digest_size']
WORDS_PER_MINUTE         = _cfg['settings']['words_per_minute']
SUMMARISE_LONG_THRESHOLD = _cfg['settings'].get('summarise_long_threshold', 500)

# Summary integrity: an item is never served without a summary. Items that fail
# to summarise stay unserved and are retried on later runs, up to a limit.
SUMMARY_MAX_ATTEMPTS     = _cfg['settings'].get('summary_max_attempts', 5)
SUMMARY_RETRY_POOL       = _cfg['settings'].get('summary_retry_pool', 6)
SUMMARY_RETRY_DAYS       = _cfg['settings'].get('summary_retry_days', [1, 3, 7, 14])
GEMINI_ATTEMPTS          = _cfg['settings'].get('gemini_attempts', 3)
GEMINI_BACKOFF_SECONDS   = _cfg['settings'].get('gemini_backoff_seconds', 20)
# Gemini reports how many tokens of the video it actually ingested. A reply that
# never looked at the video (only the prompt text) cannot be trusted as a summary.
GEMINI_MIN_VIDEO_TOKENS  = _cfg['settings'].get('gemini_min_video_tokens', 2000)
# Don't start a slow video call we cannot finish inside the Lambda's time budget.
MIN_SECONDS_FOR_GEMINI   = _cfg['settings'].get('min_seconds_for_gemini', 120)

RELEVANCE_CHECK       = _cfg['prompts']['relevance_check']
SUMMARISE_SHORT       = _cfg['prompts'].get('summarise_short', '')
SUMMARISE_LONG        = _cfg['prompts'].get('summarise_long', SUMMARISE_SHORT)
YOUTUBE_SUMMARISE = _cfg['prompts'].get('youtube_summarise', '')
CURATE                = _cfg['prompts']['curate']

TABLE_NAME      = os.environ['DYNAMODB_TABLE']
BUCKET_NAME     = os.environ['BUCKET_NAME']
CF_DIST_ID      = os.environ.get('CF_DISTRIBUTION_ID', '')
DRY_RUN         = os.environ.get('DIGEST_DRY_RUN', '') == '1'

# Gemini summarises YouTube videos directly from their URL when no transcript is
# available (youtube_transcript_api is IP-blocked from cloud hosts like Lambda).
# It's an authenticated Google API call, so it isn't subject to that block.
GEMINI_API_KEY  = os.environ.get('GOOGLE_API_KEY', '')
GEMINI_ENDPOINT = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent'

MELBOURNE = ZoneInfo('Australia/Melbourne')

dynamodb = boto3.resource('dynamodb')
table    = dynamodb.Table(TABLE_NAME)
s3       = boto3.client('s3')
cf       = boto3.client('cloudfront')
ai       = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY', ''))

TEMPLATE = (Path(__file__).parent / 'template.html').read_text()

# Standard "share" glyph (box + arrow out the top) — recognisable without a label.
SHARE_ICON = (
    '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4 12v7a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-7"/>'
    '<polyline points="16 6 12 2 8 6"/><line x1="12" y1="2" x2="12" y2="15"/>'
    '</svg>'
)


# ── Candidate selection ───────────────────────────────────────────────────────

def select_candidates(unserved, pool_size=None, max_per_author=None):
    """Return up to pool_size articles, capped at max_per_author each.

    Used for discovery: picks which unprocessed articles to AI-score this run.
    """
    _pool = DISCOVERY_POOL if pool_size is None else pool_size
    _cap  = MAX_PER_AUTHOR if max_per_author is None else max_per_author
    if not _cap:
        return unserved[:_pool]
    counts = {}
    pool = []
    for item in unserved:  # sorted by published_date desc
        author = item.get('author', '')
        if counts.get(author, 0) < _cap:
            pool.append(item)
            counts[author] = counts.get(author, 0) + 1
        if len(pool) >= _pool:
            break
    return pool


def build_curation_pool(eligible, pool_size=None, max_per_author=None):
    """Build a priority-sorted pool of relevant articles for curation.

    Pulls from ALL relevant unserved articles (not just today's discovery batch),
    sorted by relevance_score DESC then published_date DESC. Applies per-author
    cap and truncates to pool_size.
    """
    _pool = CURATION_POOL  if pool_size is None else pool_size
    _cap  = MAX_PER_AUTHOR if max_per_author is None else max_per_author

    relevant = [i for i in eligible
                if i.get('status') == 'relevant' and not _summary_missing(i)]
    relevant.sort(key=lambda x: (int(x.get('relevance_score', 3)),
                                 x.get('published_date', '')),
                  reverse=True)

    if not _cap:
        return relevant[:_pool]
    counts = {}
    pool = []
    for item in relevant:
        author = item.get('author', '')
        if counts.get(author, 0) < _cap:
            pool.append(item)
            counts[author] = counts.get(author, 0) + 1
        if len(pool) >= _pool:
            break
    return pool


# ── Transform ─────────────────────────────────────────────────────────────────

def score_relevance(title, content):
    """Return a 1-5 relevance score (0 if unparseable)."""
    msg = ai.messages.create(
        model='claude-haiku-4-5',
        max_tokens=5,
        messages=[{'role': 'user', 'content': RELEVANCE_CHECK.format(title=title, preview=content[:500])}],
    )
    text = msg.content[0].text.strip()
    try:
        return max(1, min(5, int(text[0])))
    except (ValueError, IndexError):
        if text.lower().startswith('y'):
            return 3
        return 0


def make_summary(title, author, content, word_count=0):
    """Summarise content via Claude. Short articles get verbatim excerpt; long ones get TLDR."""
    wc     = int(word_count or 0)
    prompt = SUMMARISE_LONG if wc >= SUMMARISE_LONG_THRESHOLD else SUMMARISE_SHORT
    msg    = ai.messages.create(
        model='claude-sonnet-4-6',
        max_tokens=200,
        messages=[{'role': 'user', 'content': prompt.format(title=title, author=author, text=content)}],
    )
    return msg.content[0].text


def make_youtube_summary(title, author, content):
    """Summarise a YouTube transcript via Claude, returning (summary, detail) tuple.

    Uses the shared youtube_summarise prompt — same instructions as Gemini, just
    fed a text transcript instead of a video URL. Falls back to plain summary if
    the prompt is not configured.
    """
    if not YOUTUBE_SUMMARISE:
        return make_summary(title, author, content), ''
    msg = ai.messages.create(
        model='claude-sonnet-4-6',
        max_tokens=2500,
        messages=[{'role': 'user', 'content': YOUTUBE_SUMMARISE.format(
            title=title, author=author, text=content,
        )}],
    )
    summary, detail = parse_summary_payload(msg.content[0].text)
    if not summary:
        print(f"  [claude] unusable summary payload for {title}")
    return summary, detail


# ── Gemini video summarisation ────────────────────────────────────────────────

class RetryableGeminiError(Exception):
    """A Gemini failure worth retrying within the run: rate limit, server error,
    read timeout, or a reply we could not parse at all."""


class PermanentGeminiError(Exception):
    """Gemini will never produce a summary for this item: the video is gone,
    private, age-restricted, or the model answered without ingesting it. One
    attempt, then the item is retired — retrying only burns quota."""


# A 429 means the quota is exhausted for now; every further call this run would
# fail the same way. Set once, then the run stops calling Gemini.
_gemini_blocked = False


def reset_run_state():
    """Clear per-invocation state (Lambda reuses the module between runs)."""
    global _gemini_blocked
    _gemini_blocked = False


def gemini_available():
    return not _gemini_blocked


_FENCE_RE = re.compile(r'^```(?:json)?\s*|\s*```$')


def parse_summary_payload(text):
    """Parse the shared {summary, detail} JSON payload, tolerantly.

    Gemini routinely wraps the JSON in ```json fences, and on dense videos the
    reply can hit the output budget mid-object ("Unterminated string …"). Both
    used to discard an otherwise good summary, so strip fences and then salvage
    the `summary` field (which the prompt asks for first) from truncated JSON.

    Returns (summary, detail); ('', '') when nothing usable is present.
    """
    cleaned = _FENCE_RE.sub('', (text or '').strip())
    try:
        data = json.loads(cleaned)
        detail = data.get('detail') or ''
        if isinstance(detail, str) and detail.strip().lower() in ('null', 'none'):
            detail = ''
        return (data.get('summary') or '').strip(), detail
    except Exception:
        pass

    def field(name):
        m = re.search(rf'"{name}"\s*:\s*"((?:[^"\\]|\\.)*)"', cleaned, re.S)
        if not m:
            return ''
        try:
            return json.loads(f'"{m.group(1)}"')
        except Exception:
            return m.group(1)

    summary = (field('summary') or '').strip()
    detail  = (field('detail') or '').strip()
    if detail.lower() in ('null', 'none'):
        detail = ''
    if summary:
        print('  [summary] recovered summary from incomplete JSON')
    return summary, detail


def _gemini_request(url, title='', author=''):
    """One Gemini call. Raises RetryableGeminiError for transient/parse failures;
    returns ('', '') when Gemini answered without ingesting the video."""
    body = {
        'contents': [{'parts': [
            {'fileData': {'fileUri': url}},
            {'text': YOUTUBE_SUMMARISE.format(title=title, author=author, text='')},
        ]}],
        'generationConfig': {
            'thinkingConfig':    {'thinkingBudget': 0},
            'responseMimeType':  'application/json',
            'maxOutputTokens':   8192,
        },
    }
    try:
        r = requests.post(
            GEMINI_ENDPOINT, json=body,
            headers={'Content-Type': 'application/json', 'x-goog-api-key': GEMINI_API_KEY},
            timeout=120,
        )
    except requests.RequestException as e:
        raise RetryableGeminiError(f'{type(e).__name__}') from e

    if r.status_code == 429:
        global _gemini_blocked
        _gemini_blocked = True
        raise RetryableGeminiError('HTTP 429 (quota exhausted — stopping Gemini for this run)')
    if r.status_code >= 500:
        raise RetryableGeminiError(f'HTTP {r.status_code}')
    if r.status_code >= 400:
        # 400/403/404: video unavailable, private, age-restricted, bad URL, or a
        # video longer than the 1M-token context (observed on 2-3h talks).
        raise PermanentGeminiError(f'HTTP {r.status_code}')

    payload   = r.json()
    candidate = (payload.get('candidates') or [{}])[0]
    text      = ''.join(p.get('text', '') for p in candidate.get('content', {}).get('parts', []))
    ingested  = int((payload.get('usageMetadata') or {}).get('promptTokenCount') or 0)
    if not text.strip():
        raise RetryableGeminiError(f"empty reply (finish={candidate.get('finishReason')})")
    if ingested < GEMINI_MIN_VIDEO_TOKENS:
        # Gemini answered without ingesting the video — that is a guess, not a summary.
        raise PermanentGeminiError(f'ungrounded reply ({ingested} tokens)')

    summary, detail = parse_summary_payload(text)
    if not summary:
        raise RetryableGeminiError(f'unparseable JSON ({len(text)} chars)')
    return summary, detail


def gemini_summarise_video(url, title='', author=''):
    """Summarise a YouTube video directly from its URL via Gemini.

    Returns (summary, detail, permanent). `permanent` is True when Gemini says the
    video is unavailable or answers without watching it — that item is retired
    after one call instead of being retried for days. Any other failure is
    transient: the item is left unserved and rescheduled (see _mark_pending).
    """
    if not GEMINI_API_KEY or not YOUTUBE_SUMMARISE:
        return '', '', False
    if not gemini_available():
        # Quota already exhausted this run — don't make another call.
        return '', '', False

    delay = GEMINI_BACKOFF_SECONDS
    for attempt in range(1, GEMINI_ATTEMPTS + 1):
        try:
            summary, detail = _gemini_request(url, title, author)
        except PermanentGeminiError as e:
            print(f"  [gemini] permanent failure for {url}: {e}")
            return '', '', True
        except RetryableGeminiError as e:
            print(f"  [gemini] attempt {attempt}/{GEMINI_ATTEMPTS} failed for {url}: {e}")
            if not gemini_available():
                break   # quota exhausted — stop calling Gemini for the rest of the run
            if attempt < GEMINI_ATTEMPTS and not _out_of_time():
                time.sleep(delay)
                delay *= 2
            continue
        except Exception as e:  # non-retryable: bad key, unexpected shape
            print(f"  [gemini] failed for {url}: {type(e).__name__}: {e}")
            return '', '', False
        if summary:
            label = ' (+detail)' if detail else ''
            print(f"  [gemini] summarised {url}{label}")
        return summary, detail, False
    return '', '', False


# ── Summary integrity ─────────────────────────────────────────────────────────

_remaining_time_ms = None


def set_time_source(fn):
    """Handler injects Lambda's remaining-time probe. Tests run without one."""
    global _remaining_time_ms
    _remaining_time_ms = fn


def _out_of_time():
    """True when there is not enough Lambda time left to finish a video call."""
    if _remaining_time_ms is None:
        return False
    try:
        return _remaining_time_ms() < MIN_SECONDS_FOR_GEMINI * 1000
    except Exception:
        return False


def _summary_missing(item):
    return not (item.get('summary') or '').strip()


def _needs_summary_work(item):
    """Items this run may (re)summarise: never processed, or processed without a
    summary. Legacy rows marked relevant with a blank summary are included so the
    backlog heals instead of being curated blank."""
    status = item.get('status') or ''
    if status in ('', 'needs_summary'):
        return True
    return status == 'relevant' and _summary_missing(item)


def _mark_pending(item, reason, permanent=False):
    """Record a failed summarisation attempt and leave the item unserved, so it
    is never published blank.

    Retries are spaced out (SUMMARY_RETRY_DAYS) rather than repeated every run, so
    a broken video costs a handful of calls over two weeks, not one a day. A
    permanent failure — or the last allowed attempt — retires the item.
    """
    attempts = int(item.get('summary_attempts') or 0) + 1
    if permanent or attempts >= SUMMARY_MAX_ATTEMPTS:
        status, next_attempt = 'no_summary', ''
    else:
        days = SUMMARY_RETRY_DAYS[min(attempts - 1, len(SUMMARY_RETRY_DAYS) - 1)]
        next_attempt = (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()
        status = 'needs_summary'

    table.update_item(
        Key={'url': item['url']},
        UpdateExpression='SET #s = :s, summary_attempts = :a, next_summary_attempt = :n',
        ExpressionAttributeNames={'#s': 'status'},
        ExpressionAttributeValues={':s': status, ':a': attempts, ':n': next_attempt},
    )
    when = f', next {next_attempt}' if next_attempt else ', retired'
    print(f"  [{status}:{attempts}/{SUMMARY_MAX_ATTEMPTS}] {item.get('author')}: "
          f"{item.get('title')} ({reason}{when})")


def _due(item, today):
    """True when this item's next attempt date has arrived (missing = due)."""
    nxt = (item.get('next_summary_attempt') or '').strip()
    return not nxt or nxt <= today


def select_batch(eligible, pool_size=None, today=None):
    """New items first, then a bounded retry of items whose next attempt is due —
    so a backlog drains without crowding out today's news and without re-calling
    the same broken video every day."""
    _pool  = DISCOVERY_POOL if pool_size is None else pool_size
    _today = today or datetime.now(timezone.utc).date().isoformat()

    work    = [i for i in eligible if _needs_summary_work(i)]
    fresh   = [i for i in work if not i.get('summary_attempts')]
    retries = [i for i in work if i.get('summary_attempts') and _due(i, _today)]
    retries.sort(key=lambda x: x.get('published_date', ''), reverse=True)
    return select_candidates(fresh, pool_size=_pool) + retries[:SUMMARY_RETRY_POOL]


def publishable(articles):
    """Hard publication gate: no summary, no article."""
    return [a for a in articles if not _summary_missing(a)]


def transform(items):
    """Relevance-check and summarise items that still need a summary. Updates DDB in place.

    Blogs and YouTube transcripts share one path: their `content` text drives
    the relevance check and the summary. A YouTube item with no transcript goes
    to Gemini, which watches the video by URL and returns the summary (that
    output doubles as the relevance signal — no second Claude call).

    **Nothing is published without a summary.** An item that cannot be
    summarised is left unserved with status `needs_summary` (retried on later
    runs), and retired as `no_summary` after SUMMARY_MAX_ATTEMPTS.
    """
    for item in items:
        if not _needs_summary_work(item):
            continue
        if _out_of_time():
            print('  [digest] time budget exhausted — deferring remaining items')
            break

        content       = item.get('content', '')
        ready_summary = None  # set when content IS already a summary (Gemini path)
        ready_detail  = None
        permanent     = False

        if item.get('source') == 'youtube' and not content:
            if not gemini_available():
                # Quota is exhausted for this run; don't keep hammering it.
                print('  [gemini] quota exhausted — deferring the rest of this batch')
                break
            ready_summary, ready_detail, permanent = gemini_summarise_video(
                item['url'], item.get('title', ''), item.get('author', ''))
            content = ready_summary or ''

        if not (content or '').strip():
            _mark_pending(item, 'no content to summarise', permanent=permanent)
            continue

        score = score_relevance(item['title'], content)
        if score <= 1:
            item['status'] = 'ignored'
            item['relevance_score'] = score
            table.update_item(
                Key={'url': item['url']},
                UpdateExpression='SET #s = :s, relevance_score = :rs',
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={':s': 'ignored', ':rs': score},
            )
            print(f"  [ignored:{score}]  {item['author']}: {item['title']}")
            continue

        if item.get('source') == 'youtube' and ready_summary is None:
            ready_summary, ready_detail = make_youtube_summary(item['title'], item['author'], content)

        summary = ready_summary if ready_summary is not None else (
            make_summary(item['title'], item['author'], content, word_count=item.get('word_count', 0))
            if content else ''
        )
        detail = ready_detail if ready_detail is not None else ''
        if not (summary or '').strip():
            _mark_pending(item, 'empty summary')
            continue

        item['status']  = 'relevant'
        item['summary'] = summary
        item['detail']  = detail
        item['relevance_score'] = score
        table.update_item(
            Key={'url': item['url']},
            UpdateExpression='SET #s = :s, summary = :m, detail = :d, relevance_score = :rs REMOVE summary_attempts',
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':s': 'relevant', ':m': summary, ':d': detail, ':rs': score},
        )
        print(f"  [relevant:{score}] {item['author']}: {item['title']}")


def curate(candidates):
    """Pick the most fascinating articles using AI."""
    if len(candidates) <= DIGEST_SIZE:
        return candidates

    listing = '\n\n'.join(
        f"URL: {a['url']}\nTitle: {a['title']}\nAuthor: {a['author']}\nSummary: {a.get('summary', '(no summary)')}"
        for a in candidates
    )
    msg = ai.messages.create(
        model='claude-sonnet-4-6',
        max_tokens=500,
        messages=[{'role': 'user', 'content': CURATE.format(n=DIGEST_SIZE, articles=listing)}],
    )
    selected_urls = {
        line.strip()
        for line in msg.content[0].text.strip().splitlines()
        if line.strip().startswith('http')
    }
    selected = [a for a in candidates if a['url'] in selected_urls]
    return selected if len(selected) >= 2 else candidates[:DIGEST_SIZE]


# ── Load ──────────────────────────────────────────────────────────────────────

def read_time_label(word_count):
    if not word_count:
        return ''
    minutes = round(int(word_count) / WORDS_PER_MINUTE)
    return '< 1 min read' if minutes == 0 else f'{minutes} min read'


def prev_digest_date(current_date_str):
    try:
        dates = set()
        scan_kwargs = {
            'FilterExpression': Attr('served_date').ne('') & Attr('served_date').ne(current_date_str),
            'ProjectionExpression': 'served_date',
        }
        while True:
            resp = table.scan(**scan_kwargs)
            dates.update(item['served_date'] for item in resp.get('Items', []))
            if 'LastEvaluatedKey' not in resp:
                break
            scan_kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
        return max(dates) if dates else None
    except Exception:
        return None


def article_anchor_id(url):
    """Turn an article URL into a short, stable, deep-linkable anchor id.

    Slugifies the path so ids stay readable, then appends a short hash of the
    full URL so two articles that slugify to the same text (different query
    strings, a trailing slash) still get distinct anchors.
    """
    path   = re.sub(r'^https?://', '', url)
    slug   = re.sub(r'[^a-z0-9]+', '-', path.lower()).strip('-')[:60].strip('-')
    digest = hashlib.md5(url.encode()).hexdigest()[:8]
    return f'a-{slug}-{digest}' if slug else f'a-{digest}'


def _strip_md_emphasis(text):
    """Strip markdown bold/italic markers for plain-text contexts (share sheets)."""
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'(?<!\*)\*([^*]+?)\*(?!\*)', r'\1', text)
    return text


def _md_to_html(text):
    """Convert bold/italic markdown to HTML so summaries render correctly.

    Escapes HTML first so literal angle brackets in LLM-generated text (e.g. a
    summary discussing example tags like <table> or <canvas>) render as text
    instead of being parsed as real elements and corrupting the page structure.
    """
    text = html_escape(text, quote=False)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'(?<!\*)\*([^*]+?)\*(?!\*)', r'<em>\1</em>', text)
    return text


def _detail_to_html(text):
    """Convert Gemini detail prose (paragraphs + bold/italic) to HTML paragraphs."""
    paragraphs = re.split(r'\n\n+', text.strip())
    return ''.join(
        f'<p>{_md_to_html(p.strip())}</p>'
        for p in paragraphs if p.strip()
    )


def build_html(articles, date_str, prev_date_str):
    page_path = f'/digest/{date_str}/'
    items_html = ''
    for a in articles:
        anchor_id  = article_anchor_id(a['url'])
        read_time  = read_time_label(a.get('word_count', 0))
        meta_parts = [html_escape(a['author']), a.get('published_date', '')[:10]]
        if read_time:
            meta_parts.append(read_time)
        meta = ' · '.join(p for p in meta_parts if p)
        detail     = a.get('detail', '')
        detail_html = ''
        if detail:
            detail_html = f"""
      <details class="detail">
        <summary>read more</summary>
        <div class="detail-body">{_detail_to_html(detail)}</div>
      </details>"""
        share_text = html_escape(_strip_md_emphasis(a.get('summary', '')))
        items_html += f"""
    <article id="{anchor_id}">
      <h2>
        <a href="{html_escape(a['url'], quote=True)}">{html_escape(a['title'])}</a>
        <button type="button" class="share-btn" aria-label="Share this article"
          data-id="{anchor_id}" data-page="{page_path}"
          data-title="{html_escape(a['title'])}" data-summary="{share_text}">{SHARE_ICON}</button>
      </h2>
      <p class="meta">{meta}</p>
      <p class="summary">{_md_to_html(a.get('summary', ''))}</p>{detail_html}
    </article>"""

    prev_link = (
        f'<a href="/digest/{prev_date_str}/">← previous</a><span class="footer-sep">·</span>'
        if prev_date_str else ''
    )

    prev_url = f'/digest/{prev_date_str}/' if prev_date_str else ''
    return (TEMPLATE
            .replace('%HEADING%', f'Daily Digest — {date_str}')
            .replace('%ITEMS%', items_html)
            .replace('%PREV_LINK%', prev_link)
            .replace('%PREV_URL%', prev_url))


# ── Handler ───────────────────────────────────────────────────────────────────

def handler(event, context):
    reset_run_state()
    set_time_source(getattr(context, 'get_remaining_time_in_millis', None))
    today    = datetime.now(MELBOURNE)
    date_str = today.strftime('%Y-%m-%d')

    # All unserved articles, excluding already-ignored ones
    unserved = []
    scan_kwargs = {'FilterExpression': Attr('served_date').eq('')}
    while True:
        resp = table.scan(**scan_kwargs)
        unserved.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            break
        scan_kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    unserved.sort(key=lambda x: x.get('published_date', ''), reverse=True)
    eligible = [i for i in unserved if i.get('status') != 'ignored']
    print(f"[digest] {len(unserved)} unserved articles ({len(unserved) - len(eligible)} ignored, {len(eligible)} eligible)")

    # Phase 1: DISCOVERY — AI-score new items and retry anything still missing a summary
    discovery_batch = select_batch(eligible)
    transform(discovery_batch)

    # Phase 2: EDITORIAL — curate from ALL relevant unserved (old + newly discovered)
    curation_pool = build_curation_pool(eligible)
    print(f"[digest] {len(curation_pool)} in curation pool → curating to {DIGEST_SIZE}")
    articles = publishable(curate(curation_pool))
    print(f"[digest] selected {len(articles)} articles")
    for a in articles:
        print(f"  {a['author']}: {a['title']}")

    if not articles:
        return {'message': 'No articles to serve'}

    prev_date_str = None if DRY_RUN else prev_digest_date(date_str)
    html = build_html(articles, date_str, prev_date_str)

    if DRY_RUN:
        preview_path = '/tmp/reeds-digest-preview.html'
        with open(preview_path, 'w') as f:
            f.write(html)
        print(f"[digest] DRY RUN — written to {preview_path}")
    else:
        for key in [f'digest/{date_str}/index.html', 'digest/latest/index.html']:
            s3.put_object(Bucket=BUCKET_NAME, Key=key, Body=html.encode(), ContentType='text/html')
            print(f"[digest] uploaded → s3://{BUCKET_NAME}/{key}")
        if CF_DIST_ID:
            try:
                cf.create_invalidation(
                    DistributionId=CF_DIST_ID,
                    InvalidationBatch={
                        'Paths': {'Quantity': 2, 'Items': ['/digest/latest/*', f'/digest/{date_str}/*']},
                        'CallerReference': today.strftime('%Y-%m-%dT%H:%M:%S'),
                    },
                )
                print(f"[digest] CloudFront invalidation created for {CF_DIST_ID}")
            except Exception as e:
                print(f"[digest] CF invalidation failed (non-fatal): {e}")
        for a in articles:
            table.update_item(
                Key={'url': a['url']},
                UpdateExpression='SET served_date = :d',
                ExpressionAttributeValues={':d': date_str},
            )

    return {
        'served': len(articles),
        'date':   date_str,
        'urls':   [a['url'] for a in articles],
    }
