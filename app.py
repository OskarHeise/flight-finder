import asyncio
import csv
import datetime as dt
import gzip
import importlib.metadata
import io
import json
import logging
import math
import os
import random
import sqlite3
import threading
import time
import urllib.request
import uuid
from bisect import bisect_left, bisect_right
from collections import OrderedDict, defaultdict, deque
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from functools import lru_cache
from itertools import batched
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
if os.environ.get('FLIGHT_FINDER_EMBEDDED') == '1':
    from mobile_source import BodyError, Client, FlightQuery, RequestError, create_query
else:
    from fast_flights import FlightQuery, create_query
    from primp import BodyError, Client, RequestError

from fare_index import KIND_RANK, CompactOffer, ResultIndex, build_index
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
    create_multi_query,
    parse_flights as parse,
    parse_flights_outcome,
    raise_for_parse_result,
    valid_price,
)

ROOT = Path(__file__).parent
DB = Path(os.environ.get('FLIGHT_FINDER_DATA_DIR') or ROOT) / 'searches.sqlite3'
AIRPORTS_PATH = ROOT / 'airports.json'
TIMEZONES_PATH = ROOT / 'airport_timezones.json'

SCHEMA_VERSION = 3
WORKERS = 4
MAX_BATCH_AIRPORTS = 7
BATCH_COMPLETE_CEILING = 60
CACHE_BATCH_SIZE = 32
CACHE_SCAN_SIZE = 256
REQUEST_INTERVAL = 0.25
JITTER_RATIO = 0.22
INCOMPLETE_PAGE_PAUSE = 15.0
CALLBACK_FAILURE_LIMIT = 3
CALLBACK_BACKOFF = (15, 45, 120)
VERIFICATION_PAUSE = 60.0
RECOVERY_INTERVAL = 4.0
RECOVERY_DURATION = 15 * 60
CACHE_TTL = 6 * 3600
CACHE_CLEANUP_INTERVAL = 3600.0
MAX_TASKS = 30000
DEFAULT_PAGE_SIZE = 5
MAX_ROUTE_LABEL_LEN = 200
MAX_SEARCH_ID_LEN = 64
MAX_BUDGET_EUR = Decimal('1000000')
SQLITE_IN_CHUNK = 500
_ALLOWED_PARAM_KEYS = frozenset({
    'origins',
    'destinations',
    'start',
    'end',
    'min',
    'max',
    'roundtrip',
    'alternate',
    'openjaw',
    'split_only',
    'refresh_prices',
    'max_price',
    'route_labels',
    'previous_search_id',
})
try:
    _FAST_FLIGHTS_VERSION = importlib.metadata.version('fast-flights')
except importlib.metadata.PackageNotFoundError:
    _FAST_FLIGHTS_VERSION = '3.1.0'
logger = logging.getLogger(__name__)

# This standalone app uses direct connections; the host session's disabled proxy is not an app setting.
for _proxy_var in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
    os.environ.pop(_proxy_var, None)

write_lock = threading.RLock()
schema_lock = threading.RLock()
rate_cond = threading.Condition()
last_call: float | None = None
source_pause_until = 0.0
source_recovery_until = 0.0
_passive_successes: int | None = None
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
_worker_failed = threading.Event()
_view_lock = threading.Lock()
_view_listeners: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = defaultdict(set)
_in_flight_lock = threading.Lock()
_in_flight_tasks: dict[str, set[int]] = {}

_query_locks_guard = threading.Lock()
_query_locks: dict[str, tuple[threading.Lock, int]] = {}
_airports_lock = threading.Lock()


class TaskAborted(Exception):
    """Internal control-flow signal raised when a task is cancelled before network launch."""


def current_date() -> dt.date:
    return dt.date.today()


def wake_worker() -> None:
    worker_wake.set()


def _notify_views(search_id: str | None = None) -> None:
    """Wake only long polls interested in this commit. No DB handles cross threads."""
    with _view_lock:
        if search_id is None:
            listeners = [pair for bucket in _view_listeners.values() for pair in bucket]
        else:
            listeners = list(_view_listeners.get(search_id, ()))
    for loop, event in listeners:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            if not loop.is_closed():
                raise


def _notify_rate_waiters() -> None:
    with rate_cond:
        rate_cond.notify_all()


def _mark_in_flight(search_id: str, task_index: int) -> None:
    with _in_flight_lock:
        _in_flight_tasks.setdefault(search_id, set()).add(task_index)


def _mark_in_flight_many(search_id: str, indices) -> None:
    with _in_flight_lock:
        _in_flight_tasks.setdefault(search_id, set()).update(indices)


def _clear_in_flight(search_id: str, task_index: int) -> None:
    with _in_flight_lock:
        bucket = _in_flight_tasks.get(search_id)
        if bucket is not None:
            bucket.discard(task_index)
            if not bucket:
                _in_flight_tasks.pop(search_id, None)
    _notify_views(search_id)


def _clear_in_flight_many(search_id: str, indices) -> None:
    with _in_flight_lock:
        bucket = _in_flight_tasks.get(search_id)
        if bucket is not None:
            bucket.difference_update(indices)
            if not bucket:
                _in_flight_tasks.pop(search_id, None)
    _notify_views(search_id)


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
    return _utc_interval(get_airport_timezone(airport_code), local_dt_str)


@lru_cache(maxsize=32768)
def _utc_interval(tz: ZoneInfo | None, local_dt_str: str) -> tuple[int, int] | None:
    """Resolve an airport's local wall clock time to a UTC epoch-seconds interval.

    Returns:
      - (ts, ts) for an unambiguous local time
      - (ts_fold0, ts_fold1) for an ambiguous DST fall-back wall time
      - None if airport timezone is missing/unknown, timestamp is invalid, or wall time
        falls in a non-existent DST spring-forward gap.
    """
    if tz is None:
        return None
    naive = _parse_local_iso(local_dt_str)
    if naive is None:
        return None
    valid: list[int] = []
    for fold in (0, 1):
        aware = naive.replace(tzinfo=tz, fold=fold)
        try:
            utc_dt = aware.astimezone(dt.timezone.utc)
            roundtrip = utc_dt.astimezone(tz)
        except OverflowError:
            return None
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
        if not price.is_finite() or price <= 0 or price > MAX_BUDGET_EUR or price != price.quantize(Decimal('0.01')):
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


def _plan_shape(p: dict, today: dt.date | None = None) -> tuple[dict, int, int, int]:
    if not isinstance(p, dict):
        raise ValueError('Parametri di ricerca non validi')
    normalized = {k: v for k, v in p.items() if k in _ALLOWED_PARAM_KEYS}
    if 'refresh_prices' in normalized and not isinstance(normalized['refresh_prices'], bool):
        raise ValueError('Opzione di aggiornamento prezzi non valida')
    for option in ('roundtrip', 'openjaw', 'alternate', 'split_only'):
        if option in normalized and not isinstance(normalized[option], bool):
            raise ValueError('Opzione di viaggio non valida')
    if 'route_labels' in normalized:
        labels = normalized['route_labels']
        if not isinstance(labels, dict) or any(
            key not in ('origins', 'destinations') or not isinstance(label, str) or len(label) > MAX_ROUTE_LABEL_LEN
            for key, label in labels.items()
        ):
            raise ValueError('Nomi dei luoghi non validi')
    if 'previous_search_id' in normalized and (
        not isinstance(normalized['previous_search_id'], str)
        or len(normalized['previous_search_id']) > MAX_SEARCH_ID_LEN
    ):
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
        if dt.date.max.toordinal() - end.toordinal() < high:
            raise ValueError('Controlla la data di ritorno')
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
    overlap = len(set(origins).intersection(destinations))
    pairs = len(origins) * len(destinations) - overlap
    if not pairs:
        raise ValueError('Partenza e destinazione devono essere differenti')
    singles = pairs * num_days
    quotes = 0
    if roundtrip:
        # All reverse routes share one contiguous interval. A task can serve
        # both directions only if both its airports and its date overlap.
        singles += pairs * (num_days + high - low) - overlap * (overlap - 1) * max(0, num_days - low)
        if not split_only:
            quotes = pairs * num_days * (high - low + 1)
    if singles + quotes > MAX_TASKS:
        raise ValueError(limit_msg)
    return normalized, num_days, singles, quotes


def _ordered_tasks(parameters: dict, num_days: int):
    origins, destinations = parameters['origins'], parameters['destinations']
    pairs = [(o, d) for o in origins for d in destinations if o != d]
    start = dt.date.fromisoformat(parameters['start'])
    day_spread = _spread_indices(num_days)
    if not parameters['roundtrip']:
        for day_idx in day_spread:
            day = (start + dt.timedelta(days=day_idx)).isoformat()
            for o, d in pairs:
                yield o, d, day, ''
        return

    low, high = parameters['min'], parameters['max']
    dates = [(start + dt.timedelta(days=offset)).isoformat() for offset in range(num_days + high)]
    night_spread = _spread_indices(high - low + 1)
    ret_pairs = sorted((d, o) for o, d in pairs)
    o0, d0 = pairs[0]
    if not parameters.get('split_only'):
        yield o0, d0, dates[0], dates[low]

    # Probe one viable split first. Each date needs only one pass per
    # direction, even for 90 different stay lengths.
    first_out = (o0, d0, dates[0], '')
    first_back = (d0, o0, dates[low], '')
    yield first_out
    yield first_back
    seen = {first_out, first_back}
    return_days = set()
    for day_idx in day_spread:
        for o, d in pairs:
            leg = (o, d, dates[day_idx], '')
            if leg not in seen:
                seen.add(leg)
                yield leg
        for offset in night_spread:
            ret_idx = day_idx + low + offset
            if ret_idx in return_days:
                continue
            return_days.add(ret_idx)
            for ro, rd in ret_pairs:
                leg = (ro, rd, dates[ret_idx], '')
                if leg not in seen:
                    seen.add(leg)
                    yield leg

    if not parameters.get('split_only'):
        for day_idx in day_spread:
            for offset in night_spread:
                for o, d in pairs:
                    if not day_idx and not offset and (o, d) == (o0, d0):
                        continue
                    yield o, d, dates[day_idx], dates[day_idx + low + offset]


