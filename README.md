# playlist

A public artist-universe playlist generator. Given one seed artist, it
builds a Spotify playlist of the 100 tracks that best answer: *what
would a person who likes this artist want to hear to understand that
artist better, and their universe* — **related + new** — followed by
the seed artist's complete discography.

## How a universe is built

1. **Candidate pool (1 hop).** The seed's full discography, plus every
   track by every artist with at least one v1 link to the seed:
   primary, featured/co-billed, writing, production (including
   executive producer, arranger/orchestrator/conductor, programmer,
   vocal producer), performance/session, technical
   (engineer/mixer/mastering), sample, cover, remix, and group
   membership/alias.
2. **Dedup by recording.** Album/single/EP/deluxe releases of the same
   recording, remasters, explicit/clean edits, and sped-up/slowed
   edits are duplicates (ISRC first pass, artist+title+duration
   fallback). Live performances, covers, and remixes are different
   recordings and are kept.
3. **Scoring.** Every non-seed track in the pool is scored by Jev
   (TypeSafe) on *related* (relevance to this seed specifically) and
   *new* (taste expansion for the average listener), with the track's
   raw tie facts in front of it: who links it to the seed, in what
   roles, and how many independent ties there are. Multiple
   independent ties accumulate; one person in several roles on one
   connection is one strong tie. Jev calls are batched
   (`scoring.batch_size` tracks per call, same rubric and tie facts;
   a failed block falls back to per-track calls). Popularity is
   math, not judgment: track/artist popularity and follower count
   produce a novelty penalty. Each popularity field resolves
   **Spotify → Deezer** per field (the operator's Spotify app is on
   the Personal tier, whose responses carry no popularity or
   follower fields at all — Deezer rank via ISRC and Deezer `nb_fan`
   fill them; a field neither source supplies is missing and
   contributes nothing). Per-field source counts and coverage % are
   logged on the pool record. A Jev **significance override** — the track is
   influential, genre-changing, era-defining, or artist-defining, not
   merely commercial — waives that penalty. There is no credit-type
   ranking, no count × weight formula, and no fan-out rule anywhere.
4. **Selection.** Top 100 by final score, with mix constraints applied
   in code: a per-artist cap and per-credit-type floors, both from
   config. A pool smaller than 100 ships what it has.
5. **Output.** A public, non-collaborative playlist under the operator
   Spotify account, named for the imsoniche brand (imsoniche.com):
   `<artist> is so niche`, artist name lowercased, no emoji. Contents:
   the scored 100 first (score order), then the seed's full
   discography (release order, album track order preserved). The
   description is one editorial line — "make yours at
   imsoniche.com 🎧" — held to Spotify's 300-character limit. No
   custom cover image in v1. Explicit tracks
   are included unfiltered; unplayable tracks are skipped. The result
   is `{playlist_id, playlist_url, track_count, added_count}`.
6. **Canonical, additive-only.** One playlist per seed artist, ever.
   In Lambda the registry is one JSON record per artist in the pool
   bucket at `registry/<artist_id>.json` (`{playlist_id, artist_name,
   created_at, updated_at, scored_track_ids}`; the local CLI keeps
   its single `registry.json` file). The first run for an artist
   creates the playlist; a re-run fetches its current tracks and
   appends only the intended tracks not already present, in
   intended order. **Re-runs never remove, reorder, clear, or replace
   anything**, so repeat runs grow the playlist beyond the initial
   100 + discography as new qualifying tracks appear — nothing is
   ever removed by a re-run. If the registered playlist was deleted
   on Spotify, a fresh one is created and the registry updated. Name
   and description are set at creation only. `track_count` is the
   playlist's total after the run; `added_count` is what that run
   appended (0 when already up to date). **Instant path:** when a
   re-run's fresh pool has exactly the candidate set already scored
   for the canonical playlist, Jev scoring is skipped entirely and
   the existing playlist is returned with `added_count` 0; any pool
   change rescores the whole pool (per-track scores are not
   persisted, so a partial rescore cannot reconstruct the ranking).
