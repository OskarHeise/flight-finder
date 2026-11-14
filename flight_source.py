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


def parse_flights(html):
    document = LexborHTMLParser(html)
    script = document.css_first(r'script.ds\:1')
    if script is None:
        raise SourceResponseError('Risposta Google senza dati di ricerca (consenso o blocco della fonte).')
    match = re.search(r'\bdata\s*:', script.text())
    if not match:
        raise SourceResponseError('Formato dati Google non riconosciuto.')
    try:
        payload, _ = json.JSONDecoder().raw_decode(script.text()[match.end():].lstrip())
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
            if known_group or _no_results_marker(payload[6]):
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
