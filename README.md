# playlist

**Status: the deployed Spotify-playlist stack is retired. The
scoring/graph core in this repo is the foundation of the list-mode
backend, which is designed but not yet deployed.**

The deployed Spotify-playlist stack is retired: the AWS stack is
deleted, there is no live playlist-creation API, and there is no
Spotify dev API, OAuth, or playlist writes.

The list-mode backend reuses this repo's scoring/graph core:
`playlist/jev_client.py`, `playlist/scoring/`, `playlist/graph/`
(builder, ties, dedup, popularity), and `playlist/selection/`.
`playlist/output/playlist.py` and the Spotify source are not part
of the list backend.

The list-mode backend is a public API: a visitor inputs an artist
and gets back a scored song list with rank, tie, score, and a
Spotify URL per track. It is designed but not yet deployed.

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
