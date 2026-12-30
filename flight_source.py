"""Compatibility adapter for Google Flights `script.ds:1` responses.

Decodes flight records directly from Google's `ds:1` payload so valid response
variations (such as unpriced 'Price unavailable' rows, missing optional carbon
or metadata fields, or extra non-flight widgets on empty searches) never abort
a search, while classifying outcomes cleanly and preserving verifiable offers
even if another row or group has an unrecognized structure.
"""
import base64
from dataclasses import dataclass
import datetime as dt
import json
import logging
import os
import re
from urllib.parse import urlencode

if os.environ.get('FLIGHT_FINDER_EMBEDDED') == '1':
    from mobile_source import FlightQuery, FlightsHTMLParser as LexborHTMLParser, create_query
else:
    from fast_flights import FlightQuery, create_query
    from selectolax.lexbor import LexborHTMLParser
from fast_flights.model import (
    Airport,
    CarbonEmission,
    Flights,
    SimpleDatetime,
    SingleFlight,
)
from fast_flights.pb.flights_pb2 import (
    Airport as PbAirport,
    FlightData as PbFlightData,
    Info as PbInfo,
    Passenger as PbPassenger,
    Seat as PbSeat,
    Trip as PbTrip,
)

logger = logging.getLogger(__name__)

# Outcome categories for source responses.
OUTCOME_VERIFIED_OFFERS = 'verified_offers'
OUTCOME_CONFIRMED_EMPTY = 'confirmed_empty'
OUTCOME_UNPRICED_FLIGHTS = 'unpriced_flights'
OUTCOME_PARTIAL_READABLE = 'partial_readable'
OUTCOME_UNKNOWN_SCHEMA = 'unknown_schema'
OUTCOME_INCOMPLETE_PAGE = 'incomplete_page'
OUTCOME_CALLBACK_ERROR = 'callback_error'
OUTCOME_RESTRICTION = 'restriction'

ALL_OUTCOMES = frozenset({
    OUTCOME_VERIFIED_OFFERS,
    OUTCOME_CONFIRMED_EMPTY,
    OUTCOME_UNPRICED_FLIGHTS,
    OUTCOME_PARTIAL_READABLE,
    OUTCOME_UNKNOWN_SCHEMA,
    OUTCOME_INCOMPLETE_PAGE,
    OUTCOME_CALLBACK_ERROR,
    OUTCOME_RESTRICTION,
})

# Payload slots that only appear when Google Flights returned flight results
# (or adjacent slots where moved flight groups would show up).
_RESULT_ONLY_SLOTS = (4, 5, 11, 15, 20, 25, 26, 30)
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_IATA_RE = re.compile(r'^[A-Z]{3}$')
_SEARCH_CALLBACK = re.compile(
    r"""^\s*AF_initDataCallback\(\s*\{[^{}\[\]]*?\bkey\s*:\s*(['"])ds:1\1\s*[,}]"""
)
_DATA_SLOT_RE = re.compile(
    r"""[{,]\s*(?:(['"])data\1|data)\s*:\s*(?:function\s*\(\s*\)\s*\{\s*return\s+)?"""
)
_ERROR_STATUS_RE = re.compile(r'\berrorHasStatus\s*:\s*true\b')


@dataclass(frozen=True)
class SourceDiagnostic:
    """Structured diagnostic without raw HTML, cookies, or provider tokens."""

    outcome: str
    code: str
    attempt: int = 1
    key: tuple[str, str, str, str] | None = None
    fields: tuple[str, ...] = ()
    http_status: int | None = None
    verified_count: int = 0
    unpriced_count: int = 0
    unreadable_count: int = 0
    retry_after_seconds: float | None = None
    message: str = ''

    def to_dict(self) -> dict:
        data = {
            'outcome': self.outcome,
            'code': self.code,
            'attempt': int(self.attempt),
            'fields': list(self.fields),
            'verified_count': int(self.verified_count),
            'unpriced_count': int(self.unpriced_count),
            'unreadable_count': int(self.unreadable_count),
        }
        if self.key is not None:
            data['key'] = list(self.key)
        if self.http_status is not None:
            data['http_status'] = int(self.http_status)
        if self.retry_after_seconds is not None:
            data['retry_after_seconds'] = round(float(self.retry_after_seconds), 3)
        if self.message:
            data['message'] = self.message
        return data


@dataclass(frozen=True)
class SourceParseResult:
    """Classified outcome of parsing a Google Flights HTML response."""

    outcome: str
    flights: list[Flights]
    diagnostic: SourceDiagnostic
    confirmed_empty: bool = False
    unpriced_count: int = 0
    unreadable_count: int = 0
    route_verified: bool = True
    unpriced_routes: tuple[tuple[str, str], ...] = ()


def _encode_varint(value: int) -> bytes:
    if type(value) is not int or value < 0:
        raise ValueError('varint value must be a non-negative int')
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _encode_ld_field(field_number: int, payload_bytes: bytes) -> bytes:
    return _encode_varint((field_number << 3) | 2) + _encode_varint(len(payload_bytes)) + payload_bytes


