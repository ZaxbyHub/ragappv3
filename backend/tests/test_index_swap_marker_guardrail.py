"""Scope-bounded defect-class guards for live vector replacements (T-D)."""

import ast
from pathlib import Path

_SERVICE = Path(__file__).resolve().parents[1] / "app" / "services" / "vector_store.py"
_TREE = ast.parse(_SERVICE.read_text(encoding="utf-8"))
_CLASS = next(
    node for node in _TREE.body
    if isinstance(node, ast.ClassDef) and node.name == "VectorStore"
)
_METHODS = {
    node.name: node
    for node in _CLASS.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}


def _calls(method):
    return [
        node for node in ast.walk(_METHODS[method])
        if isinstance(node, ast.Call)
    ]


def _name(call):
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _method_calls(method):
    calls = _calls(method)
    if any(
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "_validate_managed_repair_owner"
        for call in calls
    ):
        calls.extend(
            node for node in _calls("_validate_managed_repair_owner")
            if node not in calls
        )
    return calls


def _drop_lines(method, table_name):
    lines = []
    for call in _calls(method):
        if _name(call) != "drop_table" or not call.args:
            continue
        arg = call.args[0]
        if isinstance(arg, ast.Constant) and arg.value == table_name:
            lines.append(call.lineno)
    return lines


def test_both_live_data_replacements_announce_before_drop_and_finalize_after():
    for method in ("_swap_chunks_table_body", "_commit_dimension_rebuild_owned"):
        marker_lines = [
            call.lineno for call in _calls(method)
            if _name(call) == "mark_index_swap_replacement_started"
        ]
        drop_lines = _drop_lines(method, "chunks")
        finalize_lines = [
            call.lineno for call in _calls(method)
            if _name(call) == "_finalize_index_swap"
        ]
        assert marker_lines and drop_lines and finalize_lines, method
        assert min(marker_lines) < min(drop_lines) < min(finalize_lines), method


def test_schema_swap_pins_stage_before_mark_and_only_reclaims_after_terminal():
    method = "_swap_chunks_table_body"
    calls = _calls(method)
    intent_lines = [call.lineno for call in calls if _name(call) == "_record_swap_intent"]
    marker_lines = [
        call.lineno for call in calls
        if _name(call) == "mark_index_swap_replacement_started"
    ]
    final_lines = [call.lineno for call in calls if _name(call) == "_finalize_index_swap"]
    reclaim_lines = [
        call.lineno for call in calls
        if _name(call) == "drop_table"
        and call.args
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id == "CHUNKS_STAGING_TABLE"
    ]
    assert intent_lines and marker_lines and final_lines and reclaim_lines
    assert min(intent_lines) < min(marker_lines) < min(final_lines)
    assert any(line > min(final_lines) for line in reclaim_lines), (
        "successful swap must reclaim its referenced stage only after finalization"
    )


def test_dimension_abort_and_next_begin_preserve_referenced_temp_artifacts():
    begin = _METHODS["begin_dimension_rebuild"]
    abort = _METHODS["abort_dimension_rebuild"]
    begin_source = ast.get_source_segment(_SERVICE.read_text(encoding="utf-8"), begin)
    abort_source = ast.get_source_segment(_SERVICE.read_text(encoding="utf-8"), abort)
    assert "_reconcile_dimension_rebuild_state" in begin_source
    assert "refusing to reclaim dimension staging referenced by swap debt" in begin_source
    assert "index_swap_owner_claim" in begin_source
    assert "index_swap_owner_claim" in abort_source
    assert "retained" in abort_source and "handle.table_name" in abort_source


def test_repair_proves_owner_before_any_native_canonical_mutation():
    repair = _METHODS["_repair_managed_swap"]
    source = ast.get_source_segment(_SERVICE.read_text(encoding="utf-8"), repair)
    calls = _method_calls("_repair_managed_swap")
    validation_lines = [
        call.lineno for call in calls
        if _name(call) in {
            "validate_stale_index_swap_owner",
            "validate_terminal_index_swap_owner",
        }
    ]
    canonical_mutation_lines = [
        call.lineno for call in calls
        if _name(call) in {"drop_table", "create_table"}
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == "chunks"
    ]
    assert validation_lines and canonical_mutation_lines
    assert min(validation_lines) < min(canonical_mutation_lines)
    assert "_validate_managed_repair_owner" in source
    helper = _METHODS["_validate_managed_repair_owner"]
    helper_lines = [
        node.lineno for node in ast.walk(helper)
        if isinstance(node, ast.Call)
        and _name(node) in {
            "validate_stale_index_swap_owner",
            "validate_terminal_index_swap_owner",
        }
    ]
    assert helper_lines
    assert "final pre-drop owner proof changed" in source
    assert "final retained owner proof changed" in ast.get_source_segment(
        _SERVICE.read_text(encoding="utf-8"), repair
    )


def test_swap_intent_guards_handle_nullable_legacy_markers():
    source = _SERVICE.read_text(encoding="utf-8")
    assert 'get("intent", {}).get(' not in source
    assert 'isinstance(marker.get("intent"), dict)' in source


def test_zero_row_direct_drops_remain_in_explicit_empty_migration_branches():
    empty_rebuilds = (
        "migrate_add_vault_id",
        "migrate_add_chunk_scale",
        "migrate_add_sparse_embedding",
        "migrate_add_parent_window",
    )
    for method in empty_rebuilds:
        source = ast.get_source_segment(_SERVICE.read_text(encoding="utf-8"), _METHODS[method])
        assert "len(df) == 0" in source, method
        assert 'drop_table("chunks")' in source, method
        assert source.index("len(df) == 0") < source.index('drop_table("chunks")'), method
