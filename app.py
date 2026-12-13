import csv
import datetime as dt
import io
import json
import os
import random
import sqlite3
import threading
import time
import urllib.request
import uuid
from bisect import bisect_right
from collections import OrderedDict, deque
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fast_flights import FlightQuery, create_query
from primp import Client

from flight_source import (
    CallbackStatusError,
    ConsentRequiredError,
    IncompleteFlightsPage,
    MissingDatasetError,
    OUTCOME_CALLBACK_ERROR,
    OUTCOME_CONFIRMED_EMPTY,
    OUTCOME_INCOMPLETE_PAGE,
    OUTCOME_PARTIAL_READABLE,
    OUTCOME_RESTRICTION,
    OUTCOME_UNKNOWN_SCHEMA,
    OUTCOME_UNPRICED_FLIGHTS,
    OUTCOME_VERIFIED_OFFERS,
    PartialSourceResponseError,
    RateLimitError,
    SourceDiagnostic,
    SourceParseResult,
    SourceResponseError,
    SourceRestrictionError,
    TrafficVerification,
    UnknownSchemaError,
    parse_flights as parse,
    parse_flights_outcome,
    raise_for_parse_result,
)

ROOT = Path(__file__).parent
DB = Path(os.environ.get('FLIGHT_FINDER_DATA_DIR') or ROOT) / 'searches.sqlite3'
AIRPORTS_PATH = ROOT / 'airports.json'
TIMEZONES_PATH = ROOT / 'airport_timezones.json'

SCHEMA_VERSION = 2
WORKERS = 4
CACHE_BATCH_SIZE = 32
REQUEST_INTERVAL = 0.55
JITTER_RATIO = 0.22
INCOMPLETE_PAGE_PAUSE = 15.0
CALLBACK_FAILURE_LIMIT = 3
CALLBACK_BACKOFF = (15, 45, 120)
VERIFICATION_PAUSE = 60.0
RECOVERY_INTERVAL = 4.0
RECOVERY_DURATION = 15 * 60
CACHE_TTL = 6 * 3600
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
source_pause_code: str | None = None
source_pause_reason: str | None = None
source_pause_http_status: int | None = None
source_pause_retry_after: float | None = None
source_pause_source: str | None = None
source_pause_updated_at: float = 0.0
_source_state_db_key: str | None = None
_launch_history: deque[float] = deque()

_DEFAULT_PARSE = parse
_structural_error_db_key: str | None = None
_structural_error_keys: dict[str, set[str]] = {}


@dataclass
class _CallbackRecovery:
    failures: int = 0
    retry_at: float = 0.0
    retry_round: int = 0


_callback_recovery: dict[str, _CallbackRecovery] = {}  # Per active search, under write_lock.


def _callback_wait(search_id: str) -> float:
    # Read a single deadline without serializing every worker behind SQLite
    # commits. Final network admission rechecks this under write_lock.
    state = _callback_recovery.get(search_id)
    return max(0.0, state.retry_at - time.monotonic()) if state else 0.0

_REAL_CLIENT_CLASS = Client
_client_lock = threading.Lock()
_shared_client = None
_shared_client_factory = None
_resume_anchors: dict[str, tuple[float, int]] = {}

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


def _spread_indices(count: int) -> list[int]:
    """Visit [0 .. count-1] starting at 0, then bisecting remaining spans so searches sample the whole window early."""
    if count <= 2:
        return list(range(count))
    result = [0]
    queue = deque([(1, count - 1)])
    while queue:
        lo, hi = queue.popleft()
        if lo > hi:
            continue
        mid = (lo + hi) // 2
        result.append(mid)
        if lo <= mid - 1:
            queue.append((lo, mid - 1))
        if mid + 1 <= hi:
            queue.append((mid + 1, hi))
    return result


