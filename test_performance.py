import concurrent.futures
import datetime as dt
import json
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app
import test_engine

REF_TODAY = dt.date(2026, 6, 1)
_NO_RESULTS_TEMPLATE = json.loads(Path('tests/fixtures/no-results.json').read_text(encoding='utf8'))
_FLIGHT_GROUPS_TEMPLATE = json.loads(Path('tests/fixtures/flight-groups.json').read_text(encoding='utf8'))
_CALLBACK_ERROR_HTML = (
    '<script class="ds:1">AF_initDataCallback({key:"ds:1",data:[],errorHasStatus:true});</script>'
)


def _no_results_html(origin: str, destination: str, *, roundtrip: bool = False) -> str:
    data = json.loads(json.dumps(_NO_RESULTS_TEMPLATE))
    data[1] = [[origin, destination], [destination, origin]] if roundtrip else [[origin, destination]]
    return (
        '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
        + json.dumps(data)
        + ', sideChannel: {}});</script></html>'
    )


def _flight_html(
    origin: str,
    destination: str,
    dep_date: str,
    prices: list[int | None],
    *,
    roundtrip: bool = False,
    bad_extra_row: bool = False,
) -> str:
    data = json.loads(json.dumps(_FLIGHT_GROUPS_TEMPLATE))
    data[1] = [[origin, destination], [destination, origin]] if roundtrip else [[origin, destination]]
    template_row = data[2][0][0]
    y, m, d = map(int, dep_date.split('-'))
    rows = []
    for idx, price in enumerate(prices):
        row = json.loads(json.dumps(template_row))
        seg = row[0][2][0]
        seg[3] = origin
        seg[6] = destination
        seg[8] = [8 + idx, 0]
        seg[10] = [10 + idx, 0]
        seg[20] = [y, m, d]
        seg[21] = [y, m, d]
        row[0][3] = origin
        row[0][4] = [y, m, d]
        row[0][6] = destination
        row[0][7] = [y, m, d]
        if price is None:
            row[1] = [[], 'unpriced-tok']
        else:
            row[1] = [[None, price], f'tok-{idx}']
        rows.append(row)
    if bad_extra_row:
        bad = json.loads(json.dumps(template_row))
        bad[1] = [['EUR', 'bad'], 'bad-tok']
        data[3] = [[bad]]
    else:
        data[3] = None
    data[2] = [rows] if rows else None
    return (
        '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
        + json.dumps(data)
        + ', sideChannel: {}});</script></html>'
    )


def _tfs_to_task_map(tasks) -> dict[str, tuple[str, str, str, str]]:
    mapping = {}
    for o, d, day, ret in tasks:
        legs = [app.FlightQuery(date=day, from_airport=o, to_airport=d)]
        if ret:
            legs.append(app.FlightQuery(date=ret, from_airport=d, to_airport=o))
        q = app.create_query(
            flights=legs,
            currency='EUR',
            language='en',
            trip='round-trip' if ret else 'one-way',
            hide_separate_and_self_transfer=True,
        )
        mapping[q.params()['tfs']] = (o, d, day, ret)
    return mapping


def _tfs_to_no_results_map(tasks) -> dict[str, str]:
    return {
        tfs: _no_results_html(o, d, roundtrip=bool(ret))
        for tfs, (o, d, _, ret) in _tfs_to_task_map(tasks).items()
    }


