from playlist.models import Track
from playlist.graph.dedup import dedup_tracks, base_title


def t(id, title, artist="A", album_type="album", isrc="", dur=200_000, markers=None, album="Alb"):
    return Track(id=id, title=title, artist_ids=["x" if artist == "A" else "y"],
                 artist_names=[artist], album_type=album_type, isrc=isrc,
                 duration_ms=dur, version_markers=markers or [], album_name=album)


def test_album_and_single_same_isrc_are_duplicates():
    out = dedup_tracks([t("1", "Song", isrc="X1"), t("2", "Song", album_type="single", isrc="X1")])
    assert [x.id for x in out] == ["1"]  # album preferred


def test_remaster_new_isrc_is_duplicate_by_metadata():
    out = dedup_tracks([t("1", "Song", isrc="X1"),
                        t("2", "Song (Remastered 2020)", isrc="X9", dur=201_000)])
    assert len(out) == 1


def test_explicit_and_clean_are_duplicates():
    out = dedup_tracks([t("1", "Song", isrc="X1"), t("2", "Song", isrc="X1")])
    assert len(out) == 1


def test_sped_up_is_duplicate_by_metadata():
    out = dedup_tracks([t("1", "Song", isrc="X1", dur=200_000),
                        t("2", "Song (Sped Up)", isrc="X7", dur=199_000)])
    assert len(out) == 1


def test_live_is_different():
    out = dedup_tracks([t("1", "Song", isrc="X1"),
                        t("2", "Song (Live)", isrc="X2", markers=["live"])])
    assert len(out) == 2


def test_remix_is_different():
    out = dedup_tracks([t("1", "Song", isrc="X1"),
                        t("2", "Song (Remix)", isrc="X3", markers=["remix"])])
    assert len(out) == 2


def test_cover_by_another_artist_is_different():
    out = dedup_tracks([t("1", "Song", artist="A", isrc="X1"),
                        t("2", "Song", artist="B", isrc="X5")])
    assert len(out) == 2


def test_base_title_strips_variant_suffixes():
    assert base_title("Song (Remastered 2020)") == "song"
    assert base_title("Song - Sped Up") == "song"
    assert base_title("Song (Live)") == "song (live)"  # live is not a dup suffix
