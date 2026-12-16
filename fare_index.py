"""Exact price ranking without constructing the Cartesian product of flights."""

import datetime as dt
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush, heapify
from itertools import groupby
from operator import itemgetter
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
        target = price - self.base
        returns = self.returns
        if target <= returns[0][0]:
            return 0
        count = self.count
        if target > returns[count - 1][0]:
            return count
        return bisect_left(returns, (target,), 0, count)


def _advance_tied_block(runs: tuple[_Run, ...], positions: list[int],
                        block: list[tuple], low: int, skip: int) -> int:
    """Advance pointers across k sorted slices sharing (price == low, order) by `skip` items."""
    out_ids = {runs[i].out_id for _, i, _ in block}
    if len(out_ids) > 1:
        return skip
    indices = [i for _, i, _ in block]
    returns_list = [runs[i].returns for i in indices]
    ret_prices = [low - runs[i].base for i in indices]
    lo = [positions[i] for i in indices]
    hi = [positions[i] + length for _, i, length in block]
    k = len(indices)
    rem = skip

    while rem > 0:
        best_m = 0
        best_span = hi[0] - lo[0]
        for m in range(1, k):
            span = hi[m] - lo[m]
            if span > best_span:
                best_span = span
                best_m = m
        mid = (lo[best_m] + hi[best_m]) // 2
        _, piv_key, piv_row_id = returns_list[best_m][mid]

        lt = [0] * k
        le = [0] * k
        count_lt = 0
        count_le = 0
        for m in range(k):
            target = (ret_prices[m], piv_key, piv_row_id)
            lt_m = bisect_left(returns_list[m], target, lo[m], hi[m])
            le_m = bisect_right(returns_list[m], target, lt_m, hi[m])
            lt[m] = lt_m
            le[m] = le_m
            count_lt += lt_m - lo[m]
            count_le += le_m - lo[m]

        if rem < count_lt:
            hi = lt
        elif rem >= count_le:
            lo = le
            rem -= count_le
        else:
            lo = lt
            rem -= count_lt
            for m in range(k):
                if not rem:
                    break
                avail = le[m] - lo[m]
                if avail:
                    take = rem if rem < avail else avail
                    lo[m] += take
                    rem -= take
            break

    for i, pos in zip(indices, lo):
        positions[i] = pos
    return 0


