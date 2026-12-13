"""Exact price ranking without constructing the Cartesian product of flights."""

import datetime as dt
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush, heapify
from itertools import groupby
from typing import NamedTuple


KIND_RANK = {'oneway': 0, 'roundtrip': 1, 'split': 2}


@dataclass(frozen=True, slots=True)
class CompactOffer:
    row_id: int
    kind: str
    origin: str
    destination: str
    dep_date: str
    dep_ord: int
    ret_date: str
    price: float
    stops: int
    flight_key: str
    dep_airport: str
    arr_airport: str
    dep_dt: str
    arr_dt: str
    found_at: str


# Prices inside the index are integer euro cents, including both budget bounds.
# A run is one outbound and a shared, price-ordered list of compatible returns
# (cents, canonical key, row id). A standalone quote uses one zero-cost sentinel.
_NO_RETURN = ((0, '', 0),)


class _Run(NamedTuple):
    base: int
    order: tuple
    out_id: int
    returns: tuple
    count: int

    def entry(self, pos: int) -> tuple:
        price, key, row_id = self.returns[pos]
        return (self.base + price, *self.order, key, self.out_id, row_id)

    def below(self, price: int) -> int:
        return bisect_left(self.returns, (price - self.base,), 0, self.count)


@dataclass(frozen=True, slots=True)
class ResultIndex:
    runs: tuple[_Run, ...]
    total_results: int
    best_price: float | None
    uncertain_excluded: int

    def _seek(self, offset: int) -> tuple[list[int], int]:
        """Skip whole price bands, then whole ties, even on a very deep page."""
        low = self.runs[0].entry(0)[0]
        high = max(r.base + r.returns[r.count - 1][0] for r in self.runs)
        while low < high:
            mid = (low + high) // 2
            if sum(r.below(mid + 1) for r in self.runs) <= offset:
                low = mid + 1
            else:
                high = mid
        positions = [r.below(low) for r in self.runs]
        skip = offset - sum(positions)
        if skip:
            # Within a price tie the flight key of the return is compared
            # *after* every field of order. Only equal prefixes need merging.
            ties = sorted((r.order, i, r.below(low + 1) - pos)
                          for i, (r, pos) in enumerate(zip(self.runs, positions))
                          if pos < r.count and r.base + r.returns[pos][0] == low)
            for _, group in groupby(ties, key=lambda tie: tie[0]):
                block = list(group)
                size = sum(t[2] for t in block)
                if size > skip:
                    if len(block) == 1:
                        positions[block[0][1]] += skip
                        skip = 0
                    break
                for _, i, length in block:
                    positions[i] += length
                skip -= size
                if not skip:
                    break
        return positions, skip

    def page(self, offset: int, limit: int) -> list[tuple]:
        if offset >= self.total_results or limit <= 0:
            return []
        if self.total_results == len(self.runs):
            return [r.entry(0) for r in self.runs[offset:offset + limit]]
        if offset > 128:
            positions, skip = self._seek(offset)
        else:
            # The first N results can only come from the first N run heads.
            positions = [0] * min(offset + limit, len(self.runs))
            skip = offset
        heap = [(r.entry(pos), i, pos) for i, (r, pos) in enumerate(zip(self.runs, positions))
                if pos < r.count]
        heapify(heap)
        results = []
        while heap and len(results) < limit:
            entry, i, pos = heappop(heap)
            if skip:
                skip -= 1
            else:
                results.append(entry)
            run = self.runs[i]
            if pos + 1 < run.count:
                heappush(heap, (run.entry(pos + 1), i, pos + 1))
        return results


