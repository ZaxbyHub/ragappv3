"""Document retrieval service for RAG pipeline.

Handles document retrieval, filtering by relevance thresholds, and window expansion.
"""

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

# Matches the 8-hex-char hash produced by reupload_safe_order ID scheme.
# Requires at least one [a-f] letter so a purely numeric legacy chunk-scale
# segment (e.g. an 8-digit multi_scale_chunk_sizes value) can never be
# mistaken for a hash (PR #523 review PRR-008).
_RE_HASH8 = re.compile(r"^(?=[0-9a-f]{8}$)(?=[0-9a-f]*[a-f])[0-9a-f]{8}$")

# Floor for the similarity-score fallback in filter_relevant: records WITHOUT
# an explicit `_distance` carry a bare higher-is-better `score`, so their
# comparison is INVERTED relative to cosine distance (skip when score < floor).
# This floor is deliberately DECOUPLED from max_distance_threshold (the #36
# calibration raised that distance max 0.5 → 0.75): one constant must not serve
# two opposite polarities — sharing it made the 0.5→0.75 move silently drop
# 0.5–0.75 scores here (CI regression: test_rag_engine_vault_isolation).
# Active ONLY in default mode; when an operator explicitly sets
# max_distance_threshold=None, the legacy mode resolves the floor from
# relevance_threshold instead (see filter_relevant), preserving the
# test_rag_engine_filtering_adversarial legacy-score semantics. The #36
# calibration measured cosine DISTANCE only, so the calibration value never
# applies to this score polarity.
FALLBACK_SCORE_FLOOR = 0.5

from app.config import settings  # noqa: E402
from app.services.evidence_trace import record_stage  # noqa: E402
from app.services.vector_store import VectorStoreError  # noqa: E402

logger = logging.getLogger(__name__)

# Metadata keys whitelisted for wire emission (issue #480 A1 / PR #481 PRR-001).
# Producers (document_processor/chunking/schema_parser) write server-absolute paths
# (``file_path``/``source_file``) and internal ids into STORED chunk metadata, which
# backend code legitimately reads (snippet/id/dedup). Only these two keys are emitted
# to the API wire — the frontend reads no other metadata sub-key, and a whitelist
# (not a blocklist) prevents any FUTURE metadata key from leaking by default.
# Shared by every wire surface: to_source_metadata (chat/stream/history/agentic/eval)
# AND the /search + /search/chunks endpoints.
WIRE_METADATA_WHITELIST: frozenset = frozenset({"synthesized", "page_number"})


def whitelist_metadata_for_wire(metadata: Any) -> Dict[str, Any]:
    """Return only the wire-safe subset of a chunk metadata dict (issue #480 A1).

    Used by every wire-emitting surface (to_source_metadata, /search, chunk-context)
    so server-absolute paths (``file_path``/``source_file``) and internal ids never
    reach the API. Accepts a dict or a JSON string (parses defensively).
    """
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (json.JSONDecodeError, TypeError):
            return {}
    if not isinstance(metadata, dict):
        return {}
    return {k: v for k, v in metadata.items() if k in WIRE_METADATA_WHITELIST}


def sanitize_wire_filename(name: Any) -> str:
    """Reduce a stored filename/source path to a display basename (issue #480 A1).

    Producers may store server-absolute paths in ``source_file``/``file_path``.
    Never emit a filesystem path on the wire — reduce to a basename (POSIX or
    Windows separators). Falls back to ``"Unknown document"`` when the result is
    empty (e.g. a trailing-separator path) so the wire never carries an empty name.
    """
    if not isinstance(name, str) or not name:
        return "Unknown document"
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    return base or "Unknown document"


def _extract_reupload_hash(chunk_id: str, file_id: str) -> Optional[str]:
    """Return the 8-hex hash from a reupload-safe chunk ID, or None for legacy IDs.

    New format: {file_id}_{hash8}_{scale}_{idx}
    Legacy format: {file_id}_{scale}_{idx} or {file_id}_{idx}
    """
    prefix = f"{file_id}_"
    if not chunk_id.startswith(prefix):
        return None
    rest = chunk_id[len(prefix):]
    candidate = rest.split("_", 1)[0]
    return candidate if _RE_HASH8.fullmatch(candidate) else None


def attach_file_hashes(chunks, conn) -> None:
    """Stamp each chunk's answer-time ``files.file_hash`` snapshot (issue #800 AC8).

    Batched lookup: ONE ``SELECT id, file_hash FROM files WHERE id IN (...)``
    for every distinct file_id on the final chunk list, stamping
    ``chunk.metadata["_file_hash"]`` IN PLACE. Write-once per chunk: a chunk
    whose metadata already CARRIES the ``_file_hash`` key (hash OR the
    explicit None missing-marker) is skipped, so the candidate serialization
    snapshot survives a files-table replacement landing before the done
    serialization — the second call can never refresh it.

    Mismatch guard: when the chunk's reupload-safe id embeds a hash8 prefix
    that DISAGREES with the current table hash's first 8 chars, the SQLite
    row and the vector chunk describe different revisions — the snapshot is
    stamped as ``None`` (explicitly missing) rather than misattributing the
    table hash to the chunk. Missing file rows and NULL table hashes are
    likewise stamped ``None``.

    Args:
        chunks: iterable of RAGSource (mutated in place — metadata dict).
        conn: sqlite3 connection to the app database (synchronous; callers
            run it on the retrieval/serialization path, never the event loop).
    """
    chunk_list = list(chunks)
    file_ids = sorted(
        {c.file_id for c in chunk_list if c.file_id not in (None, "")}
    )
    if not file_ids:
        # Still record the missing-marker for un-identified chunks so the
        # write-once contract holds across repeated serialization.
        for chunk in chunk_list:
            if "_file_hash" not in chunk.metadata:
                chunk.metadata["_file_hash"] = None
        return
    placeholders = ",".join("?" for _ in file_ids)
    # Placeholders-only interpolation (same accepted shape as the vaults.py
    # IN clauses): the f-string contributes nothing but N '?' marks; every
    # value rides the parameter tuple.
    rows = conn.execute(
        f"SELECT id, file_hash FROM files WHERE id IN ({placeholders})",  # nosec B608 - placeholders-only IN clause; values are bound parameters
        tuple(file_ids),
    ).fetchall()
    table_hashes = {str(row[0]): row[1] for row in rows}
    for chunk in chunk_list:
        if "_file_hash" in chunk.metadata:
            continue  # write-once: the answer-time snapshot is immutable
        table_hash = table_hashes.get(str(chunk.file_id))
        if not table_hash:
            chunk.metadata["_file_hash"] = None
            continue
        stored_chunk_id = str(
            chunk.metadata.get("_chunk_id") or chunk.metadata.get("chunk_uid") or ""
        )
        embedded_hash8 = _extract_reupload_hash(stored_chunk_id, str(chunk.file_id))
        if embedded_hash8 and table_hash[:8] != embedded_hash8:
            # The chunk belongs to a superseded generation: emitting the
            # current table hash would misattribute the revision.
            chunk.metadata["_file_hash"] = None
            continue
        chunk.metadata["_file_hash"] = table_hash


