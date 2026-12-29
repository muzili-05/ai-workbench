"""Reciprocal Rank Fusion (RRF) for combining heterogeneous retrieval rank lists."""

from __future__ import annotations

from collections.abc import Sequence


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[str]],
    *,
    k: int = 60,
    limit: int | None = None,
) -> list[tuple[str, float]]:
    """Fuse 1-indexed ranked ID lists using RRF: sum(1 / (k + rank))."""
    if k < 1:
        raise ValueError("RRF smoothing constant k must be >= 1.")

    scores: dict[str, float] = {}
    first_seen_order: dict[str, int] = {}
    order_counter = 0

    for ranked in ranked_lists:
        seen_in_list: set[str] = set()
        for rank_idx, item_id in enumerate(ranked, start=1):
            if item_id in seen_in_list:
                continue
            seen_in_list.add(item_id)
            if item_id not in first_seen_order:
                first_seen_order[item_id] = order_counter
                order_counter += 1
            scores[item_id] = scores.get(item_id, 0.0) + (1.0 / (k + rank_idx))

    fused = sorted(
        scores.items(),
        key=lambda pair: (-pair[1], first_seen_order[pair[0]], pair[0]),
    )
    if limit is not None:
        return fused[:limit]
    return fused
