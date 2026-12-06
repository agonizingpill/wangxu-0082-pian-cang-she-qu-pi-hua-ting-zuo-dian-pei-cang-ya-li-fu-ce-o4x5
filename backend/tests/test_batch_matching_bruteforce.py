"""Brute-force cross-check of the min-cost flow leximin matcher."""
import itertools
import random
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from domain import batch_matching as bm  # noqa: E402


def brute_force_optimum(edges):
    hulls = sorted({e.hull for e in edges})
    by_pair = {(e.hull, e.pad): e for e in edges}
    best = None
    # Enumerate assignments of at most one pad per hull, then validate.
    pads = sorted({e.pad for e in edges})
    for r in range(len(hulls), 0, -1):
        for chosen_hulls in itertools.combinations(hulls, r):
            for chosen_pads in itertools.permutations(pads, r):
                pairs_ = list(zip(chosen_hulls, chosen_pads))
                if not all(pair in by_pair for pair in pairs_):
                    continue
                margins = sorted(by_pair[pair].pressure_margin for pair in pairs_)
                key = (r, margins, [p for _h, p in pairs_])
                if best is None or (r, margins) > (best[0], best[1]):
                    best = (r, margins, pairs_)
        if best is not None:
            break
    return best


def make_edge(hull, pad, margin):
    return bm.Edge(hull, pad, float(margin), 3.0, 10, f"FIT-{hull}-{pad}")


def test_random_graphs_match_brute_force_leximin():
    rng = random.Random(20261206)
    for _ in range(300):
        n_hulls = rng.randint(1, 5)
        n_pads = rng.randint(1, 5)
        edges = []
        for h in range(n_hulls):
            for p in range(n_pads):
                if rng.random() < 0.55:
                    edges.append(make_edge(f"HUL-{h}", f"PAD-{p}", rng.randint(1, 9)))
        if not edges:
            continue
        picked, unmatched = bm.recommend(edges)
        best = brute_force_optimum(edges)

        matched_hulls = {e.hull for e in picked}
        assert len(picked) == best[0]
        assert sorted(matched_hulls)[0] if matched_hulls else True
        got_margins = sorted(e.pressure_margin for e in picked)
        assert got_margins == best[1]
        assert sorted(unmatched) == sorted(
            h for h in {e.hull for e in edges} if h not in matched_hulls
        )
        # One pad at most per hull plan.
        assert len({e.pad for e in picked}) == len(picked)


def test_all_maximum_plans_have_no_better_tightest_margin():
    rng = random.Random(7)
    edges = []
    for h in range(4):
        for p in range(4):
            if rng.random() < 0.6:
                edges.append(make_edge(f"HUL-{h}", f"PAD-{p}", rng.randint(1, 99)))
    picked, _ = bm.recommend(edges)
    tightest = bm.tightest(picked)
    best = brute_force_optimum(edges)
    # The brute-force optimum's smallest margin equals ours.
    assert best[1][0] == tightest