def _normalize_query_codes(codes, label: str) -> tuple[str, ...]:
    if not isinstance(codes, (list, tuple)) or not codes:
        raise ValueError(f'{label} must be a non-empty sequence of IATA codes')
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        if not isinstance(raw, str):
            raise ValueError(f'Invalid {label} IATA code: {raw!r}')
        code = raw.strip().upper()
        if not _IATA_RE.fullmatch(code):
            raise ValueError(f'Invalid {label} IATA code: {raw!r}')
        if code not in seen:
            seen.add(code)
            normalized.append(code)
    return tuple(normalized)


def _normalize_query_date(day: str) -> str:
    if not isinstance(day, str):
        raise ValueError(f'Invalid flight date: {day!r}')
    text = day.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        raise ValueError(f'Invalid flight date: {day!r}')
    dt.date.fromisoformat(text)
    return text


@dataclass(frozen=True)
class MultiAirportQuery:
    """Google Flights `?tfs=` query supporting repeated origin/destination airports per leg."""

    tfs: str
    language: str = 'en'
    currency: str = 'EUR'

    def params(self) -> dict[str, str]:
        return {'tfs': self.tfs, 'hl': self.language, 'curr': self.currency}

    def url(self) -> str:
        return f'https://www.google.com/travel/flights/search?{urlencode(self.params())}'


def create_multi_query(
    legs: list[tuple[str, tuple[str, ...] | list[str], tuple[str, ...] | list[str]]],
    *,
    currency: str = 'EUR',
    language: str = 'en',
    roundtrip: bool = False,
    hide_separate_and_self_transfer: bool = True,
):
    """Build a single- or multi-airport Google Flights query.

    Delegates directly to `fast_flights.create_query` for 1x1 legs so single-pair
    `tfs` strings remain byte-for-byte identical across tests and cache keys.
    """
    if not legs:
        raise ValueError('legs must be non-empty')

    normalized_legs = [
        (
            _normalize_query_date(day),
            _normalize_query_codes(origs, 'origin'),
            _normalize_query_codes(dests, 'destination'),
        )
        for day, origs, dests in legs
    ]

    if all(len(origs) == 1 and len(dests) == 1 for _, origs, dests in normalized_legs):
        ff_legs = [
            FlightQuery(date=day, from_airport=origs[0], to_airport=dests[0])
            for day, origs, dests in normalized_legs
        ]
        return create_query(
            flights=ff_legs,
            currency=currency,
            language=language,
            trip='round-trip' if roundtrip else 'one-way',
            hide_separate_and_self_transfer=hide_separate_and_self_transfer,
        )

    leg_payloads: list[bytes] = []
    for day, origs, dests in normalized_legs:
        parts = [PbFlightData(date=day).SerializeToString()]
        for code in origs:
            parts.append(_encode_ld_field(13, PbAirport(airport=code).SerializeToString()))
        for code in dests:
            parts.append(_encode_ld_field(14, PbAirport(airport=code).SerializeToString()))
        leg_payloads.append(b''.join(parts))

    info_tail = PbInfo(
        seat=PbSeat.ECONOMY,
        trip=PbTrip.ROUND_TRIP if roundtrip else PbTrip.ONE_WAY,
        passengers=[PbPassenger.ADULT],
        hide_separate_and_self_transfer=True if hide_separate_and_self_transfer else None,
    ).SerializeToString()
    raw = b''.join([*(_encode_ld_field(3, leg) for leg in leg_payloads), info_tail])
    return MultiAirportQuery(tfs=base64.b64encode(raw).decode('ascii'), language=language, currency=currency)


class SourceResponseError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        diagnostic: SourceDiagnostic | None = None,
        result: SourceParseResult | None = None,
    ):
        super().__init__(message)
        self.diagnostic = diagnostic
        self.result = result


class SourceRestrictionError(SourceResponseError):
    """Source explicitly restricted or gated the request."""


class IncompleteFlightsPage(SourceResponseError):
    """A Flights page arrived without the search payload."""


class TrafficVerification(SourceRestrictionError):
    """The source is checking the client before serving flight data."""


class ConsentRequiredError(SourceRestrictionError):
    """The source requested interactive consent before serving flight data."""


class RateLimitError(SourceRestrictionError):
    """The source returned HTTP 429 or 403 restricting further requests."""


class CallbackStatusError(SourceResponseError):
    """The ds:1 callback explicitly signaled errorHasStatus: true."""


class UnknownSchemaError(SourceResponseError):
    """The ds:1 payload or document structure could not be safely interpreted."""


class MissingDatasetError(UnknownSchemaError):
    """A non-Flights HTML document arrived without the ds:1 dataset."""


class PartialSourceResponseError(SourceResponseError):
    """Verifiable offers were decoded, but another row or group was unreadable."""


class _RecordDecodeError(ValueError):
    def __init__(self, code: str, field: str):
        super().__init__(f'{code}:{field}')
        self.code = code
        self.field = field


