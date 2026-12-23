# 🕸️ Dragnet

Family torrent search over a self-hosted DHT index, with one-click **Send to put.io**.
Downloads land in put.io, where an existing rclone cron pulls them into Plex.

## How it works

```
family browsers ──► Cloudflare Access ──► tunnel ──► cloudflared ─┐
  (Google / email OTP, policy in Zero Trust)                      │
                                                                  ▼
LAN browsers, Claude Code ─────────────────► dragnet web (Django, :9180)
                                    │ search/filter/sort, download log (SQLite)
                                    ▼ GraphQL (internal network)
                                bitmagnet (DHT crawler + indexer)
                                    ▼
                                postgres (the torrent metadata index)

dragnet web ──► api.put.io /v2/transfers/add
```

- [bitmagnet](https://bitmagnet.io) crawls the BitTorrent DHT continuously and indexes
  torrent metadata into Postgres, classifying content (movies/TV/music/…) along the way.
  Its own UI/API has no auth, so it is **not** published on the host — only the Django app is.
- The Django app (`core/`) provides the search UI (filter by type / resolution /
  year, sort by seeders / size / date) and sends magnets to put.io, recording who
  sent what. Movies and TV go to the rclone-watched `plex/` folder; everything
  else — ebooks, audiobooks, comics, music, software, games, and anything
  bitmagnet could not classify — goes to `unclassified/<person>/`, split by
  sender so it is obvious whose book is whose without reading titles. History
  records the content type and filters by type and by sender.
- Public access goes through a Cloudflare tunnel, with Cloudflare Access in front
  doing the authentication. See [Public access](#public-access-via-cloudflare).
- Adult content lives in a separate, permission-gated section. See
  [Adult content](#adult-content).

## Public access via Cloudflare

`https://dragnet.jensenbox.com` is a Cloudflare tunnel to the `web` container.
Cloudflare Access authenticates every visitor before the request reaches the
tunnel, and forwards a signed JWT that `core/cfaccess.py` validates.

Why the JWT and not the much simpler `Cf-Access-Authenticated-User-Email`
header: port 9180 is still open on the LAN and bypasses Cloudflare completely,
so anyone on the network could set that header and become any user. Only the
RS256 signature — checked against the team's published keys and pinned to this
application's audience tag — actually proves anything.

Family members need no password: Access verifies their identity, and Django
provisions an account for the email on first visit (matching an existing account
by email if there is one, so accounts created in `/admin/` keep their username
and privileges). Django's own login page still works on the LAN for the
superuser.

### What is deployed

These resources exist in the **Personal** Cloudflare account
(`23283fbe99813455e1002b5db85de5c8`), which holds the `jensenbox.com`
registration and zone (moved out of Closient Search Inc. on 2026-10-02,
Closient C-6510). They were created via the API, not the dashboard, and are
**not** Terraform-managed.

| Resource | Value |
|---|---|
| Zone (`jensenbox.com`) | `7c641f50c9045964c99b146520a68194` |
| Tunnel `dragnet` | `c8f14b3f-8dd9-400b-b65a-e455e7ed4ee5` |
| Access app | `dae937f6-ef30-4bab-aca6-26e345e27276` |
| Access AUD tag | `75cc922a8ce4250b57eaf3aeef0cde0550cd525354e50ac6fe1517944b916205` |
| Access team domain | `jensenbox.cloudflareaccess.com` |
| DNS | `dragnet` CNAME → `<tunnel id>.cfargotunnel.com`, proxied |
| Ingress | `dragnet.jensenbox.com` → `http://web:8000` (compose service name) |
| Allowed IdPs | Google (IdP `ab82d2e1-a8eb-4000-a05b-666b8be6adba`, OAuth client `654175337400-c1nf…` in the personal GCP project `the-jensens-363203`, redirect URI `https://jensenbox.cloudflareaccess.com/cdn-cgi/access/callback`) and one-time PIN (`3cf3945d-c698-413a-bf93-2ed44fd487b6`) |

The proxied CNAME takes precedence over the `*.jensenbox.com` wildcard A record
that points at the home WAN address.

### Rebuilding it

If any of the above is lost, recreate with an API token holding
*Cloudflare Tunnel: Edit*, *Access: Apps and Policies: Edit*, and
*DNS: Edit* on the jensenbox.com zone, minted in the Personal account. Mint a
separate short-lived token scoped to this zone rather than widening anything.

Order matters — create the Access application *before* the DNS record, so the
hostname is never publicly resolvable without Access in front of it.

Verify with `dig +short dragnet.jensenbox.com` — it should return Cloudflare
edge IPs (`104.x` / `172.67.x`) rather than the home WAN address, and
`curl -sI https://dragnet.jensenbox.com/` should 302 to
`jensenbox.cloudflareaccess.com/cdn-cgi/access/login/...`.

The `cloudflared` service sits behind a compose profile, so the stack still
comes up normally on a host with no tunnel token.

### What stays LAN-only

`/api/download/` is not covered by Access — Claude Code reaches it directly on
`192.168.16.10:9180`. Requesting it through the public hostname would hit the
Access login redirect instead; add an Access **Bypass** policy for `/api/*` if
that is ever wanted. bitmagnet's dashboard on `:3333` has no auth at all and
must never be published.

## Adult content

Adult content is a separate section at `/adult/`, not a filter on the main
search:

- **Indexed, not discarded.** `CLASSIFIER_DELETE_XXX=false` keeps `xxx` in the
  index. This is a one-way door in the other direction — while it is `true`,
  bitmagnet writes every adult infohash into its `blocked_torrents` bloom filter
  and never re-crawls it, so the history lost while it was on is not
  recoverable. Do not try to recover it by clearing that filter: the same filter
  holds torrents deleted by the classifier's banned-keywords rule.
- **Never recorded.** Unlike family sends, an adult send leaves no
  `DownloadRequest` behind — nothing on success, nothing on failure, not even
  the title. That is the point, and it costs the two things a record buys:
  duplicate detection (the same torrent will send twice, making two put.io
  transfers) and the "already sent" badge. History's adult filter is kept as
  defence in depth, for rows written before this and against a future
  regression.
- **Gated by a permission**, `core.view_adult_content`. Grant it per user or via
  a group in `/admin/`. Without it the nav link is absent and both `/adult/`
  URLs return 403.
- **Excluded from family search at the query level.** bitmagnet has no "exclude"
  facet, so non-adult search sends an explicit allow-list of every other content
  type *plus `null`* — unclassified is ~4.5M of the 8.3M-row index, and omitting
  it would hide most of the index. A crafted `?content_type=xxx` falls back to
  the allow-list rather than passing through.
- **Routed away from Plex.** Adult sends go to a root-level `adult/` folder on
  put.io, outside the rclone-watched `plex/` folder, so they are never shipped
  to the media server.

The permission is enforced in `core/services.py`, below both the view and the
JSON API, so the two cannot diverge. The API returns `403` for `xxx` unless the
API user has been granted the permission.

Caveat worth knowing: the split is only as good as bitmagnet's classifier.
Adult torrents it fails to classify stay in the `null` bucket and remain
reachable from family search.

## Asking for things in words

The Ask page takes a request such as "all seasons of Friends" or "get me all the
Avengers movies" and sends what it finds to put.io **without asking first**. A
wrong pick is deleted in put.io afterwards.

- **The model only reads the request.** `core/llm.py` asks a local Ollama model
  for titles, years and seasons. It never sees or chooses a torrent, so it
  cannot invent one.
- **Rules do the picking.** `core/picking.py` matches titles, checks season
  coverage and ranks copies by resolution, language, seeders and source.
- **Work runs in a background thread.** `core/ask.py` holds a file lock so only
  one worker runs, and saves its picks before sending them. A new
  web worker carries on with whatever a deploy interrupted.
- **Limits per request:** 30 titles, 40 torrents, 500 GB and the free space on
  put.io. Each person gets `ASK_REQUESTS_PER_DAY` requests a day.
- **One quality covers the whole request**, taken from words such as "4K".
- **Films and shows sent this way are not emailed about**; they go to Plex.
- **Duplicates are reported, not sent again**, and adult content is never searched.

The page is hidden until `ASK_LLM_URL` is set. `ASK_LLM_CLIENT_ID` and
`ASK_LLM_CLIENT_SECRET` are a Cloudflare Access service token for that address.

## Getting a finished download to whoever asked for it

Unclassified content (ebooks, audiobooks, comics, music, software, games) lands
in `unclassified/<person>/` on put.io. `manage.py notify_ready`, run hourly by
cron on the deploy host, does two things for each finished transfer:

1. Resolves the transfer to a single downloadable file, which makes a
   **Download** button appear next to that row in History. put.io wraps even
   single-file torrents in a folder, so this walks down and prefers a readable
   format (`.epub`, `.azw3`, `.mobi`, `.pdf`, `.cbz`, `.cbr`) over the cover art
   and readme beside it, falling back to the largest file for a video.
2. Emails the requester once — a link, not the file — if they have an address
   and Telnyx is configured. `notified_at` guards against a second send.

The link points at `/files/<id>/` on dragnet, not at put.io, so it sits behind
the same Cloudflare Access login as everything else and no publicly fetchable
URL is created. dragnet redirects to a short-lived signed put.io URL. From
there, Amazon's Send to Kindle app is the last step, done by hand.

**Why a link and not an attachment.** Telnyx's Email API rejects any request
over 1,048,576 bytes with `Kafka payload exceeds size limit`, which leaves about
786 KB of payload after base64 — smaller than every ebook in the library. Their
own rate-limits page documents 25 MB. Measured 2026-09-05 on both a shared
domain and our verified `mail.closient.com`: 1,014,175 bytes sent, 1,066,948
bytes rejected. Re-test before ever attaching a file.

Two put.io failure modes are handled rather than crashed on, both seen live:
a transfer purged from put.io's history (`GET /transfers/{id}` 404s) and a file
deleted since (`GET /files/{id}` 404s). Either just leaves the row without a
Download button.

Adult sends never appear here — they write no `DownloadRequest` at all.

```bash
docker compose exec web python manage.py notify_ready --dry-run   # report only
docker compose exec web python manage.py notify_ready --catch-up  # settle backlog
docker compose exec web python manage.py notify_ready
```

Run `--catch-up` **once** before enabling the cron. It resolves everything
already finished and marks it notified without sending, so turning the cron on
doesn't mail the whole family about downloads they collected days ago. Resolving
without stamping `notified_at` would not be enough — the next run would mail
them anyway.

The cron holds a `flock`, because an hourly job plus a slow put.io morning is
otherwise two runs racing on the same rows, both seeing `notified_at` unset and
both sending.

## Development

```bash
uv sync                  # install deps
uv run pytest            # tests
uv run ruff check .      # lint
uv run ruff format .     # format

# Full stack locally (bitmagnet + postgres + web with runserver/bind mount):
docker compose -f docker-compose.yml -f compose.dev.yml up --build
```

## Deployment (192.168.16.10)

`/opt/stacks/dragnet/` is a **git checkout of this repo** — `docker-compose.yml` comes
from git, while `.env`, `data/` and `config/` are untracked local state. The nightly
`update-everything.sh` does `git pull --ff-only` on git-managed stack dirs before
`docker compose pull`, so both compose changes and new images deploy automatically.

Fresh setup:

```bash
git clone https://github.com/jensenbox/dragnet.git /opt/stacks/dragnet
cd /opt/stacks/dragnet
# create .env from .env.example
mkdir -p data/web && chown 1000:1000 data/web   # SQLite volume, written by uid 1000
docker compose up -d
```

The image is built and pushed to `ghcr.io/jensenbox/dragnet:latest` by GitHub Actions
on every push to `main`.

User accounts are managed in Django admin at `/admin/` (the first superuser is
bootstrapped from `DJANGO_SUPERUSER_*` in `.env`). Family members who log in
through Cloudflare Access are provisioned automatically — `/admin/` is where you
disable one, or grant the adult permission.

### Notes

- The DHT index starts empty; popular content appears within hours, the long tail
  builds over days/weeks. Postgres grows to tens of GB over months.
- bitmagnet dashboard (crawler throughput, queue backlog, torrent metrics):
  http://192.168.16.10:3333 — no auth, LAN-trusted only; never port-forward it.
  Linked from `/status/` for staff via `BITMAGNET_DASHBOARD_URL`.
- Secrets live only in `/opt/stacks/dragnet/.env` (see `.env.example`). Unlike
  the other stacks, dragnet's `.env` is **not** in the SOPS map in
  `/opt/stacks/secrets.sh`, so none of it is backed up.