def plan(p: dict, today: dt.date | None = None):
    normalized, num_days, _, _ = _plan_shape(p, today)
    return normalized, list(_ordered_tasks(normalized, num_days))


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
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_dates ON search_tasks(search_id, status, dep_date, ret_date, task_index)'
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
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cache_meta_stamp ON cache_meta(stamp)')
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
        'CREATE INDEX IF NOT EXISTS idx_search_tasks_dates ON search_tasks(search_id, status, dep_date, ret_date, task_index)'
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
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cache_meta_stamp ON cache_meta(stamp)')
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


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    # Progress changes much more often than fares. This token is committed in
    # the same transaction as the rows that invalidate a ranking.
    conn.execute('ALTER TABLE searches ADD COLUMN offers_revision INTEGER NOT NULL DEFAULT 0')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_offers_task ON search_offers(search_id, task_index)')
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_tasks_exceptions ON search_tasks(search_id, status, outcome)
        WHERE status IN ('superfluous', 'deferred') OR outcome = 'unpriced_flights'
    """)
    # Some earlier v1 databases did not have all secondary indexes.
    _create_tables(conn)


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
            elif version == 1:
                _migrate_v1_to_v2(conn)
            _migrate_v2_to_v3(conn)
            conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
            raise


def _connect(*, check_same_thread: bool):
    conn = sqlite3.connect(DB, timeout=5, isolation_level=None, check_same_thread=check_same_thread)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA cache_size=-16000')
        _ensure_schema(conn)
        return conn
    except Exception:
        conn.close()
        raise


@contextmanager
def db(*, check_same_thread: bool = True):
    conn = _connect(check_same_thread=check_same_thread)
    try:
        yield conn
    finally:
        conn.close()


_reader_lock = threading.Lock()
_idle_readers: list[sqlite3.Connection] = []
_reader_db: Path | None = None


@contextmanager
def read_db():
    """Reuse read-only connections only during the ASGI lifespan, one borrower per connection."""
    with _reader_lock:
        pooled = _reader_db == DB
        conn = _idle_readers.pop() if pooled and _idle_readers else None
    if conn is None:
        conn = _connect(check_same_thread=False)
        conn.execute('PRAGMA query_only=ON')
    healthy = True
    try:
        yield conn
    finally:
        # End the snapshot before pooling, even on an exception. Otherwise
        # stale readers can prevent WAL checkpoints for the life of the app.
        try:
            conn.rollback()
        except sqlite3.Error:
            healthy = False
        reused = False
        if healthy:
            with _reader_lock:
                if pooled and _reader_db == DB and len(_idle_readers) < 8:
                    _idle_readers.append(conn)
                    reused = True
        if not reused:
            try:
                conn.close()
            except sqlite3.Error:
                pass


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
        raise


# ---------------------------------------------------------------------------
# Storage Helpers (Normalized hot paths + compatible load/save)
# ---------------------------------------------------------------------------

def _read_meta(conn: sqlite3.Connection, search_id: str) -> dict:
    row = conn.execute(
        """
        SELECT id, parameters_json, status, total_tasks, done, cached, started_at, error, revision,
               http_requests, error_code, error_detail_json, resumed_after_pause, offers_revision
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
        'offers_revision': row[13],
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


def _progress_counts(conn: sqlite3.Connection, meta: dict) -> tuple[int, int, int]:
    # done includes pruned tasks. The partial index is typically empty even
    # on very large searches, so polls needn't scan thousands of normal rows.
    return conn.execute("""
        SELECT COUNT(*) FILTER (WHERE status = 'superfluous'),
               COUNT(*) FILTER (WHERE status = 'deferred'),
               COUNT(*) FILTER (WHERE outcome = 'unpriced_flights' AND status = 'done')
        FROM search_tasks WHERE search_id = ?
          AND (status IN ('superfluous', 'deferred') OR outcome = 'unpriced_flights')
    """, (meta['id'],)).fetchone()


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
                        cached = ?, started_at = ?, error = ?, revision = ?, offers_revision = offers_revision + 1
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


def _create_search_record(parameters: dict, tasks: list[tuple[str, str, str, str]], request_id: str | None = None) -> str:
    sid = request_id or uuid.uuid4().hex
    started_at = time.time()
    total_tasks = len(tasks)
    with write_lock, db() as conn:
        with _tx(conn):
            if request_id:
                previous = conn.execute('SELECT parameters_json FROM searches WHERE id = ?', (sid,)).fetchone()
                if previous:
                    old = json.loads(previous[0])
                    # The automatic comparison snapshot may have changed since
                    # the original response was lost on the way to the client.
                    if {k: v for k, v in old.items() if k != 'previous_search_id'} != {
                        k: v for k, v in parameters.items() if k != 'previous_search_id'
                    }:
                        raise HTTPException(409, 'Identificativo già usato per un altro viaggio.')
                    return sid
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
                    ((sid, idx, *t) for idx, t in enumerate(tasks)),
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
) -> bool:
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
        return False
    if not cached and search_id in _callback_recovery:
        _callback_recovery[search_id].failures = 0
    # A successful retry supersedes any provisional fares from a partially
    # readable response, including when the verified result is now empty.
    replaced = conn.execute('DELETE FROM search_offers WHERE search_id = ? AND task_index = ?',
                            (search_id, task_index)).rowcount
    _insert_offers(conn, search_id, offers, task_index=task_index)
    conn.execute(
        """
        UPDATE searches
        SET done = done + 1,
            cached = cached + ?,
            http_requests = http_requests + ?,
            revision = revision + 1,
            offers_revision = offers_revision + ?,
            status = CASE
                WHEN status = 'running' AND done + 1 >= total_tasks THEN 'complete'
                ELSE status
            END
        WHERE id = ?
        """,
        (int(bool(cached)), int(http_attempts), int(bool(offers or replaced)), search_id),
    )
    return True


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
            conn.execute('DELETE FROM search_offers WHERE search_id = ? AND task_index = ?',
                         (search_id, task_index))
            _insert_offers(conn, search_id, offers, task_index=task_index)
        conn.execute(
            'UPDATE searches SET http_requests = http_requests + ?, revision = revision + 1, '
            'offers_revision = offers_revision + ? WHERE id = ?',
            (int(http_attempts), int(bool(offers)), search_id),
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
    if suspend_source:
        _notify_views()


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
                # Only requeue this search on its first passive "Verifying..."
                # response. Both network admission and the scheduler still obey
                # the full persisted pause and the slower recovery interval.
                if code == 'traffic_verification' and diagnostic and diagnostic.fields == ('title',):
                    conn.execute(
                        """
                        UPDATE searches
                        SET status = 'running', error = NULL, error_code = NULL,
                            error_detail_json = NULL, resumed_after_pause = ?, revision = revision + 1
                        WHERE id = ? AND status = 'blocked' AND error_code = 'traffic_verification'
                          AND done = 0 AND http_requests = 1 AND resumed_after_pause = 0
                          AND EXISTS (SELECT 1 FROM source_state WHERE id = 1
                                      AND pause_code = 'traffic_verification' AND pause_http_status = 200
                                      AND pause_retry_after IS NULL)
                        """,
                        (time.time(), search_id),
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
    _notify_views(None if global_block else search_id)


# ---------------------------------------------------------------------------
# Querying, Coalescence, and Rate Limiting
# ---------------------------------------------------------------------------

def cache_key(t) -> str:
    return json.dumps(['flight-groups-v2', *t])


def _task_cache_key(t, parameters: dict | None = None) -> str:
    if not t[3] or not parameters:
        return cache_key(t)
    alt = bool(parameters.get('alternate', False))
    oj = bool(parameters.get('openjaw', False))
    if not alt and not oj:
        return cache_key(t)
    o, d, day, ret = t
    alt_scope = sorted(parameters.get('origins') or (o,)) if alt else [o]
    oj_scope = sorted(parameters.get('destinations') or (d,)) if oj else [d]
    if len(alt_scope) <= 1 and len(oj_scope) <= 1:
        return cache_key(t)
    return json.dumps(['flight-groups-flex-v2', o, d, day, ret, alt_scope, oj_scope])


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
                    timeout=18,
                    connect_timeout=6,
                    cookies={'SOCS': 'CAI'},
                )
            else:
                instance = factory(impersonate='chrome_145', timeout=18)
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
        return 2.6
    if recent_3m >= 60 or recent_10m >= 130:
        return 1.8
    return 1.0


def _estimate_pacing_seconds(network_tasks: int) -> int:
    if network_tasks <= 1 or REQUEST_INTERVAL <= 0:
        return 0
    # The estimate assumes a fresh rolling window. Sum equal-rate spans.
    boundaries = (1, 60, 115, 165, network_tasks)
    return round(REQUEST_INTERVAL * sum(
        max(0, min(stop, network_tasks) - first) * _adaptive_scale(first, first)
        for first, stop in zip(boundaries, boundaries[1:])
    ))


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
    global source_pause_until, source_recovery_until, _passive_successes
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
        _passive_successes = None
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
        if (rem_pause > 0 or rem_recovery > 0) and p_code == 'traffic_verification' and p_status == 200 and p_ra is None:
            _passive_successes = 0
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
    global source_pause_until, source_recovery_until, _passive_successes
    global source_pause_code, source_pause_reason, source_pause_http_status
    global source_pause_retry_after, source_pause_source, source_pause_updated_at
    global _source_state_db_key

    now_mono = time.monotonic()
    now_wall = time.time()
    with rate_cond:
        # A plain loading page may be transient. Keep hard restrictions and
        # repeated checks on the full conservative recovery schedule.
        passive = (code == 'traffic_verification' and http_status == 200 and retry_after is None
                   and diagnostic is not None and diagnostic.fields == ('title',)
                   and now_mono >= source_recovery_until)
        _passive_successes = 0 if passive else None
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
    _notify_views()


def _launch_interval(now, recent_3m, recent_10m):
    normal = REQUEST_INTERVAL * _adaptive_scale(recent_3m, recent_10m)
    if now >= source_recovery_until:
        return normal
    successes = _passive_successes
    if successes is None or successes < 6:
        return max(normal, RECOVERY_INTERVAL)
    if successes < 18:
        return max(normal, RECOVERY_INTERVAL / 2)
    if successes < 48:
        return max(normal, RECOVERY_INTERVAL / 4)
    return normal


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
            base_interval = _launch_interval(now, recent_3m, recent_10m)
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
                return admitted
            rate_cond.wait(timeout=min(wait, 60))


def _header_ci(headers, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == target:
                return v
        return None
    value = headers.get(target)
    if value is not None:
        return value
    items = getattr(headers, 'items', None)
    if callable(items):
        for k, v in items():
            if isinstance(k, str) and k.lower() == target:
                return v
    return None


def _is_consent_host(hostname: str | None) -> bool:
    return bool(hostname and hostname.lower().startswith('consent.google.'))


def _request_flights_result(params, should_continue, *, expected=None, on_http_attempt=None) -> SourceParseResult:
    global source_pause_until, source_pause_code, source_pause_reason, source_pause_source
    global source_pause_http_status, source_pause_retry_after, source_pause_updated_at
    global _passive_successes
    raw_o = expected[0] if expected else None
    raw_d = expected[1] if expected else None
    exp_day = expected[2] if expected else None
    exp_ret = expected[3] if expected else None
    exp_o = raw_o if isinstance(raw_o, str) else None
    exp_d = raw_d if isinstance(raw_d, str) else None
    exp_origs = None if isinstance(raw_o, str) or raw_o is None else tuple(raw_o)
    exp_dests = None if isinstance(raw_d, str) or raw_d is None else tuple(raw_d)
    if expected:
        key_o = exp_o if exp_o is not None else ','.join(exp_origs or ())
        key_d = exp_d if exp_d is not None else ','.join(exp_dests or ())
        key = (key_o, key_d, exp_day or '', exp_ret or '')
    else:
        key = None

    for attempt_idx in range(2):
        attempt_num = attempt_idx + 1
        admitted = _wait_for_source(should_continue)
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
        except (RequestError, BodyError, TimeoutError, ConnectionError) as exc:
            _reset_http_client(client)
            if not attempt_idx:
                continue
            message = 'Connessione a Google Flights interrotta. Verifica la rete e scegli Riprendi.'
            diag = SourceDiagnostic(outcome=OUTCOME_INCOMPLETE_PAGE, code='network_error',
                                    attempt=attempt_num, key=key, message=message)
            raise SourceResponseError(message, diagnostic=diag) from exc
        except Exception:
            _reset_http_client(client)
            raise
        final_url = urlsplit(str(getattr(res, 'url', '')))
        html = res.text
        headers = getattr(res, 'headers', None) or {}
        retry_after = _header_ci(headers, 'retry-after')
        parsed_ra = _parse_retry_after(retry_after)

        verification_page = (final_url.hostname == 'www.google.com'
                             and final_url.path.rstrip('/') == '/sgsync')
        if (res.status_code in (429, 403) or final_url.path.startswith('/sorry/')
                or verification_page or 'unusual traffic' in html.lower()):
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

        if _is_consent_host(final_url.hostname):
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

        if res.status_code in (408, 500, 502, 504) and not parsed_ra and not attempt_idx:
            _reset_http_client(client)
            continue

        if res.status_code == 503 or (res.status_code in (408, 500, 502, 504) and parsed_ra):
            _reset_http_client(client)
            pause = parsed_ra if (parsed_ra is not None and parsed_ra > 0) else INCOMPLETE_PAGE_PAUSE
            pause_src = 'provider_retry_after' if (parsed_ra is not None and parsed_ra > 0) else 'internal_limit'
            msg = f'Fonte non disponibile: HTTP {res.status_code}'
            code = f'http_{res.status_code}'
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
                expected_origins=exp_origs,
                expected_destinations=exp_dests,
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
                    source_pause_http_status = res.status_code
                    source_pause_retry_after = None
                    source_pause_source = 'internal_limit'
                    source_pause_updated_at = time.time()
                _notify_views()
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
                source_pause_http_status = res.status_code
                source_pause_retry_after = None
                source_pause_source = 'internal_limit'
                source_pause_updated_at = time.time()
            _notify_views()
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

        if _passive_successes is not None:
            with rate_cond:
                if (_passive_successes is not None and admitted is not None
                        and source_pause_until <= admitted < source_recovery_until):
                    if result.outcome in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS):
                        _passive_successes += 1
                    else:
                        _passive_successes = 0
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
    url = q.url() if result.flights else ''
    for f in result.flights:
        if not valid_price(f.price) or not f.flights:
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
                'url': url,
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


def _decode_cache(raw, outcome: str | None, task=None) -> tuple[list[dict], str] | None:
    """A malformed cache row is a miss. It cannot certify an empty route."""
    try:
        offers = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(offers, list):
        return None
    if outcome is None:
        outcome = OUTCOME_VERIFIED_OFFERS if offers else 'cached_legacy'
    if outcome not in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS, 'cached_legacy'):
        return None
    if bool(offers) != (outcome == OUTCOME_VERIFIED_OFFERS):
        return None
    for offer in offers:
        if not isinstance(offer, dict):
            return None
        if not valid_price(offer.get('price')):
            return None
        if task is not None and (offer.get('origin'), offer.get('destination'), offer.get('date'),
                                 offer.get('return_date') or '') != tuple(task):
            return None
        if task is not None and offer.get('kind') != ('roundtrip' if task[3] else 'oneway'):
            return None
        segments = offer.get('segments')
        airlines = offer.get('airlines', [])
        if not isinstance(segments, list) or not segments:
            return None
        if not isinstance(airlines, list) or not all(isinstance(name, str) for name in airlines):
            return None
        if not all(isinstance(offer.get(k, ''), str) for k in ('url', 'found_at')):
            return None
        stops = offer.get('stops', len(segments) - 1)
        if type(stops) is not int or stops != len(segments) - 1:
            return None
        try:
            if (segments[0]['from_airport']['code'] != offer['origin']
                    or segments[-1]['to_airport']['code'] != offer['destination']
                    or _fmt_date(segments[0]['departure']['date']) != offer['date']):
                return None
            for segment in segments:
                for endpoint in ('from_airport', 'to_airport'):
                    code = segment[endpoint]['code']
                    if not isinstance(code, str) or len(code) != 3 or not code.isascii() or not code.isalpha():
                        return None
                for endpoint in ('departure', 'arrival'):
                    point = segment[endpoint]
                    if not _fmt_date(point['date']) or not _fmt_time(point['time']):
                        return None
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            return None
    return offers, outcome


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
    return _decode_cache(row[0], row[1], json.loads(key)[1:5])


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

