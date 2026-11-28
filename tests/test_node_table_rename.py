"""The node table is called ``nodes``.

It was ``ollama_nodes`` from the time every node was an Ollama server; it has
long held vLLM, Bedrock, Cursor and Antigravity nodes as well.
"""

import importlib.util
from pathlib import Path

from app.database import Base
from app.models_db import OllamaNode


def _load_migration():
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    path = versions / "c5d7e9f1a3b2_rename_ollama_nodes_to_nodes.py"
    spec = importlib.util.spec_from_file_location("rename_nodes_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_node_model_maps_to_the_nodes_table():
    assert OllamaNode.__tablename__ == "nodes"
    assert "nodes" in Base.metadata.tables
    assert "ollama_nodes" not in Base.metadata.tables


def test_every_foreign_key_to_a_node_points_at_the_renamed_table():
    targets = {
        fk.target_fullname
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
    }

    assert not [t for t in targets if t.startswith("ollama_nodes.")]
    assert "nodes.id" in targets


def test_tables_that_reference_nodes():
    referencing = sorted(
        table.name
        for table in Base.metadata.tables.values()
        if any(fk.column.table.name == "nodes" for fk in table.foreign_keys)
    )

    assert referencing == [
        "model_group_member_nodes", "model_mapping_nodes", "model_price_bindings", "model_routing_rules",
        "node_load_metrics", "node_models", "user_activity_logs", "user_node_models", "user_nodes",
    ]


def test_migration_renames_the_table_and_back(monkeypatch):
    migration = _load_migration()
    renames = []
    monkeypatch.setattr(migration.op, "rename_table", lambda old, new: renames.append((old, new)))

    migration.upgrade()
    migration.downgrade()

    assert renames == [("ollama_nodes", "nodes"), ("nodes", "ollama_nodes")]
    assert migration.down_revision == "b4c6d8e0f2a1"
