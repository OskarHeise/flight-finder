"""Deterministic local benchmark on a simulated source (no Google requests, no real DB writes)."""
import datetime as dt
import json
import math
import socket
import statistics
import sys
import threading
import time
import tracemalloc
import urllib.request
from pathlib import Path
from unittest.mock import patch

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app
from fare_index import CompactOffer, build_index
from flight_source import OUTCOME_CONFIRMED_EMPTY, OUTCOME_VERIFIED_OFFERS, parse_flights_outcome
import test_engine

REF_TODAY = dt.date(2026, 6, 1)


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return sorted_values[idx]


def benchmark_parser() -> None:
    fixtures_dir = app.ROOT / 'tests/fixtures'
    fg_data = json.loads((fixtures_dir / 'flight-groups.json').read_text(encoding='utf8'))
    nr_data = json.loads((fixtures_dir / 'no-results.json').read_text(encoding='utf8'))
    fg_html = '<html><script class="ds:1">AF_initDataCallback({key:"ds:1",data:' + json.dumps(fg_data) + ',sideChannel:{}});</script></html>'
    nr_html = '<html><script class="ds:1">AF_initDataCallback({key:"ds:1",data:' + json.dumps(nr_data) + ',sideChannel:{}});</script></html>'

    # Synthesize a 40-flight multi-airport batch page.
    multi_data = json.loads(json.dumps(fg_data))
    origs = ('MXP', 'LIN', 'BGY')
    dests = ('BNX', 'OMO', 'SJJ', 'TZL')
    multi_data[1] = [[[[o, 0] for o in origs], [[d, 0] for d in dests]]]
    template_row = multi_data[2][0][0]
    batch_rows = []
    for idx in range(40):
        row = json.loads(json.dumps(template_row))
        o = origs[idx % len(origs)]
        d = dests[idx % len(dests)]
        seg = row[0][2][0]
        seg[3], seg[6] = o, d
        seg[8] = [6 + (idx % 14), (idx * 7) % 60]
        seg[10] = [8 + (idx % 14), (idx * 7) % 60]
        row[1] = [[None, 35 + idx * 3], f'tok-{idx}']
        batch_rows.append(row)
    multi_data[2] = [batch_rows[:10]]
    multi_data[3] = [batch_rows[10:]]
    multi_html = '<html><script class="ds:1">AF_initDataCallback({key:"ds:1",data:' + json.dumps(multi_data) + ',sideChannel:{}});</script></html>'

    cases = (
        ('flight-groups (2 offers)', fg_html, dict(expected_origin='VCE', expected_destination='BCN', expected_date='2026-11-14'), OUTCOME_VERIFIED_OFFERS, 2),
        ('no-results (empty)', nr_html, dict(expected_origin='TSF', expected_destination='BCN', expected_date='2026-11-14'), OUTCOME_CONFIRMED_EMPTY, 0),
        ('multi-airport batch (40 offers)', multi_html, dict(expected_origins=origs, expected_destinations=dests, expected_date='2026-11-14'), OUTCOME_VERIFIED_OFFERS, 40),
    )
    parts = []
    for label, page, kwargs, exp_outcome, exp_count in cases:
        times_ms = []
        for _ in range(40):
            t0 = time.perf_counter()
            res = parse_flights_outcome(page, **kwargs)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            assert res.outcome == exp_outcome and len(res.flights) == exp_count, res
        times_ms.sort()
        parts.append(f'{label}: med={statistics.median(times_ms):.2f} ms, p95={_percentile(times_ms, 95):.2f} ms')
    print('Parser (40 runs each): ' + '; '.join(parts))