def _compact_index_from_offers(parameters, compact_offers, direct=False) -> ResultIndex:
    return build_index(parameters, compact_offers, direct, local_to_utc_interval)


def build_result_index(conn: sqlite3.Connection, search_id: str, parameters: dict, direct: bool = False) -> ResultIndex:
    """Stream only compact data. The page query loads segments for the selected rows."""
    filters = "AND kind = 'oneway' AND stops = 0" if direct else ""
    rows = conn.execute(
        f"""
        SELECT id, kind, origin, destination, dep_date, ret_date, price, stops,
               flight_key, dep_airport, arr_airport, dep_dt, arr_dt, found_at
        FROM search_offers
        WHERE search_id = ? {filters}
        """,
        (search_id,),
    )

    def compact_offers():
        ordinals = {'': 0}
        for row in rows:
            day = row[4]
            if day not in ordinals:
                ordinals[day] = dt.date.fromisoformat(day).toordinal()
            yield CompactOffer(*row[:5], ordinals[day], *row[5:])

    return _compact_index_from_offers(parameters, compact_offers(), direct=direct)


_result_cache: OrderedDict[tuple[str, str, bool, float | None], tuple[int, ResultIndex]] = OrderedDict()
_result_cache_lock = threading.Lock()
_RESULT_CACHE_SIZE = 24
_RESULT_CACHE_RUNS = 150_000
_build_locks = [threading.Lock() for _ in range(32)]


def clear_result_cache() -> None:
    with _result_cache_lock:
        _result_cache.clear()
    clear_structural_errors()


def result_snapshot(conn: sqlite3.Connection, meta: dict, direct: bool, *, expand_budget=False) -> ResultIndex:
    parameters = meta['parameters']
    if expand_budget and parameters.get('max_price') is not None:
        parameters = dict(parameters, max_price=None)
    key = (str(DB), meta['id'], direct, parameters.get('max_price'))
    revision = meta['offers_revision']
    # Multiple tabs requesting the same cold view share one build. The bounded
    # set of locks is independent of the worker and of the SQLite write lock.
    with _build_locks[hash(key) % len(_build_locks)]:
        with _result_cache_lock:
            cached = _result_cache.get(key)
            if cached is not None and cached[0] == revision:
                _result_cache.move_to_end(key)
                return cached[1]
        snapshot = build_result_index(conn, meta['id'], parameters, direct=direct)
        with _result_cache_lock:
            cached = _result_cache.get(key)
            if cached is None or cached[0] <= revision:
                _result_cache[key] = (revision, snapshot)
                _result_cache.move_to_end(key)
                runs = sum(len(idx.runs) for _, idx in _result_cache.values())
                while len(_result_cache) > 1 and (len(_result_cache) > _RESULT_CACHE_SIZE or runs > _RESULT_CACHE_RUNS):
                    _, (_, evicted) = _result_cache.popitem(last=False)
                    runs -= len(evicted.runs)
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
        'price': entry[0] / 100,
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

    rows = []
    for id_chunk in batched(needed_ids, SQLITE_IN_CHUNK):
        placeholders = ','.join('?' for _ in id_chunk)
        rows.extend(
            conn.execute(
                f"""
                SELECT id, kind, origin, destination, dep_date, ret_date, price, stops,
                       airlines_json, url, found_at, segments_json
                FROM search_offers
                WHERE id IN ({placeholders})
                """,
                id_chunk,
            ).fetchall()
        )

    offer_map = {r[0]: _row_to_offer(r[1:]) for r in rows}
    for offer in offer_map.values():
        # Wall clock subtraction is wrong for different time zones and DST.
        dep, arr, start, end = _extract_offer_endpoints(offer)
        a = local_to_utc_interval(dep, start)
        b = local_to_utc_interval(arr, end)
        if a and b and a[0] == a[1] and b[0] == b[1] and b[0] > a[0]:
            offer['duration_minutes'] = (b[0] - a[0]) // 60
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
    results = [_materialize_entry(entry, offer_map) for entry in index.page(0, index.total_results)]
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

    # Group dates once by the actual constraints. When both airports are
    # flexible all routes share the same three sorted lists. Count the required
    # outbound dates by bisection, including any missing legacy tasks.
    pending = defaultdict(list)
    empty = defaultdict(list)
    priced = defaultdict(list)
    returns = defaultdict(list)
    busy_outbound_exists = False
    seen = set()
    for idx, o, d, day, status, outcome in rows:
        if o in origins_set and d in destinations_set and o != d and start_str <= day <= end_str:
            if (o, d, day) in seen:
                continue
            seen.add((o, d, day))
            group = ('' if alternate else o, '' if openjaw else d)
            if status == 'pending':
                pending[group].append(day)
                busy_outbound_exists |= idx in busy_set
            elif status == 'done' and outcome == OUTCOME_CONFIRMED_EMPTY:
                empty[group].append(day)
            elif status == 'done' and outcome == OUTCOME_VERIFIED_OFFERS:
                priced[group].append(day)
        elif status == 'pending' and idx not in busy_set and o in destinations_set and d in origins_set:
            returns[('' if alternate else d, '' if openjaw else o), day].append(idx)
    for groups in (pending, empty, priced):
        for days in groups.values():
            days.sort()

    all_pairs = len(origins_set) * len(destinations_set) - len(origins_set & destinations_set)
    dates = [dt.date.fromordinal(i).isoformat() for i in range(start_ord, end_ord + 1)]
    superfluous_indices, wait_for_outbound_indices = [], set()
    for (group, day), indices in returns.items():
        first = dt.date.fromisoformat(day).toordinal() - start_ord
        lo, hi = max(0, first - max_nights), min(len(dates) - 1, first - min_nights)
        if lo > hi:
            continue
        o, d = group
        if alternate and openjaw:
            pairs = all_pairs
        elif alternate:
            pairs = len(origins_set) - (d in origins_set)
        elif openjaw:
            pairs = len(destinations_set) - (o in destinations_set)
        else:
            pairs = int(o != d)
        if not pairs:
            continue

        def count(groups):
            days = groups.get(group)
            if not days:
                return 0
            return bisect_right(days, dates[hi]) - bisect_left(days, dates[lo])

        if count(priced):
            continue
        if count(pending):
            wait_for_outbound_indices.update(indices)
        elif count(empty) == pairs * (hi - lo + 1):
            superfluous_indices.extend(indices)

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
    if marked:
        _notify_views(search_id)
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
                    _notify_views(search_id)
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
    _notify_views(search_id)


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
    except Exception:
        logger.exception('Unexpected error in task %s:%s', search_id, index)
        _increment_task_attempts(search_id, index, http_attempts)
        _record_task_error(search_id, 'Errore imprevisto durante la verifica. Avanzamento salvato, scegli Riprendi.')
    finally:
        _clear_in_flight(search_id, index)
        wake_worker()


