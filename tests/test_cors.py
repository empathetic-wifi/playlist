"""CORS: the frontend at playlist.empatheticwifi.com calls the API
cross-origin, so the template must allow exactly that origin — and
config.yaml is the canonical home of the value, with the template's
CorsAllowOrigin parameter mirroring it. These tests pin both halves
and fail if they drift apart."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ORIGIN = "https://playlist.empatheticwifi.com"


class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that tolerates CloudFormation intrinsic tags
    (!Ref, !Sub, !GetAtt, ...) by constructing the underlying node."""


def _construct_intrinsic(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CfnLoader.add_multi_constructor("!", _construct_intrinsic)


def _template():
    return yaml.load((ROOT / "template.yaml").read_text(), Loader=_CfnLoader)


def test_config_holds_the_canonical_origin():
    from playlist.config import load_config
    assert load_config()["api"]["cors_allow_origin"] == ORIGIN


def test_template_parameter_mirrors_config():
    param = _template()["Parameters"]["CorsAllowOrigin"]
    assert param["Default"] == ORIGIN


def test_api_cors_allows_frontend_origin_methods_headers():
    cors = _template()["Globals"]["Api"]["Cors"]
    # The origin comes from the parameter (never a bare "*").
    assert "CorsAllowOrigin" in str(cors["AllowOrigin"])
    assert cors["AllowOrigin"] != "*"
    for method in ("GET", "POST", "OPTIONS"):
        assert method in cors["AllowMethods"]
    # The only non-simple header the frontend sends (POST /universes).
    assert "Content-Type" in cors["AllowHeaders"]


def test_gateway_responses_carry_cors_header():
    resources = _template()["Resources"]
    for name, rtype in (("GatewayResponse4XX", "DEFAULT_4XX"),
                        ("GatewayResponse5XX", "DEFAULT_5XX")):
        res = resources[name]
        assert res["Type"] == "AWS::ApiGateway::GatewayResponse"
        assert res["Properties"]["ResponseType"] == rtype
        header = res["Properties"]["ResponseParameters"][
            "gatewayresponse.header.Access-Control-Allow-Origin"]
        assert "CorsAllowOrigin" in str(header)