# Issue #1343: retrieval visibility shared by query(), the eval/source
# helpers, the agentic RetrievalTool, MCP retrieval and POST /search.
def indexed_file_ids_for(conn, vault_id: Optional[int]) -> Set[str]:
    """File ids (as str) whose status is 'indexed', optionally per vault."""
    if vault_id is not None:
        rows = conn.execute(
            "SELECT id FROM files WHERE status='indexed' AND vault_id=?", (vault_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT id FROM files WHERE status='indexed'").fetchall()
    return {str(row[0]) for row in rows}


def superseded_file_ids_for(conn, vault_id: Optional[int]) -> Set[str]:
    """File ids (as str) hidden by a fully indexed successor in the same vault.

    ``files.supersedes_file_id`` is set on the NEWER file and names the older
    one. Only an ``indexed`` successor hides the older file; a ``partial``
    successor leaves it retrievable (the currency warning covers that case).
    """
    sql = (
        "SELECT DISTINCT old.id FROM files AS old "
        "JOIN files AS new ON new.supersedes_file_id = old.id "
        "AND new.vault_id = old.vault_id "
        "WHERE new.status = 'indexed'"
    )
    params: Tuple[Any, ...] = ()
    if vault_id is not None:
        sql += " AND old.vault_id = ?"
        params = (vault_id,)
    return {str(row[0]) for row in conn.execute(sql, params).fetchall()}


def exclude_superseded(
    rows: List[Dict[str, Any]],
    superseded_file_ids: Set[str],
    keep_file_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Drop raw search rows of superseded files (ledger stage ``supersession``).

    ``keep_file_ids`` are files the caller explicitly selected
    (``document_ids``): an explicit selection still retrieves a superseded file.
    """
    hidden = superseded_file_ids - (keep_file_ids or set())
    kept = [row for row in rows if str(row.get("file_id", "")) not in hidden]
    record_stage("supersession", kept)
    return kept


def _strip_reupload_hash(uid: str) -> str:
    """Remove the reupload-safe hash segment from a current-format chunk id.

    Current-format ids: {file_id}_{hash8}_{scale}_{index}
    Legacy ids:         {file_id}_{scale}_{index} or {file_id}_{index}

    Stripping the hash8 segment lets a current-format id and its legacy
    counterpart normalize to the same dedup key. Ids without a hash segment
    (legacy, or a 3-segment file id whose second segment is not hex8) are
    returned unchanged.
    """
    parts = uid.split("_")
    if len(parts) >= 4 and _RE_HASH8.fullmatch(parts[-3]):
        return "_".join(parts[:-3] + parts[-2:])
    return uid


def _normalize_uid_for_dedup(uid: str) -> str:
    """Strip hash and scale suffixes from chunk UIDs for deduplication.

    Multi-scale UIDs have format: {file_id}_{scale}_{index}
    Default UIDs have format: {file_id}_{index}
    Reupload-safe UIDs have format: {file_id}_{hash8}_{scale}_{index}

    This function first strips the reupload hash segment (new-format ids),
    then the scale component, so that "doc1_512_3" and "doc1_3" — and their
    hash-prefixed counterparts — are treated as the same chunk for
    deduplication purposes.
    """
    uid = _strip_reupload_hash(uid)
    # Try to parse as multi-scale: {file_id}_{scale}_{index}
    # The last segment should be a number (chunk_index)
    parts = uid.rsplit("_", 2)
    if len(parts) == 3:
        # Check if last part is a number (chunk_index)
        try:
            int(parts[2])
            # If last part is numeric, this could be multi-scale OR default with 3-part file_id
            # Check if middle part is a known scale pattern (numeric like "512", "1024", etc.)
            try:
                int(parts[1])
                # Middle part is also numeric → likely multi-scale: file_id_scale_index
                return f"{parts[0]}_{parts[2]}"
            except ValueError:
                # Middle part is not numeric → default UID with 3-part file_id
                return uid
        except ValueError:
            # Last part is not numeric → not a standard chunk UID
            return uid
    return uid


def _group_aware_dedup(
    sources: List["RAGSource"],
    per_doc_chunk_cap: int,
    unique_docs_in_top_k: int,
) -> List["RAGSource"]:
    """Group-aware dedup for final result list (Issue #12).

    Replaces UID-strip dedup that collapsed the best document's multiple strong
    chunks to a single entry.  This policy:
    - Preserves up to *per_doc_chunk_cap* chunks per document (default 5).
    - Caps breadth at *unique_docs_in_top_k* distinct documents (default 5).

    Sources are assumed to be in descending relevance order; iteration order is
    preserved so the final list is still ranked.

    Args:
        sources: Candidate RAGSource list, ranked by relevance.
        per_doc_chunk_cap: Maximum chunks allowed from the same document.
        unique_docs_in_top_k: Maximum distinct documents in the output.

    Returns:
        Filtered list respecting both caps.
    """
    selected: List["RAGSource"] = []
    count_per_doc: Dict[str, int] = {}
    selected_docs: Set[str] = set()

    for source in sources:
        file_id = source.file_id
        doc_count = count_per_doc.get(file_id, 0)

        # Cap: too many chunks already from this document
        if doc_count >= per_doc_chunk_cap:
            continue
        # Cap: already at max distinct docs and this is a new one
        if len(selected_docs) >= unique_docs_in_top_k and file_id not in selected_docs:
            continue

        selected.append(source)
        count_per_doc[file_id] = doc_count + 1
        selected_docs.add(file_id)

    return selected


def _coerce_metadata_dict(metadata: Any) -> Dict[str, Any]:
    """Coerce artifact metadata (dict or JSON string) to a dict, else {}.

    Multi-modal RAG proxies persist their identity nested inside the LanceDB
    ``metadata`` column, which `_normalize_metadata` later parses. During early
    retrieval stages (e.g. token packing in rag_engine) the metadata may still be
    a raw JSON string, so identity extraction must be defensive about the shape.
    """
    if isinstance(metadata, dict):
        return metadata
    if isinstance(metadata, str):
        try:
            parsed = json.loads(metadata)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def artifact_id_from_metadata(metadata: Any) -> Optional[str]:
    """Return the canonical opaque artifact id from proxy metadata, else None.

    Canonical identity is the ``atom_id`` persisted by #461; ``artifact_id`` is
    accepted as an alias so old/renamed rows are not lost.
    """
    m = _coerce_metadata_dict(metadata)
    if not m:
        return None
    return m.get("atom_id") or m.get("artifact_id") or None


def artifact_modality_from_metadata(metadata: Any) -> Optional[str]:
    """Return the artifact modality (kind) from proxy metadata, else None."""
    m = _coerce_metadata_dict(metadata)
    if not m:
        return None
    return m.get("atom_kind") or m.get("modality") or None


def _bounded_bbox(raw: Any) -> Optional[Dict[str, Any]]:
    """Validate and bound a canonical bbox ``{x0,y0,x1,y1}`` (P4 contract).

    Only finite numbers, nonnegative width/height, absolute coords <= 1e6, and no
    extra keys are accepted. Any malformed / NaN / inf / negative / oversized /
    extra-key payload yields ``None`` so nothing unsafe reaches the wire or UI.
    """
    if not isinstance(raw, dict):
        return None
    allowed = {"x0", "y0", "x1", "y1"}
    if set(raw.keys()) != allowed:
        return None
    parts: Dict[str, Any] = {}
    for key in ("x0", "y0", "x1", "y1"):
        val = raw.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return None
        if not math.isfinite(float(val)):
            return None
        parts[key] = float(val)
    # nonnegative width/height
    if parts["x1"] < parts["x0"] or parts["y1"] < parts["y0"]:
        return None
    if any(abs(v) > 1e6 for v in parts.values()):
        return None
    return parts


def source_dedup_key(file_id: Any, text: Any, metadata: Any) -> tuple:
    """Build a stable identity-preserving dedup key (issue #462).

    When a record is an artifact proxy (has an artifact id), the key includes the
    artifact id + text so two distinct artifacts with byte-identical proxy text
    remain separate. Plain chunks fall back to ``(file_id, text)``.

    Issue #480 (B1) invariant: this key is INTENTIONALLY always-on — it is NOT
    gated behind ``multimodal_query_vision_enabled``. It is strictly finer than
    the legacy ``(str(file_id), text)`` key, so it can only SPLIT two rows that
    previously collapsed, never merge them. This preserves artifact identity
    even with the query-time vision feature OFF (the default), which is the
    correct behavior: two distinct images with byte-identical proxy text are
    still two distinct sources. Downstream consumers of the deduplicated
    ``sources`` list (rag_engine fusion/rebuild, token packing, prompt builder,
    eval top_k cap) are all bounded by ``retrieval_top_k`` /
    ``context_max_tokens`` / ``per_doc_chunk_cap``, so N-for-1 growth is
    intended and safe. Gating this key behind the feature flag would reintroduce
    the identity-collapse bug that #479 deliberately fixed.
    """
    artifact_id = artifact_id_from_metadata(metadata)
    if artifact_id:
        return ("artifact", artifact_id, str(text))
    return ("chunk", str(file_id), str(text))


def artifact_fields_from_metadata(metadata: Any) -> Dict[str, Any]:
    """Extract the first-class artifact source fields from proxy metadata.

    Returns a dict of ``artifact_id / modality / asset_id / bbox / description``
    (each None when absent). defensive against dict-or-JSON-string metadata.
    """
    m = _coerce_metadata_dict(metadata)
    return {
        "artifact_id": m.get("atom_id") or m.get("artifact_id") or None,
        "modality": m.get("atom_kind") or m.get("modality") or None,
        "asset_id": m.get("asset_id") or None,
        "bbox": _bounded_bbox(m.get("bbox")),
        "description": m.get("description") or None,
    }


def _no_distance_row_score(record: Dict[str, Any]) -> Tuple[Any, bool]:
    """Resolve the score tier for a retrieval row with no usable ``_distance``.

    Issue #1070 widened read, shared by every no-``_distance`` consumer in
    this module (``filter_relevant``, ``expand_window``, the debug-log
    reader): the real LanceDB FTS key ``_score`` — the only score key
    FTS-only rows carry after ``rrf_fuse`` — outranks the legacy ``score``
    key, which no production producer writes on retrieval rows. A
    present-but-None key falls THROUGH to the next tier instead of shadowing
    a usable value, and a numeric 0/0.0 IS a value.

    Returns ``(value, fts_sourced)``: ``value`` is None when neither key
    carries a usable number (callers apply their own default), and
    ``fts_sourced`` is True exactly when the winning value came from
    ``_score`` — the per-source "fts" score kind is set only then.

    Tier contract: the first PRESENT (non-None) key wins, unchanged —
    a numeric 0/0.0 IS a value, and a present-but-None key falls through
    to the next tier. The only production producer (LanceDB 0.40 FTS)
    emits a Python ``float`` ``_score``; the read itself is deliberately
    validation-free (any non-None value is returned as-is, exactly like
    the legacy ``score`` read it replaced).
    """
    raw = record.get("_score")
    if raw is not None:
        return raw, True
    return record.get("score"), False


@dataclass
class RAGSource:
    """Represents a retrieved document source."""

    text: str
    file_id: str
    score: float
    metadata: Dict[str, Any]
    # Parent-document retrieval field (Issue #12) — set by rag_engine when
    # parent_retrieval_enabled=True and the chunk has a stored parent window.
    parent_window_text: Optional[str] = None
    # --- Multi-modal artifact identity (issue #462) ---
    # Populated only for artifact proxy sources; None for plain text chunks.
    artifact_id: Optional[str] = None  # canonical opaque atom_id
    modality: Optional[str] = None  # image|chart|table|equation|code|...
    asset_id: Optional[str] = None
    bbox: Optional[Dict[str, Any]] = None  # bounded {x0,y0,x1,y1}
    description: Optional[str] = None  # persisted offline description (proxy)
    # Per-source degradation status — only set by the query-time vision run, never
    # a blanket default here (V5: feature-off sources stay status-less).
    vision_status: Optional[str] = None
    # Validated query-conditioned observation (internal ONLY — never serialized to
    # source JSON / SSE / history). Feeds the prompt and support-text scoring.
    vision_observation: Optional[str] = None
    # Per-source score semantic (issue #1070): "fts" exactly when ``score``
    # came from the LanceDB FTS ``_score`` key on the no-``_distance`` path —
    # a higher-is-better BM25 value that must never be misread through the
    # lower-is-better distance polarity. Dense ``_distance`` rows and valid
    # ``_rerank_score`` overrides carry NO per-source kind: the global
    # pipeline score_type ("distance"/"rerank") already types them, so the
    # per-source kind only ever names a divergence from it.
    score_type: Optional[str] = None

    def artifact_identity_key(self) -> tuple:
        """Identity key for a RAGSource — artifact-aware (issue #462).

        Mirrors ``source_dedup_key`` (str-coerces text) so the rebuild side of
        the token-pack uses an identical key and a non-str text can never
        silently drop a packed result.
        """
        if self.artifact_id:
            return ("artifact", self.artifact_id, str(self.text))
        return ("chunk", self.file_id, str(self.text))


class DocumentRetrievalService:
    """Service for retrieving and filtering relevant documents."""

    def __init__(
        self,
        vector_store: Optional[Any] = None,
        max_distance_threshold: Optional[float] = None,
        retrieval_top_k: Optional[int] = None,
        retrieval_window: Optional[int] = None,
    ) -> None:
        """Initialize the document retrieval service.

        Args:
            vector_store: Vector store instance for fetching adjacent chunks
            max_distance_threshold: Maximum distance threshold for filtering
            retrieval_top_k: Maximum number of results to return
            retrieval_window: Window size for expanding results with adjacent chunks
        """
        self.vector_store = vector_store
        self.max_distance_threshold = (
            max_distance_threshold or settings.max_distance_threshold
        )
        self.retrieval_top_k = retrieval_top_k or settings.retrieval_top_k
        self.retrieval_window = retrieval_window or settings.retrieval_window
        self.relevance_threshold = settings.rag_relevance_threshold  # Legacy support
        self.no_match: bool = (
            False  # Flag set when all results exceed distance threshold
        )

    async def filter_relevant(
        self,
        results: List[Dict[str, Any]],
        top_k: Optional[int] = None,
        reranked: bool = False,
        indexed_file_ids: Optional[Set[str]] = None,
    ) -> List[RAGSource]:
        """Filter retrieved documents by relevance threshold.

        Uses _distance from LanceDB (lower is better) or score (higher is better
        for backward compatibility). Falls back to returning top results if
        all results are filtered out.

        Args:
            results: List of raw search results from vector store
            top_k: TWO-MODE contract (issue #258 TEST-001). When the caller
                EXPLICITLY passes a non-None top_k it is a HARD CAP: the final
                returned list is sliced to at most that many sources. When
                top_k is omitted (None) NO cap is applied here — every source
                that survives the relevance filter (and window expansion) is
                returned. The omitted form is load-bearing by design: the
                agentic RetrievalTool consumes the full within-threshold set
                uncapped (agentic_tools.py), the token-budget-governed main
                query path (rag_engine) packs context after receiving
                everything above threshold, and the eval path caps explicitly
                at its own call site.
            reranked: If True, skip distance filtering (reranker score is the signal)
            indexed_file_ids: If provided, filter out chunks whose file_id is not in
                this set. Used to hide chunks belonging to files still being ingested
                (status != 'indexed') — Issue #13 atomic visibility.

        Returns:
            List of filtered RAGSource objects

        Sets self.no_match = True when all results exceed the distance threshold
        and an empty list is returned.
        """
        # Reset no_match flag at start of filtering
        self.no_match = False

        sources: List[RAGSource] = []
        distances: List[float] = []
        distance_kind: List[float] = []
        score_kind: List[float] = []
        fts_count = 0
        # Drop-site attribution for the no_match diagnostic (PR #1077 review
        # PRR-015): FTS ``_score`` rows are gated by the score FLOOR, not by
        # ``max_distance_threshold`` — the log must name the gate that fired.
        score_gated_drops = 0
        distance_gated_drops = 0
        last_score_floor = FALLBACK_SCORE_FLOOR

        input_count = len(results)
        logger.debug(
            "Filtering: input_results=%d, max_distance_threshold=%s, "
            "vector_metric=%s, l2_effective_threshold=%s",
            input_count,
            self.max_distance_threshold,
            settings.vector_metric,
            (
                self.max_distance_threshold * 2.0
                if self.max_distance_threshold is not None
                and settings.vector_metric == "l2"
                else self.max_distance_threshold
            ),
        )
        if results:
            first_distances = [
                r.get("_distance")
                if r.get("_distance") is not None
                else _no_distance_row_score(r)[0]
                for r in results[:5]
            ]
            logger.debug("First few _distance values: %s", first_distances)

        # When reranking has been applied, skip distance threshold — the reranker
        # score is the quality signal; _distance is stale.
        skip_distance_filter = reranked
        visible_rows: List[Dict[str, Any]] = []

        for record in results:
            # Issue #13: Atomic visibility — skip chunks from non-indexed files
            if indexed_file_ids is not None:
                chunk_file_id = record.get("file_id", "")
                if chunk_file_id and chunk_file_id not in indexed_file_ids:
                    logger.debug(
                        "Skipping chunk from non-indexed file_id=%s (status pending or processing)",
                        chunk_file_id,
                    )
                    continue
                visible_rows.append(record)

            distance = record.get("_distance")
            fts_sourced = False
            # A PRESENT-but-None ``_distance`` is treated as no-distance so
            # the value resolves through the higher-is-better score tier:
            # keying ``has_distance`` on key presence alone would gate an
            # FTS ``_score`` by distance polarity (latent inversion flagged
            # by both swarm-review shards on PR #1077 — no current producer
            # emits that shape, but the polarity would silently invert if
            # one ever did). With the value-None key AND no score keys the
            # record resolves through the 1.0 default and is kept — identical
            # to the neither-key shape (delta-review r2, intent confirmed).
            has_distance = distance is not None
            if not has_distance:
                # Issue #1070 widened read: the real LanceDB FTS ``_score``
                # outranks the legacy ``score`` key, which outranks the
                # historical 1.0 default (see _no_distance_row_score).
                distance, fts_sourced = _no_distance_row_score(record)
                if distance is None:
                    distance = 1.0

            distances.append(distance)
            if has_distance:
                distance_kind.append(distance)
            else:
                # PRR-015 (PR #1077 review): the score tier (FTS ``_score``
                # BM25 magnitudes, legacy ``score``, or the 1.0 default) is a
                # different scale than cosine distances — the summary reports
                # the two kinds separately so min/max/mean stays
                # unit-consistent. ``fts_sourced`` splits the score tier's
                # own count out in the message.
                score_kind.append(distance)
                if fts_sourced:
                    fts_count += 1

            threshold = self.max_distance_threshold
            legacy_mode = False
            if threshold is None:
                # Explicit distance-threshold disable: legacy mode resolves the
                # score floor from relevance_threshold (pre-calibration knob).
                threshold = self.relevance_threshold
                legacy_mode = True

            # Metric-aware bound (issue #736 / TQ-differential-c-06): the
            # configured threshold is calibrated for cosine distance. LanceDB
            # ``l2`` reports squared-L2 distances, which on unit vectors are
            # exactly 2x the cosine-equivalent (l2 1.22 where cosine 0.61),
            # so the raw threshold under ``l2`` drops results sitting at the
            # calibrated centre. ``dot`` on unit vectors equals cosine
            # distance and needs no rescale. Applied here — at the comparison
            # seam — so explicit caller thresholds and RAGEngine's pre-filter
            # re-sync (_sync_document_retrieval_settings) are covered
            # identically; only the distance branch rescales, never the
            # score floor below.
            effective_threshold = threshold
            if (
                has_distance
                and threshold is not None
                and settings.vector_metric == "l2"
            ):
                effective_threshold = threshold * 2.0

            should_skip = False
            if not skip_distance_filter and threshold is not None:
                if has_distance:
                    # Cosine-distance semantics: max threshold (issue #36
                    # calibration, 0.75 for the Harrier scale), rescaled to
                    # the configured metric above.
                    should_skip = distance > effective_threshold
                    if should_skip:
                        distance_gated_drops += 1
                else:
                    # Similarity-score fallback (higher = better). Default mode
                    # uses the dedicated floor — NOT the distance max; see
                    # FALLBACK_SCORE_FLOOR above for the polarity rationale.
                    # Legacy mode keeps the pre-calibration behavior of
                    # resolving the floor from relevance_threshold.
                    score_floor = threshold if legacy_mode else FALLBACK_SCORE_FLOOR
                    should_skip = distance < score_floor
                    if should_skip:
                        score_gated_drops += 1
                        last_score_floor = score_floor

            if should_skip:
                continue

            # Use sigmoid-normalized _rerank_score when reranked, otherwise fall back to distance
            source_score = distance  # default
            # Per-source score kind (issue #1070): only an FTS-``_score``-sourced
            # value diverges from the global pipeline typing.
            source_score_type: Optional[str] = "fts" if fts_sourced else None
            if reranked and "_rerank_score" in record:
                raw_score = record["_rerank_score"]
                if isinstance(raw_score, (int, float)) and 0.0 <= float(raw_score) <= 1.0:
                    source_score = float(raw_score)
                    # The reported value is the reranker's, not the FTS
                    # ``_score`` — the per-source kind reverts to the global
                    # "rerank" typing.
                    source_score_type = None
                else:
                    logger.warning(
                        "Invalid _rerank_score value %r for chunk %s, falling back to distance",
                        raw_score,
                        record.get("id", "unknown"),
                    )

            raw_meta = self._normalize_metadata(record.get("metadata"))
            # Carry the actual stored chunk ID so expand_window can handle
            # reupload-safe hash-prefixed IDs (e.g. "42_abc12345_default_0")
            raw_meta["_chunk_id"] = record.get("id", "")
            artifact_fields = artifact_fields_from_metadata(raw_meta)
            sources.append(
                RAGSource(
                    text=record.get("text", ""),
                    file_id=record.get("file_id", ""),
                    score=source_score,
                    metadata=raw_meta,
                    score_type=source_score_type,
                    # Multi-modal artifact identity (issue #462) — lifted from the
                    # proxy metadata so identity survives retrieval as first-class
                    # fields. vision_status stays None here (only the vision run
                    # sets it — V5 feature-off stays status-less).
                    **artifact_fields,
                )
            )

        # Issue #1343: evidence ledger stages (no-op unless a ledger is bound).
        if indexed_file_ids is not None:
            record_stage("visibility", visible_rows)
        record_stage("threshold", sources)

        if distances:
            initial_count = len(distances)
            filtered_count = len(sources)

            def _stats(values: List[float]) -> Tuple[float, float, float]:
                return min(values), max(values), sum(values) / len(values)

            if distance_kind and score_kind:
                d_min, d_max, d_mean = _stats(distance_kind)
                s_min, s_max, s_mean = _stats(score_kind)
                logger.info(
                    "Vector search: initial=%d, filtered=%d, "
                    "distance min=%.3f, max=%.3f, mean=%.3f (n=%d), "
                    "score min=%.3f, max=%.3f, mean=%.3f (n=%d, fts=%d), "
                    "max_distance_threshold=%.3f",
                    initial_count,
                    filtered_count,
                    d_min,
                    d_max,
                    d_mean,
                    len(distance_kind),
                    s_min,
                    s_max,
                    s_mean,
                    len(score_kind),
                    fts_count,
                    self.max_distance_threshold,
                )
            elif score_kind:
                # Score-tier rows only (FTS/legacy/1.0): a distance-kind
                # statistic over them would mislabel the scale (PRR-015).
                s_min, s_max, s_mean = _stats(score_kind)
                logger.info(
                    "Vector search: initial=%d, filtered=%d, "
                    "score min=%.3f, max=%.3f, mean=%.3f (n=%d, fts=%d), "
                    "max_distance_threshold=%.3f",
                    initial_count,
                    filtered_count,
                    s_min,
                    s_max,
                    s_mean,
                    len(score_kind),
                    fts_count,
                    self.max_distance_threshold,
                )
            else:
                min_dist = min(distance_kind)
                max_dist = max(distance_kind)
                mean_dist = sum(distance_kind) / len(distance_kind)
                logger.info(
                    "Vector search: initial=%d, filtered=%d, min=%.3f, max=%.3f, mean=%.3f, threshold=%.3f",
                    initial_count,
                    filtered_count,
                    min_dist,
                    max_dist,
                    mean_dist,
                    self.max_distance_threshold,
                )

        # Apply group-aware dedup before window expansion (Issue #12)
        if settings.new_dedup_policy and sources:
            before_dedup = len(sources)
            sources = _group_aware_dedup(
                sources,
                per_doc_chunk_cap=settings.per_doc_chunk_cap,
                unique_docs_in_top_k=settings.unique_docs_in_top_k,
            )
            if len(sources) != before_dedup:
                logger.debug(
                    "Group-aware dedup: %d → %d sources (cap=%d per-doc, %d unique-docs)",
                    before_dedup,
                    len(sources),
                    settings.per_doc_chunk_cap,
                    settings.unique_docs_in_top_k,
                )
            record_stage("group_dedup", sources)

        # Apply window expansion if enabled
        if self.retrieval_window > 0:
            sources = await self.expand_window(sources)
            record_stage("window_expand", sources)

        # When all results exceed threshold, signal no_match instead of returning top-k
        if input_count > 0 and len(sources) == 0:
            if score_gated_drops and not distance_gated_drops:
                # Every drop came through the higher-is-better score floor
                # (FTS ``_score`` tier): naming ``max_distance_threshold``
                # here would report the wrong constant and the wrong
                # polarity (PR #1077 review PRR-015).
                logger.info(
                    "All %d results fell below the score floor "
                    "(floor=%.3f). Returning empty list with no_match flag.",
                    input_count,
                    last_score_floor,
                )
            else:
                logger.info(
                    "All %d results exceeded max_distance_threshold=%.3f "
                    "(distance_gated=%d, score_gated=%d). Returning empty "
                    "list with no_match flag.",
                    input_count,
                    self.max_distance_threshold,
                    distance_gated_drops,
                    score_gated_drops,
                )
            self.no_match = True

        # Issue #258 (TEST-001): an EXPLICITLY-passed top_k is a hard cap on
        # the returned sources. An omitted top_k (None) deliberately does NOT
        # cap — see the two-mode contract in the docstring.
        if top_k is not None:
            sources = sources[:top_k]

        logger.debug("Filtering complete: %d results returned", len(sources))
        return sources

    async def expand_window(self, sources: List[RAGSource]) -> List[RAGSource]:
        """Expand search results by fetching adjacent chunks (N±window).

        Args:
            sources: Initial list of RAGSource chunks from vector search

        Returns:
            Expanded list of RAGSource chunks with adjacent context
        """
        if not sources or not self.vector_store:
            return sources

        window = self.retrieval_window

        # Group sources by (file_id, chunk_scale) to avoid cross-scale window mixing
        file_chunks: Dict[str, List[RAGSource]] = {}
        for source in sources:
            chunk_scale = source.metadata.get("chunk_scale", "default")
            if chunk_scale == "default" or chunk_scale is None:
                group_key = source.file_id
            else:
                group_key = f"{source.file_id}_{chunk_scale}"

            if group_key not in file_chunks:
                file_chunks[group_key] = []
            file_chunks[group_key].append(source)

        chunk_uids_to_fetch: List[str] = []

        for group_key, file_sources in file_chunks.items():
            if "_" in group_key:
                parts = group_key.rsplit("_", 1)
                if len(parts) == 2:
                    file_id, chunk_scale = parts
                else:
                    file_id = group_key
                    chunk_scale = "default"
            else:
                file_id = group_key
                chunk_scale = "default"

            def _parse_chunk_index(raw) -> int:
                """Parse chunk_index that may be in 'scale_idx' format."""
                s = str(raw)
                return int(s.rsplit("_", 1)[-1]) if "_" in s else int(s)

            indices = [
                _parse_chunk_index(s.metadata.get("chunk_index", 0))
                for s in file_sources
            ]

            # Detect reupload-safe hash prefix from any source in this group.
            # New-format IDs: {file_id}_{hash8}_{scale}_{idx}
            # Legacy IDs: {file_id}_{scale}_{idx} or {file_id}_{idx}
            hash_prefix: Optional[str] = None
            for s in file_sources:
                h = _extract_reupload_hash(s.metadata.get("_chunk_id", ""), file_id)
                if h:
                    hash_prefix = h
                    break

            for chunk_index in indices:
                start_idx = max(0, chunk_index - window)
                end_idx = chunk_index + window

                for idx in range(start_idx, end_idx + 1):
                    if hash_prefix:
                        chunk_uid = f"{file_id}_{hash_prefix}_{chunk_scale}_{idx}"
                    elif chunk_scale != "default":
                        chunk_uid = f"{file_id}_{chunk_scale}_{idx}"
                    else:
                        chunk_uid = f"{file_id}_{idx}"
                    chunk_uids_to_fetch.append(chunk_uid)

        # Fetch adjacent chunks from vector store
        if chunk_uids_to_fetch:
            try:
                adjacent_chunks = await self.vector_store.get_chunks_by_uid(
                    chunk_uids_to_fetch
                )
            except VectorStoreError:
                # Issue #718: get_chunks_by_uid now raises on store failures
                # instead of swallowing them into []. Window expansion is a
                # degrade-to-no-neighbors path — preserve today's semantics.
                logger.warning(
                    "Adjacent-chunk window fetch failed; expanding without neighbors",
                    exc_info=True,
                )
                adjacent_chunks = []

            adjacent_lookup: Dict[str, Dict[str, Any]] = {}
            for chunk in adjacent_chunks:
                chunk_id = chunk.get("id", "")
                if chunk_id:
                    adjacent_lookup[chunk_id] = chunk

            expanded_sources: List[RAGSource] = []
            seen_uids: set = set()

            # First, add the original sources. Derive the dedup uid from the
            # source's persisted record identity (metadata `_chunk_id` /
            # `chunk_uid`) — the same identity `to_source_metadata` serializes —
            # falling back to legacy construction only when no persisted id
            # exists. Reconstructing a hash-less uid for a current-format
            # (hash-prefixed) record would never collide with the adjacent-fetch
            # uid of the same row, duplicating the center passage (issue #510
            # RAG-002).
            for source in sources:
                chunk_index = source.metadata.get("chunk_index", 0)
                chunk_scale = source.metadata.get("chunk_scale", "default")
                stored_uid = (
                    source.metadata.get("_chunk_id")
                    or source.metadata.get("chunk_uid")
                    or ""
                )
                if stored_uid:
                    uid = str(stored_uid)
                elif chunk_scale and chunk_scale != "default":
                    uid = f"{source.file_id}_{chunk_scale}_{chunk_index}"
                else:
                    uid = f"{source.file_id}_{chunk_index}"
                if _normalize_uid_for_dedup(uid) not in seen_uids:
                    expanded_sources.append(source)
                    seen_uids.add(_normalize_uid_for_dedup(uid))

            # Then, add adjacent chunks that aren't already in the results
            for chunk_uid in chunk_uids_to_fetch:
                if _normalize_uid_for_dedup(chunk_uid) in seen_uids:
                    continue

                parts = chunk_uid.rsplit("_", 2)

                if len(parts) == 3:
                    file_id, chunk_scale, chunk_index_str = parts
                elif len(parts) == 2:
                    file_id, chunk_index_str = parts
                    chunk_scale = None
                else:
                    continue

                try:
                    chunk_index = int(chunk_index_str)
                except ValueError:
                    continue

                if chunk_uid in adjacent_lookup:
                    chunk = adjacent_lookup[chunk_uid]

                    distance = chunk.get("_distance")
                    adjacent_score_type: Optional[str] = None
                    if distance is None:
                        # Issue #1070 widened read — same tier precedence as
                        # filter_relevant (_no_distance_row_score). Production
                        # adjacent rows (get_chunks_by_uid fetches) carry
                        # neither score key, so the 1.0 default stays the
                        # effective behavior there; a row that DOES carry the
                        # FTS ``_score`` gets its real value and kind.
                        distance, fts_sourced = _no_distance_row_score(chunk)
                        if distance is None:
                            distance = 1.0
                            # Issue #1149 feedback: a 1.0 placeholder score on
                            # an adjacency row is NOT a cosine distance — under
                            # the Draft evidence gate's typed normalization it
                            # would resolve to relevance 0.0 and be dropped
                            # (or inflate to 1.0 under rerank). The row is
                            # included by POSITION, so it carries the bounded
                            # 'positional' kind, whose relevance is the row's
                            # own score: the placeholder's 1.0 survives the
                            # gate un-rescaled.
                            adjacent_score_type = "positional"
                        if fts_sourced:
                            adjacent_score_type = "fts"

                    metadata = self._normalize_metadata(chunk.get("metadata"))
                    if chunk_scale:
                        metadata["chunk_scale"] = chunk_scale
                    # Carry the actual LanceDB record id so the serialized
                    # source id resolves through the exact-ID preview lookup
                    # (issue #510 RAG-002) — never reconstruct a legacy id for
                    # a content-hash record.
                    stored_chunk_id = chunk.get("id", "")
                    if stored_chunk_id:
                        metadata["_chunk_id"] = stored_chunk_id

                    # Use file_id from the record, not parsed from the UID string
                    # (UID parsing breaks with hash-prefixed new-format IDs)
                    record_file_id = chunk.get("file_id") or file_id
                    expanded_source = RAGSource(
                        text=chunk.get("text", ""),
                        file_id=record_file_id,
                        score=distance,
                        metadata=metadata,
                        score_type=adjacent_score_type,
                    )
                    expanded_sources.append(expanded_source)
                    seen_uids.add(_normalize_uid_for_dedup(chunk_uid))

            # Two-tier ordering: preserve cross-document relevance ranking
            # while assembling chunks within each document in reading order.
            # Step 1: Find the best (lowest) position of any source per file_id.
            #         First occurrence = best rank for that document.
            file_rank: Dict[str, int] = {}
            for pos, s in enumerate(expanded_sources):
                fid = s.file_id
                if fid not in file_rank:
                    file_rank[fid] = pos

            # Step 2: Sort by (file_rank, file_id, chunk_index) — groups by document
            # in relevance order, then reading order within each document.
            def sort_key(source: RAGSource) -> tuple:
                idx = source.metadata.get("chunk_index", 0)
                try:
                    idx = int(idx)
                except (ValueError, TypeError):
                    idx = 0
                return (file_rank.get(source.file_id, 999), source.file_id, idx)

            expanded_sources.sort(key=sort_key)

            # Cap to retrieval_top_k total
            if len(expanded_sources) > self.retrieval_top_k:
                expanded_sources = expanded_sources[: self.retrieval_top_k]

            return expanded_sources

        return sources

    def _normalize_metadata(self, metadata: Any) -> Dict[str, Any]:
        """Ensure metadata is a dict, parsing JSON string if needed.

        Args:
            metadata: Raw metadata (dict, JSON string, or other)

        Returns:
            Normalized dictionary
        """
        if isinstance(metadata, dict):
            return metadata
        if isinstance(metadata, str):
            try:
                parsed = json.loads(metadata)
                if isinstance(parsed, dict):
                    return parsed
            except (json.JSONDecodeError, TypeError) as exc:
                logger.warning("Failed to parse metadata JSON: %s", exc)
        return {}

    def to_source_metadata(
        self, chunk: RAGSource, source_index: int = 0
    ) -> Dict[str, Any]:
        """Convert RAGSource to source metadata dictionary.

        Args:
            chunk: RAGSource to convert
            source_index: 1-based index for stable source label (0 = not assigned)

        Returns:
            Dictionary with source metadata
        """
        filename = sanitize_wire_filename(
            chunk.metadata.get("source_file")
            or chunk.metadata.get("filename")
            or chunk.metadata.get("section_title")
            or "Unknown document"
        )
        section = (
            chunk.metadata.get("section_title")
            or chunk.metadata.get("heading")
            or ""
        )
        # Prefer the persisted chunk UID so frontend lazy preview can fetch the
        # exact indexed row, including reupload-safe hash-prefixed IDs.
        chunk_index = chunk.metadata.get("chunk_index", "")
        chunk_scale = chunk.metadata.get("chunk_scale", "")
        stored_chunk_id = chunk.metadata.get("_chunk_id") or chunk.metadata.get("chunk_uid")
        if stored_chunk_id:
            unique_id = str(stored_chunk_id)
        elif chunk_scale:
            unique_id = f"{chunk.file_id}_{chunk_scale}_{chunk_index}"
        else:
            unique_id = f"{chunk.file_id}_{chunk_index}"

        # Stable source label for citation resolution
        source_label = f"S{source_index}" if source_index > 0 else ""

        # Use raw_text for snippet when available (contextual chunking may have
        # prepended synthetic context to chunk.text — we want the original for display)
        raw_text = chunk.metadata.get("raw_text")
        snippet_source = raw_text if raw_text else chunk.text
        snippet = snippet_source[:300] if snippet_source else ""

        result: Dict[str, Any] = {
            "id": unique_id,
            "file_id": chunk.file_id,
            "filename": filename,
            "section": section,
            "source_label": source_label,
            "page_number": chunk.metadata.get("page_number"),
            "chunk_bbox": chunk.metadata.get("chunk_bbox"),
            "snippet": snippet,
            "score": chunk.score,
            # Issue #800 AC8: the answer-time revision snapshot stamped by
            # ``attach_file_hashes`` at retrieval serialization time. None =
            # explicitly missing (legacy source, missing file row, or a
            # chunk-id/hash8 revision mismatch) — never the CURRENT table
            # value, so a replaced file cannot rewrite history.
            "file_hash": chunk.metadata.get("_file_hash"),
            # Issue #480 (A1) / PR #481 (PRR-001): emit only the whitelisted
            # metadata keys. Forwarding ``chunk.metadata`` wholesale leaked
            # server-absolute ``file_path``/``source_file`` to any vault-read
            # user. See ``whitelist_metadata_for_wire``.
            "metadata": whitelist_metadata_for_wire(chunk.metadata),
        }
        # Per-source score kind (issue #1070): emit only when the source
        # carries one. The kind can only be "fts", which never matches the
        # global pipeline score_type ("distance"/"rerank"), so this fires
        # exactly when the per-source type DIVERGES from the global one and
        # clients must not read the score through the distance/rerank
        # polarity. Sources without a per-source kind keep relying on the
        # done-payload's global score_type.
        if chunk.score_type:
            result["score_type"] = chunk.score_type
        # Multi-modal artifact presentation (issue #462): emit first-class
        # optional artifact fields ONLY for artifact sources, and never when the
        # query-time vision run did not set a status (V5 feature-off parity).
        # Never emit _vision_observation / paths / bytes / base64 on the wire.
        if chunk.artifact_id:
            result["artifact_id"] = chunk.artifact_id
            if chunk.modality:
                result["modality"] = chunk.modality
            if chunk.asset_id:
                result["asset_id"] = chunk.asset_id
            if chunk.bbox:
                result["bbox"] = chunk.bbox
            if chunk.description:
                result["description"] = chunk.description
            if chunk.vision_status:
                result["vision_status"] = chunk.vision_status
        # Synthesized sources are LLM-condensed summaries, not concrete retrieved
        # documents. Drop the (placeholder) score so no relevance label renders
        # for them on any frontend surface (all guard on ``score !== undefined``).
        if chunk.metadata.get("synthesized"):
            result.pop("score", None)
        return result

    def format_chunk(self, chunk: RAGSource) -> str:
        """Format a chunk for inclusion in the prompt context.

        Args:
            chunk: RAGSource to format

        Returns:
            Formatted string with source and text
        """
        source_title = (
            chunk.metadata.get("source_file")
            or chunk.metadata.get("section_title")
            or "document"
        )
        return f"Source {source_title} (score: {chunk.score:.2f}):\n{chunk.text}"
