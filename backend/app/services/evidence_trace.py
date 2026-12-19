"""Request-scoped evidence ledger (issue #1343).

An :class:`EvidenceLedger` records, per named pipeline stage, the ordered
chunk identities that survived that stage, so one question can be traced from
the first search to the cited answer. It holds identifiers, ranks and
revision hashes only — never query, chunk or answer text.

Stages are recorded where the code runs them: ``query()`` records its own
stages on a local ledger, and binds the ledger with :func:`bind_ledger` around
the non-yielding retrieval calls (``_execute_retrieval``,
``DocumentRetrievalService.filter_relevant``, the agentic planner) so those
record through :func:`record_stage` without any signature change.

:meth:`EvidenceLedger.first_omission` answers "where did this passage go?":
``scope`` (outside the selected documents), a pre-search gate
(``wiki_gate``/``maintenance``/``search_error``), ``absent`` (never surfaced
and not indexed in the vault), ``search_cutoff`` (indexed but never surfaced
by the search), the first stage after which it is gone, or ``None`` when it
survived every recorded stage.

:meth:`EvidenceLedger.to_dict` is the serialized form (``trace.evidence``).
Its ``omissions`` map names the first omission of every passage the first
stage surfaced (``null`` = it survived), and ``indexed_file_ids`` is the
indexed-file snapshot of the vault the request was authorized for, so the
omission of ANY target can be read from the payload alone: a set ``gate``;
else ``scope`` for a file outside ``scope_file_ids``; else the
``omissions`` entry; else ``search_cutoff`` when the file is in
``indexed_file_ids``, otherwise ``absent``. Comparing that per-target answer
across the payloads of two paths (chat, selected chat, agent, POST /search)
gives the stage where they first diverge for that target.

:func:`first_divergence` makes that comparison on two ledgers (rebuilt with
:meth:`EvidenceLedger.from_dict`); the live eval runner uses it to attribute a
baseline-to-candidate retrieval regression to a stage.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

# Pre-search gates: nothing was searched, so every passage is omitted there.
GATE_STAGES: Tuple[str, ...] = ("scope", "wiki_gate", "maintenance", "search_error")

# One canonical order over every path. A path records only the stages it runs;
# a stage it never records is "not applicable" for that path.
CANONICAL_STAGES: Tuple[str, ...] = GATE_STAGES + (
    "search",
    "fuse",
    "rerank",
    "token_pack",
    "top_k_cap",
    "subquery_fuse",
    "agent_rounds",
    "identity_dedup",
    "initial_cap",
    "consolidated_rerank",
    "supersession",
    "visibility",
    "threshold",
    "group_dedup",
    "window_expand",
    "feedback_rerank",
    "distill",
    "parent_expand",
    "prompt_shed",
    "cited",
)

# Stages that merge per-child results; a target lost there is attributed to
# the latest stage that dropped it inside the children (sub-queries, or the
# agentic RetrievalTool rounds).
_MERGE_STAGES = frozenset({"subquery_fuse", "agent_rounds"})

_ACTIVE_LEDGER: ContextVar[Optional["EvidenceLedger"]] = ContextVar(
    "evidence_ledger", default=None
)


def row_identity(row: Any) -> Tuple[str, str]:
    """Return ``(chunk_id, file_id)`` for a raw search row, a RAGSource, or
    an already-recorded ``(chunk_id, file_id)`` pair."""
    if isinstance(row, tuple):
        return str(row[0] or ""), str(row[1] or "")
    if isinstance(row, dict):
        metadata = row.get("metadata")
        chunk_id = row.get("id") or (
            metadata.get("_chunk_id") if isinstance(metadata, dict) else None
        )
        file_id = row.get("file_id")
    else:
        metadata = getattr(row, "metadata", None) or {}
        chunk_id = metadata.get("_chunk_id") or metadata.get("chunk_uid")
        file_id = getattr(row, "file_id", None)
    return str(chunk_id or ""), "" if file_id is None else str(file_id)


def chunk_hash8(chunk_id: str, file_id: str) -> Optional[str]:
    """The revision hash embedded in a reupload-safe chunk id, if any."""
    from app.services.document_retrieval import _extract_reupload_hash

    return _extract_reupload_hash(chunk_id, file_id) if chunk_id and file_id else None


class EvidenceLedger:
    """Ordered chunk identities per stage for one retrieval request."""

    def __init__(self) -> None:
        self.stages: Dict[str, List[Tuple[str, str]]] = {}
        # Per-stage id sets (kept in step with ``stages`` by record/reset) so
        # membership checks are O(1) instead of a scan per lookup.
        self._chunk_ids: Dict[str, Set[str]] = {}
        self._file_ids: Dict[str, Set[str]] = {}
        self.gate: Optional[str] = None
        self.scope_file_ids: Optional[Set[str]] = None
        # Snapshot of the vault's indexed files (not serialized); separates
        # ``absent`` from ``search_cutoff``.
        self.indexed_file_ids: Optional[Set[str]] = None
        self.labels: Dict[str, str] = {}
        self.revisions: Dict[str, Dict[str, Optional[str]]] = {}
        self.children: Dict[str, "EvidenceLedger"] = {}

    def record(self, stage: str, rows: Iterable[Any]) -> None:
        """Append the rows that survived ``stage`` (first occurrence wins)."""
        entries = self.stages.setdefault(stage, [])
        seen = self._chunk_ids.setdefault(stage, set())
        files = self._file_ids.setdefault(stage, set())
        for row in rows:
            chunk_id, file_id = row_identity(row)
            if chunk_id and chunk_id in seen:
                continue
            seen.add(chunk_id)
            files.add(file_id)
            entries.append((chunk_id, file_id))

    def reset(self) -> None:
        """Start over (a fallback retrieval begins a fresh ledger)."""
        self.stages.clear()
        self._chunk_ids.clear()
        self._file_ids.clear()
        self.children.clear()
        self.gate = None

    def child(self, key: str) -> "EvidenceLedger":
        ledger = EvidenceLedger()
        self.children[key] = ledger
        return ledger

    def _contains(self, stage: str, chunk_id: Optional[str], file_id: Optional[str]) -> bool:
        if stage not in self.stages:
            return False
        if chunk_id:
            return chunk_id in self._chunk_ids.get(stage, ())
        return file_id in self._file_ids.get(stage, ())

    def rank(
        self, stage: str, *, chunk_id: Optional[str] = None, file_id: Optional[str] = None
    ) -> Optional[int]:
        """1-based passage rank (by chunk id) or file rank (by distinct file)."""
        entries = self.stages.get(stage, [])
        if chunk_id:
            for index, (cid, _) in enumerate(entries, start=1):
                if cid == chunk_id:
                    return index
            return None
        files = list(dict.fromkeys(fid for _, fid in entries))
        return files.index(file_id) + 1 if file_id in files else None

    def _gate_blocks(self, gate: str, file_id: Optional[str]) -> bool:
        if gate == "scope":
            return (
                self.scope_file_ids is not None
                and file_id is not None
                and file_id not in self.scope_file_ids
            )
        return self.gate == gate

    def first_omission(
        self, *, chunk_id: Optional[str] = None, file_id: Optional[str] = None
    ) -> Optional[str]:
        """First stage after which the target is gone (see module docstring)."""
        file_id = file_id or _file_id_from_chunk(chunk_id)
        for gate in GATE_STAGES:
            if self._gate_blocks(gate, file_id):
                return gate
        previous: Optional[bool] = None
        for stage in self.stages:
            present = self._contains(stage, chunk_id, file_id)
            if previous is None and not present:
                indexed = self.indexed_file_ids
                return "search_cutoff" if indexed and file_id in indexed else "absent"
            if previous and not present:
                if stage in _MERGE_STAGES:
                    return self._child_omission(chunk_id, file_id) or stage
                return stage
            previous = present
        return None

    def _child_omission(self, chunk_id: Optional[str], file_id: Optional[str]) -> Optional[str]:
        """Latest per-sub-query stage that dropped a target no sub-query kept."""
        order = {stage: index for index, stage in enumerate(CANONICAL_STAGES)}
        stages = [
            child.first_omission(chunk_id=chunk_id, file_id=file_id)
            for child in self.children.values()
            if child.stages and child._contains(next(iter(child.stages)), chunk_id, file_id)
        ]
        stages = [stage for stage in stages if stage in order]
        return max(stages, key=order.__getitem__) if stages else None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EvidenceLedger":
        """Rebuild a ledger from :meth:`to_dict` output (``omissions`` is
        derived, so it is recomputed rather than read)."""
        ledger = cls()
        for stage, entries in data["stages"].items():
            ledger.record(
                stage, ((entry["chunk_id"], entry["file_id"]) for entry in entries)
            )
        ledger.gate = data.get("gate")
        for name in ("scope_file_ids", "indexed_file_ids"):
            value = data.get(name)
            setattr(ledger, name, set(value) if value is not None else None)
        ledger.labels = dict(data.get("labels") or {})
        ledger.revisions = {
            key: dict(value) for key, value in (data.get("revisions") or {}).items()
        }
        ledger.children = {
            key: cls.from_dict(child) for key, child in (data.get("children") or {}).items()
        }
        return ledger

    def to_dict(self) -> Dict[str, Any]:
        first = next(iter(self.stages.values()), [])
        return {
            "gate": self.gate,
            "scope_file_ids": sorted(self.scope_file_ids) if self.scope_file_ids is not None else None,
            "stages": {
                stage: [
                    {"chunk_id": chunk_id, "file_id": file_id, "rank": index}
                    for index, (chunk_id, file_id) in enumerate(entries, start=1)
                ]
                for stage, entries in self.stages.items()
            },
            "indexed_file_ids": (
                sorted(self.indexed_file_ids) if self.indexed_file_ids is not None else None
            ),
            "labels": dict(self.labels),
            "revisions": {key: dict(value) for key, value in self.revisions.items()},
            "omissions": {
                chunk_id: self.first_omission(chunk_id=chunk_id)
                for chunk_id, _ in first
                if chunk_id
            },
            "children": {key: child.to_dict() for key, child in self.children.items()},
        }


def _file_id_from_chunk(chunk_id: Optional[str]) -> Optional[str]:
    return chunk_id.split("_", 1)[0] if chunk_id and "_" in chunk_id else None


def first_divergence(
    reference: EvidenceLedger,
    other: EvidenceLedger,
    *,
    chunk_id: Optional[str] = None,
    file_id: Optional[str] = None,
) -> Optional[str]:
    """First canonical stage where the target's presence differs between two runs.

    Gates compare first; afterwards only stages recorded on BOTH ledgers are
    compared (a stage one path never runs is not applicable there). A
    divergence at a merge stage (``subquery_fuse``/``agent_rounds``) is
    attributed, like :meth:`EvidenceLedger.first_omission`, to the latest
    child stage that dropped the target on the side that lost it.
    """
    file_id = file_id or _file_id_from_chunk(chunk_id)
    for gate in GATE_STAGES:
        if reference._gate_blocks(gate, file_id) != other._gate_blocks(gate, file_id):
            return gate
    for stage in CANONICAL_STAGES[len(GATE_STAGES):]:
        if stage in reference.stages and stage in other.stages:
            kept = reference._contains(stage, chunk_id, file_id)
            if kept != other._contains(stage, chunk_id, file_id):
                if stage in _MERGE_STAGES:
                    lost = other if kept else reference
                    return lost._child_omission(chunk_id, file_id) or stage
                return stage
    return None


def active_ledger() -> Optional[EvidenceLedger]:
    return _ACTIVE_LEDGER.get()


def record_stage(stage: str, rows: Iterable[Any]) -> None:
    """Record ``rows`` on the bound ledger; a no-op when none is bound."""
    ledger = _ACTIVE_LEDGER.get()
    if ledger is not None:
        ledger.record(stage, rows)


@contextmanager
def bind_ledger(ledger: Optional[EvidenceLedger]) -> Iterator[Optional[EvidenceLedger]]:
    """Bind ``ledger`` for a non-yielding call; reset in the same context."""
    token = _ACTIVE_LEDGER.set(ledger)
    try:
        yield ledger
    finally:
        _ACTIVE_LEDGER.reset(token)


__all__ = [
    "CANONICAL_STAGES",
    "EvidenceLedger",
    "GATE_STAGES",
    "active_ledger",
    "bind_ledger",
    "chunk_hash8",
    "first_divergence",
    "record_stage",
    "row_identity",
]