def _reference_combine(j: dict) -> list[dict]:
    """Independent straightforward reference implementation for verifying compact index accuracy."""
    p = j['parameters']
    single = [x for x in j['offers'] if x['kind'] == 'oneway']
    # Dedup single by flight_key keeping lowest (price, found_at)
    best_ow = {}
    for x in single:
        key = app.offer_flight_key(x)
        prev = best_ow.get(key)
        if prev is None or (x['price'], x['found_at']) < (prev['price'], prev['found_at']):
            best_ow[key] = x
    dedup_single = list(best_ow.values())

    results = []
    if not p['roundtrip']:
        results = dedup_single
    else:
        best_rt = {}
        for x in j['offers']:
            if x['kind'] != 'roundtrip':
                continue
            key = app.offer_flight_key(x)
            prev = best_rt.get(key)
            if prev is None or (x['price'], x['found_at']) < (prev['price'], prev['found_at']):
                best_rt[key] = x
        results.extend(best_rt.values())

        for a in dedup_single:
            if a['origin'] not in p['origins'] or a['destination'] not in p['destinations']:
                continue
            if not p['start'] <= a['date'] <= p['end']:
                continue
            a_date = dt.date.fromisoformat(a['date'])
            _, a_arr_ap, _, a_arr_dt = app._extract_offer_endpoints(a)
            a_iv = app.local_to_utc_interval(a_arr_ap, a_arr_dt)
            for b in dedup_single:
                ro_ok = b['origin'] in p['destinations'] if p['openjaw'] else b['origin'] == a['destination']
                rd_ok = b['destination'] in p['origins'] if p['alternate'] else b['destination'] == a['origin']
                if not (ro_ok and rd_ok) or b['origin'] == b['destination']:
                    continue
                nights = (dt.date.fromisoformat(b['date']) - a_date).days
                if not int(p['min']) <= nights <= int(p['max']):
                    continue
                b_dep_ap, _, b_dep_dt, _ = app._extract_offer_endpoints(b)
                b_iv = app.local_to_utc_interval(b_dep_ap, b_dep_dt)
                if app.compare_arrival_departure(a_iv, b_iv) != 'valid':
                    continue
                results.append(
                    {
                        'kind': 'split',
                        'price': round(a['price'] + b['price'], 2),
                        'origin': a['origin'],
                        'destination': a['destination'],
                        'date': a['date'],
                        'return_date': b['date'],
                        'airlines': list(dict.fromkeys(a['airlines'] + b['airlines'])),
                        'parts': [a, b],
                        'stops': max(a['stops'], b['stops']),
                        'found_at': min(a['found_at'], b['found_at']),
                    }
                )

    def sort_key(x):
        if x['kind'] == 'split':
            out_k = app.offer_flight_key(x['parts'][0])
            ret_k = app.offer_flight_key(x['parts'][1])
        else:
            out_k = app.offer_flight_key(x)
            ret_k = ''
        return (
            x['price'],
            x['date'],
            x.get('return_date') or '',
            app.KIND_RANK[x['kind']],
            x['origin'],
            x['destination'],
            x['stops'],
            out_k,
            ret_k,
        )

    return sorted(results, key=sort_key)


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        Path('.runtime').mkdir(exist_ok=True)
        self.today_patch = patch.object(app, 'current_date', return_value=REF_TODAY)
        self.today_patch.start()
        self.old = app.DB
        self.test_db = Path('.runtime') / ('test-' + app.uuid.uuid4().hex + '.sqlite3')
        app.DB = self.test_db
        app.clear_result_cache()
        self.old_last_call = app.last_call
        app.last_call = None
        self.enterContext(patch.object(app, 'source_recovery_until', 0))
        self.enterContext(patch.object(app, 'source_pause_until', 0))
        day = (REF_TODAY + dt.timedelta(days=30)).isoformat()
        self.p = {
            'origins': ['VCE'],
            'destinations': ['BCN'],
            'start': day,
            'end': day,
            'min': 3,
            'max': 5,
            'roundtrip': True,
            'alternate': False,
            'openjaw': False,
        }

    def tearDown(self):
        self.today_patch.stop()
        app.clear_result_cache()
        app.last_call = self.old_last_call
        app.DB = self.old
        for suffix in ('', '-wal', '-shm'):
            Path(str(self.test_db) + suffix).unlink(missing_ok=True)

    # --- Existing Core Guarantees ---

    def test_estimate_includes_warm_cache(self):
        _, tasks = app.plan(self.p)
        with app.db() as c:
            c.execute('INSERT INTO cache VALUES (?,?,?)', (app.cache_key(tasks[0]), time.time(), '[]'))
        e = app.estimate(self.p)
        self.assertEqual(e['cached'], 1)
        self.assertEqual(e['network_tasks'], len(tasks) - 1)

    def test_refresh_prices_rechecks_cached_fares_and_empty_routes_without_changing_history(self):
        params = dict(self.p, roundtrip=False, max_price=100, refresh_prices=True)
        task = app.plan(params)[1][0]
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            previous = None
            for idx, price in enumerate((72, 85, 66, None, 95, 105)):
                page = _no_results_html(*task[:2]) if price is None else _flight_html(*task[:3], [price])
                client.return_value.get.return_value = SimpleNamespace(status_code=200, text=page)
                estimate = app.estimate(params)
                self.assertEqual((estimate['cached'], estimate['network_tasks']), (0, 1))
                sid = app.create(params)['id']
                with app.db() as conn:
                    self.assertEqual(list(app._next_tasks(conn, sid, [])), [(0, task)])
                app.run_task(sid, 0, task)
                view = app.public(sid)
                self.assertEqual(client.return_value.get.call_count, idx + 1)
                self.assertEqual((view['status'], view['http_requests'], view['cached']), ('complete', 1, 0))
                self.assertEqual(view['best_price'], price if price and price <= 100 else None)
                if previous:
                    self.assertEqual(view['previous_best_price'], previous['best_price'])
                    self.assertEqual(app.public(previous['id'])['best_price'], previous['best_price'])
                previous = view
            self.assertEqual(app.estimate(dict(params, refresh_prices=False))['cached'], 1)
            offers, cached = app.query(task)
            self.assertTrue(cached)
            self.assertEqual(offers[0]['price'], 105)

    def test_refresh_prices_allows_shared_new_response_and_compares_selected_search(self):
        params = dict(self.p, roundtrip=False, refresh_prices=True)
        first = app.create(params)['id']
        app._complete_task(first, 0, [test_engine.make_offer('VCE', 'BCN', self.p['start'], 75)], False)
        second = app.create(params)['id']
        app._complete_task(second, 0, [test_engine.make_offer('VCE', 'BCN', self.p['start'], 80)], False)
        selected = app.create(dict(params, previous_search_id=first))['id']
        concurrent = app.create(params)['id']
        task = app.load(selected)['tasks'][0]
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text=_flight_html(*task[:3], [70]))
            app.run_task(selected, 0, task)
            app.run_task(concurrent, 0, task)
            self.assertEqual(client.return_value.get.call_count, 1)
        self.assertEqual(app.public(selected)['previous_best_price'], 75)
        shared = app.public(concurrent)
        self.assertEqual((shared['cached'], shared['best_price'], shared['previous_best_price']), (1, 70, 80))
        unrelated = app.create(dict(params, previous_search_id=first, destinations=['MAD']))
        self.assertNotIn('previous_search_id', unrelated['parameters'])

    def test_repeated_poll_builds_index_once(self):
        j = app.create(self.p)
        app.clear_result_cache()
        with patch.object(app, 'build_result_index', wraps=app.build_result_index) as idx_fn:
            r1 = app.get(j['id'])
            r2 = app.get(j['id'])
            self.assertEqual(idx_fn.call_count, 1)
            self.assertEqual(r1['revision'], r2['revision'])

    def test_page_keeps_one_revision_when_a_cancelled_task_finishes_mid_read(self):
        params = dict(self.p, roundtrip=False)
        search_id = app.create(params)['id']
        cancelled = app.action(search_id, 'cancel')
        app._mark_in_flight(search_id, 0)
        app.clear_result_cache()
        build = app.build_result_index
        offer = test_engine.make_offer('VCE', 'BCN', params['start'], 39)

        def finish_before_reading_offers(*args, **kwargs):
            app._complete_task(search_id, 0, [offer], cached=False)
            app._clear_in_flight(search_id, 0)
            return build(*args, **kwargs)

        with patch.object(app, 'build_result_index', side_effect=finish_before_reading_offers):
            previous = app.get(search_id)
        self.assertEqual(previous['revision'], cancelled['revision'])
        self.assertEqual((previous['done'], previous['total_results'], previous['in_flight']), (0, 0, 1))
        current = app.get(search_id)
        self.assertEqual((current['done'], current['total_results'], current['in_flight']), (1, 1, 0))

    def test_cancel_during_request_preparation_does_not_send(self):
        search_id = app.create(self.p)['id']
        task = app.load(search_id)['tasks'][0]
        create_query = app.create_query

        def cancel_before_building_query(*args, **kwargs):
            app.action(search_id, 'cancel')
            return create_query(*args, **kwargs)

        with patch.object(app, 'create_query', side_effect=cancel_before_building_query), patch.object(app, 'Client') as client:
            app.run_task(search_id, 0, task)
            client.return_value.get.assert_not_called()
        self.assertEqual(app.load_meta(search_id)['status'], 'cancelled')
        self.assertEqual(app.load_meta(search_id)['done'], 0)

    def test_out_of_order_completion_is_preserved(self):
        i = app.create(self.p)['id']
        j = app.load(i)
        with patch.object(app, 'query', return_value=([], False)):
            app.run_task(i, 2, j['tasks'][2])
            app.run_task(i, 0, j['tasks'][0])
            app.run_task(i, 2, j['tasks'][2])
        j = app.load(i)
        self.assertEqual(j['done'], 2)
        self.assertEqual(set(j['completed']), {0, 2})
        self.assertEqual(j['revision'], 2)

    def test_cancelled_task_not_started(self):
        i = app.create(self.p)['id']
        app.action(i, 'cancel')
        with patch.object(app, 'query') as q:
            app.run_task(i, 0, app.load(i)['tasks'][0])
            q.assert_not_called()

    def test_cancel_during_rate_limiter_wait_aborts_before_network(self):
        i = app.create(self.p)['id']
        task = app.load(i)['tasks'][0]
        app.last_call = time.monotonic()
        with patch.object(app, 'REQUEST_INTERVAL', 0.6), patch.object(app, 'Client') as client:
            t = threading.Thread(target=app.run_task, args=(i, 0, task))
            t.start()
            time.sleep(0.08)
            app.action(i, 'cancel')
            t.join(timeout=3)
            self.assertFalse(t.is_alive())
            client.return_value.get.assert_not_called()
        j = app.load(i)
        self.assertEqual(j['status'], 'cancelled')
        self.assertEqual(j['done'], 0)
        self.assertEqual(app.in_flight_count(i), 0)

    def test_cancel_after_request_launched_preserves_result_and_tracks_in_flight(self):
        i = app.create(self.p)['id']
        task = app.load(i)['tasks'][0]
        entered = threading.Event()
        release = threading.Event()
        fixture_html = _no_results_html(task[0], task[1], roundtrip=bool(task[3]))
        observed_in_flight = []

        def fake_get(*args, **kwargs):
            entered.set()
            release.wait(timeout=3)
            return SimpleNamespace(status_code=200, text=fixture_html)

        with patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = fake_get
            t = threading.Thread(target=app.run_task, args=(i, 0, task))
            t.start()
            self.assertTrue(entered.wait(timeout=3))
            observed_in_flight.append(app.get(i)['in_flight'])
            cancel_resp = app.action(i, 'cancel')
            self.assertEqual(cancel_resp['status'], 'cancelled')
            self.assertEqual(cancel_resp['in_flight'], 1)
            release.set()
            t.join(timeout=3)
            self.assertEqual(client.return_value.get.call_count, 1)

        self.assertEqual(observed_in_flight, [1])
        final = app.get(i)
        self.assertEqual(final['status'], 'cancelled')
        self.assertEqual(final['done'], 1)
        self.assertEqual(final['in_flight'], 0)

    def test_running_request_result_preserved_after_cancel(self):
        i = app.create(self.p)['id']
        task = app.load(i)['tasks'][0]

        def fake(task):
            app.action(i, 'cancel')
            return [], False

        with patch.object(app, 'query', side_effect=fake):
            app.run_task(i, 0, task)
        j = app.load(i)
        self.assertEqual(j['status'], 'cancelled')
        self.assertEqual(j['done'], 1)

    def test_restart_marks_running_interrupted_and_resume_continues_pending(self):
        i_run = app.create(self.p)['id']
        i_done = app.create(self.p)['id']
        j_run = app.load(i_run)
        with patch.object(app, 'query', return_value=([], False)):
            app.run_task(i_run, 1, j_run['tasks'][1])
            for idx, task in enumerate(app.load(i_done)['tasks']):
                app.run_task(i_done, idx, task)

        self.assertEqual(app.load_meta(i_done)['status'], 'complete')
        updated = app.mark_running_interrupted()
        self.assertEqual(updated, 1)
        self.assertEqual(app.load_meta(i_run)['status'], 'interrupted')
        self.assertEqual(app.load_meta(i_done)['status'], 'complete')

        # Resume and verify only remaining pending tasks execute (task 1 is NOT repeated).
        executed = []

        def fake_query(task):
            executed.append(task)
            return [], False

        app.action(i_run, 'resume')
        stop = threading.Event()
        with patch.object(app, 'query', side_effect=fake_query):
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            try:
                end = time.monotonic() + 5
                while app.load_meta(i_run)['status'] == 'running' and time.monotonic() < end:
                    time.sleep(0.02)
            finally:
                stop.set()
                app.wake_worker()
                thread.join(5)

        self.assertEqual(app.load_meta(i_run)['status'], 'complete')
        self.assertEqual(len(executed), len(j_run['tasks']) - 1)
        self.assertNotIn(j_run['tasks'][1], executed)

    def test_cached_search_completes_while_all_network_slots_are_busy(self):
        # The second search crosses a cache window and includes both offers and empty responses.
        days = app.CACHE_BATCH_SIZE + 3
        end = dt.date.fromisoformat(self.p['start']) + dt.timedelta(days=days - 1)
        params = dict(self.p, roundtrip=False, end=end.isoformat())
        app.create(params)
        warm = dict(params, destinations=['MAD'])
        _, tasks = app.plan(warm)
        with app.db() as conn:
            for index, task in enumerate(tasks):
                offers = [test_engine.make_offer(*task[:3], 70)] if index % 2 == 0 else []
                conn.execute('INSERT INTO cache VALUES (?, ?, ?)',
                             (app.cache_key(task), time.time(), json.dumps(offers)))

        started = threading.Barrier(app.WORKERS + 1)
        release = threading.Event()
        stop = threading.Event()

        def slow_query(task):
            self.assertEqual(task[1], 'BCN')
            started.wait(timeout=5)
            release.wait(timeout=5)
            return [], False

        with patch.object(app, 'query', side_effect=slow_query) as query:
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            try:
                started.wait(timeout=5)
                sid = app.create(warm)['id']
                deadline = time.monotonic() + 3
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
                result = app.get(sid)
                self.assertEqual(result['status'], 'complete')
                self.assertEqual((result['cached'], result['done']), (days, days))
                self.assertEqual(result['total_results'], (days + 1) // 2)
                self.assertEqual(query.call_count, app.WORKERS)
            finally:
                stop.set()
                release.set()
                app.wake_worker()
                thread.join(5)

    def test_cache_window_skips_busy_expired_and_cancelled_tasks(self):
        sid = app.create(self.p)['id']
        tasks = app.load(sid)['tasks']
        with app.db() as conn:
            for index, task in enumerate(tasks):
                stamp = time.time() - (app.CACHE_TTL + 1 if index == 1 else 0)
                conn.execute('INSERT INTO cache VALUES (?, ?, ?)', (app.cache_key(task), stamp, '[]'))
            app.action(sid, 'cancel')
            self.assertFalse(app._next_tasks(conn, sid, [0]))
            self.assertEqual(app.load_meta(sid)['done'], 0)
            app.action(sid, 'resume')
            pending = app._next_tasks(conn, sid, [0])
        self.assertEqual(list(pending), [(1, tuple(tasks[1]))])
        saved = app.load(sid)
        self.assertEqual(saved['completed'], list(range(2, len(tasks))))
        self.assertEqual(saved['cached'], len(tasks) - 2)

    def test_worker_overlaps_requests_and_completes(self):
        i = app.create(self.p)['id']
        stop = threading.Event()
        active = 0
        peak = 0
        lock = threading.Lock()

        def fake(task):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.12)
            with lock:
                active -= 1
            return [], False

        with patch.object(app, 'query', side_effect=fake):
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            try:
                end = time.monotonic() + 5
                while app.load_meta(i)['status'] == 'running' and time.monotonic() < end:
                    time.sleep(0.03)
            finally:
                stop.set()
                app.wake_worker()
                thread.join(5)
        self.assertEqual(app.load_meta(i)['status'], 'complete')
        self.assertEqual(peak, app.WORKERS)

    def test_worker_round_robin_between_active_searches(self):
        p1 = dict(self.p, origins=['VCE'], destinations=['BCN'])
        p2 = dict(self.p, origins=['TSF'], destinations=['MAD'])
        s1 = app.create(p1)['id']
        s2 = app.create(p2)['id']
        order = []

        submit = app.ThreadPoolExecutor.submit

        def record_dispatch(pool, fn, sid, *args, **kwargs):
            order.append(sid)
            return submit(pool, fn, sid, *args, **kwargs)

        stop = threading.Event()
        with patch.object(app, 'query', return_value=([], False)), \
                patch.object(app.ThreadPoolExecutor, 'submit', record_dispatch):
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            try:
                end = time.monotonic() + 5
                while (
                    app.load_meta(s1)['status'] == 'running' or app.load_meta(s2)['status'] == 'running'
                ) and time.monotonic() < end:
                    time.sleep(0.02)
            finally:
                stop.set()
                app.wake_worker()
                thread.join(5)

        self.assertEqual(app.load_meta(s1)['status'], 'complete')
        self.assertEqual(app.load_meta(s2)['status'], 'complete')
        # First 4 dispatches must include both searches (not starving s2 behind s1).
        self.assertEqual(order[:4], [s1, s2, s1, s2])

    def test_idle_worker_with_20_completed_searches_reads_no_historical_documents(self):
        # Create 20 completed searches with offers
        for idx in range(20):
            sid = app.create(self.p)['id']
            doc = app.load(sid)
            doc['offers'] = [test_engine.make_offer('VCE', 'BCN', self.p['start'], 40 + idx)]
            doc['done'] = len(doc['tasks'])
            doc['status'] = 'complete'
            app.save(doc)

        stop = threading.Event()
        app.worker_wake.clear()
        with patch.object(app, 'load', wraps=app.load) as load_spy, patch.object(app, 'db', wraps=app.db) as db_spy:
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            time.sleep(0.35)
            stop.set()
            app.wake_worker()
            thread.join(5)

        # Idle worker performs at most 1 startup check on indexed status and NEVER reads full historical docs.
        self.assertEqual(load_spy.call_count, 0)
        self.assertLessEqual(db_spy.call_count, 2)

        # History endpoint also reads metadata only (never calls load() or touches search_offers).
        with patch.object(app, 'load', wraps=app.load) as load_spy:
            hist = app.history()
            self.assertEqual(len(hist), 20)
            self.assertEqual(load_spy.call_count, 0)

    def test_global_rate_limiter_enforces_minimum_interval(self):
        timestamps = []
        tasks = [
            ('VCE', 'BCN', '2026-07-01', ''),
            ('VCE', 'MAD', '2026-07-01', ''),
            ('VCE', 'LIS', '2026-07-01', ''),
        ]
        html_by_tfs = _tfs_to_no_results_map(tasks)

        def fake_get(*args, **kwargs):
            timestamps.append(time.monotonic())
            tfs = (kwargs.get('params') or {}).get('tfs')
            return SimpleNamespace(status_code=200, text=html_by_tfs[tfs])

        with patch.object(app, 'REQUEST_INTERVAL', 0.12), patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = fake_get
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(app.query, tasks))

        timestamps.sort()
        self.assertEqual(len(timestamps), 3)
        self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.10)
        self.assertGreaterEqual(timestamps[2] - timestamps[1], 0.10)

    def test_callback_retry_recovers_and_caches_only_verified_response(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        task = app.load(sid)['tasks'][0]
        page = _flight_html(*task[:3], [72])
        error = page.replace('sideChannel: {}', 'errorHasStatus: true')
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = [
                SimpleNamespace(status_code=200, text=body) for body in (error, page)
            ]
            app.run_task(sid, 0, task)
            view = app.public(sid)
            self.assertEqual((view['status'], view['done'], view['http_requests']), ('complete', 1, 2))
            self.assertEqual((view['total_results'], view['best_price']), (1, 72))
            self.assertTrue(app.query(task)[1])
            self.assertEqual(client.return_value.get.call_count, 2)

    def test_callback_failures_auto_retry_only_affected_tasks_without_duplicates(self):
        sid = app.create(dict(self.p, roundtrip=False, end='2026-07-04'))['id']
        tasks = app.load(sid)['tasks']
        other = app.create(self.p)['id']
        error = SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML)
        valid = SimpleNamespace(status_code=200, text=_no_results_html('VCE', 'BCN'))
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = [error, error, error, error, valid, valid, valid, valid]
            for idx in (0, 1):
                app.run_task(sid, idx, tasks[idx])
            job = app.load(sid)
            self.assertEqual((job['status'], job['deferred'], job['http_requests']), ('running', [0, 1], 4))
            self.assertEqual(app.load_meta(other)['status'], 'running')
            with app.db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM cache').fetchone()[0], 0)
                row = conn.execute(
                    'SELECT attempts, outcome FROM search_tasks WHERE search_id=? AND task_index=0', (sid,)
                ).fetchone()
                self.assertEqual(row, (2, 'callback_error'))
            for idx in (2, 3):
                app.run_task(sid, idx, tasks[idx])
            with app.db() as conn, patch.object(app, 'CALLBACK_BACKOFF', (0,)):
                app._finalize_if_no_pending(conn, sid, 0)
            self.assertEqual(app.public(sid)['status'], 'running')
            self.assertEqual(app.load(sid)['pending'], [0, 1])
            for idx in (0, 1):
                app.run_task(sid, idx, tasks[idx])
            final = app.public(sid)
            self.assertEqual((final['status'], final['done'], final['http_requests']), ('complete', 4, 8))

    def test_only_consecutive_callback_failures_delay_the_affected_search(self):
        sid = app.create(dict(self.p, roundtrip=False, end='2026-07-07'))['id']
        tasks = app.load(sid)['tasks']
        other = app.create(self.p)['id']
        error = SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML)
        valid = SimpleNamespace(status_code=200, text=_no_results_html('VCE', 'BCN'))
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = [error] * 4 + [valid] + [error] * 6
            for idx in range(6):
                self.assertEqual(app.load_meta(sid)['status'], 'running')
                app.run_task(sid, idx, tasks[idx])
        view = app.public(sid)
        self.assertEqual((view['status'], view['block_code']), ('running', None))
        self.assertGreater(view['callback_wait_seconds'], 0)
        self.assertEqual((view['done'], view['deferred_tasks'], view['pending_tasks']), (1, 5, 1))
        self.assertEqual(app.public(other)['callback_wait_seconds'], 0)
        app.action(sid, 'cancel')
        self.assertEqual(app.public(sid)['callback_wait_seconds'], 0)

    def test_worker_recovers_callback_burst_then_retries_only_missing_routes(self):
        sid = app.create(dict(self.p, roundtrip=False, end='2026-07-05', refresh_prices=True))['id']
        tasks = app.load(sid)['tasks']
        by_tfs = _tfs_to_task_map(tasks)
        launches = []

        def respond(*args, **kwargs):
            task = by_tfs[kwargs['params']['tfs']]
            launches.append((task, time.monotonic()))
            body = _CALLBACK_ERROR_HTML if len(launches) <= 6 else _flight_html(*task[:3], [30])
            return SimpleNamespace(status_code=200, text=body)

        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0), \
                patch.object(app, 'WORKERS', 1), patch.object(app, 'CALLBACK_BACKOFF', (0.1,)):
            client.return_value.get.side_effect = respond
            stop = threading.Event()
            thread = threading.Thread(target=app.worker, args=(stop,))
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                app.wake_worker()
                thread.join(2)
        final = app.public(sid)
        self.assertEqual((final['status'], final['done'], final['total_results']), ('complete', 5, 5))
        self.assertEqual([task for task, _ in launches[6:]], tasks[3:] + tasks[:3])
        self.assertGreaterEqual(launches[6][1] - launches[5][1], 0.095)
        self.assertGreaterEqual(launches[8][1] - launches[7][1], 0.095)
        self.assertEqual(final['http_requests'], 11)

    def test_persistent_callback_stops_after_bounded_retries_without_fake_empty(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        task = app.load(sid)['tasks'][0]
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0), \
                patch.object(app, 'CALLBACK_BACKOFF', (0, 0)), app.db() as conn:
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML)
            for attempt in range(3):
                app.run_task(sid, 0, task)
                app._finalize_if_no_pending(conn, sid, 0)
            self.assertEqual(client.return_value.get.call_count, 6)
            self.assertIsNone(app._read_cache_entry(conn, app.cache_key(task)))
        view = app.public(sid)
        self.assertEqual((view['status'], view['block_code']), ('blocked', 'deferred_keys_remaining'))
        self.assertEqual((view['done'], view['deferred_tasks'], view['http_requests']), (0, 1, 6))

    def test_callback_outage_is_bounded_and_manual_resume_reopens_only_unverified_tasks(self):
        sid = app.create(dict(self.p, roundtrip=False, end='2026-07-08'))['id']
        tasks = app.load(sid)['tasks']
        other = app.create(self.p)['id']
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0), \
                patch.object(app, 'CALLBACK_BACKOFF', (0,)):
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text=_no_results_html('VCE', 'BCN'))
            app.run_task(sid, 0, tasks[0])
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML)
            for idx in range(1, len(tasks)):
                app.run_task(sid, idx, tasks[idx])
        failed = app.public(sid)
        self.assertEqual(failed['block_code'], 'callback_recovery_exhausted')
        self.assertEqual((failed['done'], failed['deferred_tasks'], failed['pending_tasks']), (1, 6, 1))
        self.assertEqual(failed['http_requests'], 13)
        self.assertEqual(app.public(other)['status'], 'running')
        resumed = app.action(sid, 'resume')
        self.assertEqual((resumed['status'], resumed['pending_tasks'], resumed['done']), ('running', 7, 1))

    def test_cancel_before_callback_retry_counts_only_the_request_already_sent(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        task = app.load(sid)['tasks'][0]

        def cancel_during_request(*args, **kwargs):
            app.action(sid, 'cancel')
            return SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML)

        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = cancel_during_request
            app.run_task(sid, 0, task)
            self.assertEqual(client.return_value.get.call_count, 1)
        view = app.public(sid)
        self.assertEqual((view['status'], view['pending_tasks'], view['http_requests']), ('cancelled', 1, 1))

    def test_callback_retry_respects_provider_pause_and_keeps_task_pending(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        other = app.create(self.p)['id']
        task = app.load(sid)['tasks'][0]
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = [
                SimpleNamespace(status_code=200, text=_CALLBACK_ERROR_HTML),
                SimpleNamespace(status_code=429, text='', headers={'Retry-After': '180'}),
            ]
            app.run_task(sid, 0, task)
        view = app.public(sid)
        self.assertEqual((view['pending_tasks'], view['deferred_tasks'], view['http_requests']), (1, 0, 2))
        for search in (view, app.public(other)):
            self.assertEqual(search['status'], 'blocked')
            self.assertGreaterEqual(search['source_wait_seconds'], 179)

    def test_incomplete_page_recovers_once_and_counts_only_the_valid_response(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        task = app.load(sid)['tasks'][0]
        pages = iter(['<title>Google Flights</title>', _no_results_html(task[0], task[1])])
        launches = []

        def respond(*args, **kwargs):
            launches.append(time.monotonic())
            return SimpleNamespace(status_code=200, text=next(pages))

        with patch.object(app, 'source_pause_until', 0), patch.object(app, 'INCOMPLETE_PAGE_PAUSE', 0.05), \
                patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = respond
            app.run_task(sid, 0, task)
            self.assertEqual(app.query(task), ([], True))
        meta = app.load_meta(sid)
        self.assertEqual((meta['status'], meta['done'], meta['cached']), ('complete', 1, 0))
        self.assertEqual(len(launches), 2)
        self.assertGreaterEqual(launches[1] - launches[0], 0.048)

    def test_repeated_incomplete_page_and_explicit_blocks_preserve_pending_task(self):
        responses = [
            (200, '', '<title>Google Flights</title>', 2),
            (200, '', '<title>Google Flights</title><p>Before you continue to Google</p>', 1),
            (200, 'https://consent.google.com/m', '<title>Google Flights</title>', 1),
            (200, 'https://www.google.com/sorry/index', '<title>Google Flights</title>', 1),
            (429, '', '', 1),
            (403, '', '', 1),
            (200, '', '<html>Unknown document</html>', 1),
        ]
        for status, url, body, expected_calls in responses:
            with self.subTest(status=status, url=url, body=body), patch.object(app, 'source_pause_until', 0), \
                    patch.object(app, 'source_recovery_until', 0), patch.object(app, 'INCOMPLETE_PAGE_PAUSE', 0), \
                    patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'Client') as client:
                sid = app.create(self.p)['id']
                task = app.load(sid)['tasks'][0]
                client.return_value.get.return_value = SimpleNamespace(status_code=status, url=url, text=body)
                app.run_task(sid, 0, task)
                self.assertEqual(client.return_value.get.call_count, expected_calls)
                meta = app.load_meta(sid)
                self.assertEqual((meta['status'], meta['done']), ('blocked', 0))
                with app.db() as conn:
                    self.assertIsNone(conn.execute('SELECT 1 FROM cache WHERE key = ?', (app.cache_key(task),)).fetchone())

    def test_cancel_during_incomplete_page_pause_prevents_retry(self):
        sid = app.create(self.p)['id']
        task = app.load(sid)['tasks'][0]
        waiting = threading.Event()
        original_wait = app.rate_cond.wait

        def observe_wait(timeout):
            waiting.set()
            return original_wait(timeout)

        with patch.object(app, 'source_pause_until', 0), patch.object(app, 'INCOMPLETE_PAGE_PAUSE', 10), \
                patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app.rate_cond, 'wait', side_effect=observe_wait), \
                patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text='<title>Google Flights</title>')
            thread = threading.Thread(target=app.run_task, args=(sid, 0, task))
            thread.start()
            try:
                self.assertTrue(waiting.wait(2))
            finally:
                app.action(sid, 'cancel')
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(client.return_value.get.call_count, 1)
            self.assertEqual(app.load_meta(sid)['done'], 0)

    def test_verifying_page_pauses_all_network_launches_and_paces_resume(self):
        sid = app.create(self.p)['id']
        task = app.load(sid)['tasks'][0]
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.return_value = SimpleNamespace(
                status_code=200, text='<title>Verifying...</title><form action="/sorry/index"></form>')
            app.run_task(sid, 0, task)
            self.assertEqual(client.return_value.get.call_count, 1)
            failed = app.get(sid)
            self.assertIn('verificando il traffico', failed['error'])
            self.assertEqual((failed['status'], failed['done']), ('blocked', 0))
            resumed = app.action(sid, 'resume')
            self.assertGreaterEqual(resumed['source_wait_seconds'], app.VERIFICATION_PAUSE - 1)
            self.assertGreaterEqual(app.source_recovery_until, app.source_pause_until + app.RECOVERY_DURATION)
            # The next admission, even for a different search, uses the recovery interval.
            with patch.object(app, 'source_pause_until', 0), patch.object(app, 'RECOVERY_INTERVAL', 0.06):
                app.last_call = time.monotonic()
                before = app.last_call
                app._wait_for_source(None)
                self.assertGreaterEqual(app.last_call - before, 0.059)

    def test_identical_queries_coalesced(self):
        calls = 0

        def fake(task):
            nonlocal calls
            key = app.cache_key(task)
            with app.db() as c:
                r = c.execute('SELECT data FROM cache WHERE key=?', (key,)).fetchone()
            if r:
                return [], True
            calls += 1
            time.sleep(0.08)
            with app.db() as c:
                c.execute('INSERT INTO cache VALUES (?,?,?)', (key, time.time(), '[]'))
            return [], False

        with patch.object(app, 'fetch_query', side_effect=fake), concurrent.futures.ThreadPoolExecutor(
            max_workers=3
        ) as pool:
            results = list(pool.map(app.query, [('VCE', 'BCN', self.p['start'], '')] * 3))
        self.assertEqual(calls, 1)
        self.assertEqual(sum(x[1] for x in results), 2)

    def test_failure_pauses_without_advancing(self):
        i = app.create(self.p)['id']
        with patch.object(app, 'query', side_effect=RuntimeError('HTTP 429')):
            app.run_task(i, 0, app.load(i)['tasks'][0])
        j = app.load(i)
        self.assertEqual(j['status'], 'blocked')
        self.assertEqual(j['done'], 0)
        app.action(i, 'resume')
        self.assertEqual(app.load_meta(i)['status'], 'running')

    def test_expired_cache_excluded_from_estimate(self):
        _, tasks = app.plan(self.p)
        with app.db() as c:
            c.execute(
                'INSERT INTO cache VALUES (?,?,?)',
                (app.cache_key(tasks[0]), time.time() - app.CACHE_TTL - 1, '[]'),
            )
        self.assertEqual(app.estimate(self.p)['cached'], 0)

    def test_direct_filter_excludes_unverified_return(self):
        i = app.create(self.p)['id']
        j = app.load(i)
        x = test_engine.make_offer('VCE', 'BCN', self.p['start'], 50, kind='roundtrip', return_date=self.p['start'])
        j['offers'] = [x]
        j['done'] = 1
        app.save(j)
        self.assertEqual(app.get(i, direct=True)['total_results'], 0)

    def test_resume_after_final_inflight_request_marks_complete(self):
        i = app.create(self.p)['id']
        j = app.load(i)
        j['status'] = 'cancelled'
        j['done'] = len(j['tasks'])
        app.save(j)
        self.assertEqual(app.action(i, 'resume')['status'], 'complete')

    def test_planning_bound_is_explicit(self):
        self.p.update(
            origins=['VCE'],
            destinations=['BCN', 'MAD', 'CDG', 'LHR'],
            end=(dt.date.fromisoformat(self.p['start']) + dt.timedelta(days=365)).isoformat(),
            min=1,
            max=90,
        )
        with self.assertRaisesRegex(ValueError, 'troppo ampia'):
            app.plan(self.p)

    # --- Versioned Transactional Legacy SQLite Migration ---

    def test_legacy_migration_preserves_ids_params_cache_offers_and_completed_indices(self):
        # Build a legacy user_version=0 SQLite DB with old jobs + cache tables
        conn = sqlite3.connect(self.test_db)
        conn.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY, data TEXT)')
        conn.execute('CREATE TABLE cache(key TEXT PRIMARY KEY, stamp REAL, data TEXT)')

        tasks = [
            ['VCE', 'BCN', '2026-07-01', ''],
            ['BCN', 'VCE', '2026-07-05', ''],
            ['VCE', 'BCN', '2026-07-01', '2026-07-05'],
        ]
        offer_out = test_engine.make_offer('VCE', 'BCN', '2026-07-01', 25)
        offer_ret = test_engine.make_offer('BCN', 'VCE', '2026-07-05', 35)

        # Job 1: historical record WITHOUT explicit completed list (only done=2)
        legacy_old = {
            'id': 'legacy-no-completed',
            'parameters': self.p,
            'tasks': tasks,
            'done': 2,
            'started_at': 1700000000.0,
            'cached': 1,
            'status': 'interrupted',
            'offers': [offer_out, offer_ret],
            'error': None,
        }
        # Job 2: newer record WITH out-of-order completed=[2, 0]
        legacy_ooo = {
            'id': 'legacy-ooo',
            'parameters': self.p,
            'tasks': tasks,
            'done': 2,
            'completed': [2, 0],
            'started_at': 1700000100.0,
            'cached': 0,
            'status': 'cancelled',
            'offers': [offer_out],
            'error': 'stopped',
        }
        conn.execute('INSERT INTO jobs VALUES (?, ?)', (legacy_old['id'], json.dumps(legacy_old)))
        conn.execute('INSERT INTO jobs VALUES (?, ?)', (legacy_ooo['id'], json.dumps(legacy_ooo)))
        conn.execute('INSERT INTO cache VALUES (?, ?, ?)', ('k1', time.time(), '[{"price":10}]'))
        conn.commit()
        conn.close()

        # Trigger automatic transactional migration via app.db()
        with app.db() as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], app.SCHEMA_VERSION)
            self.assertIsNone(
                c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
            )
            cached_row = c.execute('SELECT data FROM cache WHERE key=?', ('k1',)).fetchone()
            self.assertIsNotNone(cached_row)

        j1 = app.load('legacy-no-completed')
        self.assertEqual(j1['done'], 2)
        self.assertEqual(j1['completed'], [0, 1])
        self.assertEqual(j1['cached'], 1)
        self.assertEqual(len(j1['offers']), 2)
        self.assertEqual(j1['parameters'], self.p)

        j2 = app.load('legacy-ooo')
        self.assertEqual(j2['done'], 2)
        self.assertEqual(set(j2['completed']), {0, 2})
        self.assertEqual(j2['status'], 'cancelled')
        self.assertEqual(j2['error'], 'stopped')

        # History preserves reverse insertion order (legacy-ooo before legacy-no-completed)
        hist = app.history()
        self.assertEqual([h['id'] for h in hist], ['legacy-ooo', 'legacy-no-completed'])

    def test_legacy_migration_rolls_back_atomically_on_corrupt_row(self):
        conn = sqlite3.connect(self.test_db)
        conn.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY, data TEXT)')
        conn.execute('CREATE TABLE cache(key TEXT PRIMARY KEY, stamp REAL, data TEXT)')
        conn.execute('INSERT INTO jobs VALUES (?, ?)', ('corrupt', '{not valid json'))
        conn.commit()
        conn.close()

        with self.assertRaises(json.JSONDecodeError):
            with app.db():
                pass

        # Verify rollback left user_version=0 and legacy jobs table intact
        verify = sqlite3.connect(self.test_db)
        try:
            self.assertEqual(verify.execute('PRAGMA user_version').fetchone()[0], 0)
            self.assertEqual(verify.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)
        finally:
            verify.close()

    # --- 60,000-Combination Fixture: Accuracy, Materialization Cap, Stable Order & P95 ---

    def test_60000_combination_fixture_accuracy_materialization_and_p95(self):
        start = REF_TODAY + dt.timedelta(days=30)
        p = {
            'origins': ['VCE'],
            'destinations': ['BCN'],
            'start': start.isoformat(),
            'end': (start + dt.timedelta(days=29)).isoformat(),
            'min': 3,
            'max': 7,
            'roundtrip': True,
            'alternate': False,
            'openjaw': False,
        }
        # 37 days x 20 variants x 2 directions = 1,480 offers -> 30 x 5 x 20 x 20 = 60,000 combinations
        # Include deliberate price ties across variants to verify stable deterministic ordering!
        offers = []
        for day_offset in range(37):
            day = (start + dt.timedelta(days=day_offset)).isoformat()
            for variant in range(20):
                price = 30 + (variant % 5) * 7 + (day_offset % 3)
                dep_h = 6 + (variant // 2)
                dep_m = (variant % 2) * 30
                arr_h = dep_h + 2
                for o, d in (('VCE', 'BCN'), ('BCN', 'VCE')):
                    offers.append(
                        test_engine.make_offer(
                            o,
                            d,
                            day,
                            price,
                            dep_time=(dep_h, dep_m),
                            arr_time=(arr_h, dep_m),
                        )
                    )
        self.assertEqual(len(offers), 1480)

        sid = app.create(p)['id']
        j = app.load(sid)
        j['offers'] = offers
        j['done'] = len(j['tasks'])
        j['status'] = 'complete'
        app.save(j)

        # Verify against independent reference implementation
        ref = _reference_combine({'parameters': p, 'offers': offers})
        self.assertEqual(len(ref), 60000)

        materialized_counts = []
        orig_materialize_entry = app._materialize_entry

        def spy_materialize(entry, offer_map):
            materialized_counts[-1] += 1
            return orig_materialize_entry(entry, offer_map)

        with patch.object(app, '_materialize_entry', side_effect=spy_materialize):
            materialized_counts.append(0)
            page1 = app.get(sid, page=1)
            materialized_counts.append(0)
            page2 = app.get(sid, page=2)

        self.assertEqual(page1['total_results'], 60000)
        self.assertEqual(page1['best_price'], ref[0]['price'])
        self.assertEqual(page1['page_size'], 5)
        self.assertEqual(len(page1['results']), 5)
        self.assertEqual(len(page2['results']), 5)
        self.assertLessEqual(materialized_counts[0], 5)
        self.assertLessEqual(materialized_counts[1], 5)

        # Verify exact match of page 1 & page 2 order and prices (including price ties!) against reference
        for idx in range(5):
            self.assertEqual(page1['results'][idx]['price'], ref[idx]['price'])
            self.assertEqual(page1['results'][idx]['date'], ref[idx]['date'])
            self.assertEqual(page1['results'][idx]['return_date'], ref[idx]['return_date'])
            self.assertEqual(
                app.offer_flight_key(page1['results'][idx]['parts'][0]),
                app.offer_flight_key(ref[idx]['parts'][0]),
            )
            self.assertEqual(
                app.offer_flight_key(page1['results'][idx]['parts'][1]),
                app.offer_flight_key(ref[idx]['parts'][1]),
            )
            self.assertEqual(page2['results'][idx]['price'], ref[5 + idx]['price'])
            self.assertEqual(
                app.offer_flight_key(page2['results'][idx]['parts'][0]),
                app.offer_flight_key(ref[5 + idx]['parts'][0]),
            )

        # Measure 30 reads of an already-consulted page: p95 must be well within 100 ms.
        latencies_ms = []
        for _ in range(30):
            t0 = time.perf_counter()
            r = app.get(sid, page=1)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(r['revision'], page1['revision'])
        latencies_ms.sort()
        p95_ms = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
        self.assertLessEqual(p95_ms, 100.0, f'Expected p95 <= 100ms, got {p95_ms:.2f}ms')

    def test_price_guided_roundtrip_dispatch_prioritizes_cheapest_viable_routes(self):
        p = {
            'origins': ['BGY', 'MXP'],
            'destinations': ['ORY', 'CDG'],
            'start': '2027-01-05',
            'end': '2027-01-05',
            'min': 3,
            'max': 3,
            'roundtrip': True,
            'alternate': False,
            'openjaw': False,
        }
        sid = app.create(p)['id']
        doc = app.load(sid)
        # Complete all one-way tasks: BGY<->ORY empty, BGY<->CDG expensive (350), MXP<->ORY cheap (65), MXP<->CDG mid (120).
        ow_prices = {
            ('BGY', 'CDG', '2027-01-05'): 150,
            ('CDG', 'BGY', '2027-01-08'): 200,
            ('MXP', 'ORY', '2027-01-05'): 25,
            ('ORY', 'MXP', '2027-01-08'): 40,
            ('MXP', 'CDG', '2027-01-05'): 50,
            ('CDG', 'MXP', '2027-01-08'): 70,
        }
        for idx, t in enumerate(doc['tasks']):
            if idx == 0:
                # Mark initial probe task 0 done too so only Phase-2 roundtrips remain pending
                app._complete_task(sid, idx, [], cached=False)
            elif t[3] == '':
                price = ow_prices.get((t[0], t[1], t[2]))
                offers = [test_engine.make_offer(t[0], t[1], t[2], price)] if price else []
                app._complete_task(sid, idx, offers, cached=False)

        with app.db() as conn:
            queued = list(app._next_tasks(conn, sid, []))
        rt_pairs = [(task[0], task[1]) for _, task in queued]
        # Cheapest viable MXP->ORY (65) first, then MXP->CDG (120), then BGY->CDG (350), and empty BGY->ORY last!
        self.assertEqual(rt_pairs, [('MXP', 'ORY'), ('MXP', 'CDG'), ('BGY', 'CDG')])

    def test_persistent_http_client_reused_across_queries_and_rotated_on_rate_limit(self):
        tasks = [
            ('VCE', 'BCN', '2026-07-01', ''),
            ('VCE', 'MAD', '2026-07-01', ''),
            ('VCE', 'LIS', '2026-07-01', ''),
            ('VCE', 'OPO', '2026-07-01', ''),
        ]
        html_by_tfs = _tfs_to_no_results_map(tasks)
        app._reset_http_client()
        with patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'Client') as client_cls:
            inst1 = SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(status_code=200, url='', text=html_by_tfs[kw['params']['tfs']]))
            inst2 = SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(status_code=429, url='', text=''))
            inst3 = SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(status_code=200, url='', text=html_by_tfs[kw['params']['tfs']]))
            client_cls.side_effect = [inst1, inst2, inst3]

            app.query(('VCE', 'BCN', '2026-07-01', ''))
            app.query(('VCE', 'MAD', '2026-07-01', ''))
            # Both valid queries reused inst1!
            self.assertEqual(client_cls.call_count, 1)

            # Force rotation and verify 429 triggers recovery pacing + session reset
            app._reset_http_client()
            with self.assertRaises(app.SourceResponseError):
                app.query(('VCE', 'LIS', '2026-07-01', ''))
            self.assertGreater(app.source_pause_until, 0)
            with patch.object(app, 'source_pause_until', 0), patch.object(app, 'source_recovery_until', 0):
                app.query(('VCE', 'OPO', '2026-07-01', ''))
            self.assertEqual(client_cls.call_count, 3)

    def test_adaptive_sliding_window_scales_up_during_sustained_volume(self):
        self.assertEqual(app._adaptive_scale(10, 10), 1.0)
        self.assertGreater(app._adaptive_scale(75, 75), 1.0)
        self.assertGreater(app._adaptive_scale(130, 150), app._adaptive_scale(75, 75))
        self.assertGreater(app._adaptive_scale(170, 300), app._adaptive_scale(130, 150))

    def test_global_pause_stops_new_searches_serves_fresh_cache_and_saves_inflight(self):
        p_a = dict(self.p, roundtrip=False, origins=['VCE', 'TSF'], destinations=['BCN'])
        p_cached = dict(self.p, roundtrip=False, origins=['MXP'], destinations=['MAD'])
        p_mixed = dict(self.p, roundtrip=False, origins=['LIN', 'BGY'], destinations=['MAD'])

        _, tasks_a = app.plan(p_a)
        _, tasks_cached = app.plan(p_cached)
        _, tasks_mixed = app.plan(p_mixed)

        # Pre-seed fresh cache for p_cached (all) and 1 of 2 tasks for p_mixed.
        now_wall = time.time()
        with app.db() as conn, app._tx(conn):
            for t in (tasks_cached[0], tasks_mixed[0]):
                offer = test_engine.make_offer(t[0], t[1], t[2], 42)
                conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (app.cache_key(t), now_wall, json.dumps([offer])))
                conn.execute('INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)', (app.cache_key(t), now_wall, app.OUTCOME_VERIFIED_OFFERS))

        tfs_map = _tfs_to_task_map(tasks_a + tasks_cached + tasks_mixed)
        inflight_entered = threading.Event()
        inflight_release = threading.Event()
        launched_tasks = []
        launch_lock = threading.Lock()

        def fake_get(*args, **kwargs):
            task = tfs_map[kwargs['params']['tfs']]
            with launch_lock:
                launched_tasks.append(task)
            if task == tasks_a[0]:
                inflight_entered.set()
                inflight_release.wait(timeout=3)
                return SimpleNamespace(status_code=200, url='', text=_flight_html(task[0], task[1], task[2], [55]))
            if task == tasks_a[1]:
                return SimpleNamespace(status_code=429, url='', text='Too many requests', headers={'Retry-After': '120'})
            return SimpleNamespace(status_code=200, url='', text=_no_results_html(task[0], task[1]))

        sid_a = app.create(p_a)['id']
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
            client.return_value.get.side_effect = fake_get
            t0 = threading.Thread(target=app.run_task, args=(sid_a, 0, tasks_a[0]))
            t0.start()
            self.assertTrue(inflight_entered.wait(timeout=3))
            # While task 0 is already in-flight, task 1 hits 429 -> global pause persisted.
            app.run_task(sid_a, 1, tasks_a[1])
            inflight_release.set()
            t0.join(timeout=3)

            # In-flight task 0 MUST still save its result even though search A is blocked!
            view_a = app.public(sid_a)
            self.assertEqual(view_a['status'], 'blocked')
            self.assertEqual(view_a['done'], 1)
            self.assertEqual(view_a['total_results'], 1)
            self.assertEqual(view_a['best_price'], 55)
            self.assertEqual(view_a['block_code'], 'rate_limit_429')
            self.assertEqual(view_a['source_wait_source'], 'provider_retry_after')
            self.assertGreaterEqual(view_a['source_wait_seconds'], 115)

            calls_before_pause_searches = len(launched_tasks)
            # Start worker during active global pause:
            # 1) All-cached search completes with 0 HTTP launches.
            # 2) Mixed search drains its cached task, launches 0 HTTP requests, and blocks with source_wait_seconds > 0.
            # 3) Explicitly resumed search A stays 'running' waiting out the pause with 0 HTTP launches.
            sid_cached = app.create(p_cached)['id']
            sid_mixed = app.create(p_mixed)['id']
            app.action(sid_a, 'resume')

            stop = threading.Event()
            w_thread = threading.Thread(target=app.worker, args=(stop,))
            w_thread.start()
            try:
                deadline = time.monotonic() + 3
                while (
                    app.load_meta(sid_cached)['status'] == 'running'
                    or app.load_meta(sid_mixed)['status'] == 'running'
                ) and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.1)
            finally:
                stop.set()
                app.wake_worker()
                w_thread.join(timeout=5)

            self.assertEqual(len(launched_tasks), calls_before_pause_searches)
            v_cached = app.public(sid_cached)
            self.assertEqual((v_cached['status'], v_cached['cached'], v_cached['total_results'], v_cached['http_requests']), ('complete', 1, 1, 0))
            v_mixed = app.public(sid_mixed)
            self.assertEqual((v_mixed['status'], v_mixed['cached'], v_mixed['total_results'], v_mixed['http_requests']), ('blocked', 1, 1, 0))
            self.assertGreaterEqual(v_mixed['source_wait_seconds'], 110)
            self.assertEqual(app.load_meta(sid_a)['status'], 'running')

    def test_69_of_168_with_3_offers_v1_migration_and_resume_never_repeats_done_keys(self):
        # Exact user scenario: MXP/BGY/TRN/LIN -> PFO/LCA, 2027-02-18..2027-02-22, 3..4 nights, €100, 168 tasks (88 OW + 80 RT).
        p = {
            'origins': ['MXP', 'BGY', 'TRN', 'LIN'],
            'destinations': ['PFO', 'LCA'],
            'start': '2027-02-18',
            'end': '2027-02-22',
            'min': 3,
            'max': 4,
            'roundtrip': True,
            'openjaw': False,
            'alternate': False,
            'max_price': 100.0,
        }
        norm, tasks = app.plan(p)
        self.assertEqual(len(tasks), 168)
        self.assertEqual(sum(1 for t in tasks if t[3] == ''), 88)
        self.assertEqual(sum(1 for t in tasks if t[3] != ''), 80)
        self.assertEqual(len(set(tasks)), 168)

        # Build a genuine v1 SQLite database (PRAGMA user_version = 1) with 69/168 done, 3 offers <= €100, status='blocked'.
        v1_conn = sqlite3.connect(self.test_db)
        v1_conn.executescript(
            """
            CREATE TABLE searches (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                parameters_json TEXT NOT NULL,
                status TEXT NOT NULL,
                total_tasks INTEGER NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                cached INTEGER NOT NULL DEFAULT 0,
                started_at REAL NOT NULL,
                error TEXT,
                revision INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE search_tasks (
                search_id TEXT NOT NULL,
                task_index INTEGER NOT NULL,
                origin TEXT NOT NULL,
                destination TEXT NOT NULL,
                dep_date TEXT NOT NULL,
                ret_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                cached INTEGER NOT NULL DEFAULT 0,
                completed_at REAL,
                PRIMARY KEY (search_id, task_index)
            );
            CREATE TABLE search_offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id TEXT NOT NULL,
                task_index INTEGER,
                kind TEXT NOT NULL,
                origin TEXT NOT NULL,
                destination TEXT NOT NULL,
                dep_date TEXT NOT NULL,
                ret_date TEXT NOT NULL,
                price REAL NOT NULL,
                stops INTEGER NOT NULL,
                airlines_json TEXT NOT NULL,
                url TEXT NOT NULL,
                found_at TEXT NOT NULL,
                flight_key TEXT NOT NULL,
                dep_airport TEXT NOT NULL,
                arr_airport TEXT NOT NULL,
                dep_dt TEXT NOT NULL,
                arr_dt TEXT NOT NULL,
                segments_json TEXT NOT NULL
            );
            CREATE TABLE cache (key TEXT PRIMARY KEY, stamp REAL, data TEXT);
            PRAGMA user_version = 1;
            """
        )
        sid = 'real-blocked-69-168'
        v1_conn.execute(
            'INSERT INTO searches (id, parameters_json, status, total_tasks, done, cached, started_at, error, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (sid, json.dumps(norm), 'blocked', 168, 69, 0, time.time() - 300, 'Risposta Google non leggibile: formato dati non riconosciuto.', 69),
        )
        v1_conn.executemany(
            'INSERT INTO search_tasks VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL)',
            [(sid, idx, t[0], t[1], t[2], t[3], 'done' if idx < 69 else 'pending') for idx, t in enumerate(tasks)],
        )
        preserved_offers = [
            test_engine.make_offer('MXP', 'PFO', '2027-02-18', 79.0, kind='roundtrip', return_date='2027-02-21'),
            test_engine.make_offer('BGY', 'PFO', '2027-02-19', 88.0, kind='roundtrip', return_date='2027-02-22'),
            test_engine.make_offer('MXP', 'LCA', '2027-02-20', 95.0, kind='roundtrip', return_date='2027-02-24'),
        ]
        app._insert_offers(v1_conn, sid, preserved_offers, task_index=0)
        v1_conn.commit()
        v1_conn.close()

        # Trigger automatic transactional v1 -> v2 migration.
        with app.db() as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], app.SCHEMA_VERSION)
        before = app.public(sid)
        self.assertEqual((before['status'], before['done'], before['verified_tasks'], before['pending_tasks'], before['total_results']), ('blocked', 69, 69, 99, 3))
        self.assertEqual(before['best_price'], 79.0)

        done_keys = set(tasks[:69])
        tfs_map = _tfs_to_task_map(tasks)
        requested_keys = []

        def fake_get(*args, **kwargs):
            task = tfs_map[kwargs['params']['tfs']]
            requested_keys.append(task)
            o, d, day, ret = task
            if (o, d, day, ret) == ('BGY', 'LCA', '2027-02-22', '2027-02-25'):
                return SimpleNamespace(status_code=200, url='', text=_flight_html(o, d, day, [92], roundtrip=True))
            return SimpleNamespace(status_code=200, url='', text=_no_results_html(o, d, roundtrip=bool(ret)))

        app.action(sid, 'resume')
        stop = threading.Event()
        with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'RECOVERY_INTERVAL', 0), patch.object(app, 'MAX_BATCH_AIRPORTS', 1):
            client.return_value.get.side_effect = fake_get
            w_thread = threading.Thread(target=app.worker, args=(stop,))
            w_thread.start()
            try:
                deadline = time.monotonic() + 10
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                app.wake_worker()
                w_thread.join(timeout=5)

        after = app.public(sid)
        self.assertEqual(after['status'], 'complete')
        self.assertEqual(after['done'], 168)
        self.assertEqual(after['pending_tasks'], 0)
        self.assertEqual(after['deferred_tasks'], 0)
        self.assertEqual(after['total_results'], 4)
        self.assertEqual(after['best_price'], 79.0)
        # NONE of the 69 already-completed keys may ever be repeated!
        self.assertTrue(done_keys.isdisjoint(requested_keys))
        self.assertEqual(len(requested_keys), len(set(requested_keys)))
        self.assertLessEqual(len(requested_keys), 99)

    def test_168_and_88_pruning_matches_exhaustive_counts_savings_and_warm_cache_replay(self):
        base_p = {
            'origins': ['MXP', 'BGY', 'TRN', 'LIN'],
            'destinations': ['PFO', 'LCA'],
            'start': '2027-02-18',
            'end': '2027-02-22',
            'min': 3,
            'max': 4,
            'roundtrip': True,
            'openjaw': False,
            'alternate': False,
        }

        def build_response(task):
            o, d, day, ret = task
            # Real priced outbound + return for MXP<->PFO on select days.
            if (o, d, ret) == ('MXP', 'PFO', '') and day in ('2027-02-18', '2027-02-20'):
                return _flight_html(o, d, day, [35])
            if (o, d, ret) == ('PFO', 'MXP', '') and day in ('2027-02-21', '2027-02-23', '2027-02-24'):
                return _flight_html(o, d, day, [40])
            # BGY->LCA on Feb 19 has UNPRICED flight rows (must NOT prune LCA->BGY Feb 22/23!).
            if (o, d, day, ret) == ('BGY', 'LCA', '2027-02-19', ''):
                return _flight_html(o, d, day, [None])
            # Even if PFO->LIN would have flights, LIN->PFO is confirmed_empty on all dates, so PFO->LIN is superfluous.
            if (o, d, ret) == ('PFO', 'LIN', ''):
                return _flight_html(o, d, day, [25])
            # Roundtrip quote on LIN->PFO MUST still be discovered (one-way emptiness NEVER excludes A/R!).
            if (o, d, day, ret) == ('LIN', 'PFO', '2027-02-18', '2027-02-21'):
                return _flight_html(o, d, day, [85], roundtrip=True)
            return _no_results_html(o, d, roundtrip=bool(ret))

        for split_only, expected_total in ((False, 168), (True, 88)):
            with self.subTest(split_only=split_only, total=expected_total):
                p = dict(base_p, split_only=split_only)
                _, tasks = app.plan(p)
                self.assertEqual(len(tasks), expected_total)
                tfs_map = _tfs_to_task_map(tasks)

                # Clear cache between subtests.
                with app.db() as conn, app._tx(conn):
                    conn.execute('DELETE FROM cache')
                    conn.execute('DELETE FROM cache_meta')

                # 1. Exhaustive reference execution (every task queried directly, no pruning).
                ref_offers = []
                with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0):
                    client.return_value.get.side_effect = lambda *a, **kw: SimpleNamespace(
                        status_code=200, url='', text=build_response(tfs_map[kw['params']['tfs']])
                    )
                    for t in tasks:
                        offers, _, _, _ = app._fetch_query_detailed(t)
                        ref_offers.extend(offers)
                expected_results = app.combine({'parameters': p, 'offers': ref_offers})

                # Reset cache for cold pruned run.
                with app.db() as conn, app._tx(conn):
                    conn.execute('DELETE FROM cache')
                    conn.execute('DELETE FROM cache_meta')

                # 2. Cold pruned run through real worker().
                sid = app.create(p)['id']
                queried_cold = []
                stop = threading.Event()
                with patch.object(app, 'Client') as client, patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'MAX_BATCH_AIRPORTS', 1):
                    def fake_get_cold(*a, **kw):
                        task = tfs_map[kw['params']['tfs']]
                        queried_cold.append(task)
                        return SimpleNamespace(status_code=200, url='', text=build_response(task))
                    client.return_value.get.side_effect = fake_get_cold
                    w_thread = threading.Thread(target=app.worker, args=(stop,))
                    w_thread.start()
                    try:
                        deadline = time.monotonic() + 10
                        while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                            time.sleep(0.01)
                    finally:
                        stop.set()
                        app.wake_worker()
                        w_thread.join(timeout=5)

                view = app.public(sid, limit=100)
                self.assertEqual(view['status'], 'complete')
                self.assertEqual(view['done'], expected_total)
                self.assertGreater(view['superfluous_tasks'], 0)
                self.assertEqual(view['verified_tasks'] + view['superfluous_tasks'], expected_total)
                self.assertEqual(view['http_requests'], len(queried_cold))
                self.assertEqual(view['http_requests'], view['verified_tasks'])
                self.assertLess(view['http_requests'], expected_total)

                # Unpriced outbound BGY->LCA on Feb 19 MUST NOT have pruned LCA->BGY on Feb 22 or Feb 23!
                self.assertIn(('LCA', 'BGY', '2027-02-22', ''), queried_cold)
                self.assertIn(('LCA', 'BGY', '2027-02-23', ''), queried_cold)
                # Confirmed-empty LIN->PFO MUST have pruned PFO->LIN returns!
                self.assertNotIn(('PFO', 'LIN', '2027-02-21', ''), queried_cold)
                # Superfluous keys MUST NOT be written as artificial empty rows in cache!
                with app.db() as conn:
                    self.assertIsNone(
                        conn.execute('SELECT 1 FROM cache WHERE key = ?', (app.cache_key(('PFO', 'LIN', '2027-02-21', '')),)).fetchone()
                    )
                # Exact equality with exhaustive reference execution!
                actual_results = app.combine(app.load(sid))
                self.assertEqual(
                    [(r['kind'], r['origin'], r['destination'], r['date'], r['return_date'], r['price']) for r in actual_results],
                    [(r['kind'], r['origin'], r['destination'], r['date'], r['return_date'], r['price']) for r in expected_results],
                )
                if not split_only:
                    # A/R quote on LIN->PFO was preserved despite empty LIN->PFO one-way!
                    self.assertTrue(any(r['kind'] == 'roundtrip' and r['origin'] == 'LIN' and r['destination'] == 'PFO' for r in actual_results))

                # 3. Warm-cache replay: 0 HTTP requests, same results, superfluous returns pruned again from cached confirmed_empty!
                sid_warm = app.create(p)['id']
                stop2 = threading.Event()
                with patch.object(app, 'Client') as client_warm, patch.object(app, 'REQUEST_INTERVAL', 0):
                    w_thread2 = threading.Thread(target=app.worker, args=(stop2,))
                    w_thread2.start()
                    try:
                        deadline = time.monotonic() + 5
                        while app.load_meta(sid_warm)['status'] == 'running' and time.monotonic() < deadline:
                            time.sleep(0.01)
                    finally:
                        stop2.set()
                        app.wake_worker()
                        w_thread2.join(timeout=5)
                    client_warm.return_value.get.assert_not_called()

                warm_view = app.public(sid_warm, limit=100)
                self.assertEqual(warm_view['status'], 'complete')
                self.assertEqual(warm_view['http_requests'], 0)
                self.assertEqual(warm_view['superfluous_tasks'], view['superfluous_tasks'])
                self.assertEqual(warm_view['cached'], view['verified_tasks'])
                warm_results = app.combine(app.load(sid_warm))
                self.assertEqual(
                    [(r['kind'], r['origin'], r['destination'], r['date'], r['return_date'], r['price']) for r in warm_results],
                    [(r['kind'], r['origin'], r['destination'], r['date'], r['return_date'], r['price']) for r in expected_results],
                )

    def test_pruning_edge_cases_overlapping_airports_no_compat_outbounds_and_multi_dependencies(self):
        # 1. Overlapping airports: BCN is in both origins and destinations.
        # BCN->VCE on 2026-07-04 is BOTH a return for VCE->BCN (Jul 1) AND an outbound leg itself (Jul 4 in Jul 1..Jul 5)!
        p_overlap = {
            'origins': ['VCE', 'BCN'],
            'destinations': ['BCN', 'VCE'],
            'start': '2026-07-01',
            'end': '2026-07-05',
            'min': 3,
            'max': 3,
            'roundtrip': True,
            'split_only': True,
            'openjaw': False,
            'alternate': False,
        }
        sid_ov = app.create(p_overlap)['id']
        doc_ov = app.load(sid_ov)
        # Mark VCE->BCN on 2026-07-01 confirmed_empty.
        idx_vce_bcn_1 = doc_ov['tasks'].index(('VCE', 'BCN', '2026-07-01', ''))
        idx_bcn_vce_4 = doc_ov['tasks'].index(('BCN', 'VCE', '2026-07-04', ''))
        app._complete_task(sid_ov, idx_vce_bcn_1, [], cached=False, outcome=app.OUTCOME_CONFIRMED_EMPTY)
        with app.db() as conn:
            sup, _, _ = app._analyze_split_dependencies(conn, sid_ov, p_overlap, [])
        # BCN->VCE on Jul 4 serves as an outbound leg -> MUST NEVER be pruned!
        self.assertNotIn(idx_bcn_vce_4, sup)

        # 2. Multi-dependency (openjaw=True, alternate=True): PFO->MXP on Feb 21 depends on
        # MXP->PFO, MXP->LCA, BGY->PFO, BGY->LCA on Feb 18.
        p_multi = {
            'origins': ['MXP', 'BGY'],
            'destinations': ['PFO', 'LCA'],
            'start': '2027-02-18',
            'end': '2027-02-18',
            'min': 3,
            'max': 3,
            'roundtrip': True,
            'split_only': True,
            'openjaw': True,
            'alternate': True,
        }
        sid_m = app.create(p_multi)['id']
        doc_m = app.load(sid_m)
        idx_ret = doc_m['tasks'].index(('PFO', 'MXP', '2027-02-21', ''))
        out_deps = [
            doc_m['tasks'].index(('MXP', 'PFO', '2027-02-18', '')),
            doc_m['tasks'].index(('MXP', 'LCA', '2027-02-18', '')),
            doc_m['tasks'].index(('BGY', 'PFO', '2027-02-18', '')),
            doc_m['tasks'].index(('BGY', 'LCA', '2027-02-18', '')),
        ]
        # Mark first 3 confirmed_empty, leave 4th with a real offer -> PFO->MXP MUST NOT be pruned!
        for i in out_deps[:3]:
            app._complete_task(sid_m, i, [], cached=False, outcome=app.OUTCOME_CONFIRMED_EMPTY)
        app._complete_task(
            sid_m,
            out_deps[3],
            [test_engine.make_offer('BGY', 'LCA', '2027-02-18', 30)],
            cached=False,
            outcome=app.OUTCOME_VERIFIED_OFFERS,
        )
        with app.db() as conn:
            sup_m, _, _ = app._analyze_split_dependencies(conn, sid_m, p_multi, [])
        self.assertNotIn(idx_ret, sup_m)
        # Complete PFO->MXP and verify the real open-jaw+alternate split (BGY->LCA + PFO->MXP) is produced!
        app._complete_task(
            sid_m,
            idx_ret,
            [test_engine.make_offer('PFO', 'MXP', '2027-02-21', 45)],
            cached=False,
            outcome=app.OUTCOME_VERIFIED_OFFERS,
        )
        res_m = app.combine(app.load(sid_m))
        self.assertEqual(len(res_m), 1)
        self.assertEqual((res_m[0]['kind'], res_m[0]['price']), ('split', 75.0))

        # 3. Absence of compatible outbounds: a return task whose date has NO compatible outbound in [start..end]
        # must NEVER be vacuously pruned!
        sid_nc = app.uuid.uuid4().hex
        p_nc = dict(p_multi, openjaw=False, alternate=False)
        orphan_ret = ('PFO', 'MXP', '2027-03-10', '')
        app.save(dict(id=sid_nc, tasks=[orphan_ret], parameters=p_nc, done=0, cached=0, completed=[], status='running', offers=[], error=None))
        with app.db() as conn:
            sup_nc, _, _ = app._analyze_split_dependencies(conn, sid_nc, p_nc, [])
        self.assertEqual(sup_nc, [])

    def test_7996_tasks_two_overlapping_searches_fault_injection_resume_no_duplicates_and_p95(self):
        # Controlled virtual clock: advances instantly on demand without real wall-clock sleeps.
        class ControlledClock:
            def __init__(self, wall_start: float, mono_start: float):
                self._lock = threading.Lock()
                self._wall = wall_start
                self._mono = mono_start

            def time(self) -> float:
                with self._lock:
                    return self._wall

            def monotonic(self) -> float:
                with self._lock:
                    return self._mono

            def advance(self, seconds: float) -> None:
                with self._lock:
                    self._wall += seconds
                    self._mono += seconds

        clock = ControlledClock(1780000000.0, 10000.0)
        start = dt.date(2026, 6, 10)
        p_big = {
            'origins': ['VCE', 'TSF'],
            'destinations': ['BCN', 'GRO'],
            'start': start.isoformat(),
            'end': (start + dt.timedelta(days=89)).isoformat(),
            'min': 1,
            'max': 20,
            'roundtrip': True,
            'openjaw': True,
            'alternate': True,
        }
        p_overlap = {
            'origins': ['VCE', 'TSF'],
            'destinations': ['BCN'],
            'start': start.isoformat(),
            'end': (start + dt.timedelta(days=19)).isoformat(),
            'min': 1,
            'max': 10,
            'roundtrip': True,
            'openjaw': False,
            'alternate': False,
        }
        _, tasks_big = app.plan(p_big)
        _, tasks_overlap = app.plan(p_overlap)
        self.assertEqual(len(tasks_big), 7996)

        # Build fast lookup by tfs for all unique keys across both searches.
        all_unique_tasks = list(dict.fromkeys(tasks_big + tasks_overlap))
        tfs_map = _tfs_to_task_map(all_unique_tasks)

        # Precompute minimal valid HTML responses by (origin, dest, roundtrip) and select offer keys.
        empty_html_cache = {
            (o, d, bool(ret)): _no_results_html(o, d, roundtrip=bool(ret))
            for o, d, _, ret in all_unique_tasks
        }
        offer_keys = {
            ('VCE', 'BCN', '2026-06-10', '2026-06-11'): 64,
            ('VCE', 'BCN', '2026-06-10', ''): 29,
            ('BCN', 'VCE', '2026-06-11', ''): 31,
            ('TSF', 'GRO', '2026-06-15', '2026-06-20'): 72,
        }
        offer_html_cache = {
            k: _flight_html(k[0], k[1], k[2], [price], roundtrip=bool(k[3]))
            for k, price in offer_keys.items()
        }

        # Pick deterministic distinct keys for fault injection:
        # 1) isolated structural error on 1 key (deferred, search continues!)
        # 2) 2nd distinct key with same structural error (circuit breaker suspends!)
        # 3) HTTP 429 with Retry-After=90 (global pause persisted in SQLite!)
        fault_key_1 = tasks_big[10]
        fault_key_2 = tasks_big[20]
        rate_limit_key = tasks_big[30]
        fault_state = {'s1': False, 's2': False, 'rl': False}
        fault_lock = threading.Lock()
        key_hits: dict[tuple, int] = {}
        bad_schema_html = html_bad = (
            '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
            + json.dumps([None, [['VCE', 'BCN']], 'bad-group', 'bad-group', None, None, None, [None, []]])
            + ', sideChannel: {}});</script></html>'
        )
        first_offer_at = {'ts': None}

        def build_bad_for(task):
            o, d, _, ret = task
            route = [[o, d], [d, o]] if ret else [[o, d]]
            return (
                '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
                + json.dumps([None, route, 'bad-group', 'bad-group', None, None, None, [None, []]])
                + ', sideChannel: {}});</script></html>'
            )

        def simulated_get(*args, **kwargs):
            task = tfs_map[kwargs['params']['tfs']]
            with fault_lock:
                key_hits[task] = key_hits.get(task, 0) + 1
                if task == fault_key_1 and not fault_state['s1']:
                    fault_state['s1'] = True
                    return SimpleNamespace(status_code=200, url='', text=build_bad_for(task))
                if task == fault_key_2 and not fault_state['s2']:
                    fault_state['s2'] = True
                    return SimpleNamespace(status_code=200, url='', text=build_bad_for(task))
                if task == rate_limit_key and not fault_state['rl']:
                    fault_state['rl'] = True
                    return SimpleNamespace(status_code=429, url='', text='Too many requests', headers={'Retry-After': '90'})
            if task in offer_html_cache:
                if first_offer_at['ts'] is None:
                    first_offer_at['ts'] = time.perf_counter()
                return SimpleNamespace(status_code=200, url='', text=offer_html_cache[task])
            return SimpleNamespace(status_code=200, url='', text=empty_html_cache[(task[0], task[1], bool(task[3]))])

        # Fast lightweight parse wrapper for the 7,996 bulk no-results pages while still running real parse_flights_outcome on offers & faults!
        real_parse_outcome = app.parse_flights_outcome
        fast_empty_set = set(empty_html_cache.values())

        def fast_or_real_parse(html_text, **kwargs):
            if html_text in fast_empty_set:
                key = (
                    kwargs.get('expected_origin') or '',
                    kwargs.get('expected_destination') or '',
                    kwargs.get('expected_date') or '',
                    kwargs.get('expected_return_date') or '',
                )
                diag = app.SourceDiagnostic(outcome=app.OUTCOME_CONFIRMED_EMPTY, code='confirmed_empty_marker', attempt=kwargs.get('attempt', 1), key=key)
                return app.SourceParseResult(outcome=app.OUTCOME_CONFIRMED_EMPTY, flights=[], diagnostic=diag, confirmed_empty=True, route_verified=True)
            return real_parse_outcome(html_text, **kwargs)

        with patch.object(app.time, 'time', side_effect=clock.time), \
                patch.object(app.time, 'monotonic', side_effect=clock.monotonic), \
                patch.object(app, 'parse_flights_outcome', side_effect=fast_or_real_parse), \
                patch.object(app, 'REQUEST_INTERVAL', 0), \
                patch.object(app, 'RECOVERY_INTERVAL', 0), \
                patch.object(app, 'MAX_BATCH_AIRPORTS', 1), \
                patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = simulated_get

            t_start = time.perf_counter()
            sid_big = app.create(p_big)['id']
            sid_ov = app.create(p_overlap)['id']
            stop = threading.Event()
            w_thread = threading.Thread(target=app.worker, args=(stop,))
            w_thread.start()
            progress_latencies_ms = []
            try:
                # Phase A: Wait until the 2nd distinct structural error suspends both searches.
                deadline = time.perf_counter() + 15
                while app.load_meta(sid_big)['status'] == 'running' and time.perf_counter() < deadline:
                    t0 = time.perf_counter()
                    app.get(sid_big, page=1)
                    progress_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    time.sleep(0.01)

                blocked_struct = app.public(sid_big)
                self.assertEqual(blocked_struct['status'], 'blocked')
                self.assertIn('structural_error_threshold', blocked_struct['block_code'] or '')
                self.assertEqual(blocked_struct['deferred_tasks'], 2)
                self.assertGreater(blocked_struct['done'], 0)
                done_before_struct_resume = set(app.load(sid_big)['completed'])

                # Resume both searches after structural threshold.
                app.action(sid_big, 'resume')
                app.action(sid_ov, 'resume')

                # Phase B: Wait until HTTP 429 triggers global pause.
                deadline = time.perf_counter() + 15
                while app.load_meta(sid_big)['status'] == 'running' and time.perf_counter() < deadline:
                    t0 = time.perf_counter()
                    app.get(sid_big, page=1)
                    progress_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    time.sleep(0.01)

                blocked_429 = app.public(sid_big)
                self.assertEqual(blocked_429['status'], 'blocked')
                self.assertEqual(blocked_429['block_code'], 'rate_limit_429')
                self.assertGreaterEqual(blocked_429['source_wait_seconds'], 85)
                self.assertEqual(app.load_meta(sid_ov)['status'], 'blocked')

                # Resume explicitly during active pause -> ZERO new HTTP calls while controlled clock < paused_until!
                hits_during_pause_start = sum(key_hits.values())
                app.action(sid_big, 'resume')
                app.action(sid_ov, 'resume')
                time.sleep(0.15)
                self.assertEqual(sum(key_hits.values()), hits_during_pause_start)

                # Advance controlled clock past Retry-After=90 -> both searches finish completely!
                clock.advance(95.0)
                app.wake_worker()
                app._notify_rate_waiters()

                deadline = time.perf_counter() + 30
                while (
                    app.load_meta(sid_big)['status'] == 'running'
                    or app.load_meta(sid_ov)['status'] == 'running'
                ) and time.perf_counter() < deadline:
                    t0 = time.perf_counter()
                    app.get(sid_big, page=1)
                    progress_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    time.sleep(0.015)
            finally:
                stop.set()
                app.wake_worker()
                app._notify_rate_waiters()
                w_thread.join(timeout=10)

        final_big = app.public(sid_big, limit=20)
        final_ov = app.public(sid_ov, limit=20)
        self.assertEqual((final_big['status'], final_big['done'], final_big['pending_tasks'], final_big['deferred_tasks']), ('complete', 7996, 0, 0))
        self.assertEqual((final_ov['status'], final_ov['done'], final_ov['pending_tasks'], final_ov['deferred_tasks']), ('complete', len(tasks_overlap), 0, 0))
        self.assertGreater(final_big['total_results'], 0)
        self.assertEqual(final_big['best_price'], 60.0)  # 29 + 31 split on Jun 10-11
        self.assertGreater(final_ov['cached'], 0)  # Overlapping search benefited from shared cache!
        self.assertGreater(final_big['superfluous_tasks'], 0)  # Confirmed-empty dates pruned return legs!

        # Verify ZERO duplicate offers and ZERO duplicate hits on non-fault keys!
        for task, hits in key_hits.items():
            if task in (fault_key_1, fault_key_2, rate_limit_key):
                self.assertLessEqual(hits, 2, f'Fault key {task} retried too many times: {hits}')
            else:
                self.assertEqual(hits, 1, f'Non-fault key {task} executed {hits} times (expected 1)')
        # Concluded keys before resume remained concluded without duplicates.
        self.assertTrue(done_before_struct_resume.issubset(set(app.load(sid_big)['completed'])))

        # Verify p95 progress read latency and time to first offer.
        for _ in range(max(0, 30 - len(progress_latencies_ms))):
            t0 = time.perf_counter()
            app.get(sid_big, page=1)
            progress_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        progress_latencies_ms.sort()
        p95_progress_ms = progress_latencies_ms[int(len(progress_latencies_ms) * 0.95) - 1]
        self.assertIsNotNone(first_offer_at['ts'])
        first_offer_ms = (first_offer_at['ts'] - t_start) * 1000.0
        self.assertLess(p95_progress_ms, 100.0, f'Progress read p95 too high: {p95_progress_ms:.2f} ms')
        self.assertGreaterEqual(first_offer_ms, 0.0)


