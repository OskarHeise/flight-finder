const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('index.html', 'utf8');
const appJs = fs.readFileSync('static/app.js', 'utf8');
const mapJs = fs.readFileSync('static/map.js', 'utf8');

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function setup(customFetch, initialStorage = {}) {
  const elements = new Map();
  function element(id = '') {
    return {
      id,
      value: '',
      textContent: '',
      innerHTML: '',
      checked: false,
      disabled: false,
      hidden: false,
      style: {},
      dataset: {},
      children: [],
      classList: { toggle() {} },
      attributes: {},
      setAttribute(name, value) { this.attributes[name] = String(value); },
      removeAttribute(name) { delete this.attributes[name]; },
      focus() { this.focused = true; },
      querySelectorAll() { return []; },
      replaceChildren(...nodes) {
        this.children = nodes;
      },
      scrollIntoView() {},
    };
  }
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) {
    const el = element(match[1]);
    assert(!elements.has(el.id), 'duplicate HTML id: ' + el.id);
    elements.set(el.id, el);
  }
  for (const [id, value] of Object.entries({
    origins: 'VCE, TSF',
    destinations: 'BCN',
    min: '3',
    max: '7',
    radius: '150',
    side: 'origins',
  })) {
    elements.get(id).value = value;
  }
  const presets = [...html.matchAll(/data-days="(\d+)"/g)]
    .map(([, days]) => Object.assign(element(), { dataset: { days } }));
  let job = null;
  const intervals = [];
  const listeners = {};
  const storage = new Map(Object.entries(initialStorage));
  const defaultFetch = async (url, options) => {
    let body;
    if (url === '/api/airports') body = [];
    else if (url === '/api/estimate') body = { tasks: 1, cached: 0, minimum_seconds: 0 };
    else if (url === '/api/searches' && options?.method === 'POST') {
      body = job = {
        id: 'qa',
        status: 'complete',
        done: 1,
        total_tasks: 1,
        cached: 0,
        total_results: 0,
        results: [],
        best_price: null,
        revision: 1,
        in_flight: 0,
        partial_coverage: false,
        uncertain_excluded: 0,
      };
    } else if (url === '/api/searches') body = [];
    else body = job;
    return { ok: true, status: 200, json: async () => body };
  };
  const context = vm.createContext({
    console,
    Date,
    Intl,
    Set,
    Map,
    JSON,
    Number,
    String,
    Boolean,
    Array,
    Math,
    Error,
    Promise,
    URLSearchParams,
    window: {},
    document: {
      hidden: false,
      getElementById: id => {
        assert(elements.has(id), 'missing HTML control: ' + id);
        return elements.get(id);
      },
      querySelectorAll: () => presets,
      createElement: () => element(),
      createDocumentFragment: () => element(),
      addEventListener(name, fn) {
        listeners[name] = fn;
      },
    },
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, v),
    },
    setInterval: fn => intervals.push(fn),
    setTimeout,
    fetch: customFetch || defaultFetch,
  });
  vm.runInContext(appJs, context);
  return { elements, context, presets, intervals, listeners, storage };
}

test('initial date range covers seven days and airport controls swap', () => {
  const { elements: e } = setup();
  assert.equal((new Date(e.get('end').value) - new Date(e.get('start').value)) / 86400000, 6);
  e.get('swap').onclick();
  assert.equal(e.get('origins').value, 'BCN');
  assert.equal(e.get('destinations').value, 'VCE, TSF');
  e.get('one').onclick();
  assert.equal(e.get('stay').hidden, true);
  e.get('round').onclick();
  assert.equal(e.get('stay').hidden, false);
});

test('30-day shortcut sets an inclusive departure window', () => {
  const { elements: e, presets } = setup();
  presets.find(button => button.dataset.days === '30').onclick();
  assert.equal((new Date(e.get('end').value) - new Date(e.get('start').value)) / 86400000, 29);
});

test('trip validation rejects past departures, overly long windows and invalid budgets', () => {
  const { context, elements } = setup();
  const trip = context.params();
  for (const [field, value] of [
    ['start', context.addDays(trip.start, -1)],
    ['end', context.addDays(trip.start, 366)],
    ['budget', '12,345'],
  ]) {
    elements.get(field).value = value;
    assert.equal(context.validateTrip(context.params()), false);
    assert.equal(elements.get(field).attributes['aria-invalid'], 'true');
    elements.get(field).value = trip[field] ?? '';
    context.clearFieldError();
  }
  assert.equal(context.validateTrip({ ...trip, end: context.addDays(trip.start, 365) }), true);
});

test('invalid airport text prevents a search and moves focus to the field', async () => {
  const requests = [];
  const { elements: e } = setup(async (url, options) => {
    requests.push([url, options?.method]);
    return { ok: true, status: 200, json: async () => [] };
  });
  e.get('destinations').value = 'Barcellona';
  await e.get('searchForm').onsubmit({ preventDefault() {} });
  assert.equal(e.get('destinations').attributes['aria-invalid'], 'true');
  assert.equal(e.get('destinations').focused, true);
  assert.match(e.get('formError').textContent, /codice IATA/);
  assert.equal(requests.some(([, method]) => method === 'POST'), false);
});

const catalog = JSON.parse(fs.readFileSync('airports.json', 'utf8'));