def _consume_cache(conn, search_id, rows, not_before, *, skip_active=False, parameters: dict | None = None):
    """Decode outside the writer lock. Commit small batches so cancellation stays responsive."""
    candidates = {_task_cache_key(row[1:], parameters): row for row in rows}
    if not candidates:
        return set(), False
    cutoff = _cache_cutoff(not_before)
    cached = {}
    for key_chunk in batched(candidates, SQLITE_IN_CHUNK):
        placeholders = ','.join('?' for _ in key_chunk)
        hits = conn.execute(
            f"""
            SELECT c.key, c.data, m.outcome
            FROM cache c LEFT JOIN cache_meta m ON m.key = c.key AND m.stamp = c.stamp
            WHERE c.key IN ({placeholders}) AND c.stamp > ?
            """,
            (*key_chunk, cutoff),
        )
        for key, raw, meta_outcome in hits:
            index, *task = candidates[key]
            item = _decode_cache(raw, meta_outcome, task)
            if item is not None:
                cached[index] = (task, item)

    applied: set[int] = set()
    confirmed_empty = False
    for batch in batched(cached.items(), CACHE_BATCH_SIZE):
        with write_lock, _tx(conn):
            if not _search_is_running(search_id, conn):
                break
            if skip_active:
                with _in_flight_lock:
                    busy = set(_in_flight_tasks.get(search_id, ()))
            now = time.time()
            for index, (task, (offers, outcome)) in batch:
                if skip_active and index in busy:
                    continue
                if _store_task_result(conn, search_id, index, offers, True, now, outcome=outcome):
                    applied.add(index)
                    confirmed_empty |= not task[3] and outcome == OUTCOME_CONFIRMED_EMPTY
    if applied:
        _notify_views(search_id)
    return applied, confirmed_empty


def _scan_cache(conn, search_id, busy, after, *, include_saved=False):
    """One bounded sweep on activation, including hits behind a long run of misses."""
    row = conn.execute('SELECT parameters_json, started_at FROM searches WHERE id = ?', (search_id,)).fetchone()
    if not row:
        return None
    parameters = json.loads(row[0])
    not_before = row[1] if not include_saved and parameters.get('refresh_prices') else 0
    if not conn.execute('SELECT 1 FROM cache WHERE stamp > ? LIMIT 1', (_cache_cutoff(not_before),)).fetchone():
        return None
    rows = conn.execute("""
        SELECT task_index, origin, destination, dep_date, ret_date
        FROM search_tasks WHERE search_id = ? AND status = 'pending' AND task_index > ?
        ORDER BY task_index LIMIT ?
    """, (search_id, after, CACHE_SCAN_SIZE)).fetchall()
    _consume_cache(
        conn, search_id, (r for r in rows if r[0] not in busy), not_before,
        skip_active=include_saved, parameters=parameters,
    )
    return rows[-1][0] if len(rows) == CACHE_SCAN_SIZE else None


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

    # Preserve the initial A/R probe. A delayed return must not move this
    # first useful quote behind hundreds of outbound tasks. Stop scanning as
    # soon as enough ready rows have been found.
    if wait_for_outbound and any(r[0] in wait_for_outbound for r in rows):
        ready, delayed = [], []
        for row in conn.execute(
            f"""
            SELECT task_index, origin, destination, dep_date, ret_date
            FROM search_tasks WHERE search_id = ? AND status = 'pending' {exclude}
            ORDER BY task_index
            """, (search_id, *busy)
        ):
            if row[0] in wait_for_outbound:
                if len(delayed) < CACHE_BATCH_SIZE:
                    delayed.append(row)
            else:
                ready.append(row)
                if len(ready) == CACHE_BATCH_SIZE:
                    break
        rows = (ready + delayed)[:CACHE_BATCH_SIZE]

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
                (search_id, search_id, *busy, CACHE_SCAN_SIZE),
            ).fetchall()

    cached, consumed_empty = _consume_cache(
        conn, search_id, rows, meta_row[2] if parameters.get('refresh_prices') else 0.0, parameters=parameters
    )
    if cached:
        if consumed_empty:
            extra, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
                conn, search_id, parameters, busy
            )
            if extra:
                _mark_superfluous_tasks(conn, search_id, extra)
                cached.update(extra)
        if len(rows) >= CACHE_BATCH_SIZE:
            wake_worker()
    uncached = [(row[0], row[1:]) for row in rows if row[0] not in cached]
    if not uncached:
        return deque()
    immediate = [(index, task) for index, task in uncached if index not in wait_for_outbound]
    if immediate:
        return deque(immediate)
    if busy_outbound_exists:
        return deque()
    return deque(uncached)


@dataclass(frozen=True)
class _BatchJob:
    indices: tuple[int, ...]
    tasks: tuple[tuple[str, str, str, str], ...]
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    return_origins: tuple[str, ...]
    return_destinations: tuple[str, ...]
    dep_date: str
    ret_date: str
    sweep_only: bool = False


def _partition_route_batches(pair_items, *, max_origins: int, max_destinations: int) -> list[tuple[tuple[str, ...], tuple[str, ...], list]]:
    """Cover `(origin, destination, payload)` items with disjoint `(O_batch, D_batch)` rectangles."""
    items = [(o, d, payload) for o, d, payload in pair_items if o != d]
    if not items:
        return []
    if (max_origins <= 1 and max_destinations <= 1) or len(items) == 1:
        return [((o,), (d,), [(o, d, payload)]) for o, d, payload in items]

    remaining = OrderedDict()
    for o, d, payload in items:
        remaining[(o, d)] = payload

    batches = []
    while remaining:
        (o0, d0) = next(iter(remaining))
        o_list = [o0]
        d_list = [d0]
        o_set = {o0}
        d_set = {d0}

        if max_destinations > 1:
            d_counts: dict[str, int] = defaultdict(int)
            for o, d in remaining:
                if d != o0 and d not in d_set:
                    d_counts[d] += 2 if o == o0 else 1
            for d, _ in sorted(d_counts.items(), key=lambda kv: -kv[1]):
                if len(d_list) >= max_destinations:
                    break
                if (o0, d) in remaining:
                    d_list.append(d)
                    d_set.add(d)
            if len(d_list) < max_destinations:
                for d, _ in sorted(d_counts.items(), key=lambda kv: -kv[1]):
                    if len(d_list) >= max_destinations:
                        break
                    if d not in d_set and d not in o_set:
                        d_list.append(d)
                        d_set.add(d)

        if max_origins > 1:
            o_counts: dict[str, int] = defaultdict(int)
            for o, d in remaining:
                if o not in o_set and o not in d_set and d in d_set:
                    o_counts[o] += 1
            for o, _ in sorted(o_counts.items(), key=lambda kv: -kv[1]):
                if len(o_list) >= max_origins:
                    break
                o_list.append(o)
                o_set.add(o)

        if max_destinations > len(d_list):
            extra_d: dict[str, int] = defaultdict(int)
            for o, d in remaining:
                if o in o_set and d not in d_set and d not in o_set:
                    extra_d[d] += 1
            for d, _ in sorted(extra_d.items(), key=lambda kv: -kv[1]):
                if len(d_list) >= max_destinations:
                    break
                d_list.append(d)
                d_set.add(d)

        covered = []
        for o in o_list:
            for d in d_list:
                if (o, d) in remaining:
                    covered.append((o, d, remaining.pop((o, d))))
        orig_used = tuple(dict.fromkeys(o for o, _, _ in covered))
        dest_used = tuple(dict.fromkeys(d for _, d, _ in covered))
        batches.append((orig_used, dest_used, covered))
    return batches


def _single_batch_job(idx: int, task: tuple[str, str, str, str]) -> _BatchJob:
    o, d, day, ret = task
    return _BatchJob(
        indices=(idx,),
        tasks=(task,),
        origins=(o,),
        destinations=(d,),
        return_origins=(d,) if ret else (),
        return_destinations=(o,) if ret else (),
        dep_date=day,
        ret_date=ret,
        sweep_only=False,
    )