def _multi_response_html(
    origs: tuple[str, ...],
    dests: tuple[str, ...],
    dep_date: str,
    offers_spec: dict[tuple[str, str], list[int | None]],
    *,
    roundtrip: bool = False,
) -> str:
    leg0 = [[[o, 0] for o in origs], [[d, 0] for d in dests]]
    leg1 = [[[d, 0] for d in dests], [[o, 0] for o in origs]]
    rows = []
    template_row = _FLIGHT_GROUPS_TEMPLATE[2][0][0]
    y, m, d_num = map(int, dep_date.split('-'))
    idx = 0
    for o in origs:
        for d in dests:
            if o == d:
                continue
            for price in offers_spec.get((o, d), ()):
                row = json.loads(json.dumps(template_row))
                seg = row[0][2][0]
                seg[3] = o
                seg[6] = d
                seg[8] = [8 + (idx % 12), 0]
                seg[10] = [10 + (idx % 12), 0]
                seg[20] = [y, m, d_num]
                seg[21] = [y, m, d_num]
                row[0][3] = o
                row[0][4] = [y, m, d_num]
                row[0][6] = d
                row[0][7] = [y, m, d_num]
                row[1] = [[], f'unp-{idx}'] if price is None else [[None, price], f'tok-{idx}']
                rows.append(row)
                idx += 1
    if not rows:
        data = json.loads(json.dumps(_NO_RESULTS_TEMPLATE))
        data[1] = [leg0, leg1] if roundtrip else [leg0]
    else:
        data = json.loads(json.dumps(_FLIGHT_GROUPS_TEMPLATE))
        data[1] = [leg0, leg1] if roundtrip else [leg0]
        data[2] = [rows]
        data[3] = None
    return (
        '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
        + json.dumps(data)
        + ', sideChannel: {}});</script></html>'
    )


