# playlist — the imsoniche list-mode backend

The backend for imsoniche.com. A visitor types an artist name,
picks the right artist from the candidates, and gets back a
scored list of 20 tracks from that artist's musical universe —
tracks by the artists connected to them through credits,
collaborations, and shared work, alongside the artist's own
discography. Each track links out to Spotify. The backend creates
no playlists and holds no Spotify credentials: there is no Spotify
API integration anywhere in it.

## How it works

```
browser (imsoniche.com)          this repo
─────────────────────────        ────────────────────────────────
GET  /search?q=            ──▶   one worker Lambda
POST /lists  {picked           │  search: Wikidata-first
              candidate}       │  build:  identity → MusicBrainz
GET  /lists/{job_id}  ◀──      │         ties → stats.fm tracks
  (polled every 500 ms)        │         → Jev scoring → top 20
                               └  job records in S3 (expire in 1 day)
```

- **Search** is Wikidata-first: the candidate list (name,
  description, life dates, and the source IDs Wikidata carries)
  comes from two Wikidata calls, with no MusicBrainz work on the
  critical path. The merged Wikidata + MusicBrainz search runs
  as the fallback only when no Wikidata candidate carries a
  MusicBrainz or Spotify ID — a name Wikidata doesn't know at
  all, the niche-artist failure mode — and if that fallback
  fails, the Wikidata-only list is returned rather than an error.
  Candidates are never auto-picked: same-name artists are the
  normal case (two Steve Lacys, both with Spotify IDs), so the
  visitor's pick is the identity decision, and the build request
  carries the picked candidate's IDs.
- **Build** runs asynchronously in the same Lambda. Stages, each
  timed and counted on the job record: *gathering ties* (the
  picked bundle is completed from Wikidata/MusicBrainz; the tie
  graph is collected from MusicBrainz relationships; the
  strongest tied artists — the ones the pool will use — are
  converted to Spotify IDs through the Wikidata batch
  crosswalk), *building pool* (the strongest tied artists are
  resolved on stats.fm and their top tracks fetched in parallel,
  deduped by recording), *scoring* (every pool track is scored by
  Jev and the selection arithmetic picks the 20).
- **Status** is the job record itself: `status`, current `stage`,
  `stage_timings` (elapsed seconds per finished stage) and
  `stage_stats` (per-stage call counts — MusicBrainz, Wikidata,
  stats.fm, and Jev calls/batches with the model name). The
  frontend polls it every 500 ms and shows the stage and the
  finished stages' times while the build runs.
- **Sharing** is a text blob the visitor's browser builds from the
  finished list and sends through the system share sheet. The
  backend stores nothing for sharing; job records are build state
  and expire after a day.

## Sources, and what each is for

| Source | Job | Notes |
| --- | --- | --- |
| Wikidata | Identity + ID crosswalk | Candidate descriptions/life dates; P1902 (Spotify ID) and P434 (MusicBrainz ID) claims; SPARQL batch converts up to 50 MBIDs per query. A 429 Retry-After longer than 30s is treated as failure, never slept out — the caller falls back instead. |
| MusicBrainz | Tie graph | Artist/recording/work relationships: memberships, collaborations, credits, samples, covers. Paced at exactly 1 req/s; lookups carry the full relationship bundle; collections browsed at limit=100. Never used for popularity. Retries are right-sized per call: critical calls get 5 attempts with total backoff capped at 20s; the crosswalk's per-artist fallback gets 2 attempts and one short sleep. |
| stats.fm | Tracks + popularity | Top tracks per artist with Spotify track IDs and ISRCs, fetched in parallel; Spotify popularity and follower counts for the penalty math. Makes no identity decisions. |
| TypeSafe (Jev) | Judgment | Three Nouls per track — `related`, `new`, `is_significant` — batched 25 tracks per call on `jev-1.16.0`. Everything else is arithmetic in code (see `playlist/scoring/rubric.md`). |

Per-source IDs only: records carry Wikidata QIDs, MusicBrainz
MBIDs, Spotify IDs, and ISRCs side by side. There is no crosswalk
registry and no search cache — every search and build re-resolves
from the sources.

## Layout

- `playlist/` — the backend package: `identity.py` (candidates,
  disambiguation, crosswalk), `sources/` (Wikidata, MusicBrainz,
  stats.fm clients), `graph/` (tie collection, dedup, popularity),
  `scoring/` (Jev scoring + rubric), `selection/` (caps/floors
  arithmetic), `worker.py` (the staged build), `runs.py` (job
  records), `jev_client.py`, `cli.py`.
- `lambda/worker/handler.py` — the single Lambda: the three API
  routes plus the asynchronous build invocation (it invokes
  itself).
- `template.yaml` — SAM: HTTP API (CORS locked to
  https://imsoniche.com), the worker Lambda, the job bucket with
  its 1-day lifecycle, and an optional custom domain
  (`api.imsoniche.com`) behind the `DomainName` parameter. The
  TypeSafe key is read at runtime from the SSM SecureString named
  by the `TypeSafeApiKeyParamName` parameter (default
  `/empwifi/typesafe-api-key`, the global Empathetic Wifi
  parameter); no secret value is in the template.
- `config.yaml` — every tunable (weights, caps, floors, pacing,
  model pin). Config lives in the repo, never in a database.
- `tests/` — unit tests over fake clients; no network.

## Local runs

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m playlist search "Steve Lacy"   # picker candidates
TYPESAFE_API_KEY=... .venv/bin/python -m playlist build "Steve Lacy"
.venv/bin/python -m pytest
```

`build` runs the full pipeline locally against a file-backed job
store and prints the finished list payload, stage timings
included.

## Deploy

```sh
sam validate --lint
sam build
sam deploy --parameter-overrides \
  CorsAllowOrigin=https://imsoniche.com \
  TypeSafeApiKeyParamName=/empwifi/typesafe-api-key
# Optional custom domain:
#   DomainName=api.imsoniche.com
```

Without `DomainName`, the API answers at its execute-api URL
(the stack's `ApiUrl` output); the frontend's config points at
whichever base URL is live.