def plan(p: dict, today: dt.date | None = None):
    if not isinstance(p, dict):
        raise ValueError('Parametri di ricerca non validi')
    normalized = dict(p)
    if 'refresh_prices' in normalized and not isinstance(normalized['refresh_prices'], bool):
        raise ValueError('Opzione di aggiornamento prezzi non valida')
    if 'previous_search_id' in normalized and not isinstance(normalized['previous_search_id'], str):
        raise ValueError('Riferimento alla ricerca precedente non valido')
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
        split_only = bool(normalized.get('split_only', False))
        normalized['min'] = low
        normalized['max'] = high
        normalized['openjaw'] = openjaw
        normalized['alternate'] = alternate
        if 'split_only' in normalized or split_only:
            normalized['split_only'] = split_only
    else:
        openjaw = False
        alternate = False
        split_only = False
        normalized['openjaw'] = False
        normalized['alternate'] = False
        if 'split_only' in normalized:
            normalized['split_only'] = False
        # Do not validate stay bounds for one-way searches.
        normalized['min'] = None
        normalized['max'] = None

    origins = normalized['origins']
    destinations = normalized['destinations']
    limit_msg = 'Ricerca troppo ampia: riduci aeroporti, date o notti (massimo 30.000 richieste pianificate)'
    pair_count = len(origins) * len(destinations) - len(set(origins).intersection(destinations))
    if not pair_count:
        raise ValueError('Partenza e destinazione devono essere differenti')
    if pair_count * num_days > MAX_TASKS:
        raise ValueError(limit_msg)

    out_pairs = [(o, d) for o in origins for d in destinations if o != d]
    out_dates = [(start + dt.timedelta(days=n)).isoformat() for n in range(num_days)]

    tasks: set[tuple[str, str, str, str]] = set()

    def add_unique(task: tuple[str, str, str, str]) -> None:
        if task not in tasks:
            if len(tasks) >= MAX_TASKS:
                raise ValueError(limit_msg)
            tasks.add(task)

    day_spread = _spread_indices(num_days)

    if not roundtrip:
        ordered_ow: list[tuple[str, str, str, str]] = []
        for day_idx in day_spread:
            day = out_dates[day_idx]
            for o, d in out_pairs:
                task = (o, d, day, '')
                if task not in tasks:
                    add_unique(task)
                    ordered_ow.append(task)
        return normalized, ordered_ow

    nights_count = high - low + 1
    if not split_only and len(out_pairs) * num_days * nights_count > MAX_TASKS:
        raise ValueError(limit_msg)

    # Every valid return is the reverse of an outbound pair. Flexibility
    # changes which fares can be combined, not which legs must be queried.
    ret_pairs = sorted((d, o) for o, d in out_pairs)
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
    if not split_only:
        for o, d in out_pairs:
            for day_idx, day in enumerate(out_dates):
                for n in range(low, high + 1):
                    add_unique((o, d, day, ret_dates[day_idx + n - low]))

    # Start with one comparable A/R quote (when enabled) and both legs of a possible split fare.
    o0, d0 = out_pairs[0]
    day0, ret0 = out_dates[0], ret_dates[0]
    if split_only:
        first_candidates = [(o0, d0, day0, ''), (d0, o0, ret0, '')]
    else:
        first_candidates = [(o0, d0, day0, ret0), (o0, d0, day0, ''), (d0, o0, ret0, '')]
    first_tasks = [t for t in first_candidates if t in tasks]
    remaining = set(tasks)
    remaining.difference_update(first_tasks)

    night_spread = _spread_indices(nights_count)
    ordered: list[tuple[str, str, str, str]] = []

    # Phase 1: All one-way legs across strided departure dates paired immediately with matching return dates,
    # so complete split fares surface across the entire calendar within the first few dozen requests.
    for day_idx in day_spread:
        day = out_dates[day_idx]
        for o, d in out_pairs:
            t = (o, d, day, '')
            if t in remaining:
                remaining.remove(t)
                ordered.append(t)
        for n_off in night_spread:
            rday = ret_dates[day_idx + n_off]
            for ro, rd in ret_pairs:
                t = (ro, rd, rday, '')
                if t in remaining:
                    remaining.remove(t)
                    ordered.append(t)

    # Phase 2: Round-trip quotes across strided departure dates and stay lengths (further prioritized dynamically by price).
    if not split_only:
        for day_idx in day_spread:
            day = out_dates[day_idx]
            for n_off in night_spread:
                rday = ret_dates[day_idx + n_off]
                for o, d in out_pairs:
                    t = (o, d, day, rday)
                    if t in remaining:
                        remaining.remove(t)
                        ordered.append(t)

    if remaining:
        origins_set = set(origins)
        ordered.extend(
            sorted(
                remaining,
                key=lambda t: (bool(t[3]), t[2], t[0] not in origins_set, t[0], t[1], t[3]),
            )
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
            revision INTEGER NOT NULL DEFAULT 0,
            http_requests INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error_detail_json TEXT,
            resumed_after_pause REAL NOT NULL DEFAULT 0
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
            outcome TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            error_detail_json TEXT,
            PRIMARY KEY (search_id, task_index),
            FOREIGN KEY (search_id) REFERENCES searches(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_pending ON search_tasks(search_id, status, task_index)'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_oneway ON search_tasks(search_id, ret_date, status)'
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cache_meta (
            key TEXT PRIMARY KEY,
            stamp REAL NOT NULL,
            outcome TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            paused_until REAL NOT NULL DEFAULT 0,
            recovery_until REAL NOT NULL DEFAULT 0,
            pause_code TEXT,
            pause_reason TEXT,
            pause_http_status INTEGER,
            pause_retry_after REAL,
            pause_source TEXT,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    search_cols = {r[1] for r in conn.execute('PRAGMA table_info(searches)').fetchall()}
    for col, ddl in (
        ('http_requests', 'INTEGER NOT NULL DEFAULT 0'),
        ('error_code', 'TEXT'),
        ('error_detail_json', 'TEXT'),
        ('resumed_after_pause', 'REAL NOT NULL DEFAULT 0'),
    ):
        if col not in search_cols:
            conn.execute(f'ALTER TABLE searches ADD COLUMN {col} {ddl}')

    task_cols = {r[1] for r in conn.execute('PRAGMA table_info(search_tasks)').fetchall()}
    for col, ddl in (
        ('outcome', 'TEXT'),
        ('attempts', 'INTEGER NOT NULL DEFAULT 0'),
        ('error_code', 'TEXT'),
        ('error_detail_json', 'TEXT'),
    ):
        if col not in task_cols:
            conn.execute(f'ALTER TABLE search_tasks ADD COLUMN {col} {ddl}')

    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_oneway ON search_tasks(search_id, ret_date, status)'
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cache_meta (
            key TEXT PRIMARY KEY,
            stamp REAL NOT NULL,
            outcome TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS source_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            paused_until REAL NOT NULL DEFAULT 0,
            recovery_until REAL NOT NULL DEFAULT 0,
            pause_code TEXT,
            pause_reason TEXT,
            pause_http_status INTEGER,
            pause_retry_after REAL,
            pause_source TEXT,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )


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
            if version == 0:
                _create_tables(conn)
                _migrate_legacy_jobs(conn)
            else:
                _migrate_v1_to_v2(conn)
            conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise


@contextmanager
def db(*, check_same_thread: bool = True):
    conn = sqlite3.connect(DB, timeout=30, isolation_level=None, check_same_thread=check_same_thread)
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
        SELECT id, parameters_json, status, total_tasks, done, cached, started_at, error, revision,
               http_requests, error_code, error_detail_json, resumed_after_pause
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
        'http_requests': row[9] or 0,
        'error_code': row[10],
        'error_detail': json.loads(row[11]) if row[11] else None,
        'resumed_after_pause': row[12] or 0.0,
    }


def _task_counts(conn: sqlite3.Connection, search_id: str) -> dict[str, int]:
    counts = {'done': 0, 'superfluous': 0, 'deferred': 0, 'pending': 0}
    for status, cnt in conn.execute(
        'SELECT status, COUNT(*) FROM search_tasks WHERE search_id = ? GROUP BY status',
        (search_id,),
    ).fetchall():
        if status in counts:
            counts[status] = int(cnt)
    return counts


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
        meta = _read_meta(conn, search_id)
        task_rows = conn.execute(
            """
            SELECT task_index, origin, destination, dep_date, ret_date, status, outcome, attempts, error_code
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
    completed = [r[0] for r in task_rows if r[5] in ('done', 'superfluous')]
    verified = [r[0] for r in task_rows if r[5] == 'done']
    superfluous = [r[0] for r in task_rows if r[5] == 'superfluous']
    deferred = [r[0] for r in task_rows if r[5] == 'deferred']
    pending = [r[0] for r in task_rows if r[5] == 'pending']
    offers = [_row_to_offer(r) for r in offer_rows]
    return {
        'id': meta['id'],
        'parameters': meta['parameters'],
        'tasks': tasks,
        'done': meta['done'],
        'completed': completed,
        'verified': verified,
        'superfluous': superfluous,
        'deferred': deferred,
        'pending': pending,
        'started_at': meta['started_at'],
        'cached': meta['cached'],
        'http_requests': meta['http_requests'],
        'status': meta['status'],
        'offers': offers,
        'error': meta['error'],
        'error_code': meta['error_code'],
        'error_detail': meta['error_detail'],
        'revision': meta['revision'],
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


def _search_is_running(search_id: str, conn: sqlite3.Connection | None = None) -> bool:
    if conn is not None:
        row = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
        return bool(row and row[0] == 'running')
    with db() as c:
        row = c.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
    return bool(row and row[0] == 'running')


def _complete_task(
    search_id: str,
    task_index: int,
    offers: list[dict],
    cached: bool,
    *,
    outcome: str | None = None,
    http_attempts: int = 0,
    cache_entry: tuple[str, str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> None:
    def _commit(c: sqlite3.Connection) -> None:
        with _tx(c):
            now_wall = time.time()
            if cache_entry is not None:
                c_key, c_outcome = cache_entry
                c.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (c_key, now_wall, json.dumps(offers)))
                c.execute('INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)', (c_key, now_wall, c_outcome))
            _store_task_result(
                c,
                search_id,
                task_index,
                offers,
                cached,
                now_wall,
                outcome=outcome,
                http_attempts=http_attempts,
            )

    with write_lock:
        if conn is not None:
            _commit(conn)
        else:
            with db() as c:
                _commit(c)


def _store_task_result(
    conn: sqlite3.Connection,
    search_id: str,
    task_index: int,
    offers: list[dict],
    cached: bool,
    completed_at: float,
    *,
    outcome: str | None = None,
    http_attempts: int = 0,
) -> None:
    resolved_outcome = outcome
    if resolved_outcome is None:
        if offers:
            resolved_outcome = OUTCOME_VERIFIED_OFFERS
        elif cached:
            resolved_outcome = 'cached_legacy'
        else:
            resolved_outcome = 'empty_unclassified'
    cur = conn.execute(
        """
        UPDATE search_tasks
        SET status = 'done', cached = ?, completed_at = ?, outcome = ?,
            attempts = attempts + ?, error_code = NULL, error_detail_json = NULL
        WHERE search_id = ? AND task_index = ? AND status = 'pending'
        """,
        (int(bool(cached)), completed_at, resolved_outcome, int(http_attempts), search_id, task_index),
    )
    if cur.rowcount == 0:
        return
    if not cached and search_id in _callback_recovery:
        _callback_recovery[search_id].failures = 0
    _insert_offers(conn, search_id, offers, task_index=task_index)
    conn.execute(
        """
        UPDATE searches
        SET done = done + 1,
            cached = cached + ?,
            http_requests = http_requests + ?,
            revision = revision + 1,
            status = CASE
                WHEN status = 'running' AND done + 1 >= total_tasks THEN 'complete'
                ELSE status
            END
        WHERE id = ?
        """,
        (int(bool(cached)), int(http_attempts), search_id),
    )


def _increment_task_attempts(search_id: str, task_index: int, http_attempts: int) -> None:
    if http_attempts <= 0:
        return
    with write_lock, db() as conn, _tx(conn):
        conn.execute(
            'UPDATE search_tasks SET attempts = attempts + ? WHERE search_id = ? AND task_index = ?',
            (int(http_attempts), search_id, task_index),
        )
        conn.execute(
            'UPDATE searches SET http_requests = http_requests + ?, revision = revision + 1 WHERE id = ?',
            (int(http_attempts), search_id),
        )


def clear_structural_errors() -> None:
    global _structural_error_db_key
    with write_lock:
        _structural_error_keys.clear()
        _structural_error_db_key = str(DB)


def _register_structural_error(code: str, canonical_key: str) -> int:
    """Track distinct query keys hitting the same structural error in the active run."""
    global _structural_error_db_key
    with write_lock:
        db_key = str(DB)
        if _structural_error_db_key != db_key:
            _structural_error_keys.clear()
            _structural_error_db_key = db_key
        bucket = _structural_error_keys.setdefault(code, set())
        bucket.add(canonical_key)
        return len(bucket)


def _deferred_message(count: int) -> str:
    missing = 'Manca una verifica' if count == 1 else f'Mancano {count} verifiche'
    return f'{missing}. Risultati parziali salvati. Scegli Riprendi per riprovare solo le richieste rimaste.'


def _defer_task(
    search_id: str,
    task_index: int,
    task,
    *,
    outcome: str,
    diagnostic: SourceDiagnostic | None,
    offers: list[dict] | None = None,
    http_attempts: int = 0,
    suspend_source: bool = False,
) -> None:
    code = diagnostic.code if diagnostic is not None else outcome
    detail_json = json.dumps(diagnostic.to_dict()) if diagnostic is not None else None
    with write_lock, db() as conn, _tx(conn):
        cur = conn.execute(
            """
            UPDATE search_tasks
            SET status = 'deferred', outcome = ?, attempts = attempts + ?,
                error_code = ?, error_detail_json = ?
            WHERE search_id = ? AND task_index = ? AND status = 'pending'
            """,
            (outcome, int(http_attempts), code, detail_json, search_id, task_index),
        )
        if cur.rowcount == 0:
            return
        if offers:
            _insert_offers(conn, search_id, offers, task_index=task_index)
        conn.execute(
            'UPDATE searches SET http_requests = http_requests + ?, revision = revision + 1 WHERE id = ?',
            (int(http_attempts), search_id),
        )
        if outcome == OUTCOME_CALLBACK_ERROR:
            # A burst is often transient. Give this search time to recover without
            # holding a worker slot or suspending other searches.
            state = _callback_recovery.setdefault(search_id, _CallbackRecovery())
            state.failures += 1
            if state.failures % CALLBACK_FAILURE_LIMIT or not conn.execute(
                "SELECT 1 FROM search_tasks WHERE search_id = ? AND status = 'pending' LIMIT 1", (search_id,)
            ).fetchone():
                return
            step = state.failures // CALLBACK_FAILURE_LIMIT - 1
            if step < len(CALLBACK_BACKOFF):
                state.retry_at = time.monotonic() + CALLBACK_BACKOFF[step]
            else:
                # No valid response even after all progressively longer pauses.
                conn.execute(
                    """
                    UPDATE searches SET status = 'blocked', error = ?, error_code = 'callback_recovery_exhausted',
                        error_detail_json = ?, revision = revision + 1 WHERE id = ? AND status = 'running'
                    """,
                    ('Google Flights non risponde dopo più pause e tentativi automatici. '
                     'Avanzamento salvato. Puoi riprendere più tardi.', detail_json, search_id),
                )
        elif suspend_source:
            msg = (
                f'Due chiavi distinte hanno restituito lo stesso errore strutturale ({code}). '
                'Nuove richieste sospese: risultati parziali salvati, puoi riprendere più tardi.'
            )
            conn.execute(
                """
                UPDATE searches
                SET status = 'blocked', error = ?, error_code = ?, error_detail_json = ?,
                    revision = revision + 1
                WHERE status = 'running'
                """,
                (msg, f'structural_error_threshold:{code}', detail_json),
            )
        else:
            # Finalization belongs to the worker after all in-flight results commit.
            if search_id in _callback_recovery:
                _callback_recovery[search_id].failures = 0
            return
    _notify_rate_waiters()


def _record_task_error(
    search_id: str,
    message: str,
    *,
    error_code: str | None = None,
    diagnostic: SourceDiagnostic | None = None,
    global_block: bool = False,
) -> None:
    detail_json = json.dumps(diagnostic.to_dict()) if diagnostic is not None else None
    code = error_code or (diagnostic.code if diagnostic is not None else 'source_error')
    with write_lock, db() as conn:
        with _tx(conn):
            if global_block:
                conn.execute(
                    """
                    UPDATE searches
                    SET status = 'blocked', error = ?, error_code = ?, error_detail_json = ?,
                        revision = revision + 1
                    WHERE status = 'running'
                    """,
                    (message, code, detail_json),
                )
            else:
                conn.execute(
                    """
                    UPDATE searches
                    SET status = 'blocked', error = ?, error_code = ?, error_detail_json = ?,
                        revision = revision + 1
                    WHERE id = ? AND status = 'running'
                    """,
                    (message, code, detail_json, search_id),
                )
    _notify_rate_waiters()


# ---------------------------------------------------------------------------
# Querying, Coalescence, and Rate Limiting
# ---------------------------------------------------------------------------

def cache_key(t) -> str:
    return json.dumps(['flight-groups-v2', *t])


def _cache_cutoff(not_before: float = 0.0) -> float:
    # Concurrent searches can share a response received after both started.
    return max(time.time() - CACHE_TTL, not_before)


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


def _get_http_client():
    """Return a shared persistent HTTP/2 client with cookie jar, or instantiate a test mock cleanly."""
    global _shared_client, _shared_client_factory
    factory = Client
    with _client_lock:
        if _shared_client is None or _shared_client_factory is not factory:
            if factory is _REAL_CLIENT_CLASS:
                instance = factory(
                    impersonate='chrome_145',
                    impersonate_os='windows',
                    cookie_store=True,
                    referer=True,
                    timeout=40,
                    cookies={'SOCS': 'CAI'},
                )
            else:
                instance = factory(impersonate='chrome_145', timeout=40)
            _shared_client = instance
            _shared_client_factory = factory
        return _shared_client


def _reset_http_client(failed_client=None) -> None:
    global _shared_client, _shared_client_factory
    with _client_lock:
        if failed_client is None or _shared_client is failed_client:
            _shared_client = None
            _shared_client_factory = None


def _adaptive_scale(recent_3m: int, recent_10m: int) -> float:
    """Scale launch spacing smoothly during long or back-to-back searches to stay below source rate walls."""
    if recent_3m >= 165 or recent_10m >= 290:
        return 3.5
    if recent_3m >= 115 or recent_10m >= 210:
        return 2.4
    if recent_3m >= 60 or recent_10m >= 130:
        return 1.55
    return 1.0


def _estimate_pacing_seconds(network_tasks: int) -> int:
    if network_tasks <= 1 or REQUEST_INTERVAL <= 0:
        return 0
    total = 0.0
    for idx in range(1, network_tasks):
        # Approximate rolling counts at step idx for realistic estimate display.
        recent_3m = min(idx, 175)
        recent_10m = min(idx, 320)
        total += REQUEST_INTERVAL * _adaptive_scale(recent_3m, recent_10m)
    return round(total)


def _prune_launch_history(now: float) -> tuple[int, int]:
    cutoff_10m = now - 600.0
    while _launch_history and _launch_history[0] <= cutoff_10m:
        _launch_history.popleft()
    cutoff_3m = now - 180.0
    # Admissions are monotonic, including the retries during recovery.
    recent_3m = len(_launch_history) - bisect_right(_launch_history, cutoff_3m)
    return recent_3m, len(_launch_history)


def _sample_jitter(base_interval: float, recent_3m: int) -> float:
    if base_interval <= 0 or Client is not _REAL_CLIENT_CLASS:
        return 0.0
    jitter = random.uniform(0.0, JITTER_RATIO * base_interval)
    # Add a brief periodic breather during sustained multi-search runs to avoid uniform burst signatures.
    if recent_3m > 0 and recent_3m % 50 == 0:
        jitter += 1.25 * base_interval
    return jitter


def _pace_source_recovery(pause: float) -> None:
    global source_pause_until, source_recovery_until
    with rate_cond:
        now_mono = time.monotonic()
        source_pause_until = max(source_pause_until, now_mono + pause)
        source_recovery_until = max(source_recovery_until, source_pause_until + RECOVERY_DURATION)


def _parse_retry_after(retry_after: str | None) -> float | None:
    value = str(retry_after or '').strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdigit():
            return max(0.0, float(int(value)))
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=dt.timezone.utc)
        return max(0.0, until.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _verification_pause(retry_after: str | None) -> float:
    parsed = _parse_retry_after(retry_after)
    if parsed is None:
        return VERIFICATION_PAUSE
    return max(VERIFICATION_PAUSE, parsed)


def restore_source_state(conn: sqlite3.Connection | None = None, *, force: bool = True) -> dict:
    """Restore persisted global source pause and recovery windows from SQLite."""
    global source_pause_until, source_recovery_until
    global source_pause_code, source_pause_reason, source_pause_http_status
    global source_pause_retry_after, source_pause_source, source_pause_updated_at
    global _source_state_db_key

    def _read_row(c: sqlite3.Connection):
        return c.execute(
            """
            SELECT paused_until, recovery_until, pause_code, pause_reason,
                   pause_http_status, pause_retry_after, pause_source, updated_at
            FROM source_state
            WHERE id = 1
            """
        ).fetchone()

    if conn is not None:
        row = _read_row(conn)
    else:
        with db() as c:
            row = _read_row(c)

    now_wall = time.time()
    now_mono = time.monotonic()
    with rate_cond:
        _source_state_db_key = str(DB)
        if not row:
            if force:
                source_pause_until = 0.0
                source_recovery_until = 0.0
                source_pause_code = None
                source_pause_reason = None
                source_pause_http_status = None
                source_pause_retry_after = None
                source_pause_source = None
                source_pause_updated_at = 0.0
            return {'remaining': max(0.0, source_pause_until - now_mono)}

        paused_until_wall, recovery_until_wall, p_code, p_reason, p_status, p_ra, p_src, updated_at = row
        rem_pause = max(0.0, float(paused_until_wall or 0.0) - now_wall)
        rem_recovery = max(0.0, float(recovery_until_wall or 0.0) - now_wall)
        if rem_pause > 0:
            source_pause_until = now_mono + rem_pause
            source_recovery_until = max(source_pause_until, now_mono + rem_recovery)
            source_pause_code = p_code
            source_pause_reason = p_reason
            source_pause_http_status = p_status
            source_pause_retry_after = p_ra
            source_pause_source = p_src
            source_pause_updated_at = float(updated_at or 0.0)
        elif rem_recovery > 0:
            if force:
                source_pause_until = 0.0
                source_pause_code = None
                source_pause_reason = None
                source_pause_http_status = None
                source_pause_retry_after = None
                source_pause_source = None
            source_recovery_until = now_mono + rem_recovery
            source_pause_updated_at = float(updated_at or 0.0)
        elif force:
            source_pause_until = 0.0
            source_recovery_until = 0.0
            source_pause_code = None
            source_pause_reason = None
            source_pause_http_status = None
            source_pause_retry_after = None
            source_pause_source = None
            source_pause_updated_at = float(updated_at or 0.0)
        return {
            'remaining': max(0.0, source_pause_until - now_mono),
            'code': source_pause_code if source_pause_until > now_mono else None,
            'reason': source_pause_reason if source_pause_until > now_mono else None,
            'http_status': source_pause_http_status if source_pause_until > now_mono else None,
            'retry_after': source_pause_retry_after if source_pause_until > now_mono else None,
            'source': source_pause_source if source_pause_until > now_mono else None,
            'updated_at': source_pause_updated_at,
        }


def _ensure_source_state_loaded(conn: sqlite3.Connection | None = None) -> None:
    if _source_state_db_key != str(DB):
        restore_source_state(conn, force=False)


def _current_source_pause(conn: sqlite3.Connection | None = None) -> dict:
    _ensure_source_state_loaded(conn)
    with rate_cond:
        now_mono = time.monotonic()
        rem = max(0.0, source_pause_until - now_mono)
        if rem > 0:
            return {
                'remaining': rem,
                'code': source_pause_code,
                'reason': source_pause_reason,
                'http_status': source_pause_http_status,
                'retry_after': source_pause_retry_after,
                'source': source_pause_source or 'internal_limit',
                'updated_at': source_pause_updated_at,
            }
        return {
            'remaining': 0.0,
            'code': None,
            'reason': None,
            'http_status': None,
            'retry_after': None,
            'source': None,
            'updated_at': source_pause_updated_at,
        }


def _persist_source_pause(
    pause: float,
    *,
    recovery: bool,
    code: str,
    reason: str,
    http_status: int | None = None,
    retry_after: float | None = None,
    pause_source: str = 'internal_limit',
    global_block: bool = False,
    diagnostic: SourceDiagnostic | None = None,
) -> None:
    global source_pause_until, source_recovery_until
    global source_pause_code, source_pause_reason, source_pause_http_status
    global source_pause_retry_after, source_pause_source, source_pause_updated_at
    global _source_state_db_key

    now_mono = time.monotonic()
    now_wall = time.time()
    with rate_cond:
        source_pause_until = max(source_pause_until, now_mono + max(0.0, pause))
        if recovery:
            source_recovery_until = max(source_recovery_until, source_pause_until + RECOVERY_DURATION)
        source_pause_code = code
        source_pause_reason = reason
        source_pause_http_status = http_status
        source_pause_retry_after = retry_after
        source_pause_source = pause_source
        source_pause_updated_at = now_wall
        _source_state_db_key = str(DB)
        paused_until_wall = now_wall + max(0.0, source_pause_until - now_mono)
        recovery_until_wall = now_wall + max(0.0, source_recovery_until - now_mono)
        rate_cond.notify_all()

    detail_json = json.dumps(diagnostic.to_dict()) if diagnostic is not None else None
    with write_lock, db() as conn, _tx(conn):
        conn.execute(
            """
            INSERT OR REPLACE INTO source_state (
                id, paused_until, recovery_until, pause_code, pause_reason,
                pause_http_status, pause_retry_after, pause_source, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                paused_until_wall,
                recovery_until_wall,
                code,
                reason,
                http_status,
                retry_after,
                pause_source,
                now_wall,
            ),
        )
        if global_block:
            conn.execute(
                """
                UPDATE searches
                SET status = 'blocked', error = ?, error_code = ?, error_detail_json = ?,
                    revision = revision + 1
                WHERE status = 'running'
                """,
                (reason, code, detail_json),
            )
    _notify_rate_waiters()


def _wait_for_source(should_continue):
    global last_call
    _ensure_source_state_loaded()
    jitter: float | None = None
    with rate_cond:
        if last_call is None:
            _launch_history.clear()
        while True:
            if should_continue is not None and not should_continue():
                raise TaskAborted()
            now = time.monotonic()
            recent_3m, recent_10m = _prune_launch_history(now)
            if now < source_recovery_until:
                base_interval = max(REQUEST_INTERVAL, RECOVERY_INTERVAL)
            else:
                base_interval = REQUEST_INTERVAL * _adaptive_scale(recent_3m, recent_10m)
            if jitter is None:
                jitter = _sample_jitter(base_interval, recent_3m)
            interval = base_interval + jitter
            wait = 0.0 if last_call is None else interval - (now - last_call)
            wait = max(wait, source_pause_until - now)
            if wait <= 0:
                # Admit the prepared request in the same order as status changes.
                with write_lock:
                    if should_continue is not None and not should_continue():
                        raise TaskAborted()
                    admitted = time.monotonic()
                    last_call = admitted
                    _launch_history.append(admitted)
                break
            rate_cond.wait(timeout=min(wait, 60))


def _request_flights_result(params, should_continue, *, expected=None, on_http_attempt=None) -> SourceParseResult:
    global source_pause_until, source_pause_code, source_pause_reason, source_pause_source
    exp_o = expected[0] if expected else None
    exp_d = expected[1] if expected else None
    exp_day = expected[2] if expected else None
    exp_ret = expected[3] if expected else None
    key = tuple(expected) if expected else None

    for attempt_idx in range(2):
        attempt_num = attempt_idx + 1
        _wait_for_source(should_continue)
        if on_http_attempt is not None:
            on_http_attempt()
        client = _get_http_client()
        try:
            if Client is _REAL_CLIENT_CLASS:
                res = client.get('https://www.google.com/travel/flights', params=params)
            else:
                res = client.get(
                    'https://www.google.com/travel/flights',
                    params=params,
                    headers={'Cookie': 'SOCS=CAI'},
                )
        except Exception:
            _reset_http_client(client)
            raise
        final_url = urlsplit(str(getattr(res, 'url', '')))
        html = res.text
        headers = getattr(res, 'headers', None) or {}
        retry_after = headers.get('retry-after') or headers.get('Retry-After')
        parsed_ra = _parse_retry_after(retry_after)

        if res.status_code in (429, 403) or final_url.path.startswith('/sorry/') or 'unusual traffic' in html.lower():
            _reset_http_client(client)
            pause = _verification_pause(retry_after)
            pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra >= VERIFICATION_PAUSE) else 'internal_limit'
            code = 'rate_limit_429' if res.status_code == 429 else ('forbidden_403' if res.status_code == 403 else 'traffic_verification')
            msg = 'Google ha limitato le richieste. Ricerca sospesa: riprova più tardi.'
            diag = SourceDiagnostic(
                outcome=OUTCOME_RESTRICTION,
                code=code,
                attempt=attempt_num,
                key=key,
                fields=('http',),
                http_status=res.status_code,
                retry_after_seconds=parsed_ra,
                message=msg,
            )
            _persist_source_pause(
                pause,
                recovery=True,
                code=code,
                reason=msg,
                http_status=res.status_code,
                retry_after=parsed_ra,
                pause_source=pause_src,
                global_block=True,
                diagnostic=diag,
            )
            raise RateLimitError(msg, diagnostic=diag)

        if final_url.hostname == 'consent.google.com':
            _reset_http_client(client)
            pause = _verification_pause(retry_after)
            pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra >= VERIFICATION_PAUSE) else 'internal_limit'
            msg = 'Google richiede il consenso. Ricerca sospesa.'
            diag = SourceDiagnostic(
                outcome=OUTCOME_RESTRICTION,
                code='consent_required',
                attempt=attempt_num,
                key=key,
                fields=('url',),
                http_status=res.status_code,
                retry_after_seconds=parsed_ra,
                message=msg,
            )
            _persist_source_pause(
                pause,
                recovery=True,
                code='consent_required',
                reason=msg,
                http_status=res.status_code,
                retry_after=parsed_ra,
                pause_source=pause_src,
                global_block=True,
                diagnostic=diag,
            )
            raise ConsentRequiredError(msg, diagnostic=diag)

        if res.status_code == 503:
            _reset_http_client(client)
            pause = parsed_ra if (parsed_ra is not None and parsed_ra > 0) else INCOMPLETE_PAGE_PAUSE
            pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra > 0) else 'internal_limit'
            msg = 'Fonte non disponibile: HTTP 503'
            diag = SourceDiagnostic(
                outcome=OUTCOME_RESTRICTION,
                code='http_503',
                attempt=attempt_num,
                key=key,
                fields=('http',),
                http_status=503,
                retry_after_seconds=parsed_ra,
                message=msg,
            )
            _persist_source_pause(
                pause,
                recovery=True,
                code='http_503',
                reason=msg,
                http_status=503,
                retry_after=parsed_ra,
                pause_source=pause_src,
                global_block=True,
                diagnostic=diag,
            )
            raise SourceRestrictionError(msg, diagnostic=diag)

        if res.status_code != 200:
            _reset_http_client(client)
            msg = 'Fonte non disponibile: HTTP ' + str(res.status_code)
            diag = SourceDiagnostic(
                outcome=OUTCOME_UNKNOWN_SCHEMA,
                code=f'http_{res.status_code}',
                attempt=attempt_num,
                key=key,
                fields=('http',),
                http_status=res.status_code,
                message=msg,
            )
            raise SourceResponseError(msg, diagnostic=diag)

        if parse is _DEFAULT_PARSE:
            result = parse_flights_outcome(
                html,
                expected_origin=exp_o,
                expected_destination=exp_d,
                expected_date=exp_day,
                expected_return_date=exp_ret,
                attempt=attempt_num,
            )
        else:
            try:
                custom_flights = parse(html)
            except SourceRestrictionError as exc:
                _reset_http_client(client)
                pause = _verification_pause(retry_after)
                pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra >= VERIFICATION_PAUSE) else 'internal_limit'
                code = exc.diagnostic.code if exc.diagnostic else ('traffic_verification' if isinstance(exc, TrafficVerification) else 'restriction')
                _persist_source_pause(
                    pause,
                    recovery=True,
                    code=code,
                    reason=str(exc),
                    http_status=res.status_code,
                    retry_after=parsed_ra,
                    pause_source=pause_src,
                    global_block=True,
                    diagnostic=exc.diagnostic,
                )
                raise
            except IncompleteFlightsPage as exc:
                _reset_http_client(client)
                with rate_cond:
                    source_pause_until = max(source_pause_until, time.monotonic() + INCOMPLETE_PAGE_PAUSE)
                    source_pause_code = 'incomplete_page'
                    source_pause_reason = str(exc)
                    source_pause_source = 'internal_limit'
                if attempt_idx:
                    diag = SourceDiagnostic(
                        outcome=OUTCOME_INCOMPLETE_PAGE,
                        code='incomplete_page_repeated',
                        attempt=attempt_num,
                        key=key,
                        fields=('script.ds:1',),
                        message='Google Flights ha restituito due pagine incomplete. Avanzamento salvato. Riprova più tardi.',
                    )
                    raise IncompleteFlightsPage(diag.message, diagnostic=diag) from exc
                continue
            outcome = OUTCOME_VERIFIED_OFFERS if custom_flights else OUTCOME_CONFIRMED_EMPTY
            diag = SourceDiagnostic(
                outcome=outcome,
                code='ok' if custom_flights else 'confirmed_empty_custom',
                attempt=attempt_num,
                key=key,
                verified_count=len(custom_flights),
            )
            return SourceParseResult(
                outcome=outcome,
                flights=list(custom_flights),
                diagnostic=diag,
                confirmed_empty=(outcome == OUTCOME_CONFIRMED_EMPTY),
            )

        if result.outcome == OUTCOME_RESTRICTION:
            _reset_http_client(client)
            pause = _verification_pause(retry_after)
            pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra >= VERIFICATION_PAUSE) else 'internal_limit'
            _persist_source_pause(
                pause,
                recovery=True,
                code=result.diagnostic.code,
                reason=result.diagnostic.message,
                http_status=res.status_code,
                retry_after=parsed_ra,
                pause_source=pause_src,
                global_block=True,
                diagnostic=result.diagnostic,
            )
            raise_for_parse_result(result)

        if result.outcome == OUTCOME_INCOMPLETE_PAGE:
            _reset_http_client(client)
            with rate_cond:
                source_pause_until = max(source_pause_until, time.monotonic() + INCOMPLETE_PAGE_PAUSE)
                source_pause_code = 'incomplete_page'
                source_pause_reason = result.diagnostic.message
                source_pause_source = 'internal_limit'
            if attempt_idx:
                diag = SourceDiagnostic(
                    outcome=OUTCOME_INCOMPLETE_PAGE,
                    code='incomplete_page_repeated',
                    attempt=attempt_num,
                    key=key,
                    fields=('script.ds:1',),
                    message='Pagina Google Flights incompleta al secondo tentativo. Avanzamento salvato. Riprova più tardi.',
                )
                raise IncompleteFlightsPage(diag.message, diagnostic=diag)
            continue

        # A provider-side callback failure can be transient. Share the two-attempt
        # budget with incomplete pages and re-enter normal pacing and cancellation.
        if result.outcome == OUTCOME_CALLBACK_ERROR and not attempt_idx:
            continue
        if result.outcome in (OUTCOME_CALLBACK_ERROR, OUTCOME_UNKNOWN_SCHEMA):
            raise_for_parse_result(result)

        return result