async function setupPlaces() {
  const requests = [];
  const ui = setup(async (url, options) => {
    let body = [];
    if (url === '/api/airports') body = catalog;
    if (options?.method === 'POST') {
      requests.push([url, JSON.parse(options.body)]);
      body = url === '/api/estimate' ? { tasks: 42, cached: 0, minimum_seconds: 24 } : { id: 'places' };
    }
    if (url.startsWith('/api/searches/')) {
      body = { id: 'places', parameters: requests.at(-1)[1], status: 'complete',
        done: 42, total_tasks: 42, total_results: 0, results: [], best_price: null };
    }
    return { ok: true, status: 200, json: async () => body };
  });
  await vm.runInContext('catalogReady', ui.context);
  return { ...ui, requests };
}

test('Milan offers all three airports first and still allows individual selection', async () => {
  const { elements: e, context } = await setupPlaces();
  const input = e.get('origins');
  const menu = e.get('originsSuggestions');
  input.value = 'milanO';
  input.oninput();
  assert.match(menu.children[0].innerHTML, /Città.*Milano.*Tutti gli aeroporti/s);
  input.onkeydown({ key: 'Enter', preventDefault() {} });
  assert.equal(input.value, 'Milano');
  assert.deepEqual([...context.routeCodes('origins')], ['MXP', 'LIN', 'BGY']);
  assert.match(e.get('originsCities').textContent, /3 aeroporti.*MXP, LIN, BGY/);
  input.oninput();
  menu.children.find(item => item.innerHTML.includes('>LIN<')).onclick();
  assert.equal(input.value, 'LIN');
  assert.deepEqual([...context.routeCodes('origins')], ['LIN']);
  assert.deepEqual([...context.resolveRoute('Bergamo').codes], ['BGY']);
});

test('countries, cities and IATA codes expand once for estimates, searches and saved routes', async () => {
  const { elements: e, context, requests } = await setupPlaces();
  const italy = catalog.filter(row => row.country === 'IT').map(row => row.iata);
  assert(italy.length > 30 && italy.includes('FCO') && italy.includes('BGY'));
  e.get('origins').value = 'Itali';
  e.get('origins').oninput();
  const first = e.get('originsSuggestions').children[0];
  assert.match(first.innerHTML, /Paese.*Italia/s);
  first.onclick();
  assert.equal(e.get('origins').value, 'Italia');
  assert.equal(e.get('originsCities').textContent, italy.length + ' aeroporti');
  e.get('destinations').value = 'londra, LHR, MAD';
  e.get('swap').onclick();
  await e.get('searchForm').onsubmit({ preventDefault() {} });
  assert.deepEqual(requests.map(([url]) => url), ['/api/estimate', '/api/searches']);
  const p = requests[0][1];
  assert.deepEqual(requests[1][1], p);
  assert.deepEqual(p.origins, ['LHR', 'LGW', 'STN', 'LTN', 'LCY', 'SEN', 'MAD']);
  assert.deepEqual(p.destinations, italy);
  assert.equal(context.routeSummary(p), 'Londra, MAD → Italia');
  context.loadCriteria(p);
  assert.equal(e.get('destinations').value, 'Italia');
  context.loadCriteria({ ...p, destinations: ['FCO'] });
  assert.equal(e.get('destinations').value, 'FCO');
});

test('exact names work without choosing a suggestion and keep homonymous cities separate', async () => {
  const { elements: e, context } = await setupPlaces();
  const codes = value => [...context.resolveRoute(value).codes];
  assert.deepEqual(codes('milano, MXP, roma'), ['MXP', 'LIN', 'BGY', 'FCO', 'CIA']);
  assert.deepEqual(codes('Tenerife').sort(), ['TFN', 'TFS']);
  assert.deepEqual(codes('MALAGA'), ['AGP']);
  assert.deepEqual(codes('Spagna'), catalog.filter(row => row.country === 'ES').map(row => row.iata));
  assert(!codes('London').includes('YXU'));
  e.get('destinations').value = 'Portland';
  assert.equal(context.validateTrip(context.params()), false);
  e.get('destinations').value = 'Milano, lin';
  e.get('destinations').oninput();
  assert.equal(e.get('destinationsSuggestions').hidden, true);
});

test('polygon selection includes its boundary and excludes points in a concave cutout', () => {
  const context = vm.createContext({});
  vm.runInContext(mapJs, context);
  const points = [[0, 0], [6, 0], [6, 6], [3, 3], [0, 6]].map(([x, y]) => ({ x, y }));
  assert(context.polygonContains(points, { x: 4, y: 2 }));
  assert(context.polygonContains(points, { x: 4.5, y: 4.5 }));
  assert(!context.polygonContains(points, { x: 3, y: 5 }));
  assert(!context.polygonContains(points, { x: 7, y: 2 }));
  assert.equal(context.nearestLongitude(-179, 179), 181);
});

test('search restores button and presents completed metrics', async () => {
  const { elements: e } = setup();
  await e.get('searchForm').onsubmit({ preventDefault() {} });
  assert.equal(e.get('search').disabled, false);
  assert.equal(e.get('completion').textContent, '100%');
  assert.equal(e.get('eta').textContent, 'Completata');
  assert.equal(e.get('next').disabled, true);
  assert.equal(e.get('resume').disabled, true);
});

