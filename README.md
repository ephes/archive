# archive

Self-hosted archive for podcast episodes, articles, videos, quotes, and social links shared from iOS/macOS, with automatic summaries, tags, and public feeds.

Current shipped scope:

- Milestone 1: authenticated capture, public website, admin/editor UI
- Milestone 2: public RSS feed with fixed-size archive pagination and autodiscovery
- Milestone 3: background URL metadata extraction for title/source/author/publication time/media URL
- Milestone 4: background short summary, long summary, and tag generation with operator-editable values, preserving the source/transcript language instead of translating to English
- Milestone 5: background transcription for audio/video items with archived-local-media preference and transcript-aware summary/tag refresh
- Milestone 6: background archival of eligible remote audio/video, including YouTube page URLs, stable local audio enclosure URLs, and a separate podcast-style RSS feed
- Milestone 7 slice: public server-rendered SQLite FTS search over titles, summaries, notes, and transcripts

Public endpoints:

- `/` week-based public archive overview
- The week overview cards link both to the Archive detail page and directly to the original saved URL
- `/search/?q=<terms>` public full-text search over public item content
- `/items/<id>/` public item detail page with improved transcript readability and the original link near the top of the page
- `/feeds/rss.xml` canonical general RSS feed
- `/feeds/rss/page/<n>.xml` older feed pages when more than 50 eligible items exist
- `/feeds/week/<YYYY-Wnn>.json` read-only JSON feed of public items shared in an ISO week
- `/items/<id>/audio/` archived source audio from archive-media storage; a `GET` with a single
  `Range: bytes=...` is answered with `206 Partial Content` (`Content-Range`, `Accept-Ranges: bytes`) and an
  unsatisfiable range with `416`, so podcast apps and browsers can seek and resume. Multiple ranges, `If-Range`
  and anything malformed get the whole file. `/items/<id>/article-audio/` (generated article audio)
  supports the same ranges. Both endpoints accept `HEAD` with whole-file GET headers and no body;
  Range is ignored on HEAD. The response owns an opened file only after construction
  and header setup succeed; setup failures close it while preserving the primary error.
  Successful streaming keeps the file open until the response closes. The caller's
  cache policy applies to full/ranged responses and stable unsatisfiable ranges.
  Transient pre-stream 5xx errors always use `Cache-Control: no-store`, including
  seek failures, storage-open and article-audio preparation failures, so a recovered
  backend can be retried immediately. This is at least as restrictive as private
  caller policies. Successful public delivery uses `Cache-Control: public, no-cache`:
  caches may store the audio but must revalidate every reuse with the origin, which
  rechecks that the item is still public. After a storage open attempt, the archived
  audio route checks that the item is still public and that its archived path,
  size and content type still match. If the check fails, it closes any acquired
  file and returns `404` with `no-store` before evaluating conditional request
  headers. An open failure for a still-current item returns `502` with `no-store`.
  The strong `ETag` binds the route, item, stored object key, recorded size and
  content type.
  Archived audio opened with the S3 range reader also uses the opened object's ETag,
  so a same-size replacement at the same key gets a fresh HTTP validator. Other
  readers rely on a new storage key for each published generation. A matching
  `If-None-Match` gets a cheap `304` (handle closed once).
  `If-Range` is honoured only when it equals the current `ETag`; anything else,
  including dates, gets the whole file. Unpublished or
  deleted items answer `404` with `no-store`; all other error responses of both
  routes (except a `416` for a stable unsatisfiable range) are `no-store` too. The
  revocation window for conforming caches is therefore the next request. Responses
  stored before this policy shipped, under the earlier `public, max-age=3600`, may
  still be reused for up to one hour after deployment, and bytes already downloaded
  by clients cannot be recalled.
  Seek failures log one fixed `stored_media_range_seek_failed` event without backend
  exception text, traceback, object key or signed URL; acquired handles close once.
  Before any length, range or body is committed, a known recorded size is compared
  with the opened object's own length. S3 readers use object length metadata without
  loading or spooling the object for HEAD and conditional 304 responses. The S3
  adapter closes the lazy storage wrapper after initializing the range reader
  or if initialization fails. The range reader closes the response body as soon
  as it delivers the object's last byte. A body-close error preserves the bytes
  read, and seeking back allows a fresh ETag-conditional range request.
  Metadata errors retain precedence if closing the wrapper also fails. For readers
  that spool an S3 object with a known recorded size, full and range GETs compare
  the downloaded copy's length, since that download is not pinned to the opened metadata. There a
  failed download answers a `no-store` 502 and logs the fixed
  `stored_media_download_failed` event without backend exception text, and a partial
  copy is never served. Local files
  use `fstat` on the opened descriptor, and other readers can supply an integer
  `size` when a descriptor is unavailable. A disagreement, from
  truncation or replacement outside the publication protocol, answers GET, HEAD and
  range requests with a `no-store` 502, logs the fixed `stored_media_length_mismatch`
  event and closes the handle once. Backends without usable length evidence keep the
  recorded size, and an unknown recorded size (0) keeps whole-file delivery.
  For a known size, full and range streams serve at most their advertised byte
  count and raise a fixed I/O error on premature EOF. The response still owns
  the file until the server closes it.
  HEAD keeps the GET headers without reading the body and closes the handle once,
  when the server closes the response.
