"""Deterministic local benchmark on a simulated source (no Google requests, no real DB writes)."""
import datetime as dt
import json
import socket
import statistics
import sys
import threading
import time
import tracemalloc
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app
import test_engine

REF_TODAY = dt.date(2026, 6, 1)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, int(round((pct / 100.0) * len(sorted_values))) - 1))
    return sorted_values[idx]


def benchmark_search_queue(params: dict, label: str = 'Search queue') -> None:
    _, tasks = app.plan(params)
    template = json.loads((app.ROOT / 'tests/fixtures/no-results.json').read_text(encoding='utf8'))

    def simulated_result(req_params, should_continue, *, expected=None, on_http_attempt=None):
        app._wait_for_source(should_continue)
        if on_http_attempt:
            on_http_attempt()
        time.sleep(0.25)
        raw_o, raw_d, day, ret = expected
        origs = (raw_o,) if isinstance(raw_o, str) else tuple(raw_o)
        dests = (raw_d,) if isinstance(raw_d, str) else tuple(raw_d)
        data = json.loads(json.dumps(template))
        leg0 = [[[o, 0] for o in origs], [[d, 0] for d in dests]]
        leg1 = [[[d, 0] for d in dests], [[o, 0] for o in origs]]
        data[1] = [leg0, leg1] if ret else [leg0]
        html = '<script class="ds:1">AF_initDataCallback({key:"ds:1",data:' + json.dumps(data) + ',sideChannel:{}});</script>'
        return app.parse_flights_outcome(
            html,
            expected_origins=origs,
            expected_destinations=dests,
            expected_date=day,
            expected_return_date=ret,
        )

    for warm in (False, True):
        if warm:
            with app.db() as conn, app._tx(conn):
                for origin, dest, day, ret in tasks:
                    offer = test_engine.make_offer(origin, dest, day, 80, return_date=ret,
                                                   kind='roundtrip' if ret else 'oneway')
                    conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)',
                                 (app._task_cache_key((origin, dest, day, ret), params), time.time(), json.dumps([offer])))

        stop = threading.Event()
        with patch.object(app, 'REQUEST_INTERVAL', 0.04), patch.object(app, '_request_flights_result', simulated_result):
            worker = threading.Thread(target=app.worker, args=(stop,))
            worker.start()
            try:
                begin = time.perf_counter()
                sid = app.create(params)['id']
                while (meta := app.load_meta(sid))['status'] == 'running' and time.perf_counter() - begin < 30:
                    time.sleep(0.005)
                elapsed = time.perf_counter() - begin
                view = app.public(sid)
                assert meta['status'] == 'complete' and meta['done'] == len(tasks), meta
                assert meta['cached'] == (len(tasks) if warm else 0)
                if warm:
                    assert view['http_requests'] == 0, view
                else:
                    assert 0 < view['http_requests'] < len(tasks), view
                print(f'{label} ({len(tasks)} tasks, {meta["cached"]} cached, {view["superfluous_tasks"]} superfluous, '
                      f'{view["http_requests"]} HTTP, 250 ms simulated latency, 40 ms pacing): {elapsed:.3f} s')
            finally:
                stop.set()
                app.wake_worker()
                worker.join()


