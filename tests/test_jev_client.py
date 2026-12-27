from playlist.jev_client import JevClient, parse_jev_response, build_request_body


def test_parse_nested_and_flat():
    nested = parse_jev_response('{"answers": {"related": {"type": "noul", "noul": 0.4}}, "usage": {"input_tokens": 5}}')
    assert nested["answers"]["related"] == 0.4
    flat = parse_jev_response({"answers": {"related": 0.7}, "usage": {"input_tokens": 5}})
    assert flat["answers"]["related"] == 0.7


def test_request_body_shape_matches_pipeline_contract():
    body = build_request_body("state text", {"related": {"type": "noul", "instructions": "?"}})
    assert body["model"] == "jev-1.14.0"
    assert body["state"] == "state text"
    assert "api_key" not in str(body).lower()


def test_client_retries_then_succeeds():
    calls = {"n": 0}

    def post(key, body):
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("nope") if False else _raise()
        return '{"answers": {"related": 0.5}, "usage": {"input_tokens": 1}}'

    def _raise():
        from playlist.jev_client import JevError
        raise JevError("transport")

    client = JevClient(api_key="k", max_retries=2, post=post, sleep=lambda s: None)
    assert client.ask("s", {})["answers"]["related"] == 0.5
