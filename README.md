# playlist

**Status: retired. This backend is not deployed.**

This repo is kept as history and reference for its scoring and graph
code — the candidate-pool builder, tie-fact assembly, dedup,
selection, and the Jev (TypeSafe) scoring client and rubric
(`playlist/scoring/rubric.md`). Nothing in this repo is running:
there is no live API, no deployed AWS stack, and no service to
point a frontend at.

## Where the product lives

[imsoniche.com](https://imsoniche.com) (repo:
`empathetic-wifi/imsoniche`) renders a scored list of tracks from
an artist's musical universe on the page. The list is shareable via
the system share sheet, and each track links to Spotify. imsoniche
does not create playlists and uses no Spotify dev API.

## Getting a list as a playlist

Playlists on Sam's own Spotify account are made through the
Spotify connector. That is the standing arrangement for actual
playlists; imsoniche itself only produces the list.
