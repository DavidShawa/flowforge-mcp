"""Places a process definition on a grid: a rank along the flow, and a lane across it.

The browser turns ranks and lanes into pixels, so it can draw the same layout across or down.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

SWEEPS = 6

# A node, or the place where a flow passes a rank between its ends.
Item = str | tuple[int, int]


@dataclass(frozen=True)
class Place:
    rank: int
    lane: float


@dataclass(frozen=True)
class Layout:
    nodes: Mapping[str, Place]
    via: Sequence[tuple[Place, ...]]  # per flow, the places between its source and its target


def layout(nodes: Sequence[str], flows: Sequence[tuple[str, str]]) -> Layout:
    """Every flow must join two of the nodes. Cycles are fine, because drafts can have them."""
    forward = _without_cycles(nodes, flows)
    ranks = _ranks(nodes, forward)

    layers: defaultdict[int, list[Item]] = defaultdict(list)
    for node in nodes:
        layers[ranks[node]].append(node)
    before: defaultdict[Item, list[Item]] = defaultdict(list)
    after: defaultdict[Item, list[Item]] = defaultdict(list)
    chains: list[list[Item]] = []
    for index, (source, target) in enumerate(forward):
        between: list[Item] = [(index, r) for r in range(ranks[source] + 1, ranks[target])]
        for offset, item in enumerate(between, ranks[source] + 1):
            layers[offset].append(item)
        chain = [source, *between, target]
        for a, b in zip(chain, chain[1:], strict=False):
            after[a].append(b)
            before[b].append(a)
        chains.append(between)

    rows = [layers[rank] for rank in range(len(layers))]
    lanes = _lanes(rows, before, after)
    places = {item: Place(rank, lanes[item]) for rank, row in enumerate(rows) for item in row}
    via = []
    for between, flow, original in zip(chains, forward, flows, strict=True):
        points = tuple(places[item] for item in between)
        via.append(points if flow == original else points[::-1])
    return Layout({node: places[node] for node in nodes}, via)


def _without_cycles(
    nodes: Sequence[str], flows: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Turns round every flow that leads back to a node on the way to it."""
    outgoing: defaultdict[str, list[int]] = defaultdict(list)
    for index, (source, _) in enumerate(flows):
        outgoing[source].append(index)
    result = list(flows)
    done: set[str] = set()
    for root in nodes:
        if root in done:
            continue
        path = {root}
        stack = [(root, iter(outgoing[root]))]
        while stack:
            node, rest = stack[-1]
            for index in rest:
                target = flows[index][1]
                if target in path:
                    result[index] = (target, node)
                elif target not in done:
                    path.add(target)
                    stack.append((target, iter(outgoing[target])))
                    break
            else:
                stack.pop()
                path.discard(node)
                done.add(node)
    return result


def _ranks(nodes: Sequence[str], flows: Iterable[tuple[str, str]]) -> dict[str, int]:
    """The longest way to each node, so that no flow points backwards."""
    outgoing: defaultdict[str, list[str]] = defaultdict(list)
    waiting = dict.fromkeys(nodes, 0)
    for source, target in flows:
        if source != target:
            outgoing[source].append(target)
            waiting[target] += 1
    ranks = dict.fromkeys(nodes, 0)
    ready = [node for node in nodes if not waiting[node]]
    for node in ready:  # grows while it is read
        for target in outgoing[node]:
            ranks[target] = max(ranks[target], ranks[node] + 1)
            waiting[target] -= 1
            if not waiting[target]:
                ready.append(target)
    return ranks


def _lanes(
    rows: Sequence[list[Item]],
    before: Mapping[Item, list[Item]],
    after: Mapping[Item, list[Item]],
) -> dict[Item, float]:
    """Pulls every item towards its neighbours: first to choose an order, then to straighten."""
    lanes: dict[Item, float] = {}
    for row in rows:
        lanes |= {item: float(lane) for lane, item in enumerate(row)}

    def pull(item: Item, neighbours: Mapping[Item, list[Item]]) -> float:
        near = neighbours.get(item)
        return sum(lanes[n] for n in near) / len(near) if near else lanes[item]

    for reorder in (True, False):
        for sweep in range(SWEEPS):
            down = sweep % 2 == 0
            for row in rows if down else reversed(rows):
                wanted = {item: pull(item, before if down else after) for item in row}
                if reorder:
                    row.sort(key=wanted.__getitem__)
                lanes |= zip(row, _spread([wanted[item] for item in row]), strict=True)

    first = min(lanes.values(), default=0.0)
    return {item: round(lane - first, 3) for item, lane in lanes.items()}


def _spread(wanted: Sequence[float]) -> list[float]:
    """The nearest positions to those wanted that keep the order and are at least 1 apart."""
    groups: list[tuple[float, int]] = []  # mean offset and size of each run of touching items
    for index, position in enumerate(wanted):
        mean, size = position - index, 1
        while groups and groups[-1][0] > mean:
            other, count = groups.pop()
            mean, size = (mean * size + other * count) / (size + count), size + count
        groups.append((mean, size))
    offsets = [mean for mean, size in groups for _ in range(size)]
    return [offset + index for index, offset in enumerate(offsets)]