test('provider text is escaped in flight cards', () => {
  const { context } = setup();
  const result = vm.runInContext(
    `card({kind:'oneway',price:49,origin:'<script>',destination:'BCN',date:'2026-12-14',airlines:['<img onerror="bad">'],stops:0,segments:[],url:'https://www.google.com/travel/flights',found_at:'2026-11-14T12:00:00Z'})`,
    context
  );
  assert(!result.includes('<script>'));
  assert(!result.includes('<img'));
  assert(result.includes('&lt;script&gt;'));
  assert(result.includes('49'));
  assert.match(result, /Rilevato il 14 nov/);
});

test('only completed searches show the change in the best available fare', () => {
  const { context } = setup();
  const previous = { parameters: { previous_search_id: 'prior' }, previous_best_price: 72, status: 'complete' };
  assert.equal(context.priceComparison({ ...previous, status: 'running', best_price: 72 }), '');
  assert.equal(context.priceComparison({ ...previous, best_price: 72 }), 'Minimo invariato');
  assert.match(context.priceComparison({ ...previous, best_price: 65.5 }), /−6,50/);
  assert.match(context.priceComparison({ ...previous, best_price: null }), /Prima 72,00/);
});

test('search freezes route and budget before awaiting the estimate', async () => {
  const estGate = deferred();
  let estimateBody = null;
  let createBody = null;
  const { elements: e } = setup(async (url, options) => {
    if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/estimate') {
      estimateBody = JSON.parse(options.body);
      await estGate.promise;
      return { ok: true, status: 200, json: async () => ({ tasks: 5, cached: 0, minimum_seconds: 4 }) };
    }
    if (url === '/api/searches' && options?.method === 'POST') {
      createBody = JSON.parse(options.body);
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'frozen-1',
          status: 'running',
          done: 0,
          total_tasks: 5,
          cached: 0,
          total_results: 0,
          results: [],
          best_price: null,
          revision: 0,
          in_flight: 1,
        }),
      };
    }
    if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
    return {
      ok: true,
      status: 200,
      json: async () => ({
        id: 'frozen-1',
        status: 'running',
        done: 0,
        total_tasks: 5,
        cached: 0,
        total_results: 0,
        results: [],
        best_price: null,
        revision: 0,
        in_flight: 1,
      }),
    };
  });

  e.get('destinations').value = 'BCN';
  e.get('budget').value = '150,50';
  const searchPromise = e.get('searchForm').onsubmit({ preventDefault() {} });
  // Mutate the form while /api/estimate is in flight!
  e.get('destinations').value = 'MAD';
  e.get('budget').value = '200';
  estGate.resolve();
  await searchPromise;

  assert.deepEqual(estimateBody.destinations, ['BCN']);
  assert.deepEqual(createBody.destinations, ['BCN']);
  assert.equal(estimateBody.max_price, '150.50');
  assert.equal(createBody.max_price, '150.50');
  assert.equal(estimateBody.refresh_prices, true);
  assert.equal(createBody.refresh_prices, true);
});

test('refresh ignores form edits and cached fares, preserving the original search for comparison', async () => {
  const parameters = {
    origins: ['BGY'], destinations: ['PFO'], start: '2027-02-25', end: '2027-02-25',
    roundtrip: false, max_price: 100,
  };
  const original = {
    id: 'old', status: 'complete', done: 1, total_tasks: 1, cached: 1, parameters,
    best_price: 72, total_results: 1, results: [], revision: 1,
  };
  const requests = [];
  const gate = deferred();
  const { elements: e, storage, context } = setup(async (url, options) => {
    let body = [];
    if (url.startsWith('/api/searches/old?')) body = original;
    if (url === '/api/searches' && options?.method === 'POST') {
      requests.push(JSON.parse(options.body));
      await gate.promise;
      body = { ...original, id: 'new', status: 'running', done: 0, cached: 0, best_price: null, total_results: 0 };
    }
    if (url.startsWith('/api/searches/new?')) {
      body = { ...original, id: 'new', cached: 0, parameters: requests[0], best_price: 85, previous_best_price: 72, revision: 2 };
    }
    return { ok: true, status: 200, json: async () => body };
  }, { 'flight-job': 'old' });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(e.get('status').textContent, /1 da cache/);
  assert.equal(e.get('refreshPrices').disabled, false);
  e.get('destinations').value = 'MAD';
  e.get('useCache').checked = true;
  assert.equal(context.params().refresh_prices, false);
  const refresh = e.get('refreshPrices').onclick();
  e.get('refreshPrices').onclick();
  assert.equal(e.get('refreshPrices').disabled, true);
  gate.resolve();
  await refresh;
  assert.deepEqual(requests, [{ ...parameters, refresh_prices: true, previous_search_id: 'old' }]);
  assert.equal(storage.get('flight-job'), 'new');
  assert.match(e.get('priceChange').textContent, /\+13,00/);
  assert.equal(e.get('refreshPrices').disabled, false);
});

