from pantry.models_api import humanize_package_id, preferred_model_id, short_model_label
from pantry.resolve import find_by_model_string
from pantry.schemas import PackageManifest, QualityTier, RuntimeInfo


def _pkg(pid: str, aliases: list[str] | None = None, **kwargs) -> PackageManifest:
    return PackageManifest(
        id=pid,
        family=kwargs.get("family", "qwen2.5"),
        role=kwargs.get("role", "chat"),
        params_b=kwargs.get("params_b", 7.0),
        quality_tier=QualityTier.standard,
        modalities=["text"],
        aliases=aliases or [],
        runtime=RuntimeInfo(primary="mlx"),
    )


def test_humanize_strips_local_and_tier_suffix():
    assert (
        humanize_package_id("local.qwen2.5-32b-instruct-4bit.standard.v1")
        == "qwen2.5-32b-instruct-4bit"
    )
    assert humanize_package_id("vdplabs.flux1-schnell.standard.v1") == "flux1-schnell"


def test_preferred_id_uses_alias_when_present():
    man = _pkg("vdplabs.qwen25-7b.standard.v1", aliases=["chat-standard", "qwen-7b"])
    assert preferred_model_id(man) == "chat-standard"
    assert short_model_label(man) == "chat-standard"


def test_preferred_id_humanizes_alias_less_local_pack():
    man = _pkg("local.qwen2.5-32b-instruct-4bit.standard.v1", aliases=[])
    assert preferred_model_id(man) == "qwen2.5-32b-instruct-4bit"


def test_find_by_model_string_resolves_humanized_label():
    packs = [
        _pkg("local.qwen2.5-32b-instruct-4bit.standard.v1", aliases=[]),
        _pkg("vdplabs.demo.standard.v1", aliases=["chat-standard"]),
    ]
    hit = find_by_model_string("qwen2.5-32b-instruct-4bit", packs)
    assert hit is not None
    assert hit.id == "local.qwen2.5-32b-instruct-4bit.standard.v1"
    assert find_by_model_string("chat-standard", packs).id == "vdplabs.demo.standard.v1"
    assert find_by_model_string(packs[0].id, packs).id == packs[0].id