def _no_results_marker(value, depth: int = 0) -> bool:
    if depth > 16:
        return False
    if isinstance(value, list):
        return any(_no_results_marker(item, depth + 1) for item in value)
    if not isinstance(value, str) or not value or len(value) > 10000:
        return False
    padded = value + '=' * (-len(value) % 4)
    try:
        if '-' in padded or '_' in padded:
            raw = base64.b64decode(padded, altchars=b'-_', validate=True)
        else:
            raw = base64.b64decode(padded, validate=True)
    except (ValueError, TypeError):
        return False
    return b'noresults|' in raw


def _is_valid_route_context(routes):
    return (
        isinstance(routes, list)
        and len(routes) in (1, 2)
        and all(
            isinstance(leg, list)
            and len(leg) >= 2
            and all(isinstance(airports, list) and airports for airports in leg[:2])
            for leg in routes
        )
    )


def _extract_codes_from_node(node, out: set[str], depth: int = 0) -> None:
    if depth > 6 or node is None:
        return
    if isinstance(node, str):
        code = node.strip().upper()
        if _IATA_RE.fullmatch(code):
            out.add(code)
        return
    if isinstance(node, list):
        # Airport tuple form like ["BGY", 0] (or malformed ["", 0]): check only slot 0
        # so trailing metadata or display labels are never misclassified as IATA codes.
        if (
            len(node) >= 2
            and isinstance(node[0], str)
            and type(node[1]) is int
        ):
            code = node[0].strip().upper()
            if _IATA_RE.fullmatch(code):
                out.add(code)
            return
        # Labeled airport entry like [["BGY", 0], "Airport Name"]: inspect only the
        # code specification at slot 0 so 3-letter city/airport names (e.g. "Rio") never match.
        if (
            len(node) >= 2
            and isinstance(node[0], list)
            and isinstance(node[1], str)
        ):
            _extract_codes_from_node(node[0], out, depth + 1)
            return
        for item in node:
            _extract_codes_from_node(item, out, depth + 1)


def _extract_date_from_leg(leg) -> str | None:
    if not isinstance(leg, list) or len(leg) < 3:
        return None
    for item in leg[2:]:
        if isinstance(item, str) and _ISO_DATE_RE.match(item):
            try:
                dt.date.fromisoformat(item)
                return item
            except ValueError:
                continue
        if isinstance(item, list) and len(item) == 3 and all(type(part) is int for part in item):
            try:
                return dt.date(item[0], item[1], item[2]).isoformat()
            except ValueError:
                continue
    return None


def _extract_route_legs(routes) -> list[tuple[set[str], set[str], str | None]] | None:
    if not isinstance(routes, list) or len(routes) not in (1, 2):
        return None
    extracted: list[tuple[set[str], set[str], str | None]] = []
    for leg in routes:
        if not isinstance(leg, list) or len(leg) < 2:
            return None
        orig_codes: set[str] = set()
        dest_codes: set[str] = set()
        if isinstance(leg[0], str) and isinstance(leg[1], str):
            a = leg[0].strip().upper()
            b = leg[1].strip().upper()
            if _IATA_RE.match(a):
                orig_codes.add(a)
            if _IATA_RE.match(b):
                dest_codes.add(b)
        elif isinstance(leg[0], list) and isinstance(leg[1], list):
            _extract_codes_from_node(leg[0], orig_codes)
            _extract_codes_from_node(leg[1], dest_codes)
        else:
            return None
        extracted.append((orig_codes, dest_codes, _extract_date_from_leg(leg)))
    return extracted


def _format_expected_label(single: str | None, multi) -> str:
    if single:
        return single.strip().upper()
    if not multi:
        return ''
    items = [str(c).strip().upper() for c in multi if c and str(c).strip()]
    if isinstance(multi, (set, frozenset)):
        items.sort()
    return ','.join(items)


def _normalize_expected_codes(single: str | None, multi) -> frozenset[str] | None:
    if multi is not None:
        codes = frozenset(str(c).strip().upper() for c in multi if c and str(c).strip())
        return codes or None
    if single:
        code = single.strip().upper()
        return frozenset((code,)) if code else None
    return None


