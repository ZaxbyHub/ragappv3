from __future__ import annotations

import json
import sqlite3

from general_chat.segments import (
    MAX_INDEXED_CHARS,
    MAX_SEGMENT_BYTES,
    build_message_segments,
)
from general_chat.store import GeneralStore
from general_chat.turns import prior_turn


def _source(source_id: int = 1, *, url: str = "https://example.test/report", digest: str = "a" * 64) -> dict:
    return {
        "id": source_id,
        "title": "Source report",
        "url": url,
        "content_digest": digest,
        "location": "paragraph 4",
        "passage": "The relevant passage is kept in sources_json.",
    }


def _utf16(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def test_build_message_segments_keeps_stable_references_out_of_code_and_preserves_ids() -> None:
    content = "😀 The notice lists the date. [1]\n`snake[1]`\n```python\r\nsnake[0][1]\r\n```\r\n"
    original_sources = [_source()]

    sources, index = build_message_segments(content, original_sources, message_key="a" * 32)

    assert content == "😀 The notice lists the date. [1]\n`snake[1]`\n```python\r\nsnake[0][1]\r\n```\r\n"
    assert sources[0]["id"] == 1
    assert sources[0]["stable_id"].startswith("src_")
    assert index["version"] == 1
    assert len(index["references"]) == 1
    reference = index["references"][0]
    assert reference["start"] == _utf16(content[: content.index("[1]")])
    assert reference["end"] == _utf16(content[: content.index("[1]") + 3])
    assert reference["source_id"] == sources[0]["stable_id"]
    assert reference["claim_id"] == index["claims"][0]["id"]
    assert "passage" not in index["references"][0]
    assert "The relevant passage" not in json.dumps(index)
    assert any(span["kind"] == "code" for span in index["spans"])
    assert len(json.dumps(index).encode("utf-8")) <= MAX_SEGMENT_BYTES


def test_build_message_segments_skips_unknown_ids_markdown_labels_and_code() -> None:
    content = (
        "Known fact. [1]\n"
        "Unknown fact. [8]\n"
        "Link label [1](https://example.test/report)\n"
        "Reference definition [1]: https://example.test/report\n"
        "Array indexes snake[0][1].\n"
        "`A literal [1]`\n"
        "~~~text\nA fenced [1]\n~~~\n"
    )

    sources, index = build_message_segments(content, [_source()])

    assert len(index["references"]) == 1
    assert index["references"][0]["source_id"] == sources[0]["stable_id"]
    assert index["references"][0]["start"] == _utf16(content[: content.index("[1]")])


def test_build_message_segments_binds_citations_before_punctuation_in_lists() -> None:
    content = "The board approved it [1]. Another item [2].\n- List item [1][2].\n"
    sources = [_source(1), _source(2, url="https://example.test/second")]

    prepared, index = build_message_segments(content, sources)

    assert [item["source_id"] for item in index["references"]] == [
        prepared[0]["stable_id"], prepared[1]["stable_id"],
        prepared[0]["stable_id"], prepared[1]["stable_id"],
    ]
    assert index["references"][0]["claim_id"] != index["references"][1]["claim_id"]
    assert index["references"][2]["claim_id"] == index["references"][3]["claim_id"]
    assert index["claims"][0]["start"] == 0
    list_claim = index["claims"][2]
    assert list_claim["start"] == _utf16(content[: content.index("List item")])


def test_stable_source_identity_does_not_depend_on_display_number() -> None:
    first, _ = build_message_segments("Claim. [1]", [_source(1)])
    second, _ = build_message_segments("Claim. [9]", [_source(9)])

    assert first[0]["id"] == 1
    assert second[0]["id"] == 9
    assert first[0]["stable_id"] == second[0]["stable_id"]


def test_oversized_content_gets_a_bounded_mixed_span_without_references() -> None:
    content = "x" * (MAX_INDEXED_CHARS + 1)

    _, index = build_message_segments(content, [_source()])

    assert index["version"] == 1
    assert len(index["spans"]) == 1
    assert index["spans"][0]["kind"] == "mixed"
    assert index["references"] == []
    assert len(json.dumps(index).encode("utf-8")) <= MAX_SEGMENT_BYTES


def test_store_branch_and_turn_replay_preserve_the_same_segment_index(tmp_path) -> None:
    owner = "segments-owner"
    store = GeneralStore(tmp_path)
    thread = store.create_thread(owner, saved=True)
    content = "The board approved the notice [1]."
    sources, index = build_message_segments(content, [_source()])
    request_key = "segments-request"
    fingerprint = "f" * 64

    assert store.append_message(owner, thread["id"], "user", "What did the board approve?", turn_key=request_key, fingerprint=fingerprint)
    assert store.append_message(
        owner,
        thread["id"],
        "assistant",
        content,
        sources=sources,
        segments=index,
        turn_key=request_key,
        fingerprint=fingerprint,
        turn_trace=[{"type": "delta", "end": len(content)}],
    )

    detail = store.get_thread(owner, thread["id"], include_ids=True)
    assert detail is not None
    assistant = detail["messages"][-1]
    assert assistant["content"] == content
    assert assistant["segments"] == index
    replay = prior_turn(store, owner, thread["id"], request_key, fingerprint, after=0)
    assert replay is not None
    assert replay[-1]["type"] == "done"
    assert replay[-1]["segments"] == index

    branch = store.branch_thread(owner, thread["id"])
    assert branch is not None
    branched = store.get_thread(owner, branch["id"])
    assert branched is not None
    assert branched["messages"][-1]["content"] == content
    assert branched["messages"][-1]["segments"] == index


def test_legacy_message_without_index_keeps_legacy_shape(tmp_path) -> None:
    owner = "legacy-owner"
    store = GeneralStore(tmp_path)
    thread = store.create_thread(owner)
    content = "Legacy answer. [1]"
    request_key = "legacy-request"
    fingerprint = "e" * 64
    store.append_message(owner, thread["id"], "user", "Question", turn_key=request_key, fingerprint=fingerprint)
    store.append_message(
        owner,
        thread["id"],
        "assistant",
        content,
        sources=[_source()],
        turn_key=request_key,
        fingerprint=fingerprint,
        turn_trace=[{"type": "delta", "end": len(content)}],
    )
    with store._connection() as conn:
        conn.execute(
            "UPDATE messages SET segments_json = NULL WHERE thread_id = ? AND role = 'assistant'",
            (thread["id"],),
        )

    detail = store.get_thread(owner, thread["id"])
    assert detail is not None
    assert detail["messages"][-1]["content"] == content
    assert "segments" not in detail["messages"][-1]
    replay = prior_turn(store, owner, thread["id"], request_key, fingerprint, after=0)
    assert replay is not None
    assert replay[-1]["type"] == "done"
    assert "segments" not in replay[-1]


def test_existing_messages_table_migrates_with_an_optional_segment_column(tmp_path) -> None:
    root = tmp_path / "general-chat"
    root.mkdir()
    db_path = root / "threads.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, "
            "role TEXT NOT NULL, content TEXT NOT NULL, sources_json TEXT NOT NULL DEFAULT '[]', "
            "queries_json TEXT NOT NULL DEFAULT '[]')"
        )

    store = GeneralStore(tmp_path)
    with store._connection() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}

    assert "segments_json" in columns
