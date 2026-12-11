const $ = id => document.getElementById(id);

const ROUTE_FIELDS = ['origins', 'destinations'];
const PAGE_SIZE = 5;
const airportByCode = new Map();
let airportIndex = [];
let airportMap;
let job = localStorage.getItem('flight-job');
let page = 1;
let roundtrip = true;

const states = {
  running: 'Ricerca in corso',
  complete: 'Ricerca completata',
  blocked: 'Fonte temporaneamente non disponibile',
  cancelled: 'Ricerca fermata',
  interrupted: 'Ricerca da riprendere',
};

const money = n =>
  new Intl.NumberFormat('it-IT', {
    style: 'currency',
    currency: 'EUR',
    maximumFractionDigits: 2,
  }).format(n);

const esc = s =>
  String(s ?? '').replace(
    /[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])
  );

const iso = d => d.toLocaleDateString('sv-SE');

const date = s =>
  new Date(...s.split('-').map((v, i) => (i === 1 ? Number(v) - 1 : Number(v)))).toLocaleDateString('it-IT', {
    day: 'numeric',
    month: 'short',
  });

const duration = s =>
  s == null ? 'In calcolo' : s < 60 ? Math.ceil(s) + ' s' : s < 3600 ? Math.ceil(s / 60) + ' min' : (s / 3600).toFixed(1) + ' h';

const now = new Date();
$('start').value = iso(now);
$('end').value = iso(new Date(now.getFullYear(), now.getMonth(), now.getDate() + 6));
$('start').min = $('end').min = iso(now);

async function api(path, data) {
  const response = await fetch(
    '/api/' + path,
    data === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(data),
        }
  );
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const error = new Error(typeof body?.detail === 'string' ? body.detail : 'Richiesta non valida');
    error.status = response.status;
    throw error;
  }
  return body;
}

function err(e) {
  $('error').textContent = e?.message || String(e || '');
}

function formError(e) {
  $('formError').textContent = e?.message || '';
}

function routeCodes(id) {
  return $(id).value.toUpperCase().split(',').map(code => code.trim()).filter(Boolean);
}

function params() {
  return {
    origins: routeCodes('origins'),
    destinations: routeCodes('destinations'),
    start: $('start').value,
    end: $('end').value,
    min: roundtrip ? +$('min').value : null,
    max: roundtrip ? +$('max').value : null,
    roundtrip,
    alternate: roundtrip ? $('alternate').checked : false,
    openjaw: roundtrip ? $('openjaw').checked : false,
    split_only: roundtrip ? $('splitOnly').checked : false,
    max_price: $('budget').value.trim().replace(',', '.') || null,
  };
}

function mode(value) {
  roundtrip = Boolean(value);
  $('round').classList.toggle('active', roundtrip);
  $('one').classList.toggle('active', !roundtrip);
  $('round').setAttribute('aria-pressed', roundtrip);
  $('one').setAttribute('aria-pressed', !roundtrip);
  $('stay').hidden = $('fastMode').hidden = $('options').hidden = !roundtrip;
}

$('round').onclick = () => mode(true);
$('one').onclick = () => mode(false);

$('swap').onclick = () => {
  const a = $('origins').value;
  $('origins').value = $('destinations').value;
  $('destinations').value = a;
  airportMap?.swapAreas();
};

function syncPresets() {
  const days = (Date.parse($('end').value) - Date.parse($('start').value)) / 86400000 + 1;
  for (const button of document.querySelectorAll('[data-days]')) {
    const active = Number(button.dataset.days) === days;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active);
  }
}

$('start').onchange = $('end').onchange = syncPresets;

for (const b of document.querySelectorAll('[data-days]')) {
  b.onclick = () => {
    const d = new Date($('start').value + 'T12:00:00');
    if (Number.isNaN(+d)) return;
    d.setDate(d.getDate() + Number(b.dataset.days) - 1);
    $('end').value = iso(d);
    syncPresets();
    formError();
    estimate().catch(formError);
  };
}

let estimateSeq = 0;