test('actions use actual server status and refresh history', async () => {
  let historyCalls = 0;
  let current = {
    id: 'act-1',
    status: 'cancelled',
    done: 2,
    total_tasks: 2,
    cached: 0,
    total_results: 0,
    results: [],
    best_price: null,
    revision: 2,
    in_flight: 0,
  };
  const { elements: e } = setup(
    async (url, options) => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches' && !options?.method) {
        historyCalls++;
        return {
          ok: true,
          status: 200,
          json: async () => [{ id: 'act-1', status: current.status, parameters: { origins: ['VCE'], destinations: ['BCN'], start: '2026-06-14' } }],
        };
      }
      if (url === '/api/searches/act-1/resume') {
        // Server determines the job is actually complete (all tasks already finished).
        current = { ...current, status: 'complete', revision: 3 };
        return { ok: true, status: 200, json: async () => current };
      }
      return { ok: true, status: 200, json: async () => current };
    },
    { 'flight-job': 'act-1' }
  );

  // Flush initial poll + history
  await new Promise(r => setImmediate(r));
  const beforeHistory = historyCalls;
  await e.get('resume').onclick();

  assert.equal(e.get('eta').textContent, 'Completata');
  assert.equal(e.get('resume').disabled, true);
  assert.equal(e.get('cancel').disabled, true);
  assert(historyCalls > beforeHistory, 'history should refresh after action');
});

test('polling continues while cancelled search still has in-flight requests and stops once finished', async () => {
  let pollCalls = 0;
  const statesQueue = [
    {
      id: 'inf-1',
      status: 'cancelled',
      done: 1,
      total_tasks: 3,
      cached: 0,
      total_results: 0,
      results: [],
      best_price: null,
      revision: 1,
      in_flight: 2,
    },
    {
      id: 'inf-1',
      status: 'cancelled',
      done: 3,
      total_tasks: 3,
      cached: 0,
      total_results: 1,
      results: [
        {
          kind: 'oneway',
          price: 42,
          origin: 'VCE',
          destination: 'BCN',
          date: '2026-06-14',
          airlines: ['Test'],
          stops: 0,
          segments: [],
          url: 'https://www.google.com/travel/flights',
          found_at: '2026-06-01T10:00:00Z',
        },
      ],
      best_price: 42,
      revision: 3,
      in_flight: 0,
    },
  ];
  const { elements: e, intervals } = setup(
    async url => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
      const body = statesQueue[Math.min(pollCalls, statesQueue.length - 1)];
      pollCalls++;
      return { ok: true, status: 200, json: async () => body };
    },
    { 'flight-job': 'inf-1' }
  );

  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 1);
  assert(e.get('status').textContent.includes('2 in volo'));
  assert.equal(e.get('eta').textContent, 'In chiusura');

  // Timer tick MUST poll while in_flight > 0 even though status is 'cancelled'
  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 2);
  assert.equal(e.get('offerCount').textContent, '1');
  assert(!e.get('status').textContent.includes('in volo'));

  // Subsequent timer tick MUST NOT poll once status is 'cancelled' AND in_flight === 0
  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 2);
});

test('polling retries after transient error and clears error upon recovery', async () => {
  let attempt = 0;
  const { elements: e, intervals } = setup(
    async url => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
      attempt++;
      if (attempt === 1) {
        return { ok: false, status: 503, json: async () => ({ detail: 'Errore temporaneo' }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'retry-1',
          status: 'complete',
          done: 1,
          total_tasks: 1,
          cached: 0,
          total_results: 0,
          results: [],
          best_price: null,
          revision: 1,
          in_flight: 0,
          error: null,
        }),
      };
    },
    { 'flight-job': 'retry-1' }
  );

  await new Promise(r => setImmediate(r));
  assert.equal(attempt, 1);
  assert.equal(e.get('error').textContent, 'Errore temporaneo');

  // Timer tick retries automatically after temporary failure
  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(attempt, 2);
  assert.equal(e.get('error').textContent, '');
  assert.equal(e.get('eta').textContent, 'Completata');
});

test('stale out-of-order async page responses are discarded', async () => {
  const page1Gate = deferred();
  const page2Gate = deferred();
  const { elements: e } = setup(
    async url => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
      if (url.includes('page=1')) {
        await page1Gate.promise;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            id: 'race-1',
            status: 'complete',
            done: 1,
            total_tasks: 1,
            cached: 0,
            total_results: 10,
            results: [],
            best_price: 20,
            revision: 1,
            in_flight: 0,
          }),
        };
      }
      await page2Gate.promise;
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'race-1',
          status: 'complete',
          done: 1,
          total_tasks: 1,
          cached: 0,
          total_results: 10,
          results: [],
          best_price: 20,
          revision: 1,
          in_flight: 0,
        }),
      };
    },
    { 'flight-job': 'race-1' }
  );

  // Page 1 is still pending; user clicks Next -> page 2 requested and resolves FIRST
  e.get('next').onclick();
  page2Gate.resolve();
  await new Promise(r => setImmediate(r));
  assert.equal(e.get('pageText').textContent, 'Pagina 2 di 2');

  // Now stale page 1 resolves LATE -> must NOT overwrite page 2
  page1Gate.resolve();
  await new Promise(r => setImmediate(r));
  assert.equal(e.get('pageText').textContent, 'Pagina 2 di 2');
});

