"""Exercise the real HTTP app and UI in Chromium with an isolated, simulated source."""
import datetime as dt
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from unittest.mock import patch

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import app
import json
from test_performance import _FLIGHT_GROUPS_TEMPLATE


def _multi_flight_html(origins, destinations, dep_date, prices, *, roundtrip=False) -> str:
    data = json.loads(json.dumps(_FLIGHT_GROUPS_TEMPLATE))
    orig_list = [origins] if isinstance(origins, str) else list(origins)
    dest_list = [destinations] if isinstance(destinations, str) else list(destinations)
    leg0 = [[[o, 0] for o in orig_list], [[d, 0] for d in dest_list]]
    leg1 = [[[d, 0] for d in dest_list], [[o, 0] for o in orig_list]]
    data[1] = [leg0, leg1] if roundtrip else [leg0]
    template_row = data[2][0][0]
    y, m, d_num = map(int, dep_date.split('-'))
    rows = []
    idx = 0
    for o in orig_list:
        for d in dest_list:
            if o == d:
                continue
            for price in prices:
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
                row[1] = [[None, price], f'tok-{idx}']
                rows.append(row)
                idx += 1
    data[2] = [rows] if rows else None
    data[3] = None
    return (
        '<html><script class="ds:1">AF_initDataCallback({key: "ds:1", data:'
        + json.dumps(data)
        + ', sideChannel: {}});</script></html>'
    )


def simulated_result(params, should_continue, *, expected, on_http_attempt=None):
    app._wait_for_source(should_continue)
    if on_http_attempt:
        on_http_attempt()
    time.sleep(.045)
    origin, destination, day, ret = expected
    prices = [125] if ret else [30, 55]
    origs = (origin,) if isinstance(origin, str) else tuple(origin)
    dests = (destination,) if isinstance(destination, str) else tuple(destination)
    return app.parse_flights_outcome(
        _multi_flight_html(origs, dests, day, prices, roundtrip=bool(ret)),
        expected_origins=origs, expected_destinations=dests, expected_date=day, expected_return_date=ret,
    )


def run():
    Path('.runtime').mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir='.runtime') as temp, socket.socket() as sock, \
            patch.object(app, 'DB', Path(temp) / 'browser.sqlite3'), \
            patch.object(app, '_request_flights_result', simulated_result), \
            patch.object(app, 'Client', side_effect=AssertionError('Network disabled for browser tests')), \
            patch.object(app, 'REQUEST_INTERVAL', .025):
        sock.bind(('127.0.0.1', 0))
        url = f'http://127.0.0.1:{sock.getsockname()[1]}'
        config = uvicorn.Config(app.app, log_level='error', timeout_graceful_shutdown=8)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.02)
            if not server.started:
                raise RuntimeError('Test server did not start')
            with urllib.request.urlopen(url + '/api/health', timeout=3) as response:
                assert response.status == 200
            future = (dt.date.today() + dt.timedelta(days=15)).isoformat()
            subprocess.run(['node', 'tests/browser.cjs', url, future], check=True, timeout=160)
        finally:
            server.should_exit = True
            thread.join(15)
            app.clear_result_cache()
            if thread.is_alive():
                raise RuntimeError('Test server did not shut down')


if __name__ == '__main__':
    run()