def _validate_route_context(
    payload: list,
    expected_origins: frozenset[str] | None,
    expected_destinations: frozenset[str] | None,
    expected_date: str | None,
    expected_return_date: str | None,
) -> tuple[str, str, tuple[str, ...]]:
    """Validate route and date coherence from payload[1] when available.

    Returns (status, code, fields) where status is 'matched', 'mismatch', or 'doubtful'.
    """
    if not expected_origins and not expected_destinations and not expected_date and not expected_return_date:
        return ('matched', 'ok', ())

    legs = _extract_route_legs(payload[1])
    if not legs:
        return ('doubtful', 'unverified_route_context', ('payload[1]',))

    exp_ret = expected_return_date or ''

    # One-way search receiving a 2-leg roundtrip payload is incoherent.
    if not exp_ret and len(legs) > 1:
        return ('mismatch', 'route_leg_count_mismatch', ('payload[1]',))

    orig0, dest0, date0 = legs[0]
    if not orig0 or not dest0:
        return ('doubtful', 'unverified_route_context', ('payload[1][0]',))
    if expected_origins and not (orig0 & expected_origins):
        return ('mismatch', 'route_mismatch', ('payload[1][0][0]',))
    if expected_destinations and not (dest0 & expected_destinations):
        return ('mismatch', 'route_mismatch', ('payload[1][0][1]',))
    if date0 and expected_date and date0 != expected_date:
        return ('mismatch', 'date_mismatch', ('payload[1][0][2]',))

    if exp_ret and len(legs) >= 2:
        orig1, dest1, date1 = legs[1]
        if not orig1 or not dest1:
            return ('doubtful', 'unverified_route_context', ('payload[1][1]',))
        if expected_destinations and not (orig1 & expected_destinations):
            return ('mismatch', 'route_mismatch', ('payload[1][1][0]',))
        if expected_origins and not (dest1 & expected_origins):
            return ('mismatch', 'route_mismatch', ('payload[1][1][1]',))
        if date1 and date1 != exp_ret:
            return ('mismatch', 'date_mismatch', ('payload[1][1][2]',))

    return ('matched', 'ok', ())


def _empty_search_without_suggestions(payload):
    # Complete Google Flights search envelope with no flight groups and no
    # price range. Allows optional non-flight trailing widgets/flags (such as
    # ground-transit train suggestions at slot 28 or route flags at slot 31)
    # while rejecting broken envelopes or payloads carrying flight-result slots.
    if len(payload) < 24 or type(payload[23]) is not int or payload[23] != 1:
        return False
    if not all(isinstance(payload[i], list) and payload[i] for i in (0, 12, 14, 17)):
        return False
    if not _is_valid_route_context(payload[1]):
        return False
    filters = payload[7]
    if not isinstance(filters, list) or len(filters) < 2 or filters[0] is not None:
        return False
    for idx in _RESULT_ONLY_SLOTS:
        if idx < len(payload) and payload[idx] is not None:
            return False
    return True


def _parse_time(value):
    """Expand a Google Flights time pair that omits zero components.

    Google drops trailing zeros and uses ``None`` for a leading zero, so
    ``[8]`` means 08:00, ``[None, 31]`` means 00:31, and ``None``/``[]`` means 00:00.
    """
    if value is None:
        return (0, 0)
    if not isinstance(value, list) or len(value) > 2:
        raise _RecordDecodeError('invalid_time', 'segment.time')
    hour = 0 if len(value) < 1 or value[0] is None else value[0]
    minute = 0 if len(value) < 2 or value[1] is None else value[1]
    if (
        type(hour) is not int
        or type(minute) is not int
        or not (0 <= hour <= 23 and 0 <= minute <= 59)
    ):
        raise _RecordDecodeError('invalid_time', 'segment.time')
    return (hour, minute)


def _parse_date(value):
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(type(part) is int for part in value)
    ):
        raise _RecordDecodeError('invalid_date', 'segment.date')
    try:
        dt.date(value[0], value[1], value[2])
    except ValueError as exc:
        raise _RecordDecodeError('invalid_date', 'segment.date') from exc
    return (value[0], value[1], value[2])


def valid_price(amount) -> bool:
    # Only amounts representable in integer cents can be compared reliably.
    return (type(amount) in (int, float) and 0 < amount <= (2**53 - 1) / 100
            and round(amount, 2) == amount)


def _extract_price(price_box):
    """Extract numeric price from Google's ``record[1]`` slot.

    Returns ``int``/``float`` when priced, or ``None`` when Google explicitly
    omits the price ('Price unavailable', e.g. ``[[], token]`` or ``[None, token]``).
    Raises ``_RecordDecodeError`` if ``price_box`` has an unrecognized non-empty shape.
    """
    if price_box is None or price_box == []:
        return None
    if not isinstance(price_box, list):
        raise _RecordDecodeError('unknown_price_schema', f'record[1]:{type(price_box).__name__}')
    price_entry = price_box[0]
    if price_entry is None or price_entry == []:
        return None
    if not isinstance(price_entry, list):
        raise _RecordDecodeError('unknown_price_schema', f'record[1][0]:{type(price_entry).__name__}')
    if len(price_entry) == 1 and price_entry[0] is None:
        return None
    if len(price_entry) >= 2:
        amount = price_entry[1]
        if amount is None:
            return None
        if valid_price(amount):
            return amount
    raise _RecordDecodeError('unknown_price_schema', 'record[1][0]')


