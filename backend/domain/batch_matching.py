"""Pure lexicographic bipartite matching for batch pad recommendations.

Goals, in strict priority order:

1. match as many hulls as possible (one pad per hull, one hull per pad);
2. among maximum-cardinality plans, maximise the smallest pressure-score
   margin so the hull closest to the scoring line keeps the most headroom;
3. then keep improving every next-smallest margin (leximin ordering): an
   improvement that never hurts a tighter hull is always preferred;
4. deterministic tie breaks by hull and pad code so the API answer is stable.

The module only reasons about candidate edges supplied by the database layer
and has no I/O of its own.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Edge:
    hull: str
    pad: str
    # Pressure-score headroom: min over empty/loaded states of
    # maximum_residual - relative_residual. Always non-negative here because
    # failing fittings are filtered out before matching.
    pressure_margin: float
    # Smallest remaining offset allowance across the two witnessed states.
    offset_headroom_mm: float
    # Cavity width left over after seating the pad.
    width_headroom_mm: int
    fitting: str


def _rank_edges(edges):
    """Distinct pressure margins, widest first, with their dense rank."""
    values = sorted({round(e.pressure_margin, 6) for e in edges}, reverse=True)
    return {value: rank for rank, value in enumerate(values)}, values


def _edge_weight(rank, base):
    """Leximin cost for an edge at dense margin ``rank`` (0 = widest margin).

    Each rank costs a full factor ``base`` more than the rank above it, and
    ``base`` is one larger than any flow a matching can ever carry, so moving
    one edge to a better rank can never be paid for by worse-rank edges:
    minimising total cost over a fixed-size matching optimises the worst
    margin first, then the next worst, and so on (leximin).
    """
    return base ** rank


def _maximum_cardinality(edges):
    """Kuhn augmenting-path maximum bipartite matching."""
    adjacency = {}
    pads = set()
    for edge in edges:
        adjacency.setdefault(edge.hull, []).append(edge)
        pads.add(edge.pad)
    for hull in adjacency:
        adjacency[hull].sort(key=lambda e: e.pad)
    match_pad = {}

    def augment(hull, seen):
        for edge in adjacency[hull]:
            if edge.pad in seen:
                continue
            seen.add(edge.pad)
            if edge.pad not in match_pad or augment(match_pad[edge.pad], seen):
                match_pad[edge.pad] = hull
                return True
        return False

    for hull in sorted(adjacency):
        augment(hull, set())
    return len(match_pad), match_pad


class _MinCostFlow:
    """SPFA min-cost flow on the source-hulls-pads-sink network."""

    def __init__(self):
        self.g = {}

    def _node(self, node):
        self.g.setdefault(node, [])

    def add_edge(self, u, v, capacity, cost, tag=None):
        self._node(u)
        self._node(v)
        # Arc layout: [to, residual_capacity, cost, paired_arc, tag]
        forward = [v, capacity, cost, None, tag]
        backward = [u, 0, -cost, forward, tag]
        forward[3] = backward
        self.g[u].append(forward)
        self.g[v].append(backward)

    def push(self, source, sink, wanted):
        flow = 0
        while flow < wanted:
            dist = {node: None for node in self.g}
            prev = {}
            queue = [source]
            queued = {source}
            dist[source] = 0
            head = 0
            while head < len(queue):
                u = queue[head]
                head += 1
                queued.discard(u)
                for i, arc in enumerate(self.g[u]):
                    v, capacity, cost, _paired, _tag = arc
                    if capacity <= 0:
                        continue
                    nd = dist[u] + cost
                    if dist[v] is None or nd < dist[v]:
                        dist[v] = nd
                        prev[v] = (u, i)
                        if v not in queued:
                            queue.append(v)
                            queued.add(v)
            if dist[sink] is None:
                break
            v = sink
            while v != source:
                u, i = prev[v]
                arc = self.g[u][i]
                arc[1] -= 1
                arc[3][1] += 1
                v = u
            flow += 1
        return flow


def recommend(edges):
    """Return ``(picked_edges, unmatched_hulls)`` for a candidate edge list.

    ``picked_edges`` is the leximin-optimal maximum matching; unmatched hulls
    are hulls from the input that the maximum plan cannot cover.
    """
    if not edges:
        return [], sorted({e.hull for e in edges})

    hulls = sorted({e.hull for e in edges})
    pads = sorted({e.pad for e in edges})
    pad_index = {pad: i for i, pad in enumerate(pads)}
    rank_of, _values = _rank_edges(edges)
    # No matching contains more than one edge per pad; this base makes the
    # leximin positional encoding carry-free.
    base = len(pads) + 1

    cardinality, _ = _maximum_cardinality(edges)
    if cardinality == 0:
        return [], hulls

    mcf = _MinCostFlow()
    source, sink = "source", "sink"
    mcf.add_edge(source, sink, 0, 0)  # ensure both terminals exist
    for hull in hulls:
        mcf.add_edge(source, hull, 1, 0)
    for pad in pads:
        mcf.add_edge(pad, sink, 1, 0)
    for edge in edges:
        # Primary: leximin margin cost. Secondary: pad index, scaled below
        # the smallest primary step (>=1), so it only breaks exact ties and
        # keeps the plan deterministic.
        primary = _edge_weight(rank_of[round(edge.pressure_margin, 6)], base)
        cost = primary * base + pad_index[edge.pad]
        mcf.add_edge(edge.hull, edge.pad, 1, cost, tag=edge)

    pushed = mcf.push(source, sink, cardinality)
    if pushed != cardinality:
        raise RuntimeError("min-cost flow could not reach the maximum matching")

    picked = []
    matched_hulls = set()
    for edge in edges:
        for arc in mcf.g[edge.pad]:
            # A residual back-arc at full capacity means the tagged hull->pad
            # edge currently carries one unit of flow.
            if arc[4] is edge and arc[0] == edge.hull and arc[1] == 1:
                picked.append(edge)
                matched_hulls.add(edge.hull)
                break
    picked.sort(key=lambda e: e.hull)
    return picked, [hull for hull in hulls if hull not in matched_hulls]


def tightest(edges):
    """Smallest pressure margin in a matching, or ``None`` when empty."""
    if not edges:
        return None
    return min(edge.pressure_margin for edge in edges)
