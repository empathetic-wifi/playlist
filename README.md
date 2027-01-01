# playlist — the imsoniche backend

The backend for imsoniche.com. A user types an artist name,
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

## Flow

Search — getting to the right artist:

```mermaid
flowchart LR
    A["User types an artist name"] --> B["GET results from Wikidata"]
    A --> C["GET results from Deezer"]
    B --> D["Merged candidate list"]
    C --> D
    D --> E["User picks an artist"]
```

Artist resolution — turning the pick into one identified artist:

```mermaid
flowchart LR
    A{"The pick"} -->|"Carries IDs"| B["Resolved artist bundle"]
    A -->|"Deezer pick, name only"| C["Merged Wikidata + MusicBrainz candidate search"]
    C -->|"No exact-name match with an ID"| D["Job fails, reason on the record"]
    C -->|"One match"| B
    C -->|"Same-name twins"| E["Jev judges which artist the pick means"]:::jev
    E --> B
    classDef jev fill:#EB5297,color:#111111,stroke:#111111
```

Track candidate generation — from the resolved artist to the pool:

```mermaid
flowchart LR
    A["Resolved artist bundle"] --> B["Gather ties — MusicBrainz"]
    B --> C["Crosswalk — strongest tied artists to Spotify IDs, via Wikidata"]
    C --> D["Pool — top tracks per tied artist, via stats.fm"]
```

Jev scoring — what Jev sees, the three questions it
answers, and where each answer goes (full rubric:
`playlist/scoring/rubric.md`):

```mermaid
flowchart LR
    S["Track info"] --> J["Jev — jev-1.16.0, batched 100 tracks per call"]:::jev
    J --> Q1["related — Is this track specifically relevant to understanding the seed artist and their musical universe, through the people who made it and its connection to the seed artist, rather than being generically similar music?"]:::jev
    J --> Q2["new — Would this track expand the music taste of an average listener who likes the seed artist — a discovery for them rather than something they have already absorbed?"]:::jev
    J --> Q3["is_significant — Is this track significant in the sense of being influential, genre-changing, era-defining, or artist-defining — regardless of commercial success or lack thereof?"]:::jev
    Q1 --> A1["related — probability, 0 to 1"]
    Q2 --> A2["new — probability, 0 to 1"]
    Q3 --> A3["is_significant — probability, 0 to 1"]
    A1 --> U1["Into the base score"]
    A2 --> U1
    A3 --> U2["Into the significance waiver"]
    classDef jev fill:#EB5297,color:#111111,stroke:#111111
```

Key — "Track info," the state rendered for each track:

| Seed artist | Candidate track | Tie summary | Independent tie count | Guidelines |
| --- | --- | --- | --- | --- |
| The artist the user picked | Title, artists, release date, album | Each tie fact: person, roles, link types, provenance | Distinct people linking this track's artists to the seed | Independent ties accumulate; several roles by one person are one strong tie; significance is judged regardless of commercial success or lack thereof |

Scoring and selection — where the 20 are decided:

```mermaid
flowchart LR
    A["Pool track"] --> B["Jev — three Nouls per track: related, new, is_significant"]:::jev
    A --> D["Popularity penalty — track popularity, artist popularity, followers, via stats.fm"]
    B --> C["Base score — 0.6 × related + 0.4 × new"]
    B --> E{"is_significant at 0.7 or above"}
    C --> F["Final score — base × (1 − penalty)"]
    D --> F
    E -->|"Yes: penalty waived"| F
    F --> G["Ranked by final score"]
    G --> H["Selection — credit-type floors first, per-artist cap, then fill by score; the cap yields rather than shrink the list"]
    H --> I["Scored list of 20 tracks"]
    classDef jev fill:#EB5297,color:#111111,stroke:#111111
```

One worker Lambda runs the whole API; a build runs
asynchronously in that same Lambda (it invokes itself). The
frontend polls the job record every 500 ms — current stage,
finished stages' times, last five lines of the record's
rolling `log`. Job records are build state and expire after
a day.

