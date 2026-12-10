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
      setAttribute() {},
      removeAttribute() {},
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
  const presets = [7, 30, 90].map(n => Object.assign(element(), { dataset: { days: String(n) } }));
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
  presets[1].onclick();
  assert.equal((new Date(e.get('end').value) - new Date(e.get('start').value)) / 86400000, 29);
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
  await e.get('search').onclick();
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
  const searchPromise = e.get('search').onclick();
  // Mutate the form while /api/estimate is in flight!
  e.get('destinations').value = 'MAD';
  e.get('budget').value = '200';
  estGate.resolve();
  await searchPromise;

  assert.deepEqual(estimateBody.destinations, ['BCN']);
  assert.deepEqual(createBody.destinations, ['BCN']);
  assert.equal(estimateBody.max_price, '150.50');
  assert.equal(createBody.max_price, '150.50');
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
  const view = {
    id: 'rate-1', status: 'running', done: 216, total_tasks: 468, cached: 0,
    total_results: 0, results: [], revision: 1, source_wait_seconds: 14,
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
});
