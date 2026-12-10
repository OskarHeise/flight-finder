"""Compatibility adapter for Google Flights `script.ds:1` responses.

Decodes flight records directly from Google's `ds:1` payload so valid response
variations (such as unpriced 'Price unavailable' rows, missing optional carbon
or metadata fields, or extra non-flight widgets on empty searches) never abort
a search, while keeping unknown/blocked/error responses strictly distinct from
confirmed searches without results.
"""
import base64
import datetime as dt
import json
import logging
import re

from fast_flights.model import (
    Airport,
    CarbonEmission,
    Flights,
    SimpleDatetime,
    SingleFlight,
)
from selectolax.lexbor import LexborHTMLParser

logger = logging.getLogger(__name__)

# Payload slots that only appear when Google Flights returned flight results
# (or adjacent slots where moved flight groups would show up).
_RESULT_ONLY_SLOTS = (4, 5, 11, 15, 20, 25, 26, 30)


class SourceResponseError(RuntimeError):
    pass


class IncompleteFlightsPage(SourceResponseError):
    """A Flights page arrived without the search payload."""


class TrafficVerification(SourceResponseError):
    """The source is checking the client before serving flight data."""


_SEARCH_CALLBACK = re.compile(r"""^\s*AF_initDataCallback\(\s*\{\s*key\s*:\s*(['"])ds:1\1\s*,""")


def _no_results_marker(value):
    if isinstance(value, list):
        return any(_no_results_marker(item) for item in value)
    if not isinstance(value, str) or len(value) > 10000:
        return False
    try:
        raw = base64.b64decode(value + '=' * (-len(value) % 4), validate=True)
    except (ValueError, TypeError):
        return False
    return b'noresults|' in raw


def _is_valid_route_context(routes):
    return (
        isinstance(routes, list)
        and len(routes) in (1, 2)
        and all(
            isinstance(leg, list)
            and len(leg) == 2
            and all(isinstance(airports, list) and airports for airports in leg)
            for leg in routes
        )
    )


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
        raise ValueError(f'invalid time value: {value!r}')
    hour = 0 if len(value) < 1 or value[0] is None else value[0]
    minute = 0 if len(value) < 2 or value[1] is None else value[1]
    if (
        type(hour) is not int
        or type(minute) is not int
        or not (0 <= hour <= 23 and 0 <= minute <= 59)
    ):
        raise ValueError(f'invalid time components: {value!r}')
    return (hour, minute)


def _parse_date(value):
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(type(part) is int for part in value)
    ):
        raise ValueError(f'invalid date value: {value!r}')
    dt.date(value[0], value[1], value[2])
    return (value[0], value[1], value[2])


def _extract_price(price_box):
    """Extract numeric price from Google's ``record[1]`` slot.

    Returns ``int``/``float`` when priced, or ``None`` when Google explicitly
    omits the price ('Price unavailable', e.g. ``[[], token]`` or ``[None, token]``).
    Raises ``ValueError`` if ``price_box`` has an unrecognized non-empty shape.
    """
    if price_box is None or price_box == []:
        return None
    if not isinstance(price_box, list):
        raise ValueError(f'unexpected price container: {type(price_box).__name__}')
    price_entry = price_box[0]
    if price_entry is None or price_entry == []:
        return None
    if not isinstance(price_entry, list):
        raise ValueError(f'unexpected price entry: {type(price_entry).__name__}')
    if len(price_entry) == 1 and price_entry[0] is None:
        return None
    if len(price_entry) >= 2:
        amount = price_entry[1]
        if amount is None:
            return None
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            return amount
    raise ValueError(f'unrecognized price entry: {price_entry!r}')


