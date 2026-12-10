const $ = id => document.getElementById(id);

let airports = [];
let job = localStorage.getItem('flight-job');
let page = 1;
let roundtrip = true;
let map;
const circles = {};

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

function params() {
  return {
    origins: $('origins').value.toUpperCase().split(',').map(x => x.trim()).filter(Boolean),
    destinations: $('destinations').value.toUpperCase().split(',').map(x => x.trim()).filter(Boolean),
    start: $('start').value,
    end: $('end').value,
    min: roundtrip ? +$('min').value : null,
    max: roundtrip ? +$('max').value : null,
    roundtrip,
    alternate: roundtrip ? $('alternate').checked : false,
    openjaw: roundtrip ? $('openjaw').checked : false,
  };
}

function mode(value) {
  roundtrip = Boolean(value);
  $('round').classList.toggle('active', roundtrip);
  $('one').classList.toggle('active', !roundtrip);
  $('stay').hidden = $('options').hidden = !roundtrip;
  $('stay').style.display = roundtrip ? 'grid' : 'none';
}

$('round').onclick = () => mode(true);
$('one').onclick = () => mode(false);

$('swap').onclick = () => {
  const a = $('origins').value;
  $('origins').value = $('destinations').value;
  $('destinations').value = a;
};

for (const b of document.querySelectorAll('[data-days]')) {
  b.onclick = () => {
    const d = new Date($('start').value + 'T12:00:00');
    if (Number.isNaN(+d)) return;
    d.setDate(d.getDate() + Number(b.dataset.days) - 1);
    $('end').value = iso(d);
    document.querySelectorAll('[data-days]').forEach(x => x.classList.toggle('active', x === b));
    estimate().catch(err);
  };
}

let estimateSeq = 0;

async function estimate(explicitParams) {
  const payload = explicitParams ? structuredCloneIfPossible(explicitParams) : params();
  const seq = ++estimateSeq;
  const e = await api('estimate', payload);
  if (seq === estimateSeq) {
    $('estimateText').textContent =
      e.tasks.toLocaleString('it-IT') +
      ' richieste · ' +
      e.cached +
      ' in cache · minimo ' +
      duration(e.minimum_seconds) +
      ' + risposta della fonte';
  }
  return e;
}

function structuredCloneIfPossible(value) {
  return JSON.parse(JSON.stringify(value));
}

$('estimate').onclick = () => estimate().catch(err);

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