class _ReturnGroup:
    """Same route constraints, departure date and stop count."""

    def __init__(self, rows, to_utc):
        timed = []
        self.unknown = 0
        for b in rows:
            interval = to_utc(b.dep_airport, b.dep_dt)
            if interval is None:
                self.unknown += 1
            else:
                timed.append((*interval, (round(b.price * 100), b.flight_key, b.row_id)))
        timed.sort()
        self.earliest = [t[0] for t in timed]
        self.latest = sorted(t[1] for t in timed)
        self.fares = [t[2] for t in timed]
        self.blocks = {}

    def eligible(self, arrival):
        n = len(self.fares)
        if arrival is None:
            return (), self.unknown + n
        # Valid iff earliest departure > latest arrival. Invalid iff latest
        # departure <= earliest arrival. Everything else is DST-ambiguous.
        start = bisect_right(self.earliest, arrival[1])
        uncertain = self.unknown + start - bisect_right(self.latest, arrival[0])
        if start == n:
            return (), uncertain
        if start not in self.blocks:
            # Most arrivals precede the entire group. If flights overlap, split
            # the valid suffix into shared aligned ranges, avoiding one copy per
            # arrival time even when every outbound has a different cutoff.
            chunks = []
            pos = start
            while pos < n:
                end = min(n, pos + (pos & -pos)) if pos else n
                key = (pos, end)
                if key not in self.blocks:
                    self.blocks[key] = tuple(sorted(self.fares[pos:end]))
                chunks.append(self.blocks[key])
                pos = end
            self.blocks[start] = tuple(chunks)
        return self.blocks[start], uncertain


def build_index(parameters, compact_offers, direct, to_utc) -> ResultIndex:
    roundtrip = parameters.get('roundtrip', True)
    budget = parameters.get('max_price')
    ceiling = round(budget * 100) if budget is not None else None
    best = {}
    for item in compact_offers:
        if direct and (item.stops or item.kind != 'oneway'):
            continue
        old = best.get(item.flight_key)
        if old is None or (item.price, item.found_at, item.row_id) < (old.price, old.found_at, old.row_id):
            best[item.flight_key] = item

    runs = []
    uncertain = 0
    origins = set(parameters.get('origins') or ())
    destinations = set(parameters.get('destinations') or ())
    start, end = parameters.get('start', ''), parameters.get('end', '')
    low, high = parameters.get('min') or 1, parameters.get('max') or 90
    openjaw, alternate = parameters.get('openjaw'), parameters.get('alternate')

    def route(o, d):
        return ('' if alternate else o, '' if openjaw else d)

    outbound = []
    inbound = defaultdict(lambda: defaultdict(list))
    for item in best.values():
        if roundtrip and item.kind == 'oneway':
            if item.origin in destinations and item.destination in origins and item.origin != item.destination:
                inbound[route(item.destination, item.origin), item.dep_ord][item.stops].append(item)
            if item.origin in origins and item.destination in destinations and start <= item.dep_date <= end:
                outbound.append(item)
        elif item.kind == ('roundtrip' if roundtrip else 'oneway'):
            cents = round(item.price * 100)
            if ceiling is None or cents <= ceiling:
                ret = dt.date.fromisoformat(item.ret_date).toordinal() if item.ret_date else 0
                order = (item.dep_ord, ret, KIND_RANK[item.kind], item.origin, item.destination,
                         item.stops, item.flight_key)
                runs.append(_Run(cents, order, item.row_id, _NO_RETURN, 1))

    # Collapse flexible airports into one lookup. No loop over every possible
    # airport pair, and no visit to a missing day for every flight variant.
    by_route = defaultdict(dict)
    for (key, day), groups in inbound.items():
        by_route[key][day] = [(stops, _ReturnGroup(rows, to_utc)) for stops, rows in groups.items()]
    windows = {}
    for a in outbound:
        key = route(a.origin, a.destination)
        days = by_route.get(key)
        if not days:
            continue
        window = (key, a.dep_ord)
        if window not in windows:
            windows[window] = [(day, stops, group) for day in range(a.dep_ord + low, a.dep_ord + high + 1)
                               for stops, group in days.get(day, ())]
        arrival = to_utc(a.arr_airport, a.arr_dt)
        cents = round(a.price * 100)
        for day, stops, group in windows[window]:
            chunks, excluded = group.eligible(arrival)
            uncertain += excluded
            for fares in chunks:
                count = len(fares) if ceiling is None else bisect_left(fares, (ceiling - cents + 1,))
                if count:
                    order = (a.dep_ord, day, KIND_RANK['split'], a.origin, a.destination,
                             max(a.stops, stops), a.flight_key)
                    runs.append(_Run(cents, order, a.row_id, fares, count))

    runs.sort(key=lambda r: r.entry(0))
    return ResultIndex(tuple(runs), sum(r.count for r in runs),
                       runs[0].entry(0)[0] / 100 if runs else None, uncertain)
