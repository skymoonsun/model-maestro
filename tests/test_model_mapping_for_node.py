"""Which real model name a display name stands for, per node.

A display name can have several mappings: the same client-visible model may
be called differently on different nodes. Each mapping is either global
(every node) or pinned to specific nodes.
"""

import json

from app.config import ModelMappingManager


def _manager(*rows, tmp_path=None) -> ModelMappingManager:
    m = ModelMappingManager(cache_dir=str(tmp_path)) if tmp_path else ModelMappingManager()
    m._index_rows([_row(*row) for row in rows])
    return m


def _row(display_name, real_name, node_ids=(), context_length=None, capabilities=None):
    return {
        "display_name": display_name, "real_name": real_name, "node_ids": list(node_ids),
        "context_length": context_length, "capabilities": capabilities,
    }


# --- one mapping per display name (unchanged behaviour) ----------------------

def test_mapping_without_node_restriction_applies_globally() -> None:
    m = _manager(("serve:latest", "serve:cloud"))

    assert m.get_real_model_name_for_node("serve", None) == "serve:cloud"
    assert m.get_real_model_name_for_node("serve", 99) == "serve:cloud"


def test_mapping_with_node_restriction_only_on_allowed_nodes() -> None:
    m = _manager(("serve:latest", "serve:cloud", [1, 2]))

    assert m.get_real_model_name_for_node("serve", None) == "serve"
    assert m.get_real_model_name_for_node("serve", 99) == "serve"
    assert m.get_real_model_name_for_node("serve", 1) == "serve:cloud"


def test_restriction_of_a_latest_row_is_visible_for_the_tagless_name() -> None:
    m = _manager(("deepseek-v4-pro:latest", "deepseek-v4-pro:cloud", [42]))

    assert m.get_real_model_name_for_node("deepseek-v4-pro", 13) == "deepseek-v4-pro"
    assert m.get_real_model_name_for_node("deepseek-v4-pro", 42) == "deepseek-v4-pro:cloud"
    assert m.get_restricted_node_ids("deepseek-v4-pro") == [42]


def test_restriction_of_a_tagless_row_is_visible_for_the_latest_name() -> None:
    m = _manager(("deepseek-v4-pro", "deepseek-v4-pro:cloud", [7]))

    assert m.get_restricted_node_ids("deepseek-v4-pro:latest") == [7]


def test_unmapped_name_is_passed_through() -> None:
    m = _manager(("serve", "serve:cloud"))

    assert m.get_real_model_name("other") == "other"
    assert m.get_real_model_name_for_node("other", 1) == "other"
    assert m.get_restricted_node_ids("other") is None
    assert m.get_all_real_names("other") == ["other"]


# --- several mappings for one display name -----------------------------------

def test_each_node_gets_the_real_name_mapped_for_it() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1]),
        ("gpt-oss", "openai/gpt-oss-120b", [2, 3]),
    )

    assert m.get_real_model_name_for_node("gpt-oss", 1) == "gpt-oss:120b-cloud"
    assert m.get_real_model_name_for_node("gpt-oss", 3) == "openai/gpt-oss-120b"


def test_mapping_pinned_to_a_node_wins_over_the_global_one() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud"),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
    )

    assert m.get_real_model_name_for_node("gpt-oss", 2) == "openai/gpt-oss-120b"
    assert m.get_real_model_name_for_node("gpt-oss", 9) == "gpt-oss:120b-cloud"
    assert m.get_real_model_name_for_node("gpt-oss", None) == "gpt-oss:120b-cloud"


def test_node_outside_every_pinned_mapping_gets_the_display_name() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1]),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
    )

    assert m.get_real_model_name_for_node("gpt-oss", 9) == "gpt-oss"
    assert m.get_real_model_name_for_node("gpt-oss", None) == "gpt-oss"


def test_routing_is_limited_to_the_union_of_pinned_nodes() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [3, 1]),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
    )

    assert m.get_restricted_node_ids("gpt-oss") == [1, 2, 3]


def test_a_global_mapping_lifts_the_routing_restriction() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud"),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
    )

    assert m.get_restricted_node_ids("gpt-oss") is None


def test_every_real_name_of_a_display_name_is_known() -> None:
    m = _manager(
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("gpt-oss", "gpt-oss:120b-cloud"),
    )

    assert m.get_all_real_names("gpt-oss") == ["openai/gpt-oss-120b", "gpt-oss:120b-cloud"]