def _decode_record_classified(record):
    if not isinstance(record, list) or len(record) < 2:
        raise _RecordDecodeError('invalid_flight_record', 'record')
    flight = record[0]
    if not isinstance(flight, list) or len(flight) < 3:
        raise _RecordDecodeError('invalid_flight_details', 'record[0]')
    raw_segments = flight[2]
    if not isinstance(raw_segments, list) or not raw_segments:
        raise _RecordDecodeError('missing_flight_segments', 'record[0][2]')

    segments = []
    for seg_idx, seg in enumerate(raw_segments):
        if not isinstance(seg, list) or len(seg) < 22:
            raise _RecordDecodeError('invalid_flight_segment', f'record[0][2][{seg_idx}]')
        from_code = seg[3]
        to_code = seg[6]
        if not (isinstance(from_code, str) and _IATA_RE.fullmatch(from_code)
                and isinstance(to_code, str) and _IATA_RE.fullmatch(to_code) and from_code != to_code):
            raise _RecordDecodeError('missing_segment_airport', f'record[0][2][{seg_idx}]')
        from_name = seg[4] if isinstance(seg[4], str) else ''
        to_name = seg[5] if isinstance(seg[5], str) else ''
        departure = SimpleDatetime(date=_parse_date(seg[20]), time=_parse_time(seg[8]))
        arrival = SimpleDatetime(date=_parse_date(seg[21]), time=_parse_time(seg[10]))
        duration = seg[11] if type(seg[11]) is int and seg[11] > 0 else 0
        plane_type = seg[17] if isinstance(seg[17], str) else ''
        segments.append(
            SingleFlight(
                from_airport=Airport(code=from_code, name=from_name),
                to_airport=Airport(code=to_code, name=to_name),
                departure=departure,
                arrival=arrival,
                duration=duration,
                plane_type=plane_type,
            )
        )

    first_dep_iso = dt.date(*segments[0].departure.date).isoformat()
    route_meta = (segments[0].from_airport.code, segments[-1].to_airport.code, first_dep_iso)

    price = _extract_price(record[1])
    if price is None:
        return ('unpriced', route_meta)

    typ = flight[0] if isinstance(flight[0], str) else ''
    raw_airlines = flight[1]
    if raw_airlines is None:
        airlines = []
    elif isinstance(raw_airlines, list):
        airlines = [text for name in raw_airlines if name is not None and (text := str(name).strip())]
    else:
        raise _RecordDecodeError('invalid_airlines_list', 'record[0][1]')

    extras = flight[22] if len(flight) > 22 and isinstance(flight[22], list) else None
    carbon_emission = extras[7] if extras and len(extras) > 7 and type(extras[7]) is int else None
    typical_carbon = extras[8] if extras and len(extras) > 8 and type(extras[8]) is int else None

    return (
        'priced',
        Flights(
            type=typ,
            price=price,
            airlines=airlines,
            flights=segments,
            carbon=CarbonEmission(
                typical_on_route=typical_carbon,
                emission=carbon_emission,
            ),
        ),
        route_meta,
    )


def _decode_record(record):
    kind, *rest = _decode_record_classified(record)
    if kind == 'unpriced':
        return None
    return rest[0]


def _flight_matches_expected(
    route_meta: tuple[str, str, str],
    expected_origins: frozenset[str] | None,
    expected_destinations: frozenset[str] | None,
    expected_date: str | None,
) -> bool:
    orig, dest, dep_iso = route_meta
    orig_u = orig.upper()
    dest_u = dest.upper()
    if orig_u == dest_u:
        return False
    if expected_origins and orig_u not in expected_origins:
        return False
    if expected_destinations and dest_u not in expected_destinations:
        return False
    if expected_date and dep_iso != expected_date:
        return False
    return True


def _flight_dedup_key(flight_obj: Flights) -> tuple:
    return (
        flight_obj.type,
        flight_obj.price,
        tuple(flight_obj.airlines),
        tuple(
            (
                seg.from_airport.code,
                seg.from_airport.name,
                seg.to_airport.code,
                seg.to_airport.name,
                seg.departure.date,
                seg.departure.time,
                seg.arrival.date,
                seg.arrival.time,
                seg.duration,
                seg.plane_type,
            )
            for seg in flight_obj.flights
        ),
        flight_obj.carbon.emission,
        flight_obj.carbon.typical_on_route,
    )