test('stale out-of-order estimate responses do not overwrite newer estimate', async () => {
  const est1Gate = deferred();
  const est2Gate = deferred();
  let call = 0;
  const { elements: e } = setup(async url => {
    if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/estimate') {
      call++;
      if (call === 1) {
        await est1Gate.promise;
        return { ok: true, status: 200, json: async () => ({ tasks: 999, cached: 0, minimum_seconds: 998 }) };
      }
      await est2Gate.promise;
      return { ok: true, status: 200, json: async () => ({ tasks: 12, cached: 4, minimum_seconds: 7 }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });

  const p1 = e.get('estimate').onclick();
  const p2 = e.get('estimate').onclick();
  est2Gate.resolve();
  await p2;
  assert(e.get('estimateText').textContent.includes('12 richieste'));

  est1Gate.resolve();
  await p1;
  assert(e.get('estimateText').textContent.includes('12 richieste'));
});

test('editing the criteria invalidates an estimate that is still in flight', async () => {
  const gate = deferred();
  const { elements: e } = setup(async url => {
    if (url !== '/api/estimate') return { ok: true, status: 200, json: async () => [] };
    await gate.promise;
    return { ok: true, status: 200, json: async () => ({ tasks: 18, cached: 0, minimum_seconds: 10 }) };
  });
  const estimate = e.get('estimate').onclick();
  assert.equal(e.get('estimateText').hidden, false);
  e.get('budget').value = '104';
  e.get('budget').oninput();
  gate.resolve();
  await estimate;
  assert.equal(e.get('estimateText').textContent, 'Stima di richieste e tempi');
  assert.equal(e.get('estimateText').hidden, true);
});

test('a saved search that no longer exists returns to the initial view', async () => {
  let views = 0;
  const { elements: e, intervals, storage } = setup(async url => {
    if (url.includes('/removed?')) {
      views++;
      return { ok: false, status: 404, json: async () => ({ detail: 'Ricerca inesistente' }) };
    }
    return { ok: true, status: 200, json: async () => [] };
  }, { 'flight-job': 'removed' });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(storage.get('flight-job'), '');
  assert.equal(e.get('searchProgress').hidden, true);
  assert.match(e.get('results').innerHTML, /Ricerca non disponibile/);
  intervals[0]();
  assert.equal(views, 1);
});

test('partial coverage warning is shown when uncertain pairs were excluded', async () => {
  const { elements: e } = setup(
    async url => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
      return {
        ok: true,
        status: 200,
        json: async () => ({
          id: 'cov-1',
          status: 'complete',
          done: 1,
          total_tasks: 1,
          cached: 0,
          total_results: 0,
          results: [],
          best_price: null,
          revision: 1,
          in_flight: 0,
          partial_coverage: true,
          uncertain_excluded: 2,
          partial_coverage_reason: 'Escluse 2 combinazioni con ordine temporale incerto.',
        }),
      };
    },
    { 'flight-job': 'cov-1' }
  );

  await new Promise(r => setImmediate(r));
  assert.equal(e.get('coverage').textContent, 'Escluse 2 combinazioni con ordine temporale incerto.');
});

test('source pause shows the wait and keeps saved progress available', async () => {
  const departure = new Date();
  departure.setDate(departure.getDate() + 10);
  const start = departure.toLocaleDateString('sv-SE');
  const view = {
    id: 'rate-1', status: 'running', done: 216, total_tasks: 468, cached: 0,
    total_results: 0, results: [], revision: 1, source_wait_seconds: 14,
    parameters: { origins: ['VCE', 'TSF'], destinations: ['BCN', 'GRO'], start, end: start, roundtrip: true,
      min: 3, max: 7, openjaw: true, alternate: true },
  };
  const { elements: e, intervals } = setup(async url => ({
    ok: true, status: 200, json: async () => url.includes('/rate-1?') ? view : [],
  }), { 'flight-job': 'rate-1' });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(e.get('status').textContent, /ripresa tra 14 s.*216\/468/);
  Object.assign(view, { status: 'blocked', revision: 2, source_wait_seconds: 0, error: 'Verifica del traffico' });
  intervals[0]();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(e.get('error').textContent, view.error);
  assert.match(e.get('results').innerHTML, /Avanzamento salvato/);
  assert.equal(e.get('resume').disabled, false);
  assert.equal(e.get('refreshPrices').disabled, false);
});

test('fast split-only option hides on one-way, shows hint in estimate, and sends split_only', async () => {
  const estimatePayloads = [];
  const { elements: e } = setup(async (url, options) => {
    if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/estimate') {
      const body = JSON.parse(options.body);
      estimatePayloads.push(body);
      return {
        ok: true,
        status: 200,
        json: async () =>
          body.split_only
            ? { tasks: 198, cached: 0, minimum_seconds: 130 }
            : { tasks: 468, cached: 0, minimum_seconds: 510, fast_tasks: 198 },
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });

  await e.get('estimate').onclick();
  assert.equal(estimatePayloads.at(-1).split_only, false);
  assert(e.get('estimateText').textContent.includes('(198 con Ricerca rapida)'));

  e.get('splitOnly').checked = true;
  e.get('splitOnly').onchange();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(estimatePayloads.at(-1).split_only, true);
  assert(e.get('estimateText').textContent.includes('198 richieste'));
  assert(!e.get('estimateText').textContent.includes('con Ricerca rapida'));

  e.get('one').onclick();
  assert.equal(e.get('fastMode').hidden, true);
  e.get('round').onclick();
  assert.equal(e.get('fastMode').hidden, false);
});

test('verification distinguishes an automatic restart from a required manual resume', () => {
  const { elements: e, context } = setup();
  const view = {
    status: 'running', block_code: 'traffic_verification', source_wait_seconds: 58,
    done: 0, total_tasks: 348, total_results: 0, results: [], revision: 1,
  };
  context.applyJobView(view, 'verify', 1, false);
  assert.match(e.get('status').textContent, /ripresa automatica tra 58 s/);
  assert.equal(e.get('resume').hidden, true);
  assert.equal(e.get('error').textContent, '');
  context.applyJobView({ ...view, status: 'blocked', revision: 2 }, 'verify', 1, false);
  assert.equal(e.get('resume').textContent, 'Riprendi dopo la pausa');
  assert.equal(e.get('resume').disabled, false);
  assert.match(e.get('error').textContent, /verifica del traffico/);
});

test('callback cooldown shows automatic recovery and allows cancellation without manual resume', () => {
  const { elements: e, context } = setup();
  const view = {
    status: 'running', done: 14, total_tasks: 472, deferred_tasks: 4, pending_tasks: 454,
    callback_wait_seconds: 14.5, total_results: 0, results: [], revision: 1,
  };
  context.applyJobView(view, 'retry', 1, false);
  assert.match(e.get('status').textContent, /ripresa automatica tra 15 s/);
  assert.equal(e.get('eta').textContent, 'Ripresa tra 15 s');
  assert.equal(e.get('resume').hidden, true);
  assert.equal(e.get('cancel').disabled, false);
  assert.equal(e.get('error').textContent, '');
  context.applyJobView({ ...view, callback_wait_seconds: 0, eta_seconds: 48 }, 'retry', 1, false);
  assert.match(e.get('status').textContent, /Ricerca in corso/);
  assert.equal(e.get('eta').textContent, '48 s');
});

test('only deferred requests left shows partial results with resume available', () => {
  const { elements: e, context } = setup();
  context.applyJobView({
    status: 'blocked', block_code: 'deferred_keys_remaining', partial_results: true,
    done: 198, total_tasks: 200, deferred_tasks: 2, pending_tasks: 0,
    total_results: 0, results: [], revision: 1,
  }, 'partial', 1, false);
  assert.match(e.get('status').textContent, /Risultati parziali · 198\/200/);
  assert.equal(e.get('resume').disabled, false);
});

test('blocked state shows wait, Retry-After vs internal pause, task breakdown, HTTP requests, and polls while waiting', async () => {
  let pollCalls = 0;
  const view = {
    id: 'blk-1',
    status: 'blocked',
    done: 81,
    total_tasks: 168,
    verified_tasks: 69,
    superfluous_tasks: 12,
    deferred_tasks: 1,
    pending_tasks: 86,
    http_requests: 61,
    cached: 11,
    total_results: 3,
    results: [
      {
        kind: 'roundtrip',
        price: 79,
        origin: 'MXP',
        destination: 'PFO',
        date: '2027-02-18',
        return_date: '2027-02-21',
        airlines: ['Ryanair'],
        stops: 0,
        segments: [],
        url: 'https://www.google.com/travel/flights',
        found_at: '2026-12-11T10:00:00Z',
      },
    ],
    best_price: 79,
    revision: 81,
    in_flight: 0,
    error: 'Google ha limitato le richieste. Ricerca sospesa: riprova più tardi.',
    block_code: 'rate_limit_429',
    block_reason: 'Google ha limitato le richieste. Ricerca sospesa: riprova più tardi.',
    source_wait_seconds: 120,
    source_wait_source: 'provider_retry_after',
    partial_results: true,
    parameters: {
      origins: ['MXP', 'BGY', 'TRN', 'LIN'],
      destinations: ['PFO', 'LCA'],
      start: '2027-02-18',
      end: '2027-02-22',
      min: 3,
      max: 4,
      roundtrip: true,
      max_price: 100,
    },
  };
  const { elements: e, intervals } = setup(
    async url => {
      if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
      if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
      pollCalls++;
      return { ok: true, status: 200, json: async () => view };
    },
    { 'flight-job': 'blk-1' }
  );

  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 1);
  assert.match(e.get('status').textContent, /attesa 2 min \(Retry-After fonte\)/);
  assert.equal(e.get('eta').textContent, 'Attesa 2 min');
  const details = e.get('taskDetails').textContent;
  assert.match(details, /Verificate: 69/);
  assert.match(details, /Superflue: 12/);
  assert.match(details, /Differite: 1/);
  assert.match(details, /Pendenti: 86/);
  assert.match(details, /HTTP effettive \(inclusi retry\): 61/);
  assert.match(details, /Cache: 11/);
  assert.match(details, /Motivo: rate_limit_429/);
  assert.match(details, /Attesa comunicata dalla fonte \(Retry-After\): 2 min/);
  assert.match(details, /Risultati parziali salvati/);
  assert.equal(e.get('resume').disabled, false);

  // While blocked with active source_wait_seconds > 0, timer MUST continue polling.
  Object.assign(view, { source_wait_seconds: 30, source_wait_source: 'internal_limit', revision: 82 });
  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 2);
  assert.match(e.get('status').textContent, /attesa 30 s \(pausa interna\)/);
  assert.match(e.get('taskDetails').textContent, /Pausa interna: 30 s/);

  // Once source_wait_seconds reaches 0 while blocked, timer polls once to read 0 then stops.
  Object.assign(view, { source_wait_seconds: 0, source_wait_source: null, revision: 83 });
  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 3);
  assert.equal(e.get('eta').textContent, 'In pausa');

  intervals[0]();
  await new Promise(r => setImmediate(r));
  assert.equal(pollCalls, 3);
});

