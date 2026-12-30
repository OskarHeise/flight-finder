"""Android transport and the subset of HTML queries used by flight_source."""
from html.parser import HTMLParser
from importlib.util import find_spec, module_from_spec
import os
import sys

import httpx
from httpx import DecodingError as BodyError, RequestError

# fast-flights 3.1 eagerly imports its desktop fetcher and parser. Keep its
# package search path (including Chaquopy's loader), skipping only __init__.
if 'fast_flights' not in sys.modules:
    spec = find_spec('fast_flights')
    if spec is None:
        raise ImportError('Missing fast-flights package')
    sys.modules['fast_flights'] = module_from_spec(spec)

from fast_flights.querying import FlightQuery, create_query


class Client(httpx.Client):
    def __init__(self, *, timeout, connect_timeout, cookies, **desktop_options):
        user_agent = os.environ.get('FLIGHT_FINDER_WEBVIEW_UA')
        super().__init__(
            http2=True, follow_redirects=True, cookies=cookies,
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            headers={'User-Agent': user_agent} if user_agent else None,
        )


class _Node:
    def __init__(self, tag):
        self.tag = tag
        self.parts = []

    def text(self):
        return ''.join(self.parts)


class FlightsHTMLParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.current = None
        self.matches = {
            'script': [], 'title': [], r'script.ds\:1': [],
            'form[action*="/sorry/"], .g-recaptcha': [],
            'form[action*="consent.google"]': [],
            'form, iframe, input': [],
        }
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if tag in ('script', 'title'):
            self.current = _Node(tag)
            self.matches[tag].append(self.current)
            if tag == 'script' and 'ds:1' in classes:
                self.matches[r'script.ds\:1'].append(self.current)
        action = (attrs.get('action') or '') if tag == 'form' else ''
        if '/sorry/' in action or 'g-recaptcha' in classes:
            self.matches['form[action*="/sorry/"], .g-recaptcha'].append(_Node(tag))
        if 'consent.google' in action:
            self.matches['form[action*="consent.google"]'].append(_Node(tag))
        if tag in ('form', 'iframe', 'input'):
            self.matches['form, iframe, input'].append(_Node(tag))

    def handle_data(self, data):
        if self.current is not None:
            self.current.parts.append(data)

    def handle_endtag(self, tag):
        if self.current is not None and tag == self.current.tag:
            self.current = None

    def css(self, selector):
        return self.matches[selector]

    def css_first(self, selector):
        nodes = self.css(selector)
        return nodes[0] if nodes else None
