"""CORS + template structure: the API is called cross-origin from
exactly one origin (https://imsoniche.com, the hosted frontend).
Two values must agree:

  1. config.yaml's api.cors_allow_origin — playlist.responses puts
     it on every Lambda response (the API uses Lambda proxy
     integration, so response headers come from the code);
  2. template.yaml's CorsAllowOrigin parameter default, which the
     HTTP API's CORS configuration references to answer preflights
     (SAM cannot read the YAML, so the value is mirrored there).

Never a wildcard. The rest of the test pins the template's shape:
the four routes on one function, the job bucket's 1-day
lifecycle, and the TypeSafe key arriving by SSM parameter
reference only (the global /empwifi parameter).
"""
import re
from pathlib import Path

import yaml

from playlist.config import load_config

ROOT = Path(__file__).resolve().parent.parent


class _CfnLoader(yaml.SafeLoader):
    pass


def _unknown(loader, tag_suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_CfnLoader.add_multi_constructor("!", _unknown)


def _template() -> dict:
    return yaml.load((ROOT / "template.yaml").read_text(encoding="utf-8"),
                     Loader=_CfnLoader)


def test_template_cors_mirrors_config():
    cfg_origin = load_config()["api"]["cors_allow_origin"]
    tpl = _template()
    assert tpl["Parameters"]["CorsAllowOrigin"]["Default"] == cfg_origin
    cors = tpl["Resources"]["HttpApi"]["Properties"]["CorsConfiguration"]
    # The single allowed origin is the CorsAllowOrigin parameter
    # (a !Ref, which the loader renders as its scalar name).
    assert cors["AllowOrigins"] == ["CorsAllowOrigin"]


def test_no_wildcard_origin_anywhere():
    text = (ROOT / "template.yaml").read_text(encoding="utf-8")
    assert "*" not in text
    assert load_config()["api"]["cors_allow_origin"] != "*"


def test_template_routes_and_worker():
    tpl = _template()
    fn = tpl["Resources"]["WorkerFunction"]["Properties"]
    assert fn["Handler"] == "lambda.worker.handler.handler"
    routes = {(e["Properties"]["Method"], e["Properties"]["Path"])
              for e in fn["Events"].values()}
    assert routes == {("GET", "/search"), ("GET", "/search/deezer"),
                      ("POST", "/lists"), ("GET", "/lists/{job_id}")}
    env = fn["Environment"]["Variables"]
    assert env["TYPESAFE_API_KEY_PARAM"] == "TypeSafeApiKeyParamName"
    assert env["JOB_BUCKET"] == "JobBucket"


def test_job_bucket_expires_records_after_a_day():
    tpl = _template()
    rules = tpl["Resources"]["JobBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    assert any(r.get("ExpirationInDays") == 1 and r.get("Prefix") == "jobs/"
               for r in rules)


def test_typesafe_key_is_a_parameter_reference_not_a_value():
    tpl = _template()
    param = tpl["Parameters"]["TypeSafeApiKeyParamName"]
    assert param["Default"] == "/empwifi/typesafe-api-key"
    text = (ROOT / "template.yaml").read_text(encoding="utf-8")
    # The parameter NAME may appear; no key-shaped value may.
    assert not re.search(r"jev[-_][A-Za-z0-9]{16,}", text)
