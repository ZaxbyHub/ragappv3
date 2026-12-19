"""Fusion utilities for combining search results."""

import json
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from numbers import Real
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)


def _finite_distance(record: Dict[str, Any]) -> Optional[float]:
    value = record.get("_distance")
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        distance = float(value)
    except (OverflowError, ValueError):
        return None
    return distance if math.isfinite(distance) else None


@dataclass(frozen=True)
class _SpanText:
    text: str
    shingles: set[tuple[str, ...]]


def _span_text(record: Dict[str, Any]) -> Optional[_SpanText]:
    metadata = record.get("metadata")
    if isinstance(metadata, str) and len(metadata) <= 65_536:
        try:
            metadata = json.loads(metadata)
        except (ValueError, RecursionError):
            return None
    raw_text = metadata.get("raw_text") if isinstance(metadata, dict) else None
    if not isinstance(raw_text, str) or len(raw_text) > 8_192:
        return None

    words = raw_text.split()
    text = " ".join(words)
    if len(text) < 48:
        return None
    return _SpanText(text, set(zip(words, words[1:], words[2:], words[3:], words[4:], strict=False)))


def _generation(record_id: str, file_id: str, scale: Any) -> Optional[str]:
    # The enrichment swap preserves the original ID with this suffix.
    parts = record_id.removesuffix("__enriched").rsplit("_", 3)
    if len(parts) != 4:
        return None
    stored_file, generation, stored_scale, index = parts
    if (
        stored_file == file_id
        and stored_scale == scale
        and index.isascii()
        and index.isdecimal()
        and len(generation) == 8
        and all(char in "0123456789abcdef" for char in generation)
    ):
        return generation
    return None


def _span_similarity(first: _SpanText, second: _SpanText) -> float:
    if first.text == second.text:
        return 1.0
    shared = len(first.shingles & second.shingles)
    smallest = min(len(first.shingles), len(second.shingles))
    if shared < 3 or 4 * shared < 3 * smallest:
        return 0.0
    return shared / (len(first.shingles) + len(second.shingles) - shared)


def _clear_best(matches: list[tuple[int, float]]) -> Optional[int]:
    ranked = sorted(matches, key=lambda match: match[1], reverse=True)
    if ranked and (len(ranked) == 1 or ranked[0][1] - ranked[1][1] >= 0.05):
        return ranked[0][0]
    return None


def cross_scale_span_ids(result_lists: List[List[Dict[str, Any]]]) -> Dict[str, str]:
    """Find scoring aliases for substantially overlapping original text.

    Chunk indices and public IDs differ by scale. Scope matches to one vault
    and file, and preserve known generation boundaries. Keep weak or
    ambiguous hits separate.
    """
    groups_by_file: dict[
        tuple[str, str, Optional[str]], list[tuple[str, list[_SpanText]]]
    ] = defaultdict(list)
    aliases: dict[str, str] = {}
    for results in result_lists:
        candidates_by_file = defaultdict(list)
        for record in results:
            uid = record.get("id")
            vault_id = record.get("vault_id")
            file_id = record.get("file_id")
            if not all(isinstance(value, str) and value for value in (uid, vault_id, file_id)):
                continue
            text = _span_text(record)
            if text is not None:
                scope = (vault_id, file_id, _generation(uid, file_id, record.get("chunk_scale")))
                candidates_by_file[scope].append((uid, text))

        for scope, candidates in candidates_by_file.items():
            groups = groups_by_file[scope]
            matches_by_group = defaultdict(list)
            best_groups = []
            for candidate_index, (_, candidate) in enumerate(candidates):
                matches = []
                for group_index, (_, members) in enumerate(groups):
                    similarity = min(_span_similarity(candidate, member) for member in members)
                    if similarity:
                        matches.append((group_index, similarity))
                        matches_by_group[group_index].append((candidate_index, similarity))
                best_groups.append(_clear_best(matches))
            best_candidates = {index: _clear_best(matches) for index, matches in matches_by_group.items()}

            # Groups only include earlier scale lists during comparison. Each
            # match must have a clear counterpart in both directions, and
            # overlap with every member, to avoid transitive collapse.
            for candidate_index, (uid, candidate) in enumerate(candidates):
                group_index = best_groups[candidate_index]
                if group_index is not None and best_candidates[group_index] == candidate_index:
                    canonical_uid, members = groups[group_index]
                    aliases[uid] = canonical_uid
                    members.append(candidate)
                else:
                    groups.append((uid, [candidate]))
    return aliases


