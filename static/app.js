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
const localTime = new Intl.DateTimeFormat('it-IT', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
let airportIndex = [];
let airportMap;
let job = storedJob();
let restoreCriteria = Boolean(job);
let page = 1;
let roundtrip = true;
let estimateSeq = 0;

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

const iso = d => d.toLocaleDateString('sv-SE');
function date(value) {
  const day = value && new Date(value + 'T12:00:00Z');
  return day && !Number.isNaN(+day) ? calendarDay.format(day) : '';
}
const dateRange = (start, end) => end && end !== start ? `${date(start)} – ${date(end)}` : date(start);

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
    const error = new Error(typeof body?.detail === 'string' ? body.detail : 'Il server ha restituito un errore.');
    error.status = response.status;
    throw error;
  }
  if (body === null) throw new Error('Risposta del server non leggibile.');
  return body;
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
  }
  formError();
}

function criteriaChanged() {
  restoreCriteria = false;
  estimateSeq++;
  $('estimateText').textContent = ESTIMATE_IDLE;
  $('estimateText').hidden = true;
  clearFieldError();
}

function invalidField(id, message) {
  $(id).setAttribute('aria-invalid', 'true');
  formError(new Error(message));
  $(id).focus();
  return false;
}

function validateTrip(p, manual = false) {
  for (const [id, label] of [['origins', 'partenza'], ['destinations', 'destinazione']]) {
    if (!p[id].length || p[id].some(code => !/^[A-Z]{3}$/.test(code))) {
      return invalidField(id, `Per la ${label} scegli una città o un Paese dai suggerimenti, oppure inserisci un codice IATA.`);
    }
  }
  if (!p.origins.some(o => p.destinations.some(d => o !== d))) {
    return invalidField('destinations', 'Scegli aeroporti di partenza e destinazione diversi.');
  }
  const currentDay = iso(new Date());
  if (!p.start || (!manual && p.start < currentDay)) return invalidField('start', 'Scegli una data di partenza da oggi in poi.');
  if (!p.end || p.end < p.start || p.end < currentDay) return invalidField('end', 'Scegli una data finale uguale o successiva alla partenza e a oggi.');
  if (!manual && Date.parse(p.end) - Date.parse(p.start) >= 366 * 86400000) {
    return invalidField('end', 'Riduci la finestra a un massimo di 366 giorni.');
  }
  if (p.roundtrip) {
    for (const id of ['min', 'max']) {
      if (!Number.isInteger(p[id]) || p[id] < 1 || p[id] > 90) return invalidField(id, 'Scegli un soggiorno da 1 a 90 notti.');
    }
    if (p.min > p.max) return invalidField('max', 'Il massimo di notti deve essere almeno pari al minimo.');
  }
  if (!manual && p.max_price != null && (!/^(?:\d+(?:\.\d{0,2})?|\.\d{1,2})$/.test(p.max_price)
      || !Number.isFinite(Number(p.max_price)) || Number(p.max_price) <= 0)) {
    return invalidField('budget', 'Inserisci un budget in euro maggiore di zero con al massimo due decimali.');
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
};

function syncPresets() {
  $('end').min = $('start').value >= $('start').min ? $('start').value : $('start').min;
  const days = (Date.parse($('end').value) - Date.parse($('start').value)) / 86400000 + 1;
  for (const button of document.querySelectorAll('[data-days]')) {
    const active = Number(button.dataset.days) === days;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active);
  }
}

$('start').onchange = () => {
  if ($('start').value && $('end').value < $('start').value) $('end').value = $('start').value;
  syncPresets();
};
$('end').onchange = syncPresets;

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

async function estimate(payload, required = false) {
  const seq = ++estimateSeq;
  $('estimateText').hidden = false;
  $('estimateText').textContent = 'Calcolo della stima…';
  try {
    const e = await api('estimate', payload);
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
    $('estimateText').textContent =
      number.format(e.tasks) +
      ' richieste · ' +
      (payload.refresh_prices ? 'nuova verifica' : number.format(e.cached) + ' in cache') +
      ' · minimo ' +
      duration(e.minimum_seconds) +
      ' (limite interno) + risposta della fonte' +
      fastHint +
      pauseHint;
  } catch (error) {
    if (seq === estimateSeq) {
      $('estimateText').textContent = ESTIMATE_IDLE;
      $('estimateText').hidden = true;
    }
    if (required) throw error;
    if (seq === estimateSeq) formError(error);
  }
}