def _request_flights(params, should_continue):
    result = _request_flights_result(params, should_continue)
    return raise_for_parse_result(result)


def _fetch_google_offers_detailed(t, should_continue, *, on_http_attempt=None) -> tuple[list[dict], str, SourceDiagnostic]:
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
    result = _request_flights_result(
        params,
        should_continue,
        expected=(o, d, day, ret),
        on_http_attempt=on_http_attempt,
    )

    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    offers = []
    for f in result.flights:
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

    outcome = result.outcome
    diag = result.diagnostic
    if outcome == OUTCOME_PARTIAL_READABLE and not offers:
        outcome = OUTCOME_UNKNOWN_SCHEMA
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code=diag.code,
            attempt=diag.attempt,
            key=(o, d, day, ret),
            fields=diag.fields,
            unpriced_count=diag.unpriced_count,
            unreadable_count=diag.unreadable_count,
            message='Risposta Google non leggibile: nessuna offerta verificabile utilizzabile.',
        )
        raise UnknownSchemaError(diag.message, diagnostic=diag)
    if outcome == OUTCOME_VERIFIED_OFFERS and not offers:
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='flight_route_or_date_mismatch',
            attempt=diag.attempt,
            key=(o, d, day, ret),
            fields=('segments',),
            message='Voli restituiti da Google non coerenti con rotta o data richiesta.',
        )
        raise UnknownSchemaError(diag.message, diagnostic=diag)
    return offers, outcome, diag