test('estimate distinguishes internal pacing limit and reports active source pause', async () => {
  const { elements: e } = setup(async url => {
    if (url === '/api/airports') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/searches') return { ok: true, status: 200, json: async () => [] };
    if (url === '/api/estimate') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          tasks: 168,
          cached: 12,
          network_requests: 22,
          minimum_seconds: 180,
          fast_tasks: 88,
          source_wait_seconds: 90,
          source_wait_source: 'provider_retry_after',
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });

  await e.get('estimate').onclick();
  const txt = e.get('estimateText').textContent;
  assert.match(txt, /168 richieste/);
  assert.match(txt, /22 chiamate raggruppate/);
  assert.match(txt, /limite interno/);
  assert.match(txt, /88 con Ricerca rapida/);
  assert.match(txt, /pausa fonte attiva \(2 min, Retry-After\)/);
});

test('trip validation rejects malformed dates, trailing budget dot, and out-of-range budgets', () => {
  const { context, elements } = setup();
  const trip = context.params();
  for (const [field, value] of [
    ['start', '2027-02-30'],
    ['end', 'not-a-date'],
    ['budget', '100.'],
    ['budget', '1000001'],
  ]) {
    elements.get(field).value = value;
    assert.equal(context.validateTrip(context.params()), false, `should reject ${field}=${value}`);
    assert.equal(elements.get(field).attributes['aria-invalid'], 'true');
    elements.get(field).value = trip[field] ?? '';
    context.clearFieldError();
  }
  elements.get('budget').value = '1000000';
  assert.equal(context.validateTrip(context.params()), true);
});