async function estimate(explicitParams) {
  const payload = explicitParams ? structuredCloneIfPossible(explicitParams) : params();
  const seq = ++estimateSeq;
  const e = await api('estimate', payload);
  if (seq === estimateSeq) {
    const fastHint =
      e.fast_tasks && e.fast_tasks < e.tasks
        ? ' (' + e.fast_tasks.toLocaleString('it-IT') + ' con Ricerca rapida)'
        : '';
    const pauseHint =
      e.source_wait_seconds > 0
        ? ' · pausa fonte attiva (' +
          duration(e.source_wait_seconds) +
          (e.source_wait_source === 'provider_retry_after' ? ', Retry-After' : ', pausa interna') +
          ')'
        : '';
    $('estimateText').textContent =
      e.tasks.toLocaleString('it-IT') +
      ' richieste · ' +
      e.cached +
      ' in cache · minimo ' +
      duration(e.minimum_seconds) +
      ' (limite interno) + risposta della fonte' +
      fastHint +
      pauseHint;
  }
  return e;
}

function structuredCloneIfPossible(value) {
  return JSON.parse(JSON.stringify(value));
}

$('estimate').onclick = () => {
  formError();
  return estimate().catch(formError);
};

for (const id of ['splitOnly', 'alternate', 'openjaw']) {
  $(id).onchange = () => {
    formError();
    estimate().catch(formError);
  };
}

function segments(x) {
  if (!x.segments?.length) return '';
  const a = x.segments[0];
  const b = x.segments.at(-1);
  const tm = t => t.map(v => String(v).padStart(2, '0')).join(':');
  return `${tm(a.departure.time)} → ${tm(b.arrival.time)} · ${x.stops === 0 ? 'diretto' : x.stops + ' scali'} · arrivo ${date(b.arrival.date.join('-'))}`;
}

function card(x) {
  const split = x.kind === 'split';
  const rt = x.kind === 'roundtrip';
  const label = split ? 'Due biglietti separati' : rt ? 'A/R da · ritorno da scegliere' : 'Sola andata';
  const parts = split ? x.parts : [x];
  const links = parts
    .map(
      (p, i) =>
        `<a href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">${split ? (i === 0 ? 'Apri andata' : 'Apri ritorno') : 'Verifica su Google Flights'} ↗</a>`
    )
    .join('');
  return `<article class="offer"><div><span class="badge">${label}</span><div class="route">${esc(x.origin)} → ${esc(x.destination)}</div><p>${date(x.date)}${x.return_date ? ' — ' + date(x.return_date) : ''} · ${esc(x.airlines.join(', '))}</p>${parts
    .map(
      (p, i) =>
        `<p>${split ? (i === 0 ? 'Andata' : 'Ritorno') + ': ' + esc(p.origin) + ' → ' + esc(p.destination) + ' · ' : ''}${esc(segments(p))}</p>`
    )
    .join('')}${rt ? '<p>Prezzo A/R mostrato dalla fonte per questa andata; orario e volo di ritorno da selezionare.</p>' : ''}${split ? '<p>Due acquisti distinti. Trasferimenti tra aeroporti ed extra esclusi.</p>' : ''}<p>Rilevato ${new Date(x.found_at).toLocaleString('it-IT')} · bagagli da verificare</p></div><div><div class="price">${rt ? 'da ' : ''}${money(x.price)}<small>${rt ? 'quotazione A/R' : 'totale per 1 adulto'}</small></div><div class="links">${links}</div></div></article>`;
}

let externalSearchId;
let externalParameters;