def rrf_fuse(
    result_lists: List[List[Dict[str, Any]]],
    k: int = 60,
    limit: Optional[int] = None,
    recency_scores: Optional[Dict[str, float]] = None,
    recency_weight: float = 0.1,
    weights: Optional[List[float]] = None,
    canonical_ids: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Reciprocal Rank Fusion (RRF) for combining multiple result lists.

    Args:
        result_lists: List of result lists, each from a different query/scale/source
        k: RRF constant (default 60)
        limit: Maximum results to return (None = return all)
        recency_scores: Optional dict mapping record id → normalized recency score (0.0-1.0,
            where 1.0 = most recent). When provided, recency is blended into the final score.
            Records missing from recency_scores receive a neutral score of 0.5.
        recency_weight: Weight for recency blending (0.0 = disabled, default 0.1).
            Final score = rrf_score * (1 - recency_weight) + recency_score * recency_weight.
        weights: Optional list of weights, one per result list. If provided, each result list
            is weighted by the corresponding value. If None, all lists have equal weight (1.0).
            Length should match len(result_lists).
        canonical_ids: Optional mapping from record IDs to shared scoring IDs.
            The output preserves an original record and ID for each scoring ID,
            preferring the lowest finite dense distance when available.

    Returns:
        Deduplicated, scored results sorted by final score descending.
        Each result has '_rrf_score' field added.
    """
    rrf_scores: Dict[str, float] = {}
    id_to_record: Dict[str, Dict[str, Any]] = {}

    for i, results in enumerate(result_lists):
        if weights is not None and i >= len(weights):
            raise ValueError(
                f"weights list has {len(weights)} items but {len(result_lists)} result lists were provided"
            )
        weight = weights[i] if weights else 1.0
        if weight == 0:
            continue
        seen_ids: set[str] = set()
        for rank, record in enumerate(results):
            uid = record.get("id", f"list_{i}_rank_{rank}")
            if canonical_ids is not None:
                uid = canonical_ids.get(uid, uid)
                previous = id_to_record.get(uid)
                if previous is not None:
                    distance = _finite_distance(record)
                    previous_distance = _finite_distance(previous)
                    if distance is not None and (
                        previous_distance is None or distance < previous_distance
                    ):
                        id_to_record[uid] = record
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)
            # RRF formula: weight * 1 / (k + rank + 1)
            score = weight * 1.0 / (k + rank + 1)
            rrf_scores[uid] = rrf_scores.get(uid, 0.0) + score
            if uid not in id_to_record:
                id_to_record[uid] = record

    # Apply recency blending when provided.
    #
    # Raw RRF scores are tiny (a top hit with k=60 scores ~1/61 ≈ 0.016) while
    # recency scores span the full [0, 1] range. Blending them directly lets the
    # recency term — even at a small weight — dominate the relevance signal it is
    # only meant to break ties on. Normalize each RRF score against the strongest
    # one in this fusion so both terms live in [0, 1] before weighting; recency
    # then contributes exactly ``recency_weight`` of the final score.
    if recency_scores and recency_weight > 0.0:
        max_rrf = max(rrf_scores.values()) if rrf_scores else 0.0
        blended: Dict[str, float] = {}
        for uid, rrf_score in rrf_scores.items():
            norm_rrf = (rrf_score / max_rrf) if max_rrf > 0.0 else 0.0
            rec_score = recency_scores.get(uid, 0.5)  # neutral for missing
            blended[uid] = (
                norm_rrf * (1.0 - recency_weight) + rec_score * recency_weight
            )
        sorted_uids = sorted(blended.keys(), key=lambda u: blended[u], reverse=True)
        final_scores = blended
    else:
        sorted_uids = sorted(
            rrf_scores.keys(), key=lambda u: rrf_scores[u], reverse=True
        )
        final_scores = rrf_scores

    # Build result list
    fused = []
    for uid in sorted_uids[:limit] if limit else sorted_uids:
        record = dict(id_to_record[uid])
        record["_rrf_score"] = final_scores[uid]
        fused.append(record)

    if logger.isEnabledFor(logging.DEBUG):
        list_sizes = [len(r) for r in result_lists]
        logger.debug(
            "RRF fused %d lists (sizes=%s) → %d results (k=%d, recency_weight=%.2f, weights=%s)",
            len(result_lists), list_sizes, len(fused), k, recency_weight,
            weights or "uniform",
        )

    return fused