def benchmark_fare_index() -> None:
    # 1. Pure in-memory index build + deep pagination on 60,000 combinations
    start = REF_TODAY + dt.timedelta(days=14)
    params = {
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
    compact_rows = []
    row_id = 1
    for day_offset in range(37):
        day_date = start + dt.timedelta(days=day_offset)
        day = day_date.isoformat()
        day_ord = day_date.toordinal()
        for variant in range(20):
            price = 30 + (variant % 5) * 7 + (day_offset % 3)
            dep_h = 6 + (variant // 2)
            dep_m = (variant % 2) * 30
            dep_dt = f'{day}T{dep_h:02d}:{dep_m:02d}'
            arr_dt = f'{day}T{dep_h + 2:02d}:{dep_m:02d}'
            for o, d in (('VCE', 'BCN'), ('BCN', 'VCE')):
                compact_rows.append(
                    CompactOffer(
                        row_id, 'oneway', o, d, day, day_ord, '', price, 0,
                        f'ow:{o}>{d}@{dep_dt}-{arr_dt}', o, d, dep_dt, arr_dt, '2026-06-01T00:00:00Z',
                    )
                )
                row_id += 1

    build_times_ms = []
    index = None
    for _ in range(15):
        t0 = time.perf_counter()
        index = build_index(params, compact_rows, False, app.local_to_utc_interval)
        build_times_ms.append((time.perf_counter() - t0) * 1000.0)
    build_times_ms.sort()
    assert index is not None and index.total_results == 60000

    seek_times_ms = []
    for offset in (0, 200, 15000, 30000, 45000, 59990):
        t0 = time.perf_counter()
        entries = index.page(offset, 10)
        seek_times_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(entries) == 10
    seek_times_ms.sort()

    # 2. Overlapping-arrival multi-chunk Fenwick tie seek (4,000 tied returns split into Fenwick chunks)
    tie_params = {
        'origins': ['VCE'],
        'destinations': ['BCN'],
        'start': '2027-01-01',
        'end': '2027-01-01',
        'min': 1,
        'max': 1,
        'roundtrip': True,
        'alternate': False,
        'openjaw': False,
    }
    d1 = dt.date(2027, 1, 1).toordinal()
    d2 = dt.date(2027, 1, 2).toordinal()
    tie_rows = [
        CompactOffer(1, 'oneway', 'VCE', 'BCN', '2027-01-01', d1, '', 50.0, 0,
                     'out-overlap', 'VCE', 'BCN', '2027-01-01T23:00', '2027-01-02T01:00', '')
    ]
    for i in range(4000):
        # First 100 depart before arrival (00:00..01:00), remaining 3,900 split into Fenwick chunks
        dep_min = i % 1440
        dep_str = f'2027-01-02T{dep_min // 60:02d}:{dep_min % 60:02d}'
        tie_rows.append(
            CompactOffer(i + 2, 'oneway', 'BCN', 'VCE', '2027-01-02', d2, '', 50.0, 0,
                         f'ret-{i:05d}', 'BCN', 'VCE', dep_str, dep_str, '')
        )
    tie_index = build_index(tie_params, tie_rows, False, app.local_to_utc_interval)
    assert tie_index.total_results > 3500 and len(tie_index.runs) > 1
    tie_seek_ms = []
    for _ in range(30):
        t0 = time.perf_counter()
        page_entries = tie_index.page(tie_index.total_results - 15, 10)
        tie_seek_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(page_entries) == 10
    tie_seek_ms.sort()

    print(
        f'FareIndex (60k standalone): build med={statistics.median(build_times_ms):.2f} ms, '
        f'p95={_percentile(build_times_ms, 95):.2f} ms; '
        f'deep_page med={statistics.median(seek_times_ms):.3f} ms, max={seek_times_ms[-1]:.3f} ms; '
        f'multi-chunk tie seek ({len(tie_index.runs)} chunks, {tie_index.total_results} ties) '
        f'med={statistics.median(tie_seek_ms):.3f} ms, p95={_percentile(tie_seek_ms, 95):.3f} ms'
    )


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
                ready = False
                for _ in range(50):
                    try:
                        if json.loads(opener.open(f'http://127.0.0.1:{port}/api/health', timeout=2).read())['ok']:
                            ready = True
                            break
                    except Exception:
                        time.sleep(0.05)
                if not ready:
                    raise RuntimeError('Local benchmark uvicorn server failed to become healthy')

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

            benchmark_parser()
            benchmark_fare_index()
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
