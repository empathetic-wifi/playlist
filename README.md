# playlist

The scoring and graph core for imsoniche, and the foundation of
its list-mode backend.

## What this repo is

- `playlist/jev_client.py` — the Jev (TypeSafe) client.
- `playlist/scoring/` — scoring, with the rubric in
  `playlist/scoring/rubric.md`.
- `playlist/graph/` — the graph builder, ties, dedup, and
  popularity.
- `playlist/selection/` — track selection.

## The list-mode backend

The list-mode backend is built on this core. It is a public API:
a visitor inputs an artist and gets back a scored list of songs,
with rank, tie, score, and a Spotify URL per track.

All of the following runs server-side in the backend:

- **Artist identity:** Wikidata and MusicBrainz, with candidate
  disambiguation — a search returns candidates and the right one
  is picked from them.
- **Ties and discographies:** Wikidata, MusicBrainz, and Discogs
  supply the connections between artists and the discography data
  the universe is built from.
- **Track resolution:** the stats.fm public API supplies the
  tracks and their Spotify IDs; where it has no Spotify ID for a
  track, the track's link is a Spotify search URL instead.
- **Popularity:** arithmetic, not judgment — taken from stats.fm
  first, then Deezer, degrading gracefully when a source has no
  figure for a track.
- **Scoring:** Jev (TypeSafe) scores the tracks. The Jev API key
  is held server-side only; it is never sent to the page.

The backend does not use the Spotify dev API and does not create
playlists.

The list-mode backend is designed but not yet deployed.

## Where the product lives

[imsoniche.com](https://imsoniche.com) (repo:
`empathetic-wifi/imsoniche`) is the frontend: a visitor inputs an
artist and the page renders the scored list the backend returns.
The list is shareable via the system share sheet, and each track
links to Spotify.

## Getting a list as a playlist

Playlists on Sam's own Spotify account are made through the
Spotify connector. That is the standing arrangement for actual
playlists; imsoniche itself only produces the list.