def parse_flights_outcome(
    html: str,
    *,
    expected_origin: str | None = None,
    expected_destination: str | None = None,
    expected_origins: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    expected_destinations: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    expected_date: str | None = None,
    expected_return_date: str | None = None,
    attempt: int = 1,
) -> SourceParseResult:
    """Parse Google Flights HTML into a classified, structured SourceParseResult."""
    html = '' if html is None else html
    exp_origs = _normalize_expected_codes(expected_origin, expected_origins)
    exp_dests = _normalize_expected_codes(expected_destination, expected_destinations)
    orig_label = _format_expected_label(expected_origin, expected_origins)
    dest_label = _format_expected_label(expected_destination, expected_destinations)
    key = (
        (orig_label, dest_label, expected_date or '', expected_return_date or '')
        if (orig_label or dest_label or expected_date or expected_return_date)
        else None
    )
    document = LexborHTMLParser(html)
    script = document.css_first(r'script.ds\:1')
    if script is None:
        # Some pages identify the dataset only in the callback, without a CSS class.
        script = next((node for node in document.css('script') if _SEARCH_CALLBACK.match(node.text())), None)
    if script is None:
        title = document.css_first('title')
        heading = title.text().strip().casefold() if title else ''
        page_text = html.casefold()
        logger.warning(
            'Missing Flights dataset: code=missing_dataset, key=%s, attempt=%d, chars=%d, scripts=%d',
            key, attempt, len(html), len(document.css('script')),
        )
        challenge = (document.css_first('form[action*="/sorry/"], .g-recaptcha')
                     or any(marker in page_text for marker in ('unusual traffic', 'our systems have detected', 'not a robot')))
        if heading.rstrip('.…') == 'verifying' or challenge:
            # Only a plain, transient loading screen is eligible for a delayed retry.
            passive = not challenge and not document.css_first('form, iframe, input') and 'captcha' not in page_text
            diag = SourceDiagnostic(
                outcome=OUTCOME_RESTRICTION,
                code='traffic_verification',
                attempt=attempt,
                key=key,
                fields=('title',) if passive else ('document',),
                message='La fonte sta verificando il traffico. Puoi riprendere la ricerca a ritmo ridotto.',
            )
            return SourceParseResult(outcome=OUTCOME_RESTRICTION, flights=[], diagnostic=diag, route_verified=False)
        if (
            document.css_first('form[action*="consent.google"]')
            or any(
                marker in page_text
                for marker in (
                    'before you continue to google',
                    'prima di continuare su google',
                    'consent required',
                )
            )
        ):
            diag = SourceDiagnostic(
                outcome=OUTCOME_RESTRICTION,
                code='consent_required',
                attempt=attempt,
                key=key,
                fields=('document',),
                message='Google richiede il consenso. Ricerca sospesa.',
            )
            return SourceParseResult(outcome=OUTCOME_RESTRICTION, flights=[], diagnostic=diag, route_verified=False)
        if not html.strip() or 'google flights' in heading:
            diag = SourceDiagnostic(
                outcome=OUTCOME_INCOMPLETE_PAGE,
                code='incomplete_page',
                attempt=attempt,
                key=key,
                fields=('script.ds:1',),
                message='Google Flights ha restituito una pagina incompleta.',
            )
            return SourceParseResult(outcome=OUTCOME_INCOMPLETE_PAGE, flights=[], diagnostic=diag, route_verified=False)
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='missing_dataset',
            attempt=attempt,
            key=key,
            fields=('script.ds:1',),
            message='Pagina Google senza dati di volo riconoscibili. Puoi riprendere la ricerca più tardi.',
        )
        return SourceParseResult(outcome=OUTCOME_UNKNOWN_SCHEMA, flights=[], diagnostic=diag, route_verified=False)

    script_text = script.text()
    match = _DATA_SLOT_RE.search(script_text)
    if not match:
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='missing_data_slot',
            attempt=attempt,
            key=key,
            fields=('script.ds:1.data',),
            message='Formato dati Google non riconosciuto.',
        )
        return SourceParseResult(outcome=OUTCOME_UNKNOWN_SCHEMA, flights=[], diagnostic=diag, route_verified=False)

    try:
        data = script_text[match.end():].lstrip()
        payload, end = json.JSONDecoder().raw_decode(data)
    except (ValueError, TypeError):
        logger.warning('Google Flights JSON decode failed: code=invalid_json, key=%s, attempt=%d', key, attempt)
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='invalid_json',
            attempt=attempt,
            key=key,
            fields=('script.ds:1.data',),
            message='Risposta Google non leggibile: formato dati non riconosciuto. Chiave da verificare.',
        )
        return SourceParseResult(outcome=OUTCOME_UNKNOWN_SCHEMA, flights=[], diagnostic=diag, route_verified=False)

    if _ERROR_STATUS_RE.search(script_text[:match.start()]) or _ERROR_STATUS_RE.search(data[end:]):
        logger.warning('Google Flights callback error: code=callback_error, key=%s, attempt=%d', key, attempt)
        diag = SourceDiagnostic(
            outcome=OUTCOME_CALLBACK_ERROR,
            code='callback_error',
            attempt=attempt,
            key=key,
            fields=('callback.errorHasStatus',),
            message='Google Flights ha segnalato un errore nella callback di ricerca.',
        )
        return SourceParseResult(outcome=OUTCOME_CALLBACK_ERROR, flights=[], diagnostic=diag, route_verified=False)

    if (
        not isinstance(payload, list)
        or len(payload) < 8
        or not isinstance(payload[1], list)
        or not isinstance(payload[7], list)
    ):
        logger.warning('Google Flights missing search context: code=missing_search_context, key=%s, attempt=%d', key, attempt)
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='missing_search_context',
            attempt=attempt,
            key=key,
            fields=('payload[1]', 'payload[7]'),
            message='Risposta Google non leggibile: contesto di ricerca mancante.',
        )
        return SourceParseResult(outcome=OUTCOME_UNKNOWN_SCHEMA, flights=[], diagnostic=diag, route_verified=False)

    context_status, context_code, context_fields = _validate_route_context(
        payload, exp_origs, exp_dests, expected_date, expected_return_date
    )
    if context_status == 'mismatch':
        logger.warning(
            'Google Flights route/date mismatch: code=%s, key=%s, fields=%s, attempt=%d',
            context_code, key, context_fields, attempt,
        )
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code=context_code,
            attempt=attempt,
            key=key,
            fields=context_fields,
            message='Risposta Google incoerente con rotta o date richieste. Chiave da verificare.',
        )
        return SourceParseResult(outcome=OUTCOME_UNKNOWN_SCHEMA, flights=[], diagnostic=diag, route_verified=False)

    known_group = False
    unreadable_count = 0
    error_fields: list[str] = []
    first_error_code: str | None = None
    unique_matched: dict[tuple, Flights] = {}
    matched_unpriced = 0
    unpriced_pairs: set[tuple[str, str]] = set()
    mismatched_flights = 0

    for group_idx in (2, 3):  # Top departing flights AND other departing flights.
        group = payload[group_idx]
        if group is None:
            continue
        if (
            not isinstance(group, list)
            or (group and group[0] is not None and not isinstance(group[0], list))
            or (group and group[0] is None and any(item is not None for item in group[1:]))
        ):
            unreadable_count += 1
            if first_error_code is None:
                first_error_code = 'unknown_flight_group'
            if len(error_fields) < 6:
                error_fields.append(f'payload[{group_idx}]')
            continue
        known_group = True
        rows = group[0] if (group and group[0]) else ()
        for row_idx, record in enumerate(rows):
            try:
                decoded = _decode_record_classified(record)
            except _RecordDecodeError as err:
                unreadable_count += 1
                if first_error_code is None:
                    first_error_code = err.code
                if len(error_fields) < 6:
                    error_fields.append(f'payload[{group_idx}][0][{row_idx}].{err.field}')
                continue
            except (IndexError, TypeError, ValueError, KeyError, AttributeError):
                unreadable_count += 1
                if first_error_code is None:
                    first_error_code = 'invalid_flight_record'
                if len(error_fields) < 6:
                    error_fields.append(f'payload[{group_idx}][0][{row_idx}]')
                continue

            if decoded[0] == 'unpriced':
                route_meta = decoded[1]
                if _flight_matches_expected(route_meta, exp_origs, exp_dests, expected_date):
                    matched_unpriced += 1
                    unpriced_pairs.add((route_meta[0].upper(), route_meta[1].upper()))
                else:
                    mismatched_flights += 1
            else:
                flight_obj = decoded[1]
                route_meta = decoded[2]
                if _flight_matches_expected(route_meta, exp_origs, exp_dests, expected_date):
                    unique_matched.setdefault(_flight_dedup_key(flight_obj), flight_obj)
                else:
                    mismatched_flights += 1

    verified_flights = list(unique_matched.values())
    unpriced_routes = tuple(sorted(unpriced_pairs))
    route_verified = context_status == 'matched'

    if verified_flights:
        if unreadable_count > 0:
            code = first_error_code or 'partial_readable'
            logger.warning(
                'Google Flights partially readable: code=%s, key=%s, verified=%d, unreadable=%d, fields=%s, attempt=%d',
                code, key, len(verified_flights), unreadable_count, error_fields, attempt,
            )
            diag = SourceDiagnostic(
                outcome=OUTCOME_PARTIAL_READABLE,
                code=code,
                attempt=attempt,
                key=key,
                fields=tuple(error_fields),
                verified_count=len(verified_flights),
                unpriced_count=matched_unpriced,
                unreadable_count=unreadable_count,
                message=(
                    f'Risposta parzialmente leggibile ({len(verified_flights)} offerte verificabili salvate, '
                    f'{unreadable_count} elementi non riconosciuti): chiave da verificare.'
                ),
            )
            return SourceParseResult(
                outcome=OUTCOME_PARTIAL_READABLE,
                flights=verified_flights,
                diagnostic=diag,
                confirmed_empty=False,
                unpriced_count=matched_unpriced,
                unreadable_count=unreadable_count,
                route_verified=route_verified,
                unpriced_routes=unpriced_routes,
            )
        diag = SourceDiagnostic(
            outcome=OUTCOME_VERIFIED_OFFERS,
            code='ok',
            attempt=attempt,
            key=key,
            verified_count=len(verified_flights),
            unpriced_count=matched_unpriced,
            unreadable_count=0,
        )
        return SourceParseResult(
            outcome=OUTCOME_VERIFIED_OFFERS,
            flights=verified_flights,
            diagnostic=diag,
            confirmed_empty=False,
            unpriced_count=matched_unpriced,
            unreadable_count=0,
            route_verified=route_verified,
            unpriced_routes=unpriced_routes,
        )

    if unreadable_count > 0:
        code = first_error_code or 'unknown_schema'
        logger.warning(
            'Google Flights parse failed: code=%s, key=%s, unreadable=%d, fields=%s, attempt=%d',
            code, key, unreadable_count, error_fields, attempt,
        )
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code=code,
            attempt=attempt,
            key=key,
            fields=tuple(error_fields),
            unpriced_count=matched_unpriced,
            unreadable_count=unreadable_count,
            message='Risposta Google non leggibile: formato dati non riconosciuto.',
        )
        return SourceParseResult(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            flights=[],
            diagnostic=diag,
            confirmed_empty=False,
            unpriced_count=matched_unpriced,
            unreadable_count=unreadable_count,
            route_verified=route_verified,
        )

    if matched_unpriced > 0:
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNPRICED_FLIGHTS,
            code='all_unpriced',
            attempt=attempt,
            key=key,
            unpriced_count=matched_unpriced,
        )
        return SourceParseResult(
            outcome=OUTCOME_UNPRICED_FLIGHTS,
            flights=[],
            diagnostic=diag,
            confirmed_empty=False,
            unpriced_count=matched_unpriced,
            unreadable_count=0,
            route_verified=route_verified,
            unpriced_routes=unpriced_routes,
        )

    if mismatched_flights > 0:
        logger.warning(
            'Google Flights flights mismatched requested route/date: key=%s, mismatched=%d, attempt=%d',
            key, mismatched_flights, attempt,
        )
        diag = SourceDiagnostic(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            code='flight_route_or_date_mismatch',
            attempt=attempt,
            key=key,
            fields=('segments',),
            message='Voli restituiti da Google non coerenti con rotta o data richiesta.',
        )
        return SourceParseResult(
            outcome=OUTCOME_UNKNOWN_SCHEMA,
            flights=[],
            diagnostic=diag,
            confirmed_empty=False,
            route_verified=False,
        )

    has_no_results_marker = (not known_group) and _no_results_marker(payload[6])
    if known_group or has_no_results_marker or _empty_search_without_suggestions(payload):
        if not route_verified:
            diag = SourceDiagnostic(
                outcome=OUTCOME_UNKNOWN_SCHEMA,
                code=context_code,
                attempt=attempt,
                key=key,
                fields=context_fields,
                message='Risposta vuota senza conferma della rotta richiesta.',
            )
            return SourceParseResult(
                outcome=OUTCOME_UNKNOWN_SCHEMA,
                flights=[],
                diagnostic=diag,
                confirmed_empty=False,
                route_verified=False,
            )
        empty_code = (
            'confirmed_empty_group'
            if known_group
            else 'confirmed_empty_marker'
            if has_no_results_marker
            else 'confirmed_empty_envelope'
        )
        diag = SourceDiagnostic(
            outcome=OUTCOME_CONFIRMED_EMPTY,
            code=empty_code,
            attempt=attempt,
            key=key,
        )
        return SourceParseResult(
            outcome=OUTCOME_CONFIRMED_EMPTY,
            flights=[],
            diagnostic=diag,
            confirmed_empty=True,
            route_verified=True,
        )

    logger.warning('Google Flights unconfirmed empty response: code=unconfirmed_empty, key=%s, attempt=%d', key, attempt)
    diag = SourceDiagnostic(
        outcome=OUTCOME_UNKNOWN_SCHEMA,
        code='unconfirmed_empty',
        attempt=attempt,
        key=key,
        fields=('payload[2]', 'payload[3]', 'payload[6]'),
        message='Risposta Google non leggibile: formato dati non riconosciuto.',
    )
    return SourceParseResult(
        outcome=OUTCOME_UNKNOWN_SCHEMA,
        flights=[],
        diagnostic=diag,
        confirmed_empty=False,
        route_verified=route_verified,
    )


