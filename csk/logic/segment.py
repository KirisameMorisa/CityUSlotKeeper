"""Continuous-segment + first-slot detection for cancel decisions.

Rule (after merging A and B's holdings into one "user" view):
  - Group holdings by resource_id
  - Within each resource, hours form segments: hours h, h+1 are in the same
    segment iff both are held by us (gap > 1 → split) and hour h is not
    reserved (reserved hour acts as a separator)
  - Each segment's first (smallest) hour is kept; the rest get cancelled
  - Cancellation is dispatched per account: A cancels A's holdings, B cancels B's.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Holding:
    account: str         # 'A' | 'B'
    resource_id: str
    hour: int
    occurrence_id: str = ""
    target_date: str = ""    # ISO date string, optional for in-memory work


@dataclass(frozen=True)
class CancelDecision:
    cancel_A: tuple[Holding, ...]
    cancel_B: tuple[Holding, ...]
    keep: tuple[Holding, ...]


def _split_into_segments(sorted_hours: list[Holding],
                         reserved: set[int]) -> list[list[Holding]]:
    """Group consecutive (hour-adjacent) holdings; reserved hours act as breaks.

    sorted_hours must be sorted by .hour and all share resource_id.
    """
    segments: list[list[Holding]] = []
    current: list[Holding] = []
    prev_h: int | None = None
    for h in sorted_hours:
        if prev_h is None:
            current = [h]
        else:
            # Break if hour gap > 1 OR any reserved hour falls strictly between
            gap_ok = (h.hour == prev_h + 1)
            reserved_between = any(rh in reserved for rh in range(prev_h + 1, h.hour))
            if gap_ok and not reserved_between:
                current.append(h)
            else:
                segments.append(current)
                current = [h]
        prev_h = h.hour
    if current:
        segments.append(current)
    return segments


def segments_keep_first(holdings_AB: list[Holding],
                        reserved_per_resource: dict[str, set[int]] | None = None
                        ) -> CancelDecision:
    """Compute per-account cancellations using merged A+B view, keeping first
    hour of each continuous segment.
    """
    reserved_per_resource = reserved_per_resource or {}
    by_resource: dict[str, list[Holding]] = {}
    for h in holdings_AB:
        by_resource.setdefault(h.resource_id, []).append(h)

    keep: list[Holding] = []
    cancel_A: list[Holding] = []
    cancel_B: list[Holding] = []

    for rid, hs in by_resource.items():
        sorted_hs = sorted(hs, key=lambda x: x.hour)
        reserved = reserved_per_resource.get(rid, set())
        segments = _split_into_segments(sorted_hs, reserved)
        for seg in segments:
            keep.append(seg[0])
            for hold in seg[1:]:
                if hold.account == "A":
                    cancel_A.append(hold)
                else:
                    cancel_B.append(hold)

    return CancelDecision(
        cancel_A=tuple(cancel_A),
        cancel_B=tuple(cancel_B),
        keep=tuple(keep),
    )