function updateExternalLinks() {
  const p = externalParameters;
  const origin = $('externalOrigin').value;
  const destination = $('externalDestination').value;
  const day = $('externalDate').value;
  const nights = Number($('externalNights').value);
  const links = $('externalLinks');
  links.innerHTML = '';
  if (!p || origin === destination || !p.origins.includes(origin) || !p.destinations.includes(destination)
      || !/^\d{4}-\d{2}-\d{2}$/.test(day) || day < $('externalDate').min || day > p.end) return;
  let returning = '';
  const backFrom = p.openjaw ? $('externalBackFrom').value : destination;
  const backTo = p.alternate ? $('externalBackTo').value : origin;
  if (p.roundtrip !== false) {
    if (!Number.isInteger(nights) || nights < p.min || nights > p.max) return;
    if (backFrom === backTo || !p.destinations.includes(backFrom) || !p.origins.includes(backTo)) return;
    const d = new Date(day + 'T12:00:00');
    if (Number.isNaN(d.getTime())) return;
    d.setDate(d.getDate() + nights);
    returning = iso(d);
  }
  const link = (a, b, departure, back, label) => {
    const dates = back ? `${departure}/${back}` : departure;
    const href = `https://www.kayak.it/flights/${encodeURIComponent(a)}-${encodeURIComponent(b)}/${dates}/1adults?sort=price_a`;
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label} ↗</a>`;
  };
  links.innerHTML = returning && (p.split_only || backFrom !== destination || backTo !== origin)
    ? link(origin, destination, day, '', 'Apri andata') + link(backFrom, backTo, returning, '', 'Apri ritorno')
    : link(origin, destination, day, returning, 'Apri ricerca');
}

function showExternalSearch(j) {
  if (externalSearchId === null) return;
  const p = j.parameters;
  const panel = $('externalSearch');
  panel.hidden = !p?.origins?.length || !p?.destinations?.length || !p.start || !p.end
    || p.end < iso(new Date())
    || (j.status !== 'blocked' && !(j.status === 'running' && j.source_wait_seconds > 0));
  if (panel.hidden || externalSearchId === j.id) return;
  externalSearchId = j.id;
  fillExternalSearch(p);
}

function fillExternalSearch(p) {
  externalParameters = p;
  for (const [id, codes] of [
    ['externalOrigin', p.origins], ['externalDestination', p.destinations],
    ['externalBackFrom', p.destinations], ['externalBackTo', p.origins],
  ]) {
    $(id).innerHTML = codes.map(code => `<option value="${esc(code)}">${esc(code)}</option>`).join('');
  }
  $('externalOrigin').value = p.origins.find(o => p.destinations.some(d => d !== o));
  $('externalDestination').value = p.destinations.find(d => d !== $('externalOrigin').value);
  $('externalBackFrom').value = $('externalDestination').value;
  $('externalBackTo').value = $('externalOrigin').value;
  $('externalBackFromField').hidden = p.roundtrip === false || !p.openjaw;
  $('externalBackToField').hidden = p.roundtrip === false || !p.alternate;
  const firstDay = [p.start, iso(new Date())].sort().at(-1);
  Object.assign($('externalDate'), { min: firstDay, max: p.end, value: firstDay });
  $('externalStay').hidden = p.roundtrip === false;
  Object.assign($('externalNights'), { min: p.min ?? 1, max: p.max ?? 1, value: p.min ?? 1 });
  const panel = $('externalSearch');
  panel.hidden = false;
  panel.open = true;
  updateExternalLinks();
}

$('searchExternal').onclick = () => {
  const p = params();
  formError();
  if (![...p.origins, ...p.destinations].every(code => /^[A-Z]{3}$/.test(code))
      || !p.origins.some(o => p.destinations.some(d => o !== d))) {
    formError(new Error('Seleziona aeroporti di partenza e arrivo diversi.'));
    return;
  }
  if (!p.start || !p.end || p.end < p.start || p.end < iso(new Date())) {
    formError(new Error('Controlla le date di partenza.'));
    return;
  }
  if (p.roundtrip && (!Number.isInteger(p.min) || !Number.isInteger(p.max) || p.min < 1 || p.max > 90 || p.min > p.max)) {
    formError(new Error('Scegli un soggiorno da 1 a 90 notti.'));
    return;
  }
  externalSearchId = null;
  fillExternalSearch(p);
  $('externalSearch').scrollIntoView({ block: 'center' });
};

for (const id of ['externalDate', 'externalNights', 'externalBackFrom', 'externalBackTo']) {
  $(id).onchange = updateExternalLinks;
}
$('externalOrigin').onchange = () => {
  $('externalBackTo').value = $('externalOrigin').value;
  updateExternalLinks();
};
$('externalDestination').onchange = () => {
  $('externalBackFrom').value = $('externalDestination').value;
  updateExternalLinks();
};

let pollSeq = 0;
let activePollKey = null;
let lastStatus = null;
let lastInFlight = 0;
let lastSourceWait = 0;
let pollFailed = false;
let lastRender = '';
let lastRenderedView = '';
let lastRenderedRevision = -1;

function applyJobView(j, viewId, viewPage, viewDirect) {
  const viewKey = JSON.stringify([viewId, viewPage, viewDirect]);
  const rev = typeof j.revision === 'number' ? j.revision : j.done;
  if (viewKey === lastRenderedView && rev < lastRenderedRevision) {
    return false;
  }
  lastRenderedView = viewKey;
  lastRenderedRevision = rev;

  const inFlight = Number(j.in_flight || 0);
  const waitSec = Number(j.source_wait_seconds || 0);
  const inFlightNote = inFlight > 0 ? ` · ${inFlight} in volo` : '';
  const waitKind = j.source_wait_source === 'provider_retry_after' ? 'Retry-After fonte' : 'pausa interna';
  const statusLabel = j.status === 'running' && waitSec > 0
    ? 'Attesa della fonte · ripresa tra ' + duration(waitSec)
    : j.status === 'blocked' && waitSec > 0
      ? (states[j.status] || j.status) + ' · attesa ' + duration(waitSec) + ' (' + waitKind + ')'
      : states[j.status] || j.status;
  $('status').textContent =
    statusLabel +
    ' · ' +
    j.done +
    '/' +
    j.total_tasks +
    ' richieste · ' +
    j.cached +
    ' in cache · ' +
    j.total_results +
    ' offerte' +
    inFlightNote;

  const statusChanged = lastStatus !== null && lastStatus !== j.status;
  lastStatus = j.status;
  lastInFlight = inFlight;
  lastSourceWait = waitSec;
  pollFailed = false;

  $('bestPrice').textContent = j.best_price == null ? '—' : money(j.best_price);
  $('offerCount').textContent = j.total_results.toLocaleString('it-IT');
  const budget = j.parameters?.max_price;
  $('resultsFilter').textContent = budget == null
    ? 'In ordine di prezzo'
    : 'In ordine di prezzo · Budget massimo ' + money(budget);
  $('completion').textContent = Math.round((j.done / (j.total_tasks || 1)) * 100) + '%';
  $('eta').textContent =
    j.status === 'complete'
      ? 'Completata'
      : j.status === 'running'
        ? duration(j.eta_seconds)
        : inFlight > 0
          ? 'In chiusura'
          : waitSec > 0
            ? 'Attesa ' + duration(waitSec)
            : 'In pausa';
  $('error').textContent = j.error || (j.status === 'blocked' ? j.block_reason || '' : '');

  const hasBreakdown =
    j.verified_tasks != null ||
    j.superfluous_tasks != null ||
    j.deferred_tasks != null ||
    j.pending_tasks != null ||
    j.http_requests != null ||
    j.block_code != null ||
    waitSec > 0;
  if (hasBreakdown) {
    const verified = Number(j.verified_tasks ?? j.done ?? 0);
    const superfluous = Number(j.superfluous_tasks ?? 0);
    const deferred = Number(j.deferred_tasks ?? 0);
    const pending = Number(j.pending_tasks ?? Math.max(0, (j.total_tasks || 0) - (j.done || 0) - deferred));
    const httpRequests = Number(j.http_requests ?? 0);
    const cached = Number(j.cached ?? 0);
    const parts = [
      `Verificate: ${verified}`,
      `Superflue: ${superfluous}`,
      `Differite: ${deferred}`,
      `Pendenti: ${pending}`,
      `HTTP effettive (inclusi retry): ${httpRequests}`,
      `Cache: ${cached}`,
    ];
    if (j.block_code && (j.status === 'blocked' || waitSec > 0)) {
      parts.push(`Motivo: ${j.block_code}`);
    }
    if (waitSec > 0) {
      parts.push(
        j.source_wait_source === 'provider_retry_after'
          ? `Attesa comunicata dalla fonte (Retry-After): ${duration(waitSec)}`
          : `Pausa interna: ${duration(waitSec)}`
      );
    }
    if (j.partial_results && j.status !== 'complete') {
      parts.push('Risultati parziali salvati: Riprendi verifica solo le chiavi rimaste');
    }
    $('taskDetails').textContent = parts.join(' · ');
  } else {
    $('taskDetails').textContent = '';
  }

  $('coverage').textContent = j.partial_coverage
    ? j.partial_coverage_reason ||
      `Copertura parziale: escluse ${j.uncertain_excluded || 0} combinazioni con ordine temporale incerto.`
    : '';
  $('progress').max = j.total_tasks || 1;
  $('progress').value = j.done;
  $('cancel').disabled = j.status !== 'running';
  $('resume').disabled = ['running', 'complete'].includes(j.status);
  showExternalSearch(j);

  const renderKey = JSON.stringify([viewId, rev, j.done, j.status, viewPage, viewDirect, j.total_results]);
  if (renderKey !== lastRender) {
    lastRender = renderKey;
    const emptyMessage = j.status === 'running'
      ? 'Ricerca delle offerte in corso'
      : j.status === 'blocked'
        ? 'Avanzamento salvato. Scegli Riprendi per continuare dalle richieste rimanenti.'
        : budget == null
          ? 'Nessuna offerta trovata'
          : 'Nessuna offerta entro il budget';
    $('results').innerHTML = j.results.length
      ? j.results.map(card).join('')
      : `<div class="empty"><p>${emptyMessage}</p></div>`;
  }

  const pageSize = j.page_size ?? PAGE_SIZE;
  $('prev').disabled = viewPage <= 1;
  $('next').disabled = viewPage * pageSize >= j.total_results;
  $('pageText').textContent = j.total_results ? 'Pagina ' + viewPage + ' di ' + Math.ceil(j.total_results / pageSize) : '';
  $('pagination').hidden = j.total_results <= pageSize;

  if (statusChanged) {
    history();
  }
  return true;
}

async function poll(options = {}) {
  if (!job) return;
  const id = job;
  const requestedPage = page;
  const requestedDirect = $('direct').checked;
  const requestKey = JSON.stringify([id, requestedPage, requestedDirect]);

  if (options.fromTimer && activePollKey === requestKey) {
    return;
  }

  const seq = ++pollSeq;
  activePollKey = requestKey;
  try {
    const j = await api('searches/' + id + '?page=' + requestedPage + '&direct=' + requestedDirect);
    if (seq !== pollSeq || id !== job || requestedPage !== page || requestedDirect !== $('direct').checked) {
      return;
    }
    const maxPage = Math.max(1, Math.ceil(j.total_results / (j.page_size ?? PAGE_SIZE)));
    if (requestedPage > maxPage && j.results.length === 0) {
      page = maxPage;
      return poll();
    }
    applyJobView(j, id, requestedPage, requestedDirect);
  } catch (e) {
    if (seq !== pollSeq || id !== job) {
      return;
    }
    // Retry automatically on transient failures, but stop retrying if the job no longer exists (404).
    pollFailed = e?.status !== 404;
    err(e);
  } finally {
    if (seq === pollSeq) {
      activePollKey = null;
    }
  }
}

$('search').onclick = async () => {
  const frozen = params();
  try {
    $('search').disabled = true;
    $('searchLabel').textContent = 'Preparazione ricerca…';
    formError();
    $('error').textContent = '';
    await estimate(frozen);
    const j = await api('searches', frozen);
    job = j.id;
    externalSearchId = undefined;
    page = 1;
    lastStatus = null;
    lastInFlight = Number(j.in_flight || 0);
    lastRenderedView = '';
    lastRenderedRevision = -1;
    lastRender = '';
    localStorage.setItem('flight-job', job);
    if (!$('direct').checked) {
      applyJobView(j, j.id, 1, false);
    }
    await poll();
    await history();
    $('offerte').scrollIntoView({ block: 'start' });
  } catch (e) {
    formError(e);
  } finally {
    $('search').disabled = false;
    $('searchLabel').textContent = 'Trova voli';
  }
};

for (const action of ['cancel', 'resume']) {
  $(action).onclick = async () => {
    const targetJob = job;
    if (!targetJob) return;
    try {
      const updated = await api('searches/' + targetJob + '/' + action, {});
      if (targetJob !== job) {
        await history();
        return;
      }
      if (page === 1 && !$('direct').checked) {
        applyJobView(updated, targetJob, 1, false);
      } else {
        lastStatus = updated.status;
        lastInFlight = Number(updated.in_flight || 0);
      }
      await history();
      if (page !== 1 || $('direct').checked || updated.status === 'running' || (updated.in_flight || 0) > 0) {
        await poll();
      }
    } catch (e) {
      err(e);
    }
  };
}

$('prev').onclick = () => {
  if (page > 1) {
    page--;
    poll();
  }
};

$('next').onclick = () => {
  page++;
  poll();
};

$('direct').onchange = () => {
  page = 1;
  poll();
};

setInterval(() => {
  if (!document.hidden && job && (lastStatus === 'running' || lastInFlight > 0 || lastSourceWait > 0 || pollFailed)) {
    poll({ fromTimer: true });
  }
}, 1500);

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && job) {
    poll({ fromTimer: true });
  }
});

poll();

let historySeq = 0;

async function history() {
  const seq = ++historySeq;
  try {
    const rows = await api('searches');
    if (seq !== historySeq) return;
    $('history').replaceChildren(
      ...rows.map(j => {
        const b = document.createElement('button');
        b.className = 'text-btn';
        const priceNote = j.parameters.max_price == null ? '' : ' · Fino a ' + money(j.parameters.max_price);
        b.textContent =
          j.parameters.origins.join(', ') +
          ' → ' +
          j.parameters.destinations.join(', ') +
          ' · ' +
          date(j.parameters.start) +
          ' · ' +
          (states[j.status] || j.status) + priceNote;
        b.onclick = () => {
          job = j.id;
          externalSearchId = undefined;
          page = 1;
          lastStatus = null;
          lastInFlight = 0;
          lastRenderedView = '';
          lastRenderedRevision = -1;
          lastRender = '';
          localStorage.setItem('flight-job', job);
          const p = j.parameters;
          for (const k of ['origins', 'destinations']) {
            if (Array.isArray(p[k])) $(k).value = p[k].join(', ');
          }
          for (const k of ['start', 'end', 'min', 'max']) {
            if (p[k] != null) $(k).value = p[k];
          }
          for (const k of ['alternate', 'openjaw']) {
            if (p[k] != null) $(k).checked = Boolean(p[k]);
          }
          $('splitOnly').checked = Boolean(p.split_only);
          $('budget').value = p.max_price == null ? '' : String(p.max_price).replace('.', ',');
          formError();
          mode(p.roundtrip);
          syncPresets();
          airportMap?.clearAreas();
          poll();
        };
        return b;
      })
    );
  } catch (e) {
    if (seq === historySeq) err(e);
  }
}

history();

const airportAliases = {
  BRU: 'Bruxelles', BUD: 'Budapest', BVA: 'Parigi', CDG: 'Parigi', CPH: 'Copenaghen',
  FCO: 'Roma', LCY: 'Londra', LGW: 'Londra', LHR: 'Londra',
  LIS: 'Lisbona', LIN: 'Milano', LTN: 'Londra', MRS: 'Marsiglia', MUC: 'Monaco di Baviera',
  MXP: 'Milano', BGY: 'Milano Orio al Serio', NCE: 'Nizza', ORY: 'Parigi',
  CIA: 'Roma', STN: 'Londra', SEN: 'Londra', VIE: 'Vienna', WAW: 'Varsavia', ZRH: 'Zurigo',
  CGN: 'Colonia', DUB: 'Dublino', GVA: 'Ginevra', HEL: 'Helsinki', PRG: 'Praga', TIA: 'Tirana',
  ATH: 'Atene', FLR: 'Firenze', JFK: 'Nuova York', EWR: 'New York', BCN: 'Barcellona',
};

const searchable = value => String(value ?? '').normalize('NFD')
  .replace(/\p{M}/gu, '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

function airportMatches(query, excluded) {
  const key = searchable(query);
  if (!key) return [];
  const words = key.split(' ');
  return airportIndex
    .filter(({ airport }) => !excluded.has(airport.iata))
    .map(entry => {
      const { code, city, alias, name, terms, airport } = entry;
      let rank = -1;
      if (code === key) rank = 0;
      else if (city === key || alias === key) rank = 1;
      else if (code.startsWith(key)) rank = 2;
      else if (city.startsWith(key) || alias.startsWith(key)) rank = 3;
      else if (name.startsWith(key)) rank = 4;
      else if (words.every(word => terms.some(term => term.startsWith(word)))) rank = 5;
      return { airport, rank };
    })
    .filter(entry => entry.rank >= 0)
    .sort((a, b) => a.rank - b.rank)
    .slice(0, 7)
    .map(({ airport }) => airport);
}

function bindAirportField(id) {
  const input = $(id);
  const list = $(id + 'Suggestions');
  let matches = [];
  let active = -1;

  function token() {
    const caret = input.selectionStart ?? input.value.length;
    const start = caret === 0 ? 0 : input.value.lastIndexOf(',', caret - 1) + 1;
    const comma = input.value.indexOf(',', caret);
    const end = comma === -1 ? input.value.length : comma;
    return { start, end };
  }

  function close() {
    matches = [];
    active = -1;
    list.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }

  function choose(airport) {
    const { start, end } = token();
    const prefix = input.value.slice(0, start);
    const suffix = input.value.slice(end);
    $(id).value = [...new Set((prefix + airport.iata + suffix).split(',')
      .map(value => value.trim()).filter(Boolean))].join(', ');
    close();
    airportMap?.refreshRoutes();
  }

  function highlight(index) {
    active = index;
    [...list.children].forEach((choice, i) => choice.setAttribute('aria-selected', i === active));
    const choice = list.children[active];
    input.setAttribute('aria-activedescendant', choice.id);
    choice.scrollIntoView({ block: 'nearest' });
  }

  function show() {
    const { start, end } = token();
    const others = (input.value.slice(0, start) + ',' + input.value.slice(end)).split(',');
    matches = airportMatches(input.value.slice(start, end), new Set(others.map(code => code.trim().toUpperCase())));
    if (!matches.length) return close();

    active = -1;
    input.removeAttribute('aria-activedescendant');
    list.replaceChildren(...matches.map((airport, index) => {
      const option = document.createElement('li');
      option.id = id + '-option-' + index;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', 'false');
      option.innerHTML = `<span class="airport-code">${esc(airport.iata)}</span>
        <span class="airport-description"><strong>${esc(airport.city || airport.name)}</strong><small>${esc(airport.name)}</small></span>`;
      option.onmousedown = e => e.preventDefault();
      option.onclick = () => choose(airport);
      return option;
    }));
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  input.oninput = () => {
    airportMap?.refreshRoutes();
    show();
  };
  input.onfocus = () => {
    // Selecting existing codes on focus makes typing a replacement immediate.
    input.select();
  };
  input.onblur = close;
  input.onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!matches.length) show();
      if (!matches.length) return;
      e.preventDefault();
      const direction = e.key === 'ArrowDown' ? 1 : -1;
      highlight(active === -1 && direction === -1 ? matches.length - 1 : (active + direction + matches.length) % matches.length);
    } else if (e.key === 'Enter' && matches.length) {
      e.preventDefault();
      choose(matches[Math.max(0, active)]);
    } else if (e.key === 'Escape' || e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End') {
      close();
    }
  };

  return { close, show };
}

const airportFields = Object.fromEntries(ROUTE_FIELDS.map(id => [id, bindAirportField(id)]));

if (window.L) {
  airportMap = createAirportMap({
    airports: airportByCode,
    getCodes: routeCodes,
    setCodes(id, codes) {
      $(id).value = codes.join(', ');
      airportFields[id].close();
    },
  });
} else {
  $('map').textContent = 'Mappa non disponibile';
}

api('airports')
  .then(rows => {
    for (const airport of rows) airportByCode.set(airport.iata, airport);
    airportIndex = rows.map(airport => {
      const city = searchable(airport.city);
      const alias = searchable(airportAliases[airport.iata]);
      const name = searchable(airport.name);
      return { airport, code: airport.iata.toLowerCase(), city, alias, name, terms: `${city} ${alias} ${name}`.split(' ') };
    });
    $('catalog').textContent = rows.length.toLocaleString('it-IT') + ' aeroporti nel catalogo OurAirports';
    if (airportFields[document.activeElement?.id]) {
      airportFields[document.activeElement.id].show();
    }
    airportMap?.refreshRoutes();
  })
  .catch(() => {
    $('catalog').textContent = 'Catalogo non disponibile. Puoi inserire i codici IATA nei campi di ricerca.';
  });