def raise_for_parse_result(result: SourceParseResult) -> list[Flights]:
    """Convert a SourceParseResult into the legacy list-or-exception contract."""
    outcome = result.outcome
    if outcome in (OUTCOME_VERIFIED_OFFERS, OUTCOME_CONFIRMED_EMPTY, OUTCOME_UNPRICED_FLIGHTS):
        return result.flights
    diag = result.diagnostic
    msg = diag.message or 'Risposta Google non leggibile: formato dati non riconosciuto.'
    if outcome == OUTCOME_PARTIAL_READABLE:
        raise PartialSourceResponseError(msg, diagnostic=diag, result=result)
    if outcome == OUTCOME_INCOMPLETE_PAGE:
        raise IncompleteFlightsPage(msg, diagnostic=diag, result=result)
    if outcome == OUTCOME_CALLBACK_ERROR:
        raise CallbackStatusError(msg, diagnostic=diag, result=result)
    if outcome == OUTCOME_RESTRICTION:
        if diag.code == 'traffic_verification':
            raise TrafficVerification(msg, diagnostic=diag, result=result)
        if diag.code == 'consent_required':
            raise ConsentRequiredError(msg, diagnostic=diag, result=result)
        raise SourceRestrictionError(msg, diagnostic=diag, result=result)
    if diag.code == 'missing_dataset':
        raise MissingDatasetError(msg, diagnostic=diag, result=result)
    raise UnknownSchemaError(msg, diagnostic=diag, result=result)


def parse_flights(html: str) -> list[Flights]:
    """Backward-compatible parser returning verified flights or raising SourceResponseError."""
    result = parse_flights_outcome(html)
    return raise_for_parse_result(result)
