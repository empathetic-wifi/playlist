# playlist — the imsoniche backend

The backend for imsoniche.com. A visitor types an artist name,
picks the right artist from the candidates, and gets back a
scored list of 20 tracks from that artist's musical universe —
tracks by the artists connected to them through credits,
collaborations, and shared work, alongside the artist's own
discography. Each track links out to Spotify.

Frontend: [empathetic-wifi/imsoniche](https://github.com/empathetic-wifi/imsoniche)
— the page at [imsoniche.com](https://imsoniche.com) that calls
this API.

**Status: live.** This stack is deployed (stack `playlist`,
us-east-1) and serves imsoniche.com at its execute-api URL —
the optional custom domain was not taken — which is the
`api_base_url` in the frontend's `config.js`.

## How it works

```
browser (imsoniche.com)          this repo
─────────────────────────        ────────────────────────────────
GET  /search?q=            ──▶   one worker Lambda
GET  /search/deezer?q=     ──▶   │  search: two racing legs —
POST /lists  {picked           │  Wikidata (ID-verified) +
              candidate}       │  Deezer (discovery)
                               │  build:  identity → MusicBrainz
GET  /lists/{job_id}  ◀──      │         ties → stats.fm tracks
  (polled every 500 ms)        │         → Jev scoring → top 20
                               └  job records in S3 (expire in 1 day)
```

- **Search** races two legs; the frontend merges what they
  return. The *Wikidata leg* fetches 50 name hits and nets them
  to the candidates carrying a music-source ID — a MusicBrainz
  ID (P434) or a Spotify artist ID (P1902) from the entity batch
  behind the hits — capped at 10. That ID is the whole test: a
  candidate Wikidata cannot tie to a music database is not a
  candidate, and an unknown or non-artist name returns an empty
  list, which is correct behavior, not a failure state. The
  *Deezer leg* is discovery: one Deezer artist search netted to
  the entries whose name matches the query as a name (Deezer
  appends similar-artist filler that never does), same-name
  shells collapsed to the highest fan count, capped at 10; a
  failed Deezer call contributes an empty list. In the merged
  picker the Deezer order leads; a name both legs return keeps
  the Wikidata row — IDs, description, years — at the Deezer
  row's position.
  Candidates are never auto-picked: same-name artists are the
  normal case (two Steve Lacys, both with Spotify IDs), so the
  visitor's pick is the identity decision. An ID-carrying pick
  carries its IDs into the build; a Deezer pick is a name only,
  and the build's first stage resolves it through the merged
  Wikidata+MusicBrainz candidate search (the exact-name matches
  carrying a music-source ID) and the usual crosswalk
  completion — an unresolvable name fails the job at that
  stage, with the reason on the record. When more than one
  exact-name candidate carries an ID — same-name twins — Jev
  judges which one the pick means, from the pick's catalogue
  stats (fans, albums) against each candidate's description,
  type and years; a single candidate never triggers the call,
  and a failed Jev call keeps the first merged candidate, with
  a warning on the record.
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
  `stage_timings` (elapsed seconds per finished stage),
  `stage_stats` (per-stage call counts — MusicBrainz, Wikidata,
  stats.fm, and Jev calls/batches with the model name), and a
  rolling `log` of build events. The frontend polls it every
  500 ms and shows the stage, the finished stages' times, and
  the log's last five lines while the build runs.
- **Sharing** is a text blob the visitor's browser builds from the
  finished list and sends through the system share sheet. The
  backend stores nothing for sharing; job records are build state
  and expire after a day.

## Sources, and what each is for

| Source | Job | Notes |
| --- | --- | --- |
| Wikidata | Identity + ID crosswalk | Candidate descriptions/life dates; P1902 (Spotify ID) and P434 (MusicBrainz ID) claims; SPARQL batch converts up to 50 MBIDs per query. A 429 Retry-After longer than 30s is treated as failure, never slept out — the caller falls back instead. |
| Deezer | Discovery search | Artist search only: name-matched, fan-deduped candidates carrying no cross-source ID — identity is resolved at pick time, inside the build. Unauthenticated with a browser UA; any failure returns an empty list and the leg contributes nothing. |
| MusicBrainz | Tie graph | Artist/recording/work relationships: memberships, collaborations, credits, samples, covers. Paced at exactly 1 req/s; lookups carry the full relationship bundle; collections browsed at limit=100. Never used for popularity. Retries are right-sized per call: critical calls get 5 attempts with total backoff capped at 20s; the crosswalk's per-artist fallback gets 2 attempts and one short sleep. |
| stats.fm | Tracks + popularity | Top tracks per artist with Spotify track IDs and ISRCs, fetched in parallel; Spotify popularity and follower counts for the penalty math. Makes no identity decisions. |
| TypeSafe (Jev) | Judgment | Four Nouls in total. Scoring: three per track — `related`, `new`, `is_significant` — batched 25 tracks per call on `jev-1.16.0`. Identity: a fourth, same-artist, judges same-name twins at pick time only (see Search, above). Everything else is arithmetic in code (see `playlist/scoring/rubric.md`). |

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
- `lambda/worker/handler.py` — the single Lambda: the four API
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

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Samuel Stubbs and
Empathetic Wifi Holdings, LLC.

The license covers this code only. It does not grant any right to use
third-party services or data the code calls — Wikidata, MusicBrainz,
Deezer, stats.fm, and TypeSafe (Jev) are each subject to their own
terms, and anyone running this code supplies their own credentials
and is responsible for complying with those terms. Project and
company names used in this repository are not licensed as trademarks.