test('emptyResults escapes HTML and card formats direct legs, segment codes, and Solo andata copy safely', () => {
  const { context } = setup();
  const empty = context.emptyResults('<img src=x onerror=1>', '<b>desc</b>');
  assert(!empty.includes('<img'));
  assert(!empty.includes('<b>'));
  assert(empty.includes('&lt;img'));

  const htmlCard = vm.runInContext(
    `card({
      kind: 'oneway', price: 59, origin: 'VCE', destination: 'BCN', date: '2026-12-14',
      airlines: ['Vueling'], stops: 0,
      segments: [{
        from_airport: { code: 'VCE', name: 'Venezia Marco Polo' },
        to_airport: { code: 'BCN', name: 'Barcellona El Prat' },
        departure: { date: [2026, 12, 14], time: [8, 15] },
        arrival: { date: [2026, 12, 14], time: [10, 15] },
        duration: 120,
      }],
      url: 'https://www.google.com/travel/flights',
      found_at: '2026-11-14T12:00:00Z'
    }, true)`,
    context
  );
  assert.match(htmlCard, /Solo andata/);
  assert.match(htmlCard, /class="leg-direct">Diretto</);
  assert.match(htmlCard, /Venezia Marco Polo \(VCE\)/);
  assert.match(htmlCard, /Barcellona El Prat \(BCN\)/);
  assert.match(htmlCard, /2 h/);
  assert.match(htmlCard, /class="best-badge"/);

  // Degenerate split payload with a single part must not throw
  const malformedSplit = vm.runInContext(
    `card({ kind: 'split', price: 99, date: '2026-12-14', return_date: '2026-12-18', airlines: ['Test'], parts: [{ origin: 'VCE', destination: 'BCN', price: 99, segments: [], url: 'https://www.google.com/travel/flights' }] })`,
    context
  );
  assert.match(malformedSplit, /Due biglietti separati/);
});

test('page 2 fallback rendering does not tag the first offer as cheapest and updates progress aria-valuetext', () => {
  const { elements: e, context } = setup();
  const sampleOffer = {
    kind: 'oneway', price: 89, origin: 'VCE', destination: 'BCN', date: '2026-12-14',
    airlines: ['Test'], stops: 1, segments: [], url: 'https://www.google.com/travel/flights',
  };
  context.applyJobView({
    id: 'p2', status: 'complete', page: 2, page_size: 5, done: 5, total_tasks: 10,
    total_results: 8, results: [sampleOffer], best_price: 49, revision: 1,
  }, 'p2', 2, false);
  assert(!e.get('results').innerHTML.includes('Prezzo più basso'));
  assert.equal(e.get('progress').attributes['aria-valuetext'], '50% · 5 di 10 richieste');
});

test('priceChange reflects semantic trend attributes for lower, higher, unchanged, and in-progress fares', () => {
  const { elements: e, context } = setup();
  const base = {
    id: 'trend', status: 'complete', done: 1, total_tasks: 1, total_results: 1, results: [],
    parameters: { previous_search_id: 'prev' }, previous_best_price: 80,
  };
  context.applyJobView({ ...base, best_price: 68, revision: 1 }, 'trend', 1, false);
  assert.equal(e.get('priceChange').dataset.trend, 'down');
  context.applyJobView({ ...base, best_price: 92, revision: 2 }, 'trend', 1, false);
  assert.equal(e.get('priceChange').dataset.trend, 'up');
  context.applyJobView({ ...base, best_price: 80, revision: 3 }, 'trend', 1, false);
  assert.equal(e.get('priceChange').dataset.trend, 'same');
  context.applyJobView({ ...base, status: 'running', best_price: 65, revision: 4 }, 'trend', 1, false);
  assert.equal(e.get('priceChange').dataset.trend, undefined);
});