let pollSeq = 0;
let activePollKey = null;
let lastStatus = null;
let lastInFlight = 0;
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
  const inFlightNote = inFlight > 0 ? ` · ${inFlight} in volo` : '';
  $('status').textContent =
    (states[j.status] || j.status) +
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
  pollFailed = false;

  $('bestPrice').textContent = j.best_price == null ? '—' : money(j.best_price);
  $('offerCount').textContent = j.total_results.toLocaleString('it-IT');
  $('completion').textContent = Math.round((j.done / (j.total_tasks || 1)) * 100) + '%';
  $('eta').textContent =
    j.status === 'complete'
      ? 'Completata'
      : j.status === 'running'
        ? duration(j.eta_seconds)
        : inFlight > 0
          ? 'In chiusura'
          : 'In pausa';
  $('error').textContent = j.error || '';
  $('coverage').textContent = j.partial_coverage
    ? j.partial_coverage_reason ||
      `Copertura parziale: escluse ${j.uncertain_excluded || 0} combinazioni con ordine temporale incerto.`
    : '';
  $('progress').max = j.total_tasks || 1;
  $('progress').value = j.done;
  $('cancel').disabled = j.status !== 'running';
  $('resume').disabled = ['running', 'complete'].includes(j.status);

  const renderKey = JSON.stringify([viewId, rev, j.done, j.status, viewPage, viewDirect, j.total_results]);
  if (renderKey !== lastRender) {
    lastRender = renderKey;
    $('results').innerHTML = j.results.length
      ? j.results.map(card).join('')
      : `<div class="empty"><span>↗</span><h3>${j.status === 'running' ? 'Stiamo confrontando le possibilità.' : j.error ? 'La fonte non ha risposto correttamente.' : 'Nessuna offerta trovata finora.'}</h3><p>${j.error ? 'Puoi riprendere più tardi senza perdere i risultati acquisiti.' : 'I risultati appariranno qui in ordine di prezzo.'}</p></div>`;
  }

  $('prev').disabled = viewPage <= 1;
  $('next').disabled = viewPage * 30 >= j.total_results;
  $('pageText').textContent = j.total_results ? 'Pagina ' + viewPage + ' di ' + Math.ceil(j.total_results / 30) : '';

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
    const maxPage = Math.max(1, Math.ceil((j.total_results || 0) / 30));
    if (requestedPage > maxPage && j.total_results > 0 && j.results.length === 0) {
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
    $('search').textContent = 'Preparazione ricerca…';
    $('error').textContent = '';
    await estimate(frozen);
    const j = await api('searches', frozen);
    job = j.id;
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
    $('results').scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (e) {
    err(e);
  } finally {
    $('search').disabled = false;
    $('search').innerHTML = 'Trova i voli più economici <span>↗</span>';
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
  if (!document.hidden && job && (lastStatus === 'running' || lastInFlight > 0 || pollFailed)) {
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
        b.textContent =
          j.parameters.origins.join(', ') +
          ' → ' +
          j.parameters.destinations.join(', ') +
          ' · ' +
          date(j.parameters.start) +
          ' · ' +
          (states[j.status] || j.status);
        b.onclick = () => {
          job = j.id;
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
          mode(p.roundtrip);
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

function selection(center) {
  const side = $('side').value;
  const entry = circles[side];
  if (!entry) return;
  const radius = +$('radius').value * 1000;
  entry.circle.setLatLng(center).setRadius(radius);
  entry.radius = radius;
  const selected = airports.filter(a => map.distance(center, [a.lat, a.lon]) <= radius);
  $(side).value = selected.map(a => a.iata).join(', ');
  $('catalog').textContent =
    selected.length + ' aeroporti nel cerchio ' + (side === 'origins' ? 'di partenza' : 'di arrivo') + '.';
  if (entry.dots) map.removeLayer(entry.dots);
  entry.dots = L.layerGroup(
    selected.map(a =>
      L.circleMarker([a.lat, a.lon], {
        radius: 4,
        color: side === 'origins' ? '#14654c' : '#d27b35',
        fillOpacity: 1,
      }).bindTooltip(a.iata + ' · ' + a.city)
    )
  ).addTo(map);
}

if (window.L) {
  map = L.map('map').setView([45, 10], 5);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '© OpenStreetMap contributors',
    maxZoom: 18,
  }).addTo(map);
  map.on('click', e => {
    const side = $('side').value;
    if (!circles[side]) {
      const entry = (circles[side] = {
        circle: L.circle(e.latlng, { radius: 150000, color: side === 'origins' ? '#14654c' : '#d27b35' }).addTo(map),
        marker: L.marker(e.latlng, { draggable: true }).addTo(map),
      });
      entry.marker.on('dragend', () => {
        $('side').value = side;
        $('radius').value = entry.radius / 1000;
        $('radiusText').textContent = $('radius').value + ' km';
        selection(entry.marker.getLatLng());
      });
    }
    circles[side].marker.setLatLng(e.latlng);
    selection(e.latlng);
  });
  $('radius').oninput = () => {
    $('radiusText').textContent = $('radius').value + ' km';
    const e = circles[$('side').value];
    if (e) selection(e.marker.getLatLng());
  };
  $('side').onchange = () => {
    const e = circles[$('side').value];
    if (e) {
      $('radius').value = e.radius / 1000;
      $('radiusText').textContent = e.radius / 1000 + ' km';
    }
  };
  $('clearCircle').onclick = () => {
    const s = $('side').value;
    const e = circles[s];
    if (e) {
      for (const k of ['circle', 'marker', 'dots']) {
        if (e[k]) map.removeLayer(e[k]);
      }
      delete circles[s];
    }
    $('catalog').textContent = 'Cerchio rimosso. Puoi modificare i codici manualmente.';
  };
} else {
  $('map').textContent = 'Mappa non disponibile: inserisci i codici IATA.';
}

api('airports')
  .then(a => {
    airports = a;
    $('catalog').textContent = a.length + ' aeroporti con servizio di linea.';
    const f = document.createDocumentFragment();
    for (const x of a) {
      const o = document.createElement('option');
      o.value = x.iata + ' · ' + x.city + ' · ' + x.name;
      f.append(o);
    }
    $('airports').append(f);
  })
  .catch(e => {
    $('catalog').textContent = e.message + ' · Inserisci i codici IATA manualmente.';
  });

$('add').onclick = () => {
  const input = $('lookup').value.toUpperCase();
  const a = airports.find(item => input.startsWith(item.iata));
  if (!a) return err(new Error('Scegli un aeroporto dal catalogo'));
  const field = $($('side').value);
  field.value = [...new Set([...field.value.split(',').map(x => x.trim()).filter(Boolean), a.iata])].join(', ');
  $('lookup').value = '';
};