7. **Run records + status.** Every run also writes a record at
   `runs/<artist_id>/<iso-timestamp>.json` in the bucket, created by
   the request Lambda as `queued` and updated through `building` →
   `scoring` → `done` | `failed`; the final record carries the
   result fields plus the ranked top-100 tracks with cover art.
   `GET /universes/{artist_id}` returns the latest run as
   `{status, playlist_id, playlist_url, track_count, added_count,
   updated_at}` — with `tracks` once done — which is what the
   frontend polls.

Out of scope for v1: touring accompaniment, influence claims,
uncredited/ghost credits, institutional ties, mentor/co-sign links,
false-collaboration detection, track seeds, evidence-confidence
scoring, randomness, and playlist coherence/quality scoring.

## Sources

| Source | Route | Used for |
|---|---|---|
| Spotify | Web API, operator auth (refresh token) | discography, playlist creation; popularity/followers when the tier returns them (Personal tier does not) |
| Deezer | Public API, no auth | discography cross-check, per-track composers, popularity fallback (track rank via ISRC, artist `nb_fan`) |
| MusicBrainz | Public API, no auth (1 req/s) | recording/work/artist relationships, membership |
| Discogs | API, token | per-release liner-note credits (production/performance/technical/arrangement) |
| Wikidata | Public API, no auth | group membership, aliases |
| ASCAP / BMI (PRO) | **Stubbed in v1** | writing credits — web-only repertories, no practical API route; the stub interface returns no links |
| WhoSampled | **Stubbed in v1** | sample relationships — web-only; MusicBrainz relations cover part of this live |
| SecondHandSongs | **Stubbed in v1** | cover relationships — web-only; MusicBrainz work relations cover part of this live |

The stubs are interfaces in `playlist/sources/stubs.py` that return
no links by design; nothing fabricates their data. A source that
fails during a build is recorded in the pool's `warnings` and the
build continues with the remaining sources.

Candidate tie facts are artist-level: a candidate track carries the
links that connect its primary artist to the seed (plus the seed's
own credits where they appear). Per-track credit enumeration for
every candidate track is not done in v1.

## Architecture

One Python package, `playlist/`, with Lambda entry points under
`lambda/` and a local CLI:

- `playlist/sources/` — one client per source, shared HTTP/rate-limit helper.
- `playlist/graph/` — pool builder (identity resolution, dedup,
  popularity math, tie-fact assembly), pool cache (local dir, or the
  `pools/` prefix in S3 with the same layout), and the popularity
  provider (`popularity_provider.py`: per-field Spotify → Deezer
  resolution and source logging).
- `playlist/runs.py` — per-artist registry records
  (`registry/<artist_id>.json`), per-run records
  (`runs/<artist_id>/<timestamp>.json`), the status-endpoint
  projection, and the scorer job orchestration (instant path,
  scoring, registry + run-record writes).
- `playlist/jev_client.py` — the TypeSafe (Jev) client: auth, call,
  retry, parse. Plumbing only; no rubric or product logic.
- `playlist/scoring/` — the rubric (`rubric.md`) and the scorer
  (concurrent, tolerant of per-track failures).
- `playlist/selection/` — mix-constrained top-100 selection.
- `playlist/output/` — playlist ordering and creation.
- `lambda/search/` — `GET /search` → artist picker candidates (see
  "Artist picker" below).
- `lambda/request/` — `POST /universes` (`{"artist_id": ...}`
  primary, `{"artist": ...}` name fallback) → writes the `queued`
  run record → SQS job (202 + job id).
- `lambda/status/` — `GET /universes/{artist_id}` → latest run
  record (see "Run records + status" above).
- `lambda/graph_builder/` — SQS-driven pool build → S3 → invokes the scorer.
- `lambda/scorer/` — pool → scores → selection → playlist (create or
  additive update via the registry); returns
  `{playlist_id, playlist_url, track_count, added_count}`.

Infrastructure is `template.yaml` (AWS SAM) — the v1 choice so the
repo stays single-language with one template. Secrets are referenced
by name only and hold one plain-string credential each
(`playlist/spotify-client-secret`, `playlist/spotify-refresh-token`,
`playlist/discogs-token`, `playlist/typesafe-api-key` in Secrets
Manager), so each rotates independently; no secret values exist in
this repo or template. The Spotify client ID is not a secret — it
lives in `config.yaml`.