def _decode_record(record):
    if not isinstance(record, list) or len(record) < 2:
        raise ValueError('invalid flight record')
    flight = record[0]
    if not isinstance(flight, list) or len(flight) < 3:
        raise ValueError('invalid flight details')
    raw_segments = flight[2]
    if not isinstance(raw_segments, list) or not raw_segments:
        raise ValueError('missing flight segments')

    segments = []
    for seg in raw_segments:
        if not isinstance(seg, list) or len(seg) < 22:
            raise ValueError('invalid flight segment')
        from_code = seg[3]
        to_code = seg[6]
        if (
            not isinstance(from_code, str)
            or not from_code
            or not isinstance(to_code, str)
            or not to_code
        ):
            raise ValueError('missing segment airport code')
        from_name = seg[4] if isinstance(seg[4], str) else ''
        to_name = seg[5] if isinstance(seg[5], str) else ''
        departure = SimpleDatetime(date=_parse_date(seg[20]), time=_parse_time(seg[8]))
        arrival = SimpleDatetime(date=_parse_date(seg[21]), time=_parse_time(seg[10]))
        duration = seg[11] if isinstance(seg[11], int) and not isinstance(seg[11], bool) else 0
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

    price = _extract_price(record[1])
    if price is None:
        return None

    typ = flight[0] if isinstance(flight[0], str) else ''
    raw_airlines = flight[1]
    if raw_airlines is None:
        airlines = []
    elif isinstance(raw_airlines, list):
        airlines = [str(name) for name in raw_airlines if name is not None]
    else:
        raise ValueError('invalid airlines list')

    extras = flight[22] if len(flight) > 22 and isinstance(flight[22], list) else None
    carbon_emission = extras[7] if extras and len(extras) > 7 else None
    typical_carbon = extras[8] if extras and len(extras) > 8 else None

    return Flights(
        type=typ,
        price=price,
        airlines=airlines,
        flights=segments,
        carbon=CarbonEmission(
            typical_on_route=typical_carbon,
            emission=carbon_emission,
        ),
    )


def parse_flights(html):
    document = LexborHTMLParser(html)
    script = document.css_first(r'script.ds\:1')
    if script is None:
        # Some pages identify the dataset only in the callback, without a CSS class.
        script = next((node for node in document.css('script') if _SEARCH_CALLBACK.match(node.text())), None)
    if script is None:
        title = document.css_first('title')
        heading = title.text().strip().casefold() if title else ''
        page_text = html.casefold()
        logger.warning('Missing Flights dataset: title=%r, chars=%d, scripts=%d',
                       heading[:100], len(html), len(document.css('script')))
        if (heading.rstrip('.…') == 'verifying'
                or document.css_first('form[action*="/sorry/"], .g-recaptcha')
                or any(marker in page_text for marker in ('unusual traffic', 'our systems have detected', 'not a robot'))):
            raise TrafficVerification('La fonte sta verificando il traffico. Puoi riprendere la ricerca a ritmo ridotto.')
        if (document.css_first('form[action*="consent.google"]')
                or any(marker in page_text for marker in ('before you continue to google', 'consent required'))):
            raise SourceResponseError('Google richiede il consenso. Ricerca sospesa.')
        if not html.strip() or 'google flights' in heading:
            raise IncompleteFlightsPage('Google Flights ha restituito una pagina incompleta.')
        raise SourceResponseError('Pagina Google senza dati di volo riconoscibili. Puoi riprendere la ricerca più tardi.')
    script_text = script.text()
    match = re.search(r'\bdata\s*:', script_text)
    if not match:
        raise SourceResponseError('Formato dati Google non riconosciuto.')
    try:
        data = script_text[match.end():].lstrip()
        payload, end = json.JSONDecoder().raw_decode(data)
        if re.search(r'\berrorHasStatus\s*:\s*true\b', data[end:]):
            raise ValueError('search callback reported an error')
        if (
            not isinstance(payload, list)
            or len(payload) < 8
            or not isinstance(payload[1], list)
            or not isinstance(payload[7], list)
        ):
            raise ValueError('missing search context')
        records = []
        known_group = False
        for index in (2, 3):  # Top departing flights AND other departing flights.
            group = payload[index]
            if group is None:
                continue
            if not isinstance(group, list) or (
                group and group[0] is not None and not isinstance(group[0], list)
            ):
                raise ValueError('unknown flight group')
            known_group = True
            if group and group[0]:
                records.extend(group[0])
        if not records:
            if known_group or _no_results_marker(payload[6]) or _empty_search_without_suggestions(payload):
                return []
            raise ValueError('unconfirmed empty response')
        unique = {}
        for record in records:
            flight = _decode_record(record)
            if flight is not None:
                unique.setdefault(repr(flight), flight)
        return list(unique.values())
    except (IndexError, TypeError, ValueError, KeyError, AttributeError) as exc:
        logger.warning('Google Flights parse failed (%s): %s', type(exc).__name__, exc)
        raise SourceResponseError(
            'Risposta Google non leggibile: formato dati non riconosciuto. Ricerca sospesa senza dedurre prezzi.'
        ) from exc