test('visibilitychange skips polling completed searches but refreshes running searches', async () => {
  let polls = 0;
  let status = 'complete';
  const { context, listeners } = setup(async url => {
    if (url.includes('/vis-1?')) {
      polls++;
      return {
        ok: true, status: 200,
        json: async () => ({
          id: 'vis-1', status, done: status === 'complete' ? 2 : 1, total_tasks: 2,
          total_results: 0, results: [], best_price: null, revision: polls, in_flight: 0,
        }),
      };
    }
    return { ok: true, status: 200, json: async () => [] };
  }, { 'flight-job': 'vis-1' });
  await new Promise(r => setImmediate(r));
  assert.equal(polls, 1);

  // Returning to tab with an already-completed search must NOT trigger a redundant poll
  context.document.hidden = true;
  listeners.visibilitychange();
  context.document.hidden = false;
  listeners.visibilitychange();
  await new Promise(r => setImmediate(r));
  assert.equal(polls, 1);

  // Running search MUST poll on return to tab
  status = 'running';
  context.applyJobView({
    id: 'vis-1', status: 'running', done: 1, total_tasks: 2, total_results: 0, results: [], revision: 2, in_flight: 0,
  }, 'vis-1', 1, false);
  context.document.hidden = false;
  listeners.visibilitychange();
  await new Promise(r => setImmediate(r));
  assert.equal(polls, 2);
});

test('pagination shifts focus away from a boundary button when it becomes disabled', async () => {
  const { elements: e } = setup(async url => {
    if (url.includes('/pg-1?')) {
      const pageNum = url.includes('page=2') ? 2 : 1;
      return {
        ok: true, status: 200,
        json: async () => ({
          id: 'pg-1', status: 'complete', page: pageNum, page_size: 5, done: 1, total_tasks: 1,
          total_results: 8, results: [], best_price: 50, revision: pageNum,
        }),
      };
    }
    return { ok: true, status: 200, json: async () => [] };
  }, { 'flight-job': 'pg-1' });
  await new Promise(r => setImmediate(r));
  assert.equal(e.get('next').disabled, false);
  e.get('prev').focused = false;
  e.get('next').onclick();
  await new Promise(r => setImmediate(r));
  assert.equal(e.get('next').disabled, true);
  assert.equal(e.get('prev').focused, true);
});

test('catalog indexing tolerates invalid ISO region codes and autocomplete deduplicates case-insensitively', async () => {
  const miniCatalog = [
    { iata: 'VCE', name: 'Venezia Marco Polo', city: 'Venice', country: 'IT', lat: 45.5, lon: 12.35 },
    { iata: 'ZZZ', name: 'Test Island Airport', city: 'Testville', country: 'INVALID_REGION', lat: 10, lon: 10 },
  ];
  const ui = setup(async url => ({
    ok: true, status: 200, json: async () => (url === '/api/airports' ? miniCatalog : []),
  }));
  await vm.runInContext('catalogReady', ui.context);
  assert.equal(ui.elements.get('retryCatalog').hidden, true);
  assert.match(ui.elements.get('catalog').textContent, /2 aeroporti nel catalogo/);

  const input = ui.elements.get('origins');
  input.value = 'venez';
  input.selectionStart = input.value.length;
  input.oninput();
  assert.equal(ui.elements.get('originsSuggestions').hidden, false);
  let prevented = false;
  input.onkeydown({ key: 'Escape', preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(ui.elements.get('originsSuggestions').hidden, true);

  input.value = 'vce, VCE, test';
  input.selectionStart = input.value.length;
  input.oninput();
  ui.elements.get('originsSuggestions').children[0].onclick();
  assert.equal(input.value, 'vce, ZZZ');
});

test('geography worker resets failed dataset cache so retries succeed', async () => {
  const geoJs = fs.readFileSync('static/geography.js', 'utf8');
  let calls = 0;
  const posted = [];
  const selfObj = {
    postMessage(msg) { posted.push(msg); },
  };
  const ctx = vm.createContext({
    self: selfObj,
    fetch: async () => {
      calls++;
      if (calls === 1) return { ok: false, status: 503 };
      return {
        ok: true,
        status: 200,
        json: async () => ({
          land: [{ type: 'Polygon', coordinates: [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]] }],
          rivers: [],
          countries: [],
          places: [],
        }),
      };
    },
  });
  vm.runInContext(geoJs, ctx);
  await selfObj.onmessage({ data: { id: 1, zoom: 4, west: -10, east: 20, south: -10, north: 20 } });
  assert.equal(posted[0].failed, true);
  await selfObj.onmessage({ data: { id: 2, zoom: 4, west: -10, east: 20, south: -10, north: 20 } });
  assert.equal(calls, 2);
  assert.equal(posted[1].view.id, 2);
  assert.equal(posted[1].land.length, 1);
});