def _fetch_google_offers(t, should_continue):
    offers, outcome, diag = _fetch_google_offers_detailed(t, should_continue)
    if outcome == OUTCOME_PARTIAL_READABLE:
        err = PartialSourceResponseError(diag.message, diagnostic=diag)
        err.offers = offers
        raise err
    return offers


def _read_cache_entry(conn: sqlite3.Connection, key: str, not_before: float = 0.0) -> tuple[list[dict], str] | None:
    row = conn.execute(
        """
        SELECT c.data, m.outcome
        FROM cache c
        LEFT JOIN cache_meta m ON m.key = c.key AND m.stamp = c.stamp
        WHERE c.key = ? AND c.stamp > ?
        """,
        (key, _cache_cutoff(not_before)),
    ).fetchone()
    if not row:
        return None
    offers = json.loads(row[0])
    meta_outcome = row[1]
    if meta_outcome:
        return offers, meta_outcome
    if offers:
        return offers, OUTCOME_VERIFIED_OFFERS
    return offers, 'cached_legacy'


def _write_cache_entry(key: str, offers: list[dict], outcome: str) -> None:
    stamp = time.time()
    with write_lock, db() as conn, _tx(conn):
        conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (key, stamp, json.dumps(offers)))
        conn.execute('INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)', (key, stamp, outcome))