function refreshEstimateAfterChange() {
  const usedEstimate = $('estimateText').textContent !== ESTIMATE_IDLE;
  criteriaChanged();
  if (usedEstimate && validateTrip(params())) return estimate(params());
}

$('estimate').onclick = () => {
  clearFieldError();
  const p = params();
  if (validateTrip(p)) return estimate(p);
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

function renderLeg(leg, label) {
  const first = leg.segments?.[0];
  const last = leg.segments?.at(-1);
  const departure = clockTime(first?.departure?.time);
  const arrival = clockTime(last?.arrival?.time);
  const arrivalDay = segmentDay(last?.arrival?.date);
  const arrivalDate = arrivalDay && arrivalDay !== leg.date ? ' · ' + date(arrivalDay) : '';
  const stops = leg.stops ?? (leg.segments?.length ? leg.segments.length - 1 : null);
  const description = stops === 0 ? 'Diretto' : stops === 1 ? '1 scalo' : stops == null ? '' : stops + ' scali';
  return `<div class="offer-leg">
    <div class="leg-point"><strong>${esc(departure || leg.origin)}</strong><small>${departure ? esc(leg.origin) : ''}</small></div>
    <div class="leg-mid">${esc([label, description].filter(Boolean).join(' · '))}${icon('arrow')}</div>
    <div class="leg-point"><strong>${esc(arrival || leg.destination)}</strong><small>${arrival ? esc(leg.destination + arrivalDate) : ''}</small></div>
  </div>`;
}

function renderSegment(segment) {
  const from = segment.from_airport;
  const to = segment.to_airport;
  const depart = segment.departure;
  const arrive = segment.arrival;
  return `<li>${esc([from?.name || from?.code, clockTime(depart?.time), date(segmentDay(depart?.date))].filter(Boolean).join(' '))}
    → ${esc([to?.name || to?.code, clockTime(arrive?.time), date(segmentDay(arrive?.date))].filter(Boolean).join(' '))}</li>`;
}

function card(offer) {
  const split = offer.kind === 'split';
  const rt = offer.kind === 'roundtrip';
  const label = split ? 'Due biglietti separati' : rt ? 'A/R · ritorno da scegliere' : 'Sola andata';
  const parts = partsOf(offer);
  const directions = ['Andata', 'Ritorno'];
  const links = parts.map((part, i) => {
    if (!/^https:\/\/www\.google\.com\/travel\/flights(?:[/?#]|$)/i.test(part.url)) return '';
    const text = split ? 'Apri ' + directions[i].toLowerCase() : 'Apri Google Flights';
    return `<a href="${esc(part.url)}" data-leg="${i}" target="_blank" rel="noopener noreferrer">${text} ${icon('external')}</a>`;
  }).join('');
  const segments = parts.flatMap(part => part.segments ?? []);
  const recordedAt = new Date(offer.found_at);
  const help = rt ? 'Scegli il volo di ritorno su Google Flights.' : split ? 'Servono due acquisti. I trasferimenti via terra sono a tuo carico.' : '';
  const details = `<details class="offer-details">
    <summary>Dettagli del volo</summary>
    ${help ? `<p>${help}</p>` : ''}
    ${segments.length ? `<ul>${segments.map(renderSegment).join('')}</ul>` : '<p>Orari non disponibili.</p>'}
  </details>`;
  return `<article class="offer${split ? ' offer-split' : ''}" data-offer-key="${esc(offerKey(offer))}">
    <div class="offer-main">
      <div>
        <div class="offer-context"><span class="badge">${label}</span><span>${esc(dateRange(offer.date, offer.return_date))}</span></div>
        <p class="offer-airlines">${esc((offer.airlines ?? []).join(', ') || 'Compagnia da verificare')}</p>
      </div>
      <div class="offer-legs">${parts.map((part, i) => renderLeg(part, split ? directions[i] : '')).join('')}</div>
      ${details}
    </div>
    <div class="offer-buy">
      <div class="price">${rt ? '<span class="from">da</span> ' : ''}${money(offer.price)}<small>Totale per 1 adulto</small>
        ${!offer.found_at || Number.isNaN(+recordedAt) ? '' : `<small>Rilevato il ${esc(localTime.format(recordedAt))}</small>`}
      </div>
      ${links ? `<div class="links">${links}</div>` : ''}
    </div>
  </article>`;
}

function emptyResults(title, description, edit = false) {
  return `<div class="empty">
    <span class="empty-icon">${icon('plane')}</span>
    <h3>${title}</h3>
    <p>${description}</p>
    ${edit ? '<a href="#ricerca" class="text-btn">Modifica ricerca</a>' : ''}
  </div>`;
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
  setText('externalHint', '');
  if (!p || origin === destination || !p.origins.includes(origin) || !p.destinations.includes(destination)
      || !/^\d{4}-\d{2}-\d{2}$/.test(day) || day < $('externalDate').min || day > p.end) {
    setText('externalHint', 'Scegli aeroporti diversi e una data nella finestra di partenza.');
    return;
  }
  let returning = '';
  const backFrom = p.openjaw ? $('externalBackFrom').value : destination;
  const backTo = p.alternate ? $('externalBackTo').value : origin;
  if (p.roundtrip !== false) {
    if (!Number.isInteger(nights) || nights < p.min || nights > p.max) {
      setText('externalHint', `Scegli un soggiorno da ${p.min} a ${p.max} notti.`);
      return;
    }
    if (backFrom === backTo || !p.destinations.includes(backFrom) || !p.origins.includes(backTo)) {
      setText('externalHint', 'Scegli aeroporti di ritorno diversi.');
      return;
    }
    returning = addDays(day, nights);
  }
  const link = (a, b, departure, back, label) => {
    const dates = back ? `${departure}/${back}` : departure;
    const href = `https://www.kayak.it/flights/${encodeURIComponent(a)}-${encodeURIComponent(b)}/${dates}/1adults?sort=price_a`;
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label} ${icon('external')}</a>`;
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
  clearFieldError();
  if (!validateTrip(p, true)) return;
  externalSearchId = null;
  fillExternalSearch(p);
  $('externalOrigin').focus({ preventScroll: true });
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
let savedParameters = null;
let lastInFlight = 0;
let lastSourceWait = 0;
let pollFailed = false;
let lastRender = '';
let lastRenderedView = '';
let lastRenderedRevision = -1;
const pendingActions = new Set();

function selectJob(id) {
  job = id;
  storeJob(id);
  page = 1;
  externalSearchId = undefined;
  $('externalSearch').hidden = true;
  lastStatus = null;
  savedParameters = null;
  lastInFlight = 0;
  lastSourceWait = 0;
  pollFailed = false;
  lastRender = lastRenderedView = '';
  lastRenderedRevision = -1;
  $('searchProgress').hidden = $('resultsToolbar').hidden = $('resultsTrip').hidden = $('pagination').hidden = true;
  err();
  setText('coverage', '');
}

function syncActions(status) {
  const pending = pendingActions.has(job);
  $('cancel').hidden = status !== 'running';
  $('resume').hidden = !status || status === 'running' || status === 'complete';
  $('cancel').disabled = $('cancel').hidden || pending;
  $('resume').disabled = $('resume').hidden || pending;
  $('refreshPrices').hidden = !savedParameters || !status || status === 'running' || lastInFlight > 0;
  $('refreshPrices').disabled = $('refreshPrices').hidden || pending || $('search').disabled || lastSourceWait > 0;
}

function priceComparison(j) {
  if (j.status !== 'complete' || !j.parameters?.previous_search_id) return '';
  if (j.previous_best_price == null) return j.best_price == null ? '' : 'Prima nessuna offerta';
  if (j.best_price == null) return 'Prima ' + money(j.previous_best_price);
  const delta = Math.round((j.best_price - j.previous_best_price) * 100) / 100;
  if (!delta) return 'Minimo invariato';
  return (delta > 0 ? '+' : '−') + money(Math.abs(delta)) + ' rispetto a prima';
}

function updateResults(j, viewKey, viewDirect) {
  // Progress-only revisions must leave offer controls and links in place.
  const renderKey = JSON.stringify([viewKey, j.results, j.results.length ? null : j.status]);
  if (renderKey === lastRender) return;
  lastRender = renderKey;
  const list = $('results');
  if (!j.results.length) {
    if (j.status === 'running') {
      list.innerHTML = emptyResults('Ricerca in corso', 'Le offerte vengono mostrate man mano che arrivano.');
    } else if (j.status !== 'complete') {
      list.innerHTML = emptyResults('Avanzamento salvato', 'Scegli Riprendi per verificare le richieste rimanenti.');
    } else if (viewDirect) {
      list.innerHTML = emptyResults('Nessun volo diretto verificato', 'Disattiva il filtro per vedere tutte le offerte disponibili.');
    } else if (j.parameters?.max_price != null) {
      list.innerHTML = emptyResults('Nessuna offerta entro il budget', 'Modifica il prezzo massimo per ampliare la ricerca.', true);
    } else {
      list.innerHTML = emptyResults('Nessuna offerta trovata', 'Prova a cambiare le date o aggiungi altri aeroporti.', true);
    }
    return;
  }

  const cards = [...list.querySelectorAll('.offer')];
  const expanded = new Set(cards.filter(card => card.querySelector('details').open).map(card => card.dataset.offerKey));
  const active = document.activeElement;
  const focusedKey = active?.closest('.offer')?.dataset.offerKey;
  list.innerHTML = j.results.map(card).join('');
  if (!expanded.size && !focusedKey) return;
  for (const offer of list.querySelectorAll('.offer')) {
    const key = offer.dataset.offerKey;
    if (expanded.has(key)) offer.querySelector('details').open = true;
    if (key === focusedKey) {
      const control = active.matches('summary') ? 'summary' : `a[data-leg="${active.dataset.leg}"]`;
      offer.querySelector(control)?.focus({ preventScroll: true });
    }
  }
}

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
  const retrySec = Math.ceil(j.callback_wait_seconds || 0);
  const inFlightNote = inFlight > 0 ? ` · ${inFlight} in volo` : '';
  const waitKind = j.source_wait_source === 'provider_retry_after' ? 'Retry-After fonte' : 'pausa interna';
  const deferredOnly = j.status === 'blocked' && j.block_code === 'deferred_keys_remaining';
  let statusLabel = deferredOnly ? 'Risultati parziali' : states[j.status] || j.status;
  if (j.status === 'running' && retrySec > waitSec) {
    statusLabel = 'Errore temporaneo di Google Flights · ripresa automatica tra ' + duration(retrySec);
  } else if (j.status === 'running' && waitSec > 0) {
    statusLabel = 'Attesa della fonte · ripresa tra ' + duration(waitSec);
  } else if (j.status === 'blocked' && waitSec > 0) {
    statusLabel += ' · attesa ' + duration(waitSec) + ' (' + waitKind + ')';
  }
  const cacheNote = j.cached && !j.parameters?.refresh_prices ? ` · ${number.format(j.cached)} da cache` : '';
  setText('status', `${statusLabel} · ${number.format(j.done)}/${number.format(j.total_tasks)} richieste${inFlightNote}${cacheNote}`);

  const statusChanged = lastStatus !== null && lastStatus !== j.status;
  lastStatus = j.status;
  lastInFlight = inFlight;
  lastSourceWait = waitSec;
  pollFailed = false;

  $('searchProgress').hidden = $('resultsToolbar').hidden = false;
  $('searchProgress').dataset.state = j.status;
  setText('bestPrice', j.best_price == null ? '—' : money(j.best_price));
  setText('priceChange', priceComparison(j));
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
    : 'In ordine di prezzo · Budget massimo ' + money(budget));
  setText('completion', Math.round((j.done / (j.total_tasks || 1)) * 100) + '%');
  setText('eta',
    j.status === 'complete'
      ? 'Completata'
      : j.status === 'running'
        ? retrySec > waitSec ? 'Ripresa tra ' + duration(retrySec) : duration(j.eta_seconds)
        : inFlight > 0
          ? 'In chiusura'
          : waitSec > 0
            ? 'Attesa ' + duration(waitSec)
            : 'In pausa');
  setText('error', j.error || (j.status === 'blocked' ? j.block_reason || '' : ''));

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

  setText('coverage', j.partial_coverage
    ? j.partial_coverage_reason ||
      `Copertura parziale: escluse ${j.uncertain_excluded || 0} combinazioni con ordine temporale incerto.`
    : '');
  $('progress').max = j.total_tasks || 1;
  $('progress').value = j.done;
  syncActions(j.status);
  showExternalSearch(j);

  updateResults(j, viewKey, viewDirect);

  const pageSize = j.page_size ?? PAGE_SIZE;
  $('prev').disabled = viewPage <= 1;
  $('next').disabled = viewPage * pageSize >= j.total_results;
  setText('pageText', j.total_results ? 'Pagina ' + viewPage + ' di ' + Math.ceil(j.total_results / pageSize) : '');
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
  if (!options.fromTimer) $('results').setAttribute('aria-busy', 'true');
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
    if (restoreCriteria && j.parameters?.start) loadCriteria(j.parameters);
    applyJobView(j, id, requestedPage, requestedDirect);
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
      err(e);
    }
  } finally {
    if (seq === pollSeq) {
      activePollKey = null;
      $('results').removeAttribute('aria-busy');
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
  try {
    $('search').disabled = true;
    syncActions(lastStatus);
    $('searchLabel').textContent = 'Preparazione ricerca…';
    if (!refreshFrom) await estimate(frozen, true);
    const j = await api('searches', frozen);
    if (refreshFrom && refreshFrom !== job) return history();
    selectJob(j.id);
    if (!$('direct').checked) applyJobView(j, j.id, 1, false);
    else $('results').innerHTML = emptyResults('Caricamento delle offerte', 'Aggiornamento delle offerte con il filtro attivo.');
    jumpToResults();
    await Promise.all([poll(), history()]);
  } catch (e) {
    if (!refreshFrom) formError(e);
    else if (refreshFrom === job) err(e);
  } finally {
    $('search').disabled = false;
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

for (const action of ['cancel', 'resume']) {
  $(action).onclick = async () => {
    const targetJob = job;
    if (!targetJob || pendingActions.has(targetJob)) return;
    pendingActions.add(targetJob);
    syncActions(lastStatus);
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
      if (page !== 1 || $('direct').checked || updated.status === 'running' || (updated.in_flight || 0) > 0) {
        await Promise.all([poll(), history()]);
      } else {
        await history();
      }
    } catch (e) {
      if (targetJob === job) err(e);
    } finally {
      pendingActions.delete(targetJob);
      if (targetJob === job) syncActions(lastStatus);
    }
  };
}

$('prev').onclick = () => {
  if (page > 1) {
    page--;
    poll();
    $('resultsToolbar').scrollIntoView({ block: 'start' });
  }
};

$('next').onclick = () => {
  page++;
  poll();
  $('resultsToolbar').scrollIntoView({ block: 'start' });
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

let historySeq = 0;
let historyKey = '';

function routeSummary(p) {
  return ROUTE_FIELDS.map(id => p.route_labels?.[id] || p[id].join(', ')).join(' → ');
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
      if (label && !airportByCode.size) {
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
        const p = j.parameters;
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'history-row';
        if (j.id === job) b.setAttribute('aria-current', 'true');
        const budget = p.max_price == null ? '' : 'Fino a ' + money(p.max_price);
        const started = j.started_at ? 'Avviata il ' + localTime.format(j.started_at * 1000) : '';
        const info = [dateRange(p.start, p.end), states[j.status] || j.status, budget, started].filter(Boolean).join(' · ');
        b.innerHTML = `<strong>${esc(routeSummary(p))}</strong><small>${esc(info)}</small>`;
        b.onclick = () => {
          selectJob(j.id);
          loadCriteria(p);
          $('results').innerHTML = emptyResults('Caricamento delle offerte', 'Apertura della ricerca salvata.');
          $('historyPanel').hidePopover();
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

function indexAirports(rows) {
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
      for (const code of codes) namesByCode.get(code).push(...names);
    }
  }

  for (const airport of rows) {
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
    addPlace('Paese', italian.of(country), codes, [english.of(country), ...(countryAliases[country] || [])]);
  }
  for (const [label, members, ...aliases] of metroAreas) {
    const codes = members.split(' ').filter(code => airportByCode.has(code));
    if (!codes.length) continue;
    addPlace('Città', label, codes, aliases);
    for (const code of codes) airportAliases[code] ??= label;
  }
  for (const [key, { label, regions }] of cities) {
    if (placeByName.has(key)) continue;
    // Homonyms in different regions must be selected explicitly.
    for (const [region, members] of regions) {
      const codes = [...members];
      const name = regions.size === 1 ? label : `${label} (${region})`;
      addPlace('Città', name, codes);
    }
  }
  airportIndex = rows.map(airport => {
    const names = [...namesByCode.get(airport.iata), searchable(airport.city)];
    const name = searchable(airport.name);
    const terms = [...names, name].join(' ').split(' ');
    return { airport, code: airport.iata.toLowerCase(), names, name, terms };
  });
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
  const matches = [];
  for (const place of placeIndex) {
    if (!place.names.some(name => name.startsWith(key)) || place.codes.every(code => excluded.has(code))) continue;
    matches.push({ ...place, rank: place.names.includes(key) ? 0 : 2 });
  }
  for (const { airport, code, names, name, terms } of airportIndex) {
    if (excluded.has(airport.iata)) continue;
    let rank;
    if (code === key || names.includes(key)) rank = 1;
    else if (code.startsWith(key)) rank = 3;
    else if (names.some(value => value.startsWith(key))) rank = 4;
    else if (name.startsWith(key)) rank = 5;
    else if (words.every(word => terms.some(term => term.startsWith(word)))) rank = 6;
    else continue;
    matches.push({ airport, label: airport.iata, rank });
  }
  return matches.sort((a, b) => a.rank - b.rank).slice(0, 7);
}

function suggestionHtml({ airport, kind, codes, label }) {
  const title = airport ? airport.city || airport.name : label;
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
    input.value = [...new Set((prefix + match.label + suffix).split(',')
      .map(value => value.trim()).filter(Boolean))].join(', ');
    close();
    criteriaChanged();
    updateRoutePreview(id);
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
ROUTE_FIELDS.forEach(updateRoutePreview);
poll();
history();

if (window.L && typeof createAirportMap === 'function') {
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
} else {
  $('map').textContent = 'Mappa non disponibile';
  for (const id of ['browseTool', 'circleTool', 'polygonTool', 'side']) $(id).disabled = true;
  $('mapHint').textContent = 'Puoi scegliere gli aeroporti nei campi di ricerca.';
}

const catalogReady = api('airports')
  .then(rows => {
    indexAirports(rows);
    const count = new Intl.NumberFormat('it-IT', { useGrouping: 'always' }).format(rows.length);
    $('catalog').textContent = count + ' aeroporti nel catalogo';
    ROUTE_FIELDS.forEach(updateRoutePreview);
    if (airportFields[document.activeElement?.id]) {
      airportFields[document.activeElement.id].show();
    }
    airportMap?.refreshRoutes();
  })
  .catch(() => {
    $('catalog').textContent = 'Catalogo non disponibile. Puoi inserire i codici IATA nei campi di ricerca.';
  });