@dataclass(frozen=True, slots=True)
class ResultIndex:
    runs: tuple[_Run, ...]
    total_results: int
    best_price: float | None
    uncertain_excluded: int

    def _seek(self, offset: int) -> tuple[list[int], int, int]:
        """Skip whole price bands, then whole ties, even on a very deep page."""
        runs = self.runs
        low = runs[0].base + runs[0].returns[0][0]
        high = low
        group_counts: dict[tuple[int, int, int], list] = {}
        for r in runs:
            ret0 = r.returns[0][0]
            ret_last = r.returns[r.count - 1][0]
            r_high = r.base + ret_last
            if r_high > high:
                high = r_high
            gk = (r.base, id(r.returns), r.count)
            slot = group_counts.get(gk)
            if slot is None:
                group_counts[gk] = [r.base + ret0, r.base, r.returns, r.count, ret0, ret_last, 1]
            else:
                slot[6] += 1
        groups = sorted(group_counts.values(), key=itemgetter(0))
        while low < high:
            mid = (low + high) // 2
            probe = mid + 1
            total = 0
            for min_p, base, returns, count, ret0, ret_last, mult in groups:
                if min_p > mid:
                    break
                target = probe - base
                if target > ret_last:
                    total += count * mult
                else:
                    total += bisect_left(returns, (target,), 0, count) * mult
                if total > offset:
                    break
            if total <= offset:
                low = mid + 1
            else:
                high = mid

        # Only runs with min_price <= low can have pos > 0 or ties at price == low.
        # runs is sorted by entry(0), so min_price is non-decreasing.
        lo_i, hi_i = 0, len(runs)
        while lo_i < hi_i:
            m = (lo_i + hi_i) // 2
            rm = runs[m]
            if rm.base + rm.returns[0][0] <= low:
                lo_i = m + 1
            else:
                hi_i = m
        active_low = lo_i

        below_cache: dict[tuple[int, int, int], int] = {}
        positions = []
        total_below = 0
        for i in range(active_low):
            r = runs[i]
            gk = (r.base, id(r.returns), r.count)
            pos = below_cache.get(gk)
            if pos is None:
                pos = r.below(low)
                below_cache[gk] = pos
            positions.append(pos)
            total_below += pos

        skip = offset - total_below
        if skip:
            # Within a price tie the flight key of the return is compared
            # *after* every field of order. Only equal prefixes need merging.
            next_cache: dict[tuple[int, int, int], int] = {}
            ties = []
            for i, pos in enumerate(positions):
                r = runs[i]
                if pos < r.count and r.base + r.returns[pos][0] == low:
                    gk = (r.base, id(r.returns), r.count)
                    nxt = next_cache.get(gk)
                    if nxt is None:
                        nxt = r.below(low + 1)
                        next_cache[gk] = nxt
                    ties.append((r.order, i, nxt - pos))
            ties.sort()
            for _, group in groupby(ties, key=itemgetter(0)):
                block = list(group)
                size = sum(t[2] for t in block)
                if size > skip:
                    if len(block) == 1:
                        positions[block[0][1]] += skip
                        skip = 0
                    else:
                        skip = _advance_tied_block(runs, positions, block, low, skip)
                    break
                for _, i, length in block:
                    positions[i] += length
                skip -= size
                if not skip:
                    break
        return positions, skip, active_low

    def page(self, offset: int, limit: int) -> list[tuple]:
        if offset < 0:
            raise ValueError('offset must be non-negative')
        if offset >= self.total_results or limit <= 0:
            return []
        runs = self.runs
        if self.total_results == len(runs):
            return [r.entry(0) for r in runs[offset:offset + limit]]
        if offset > 128:
            positions, skip, active_low = self._seek(offset)
            # Runs at index >= active_low are untouched (pos == 0) and sorted by entry(0),
            # so at most (skip + limit) of them can ever enter the top (skip + limit) results.
            tail_end = min(len(runs), active_low + skip + limit)
            heap = [(runs[i].entry(pos), i, pos) for i, pos in enumerate(positions)
                    if pos < runs[i].count]
            heap.extend((runs[i].entry(0), i, 0) for i in range(active_low, tail_end))
        else:
            # The first N results can only come from the first N run heads.
            head_end = min(offset + limit, len(runs))
            skip = offset
            heap = [(runs[i].entry(0), i, 0) for i in range(head_end)]
        heapify(heap)
        results = []
        while heap and len(results) < limit:
            entry, i, pos = heappop(heap)
            if skip:
                skip -= 1
            else:
                results.append(entry)
            run = runs[i]
            if pos + 1 < run.count:
                heappush(heap, (run.entry(pos + 1), i, pos + 1))
        return results