def _fetch_query_detailed(
    t,
    should_continue=None,
    *,
    on_http_attempt=None,
    write_cache: bool = True,
    not_before: float = 0.0,
    conn: sqlite3.Connection | None = None,
) -> tuple[list[dict], bool, str, SourceDiagnostic | None]:
    key = cache_key(t)
    if conn is not None:
        hit = _read_cache_entry(conn, key, not_before)
    else:
        with db() as c:
            hit = _read_cache_entry(c, key, not_before)
    if hit is not None:
        offers, cached_outcome = hit
        return offers, True, cached_outcome, None

    offers, outcome, diag = _fetch_google_offers_detailed(t, should_continue, on_http_attempt=on_http_attempt)
    if write_cache and outcome in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS):
        _write_cache_entry(key, offers, outcome)
    return offers, False, outcome, diag


def fetch_query(t, should_continue=None):
    offers, cached, outcome, diag = _fetch_query_detailed(t, should_continue=should_continue)
    if outcome == OUTCOME_PARTIAL_READABLE:
        err = PartialSourceResponseError(
            diag.message if diag else 'Risposta parzialmente leggibile.',
            diagnostic=diag,
        )
        err.offers = offers
        raise err
    return offers, cached


_DEFAULT_FETCH_QUERY = fetch_query


def _query_detailed(t, should_continue=None, *, on_http_attempt=None, write_cache: bool = True):
    key = cache_key(t)
    with _coalesce_lock(key):
        if should_continue is not None and not should_continue():
            raise TaskAborted()
        return _fetch_query_detailed(
            t,
            should_continue=should_continue,
            on_http_attempt=on_http_attempt,
            write_cache=write_cache,
        )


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
    clear_structural_errors()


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
# Worker, Safe Split Return-Leg Pruning & Task Execution
# ---------------------------------------------------------------------------

def _is_outbound_key(parameters: dict, origin: str, destination: str, dep_date: str) -> bool:
    origins = set(parameters.get('origins') or ())
    destinations = set(parameters.get('destinations') or ())
    start = parameters.get('start') or ''
    end = parameters.get('end') or ''
    return (
        origin in origins
        and destination in destinations
        and origin != destination
        and start <= dep_date <= end
    )


def _analyze_split_dependencies(
    conn: sqlite3.Connection,
    search_id: str,
    parameters: dict,
    busy: list[int],
) -> tuple[list[int], set[int], bool]:
    """Identify superfluous split return legs and return legs waiting on pending outbounds.

    A return-only one-way leg is superfluous ONLY when:
    - roundtrip is True,
    - the key is NOT also needed as an outbound leg,
    - it has at least one compatible outbound key under (origins, destinations, start..end, min..max, openjaw, alternate),
    - EVERY compatible outbound key completed with outcome == 'confirmed_empty'.
    """
    if not parameters.get('roundtrip', True):
        return [], set(), False

    has_pending_ow = conn.execute(
        "SELECT 1 FROM search_tasks WHERE search_id = ? AND ret_date = '' AND status = 'pending' LIMIT 1",
        (search_id,),
    ).fetchone()
    if not has_pending_ow:
        return [], set(), False

    rows = conn.execute(
        """
        SELECT task_index, origin, destination, dep_date, status, outcome
        FROM search_tasks
        WHERE search_id = ? AND ret_date = ''
        """,
        (search_id,),
    ).fetchall()
    if not rows:
        return [], set(), False

    origins = list(parameters.get('origins') or ())
    destinations = list(parameters.get('destinations') or ())
    origins_set = set(origins)
    destinations_set = set(destinations)
    start_str = parameters.get('start') or ''
    end_str = parameters.get('end') or ''
    if not origins or not destinations or not start_str or not end_str:
        return [], set(), False
    start_ord = dt.date.fromisoformat(start_str).toordinal()
    end_ord = dt.date.fromisoformat(end_str).toordinal()
    min_nights = int(parameters.get('min') or 1)
    max_nights = int(parameters.get('max') or 90)
    openjaw = bool(parameters.get('openjaw', False))
    alternate = bool(parameters.get('alternate', False))
    busy_set = set(busy)

    ow_map: dict[tuple[str, str, str], tuple[int, str, str | None]] = {}
    busy_outbound_exists = False
    for idx, o, d, day, status, outcome in rows:
        ow_map[(o, d, day)] = (idx, status, outcome)
        if (
            idx in busy_set
            and status == 'pending'
            and o in origins_set
            and d in destinations_set
            and o != d
            and start_str <= day <= end_str
        ):
            busy_outbound_exists = True

    date_iso_cache: dict[int, str] = {}

    def _ord_iso(ordinal: int) -> str:
        val = date_iso_cache.get(ordinal)
        if val is None:
            val = dt.date.fromordinal(ordinal).isoformat()
            date_iso_cache[ordinal] = val
        return val

    superfluous_indices: list[int] = []
    wait_for_outbound_indices: set[int] = set()

    # Flexible returns on the same day often depend on exactly the same set of
    # outbounds. Evaluate that set once per snapshot, including after a retry.
    return_groups: dict[tuple[str, str, str], list[int]] = {}
    for idx, ro, rd, rday, status, _ in rows:
        if status != 'pending' or idx in busy_set:
            continue
        # Never prune or delay a key that is also needed as an outbound leg (handles overlapping airports).
        if ro in origins_set and rd in destinations_set and ro != rd and start_str <= rday <= end_str:
            continue
        group = ('' if openjaw else ro, '' if alternate else rd, rday)
        return_groups.setdefault(group, []).append(idx)

    for (ro, rd, rday), indices in return_groups.items():
        compat_origins = origins if alternate else ([rd] if rd in origins_set else [])
        compat_dests = destinations if openjaw else ([ro] if ro in destinations_set else [])
        if not compat_origins or not compat_dests:
            continue
        rday_ord = dt.date.fromisoformat(rday).toordinal()
        lo_ord = max(start_ord, rday_ord - max_nights)
        hi_ord = min(end_ord, rday_ord - min_nights)
        if lo_ord > hi_ord:
            # No compatible outbound dates: never vacuously mark superfluous.
            continue

        compat_count = 0
        all_confirmed_empty = True
        has_verified_offer = False
        has_pending_outbound = False

        for o in compat_origins:
            for d in compat_dests:
                if o == d:
                    continue
                for d_ord in range(lo_ord, hi_ord + 1):
                    compat_count += 1
                    entry = ow_map.get((o, d, _ord_iso(d_ord)))
                    if entry is None:
                        all_confirmed_empty = False
                        continue
                    _, dep_status, dep_outcome = entry
                    if dep_status != 'done' or dep_outcome != OUTCOME_CONFIRMED_EMPTY:
                        all_confirmed_empty = False
                    if dep_status == 'done' and dep_outcome == OUTCOME_VERIFIED_OFFERS:
                        has_verified_offer = True
                    if dep_status == 'pending':
                        has_pending_outbound = True

        if compat_count == 0:
            continue
        if all_confirmed_empty:
            superfluous_indices.extend(indices)
        elif not has_verified_offer and has_pending_outbound:
            wait_for_outbound_indices.update(indices)

    return superfluous_indices, wait_for_outbound_indices, busy_outbound_exists


