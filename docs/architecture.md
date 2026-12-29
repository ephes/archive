# Architecture

Where to find what in `src/archive`, and the plan of the December 2026 refactoring.
Behaviour, configuration and operations are described in the [README](../README.md).

## An item's way through the archive

1. **Capture**: the form (`views`) and the JSON API (`item_api`) check their input and build an
   item; `capture` lets `classification` decide its kind and stores it unless the same link was
   just shared.
2. **Queue** (`work_queue`): the item table is the queue. The module finds eligible items,
   claims them for the worker, returns abandoned claims and re-queues items for the admin
   action. Each step's eligibility exists as SQL (to find rows) and in Python (to decide
   which steps start); the two stand together there.
3. **Steps** (`services`): the worker command `run_metadata_worker` runs the steps of a
   claimed item in the order of `models.ITEM_STEPS`: metadata, media archival, transcript,
   summary, article audio. Each step works on a snapshot outside a transaction, then locks
   the row and publishes only if its inputs and its claim are unchanged.
4. **Step fields** (`step_state`): what a finished, restarted or not needed step looks like,
   which status a new item starts with, and how a new kind or source resets the steps. These
   functions only change the item in memory and return the changed field names; whoever holds
   the row lock saves them. What happens after a failure, after an edit during the attempt and
   while a job is being polled is decided in `services`, next to the step; when a failed step
   is due again and how abandoned claims are recovered is decided in `work_queue`.
5. **The work itself**: `metadata`, `media_archival`, `transcriptions`, `summaries` and
   `article_audio` talk to other servers. They know nothing about statuses and retries.
   - `remote_fetch` is the way to foreign pages and media files: a child process
     (`direct_media_download`) that can be stopped at the deadline. Posts on X, whose pages are
     empty without a browser, become a small page made from X's oEmbed service (`x_posts`).
   - `media_files` holds what every module with large files needs: the shared limit for
     temporary space, reading archived files, and uploads under a reservation.
   - `media_types` and `media_urls` hold the rules for file types and media addresses.
   - `transcriptions` decides how an item is transcribed: directly, by a new batch job or by
     asking after a stored one. `transcription_sources` chooses, loads and converts the audio;
     `transcription_api` is the client of the service, including the check of a batch result.
   - `upstream_http` (requests with a key, kept on the configured origin), `api_responses`
     (reading, JSON, safe error texts) and `upstream_jobs` (checked job values) are shared by the
     clients of transcription, summary and article audio.
6. **Reading**: `views` serves the pages and the search, `feeds` both RSS feeds and the week JSON,
   `public_audio` the audio of public items. `weeks` holds the ISO weeks that `views` and `feeds`
   share.

`media_storage` owns the reservations and the only deletion path of stored media,
`processing_health` the outcome counters of the steps.

## Refactoring plan (December 2026)

Behaviour, database schema, stored data, HTTP interfaces and commands stay as they are.
Every step is complete on its own; the most valuable one comes first.

| Step | Problem | Result | State |
|---|---|---|---|
| 1. Step state and queue | `services` (2100 lines, the most frequently changed module) mixed queue, step execution, status rules and calendar weeks. The rule "what does a finished or restarted step look like" existed about fifteen times with hand-kept field lists; every new retry or job field had to be added to all of them. | `step_state`, `work_queue` and `weeks`; `services` only runs steps | done |
| 2. Media files and downloads | `media_archival` is a library for three other modules, which import its private names. Two modules start the same download child process with separate copies of its protocol. | `remote_fetch`, `media_files`, `media_types` and `media_urls`; `media_archival` archives, and holds the ffmpeg conversions, also the one for transcription | done |
| 3. Transcription | `transcriptions` (1200 lines) mixed choosing and loading a source, the client of the service and the course of a transcription. Most functions took a timeout and an optional deadline that said the same thing in two ways; only tests used the variant without a deadline. | `transcription_sources` and `transcription_api`; `transcriptions` decides; one deadline everywhere | done |
| 4. Reading and API | `views` (1000 lines) held pages, search, feeds, public audio and the JSON API, which share almost nothing. Form and API repeated how a new item is classified and stored. | `views` for the pages and the search, `feeds`, `public_audio` and `item_api`; `capture` classifies and stores | done |

Not planned:

- splitting the `Item` model or its table (needs a schema change);
- the HTML parsers in `metadata` and `summaries`, which are long but each has one purpose;
- one common client for transcription, summary and article audio jobs. What they share is in the
  three modules named above. The rest differs on purpose: a transcription job that succeeded
  without a usable result has failed for good, a status request that fails does not end it, and
  each step reports its own error texts.