class _ReturnGroup:
    """Same route constraints, departure date and stop count."""

    __slots__ = ('unknown', 'earliest', 'latest', 'fares', 'blocks',
                 '_full_chunk', '_min_earliest', '_exact')

    def __init__(self, rows, to_utc):
        timed = []
        self.unknown = 0
        exact = True
        for b in rows:
            interval = to_utc(b.dep_airport, b.dep_dt)
            if interval is None:
                self.unknown += 1
            else:
                lo, hi = interval
                if lo != hi:
                    exact = False
                timed.append((lo, hi, (round(b.price * 100), b.flight_key, b.row_id)))
        timed.sort(key=itemgetter(0))
        self.earliest = [t[0] for t in timed]
        self._exact = exact
        self.latest = self.earliest if exact else sorted(t[1] for t in timed)
        self.fares = [t[2] for t in timed]
        self.blocks = {}
        self._full_chunk = None
        self._min_earliest = self.earliest[0] if self.earliest else None

    def eligible(self, arrival, min_turnaround: int = 0):
        n = len(self.fares)
        if arrival is None:
            return (), self.unknown + n
        if not n:
            return (), self.unknown
        arr_min, arr_max = arrival
        if min_turnaround:
            req_min = arr_min + min_turnaround
            req_max = arr_max + min_turnaround
            if req_max <= self._min_earliest:
                chunk = self._full_chunk
                if chunk is None:
                    chunk = (tuple(sorted(self.fares)),)
                    self._full_chunk = chunk
                return chunk, self.unknown
            start = bisect_left(self.earliest, req_max)
            if self._exact and req_min == req_max:
                uncertain = self.unknown
            else:
                uncertain = self.unknown + start - bisect_left(self.latest, req_min)
        else:
            # Fast path: arrival precedes every return flight in this group.
            if arr_max < self._min_earliest:
                chunk = self._full_chunk
                if chunk is None:
                    chunk = (tuple(sorted(self.fares)),)
                    self._full_chunk = chunk
                return chunk, self.unknown
            # Valid iff earliest departure > latest arrival. Invalid iff latest
            # departure <= earliest arrival. Everything else is DST-ambiguous.
            start = bisect_right(self.earliest, arr_max)
            if self._exact and arr_min == arr_max:
                uncertain = self.unknown
            else:
                uncertain = self.unknown + start - bisect_right(self.latest, arr_min)
        if start == n:
            return (), uncertain
        if start == 0:
            chunk = self._full_chunk
            if chunk is None:
                chunk = (tuple(sorted(self.fares)),)
                self._full_chunk = chunk
            return chunk, uncertain
        if start not in self.blocks:
            # If flights overlap, split the valid suffix into shared aligned
            # ranges, avoiding one copy per arrival time even when every
            # outbound has a different cutoff.
            chunks = []
            pos = start
            while pos < n:
                end = min(n, pos + (pos & -pos))
                key = (pos, end)
                if key not in self.blocks:
                    self.blocks[key] = tuple(sorted(self.fares[pos:end]))
                chunks.append(self.blocks[key])
                pos = end
            self.blocks[start] = tuple(chunks)
        return self.blocks[start], uncertain


def build_index(
    parameters,
    compact_offers,
    direct,
    to_utc,
    *,
    min_turnaround_seconds: int = 0,
) -> ResultIndex:
    if min_turnaround_seconds < 0:
        raise ValueError('min_turnaround_seconds must be non-negative')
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
    raw_min = parameters.get('min')
    raw_max = parameters.get('max')
    low = 1 if raw_min is None else int(raw_min)
    high = 90 if raw_max is None else int(raw_max)
    openjaw, alternate = parameters.get('openjaw'), parameters.get('alternate')

    def route(o, d):
        return ('' if alternate else o, '' if openjaw else d)

    outbound = []
    inbound = defaultdict(lambda: defaultdict(list))
    ret_ordinals = {'': 0}
    for item in best.values():
        if roundtrip and item.kind == 'oneway':
            if item.origin != item.destination:
                if item.origin in destinations and item.destination in origins:
                    inbound[route(item.destination, item.origin), item.dep_ord][item.stops].append(item)
                if item.origin in origins and item.destination in destinations and start <= item.dep_date <= end:
                    outbound.append(item)
        elif item.kind == ('roundtrip' if roundtrip else 'oneway'):
            cents = round(item.price * 100)
            if ceiling is None or cents <= ceiling:
                ret_str = item.ret_date
                ret = ret_ordinals.get(ret_str)
                if ret is None:
                    ret = dt.date.fromisoformat(ret_str).toordinal()
                    ret_ordinals[ret_str] = ret
                order = (item.dep_ord, ret, KIND_RANK[item.kind], item.origin, item.destination,
                         item.stops, item.flight_key)
                runs.append(_Run(cents, order, item.row_id, _NO_RETURN, 1))

    utc_cache = {}

    def cached_to_utc(airport, dt_str):
        cache_key = (airport, dt_str)
        if cache_key not in utc_cache:
            utc_cache[cache_key] = to_utc(airport, dt_str)
        return utc_cache[cache_key]

    # Collapse flexible airports into one lookup. No loop over every possible
    # airport pair, and no visit to a missing day for every flight variant.
    by_route = defaultdict(dict)
    for (key, day), groups in inbound.items():
        by_route[key][day] = [(stops, _ReturnGroup(rows, cached_to_utc)) for stops, rows in groups.items()]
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
        arrival = cached_to_utc(a.arr_airport, a.arr_dt)
        cents = round(a.price * 100)
        for day, stops, group in windows[window]:
            chunks, excluded = group.eligible(arrival, min_turnaround_seconds)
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