def test_real_name_without_a_node_prefers_the_global_mapping() -> None:
    m = _manager(
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("gpt-oss", "gpt-oss:120b-cloud"),
    )

    assert m.get_real_model_name("gpt-oss") == "gpt-oss:120b-cloud"


def test_real_name_without_a_node_is_the_first_mapping_when_none_is_global() -> None:
    m = _manager(
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("gpt-oss", "gpt-oss:120b-cloud", [1]),
    )

    assert m.get_real_model_name("gpt-oss") == "openai/gpt-oss-120b"


def test_every_real_name_leads_back_to_the_display_name() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1]),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("oss-alias", "gpt-oss:120b-cloud"),
    )

    assert m.get_display_model_name("openai/gpt-oss-120b") == "gpt-oss"
    assert m.get_all_display_names_for_real_name("gpt-oss:120b-cloud") == ["gpt-oss", "oss-alias"]


def test_flat_view_has_one_entry_per_display_name() -> None:
    m = _manager(
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("gpt-oss", "gpt-oss:120b-cloud"),
        ("serve", "serve:cloud"),
    )

    assert m.get_all_mappings() == {"gpt-oss": "gpt-oss:120b-cloud", "serve": "serve:cloud"}


def test_all_real_names_are_listed_once() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1]),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        ("oss-alias", "gpt-oss:120b-cloud"),
    )

    assert m.all_real_names() == ["gpt-oss:120b-cloud", "openai/gpt-oss-120b"]


def test_first_mapping_with_a_value_describes_the_display_name() -> None:
    m = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1], None, None),
        ("gpt-oss", "openai/gpt-oss-120b", [2], 131072, ["completion", "tools"]),
        ("gpt-oss", "other/gpt-oss", [3], 65536, ["completion"]),
    )

    assert m.get_context_length("gpt-oss") == 131072
    assert m.get_capabilities("gpt-oss") == ["completion", "tools"]
    assert m.get_context_length("other/gpt-oss") == 131072


# --- snapshot file ------------------------------------------------------------

def test_snapshot_file_round_trips_several_mappings(tmp_path) -> None:
    saved = _manager(
        ("gpt-oss", "gpt-oss:120b-cloud", [1], 131072, ["completion"]),
        ("gpt-oss", "openai/gpt-oss-120b", [2]),
        tmp_path=tmp_path,
    )
    saved._save_to_cache_file()

    loaded = ModelMappingManager(cache_dir=str(tmp_path))
    assert loaded._load_from_cache_file() is True

    assert loaded.get_real_model_name_for_node("gpt-oss", 2) == "openai/gpt-oss-120b"
    assert loaded.get_restricted_node_ids("gpt-oss") == [1, 2]
    assert loaded.get_context_length("gpt-oss") == 131072
    assert loaded.get_display_model_name("openai/gpt-oss-120b") == "gpt-oss"


def test_snapshot_file_from_an_older_version_still_loads(tmp_path) -> None:
    (tmp_path / "model_mappings.json").write_text(json.dumps({
        "mappings": {"serve:latest": "serve:cloud", "free": "free:cloud"},
        "reverse_mappings": {"serve:cloud": ["serve:latest"], "free:cloud": "free"},
        "context_lengths": {"serve:latest": 4096},
        "capabilities": {},
        "mapping_node_ids": {"serve:latest": [1, 2]},
    }))

    m = ModelMappingManager(cache_dir=str(tmp_path))
    assert m._load_from_cache_file() is True

    assert m.get_real_model_name_for_node("serve", 1) == "serve:cloud"
    assert m.get_real_model_name_for_node("serve", 9) == "serve"
    assert m.get_real_model_name_for_node("free", 9) == "free:cloud"
    assert m.get_display_model_name("free:cloud") == "free"
    assert m.get_context_length("serve:latest") == 4096


def test_nothing_outside_the_manager_reads_its_private_mapping_table() -> None:
    """``_mappings`` holds a list of mappings per display name; callers that
    assumed one real name per display name must use the public lookups."""
    import re
    from pathlib import Path

    private_table = re.compile(r"\._mappings\b|\._mapping_node_ids\b")
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = [
        f"{path.relative_to(app_dir)}:{number}"
        for path in sorted(app_dir.rglob("*.py"))
        if path.name != "config.py"
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if private_table.search(line)
    ]

    assert offenders == []