| Stage | What happens |
| --- | --- |
| Search | Two legs race; the frontend merges them. Wikidata leg: 50 name hits netted to candidates carrying a MusicBrainz ID (P434) or Spotify artist ID (P1902), capped at 10 — no ID, no candidate. Deezer leg: one artist search netted to name matches, same-name shells collapsed to the highest fan count, capped at 10; a failed Deezer call contributes an empty list. Deezer order leads the merged list; a name both legs return keeps the Wikidata row at the Deezer row's position. |
| Pick | The user's pick is the identity decision; candidates are never auto-picked. An ID-carrying pick carries its IDs into the build. |
| Resolve | Deezer picks only: the name resolves through the merged Wikidata+MusicBrainz candidate search and crosswalk completion. Same-name twins (more than one exact-name candidate with an ID) go to Jev, judging from the pick's fan/album counts against each candidate's description, type, and years; a single candidate never triggers the call, and a failed Jev call keeps the first candidate with a warning on the record. An unresolvable name fails the job here, with the reason on the record. |
| Gather | The picked bundle is completed from Wikidata/MusicBrainz; the tie graph is collected from MusicBrainz relationships; the strongest tied artists are converted to Spotify IDs through the Wikidata batch crosswalk. |
| Pool | The strongest tied artists are resolved on stats.fm and their top tracks fetched in parallel, deduped by recording. |
| Score + select | Every pool track is scored by Jev; popularity math, the significance override, and the caps/floors arithmetic in `playlist/scoring/rubric.md` and `config.yaml` pick the 20. |

## Sources

| Source | Job | Notes |
| --- | --- | --- |
| Wikidata | Identity + ID crosswalk | Candidate descriptions and life dates; P1902 (Spotify ID) and P434 (MusicBrainz ID) claims; SPARQL batch converts up to 50 MBIDs per query. A 429 Retry-After longer than 30s counts as failure — the caller falls back instead of sleeping it out. |
| Deezer | Discovery search | Artist search only: name-matched, fan-deduped candidates carrying no cross-source ID. Unauthenticated with a browser user agent; any failure returns an empty list. |
| MusicBrainz | Tie graph | Artist/recording/work relationships: memberships, collaborations, credits, samples, covers. Paced at exactly 1 req/s; lookups carry the full relationship bundle; collections browsed at limit=100. Retries: critical calls get 5 attempts with total backoff capped at 20s; the crosswalk's per-artist fallback gets 2 attempts and one short sleep. |
| stats.fm | Tracks + popularity | Top tracks per artist with Spotify track IDs and ISRCs, fetched in parallel; Spotify popularity and follower counts for the penalty math. Makes no identity decisions. |
| TypeSafe (Jev) | Judgment | Four Nouls in total, on `jev-1.16.0`. Scoring: three per track — `related`, `new`, `is_significant` — batched 100 tracks per call. Identity: a fourth, same-artist, for same-name twins at pick time. Everything else is arithmetic in code. |

Records carry Wikidata QIDs, MusicBrainz MBIDs, Spotify IDs,
and ISRCs side by side. Every search and build re-resolves
from the sources.

## Layout

- `playlist/` — the backend package: `identity.py` (candidates,
  disambiguation, crosswalk), `sources/` (Wikidata, MusicBrainz,
  stats.fm clients), `graph/` (tie collection, dedup, popularity),
  `scoring/` (Jev scoring + rubric), `selection/` (caps/floors
  arithmetic), `worker.py` (the staged build), `runs.py` (job
  records), `jev_client.py`, `cli.py`.
- `lambda/worker/handler.py` — the single Lambda: the four API
  routes plus the asynchronous build invocation.
- `template.yaml` — SAM: HTTP API (CORS locked to
  https://imsoniche.com), the worker Lambda, the job bucket with
  its 1-day lifecycle, and an optional custom domain
  (`api.imsoniche.com`) behind the `DomainName` parameter. The
  TypeSafe key is read at runtime from the SSM SecureString named
  by the `TypeSafeApiKeyParamName` parameter (default
  `/empwifi/typesafe-api-key`).
- `config.yaml` — every tunable (weights, caps, floors, pacing,
  model pin).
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
