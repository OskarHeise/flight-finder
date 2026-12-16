"""Regression tests for live views, recovery, local data and queue admission."""
import asyncio
import datetime as dt
import gzip
import itertools
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException, Request

import app
from test_engine import REF_TODAY, make_offer
from test_performance import _flight_html


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        Path('.runtime').mkdir(exist_ok=True)
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir='.runtime'))
        self.enterContext(patch.object(app, 'DB', Path(tmp) / 'test.sqlite3'))
        self.enterContext(patch.object(app, 'current_date', return_value=REF_TODAY))
        self.enterContext(patch.object(app, 'last_call', None))
        self.enterContext(patch.object(app, '_passive_successes', None))
        self.enterContext(patch.object(app, 'REQUEST_INTERVAL', 0))
        self.enterContext(patch.object(app, '_resume_anchors', {}))
        self.enterContext(patch.object(app, '_callback_recovery', {}))
        for key in ('_source_state_db_key', 'source_pause_until', 'source_recovery_until', 'source_pause_code',
                    'source_pause_reason', 'source_pause_http_status', 'source_pause_retry_after',
                    'source_pause_source', 'source_pause_updated_at'):
            self.enterContext(patch.object(app, key, 0.0 if key.endswith(('_until', '_at')) else None))
        self.enterContext(patch.object(app, '_launch_history', app.deque()))
        app.clear_result_cache()
        self.addCleanup(app.clear_result_cache)
        self.addCleanup(app._reset_http_client)
        self.p = dict(origins=['VCE'], destinations=['BCN'], roundtrip=False,
                      start='2026-06-14', end='2026-06-14')
        self.task = ('VCE', 'BCN', self.p['start'], '')
        self.offer = make_offer(*self.task[:3], 79.90)

    def test_exact_cost_for_overlapping_routes_without_task_allocation(self):
        for overlap, stay, length, split in itertools.product(range(4), (1, 3), (1, 2, 8), (False, True)):
            end = dt.date.fromisoformat(self.p['start']) + dt.timedelta(days=length - 1)
            p = dict(self.p, origins=['VCE', 'TSF', 'MXP', 'VCE'],
                     destinations=['BCN', 'VCE', 'TSF', 'MXP'][:overlap + 1], end=end.isoformat(),
                     refresh_prices=True, roundtrip=True, split_only=split, min=stay, max=6)
            _, tasks = app.plan(p)
            with patch.object(app, '_ordered_tasks', side_effect=AssertionError('unexpected allocation')):
                cost = app.estimate(p)
            self.assertEqual(len(set(tasks)), cost['tasks'])
            self.assertEqual(cost['tasks'], cost['network_tasks'])
            if not split:
                self.assertEqual(cost['fast_tasks'], sum(not t[3] for t in tasks))

    def test_invalid_flags_dates_and_labels_do_not_create_jobs(self):
        for invalid in [dict(split_only='False'), dict(openjaw=1), dict(alternate=[]),
                        dict(route_labels={'origins': ['Venezia']}),
                        dict(start='9999-12-31', end='9999-12-31', roundtrip=True, min=1, max=3)]:
            with self.assertRaises(HTTPException) as exc:
                app.create(dict(self.p, **invalid))
            self.assertEqual(exc.exception.status_code, 400)
        self.assertEqual(app.history(), [])

    def test_concurrent_retry_creates_one_search_and_rejects_reuse_for_a_different_trip(self):
        key = str(uuid.uuid4())
        barrier = threading.Barrier(6)

        def create(_):
            barrier.wait(timeout=5)
            return app.create(dict(self.p, refresh_prices=True), request_id=key)

        with ThreadPoolExecutor(6) as pool:
            jobs = list(pool.map(create, range(6)))
        self.assertEqual({j['id'] for j in jobs}, {uuid.UUID(key).hex})
        self.assertEqual(len(app.history()), 1)
        app._complete_task(jobs[0]['id'], 0, [self.offer], False)
        replay = app.create(dict(self.p, refresh_prices=True), request_id=key)
        self.assertEqual(replay['status'], 'complete')
        self.assertNotIn('previous_search_id', replay['parameters'])
        for request_id, status in [(key, 409), ('bad', 400)]:
            with self.assertRaises(HTTPException) as exc:
                app.create(dict(self.p, destinations=['LHR']), request_id=request_id)
            self.assertEqual(exc.exception.status_code, status)
        self.assertEqual(len(app.history()), 1)

    def test_only_new_offers_invalidate_a_snapshot(self):
        job = app.create(dict(self.p, end='2026-06-16'))
        sid = job['id']
        with patch.object(app, 'build_result_index', wraps=app.build_result_index) as build:
            app._complete_task(sid, 1, [], False, outcome=app.OUTCOME_UNPRICED_FLIGHTS)
            view = app.get(sid, known_offers=job['offers_revision'])
            self.assertIsNone(view['results'])
            self.assertEqual((view['unpriced_tasks'], view['pending_tasks']), (1, 2))
            self.assertEqual(build.call_count, 0)
            app._complete_task(sid, 0, [self.offer], False)
            view = app.get(sid, known_offers=job['offers_revision'])
            self.assertEqual(view['results'][0]['price'], 79.90)
            app.action(sid, 'cancel')
            app.action(sid, 'resume')
            app._complete_task(sid, 2, [], False, outcome=app.OUTCOME_CONFIRMED_EMPTY)
            done = app.get(sid, known_offers=view['offers_revision'])
            self.assertIsNone(done['results'])
            self.assertEqual((done['status'], done['best_price']), ('complete', 79.90))
            self.assertEqual(build.call_count, 1)

    def test_concurrent_cold_readers_share_one_snapshot(self):
        sid = app.create(self.p)['id']
        app._complete_task(sid, 0, [self.offer], False)
        app.clear_result_cache()
        barrier = threading.Barrier(8)

        def read(_):
            barrier.wait(timeout=5)
            return app.get(sid)['best_price']

        with patch.object(app, 'build_result_index', wraps=app.build_result_index) as build:
            with ThreadPoolExecutor(8) as pool:
                self.assertEqual(list(pool.map(read, range(8))), [79.90] * 8)
            self.assertEqual(build.call_count, 1)

    def test_definitive_result_replaces_provisional_price_even_when_empty(self):
        for verified in ([], [self.offer]):
            sid = app.create(self.p)['id']
            app._defer_task(sid, 0, self.task, outcome=app.OUTCOME_PARTIAL_READABLE,
                            diagnostic=None, offers=[dict(self.offer, price=15)])
            provisional = app.get(sid)
            self.assertTrue(provisional['partial_results'])
            self.assertEqual(provisional['best_price'], 15)
            app.action(sid, 'resume')
            app._complete_task(sid, 0, verified, False, outcome=(
                app.OUTCOME_VERIFIED_OFFERS if verified else app.OUTCOME_CONFIRMED_EMPTY))
            done = app.get(sid, known_offers=provisional['offers_revision'])
            self.assertEqual(len(done['results']), len(verified))
            self.assertEqual(done['best_price'], 79.90 if verified else None)
            self.assertFalse(done['partial_results'])

    def test_filters_do_not_mutate_budget_and_duration_uses_timezones(self):
        p = dict(self.p, destinations=['LHR'], max_price='50')
        offer = make_offer('VCE', 'LHR', self.p['start'], 85, dep_time=(8, 30), arr_time=(9, 50))
        sid = app.create(p)['id']
        app._complete_task(sid, 0, [offer], False)
        self.assertEqual(app.get(sid)['results'], [])
        view = app.get(sid, direct=True, expand_budget=True)
        self.assertEqual(view['results'][0]['duration_minutes'], 140)
        self.assertEqual(view['parameters']['max_price'], 50)
        self.assertIsNone(app.get(sid, direct=True)['best_price'])
        next_sid = app.create(dict(p, refresh_prices=True, previous_search_id=sid))['id']
        app._complete_task(next_sid, 0, [dict(offer, price=45)], False)
        self.assertIsNone(app.get(next_sid)['previous_best_price'])
        self.assertEqual(app.get(next_sid, expand_budget=True)['previous_best_price'], 85)

    def test_long_poll_no_lost_commit_and_no_leaked_listeners(self):
        job = app.create(self.p)
        sid = job['id']

        async def run():
            async def waiting():
                return await app.search_view(sid, since=job['revision'], known_offers=0)

            async def subscribe():
                started = threading.Event()
                original = app._unchanged

                def check(*args):
                    unchanged = original(*args)
                    started.set()
                    return unchanged

                with patch.object(app, '_unchanged', check):
                    waiter = asyncio.create_task(waiting())
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertIn(sid, app._view_listeners)
                return waiter

            first = await subscribe()
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertNotIn(sid, app._view_listeners)
            second = await subscribe()
            await asyncio.to_thread(app.action, sid, 'cancel')
            cancelled = await asyncio.wait_for(second, 2)
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertIsNone(cancelled['results'])
            self.assertNotIn(sid, app._view_listeners)
            immediate = await asyncio.wait_for(waiting(), 2)
            self.assertEqual(immediate['revision'], cancelled['revision'])
            self.assertEqual(immediate['status'], 'cancelled')

        asyncio.run(run())

    def test_bad_cache_is_a_miss_instead_of_wrong_price_or_false_empty(self):
        for raw in ['bad json', '{}', 'null', '[]', '[false]']:
            self.assertIsNone(app._decode_cache(raw, app.OUTCOME_VERIFIED_OFFERS, self.task))
        for invalid in [dict(price=v) for v in (0, -20, True, 10.001, float('nan'), float('inf'))] + [
                dict(segments=[]), dict(segments=[None]), dict(segments=[{}]), dict(stops=1.5),
                dict(airlines=[{}]), dict(found_at=[]), dict(url=None), dict(date='2026-07-14'),
                dict(kind='roundtrip'), dict(segments=make_offer('LHR', 'NCE', self.task[2], 8)['segments'])]:
            with self.subTest(invalid=invalid):
                raw = json.dumps([dict(self.offer, **invalid)])
                self.assertIsNone(app._decode_cache(raw, app.OUTCOME_VERIFIED_OFFERS, self.task))
        raw = json.dumps([self.offer])
        self.assertIsNone(app._decode_cache(raw, app.OUTCOME_CONFIRMED_EMPTY, self.task))
        self.assertEqual(app._decode_cache(raw, None, self.task), ([self.offer], app.OUTCOME_VERIFIED_OFFERS))

    def test_pause_still_delivers_cached_fares_beyond_first_network_batch(self):
        p = dict(self.p, end='2026-11-30')
        _, tasks = app.plan(p)
        last = tasks[-1]
        app._write_cache_entry(app.cache_key(last), [make_offer(*last[:3], 51)], app.OUTCOME_VERIFIED_OFFERS)
        app._persist_source_pause(30, recovery=False, code='http_503', reason='maintenance')
        sid = app.create(p)['id']
        stop = threading.Event()
        with patch.object(app, 'query', side_effect=AssertionError('unexpected network')) as query:
            worker = threading.Thread(target=app.worker, args=(stop,))
            worker.start()
            try:
                deadline = time.monotonic() + 4
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(.01)
                job = app.get(sid)
                self.assertEqual((job['status'], job['cached'], job['best_price']), ('blocked', 1, 51))
                query.assert_not_called()
            finally:
                stop.set()
                app.wake_worker()
                worker.join(3)
                self.assertFalse(worker.is_alive())

    def test_transient_error_retries_once_and_completes_only_one_task(self):
        response = SimpleNamespace(status_code=200, text=_flight_html(*self.task[:3], [55]))
        for first in (TimeoutError(), ConnectionError(), SimpleNamespace(status_code=502, text='')):
            with patch.object(app, 'Client') as client:
                client.return_value.get.side_effect = [first, response]
                sid = app.create(dict(self.p, refresh_prices=True))['id']
                app.run_task(sid, 0, self.task)
                job = app.get(sid)
                self.assertEqual((job['best_price'], job['http_requests'], job['done']), (55, 2, 1))
                self.assertEqual(client.return_value.get.call_count, 2)

    def test_persistent_network_failure_is_resumable_and_never_cached_as_empty(self):
        sid = app.create(self.p)['id']
        with patch.object(app, 'Client') as client:
            client.return_value.get.side_effect = TimeoutError('internal exception detail')
            app.run_task(sid, 0, self.task)
            job = app.get(sid)
            self.assertEqual((job['status'], job['http_requests'], job['pending_tasks']), ('blocked', 2, 1))
            self.assertEqual(job['block_code'], 'network_error')
            self.assertNotIn('internal exception detail', str(job))
            self.assertEqual(app.estimate(self.p)['cached'], 0)
            app.action(sid, 'resume')
            client.return_value.get.side_effect = None
            client.return_value.get.return_value = SimpleNamespace(
                status_code=200, text=_flight_html(*self.task[:3], [34]))
            app.run_task(sid, 0, self.task)
            job = app.get(sid)
            self.assertEqual((job['status'], job['http_requests'], job['best_price']), ('complete', 3, 34))

    def test_cache_shortcut_only_fills_unstarted_tasks(self):
        p = dict(self.p, end='2026-06-18', refresh_prices=True)
        _, tasks = app.plan(p)
        for task in tasks:
            app._write_cache_entry(app.cache_key(task), [make_offer(*task[:3], 70)], app.OUTCOME_VERIFIED_OFFERS)
        sid = app.create(p)['id']
        app._complete_task(sid, 0, [make_offer(*tasks[0][:3], 55)], False)
        app._mark_in_flight(sid, 1)
        try:
            self.assertEqual(app.reusable(sid)['count'], 3)
            job = app.use_saved_prices(sid)
            self.assertEqual((job['done'], job['cached'], job['best_price']), (4, 3, 55))
            self.assertEqual(app.use_saved_prices(sid)['done'], 4)
            self.assertEqual(app.reusable(sid)['count'], 0)
            app._complete_task(sid, 1, [make_offer(*tasks[1][:3], 30)], False)
            self.assertEqual(app.get(sid)['best_price'], 30)
            self.assertEqual(len(app.history()), 1)
        finally:
            app._clear_in_flight(sid, 1)

    def test_recovery_accelerates_only_after_verified_responses(self):
        app.restore_source_state()
        diagnostic = app.SourceDiagnostic(outcome=app.OUTCOME_RESTRICTION, code='traffic_verification', fields=('title',))
        app._persist_source_pause(0, recovery=True, code=diagnostic.code, reason='test', http_status=200,
                                  diagnostic=diagnostic)
        with patch.object(app, 'REQUEST_INTERVAL', .55), patch.object(app, 'Client') as client, \
                patch.object(app, '_wait_for_source', side_effect=lambda _: time.monotonic()):
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text=_flight_html(*self.task[:3], [55]))
            for n in range(49):
                expected = 4 if n < 6 else 2 if n < 18 else 1 if n < 48 else .55
                self.assertEqual(app._launch_interval(time.monotonic(), n, n), expected)
                app._request_flights_result({}, None, expected=self.task)
            self.assertEqual(app._launch_interval(time.monotonic(), 170, 300), .55 * 3.5)
            app._persist_source_pause(60, recovery=True, code='rate_limit_429', reason='test', http_status=429)
            self.assertEqual(app._launch_interval(time.monotonic(), 0, 0), 4)

    def test_passive_verification_waits_and_retries_only_once(self):
        challenge = SimpleNamespace(status_code=200, text='<title>Verifying...</title>')
        for succeeds in (True, False):
            with self.subTest(succeeds=succeeds), patch.object(app, 'Client') as client, \
                    patch.object(app, 'VERIFICATION_PAUSE', .15), patch.object(app, 'RECOVERY_INTERVAL', .01):
                sid = app.create(dict(self.p, refresh_prices=True))['id']
                calls = []

                def respond(*args, **kwargs):
                    calls.append(time.monotonic())
                    if len(calls) == 1 or not succeeds:
                        return challenge
                    return SimpleNamespace(status_code=200, text=_flight_html(*self.task[:3], [48]))

                client.return_value.get.side_effect = respond
                stop = threading.Event()
                thread = threading.Thread(target=app.worker, args=(stop,))
                thread.start()
                try:
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        job = app.get(sid)
                        if job['http_requests'] >= 2 and not job['in_flight']:
                            break
                        time.sleep(.01)
                    self.assertEqual(len(calls), 2)
                    self.assertGreaterEqual(calls[1] - calls[0], .15)
                    self.assertEqual(job['status'], 'complete' if succeeds else 'blocked')
                    self.assertEqual(job['best_price'], 48 if succeeds else None)
                finally:
                    stop.set()
                    app.wake_worker()
                    thread.join(3)

    def test_verification_with_retry_after_requires_manual_resume(self):
        sid = app.create(self.p)['id']
        with patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(
                status_code=200, text='<title>Verifying...</title>', headers={'Retry-After': '120'})
            app.run_task(sid, 0, self.task)
            job = app.get(sid)
            self.assertEqual(job['status'], 'blocked')
            self.assertGreater(job['source_wait_seconds'], 110)
            self.assertEqual(client.return_value.get.call_count, 1)

    def test_retry_after_on_gateway_failure_wins_over_automatic_retry(self):
        sid = app.create(self.p)['id']
        with patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(
                status_code=502, text='', headers={'Retry-After': '60'})
            app.run_task(sid, 0, self.task)
            job = app.get(sid)
            self.assertEqual(job['status'], 'blocked')
            self.assertEqual(job['source_wait_source'], 'provider_retry_after')
            self.assertGreater(job['source_wait_seconds'], 50)
            self.assertEqual(client.return_value.get.call_count, 1)

    def test_v2_upgrade_preserves_fares_and_search_progress(self):
        conn = sqlite3.connect(app.DB, isolation_level=None)
        try:
            app._create_tables(conn)
            conn.execute('PRAGMA user_version=2')
            conn.execute('''INSERT INTO searches(id, parameters_json, status, total_tasks, done, started_at, revision)
                            VALUES ('legacy', ?, 'complete', 1, 1, ?, 19)''', (json.dumps(self.p), time.time()))
            conn.execute('''INSERT INTO search_tasks(search_id, task_index, origin, destination, dep_date, ret_date, status)
                            VALUES ('legacy', 0, ?, ?, ?, ?, 'done')''', self.task)
            app._insert_offers(conn, 'legacy', [self.offer], task_index=0)
        finally:
            conn.close()
        job = app.get('legacy')
        self.assertEqual((job['offers_revision'], job['revision'], job['best_price']), (0, 19, 79.90))
        with app.db() as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], app.SCHEMA_VERSION)
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_compressed_catalog_is_reusable_and_revalidates(self):
        def request(encoding, etag=b''):
            return Request({'type': 'http', 'headers': [(b'accept-encoding', encoding), (b'if-none-match', etag)]})

        for handler in (app.airport_catalog, app.basemap):
            plain = handler(request(b'br, gzip;q=0'))
            zipped = handler(request(b'gzip, br'))
            self.assertEqual(plain.headers['content-encoding'], 'identity')
            self.assertEqual(zipped.headers['content-encoding'], 'gzip')
            self.assertEqual(gzip.decompress(zipped.body), plain.body)
            self.assertIs(zipped.body, handler(request(b'gzip')).body)
            unchanged = handler(request(b'gzip', zipped.headers['etag'].encode('ascii')))
            self.assertEqual((unchanged.status_code, unchanged.body), (304, b''))

    def test_worker_supervisor_reopens_pending_queue_after_sqlite_error(self):
        sid = app.create(self.p)['id']
        stop = threading.Event()
        real_worker = app.worker
        fault = threading.Event()

        def flaky_worker(event):
            if not fault.is_set():
                fault.set()
                raise sqlite3.OperationalError('simulated restart')
            real_worker(event)

        with patch.object(app, 'worker', flaky_worker), patch.object(app, 'query', return_value=([self.offer], False)), \
                self.assertLogs(app.logger, 'ERROR'):
            thread = threading.Thread(target=app._supervise_worker, args=(stop,))
            thread.start()
            try:
                self.assertTrue(app._worker_failed.wait(2))
                self.assertEqual(app.health().status_code, 503)
                deadline = time.monotonic() + 5
                while app.load_meta(sid)['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(app.get(sid)['best_price'], 79.90)
                self.assertTrue(app.health()['ok'])
            finally:
                stop.set()
                app.wake_worker()
                thread.join(3)
                self.assertFalse(thread.is_alive())

    def test_missing_previous_search_id_does_not_404_completed_search(self):
        first = app.create(dict(self.p, refresh_prices=True))['id']
        app._complete_task(first, 0, [self.offer], False)
        second = app.create(dict(self.p, refresh_prices=True, previous_search_id=first))['id']
        app._complete_task(second, 0, [dict(self.offer, price=65.0)], False)
        self.assertEqual(app.get(second)['previous_best_price'], 79.90)
        with app.write_lock, app.db() as conn, app._tx(conn):
            conn.execute('DELETE FROM searches WHERE id = ?', (first,))
        view = app.get(second)
        self.assertEqual(view['status'], 'complete')
        self.assertEqual(view['best_price'], 65.0)
        self.assertIsNone(view['previous_best_price'])

    def test_search_view_rejects_invalid_page_before_long_poll(self):
        job = app.create(self.p)
        sid = job['id']

        async def run():
            t0 = time.monotonic()
            with self.assertRaises(HTTPException) as exc:
                await app.search_view(sid, page=0, since=job['revision'])
            self.assertEqual(exc.exception.status_code, 400)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertNotIn(sid, app._view_listeners)

        asyncio.run(run())

    def test_incomplete_page_pause_clears_stale_retry_after_and_status(self):
        app._persist_source_pause(
            0, recovery=False, code='rate_limit_429', reason='limit',
            http_status=429, retry_after=120.0, pause_source='provider_retry_after',
        )
        sid = app.create(self.p)['id']
        with patch.object(app, 'INCOMPLETE_PAGE_PAUSE', 5.0), patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(status_code=200, text='<title>Google Flights</title>')
            # Abort before second attempt so we inspect the pause state right after first incomplete page.
            with self.assertRaises(app.TaskAborted):
                app._request_flights_result({}, lambda: client.return_value.get.call_count == 0, expected=self.task)
        pause = app._current_source_pause()
        self.assertEqual(pause['code'], 'incomplete_page')
        self.assertEqual(pause['http_status'], 200)
        self.assertIsNone(pause['retry_after'])
        self.assertGreater(pause['remaining'], 0)
        self.assertGreater(pause['updated_at'], 0)

    def test_case_insensitive_retry_after_and_regional_consent_host(self):
        sid_ra = app.create(self.p)['id']
        with patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(
                status_code=429, text='', headers={'RETRY-AFTER': '95'},
            )
            app.run_task(sid_ra, 0, self.task)
        view_ra = app.get(sid_ra)
        self.assertEqual(view_ra['status'], 'blocked')
        self.assertEqual(view_ra['source_wait_source'], 'provider_retry_after')
        self.assertGreaterEqual(view_ra['source_wait_seconds'], 90)

        sid_consent = app.create(self.p)['id']
        with patch.object(app, 'source_pause_until', 0.0), patch.object(app, 'Client') as client:
            client.return_value.get.return_value = SimpleNamespace(
                status_code=200, url='https://consent.google.it/ml?continue=https://www.google.com/travel/flights',
                text='<title>Google Flights</title>',
            )
            app.run_task(sid_consent, 0, self.task)
        view_c = app.get(sid_consent)
        self.assertEqual((view_c['status'], view_c['block_code']), ('blocked', 'consent_required'))

    def test_security_and_cache_headers_over_asgi(self):
        async def fetch(path: str) -> tuple[int, dict[str, str], bytes]:
            status = 0
            resp_headers: dict[str, str] = {}
            chunks: list[bytes] = []

            sent_request = False
            disconnect = asyncio.Event()

            async def receive():
                nonlocal sent_request
                if not sent_request:
                    sent_request = True
                    return {'type': 'http.request', 'body': b'', 'more_body': False}
                await disconnect.wait()
                return {'type': 'http.disconnect'}

            async def send(message):
                nonlocal status
                if message['type'] == 'http.response.start':
                    status = message['status']
                    resp_headers.update({k.decode('latin1').lower(): v.decode('latin1') for k, v in message['headers']})
                elif message['type'] == 'http.response.body':
                    chunks.append(message.get('body', b''))

            scope = {
                'type': 'http',
                'asgi': {'version': '3.0'},
                'http_version': '1.1',
                'method': 'GET',
                'scheme': 'http',
                'path': path,
                'raw_path': path.encode('ascii'),
                'query_string': b'',
                'headers': [(b'host', b'127.0.0.1:8010')],
                'client': ('127.0.0.1', 12345),
                'server': ('127.0.0.1', 8010),
            }
            await app.app(scope, receive, send)
            return status, resp_headers, b''.join(chunks)

        async def run():
            for path in ('/', '/api/health', '/api/airports', '/static/style.css', '/static/world.json'):
                status, headers, body = await fetch(path)
                self.assertEqual(status, 200, f'Unexpected status for {path}')
                self.assertEqual(headers.get('x-content-type-options'), 'nosniff')
                self.assertEqual(headers.get('x-frame-options'), 'DENY')
                self.assertEqual(headers.get('referrer-policy'), 'no-referrer')
                self.assertIn('camera=()', headers.get('permissions-policy', ''))
                if path == '/':
                    self.assertIn("default-src 'self'", headers.get('content-security-policy', ''))
                    self.assertIn("worker-src 'self'", headers.get('content-security-policy', ''))
                elif path == '/api/health':
                    self.assertEqual(headers.get('cache-control'), 'no-store')
                    data = json.loads(body)
                    self.assertIn(app._FAST_FLIGHTS_VERSION, data['source'])
                elif path in ('/api/airports', '/static/world.json'):
                    self.assertEqual(headers.get('cache-control'), 'public, max-age=3600')
                elif path == '/static/style.css':
                    self.assertEqual(headers.get('cache-control'), 'no-cache')

        asyncio.run(run())

    def test_airports_error_sanitized_and_missing_catalog_returns_404(self):
        missing = app.DB.parent / 'missing-airports.json'
        with patch.object(app, 'AIRPORTS_PATH', missing), \
                patch.object(app.urllib.request, 'build_opener', side_effect=RuntimeError('secret-upstream-dns')), \
                self.assertLogs(app.logger, 'WARNING'):
            with self.assertRaises(HTTPException) as exc:
                app.airports()
            self.assertEqual(exc.exception.status_code, 503)
            self.assertNotIn('secret-upstream-dns', exc.exception.detail)

        req = Request({'type': 'http', 'headers': []})
        with self.assertRaises(HTTPException) as exc:
            app._catalog_response(req, missing)
        self.assertEqual(exc.exception.status_code, 404)

    def test_read_db_closes_unhealthy_connection_and_tx_preserves_error(self):
        closed = []

        class BrokenConn:
            in_transaction = False

            def rollback(self):
                raise sqlite3.OperationalError('broken reader')

            def close(self):
                closed.append(True)

            def execute(self, *args, **kwargs):
                return self

        old_reader_db = app._reader_db
        try:
            app._reader_db = app.DB
            app._idle_readers.clear()
            with patch.object(app, '_connect', return_value=BrokenConn()):
                with app.read_db():
                    pass
            self.assertEqual(closed, [True])
            self.assertEqual(app._idle_readers, [])
        finally:
            app._reader_db = old_reader_db
            app._idle_readers.clear()

        with app.db() as conn:
            with self.assertRaisesRegex(RuntimeError, 'original-failure'):
                with app._tx(conn):
                    conn.execute('ROLLBACK')
                    raise RuntimeError('original-failure')

    def test_unexpected_task_error_is_sanitized_and_logged(self):
        sid = app.create(self.p)['id']
        with patch.object(app, 'query', side_effect=RuntimeError('secret-internal-path')), \
                self.assertLogs(app.logger, 'ERROR'):
            app.run_task(sid, 0, self.task)
        view = app.public(sid)
        self.assertEqual(view['status'], 'blocked')
        self.assertNotIn('secret-internal-path', view['error'] or '')

    def test_lifespan_shutdown_wakes_long_poll_and_resets_client(self):
        sid = app.create(self.p)['id']

        async def run():
            loop = asyncio.get_running_loop()
            ev = asyncio.Event()
            with app._view_lock:
                app._view_listeners[sid].add((loop, ev))
            app._shared_client = object()
            app._shared_client_factory = app.Client
            try:
                async with app.lifespan(app.app):
                    self.assertFalse(ev.is_set())
                self.assertTrue(ev.is_set())
                self.assertIsNone(app._shared_client)
            finally:
                with app._view_lock:
                    app._view_listeners.pop(sid, None)

        asyncio.run(run())

    def test_worker_cleans_stale_anchors_without_removing_running_resume_anchor(self):
        cancelled = app.create(self.p)['id']
        app.action(cancelled, 'cancel')
        app._resume_anchors[cancelled] = (time.time() - 10, 0)

        resumed = app.create(self.p)['id']
        app.action(resumed, 'cancel')
        app.action(resumed, 'resume')
        self.assertIn(resumed, app._resume_anchors)

        stop = threading.Event()
        entered = threading.Event()
        release = threading.Event()

        def hold_query(task):
            entered.set()
            release.wait(timeout=3)
            return [], False

        with patch.object(app, 'query', side_effect=hold_query):
            t = threading.Thread(target=app.worker, args=(stop,))
            t.start()
            try:
                self.assertTrue(entered.wait(timeout=3))
                self.assertNotIn(cancelled, app._resume_anchors)
                self.assertIn(resumed, app._resume_anchors)
            finally:
                release.set()
                stop.set()
                app.wake_worker()
                t.join(3)
                self.assertFalse(t.is_alive())
