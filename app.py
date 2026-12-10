import csv
import datetime as dt
import io
import json
import os
import sqlite3
import threading
import time
import urllib.request
import uuid
from bisect import bisect_right
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fast_flights import FlightQuery, create_query
from primp import Client

from flight_source import IncompleteFlightsPage, SourceResponseError, TrafficVerification, parse_flights as parse

ROOT = Path(__file__).parent
DB = ROOT / 'searches.sqlite3'
AIRPORTS_PATH = ROOT / 'airports.json'
TIMEZONES_PATH = ROOT / 'airport_timezones.json'

SCHEMA_VERSION = 1
WORKERS = 6
CACHE_BATCH_SIZE = 32
REQUEST_INTERVAL = 1.0
INCOMPLETE_PAGE_PAUSE = 15.0
VERIFICATION_PAUSE = 60.0
RECOVERY_INTERVAL = 4.0
RECOVERY_DURATION = 15 * 60
CACHE_TTL = 1800
MAX_TASKS = 30000
DEFAULT_PAGE_SIZE = 5

# This standalone app uses direct connections; the host session's disabled proxy is not an app setting.
for _proxy_var in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
    os.environ.pop(_proxy_var, None)

write_lock = threading.RLock()
schema_lock = threading.RLock()
rate_cond = threading.Condition()
last_call: float | None = None
source_pause_until = 0.0
source_recovery_until = 0.0

worker_wake = threading.Event()
_in_flight_lock = threading.Lock()
_in_flight_tasks: dict[str, set[int]] = {}

_query_locks_guard = threading.Lock()
_query_locks: dict[str, tuple[threading.Lock, int]] = {}


class TaskAborted(Exception):
    """Internal control-flow signal raised when a task is cancelled before network launch."""


def current_date() -> dt.date:
    return dt.date.today()


def wake_worker() -> None:
    worker_wake.set()


def _notify_rate_waiters() -> None:
    with rate_cond:
        rate_cond.notify_all()


def _mark_in_flight(search_id: str, task_index: int) -> None:
    with _in_flight_lock:
        _in_flight_tasks.setdefault(search_id, set()).add(task_index)


def _clear_in_flight(search_id: str, task_index: int) -> None:
    with _in_flight_lock:
        bucket = _in_flight_tasks.get(search_id)
        if bucket is not None:
            bucket.discard(task_index)
            if not bucket:
                _in_flight_tasks.pop(search_id, None)


def in_flight_count(search_id: str) -> int:
    with _in_flight_lock:
        return len(_in_flight_tasks.get(search_id, ()))


# ---------------------------------------------------------------------------
# Local airport timezone catalog & common-timebase temporal comparison
# ---------------------------------------------------------------------------

def _load_airport_timezones() -> dict[str, str]:
    if not TIMEZONES_PATH.exists():
        return {}
    raw = json.loads(TIMEZONES_PATH.read_text(encoding='utf8'))
    return {str(k).strip().upper(): str(v) for k, v in raw.items() if k and v}


AIRPORT_TIMEZONES: dict[str, str] = _load_airport_timezones()


@lru_cache(maxsize=512)
def _zoneinfo(tz_name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return None


def get_airport_timezone(iata: str) -> ZoneInfo | None:
    if not iata:
        return None
    tz_name = AIRPORT_TIMEZONES.get(iata.strip().upper())
    if not tz_name:
        return None
    return _zoneinfo(tz_name)


def _fmt_date(value) -> str:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            y, m, d = int(value[0]), int(value[1]), int(value[2])
            dt.date(y, m, d)
            return f'{y:04d}-{m:02d}-{d:02d}'
        except (TypeError, ValueError):
            return ''
    return ''


def _fmt_time(value) -> str:
    if isinstance(value, (list, tuple)) and 1 <= len(value) <= 3:
        try:
            h = int(value[0])
            m = int(value[1]) if len(value) >= 2 else 0
            if 0 <= h <= 23 and 0 <= m <= 59:
                return f'{h:02d}:{m:02d}'
        except (TypeError, ValueError):
            return ''
    return ''


def _parse_local_iso(local_dt_str: str) -> dt.datetime | None:
    if not local_dt_str or 'T' not in local_dt_str:
        return None
    date_part, time_part = local_dt_str.split('T', 1)
    if not date_part or not time_part:
        return None
    try:
        d = dt.date.fromisoformat(date_part)
        parts = time_part.split(':')
        if len(parts) < 2:
            return None
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return None
        return dt.datetime(d.year, d.month, d.day, h, m)
    except (TypeError, ValueError):
        return None


def local_to_utc_interval(airport_code: str, local_dt_str: str) -> tuple[int, int] | None:
    """Resolve an airport's local wall clock time to a UTC epoch-seconds interval.

    Returns:
      - (ts, ts) for an unambiguous local time
      - (ts_fold0, ts_fold1) for an ambiguous DST fall-back wall time
      - None if airport timezone is missing/unknown, timestamp is invalid, or wall time
        falls in a non-existent DST spring-forward gap.
    """
    tz = get_airport_timezone(airport_code)
    if tz is None:
        return None
    naive = _parse_local_iso(local_dt_str)
    if naive is None:
        return None
    valid: list[int] = []
    for fold in (0, 1):
        aware = naive.replace(tzinfo=tz, fold=fold)
        utc_dt = aware.astimezone(dt.timezone.utc)
        roundtrip = utc_dt.astimezone(tz)
        if roundtrip.replace(tzinfo=None) == naive and roundtrip.fold == fold:
            valid.append(int(utc_dt.timestamp()))
    if not valid:
        return None
    return (min(valid), max(valid))


def compare_arrival_departure(
    arr_interval: tuple[int, int] | None,
    dep_interval: tuple[int, int] | None,
) -> str:
    """Compare arrival and return departure intervals on a common UTC timebase.

    Returns 'valid', 'invalid', or 'uncertain'.
    """
    if arr_interval is None or dep_interval is None:
        return 'uncertain'
    arr_min, arr_max = arr_interval
    dep_min, dep_max = dep_interval
    if dep_min > arr_max:
        return 'valid'
    if dep_max <= arr_min:
        return 'invalid'
    return 'uncertain'


# ---------------------------------------------------------------------------
# Offer canonical identity & metadata extraction
# ---------------------------------------------------------------------------

def _segment_signature(segment: dict) -> str:
    frm = (segment.get('from_airport') or {}).get('code', '')
    to = (segment.get('to_airport') or {}).get('code', '')
    dep = segment.get('departure') or {}
    arr = segment.get('arrival') or {}
    return (
        f'{frm}>{to}@'
        f'{_fmt_date(dep.get("date"))}T{_fmt_time(dep.get("time"))}-'
        f'{_fmt_date(arr.get("date"))}T{_fmt_time(arr.get("time"))}'
    )


def offer_flight_key(offer: dict) -> str:
    segments = offer.get('segments') or []
    if segments:
        sig = '|'.join(_segment_signature(s) for s in segments)
    else:
        sig = f'{offer.get("origin", "")}>{offer.get("destination", "")}'
    return f'{offer.get("kind", "")}:{offer.get("date", "")}:{offer.get("return_date", "")}:{sig}'


def _extract_offer_endpoints(offer: dict) -> tuple[str, str, str, str]:
    segments = offer.get('segments') or []
    if segments:
        first = segments[0]
        last = segments[-1]
        dep_airport = (first.get('from_airport') or {}).get('code') or offer.get('origin', '')
        arr_airport = (last.get('to_airport') or {}).get('code') or offer.get('destination', '')
        dep = first.get('departure') or {}
        arr = last.get('arrival') or {}
        dep_d, dep_t = _fmt_date(dep.get('date')), _fmt_time(dep.get('time'))
        arr_d, arr_t = _fmt_date(arr.get('date')), _fmt_time(arr.get('time'))
        dep_dt = f'{dep_d}T{dep_t}' if dep_d and dep_t else ''
        arr_dt = f'{arr_d}T{arr_t}' if arr_d and arr_t else ''
        return dep_airport, arr_airport, dep_dt, arr_dt
    return offer.get('origin', ''), offer.get('destination', ''), '', ''


# ---------------------------------------------------------------------------
# Planning & Validation
# ---------------------------------------------------------------------------

def _parse_strict_int(value, label: str) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(label)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or not value.is_integer():
            raise ValueError(label)
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(label)
        try:
            return int(text)
        except ValueError as exc:
            raise ValueError(label) from exc
    raise ValueError(label)


def _parse_iso_date(value, label: str) -> dt.date:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label)
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(label) from exc


