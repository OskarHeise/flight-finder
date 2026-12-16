import datetime as dt
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import app

REF_TODAY = dt.date(2026, 6, 1)


def make_offer(
    o,
    d,
    day,
    price,
    *,
    dep_time=(10, 0),
    arr_date=None,
    arr_time=(12, 0),
    kind='oneway',
    return_date='',
    found_at='2026-06-01T10:00:00Z',
    airlines=None,
    url='https://www.google.com/travel/flights',
    segments=None,
):
    dep_date_list = list(map(int, day.split('-')))
    arr_date_list = list(map(int, (arr_date or day).split('-')))
    if segments is None:
        segments = [
            {
                'from_airport': {'code': o},
                'to_airport': {'code': d},
                'departure': {'date': dep_date_list, 'time': list(dep_time)},
                'arrival': {'date': arr_date_list, 'time': list(arr_time)},
            }
        ]
    return {
        'kind': kind,
        'origin': o,
        'destination': d,
        'date': day,
        'return_date': return_date,
        'price': price,
        'airlines': list(airlines or ['Test']),
        'stops': max(0, len(segments) - 1),
        'found_at': found_at,
        'url': url,
        'segments': segments,
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        Path('.runtime').mkdir(exist_ok=True)
        self.today_patch = patch.object(app, 'current_date', return_value=REF_TODAY)
        self.today_patch.start()
        self.old_db = app.DB
        self.test_db = Path('.runtime') / f'engine-{app.uuid.uuid4().hex}.sqlite3'
        app.DB = self.test_db
        app.clear_result_cache()
        self.p = {
            'origins': ['VCE', 'VCE'],
            'destinations': ['BCN'],
            'start': '2026-06-14',
            'end': '2026-06-14',
            'min': 4,
            'max': 4,
            'roundtrip': True,
            'openjaw': False,
            'alternate': False,
        }

    def tearDown(self):
        self.today_patch.stop()
        app.clear_result_cache()
        app.DB = self.old_db
        for suffix in ('', '-wal', '-shm'):
            Path(str(self.test_db) + suffix).unlink(missing_ok=True)

    def offer(self, o, d, day, price, **kwargs):
        return make_offer(o, d, day, price, **kwargs)

    # --- Planning & Validation ---

    def test_dedup_tasks(self):
        p, t = app.plan(self.p)
        self.assertEqual(len(t), 3)
        self.assertEqual(p['origins'], ['VCE'])

    def test_country_and_city_share_airports_without_duplicate_or_self_routes(self):
        airports = app.airports()
        self.assertTrue(all(len(row['country']) == 2 for row in airports))
        italy = [row['iata'] for row in airports if row['country'] == 'IT']
        milan = ['MXP', 'LIN', 'BGY']
        pairs = {(o, d) for o in italy for d in milan if o != d}
        expected = {(o, d, self.p['start'], '') for o, d in pairs}
        expected.update((d, o, '2026-06-18', '') for o, d in pairs)
        p = dict(self.p, origins=italy, destinations=milan, split_only=True)
        for alternate in (False, True):
            for openjaw in (False, True):
                _, tasks = app.plan(dict(p, alternate=alternate, openjaw=openjaw))
                self.assertCountEqual(tasks, expected)

    def test_large_country_pair_respects_request_limit_in_fast_mode(self):
        airports = app.airports()
        usa = [row['iata'] for row in airports if row['country'] == 'US']
        canada = [row['iata'] for row in airports if row['country'] == 'CA']
        with self.assertRaisesRegex(ValueError, 'Ricerca troppo ampia'):
            app.plan(dict(self.p, origins=usa, destinations=canada, split_only=True, alternate=True, openjaw=True))

    def test_oneway_no_returns(self):
        self.p['roundtrip'] = False
        self.assertEqual(len(app.plan(self.p)[1]), 1)

    def test_oneway_does_not_validate_stay_bounds(self):
        for bad_stay in (
            {'min': None, 'max': None},
            {'min': 0, 'max': 0},
            {'min': 10, 'max': 2},
            {'min': 999, 'max': -5},
        ):
            with self.subTest(bad_stay=bad_stay):
                p = dict(self.p, roundtrip=False, **bad_stay)
                normalized, tasks = app.plan(p)
                self.assertFalse(normalized['roundtrip'])
                self.assertEqual(len(tasks), 1)

    def test_oneway_without_min_max_keys_succeeds(self):
        p = {
            'origins': ['VCE'],
            'destinations': ['BCN'],
            'start': '2026-06-14',
            'end': '2026-06-15',
            'roundtrip': False,
        }
        normalized, tasks = app.plan(p)
        self.assertEqual(len(tasks), 2)
        self.assertIsNone(normalized['min'])
        self.assertIsNone(normalized['max'])

    def test_invalid_range(self):
        self.p['end'] = '2026-06-13'
        with self.assertRaises(ValueError):
            app.plan(self.p)

    def test_start_before_reference_today_rejected(self):
        self.p['start'] = '2026-05-31'
        with self.assertRaises(ValueError):
            app.plan(self.p)

    def test_invalid_stay_for_roundtrip(self):
        for bad_stay in (
            {'min': 5, 'max': 4},
            {'min': 0, 'max': 4},
            {'min': 1, 'max': 91},
            {'min': None, 'max': 4},
            {'min': True, 'max': 4},
            {'min': 2.5, 'max': 4},
        ):
            with self.subTest(bad_stay=bad_stay):
                p = dict(self.p, **bad_stay)
                with self.assertRaises(ValueError):
                    app.plan(p)

    def test_flexible_90_days_7996_unique_tasks_succeeds(self):
        # 2 origins x 2 destinations x 90 dates x 1..20 nights with both openjaw and alternate:
        # 360 outbound one-way + 436 return one-way + 7,200 roundtrips = 7,996 unique queries.
        p = {
            'origins': ['VCE', 'TSF'],
            'destinations': ['BCN', 'GRO'],
            'start': '2026-06-10',
            'end': (dt.date(2026, 6, 10) + dt.timedelta(days=89)).isoformat(),
            'min': 1,
            'max': 20,
            'roundtrip': True,
            'openjaw': True,
            'alternate': True,
        }
        _, tasks = app.plan(p)
        self.assertEqual(len(tasks), 7996)
        self.assertEqual(len(set(tasks)), 7996)
        self.assertEqual(tasks[:3], [
            ('VCE', 'BCN', '2026-06-10', '2026-06-11'),
            ('VCE', 'BCN', '2026-06-10', ''),
            ('BCN', 'VCE', '2026-06-11', ''),
        ])
        est = app.estimate(p)
        self.assertEqual(est['tasks'], 7996)

    def test_exact_30000_unique_bound_stops_at_30001(self):
        # 10 origins x 10 destinations = 100 pairs x 300 days = 30,000 exact one-way queries -> allowed.
        origins = ['VCE', 'TSF', 'BLQ', 'MXP', 'LIN', 'BGY', 'FCO', 'NAP', 'PSA', 'TRN']
        destinations = ['BCN', 'GRO', 'MAD', 'AGP', 'VLC', 'SVQ', 'ALC', 'PMI', 'BIO', 'LIS']
        start = dt.date(2026, 6, 10)
        ok_p = {
            'origins': origins,
            'destinations': destinations,
            'start': start.isoformat(),
            'end': (start + dt.timedelta(days=299)).isoformat(),
            'roundtrip': False,
        }
        _, tasks = app.plan(ok_p)
        self.assertEqual(len(tasks), 30000)

        # Adding 1 more day -> 30,100 unique keys -> rejected explicitly.
        over_p = dict(ok_p, end=(start + dt.timedelta(days=300)).isoformat())
        with self.assertRaisesRegex(ValueError, 'troppo ampia'):
            app.plan(over_p)
        with self.assertRaises(HTTPException) as ctx:
            app.estimate(over_p)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_estimate_and_create_validation_are_consistent(self):
        bad = dict(self.p, origins=['INVALID'])
        with self.assertRaises(HTTPException) as est_err:
            app.estimate(bad)
        with self.assertRaises(HTTPException) as cre_err:
            app.create(bad)
        self.assertEqual(est_err.exception.status_code, 400)
        self.assertEqual(cre_err.exception.status_code, 400)
        self.assertEqual(est_err.exception.detail, cre_err.exception.detail)

    def test_budget_is_validated_when_estimating_or_creating(self):
        for value in (False, 0, -1, 'NaN', 'Infinity', '42.001', []):
            with self.subTest(value=value):
                for endpoint in (app.estimate, app.create):
                    with self.assertRaises(HTTPException) as error:
                        endpoint(dict(self.p, max_price=value))
                    self.assertEqual(error.exception.status_code, 400)
                    self.assertIn('budget', error.exception.detail)

    def test_budget_filters_total_price_before_pagination(self):
        p = dict(self.p, max_price='75.50')
        sid = app.create(p)['id']
        record = app.load(sid)
        out = self.offer('VCE', 'BCN', '2026-06-14', 30)
        inbound = self.offer('BCN', 'VCE', '2026-06-18', 45.50)
        quotes = [
            self.offer('VCE', 'BCN', '2026-06-14', price, dep_time=(hour, 0),
                       kind='roundtrip', return_date='2026-06-18')
            for hour, price in enumerate((55, 60, 63, 70, 72, 81), start=6)
        ]
        record['offers'] = [out, inbound, *quotes]
        app.save(record)

        first = app.get(sid, page=1)
        second = app.get(sid, page=2)
        self.assertEqual(first['parameters']['max_price'], 75.50)
        self.assertEqual(first['total_results'], 6)
        self.assertEqual(first['best_price'], 55)
        self.assertEqual([offer['price'] for offer in first['results']], [55, 60, 63, 70, 72])
        self.assertEqual([(offer['kind'], offer['price']) for offer in second['results']], [('split', 75.50)])
        self.assertEqual(app.get(sid, direct=True)['total_results'], 1)

        record['parameters']['max_price'] = 40
        app.save(record)
        empty = app.get(sid)
        self.assertEqual(empty['total_results'], 0)
        self.assertEqual(empty['results'], [])
        self.assertIsNone(empty['best_price'])

    # --- Itinerary Combining, Deduplication & Distinct Kinds ---

    def test_split_sum_and_order(self):
        a = self.offer('VCE', 'BCN', '2026-06-14', 20)
        b = self.offer('BCN', 'VCE', '2026-06-18', 55)
        r = app.combine({'parameters': self.p, 'offers': [a, b, a]})
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]['price'], 75)

    def test_wrong_duration_excluded(self):
        r = app.combine({
            'parameters': self.p,
            'offers': [
                self.offer('VCE', 'BCN', '2026-06-14', 20),
                self.offer('BCN', 'VCE', '2026-06-20', 55),
            ],
        })
        self.assertEqual(r, [])

    def test_alternate_airport(self):
        self.p['origins'] = ['VCE', 'TSF']
        offers = [
            self.offer('VCE', 'BCN', '2026-06-14', 20),
            self.offer('BCN', 'TSF', '2026-06-18', 30),
        ]
        self.assertEqual(app.combine({'parameters': self.p, 'offers': offers}), [])
        self.p['alternate'] = True
        self.assertEqual(app.combine({'parameters': self.p, 'offers': offers})[0]['price'], 50)

    def test_roundtrip_price_not_doubled(self):
        a = self.offer('VCE', 'BCN', '2026-06-14', 65, kind='roundtrip', return_date='2026-06-18')
        self.assertEqual(app.combine({'parameters': self.p, 'offers': [a]})[0]['price'], 65)

    def test_duplicate_itineraries_keep_lowest_price_including_splits(self):
        out_expensive = self.offer(
            'VCE', 'BCN', '2026-06-14', 45, found_at='2026-06-01T09:00:00Z', url='https://example.com/1'
        )
        out_cheap = self.offer(
            'VCE', 'BCN', '2026-06-14', 20, found_at='2026-06-01T11:00:00Z', url='https://example.com/2'
        )
        ret_expensive = self.offer(
            'BCN', 'VCE', '2026-06-18', 60, found_at='2026-06-01T09:00:00Z', url='https://example.com/3'
        )
        ret_cheap = self.offer(
            'BCN', 'VCE', '2026-06-18', 30, found_at='2026-06-01T11:00:00Z', url='https://example.com/4'
        )
        r = app.combine({'parameters': self.p, 'offers': [out_expensive, out_cheap, ret_expensive, ret_cheap]})
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]['kind'], 'split')
        self.assertEqual(r[0]['price'], 50)

    def test_roundtrip_oneway_and_split_remain_distinct(self):
        # Roundtrip search with both a roundtrip quote ("A/R da") and a split combination
        rt = self.offer('VCE', 'BCN', '2026-06-14', 70, kind='roundtrip', return_date='2026-06-18')
        out = self.offer('VCE', 'BCN', '2026-06-14', 30)
        back = self.offer('BCN', 'VCE', '2026-06-18', 40)
        res_rt = app.combine({'parameters': self.p, 'offers': [rt, out, back]})
        self.assertEqual({x['kind'] for x in res_rt}, {'roundtrip', 'split'})
        self.assertEqual(len(res_rt), 2)

        # One-way search keeps only one-way offers
        ow_p = dict(self.p, roundtrip=False)
        res_ow = app.combine({'parameters': ow_p, 'offers': [rt, out]})
        self.assertEqual(len(res_ow), 1)
        self.assertEqual(res_ow[0]['kind'], 'oneway')

    # --- Chronological Order, Open-Jaw, Overnight, Timezones & DST ---

    def test_openjaw_same_day_bcn_1300_arrival_gro_1000_departure_excluded(self):
        # Reproduction from plan: overnight arrival at BCN 13:00, return from GRO at 10:00 same day.
        p = dict(self.p, destinations=['BCN', 'GRO'], min=1, max=1, openjaw=True)
        out = self.offer(
            'VCE', 'BCN', '2026-06-14', 30, dep_time=(23, 0), arr_date='2026-06-15', arr_time=(13, 0)
        )
        back = self.offer(
            'GRO', 'VCE', '2026-06-15', 35, dep_time=(10, 0), arr_date='2026-06-15', arr_time=(12, 0)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out, back]})
        self.assertEqual(results, [])
        self.assertEqual(uncertain, 0)

    def test_openjaw_return_day_before_arrival_excluded(self):
        # Reproduction from plan: multi-day/overnight arrival at BCN on June 16, return from GRO on June 15.
        p = dict(self.p, destinations=['BCN', 'GRO'], min=1, max=2, openjaw=True)
        out = self.offer(
            'VCE', 'BCN', '2026-06-14', 40, dep_time=(22, 0), arr_date='2026-06-16', arr_time=(9, 0)
        )
        back = self.offer(
            'GRO', 'VCE', '2026-06-15', 35, dep_time=(18, 0), arr_date='2026-06-15', arr_time=(20, 0)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out, back]})
        self.assertEqual(results, [])
        self.assertEqual(uncertain, 0)

    def test_overnight_valid_connection_included(self):
        p = dict(self.p, destinations=['BCN', 'GRO'], min=1, max=1, openjaw=True)
        out = self.offer(
            'VCE', 'BCN', '2026-06-14', 40, dep_time=(23, 0), arr_date='2026-06-15', arr_time=(1, 30)
        )
        back = self.offer(
            'GRO', 'VCE', '2026-06-15', 35, dep_time=(18, 0), arr_date='2026-06-15', arr_time=(20, 0)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out, back]})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['price'], 75)
        self.assertEqual(uncertain, 0)

    def test_cross_timezone_comparison_lis_vs_mad(self):
        # In December: LIS is UTC+0, MAD is UTC+1.
        # Arrive LIS 10:30 local (10:30 UTC), depart MAD 11:00 local (10:00 UTC) -> IMPOSSIBLE!
        p = dict(self.p, destinations=['LIS', 'MAD'], start='2026-12-14', end='2026-12-14', min=1, max=1, openjaw=True)
        out_lis = self.offer(
            'VCE', 'LIS', '2026-12-14', 40, dep_time=(22, 0), arr_date='2026-12-15', arr_time=(10, 30)
        )
        back_mad = self.offer(
            'MAD', 'VCE', '2026-12-15', 50, dep_time=(11, 0), arr_date='2026-12-15', arr_time=(13, 30)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out_lis, back_mad]})
        self.assertEqual(results, [])
        self.assertEqual(uncertain, 0)

        # Reverse: arrive MAD 11:00 local (10:00 UTC), depart LIS 10:30 local (10:30 UTC) -> VALID!
        out_mad = self.offer(
            'VCE', 'MAD', '2026-12-14', 40, dep_time=(22, 0), arr_date='2026-12-15', arr_time=(11, 0)
        )
        back_lis = self.offer(
            'LIS', 'VCE', '2026-12-15', 50, dep_time=(10, 30), arr_date='2026-12-15', arr_time=(14, 0)
        )
        results2, uncertain2 = app.combine_with_meta({'parameters': p, 'offers': [out_mad, back_lis]})
        self.assertEqual(len(results2), 1)
        self.assertEqual(results2[0]['price'], 90)
        self.assertEqual(uncertain2, 0)

    def test_dst_ambiguous_fallback_marks_uncertain_and_excludes(self):
        # 2026-10-25 is EU DST fall-back day: 02:00..02:59 occurs twice in Europe/Madrid (UTC+2 and UTC+1).
        # Arrival 02:30 -> [00:30Z, 01:30Z]; Departure 02:45 -> [00:45Z, 01:45Z] -> overlapping intervals!
        p = dict(self.p, destinations=['BCN', 'GRO'], start='2026-10-24', end='2026-10-24', min=1, max=1, openjaw=True)
        out = self.offer(
            'VCE', 'BCN', '2026-10-24', 30, dep_time=(23, 0), arr_date='2026-10-25', arr_time=(2, 30)
        )
        back_ambiguous = self.offer(
            'GRO', 'VCE', '2026-10-25', 40, dep_time=(2, 45), arr_date='2026-10-25', arr_time=(4, 45)
        )
        back_safe = self.offer(
            'GRO', 'VCE', '2026-10-25', 55, dep_time=(4, 0), arr_date='2026-10-25', arr_time=(6, 0)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out, back_ambiguous, back_safe]})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['price'], 85)
        self.assertEqual(uncertain, 1)

    def test_dst_eu_us_offset_mismatch(self):
        # 2026-10-26: LHR is already on GMT (UTC+0), while JFK is still on EDT (UTC-4) until Nov 1.
        # Arrive JFK 10:00 local (14:00 UTC), depart LHR 13:30 local (13:30 UTC) -> IMPOSSIBLE!
        p = dict(self.p, destinations=['JFK', 'LHR'], start='2026-10-25', end='2026-10-25', min=1, max=1, openjaw=True)
        out = self.offer(
            'VCE', 'JFK', '2026-10-25', 200, dep_time=(23, 0), arr_date='2026-10-26', arr_time=(10, 0)
        )
        back_early = self.offer(
            'LHR', 'VCE', '2026-10-26', 80, dep_time=(13, 30), arr_date='2026-10-26', arr_time=(16, 30)
        )
        back_after = self.offer(
            'LHR', 'VCE', '2026-10-26', 90, dep_time=(14, 30), arr_date='2026-10-26', arr_time=(17, 30)
        )
        results, uncertain = app.combine_with_meta({'parameters': p, 'offers': [out, back_early, back_after]})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['price'], 290)
        self.assertEqual(uncertain, 0)

    def test_unknown_airport_timezone_excluded_with_partial_coverage(self):
        p = dict(self.p, destinations=['ZZZ'], min=4, max=4, openjaw=False)
        out = self.offer('VCE', 'ZZZ', '2026-06-14', 25)
        back = self.offer('ZZZ', 'VCE', '2026-06-18', 35)
        j = app.create(p)
        doc = app.load(j['id'])
        doc['offers'] = [out, back]
        doc['done'] = len(doc['tasks'])
        doc['status'] = 'complete'
        app.save(doc)
        resp = app.get(j['id'])
        self.assertEqual(resp['total_results'], 0)
        self.assertTrue(resp['partial_coverage'])
        self.assertEqual(resp['uncertain_excluded'], 1)
        self.assertIsNotNone(resp['partial_coverage_reason'])

    def test_cancel_resume(self):
        j = app.create(self.p)
        i = j['id']
        self.assertEqual(app.action(i, 'cancel')['status'], 'cancelled')
        self.assertEqual(app.action(i, 'resume')['status'], 'running')
        self.assertEqual(app.load(i)['done'], 0)

    def test_split_only_fast_mode_cuts_roundtrip_tasks_and_estimate_reports_hint(self):
        p = {
            'origins': ['TRN', 'BGY', 'MXP'],
            'destinations': ['CDG', 'ORY', 'BER'],
            'start': '2027-01-01',
            'end': '2027-01-10',
            'min': 3,
            'max': 5,
            'roundtrip': True,
            'alternate': True,
            'openjaw': False,
            'max_price': 100,
        }
        full_norm, full_tasks = app.plan(p)
        self.assertEqual(len(full_tasks), 468)
        self.assertFalse(full_norm.get('split_only', False))

        est_full = app.estimate(p)
        self.assertEqual(est_full['tasks'], 468)
        self.assertEqual(est_full['fast_tasks'], 198)

        fast_norm, fast_tasks = app.plan(dict(p, split_only=True))
        self.assertTrue(fast_norm['split_only'])
        self.assertEqual(len(fast_tasks), 198)
        self.assertTrue(all(t[3] == '' for t in fast_tasks))

        ow_norm, ow_tasks = app.plan(dict(p, roundtrip=False, split_only=True))
        self.assertFalse(ow_norm['split_only'])
        self.assertEqual(len(ow_tasks), 90)

    def test_strided_two_phase_schedule_Prioritizes_oneways_and_spreads_dates(self):
        p = {
            'origins': ['TRN', 'MXP'],
            'destinations': ['CDG', 'BER'],
            'start': '2027-01-01',
            'end': '2027-01-10',
            'min': 3,
            'max': 5,
            'roundtrip': True,
            'alternate': False,
            'openjaw': False,
        }
        _, tasks = app.plan(p)
        # After the initial 3-task probe, ALL one-way tasks come before the remaining round-trip tasks.
        tail = tasks[3:]
        first_rt_in_tail = next(idx for idx, t in enumerate(tail) if t[3] != '')
        self.assertTrue(all(t[3] != '' for t in tail[first_rt_in_tail:]))
        # Early outbound tasks sample mid-window dates (e.g. Jan 6) long before linear end-of-phase.
        early_out_dates = [t[2] for t in tasks[:25] if t[3] == '' and t[0] in ('TRN', 'MXP')]
        self.assertIn('2027-01-06', early_out_dates)

    def test_unknown_parameter_keys_stripped_and_input_bounds_enforced(self):
        p = dict(self.p, roundtrip=False, injected='drop_me', extra_nested={'a': 1})
        normalized, _ = app.plan(p)
        self.assertNotIn('injected', normalized)
        self.assertNotIn('extra_nested', normalized)
        created = app.create(p)
        self.assertNotIn('injected', created['parameters'])
        self.assertNotIn('extra_nested', created['parameters'])

        for bad in (
            dict(self.p, route_labels={'origins': 'x' * (app.MAX_ROUTE_LABEL_LEN + 1)}),
            dict(self.p, previous_search_id='a' * (app.MAX_SEARCH_ID_LEN + 1)),
            dict(self.p, max_price=1000000.01),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(HTTPException) as exc:
                    app.create(bad)
                self.assertEqual(exc.exception.status_code, 400)


if __name__ == '__main__':
    unittest.main()
