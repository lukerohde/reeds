# transcript-api — home transcript service

YouTube blocks caption requests from cloud IPs, so the reeds Lambda can never
fetch a transcript directly (`IpBlocked`, 100% of attempts in the Nov 2026 logs).
This service runs on Luke's Raspberry Pi where the egress IP is a residential one,
and the crawler calls it over HTTPS.

**The block is rate-based, not cloud-vs-home.** A burst of ~12 caption requests in
under a minute from the home connection blocked the Pi, the Mac and every container
on that connection for well over an hour (`HTTP 429` on the subtitle download, and
`IpBlocked` from `youtube-transcript-api`). So the service is the *single* paced
client: one upstream call at a time, `MIN_INTERVAL` seconds apart (20), a 30-day
disk cache, and a global cool-off when YouTube says no.

## Layout on the Pi

```
~/transcript-api/
├── server.py            # this directory, copied over
├── token                # openssl rand -hex 24, mode 600
├── cache/               # <video_id>.json, hits 30d / misses 6h
└── .venv/               # python3 -m venv; pip install youtube-transcript-api
```

```sh
sudo install -m 644 transcript-api.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now transcript-api
sudo tailscale funnel --bg --https=443 http://127.0.0.1:8787
```

## API

| Request | Result |
| --- | --- |
| `GET /health` | `{"ok":true,"cached":N,"blocked_for":s}` — unauthenticated |
| `GET /transcript/<id>` | `{"video_id","lang","chars","text"}` |
| no/invalid token | `401` |
| captions genuinely absent | `404` (cached 6 h) |
| YouTube rate-limiting the IP | `503` + `Retry-After` (cached cool-off 30 min) |

Auth: `Authorization: Bearer <token>` or `X-Api-Key`. Only 11-character YouTube
IDs are accepted — this is not an open proxy.

## Wiring

The crawler reads `TRANSCRIPT_ENDPOINT` + `TRANSCRIPT_TOKEN`; with either unset it
falls back to calling YouTube directly (which only works off-cloud). Both values
must reach the Lambda: through `~/reeds/.env` for a local `make infra-up`, or as
GitHub Actions secrets (`TRANSCRIPT_ENDPOINT`, `TRANSCRIPT_TOKEN`) for the CI
deploy.

## Notes

- The cache is the whole point: each video is fetched once, ever.
- `MIN_INTERVAL` is deliberately conservative. Do not lower it to backfill faster —
  that is what tripped the block.
- Backfilling hundreds of old items is *not* a good use of this service. Let the
  daily trickle through and use Gemini for the long tail (it cannot handle videos
  over ~1M tokens — roughly 2-3 h).
