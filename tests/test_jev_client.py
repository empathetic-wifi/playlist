from playlist.config import load_config
from playlist.jev_client import JevClient, parse_jev_response, build_request_body


def test_parse_nested_and_flat():
    nested = parse_jev_response('{"answers": {"related": {"type": "noul", "noul": 0.4}}, "usage": {"input_tokens": 5}}')
    assert nested["answers"]["related"] == 0.4
    flat = parse_jev_response({"answers": {"related": 0.7}, "usage": {"input_tokens": 5}})
    assert flat["answers"]["related"] == 0.7


def test_request_body_shape_matches_pipeline_contract():
    body = build_request_body("state text", {"related": {"type": "noul", "instructions": "?"}},
                              model="jev-1.16.0")
    assert body["model"] == "jev-1.16.0"
    assert body["state"] == "state text"
    assert "api_key" not in str(body).lower()


def _capturing_client(captured: dict, **kw) -> JevClient:
    def post(key, body):
        captured.update(body)
        return '{"answers": {"related": 0.5}, "usage": {"input_tokens": 1}}'
    return JevClient(api_key="k", post=post, sleep=lambda s: None, **kw)


def test_client_sends_config_model_by_default():
    # No explicit model/timeout: both come from config.yaml's jev section.
    captured: dict = {}
    client = _capturing_client(captured)
    assert client.model == "jev-1.16.0"
    assert client.timeout_s == 30
    client.ask("s", {"related": {"type": "noul", "instructions": "?"}})
    assert captured["model"] == "jev-1.16.0"


def test_client_model_follows_config_override():
    # Overriding the loaded config's jev.model changes what the client sends.
    cfg = load_config()
    cfg["jev"]["model"] = "jev-0.0.0-test-override"
    captured: dict = {}
    client = _capturing_client(captured, model=cfg["jev"]["model"],
                               timeout_s=cfg["jev"]["timeout_s"])
    client.ask("s", {"related": {"type": "noul", "instructions": "?"}})
    assert captured["model"] == "jev-0.0.0-test-override"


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
