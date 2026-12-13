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