def _build_return_scope(
    o_batch: tuple[str, ...],
    d_batch: tuple[str, ...],
    parameters: dict,
    max_airports: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    alt = bool(parameters.get('alternate', False))
    oj = bool(parameters.get('openjaw', False))
    ret_origs = list(d_batch)
    ret_dests = list(o_batch)
    ret_orig_set = set(ret_origs)
    ret_dest_set = set(ret_dests)
    if oj:
        for code in parameters.get('destinations') or ():
            if len(ret_origs) >= max_airports:
                break
            if code not in ret_orig_set and code not in ret_dest_set:
                ret_origs.append(code)
                ret_orig_set.add(code)
    if alt:
        for code in parameters.get('origins') or ():
            if len(ret_dests) >= max_airports:
                break
            if code not in ret_dest_set and code not in ret_orig_set:
                ret_dests.append(code)
                ret_dest_set.add(code)
    return tuple(ret_origs), tuple(ret_dests)


def _next_batches(
    conn: sqlite3.Connection,
    search_id: str,
    busy: list[int],
    unbatched: set[int],
) -> deque[_BatchJob]:
    """Group pending tasks by date into multi-airport Google Flights batches (up to 7x7)."""
    meta_row = conn.execute(
        'SELECT status, parameters_json, started_at FROM searches WHERE id = ?',
        (search_id,),
    ).fetchone()
    if not meta_row or meta_row[0] != 'running':
        return deque()
    parameters = json.loads(meta_row[1])
    not_before = meta_row[2] if parameters.get('refresh_prices') else 0.0

    superfluous_indices, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
        conn, search_id, parameters, busy
    )
    if superfluous_indices:
        _mark_superfluous_tasks(conn, search_id, superfluous_indices)
        status_after = conn.execute('SELECT status FROM searches WHERE id = ?', (search_id,)).fetchone()
        if not status_after or status_after[0] != 'running':
            return deque()

    max_airports = max(1, int(MAX_BATCH_AIRPORTS))
    if max_airports <= 1 or query is not _DEFAULT_QUERY or fetch_query is not _DEFAULT_FETCH_QUERY:
        return deque(_single_batch_job(idx, tuple(t)) for idx, t in _next_tasks(conn, search_id, busy))

    origins = parameters.get('origins') or []
    destinations = parameters.get('destinations') or []
    alt = bool(parameters.get('alternate', False))
    oj = bool(parameters.get('openjaw', False))
    strict_rt = bool(parameters.get('roundtrip', True)) and not alt and not oj
    multi_pair = (len(origins) * len(destinations) - len(set(origins) & set(destinations))) > 1

    busy_set = set(busy)
    exclude = ''
    if busy:
        exclude = 'AND task_index NOT IN (' + ','.join('?' for _ in busy) + ')'

    # Sample prioritized candidate rows; when strict A/R has multiple airport pairs,
    # run one-way multi-airport batches before strict A/R so active pairs are known first.
    ow_first = 1 if (strict_rt and multi_pair) else 0
    candidate_rows = conn.execute(
        f"""
        SELECT task_index, origin, destination, dep_date, ret_date
        FROM search_tasks
        WHERE search_id = ? AND status = 'pending' {exclude}
        ORDER BY CASE WHEN ? AND ret_date != '' THEN 1 ELSE 0 END ASC, task_index ASC
        LIMIT ?
        """,
        (search_id, *busy, ow_first, CACHE_SCAN_SIZE),
    ).fetchall()
    if not candidate_rows:
        return deque()

    cached_head, consumed_empty = _consume_cache(conn, search_id, candidate_rows, not_before, parameters=parameters)
    if cached_head:
        if consumed_empty:
            extra, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
                conn, search_id, parameters, busy
            )
            if extra:
                _mark_superfluous_tasks(conn, search_id, extra)
                cached_head.update(extra)
        if len(candidate_rows) >= CACHE_SCAN_SIZE and len(cached_head) == len(candidate_rows):
            wake_worker()
            return deque()
        candidate_rows = [r for r in candidate_rows if r[0] not in cached_head]
        if not candidate_rows:
            wake_worker()
            return deque()

    # If strict Phase-2 round-trips are at the front, order candidate dates by cheapest viable legs.
    if any(r[4] for r in candidate_rows) and not any(r[4] == '' for r in candidate_rows):
        t_exclude = 'AND t.task_index NOT IN (' + ','.join('?' for _ in busy) + ')' if busy else ''
        candidate_rows = conn.execute(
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
              ON out_leg.origin = t.origin AND out_leg.destination = t.destination AND out_leg.dep_date = t.dep_date
            LEFT JOIN leg_min ret_leg
              ON ret_leg.origin = t.destination AND ret_leg.destination = t.origin AND ret_leg.dep_date = t.ret_date
            WHERE t.search_id = ? AND t.status = 'pending' {t_exclude}
            ORDER BY
              CASE
                WHEN t.ret_date = '' THEN 0
                WHEN out_leg.min_price IS NOT NULL AND ret_leg.min_price IS NOT NULL THEN 1
                WHEN out_leg.min_price IS NOT NULL OR ret_leg.min_price IS NOT NULL THEN 2
                ELSE 3
              END ASC,
              CASE
                WHEN t.ret_date = '' THEN t.task_index
                ELSE COALESCE(out_leg.min_price, 0) + COALESCE(ret_leg.min_price, 0)
              END ASC,
              t.task_index ASC
            LIMIT ?
            """,
            (search_id, search_id, *busy, CACHE_SCAN_SIZE),
        ).fetchall()

    ready_rows = [r for r in candidate_rows if r[0] not in wait_for_outbound]
    if not ready_rows:
        if busy_outbound_exists:
            return deque()
        ready_rows = candidate_rows

    # Collect up to WORKERS distinct `(dep_date, ret_date)` slices to fill parallel worker slots.
    target_dates: list[tuple[str, str]] = []
    seen_dates: set[tuple[str, str]] = set()
    pending_ow_dates: set[str] | None = None
    if strict_rt and multi_pair:
        pending_ow_dates = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT dep_date FROM search_tasks WHERE search_id = ? AND ret_date = '' AND status = 'pending'",
                (search_id,),
            ).fetchall()
        }

    for _, _, _, dep_d, ret_d in ready_rows:
        if (dep_d, ret_d) in seen_dates:
            continue
        if ret_d and pending_ow_dates:
            # Wait for in-flight one-ways on those specific dates before sweeping strict A/R.
            if dep_d in pending_ow_dates or ret_d in pending_ow_dates:
                continue
        seen_dates.add((dep_d, ret_d))
        target_dates.append((dep_d, ret_d))
        if len(target_dates) >= max(WORKERS, 4):
            break

    if not target_dates:
        return deque()

    leg_prices: dict[tuple[str, str, str], float] | None = None
    out_batches: deque[_BatchJob] = deque()
    any_date_cached = False

    for dep_d, ret_d in target_dates:
        date_rows = conn.execute(
            f"""
            SELECT task_index, origin, destination, dep_date, ret_date
            FROM search_tasks
            WHERE search_id = ? AND status = 'pending' AND dep_date = ? AND ret_date = ? {exclude}
            ORDER BY task_index ASC
            """,
            (search_id, dep_d, ret_d, *busy),
        ).fetchall()
        if not date_rows:
            continue
        cached_date, date_consumed_empty = _consume_cache(
            conn, search_id, date_rows, not_before, parameters=parameters
        )
        if cached_date:
            any_date_cached = True
            if date_consumed_empty:
                extra, wait_for_outbound, busy_outbound_exists = _analyze_split_dependencies(
                    conn, search_id, parameters, busy
                )
                if extra:
                    _mark_superfluous_tasks(conn, search_id, extra)
                    cached_date.update(extra)
                    if not _search_is_running(search_id, conn):
                        return deque()
        uncached_rows = [r for r in date_rows if r[0] not in cached_date and r[0] not in busy_set]
        if not ret_d:
            elig = [r for r in uncached_rows if r[0] not in wait_for_outbound]
            if not elig:
                if busy_outbound_exists:
                    continue
                elig = uncached_rows
            uncached_rows = elig
        if not uncached_rows:
            continue

        direct_singles = [r for r in uncached_rows if r[0] in unbatched]
        batchable = [r for r in uncached_rows if r[0] not in unbatched]
        for r in direct_singles:
            out_batches.append(_single_batch_job(r[0], (r[1], r[2], r[3], r[4])))

        if not batchable:
            continue

        if not ret_d:
            # One-way batching: partition by direction/origin/destination up to 7x7.
            # Keep outbound (origin in origins, dest in destinations) separate from return direction when dates overlap.
            orig_set = set(origins)
            dest_set = set(destinations)
            forward = [r for r in batchable if r[1] in orig_set and r[2] in dest_set]
            forward_ids = {r[0] for r in forward}
            reverse = [r for r in batchable if r[0] not in forward_ids]
            for group_rows in (forward, reverse):
                if not group_rows:
                    continue
                for o_b, d_b, covered in _partition_route_batches(
                    ((r[1], r[2], r) for r in group_rows),
                    max_origins=max_airports,
                    max_destinations=max_airports,
                ):
                    out_batches.append(
                        _BatchJob(
                            indices=tuple(item[2][0] for item in covered),
                            tasks=tuple((item[2][1], item[2][2], item[2][3], item[2][4]) for item in covered),
                            origins=o_b,
                            destinations=d_b,
                            return_origins=(),
                            return_destinations=(),
                            dep_date=dep_d,
                            ret_date='',
                            sweep_only=False,
                        )
                    )
        elif alt or oj:
            # Flexible round-trip batching respecting `alternate` and `openjaw`.
            for o_b, d_b, covered in _partition_route_batches(
                ((r[1], r[2], r) for r in batchable),
                max_origins=max_airports if alt else 1,
                max_destinations=max_airports if oj else 1,
            ):
                ret_o, ret_dest = _build_return_scope(o_b, d_b, parameters, max_airports)
                out_batches.append(
                    _BatchJob(
                        indices=tuple(item[2][0] for item in covered),
                        tasks=tuple((item[2][1], item[2][2], item[2][3], item[2][4]) for item in covered),
                        origins=o_b,
                        destinations=d_b,
                        return_origins=ret_o,
                        return_destinations=ret_dest,
                        dep_date=dep_d,
                        ret_date=ret_d,
                        sweep_only=False,
                    )
                )
        else:
            # Strict A/R (`alternate=False, openjaw=False`):
            # Query active pairs (with priced one-ways in both directions) directly as 1x1 cheapest-first,
            # and sweep remaining pairs together in 1 MultiRT check so dead routes take 1 request instead of N.
            if leg_prices is None:
                leg_prices = {
                    (r[0], r[1], r[2]): float(r[3])
                    for r in conn.execute(
                        """
                        SELECT origin, destination, dep_date, MIN(price)
                        FROM search_offers
                        WHERE search_id = ? AND kind = 'oneway'
                        GROUP BY origin, destination, dep_date
                        """,
                        (search_id,),
                    ).fetchall()
                }
            active_rt = []
            inactive_rt = []
            for r in batchable:
                p_out = leg_prices.get((r[1], r[2], dep_d))
                p_ret = leg_prices.get((r[2], r[1], ret_d))
                if p_out is not None and p_ret is not None:
                    active_rt.append((p_out + p_ret, r))
                else:
                    inactive_rt.append(r)
            active_rt.sort(key=lambda item: (item[0], item[1][0]))
            for _, r in active_rt:
                out_batches.append(_single_batch_job(r[0], (r[1], r[2], r[3], r[4])))
            if len(inactive_rt) == 1:
                r = inactive_rt[0]
                out_batches.append(_single_batch_job(r[0], (r[1], r[2], r[3], r[4])))
            elif len(inactive_rt) >= 2:
                for o_b, d_b, covered in _partition_route_batches(
                    ((r[1], r[2], r) for r in inactive_rt),
                    max_origins=max_airports,
                    max_destinations=max_airports,
                ):
                    if len(covered) == 1:
                        r = covered[0][2]
                        out_batches.append(_single_batch_job(r[0], (r[1], r[2], r[3], r[4])))
                    else:
                        out_batches.append(
                            _BatchJob(
                                indices=tuple(item[2][0] for item in covered),
                                tasks=tuple((item[2][1], item[2][2], item[2][3], item[2][4]) for item in covered),
                                origins=o_b,
                                destinations=d_b,
                                return_origins=d_b,
                                return_destinations=o_b,
                                dep_date=dep_d,
                                ret_date=ret_d,
                                sweep_only=True,
                            )
                        )

        if len(out_batches) >= WORKERS * 2:
            break

    if any_date_cached and not out_batches:
        wake_worker()
    return out_batches


def run_batch(
    search_id: str,
    batch: _BatchJob,
    stop: threading.Event | None,
    unbatched: dict[str, set[int]],
    unbatched_lock: threading.Lock,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    if (
        len(batch.indices) == 1
        and not batch.sweep_only
        and len(batch.origins) == 1
        and len(batch.destinations) == 1
        and len(batch.return_origins) <= 1
        and len(batch.return_destinations) <= 1
    ):
        run_task(search_id, batch.indices[0], batch.tasks[0], stop, conn=conn)
        return

    _mark_in_flight_many(search_id, batch.indices)
    http_attempts = 0

    def _on_http_attempt() -> None:
        nonlocal http_attempts
        http_attempts += 1

    try:
        with (db() if conn is None else nullcontext(conn)) as conn:
            meta_row = conn.execute(
                'SELECT status, started_at, parameters_json FROM searches WHERE id = ?',
                (search_id,),
            ).fetchone()
            if not meta_row or meta_row[0] != 'running':
                return
            started_at = meta_row[1]
            parameters = json.loads(meta_row[2])
            not_before = started_at if parameters.get('refresh_prices') else 0.0

            placeholders = ','.join('?' for _ in batch.indices)
            pending_set = {
                r[0]
                for r in conn.execute(
                    f"SELECT task_index FROM search_tasks WHERE search_id = ? AND status = 'pending' AND task_index IN ({placeholders})",
                    (search_id, *batch.indices),
                ).fetchall()
            }
            if not pending_set:
                return

            def should_continue():
                return (
                    (stop is None or not stop.is_set())
                    and not _callback_wait(search_id)
                    and _search_is_running(search_id, conn=conn)
                )

            batch_key = json.dumps([
                'batch-v1',
                batch.origins,
                batch.destinations,
                batch.return_origins,
                batch.return_destinations,
                batch.dep_date,
                batch.ret_date,
            ])
            with _coalesce_lock(batch_key):
                if not should_continue():
                    raise TaskAborted()
                active_rows = [
                    (idx, *task)
                    for idx, task in zip(batch.indices, batch.tasks)
                    if idx in pending_set
                ]
                cached_now, _ = _consume_cache(conn, search_id, active_rows, not_before, parameters=parameters)
                active_items = [
                    (idx, task)
                    for idx, task in zip(batch.indices, batch.tasks)
                    if idx in pending_set and idx not in cached_now
                ]
                if not active_items:
                    return

                legs = [(batch.dep_date, batch.origins, batch.destinations)]
                if batch.ret_date:
                    legs.append((batch.ret_date, batch.return_origins, batch.return_destinations))
                q = create_multi_query(
                    legs,
                    currency='EUR',
                    language='en',
                    roundtrip=bool(batch.ret_date),
                    hide_separate_and_self_transfer=True,
                )
                result = _request_flights_result(
                    q.params(),
                    should_continue,
                    expected=(batch.origins, batch.destinations, batch.dep_date, batch.ret_date),
                    on_http_attempt=_on_http_attempt,
                )
                if result.outcome == OUTCOME_PARTIAL_READABLE:
                    raise PartialSourceResponseError(
                        result.diagnostic.message, diagnostic=result.diagnostic, result=result
                    )

                stamp = dt.datetime.now(dt.timezone.utc).isoformat()
                orig_allowed = set(batch.origins)
                dest_allowed = set(batch.destinations)
                offers_by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
                url_by_pair: dict[tuple[str, str], str] = {}

                for f in result.flights:
                    if not valid_price(f.price) or not f.flights:
                        continue
                    segments = [asdict(s) for s in f.flights]
                    fo = segments[0]['from_airport']['code']
                    fd = segments[-1]['to_airport']['code']
                    if fo not in orig_allowed or fd not in dest_allowed or fo == fd:
                        continue
                    departure = dt.date(*segments[0]['departure']['date']).isoformat()
                    if departure != batch.dep_date:
                        continue
                    pair = (fo, fd)
                    url = url_by_pair.get(pair)
                    if url is None:
                        if not batch.ret_date:
                            url = create_multi_query([(batch.dep_date, (fo,), (fd,))], roundtrip=False).url()
                        else:
                            url = create_multi_query(
                                [(batch.dep_date, (fo,), (fd,)), (batch.ret_date, batch.return_origins, batch.return_destinations)],
                                roundtrip=True,
                            ).url()
                        url_by_pair[pair] = url
                    offers_by_pair[pair].append(
                        {
                            'price': f.price,
                            'airlines': f.airlines,
                            'segments': segments,
                            'origin': fo,
                            'destination': fd,
                            'date': batch.dep_date,
                            'return_date': batch.ret_date,
                            'url': url,
                            'found_at': stamp,
                            'stops': len(segments) - 1,
                            'kind': 'roundtrip' if batch.ret_date else 'oneway',
                        }
                    )

                if result.outcome == OUTCOME_VERIFIED_OFFERS and not offers_by_pair:
                    diag = SourceDiagnostic(
                        outcome=OUTCOME_UNKNOWN_SCHEMA,
                        code='flight_route_or_date_mismatch',
                        attempt=result.diagnostic.attempt,
                        key=result.diagnostic.key,
                        fields=('segments',),
                        message='Voli restituiti da Google non coerenti con rotta o data richiesta.',
                    )
                    raise UnknownSchemaError(diag.message, diagnostic=diag)

                unpriced_set = set(result.unpriced_routes)
                total_rows = len(result.flights) + result.unpriced_count
                complete_empty_safe = (
                    result.outcome == OUTCOME_CONFIRMED_EMPTY or total_rows < BATCH_COMPLETE_CEILING
                )

                fallback_indices: list[int] = []
                with write_lock, _tx(conn):
                    now_wall = time.time()
                    attempts_logged = False
                    for idx, task in active_items:
                        o, d, day, ret = task
                        pair_offers = offers_by_pair.get((o, d), [])
                        if batch.sweep_only:
                            if not pair_offers and (o, d) not in unpriced_set and complete_empty_safe:
                                c_key = cache_key(task)
                                conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (c_key, now_wall, '[]'))
                                conn.execute(
                                    'INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)',
                                    (c_key, now_wall, OUTCOME_CONFIRMED_EMPTY),
                                )
                                _store_task_result(
                                    conn,
                                    search_id,
                                    idx,
                                    [],
                                    False,
                                    now_wall,
                                    outcome=OUTCOME_CONFIRMED_EMPTY,
                                    http_attempts=http_attempts if not attempts_logged else 0,
                                )
                                attempts_logged = True
                            else:
                                fallback_indices.append(idx)
                        else:
                            if pair_offers:
                                pair_outcome = OUTCOME_VERIFIED_OFFERS
                            elif (o, d) in unpriced_set:
                                pair_outcome = OUTCOME_UNPRICED_FLIGHTS
                            elif complete_empty_safe:
                                pair_outcome = OUTCOME_CONFIRMED_EMPTY
                            else:
                                pair_outcome = 'batch_empty'

                            if pair_outcome in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS):
                                t_key = _task_cache_key(task, parameters)
                                serialized = json.dumps(pair_offers)
                                conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (t_key, now_wall, serialized))
                                conn.execute('INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)', (t_key, now_wall, pair_outcome))
                                strict_key = cache_key(task)
                                if ret and t_key != strict_key and pair_outcome == OUTCOME_CONFIRMED_EMPTY:
                                    conn.execute('INSERT OR REPLACE INTO cache VALUES (?, ?, ?)', (strict_key, now_wall, '[]'))
                                    conn.execute(
                                        'INSERT OR REPLACE INTO cache_meta VALUES (?, ?, ?)',
                                        (strict_key, now_wall, OUTCOME_CONFIRMED_EMPTY),
                                    )
                            _store_task_result(
                                conn,
                                search_id,
                                idx,
                                pair_offers,
                                False,
                                now_wall,
                                outcome=pair_outcome,
                                http_attempts=http_attempts if not attempts_logged else 0,
                            )
                            attempts_logged = True

                    if not attempts_logged and http_attempts > 0:
                        conn.execute(
                            'UPDATE searches SET http_requests = http_requests + ?, revision = revision + 1 WHERE id = ?',
                            (int(http_attempts), search_id),
                        )

                if fallback_indices:
                    with unbatched_lock:
                        unbatched.setdefault(search_id, set()).update(fallback_indices)
    except TaskAborted:
        _increment_task_attempts(search_id, batch.indices[0], http_attempts)
        return
    except (PartialSourceResponseError, CallbackStatusError, UnknownSchemaError) as exc:
        if isinstance(exc, MissingDatasetError):
            _increment_task_attempts(search_id, batch.indices[0], http_attempts)
            _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic)
            return
        # Fall back to single-pair verification so an isolated problematic airport never masks sibling routes.
        _increment_task_attempts(search_id, batch.indices[0], http_attempts)
        with unbatched_lock:
            unbatched.setdefault(search_id, set()).update(batch.indices)
        return
    except SourceRestrictionError as exc:
        _increment_task_attempts(search_id, batch.indices[0], http_attempts)
        _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic, global_block=True)
    except SourceResponseError as exc:
        _increment_task_attempts(search_id, batch.indices[0], http_attempts)
        _record_task_error(search_id, str(exc), diagnostic=exc.diagnostic)
    except Exception:
        logger.exception('Unexpected error in batch %s:%s', search_id, batch.indices)
        _increment_task_attempts(search_id, batch.indices[0], http_attempts)
        _record_task_error(search_id, 'Errore imprevisto durante la verifica. Avanzamento salvato, scegli Riprendi.')
    finally:
        _clear_in_flight_many(search_id, batch.indices)
        wake_worker()


def worker(stop: threading.Event) -> None:
    pending: dict[tuple[str, tuple[int, ...]], tuple[Future[None], sqlite3.Connection]] = {}
    running_keys = {}
    available_connections: list[sqlite3.Connection] = []
    rt_buffers: dict[str, deque] = {}
    unbatched_tasks: dict[str, set[int]] = {}
    unbatched_lock = threading.Lock()
    cache_scans: dict[str, tuple[float, int | None]] = {}
    rr_last_id: str | None = None
    should_check = True
    last_cache_cleanup = time.monotonic()

    # Each task borrows an exclusive connection until its future ends. Close these
    # connections after all executor threads have stopped, including on shutdown.
    with db() as conn, ExitStack() as task_connections, ThreadPoolExecutor(max_workers=WORKERS) as pool:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_search_tasks_dates'"
        ).fetchone():
            with write_lock, _tx(conn):
                conn.execute(
                    'CREATE INDEX IF NOT EXISTS idx_search_tasks_dates ON search_tasks(search_id, status, dep_date, ret_date, task_index)'
                )
        _worker_failed.clear()
        while not stop.is_set():
            if should_check or worker_wake.is_set():
                worker_wake.clear()
                should_check = True
            finished = [key for key, (future, _) in pending.items() if future.done()]
            if finished:
                for key in finished:
                    future, task_conn = pending.pop(key)
                    running_keys.pop(key, None)
                    if future.exception() is not None:
                        logger.error('Worker task failed', exc_info=future.exception())
                        _record_task_error(key[0], 'Verifica interrotta. I progressi sono salvati, scegli Riprendi.')
                    available_connections.append(task_conn)
                should_check = True

            pause_wait_hint = 0.0
            if should_check:
                should_check = False
                active_rows = conn.execute(
                    "SELECT id, resumed_after_pause, total_tasks FROM searches WHERE status = 'running' ORDER BY seq ASC"
                ).fetchall()
                active_set = {r[0] for r in active_rows}
                # Clean up finished searches without taking the database writer
                # lock on each scheduling pass while a long search is recovering.
                if _callback_recovery or _resume_anchors:
                    with write_lock:
                        stale_recoveries = [sid for sid in _callback_recovery if sid not in active_set]
                        for sid in stale_recoveries:
                            if not _search_is_running(sid, conn):
                                _callback_recovery.pop(sid, None)
                        stale_anchors = [sid for sid in _resume_anchors if sid not in active_set]
                        for sid in stale_anchors:
                            if not _search_is_running(sid, conn):
                                _resume_anchors.pop(sid, None)
                for stale_sid in list(cache_scans.keys() - active_set):
                    cache_scans.pop(stale_sid, None)
                for stale_sid in list(rt_buffers):
                    if stale_sid not in active_set:
                        rt_buffers.pop(stale_sid, None)
                with unbatched_lock:
                    for stale_sid in list(unbatched_tasks):
                        if stale_sid not in active_set:
                            unbatched_tasks.pop(stale_sid, None)

                if not active_rows and not pending and time.monotonic() - last_cache_cleanup >= CACHE_CLEANUP_INTERVAL:
                    try:
                        _cleanup_expired_cache()
                    except sqlite3.Error:
                        logger.warning('Periodic cache cleanup failed', exc_info=True)
                    last_cache_cleanup = time.monotonic()

                if active_rows:
                    pause_info = _current_source_pause(conn)
                    pause_active = pause_info['remaining'] > 0
                    if pause_active:
                        rt_buffers.clear()
                    active_ids = [r[0] for r in active_rows]
                    resumed_map = {r[0]: float(r[1] or 0.0) for r in active_rows}
                    totals = {r[0]: r[2] for r in active_rows}
                    use_batches = (
                        MAX_BATCH_AIRPORTS > 1
                        and query is _DEFAULT_QUERY
                        and fetch_query is _DEFAULT_FETCH_QUERY
                    )

                    if rr_last_id in active_ids:
                        start_idx = (active_ids.index(rr_last_id) + 1) % len(active_ids)
                        order = active_ids[start_idx:] + active_ids[:start_idx]
                    else:
                        order = active_ids

                    queues: deque[tuple[str, deque[_BatchJob]]] = deque()
                    for sid in order:
                        retry_wait = _callback_wait(sid)
                        if retry_wait > 0:
                            pause_wait_hint = min(pause_wait_hint or retry_wait, retry_wait)
                            continue
                        busy = [idx for (s, idxs) in pending if s == sid for idx in idxs]
                        if totals[sid] > CACHE_BATCH_SIZE:
                            token = max(resumed_map[sid], pause_info['updated_at'] if pause_active else 0.0)
                            previous, after = cache_scans.get(sid, (-1, -1))
                            if previous != token:
                                after = -1
                                rt_buffers.pop(sid, None)
                            if after is not None:
                                try:
                                    after = _scan_cache(conn, sid, busy, after)
                                except Exception:
                                    logger.exception('Cache scan failed for search %s', sid)
                                    _record_task_error(
                                        sid,
                                        'Errore interno durante la lettura della cache. Avanzamento salvato, scegli Riprendi.',
                                    )
                                    continue
                                cache_scans[sid] = (token, after)
                                if after is not None:
                                    wake_worker()
                                    continue
                        if not use_batches:
                            buf = rt_buffers.get(sid)
                            if buf and not pause_active:
                                busy_set = set(busy)
                                while buf and buf[0].indices[0] in busy_set:
                                    buf.popleft()
                                if buf:
                                    queues.append((sid, buf))
                                    continue
                                rt_buffers.pop(sid, None)
                        try:
                            if use_batches:
                                with unbatched_lock:
                                    sid_unbatched = set(unbatched_tasks.get(sid, ()))
                                batches = _next_batches(conn, sid, busy, sid_unbatched)
                            else:
                                batches = deque(_single_batch_job(idx, tuple(t)) for idx, t in _next_tasks(conn, sid, busy))
                        except Exception:
                            logger.exception('Task scheduling failed for search %s', sid)
                            _record_task_error(
                                sid,
                                'Errore interno durante la pianificazione delle richieste. Avanzamento salvato, scegli Riprendi.',
                            )
                            continue
                        if batches:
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
                                if not use_batches and len(batches) > 1 and all(
                                    b.ret_date != '' and b.indices[0] >= 3 for b in batches
                                ):
                                    rt_buffers[sid] = batches
                                queues.append((sid, batches))
                        else:
                            _finalize_if_no_pending(conn, sid, len(busy))

                    while queues and len(pending) < WORKERS:
                        sid, batches = queues.popleft()
                        batch = batches.popleft()
                        sig = (
                            batch.origins,
                            batch.destinations,
                            batch.return_origins,
                            batch.return_destinations,
                            batch.dep_date,
                            batch.ret_date,
                            batch.sweep_only,
                        )
                        if sig in running_keys.values():
                            if batches:
                                queues.append((sid, batches))
                            continue
                        try:
                            task_conn = (
                                available_connections.pop() if available_connections
                                else task_connections.enter_context(db(check_same_thread=False))
                            )
                        except sqlite3.Error:
                            logger.exception('Failed to open worker task connection for search %s', sid)
                            _record_task_error(
                                sid,
                                'Archivio temporaneamente non disponibile. Avanzamento salvato, scegli Riprendi.',
                            )
                            continue
                        _mark_in_flight_many(sid, batch.indices)
                        try:
                            if (
                                len(batch.indices) == 1
                                and not batch.sweep_only
                                and len(batch.origins) == 1
                                and len(batch.destinations) == 1
                                and len(batch.return_origins) <= 1
                                and len(batch.return_destinations) <= 1
                            ):
                                future = pool.submit(run_task, sid, batch.indices[0], batch.tasks[0], stop, conn=task_conn)
                            else:
                                future = pool.submit(
                                    run_batch, sid, batch, stop, unbatched_tasks, unbatched_lock, conn=task_conn
                                )
                            pending[(sid, batch.indices)] = (future, task_conn)
                            running_keys[(sid, batch.indices)] = sig
                            future.add_done_callback(lambda _: wake_worker())
                        except Exception:
                            _clear_in_flight_many(sid, batch.indices)
                            raise
                        rr_last_id = sid
                        if batches:
                            queues.append((sid, batches))
                        elif not use_batches:
                            rt_buffers.pop(sid, None)

            if stop.is_set():
                break
            timeout = min(60.0, max(0.01, pause_wait_hint)) if pause_wait_hint > 0 else 1.0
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


def _supervise_worker(stop: threading.Event) -> None:
    """Reopen queue connections after unexpected failures, keeping pending work in SQLite."""
    delay = 0.5
    while not stop.is_set():
        try:
            worker(stop)
        except Exception:
            _worker_failed.set()
            logger.exception('Search worker failed, reopening queue')
            _notify_views()
            if stop.wait(delay):
                return
            delay = min(delay * 2, 15)


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    global _reader_db
    mark_running_interrupted()
    restore_source_state(force=True)
    _cleanup_expired_cache()
    _reader_db = DB
    stop = threading.Event()
    thread = threading.Thread(target=_supervise_worker, args=(stop,), daemon=True, name='search-worker')
    thread.start()
    try:
        yield
    finally:
        stop.set()
        wake_worker()
        _notify_rate_waiters()
        _notify_views()
        await asyncio.to_thread(thread.join, 45)
        _reset_http_client()
        with _reader_lock:
            _reader_db = None
            while _idle_readers:
                _idle_readers.pop().close()
        try:
            with db() as conn:
                conn.execute('PRAGMA optimize')
                conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
        except sqlite3.Error:
            pass


_HTML_CSP = (
    b"default-src 'self'; "
    b"script-src 'self'; "
    b"style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data:; "
    b"font-src 'self'; "
    b"connect-src 'self'; "
    b"worker-src 'self'; "
    b"object-src 'none'; "
    b"base-uri 'self'; "
    b"frame-ancestors 'none'"
)
_BASE_SECURITY_HEADERS = (
    (b'x-content-type-options', b'nosniff'),
    (b'x-frame-options', b'DENY'),
    (b'referrer-policy', b'no-referrer'),
    (b'permissions-policy', b'camera=(), microphone=(), geolocation=()'),
)


class _SecurityHeadersMiddleware:
    """Zero-overhead pure ASGI middleware for security and cache-control headers."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        path = scope.get('path') or ''

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                raw_headers = list(message.get('headers') or ())
                existing = {k.lower() for k, _ in raw_headers}
                for key, val in _BASE_SECURITY_HEADERS:
                    if key not in existing:
                        raw_headers.append((key, val))
                if path == '/' and b'content-security-policy' not in existing:
                    raw_headers.append((b'content-security-policy', _HTML_CSP))
                elif path.startswith('/api/') and b'cache-control' not in existing:
                    raw_headers.append((b'cache-control', b'no-store'))
                elif path.startswith('/static/') and b'cache-control' not in existing:
                    raw_headers.append((b'cache-control', b'no-cache'))
                message = {**message, 'headers': raw_headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


app = FastAPI(lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=4096, compresslevel=4)
app.add_middleware(_SecurityHeadersMiddleware)


@app.exception_handler(sqlite3.OperationalError)
async def _storage_unavailable(request, exc):
    logger.error('Storage unavailable: %s', exc)
    return JSONResponse({'detail': 'Archivio temporaneamente non disponibile. Riprova tra poco.'},
                        status_code=503, headers={'Retry-After': '2'})


def public(search_id: str, page: int = 1, limit: int = DEFAULT_PAGE_SIZE, direct: bool = False,
           *, known_offers: int | None = None, expand_budget: bool = False) -> dict:
    if page < 1:
        raise ValueError('Pagina non valida')
    if limit < 1:
        raise ValueError('Limite pagina non valido')

    # A worker clears its in-flight marker only after committing its result.
    # Sample it first so a zero count cannot hide results newer than this view.
    in_flight = in_flight_count(search_id)
    with read_db() as conn:
        conn.execute('BEGIN')
        meta = _read_meta(conn, search_id)
        superfluous_tasks, deferred_tasks, unpriced_tasks = _progress_counts(conn, meta)
        pause_info = _current_source_pause(conn)
        snapshot = result_snapshot(conn, meta, direct, expand_budget=expand_budget)
        total_results = snapshot.total_results
        page_results = None if known_offers == meta['offers_revision'] else materialize_page(
            conn, snapshot.page((page - 1) * limit, limit)
        )
        previous_best = None
        previous_id = meta['parameters'].get('previous_search_id')
        if previous_id and meta['status'] == 'complete':
            try:
                previous = _read_meta(conn, previous_id)
            except ValueError:
                previous = None
            if previous is not None:
                previous_best = result_snapshot(conn, previous, direct, expand_budget=expand_budget).best_price

    total_tasks = meta['total_tasks']
    done = meta['done']
    cached = meta['cached']
    verified_tasks = done - superfluous_tasks
    pending_tasks = total_tasks - done - deferred_tasks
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
        eta = round(remaining * seg_elapsed / seg_net_done) if seg_net_done else _estimate_remaining_pacing(meta, remaining)
    else:
        eta = round(remaining * elapsed / network_done) if network_done else None
    uncertain = snapshot.uncertain_excluded
    partial_reason = (
        f'Escluse {uncertain} combinazioni con ordine temporale incerto (fuso orario mancante o cambio ora legale).'
        if uncertain > 0
        else None
    )

    wait_seconds = (
        math.ceil(pause_info['remaining'])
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
        'offers_revision': meta['offers_revision'],
        'in_flight': in_flight,
        'total_tasks': total_tasks,
        'verified_tasks': verified_tasks,
        'unpriced_tasks': unpriced_tasks,
        'superfluous_tasks': superfluous_tasks,
        'deferred_tasks': deferred_tasks,
        'pending_tasks': pending_tasks,
        'http_requests': http_requests,
        'worker_recovering': _worker_failed.is_set(),
        'callback_wait_seconds': round(_callback_wait(search_id), 2) if meta['status'] == 'running' else 0,
        'partial_results': partial_results,
        'results': page_results,
        'total_results': total_results,
        'page': page,
        'page_size': limit,
        'expand_budget': expand_budget,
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
    if _worker_failed.is_set():
        return JSONResponse({'ok': False, 'worker_recovering': True}, status_code=503)
    return {
        'ok': True,
        'source': f'Google Flights · fast-flights {_FAST_FLIGHTS_VERSION}',
        'source_wait_seconds': max(0, round(pause_info['remaining'])),
        'source_pause_code': pause_info['code'],
        'source_wait_source': pause_info['source'],
    }


@app.get('/api/searches')
def history():
    with read_db() as conn:
        rows = conn.execute(
            'SELECT id, status, parameters_json, started_at FROM searches ORDER BY seq DESC LIMIT 20'
        ).fetchall()
    return [{'id': r[0], 'status': r[1], 'parameters': json.loads(r[2]), 'started_at': r[3]} for r in rows]


def _estimate_network_requests(
    normalized: dict,
    num_days: int,
    single_count: int,
    quote_count: int,
    cached: int = 0,
    fast_cached: int = 0,
) -> tuple[int, int]:
    """Estimate batched HTTP calls in O(|origins| * |destinations|) without allocating task lists."""
    total_net = max(0, single_count + quote_count - cached)
    fast_net = max(0, single_count - fast_cached)
    max_airports = max(1, int(MAX_BATCH_AIRPORTS))
    if max_airports <= 1:
        return total_net, fast_net

    origins = normalized.get('origins') or []
    destinations = normalized.get('destinations') or []
    pairs = [(o, d, None) for o in origins for d in destinations if o != d]
    if not pairs:
        return total_net, fast_net

    out_b = len(_partition_route_batches(pairs, max_origins=max_airports, max_destinations=max_airports))
    if not normalized.get('roundtrip', True):
        fast_raw = min(single_count, out_b * num_days)
        fast_req = min(fast_net, max(1 if fast_net else 0, round(fast_raw * fast_net / single_count))) if single_count else 0
        return fast_req, fast_req

    low = int(normalized.get('min') or 1)
    high = int(normalized.get('max') or low)
    ret_pairs = [(d, o, None) for o, d, _ in pairs]
    ret_b = len(_partition_route_batches(ret_pairs, max_origins=max_airports, max_destinations=max_airports))
    fast_raw = min(single_count, out_b * num_days + ret_b * (num_days + high - low))
    fast_req = min(fast_net, max(1 if fast_net else 0, round(fast_raw * fast_net / single_count))) if single_count else 0
    if not quote_count:
        return fast_req, fast_req

    alt = bool(normalized.get('alternate', False))
    oj = bool(normalized.get('openjaw', False))
    rt_dates = num_days * (high - low + 1)
    if alt or oj:
        rt_b = len(
            _partition_route_batches(
                pairs,
                max_origins=max_airports if alt else 1,
                max_destinations=max_airports if oj else 1,
            )
        )
        rt_raw = min(quote_count, rt_b * rt_dates)
    else:
        est_per_date = min(len(pairs), out_b + min(len(origins), len(destinations)))
        rt_raw = min(quote_count, est_per_date * rt_dates)
    quote_net = max(0, total_net - fast_net)
    rt_req = min(quote_net, max(1 if quote_net else 0, round(rt_raw * quote_net / quote_count))) if quote_count else 0
    return fast_req + rt_req, fast_req


def _estimate_remaining_pacing(meta: dict, remaining: int) -> int:
    if remaining <= 0:
        return 0
    params = meta.get('parameters') or {}
    try:
        s_d = dt.date.fromisoformat(params.get('start', ''))
        e_d = dt.date.fromisoformat(params.get('end', ''))
        num_days = max(1, (e_d - s_d).days + 1)
        origins = params.get('origins') or []
        destinations = params.get('destinations') or []
        overlap = len(set(origins) & set(destinations))
        pairs_cnt = len(origins) * len(destinations) - overlap
        if pairs_cnt > 0:
            roundtrip = bool(params.get('roundtrip', True))
            low = int(params.get('min') or 1)
            high = int(params.get('max') or low)
            singles = pairs_cnt * num_days
            quotes = 0
            if roundtrip:
                singles += pairs_cnt * (num_days + high - low) - overlap * (overlap - 1) * max(0, num_days - low)
                if not params.get('split_only'):
                    quotes = pairs_cnt * num_days * (high - low + 1)
            full_req, _ = _estimate_network_requests(params, num_days, singles, quotes)
            scaled_req = max(1, round(full_req * remaining / max(1, singles + quotes)))
            return _estimate_pacing_seconds(min(remaining, scaled_req))
    except (ValueError, TypeError):
        pass
    return _estimate_pacing_seconds(remaining)


@app.post('/api/estimate')
def estimate(p: dict):
    try:
        normalized, num_days, single_count, quote_count = _plan_shape(p)
        total = single_count + quote_count
        cached = fast_cached = 0
        with read_db() as conn:
            cutoff = _cache_cutoff()
            if not normalized.get('refresh_prices') and conn.execute(
                'SELECT 1 FROM cache WHERE stamp > ? LIMIT 1', (cutoff,)
            ).fetchone():
                for batch in batched(_ordered_tasks(normalized, num_days), 512):
                    keys = {_task_cache_key(t, normalized): not t[3] for t in batch}
                    placeholders = ','.join('?' for _ in keys)
                    hits = conn.execute(
                        f'SELECT key FROM cache WHERE key IN ({placeholders}) AND stamp > ?', (*keys, cutoff)
                    )
                    for (key,) in hits:
                        cached += 1
                        fast_cached += keys[key]
            pause_info = _current_source_pause(conn)
        network_tasks = total - cached
        network_requests, fast_network_requests = _estimate_network_requests(
            normalized, num_days, single_count, quote_count, cached=cached, fast_cached=fast_cached
        )
        wait_seconds = max(0, round(pause_info['remaining']))
        resp = {
            'tasks': total,
            'cached': cached,
            'network_tasks': network_tasks,
            'network_requests': network_requests,
            'minimum_seconds': _estimate_pacing_seconds(network_requests),
            'workers': WORKERS,
            'internal_limit_tasks': MAX_TASKS,
            'source_wait_seconds': wait_seconds,
            'source_wait_source': pause_info['source'] if wait_seconds > 0 else None,
            'source_pause_code': pause_info['code'] if wait_seconds > 0 else None,
            'source_pause_reason': pause_info['reason'] if wait_seconds > 0 else None,
        }
        if quote_count:
            fast_net = single_count - fast_cached
            resp['fast_tasks'] = single_count
            resp['fast_network_tasks'] = fast_net
            resp['fast_network_requests'] = fast_network_requests
            resp['fast_minimum_seconds'] = _estimate_pacing_seconds(fast_network_requests)
        return resp
    except ValueError as exc:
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
def create(p: dict, request_id: Annotated[str | None, Header(alias='Idempotency-Key')] = None):
    try:
        if request_id is not None:
            try:
                request_id = uuid.UUID(request_id).hex
            except ValueError as exc:
                raise ValueError('Identificativo della richiesta non valido') from exc
        normalized, tasks = plan(p)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    requested_id = normalized.pop('previous_search_id', None)
    if normalized.get('refresh_prices'):
        previous_id = _previous_search(normalized, requested_id)
        if previous_id:
            normalized['previous_search_id'] = previous_id
    return public(_create_search_record(normalized, tasks, request_id))


def get(i: str, page: int = 1, direct: bool = False, *, known_offers: int | None = None,
        expand_budget: bool = False):
    if page < 1:
        raise HTTPException(400, 'Pagina non valida')
    try:
        return public(i, page=page, direct=direct, known_offers=known_offers, expand_budget=expand_budget)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


def _unchanged(search_id: str, revision: int, flights: int) -> bool:
    with read_db() as conn:
        row = conn.execute('SELECT revision, status FROM searches WHERE id = ?', (search_id,)).fetchone()
    return bool(row and row[0] == revision and row[1] == 'running' and in_flight_count(search_id) == flights)


@app.get('/api/searches/{i}')
async def search_view(i: str, page: int = 1, direct: bool = False, since: int | None = None,
                      flights: int = 0, known_offers: int | None = None, expand_budget: bool = False):
    """Optional long poll. Subscribe before checking to avoid losing the last commit."""
    if page < 1:
        raise HTTPException(400, 'Pagina non valida')
    if since is not None:
        pair = (asyncio.get_running_loop(), asyncio.Event())
        with _view_lock:
            _view_listeners[i].add(pair)
        try:
            if await run_in_threadpool(_unchanged, i, since, flights):
                try:
                    await asyncio.wait_for(pair[1].wait(), timeout=6)
                except TimeoutError:
                    pass
        finally:
            with _view_lock:
                _view_listeners[i].discard(pair)
                if not _view_listeners[i]:
                    del _view_listeners[i]
    return await run_in_threadpool(get, i, page, direct, known_offers=known_offers, expand_budget=expand_budget)


@app.get('/api/searches/{i}/reusable')
def reusable(i: str):
    """Count potential cache hits once on demand, outside the progress polling path."""
    with read_db() as conn:
        meta_row = conn.execute('SELECT status, parameters_json FROM searches WHERE id = ?', (i,)).fetchone()
        if not meta_row or meta_row[0] != 'running':
            return {'count': 0}
        parameters = json.loads(meta_row[1])
        cutoff = _cache_cutoff()
        if not conn.execute('SELECT 1 FROM cache WHERE stamp > ? LIMIT 1', (cutoff,)).fetchone():
            return {'count': 0}
        with _in_flight_lock:
            busy = set(_in_flight_tasks.get(i, ()))
        rows = conn.execute("""
            SELECT task_index, origin, destination, dep_date, ret_date
            FROM search_tasks WHERE search_id = ? AND status = 'pending'
        """, (i,))
        count = 0
        for batch in batched((_task_cache_key(row[1:], parameters) for row in rows if row[0] not in busy), 512):
            placeholders = ','.join('?' for _ in batch)
            count += conn.execute(
                f'SELECT COUNT(*) FROM cache WHERE key IN ({placeholders}) AND stamp > ?',
                (*batch, cutoff),
            ).fetchone()[0]
    return {'count': count}


@app.post('/api/searches/{i}/use-cache')
def use_saved_prices(i: str):
    """One explicit sweep. Preserve completed work, active requests and the original search ID."""
    with db() as conn:
        after = -1
        while after is not None and _search_is_running(i, conn):
            after = _scan_cache(conn, i, (), after, include_saved=True)
    wake_worker()
    return get(i)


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
    _notify_views(i)
    return public(i)


def airports():
    if not AIRPORTS_PATH.exists():
        with _airports_lock:
            if not AIRPORTS_PATH.exists():
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    raw = opener.open(
                        'https://davidmegginson.github.io/ourairports-data/airports.csv',
                        timeout=10,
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
                    temp = AIRPORTS_PATH.with_suffix(f'.{uuid.uuid4().hex}.tmp')
                    try:
                        temp.write_text(json.dumps(rows), encoding='utf8')
                        temp.replace(AIRPORTS_PATH)
                    finally:
                        temp.unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning('Failed to refresh airport catalog: %s', exc)
                    raise HTTPException(503, 'Catalogo aeroporti temporaneamente non disponibile.')
    return json.loads(AIRPORTS_PATH.read_text(encoding='utf8'))


@lru_cache(maxsize=4)
def _encoded_json(path: Path, version: str, compressed: bool) -> bytes:
    data = path.read_bytes()
    return gzip.compress(data, compresslevel=5, mtime=0) if compressed else data


def _catalog_response(request: Request, path: Path) -> Response:
    # These are already serialized local datasets. Reuse compressed bytes and
    # let browsers revalidate without re-sending megabytes on every reload.
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise HTTPException(404, 'Risorsa non trovata') from exc
    version = f'{stat.st_mtime_ns:x}-{stat.st_size:x}'
    etag = f'W/"{version}"'
    headers = {'ETag': etag, 'Vary': 'Accept-Encoding', 'Cache-Control': 'public, max-age=3600'}
    tags = request.headers.get('if-none-match', '').split(',')
    if any(tag.strip() in ('*', etag, etag[2:]) for tag in tags):
        return Response(status_code=304, headers=headers)
    compressed = False
    for token in request.headers.get('accept-encoding', '').lower().split(','):
        encoding, _, quality = token.strip().partition(';')
        if encoding.strip() == 'gzip':
            try:
                compressed = not quality or float(quality.strip().removeprefix('q=')) > 0
            except ValueError:
                pass
    headers['Content-Encoding'] = 'gzip' if compressed else 'identity'
    return Response(_encoded_json(path, version, compressed), media_type='application/json', headers=headers)


@app.get('/api/airports')
def airport_catalog(request: Request):
    if not AIRPORTS_PATH.exists():
        airports()
    return _catalog_response(request, AIRPORTS_PATH)


@app.get('/static/world.json', include_in_schema=False)
def basemap(request: Request):
    return _catalog_response(request, ROOT / 'static' / 'world.json')


@app.get('/')
def index():
    return FileResponse(ROOT / 'index.html', headers={'Cache-Control': 'no-cache'})


if os.environ.get('FLIGHT_FINDER_EMBEDDED') != '1':
    app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')

if __name__ == '__main__':
    import uvicorn

    bind_host = os.environ.get('FLIGHT_FINDER_BIND_HOST') or '0.0.0.0'
    bind_port = int(os.environ.get('FLIGHT_FINDER_BIND_PORT') or '8010')
    uvicorn.run(app, host=bind_host, port=bind_port, timeout_graceful_shutdown=10)
