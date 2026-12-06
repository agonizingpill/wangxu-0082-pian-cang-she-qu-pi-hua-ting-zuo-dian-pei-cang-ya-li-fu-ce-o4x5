"""Tests for the dependency-free batch matching kernel."""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from domain import batch_matching as bm  # noqa: E402


def edge(hull, pad, margin, fitting=None, offset=3.0, width=10):
    return bm.Edge(
        hull=hull, pad=pad, pressure_margin=float(margin),
        offset_headroom_mm=float(offset), width_headroom_mm=width,
        fitting=fitting or f"FIT-{hull}-{pad}",
    )


def pairs(edges):
    picked, unmatched = bm.recommend(edges)
    return {e.hull: e.pad for e in picked}, sorted(unmatched)


def test_empty_input():
    assert bm.recommend([]) == ([], [])
    assert bm.tightest([]) is None


def test_single_hull_picks_best_margin_and_reports_tightest():
    edges = [edge("H1", "P1", 0.2), edge("H1", "P2", 0.9)]
    picked, unmatched = bm.recommend(edges)
    assert {e.hull: e.pad for e in picked} == {"H1": "P2"}
    assert unmatched == []
    assert bm.tightest(picked) == 0.9


def test_cardinality_beats_margin_more_boats_matched_first():
    # H1 can take P1 (tight) or P2 (roomy); H2 only fits P1. Matching both
    # forces H1 onto the tight P1 edge — cardinality wins over any margin.
    edges = [
        edge("H1", "P1", 0.1),
        edge("H1", "P2", 0.9),
        edge("H2", "P1", 0.1),
    ]
    plan, unmatched = pairs(edges)
    assert plan == {"H1": "P2", "H2": "P1"}
    assert unmatched == []


def test_leximin_maximises_the_tightest_margin():
    # Two full matchings exist. Plan A: H1-P1 (0.2), H2-P2 (0.2) -> min 0.2
    # Plan B: H1-P2 (0.8), H2-P1 (0.5) -> min 0.5 -> must be chosen.
    edges = [
        edge("H1", "P1", 0.2), edge("H1", "P2", 0.8),
        edge("H2", "P1", 0.5), edge("H2", "P2", 0.2),
    ]
    plan, unmatched = pairs(edges)
    assert plan == {"H1": "P2", "H2": "P1"}
    picked, _ = bm.recommend(edges)
    assert bm.tightest(picked) == 0.5


def test_leximin_then_improves_next_margin_without_hurting_tightest():
    # H1 rides the same 0.3 margin in every full plan, so its headroom cannot
    # be improved. Among plans keeping H1 at 0.3, H2 should receive the roomy
    # 0.9 edge rather than 0.4 — an improvement that never hurts the tightest.
    edges = [
        edge("H1", "P1", 0.3), edge("H1", "P2", 0.3),
        edge("H2", "P1", 0.9), edge("H2", "P2", 0.4),
    ]
    plan, _ = pairs(edges)
    assert plan == {"H1": "P2", "H2": "P1"}


def test_unmatched_hull_reported_when_pads_are_scarce():
    edges = [edge("H1", "P1", 0.6), edge("H2", "P1", 0.4), edge("H3", "P1", 0.5)]
    picked, unmatched = bm.recommend(edges)
    assert len(picked) == 1
    assert unmatched == ["H2", "H3"]


def test_deterministic_tie_break_by_pad_code():
    edges = [edge("H1", "PA", 0.5), edge("H1", "PB", 0.5)]
    plan, _ = pairs(edges)
    assert plan == {"H1": "PA"}
    # Re-running yields the same plan (no map ordering dependence).
    again, _ = pairs(list(reversed(edges)))
    assert again == plan


def test_margin_ordering_uses_ranks_not_raw_sum():
    # A big margin on one edge must not "pay for" two tight edges: the plan
    # with the larger minimum wins even though its raw margin sum is smaller.
    edges = [
        edge("H1", "P1", 0.10), edge("H1", "P2", 0.10),
        edge("H2", "P1", 0.11), edge("H2", "P2", 0.90),
    ]
    plan, _ = pairs(edges)
    # Full matching options: (0.10, 0.11) min .10 vs (0.10, 0.90) min .10,
    # leximin then compares the second margin -> .90 plan.
    assert plan == {"H1": "P1", "H2": "P2"}
