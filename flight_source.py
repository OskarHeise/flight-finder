"""Compatibility adapter for the Google Flights data consumed by fast-flights.

Keep unknown/blocked responses distinct from confirmed searches without results.
"""
import base64
import json
import re
from selectolax.lexbor import LexborHTMLParser
from fast_flights.parser import parse_js


class SourceResponseError(RuntimeError):
    pass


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


def _empty_search_without_suggestions(payload):
    # Observed on searches with no flight groups, nearby-airport suggestions,
    # or price range. Match the entire sparse layout, so new data fields
    # or incomplete responses still surface as parser errors.
    fields = (0, 1, 7, 12, 14, 17)
    if len(payload) != 24 or type(payload[23]) is not int or payload[23] != 1:
        return False
    if tuple(i for i, value in enumerate(payload) if value is not None) != (*fields, 23):
        return False
    if not all(isinstance(payload[i], list) and payload[i] for i in fields):
        return False
    filters = payload[7]
    routes = payload[1]
    return (
        len(filters) == 8
        and filters[0] is None
        and len(routes) in (1, 2)
        and all(
            isinstance(leg, list) and len(leg) == 2
            and all(isinstance(airports, list) and airports for airports in leg)
            for leg in routes
        )
    )


def parse_flights(html):
    document = LexborHTMLParser(html)
    script = document.css_first(r'script.ds\:1')
    if script is None:
        raise SourceResponseError('Risposta Google senza dati di ricerca (consenso o blocco della fonte).')
    script_text = script.text()
    match = re.search(r'\bdata\s*:', script_text)
    if not match:
        raise SourceResponseError('Formato dati Google non riconosciuto.')
    try:
        data = script_text[match.end():].lstrip()
        payload, end = json.JSONDecoder().raw_decode(data)
        if re.search(r'\berrorHasStatus\s*:\s*true\b', data[end:]):
            raise ValueError('search callback reported an error')
        if not isinstance(payload, list) or len(payload) < 8 or not isinstance(payload[1], list) or not isinstance(payload[7], list):
            raise ValueError('missing search context')
        records = []
        known_group = False
        for index in (2, 3):  # Top departing flights AND other departing flights.
            group = payload[index]
            if group is None:
                continue
            if not isinstance(group, list) or not group or (group[0] is not None and not isinstance(group[0], list)):
                raise ValueError('unknown flight group')
            known_group = True
            records.extend(group[0] or [])
        if not records:
            if known_group or _no_results_marker(payload[6]) or _empty_search_without_suggestions(payload):
                return []
            raise ValueError('unconfirmed empty response')
        normalized = list(payload)
        normalized[3] = [records]
        # Delegate record decoding to the installed, pinned parser.
        flights = parse_js('data:' + json.dumps(normalized) + ',')
        unique = {}
        for flight in flights:
            unique.setdefault(repr(flight), flight)
        return list(unique.values())
    except (IndexError, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise SourceResponseError('Risposta Google non leggibile: formato dati non riconosciuto. Ricerca sospesa senza dedurre prezzi.') from exc