def _parse_max_price(value) -> float | None:
    if value is None or value == '':
        return None
    message = 'Inserisci un budget massimo positivo in euro, con al massimo due decimali'
    try:
        price = Decimal(str(value))
        if not price.is_finite() or price <= 0 or price != price.quantize(Decimal('0.01')):
            raise ValueError(message)
    except InvalidOperation as exc:
        raise ValueError(message) from exc
    return float(price)


def plan(p: dict, today: dt.date | None = None):
    if not isinstance(p, dict):
        raise ValueError('Parametri di ricerca non validi')
    normalized = dict(p)
    if 'max_price' in normalized:
        normalized['max_price'] = _parse_max_price(normalized['max_price'])
    for field in ('origins', 'destinations'):
        raw = normalized.get(field)
        if not isinstance(raw, (list, tuple)):
            raise ValueError('Seleziona codici IATA validi per partenza e arrivo')
        codes = []
        seen = set()
        for item in raw:
            if not isinstance(item, str):
                raise ValueError('Seleziona codici IATA validi per partenza e arrivo')
            code = item.strip().upper()
            if not code:
                continue
            if len(code) != 3 or not code.isascii() or not code.isalpha():
                raise ValueError('Seleziona codici IATA validi per partenza e arrivo')
            if code not in seen:
                seen.add(code)
                codes.append(code)
        if not codes:
            raise ValueError('Seleziona codici IATA validi per partenza e arrivo')
        normalized[field] = codes

    start = _parse_iso_date(normalized.get('start'), 'Controlla le date di partenza')
    end = _parse_iso_date(normalized.get('end'), 'Controlla le date di partenza')
    ref_today = today if today is not None else current_date()
    if start < ref_today or end < start:
        raise ValueError('Controlla le date di partenza')
    num_days = (end - start).days + 1
    if num_days > 366:
        raise ValueError('Massimo 366 date di partenza')

    roundtrip = bool(normalized.get('roundtrip', True))
    normalized['roundtrip'] = roundtrip
    normalized['start'] = start.isoformat()
    normalized['end'] = end.isoformat()

    if roundtrip:
        low = _parse_strict_int(normalized.get('min'), 'Soggiorno da 1 a 90 notti')
        high = _parse_strict_int(normalized.get('max'), 'Soggiorno da 1 a 90 notti')
        if not (1 <= low <= high <= 90):
            raise ValueError('Soggiorno da 1 a 90 notti')
        openjaw = bool(normalized.get('openjaw', False))
        alternate = bool(normalized.get('alternate', False))
        normalized['min'] = low
        normalized['max'] = high
        normalized['openjaw'] = openjaw
        normalized['alternate'] = alternate
    else:
        openjaw = False
        alternate = False
        normalized['openjaw'] = False
        normalized['alternate'] = False
        # Do not validate stay bounds for one-way searches.
        normalized['min'] = None
        normalized['max'] = None

    origins = normalized['origins']
    destinations = normalized['destinations']
    out_pairs = [(o, d) for o in origins for d in destinations if o != d]
    if not out_pairs:
        raise ValueError('Partenza e destinazione devono essere differenti')

    out_dates = [(start + dt.timedelta(days=n)).isoformat() for n in range(num_days)]

    limit_msg = 'Ricerca troppo ampia: riduci aeroporti, date o notti (massimo 30.000 richieste pianificate)'
    tasks: set[tuple[str, str, str, str]] = set()

    def add_unique(task: tuple[str, str, str, str]) -> None:
        if task not in tasks:
            if len(tasks) >= MAX_TASKS:
                raise ValueError(limit_msg)
            tasks.add(task)

    if not roundtrip:
        if len(out_pairs) * num_days > MAX_TASKS:
            raise ValueError(limit_msg)
        for o, d in out_pairs:
            for day in out_dates:
                add_unique((o, d, day, ''))
    else:
        nights_count = high - low + 1
        # Roundtrip keys are pairwise distinct and disjoint from one-way keys (ret_date != '').
        if len(out_pairs) * num_days * nights_count > MAX_TASKS:
            raise ValueError(limit_msg)

        ret_pairs_set: set[tuple[str, str]] = set()
        for o, d in out_pairs:
            for ro in (destinations if openjaw else (d,)):
                for rd in (origins if alternate else (o,)):
                    if ro != rd:
                        ret_pairs_set.add((ro, rd))
        ret_pairs = sorted(ret_pairs_set)
        ret_dates = [
            (start + dt.timedelta(days=offset)).isoformat()
            for offset in range(low, (end - start).days + high + 1)
        ]

        for o, d in out_pairs:
            for day in out_dates:
                add_unique((o, d, day, ''))
        for ro, rd in ret_pairs:
            for rday in ret_dates:
                add_unique((ro, rd, rday, ''))
        for o, d in out_pairs:
            for day_idx, day in enumerate(out_dates):
                for n in range(low, high + 1):
                    add_unique((o, d, day, ret_dates[day_idx + n - low]))

    # Start with one comparable A/R quote and both legs of a possible split fare.
    first_tasks = []
    if roundtrip:
        o, d = out_pairs[0]
        day, ret = out_dates[0], ret_dates[0]
        first_tasks = [(o, d, day, ret), (o, d, day, ''), (d, o, ret, '')]
        tasks.difference_update(first_tasks)

    origins_set = set(origins)
    ordered = sorted(
        tasks,
        key=lambda t: (t[2], bool(t[3]), t[0] not in origins_set, t[0], t[1], t[3]),
    )
    return normalized, first_tasks + ordered