- `/feeds/podcast.xml` podcast-style feed for items with stable local audio enclosures
- `/feeds/podcast/page/<n>.xml` older podcast feed pages when more than 50 eligible items exist
- `/api/health/` unauthenticated JSON processing health for monitoring (step counts and timestamps
  only, see [Processing health](#processing-health))

## Public feeds

The numbered first page (`/feeds/rss/page/1.xml` or `/feeds/podcast/page/1.xml`)
permanently redirects to its canonical feed URL before any feed item lookup.
The general RSS feed excludes empty and whitespace-only titles before counting
and selecting pages. Tabs and Unicode whitespace follow Python’s `str.strip()`.

`Item.objects.bulk_create()` defaults the publication date of undated public
items to their share time, just like `save()`. A conflict update writes the
incoming publication date only if `published_at` is in `update_fields`.
A bulk conflict update that includes `is_public` must also include
`published_at`, which uses the incoming value (including the public insert
default for undated items). Use `bulk_update()` to publish existing rows
while preserving their stored dates.
Queryset `update()` and `bulk_update()` apply the publication default when
`is_public` is set to true, including when a visibility expression evaluates
to true. Writes of `published_at` without `is_public` use the row's stored
visibility. Omitted dates and share times use their stored values. An explicit
non-null publication date takes precedence. Clearing the date on a public row
sets it to the selected share time, while private rows can keep a null date.

Migration `0025_backfill_publication_dates` restores missing publication dates
on existing public captures from their share time, making them eligible for
the RSS and podcast feeds when they meet the other feed rules. It checks up to
500 captures per batch and commits each batch separately. If interrupted, rerun
the usual `just migrate` command. The migration only fills dates still missing
on public rows, leaving private captures and explicit dates untouched. Rolling
back the migration leaves the dates it already filled in place.

## Public search

`/search/?q=<terms>&page=<n>` returns 20 public results per page. SQLite counts matches
and selects only that page's ids with `LIMIT/OFFSET`; only those items' card
columns are loaded. SQLite selects the first nonempty short summary, notes, long
summary or transcript and returns at most 241 Unicode characters (at most 964 UTF-8
bytes) as the card excerpt. The page displays at most 240 characters including an
ellipsis when truncated. Full text and processing fields remain deferred; detail
pages and full-text ranking still use the complete stored content.
Results keep full-text relevance (`bm25`) order, then newest `shared_at` and highest id
for ties. Totals remain exact. Blank or punctuation-only queries return no results;
invalid page text selects the first page, and out-of-range numbers select the last page.
Queries allow at most 512 Unicode characters (including whitespace/punctuation), 32
word terms and 64 characters per lowercased term. Over-limit queries return a normal
search page with HTTP 400 and a fixed validation message before any FTS SQL runs.
Accepted queries retain case-insensitive word-prefix AND matching; punctuation
separates terms. Rejected query text echoed by the page is limited to 512 characters.
The final batched object fetch rechecks public visibility, skipping rows made private or
deleted since the FTS ID read while preserving rank. Concurrent changes can leave a page
partially filled; this cannot revoke content already fetched.

The overview discovers occupied ISO weeks with a timezone-aware database grouping in
one query, returning one result per occupied week in newest-first order. Gaps and local
DST/year boundaries are preserved. A count query supplies pagination totals; a bounded
page query selects only card fields (including title/URL and summary/notes fallbacks),
leaving transcripts and processing payloads deferred.
`/?week=<YYYY-Wnn>&page=<n>` serves at most 50 cards, newest `shared_at` then highest
id first. Page links retain the selected week; week links start at its first page.
Week tokens use a four-digit ISO week-year, including leading zeroes for dates before
year 1000 (for example, `0001-W01`).
Missing/invalid page text selects page 1; nonpositive/out-of-range numbers select
the last page. An empty archive shows an empty first page; an unoccupied week is
rejected with HTTP 400 once there are occupied weeks. Pagination is a live view:
concurrent inserts/deletions or timestamp edits can shift page boundaries.

`just manage rebuild_search_index` repairs SQLite FTS drift from the current item rows.
It leaves item content and visibility unchanged and can be run repeatedly. It refuses
unsupported database backends and a missing FTS table (run migrations first); a failed
SQL operation propagates an error without reporting a successful rebuild.
If closing the rebuild cursor or writing or flushing the success receipt fails
after the rebuild, the command reports the failure and the rebuild's status.
A rebuild in autocommit mode has already committed. In a caller transaction, the
rebuild is pending the caller's commit. A table check or rebuild error takes
precedence over a cursor close failure.
`uv run pytest tests/test_rebuild_search_index.py` exercises real missing/stale terms,
public visibility after repair, repeated rebuilding, refusal/failure paths and the
empty/singular/plural success counts using synthetic, isolated SQLite data.

Historical data migrations use the database selected by `migrate --database`, including
queue initialization and the YouTube health seed. Populated FTS upgrade/rollback/upgrade
journeys are covered by `tests/test_historical_migrations.py`; rolling back the indexed
processing timestamp restores SQLite triggers after Django rebuilds the Item table.
No manual search rebuild is needed for these journeys.

The legacy video requeue in migration `0008` reads historical rows in primary-key
pages of 200 and updates at most 200 candidate IDs per statement, on the selected
database inside the migration transaction. It retains the original path-suffix
rules (`.mp4`, `.m4v`, `.mov`, `.webm`, case-insensitive, ignoring query/fragment)
and only requeues completed rows without archived audio. This correction applies
to future/replayed upgrades; an already-applied `0008` is not rerun. A failed
atomic upgrade leaves no partial requeue: resolve the failure and retry `migrate`
on the same database, without faking or unapplying migrations.
Malformed legacy URLs are treated as nonmatching evidence, without logging or
rewriting their stored values. The other URL is still checked, so a valid media
URL can requeue a row whose original URL cannot be parsed.

FTS UPDATE triggers compare indexed text and row identity with null-safe equality;
status/retry/publication-only writes do no index work. Migration 0019 reversibly
installs this guard. Visibility continues to be checked against Item rows at query time.

## Week JSON Feed

`GET /feeds/week/<YYYY-Wnn>.json` returns public (`is_public=True`) items whose `shared_at`
timestamp falls in the requested ISO week. The archive defaults a missing publication date
to `shared_at` on save, bulk creation and bulk publication. A legacy undated row can still
appear with `"published_at": null`. The response shape is:

```json
{
  "week": "2026-W27",
  "next": null,
  "items": [
    {
      "id": 123,
      "kind": "article",
      "kind_display": "Article",
      "classification_rule": "explicit_kind",
      "title": "Example item",
      "original_url": "https://example.com/item",
      "short_summary": "Short public summary.",
      "tags": ["tag-a", "tag-b"],
      "source": "Example Source",
      "author": "Example Author",
      "shared_at": "2026-07-01T09:30:00+02:00",
      "published_at": "2026-07-01T09:30:00+02:00"
    }
  ]
}
```

Each response contains at most 50 items ordered by `shared_at`, then `id`, ascending.
`next` is a relative URL for the next page, or `null` when complete. Consumers must
follow it until `null` to read the whole week, for example:

```python
from urllib.parse import urljoin
from urllib.request import urlopen
import json

url = "https://archive.example/feeds/week/2026-W27.json"
while url:
    with urlopen(url, timeout=30) as response:
        page = json.load(response)
    for item in page["items"]:
        print(item["original_url"])
    url = urljoin(url, page["next"]) if page["next"] else None
```

The opaque `cursor` is signed and bound to the week; malformed or altered cursors
return HTTP 400. Pages use keyset continuation rather than increasing offsets and
load only emitted fields, excluding transcript/processing bodies. This bounds rows
per request; response bytes still depend on the public text stored in those rows.
Pagination is a live view: newly private/deleted items disappear, and concurrent
changes to `shared_at` may move items between pages. Read an unchanged week to get
every public item exactly once. External consumers must deploy the pagination update
alongside the app; there is no unbounded compatibility mode.

Migration 0024 adds a partial SQLite index on public items' `shared_at` for both the
initial and cursor pages. Equal timestamps follow item ID order. Apply migrations
before rollout. Reversing 0024 drops the partial index and keeps the general
`shared_at` index and item data.

Partial model saves also persist a newly derived publication date, including
`save(update_fields=["is_public"])`. An empty `update_fields` remains a no-op;
unrelated columns are never added to the partial write.

The endpoint deliberately omits `notes`, `transcript`, `long_summary`, and `detail_url`;
consumers should link only to `original_url`.

## iOS Share Sheet Setup

On iOS, the standard Shortcuts **Get Contents of URL** action works for this workflow, including over the local network. We have not seen the macOS-only VPN/sandbox failure described below on iOS.

To share URLs from the iOS share sheet into the archive, create an Apple Shortcut:

### Steps

1. Open the **Shortcuts** app on iOS.
2. Create a new Shortcut.
3. Tap the **ⓘ** (info) button at the bottom of the editor and enable **Show in Share Sheet** — the toggle is not in the name dropdown menu on iOS. Under "Receives", select **URLs**.
4. Add the following actions:

**Action 1 — Get Contents of URL** (German: "Inhalte von URL abrufen")

- Search for "Inhalte von URL" in the action search — make sure you pick the one with the **green icon**, not "Inhalte der Webseite" (which is a different action).
- Tap the URL field to enter the API URL. If the field shows a variable pill (e.g. "Kurzbefehlseingabe"), tap the pill, then "Variable entfernen" to clear it first.
- **URL:** `https://archive.home.xn--wersdrfer-47a.de/api/items/`
- Tap the **⟩** expand arrow to reveal advanced settings.
- **Method:** POST
- **Headers:**
  - `Authorization`: `Bearer YOUR_API_TOKEN` — the value must include the `Bearer ` prefix (with a space), not just the token.
  - `Content-Type`: `application/json`
- **Request Body (JSON):**
  - Key: `url`, Value: tap the value field, then tap **Variable auswählen** and select **Kurzbefehlseingabe** (Shortcut Input).

**Action 2 — Show Notification** (optional, for feedback)

- Add "Show Notification" and insert the **Contents of URL** variable as its text. A saved link shows
  its `id` and `detail_url`, a refused one shows `error`. A fixed text like `Archived!` would also
  appear when the archive refused the link.

### iOS Pitfalls

- **"Show in Share Sheet" is hidden**: on iOS, it's under the ⓘ button, not in the shortcut name dropdown.
- **Wrong action**: "Inhalte der Webseite von … abrufen" (Get Contents of Web Page, Safari icon) is NOT the same as "Inhalte von URL abrufen" (Get Contents of URL, green icon). You need the green one.
- **Bearer prefix**: the Authorization header value must be `Bearer <token>`, not just the token. The API returns "Unauthorized" without the prefix.
- **Variable in URL field**: when you first add the action, it may auto-fill "Kurzbefehlseingabe" (Shortcut Input) in the URL field. Remove that variable and type the API URL instead. The Shortcut Input variable goes in the JSON body, not the URL.
- **URL field hard to edit**: to clear a variable from a field, tap the pill, then tap "Variable entfernen", then "Zurück". After that you can type in the field.

## macOS Share Sheet Setup

On macOS, the Shortcuts **Get Contents of URL** action is not reliable for Tailscale-only endpoints when the shortcut runs from the Share Sheet. In practice, the background Shortcuts runner appears to be sandboxed away from the VPN path, so requests either hang or silently fail.

As of 2026-03-10, we have not found an Apple-documented entitlement, system setting, configuration profile, or Tailscale setting that fixes this reliably. The recommended workaround is to use **Run Shell Script** with `curl`, which uses the normal system network stack and can reach Tailscale.

### Steps

1. Open the **Shortcuts** app on macOS.
2. Create a new Shortcut.
3. Click the name at the top and enable **Show in Share Sheet**. Under "Receives", select **URLs**.
4. Add the following actions:

**Action 1 — Get URLs from Input**

- Add "Get URLs from" and set input to **Shortcut Input**.
- If Shortcuts gives you duplicate URL lines in the shell action, keep this step and use `head -1` in the script below.
- If your browser shares a single plain URL cleanly, you can try skipping this step and passing **Shortcut Input** directly.

**Action 2 — Run Shell Script**

- Shell: **bash**
- Script:
  ```bash
  url=$(echo "URLS_VARIABLE" | head -1)
  curl -sS --fail-with-body -X POST https://archive.home.xn--wersdrfer-47a.de/api/items/ \
       -H "Authorization: Bearer YOUR_API_TOKEN" \
       -H "Content-Type: application/json" \
       -d "{\"url\": \"$url\"}"
  ```
  Replace `URLS_VARIABLE` with the magic variable from step 1: right-click inside the script text, choose **Insert Variable**, and select the **URLs** output from "Get URLs from". It will appear as a colored pill.
- In our testing, passing the URL via stdin or `$1` was less reliable than embedding the magic variable directly in the script text.
- The `head -1` is a workaround for Shortcuts sometimes coercing the shared input into a newline-separated list and repeating the same URL.
- Input: **Input**
- Pass Input: **to stdin**

- `--fail-with-body` makes the action fail when the archive refuses the link, so the shortcut stops
  there instead of reporting success.

**Action 3 — Show Alert** (optional, for feedback)

- Add "Show Alert" with text like `Archived!`

### Tips

- The API token is the `ARCHIVE_API_TOKEN` value from your deployment secrets.
- You can also pass optional fields in the JSON body: `title`, `notes`, `kind`, `audio_url`, `media_url`, `source`, `author`, `original_published_at`. Valid `kind` values include `podcast_episode`, `video`, `article`, `social_post`, `quote`, and `link`.
- For Castro specifically: Castro shares a URL, so the shortcut works as-is. The metadata extraction worker will enrich the item automatically.
- On macOS, share via **File > Share** in your browser, then double-click the shortcut and allow the permission prompt.

### Research Notes

- Apple documents **Get Contents of URL** as the standard API action, but we did not find Apple documentation covering this macOS Share Sheet plus VPN failure mode.
- Tailscale does not document a macOS per-app routing option that can force the Shortcuts background runner through the tunnel.
- If you are using the Mac App Store Tailscale client, it is still worth testing the Standalone Tailscale client, but we do not rely on that as a fix.
- The URL duplication looks like a Shortcuts Content Graph type-conversion issue rather than a `curl` or shell bug.
- A more robust future alternative is a local helper on `127.0.0.1` that Shortcuts can call directly, with the helper forwarding to the Tailscale-only API.

Reference docs:

- Apple Shortcuts: `Get Contents of URL`, input types, variables, and Content Graph
- Tailscale: macOS client variants, device-management settings, and Shortcuts integration

## API

`POST /api/items/` captures a new item with `Authorization: Bearer <ARCHIVE_API_TOKEN>` and a JSON body containing `url`. Optional fields include `title`, `notes`, `kind`, `audio_url`, `media_url`, `source`, `author`, and `original_published_at`. `kind="quote"` is accepted through the same explicit-kind path as the other item kinds.

Capture fields must be JSON strings of Unicode scalar values; omitted or `null` fields are treated as empty,
with `url` still required. Values are trimmed after validating the model length limits:
`url`, `audio_url`, and `media_url` allow 2048 characters; `title` allows 500;
`source` and `author` allow 255; `kind` allows 32. `notes` has no model length limit.
Wrong types, lone surrogates, or overlong values return `400` with `{"error":"Invalid <field>"}`
before classification or capture. Unknown fields are ignored.

`original_published_at` accepts an ISO datetime string. Naive timestamps use the current
Django timezone (`TIME_ZONE`, normally Europe/Berlin); offset timestamps retain their
instant. Both are normalized to UTC before capture and must fit years 1–9999 in UTC
and the current Django timezone so detail pages can render them.
Malformed dates and conversions outside that range return `400` with
`{"error":"Invalid original_published_at"}`.
Both POST and PATCH authenticate before reading the body. The JSON body is limited
to 1 MiB (1,048,576 bytes), or the Django upload memory limit if lower. Oversized
bodies return `413` with `{"error":"Request body too large"}` before JSON decoding.
An interrupted body read returns `400` with `{"error":"Could not read request body"}`
before any capture or update work.
Malformed JSON, invalid JSON byte
encodings, duplicate object members (including nested unknown fields), and non-object
bodies return `400` with `{"error":"Invalid JSON"}`;
valid UTF-8, UTF-16, and UTF-32 JSON retain support.

Repeated shares through the API or authenticated web form resolve to the newest existing
item with the same URL within `ARCHIVE_CAPTURE_DEDUPE_SECONDS` (default `86400`, 24 hours).
Both endpoints of the interval from the cutoff through the current time are inclusive.
Future-dated shares do not suppress a capture.
The API returns `201` with `duplicate: false` for a new item and `200` with `duplicate: true`
and the existing `id` / `detail_url` for a repeat. The web form shows a duplicate notice
with a link to the public existing item (or a private-item notice), preserving submitted
form values and explaining that those changes were not saved.
A new private item has no public page, so the web form confirms it by number and starts empty
again instead of opening the detail page.
Repeats leave all existing fields and enrichment states untouched, including failed or
completed jobs: they do not queue summary, transcription, or audio work again. The window
starts at the item's `shared_at` and is not extended by repeats. After it expires, sharing
the URL deliberately creates a new item. Set `0` to disable deduplication. The
supported range is the integer interval
`0..31536000` (365 days); negative, noninteger and larger values raise a fixed
configuration error at startup, before requests are served. Direct settings overrides
are checked again before capture opens its write transaction. Invalid values are
never copied into the error message.
Comparison ignores only scheme/host case, default HTTP/HTTPS ports, and fragments. Paths,
credentials, and every query parameter (including tracking parameters, order, and encoding)
are preserved. Existing and admin-created items participate through a persisted
SHA-256 digest of
the normalized URL. An index on `(capture_url_digest, shared_at)` selects recent
matching identities; full normalized equality is still verified, so digest collisions
cannot merge distinct URLs. Unrelated recent shares require no URL comparisons.
Direct admin creation still allows duplicates, and newest-match ordering is unchanged.

Apply migration `0020_item_capture_url_digest_and_more` before starting the updated
app/workers. Stop writers for the migration rehearsal/rollout; the atomic SQLite
migration backfills **all** existing URLs in batches of 500 using frozen normalization
rules, then creates the index. Allow disk space for the added 64-character digest
and index, and take the usual database backup first. No network/enrichment runs.
The column has a database default of `''`, so a writer still running pre-0020 code
can insert after the migration instead of failing with a 500; such rows carry an empty
digest and are not found by capture deduplication until current code saves them with a
full `save()` or with `original_url` in `update_fields` (worker/enrichment saves of other
fields keep the empty digest). The writer stop above avoids such rows; if one was skipped,
stop the app and workers again and repair them in `just manage shell` with
`for item in Item.objects.filter(capture_url_digest=""): item.save(update_fields=["original_url"])`.
This writes the URL, its digest and the timestamps `Item.save` recomputes from the loaded
row's visibility/status, so it must not race running writers.
Rollback removes the digest/index and preserves items and search data; use the older
application with the older schema. A populated file-backed upgrade/rollback/upgrade
rehearsal (including FTS and a second database) runs in
`uv run pytest tests/test_historical_migrations.py -k capture_digest`.

Migration `0026_long_urls_and_step_retries` widens the three URL columns to 2048 characters and
adds the retry fields of the metadata, transcript and article-audio steps. It rebuilds the
item table and restores its search triggers in one transaction (0.3 seconds for a synthetic
23 MB database), so take the usual database backup first; writers wait for the lock meanwhile.
The new columns have database defaults: an older release keeps working on the migrated
database, so going back needs no reverse migration.

Migration `0027_item_transcript_outdated` adds the mark for transcripts of an exchanged audio source.
It rebuilds the item table in the same way, also with a database default; no existing item is marked.

Model saves (including URL-only partial saves), queryset literal-URL updates, bulk
creation and bulk URL updates maintain the digest. Unrelated partial/empty saves
leave it untouched. URL expression updates must explicitly supply the corresponding
digest; raw SQL writers must do the same. Normalization changes require a digest
data migration; do not change these identity rules independently of stored hashes.

`PATCH /api/items/<id>/` uses the same bearer token authentication and currently supports minimal kind updates, for example `{"kind":"quote"}`. Invalid kind values are rejected with `400`; valid updates are recorded as an operator classification override.

## Development

[docs/architecture.md](docs/architecture.md) describes the modules and how an item is processed.

```bash
just install
just check
just migrate
just dev
```

`just migrate` creates the SQLite database (`db.sqlite3` in the repository root, or the file named
by `DJANGO_DB_PATH`); without it the pages answer with a 500 error. Run it again whenever an update
brings new migrations. `just dev` serves `http://127.0.0.1:8000/`; to sign in there, create an
account first (see [Admin user](#admin-user)).

Tests of a deadline must not depend on how busy the machine is: give the work under test a
small budget through `tests/growing_budget.py` and prove the cut-off by what the stalled
side never got to do, not with a stopwatch. A budget that is not under test should be ample.

`just check` runs lint, type checks and tests. `just audit` runs the same frozen
runtime and all-development-groups audit as CI, using pinned `pip-audit==2.10.1`:

```bash
set -euo pipefail
uv export --frozen --all-groups --no-hashes --no-emit-project | uvx pip-audit==2.10.1 --disable-pip --no-deps -r /dev/stdin
```

Run this pipeline in Bash so export errors and audit findings both fail the command.
The audit checks registry dependencies in `uv.lock`, including the default dev group;
it does not audit external executables or independently installed tools. CI does not
update the lock. Refresh a flagged package with `uv lock --upgrade-package <name>`.
The Brotli 1.2.1 lock corrects PYSEC-2026-4322 in the media dependency graph;
installed environments need the updated lock to pick up the decompressor fix.

`just deploy` runs `just deploy-one archive` in the ops-control checkout at
`~/projects/ops-control` (set `OPS_CONTROL` to use another one). That deploy ships the Archive
checkout at `$PROJECTS_ROOT/archive` (default `~/projects/archive`), not the current directory,
so update that checkout first; running `just deploy-one archive` from ops-control directly is
the same thing.

The deployed server command (`gunicorn config.wsgi:application --bind ... --workers N`)
runs in `src/django`, so gunicorn reads `src/django/gunicorn.conf.py`: threaded
(`gthread`) workers with 8 threads each and no keep-alive (every connection closes after
its response, as with the former sync worker, so the reverse proxy never reuses a backend
connection gunicorn has already closed). A slow client streaming a public audio file
then occupies one thread instead of the whole process, and downloads that take longer
than gunicorn's 30-second worker timeout complete instead of being cut off. Options on
the command line override the file; the journal line `Using worker: gthread` confirms
the active worker class. Threaded workers no longer recycle a busy worker, so
`config/wsgi.py` sets a 30-second timeout on the client socket of every request: each
write of one response chunk (and each request-body read) must finish within 30 seconds,
otherwise the connection is closed and its thread freed. Audio is written in small
blocks, so a slow but steady podcast client is not cut off; a large single-chunk
response such as a big page must reach the client within 30 seconds, as under the former
sync worker. Request duration as a whole is not bounded: workers × threads (8 in production)
deliberately slow readers can still occupy the server until they disconnect. Limit
concurrent connections per client address at the proxy if that matters.

CI (`.github/workflows/ci.yml`) runs the dependency audit, `ruff check .`, `mypy`, a missing-migration check
(`makemigrations --check --dry-run`) and the test suite on Python 3.12 (the oldest
supported version; production runs 3.15.3) when started manually (`workflow_dispatch`; it does
not run on push or pull request). It uses the locked dependencies (`UV_FROZEN`),
read-only permissions and no secrets.

## Admin user

`ensure_admin_user` creates or updates the admin/editor account. It reads the password from the
`ARCHIVE_ADMIN_PASSWORD` environment variable, or from the first line of standard input with
`--password-stdin`, so the password never appears in the process list or in deploy logs:

```bash
ARCHIVE_ADMIN_PASSWORD=... just manage ensure_admin_user --username owner --email owner@example.com
printf '%s\n' "$PASSWORD" | just manage ensure_admin_user --username owner --password-stdin
```

The password is only re-hashed when it differs from the stored one, so re-running the command on
every deploy no longer logs the user out. `--password` still works for compatibility but is
deprecated and prints a warning. Provisioning runs in one transaction, locks the current
account before comparing credentials, and saves only changed provisioning fields. Failure
rolls back a newly created account. Existing inactive accounts stay inactive; reactivation
requires a separate operator action. Omitting `--email` preserves an existing
account's address and creates new accounts with an empty address. Pass
`--email address@example.test` to set it or `--email ''` to clear it.

## Configuration

The app reads its runtime configuration from environment variables.

For production, set `DJANGO_SETTINGS_MODULE=config.settings.production` and provide a
unique `DJANGO_SECRET_KEY`. Production startup raises `ImproperlyConfigured` if the key
is missing, empty, whitespace-only, or the built-in `dev-only-secret-key`. Valid keys
are used exactly as supplied. Local and test settings continue to work without an
environment key. Production session and CSRF cookies require HTTPS (`Secure`); the
reverse proxy must serve HTTPS and set `X-Forwarded-Proto` correctly.

Production HTTPS responses advertise HSTS with a one-year max-age. Set
`DJANGO_SECURE_HSTS_SECONDS` to a non-negative integer to override it; use a short
positive value for an initial rollout. `0` stops advertising the header but does
not revoke policies already cached by browsers. To shorten an existing policy,
serve a small positive value (such as `1`) over HTTPS, or have the proxy serve
`max-age=0`. Subdomains and preload are excluded. Local/test settings keep HSTS
disabled. Django uses the trusted proxy's `X-Forwarded-Proto: https` to emit HSTS.

Every response carries a Content-Security-Policy (Django's
`ContentSecurityPolicyMiddleware`, `SECURE_CSP` in `config/settings/base.py`):
`default-src 'self'`, `object-src 'none'`, `base-uri 'self'`, `frame-ancestors 'none'`,
`form-action 'self'`, and `media-src 'self' https:` so an item without a stored copy can
still play its original audio URL inline. Cross-origin original audio must be HTTPS
to play inline; whenever the player uses the original audio URL, the item page also
shows an "Open original audio" link outside the player. The header is added by middleware outside WhiteNoise, so in
production it also covers static files and redirects; `runserver`'s own static handler
in local development does not add it. Templates must not use inline `<script>`, `<style>`,
`style=` attributes or `on*=` handlers; page CSS and JS live in
`src/archive/static/archive/base.css` and `base.js`
(`tests/test_content_security_policy.py` enforces this).

Important values:

- `DJANGO_SETTINGS_MODULE` defaults to `config.settings.local` for `manage.py` (and so for `just dev`,
  `just migrate` and `just manage`), to `config.settings.production` for gunicorn (`config/wsgi.py`)
  and to `config.settings.test` for the tests
- `DJANGO_SECURE_HSTS_SECONDS` defaults to `31536000` in production
- `DJANGO_SECRET_KEY`
- `DJANGO_ALLOWED_HOSTS`
- `DJANGO_CSRF_TRUSTED_ORIGINS`
- `DJANGO_DB_PATH`
- `ARCHIVE_API_TOKEN`
- `ARCHIVE_CAPTURE_DEDUPE_SECONDS` defaults to `86400` (24 hours); integer range
  `0..31536000` (365 days), with `0` disabling deduplication
- `ARCHIVE_SUMMARY_API_KEY`
- `ARCHIVE_SUMMARY_API_BASE` defaults to `https://api.openai.com/v1`
- `ARCHIVE_SUMMARY_MODEL` defaults to `gpt-4o-mini`
- `ARCHIVE_TRANSCRIPTION_API_KEY` defaults to `ARCHIVE_SUMMARY_API_KEY`
- `ARCHIVE_TRANSCRIPTION_API_BASE` defaults to `ARCHIVE_SUMMARY_API_BASE`
- `ARCHIVE_TRANSCRIPTION_MODEL` defaults to `gpt-4o-mini-transcribe`
- `ARCHIVE_TRANSCRIPTION_POLL_SECONDS` defaults to `60`: how long the worker waits before it asks
  Voxhelm again about a running batch transcription job
- `ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS` defaults to `7200`: a batch job that Voxhelm still reports
  as running this long after its start (`started_at`, else its submission) fails the transcript step.
  This limit must be finite and strictly positive. A long recording's job gets at least its archived
  audio size divided by `ARCHIVE_TRANSCRIPTION_JOB_MIN_BYTES_PER_SECOND`. While a job is queued, or
  its status cannot be read, the limit is at least 24 hours after submission.
- `ARCHIVE_TRANSCRIPTION_JOB_MIN_BYTES_PER_SECOND` defaults to `16384` (16 KiB/s, roughly a 128 kbit/s
  recording in real time): the age limit of a batch job grows to `size / rate` seconds, so a 12-hour
  recording of about 675 MiB may run 12 hours before it is given up
- `ARCHIVE_TRANSCRIPTION_UPLOAD_MIN_BYTES_PER_SECOND` defaults to `4194304` (4 MiB/s): the pass that
  stages archived audio for a batch job gets at least `size / rate` seconds instead of only
  `--transcription-timeout` (16 GiB: 4096 s). Both rates must be positive integers.
- `ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS` defaults to `600`: a Voxhelm batch transcript whose
  segments leave a longer stretch of audio uncovered is rejected as incomplete; any finite
  nonpositive value disables the check. Both loss-guard settings reject NaN, infinities,
  nonnumeric values and boolean overrides with a fixed `ImproperlyConfigured` message,
  at startup and before transcription I/O when settings are overridden directly.
  Coverage uses the sorted union of intervals without changing transcript order. Segment times
  must be finite, representable, nonnegative numbers with start <= end; malformed evidence
  fails transcription, including a missing/null segment list or non-object entries in a JSON
  artifact. Successful batch results must contain nonblank string text; other JSON
  types are rejected instead of converted to text. With a positive threshold, successful batch
  jobs must also return a nonblank string JSON artifact path and a readable, nonempty
  segment list. The artifact's top-level `text` must be a nonblank string matching
  the result text after Archive's publication normalization (CRLF/CR to LF, horizontal
  whitespace collapsed and lines trimmed; paragraph breaks retained). When present,
  top-level `job_id` or `id` must be a valid upstream identifier matching the completed
  job; both must agree if supplied together. Missing/mismatched text or malformed/
  mismatched identity is an immutable failed result: the stored job is forgotten,
  existing content is preserved and a retry submits a new job. A transport failure
  fetching the artifact keeps the stored job pending until its age limit instead.
  An explicit `null` artifact container or `json` entry counts as no
  artifact (accepted when the check is disabled); other non-string values are rejected. Missing evidence fails with a retryable transcription error and preserves
  existing stored content. Older services without segment artifacts require an explicit
  nonpositive threshold opt-out; coverage checking cannot verify their output.
- `ARCHIVE_FREE_API_HOSTS` defaults to `localhost,127.0.0.1,::1,.ts.net`: comma-separated hosts (a
  leading dot includes subdomains) whose transcription and article-audio APIs cost nothing per
  request. Only these get automatic retries (see "Automatic retries"). Setting it replaces the
  default: add your own Voxhelm host, or leave out a host that forwards to a paid provider. An
  empty value turns these retries off.
- `ARCHIVE_ARTICLE_AUDIO_API_KEY` defaults to `ARCHIVE_TRANSCRIPTION_API_KEY`
- `ARCHIVE_ARTICLE_AUDIO_API_BASE` defaults to `ARCHIVE_TRANSCRIPTION_API_BASE`
- `ARCHIVE_ARTICLE_AUDIO_MODEL` defaults to `tts-1`
- `ARCHIVE_ARTICLE_AUDIO_VOICE` defaults to empty and lets Voxhelm choose its default voice
- `ARCHIVE_ARTICLE_AUDIO_LANGUAGE` defaults to empty
- `ARCHIVE_ARTICLE_AUDIO_POLL_SECONDS` defaults to `30`
- `ARCHIVE_ARTICLE_AUDIO_SCRIPT_MAX_CHARS` defaults to `5000` (matching the currently observed Voxhelm `synthesize` input limit)
- `ARCHIVE_ARTICLE_AUDIO_MAX_BYTES` defaults to `52428800` (50 MiB)
- `ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES` defaults to `17179869184` (16 GiB, the same ceiling as Voxhelm's
  staged uploads, so long recordings pass end to end); it bounds downloaded audio and video sources,
  extracted MP3 output and staged transcription uploads
- `ARCHIVE_MEDIA_TEMP_RESERVE_BYTES` defaults to `2147483648` (2 GiB): media work does not start unless
  the temporary directory keeps this much free space after its files (see "Long recordings")
- `ARCHIVE_MEDIA_TEMP_LOCK_PATH` defaults to the database path plus `.media-temp-space.lock`: the lock
  that admits one media step at a time across this Archive's workers (see "Long recordings")
- `ARCHIVE_FETCH_PRIVATE_HOSTS` is an optional comma-separated list of hostnames that page,
  summary-source, and media fetches may reach on private or loopback addresses; empty by default
- `ARCHIVE_MEDIA_EXTRACTION_FFMPEG_BIN` defaults to `ffmpeg`
- `ARCHIVE_MEDIA_YTDLP_JS_RUNTIMES` defaults to `node`
- `ARCHIVE_MEDIA_STORAGE_BACKEND` defaults to local filesystem storage; set to `storages.backends.s3.S3Storage` for MinIO/S3-compatible object storage
- `ARCHIVE_MEDIA_STORAGE_LOCATION` defaults to `archive-media` under the project root for local filesystem storage
- `ARCHIVE_MEDIA_STORAGE_BUCKET_NAME` MinIO/S3 bucket for archived media objects
- `ARCHIVE_MEDIA_STORAGE_ENDPOINT_URL` MinIO/S3 endpoint URL
- `ARCHIVE_MEDIA_STORAGE_REGION_NAME` optional MinIO/S3 region
- `ARCHIVE_MEDIA_STORAGE_ACCESS_KEY_ID` MinIO/S3 access key
- `ARCHIVE_MEDIA_STORAGE_SECRET_ACCESS_KEY` MinIO/S3 secret key
- `ARCHIVE_MEDIA_STORAGE_ADDRESSING_STYLE` defaults to `path` for MinIO-friendly bucket addressing

## Background processing

The metadata worker's `--timeout` (default 15 seconds) is one total fetch budget,
including DNS, connection, redirects and HTML body reads. A guarded downloader
subprocess is killed and reaped on expiry; public-address validation, DNS pinning
and the 1 MiB metadata window still apply. Parsing uses an incremental text decoder
for the charset of the HTTP header, or else the one the page declares itself (see "Generated
summary text"), and falls back to UTF-8 for unknown or unsupported charset
declarations, including UTF-16 or UTF-32 declarations on a response without a
byte order mark. Body media candidates are parsed within the same byte window.
Each page admits at most 10,000 JSON-LD values across its scripts, including nested
fields. Each script still has a depth limit of 32 (root depth 0). Malformed JSON,
decoder errors and scripts exceeding either limit are skipped as a whole without
using the remaining budget. Once the budget is exhausted, parsing skips later
JSON-LD scripts and keeps the usual HTML metadata fallbacks. ARD inline
media URLs are decoded once as JSON strings, then restricted to HTTP(S) using the
same relative-URL normalization as other media candidates. Malformed strings, including unpaired Unicode surrogate escapes, are skipped.
URL/candidate deduplication uses sets while preserving first-seen order. The same
URL may retain distinct candidate types or detection sources.
Normalized media references also need a usable HTTP(S) authority, checked through
urllib's parsed `hostname`/`port`: an empty host (`http://:80/a`), a non-numeric,
zero or out-of-range port, malformed or non-IPv6 bracketed hosts (including IPvFuture), IPv6 zone IDs,
whitespace or URL-delimiter characters in the host, and any C0 control or DEL inside
the reference (checked before urllib would silently drop tabs/newlines) drop only
that reference. Relative and protocol-relative references, explicit
valid ports, bracketed IPv6 literals and internationalized hostnames are kept, and
the remaining metadata (title, dates, other candidates) is unaffected.

Credential-bearing summary, transcription and article-audio requests only follow
redirects on the initial HTTP(S) origin (scheme, host and effective port).
Transcription and article-audio job/artifact URLs must match the configured API
origin, with no userinfo; relative paths and same-origin absolute URLs are supported.
External signed artifact URLs are refused: there is no external artifact download
path carrying API credentials. Public page fetching keeps its separate SSRF guard.

Metadata fetching also runs outside write transactions; fill-only enrichment and
classification use the current row after fetching, keeping operator overrides and
manual metadata. Classifier PATCH reads, checks override priority and publishes in
one SQLite IMMEDIATE transaction. An existing operator override returns 409 without
changing item fields, downstream eligibility or media references.

Summary/tag and transcript generation happens outside write transactions. Publication
re-reads the current item in a short SQLite IMMEDIATE transaction and keeps fields
whose value or generated ownership flag changed during generation. Completion and
summary refresh decisions use the retained current values, preserving manual edits.

Article-audio local fast paths (existing artifact, unsupported kind, or source not
ready) use the same current-state fence as synthesis results. Before normalizing
status or admitting a stored copy, they lock and refresh the row and compare its
source, text, summary state, job/artifact, audio state/error/poll time and processing
attempt with the observed generation. A superseded call refreshes its instance and
returns without a copy, synthesis or a health success event. If its attempt still holds
the step, it returns the step to the queue and drops a speech job made for edited text;
otherwise it writes nothing. This preserves newer holds, reclassification and replacement jobs. Copy publication also checks
that authority after downloading; a superseded upload is discarded through the
reservation/reference guards. Network and storage work remain outside this lock.

All app settings (local, production, and test) inherit SQLite `transaction_mode: "IMMEDIATE"`
and a five-second busy timeout from the base settings. Each outer `transaction.atomic()`
starts with `BEGIN IMMEDIATE`: writers queue for the lock before reading instead of failing
late when upgrading a deferred read transaction to a write. This serializes the capture
lookup and insert across connections, preventing simultaneous shares from inserting twice.
Lock waits exceeding five seconds still raise `database is locked`; callers may retry.
Ordinary autocommit reads remain reads; `ATOMIC_REQUESTS` is not enabled.

Public RSS and processing-health responses explicitly use `BEGIN DEFERRED` read
snapshots instead of acquiring the IMMEDIATE writer lock. Worker claims, upload
reservations, and media publication use short database
transactions; fetching, paid enrichment, and uploads run outside them. Worker claims
check which retries are due after SQLite grants the writer lock. After selecting
and locking the item, they record a fresh processing timestamp shared by all claimed
stages, so time spent waiting for the item does not age the new attempt. Management commands
do not wrap processing loops in transactions. Media cleanup deliberately holds a transaction
across each storage deletion to preserve its reference/reservation safety check. On S3 these
requests use the separate `archive_media_locked` storage alias: the same bucket with one attempt,
a 1-second connect and a 3-second read timeout. A single deletion against storage that hangs
normally ends before writers waiting for the lock give up. The timeouts apply per network operation,
not to the whole transaction, and `reconcile_archive_media_reservations --apply` makes several
requests in one. An object whose deletion failed this way stays protected or
orphaned for the recovery commands described under media cleanup. Uploads and downloads run outside
the lock and keep the usual timeouts. Database migrations and bulk admin
deletions can also hold the writer lock longer; schedule long maintenance accordingly. Keep
future explicit transactions short, since even read-only atomic blocks acquire the writer lock.

When a read snapshot owns the transaction and rollback fails, it attempts to
close the connection directly and propagates the original error. Autocommit is
restored after a successful rollback or commit.
See [Django's SQLite transaction documentation](https://docs.djangoproject.com/en/6.0/ref/databases/#transactions-behavior).

Metadata extraction plus transcription plus summary/tag generation runs in a separate worker process:

```bash
just manage run_metadata_worker --once
```

Worker progress identifies the item ID and enrichment pass, with per-stage status
and final counts. It omits saved URLs, titles (which can fall back to URLs), and
stored error text from command output. Metadata-fetch failure logs identify the
item and exception category without exception text or traceback, so URL credentials
and private query values are not copied into those logs. Inspect stored item errors
in the authenticated admin when investigating a failed stage; there is no raw-URL
progress/debug mode.

`--once` processes up to `--limit` available items, continuing past failed or stalled items.
It prints the processed count, then exits nonzero if any attempted item failed or stalled.
An empty pass or a pass whose attempts all succeed exits zero. Continuous mode keeps polling
and retains its existing retry behavior.

Worker numeric options (`--limit`, stage timeouts and `--stale-processing-after`)
accept integers from 1 through 2,147,483,647. Continuous mode requires `--interval`
in the same range; `--once` ignores the idle interval, including zero. The derived
stale-processing budget must also fit this portable timer range. Invalid options
raise a command error before signal handlers, recovery or claims change state.
SIGTERM/SIGINT finish the current step of the current item and exit without another
claim. The item's steps that have not begun go back to `pending`, so the restarted worker
continues at once. systemd also signals the download and conversion processes: a step they
interrupt counts as one failed attempt and is retried after the usual delay. Only a step that
itself outlasts the unit's stop timeout (90 seconds by default) is killed and waits for the
stale window (see "Stale processing"). The real
signal/subprocess regression uses synthetic file-backed SQLite and a controlled
summary barrier: `uv run pytest tests/test_worker_graceful_stop.py`.

A concurrently deleted claimed item is retired without an obsolete completion or
failure event. The worker continues with independent items; unpublished reserved
media are discarded through the existing reference guards. Retirement catches only
missing-item errors after verifying that the claimed row is gone; unrelated
orchestration/database errors retain their normal error handling.

Capture resolves the write database through the Item instance/router before
opening its transaction; deduplication and insertion use that same alias. Worker
stage locks, reads, saves and outcome events use the claimed Item's owning alias.
Claim and recovery queries use the Item write router. Runtime routing regressions
use an independent SQLite alias with default-database sentinel rows:
`uv run pytest tests/test_runtime_databases.py`.

Summary publication checks the original URL, kind/classification, source media,
title, source, author, notes, transcript and processing attempt under the row lock.
Transcription publication checks the source media (including archived object identity)
and attempt. Metadata publication checks the fetched URL and attempt. Changed inputs
retire the old result and requeue only the unchanged attempt; a newer claim or settled
stage is left intact. Superseded results emit no health success. Summary fields keep
their individual manual-edit protections. Summary/transcript no-work completion also
reloads and validates current source, output ownership and attempt before settling.
Metadata failures use current-row source/attempt checks and emit a failure event only
when accepted; a late old failure cannot downgrade newer work.

Extracted display metadata is truncated to a Unicode prefix using the Item model
limits: title 500 characters, source and author 255 each. This policy applies to
HTML and structured/provider metadata before publication. Existing nonempty manual
values remain unchanged. Media URLs/identities are never truncated by this policy.

Publication dates are optional hints. Candidates are tried in order: HTML
`article:published_time`, `og:published_time`, `date`, `pubdate`, then the first
JSON-LD `datePublished`/`dateCreated`/`uploadDate`. Each value is read as ISO
datetime, ISO date (default-timezone midnight), then RFC 2822. Impossible values
(`2026-02-31`, hour 25, an offset outside the UTC range) only disqualify that
candidate. If no candidate is valid, no date is recorded; title, media and other
metadata are still extracted.

Quote classification is intentionally external to Archive. Archive owns storage
and exposes the authenticated item PATCH API; Daybook/macOS runners decide when
to mark an item as `kind=quote`.

To rebuild the public SQLite FTS search index after a restore or manual SQLite repair:

```bash
just manage rebuild_search_index
```

Optional worker flags for the Milestone 6 slice:

- `--media-archive-timeout` (default 3600 s) gives each direct audio/video download one elapsed budget
  across connection setup, redirects, and streaming; it is also used for video-to-audio extraction work
- `--transcription-timeout` (default 1800 s) is the budget of one transcription pass; staging a large
  archived file gets at least its size at `ARCHIVE_TRANSCRIPTION_UPLOAD_MIN_BYTES_PER_SECOND`
- `--stale-processing-after` controls how old an in-flight `processing` lease must be before the worker
  re-queues it at startup and during normal runtime and also acts as the worker's hard cap for a single in-flight item;
  by default Archive uses the larger of 1 hour or 2x the combined per-item stage timeouts, counting the
  transcript stage at least as long as staging a file of `ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES` may take
  (defaults: 2 × (15 + 60 + 4096 + 3600 + 30) = 15602 s)

Direct media downloads run urllib in a small isolated subprocess, which is killed
and reaped when its elapsed budget runs out. Trickle responses cannot extend the
budget by resetting socket timeouts. A server that sends nothing for 60 seconds ends the
download earlier, so one silent server does not hold up the other items for the whole
budget. Failed or timed-out downloads remove their
temporary files before any storage upload. The helper sends one receipt after
response cleanup. A close failure produces a bounded error receipt and the parent
discards the staged download. Only HTTP/HTTPS sources and redirects
are accepted; the configured byte limit still applies. Video extraction has its
own timeout; the download budget does not include extraction or storage writes.
Full direct-media downloads require HTTP 200 without `Content-Range`, a nonempty
body and, when supplied, one valid nonnegative `Content-Length` matching the bytes
read through EOF. A declared length above the download's byte limit is refused
before opening the temporary output or reading the body. An audio address that
names a video file and answers with a video type (a video podcast) is likewise
left before its body, then requested as a video. The byte limit also
applies to the bytes actually read. Unrequested partial responses, ambiguous lengths
and premature EOF fail before extraction or storage upload. Previously archived objects remain
intact; the normal worker failure/backoff and re-queue procedure applies. Without
a declared length, a nonempty EOF within the byte limit is accepted; transport
checks cannot detect a server that sends a semantically incomplete media file.
Metadata fetching keeps its separate bounded-prefix contract and does not require
the complete representation or a matching full-body length. It accepts `text/html`,
`text/xml`, `application/xml`, and structured `+xml` media types such as XHTML, RSS
and Atom. Other types are refused before the body is read. A missing `Content-Type`
still defaults to `text/plain` and is refused. Both direct media and metadata
downloads require each staging write to report the complete chunk. A short
write fails the download, and the parent discards the temporary file.
YouTube page downloads have a separate disposable process whose elapsed budget
also covers retries and postprocessing. After 60 seconds without data, or a dropped
connection, yt-dlp resumes the download, up to five times. A fragment that stays
unavailable fails the download instead of leaving a gap in the audio.

Metadata extraction reads at most 1 MiB of a page and needs the closing `</head>` within that
window; the rest of the page is not read. Everything read within the window is parsed before
the limit is enforced, so pages with very large inline head scripts (YouTube watch pages close
`<head>` about 790 KB in) still yield their `og:` metadata.

Links to a post on X (`x.com` or `twitter.com`, `/<name>/status/<id>`) are not fetched themselves: since
December 2026 X answers them with an empty application page titled "X". Archive asks X's public oEmbed
service (`https://publish.x.com/oembed`, no login) for the author and the text instead, for the metadata, the
summary and article audio. The service shortens posts of more than about 280 characters. A post that is only
a picture or a link (such as a long article on X) gets its author as title but stays a `link`, without article
audio. A deleted or protected post fails with `HTTP 404`.
To repair a post that was archived as "X", clear its title, source, summaries and tags in the admin, save, and run
`Reprocess selected items`; stored texts are never replaced otherwise.

After a redirect, relative links in the page resolve against the final address, and the source name
falls back to the final host. Page fetches (metadata, summary and article-audio text) do not ask
for compression; if a server sends gzip anyway, it is unpacked, with the 1 MiB limit applied to
both the received and the unpacked bytes, and gzip damage or a cut-off found while reading that
much fails the fetch.
Other content encodings are not decoded.

Fetches of shared links and of the media URLs their pages announce (metadata, summary source,
transcription media, direct media downloads) only use `http`/`https`, ignore proxy environment
variables, follow at most five redirects, and only connect to public addresses. The hostname is
resolved once, every answer is checked, and the connection goes to the checked address, so a
redirect or a changing DNS answer cannot point the worker at loopback, private, CGNAT, or
link-local services. List a hostname in `ARCHIVE_FETCH_PRIVATE_HOSTS` when a source on the home
network must be archived; link-local addresses stay blocked. The summary, transcription, and
article-audio API endpoints configured through `ARCHIVE_*_API_BASE` are not affected.
When a redirect exceeds the hop limit or targets a non-HTTP(S) URL, the fetch
reports the original refusal even if its single attempt to close the response fails.
Addresses with spaces or non-ASCII characters are sent percent-encoded, and internationalized
hostnames in their `xn--` form, before the address checks run; list such a host in
`ARCHIVE_FETCH_PRIVATE_HOSTS` in the `xn--` form. The stored address keeps its spelling, and an
address with control characters stays refused.

Summary generation is asynchronous and does not block capture or immediate publication. Audio/video
transcription is also asynchronous and writes transcript text back onto the item when a transcribable media
source is available, preferring archived local audio first, then archived local video, and falling back to
direct remote media URLs within the sync API size limit. Oversized archived local audio now stages into
Voxhelm's batch upload path (`POST /v1/uploads` plus `POST /v1/jobs` with `input.kind=upload`) instead of
trying to chunk/transcode inside Archive. Archived `.opus` and `.aac` audio, which transcription APIs
refuse unless its stored content type is one they know (such as `audio/ogg`), and archived `.webm` audio,
which Voxhelm refuses, are converted to a temporary mono MP3 (64 kbit/s, at most 1 GiB) with `ffmpeg`
first; the size of that MP3 decides between both paths, and the archived file stays as it is.
When a server declares an audio file (by its suffix) as something other than audio, such as `.m4a` as
`video/mp4`, Archive stores and sends the audio type of the suffix. Items stored earlier keep their
type, and only the request to the transcription API carries the corrected one. The worker does not wait for that job: it stores the job id on the
item (`transcript_job_id`, with the job's source fingerprint and submission time), leaves the transcript step
`pending` with a `transcript_poll_at` time `ARCHIVE_TRANSCRIPTION_POLL_SECONDS` later, and moves on to other
items. A later pass makes one `GET /v1/jobs/<id>` request: a running job is polled again later, a failed job
fails the step and forgets the job, and a finished job is checked and stored. A stored job is never uploaded
again. Transient status or segment artifact read failures, including on immediate completion,
keep the job and retry until 24 hours after submission, as for a job still waiting in Voxhelm's
queue. A running job is given up `ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS` after its start
(2 hours, longer for long recordings, see `ARCHIVE_TRANSCRIPTION_JOB_MIN_BYTES_PER_SECOND`).
Pending reconciliation measures age and schedules the next poll after locking and refreshing
the item row. Because the job lives in the database, a worker restart or deploy picks the
polling up again. A job made for an older source
(the archived audio changed) is not resumed; the current audio is uploaded instead. Summaries generated while
the job runs are refreshed from the transcript once it arrives. Archive reads the job's segment
JSON, normalizes the artifact and result text once each for comparison, and requires nonempty
matching text before checking coverage. It rejects the transcript as incomplete when a stretch
of audio longer than `ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS`
(10 minutes) has no segment with a positive span. Archive sorts its interval list in place
and measures coverage across the union of overlapping spans. Zero-length segments carry no coverage
and an artifact with only zero-length segments fails admission. whisper.cpp splits long audio
across processors and ignores a worker thread that fails, so a job can succeed with whole parts
of the audio missing (item 408, a 3:09 h
podcast, kept text for only 44 % of its audio). The transcript step then fails with that error instead of
storing the partial text. Requeue it with `reprocess_items --only transcript`. When Voxhelm
supplies a measured `result.metadata.media_duration_seconds`, Archive checks the trailing gap
from the last covered time to that duration. The field must be a finite nonnegative number.
For older results without it, Archive checks from time zero through the last covered time.
Article items can
also submit a Voxhelm batch `synthesize` job once a summary exists; Archive prefers extracted article body
text as the TTS input when it can fetch it and falls back to stored summary/notes text otherwise. That fetch
currently reuses the summary-source extractor, so it still inherits the 1 MiB raw source download cap and
falls back to stored summary/notes text for oversized, blocked, or otherwise unreadable pages (summaries
use the first 1 MiB of an oversized page instead; article audio never reads a cut-off article). The final
script is capped by `ARCHIVE_ARTICLE_AUDIO_SCRIPT_MAX_CHARS`. New jobs require a positive
limit before Archive fetches the source page. Polling a saved job uses its job ID and
the configured credential independently of the script limit. The worker observes
the saved poll deadline even when another stage on the same item runs first.
New jobs require nonblank stored summary or notes text. The worker skips text
containing only whitespace, including Unicode whitespace, until usable text is
available. A due saved job can still be polled when those fields are blank.
When the script exceeds the cap, Archive builds only the trimmed prefix and applies the
word-boundary rule to it. Archive stores the private artifact reference and exposes the finished
audio through a public item-scoped proxy URL on the detail page. Podcast episodes with a direct
remote audio source are also archived asynchronously into the configured archive-media storage backend
and then served through a stable item-scoped Archive URL for playback and podcast enclosures.
Video items with a direct downloadable media URL (`.mp4`, `.m4v`, `.mov`, or `.webm`) are archived into the
same storage backend, then processed with `ffmpeg` to produce a stable local MP3 enclosure under
`/items/<id>/audio/`. YouTube page URLs (`youtube.com/watch`, `youtube.com/shorts`, `youtube.com/live`,
`youtube.com/embed`, and `youtu.be/<id>`) are also supported for this path via a bundled `yt-dlp`
downloader. Archive now ships `yt-dlp[default]` plus `bgutil-ytdlp-pot-provider` so modern YouTube bot-check
flows can resolve playable formats without requiring browser cookies in the common case, and it archives
YouTube pages as audio-first local enclosures instead of downloading a full local video file first. Vimeo and
other non-direct video pages are still unsupported. Nested FFmpeg calls with a timeout
reject diagnostics when the final drain and process wait reach or exceed their deadline.
Oversized archived uploaded video transcription is still deferred because Voxhelm's staged batch
input currently supports audio only.

### Automatic retries

A failed step is tried again after 5 minutes, 30 minutes and 2 hours, then it stays failed for
operator review:

- Metadata extraction, media archival and summaries always retry. An item shared with a title
  shows its metadata step as `complete` (with the error) in the meantime, but the page is still
  read again, for example to find its audio link.
- The refresh of generated summaries from a transcript that arrived later gets the same three
  retries. The old summaries stay visible meanwhile, and article audio that is still pending waits.
  After the last failure the step is `complete` with the old summaries and the error; use
  `reprocess_items --only summary --regenerate` to try again. Refreshes that failed before
  this retry existed are not picked up.
- Transcripts, and submissions of article audio, retry only if the API's host is listed in
  `ARCHIVE_FREE_API_HOSTS`. Any other service may charge for each request, so it gets one attempt and the
  step stays `failed` with its error. While a retry is scheduled the step is `pending`, shows the error, and
  `transcript_poll_at` or `article_audio_poll_at` holds the due time.
- Asking for the state of a submitted article-audio job is free and always retries; the job
  keeps running meanwhile. (A transcription job is polled until its maximum age, see above.)
- If the API's host is no longer listed as free when a retry comes due, the step fails instead.
- A job that Voxhelm itself reports as failed is not submitted again automatically.
- Article audio whose job is still queued or running 24 hours after Voxhelm created it (`created_at`
  in the job's status) fails with `Article audio job ... did not finish within 86400 s` and is not
  asked after again. Look at the job in Voxhelm first: as long as it is open there, Voxhelm answers
  a new request for the same text with the same job, and the step fails again right away. Once the
  job has finished or failed there, start the step again as described in
  [Re-queueing failed steps](#re-queueing-failed-steps); a finished job's audio is then used. A
  service that does not report `created_at` is asked without a limit.

When media is archived only on a later attempt, the transcript step is queued again if the item has
no transcript of that media yet: YouTube pages and audio over 25 MiB can only be transcribed from
the archived file. A transcript that already failed at a service that may charge is left alone. Items that failed
before these retries existed are not picked up: use `reprocess_items`, or for failed metadata the
admin action `Reprocess selected items`.

### Stale processing

The worker also persists when an item first entered `processing` and now re-queues stale `processing`
states during normal loop iterations instead of only recovering them on worker startup. The same stale
window is enforced against the currently running item, so a transcript or summary path that stops making
progress no longer strands the row in `processing` indefinitely. Startup uses the same age cutoff
and preserves fresh leases held by other workers. Each recovery pass resets at most
100 items. Legacy processing rows without a claim timestamp are recovered first,
followed by the oldest timestamps, with ties broken by primary key. The worker
rechecks each selected timestamp (including a missing timestamp) before resetting
the row. Continuous worker iterations drain larger backlogs, and `--once` recovers
one batch. Choose a stale window longer than legitimate per-item processing.
After a crash, recent timestamped work waits until that window expires.
To deliberately recover all abandoned work sooner, stop all workers first, then run
this from the repository root and restart them:

```bash
(cd src/django && uv run python manage.py shell -c \
  'from archive.work_queue import recover_processing_items; print(recover_processing_items())')
```

Never force recovery while a worker is active.

Operator note:

- the worker host must have `ffmpeg` installed for video-derived local audio extraction and for
  transcribing archived `.opus`, `.aac` and `.webm` audio
- the worker host must have at least one supported JavaScript runtime installed for `yt-dlp` YouTube page
  downloads; Archive defaults `ARCHIVE_MEDIA_YTDLP_JS_RUNTIMES=node`
- the transcription API base should point at Voxhelm's `/v1` root if you want oversized archived local audio
  to use the staged batch upload path
- `yt-dlp` changes frequently to keep up with YouTube; if page downloads start failing after a period of
  stability, refresh the app dependency set with a newer `yt-dlp` release and redeploy
- the worker's `--media-archive-timeout` gives each YouTube download one elapsed budget,
  including extraction, retries and FFmpeg postprocessing. Archive terminates and reaps
  the disposable downloader on expiry and refuses late success; partial files are never uploaded.
  `ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES` also limits the accepted audio output
- if healthy batch transcription or archival runs legitimately exceed the worker's stale-processing window,
  raise `--stale-processing-after` so runtime recovery does not reclaim them prematurely
- `just manage rebuild_search_index` rebuilds the SQLite FTS table from `archive_item` if search drift needs
  operator repair after a restore or manual database intervention
- deleting an `Item` now also deletes its archived `archive_media` objects after the DB transaction commits,
  while still preserving any object key that is referenced by another item
- `just manage cleanup_archive_media_orphans` reports unreferenced objects left behind in the configured
  `archive_media` storage backend; add `--delete` to remove them after reviewing the dry-run output
- Django admin now exposes the winning classification rule, stored classification evidence, a downstream-state
  normalization diagnostic, an operator-set podcast feed policy (`auto`, `include`, `exclude`), and a
  `Reprocess selected items` action that re-queues per-item enrichment without any bulk historical replay by
  default

## Re-queueing failed steps

`reprocess_items` re-queues one failed step for specific items so the running worker retries
it (or, with `--regenerate`, transcribes again or regenerates a complete generated summary). Unlike the admin `Reprocess selected items` action, it does not re-fetch metadata and
does not reset any other step (a failed transcript or pending article audio stays as it is):

```bash
just manage reprocess_items --ids 318 --only media_archive --dry-run
just manage reprocess_items --ids 152-176 --only summary --stagger 60 --hold-article-audio
just manage reprocess_items --ids 408 --only transcript --regenerate --dry-run
just manage reprocess_items --ids 111 --only summary --regenerate --dry-run
```

- `--ids` takes positive ids and inclusive ranges (`318 152-176`, commas also work),
  processed in sorted, deduplicated order. Each invocation allows at most 10,000 unique
  ids, including missing items; overlapping ranges count only once. Oversized ranges or
  cumulative selections fail before expansion of the offending range or database access.
  Split larger selections into separate invocations.
- `--only` is `summary`, `media_archive`, `transcript`, or `article_audio`. Only items whose
  step is `failed` are re-queued; every other item is reported as skipped with its current
  state. `transcript` also skips items without a transcribable media source.
  `media_archive` also skips items that have archived audio or no archivable source, and
  `article_audio` skips non-articles and items that already have generated audio. Items
  the worker is processing right now (any step `processing`) are skipped; run again later.
- `summary` and `media_archive` keep the step `failed` (the error stays visible until the
  worker clears it on claim), reset its retry counter to 0, and set its retry time: the same
  state the worker uses for its own scheduled retries, so the full 5 min / 30 min / 2 h backoff
  applies again if the retry fails. `article_audio` and `transcript` set the step back to
  `pending`.
- `transcript` and `article_audio` also forget any earlier Voxhelm job of the item, so the worker
  submits a new job instead of polling the old one, and start with the full number of retries.
- `--regenerate` (with `--only transcript`) also re-queues complete transcripts the archive
  generated itself, for example one that is missing parts of the audio. It clears the stored
  transcript, so the item shows none until the worker has transcribed it again (and none if
  that fails); one marked as outdated stays until the new one replaces it. Hand-entered transcripts
  are never touched. A new generated transcript also refreshes generated summaries and tags.
- `--regenerate` with `--only summary` also re-queues `complete` summaries, for example one
  whose refresh from a new transcript failed on every retry (the old summaries stay, with an
  error). The step is set to `pending` and the worker generates it again; the old summaries and
  tags remain until new ones succeed and only generated fields are replaced. Items whose summary fields
  were all entered by hand are skipped ("not generated by the archive"), as are items the
  worker would not regenerate (generated summaries but no transcript: "nothing to
  regenerate"). `--stagger` does not apply (pending summaries have no retry time); failed
  summaries are re-queued as without `--regenerate`.
- `--stagger SECONDS` spaces the retry times of consecutive re-queued items, so the worker
  does not send all of them to an upstream API at once. The first item is due immediately;
  with `--stagger 60`, 25 items are spread over 24 minutes. The worker claims items one at a
  time, and a retry that fails again falls back to the normal backoff. Not available for
  `article_audio`: the worker runs pending article audio whenever it processes the item for
  another step, so no due time can hold it back. Not available for `transcript` either: a
  re-queued transcript starts right away.
  Staggering must be nonnegative, and the entire prospective schedule for currently
  eligible items must fit the datetime range before any item is changed, including
  article-audio holds. Invalid schedules raise a command error, also in dry-run mode.
  Each item is still requeued with a conditional update; an item whose update no
  longer applies because its step left the expected state concurrently is skipped
  without consuming a stagger slot. A concurrent change that the conditional update
  still accepts (for example another plain requeue of the same failed step) is not
  detected: for `summary` and `media_archive` the requeue then overwrites that
  step's retry time and resets its retry count.
- A successful summary immediately starts paid article audio (text-to-speech) for articles
  whose article audio is `pending`, in the same worker pass. `--hold-article-audio` (with
  `--only summary`) marks that pending, not yet submitted article audio as `failed` with a
  "Held by reprocess_items" error instead; release it later with `--only article_audio`
  (or the admin action).
- `--dry-run` prints the same per-item lines without writing. Output contains item ids, step
  names, states, retry counts, and due times only, no titles, URLs, or error messages.

If a receipt write or flush fails, the command stops before starting the next item.
The error gives the mode, queued, held and skipped counts, and the last processed ID.
Apply changes commit per item in autocommit mode. When invoked within an outer
transaction, the reported changes depend on that transaction committing.

The command only changes database state; the worker must be running to pick the items up.
In production, ops-control's `just archive-reprocess` runs it on macmini.

## Processing health

`GET /api/health/` reports whether the background worker's processing steps are working, so a
monitor (Nyxmon on macmini polls `http://127.0.0.1:10041/api/health/`) can notice when one
silently stops succeeding. It needs no authentication and exposes only step names, counts and
timestamps: no item IDs, titles, URLs or error messages. Responses carry
`Cache-Control: no-store`. A request uses up to five data queries for step state, recent
event totals, active streak membership, the worker's heartbeat, and the items with a failed step.

```json
{
  "generated_at": "2026-11-01T12:00:00+00:00",
  "window_hours": 24,
  "worker": {
    "last_seen_at": "2026-11-01T11:59:21+00:00",
    "last_seen_age_seconds": 39
  },
  "steps": {
    "media_archive_youtube": {
      "successes": 1,
      "failures": 4,
      "last_success_at": "2026-10-28T09:12:03+00:00",
      "last_success_age_seconds": 355677,
      "last_failure_at": "2026-11-01T11:40:00+00:00",
      "failing_since": "2026-10-30T18:02:11+00:00",
      "failing_for_seconds": 151069,
      "failing_items": 2,
      "given_up_items": 1
    },
    "metadata": {"successes": 6, "failures": 0, "...": "..."},
    "media_archive_other": {"...": "..."},
    "transcript": {"...": "..."},
    "summary": {"...": "..."},
    "article_audio": {"...": "..."}
  }
}
```

`worker` says when the background worker last showed that it is running. It does so at most once
a minute: on every pass, idle ones included, and between the steps of an item. A single step may
take up to about 70 minutes (media archival, or staging the largest file for transcription), so
only an age of several hours means that the worker stands still. Both values are `null` until a
worker of this release has started.

The steps are `metadata` (metadata extraction), `media_archive_youtube` (audio downloaded from
a YouTube page through `yt-dlp`), `media_archive_other` (every other audio/video archival),
`transcript`, `summary` (summaries and tags) and `article_audio`. Every step is always present.
Snapshots query only supported steps, and the worker ignores outcomes for other identifiers.
Historical rows for obsolete steps stay subject to the existing retention policy.
The worker records one outcome per attempted run; skipped work (nothing to archive, an item
that already has a transcript) is not an attempt. Each retry is its own attempt, so one item
whose media archival keeps failing produces four failures (the first try plus three retries
over about two and a half hours).

Per step:

- `successes` / `failures`: attempts from `generated_at - window_hours` (24 hours)
  through `generated_at`, including both endpoints. Rising failures are the
  "errors are increasing" signal.
- `last_success_at` / `last_success_age_seconds`: the latest success, kept indefinitely; `null`
  if the step never succeeded since the health tables were created.
- `last_failure_at`: the latest failure, or `null`.
- `failing_since` / `failing_for_seconds`: the first failure after the latest success, cleared
  by the next success (`failing_for_seconds` is `0` then). This is the "nothing succeeds
  anymore" signal: it only grows while attempts keep failing, not when there is simply nothing
  to process, which matters for low-volume steps such as YouTube archival.
- `failing_items`: distinct items with a failed attempt since `failing_since`. Retries of one
  item count once, so a value of two or more points to a systemic problem rather than one
  broken source.
- `given_up_items`: items whose step is `failed` with no attempt left, although there still is
  something to do. A success of another item does not clear them, nothing retries them, and they
  stay until someone acts: re-queue the step ([Re-queueing failed steps](#re-queueing-failed-steps)),
  or, when the source is gone for good, choose `Accept failed steps of selected items` in the
  admin's item list. That marks the given-up steps complete without a result and keeps their
  error; `Reprocess selected items` starts them again. Article audio held with
  `--hold-article-audio` is not counted. Pages that refuse the fetcher or are PDF files end up here
  under `metadata`, which is normal.

An explicit `now` passed to `processing_health_snapshot` sets the event window and
the reference for age calculations. Latest timestamps and streak membership
reflect the current durable state in the read snapshot. All projections use a
single snapshot on the database routed for processing health writes. Callers
that record outcomes on an explicit database can pass the same `using` alias to
`processing_health_snapshot`.
The reference must be timezone-aware, with both ends of the elapsed 24-hour
window representable in UTC. Invalid references raise `ValueError` before any
snapshot queries run.

If recording an outcome fails, the worker attempts to log the failure. An exception
from that diagnostic still allows the item update to commit.

After each outcome commits, the worker prunes at most 100 events older than 30 days
on the same database, oldest timestamp first (then primary key). The retention
cutoff uses the clock at pruning time. Delayed outcomes retain their observation
timestamp and may expire as soon as they commit. A pruning failure
logs `Could not prune expired processing health events` and leaves the committed
outcome and streak state available. Repeated outcomes drain a retention backlog; expired events
may remain between passes, without contributing to the 24-hour totals. Separate
durable membership stores one row per
distinct item in each ongoing failure streak, so repeated retries cannot grow old event
history indefinitely or reduce `failing_items`. A success clears that step’s membership
and a new failure starts a fresh streak. The migration backfills existing active streaks
before pruning old events. Reversing the migration restores representative
failure events for compacted memberships, preserving distinct streak counts; old
retry attempt totals are not reconstructed. The per-step latest timestamps are not pruned.

The `0018` rollback pages membership and checks existing failure events in batches
of 200 on the selected database, creating only missing representatives at the
unchanged `failing_since`. It keeps the migration transaction atomic and does not
change other databases. Rollback restores membership counts, not deleted retry
history; restore a pre-upgrade backup if that exact history is required. These
historical migration corrections do not rerun migrations already recorded as
applied and require no repair of previously completed requeues or memberships.

State and current-streak membership follow nondecreasing observation timestamps. A delayed
older outcome remains in the retained attempt history but cannot reverse the current
projection or its membership. Success wins equal-timestamp ties, regardless of arrival order;
repeated failure observations at one timestamp count each distinct item once. Ordinary
observations are timestamped after acquiring the database write lock.
Health snapshots read all projection tables in one consistent SQLite read transaction;
concurrent WAL writers can continue, and each response reflects one complete database view.
Response construction happens after the read transaction. Snapshots use four SELECT queries
(states, recent attempt totals, the worker's heartbeat, items with a failed step), plus one grouped
membership count when any step is failing, independent of the number of failing steps.
When the migration creating these tables runs, it seeds
`media_archive_youtube.last_success_at` with the `shared_at` of the newest
item that has archived audio from a YouTube URL (the archival happened at or after that time),
so the YouTube age is meaningful right after the deploy instead of `null`.

Known gap: an item that exceeds the worker's stale-processing window is re-queued without a
recorded outcome, so a step that hangs instead of failing does not show up here.

## Classification And Feed Policy

Archive now uses a small shared deterministic classification and media-resolution module inside the existing
ingest and enrichment lifecycle.

Current first-slice behavior:

- source-specific adapters run first for strong URL semantics
- `https://castro.fm/episode/...` classifies as `podcast_episode`
- supported YouTube page URLs classify as `video`; adapter hosts are case-insensitive and accept
  the scheme's default port (`http:80`, `https:443`). Userinfo, nondefault ports, trailing dots,
  and suffix lookalikes do not identify an adapter
- generic metadata extraction still parses OG, Twitter, JSON-LD, and HTML title fields. The HTML title
  is the first nonblank `<title>` outside embedded SVG; JSON-LD names of organizations, websites and
  persons are not used as titles, and an address given as author is skipped
- media references found in a page are only kept when they resolve to an `http`/`https` URL;
  `javascript:`, `data:`, `file:` and other schemes are dropped before they can be stored or linked
- media hints are normalized before one is chosen, in the usual priority order (OG/Twitter, then
  JSON-LD, then HTML elements; within a JSON-LD record `contentUrl`, `embedUrl`, `associatedMedia`,
  then a media-looking `url`), so a refused hint falls through to the next admitted one instead of
  hiding it. When one of these JSON-LD media fields is a list, only its first admitted address
  with an audio suffix counts. JSON-LD text with unpaired Unicode surrogate escapes is skipped. Repeated OG and Twitter media properties use the first admissible
  value in document order within each property's priority. Text metadata still uses the first nonempty value per property.
- when JSON-LD and body audio candidates supply no audio URL, an admitted `og:audio` or
  `og:audio:url` supplies explicit audio evidence even without a filename suffix, unless it points
  back at the page itself, has an `.html`/`.htm` path, or `og:audio:type` is not audio or is the
  Facebook bridge type (`audio/vnd.facebook.bridge`, used by WDR/ARD pages). Generic media hints
  still need an audio suffix for this fallback. Downloads still validate the media response: a
  text, HTML, XML or JSON response (such as a login or error page sent with status 200) is refused
  even under an `.mp3` address, while a missing or malformed `Content-Type` is accepted.
  `audio/mp3` and `audio/x-mp3` count as `audio/mpeg`. When a redirect ends at an address without
  a media suffix and the type is `application/octet-stream` or `binary/octet-stream`, the suffix
  of the requested address decides.
- generic page-media extraction now also parses HTML `<audio>` / `<source>` and `<video>` / `<source>`
  (a `<source>` belongs to the innermost open `<audio>`/`<video>`; a close tag ends the innermost open
  element of its own tag, even out of order, and an unmatched close tag is ignored in constant time)
- WDR/ARD mediathek pages embed the real enclosure in an inline (non-JSON-LD) script as
  `mediaResource.dflt.audioURL` while their `og:audio` deceptively points back at the HTML page;
  extraction now mines that media-object payload so a shared WDR/ARD episode page yields a real
  audio enclosure (and thus podcast-feed eligibility) instead of only a title
- generic pages with a real `<article>` container now get an `article` kind hint even when upstream OG tags
  only advertise the page as a generic `website`
- the winning semantic classification is still stored in `Item.kind`
- Archive also stores `classification_rule` and `classification_evidence` for admin/debugging

Media-resolution policy in this slice:

- direct audio candidates are preferred for archival when available; an explicit HTTP(S) `audio_url`
  is authoritative even without a file suffix (for example `/download?id=123`)
- select the first semantically usable video candidate, skipping weak discoveries that would hide a
  later supported page or direct source; weak HTML video remains usable for an already-video item
  only when no stronger video source exists
- cached candidates and metadata signals are reused only when their recorded `original_url`,
  `audio_url`, and `media_url` all match the current inputs (after trimming). Source edits discard
  old discoveries; current explicit sources and fresh metadata remain available. Legacy evidence
  without a complete source identity must be rediscovered by metadata enrichment
- supported page-video / direct-video candidates are only treated as semantic `video` signals when the URL
  itself is video-shaped (`media_url`, `original_url`, YouTube page adapter, etc.); an incidental embedded
  HTML `<video>` on an article page is not enough on its own
- otherwise supported video candidates are used and Archive extracts a stable local MP3 enclosure, but weak
  embedded HTML `<video>` candidates are ignored for non-`video` items so article-audio can still win on
  long-form written pages
- restored candidates require string URLs (at most 8192 characters), known candidate types
  (at most 16 characters) and supported provenance (at most 64 characters). Corrupt fields,
  unsupported combinations and invalid HTTP(S) authorities are skipped independently. Page-video
  evidence must name a supported page, and explicit/input provenance must match its recorded input.
  Typed discovered audio may use extensionless endpoints. Malformed original/current/cached
  URLs contribute no source evidence; one corrupt candidate cannot hide independent valid media
  or prevent preservation of an explicit kind override
- Castro episode pages rely on generic HTML audio discovery unless a future Castro-specific extractor becomes
  necessary

Podcast feed policy is separate from `kind`.

Current automatic policy:

- source-derived archived audio is podcast-feed eligible when the item is public, published, titled, and has
  a non-blank short summary
- generated article audio may also be podcast-feed eligible, but only for article items whose summary content
  looks substantial and coherent rather than like a short note or mixed-topic link dump.
  The list heuristic counts numbered Markdown markers such as `1.` and `1)` followed by
  a space or tab at the start of a line. Periods in those markers do not count as sentence endings.
- if both source-derived archived audio and generated article audio exist, the source-derived archived audio
  wins for the feed enclosure

Both RSS feeds keep exact 50-item archive pages ordered by newest `published_at`, then highest
id. Migration `0023` adds a partial publication-time/id index for public rows with a
non-null publication time, matching Django's SQLite boolean predicate. On the supported
SQLite backend this avoids a temporary ordering sort for the general feed's page selection;
blank-title and podcast policy filters still apply. Exact counts and Python policy scans
still visit eligible/candidate history; the index does not make those constant-time.
Apply migrations before starting the updated app. The index can be rolled back without
changing item content or eligibility. The populated upgrade/rollback test in
`tests/test_historical_migrations.py` checks actual feed SQL, tie order, filtering and
SQLite VM work with 1,000 and 10,000 historical rows.

Podcast feed selection applies public/published, basic title/summary/audio and operator-exclude
filters in SQL, then streams policy fields in batches of 100 to preserve Python whitespace and
generated-summary eligibility rules. It retains the exact eligible count and the requested
page's policy inputs and decisions. It loads full items for that page in the same read
snapshot and uses those decisions to render enclosure metadata. If policy inputs change
within the current transaction, hydration re-evaluates the changed row.
Notes and transcripts are excluded from the scan;
summary text remains necessary for generated-audio policy. Counting still scans candidate history,
but memory no longer grows with that history and no eligible history is truncated.

Each general/podcast RSS response uses one SQLite read snapshot from the first
count/policy query through page selection, hydration, enclosure metadata and complete
XML rendering. It shares the processing-health snapshot scope: an existing transaction
keeps ownership of its lifecycle, otherwise a deferred read transaction is committed
or rolled back and autocommit restored before returning the buffered response. A commit
failure also triggers rollback. If rollback or restoring autocommit fails, the connection closes
so Django can reconnect on the next request and the initiating error still propagates. Feed
rendering performs no remote fetch or audio generation. Concurrent WAL writers can
commit while a response reads its original generation; publication, unpublication and
summary/policy edits appear in the next response's snapshot. A response already being
built can still contain an item unpublished meanwhile. Different page requests remain
a live view and can shift after edits. The exact podcast policy scan can prolong the
read snapshot (and WAL retention); the index does not eliminate that history scan.
With rollback journaling, writers may wait for the response's read transaction to end.
`uv run pytest tests/test_feed_snapshots.py` interleaves real independent WAL-connection
commits and checks response bytes, counts, navigation and transaction cleanup after
query/render failures.

Operator workflow in Django admin:

- inspect `kind`, `classification_rule`, and `classification_evidence`
- inspect the stored classification engine version, selected media, podcast-feed diagnostic, and whether the
  stored decision looks stale relative to the current engine
- inspect the downstream-state diagnostic before using replay normalization
- override podcast feed policy with `auto`, `include`, or `exclude`
- manually override `kind` when automatic classification is wrong; supported values include `quote` for daybook/weeknote quote items
- use `Reprocess selected items` to re-queue one or more items for a fresh enrichment pass.
  The action requires the Item change permission. Staff with view-only access can still browse items.

Admin change forms carry a signed fingerprint of the loaded item's persisted state.
If a worker or another editor changes that state before submission, the save is refused
and submitted values remain displayed. Copy the edits, reload the item, review the current
content, and reapply the intended changes. Only the times of the next transcript and
article-audio status requests are left out, so an edit can be saved while a job is running;
a request in progress, a result or a failure still counts as a change. Resubmitting the
conflict page does not bypass this check or turn stale generated text into an operator
override. New items and fresh manual overrides retain their existing behavior. Validation
and save share the admin POST transaction and SQLite's configured IMMEDIATE write reservation.

Reprocessing reads selected IDs in ascending order in pages of up to 200, bounded
by the highest matching ID at the start of the action. Each page finishes reading
before any row write begins. Reprocessing loads the current full row under a short
write reservation before classification and status changes. The action counts rows with
an active processing stage separately. Retry after the worker finishes or use explicit
stale recovery.
If a selected row disappears before the reload, reprocessing continues and reports
the disappeared item separately from items with active processing.
Only names retired from the current row are queued for reference-aware storage cleanup
after commit; external storage work stays outside the mutation transaction.
Regression tests in `tests/test_admin_mutations.py` use synthetic content and independent
connections to temporary SQLite files in both rollback-journal and WAL modes:
`uv run pytest tests/test_admin_mutations.py`.

Reprocessing an article whose audio failed submits a new synthesis job. To regenerate article audio
that is complete, first clear the stored article-audio state, including the artifact
and job reference, then reprocess the item. Reprocessing clears stale archived source media when the current
classification/media-resolution policy no longer supports that stored enclosure, so a previously misclassified
embedded-video page can move back onto the article-audio path without manual database edits. Because this
first pass uses only currently stored fields, an item that depends on fresh metadata hints can briefly fall
back to a generic `link` classification until the next metadata enrichment pass completes.

Historical replay workflow:

Replay diagnostics identify items by ID and HTTP(S) origin only. Credentials, paths,
queries and fragments are redacted, including selected-media changes. Use the item
ID in the authenticated editor to inspect the original stored URL. Malformed legacy
URLs are treated as unknown classification sources, preserving valid independent media and
explicit kind overrides. A `--host` selector that cannot parse a damaged authority still
fails with a fixed item-ID diagnostic, without raw parser details.

Selection captures an initial maximum matching ID and streams only IDs and URLs
up to that horizon in bounded batches, in ID order. Captures inserted after that
horizon belong to the next invocation, so a busy archive cannot extend a run forever.
Each item is re-read under a transaction/row lock before deciding and applying classification
and normalization, so edits and completed worker results since selection are used.
Dry runs and applies skip a selected row if its current classification engine version
exceeds the running version. The receipt says `SKIPPED ...: newer classification engine
version` and the summary includes it in `skipped`. Its classification and downstream
state are preserved, including when `--normalize-downstream` is requested.
Mutable host/rule/empty-evidence/engine-version selectors are rechecked on that current
row under the apply-mode lock before normalization. Rows that left the requested scope
are reported as `SKIPPED ...: selector changed` and counted separately as `skipped`, never
as inspected or changed. If a row disappears between selection and the current-row
read, the command reports `SKIPPED ...: item deleted before recheck` and includes it in
the `skipped` count, even when every selected row disappears. Each selected row uses
one `--limit` slot, including skipped rows.
Each selection batch is fully fetched before processing,
so no live selection cursor pins a stale SQLite snapshot. Apply requires autocommit before
the scan and emits each row's output after its write transaction commits. If selection,
classification, or a database operation fails, apply stops with a nonzero exit and a
`Partial apply` diagnostic in the error (`CommandError` for embedded callers). It names
the failing item when known and reports the inspected, changed, unchanged and skipped
counts through the last completed row. Earlier writes stay committed. Callers embedding
the command should invoke apply after their transaction ends. Dry runs also work inside a
transaction and use current rows without opening a write transaction. The report escapes
non-printable characters in kind and rule values and caps each displayed value at 160
characters. This display limit leaves stored values and classification comparisons intact.
The command does not delete stored media.

- use `just manage reclassify_items --item-id <id>` for a dry-run replay of one or more items
- use selectors such as `--host <host>`, `--rule <rule>`, `--empty-rule`, `--empty-evidence`, or
  `--stale-only` to narrow a historical replay pass. Every explicit `--host` must be
  nonblank after trimming whitespace. Hostnames match across ports. DNS names match
  case-insensitively across Unicode and ASCII IDNA spellings and with or without
  one trailing root dot. Invalid selectors are rejected before scanning items.
  A stored hostname that the IDNA codec rejects never matches a DNS selector.
  Use a hostname without a port,
  or a bracketed IPv6 address such as `--host '[2001:db8::1]'`.
- use `--limit N` for a strictly positive cap after filtering; zero/negative values
  fail before selection or mutation. Omitting the limit inspects all matches.
- add `--apply` to persist `kind`, `classification_rule`, `classification_evidence`, and the stored engine
  version for the selected items. Apply commits one item at a time. If a report write
  or flush fails, the command stops before starting another item and reports the
  inspected, changed, unchanged and skipped counts, including the item whose receipt
  failed if its outcome was already settled. Dry-run counts describe proposed changes.
- add `--normalize-downstream` to preview or explicitly apply cheap downstream status cleanup after replay;
  this clears stale unsupported/materialized transcript, media-archive, and article-audio state without
  queuing new worker work
- after the embedded-HTML-video policy change in this slice, start with a dry-run such as
  `just manage reclassify_items --rule media_candidate_video` to find older items that may have been promoted
  to `video` only because a generic page exposed a weak `html_video` candidate
- replay apply mode does not queue metadata, media archival, transcript, summary, or article-audio work;
  explicit reprocessing remains a separate operator step
- if an item becomes newly eligible for archival/transcript/article-audio after replay, use explicit
  reprocessing to let the normal lifecycle queue that work; normalization intentionally does not set new
  pending states on its own

Migration note:

- the Milestone 6 schema migrations re-queue existing eligible podcast/audio items, and later eligible
  direct-video items, by setting `media_archive_status` back to `pending` when they do not have a stable
  local audio copy yet

Workers skip items with any processing stage. A stage that becomes pending or
eligible during a pass is acquired in a short database transaction before work
starts. A pass may hand off between stages; it never resumes another pass's
processing stage. Age-based recovery requeues abandoned stages. A processing-timeout handler only
requeues stages matching its own captured processing timestamp, preserving a later
worker after handoff.

Source-media publication checks the captured source URL, media candidates,
classification, processing attempt and existing media references in its durable
transaction. A superseded result is discarded through the reference-safe cleanup
path. Synthesis submission/poll results similarly check the observed job, source,
classification and script fields before changing job/artifact/poll state. Stale
results are no-ops and preserve newer operator decisions and scheduling.

The synthetic restart journey (`uv run pytest tests/test_worker_restart_journey.py`)
hard-kills a subprocess after claim and before media publication, then opens the
temporary SQLite database in new workers. File barriers and a controlled clock
verify fresh-lease preservation, one-time recovery, rejection of a delayed
superseded result, and preservation of media still referenced by another item.
Killed uploads (before and after their object exists) remain reserved while their
attempt is current, and `reconcile_archive_media_reservations --apply` releases them
only after recovery retired that attempt. The fake upstream uses only temporary
storage; no network or archive data is used.

## Media publication and orphan recovery

When an item admin edit changes the source selected for archival (through the original URL,
kind, audio URL or media URL),
the item drops the old archived media and resets its archival retry state.
The replacement queues immediately if it is archivable. Manual notes are
preserved. Late worker results for the previous source are discarded and
retired objects are checked for remaining references after the edit commits.
Edits that leave the selected source unchanged preserve completed archived media.

If such an edit changes one of the three URLs, a generated transcript no longer belongs to the
item's audio. It is marked (`transcript_outdated`, shown and filterable in the admin; the item page
says so too) and transcribed again once the new source is archived. The old text stays until the new
one replaces it, which then refreshes generated summaries and tags as after any new transcript;
existing article audio is not made again. If the transcription fails for good, the step is `failed`
and the old, marked text stays; start it again with `reprocess_items --only transcript` or
`Reprocess selected items`. If archiving the new source failed, start that step first (`--only
media_archive`). While the mark is set, no summary is written from the old text. A transcript
entered by hand is never marked or replaced, and entering one removes the mark. The new transcript
is requested only from a host listed in `ARCHIVE_FREE_API_HOSTS`, also when the step is started
again by hand; otherwise the step is `failed` with that reason. Sources exchanged before this
release are not picked up: use `reprocess_items --only transcript --regenerate`.

The metadata step may succeed only at a later attempt and then name an audio address other than the
shared link itself, which the other steps have used meanwhile. If the link's own audio is archived
by then, it stays and the other address is not stored. If only a transcript was made from it, the
new address is archived and the transcript marked and replaced as above.

Browsers submit line breaks in text areas as CRLF. The form stores them as LF and does not take the
difference for an edit, so saving an item leaves its multi-line generated texts marked as generated.

Video-to-MP3 extraction passes the archive byte ceiling to FFmpeg (`-fs`) and
checks the output during execution and before upload. Output at or above the
ceiling is refused, since FFmpeg can report success when the size option stops
encoding early (and can overshoot by an encoded packet). Each stdout/stderr
stream has a separate 1 MiB total diagnostic budget; neither stream's raw text
is retained. Exceeding either budget stops extraction with a fixed private-safe
error. Failed extraction uploads neither source video nor audio, removes its
owned temporary files, and preserves existing archived media for retry.

FFmpeg and yt-dlp run in owned POSIX sessions. Media command supervision requires
a finite positive timeout and rejects invalid budgets before preparing stdin
or launching the command. Every return path after launch, including a
successful wrapper exit, retires the process group with TERM followed after at
most 0.2 seconds by KILL, and reaps the direct child with a bounded one-second
wait before temporary-directory cleanup. Exit observation does not reap the
leader: its PID reserves the process-group identity through the final signal,
preventing signals from reaching a recycled group. This uses POSIX `waitid` with
`WNOWAIT`, or process `kqueue` events on macOS Python versions without `waitid`.
Wrappers and their children must remain in that session; deliberately
detached processes are not supported. Cleanup escalation can add up to 0.2 seconds
plus up to one second for reaping to the execution deadline; that retirement time
does not turn a command that exited before its deadline into a timeout. Both commands discard
diagnostic text under the same stream budgets. Inside a video-page download, yt-dlp runs
FFmpeg/ffprobe itself for audio conversion and fixups and would buffer their
whole stdout/stderr in memory; the download child replaces that capture with one
that reads each stream under its own 1 MiB budget and, past it, kills the command
and fails the download (persisted as `Video page download failed`). YouTube download failures remain
retryable under the existing media retry policy and do not replace previously
archived media.
The download child attempts to kill and reap a failed nested FFmpeg command and
closes each pipe independently. The cleanup reap uses at most one second of the
remaining command budget, with the outer process-group deadline as a backstop.
A diagnostic limit, timeout or cancellation remains the primary failure. Cleanup
failures add fixed notes to it.

An interruption or error during TERM/grace still attempts KILL and the bounded
reap. Both diagnostic streams are closed independently, including when another
cleanup action is interrupted. Cleanup failures retain the original execution
error or cancellation, adding only a fixed cleanup-failure note; without a prior
error they report a fixed cleanup error or propagate the cleanup cancellation.
A cancellation during cleanup (such as the worker's stall alarm) also propagates
after an ordinary execution error, which then carries the cleanup-failure note,
and it replaces an earlier ordinary cleanup error. An interruption between exit
observation and retirement still retires and reaps the group during cleanup.
If retirement after an observed exit fails before the leader is reaped, cleanup
retries the full TERM/grace/KILL/reap sequence once more, which can add another
1.2 seconds; the leader is still unreaped then, so the group identity is still owned.
Failed cleanup cannot guarantee that every owned process has exited.
On macOS, signalling a group whose only remaining member is the unreaped leader
reports EPERM rather than ESRCH; retirement treats that as an already-empty
group there, while EPERM remains a cleanup error on Linux.

Invariant: an archive media object is deleted only after it has been verified,
in its own durable database transaction, that no committed item references it.
All deletions (replacement, item deletion, stale-media clearing, failed-upload
discard and orphan cleanup) go through that single check; whenever the check
cannot run or is in doubt, the object is kept and left for a later sweep.

Media replacements use fresh object namespaces. Existing audio/video and database
references survive failed uploads and failed database publication. Bounded audio
uploads fail if the staging file ends before the admitted size, even when an
uploader reads a part only once (as multipart uploads do). The uploader's
end-relative seeks and reads use that same size if the staging file grows.
Publication uses
a durable database transaction and cannot be nested inside an application
transaction. Superseded objects are deleted only after commit. A failure that
surfaces during or after the commit (for example the worker's processing alarm)
never deletes the new objects when their references were committed; at worst the
superseded objects stay behind as ordinary orphans. Item-deletion cleanup emits a
warning without backend details when logging is available. The committed deletion
and later commit callbacks survive both storage and logging failures.
The same callback guarantee applies to stale source-media cleanup after
reprocessing changes an item's kind: the committed classification and cleared media
references remain authoritative, callers report success, and later callbacks still run.
Cleanup logs use a fixed category without keys, URLs or exception details; referenced
objects remain protected. Retained objects can be reclaimed with the orphan sweep.

A `PendingArchiveMediaUpload` reservation commits before each storage write and
protects its namespace. Publication removes the reservation in the same transaction
that commits the item references, so an uploaded object is always either reserved
or referenced. Storage backends must return the saved key as a direct child of the
reserved prefix (a different file name there, such as Django's available-name
suffix, is fine). A key that is nested, relocated, untrimmed, contains traversal
or separator characters, or is not a string is refused before publication: the
upload fails like any storage error, the object inside the reserved prefix and the
reservation are discarded, and the key outside it is never deleted directly, since
it may name another upload's object; the orphan sweep reclaims it if unprotected.
The storage-key refusal is still reported if its warning cannot be logged, and an
archival failure is recorded on the item even if logging it fails.
Orphan cleanup spools the complete object inventory to temporary disk
storage before deleting anything, streams database references in bounded batches using
the same whitespace normalization as other media paths, then processes sorted unique
candidates. References are scanned once rather than once per object batch. Temporary
disk use grows with the inventory; Python candidate memory stays bounded. An incomplete
listing aborts without deletion. Storage traversal uses an explicit stack for deep trees and rejects empty, dot, parent, separator-containing or NUL child names
with a bounded diagnostic; an unavailable child subtree also aborts before deletion.
Summary reference counts include distinct nonblank paths across all three media fields,
even when their objects are missing. Orphan cleanup treats this listing only as candidates:
for each candidate it checks the reservation first and the item references second,
inside one transaction, and deletes only when both are absent. Both modes read
the reference inventory from the Item writer. Delete mode uses that same database
for the final checks and refuses to start if upload reservations have a different
writer. `--min-age-seconds`
adds an age grace (default 3600); negative values are rejected before any work,
and zero explicitly disables age grace while retaining reservations and reference
checks. With grace enabled, unknown or unusable modification times (including naive
timestamps) defer the candidate and the sweep continues. The summary reports
`age_unknown` and `too_young` counts. A nonzero `age_unknown` also emits a fixed
diagnostic and suppresses the success banner. Objects exactly at the age cutoff
are eligible. Dry-run lists snapshot candidates without checking age or deleting
anything. Delete mode may skip candidates that are reserved or have become referenced.
Expected filesystem
(`OSError`) and S3 SDK deletion failures retain the failed candidate and continue with
independent candidates. The final summary includes `failed=<count>`; any such failure
suppresses the success banner and raises a command error (CLI exit status 1), even if
other objects were deleted. Diagnostics identify the candidate's ordinal in the sorted
report with `storage_delete_failed`, without backend exception details. Retry the same
command after the backend recovers: final reservation/reference checks run again and
already removed objects are absent from the new inventory. Inventory, database and
unexpected programming failures still abort; an incomplete listing never authorizes
deletion. If a receipt cannot be written or flushed, or the sweep aborts after a
deletion or a storage failure, the command error includes `deleted` and `failed`
totals without object names or backend details. `deleted` counts successful storage
deletion calls even if a later database or output operation fails. Cleanup can run
while workers are archiving. Apply database migrations before running updated
workers or cleanup.

After an unclean worker crash, or when discarding a failed upload could not be
verified, reservations deliberately remain and keep their objects protected. Each
reservation records its owner item and processing attempt (the item's
`processing_started_at` at upload, the value every media publication fence
compares). Once the item's current attempt differs (stale recovery, settlement,
a new claim) or the item is gone, that upload can never be published, even if its
process is still running, so the reservation is provably retired:

```bash
just manage reconcile_archive_media_reservations          # dry-run report
just manage reconcile_archive_media_reservations --apply  # release retired ones
```

Dry-run lists retired prefixes with their owner item and the objects that would be
deleted. Dry-run holds no write locks during storage inventory. The report is
advisory and concurrent changes can affect its results. Apply rechecks the owner
attempt under the row lock, deletes unreferenced objects under the prefix and
releases the reservation in one durable transaction. Referenced objects are kept.
References are compared after whitespace trimming, the same normalization reads and
orphan inventory use. Reservations of a still-current attempt stay protected,
whatever their age. On an expected filesystem/S3 deletion failure, the reservation
keeps protecting what remains. The command reports `storage_delete_failed` without
backend details and exits nonzero. The summary includes completed deletes from
those reservations in `deleted`.
If the database fails during reservation release or after some objects were
deleted, apply keeps the confirmed object deletes in `deleted` and tries to
read the reservation again on the writer outside the transaction. Confirmed
absence is reported as `reservation_release_confirmed_absent` and counts as a
release. A retained or unverified reservation is reported as
`reservation_release_failed` without database details, counts in `failed` and
makes the command exit nonzero after processing the other reservations. Retry
a confirmed retained reservation after the database recovers. When the read
could not verify the state, inspect the reservation before retrying.
If a report write or flush fails, reconciliation stops before
starting another reservation. The command error reports the mode and the
confirmed releases and object deletes so far.
If a listed subtree disappears, the backend returns an invalid child name, or the
filesystem/S3 listing itself fails, the command reports `storage_listing_failed` without backend details and leaves the
affected reservation and its objects protected. Both dry-run and apply continue with
other reservations, count the listing failure in `failed` and exit nonzero.
Rerun the command after the listing or deletion issue is resolved.
Prefixes holding more than 16 objects or more than 64 directories (including
the prefix itself and empty directories) are reported as `OVERSIZED` and left
for manual recovery. The command checks cumulative directory and file counts
before validating or sorting the names in each listing. It continues with other
reservations when a prefix exceeds either limit.
Apply prints its summary and exits nonzero if any prefix is oversized, with a
manual recovery message. Dry-run reports oversized prefixes without changing its
exit status.
Reservations without a recorded owner
attempt (rows created before this change, or uploads by unclaimed direct callers)
are reported as `unowned` and never released automatically: stop the affected
worker and confirm no upload/publication is active before removing such a
reservation in the Django shell, then rerun orphan cleanup. Do not expire
reservations solely by age. Direct callers of `archive_item_audio` receive staged,
reserved objects and must either publish them (releasing the reservations in the
publishing transaction) or discard them with
`delete_unreferenced_archive_media_paths(..., owns_reservation=True)`. The worker
service handles this lifecycle automatically. If a deletion batch fails after
storage has acknowledged a delete, `ArchiveMediaDeletionError.deleted_paths`
contains the acknowledged paths in order and the exception chains the original
failure. The receipt includes deletes acknowledged before a receipt callback or
database commit failed. Inspect any remaining reservation with the recovery
procedure above before retrying cleanup. Apply migration `0021` before running
updated workers.

Generated summary output must be a JSON object with nonempty string
`short_summary` and `long_summary` values and an array of nonempty string tags.
Malformed values fail generation instead of publishing stringified JSON values;
existing summaries remain intact and the normal retry policy applies. Valid tags
retain whitespace normalization, lowercasing, deduplication and the eight-tag cap.

Failure bookkeeping reloads and locks the current row before writing stage status,
retry counters or polling state. A newer result, source/classification edit, job or
processing pass supersedes the old failure; its diagnostic remains in worker logs.
Claimed failures require an exact processing timestamp match, including after a
newer pass has settled. Unclaimed calls for the same unchanged source serialize
retry increments from the current row. Superseded failures return success, record no
error or retry and do not update processing-health counters. If the attempt still holds the
step and only its inputs changed, for example because the item was edited meanwhile, the
step goes back to `pending` and runs again with the new input; the same applies to
superseded media and article-audio results, and to steps that had nothing to do. A transcript
step left without anything to transcribe is `complete` instead. A speech job whose status request
overlaps an edit of the text is dropped, so the next run submits the new text; after an edit
between two status requests the job is kept. At a service that may charge, a failed
transcription or speech submission stays the one attempt if the edit left its audio or text
unchanged.

Authenticated create/PATCH endpoints return the normal `400 Invalid JSON` response
when decoding exhausts Python's nesting limit, without echoing request bodies.
RSS item text and attributes replace XML 1.0-forbidden code points with U+FFFD at
serialization. Valid Unicode and escaped entities retain their text; stored item
content is unchanged in both general and podcast feeds.

## Upstream API response limits

Upstream JSON ambiguity fails through the normal invalid-JSON stage error before
job identity, state or result admission; stored job IDs and previous artifacts
remain intact. The rule also covers summary envelopes/generated summary JSON,
sync transcripts, upload responses and segment evidence. JSON-LD uses the same
recursive duplicate-member refusal per script blob: all evidence from an
ambiguous blob is ignored, while independent valid JSON-LD and HTML metadata
remain available. Existing JSON-LD depth/node limits still apply.

An upstream response that nests arrays/objects more than 256 levels deep (counting
the root) fails through the same invalid-JSON stage error, even under the 8 MiB
size limit. CPython 3.14.11 and 3.15 decode such documents without a
`RecursionError`, so the limit is checked explicitly.

Job and upload IDs must be nonnegative integers or 1–64 ASCII letters, digits,
underscores or hyphens (the stored job-ID width). Only `queued`, `running`, `succeeded` and `failed` job
states are accepted. Every poll response must identify the requested job. Artifact
paths must be nonblank strings of at most 2048 characters without controls;
existing same-origin checks still apply when fetching them. Invalid envelopes
fail the attempt before publishing generated content.

Staged transcription uploads require positive saved source size no larger than
`ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES` (default 16 GiB). The owned temporary request
body is fully written and its actual source length checked before authenticated
network I/O starts. A short, replaced or growing source fails without submitting
an upload/job; reads stop after at most one excess source byte. Read errors close
the source and discard the partial staging file. Multipart filenames allow UTF-8
up to 255 characters, excluding quotes, backslashes and controls. MIME values
must be bare `type/subtype` tokens; header parameters are refused. Both length
calculation and streaming use the same validated UTF-8 prefix. The authenticated
transport also checks any declared Content-Length against the completed request
file before starting the child and sends the staged byte count as Content-Length.
For these uploads, the request cap is the admitted source size plus the multipart
envelope.


Authenticated request bodies are capped at 32 MiB by default, including multipart
framing. Callers of `open_authenticated_url` can set `max_request_bytes` independently
of the response cap. Archive checks the byte count before writing each chunk to
the temporary request file. A refused request discards the file before any
network process starts.

Summary, transcription (including plain-text transcripts), and article-audio JSON
API responses are capped at 8 MiB. Larger responses fail with the stage's existing
error and retry behavior. The transport child checks the complete response headers
and forwards only Content-Type and Content-Length from successful responses.
If Content-Type is present, it must appear once. The value's parameters are
preserved. Duplicate fields are rejected before media format checks or body reads.
The transport refuses receipts whose serialized headers exceed 4 KiB. The child
reports an HTTP error by status alone and closes the response without reading
its body. Binary article-audio downloads retain their separate configured media limit. Authenticated
exchanges run in a disposable transport process with one elapsed timeout covering
DNS, connect, same-origin redirects, successful response reads, and
transport teardown. Timeout kills and reaps that process; no timed-out request
thread remains. Each transcription pass has one monotonic elapsed budget
(the worker's `--transcription-timeout`, 1800 seconds by default; a pass that stages archived
audio gets at least the size-scaled staging allowance) shared across source
loading, staging, job submission, the job status request, segment coverage evidence and
final result admission. Submitting and polling a batch job are separate passes, each with
its own budget; a poll pass that runs out of time keeps the job and polls again later. Remote (non-archived) media sources are fetched in the same disposable
download process as direct media archival, killed at the remaining budget, so DNS,
redirects and drip-fed bodies cannot outlast it. Every network step receives only
the remaining time; expired attempts
start no further request and reject late success. Local storage reads check the
same deadline before and after each read; a blocking storage call itself remains
subject to the storage backend's own timeout. The worker's default stale-processing
window counts the transcript stage at least as long as the largest staging allowance
(see `--stale-processing-after`). A timed-out upstream job may still run remotely;
Archive does not retry ambiguous submissions within an attempt.

## Long recordings

Long recordings must pass: archival, staging and the batch job are sized for multi-gigabyte media.

- **Limit.** `ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES` defaults to 16 GiB, matching Voxhelm's
  `VOXHELM_BATCH_MAX_STAGED_UPLOAD_BYTES` (Voxhelm adds its own multipart headroom on top). Media
  over the limit still fails as before.
- **Time.** Capacity admission, download and extraction share one
  `--media-archive-timeout` budget (3600 s). Each phase receives the time remaining,
  and a media helper starts only while time remains. Staging checks its deadline again
  after disk admission and gives transport setup only the remaining time. After the
  storage reader closes, staging checks the deadline again before emitting the final
  multipart boundary. Only a pass that enters staging calculates the upload allowance
  from `ARCHIVE_TRANSCRIPTION_UPLOAD_MIN_BYTES_PER_SECOND`. Its budget is at least
  `size / ARCHIVE_TRANSCRIPTION_UPLOAD_MIN_BYTES_PER_SECOND` (4096 s for 16 GiB at 4 MiB/s),
  measured from the start of the pass, including when a storage read triggers staging.
  Voxhelm accepts a declared upload at no less than 128 KiB/s
  and cuts it after 120 s without data. A submitted job may run at least
  `size / ARCHIVE_TRANSCRIPTION_JOB_MIN_BYTES_PER_SECOND` before Archive gives up on it.
- **Memory.** Archived media on S3-compatible storage is read with ranged `GetObject` requests
  (`S3RangeReader`): the public audio route, the sync transcription read and the staged upload
  stream the bytes they need. An object without an ETag is refused. Every ranged request is
  pinned to the object's ETag from the opening `HeadObject` (`IfMatch`). Before reading
  the body, Archive requires the response to return that ETag and the expected `Content-Range`.
  The backend's download parameters (for example SSE-C keys) are passed on. A
  chunk longer than requested fails before modifying the destination buffer. A
  failed read retires its stream and leaves the offset unchanged so a retry
  starts a fresh ranged request. The read error survives failures while closing
  the stream or logging the close failure. Explicit close also leaves the reader
  closed in that case. django-storages' own `S3File` would copy the whole object into
  memory on first read (`AWS_S3_MAX_MEMORY_SIZE` is 0 by default), which a multi-gigabyte
  recording cannot afford. A range request for a public player reads only the requested bytes.
  Synchronous transcription of archived audio or video checks the bytes read against any
  positive recorded size. A shorter or longer payload fails the transcript step before
  submission. Legacy rows with size zero still use the bounded read without a size comparison.
- **Disk.** Media work refuses to start unless the temporary directory
  keeps `ARCHIVE_MEDIA_TEMP_RESERVE_BYTES` (2 GiB) free after its files: one limit-sized file for a
  direct audio download (the downloaded file is uploaded to storage directly), two for video
  sources (download plus extracted audio) and YouTube pages (download plus MP3 conversion), and the
  archived size for staging (the request body is spooled once before it is sent). Converting
  `.opus`, `.aac` or `.webm` audio for its transcription counts the archived file, its MP3 and the request body, each of the latter
  two at their limit of 1 GiB, for a short recording too; the conversion runs within
  `--transcription-timeout`. A failed
  staging request closes any open archived audio reader before releasing the disk lock. A
  lock-close failure is reported separately with a fixed warning when logging is available.
  The original refusal or completed staging result still reaches the caller. Local filesystem
  storage on the same volume also counts the copies it stores: the audio for direct
  audio and YouTube pages, the source and the audio for direct video. With the defaults
  (16 GiB limit, 2 GiB reserve) a start needs this much free space:

  | Step | Object storage or another volume | Local storage on the temporary volume |
  |---|---|---|
  | Direct audio | 18 GiB | 34 GiB |
  | Direct video | 34 GiB | 66 GiB |
  | YouTube page | 34 GiB | 50 GiB |
  | Staging for Voxhelm | archived size + 2 GiB | archived size + 2 GiB |
  | Transcribing converted `.opus`/`.aac`/`.webm` | archived size + 4 GiB | archived size + 4 GiB |

  One exclusive lock file, `ARCHIVE_MEDIA_TEMP_LOCK_PATH` (default: the database path plus
  `.media-temp-space.lock`, so a service's private `/tmp` cannot split it and deploys keep it),
  is held for as long as a step's temporary files exist. Every worker of the same Archive
  therefore admits one media step at a time and never passes the check for the same capacity
  twice; a step waits for it up to its own budget and does not start once that budget is spent.
  Other software filling the same volume is not covered; the reserve is the margin for it.
  yt-dlp does not enforce its size limit without a `Content-Length`. The download child adds a
  progress hook that stops the download once the source passes the limit and measures the
  finished file on disk, and a postprocessor hook measures every file in its output directory
  before each fixup or conversion starts (downloaders that delegate to FFmpeg do not report
  progress). Either hook stops it with exit status 3, reported as the archive limit. The parent
  checks the temporary directory on a 20 ms cadence independent of diagnostic output. One file exceeding the
  limit or all files exceeding twice the limit stops the run. After retiring the process
  group, the parent checks the files again, including after nonzero exits. An observed
  size violation takes precedence over the exit status. If sizes pass, exit status 3
  still reports the archive limit. yt-dlp keeps the original next to its MP3 conversion
  (`keepvideo`) for the final check. Archive admits only regular, single-link output files,
  including alternate audio formats. Before storage, it opens without following symbolic links
  and verifies the file identity and size against the admitted candidate. A refused archival
  retries with the usual media-archive backoff. A refused staging fails the transcript step
  like other transport failures (requeue it with
  `reprocess_items --only transcript`). Temporary files are removed when a step ends, also on
  failure.
- **Segment evidence.** Voxhelm's segment JSON is read under the 8 MiB API response cap. It holds the
  text twice plus segment times, about 170 KB per hour of speech, so the cap is reached only around
  45–50 hours of continuous speech.

## Login protection

The editor and admin logins reserve an attempt before password verification and refuse
authentication at 5 failed or in-flight attempts per username/client
pair or 50 per client address in a fixed 15-minute window. Locked attempts receive
the normal invalid-login form response, even with the correct password. Successful
login clears completed pair failures while retaining other pending attempts. A successful
attempt is removed from the address budget; completed address failures expire normally.
Both enabled budgets are reserved atomically within each process, so concurrent requests
cannot all enter password hashing before their failures are counted. Settlement neither
extends the fixed expiry nor changes reservations belonging to a newer window.
The Django password backend remains configured for existing sessions and request-less
callers; failed request authentication stops the backend chain to avoid a second hash. Bearer-token
API access is unaffected. Django's four standard password validators apply to password
forms; programmatic password setters (including `ensure_admin_user`) do not run them.

Configure `ARCHIVE_LOGIN_FAILURE_LIMIT` (5), `ARCHIVE_LOGIN_ADDRESS_FAILURE_LIMIT` (50),
and `ARCHIVE_LOGIN_FAILURE_WINDOW_S` (900). A non-positive limit disables only its own bucket; set both limits to 0
to disable throttling. Counters use the `login_throttle` cache, by default local memory per
worker; multiple workers multiply the effective budget. Reservations are synchronized
within one process. A shared Redis or Memcached cache alone does not make these
reservations atomic across processes; deployment-wide reservation budgets are not supported.

`ARCHIVE_LOGIN_THROTTLE_PROXY_HOPS` is the number of trusted reverse proxies in front
of the app. It defaults to 1 with the production settings (one Traefik proxy) and to 0
otherwise, where `X-Forwarded-For` is ignored. The n-th address from the right of
`X-Forwarded-For` is used, ignoring client-supplied entries on the left; missing, short
or invalid headers fall back to `REMOTE_ADDR`. The value must match the deployment: with
too few hops all visitors share the proxy's address bucket, so one client could lock out
the owner; with too many, clients can choose their own address. The backend must be
reachable only through those proxies.


## Stored generated article audio

Apply migration `0015_item_article_audio_content_type_and_more` before running the new
app or workers. It adds three nullable columns (file, byte size and content type), so
old code continues to work with the migrated database. The schema migration is
reversible; reversing it removes references but leaves stored objects for later
orphan cleanup. No historical downloads run during migration.

When Voxhelm generation completes, the worker downloads the MP3 into a temporary disk
file in 64 KiB chunks, then saves it in the configured `archive_media` storage under
`article-audio/`. Older generated items are lazily copied on their first GET or HEAD.
Subsequent requests use storage without contacting Voxhelm. Public GET/HEAD requests
recheck the row's public visibility and original artifact identity after preparation,
before opening the stored copy, and again after storage open before response handoff.
A deleted/hidden row, changed artifact or replaced copy returns 404; any acquired handle
is closed on refusal. This cannot revoke bytes after response handoff. Worker downloads
remain independent of public visibility. Downloads use a 30-second
whole-transfer elapsed budget (the worker uses its article-audio timeout) and the existing
`ARCHIVE_ARTICLE_AUDIO_MAX_BYTES` cap. Successful audio downloads require HTTP 200
without `Content-Range`, a nonempty MP3 response and one valid nonnegative
`Content-Length` matching observed bytes when declared. Status, partial-response
headers, invalid/ambiguous lengths, content type and declared oversized length are
rejected before reading the body; empty or mismatched bodies fail at EOF. The
transport refuses incomplete staging before the parent can upload it, removes
temporary downloads and preserves any previously published copy. Without a declared
length, a nonempty EOF within the cap is accepted. JSON responses have a separate
8 MiB limit. Expiry closes the upstream and removes temporary downloads. For a
still-eligible item, backfill failure returns
a `no-store` `503` with `Retry-After: 60` even if the warning cannot be logged.
Retrying can create the copy later. Anonymous requests start at
most one copy per item and artifact in a 60-second window (tracked in the default
cache, so per server process): while a copy runs, and for the rest of the window
after a failed one, other GET/HEAD requests get the same `no-store` `503` with
`Retry-After: 60` without contacting Voxhelm, or the finished copy once it exists.
A hidden or deleted item still answers `404`. A new artifact path starts a new
window. Generation is complete once
the Voxhelm artifact exists. Worker copy failures are logged; the completed artifact
and generated flag are retained, and the first GET/HEAD after the window retries the
copy. No new synthesis job is submitted.

Podcast feed eligibility is unchanged: older generated items remain in the feed with
length 0 until their stored copy exists. Feed rendering never fetches Voxhelm. After
publication, enclosure length and type come from the stored metadata. Source audio
still takes precedence when both versions exist.

Article copies use the same upload reservations and reference-aware deletion guards
as source media: item deletion and `cleanup_archive_media_orphans` cover both. Concurrent
backfills may download independently. The winner publishes the file reference and completed
state together with reservation release, then updates the caller's item from those committed
values. A losing writer discards its own upload and reloads the current copy. Failed uploads are discarded through the reference-aware guard, even if publication
was interrupted. If compensation fails, the original copy error still applies.
Archive attempts a warning containing the item ID. If a protected reservation
remains after a cleanup failure or interruption, follow the reservation recovery
procedure above. To regenerate article audio, first clear its stored file, size,
type, artifact and job state.


Stored-audio HTTP regression journeys use synthetic files and a loopback Django WSGI
server for both source and generated article audio routes:
`uv run pytest tests/test_stored_audio_http.py`. They check exact bytes and advertised
lengths for full, bounded, suffix, open-ended, malformed and unsatisfiable requests,
HEAD without body reads, and storage-reader cleanup after a client disconnects.

### Synthesis task identity

Article-audio submission, polling and artifact downloads strip surrounding
whitespace from `ARCHIVE_ARTICLE_AUDIO_API_KEY` before using it as a bearer token.

The script character cap keeps complete words when it lands at a word boundary.
If the cap splits a word, the script ends at the preceding complete word when
one fits. A first word longer than the cap is kept as a capped prefix.

Article-audio `task_ref` v3 hashes the canonical submitted job payload, including
text, model, voice, language, output format and backend settings. Identical requests
retain stable identity; changing synthesis configuration intentionally creates a
different job when regenerating. Pending jobs continue polling their recorded job
ID under configuration changes. To regenerate completed output, first clear the
stored copy and artifact/job state as described above. The v3 identity applies
only to new submissions; previously recorded jobs remain usable.

### Upstream failure diagnostics

Successful summary, transcription and article-audio JSON exchanges reject HTTP 206,
`Content-Range`, invalid or ambiguous `Content-Length`, and bodies whose byte count
differs from the advertised length. For an upstream HTTP error, the parent receives
the status as an `HTTPError` with an empty body. JSON responses decode UTF-8 strictly.
Duplicate object members at any nesting level (including escaped key aliases),
nonstandard numeric literals (`NaN`, `Infinity`, `-Infinity`), numbers that overflow to
infinity, malformed encoding, JSON recursion and integer-decoding limits become
fixed stage errors. Responses close before worker failure/retry bookkeeping.
Invalid output publishes no generated fields or audio artifacts.
The helper closes its staged request-body read handle before sending one terminal
receipt. A local close failure preserves an already validated upstream response,
so it alone cannot trigger a repeat of the remote operation. HTTP statuses and
primary transport or response failures also retain their existing categories.

Normal stored errors and logs include HTTP status or a fixed transport/limit
category. They omit upstream error bodies, failed-job messages, raw transport
exceptions and their exception chains, which can echo private prompts or URLs.
Fetch-policy refusals keep their fixed text as `blocked destination: ...`; other
transport and local read failures name only the exception class, for example
`transport error (FileNotFoundError)`.
Best-effort article-source extraction logs only the item ID and fixed
`source_extraction_failed` category, omitting raw exceptions and tracebacks;
stored text remains the fallback for synthesis.
No upstream request identifiers are currently retained in these diagnostics.
Operators should use the stage, item ID, status and category to investigate in the
upstream service through their existing authorized access. Existing historical
error records are not rewritten by this change.

### Summary request limits

Each summary model request has a fixed 64 KiB (65,536-byte) UTF-8 JSON body limit.
It includes the model identifier, system message, instructions, all field labels,
JSON escaping and the complete user prompt. Instructions, original URL and kind
are required and never truncated. If these plus the request envelope cannot fit,
generation fails before any model call, retaining existing results and using the
normal summary retry policy. The final serialized body is checked again before
network I/O; there is no extra model call to shorten input.

Remaining bytes are shared across title, source, author, notes, page description,
transcript and extracted source, in that order. Each field receives an equal share
of the remaining budget; unused bytes carry forward to later fields. Oversized
fields retain a Unicode-character-aligned prefix plus `…` (or empty text if even
the marker cannot fit). Ordinary content within its share is unchanged. Existing
transcript/source excerpt character caps still apply before this byte budget.
Stored operator text is unchanged; metadata cannot consume the later transcript
and source shares. This limits request bytes rather than model tokens or price.

### Generated summary text

Generated short summaries allow at most 239 Unicode characters (under 240), long
summaries 8,000 characters, and tag arrays at most 8 entries with 64 characters per
normalized lowercase tag. Whitespace is normalized before measuring text; tag
count is checked before deduplication. At least one nonempty tag is required.
The prompt states these limits (and asks for about 200 characters in the short
summary). When a reply still exceeds them, the archive sends one follow-up request
that contains only that reply and the limits (no source text or transcript). It
states each exceeded field's measured size and asks for a target well below the
limit: a short summary of at most 160 characters (preferably one sentence), a long summary of at
most 6,000 characters, the 8 most relevant tags, or tags of at most 64 characters.
It is skipped when it would not fit the 64 KiB request limit. Excess output after
that is rejected as a summary-stage failure naming the fields and sizes (no text),
e.g. `Summary response exceeded generated field limits (short_summary: 287 > 239
characters, tags: 9 > 8 tags)`, and uses the existing retry policy; it is never
silently truncated. Operator-authored fields are unchanged.

The summary source is the item's original page. Media and other non-text responses
are not downloaded. Pages over 1 MiB (large video watch pages, for example)
contribute their first 1 MiB, which still carries the page description and the
first few thousand characters of text the prompt uses; long transcripts do not
count toward this limit, since only an 8,000-character transcript excerpt enters
the prompt.

HTML source extraction for summaries and article audio preserves leading, nested
and trailing text from paragraphs, blockquotes, headings, lists and preformatted
containers in document order, once each. Block boundaries separate text; inline
markup preserves its text and line breaks separate words. Omitted end tags follow
HTML5 rules: a new `<li>` closes the open item, a closing list closes its items and
block elements close an open `<p>`, so later page chrome is not captured. Top-level
list items whose whole text (nested content included) is under 25 characters are
dropped as navigation/share noise; paragraphs,
headings and nested items are kept at any length. Navigation, scripts and the
existing ignored containers remain excluded. An omitted `</head>` ends at `<body>` or the
first element that cannot be in a head.
If a page yields fewer than 200 characters this way, it is read again including forms, and then
including text that stands directly in plain blocks such as `<div>` and table cells; buttons,
selects and text areas stay excluded. Such text counts only from 200 characters on, because less
is usually a loading notice or a newsletter form, and only from 2,000 characters on if the first
reading found any text: an essay whose only paragraph is a quote is read in full, while a short
post does not gain the menus around it. A `<div role="alert">` is left out: it holds
messages such as the one PyPI sends to bots instead of the page.
Open text/list container lookup and closure use linear total stack work, including
omitted and unmatched end tags. At most 4,096 such containers may be open at once;
excess nesting refuses the whole source with a fixed error, without using partial
text or metadata. If only one of the additional readings (forms, plain blocks) exceeds the
limit, that reading counts as empty and the page description is kept. Summary and article-audio stored-text fallbacks still apply.

Remote summary/article text sources are fetched by the same guarded subprocess as page
metadata, with the step's timeout as one total limit. A page that is too slow, breaks off or
cannot be fetched for any other reason counts as having no page text; the step goes on.
Sources are limited to 1 MiB before decoding. A missing
charset defaults to the one an HTML page declares in a `<meta>` tag within its first 1,024
bytes (ISO-8859-1 and ASCII read as Windows-1252, as in browsers), else to UTF-8, also when that
declaration is unusable; supported text codecs replace malformed byte sequences.
Unknown or non-text charsets are refused with a fixed source error, without exposing
the charset or response body. Summary generation then uses stored item text and
article audio uses its existing stored-text fallback; source refusal alone does not
fail the processing stage.