def _mark_superfluous_tasks(conn: sqlite3.Connection, search_id: str, indices: list[int]) -> int:
    if not indices:
        return 0
    now_wall = time.time()
    marked = 0
    with write_lock, _tx(conn):
        row = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
        if not row or row[0] != 'running':
            return 0
        for idx in indices:
            cur = conn.execute(
                """
                UPDATE search_tasks
                SET status = 'superfluous', outcome = 'superfluous_no_outbound', completed_at = ?
                WHERE search_id = ? AND task_index = ? AND status = 'pending'
                """,
                (now_wall, search_id, idx),
            )
            marked += cur.rowcount
        if marked > 0:
            conn.execute(
                """
                UPDATE searches
                SET done = done + ?,
                    revision = revision + 1,
                    status = CASE
                        WHEN status = 'running' AND done + ? >= total_tasks THEN 'complete'
                        ELSE status
                    END
                WHERE id = ?
                """,
                (marked, marked, search_id),
            )
    return marked


def _finalize_if_no_pending(conn: sqlite3.Connection, search_id: str, busy_count: int) -> None:
    if busy_count > 0 or in_flight_count(search_id) > 0:
        return
    with write_lock, _tx(conn):
        row = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
        if not row or row[0] != 'running':
            return
        counts = _task_counts(conn, search_id)
        if counts['pending']:
            return
        if counts['deferred'] == 0:
            conn.execute(
                "UPDATE searches SET status = 'complete', revision = revision + 1 WHERE id = ? AND status = 'running'",
                (search_id,),
            )
        else:
            # Retry only unavailable callbacks, after all untouched routes. Never
            # requeue verified, pruned, or structurally unreadable responses here.
            state = _callback_recovery.get(search_id)
            if state and state.retry_round < len(CALLBACK_BACKOFF):
                queued = conn.execute(
                    """
                    UPDATE search_tasks SET status = 'pending', error_code = NULL, error_detail_json = NULL
                    WHERE search_id = ? AND status = 'deferred' AND outcome = ?
                    """,
                    (search_id, OUTCOME_CALLBACK_ERROR),
                ).rowcount
                if queued:
                    state.retry_at = max(state.retry_at, time.monotonic() + CALLBACK_BACKOFF[state.retry_round])
                    state.retry_round += 1
                    conn.execute('UPDATE searches SET revision = revision + 1 WHERE id = ?', (search_id,))
                    wake_worker()
                    return
            msg = _deferred_message(counts['deferred'])
            conn.execute(
                """
                UPDATE searches
                SET status = 'blocked', error = ?, error_code = 'deferred_keys_remaining',
                    revision = revision + 1
                WHERE id = ? AND status = 'running'
                """,
                (msg, search_id),
            )


def run_task(
    search_id: str,
    index: int,
    task,
    stop: threading.Event | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    _mark_in_flight(search_id, index)
    http_attempts = 0

    def _on_http_attempt() -> None:
        nonlocal http_attempts
        http_attempts += 1

    try:
        with (db() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute(
                """
                SELECT s.status, t.status, s.started_at, s.parameters_json
                FROM searches s
                JOIN search_tasks t ON t.search_id = s.id AND t.task_index = ?
                WHERE s.id = ?
                """,
                (index, search_id),
            ).fetchone()
            if not row or row[0] != 'running' or row[1] != 'pending':
                return

            def should_continue():
                return (
                    (stop is None or not stop.is_set())
                    and not _callback_wait(search_id)
                    and _search_is_running(search_id, conn=conn)
                )

            if query is _DEFAULT_QUERY and fetch_query is _DEFAULT_FETCH_QUERY:
                key = cache_key(task)
                with _coalesce_lock(key):
                    if not should_continue():
                        raise TaskAborted()
                    offers, cached, outcome, diag = _fetch_query_detailed(
                        task,
                        should_continue=should_continue,
                        on_http_attempt=_on_http_attempt,
                        write_cache=False,
                        not_before=row[2] if json.loads(row[3]).get('refresh_prices') else 0.0,
                        conn=conn,
                    )
                    if outcome == OUTCOME_PARTIAL_READABLE:
                        code = diag.code if diag is not None else 'partial_readable'
                        distinct_count = _register_structural_error(code, key)
                        _defer_task(
                            search_id,
                            index,
                            task,
                            outcome=OUTCOME_PARTIAL_READABLE,
                            diagnostic=diag,
                            offers=offers,
                            http_attempts=http_attempts,
                            suspend_source=(distinct_count >= 2),
                        )
                        return
                    cache_entry = (
                        (key, outcome)
                        if not cached and outcome in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS)
                        else None
                    )
                    # Preserve results of already-launched requests even if the search was cancelled or blocked mid-flight.
                    _complete_task(
                        search_id,
                        index,
                        offers,
                        cached,
                        outcome=outcome,
                        http_attempts=http_attempts,
                        cache_entry=cache_entry,
                        conn=conn,
                    )
            else:
                if query is _DEFAULT_QUERY:
                    offers, cached = query(task, should_continue=should_continue)
                else:
                    offers, cached = query(task)
                outcome = OUTCOME_VERIFIED_OFFERS if offers else ('cached_legacy' if cached else 'empty_unclassified')
                attempts_delta = 0 if cached else (http_attempts or 1)
                _complete_task(
                    search_id,
                    index,
                    offers,
                    cached,
                    outcome=outcome,
                    http_attempts=attempts_delta,
                    conn=conn,
                )
    except TaskAborted:
        _increment_task_attempts(search_id, index, http_attempts)
        return
    except PartialSourceResponseError as exc:
        partial_offers = list(getattr(exc, 'offers', None) or ())
        code = exc.diagnostic.code if exc.diagnostic is not None else 'partial_readable'
        distinct_count = _register_structural_error(code, cache_key(task))
        _defer_task(
            search_id,
            index,
            task,
            outcome=OUTCOME_PARTIAL_READABLE,
            diagnostic=exc.diagnostic,
            offers=partial_offers,
            http_attempts=http_attempts,
            suspend_source=(distinct_count >= 2),
        )
    except CallbackStatusError as exc:
        _defer_task(
            search_id, index, task, outcome=OUTCOME_CALLBACK_ERROR,
            diagnostic=exc.diagnostic, http_attempts=http_attempts,
        )
    except UnknownSchemaError as exc:
        if isinstance(exc, MissingDatasetError):
            _increment_task_attempts(search_id, index, http_attempts)
            _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic)
            return
        code = exc.diagnostic.code if exc.diagnostic is not None else 'unknown_schema'
        distinct_count = _register_structural_error(code, cache_key(task))
        _defer_task(
            search_id,
            index,
            task,
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            diagnostic=exc.diagnostic,
            offers=None,
            http_attempts=http_attempts,
            suspend_source=(distinct_count >= 2),
        )
    except SourceRestrictionError as exc:
        _increment_task_attempts(search_id, index, http_attempts)
        _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic, global_block=True)
    except SourceResponseError as exc:
        _increment_task_attempts(search_id, index, http_attempts)
        _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic)
    except Exception as exc:
        _increment_task_attempts(search_id, index, http_attempts)
        _record_task_error(search_id, str(exc))
    finally:
        _clear_in_flight(search_id, index)
        wake_worker()