# ---------------------------------------------------------------------------
# SQLite Schema & Versioned Transactional Migration
# ---------------------------------------------------------------------------

def _create_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS searches (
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
        )
        """
    )
    conn.execute('CREATE INDEX IF NOT EXISTS idx_searches_status ON searches(status, seq)')

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS search_tasks (
            search_id TEXT NOT NULL,
            task_index INTEGER NOT NULL,
            origin TEXT NOT NULL,
            destination TEXT NOT NULL,
            dep_date TEXT NOT NULL,
            ret_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            cached INTEGER NOT NULL DEFAULT 0,
            completed_at REAL,
            PRIMARY KEY (search_id, task_index),
            FOREIGN KEY (search_id) REFERENCES searches(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_pending ON search_tasks(search_id, status, task_index)'
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS search_offers (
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
            segments_json TEXT NOT NULL,
            FOREIGN KEY (search_id) REFERENCES searches(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_search_offers_lookup '
        'ON search_offers(search_id, kind, origin, destination, dep_date)'
    )
    conn.execute('CREATE INDEX IF NOT EXISTS idx_search_offers_search ON search_offers(search_id, id)')

    conn.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, stamp REAL, data TEXT)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cache_stamp ON cache(stamp)')


def _offer_row_tuple(search_id: str, offer: dict, task_index: int | None = None) -> tuple:
    dep_airport, arr_airport, dep_dt, arr_dt = _extract_offer_endpoints(offer)
    segments = offer.get('segments') or []
    return (
        search_id,
        task_index,
        offer.get('kind', 'oneway'),
        offer.get('origin', ''),
        offer.get('destination', ''),
        offer.get('date', ''),
        offer.get('return_date', '') or '',
        float(offer.get('price', 0)),
        int(offer.get('stops', max(0, len(segments) - 1))),
        json.dumps(offer.get('airlines') or []),
        offer.get('url', ''),
        offer.get('found_at', ''),
        offer_flight_key(offer),
        dep_airport,
        arr_airport,
        dep_dt,
        arr_dt,
        json.dumps(segments),
    )


def _insert_offers(conn: sqlite3.Connection, search_id: str, offers: list[dict], task_index: int | None = None) -> None:
    if not offers:
        return
    rows = [_offer_row_tuple(search_id, offer, task_index) for offer in offers]
    conn.executemany(
        """
        INSERT INTO search_offers (
            search_id, task_index, kind, origin, destination, dep_date, ret_date,
            price, stops, airlines_json, url, found_at, flight_key,
            dep_airport, arr_airport, dep_dt, arr_dt, segments_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _migrate_legacy_jobs(conn: sqlite3.Connection) -> None:
    has_legacy = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    if not has_legacy:
        return

    legacy_rows = conn.execute('SELECT rowid, id, data FROM jobs ORDER BY rowid ASC').fetchall()
    for rowid, job_id, raw in legacy_rows:
        j = json.loads(raw)
        sid = str(j.get('id') or job_id)
        tasks = list(j.get('tasks') or [])
        total_tasks = len(tasks)
        raw_completed = j.get('completed')
        if raw_completed is not None:
            completed_set = {int(idx) for idx in raw_completed if 0 <= int(idx) < total_tasks}
            done = len(completed_set)
        else:
            # Historical records created before explicit completed index tracking.
            done = max(0, min(int(j.get('done', 0)), total_tasks))
            completed_set = set(range(done))

        conn.execute(
            """
            INSERT OR REPLACE INTO searches (
                seq, id, parameters_json, status, total_tasks, done, cached, started_at, error, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(rowid),
                sid,
                json.dumps(j.get('parameters') or {}),
                str(j.get('status') or 'interrupted'),
                total_tasks,
                done,
                int(j.get('cached', 0)),
                float(j.get('started_at', time.time())),
                j.get('error'),
                done,
            ),
        )
        if tasks:
            task_rows = [
                (
                    sid,
                    idx,
                    str(t[0]),
                    str(t[1]),
                    str(t[2]),
                    str(t[3]) if len(t) > 3 and t[3] is not None else '',
                    'done' if idx in completed_set else 'pending',
                    0,
                    None,
                )
                for idx, t in enumerate(tasks)
            ]
            conn.executemany(
                """
                INSERT INTO search_tasks (
                    search_id, task_index, origin, destination, dep_date, ret_date,
                    status, cached, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                task_rows,
            )
        _insert_offers(conn, sid, list(j.get('offers') or []), task_index=None)

    conn.execute('DROP TABLE jobs')


def _ensure_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    with schema_lock:
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('BEGIN IMMEDIATE')
        try:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version >= SCHEMA_VERSION:
                conn.execute('COMMIT')
                return
            _create_tables(conn)
            _migrate_legacy_jobs(conn)
            conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise


@contextmanager
def db():
    conn = sqlite3.connect(DB, timeout=30, isolation_level=None)
    try:
        conn.execute('PRAGMA busy_timeout=30000')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA synchronous=NORMAL')
        _ensure_schema(conn)
        yield conn
    finally:
        conn.close()


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


# ---------------------------------------------------------------------------
# Storage Helpers (Normalized hot paths + compatible load/save)
# ---------------------------------------------------------------------------

def _read_meta(conn: sqlite3.Connection, search_id: str) -> dict:
    row = conn.execute(
        """
        SELECT id, parameters_json, status, total_tasks, done, cached, started_at, error, revision
        FROM searches
        WHERE id = ?
        """,
        (search_id,),
    ).fetchone()
    if not row:
        raise ValueError('Ricerca inesistente')
    return {
        'id': row[0],
        'parameters': json.loads(row[1]),
        'status': row[2],
        'total_tasks': row[3],
        'done': row[4],
        'cached': row[5],
        'started_at': row[6],
        'error': row[7],
        'revision': row[8],
    }


def load_meta(search_id: str) -> dict:
    with db() as conn:
        return _read_meta(conn, search_id)


def _row_to_offer(row: tuple) -> dict:
    return {
        'kind': row[0],
        'origin': row[1],
        'destination': row[2],
        'date': row[3],
        'return_date': row[4],
        'price': row[5],
        'stops': row[6],
        'airlines': json.loads(row[7]),
        'url': row[8],
        'found_at': row[9],
        'segments': json.loads(row[10]),
    }


def load(search_id: str) -> dict:
    """Reconstruct full search document (used by tests & compatibility callers)."""
    with db() as conn:
        meta = conn.execute(
            """
            SELECT id, parameters_json, status, total_tasks, done, cached, started_at, error, revision
            FROM searches
            WHERE id = ?
            """,
            (search_id,),
        ).fetchone()
        if not meta:
            raise ValueError('Ricerca inesistente')
        task_rows = conn.execute(
            """
            SELECT task_index, origin, destination, dep_date, ret_date, status
            FROM search_tasks
            WHERE search_id = ?
            ORDER BY task_index ASC
            """,
            (search_id,),
        ).fetchall()
        offer_rows = conn.execute(
            """
            SELECT kind, origin, destination, dep_date, ret_date, price, stops,
                   airlines_json, url, found_at, segments_json
            FROM search_offers
            WHERE search_id = ?
            ORDER BY id ASC
            """,
            (search_id,),
        ).fetchall()

    tasks = [(r[1], r[2], r[3], r[4]) for r in task_rows]
    completed = [r[0] for r in task_rows if r[5] == 'done']
    offers = [_row_to_offer(r) for r in offer_rows]
    return {
        'id': meta[0],
        'parameters': json.loads(meta[1]),
        'tasks': tasks,
        'done': meta[4],
        'completed': completed,
        'started_at': meta[6],
        'cached': meta[5],
        'status': meta[2],
        'offers': offers,
        'error': meta[7],
        'revision': meta[8],
    }


def save(j: dict) -> None:
    """Persist a full search document transactionally across normalized tables."""
    sid = str(j['id'])
    tasks = list(j.get('tasks') or [])
    total_tasks = len(tasks)
    raw_completed = j.get('completed')
    if raw_completed is not None:
        completed_set = {int(idx) for idx in raw_completed if 0 <= int(idx) < total_tasks}
        # Respect explicit j['done'] when a caller (e.g. test) bumps done directly without updating completed.
        explicit_done = j.get('done')
        if explicit_done is not None and int(explicit_done) > len(completed_set):
            target = min(int(explicit_done), total_tasks)
            for idx in range(total_tasks):
                if len(completed_set) >= target:
                    break
                completed_set.add(idx)
        done = len(completed_set)
    else:
        done = max(0, min(int(j.get('done', 0)), total_tasks))
        completed_set = set(range(done))

    offers = list(j.get('offers') or [])
    with write_lock, db() as conn:
        with _tx(conn):
            existing = conn.execute('SELECT seq, revision FROM searches WHERE id = ?', (sid,)).fetchone()
            next_rev = (existing[1] + 1) if existing else 0
            if existing:
                conn.execute(
                    """
                    UPDATE searches
                    SET parameters_json = ?, status = ?, total_tasks = ?, done = ?,
                        cached = ?, started_at = ?, error = ?, revision = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps(j.get('parameters') or {}),
                        str(j.get('status') or 'running'),
                        total_tasks,
                        done,
                        int(j.get('cached', 0)),
                        float(j.get('started_at', time.time())),
                        j.get('error'),
                        next_rev,
                        sid,
                    ),
                )
                conn.execute('DELETE FROM search_tasks WHERE search_id = ?', (sid,))
                conn.execute('DELETE FROM search_offers WHERE search_id = ?', (sid,))
            else:
                conn.execute(
                    """
                    INSERT INTO searches (
                        id, parameters_json, status, total_tasks, done, cached, started_at, error, revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        json.dumps(j.get('parameters') or {}),
                        str(j.get('status') or 'running'),
                        total_tasks,
                        done,
                        int(j.get('cached', 0)),
                        float(j.get('started_at', time.time())),
                        j.get('error'),
                        next_rev,
                    ),
                )
            if tasks:
                conn.executemany(
                    """
                    INSERT INTO search_tasks (
                        search_id, task_index, origin, destination, dep_date, ret_date,
                        status, cached, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            sid,
                            idx,
                            str(t[0]),
                            str(t[1]),
                            str(t[2]),
                            str(t[3]) if len(t) > 3 and t[3] is not None else '',
                            'done' if idx in completed_set else 'pending',
                            0,
                            None,
                        )
                        for idx, t in enumerate(tasks)
                    ],
                )
            _insert_offers(conn, sid, offers, task_index=None)
    j['revision'] = next_rev
    if j.get('status') == 'running':
        wake_worker()


def _create_search_record(parameters: dict, tasks: list[tuple[str, str, str, str]]) -> str:
    sid = uuid.uuid4().hex
    started_at = time.time()
    total_tasks = len(tasks)
    with write_lock, db() as conn:
        with _tx(conn):
            conn.execute(
                """
                INSERT INTO searches (
                    id, parameters_json, status, total_tasks, done, cached, started_at, error, revision
                ) VALUES (?, ?, 'running', ?, 0, 0, ?, NULL, 0)
                """,
                (sid, json.dumps(parameters), total_tasks, started_at),
            )
            if tasks:
                conn.executemany(
                    """
                    INSERT INTO search_tasks (
                        search_id, task_index, origin, destination, dep_date, ret_date,
                        status, cached, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL)
                    """,
                    [(sid, idx, t[0], t[1], t[2], t[3]) for idx, t in enumerate(tasks)],
                )
    wake_worker()
    return sid


def _search_is_running(search_id: str) -> bool:
    with db() as conn:
        row = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
    return bool(row and row[0] == 'running')


def _complete_task(search_id: str, task_index: int, offers: list[dict], cached: bool) -> None:
    with write_lock, db() as conn, _tx(conn):
        _store_task_result(conn, search_id, task_index, offers, cached, time.time())


def _store_task_result(
    conn: sqlite3.Connection, search_id: str, task_index: int, offers: list[dict], cached: bool, completed_at: float,
) -> None:
    cur = conn.execute(
        """
        UPDATE search_tasks
        SET status = 'done', cached = ?, completed_at = ?
        WHERE search_id = ? AND task_index = ? AND status = 'pending'
        """,
        (int(bool(cached)), completed_at, search_id, task_index),
    )
    if cur.rowcount == 0:
        return
    _insert_offers(conn, search_id, offers, task_index=task_index)
    conn.execute(
        """
        UPDATE searches
        SET done = done + 1,
            cached = cached + ?,
            revision = revision + 1,
            status = CASE
                WHEN status = 'running' AND done + 1 >= total_tasks THEN 'complete'
                ELSE status
            END
        WHERE id = ?
        """,
        (int(bool(cached)), search_id),
    )


def _record_task_error(search_id: str, message: str) -> None:
    with write_lock, db() as conn:
        with _tx(conn):
            conn.execute(
                """
                UPDATE searches
                SET status = 'blocked', error = ?, revision = revision + 1
                WHERE id = ? AND status = 'running'
                """,
                (message, search_id),
            )
    _notify_rate_waiters()


# ---------------------------------------------------------------------------
# Querying, Coalescence, and Rate Limiting
# ---------------------------------------------------------------------------

def cache_key(t) -> str:
    return json.dumps(['flight-groups-v2', *t])


@contextmanager
def _coalesce_lock(key: str):
    with _query_locks_guard:
        lock, count = _query_locks.get(key, (None, 0))
        if lock is None:
            lock = threading.Lock()
        _query_locks[key] = (lock, count + 1)
    try:
        with lock:
            yield
    finally:
        with _query_locks_guard:
            lock, count = _query_locks[key]
            if count <= 1:
                _query_locks.pop(key, None)
            else:
                _query_locks[key] = (lock, count - 1)


def _pace_source_recovery(pause: float) -> None:
    global source_pause_until, source_recovery_until
    with rate_cond:
        source_pause_until = max(source_pause_until, time.monotonic() + pause)
        source_recovery_until = max(source_recovery_until, source_pause_until + RECOVERY_DURATION)


def _wait_for_source(should_continue):
    global last_call
    with rate_cond:
        while True:
            if should_continue is not None and not should_continue():
                raise TaskAborted()
            now = time.monotonic()
            interval = max(REQUEST_INTERVAL, RECOVERY_INTERVAL) if now < source_recovery_until else REQUEST_INTERVAL
            wait = 0.0 if last_call is None else interval - (now - last_call)
            wait = max(wait, source_pause_until - now)
            if wait <= 0:
                # Admit the prepared request in the same order as status changes.
                with write_lock:
                    if should_continue is not None and not should_continue():
                        raise TaskAborted()
                    last_call = time.monotonic()
                break
            rate_cond.wait(timeout=wait)


def _request_flights(client, params, should_continue):
    global source_pause_until
    for attempt in range(2):
        _wait_for_source(should_continue)
        res = client.get(
            'https://www.google.com/travel/flights',
            params=params,
            headers={'Cookie': 'SOCS=CAI'},
        )
        final_url = urlsplit(str(getattr(res, 'url', '')))
        html = res.text
        if res.status_code in (429, 403) or final_url.path.startswith('/sorry/') or 'unusual traffic' in html.lower():
            raise SourceResponseError('Google ha limitato le richieste. Ricerca sospesa: riprova più tardi.')
        if final_url.hostname == 'consent.google.com':
            raise SourceResponseError('Google richiede il consenso. Ricerca sospesa.')
        if res.status_code != 200:
            raise SourceResponseError('Fonte non disponibile: HTTP ' + str(res.status_code))
        try:
            return parse(html)
        except TrafficVerification:
            _pace_source_recovery(VERIFICATION_PAUSE)
            raise
        except IncompleteFlightsPage as exc:
            with rate_cond:
                source_pause_until = max(source_pause_until, time.monotonic() + INCOMPLETE_PAGE_PAUSE)
            if attempt:
                raise SourceResponseError(
                    'Google Flights ha restituito due pagine incomplete. Avanzamento salvato. Riprova più tardi.'
                ) from exc


def fetch_query(t, should_continue=None):
    key = cache_key(t)
    with db() as conn:
        row = conn.execute('SELECT stamp, data FROM cache WHERE key = ?', (key,)).fetchone()
    if row and time.time() - row[0] < CACHE_TTL:
        return json.loads(row[1]), True

    o, d, day, ret = t
    legs = [FlightQuery(date=day, from_airport=o, to_airport=d)]
    if ret:
        legs.append(FlightQuery(date=ret, from_airport=d, to_airport=o))
    q = create_query(
        flights=legs,
        currency='EUR',
        language='en',
        trip='round-trip' if ret else 'one-way',
        hide_separate_and_self_transfer=True,
    )
    params = q.params()
    client = Client(impersonate='chrome_145', timeout=40)
    flights = _request_flights(client, params, should_continue)

    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    offers = []
    for f in flights:
        if not isinstance(f.price, (int, float)) or f.price <= 0 or not f.flights:
            continue
        segments = [asdict(s) for s in f.flights]
        if segments[0]['from_airport']['code'] != o or segments[-1]['to_airport']['code'] != d:
            continue
        departure = dt.date(*segments[0]['departure']['date']).isoformat()
        if departure != day:
            continue
        offers.append(
            {
                'price': f.price,
                'airlines': f.airlines,
                'segments': segments,
                'origin': o,
                'destination': d,
                'date': day,
                'return_date': ret,
                'url': q.url(),
                'found_at': stamp,
                'stops': len(segments) - 1,
                'kind': 'roundtrip' if ret else 'oneway',
            }
        )
    with db() as conn:
        conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (key, time.time(), json.dumps(offers)))
    return offers, False


_DEFAULT_FETCH_QUERY = fetch_query


def query(t, should_continue=None):
    key = cache_key(t)
    with _coalesce_lock(key):
        if should_continue is not None and not should_continue():
            raise TaskAborted()
        if fetch_query is _DEFAULT_FETCH_QUERY:
            return fetch_query(t, should_continue=should_continue)
        return fetch_query(t)


_DEFAULT_QUERY = query


# ---------------------------------------------------------------------------
# Compact Result Index, Pairing, Deduplication & Lazy Page Materialization
# ---------------------------------------------------------------------------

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


@dataclass(frozen=True, slots=True)
class ResultIndex:
    # Compact sorted entries:
    # (price, dep_date, ret_date, kind_rank, origin, destination, stops,
    #  out_flight_key, ret_flight_key, out_row_id, ret_row_id)
    entries: tuple[tuple, ...]
    total_results: int
    best_price: float | None
    uncertain_excluded: int


def _compact_index_from_offers(
    parameters: dict,
    compact_offers: list[CompactOffer],
    direct: bool = False,
) -> ResultIndex:
    roundtrip = bool(parameters.get('roundtrip', True))
    origins_set = set(parameters.get('origins') or ())
    destinations_set = set(parameters.get('destinations') or ())
    start_date = parameters.get('start', '')
    end_date = parameters.get('end', '')

    # Deduplicate legs by canonical flight_key, retaining minimum price (then earliest found_at, lowest row_id).
    best_oneway: dict[str, CompactOffer] = {}
    best_roundtrip: dict[str, CompactOffer] = {}

    for item in compact_offers:
        if item.kind == 'oneway':
            if direct and item.stops != 0:
                continue
            prev = best_oneway.get(item.flight_key)
            if prev is None or (item.price, item.found_at, item.row_id) < (prev.price, prev.found_at, prev.row_id):
                best_oneway[item.flight_key] = item
        elif item.kind == 'roundtrip':
            if direct:
                continue
            prev = best_roundtrip.get(item.flight_key)
            if prev is None or (item.price, item.found_at, item.row_id) < (prev.price, prev.found_at, prev.row_id):
                best_roundtrip[item.flight_key] = item

    # Assign dense integer ranks matching exact lexicographic flight_key order (fast sort & lower memory).
    all_keys = sorted({item.flight_key for item in best_oneway.values()} | {item.flight_key for item in best_roundtrip.values()})
    key_rank = {k: i for i, k in enumerate(all_keys)}
    all_codes = sorted(origins_set | destinations_set | {item.origin for item in best_oneway.values()} | {item.destination for item in best_oneway.values()} | {item.origin for item in best_roundtrip.values()} | {item.destination for item in best_roundtrip.values()})
    code_rank = {c: i for i, c in enumerate(all_codes)}
    ret_ord_cache: dict[str, int] = {'': 0}

    def _ret_ord(date_str: str) -> int:
        val = ret_ord_cache.get(date_str)
        if val is None:
            val = dt.date.fromisoformat(date_str).toordinal()
            ret_ord_cache[date_str] = val
        return val

    entries: list[tuple] = []
    uncertain_excluded = 0

    if not roundtrip:
        for item in best_oneway.values():
            entries.append(
                (
                    item.price,
                    item.dep_ord,
                    0,
                    KIND_RANK['oneway'],
                    code_rank[item.origin],
                    code_rank[item.destination],
                    item.stops,
                    key_rank[item.flight_key],
                    -1,
                    item.row_id,
                    0,
                )
            )
    else:
        for item in best_roundtrip.values():
            entries.append(
                (
                    item.price,
                    item.dep_ord,
                    _ret_ord(item.ret_date),
                    KIND_RANK['roundtrip'],
                    code_rank[item.origin],
                    code_rank[item.destination],
                    item.stops,
                    key_rank[item.flight_key],
                    -1,
                    item.row_id,
                    0,
                )
            )

        min_nights = int(parameters.get('min') or 1)
        max_nights = int(parameters.get('max') or 90)
        openjaw = bool(parameters.get('openjaw', False))
        alternate = bool(parameters.get('alternate', False))

        # Index return legs by (origin, destination, dep_ord) and precompute UTC departure intervals once per leg.
        back_index: dict[tuple[str, str, int], list[tuple[CompactOffer, tuple[int, int] | None, int]]] = {}
        outbound_legs: list[tuple[CompactOffer, tuple[int, int] | None, int, int, int]] = []

        for item in best_oneway.values():
            if item.origin in destinations_set and item.destination in origins_set:
                dep_iv = local_to_utc_interval(item.dep_airport, item.dep_dt)
                back_index.setdefault((item.origin, item.destination, item.dep_ord), []).append(
                    (item, dep_iv, key_rank[item.flight_key])
                )
            if (
                item.origin in origins_set
                and item.destination in destinations_set
                and start_date <= item.dep_date <= end_date
            ):
                arr_iv = local_to_utc_interval(item.arr_airport, item.arr_dt)
                outbound_legs.append(
                    (item, arr_iv, code_rank[item.origin], code_rank[item.destination], key_rank[item.flight_key])
                )

        dest_list = list(parameters.get('destinations') or ())
        orig_list = list(parameters.get('origins') or ())
        split_rank = KIND_RANK['split']
        append_entry = entries.append

        for a, a_arr_iv, a_orig_r, a_dest_r, a_key_r in outbound_legs:
            ro_choices = dest_list if openjaw else (a.destination,)
            rd_choices = orig_list if alternate else (a.origin,)
            lo_ord = a.dep_ord + min_nights
            hi_ord = a.dep_ord + max_nights
            a_price = a.price
            a_dep_ord = a.dep_ord
            a_stops = a.stops
            a_row_id = a.row_id
            for ro in ro_choices:
                for rd in rd_choices:
                    if ro == rd:
                        continue
                    for ret_ord in range(lo_ord, hi_ord + 1):
                        candidates = back_index.get((ro, rd, ret_ord))
                        if not candidates:
                            continue
                        if a_arr_iv is None:
                            uncertain_excluded += len(candidates)
                            continue
                        arr_min, arr_max = a_arr_iv
                        for b, b_dep_iv, b_key_r in candidates:
                            if b_dep_iv is None:
                                uncertain_excluded += 1
                            elif b_dep_iv[0] > arr_max:
                                append_entry(
                                    (
                                        round(a_price + b.price, 2),
                                        a_dep_ord,
                                        ret_ord,
                                        split_rank,
                                        a_orig_r,
                                        a_dest_r,
                                        a_stops if a_stops >= b.stops else b.stops,
                                        a_key_r,
                                        b_key_r,
                                        a_row_id,
                                        b.row_id,
                                    )
                                )
                            elif b_dep_iv[1] > arr_min:
                                uncertain_excluded += 1

    entries.sort()
    best_price = entries[0][0] if entries else None
    return ResultIndex(
        entries=tuple(entries),
        total_results=len(entries),
        best_price=best_price,
        uncertain_excluded=uncertain_excluded,
    )


def build_result_index(conn: sqlite3.Connection, search_id: str, parameters: dict, direct: bool = False) -> ResultIndex:
    """Build compact sorted index from SQLite without loading segments_json."""
    rows = conn.execute(
        """
        SELECT id, kind, origin, destination, dep_date, ret_date, price, stops,
               flight_key, dep_airport, arr_airport, dep_dt, arr_dt, found_at
        FROM search_offers
        WHERE search_id = ?
        """,
        (search_id,),
    ).fetchall()

    compact_offers: list[CompactOffer] = []
    ord_cache: dict[str, int] = {}
    for row in rows:
        dep_date = row[4]
        dep_ord = ord_cache.get(dep_date)
        if dep_ord is None:
            dep_ord = dt.date.fromisoformat(dep_date).toordinal() if dep_date else 0
            ord_cache[dep_date] = dep_ord
        compact_offers.append(
            CompactOffer(
                row_id=row[0],
                kind=row[1],
                origin=row[2],
                destination=row[3],
                dep_date=dep_date,
                dep_ord=dep_ord,
                ret_date=row[5],
                price=row[6],
                stops=row[7],
                flight_key=row[8],
                dep_airport=row[9],
                arr_airport=row[10],
                dep_dt=row[11],
                arr_dt=row[12],
                found_at=row[13],
            )
        )
    return _compact_index_from_offers(parameters, compact_offers, direct=direct)


_result_cache: OrderedDict[tuple[str, str, bool], tuple[int, ResultIndex]] = OrderedDict()
_result_cache_lock = threading.Lock()
_RESULT_CACHE_SIZE = 24


def clear_result_cache() -> None:
    with _result_cache_lock:
        _result_cache.clear()


def result_snapshot(conn: sqlite3.Connection, meta: dict, direct: bool) -> ResultIndex:
    key = (str(DB), meta['id'], direct)
    revision = meta['revision']
    with _result_cache_lock:
        cached = _result_cache.get(key)
        if cached is not None and cached[0] == revision:
            _result_cache.move_to_end(key)
            return cached[1]

    snapshot = build_result_index(conn, meta['id'], meta['parameters'], direct=direct)
    with _result_cache_lock:
        cached = _result_cache.get(key)
        if cached is None or cached[0] <= revision:
            _result_cache[key] = (revision, snapshot)
            _result_cache.move_to_end(key)
            if len(_result_cache) > _RESULT_CACHE_SIZE:
                _result_cache.popitem(last=False)
    return snapshot


def _materialize_entry(entry: tuple, offer_map: dict[int, dict]) -> dict:
    kind_rank = entry[3]
    out_id = entry[9]
    ret_id = entry[10]
    a = offer_map[out_id]
    if kind_rank != KIND_RANK['split']:
        return a
    b = offer_map[ret_id]
    return {
        'kind': 'split',
        'price': entry[0],
        'origin': a['origin'],
        'destination': a['destination'],
        'date': a['date'],
        'return_date': b['date'],
        'airlines': list(dict.fromkeys((a.get('airlines') or []) + (b.get('airlines') or []))),
        'parts': [a, b],
        'stops': max(a['stops'], b['stops']),
        'found_at': min(a['found_at'], b['found_at']),
    }


def materialize_page(conn: sqlite3.Connection, entries: tuple[tuple, ...] | list[tuple]) -> list[dict]:
    """Load full segments only for the offers referenced on the requested page."""
    if not entries:
        return []
    needed_ids: list[int] = []
    seen_ids: set[int] = set()
    for entry in entries:
        for oid in (entry[9], entry[10]):
            if oid and oid not in seen_ids:
                seen_ids.add(oid)
                needed_ids.append(oid)

    placeholders = ','.join('?' for _ in needed_ids)
    rows = conn.execute(
        f"""
        SELECT id, kind, origin, destination, dep_date, ret_date, price, stops,
               airlines_json, url, found_at, segments_json
        FROM search_offers
        WHERE id IN ({placeholders})
        """,
        needed_ids,
    ).fetchall()

    offer_map = {r[0]: _row_to_offer(r[1:]) for r in rows}
    return [_materialize_entry(entry, offer_map) for entry in entries]


def combine_with_meta(j: dict, direct: bool = False) -> tuple[list[dict], int]:
    """In-memory combination sharing the exact same rules as SQLite-backed indexing."""
    offers = list(j.get('offers') or [])
    compact_offers: list[CompactOffer] = []
    offer_map: dict[int, dict] = {}
    ord_cache: dict[str, int] = {}

    for idx, offer in enumerate(offers, start=1):
        offer_map[idx] = offer
        dep_airport, arr_airport, dep_dt, arr_dt = _extract_offer_endpoints(offer)
        dep_date = offer.get('date', '')
        dep_ord = ord_cache.get(dep_date)
        if dep_ord is None:
            dep_ord = dt.date.fromisoformat(dep_date).toordinal() if dep_date else 0
            ord_cache[dep_date] = dep_ord
        segments = offer.get('segments') or []
        compact_offers.append(
            CompactOffer(
                row_id=idx,
                kind=offer.get('kind', 'oneway'),
                origin=offer.get('origin', ''),
                destination=offer.get('destination', ''),
                dep_date=dep_date,
                dep_ord=dep_ord,
                ret_date=offer.get('return_date', '') or '',
                price=float(offer.get('price', 0)),
                stops=int(offer.get('stops', max(0, len(segments) - 1))),
                flight_key=offer_flight_key(offer),
                dep_airport=dep_airport,
                arr_airport=arr_airport,
                dep_dt=dep_dt,
                arr_dt=arr_dt,
                found_at=offer.get('found_at', ''),
            )
        )

    index = _compact_index_from_offers(j.get('parameters') or {}, compact_offers, direct=direct)
    results = [_materialize_entry(entry, offer_map) for entry in index.entries]
    return results, index.uncertain_excluded


def combine(j: dict) -> list[dict]:
    results, _ = combine_with_meta(j, direct=False)
    return results


# ---------------------------------------------------------------------------
# Worker & Task Execution
# ---------------------------------------------------------------------------

def run_task(search_id: str, index: int, task, stop: threading.Event | None = None) -> None:
    _mark_in_flight(search_id, index)
    try:
        with db() as conn:
            row = conn.execute(
                """
                SELECT s.status, t.status
                FROM searches s
                JOIN search_tasks t ON t.search_id = s.id AND t.task_index = ?
                WHERE s.id = ?
                """,
                (index, search_id),
            ).fetchone()
        if not row or row[0] != 'running' or row[1] != 'pending':
            return

        def should_continue():
            return (stop is None or not stop.is_set()) and _search_is_running(search_id)

        if query is _DEFAULT_QUERY:
            offers, cached = query(task, should_continue=should_continue)
        else:
            offers, cached = query(task)

        # Preserve results of already-launched requests even if the search was cancelled mid-flight.
        _complete_task(search_id, index, offers, cached)
    except TaskAborted:
        return
    except Exception as exc:
        _record_task_error(search_id, str(exc))
    finally:
        _clear_in_flight(search_id, index)
        wake_worker()


def _next_tasks(conn: sqlite3.Connection, search_id: str, busy: list[int]) -> deque:
    """Consume fresh cache entries together and return network candidates in queue order."""
    exclude = ''
    if busy:
        exclude = 'AND task_index NOT IN (' + ','.join('?' for _ in busy) + ')'
    rows = conn.execute(
        f"""
        SELECT task_index, origin, destination, dep_date, ret_date
        FROM search_tasks WHERE search_id = ? AND status = 'pending' {exclude}
        ORDER BY task_index LIMIT ?
        """,
        (search_id, *busy, CACHE_BATCH_SIZE),
    ).fetchall()
    if not rows:
        return deque()

    candidates = [(row[0], row[1:], cache_key(row[1:])) for row in rows]
    keys = [key for _, _, key in candidates]
    placeholders = ','.join('?' for _ in keys)
    cached = dict(conn.execute(
        f'SELECT key, data FROM cache WHERE key IN ({placeholders}) AND stamp > ?',
        (*keys, time.time() - CACHE_TTL),
    ))
    if cached:
        with write_lock, _tx(conn):
            status = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
            if not status or status[0] != 'running':
                return deque()
            completed_at = time.time()
            for index, _, key in candidates:
                if key in cached:
                    _store_task_result(conn, search_id, index, json.loads(cached[key]), True, completed_at)
        # More hits may be waiting beyond this window, even while the network pool is full.
        if len(rows) == CACHE_BATCH_SIZE:
            wake_worker()
    return deque((index, task) for index, task, key in candidates if key not in cached)


def worker(stop: threading.Event) -> None:
    pending: dict[tuple[str, int], object] = {}
    rr_last_id: str | None = None
    should_check = True

    with db() as conn, ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while not stop.is_set():
            finished = [key for key, fut in pending.items() if fut.done()]
            if finished:
                for key in finished:
                    pending.pop(key, None)
                should_check = True

            if should_check:
                worker_wake.clear()
                should_check = False
                active_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM searches WHERE status = 'running' ORDER BY seq ASC"
                    ).fetchall()
                ]
                if active_ids:
                    if rr_last_id in active_ids:
                        start_idx = (active_ids.index(rr_last_id) + 1) % len(active_ids)
                        order = active_ids[start_idx:] + active_ids[:start_idx]
                    else:
                        order = active_ids

                    queues = deque()
                    for sid in order:
                        busy = [idx for s, idx in pending if s == sid]
                        try:
                            tasks = _next_tasks(conn, sid, busy)
                        except Exception as exc:
                            _record_task_error(sid, str(exc))
                            continue
                        if tasks:
                            queues.append((sid, tasks))

                    while queues and len(pending) < WORKERS:
                        sid, tasks = queues.popleft()
                        t_idx, task = tasks.popleft()
                        _mark_in_flight(sid, t_idx)
                        try:
                            pending[(sid, t_idx)] = pool.submit(run_task, sid, t_idx, task, stop)
                        except Exception:
                            _clear_in_flight(sid, t_idx)
                            raise
                        rr_last_id = sid
                        if tasks:
                            queues.append((sid, tasks))

            if stop.is_set():
                break
            signaled = worker_wake.wait(timeout=0.05 if pending else 0.1)
            if signaled:
                should_check = True


# ---------------------------------------------------------------------------
# FastAPI Application & Endpoints
# ---------------------------------------------------------------------------

def mark_running_interrupted() -> int:
    with write_lock, db() as conn:
        with _tx(conn):
            cur = conn.execute(
                """
                UPDATE searches
                SET status = 'interrupted', revision = revision + 1
                WHERE status = 'running'
                """
            )
            return cur.rowcount


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    mark_running_interrupted()
    stop = threading.Event()
    thread = threading.Thread(target=worker, args=(stop,), daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        wake_worker()
        _notify_rate_waiters()
        thread.join(timeout=45)


app = FastAPI(lifespan=lifespan)


def public(search_id: str, page: int = 1, limit: int = DEFAULT_PAGE_SIZE, direct: bool = False) -> dict:
    if page < 1:
        raise ValueError('Pagina non valida')
    if limit < 1:
        raise ValueError('Limite pagina non valido')

    # A worker clears its in-flight marker only after committing its result.
    # Sample it first so a zero count cannot hide results newer than this view.
    in_flight = in_flight_count(search_id)
    with db() as conn:
        conn.execute('BEGIN')
        meta = _read_meta(conn, search_id)
        snapshot = result_snapshot(conn, meta, direct)
        total_results = snapshot.total_results
        max_price = meta['parameters'].get('max_price')
        if max_price is not None:
            total_results = bisect_right(snapshot.entries, max_price, key=lambda entry: entry[0])
        start_idx = (page - 1) * limit
        page_results = materialize_page(conn, snapshot.entries[start_idx : min(start_idx + limit, total_results)])

    total_tasks = meta['total_tasks']
    done = meta['done']
    cached = meta['cached']
    elapsed = max(0.0, time.time() - meta.get('started_at', time.time()))
    network_done = max(0, done - cached)
    remaining = max(0, total_tasks - done)
    eta = round(remaining * elapsed / network_done) if network_done else None
    uncertain = snapshot.uncertain_excluded
    partial_reason = (
        f'Escluse {uncertain} combinazioni con ordine temporale incerto (fuso orario mancante o cambio ora legale).'
        if uncertain > 0
        else None
    )

    return {
        'id': meta['id'],
        'parameters': meta['parameters'],
        'done': done,
        'started_at': meta['started_at'],
        'cached': cached,
        'status': meta['status'],
        'error': meta['error'],
        'revision': meta['revision'],
        'in_flight': in_flight,
        'total_tasks': total_tasks,
        'results': page_results,
        'total_results': total_results,
        'page': page,
        'page_size': limit,
        'best_price': snapshot.best_price if total_results else None,
        'elapsed_seconds': round(elapsed),
        'source_wait_seconds': max(0, round(source_pause_until - time.monotonic())) if meta['status'] == 'running' else 0,
        'eta_seconds': eta if meta['status'] == 'running' else 0,
        'partial_coverage': uncertain > 0,
        'uncertain_excluded': uncertain,
        'partial_coverage_reason': partial_reason,
    }


@app.get('/api/health')
def health():
    return {'ok': True, 'source': 'Google Flights · fast-flights 3.1.0'}


@app.get('/api/searches')
def history():
    with db() as conn:
        rows = conn.execute(
            'SELECT id, status, parameters_json FROM searches ORDER BY seq DESC LIMIT 20'
        ).fetchall()
    return [{'id': r[0], 'status': r[1], 'parameters': json.loads(r[2])} for r in rows]


@app.post('/api/estimate')
def estimate(p: dict):
    try:
        normalized, tasks = plan(p)
        cutoff = time.time() - CACHE_TTL
        with db() as conn:
            keys = {r[0] for r in conn.execute('SELECT key FROM cache WHERE stamp > ?', (cutoff,))}
        cached = sum(cache_key(t) in keys for t in tasks)
        return {
            'tasks': len(tasks),
            'cached': cached,
            'network_tasks': len(tasks) - cached,
            'minimum_seconds': round(max(0, len(tasks) - cached - 1) * REQUEST_INTERVAL),
            'workers': WORKERS,
        }
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post('/api/searches')
def create(p: dict):
    try:
        normalized, tasks = plan(p)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    return public(_create_search_record(normalized, tasks))


@app.get('/api/searches/{i}')
def get(i: str, page: int = 1, direct: bool = False):
    try:
        return public(i, page=page, direct=direct)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post('/api/searches/{i}/{action}')
def action(i: str, action: str):
    if action not in ('cancel', 'resume'):
        raise HTTPException(404, 'Azione inesistente')
    with write_lock, db() as conn:
        with _tx(conn):
            row = conn.execute(
                'SELECT status, done, total_tasks FROM searches WHERE id = ?',
                (i,),
            ).fetchone()
            if not row:
                raise HTTPException(404, 'Ricerca inesistente')
            status, done, total_tasks = row
            if status != 'complete':
                if action == 'cancel':
                    new_status = 'cancelled'
                else:
                    new_status = 'complete' if done >= total_tasks else 'running'
                conn.execute(
                    """
                    UPDATE searches
                    SET status = ?, error = NULL, revision = revision + 1
                    WHERE id = ?
                    """,
                    (new_status, i),
                )
    if action == 'cancel':
        _notify_rate_waiters()
    else:
        if status == 'blocked':
            _pace_source_recovery(0)
        wake_worker()
    return public(i)


@app.get('/api/airports')
def airports():
    if not AIRPORTS_PATH.exists():
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            raw = opener.open(
                'https://davidmegginson.github.io/ourairports-data/airports.csv',
                timeout=40,
            ).read().decode('utf-8-sig')
            rows = [
                {
                    'iata': r['iata_code'],
                    'name': r['name'],
                    'city': r['municipality'],
                    'lat': float(r['latitude_deg']),
                    'lon': float(r['longitude_deg']),
                }
                for r in csv.DictReader(io.StringIO(raw))
                if len(r['iata_code']) == 3 and r['scheduled_service'] == 'yes' and r['type'] != 'closed'
            ]
            AIRPORTS_PATH.write_text(json.dumps(rows), encoding='utf8')
        except Exception as exc:
            raise HTTPException(503, 'Catalogo non disponibile: ' + str(exc))
    return json.loads(AIRPORTS_PATH.read_text(encoding='utf8'))


@app.get('/')
def index():
    return FileResponse(ROOT / 'index.html')


app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')

if __name__ == '__main__':
    import uvicorn

    uvicorn.run(app, host='0.0.0.0', port=8010)