def benchmark_end_to_end() -> None:
    Path('.runtime').mkdir(exist_ok=True)
    bench_db = Path('.runtime') / f'benchmark-{app.uuid.uuid4().hex}.sqlite3'
    old_db = app.DB
    app.DB = bench_db
    app.clear_result_cache()

    try:
        with patch.object(app, 'current_date', return_value=REF_TODAY):
            # 1. Creation benchmark (default 7-day search & 7,996-task flexible search)
            start = REF_TODAY + dt.timedelta(days=14)
            default_p = {
                'origins': ['VCE', 'TSF'],
                'destinations': ['BCN'],
                'start': start.isoformat(),
                'end': (start + dt.timedelta(days=6)).isoformat(),
                'min': 3,
                'max': 7,
                'roundtrip': True,
                'alternate': False,
                'openjaw': False,
            }
            t0 = time.perf_counter()
            default_job = app.create(default_p)
            create_default_ms = (time.perf_counter() - t0) * 1000.0

            flex_p = {
                'origins': ['VCE', 'TSF'],
                'destinations': ['BCN', 'GRO'],
                'start': start.isoformat(),
                'end': (start + dt.timedelta(days=89)).isoformat(),
                'min': 1,
                'max': 20,
                'roundtrip': True,
                'alternate': True,
                'openjaw': True,
            }
            t0 = time.perf_counter()
            flex_job = app.create(flex_p)
            create_flex_ms = (time.perf_counter() - t0) * 1000.0
            app.action(flex_job['id'], 'cancel')

            print(
                f'Creation: default ({default_job["total_tasks"]} tasks)={create_default_ms:.2f} ms; '
                f'flexible 90d ({flex_job["total_tasks"]} tasks)={create_flex_ms:.2f} ms'
            )

            # 2. Completion benchmark with simulated source through real worker + SQLite task updates
            app.action(default_job['id'], 'cancel')
            sim_p = {
                'origins': ['VCE'],
                'destinations': ['BCN'],
                'start': start.isoformat(),
                'end': (start + dt.timedelta(days=2)).isoformat(),
                'min': 3,
                'max': 5,
                'roundtrip': True,
                'alternate': False,
                'openjaw': False,
            }
            sim_job = app.create(sim_p)

            def simulated_query(task):
                o, d, day, ret = task
                time.sleep(0.005)
                kind = 'roundtrip' if ret else 'oneway'
                return [test_engine.make_offer(o, d, day, 45, kind=kind, return_date=ret)], False

            stop = threading.Event()
            t0 = time.perf_counter()
            with patch.object(app, 'query', side_effect=simulated_query):
                worker_thread = threading.Thread(target=app.worker, args=(stop,))
                worker_thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while app.load_meta(sim_job['id'])['status'] == 'running' and time.monotonic() < deadline:
                        time.sleep(0.005)
                finally:
                    stop.set()
                    app.wake_worker()
                    worker_thread.join(5)
            completion_ms = (time.perf_counter() - t0) * 1000.0
            sim_done = app.load_meta(sim_job['id'])
            print(
                f'Completion (simulated source, {sim_done["total_tasks"]} tasks, status={sim_done["status"]}): '
                f'{completion_ms:.2f} ms'
            )

            # 3. History benchmark with 20 completed searches
            for idx in range(18):
                sid = app.create(sim_p)['id']
                doc = app.load(sid)
                doc['offers'] = [test_engine.make_offer('VCE', 'BCN', start.isoformat(), 40 + idx)]
                doc['done'] = len(doc['tasks'])
                doc['status'] = 'complete'
                app.save(doc)

            hist_times_ms = []
            for _ in range(30):
                t0 = time.perf_counter()
                rows = app.history()
                hist_times_ms.append((time.perf_counter() - t0) * 1000.0)
            hist_times_ms.sort()
            print(
                f'History (20 searches, 30 reads): count={len(rows)}, '
                f'median={statistics.median(hist_times_ms):.2f} ms, p95={_percentile(hist_times_ms, 95):.2f} ms'
            )

            # 4. 60,000-combination fixture (1,480 offers -> 60,000 combinations)
            big_p = {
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
            offers = []
            for day_offset in range(37):
                day = (start + dt.timedelta(days=day_offset)).isoformat()
                for variant in range(20):
                    price = 30 + (variant % 5) * 7 + (day_offset % 3)
                    dep_h = 6 + (variant // 2)
                    dep_m = (variant % 2) * 30
                    for o, d in (('VCE', 'BCN'), ('BCN', 'VCE')):
                        offers.append(
                            test_engine.make_offer(
                                o,
                                d,
                                day,
                                price,
                                dep_time=(dep_h, dep_m),
                                arr_time=(dep_h + 2, dep_m),
                            )
                        )

            big_id = app.create(big_p)['id']
            big_doc = app.load(big_id)
            big_doc['offers'] = offers
            big_doc['done'] = len(big_doc['tasks'])
            big_doc['status'] = 'complete'
            app.save(big_doc)
            app.clear_result_cache()

            # Cold first page latency (without tracemalloc overhead)
            t0 = time.perf_counter()
            first_page = app.get(big_id, page=1)
            first_page_ms = (time.perf_counter() - t0) * 1000.0

            # 30 repeated API reads of already-consulted page 1
            warm_times_ms = []
            for _ in range(30):
                t0 = time.perf_counter()
                r = app.get(big_id, page=1)
                warm_times_ms.append((time.perf_counter() - t0) * 1000.0)
                assert r['total_results'] == 60000
            warm_times_ms.sort()

            # Separate memory peak measurement on cold build + page 1
            app.clear_result_cache()
            tracemalloc.start()
            app.get(big_id, page=1)
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            print(
                f'60k fixture ({len(offers)} offers -> {first_page["total_results"]} results, '
                f'best={first_page["best_price"]}, page_items={len(first_page["results"])}): '
                f'first_page={first_page_ms:.2f} ms, peak_mem={peak_bytes / (1024 * 1024):.2f} MiB'
            )
            print(
                f'30 warm in-process reads (page=1): '
                f'min={warm_times_ms[0]:.2f} ms, '
                f'median={statistics.median(warm_times_ms):.2f} ms, '
                f'p95={_percentile(warm_times_ms, 95):.2f} ms, '
                f'max={warm_times_ms[-1]:.2f} ms'
            )

            # 5. Real HTTP API benchmark on 60,000-combination fixture over localhost uvicorn
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]

            app.clear_result_cache()
            config = uvicorn.Config(app.app, host='127.0.0.1', port=port, log_level='error')
            server = uvicorn.Server(config)
            srv_thread = threading.Thread(target=server.run, daemon=True)
            srv_thread.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                for _ in range(50):
                    try:
                        if json.loads(opener.open(f'http://127.0.0.1:{port}/api/health', timeout=2).read())['ok']:
                            break
                    except Exception:
                        time.sleep(0.05)

                page_url = f'http://127.0.0.1:{port}/api/searches/{big_id}?page=1'
                t0 = time.perf_counter()
                first_http = json.loads(opener.open(page_url, timeout=5).read())
                first_http_ms = (time.perf_counter() - t0) * 1000.0
                assert first_http['total_results'] == 60000
                assert len(first_http['results']) == first_http['page_size'] == app.DEFAULT_PAGE_SIZE

                http_warm_ms = []
                for _ in range(30):
                    t0 = time.perf_counter()
                    resp = json.loads(opener.open(page_url, timeout=5).read())
                    http_warm_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert resp['total_results'] == 60000 and resp['revision'] == first_http['revision']
                http_warm_ms.sort()
                print(
                    f'HTTP API GET /api/searches/{{id}}?page=1 (60k fixture): '
                    f'first_page={first_http_ms:.2f} ms; '
                    f'30 warm reads min={http_warm_ms[0]:.2f} ms, '
                    f'median={statistics.median(http_warm_ms):.2f} ms, '
                    f'p95={_percentile(http_warm_ms, 95):.2f} ms, '
                    f'max={http_warm_ms[-1]:.2f} ms'
                )
            finally:
                server.should_exit = True
                srv_thread.join(timeout=5)

            benchmark_search_queue(default_p, 'Default 7d queue')
            bosnia_p = {
                'origins': ['MXP', 'LIN', 'BGY'],
                'destinations': ['BNX', 'OMO', 'SJJ', 'TZL'],
                'start': start.isoformat(),
                'end': (start + dt.timedelta(days=6)).isoformat(),
                'min': 4,
                'max': 5,
                'roundtrip': True,
                'alternate': True,
                'openjaw': True,
            }
            benchmark_search_queue(bosnia_p, 'Milano->Bosnia 348-task multi-airport queue')
    finally:
        app.clear_result_cache()
        app.DB = old_db
        for suffix in ('', '-wal', '-shm'):
            Path(str(bench_db) + suffix).unlink(missing_ok=True)


if __name__ == '__main__':
    benchmark_end_to_end()