def _next_tasks(conn: sqlite3.Connection, search_id: str, busy: list[int]) -> deque:
    """Prune superfluous split returns, consume fresh cache hits, and return prioritized network candidates."""
    meta_row = conn.execute(
        'SELECT status, parameters_json, started_at FROM searches WHERE id = ?',
        (search_id,),
    ).fetchone()
    if not meta_row or meta_row[0] != 'running':
        return deque()
    parameters = json.loads(meta_row[1])

    superfluous_indices, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
        conn, search_id, parameters, busy
    )
    if superfluous_indices:
        _mark_superfluous_tasks(conn, search_id, superfluous_indices)
        status_after = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
        if not status_after or status_after[0] != 'running':
            return deque()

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

    # If return-only one-way legs are waiting on pending compatible outbounds, fetch ready outbounds
    # and round-trip tasks before delayed return-only legs so confirmed-empty routes prune cleanly.
    if wait_for_outbound and any(r[0] in wait_for_outbound for r in rows):
        ow_rows = conn.execute(
            f"""
            SELECT task_index, origin, destination, dep_date, ret_date
            FROM search_tasks
            WHERE search_id = ? AND status = 'pending' AND ret_date = '' {exclude}
            ORDER BY task_index
            """,
            (search_id, *busy),
        ).fetchall()
        ready_ow = [r for r in ow_rows if r[0] not in wait_for_outbound]
        delayed_ow = [r for r in ow_rows if r[0] in wait_for_outbound]
        prioritized = list(ready_ow[:CACHE_BATCH_SIZE])
        if len(prioritized) < CACHE_BATCH_SIZE:
            rt_rows = conn.execute(
                f"""
                SELECT task_index, origin, destination, dep_date, ret_date
                FROM search_tasks
                WHERE search_id = ? AND status = 'pending' AND ret_date != '' {exclude}
                ORDER BY task_index LIMIT ?
                """,
                (search_id, *busy, CACHE_BATCH_SIZE - len(prioritized)),
            ).fetchall()
            prioritized.extend(rt_rows)
        if len(prioritized) < CACHE_BATCH_SIZE:
            prioritized.extend(delayed_ow[: CACHE_BATCH_SIZE - len(prioritized)])
        rows = prioritized

    # Once we reach round-trip tasks (beyond initial probes), prioritize routes whose one-way legs are cheapest
    # and defer empty-leg routes to the tail so budget-friendly round-trip fares surface first (never excluding A/R).
    if any(r[4] and r[0] >= 3 for r in rows) and not any(r[4] == '' for r in rows):
        has_ow_offers = conn.execute(
            "SELECT 1 FROM search_offers WHERE search_id = ? AND kind = 'oneway' LIMIT 1",
            (search_id,),
        ).fetchone()
        if has_ow_offers:
            t_exclude = ''
            if busy:
                t_exclude = 'AND t.task_index NOT IN (' + ','.join('?' for _ in busy) + ')'
            rows = conn.execute(
                f"""
                WITH leg_min AS (
                    SELECT origin, destination, dep_date, MIN(price) AS min_price
                    FROM search_offers
                    WHERE search_id = ? AND kind = 'oneway'
                    GROUP BY origin, destination, dep_date
                )
                SELECT t.task_index, t.origin, t.destination, t.dep_date, t.ret_date
                FROM search_tasks t
                LEFT JOIN leg_min out_leg
                  ON out_leg.origin = t.origin
                 AND out_leg.destination = t.destination
                 AND out_leg.dep_date = t.dep_date
                LEFT JOIN leg_min ret_leg
                  ON ret_leg.origin = t.destination
                 AND ret_leg.destination = t.origin
                 AND ret_leg.dep_date = t.ret_date
                WHERE t.search_id = ? AND t.status = 'pending' {t_exclude}
                ORDER BY
                  CASE
                    WHEN t.ret_date = '' OR t.task_index < 3 THEN 0
                    WHEN out_leg.min_price IS NOT NULL AND ret_leg.min_price IS NOT NULL THEN 1
                    WHEN out_leg.min_price IS NOT NULL OR ret_leg.min_price IS NOT NULL THEN 2
                    ELSE 3
                  END ASC,
                  CASE
                    WHEN t.ret_date = '' OR t.task_index < 3 THEN t.task_index
                    ELSE COALESCE(out_leg.min_price, 0) + COALESCE(ret_leg.min_price, 0)
                  END ASC,
                  t.task_index ASC
                LIMIT ?
                """,
                (search_id, search_id, *busy, CACHE_BATCH_SIZE),
            ).fetchall()

    candidates = [(row[0], row[1:], cache_key(row[1:])) for row in rows]
    keys = [key for _, _, key in candidates]
    placeholders = ','.join('?' for _ in keys)
    cached_rows = conn.execute(
        f"""
        SELECT c.key, c.data, m.outcome
        FROM cache c
        LEFT JOIN cache_meta m ON m.key = c.key AND m.stamp = c.stamp
        WHERE c.key IN ({placeholders}) AND c.stamp > ?
        """,
        (*keys, _cache_cutoff(meta_row[2] if parameters.get('refresh_prices') else 0.0)),
    ).fetchall()
    cached = {r[0]: (r[1], r[2]) for r in cached_rows}
    if cached:
        consumed_confirmed_empty_ow = False
        with write_lock, _tx(conn):
            status = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
            if not status or status[0] != 'running':
                return deque()
            completed_at = time.time()
            for index, task_tuple, key in candidates:
                if key in cached:
                    raw_data, meta_outcome = cached[key]
                    offers = json.loads(raw_data)
                    if meta_outcome:
                        outcome = meta_outcome
                    elif offers:
                        outcome = OUTCOME_VERIFIED_OFFERS
                    else:
                        outcome = 'cached_legacy'
                    if outcome == OUTCOME_CONFIRMED_EMPTY and task_tuple[3] == '':
                        consumed_confirmed_empty_ow = True
                    _store_task_result(
                        conn,
                        search_id,
                        index,
                        offers,
                        True,
                        completed_at,
                        outcome=outcome,
                        http_attempts=0,
                    )
        # Immediately prune any return legs unlocked by cached confirmed-empty outbounds.
        if consumed_confirmed_empty_ow:
            extra_superfluous, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
                conn, search_id, parameters, busy
            )
            if extra_superfluous:
                _mark_superfluous_tasks(conn, search_id, extra_superfluous)
                extra_set = set(extra_superfluous)
                candidates = [c for c in candidates if c[0] not in extra_set]
        # More hits may be waiting beyond this window, even while the network pool is full.
        if len(rows) == CACHE_BATCH_SIZE:
            wake_worker()
    uncached = [(index, task) for index, task, key in candidates if key not in cached]
    if not uncached:
        return deque()
    immediate = [(index, task) for index, task in uncached if index not in wait_for_outbound]
    if immediate:
        return deque(immediate)
    if busy_outbound_exists:
        return deque()
    return deque(uncached)


def worker(stop: threading.Event) -> None:
    pending: dict[tuple[str, int], tuple[Future[None], sqlite3.Connection]] = {}
    available_connections: list[sqlite3.Connection] = []
    rt_buffers: dict[str, deque] = {}
    rr_last_id: str | None = None
    should_check = True

    # Each task borrows an exclusive connection until its future ends. Close these
    # connections after all executor threads have stopped, including on shutdown.
    with db() as conn, ExitStack() as task_connections, ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while not stop.is_set():
            finished = [key for key, (future, _) in pending.items() if future.done()]
            if finished:
                for key in finished:
                    _, task_conn = pending.pop(key)
                    available_connections.append(task_conn)
                should_check = True

            pause_wait_hint = 0.0
            if should_check:
                worker_wake.clear()
                should_check = False
                active_rows = conn.execute(
                    "SELECT id, resumed_after_pause FROM searches WHERE status = 'running' ORDER BY seq ASC"
                ).fetchall()
                active_set = {r[0] for r in active_rows}
                # Clean up finished searches without taking the database writer
                # lock on each scheduling pass while a long search is recovering.
                stale_recoveries = _callback_recovery.keys() - active_set
                if stale_recoveries:
                    with write_lock:
                        for sid in stale_recoveries:
                            _callback_recovery.pop(sid, None)
                for stale_sid in list(rt_buffers):
                    if stale_sid not in active_set:
                        rt_buffers.pop(stale_sid, None)

                if active_rows:
                    pause_info = _current_source_pause(conn)
                    pause_active = pause_info['remaining'] > 0
                    if pause_active:
                        rt_buffers.clear()
                    active_ids = [r[0] for r in active_rows]
                    resumed_map = {r[0]: float(r[1] or 0.0) for r in active_rows}

                    if rr_last_id in active_ids:
                        start_idx = (active_ids.index(rr_last_id) + 1) % len(active_ids)
                        order = active_ids[start_idx:] + active_ids[:start_idx]
                    else:
                        order = active_ids

                    queues = deque()
                    for sid in order:
                        retry_wait = _callback_wait(sid)
                        if retry_wait > 0:
                            pause_wait_hint = min(pause_wait_hint or retry_wait, retry_wait)
                            continue
                        busy = [idx for s, idx in pending if s == sid]
                        buf = rt_buffers.get(sid)
                        if buf and not pause_active:
                            busy_set = set(busy)
                            while buf and buf[0][0] in busy_set:
                                buf.popleft()
                            if buf:
                                queues.append((sid, buf))
                                continue
                            rt_buffers.pop(sid, None)
                        try:
                            tasks = _next_tasks(conn, sid, busy)
                        except Exception as exc:
                            _record_task_error(sid, str(exc))
                            continue
                        if tasks:
                            if pause_active:
                                if resumed_map[sid] < pause_info['updated_at'] and pause_info['code'] not in (None, 'incomplete_page'):
                                    _record_task_error(
                                        sid,
                                        pause_info['reason'] or 'Fonte temporaneamente in pausa. Riprova più tardi.',
                                        error_code=pause_info['code'] or 'source_paused',
                                    )
                                else:
                                    pause_wait_hint = (
                                        pause_info['remaining']
                                        if pause_wait_hint <= 0
                                        else min(pause_wait_hint, pause_info['remaining'])
                                    )
                            else:
                                # Cache pure Phase-2 round-trip batches so we do not re-sort thousands of RT rows on every single task.
                                if len(tasks) > 1 and all(t[3] != '' and idx >= 3 for idx, t in tasks):
                                    rt_buffers[sid] = tasks
                                queues.append((sid, tasks))
                        else:
                            _finalize_if_no_pending(conn, sid, len(busy))

                    while queues and len(pending) < WORKERS:
                        sid, tasks = queues.popleft()
                        t_idx, task = tasks.popleft()
                        try:
                            task_conn = (
                                available_connections.pop() if available_connections
                                else task_connections.enter_context(db(check_same_thread=False))
                            )
                        except sqlite3.Error as exc:
                            _record_task_error(sid, str(exc))
                            continue
                        _mark_in_flight(sid, t_idx)
                        try:
                            future = pool.submit(run_task, sid, t_idx, task, stop, conn=task_conn)
                            pending[(sid, t_idx)] = (future, task_conn)
                        except Exception:
                            _clear_in_flight(sid, t_idx)
                            raise
                        rr_last_id = sid
                        if tasks:
                            queues.append((sid, tasks))
                        else:
                            rt_buffers.pop(sid, None)

            if stop.is_set():
                break
            timeout = 0.05 if pending else 0.1
            if pause_wait_hint > 0 and not pending:
                timeout = min(60.0, max(0.01, pause_wait_hint))
            signaled = worker_wake.wait(timeout=timeout)
            if signaled or pause_wait_hint > 0:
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