## Artist picker

The artist input is a search/dropdown picker backed by Spotify's
artist search — not a free-text name field. The user types a name
fragment, gets matching artists, and picks one, because same-name
artists are common and a name string cannot say which one is meant.

- **Endpoint:** `GET /search?q=<name fragment>&limit=<n>` (`limit`
  optional; default and ceiling are `search.default_limit` /
  `search.max_limit` in `config.yaml`). Missing or empty `q` → 400.
- **Response:** `200 {"artists": [...]}` where each artist is
  `{id, name, image_url, followers, popularity, genres}` —
  `image_url` is the artist image closest to 300px wide, or `null`
  when the artist has none. Results are ordered by popularity
  descending (Spotify's relevance order breaks ties), so the artist
  the user almost certainly means floats to the top of the dropdown.
- **The ID rule:** downstream build requests carry the picked
  artist's Spotify **ID**, never a name string. The flow is wired
  end-to-end:
  1. The picker takes the chosen candidate's `id` from the search
     response above.
  2. `POST /universes` with `{"artist_id": "<spotify artist id>"}`.
     A bare `{"artist": "<name>"}` still works as a fallback (the
     builder resolves it by exact-name search), and when both are
     present **the ID wins**; with neither, the request is a 400.
  3. The request Lambda enqueues the `artist_id` on SQS; the graph
     builder fetches the seed artist directly by ID
     (`get_artist`) — canonical name, popularity, followers and
     genres come from that record, and the seed's discography is
     enumerated by ID. No name search is involved on the ID path.
  4. The pool cache (`pools/<artist id>.json`, or `<artist id>.json`
     in the local cache dir) and the canonical-playlist registry
     both key off the seed's Spotify ID, so same-name artists never
     collide.
  - One exception, by necessity: the name-based sources
    (MusicBrainz, Discogs, Deezer) have no Spotify-ID key, so they
    still search by name — but by the **canonical name fetched from
    the ID's record**, not by anything the user typed.
  - The CLI mirrors the contract: `build` / `run` take
    `--artist-id <id>` (preferred) or a positional name fallback.

The web page hosting the dropdown is **not in this repo** — the
imsoniche.com frontend is a separate project. This repo provides
only the API it consumes. The same candidate list is available from
the terminal for testing the contract:
`python -m playlist search "olivia"`.

### The Jev client is duplicated, deliberately

`playlist/jev_client.py` duplicates the TypeSafe API contract used by
the pipeline repo's Jev adapter instead of extracting a shared
library, so the working pipeline is untouched by a new product. The
module is kept small and self-contained so extraction stays a
one-file lift. Extraction trigger: a third consumer appears, or the
same TypeSafe API fix is needed in both copies.

## Config

Every fixed value lives in `config.yaml` at the repo root — playlist
size (100), name/description templates, picker search limits, output
flags, related/new weights, popularity penalty parameters, the
significance-override threshold, per-artist cap, per-credit-type
floors, source rate limits, cache TTL, and the registry file name.
Values marked TUNABLE are sensible starting points. Config is a file
in the repo, never a database.

## Run locally

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'

# Fixture-driven dry run — no credentials, no vendor calls:
.venv/bin/python -m playlist dry-run --fixture tests/fixtures/pool.json

# Artist picker candidates (the GET /search contract, from the terminal):
export SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... SPOTIFY_REFRESH_TOKEN=...
.venv/bin/python -m playlist search "olivia"

# Live build of the pool only, then a full live run. The seed is a
# Spotify artist ID (--artist-id, the picker path) or a name:
export DISCOGS_TOKEN=... TYPESAFE_API_KEY=...
.venv/bin/python -m playlist build --artist-id <spotify artist id>
.venv/bin/python -m playlist run "Artist Name"   # creates the playlist

# Tests (pure logic, fixture data, no live vendor calls):
.venv/bin/python -m pytest
```

Live commands fail with a clear message naming any missing
environment variable.