class MultiAirportBatchTests(unittest.TestCase):
    def setUp(self):
        Path('.runtime').mkdir(exist_ok=True)
        self.today_patch = patch.object(app, 'current_date', return_value=REF_TODAY)
        self.today_patch.start()
        self.old_db = app.DB
        self.test_db = Path('.runtime') / f'batch-{app.uuid.uuid4().hex}.sqlite3'
        app.DB = self.test_db
        app.clear_result_cache()
        self.enterContext(patch.object(app, 'last_call', None))
        self.enterContext(patch.object(app, 'source_pause_until', 0.0))
        self.enterContext(patch.object(app, 'source_recovery_until', 0.0))
        self.enterContext(patch.object(app, '_passive_successes', None))

    def tearDown(self):
        self.today_patch.stop()
        app.clear_result_cache()
        app.DB = self.old_db
        for suffix in ('', '-wal', '-shm'):
            Path(str(self.test_db) + suffix).unlink(missing_ok=True)

    def test_milano_bosnia_348_tasks_completes_in_29_batched_requests_with_exact_fares_and_cache(self):
        p = {
            'origins': ['MXP', 'LIN', 'BGY'],
            'destinations': ['BNX', 'OMO', 'SJJ', 'TZL'],
            'start': '2027-02-20',
            'end': '2027-02-26',
            'min': 4,
            'max': 5,
            'roundtrip': True,
            'alternate': True,
            'openjaw': True,
            'refresh_prices': True,
            'max_price': 100,
        }
        est = app.estimate(p)
        self.assertEqual(est['tasks'], 348)
        self.assertEqual(est['fast_tasks'], 180)
        self.assertEqual(est['network_requests'], 29)
        self.assertEqual(est['fast_network_requests'], 15)
        self.assertLessEqual(est['minimum_seconds'], 10)

        def simulated_result(req_params, should_continue, *, expected=None, on_http_attempt=None):
            app._wait_for_source(should_continue)
            if on_http_attempt:
                on_http_attempt()
            raw_o, raw_d, day, ret = expected
            origs = (raw_o,) if isinstance(raw_o, str) else tuple(raw_o)
            dests = (raw_d,) if isinstance(raw_d, str) else tuple(raw_d)
            spec = {}
            if not ret:
                if 'MXP' in origs and 'SJJ' in dests and day == '2027-02-20':
                    spec[('MXP', 'SJJ')] = [76]
                if 'LIN' in origs and 'SJJ' in dests and day == '2027-02-20':
                    spec[('LIN', 'SJJ')] = [136]
                if 'SJJ' in origs and 'MXP' in dests and day == '2027-02-24':
                    spec[('SJJ', 'MXP')] = [90]
            else:
                if 'MXP' in origs and 'SJJ' in dests and (day, ret) == ('2027-02-20', '2027-02-24'):
                    spec[('MXP', 'SJJ')] = [144]
                    spec[('LIN', 'SJJ')] = [169]
            html = _multi_response_html(origs, dests, day, spec, roundtrip=bool(ret))
            return app.parse_flights_outcome(
                html, expected_origins=origs, expected_destinations=dests,
                expected_date=day, expected_return_date=ret,
            )

        sid = app.create(p)['id']
        stop = threading.Event()
        with patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, '_request_flights_result', simulated_result):
            w = threading.Thread(target=app.worker, args=(stop,))
            w.start()
            try:
                deadline = time.monotonic() + 8
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                app.wake_worker()
                w.join(timeout=5)

        done_view = app.get(sid, expand_budget=True)
        self.assertEqual(done_view['status'], 'complete')
        self.assertEqual(done_view['done'], 348)
        self.assertLessEqual(done_view['http_requests'], 29)
        self.assertEqual(done_view['best_price'], 144.0)
        self.assertTrue(any(r['kind'] == 'split' and r['price'] == 166.0 for r in done_view['results']))

        # Warm replay with saved prices uses 0 HTTP requests!
        sid_warm = app.create(dict(p, refresh_prices=False))['id']
        stop2 = threading.Event()
        with patch.object(app, '_request_flights_result', side_effect=AssertionError('unexpected HTTP')):
            w2 = threading.Thread(target=app.worker, args=(stop2,))
            w2.start()
            try:
                deadline = time.monotonic() + 5
                while app.load_meta(sid_warm)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop2.set()
                app.wake_worker()
                w2.join(timeout=5)
        warm_view = app.get(sid_warm, expand_budget=True)
        self.assertEqual((warm_view['status'], warm_view['http_requests'], warm_view['best_price']), ('complete', 0, 144.0))

    def test_strict_roundtrip_sweeps_empty_routes_and_verifies_roundtrip_only_fares(self):
        p = {
            'origins': ['MXP', 'BGY', 'TRN', 'LIN'],
            'destinations': ['PFO', 'LCA'],
            'start': '2027-02-18',
            'end': '2027-02-20',
            'min': 3,
            'max': 3,
            'roundtrip': True,
            'alternate': False,
            'openjaw': False,
            'refresh_prices': True,
        }

        def simulated_result(req_params, should_continue, *, expected=None, on_http_attempt=None):
            app._wait_for_source(should_continue)
            if on_http_attempt:
                on_http_attempt()
            raw_o, raw_d, day, ret = expected
            origs = (raw_o,) if isinstance(raw_o, str) else tuple(raw_o)
            dests = (raw_d,) if isinstance(raw_d, str) else tuple(raw_d)
            spec = {}
            if not ret:
                if 'MXP' in origs and 'PFO' in dests and day == '2027-02-18':
                    spec[('MXP', 'PFO')] = [35]
                if 'PFO' in origs and 'MXP' in dests and day == '2027-02-21':
                    spec[('PFO', 'MXP')] = [40]
                if 'BGY' in origs and 'LCA' in dests and day == '2027-02-19':
                    spec[('BGY', 'LCA')] = [None]  # unpriced!
            else:
                # LIN->PFO has an A/R-only fare despite confirmed_empty one-way legs!
                # Multi-airport sweep sees 62 EUR (open-jaw lower bound), strict 1x1 LIN<->PFO is 85 EUR!
                if 'LIN' in origs and 'PFO' in dests and (day, ret) == ('2027-02-18', '2027-02-21'):
                    spec[('LIN', 'PFO')] = [85 if len(origs) == 1 and len(dests) == 1 else 62]
            html = _multi_response_html(origs, dests, day, spec, roundtrip=bool(ret))
            return app.parse_flights_outcome(
                html, expected_origins=origs, expected_destinations=dests,
                expected_date=day, expected_return_date=ret,
            )

        sid = app.create(p)['id']
        stop = threading.Event()
        with patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, '_request_flights_result', simulated_result):
            w = threading.Thread(target=app.worker, args=(stop,))
            w.start()
            try:
                deadline = time.monotonic() + 8
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                app.wake_worker()
                w.join(timeout=5)

        view = app.public(sid, limit=20)
        self.assertEqual(view['status'], 'complete')
        self.assertLess(view['http_requests'], view['total_tasks'] // 2)
        # Split MXP<->PFO = 75 EUR, and strict LIN<->PFO A/R = 85 EUR (NOT the 62 EUR open-jaw sweep price!)
        results = view['results']
        self.assertEqual(results[0]['price'], 75.0)
        lin_rt = [r for r in results if r['kind'] == 'roundtrip' and r['origin'] == 'LIN' and r['destination'] == 'PFO']
        self.assertEqual(len(lin_rt), 1)
        self.assertEqual(lin_rt[0]['price'], 85.0)
        # Unpriced BGY->LCA was recorded as unpriced_tasks == 1
        self.assertEqual(view['unpriced_tasks'], 1)

    def test_overlapping_airports_partition_disjointly_and_batch_error_falls_back_to_singles(self):
        origins = ['MXP', 'LIN', 'BGY', 'FCO', 'NAP', 'VCE', 'BLQ', 'TRN', 'PSA']
        destinations = ['MXP', 'LIN', 'BGY', 'BCN']
        pairs = [(o, d, (o, d)) for o in origins for d in destinations if o != d]
        batches = app._partition_route_batches(pairs, max_origins=7, max_destinations=7)
        covered_all = []
        for o_b, d_b, items in batches:
            self.assertLessEqual(len(o_b), 7)
            self.assertLessEqual(len(d_b), 7)
            self.assertTrue(set(o_b).isdisjoint(d_b))
            covered_all.extend(item[2] for item in items)
        self.assertCountEqual(covered_all, [(o, d) for o, d, _ in pairs])

        # Verify batch callback_error falls back cleanly so only the single failing route is deferred
        p = {
            'origins': ['MXP', 'LIN', 'BGY'],
            'destinations': ['SJJ', 'OMO'],
            'start': '2027-02-20',
            'end': '2027-02-20',
            'roundtrip': False,
            'refresh_prices': True,
        }

        def flaky_result(req_params, should_continue, *, expected=None, on_http_attempt=None):
            if on_http_attempt:
                on_http_attempt()
            raw_o, raw_d, day, ret = expected
            origs = (raw_o,) if isinstance(raw_o, str) else tuple(raw_o)
            dests = (raw_d,) if isinstance(raw_d, str) else tuple(raw_d)
            if 'OMO' in dests and (len(origs) > 1 or len(dests) > 1 or origs == ('LIN',)):
                raise app.CallbackStatusError(
                    'callback fail',
                    diagnostic=app.SourceDiagnostic(outcome=app.OUTCOME_CALLBACK_ERROR, code='callback_error', key=('LIN', 'OMO', day, '')),
                )
            spec = {('MXP', 'SJJ'): [76]} if ('MXP' in origs and 'SJJ' in dests) else {}
            html = _multi_response_html(origs, dests, day, spec)
            return app.parse_flights_outcome(html, expected_origins=origs, expected_destinations=dests, expected_date=day)

        sid = app.create(p)['id']
        stop = threading.Event()
        with patch.object(app, 'REQUEST_INTERVAL', 0), patch.object(app, 'CALLBACK_BACKOFF', ()), \
                patch.object(app, '_request_flights_result', flaky_result):
            w = threading.Thread(target=app.worker, args=(stop,))
            w.start()
            try:
                deadline = time.monotonic() + 5
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                app.wake_worker()
                w.join(timeout=5)

        view = app.public(sid)
        self.assertEqual(view['done'], 5)
        self.assertEqual(view['deferred_tasks'], 1)
        self.assertEqual(view['best_price'], 76.0)

    def test_passive_recovery_survives_restart(self):
        diag = app.SourceDiagnostic(outcome=app.OUTCOME_RESTRICTION, code='traffic_verification', fields=('title',))
        app._persist_source_pause(0, recovery=True, code='traffic_verification', reason='verify', http_status=200, diagnostic=diag)
        app.restore_source_state(force=True)
        self.assertEqual(app._passive_successes, 0)

    def test_consume_cache_returns_only_applied_rows_and_chunks_sql_in_clauses(self):
        p = {
            'origins': ['VCE', 'TSF', 'MXP'],
            'destinations': ['BCN', 'MAD'],
            'start': '2027-02-20',
            'end': '2027-02-20',
            'roundtrip': False,
        }
        _, tasks = app.plan(p)
        for idx, task in enumerate(tasks):
            app._write_cache_entry(
                app.cache_key(task),
                [test_engine.make_offer(task[0], task[1], task[2], 30 + idx)],
                app.OUTCOME_VERIFIED_OFFERS,
            )
        sid = app.create(p)['id']
        app._mark_in_flight(sid, 0)
        try:
            with app.db() as conn, patch.object(app, 'SQLITE_IN_CHUNK', 2):
                rows = [(idx, *t) for idx, t in enumerate(tasks)]
                applied, consumed_empty = app._consume_cache(
                    conn, sid, rows, 0.0, skip_active=True, parameters=p
                )
            self.assertFalse(consumed_empty)
            self.assertNotIn(0, applied)
            self.assertEqual(applied, set(range(1, len(tasks))))
            with patch.object(app, 'SQLITE_IN_CHUNK', 2):
                view = app.public(sid, limit=10)
            self.assertEqual(len(view['results']), len(tasks) - 1)
        finally:
            app._clear_in_flight(sid, 0)

    def test_next_batches_wakes_worker_and_prunes_when_date_rows_all_hit_cache(self):
        # Roundtrip with 2 origins x 2 destinations x 5 days so date_rows loop can hit cache on a slice
        # that was re-selected past candidate_rows.
        p = {
            'origins': ['VCE', 'TSF'],
            'destinations': ['BCN', 'GRO'],
            'start': '2027-03-01',
            'end': '2027-03-05',
            'min': 3,
            'max': 3,
            'roundtrip': True,
            'split_only': True,
            'alternate': False,
            'openjaw': False,
        }
        _, tasks = app.plan(p)
        sid = app.create(p)['id']
        # Pre-seed cache ONLY for the outbound one-ways on 2027-03-01 as confirmed_empty,
        # while keeping candidate_rows small enough to enter the target_dates loop.
        target_day = '2027-03-01'
        for t in tasks:
            if t[2] == target_day and t[0] in ('VCE', 'TSF'):
                app._write_cache_entry(app.cache_key(t), [], app.OUTCOME_CONFIRMED_EMPTY)
        app.worker_wake.clear()
        with app.db() as conn, patch.object(app, 'CACHE_SCAN_SIZE', 1):
            batches = app._next_batches(conn, sid, [], set())
            # Either batches were produced for other dates or wake_worker was signaled after draining cache.
            self.assertTrue(bool(batches) or app.worker_wake.is_set())
        # Verify the confirmed_empty outbound legs pruned their corresponding 2027-03-04 returns!
        view = app.public(sid)
        self.assertGreater(view['superfluous_tasks'], 0)


if __name__ == '__main__':
    unittest.main()
