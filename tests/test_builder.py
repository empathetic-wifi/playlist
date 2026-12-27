from playlist.graph.builder import GraphBuilder


def alb(id, name, rdate, atype="album"):
    return {"id": id, "name": name, "release_date": rdate, "album_type": atype}


def trk(id, title, artists, num=1, isrc=""):
    return {"id": id, "name": title, "artists": [{"id": a, "name": n} for a, n in artists],
            "track_number": num, "duration_ms": 200_000, "popularity": 10,
            "external_ids": {"isrc": isrc}}


class FakeSpotify:
    def __init__(self):
        self.artists = {
            "seed": {"id": "seed", "name": "Seed", "popularity": 50, "followers": {"total": 1000}},
            "pal": {"id": "pal", "name": "Pal", "popularity": 20, "followers": {"total": 100}},
        }
        self.albums = {
            "seed": [alb("sa", "Seed Album", "2020-01-01")],
            "pal": [alb("pa", "Pal Album", "2019-01-01")],
        }
        self.by_album = {
            "sa": [trk("st1", "Seed Song", [("seed", "Seed"), ("pal", "Pal")], isrc="S1")],
            "pa": [trk("pt1", "Pal Song", [("pal", "Pal")], isrc="P1"),
                   trk("st1", "Seed Song", [("seed", "Seed"), ("pal", "Pal")], isrc="S1")],
        }

    def search_artist(self, name):
        for a in self.artists.values():
            if a["name"] == name:
                return a
        return None

    def artist(self, aid):
        return self.artists[aid]

    def artist_albums(self, aid):
        return self.albums[aid]

    def album_tracks(self, album_id):
        return self.by_album[album_id]

    def tracks(self, ids):
        out = []
        for tracks in self.by_album.values():
            out.extend(t for t in tracks if t["id"] in ids)
        # enrich with album info like the real client call path expects
        return out


def test_builder_one_hop_pool():
    pool = GraphBuilder(spotify=FakeSpotify()).build("Seed")
    assert pool.seed_artist_name == "Seed"
    assert [t.id for t in pool.seed_discography] == ["st1"]
    cand_ids = [c.track.id for c in pool.candidates]
    assert cand_ids == ["pt1"]  # seed track on Pal's album is not a candidate
    assert pool.candidates[0].ties[0].link_types == ["featured"]
    assert pool.artist_stats["pal"]["popularity"] == 20