def _cleanup_expired_cache() -> None:
    cutoff = time.time() - (CACHE_TTL * 2)
    with write_lock, db() as conn:
        with _tx(conn):
            conn.execute('DELETE FROM cache WHERE stamp < ?', (cutoff,))
            conn.execute('DELETE FROM cache_meta WHERE stamp < ?', (cutoff,))


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    mark_running_interrupted()
    restore_source_state(force=True)
    _cleanup_expired_cache()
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
app.add_middleware(GZipMiddleware, minimum_size=4096, compresslevel=4)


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
        counts = _task_counts(conn, search_id)
        pause_info = _current_source_pause(conn)
        snapshot = result_snapshot(conn, meta, direct)
        total_results = snapshot.total_results
        max_price = meta['parameters'].get('max_price')
        if max_price is not None:
            total_results = bisect_right(snapshot.entries, max_price, key=lambda entry: entry[0])
        start_idx = (page - 1) * limit
        page_results = materialize_page(conn, snapshot.entries[start_idx : min(start_idx + limit, total_results)])
        previous_best = None
        previous_id = meta['parameters'].get('previous_search_id')
        if previous_id and meta['status'] == 'complete':
            previous = _read_meta(conn, previous_id)
            previous_best = result_snapshot(conn, previous, direct).best_price
            if max_price is not None and previous_best is not None and previous_best > max_price:
                previous_best = None

    total_tasks = meta['total_tasks']
    done = meta['done']
    cached = meta['cached']
    verified_tasks = counts['done']
    superfluous_tasks = counts['superfluous']
    deferred_tasks = counts['deferred']
    pending_tasks = counts['pending']
    http_requests = int(meta.get('http_requests') or 0)

    now_wall = time.time()
    elapsed = max(0.0, now_wall - meta.get('started_at', now_wall))
    network_done = max(0, verified_tasks - cached)
    remaining = max(0, pending_tasks + deferred_tasks)
    anchor = _resume_anchors.get(search_id)
    if anchor is not None:
        anchor_time, anchor_net_done = anchor
        seg_elapsed = max(0.0, now_wall - anchor_time)
        seg_net_done = max(0, network_done - anchor_net_done)
        eta = round(remaining * seg_elapsed / seg_net_done) if seg_net_done else _estimate_pacing_seconds(remaining)
    else:
        eta = round(remaining * elapsed / network_done) if network_done else None
    uncertain = snapshot.uncertain_excluded
    partial_reason = (
        f'Escluse {uncertain} combinazioni con ordine temporale incerto (fuso orario mancante o cambio ora legale).'
        if uncertain > 0
        else None
    )

    wait_seconds = (
        max(0, round(pause_info['remaining']))
        if meta['status'] != 'complete' and pause_info['remaining'] > 0
        else 0
    )
    block_code = meta.get('error_code') or (pause_info['code'] if wait_seconds > 0 else None)
    block_reason = meta.get('error') or (pause_info['reason'] if wait_seconds > 0 else None)
    partial_results = bool(deferred_tasks > 0 or (meta['status'] != 'complete' and done > 0))

    return {
        'id': meta['id'],
        'parameters': meta['parameters'],
        'done': done,
        'started_at': meta['started_at'],
        'cached': cached,
        'status': meta['status'],
        'error': meta['error'],
        'block_code': block_code,
        'block_reason': block_reason,
        'error_detail': meta.get('error_detail'),
        'revision': meta['revision'],
        'in_flight': in_flight,
        'total_tasks': total_tasks,
        'verified_tasks': verified_tasks,
        'superfluous_tasks': superfluous_tasks,
        'deferred_tasks': deferred_tasks,
        'pending_tasks': pending_tasks,
        'http_requests': http_requests,
        'callback_wait_seconds': round(_callback_wait(search_id), 2) if meta['status'] == 'running' else 0,
        'partial_results': partial_results,
        'results': page_results,
        'total_results': total_results,
        'page': page,
        'page_size': limit,
        'best_price': snapshot.best_price if total_results else None,
        'previous_best_price': previous_best,
        'elapsed_seconds': round(elapsed),
        'source_wait_seconds': wait_seconds,
        'source_wait_source': pause_info['source'] if wait_seconds > 0 else None,
        'source_retry_after_seconds': (
            round(pause_info['retry_after'], 3)
            if wait_seconds > 0 and pause_info['retry_after'] is not None
            else None
        ),
        'source_pause_code': pause_info['code'] if wait_seconds > 0 else None,
        'source_pause_reason': pause_info['reason'] if wait_seconds > 0 else None,
        'eta_seconds': eta if meta['status'] == 'running' else 0,
        'partial_coverage': uncertain > 0,
        'uncertain_excluded': uncertain,
        'partial_coverage_reason': partial_reason,
    }


@app.get('/api/health')
def health():
    pause_info = _current_source_pause()
    return {
        'ok': True,
        'source': 'Google Flights · fast-flights 3.1.0',
        'source_wait_seconds': max(0, round(pause_info['remaining'])),
        'source_pause_code': pause_info['code'],
        'source_wait_source': pause_info['source'],
    }


@app.get('/api/searches')
def history():
    with db() as conn:
        rows = conn.execute(
            'SELECT id, status, parameters_json, started_at FROM searches ORDER BY seq DESC LIMIT 20'
        ).fetchall()
    return [{'id': r[0], 'status': r[1], 'parameters': json.loads(r[2]), 'started_at': r[3]} for r in rows]


@app.post('/api/estimate')
def estimate(p: dict):
    try:
        normalized, tasks = plan(p)
        with db() as conn:
            keys = set() if normalized.get('refresh_prices') else {
                r[0] for r in conn.execute('SELECT key FROM cache WHERE stamp > ?', (_cache_cutoff(),))
            }
            pause_info = _current_source_pause(conn)
        cached = sum(cache_key(t) in keys for t in tasks)
        network_tasks = len(tasks) - cached
        wait_seconds = max(0, round(pause_info['remaining']))
        resp = {
            'tasks': len(tasks),
            'cached': cached,
            'network_tasks': network_tasks,
            'minimum_seconds': _estimate_pacing_seconds(network_tasks),
            'workers': WORKERS,
            'internal_limit_tasks': MAX_TASKS,
            'source_wait_seconds': wait_seconds,
            'source_wait_source': pause_info['source'] if wait_seconds > 0 else None,
            'source_pause_code': pause_info['code'] if wait_seconds > 0 else None,
            'source_pause_reason': pause_info['reason'] if wait_seconds > 0 else None,
        }
        if normalized.get('roundtrip') and not normalized.get('split_only'):
            # Fast mode uses exactly the one-way tasks already present in the full plan.
            fast_tasks = [task for task in tasks if not task[3]]
            if len(fast_tasks) < len(tasks):
                fast_cached = sum(cache_key(t) in keys for t in fast_tasks)
                fast_net = len(fast_tasks) - fast_cached
                resp['fast_tasks'] = len(fast_tasks)
                resp['fast_network_tasks'] = fast_net
                resp['fast_minimum_seconds'] = _estimate_pacing_seconds(fast_net)
        return resp
    except Exception as exc:
        raise HTTPException(400, str(exc))


def _previous_search(parameters: dict, requested_id: str | None) -> str | None:
    """Compare with the selected snapshot, or the latest matching recent search."""
    def criteria(p):
        return {k: v for k, v in p.items() if k not in ('refresh_prices', 'previous_search_id', 'route_labels')}

    if requested_id:
        try:
            candidates = [load_meta(requested_id)]
        except ValueError:
            return None
    else:
        candidates = history()
    target = criteria(parameters)
    for previous in candidates:
        if previous['status'] == 'complete' and criteria(previous['parameters']) == target:
            return previous['id']
    return None


@app.post('/api/searches')
def create(p: dict):
    try:
        normalized, tasks = plan(p)
    except Exception as exc:
        raise HTTPException(400, str(exc))
    requested_id = normalized.pop('previous_search_id', None)
    if normalized.get('refresh_prices'):
        previous_id = _previous_search(normalized, requested_id)
        if previous_id:
            normalized['previous_search_id'] = previous_id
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
                'SELECT status, cached, error_code FROM searches WHERE id = ?',
                (i,),
            ).fetchone()
            if not row:
                raise HTTPException(404, 'Ricerca inesistente')
            status, cached, error_code = row
            if status != 'complete':
                _callback_recovery.pop(i, None)
                if action == 'cancel':
                    new_status = 'cancelled'
                    _resume_anchors.pop(i, None)
                    conn.execute(
                        """
                        UPDATE searches
                        SET status = ?, error = NULL, error_code = NULL, error_detail_json = NULL,
                            revision = revision + 1
                        WHERE id = ?
                        """,
                        (new_status, i),
                    )
                else:
                    # Re-queue only deferred keys; never repeat done or superfluous keys.
                    conn.execute(
                        """
                        UPDATE search_tasks
                        SET status = 'pending', error_code = NULL, error_detail_json = NULL
                        WHERE search_id = ? AND status = 'deferred'
                        """,
                        (i,),
                    )
                    counts = _task_counts(conn, i)
                    remaining = counts['pending'] + counts['deferred']
                    new_status = 'complete' if remaining == 0 else 'running'
                    now_wall = time.time()
                    if new_status == 'running' and status != 'running':
                        _resume_anchors[i] = (now_wall, max(0, counts['done'] - cached))
                    conn.execute(
                        """
                        UPDATE searches
                        SET status = ?, error = NULL, error_code = NULL, error_detail_json = NULL,
                            resumed_after_pause = ?, revision = revision + 1
                        WHERE id = ?
                        """,
                        (new_status, now_wall, i),
                    )
    if action == 'cancel':
        _notify_rate_waiters()
        wake_worker()
    else:
        clear_structural_errors()
        # Isolated deferred tasks (including legacy callback blocks) do not
        # warrant slowing down every search. Existing source pauses still apply.
        if status == 'blocked' and error_code not in (
            'structural_error_threshold:callback_error', 'repeated_callback_error', 'deferred_keys_remaining',
        ):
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
                    'country': r['iso_country'],
                    'region': r['iso_region'],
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
