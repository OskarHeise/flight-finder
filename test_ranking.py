"""Compare the lazy index with exhaustive ranking on deterministic schedules."""
import datetime as dt
import random
import unittest
from itertools import product

import app
from fare_index import CompactOffer, build_index
from test_engine import make_offer
from test_performance import _reference_combine


def compact(index, offer):
    day = offer['date']
    return CompactOffer(
        index, offer['kind'], offer['origin'], offer['destination'], day,
        dt.date.fromisoformat(day).toordinal(), offer['return_date'], offer['price'],
        offer['stops'], app.offer_flight_key(offer), *app._extract_offer_endpoints(offer),
        offer['found_at'],
    )


class RankingTests(unittest.TestCase):
    def test_seek_matches_exhaustive_with_ties_flexibility_dst_and_budget(self):
        rng = random.Random(919)
        p = dict(origins=['VCE', 'TSF'], destinations=['BCN', 'LIS'],
                 start='2026-10-24', end='2026-10-25', min=1, max=2, roundtrip=True)
        offers = []
        for origin, destination in product(p['origins'], p['destinations']):
            for offset in range(2):
                day = f'2026-10-{24 + offset}'
                tomorrow = f'2026-10-{25 + offset}'
                for i in range(10):
                    out = make_offer(origin, destination, day, rng.choice([25, 30, 30, 30.15]),
                                     dep_time=(19, i), arr_date=tomorrow, arr_time=(i % 5, i))
                    back = make_offer(destination, origin, tomorrow, rng.choice([25, 30, 30, 30.25]),
                                      dep_time=(i, 5), arr_time=(i + 2, 15))
                    out['stops'], back['stops'] = rng.randrange(3), rng.randrange(3)
                    offers.extend([out, back, dict(out, price=95)])
                offers.append(make_offer(origin, destination, day, 60, return_date=tomorrow, kind='roundtrip'))
        rng.shuffle(offers)
        offer_map = dict(enumerate(offers, 1))
        rows = [compact(i, o) for i, o in offer_map.items()]
        for openjaw, alternate, direct, budget in product([False, True], [False, True], [False, True], [None, 60.15]):
            params = dict(p, openjaw=openjaw, alternate=alternate, max_price=budget)
            source = [o for o in offers if not direct or (o['kind'] == 'oneway' and o['stops'] == 0)]
            reference = _reference_combine(dict(parameters=params, offers=source))
            if budget is not None:
                reference = [o for o in reference if o['price'] <= budget]
            with self.subTest(params=params, direct=direct):
                index = build_index(params, rows, direct, app.local_to_utc_interval)
                self.assertEqual(index.total_results, len(reference))
                self.assertEqual(index.best_price, reference[0]['price'] if reference else None)
                for offset in (0, 5, 125, 128, 129, 210, len(reference) // 2, max(0, len(reference) - 7),
                               len(reference), 10**20):
                    results = [app._materialize_entry(e, offer_map) for e in index.page(offset, 11)]
                    self.assertEqual(results, reference[offset:offset + 11], f'offset={offset}')

    def test_millions_of_tied_combinations_have_linear_storage_and_random_access(self):
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=1, max=1, roundtrip=True)
        count = 3000
        rows = []
        for day, origin, destination in [(1, 'VCE', 'BCN'), (2, 'BCN', 'VCE')]:
            date = f'2027-01-0{day}'
            for i in range(count):
                rows.append(CompactOffer(len(rows) + 1, 'oneway', origin, destination, date, day, '',
                                         50, 0, f'{day}-{i:04}', origin, destination, date + 'T09:00',
                                         date + 'T11:00', ''))
        index = build_index(p, rows, False, app.local_to_utc_interval)
        self.assertEqual(index.total_results, count ** 2)
        self.assertEqual(len(index.runs), count)
        self.assertEqual(len({id(run.returns) for run in index.runs}), 1)
        for offset in (0, 123, 1234567, count ** 2 - 3):
            entries = index.page(offset, 5)
            self.assertEqual([e[9:] for e in entries], [(i // count + 1, count + i % count + 1)
                                                      for i in range(offset, min(offset + 5, count ** 2))])

    def test_uncertain_counts_include_missing_and_overlapping_intervals_only(self):
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=1, max=1, roundtrip=True)
        times = [None, (0, 2), (0, 0), (1, 3), (2, 2), (3, 5), (5, 7)]
        offers = [CompactOffer(day * 100 + i, 'oneway', o, d, f'2027-01-0{day}', day,
                               '', 1, 0, f'{day}-{i}', o, d, i, i, '')
                  for day, o, d in ((1, 'VCE', 'BCN'), (2, 'BCN', 'VCE')) for i in range(len(times))]
        idx = build_index(p, offers, False, lambda _, i: times[i])
        states = [app.compare_arrival_departure(a, b) for a, b in product(times, repeat=2)]
        self.assertEqual(idx.uncertain_excluded, states.count('uncertain'))
        self.assertEqual(idx.total_results, states.count('valid'))

    def test_multi_chunk_fenwick_tie_seek_matches_exhaustive(self):
        # Overlapping arrival triggers Fenwick power-of-2 chunk splitting so multiple runs
        # share the exact same (price, order) and exercise k-way selection in _seek().
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=1, max=1, roundtrip=True, openjaw=False, alternate=False)
        d1 = dt.date(2027, 1, 1).toordinal()
        d2 = dt.date(2027, 1, 2).toordinal()
        rows = [
            CompactOffer(1, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 50.0, 0,
                         'out-overlap-a', 'VCE', 'BCN', '2027-01-01T23:00', '2027-01-02T01:00', ''),
            CompactOffer(2, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 50.0, 0,
                         'out-overlap-b', 'VCE', 'BCN', '2027-01-01T23:30', '2027-01-02T02:15', ''),
        ]
        # 600 return flights across the whole day with mostly tied prices (50.0) plus cheaper (40.0) and pricier (60.0)
        rng = random.Random(42)
        for i in range(600):
            minute = (i * 2) % 1440
            dep_str = f'2027-01-02T{minute // 60:02d}:{minute % 60:02d}'
            price = rng.choice([40.0, 50.0, 50.0, 50.0, 60.0])
            rows.append(
                CompactOffer(i + 3, 'oneway', 'BCN', 'VCE', '2027-01-02', d2, '', price, 0,
                             f'ret-{i:04d}', 'BCN', 'VCE', dep_str, dep_str, '')
            )
        index = build_index(p, rows, False, app.local_to_utc_interval)
        self.assertGreater(len(index.runs), 4)
        # Exhaustive reference via full page(0, total)
        full = index.page(0, index.total_results)
        self.assertEqual(len(full), index.total_results)
        self.assertEqual(full, sorted(full))
        for offset in (0, 1, 128, 129, 130, 200, 350, 500, index.total_results // 2,
                       index.total_results - 17, index.total_results - 1, index.total_results):
            with self.subTest(offset=offset):
                self.assertEqual(index.page(offset, 13), full[offset:offset + 13])

    def test_negative_offset_zero_limit_and_empty_index(self):
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=1, max=1, roundtrip=True)
        empty = build_index(p, [], False, app.local_to_utc_interval)
        self.assertEqual(empty.total_results, 0)
        self.assertIsNone(empty.best_price)
        self.assertEqual(empty.page(0, 5), [])
        with self.assertRaises(ValueError):
            empty.page(-1, 5)

        d1 = dt.date(2027, 1, 1).toordinal()
        d2 = dt.date(2027, 1, 2).toordinal()
        rows = [
            CompactOffer(1, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 30, 0, 'a', 'VCE', 'BCN',
                         '2027-01-01T09:00', '2027-01-01T11:00', ''),
            CompactOffer(2, 'oneway', 'BCN', 'VCE', '2027-01-02', d2, '', 40, 0, 'b', 'BCN', 'VCE',
                         '2027-01-02T09:00', '2027-01-02T11:00', ''),
        ]
        idx = build_index(p, rows, False, app.local_to_utc_interval)
        self.assertEqual(idx.page(0, 0), [])
        self.assertEqual(idx.page(0, -3), [])
        with self.assertRaises(ValueError):
            idx.page(-1, 5)

    def test_min_turnaround_zero_min_stay_and_self_route_guard(self):
        # 1. Exact min_turnaround_seconds boundary + DST-ambiguous turnaround uncertainty
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=0, max=0, roundtrip=True, openjaw=False, alternate=False)
        d1 = dt.date(2027, 1, 1).toordinal()
        times = {
            'arr_exact': (1000, 1000),
            'arr_ambig': (1000, 4600),
            'dep_too_early': (4599, 4599),  # arr_exact + 3599 (< 3600)
            'dep_exact': (4600, 4600),      # arr_exact + 3600 (== 3600 -> valid)
            'dep_ambig_mid': (5000, 5000),  # between arr_ambig[0]+3600=4600 and arr_ambig[1]+3600=8200 -> uncertain
            'dep_after_ambig': (8200, 8200),
        }
        rows = [
            CompactOffer(1, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 30, 0, 'out1',
                         'VCE', 'BCN', 't', 'arr_exact', ''),
            CompactOffer(2, 'oneway', 'BCN', 'VCE', '2027-01-01', d1, '', 40, 0, 'ret1',
                         'BCN', 'VCE', 'dep_too_early', 't', ''),
            CompactOffer(3, 'oneway', 'BCN', 'VCE', '2027-01-01', d1, '', 45, 0, 'ret2',
                         'BCN', 'VCE', 'dep_exact', 't', ''),
        ]
        # min=0 must NOT be overwritten to 1: same-day return pairs cleanly.
        idx_no_buf = build_index(p, rows, False, lambda _, k: times[k])
        self.assertEqual(idx_no_buf.total_results, 2)
        idx_buf = build_index(p, rows, False, lambda _, k: times[k], min_turnaround_seconds=3600)
        self.assertEqual(idx_buf.total_results, 1)
        self.assertEqual(idx_buf.best_price, 75.0)
        self.assertEqual(idx_buf.uncertain_excluded, 0)

        # Ambiguous arrival with turnaround buffer: dep_ambig_mid is uncertain, dep_after_ambig is valid.
        rows_ambig = [
            CompactOffer(10, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 30, 0, 'out_a',
                         'VCE', 'BCN', 't', 'arr_ambig', ''),
            CompactOffer(11, 'oneway', 'BCN', 'VCE', '2027-01-01', d1, '', 40, 0, 'ret_early',
                         'BCN', 'VCE', 'dep_too_early', 't', ''),
            CompactOffer(12, 'oneway', 'BCN', 'VCE', '2027-01-01', d1, '', 42, 0, 'ret_mid',
                         'BCN', 'VCE', 'dep_ambig_mid', 't', ''),
            CompactOffer(13, 'oneway', 'BCN', 'VCE', '2027-01-01', d1, '', 50, 0, 'ret_late',
                         'BCN', 'VCE', 'dep_after_ambig', 't', ''),
        ]
        idx_ambig = build_index(p, rows_ambig, False, lambda _, k: times[k], min_turnaround_seconds=3600)
        self.assertEqual(idx_ambig.total_results, 1)
        self.assertEqual(idx_ambig.best_price, 80.0)
        self.assertEqual(idx_ambig.uncertain_excluded, 1)

        with self.assertRaises(ValueError):
            build_index(p, [], False, app.local_to_utc_interval, min_turnaround_seconds=-1)

        # 2. Overlapping origins/destinations must ignore degenerate origin == destination outbound offers.
        p_overlap = dict(origins=['VCE', 'BCN'], destinations=['VCE', 'BCN'],
                         start='2027-01-01', end='2027-01-01', min=1, max=1,
                         roundtrip=True, openjaw=True, alternate=True)
        d2 = dt.date(2027, 1, 2).toordinal()
        overlap_rows = [
            CompactOffer(1, 'oneway', 'VCE', 'VCE', '2027-01-01', d1, '', 10, 0, 'self-out',
                         'VCE', 'VCE', '2027-01-01T08:00', '2027-01-01T09:00', ''),
            CompactOffer(2, 'oneway', 'BCN', 'VCE', '2027-01-02', d2, '', 40, 0, 'valid-ret',
                         'BCN', 'VCE', '2027-01-02T10:00', '2027-01-02T12:00', ''),
        ]
        idx_overlap = build_index(p_overlap, overlap_rows, False, app.local_to_utc_interval)
        self.assertEqual(idx_overlap.total_results, 0)

    def test_tail_trimmed_heap_matches_exhaustive_on_many_runs(self):
        p = dict(origins=['VCE'], destinations=['BCN'], start='2027-01-01', end='2027-01-01',
                 min=1, max=1, roundtrip=True)
        d1 = dt.date(2027, 1, 1).toordinal()
        d2 = dt.date(2027, 1, 2).toordinal()
        rng = random.Random(1337)
        rows = []
        rid = 1
        for i in range(250):
            rows.append(
                CompactOffer(rid, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '',
                             20 + rng.randrange(40), 0, f'o-{i:04d}', 'VCE', 'BCN',
                             '2027-01-01T08:00', '2027-01-01T10:00', '')
            )
            rid += 1
        for j in range(12):
            rows.append(
                CompactOffer(rid, 'oneway', 'BCN', 'VCE', '2027-01-02', d2, '',
                             15 + rng.randrange(30), 0, f'r-{j:04d}', 'BCN', 'VCE',
                             '2027-01-02T09:00', '2027-01-02T11:00', '')
            )
            rid += 1
        idx = build_index(p, rows, False, app.local_to_utc_interval)
        self.assertEqual(idx.total_results, 250 * 12)
        full = idx.page(0, idx.total_results)
        for offset in (129, 250, 1000, 1500, 2990, 2999):
            with self.subTest(offset=offset):
                self.assertEqual(idx.page(offset, 7), full[offset:offset + 7])
