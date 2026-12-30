const $ = id => document.getElementById(id);

const ROUTE_FIELDS = ['origins', 'destinations'];
const PAGE_SIZE = 5;
const ESTIMATE_IDLE = 'Stima di richieste e tempi';
const airportByCode = new Map();
const placeByName = new Map();
const placeIndex = [];
const number = new Intl.NumberFormat('it-IT');
const price = new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' });
const calendarDay = new Intl.DateTimeFormat('it-IT', { day: 'numeric', month: 'short', timeZone: 'UTC' });
const calendarYear = new Intl.DateTimeFormat('it-IT', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const localTime = new Intl.DateTimeFormat('it-IT', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
let airportIndex = [];
let airportMap;
let job = storedJob();
let restoreCriteria = Boolean(job);
let page = 1;
let roundtrip = true;
let estimateSeq = 0;
let estimateController;
let estimatedTrip = '';
let dateWindow = 7;
const controller = () => window.AbortController ? new window.AbortController() : null;
const reduceMotion = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
const animate = (element, frames, options) => {
  if (!reduceMotion()) element?.animate?.(frames, options);
};

const states = {
  running: 'Ricerca in corso',
  complete: 'Ricerca completata',
  blocked: 'Fonte temporaneamente non disponibile',
  cancelled: 'Ricerca fermata',
  interrupted: 'Ricerca da riprendere',
};

const money = n => price.format(n);

const esc = s =>
  String(s ?? '').replace(
    /[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])
  );

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const iso = d => d.toLocaleDateString('sv-SE');
function isValidIsoDate(value) {
  if (typeof value !== 'string' || !ISO_DATE.test(value)) return false;
  const parsed = new Date(value + 'T12:00:00Z');
  return !Number.isNaN(+parsed) && parsed.toISOString().slice(0, 10) === value;
}
function date(value, withYear = false) {
  const day = value && new Date(value + 'T12:00:00Z');
  return day && !Number.isNaN(+day) ? (withYear ? calendarYear : calendarDay).format(day) : '';
}
function dateRange(start, end) {
  const crossesYear = Boolean(end && start?.slice(0, 4) !== end.slice(0, 4));
  const year = String(new Date().getFullYear());
  const from = date(start, crossesYear || start?.slice(0, 4) !== year);
  return end && end !== start ? `${from} – ${date(end, crossesYear || end.slice(0, 4) !== year)}` : from;
}

function addDays(day, offset) {
  const value = new Date(day + 'T12:00:00');
  value.setDate(value.getDate() + offset);
  return iso(value);
}

const duration = s =>
  s == null ? 'In calcolo' : s < 60 ? Math.ceil(s) + ' s' : s < 3600 ? Math.ceil(s / 60) + ' min' : (s / 3600).toFixed(1) + ' h';

const today = iso(new Date());
$('start').value = $('start').min = $('end').min = today;
$('end').value = addDays(today, 6);

function storedJob() {
  try {
    return localStorage.getItem('flight-job') || null;
  } catch {
    return null;
  }
}

function storeJob(id) {
  try {
    localStorage.setItem('flight-job', id || '');
  } catch {
    // The current search is still usable when browser storage is disabled.
  }
}

function setText(id, value) {
  const element = $(id);
  if (element.textContent !== value) element.textContent = value;
}

async function api(path, data, { control = controller(), timeout = 12000, requestId } = {}) {
  const options = {};
  if (data !== undefined) {
    options.method = 'POST';
    options.headers = { 'Content-Type': 'application/json' };
    if (requestId) options.headers['Idempotency-Key'] = requestId;
    options.body = JSON.stringify(data);
  }
  if (path !== 'airports') options.cache = 'no-store';
  let timedOut = false;
  const timer = control && setTimeout(() => {
    timedOut = true;
    control.abort();
  }, timeout);
  if (control) options.signal = control.signal;
  try {
    const response = await fetch('/api/' + path, options);
    let body;
    try {
      body = await response.json();
    } catch (error) {
      if (control?.signal.aborted) throw error;
    }
    if (!response.ok) {
      const error = new Error(typeof body?.detail === 'string' ? body.detail : 'Il server ha restituito un errore.');
      error.status = response.status;
      throw error;
    }
    if (body == null) throw new Error('Risposta del server non leggibile.');
    return body;
  } catch (error) {
    if (timedOut) throw new Error('Il server impiega troppo tempo a rispondere.');
    if (error.name === 'TypeError') throw new Error('Connessione al server interrotta.');
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function err(e) {
  $('error').textContent = e?.message || String(e || '');
}

function formError(e) {
  setText('formError', e?.message || '');
}

function resolveRoute(value) {
  const codes = new Set();
  const labels = [];
  let hasPlace = false;
  for (const token of value.split(',')) {
    const code = token.trim().toUpperCase();
    if (!code) continue;
    const place = airportByCode.has(code) ? null : placeByName.get(searchable(token));
    const members = place?.codes || [code];
    if (members.every(iata => codes.has(iata))) continue;
    if (place) hasPlace = true;
    labels.push(place?.label || code);
    for (const iata of members) codes.add(iata);
  }
  return { codes: [...codes], label: hasPlace ? labels.join(', ') : '' };
}

function routeCodes(id) {
  return resolveRoute($(id).value).codes;
}

function params() {
  const routes = {};
  const labels = {};
  for (const id of ROUTE_FIELDS) {
    const { codes, label } = resolveRoute($(id).value);
    routes[id] = codes;
    if (label) labels[id] = label;
  }
  if (Object.keys(labels).length) routes.route_labels = labels;
  return {
    ...routes,
    start: $('start').value,
    end: $('end').value,
    min: roundtrip ? +$('min').value : null,
    max: roundtrip ? +$('max').value : null,
    roundtrip,
    alternate: roundtrip ? $('alternate').checked : false,
    openjaw: roundtrip ? $('openjaw').checked : false,
    split_only: roundtrip ? $('splitOnly').checked : false,
    refresh_prices: !$('useCache').checked,
    max_price: $('budget').value.trim().replace(',', '.') || null,
  };
}

function mode(value) {
  roundtrip = Boolean(value);
  $('round').classList.toggle('active', roundtrip);
  $('one').classList.toggle('active', !roundtrip);
  $('round').setAttribute('aria-pressed', roundtrip);
  $('one').setAttribute('aria-pressed', !roundtrip);
  $('stay').hidden = $('tripOptions').hidden = $('fastMode').hidden = $('options').hidden = !roundtrip;
}

for (const [id, value] of [['round', true], ['one', false]]) {
  $(id).onclick = () => {
    if (roundtrip === value) return;
    mode(value);
    criteriaChanged();
  };
}

function clearFieldError() {
  for (const id of [...ROUTE_FIELDS, 'start', 'end', 'min', 'max', 'budget']) {
    $(id).removeAttribute('aria-invalid');
    $(id).removeAttribute('aria-errormessage');
  }
  formError();
}

function criteriaChanged() {
  restoreCriteria = false;
  estimateSeq++;
  estimatedTrip = '';
  estimateController?.abort();
  $('estimateText').textContent = ESTIMATE_IDLE;
  $('estimateText').hidden = $('useFast').hidden = true;
  clearFieldError();
}

function invalidField(id, message) {
  $(id).setAttribute('aria-invalid', 'true');
  $(id).setAttribute('aria-errormessage', 'formError');
  formError(new Error(message));
  $(id).focus();
  return false;
}

function validateTrip(p) {
  for (const [id, label] of [['origins', 'partenza'], ['destinations', 'destinazione']]) {
    if (!p[id].length || p[id].some(code => !/^[A-Z]{3}$/.test(code))) {
      return invalidField(id, `Per la ${label} scegli una città o un Paese dai suggerimenti, oppure inserisci un codice IATA.`);
    }
  }
  if (!p.origins.some(o => p.destinations.some(d => o !== d))) {
    return invalidField('destinations', 'Scegli aeroporti di partenza e destinazione diversi.');
  }
  const currentDay = iso(new Date());
  if (!isValidIsoDate(p.start) || p.start < currentDay) return invalidField('start', 'Scegli una data di partenza da oggi in poi.');
  if (!isValidIsoDate(p.end) || p.end < p.start) return invalidField('end', 'Scegli una data finale uguale o successiva alla partenza e a oggi.');
  if (Date.parse(p.end) - Date.parse(p.start) >= 366 * 86400000) {
    return invalidField('end', 'Riduci la finestra a un massimo di 366 giorni.');
  }
  if (p.roundtrip) {
    for (const id of ['min', 'max']) {
      if (!Number.isInteger(p[id]) || p[id] < 1 || p[id] > 90) return invalidField(id, 'Scegli un soggiorno da 1 a 90 notti.');
    }
    if (p.min > p.max) return invalidField('max', 'Il massimo di notti deve essere almeno pari al minimo.');
  }
  if (p.max_price != null && (!/^(?:\d+(?:\.\d{1,2})?|\.\d{1,2})$/.test(p.max_price)
      || !Number.isFinite(Number(p.max_price)) || Number(p.max_price) <= 0 || Number(p.max_price) > 1000000)) {
    return invalidField('budget', 'Inserisci un budget in euro maggiore di zero (massimo 1.000.000 €) con al massimo due decimali.');
  }
  return true;
}

$('swap').onclick = () => {
  const a = $('origins').value;
  $('origins').value = $('destinations').value;
  $('destinations').value = a;
  ROUTE_FIELDS.forEach(updateRoutePreview);
  criteriaChanged();
  airportMap?.swapAreas();
  animate($('swap').querySelector?.('svg'), [{ transform: 'rotate(0)' }, { transform: 'rotate(180deg)' }],
    { duration: 300, easing: 'cubic-bezier(.2,.8,.25,1)' });
  for (const id of ROUTE_FIELDS) {
    const offset = id === 'origins' ? 14 : -14;
    animate($(id), [{ transform: `translateX(${offset}px)`, opacity: .35 }, { transform: 'none', opacity: 1 }],
      { duration: 220, easing: 'ease-out' });
  }
};

function syncPresets() {
  const currentDay = iso(new Date());
  $('start').min = currentDay;
  $('end').min = $('start').value >= currentDay ? $('start').value : currentDay;
  const days = (Date.parse($('end').value) - Date.parse($('start').value)) / 86400000 + 1;
  dateWindow = 0;
  for (const button of document.querySelectorAll('[data-days]')) {
    const active = Number(button.dataset.days) === days;
    if (active) dateWindow = days;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active);
  }
}

$('start').onchange = () => {
  const start = $('start').value;
  if (start && dateWindow) $('end').value = addDays(start, dateWindow - 1);
  else if (start && $('end').value < start) $('end').value = start;
  syncPresets();
  criteriaChanged();
};
$('end').onchange = () => {
  syncPresets();
  criteriaChanged();
};

for (const id of ['start', 'end', 'min', 'max', 'budget']) $(id).oninput = criteriaChanged;

for (const b of document.querySelectorAll('[data-days]')) {
  b.onclick = () => {
    const start = $('start').value;
    if (!start) return invalidField('start', 'Scegli la prima data di partenza.');
    $('end').value = addDays(start, Number(b.dataset.days) - 1);
    syncPresets();
    refreshEstimateAfterChange();
  };
}

async function estimate(payload, quiet = false) {
  const seq = ++estimateSeq;
  estimatedTrip = JSON.stringify(payload);
  estimateController?.abort();
  estimateController = controller();
  $('useFast').hidden = true;
  $('estimateText').hidden = false;
  $('estimateText').textContent = 'Calcolo della stima…';
  try {
    const e = await api('estimate', payload, { control: estimateController, timeout: 6000 });
    if (seq !== estimateSeq) return;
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
    const netTasks = e.network_tasks ?? Math.max(0, e.tasks - e.cached);
    const batchHint =
      e.network_requests != null && e.network_requests < netTasks
        ? number.format(e.network_requests) +
          (e.network_requests === 1 ? ' chiamata raggruppata · ' : ' chiamate raggruppate · ')
        : '';
    $('useFast').hidden = !fastHint || !payload.roundtrip;
    $('estimateText').textContent =
      number.format(e.tasks) +
      ' richieste · ' +
      batchHint +
      (payload.refresh_prices ? 'nuova verifica' : number.format(e.cached) + ' in cache') +
      ' · minimo ' +
      duration(e.minimum_seconds) +
      ' (limite interno) + risposta della fonte' +
      fastHint +
      pauseHint;
  } catch (error) {
    if (seq === estimateSeq) {
      estimatedTrip = '';
      $('estimateText').textContent = ESTIMATE_IDLE;
      $('estimateText').hidden = true;
    }
    if (!quiet && seq === estimateSeq) formError(error);
  }
}

function refreshEstimateAfterChange() {
  const usedEstimate = $('estimateText').textContent !== ESTIMATE_IDLE;
  criteriaChanged();
  if (!usedEstimate) return;
  const p = params();
  if (validateTrip(p)) return estimate(p);
}

$('estimate').onclick = () => {
  clearFieldError();
  const p = params();
  if (validateTrip(p)) return estimate(p);
};

$('useFast').onclick = () => {
  $('splitOnly').checked = true;
  $('useFast').hidden = true;
  $('search').focus({ preventScroll: true });
  return refreshEstimateAfterChange();
};

for (const id of ['splitOnly', 'alternate', 'openjaw', 'useCache']) {
  $(id).onchange = refreshEstimateAfterChange;
}

const icon = name => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const partsOf = offer => offer.kind === 'split' ? offer.parts : [offer];
const clockTime = value => Array.isArray(value) ? value.slice(0, 2).map(n => String(n).padStart(2, '0')).join(':') : '';
const segmentDay = value => Array.isArray(value) ? value.map(n => String(n).padStart(2, '0')).join('-') : value;

function offerKey(offer) {
  return JSON.stringify([offer.kind, offer.date, offer.return_date, partsOf(offer).map(part => [
    part.origin, part.destination, part.segments?.map(({ from_airport, to_airport, departure, arrival }) => [
      from_airport?.code, to_airport?.code, departure, arrival,
    ]),
  ])]);
}

function formatMinutes(minutes) {
  if (!(minutes > 0)) return '';
  return [minutes >= 60 ? Math.floor(minutes / 60) + ' h' : '', minutes % 60 ? minutes % 60 + ' min' : '']
    .filter(Boolean).join(' ');
}

function renderLeg(leg, label) {
  const first = leg.segments?.[0];
  const last = leg.segments?.at(-1);
  const departure = clockTime(first?.departure?.time);
  const arrival = clockTime(last?.arrival?.time);
  const arrivalDay = segmentDay(last?.arrival?.date);
  const arrivalDate = arrivalDay && arrivalDay !== leg.date ? ' · ' + date(arrivalDay) : '';
  const stops = leg.stops ?? (leg.segments?.length ? leg.segments.length - 1 : null);
  const description = stops === 0 ? '<span class="leg-direct">Diretto</span>'
    : stops === 1 ? '1 scalo' : stops == null ? '' : esc(stops + ' scali');
  const minutes = leg.duration_minutes ?? (leg.segments?.length === 1 ? first.duration : 0);
  const travelTime = formatMinutes(minutes);
  const summaryParts = [label ? esc(label) : '', description, travelTime ? esc(travelTime) : ''].filter(Boolean);
  return `<div class="offer-leg">
    <div class="leg-point"><strong>${esc(departure || leg.origin)}</strong><small>${departure ? esc(leg.origin) : ''}</small></div>
    <div class="leg-mid">${summaryParts.join(' · ')}${icon('arrow')}</div>
    <div class="leg-point"><strong>${esc(arrival || leg.destination)}</strong><small>${arrival ? esc(leg.destination + arrivalDate) : ''}</small></div>
  </div>`;
}

function segmentPlace(airport) {
  if (!airport) return '';
  if (airport.name && airport.code && airport.name !== airport.code) return `${airport.name} (${airport.code})`;
  return airport.name || airport.code || '';
}

function renderSegment(segment) {
  const from = segmentPlace(segment.from_airport);
  const to = segmentPlace(segment.to_airport);
  const depart = segment.departure;
  const arrive = segment.arrival;
  const dur = formatMinutes(segment.duration);
  return `<li>${esc([from, clockTime(depart?.time), date(segmentDay(depart?.date))].filter(Boolean).join(' '))}
    → ${esc([to, clockTime(arrive?.time), date(segmentDay(arrive?.date))].filter(Boolean).join(' '))}${dur ? ` <span class="seg-dur">(${esc(dur)})</span>` : ''}</li>`;
}

function card(offer, cheapest = false) {
  const split = offer.kind === 'split';
  const rt = offer.kind === 'roundtrip';
  const label = split ? 'Due biglietti separati' : rt ? 'A/R · ritorno da scegliere' : 'Solo andata';
  const parts = partsOf(offer);
  const directions = ['Andata', 'Ritorno'];
  const directionFor = i => directions[i] || `Tratta ${i + 1}`;
  const links = parts.map((part, i) => {
    if (!/^https:\/\/www\.google\.com\/travel\/flights(?:[/?#]|$)/i.test(part.url)) return '';
    const text = split ? 'Apri ' + directionFor(i).toLowerCase() : 'Apri Google Flights';
    return `<a href="${esc(part.url)}" data-leg="${i}" target="_blank" rel="noopener noreferrer">${text} ${icon('external')}</a>`;
  }).join('');
  const recordedAt = new Date(offer.found_at);
  const help = rt ? 'Il prezzo include il ritorno, da scegliere su Google Flights.' : split
    ? 'Servono due acquisti. Verifica entrambi i voli prima di comprare.' : '';
  const hasTwoParts = split && parts.length >= 2;
  const transfer = hasTwoParts && (parts[0].destination !== parts[1].origin || parts[0].origin !== parts[1].destination);
  const legs = parts.map((part, i) => {
    const heading = split
      ? `<strong>${esc(directionFor(i))} · ${money(part.price)} · ${esc(part.airlines?.join(', '))}</strong>`
      : '';
    return `<div>${heading}${part.segments?.length ? `<ul>${part.segments.map(renderSegment).join('')}</ul>` : '<p>Orari non disponibili.</p>'}</div>`;
  }).join('');
  const details = `<details class="offer-details">
    <summary>Dettagli del volo</summary>
    ${help ? `<p>${help}</p>` : ''}
    ${legs}
  </details>`;
  return `<article class="offer${split ? ' offer-split' : ''}${cheapest ? ' cheapest' : ''}" data-offer-key="${esc(offerKey(offer))}">
    <div class="offer-main">
      <div>
        <div class="offer-context">${cheapest ? `<span class="best-badge">${icon('check')}Prezzo più basso</span>` : ''}<span class="badge">${label}</span></div>
        <p class="offer-dates">${esc(dateRange(offer.date, offer.return_date))}</p>
        <p class="offer-airlines">${esc((offer.airlines ?? []).join(', ') || 'Compagnia da verificare')}</p>
        ${transfer ? '<small class="transfer">Aeroporti diversi · trasferimenti a tuo carico</small>' : ''}
      </div>
      <div class="offer-legs">${parts.map((part, i) => renderLeg(part, split ? directionFor(i) : '')).join('')}</div>
      ${details}
    </div>
    <div class="offer-buy">
      <div class="price">${rt ? '<span class="from">da</span> ' : ''}${money(offer.price)}<small>Totale per 1 adulto</small>
        ${hasTwoParts ? `<small class="breakdown">${money(parts[0].price)} + ${money(parts[1].price)}</small>` : ''}
        ${!offer.found_at || Number.isNaN(+recordedAt) ? '' : `<small>Rilevato il ${esc(localTime.format(recordedAt))}</small>`}
      </div>
      ${links ? `<div class="links">${links}</div>` : ''}
    </div>
  </article>`;
}

function emptyResults(title, description, edit = false) {
  return `<div class="empty">
    <span class="empty-icon">${icon('plane')}</span>
    <h3>${esc(title)}</h3>
    <p>${esc(description)}</p>
    ${edit ? '<a href="#ricerca" class="text-btn">Modifica ricerca</a>' : ''}
  </div>`;
}

let pollSeq = 0;
let activePollKey = null;
let lastStatus = null;
let savedParameters = null;
let lastInFlight = 0;
let lastSourceWait = 0;
let pollFailed = false;
let lastRender = '';
let lastRenderedView = '';
let lastRenderedRevision = -1;
let lastOffersRevision = null;
let lastRows = [];
let pollController;
let liveTimer;
let lastRetryWait = 0;
let pollFailures = 0;
let nextRetry = 0;
let lastBest;
let reuseCheckedFor = null;
let reuseCount = 0;
let pendingPageFocus = null;
const pendingActions = new Set();

function stopPoll() {
  pollSeq++;
  pollController?.abort();
  if (liveTimer) clearTimeout(liveTimer);
  liveTimer = null;
  activePollKey = null;
  $('results').removeAttribute('aria-busy');
}

function selectJob(id) {
  stopPoll();
  job = id;
  storeJob(id);
  page = 1;
  lastStatus = null;
  savedParameters = null;
  lastInFlight = 0;
  lastSourceWait = 0;
  lastRetryWait = pollFailures = nextRetry = 0;
  lastBest = lastOffersRevision = null;
  lastRows = [];
  reuseCheckedFor = null;
  reuseCount = 0;
  $('reusePrompt').hidden = true;
  pollFailed = false;
  lastRender = lastRenderedView = '';
  lastRenderedRevision = -1;
  $('searchProgress').hidden = $('resultsToolbar').hidden = $('resultsTrip').hidden = $('pagination').hidden = true;
  $('expandBudget').checked = false;
  $('editTrip').hidden = true;
  $('sourceLabel').hidden = false;
  $('resultsLink').removeAttribute('data-state');
  err();
  setText('coverage', '');
  setText('connection', '');
}

function syncActions(status) {
  const pending = pendingActions.has(job);
  $('cancel').hidden = status !== 'running';
  $('resume').hidden = !status || status === 'running' || status === 'complete';
  $('cancel').disabled = $('cancel').hidden || pending;
  $('resume').disabled = $('resume').hidden || pending;
  $('reusePrompt').hidden = status !== 'running' || !reuseCount;
  $('use-cache').disabled = pending;
  $('refreshPrices').hidden = !savedParameters || !status || status === 'running' || lastInFlight > 0;
  $('refreshPrices').disabled = $('refreshPrices').hidden || pending || $('search').disabled || lastSourceWait > 0;
}

async function checkReusable(j) {
  if (!j.parameters?.refresh_prices || j.status !== 'running' || j.id !== job ||
      reuseCheckedFor === job || j.total_tasks <= j.done + lastInFlight) return;
  reuseCheckedFor = j.id;
  try {
    const data = await api('searches/' + encodeURIComponent(j.id) + '/reusable');
    if (job !== j.id || !data.count || lastStatus !== 'running') return;
    reuseCount = data.count;
    const hits = data.count === 1 ? 'una verifica' : number.format(data.count) + ' verifiche';
    setText('reuseHint', 'Puoi risparmiare fino a ' + hits + ' usando le risposte delle ultime 6 ore.');
    syncActions(lastStatus);
  } catch {
    // The optional shortcut must never interfere with a live search.
  }
}

function priceComparison(j) {
  if (j.status !== 'complete' || !j.parameters?.previous_search_id) return '';
  if (j.previous_best_price == null) return j.best_price == null ? '' : 'Prima nessuna offerta';
  if (j.best_price == null) return 'Prima ' + money(j.previous_best_price);
  const delta = Math.round((j.best_price - j.previous_best_price) * 100) / 100;
  if (!delta) return 'Minimo invariato';
  return (delta > 0 ? '+' : '−') + money(Math.abs(delta)) + ' rispetto a prima';
}

function priceTrend(j) {
  if (j.status !== 'complete' || !j.parameters?.previous_search_id) return '';
  if (j.previous_best_price == null) return j.best_price == null ? '' : 'down';
  if (j.best_price == null) return 'up';
  const delta = Math.round((j.best_price - j.previous_best_price) * 100) / 100;
  return !delta ? 'same' : delta > 0 ? 'up' : 'down';
}

function updateResults(j, viewKey, viewDirect) {
  // Progress-only revisions leave expanded cards, links and focus untouched.
  const renderKey = JSON.stringify([viewKey, j.offers_revision ?? j.results,
    j.results.length ? null : [j.status, j.unpriced_tasks, Boolean(lastRetryWait || lastSourceWait)]]);
  if (renderKey === lastRender) return;
  lastRender = renderKey;
  const list = $('results');
  if (!j.results.length) {
    if (j.status === 'running') {
      list.innerHTML = lastRetryWait || lastSourceWait
        ? emptyResults('In attesa di Google Flights', 'La ricerca ripartirà automaticamente. Le verifiche concluse sono salvate.')
        : `<div class="finding">
            <div class="flight-path" aria-hidden="true">${icon('plane')}</div>
            <h3>Ricerca in corso</h3>
            <p>Le prime offerte appariranno qui, in ordine di prezzo.</p>
          </div>`;
    } else if (j.status !== 'complete') {
      list.innerHTML = emptyResults('Avanzamento salvato', 'Scegli Riprendi per verificare le richieste rimanenti.');
    } else if (viewDirect) {
      list.innerHTML = emptyResults('Nessun volo diretto verificato', 'Disattiva il filtro per vedere tutte le offerte disponibili.');
    } else if (j.parameters?.max_price != null && !j.expand_budget) {
      list.innerHTML = emptyResults('Nessuna offerta entro il budget', 'Seleziona “Includi oltre il budget” per vedere gli altri prezzi.', true);
    } else if (j.unpriced_tasks) {
      list.innerHTML = emptyResults('Prezzi non disponibili', 'La fonte ha indicato voli senza prezzo. Riprova ad aggiornare i prezzi più tardi.');
    } else {
      list.innerHTML = emptyResults('Nessuna offerta trovata', 'Prova a cambiare le date o aggiungi altri aeroporti.', true);
    }
    return;
  }

  const cards = new Map([...list.querySelectorAll('.offer')].map(node => [node.dataset.offerKey, node]));
  const active = document.activeElement;
  const focusedKey = active?.closest('.offer')?.dataset.offerKey;
  const nodes = j.results.map((offer, i) => {
    const key = offerKey(offer);
    const old = cards.get(key);
    const html = card(offer, i === 0 && (j.page ?? 1) === 1 && j.total_results > 1);
    if (old?.markup === html) return old;
    const template = document.createElement('template');
    template.innerHTML = html;
    const node = template.content?.firstElementChild;
    if (!node) return null;
    node.markup = html;
    window.attachOfferBookmark?.(node, offer);
    if (old?.querySelector('details')?.open) {
      const details = node.querySelector('details');
      if (details) details.open = true;
    }
    if (!old) node.style.setProperty('--delay', (cards.size ? 0 : i * 32) + 'ms');
    else node.classList.add('retained');
    return node;
  });
  if (nodes.some(node => !node)) {
    const isFirstPage = (j.page ?? 1) === 1;
    list.innerHTML = j.results.map((offer, i) => card(offer, i === 0 && isFirstPage && j.total_results > 1)).join('');
    return;
  }
  for (const child of [...list.children]) {
    if (!nodes.includes(child)) child.remove();
  }
  nodes.forEach((node, i) => {
    if (node !== list.children[i]) list.insertBefore(node, list.children[i] || null);
  });
  if (focusedKey && document.activeElement !== active) {
    const control = active.matches?.('summary') ? 'summary'
      : active.dataset?.leg != null ? `a[data-leg="${active.dataset.leg}"]` : null;
    const target = control && nodes.find(node => node.dataset.offerKey === focusedKey)?.querySelector(control);
    (target || $('results-title')).focus({ preventScroll: true });
  }
}

function applyJobView(j, viewId, viewPage, viewDirect, expandBudget = false) {
  const viewKey = JSON.stringify([viewId, viewPage, viewDirect, expandBudget]);
  const rev = typeof j.revision === 'number' ? j.revision : j.done;
  if (rev < lastRenderedRevision) {
    return false;
  }
  if (j.results === null && viewKey === lastRenderedView && lastOffersRevision === j.offers_revision) {
    j = { ...j, results: lastRows };
  }
  if (!Array.isArray(j.results)) throw new Error('Risposta del server incompleta.');
  lastRenderedView = viewKey;
  lastRenderedRevision = rev;
  lastOffersRevision = j.offers_revision ?? null;
  lastRows = j.results;

  const inFlight = Number(j.in_flight || 0);
  const waitSec = Number(j.source_wait_seconds || 0);
  const retrySec = Math.ceil(j.callback_wait_seconds || 0);
  const inFlightNote = inFlight > 0 ? ` · ${inFlight} in volo` : '';
  const waitKind = j.source_wait_source === 'provider_retry_after' ? 'Retry-After fonte' : 'pausa interna';
  const deferredOnly = j.status === 'blocked' && j.block_code === 'deferred_keys_remaining';
  const verifying = j.block_code === 'traffic_verification' && (j.status === 'blocked' || j.status === 'running');
  setText('resume', verifying && waitSec > 0 ? 'Riprendi dopo la pausa' : 'Riprendi');
  let statusLabel = deferredOnly ? 'Risultati parziali' : states[j.status] || j.status;
  if (j.status === 'running' && retrySec > waitSec) {
    statusLabel = 'Errore temporaneo di Google Flights · ripresa automatica tra ' + duration(retrySec);
  } else if (j.status === 'running' && waitSec > 0) {
    statusLabel = verifying ? 'Verifica di Google Flights · ripresa automatica tra ' + duration(waitSec)
      : 'Attesa della fonte · ripresa tra ' + duration(waitSec);
  } else if (j.status === 'blocked' && waitSec > 0) {
    statusLabel += ' · attesa ' + duration(waitSec) + ' (' + waitKind + ')';
  }
  const cacheNote = j.cached ? ` · ${number.format(j.cached)} da cache` : '';
  setText('status', `${statusLabel} · ${number.format(j.done)}/${number.format(j.total_tasks)} richieste${inFlightNote}${cacheNote}`);

  const statusChanged = lastStatus !== null && lastStatus !== j.status;
  lastStatus = j.status;
  lastInFlight = inFlight;
  lastSourceWait = waitSec;
  lastRetryWait = retrySec;
  pollFailed = false;
  pollFailures = nextRetry = 0;
  setText('connection', j.worker_recovering ? 'Il servizio si sta riavviando. Avanzamento salvato.' : '');

  $('searchProgress').hidden = $('resultsToolbar').hidden = false;
  $('searchProgress').dataset.state = j.status;
  $('resultsLink').dataset.state = j.status;
  $('sourceLabel').hidden = true;
  $('editTrip').hidden = false;
  $('expandBudgetLabel').hidden = j.parameters?.max_price == null;
  setText('priceLabel', j.status === 'complete' ? 'Miglior prezzo' : 'Miglior prezzo finora');
  if (j.best_price != null && (lastBest == null || j.best_price < lastBest)) {
    animate($('bestPrice'), [{ opacity: .35, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }],
      { duration: 300, easing: 'ease-out' });
  }
  lastBest = j.best_price;
  setText('bestPrice', j.best_price == null ? '—' : money(j.best_price));
  setText('priceChange', priceComparison(j));
  const trend = priceTrend(j);
  if (trend) $('priceChange').dataset.trend = trend;
  else delete $('priceChange').dataset.trend;
  setText('offerCount', number.format(j.total_results));
  const p = j.parameters;
  savedParameters = p;
  $('resultsTrip').hidden = !p?.origins?.length || !p?.destinations?.length;
  if (!$('resultsTrip').hidden) {
    setText('resultsTrip', [routeSummary(p), dateRange(p.start, p.end)].filter(Boolean).join(' · '));
  }
  const budget = j.parameters?.max_price;
  setText('resultsFilter', budget == null
    ? 'In ordine di prezzo'
    : 'In ordine di prezzo · ' + (expandBudget ? 'Budget disattivato' : 'Budget massimo ' + money(budget)));
  const percent = Math.floor((j.done / (j.total_tasks || 1)) * 100);
  setText('completion', percent + '%');
  setText('eta',
    j.status === 'complete'
      ? 'Completata'
      : j.status === 'running'
        ? Math.max(retrySec, waitSec) ? 'Ripresa tra ' + duration(Math.max(retrySec, waitSec)) : duration(j.eta_seconds)
        : inFlight > 0
          ? 'In chiusura'
          : waitSec > 0
            ? 'Attesa ' + duration(waitSec)
            : 'In pausa');
  setText('error', verifying && j.status === 'blocked' && waitSec > 0
    ? 'Google Flights ha richiesto una verifica del traffico. Puoi già scegliere di riprendere alla fine della pausa.'
    : j.error || (j.status === 'blocked' ? j.block_reason || '' : ''));

  const hasBreakdown =
    j.verified_tasks != null ||
    j.superfluous_tasks != null ||
    j.deferred_tasks != null ||
    j.pending_tasks != null ||
    j.http_requests != null ||
    j.block_code != null ||
    waitSec > 0;
  $('diagnostics').hidden = !hasBreakdown;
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
    if (j.partial_results && j.status !== 'complete' && j.status !== 'running') {
      parts.push('Risultati parziali salvati. Scegli Riprendi per verificare solo le richieste rimaste.');
    }
    setText('taskDetails', parts.join(' · '));
  } else {
    $('taskDetails').textContent = '';
  }

  const coverage = j.partial_coverage
    ? j.partial_coverage_reason ||
      `Copertura parziale: escluse ${j.uncertain_excluded || 0} combinazioni con ordine temporale incerto.`
    : '';
  const unpriced = j.unpriced_tasks ? `Voli senza prezzo in ${number.format(j.unpriced_tasks)} ${j.unpriced_tasks === 1 ? 'verifica' : 'verifiche'}.` : '';
  setText('coverage', [coverage, unpriced].filter(Boolean).join(' '));
  $('progress').max = j.total_tasks || 1;
  $('progress').value = j.done;
  $('progress').setAttribute('aria-valuetext', `${percent}% · ${number.format(j.done)} di ${number.format(j.total_tasks)} richieste`);
  if (j.total_tasks - j.done <= inFlight) reuseCount = 0;
  checkReusable(j);
  syncActions(j.status);

  updateResults(j, viewKey, viewDirect);

  const pageSize = j.page_size ?? PAGE_SIZE;
  $('prev').disabled = viewPage <= 1;
  $('next').disabled = viewPage * pageSize >= j.total_results;
  setText('pageText', j.total_results ? 'Pagina ' + viewPage + ' di ' + Math.ceil(j.total_results / pageSize) : '');
  $('pagination').hidden = j.total_results <= pageSize;
  if (pendingPageFocus) {
    const clicked = $(pendingPageFocus);
    const sibling = $(pendingPageFocus === 'next' ? 'prev' : 'next');
    pendingPageFocus = null;
    if (clicked.disabled) {
      (!sibling.disabled && !$('pagination').hidden ? sibling : $('results-title')).focus({ preventScroll: true });
    }
  }

  if (statusChanged) {
    history();
  }
  return true;
}

function scheduleLiveUpdate() {
  if (liveTimer) clearTimeout(liveTimer);
  liveTimer = null;
  if (!job || document.hidden || !window.AbortController || lastOffersRevision == null ||
      lastStatus !== 'running' || lastSourceWait || lastRetryWait || pollFailed || pendingActions.has(job)) return;
  // A small gap groups bursts of cache commits. The server waits without
  // holding a thread until data changes or the six-second heartbeat expires.
  liveTimer = setTimeout(() => {
    liveTimer = null;
    if (!document.hidden) poll({ fromTimer: true, live: true });
  }, 100);
}

async function poll(options = {}) {
  if (!job) return;
  const id = job;
  const requestedPage = page;
  const requestedDirect = $('direct').checked;
  const expandBudget = $('expandBudget').checked;
  const requestKey = JSON.stringify([id, requestedPage, requestedDirect, expandBudget]);

  if (options.fromTimer && activePollKey === requestKey) {
    return;
  }

  stopPoll();
  const seq = ++pollSeq;
  pollController = controller();
  activePollKey = requestKey;
  if (!options.fromTimer) $('results').setAttribute('aria-busy', 'true');
  try {
    const query = new URLSearchParams({ page: requestedPage, direct: requestedDirect });
    if (expandBudget) query.set('expand_budget', 'true');
    if (options.fromTimer && lastRenderedView === requestKey && lastOffersRevision != null) {
      query.set('known_offers', lastOffersRevision);
      if (options.live) {
        query.set('since', lastRenderedRevision);
        query.set('flights', lastInFlight);
      }
    }
    const j = await api('searches/' + encodeURIComponent(id) + '?' + query, undefined, { control: pollController });
    if (seq !== pollSeq || id !== job || requestedPage !== page ||
        requestedDirect !== $('direct').checked || expandBudget !== $('expandBudget').checked) {
      return;
    }
    if (j.id !== id) throw new Error('Risposta relativa a una ricerca diversa.');
    const maxPage = Math.max(1, Math.ceil(j.total_results / (j.page_size ?? PAGE_SIZE)));
    if (requestedPage > maxPage && !j.results?.length) {
      page = maxPage;
      return poll();
    }
    if (restoreCriteria && j.parameters?.start) loadCriteria(j.parameters);
    applyJobView(j, id, requestedPage, requestedDirect, expandBudget);
  } catch (e) {
    if (seq !== pollSeq || id !== job) {
      return;
    }
    if (e?.status === 404) {
      selectJob(null);
      $('results').innerHTML = emptyResults('Ricerca non disponibile', 'Apri una ricerca recente o avviane una nuova.', true);
      history();
    } else {
      pollFailed = true;
      pollFailures++;
      nextRetry = pollFailures > 1 ? Date.now() + Math.min(15000, 750 * 2 ** Math.min(5, pollFailures)) : 0;
      setText('connection', 'Aggiornamento interrotto. Riprovo automaticamente, i risultati restano disponibili.');
      err(e);
    }
  } finally {
    if (seq === pollSeq) {
      activePollKey = null;
      pollController = null;
      $('results').removeAttribute('aria-busy');
      scheduleLiveUpdate();
    }
  }
}

function jumpToResults() {
  $('results-title').focus({ preventScroll: true });
  $('offerte').scrollIntoView({ block: 'start' });
}

async function startSearch(frozen, refreshFrom = null) {
  if ($('search').disabled) return;
  restoreCriteria = false;
  const previous = job;
  try {
    $('search').disabled = true;
    if (refreshFrom) {
      $('refreshPrices').setAttribute('aria-busy', 'true');
    } else {
      $('search').setAttribute('aria-busy', 'true');
      $('searchLabel').textContent = 'Preparazione ricerca…';
    }
    syncActions(lastStatus);
    if (!refreshFrom && estimatedTrip !== JSON.stringify(frozen)) estimate(frozen, true);
    const requestId = window.crypto?.randomUUID?.() || (window.crypto?.getRandomValues &&
      [...window.crypto.getRandomValues(new Uint8Array(16))].map(n => n.toString(16).padStart(2, '0')).join(''));
    let j;
    try {
      j = await api('searches', frozen, { requestId });
    } catch (e) {
      if (!requestId || (e.status && ![502, 503, 504].includes(e.status))) throw e;
      if (!refreshFrom) $('searchLabel').textContent = 'Nuovo tentativo…';
      j = await api('searches', frozen, { requestId });
    }
    if (!j?.id) throw new Error('Impossibile aprire la ricerca.');
    if (job !== previous) {
      history();
      return;
    }
    selectJob(j.id);
    const firstView = !$('direct').checked && Array.isArray(j.results);
    if (firstView) applyJobView(j, j.id, 1, false);
    else $('results').innerHTML = emptyResults('Caricamento delle offerte', 'Aggiornamento delle offerte con il filtro attivo.');
    jumpToResults();
    history();
    if (firstView && j.offers_revision != null) scheduleLiveUpdate();
    else await poll();
  } catch (e) {
    if (!refreshFrom) formError(e);
    else if (refreshFrom === job) err(e);
  } finally {
    $('search').disabled = false;
    $('search').removeAttribute('aria-busy');
    $('refreshPrices').removeAttribute('aria-busy');
    syncActions(lastStatus);
    $('searchLabel').textContent = 'Trova voli';
  }
}

$('searchForm').onsubmit = event => {
  event.preventDefault();
  clearFieldError();
  const frozen = params();
  if (validateTrip(frozen)) return startSearch(frozen);
};

$('refreshPrices').onclick = () => {
  if (!job || !savedParameters || $('refreshPrices').disabled) return;
  return startSearch({ ...savedParameters, refresh_prices: true, previous_search_id: job }, job);
};

for (const action of ['cancel', 'resume', 'use-cache']) {
  $(action).onclick = async () => {
    const targetJob = job;
    if (!targetJob || pendingActions.has(targetJob)) return;
    pendingActions.add(targetJob);
    stopPoll();
    syncActions(lastStatus);
    try {
      const updated = await api('searches/' + encodeURIComponent(targetJob) + '/' + action, {});
      if (targetJob !== job) {
        await history();
        return;
      }
      if (action === 'use-cache') reuseCount = 0;
      if (page === 1 && !$('direct').checked && !$('expandBudget').checked) {
        applyJobView(updated, targetJob, 1, false);
      } else {
        lastStatus = updated.status;
        lastInFlight = Number(updated.in_flight || 0);
      }
      history();
      if (page !== 1 || $('direct').checked || $('expandBudget').checked) await poll();
    } catch (e) {
      if (targetJob === job) {
        pollFailed = true;
        err(e);
      }
    } finally {
      pendingActions.delete(targetJob);
      if (targetJob === job) {
        syncActions(lastStatus);
        scheduleLiveUpdate();
      }
    }
  };
}

$('prev').onclick = () => {
  if (page > 1) {
    pendingPageFocus = 'prev';
    page--;
    poll();
    $('resultsToolbar').scrollIntoView({ block: 'start' });
  }
};

$('next').onclick = () => {
  pendingPageFocus = 'next';
  page++;
  poll();
  $('resultsToolbar').scrollIntoView({ block: 'start' });
};

$('expandBudget').onchange = $('direct').onchange = () => {
  pendingPageFocus = null;
  page = 1;
  poll();
};

setInterval(() => {
  if (!document.hidden && job && !liveTimer && !pendingActions.has(job) && Date.now() >= nextRetry &&
      (lastStatus === 'running' || lastInFlight > 0 || lastSourceWait > 0 || pollFailed)) {
    poll({ fromTimer: true });
  }
}, 1500);

document.addEventListener('visibilitychange', () => {
  if (document.hidden) stopPoll();
  else if (job && (lastStatus == null || lastStatus === 'running' || lastInFlight > 0 || lastSourceWait > 0 || pollFailed)) {
    poll();
  }
});

window.addEventListener?.('online', () => {
  nextRetry = 0;
  if (job && !document.hidden) poll();
  history();
  if (!airportByCode.size) loadCatalog();
});
window.addEventListener?.('offline', () => {
  if (job) setText('connection', 'Sei offline. Le offerte già caricate restano visibili.');
});

let historySeq = 0;
let historyKey = '';

function routeSummary(p) {
  return ROUTE_FIELDS.map(id => {
    const codes = p[id] || [];
    return p.route_labels?.[id] || (codes.length > 5
      ? codes.slice(0, 3).join(', ') + ' +' + number.format(codes.length - 3)
      : codes.join(', '));
  }).join(' → ');
}

function restoreRoute(id, codes, label) {
  // Use the original airports if the catalog has changed since this search.
  const sameCodes = typeof label === 'string' && resolveRoute(label).codes.join(', ') === codes;
  $(id).value = sameCodes ? label : codes;
}

function loadCriteria(p) {
  for (const id of ROUTE_FIELDS) {
    if (Array.isArray(p[id])) {
      const label = p.route_labels?.[id];
      const codes = p[id].join(', ');
      restoreRoute(id, codes, label);
      if (label && !catalogLoaded) {
        catalogReady.then(() => {
          if ($(id).value === codes) {
            restoreRoute(id, codes, label);
            updateRoutePreview(id);
          }
        });
      }
    }
    airportFields[id].close();
    updateRoutePreview(id);
  }
  $('start').value = p.start;
  $('end').value = p.end || p.start;
  $('min').value = p.min ?? 3;
  $('max').value = p.max ?? 7;
  for (const id of ['alternate', 'openjaw']) $(id).checked = Boolean(p[id]);
  $('splitOnly').checked = Boolean(p.split_only);
  $('useCache').checked = false;
  $('budget').value = p.max_price == null ? '' : String(p.max_price).replace('.', ',');
  criteriaChanged();
  mode(p.roundtrip !== false);
  syncPresets();
  airportMap?.clearAreas();
}

async function history() {
  const seq = ++historySeq;
  try {
    const rows = await api('searches');
    if (seq !== historySeq) return;
    setText('historyMessage', rows.length ? '' : 'Nessuna ricerca recente.');
    const key = JSON.stringify([job, rows]);
    if (key === historyKey) return;
    historyKey = key;
    $('history').replaceChildren(
      ...rows.map(j => {
        const p = j.parameters || {};
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'history-row';
        b.dataset.status = j.status || '';
        if (j.id === job) b.setAttribute('aria-current', 'true');
        const budget = p.max_price == null ? '' : 'Fino a ' + money(p.max_price);
        const started = Number.isFinite(j.started_at) ? 'Avviata il ' + localTime.format(j.started_at * 1000) : '';
        const info = [dateRange(p.start, p.end), states[j.status] || j.status, budget, started].filter(Boolean).join(' · ');
        b.innerHTML = `<strong>${esc(routeSummary(p))}</strong><small>${esc(info)}</small>`;
        b.onclick = () => {
          selectJob(j.id);
          loadCriteria(p);
          $('results').innerHTML = emptyResults('Caricamento delle offerte', 'Apertura della ricerca salvata.');
          $('historyPanel').hidePopover?.();
          jumpToResults();
          return Promise.all([poll(), history()]);
        };
        return b;
      })
    );
  } catch (e) {
    if (seq === historySeq) setText('historyMessage', 'Cronologia temporaneamente non disponibile.');
  }
}

$('historyPanel').addEventListener?.('toggle', event => {
  const open = event.newState === 'open';
  $('historyToggle').setAttribute('aria-expanded', open);
  if (open) history();
});

const searchable = value => String(value ?? '').normalize('NFD')
  .replace(/\p{M}/gu, '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();

// A city's airports can be in several municipalities. Keep the local names
// searchable as well, so "Bergamo" still selects BGY alone.
const metroAreas = [
  ['Milano', 'MXP LIN BGY', 'Milan', 'MIL'],
  ['Roma', 'FCO CIA', 'Rome', 'ROM'],
  ['Venezia', 'VCE TSF', 'Venice'],
  ['Londra', 'LHR LGW STN LTN LCY SEN', 'London', 'LON'],
  ['Parigi', 'CDG ORY BVA', 'Paris', 'PAR'],
  ['Bruxelles', 'BRU CRL', 'Brussels'],
  ['Oslo', 'OSL TRF'],
  ['Copenaghen', 'CPH RKE', 'Copenhagen', 'København'],
  ['Francoforte', 'FRA HHN', 'Frankfurt', 'Frankfurt am Main'],
  ['Varsavia', 'WAW WMI', 'Warsaw', 'Warszawa'],
  ['Stoccolma', 'ARN BMA NYO VST', 'Stockholm', 'STO'],
  ['Bucarest', 'OTP BBU', 'Bucharest', 'BUH'],
  ['Mosca', 'SVO DME VKO ZIA', 'Moscow', 'MOW'],
  ['Reykjavík', 'KEF RKV', 'REK'],
  ['New York', 'JFK LGA EWR', 'New York City', 'Nuova York', 'NYC'],
  ['Washington', 'IAD DCA BWI', 'Washington DC', 'WAS'],
  ['Chicago', 'ORD MDW', 'CHI'],
  ['Houston', 'IAH HOU'],
  ['Dallas', 'DFW DAL'],
  ['Cincinnati', 'CVG LUK'],
  ['Città del Messico', 'MEX NLU', 'Mexico City'],
  ['Toronto', 'YYZ YTZ', 'YTO'],
  ['Montréal', 'YUL YMX', 'YMQ'],
  ['Buenos Aires', 'EZE AEP', 'BUE'],
  ['San Paolo', 'GRU CGH VCP', 'São Paulo', 'SAO'],
  ['Rio de Janeiro', 'GIG SDU', 'RIO'],
  ['Tokyo', 'HND NRT', 'TYO'],
  ['Osaka', 'KIX ITM UKB', 'OSA'],
  ['Sapporo', 'CTS OKD', 'SPK'],
  ['Pechino', 'PEK PKX', 'Beijing', 'BJS'],
  ['Shanghai', 'PVG SHA'],
  ['Chengdu', 'CTU TFU'],
  ['Seul', 'ICN GMP', 'Seoul', 'SEL'],
  ['Giacarta', 'CGK HLP', 'Jakarta', 'JKT'],
  ['Istanbul', 'IST SAW'],
  ['Bangkok', 'BKK DMK'],
  ['Dubai', 'DXB DWC'],
  ['Taipei', 'TPE TSA'],
  ['Kuala Lumpur', 'KUL SZB'],
];

const airportAliases = {
  BGY: 'Bergamo', TRN: 'Torino', CUF: 'Cuneo', AOI: 'Ancona', VRN: 'Verona', CRV: 'Crotone',
  VBS: 'Brescia', TSF: 'Treviso', VCE: 'Venezia', FLR: 'Firenze', BCN: 'Barcellona',
  BUD: 'Budapest', LIS: 'Lisbona', MRS: 'Marsiglia', MUC: 'Monaco di Baviera',
  NCE: 'Nizza', VIE: 'Vienna', ZRH: 'Zurigo', CGN: 'Colonia', DUB: 'Dublino', GVA: 'Ginevra',
  HEL: 'Helsinki', PRG: 'Praga', TIA: 'Tirana', ATH: 'Atene', BER: 'Berlino', HAM: 'Amburgo',
  STR: 'Stoccarda', NUE: 'Norimberga', SVQ: 'Siviglia', EDI: 'Edimburgo', LYS: 'Lione',
  KRK: 'Cracovia', WRO: 'Breslavia', GDN: 'Danzica', BEG: 'Belgrado', ZAG: 'Zagabria',
  SPU: 'Spalato', LJU: 'Lubiana', BSL: 'Basilea', OPO: 'Porto', DPS: 'Bali',
};

const countryAliases = {
  GB: ['UK', 'Gran Bretagna'], US: ['USA', 'Stati Uniti d’America'],
  NL: ['Olanda'], CZ: ['Repubblica Ceca'], AE: ['Emirati Arabi'], TR: ['Turkey'],
};

const countryNames = new Map();
const yieldToPage = () => window.scheduler?.yield?.() || new Promise(resolve => setTimeout(resolve, 0));

const regionName = (display, code) => {
  try {
    return display.of(code) || code;
  } catch {
    return code;
  }
};

async function indexAirports(rows) {
  // Build in small chunks so that typing, submitting and rendering a saved
  // search stay responsive even on phones with a slow main thread.
  let sliceStart = Date.now();
  async function pauseIndexing() {
    await yieldToPage();
    sliceStart = Date.now();
  }
  airportByCode.clear();
  placeByName.clear();
  placeIndex.length = 0;
  airportIndex = [];
  const italian = new Intl.DisplayNames('it', { type: 'region' });
  const english = new Intl.DisplayNames('en', { type: 'region' });
  const countries = new Map();
  const cities = new Map();
  const namesByCode = new Map();

  function addPlace(kind, label, codes, aliases = []) {
    const names = [label, ...aliases].map(searchable).filter(Boolean);
    const place = { kind, label, codes, names };
    for (const name of names) {
      if (!placeByName.has(name)) placeByName.set(name, place);
    }
    if (kind === 'Paese' || codes.length > 1) placeIndex.push(place);
    if (kind === 'Città') {
      for (const code of codes) namesByCode.get(code)?.push(...names);
    }
  }

  for (const airport of rows) {
    if (Date.now() - sliceStart >= 7) await pauseIndexing();
    const { iata, country, region, city, served_city } = airport;
    airportByCode.set(iata, airport);
    namesByCode.set(iata, []);
    if (country) {
      if (!countries.has(country)) countries.set(country, []);
      countries.get(country).push(iata);
    }
    for (const label of [airportAliases[iata], served_city, city?.split(/[(,]/)[0].trim()]) {
      const key = searchable(label);
      if (!key) continue;
      if (!cities.has(key)) cities.set(key, { label, regions: new Map() });
      const { regions } = cities.get(key);
      const area = ['US', 'CA', 'CN', 'GL'].includes(country) ? region || country : country;
      if (!regions.has(area)) regions.set(area, new Set());
      regions.get(area).add(iata);
    }
  }
  for (const [country, codes] of countries) {
    if (Date.now() - sliceStart >= 7) await pauseIndexing();
    const localized = regionName(italian, country);
    countryNames.set(country, localized);
    addPlace('Paese', localized, codes, [regionName(english, country), ...(countryAliases[country] || [])]);
  }
  for (const [label, members, ...aliases] of metroAreas) {
    const codes = members.split(' ').filter(code => airportByCode.has(code));
    if (!codes.length) continue;
    addPlace('Città', label, codes, aliases);
    for (const code of codes) airportAliases[code] ??= label;
  }
  for (const [key, { label, regions }] of cities) {
    if (Date.now() - sliceStart >= 7) await pauseIndexing();
    if (placeByName.has(key)) continue;
    // Homonyms in different regions must be selected explicitly.
    for (const [region, members] of regions) {
      const codes = [...members];
      const name = regions.size === 1 ? label : `${label} (${region})`;
      addPlace('Città', name, codes);
    }
  }
  for (const airport of rows) {
    if (Date.now() - sliceStart >= 7) await pauseIndexing();
    const names = [...namesByCode.get(airport.iata), searchable(airport.city)].filter(Boolean);
    const name = searchable(airport.name);
    const terms = [...new Set([...names, name].join(' ').split(' ').filter(Boolean))];
    airportIndex.push({ airport, code: airport.iata.toLowerCase(), names, name, terms });
  }
}

function airportCount(codes) {
  return `${number.format(codes.length)} ${codes.length === 1 ? 'aeroporto' : 'aeroporti'}`;
}

function updateRoutePreview(id) {
  const preview = $(id + 'Cities');
  const { codes, label } = resolveRoute($(id).value);
  if (label) {
    const selected = codes.filter(code => airportByCode.has(code));
    preview.hidden = false;
    preview.textContent = airportCount(selected) + (selected.length <= 6 ? ' · ' + selected.join(', ') : '');
    preview.title = selected.join(', ');
    return;
  }
  const cities = codes.map(code => {
    const airport = airportByCode.get(code);
    return airportAliases[code] || airport?.served_city || airport?.city || airport?.name;
  }).filter(Boolean);
  const text = [...new Set(cities)].join(', ');
  preview.hidden = !text;
  preview.textContent = preview.title = text;
}

function airportMatches(query, excluded) {
  const key = searchable(query);
  if (!key) return [];
  const words = key.split(' ');
  const buckets = Array.from({ length: 7 }, () => []);
  for (const place of placeIndex) {
    if (!place.names.some(name => name.startsWith(key)) || place.codes.every(code => excluded.has(code))) continue;
    const rank = place.names.includes(key) ? 0 : 2;
    if (buckets[rank].length < 7) buckets[rank].push(place);
  }
  if (buckets[0].length >= 7) return buckets[0].slice(0, 7);
  for (const { airport, code, names, name, terms } of airportIndex) {
    if (excluded.has(airport.iata)) continue;
    let rank;
    if (code === key || names.includes(key)) rank = 1;
    else if (buckets[0].length + buckets[1].length >= 7) continue;
    else if (code.startsWith(key)) rank = 3;
    else if (names.some(value => value.startsWith(key))) rank = 4;
    else if (name.startsWith(key)) rank = 5;
    else if (words.every(word => terms.some(term => term.startsWith(word)))) rank = 6;
    else continue;
    if (buckets[rank].length < 7) buckets[rank].push({ airport, label: airport.iata });
  }
  return buckets.flat().slice(0, 7);
}

function suggestionHtml({ airport, kind, codes, label }) {
  const title = airport
    ? [airport.city || airport.name, countryNames.get(airport.country)].filter(Boolean).join(' · ')
    : label;
  const detail = airport ? airport.name : `Tutti gli aeroporti (${codes.length})`;
  return `<span class="airport-code">${esc(kind || label)}</span>
    <span class="airport-description"><strong>${esc(title)}</strong><small>${esc(detail)}</small></span>`;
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

  function choose(match) {
    const { start, end } = token();
    const prefix = input.value.slice(0, start);
    const suffix = input.value.slice(end);
    const seen = new Set();
    const values = [];
    for (const raw of (prefix + match.label + suffix).split(',')) {
      const value = raw.trim();
      const norm = searchable(value);
      if (!value || seen.has(norm)) continue;
      seen.add(norm);
      values.push(value);
    }
    input.value = values.join(', ');
    close();
    criteriaChanged();
    updateRoutePreview(id);
    airportMap?.editRoute(id, true);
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
    const query = input.value.slice(start, end).trim();
    if (airportByCode.has(query.toUpperCase()) && !placeByName.has(searchable(query))) return close();
    const others = resolveRoute(input.value.slice(0, start) + ',' + input.value.slice(end));
    matches = airportMatches(query, new Set(others.codes));
    if (!matches.length) return close();

    active = -1;
    input.removeAttribute('aria-activedescendant');
    list.replaceChildren(...matches.map((match, index) => {
      const option = document.createElement('li');
      option.id = id + '-option-' + index;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', 'false');
      option.innerHTML = suggestionHtml(match);
      option.onmousedown = e => e.preventDefault();
      option.onclick = () => choose(match);
      return option;
    }));
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  input.oninput = () => {
    criteriaChanged();
    updateRoutePreview(id);
    airportMap?.editRoute(id);
    show();
  };
  input.onchange = () => airportMap?.revealRoutes();
  input.onfocus = () => {
    // Selecting existing codes on focus makes typing a replacement immediate.
    input.select?.();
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
    } else if (e.key === 'Escape') {
      if (matches.length) e.preventDefault();
      close();
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End') {
      close();
    }
  };

  return { close, show };
}

const airportFields = Object.fromEntries(ROUTE_FIELDS.map(id => [id, bindAirportField(id)]));
ROUTE_FIELDS.forEach(updateRoutePreview);
poll();
history();

let loadingMap = false;
let loadingCatalog = false;
let catalogLoaded = false;

function syncMapControls() {
  for (const id of ['browseTool', 'circleTool', 'polygonTool', 'side']) {
    $(id).disabled = !airportMap || !catalogLoaded;
  }
}

async function mountMap() {
  if (loadingMap || airportMap) return;
  loadingMap = true;
  $('retryMap').hidden = true;
  $('map').setAttribute('aria-busy', 'true');
  $('mapStyles').media = 'all';
  try {
    if (!window.L) {
      await new Promise((resolve, reject) => {
        const script = document.createElement('script');
        const timer = setTimeout(() => {
          script.remove();
          reject(new Error('Timeout'));
        }, 10000);
        script.onload = () => { clearTimeout(timer); resolve(); };
        script.onerror = () => { clearTimeout(timer); script.remove(); reject(new Error('Leaflet')); };
        script.src = '/static/leaflet.js';
        document.head.append(script);
      });
    }
    airportMap = createAirportMap({
      airports: airportByCode,
      getCodes: routeCodes,
      setCodes(id, codes) {
        $(id).value = codes.join(', ');
        airportFields[id].close();
        criteriaChanged();
        updateRoutePreview(id);
      },
    });
    if (catalogLoaded) {
      airportMap.refreshRoutes();
      airportMap.revealRoutes();
    }
  } catch {
    $('map').removeAttribute('aria-busy');
    $('retryMap').hidden = false;
    $('mapHint').textContent = 'Mappa non disponibile. Puoi scegliere gli aeroporti nei campi di ricerca.';
  } finally {
    loadingMap = false;
    syncMapControls();
  }
}

async function loadCatalog() {
  if (loadingCatalog) return;
  loadingCatalog = true;
  $('retryCatalog').hidden = true;
  try {
    const rows = await api('airports');
    if (!Array.isArray(rows) || !rows.length) throw new Error('Catalogo vuoto');
    await indexAirports(rows);
    catalogLoaded = true;
    const count = new Intl.NumberFormat('it-IT', { useGrouping: 'always' }).format(rows.length);
    $('catalog').textContent = count + ' aeroporti nel catalogo';
    ROUTE_FIELDS.forEach(updateRoutePreview);
    airportFields[document.activeElement?.id]?.show();
    airportMap?.refreshRoutes();
    airportMap?.revealRoutes();
  } catch {
    $('catalog').textContent = 'Catalogo non disponibile. Puoi usare i codici IATA.';
    $('retryCatalog').hidden = false;
  } finally {
    loadingCatalog = false;
    syncMapControls();
  }
}

const catalogReady = loadCatalog();
$('retryCatalog').onclick = loadCatalog;
$('retryMap').onclick = () => airportMap ? airportMap.reloadBasemap() : mountMap();
syncMapControls();
if (window.IntersectionObserver) {
  const observer = new window.IntersectionObserver(entries => {
    if (!entries.some(entry => entry.isIntersecting)) return;
    observer.disconnect();
    mountMap();
  }, { rootMargin: '64px' });
  observer.observe($('map'));
} else if (document.head) {
  mountMap();
}
