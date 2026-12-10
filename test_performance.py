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
        fixture_html = (
            '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
            + Path('tests/fixtures/no-results.json').read_text(encoding='utf8')
            + ', sideChannel: {}});</script></html>'
        )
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

        def record_dispatch(pool, fn, sid, *args):
            order.append(sid)
            return submit(pool, fn, sid, *args)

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
        fixture_html = (
            '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
            + Path('tests/fixtures/no-results.json').read_text(encoding='utf8')
            + ', sideChannel: {}});</script></html>'
        )

        def fake_get(*args, **kwargs):
            timestamps.append(time.monotonic())
            return SimpleNamespace(status_code=200, text=fixture_html)

        tasks = [
            ('VCE', 'BCN', '2026-07-01', ''),
            ('VCE', 'MAD', '2026-07-01', ''),
            ('VCE', 'LIS', '2026-07-01', ''),
        ]
        with patch.object(app, 'REQUEST_INTERVAL', 0.12), patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = fake_get
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(app.query, tasks))

        timestamps.sort()
        self.assertEqual(len(timestamps), 3)
        self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.10)
        self.assertGreaterEqual(timestamps[2] - timestamps[1], 0.10)

    def test_incomplete_page_recovers_once_and_counts_only_the_valid_response(self):
        sid = app.create(dict(self.p, roundtrip=False))['id']
        task = app.load(sid)['tasks'][0]
        payload = Path('tests/fixtures/no-results.json').read_text(encoding='utf8')
        pages = iter(['<title>Google Flights</title>',
                      '<script class="ds:1">AF_initDataCallback({key:"ds:1",data:' + payload + '});</script>'])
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
                    patch.object(app, 'INCOMPLETE_PAGE_PAUSE', 0), patch.object(app, 'REQUEST_INTERVAL', 0), \
                    patch.object(app, 'Client') as client:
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
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text='<title>Verifying...</title>')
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


if __name__ == '__main__':
    unittest.main()
