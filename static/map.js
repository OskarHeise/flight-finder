const DEFAULT_RADIUS = 150;

function nearestLongitude(longitude, reference) {
  return longitude + 360 * Math.round((reference - longitude) / 360);
}

function polygonContains(points, point) {
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const a = points[j];
    const b = points[i];
    const cross = (point.y - a.y) * (b.x - a.x) - (point.x - a.x) * (b.y - a.y);
    if (Math.abs(cross) < 1e-8 &&
        point.x >= Math.min(a.x, b.x) && point.x <= Math.max(a.x, b.x) &&
        point.y >= Math.min(a.y, b.y) && point.y <= Math.max(a.y, b.y)) {
      return true;
    }
    if ((a.y > point.y) !== (b.y > point.y) &&
        point.x < a.x + (b.x - a.x) * (point.y - a.y) / (b.y - a.y)) {
      inside = !inside;
    }
  }
  return inside;
}

function loadBasemap(map, visibleAirports, routePoints) {
  const mapElement = map.getContainer();
  const retry = document.getElementById('retryMap');
  const geographyPane = map.createPane('geography');
  geographyPane.style.zIndex = '220';
  const renderer = L.canvas({ pane: 'geography', padding: 0.3 });
  const landStyle = {
    renderer, interactive: false, smoothFactor: .9, color: '#b8cce1', opacity: .9, weight: 1,
    fillColor: '#fff', fillOpacity: 1,
  };
  const riverStyle = { renderer, interactive: false, color: '#9ddaff', weight: 1, opacity: .85 };
  const land = L.polygon([], landStyle).addTo(map);
  const rivers = L.polyline([], riverStyle).addTo(map);
  const fallbackLayers = L.layerGroup().addTo(map);
  let data;
  let worker;
  let viewId = 0;
  let requested;
  let loadingTimeout;
  let labelFrame;
  const labelPane = map.createPane('mapLabels');
  labelPane.style.zIndex = '350';
  labelPane.setAttribute('aria-hidden', 'true');
  const labels = new Map();

  function renderLabels() {
    labelFrame = 0;
    if (!data) return;
    const visible = new Set();
    const bounds = map.getBounds();
    const south = bounds.getSouth();
    const north = bounds.getNorth();
    const west = bounds.getWest();
    const east = bounds.getEast();
    const zoom = map.getZoom();
    const size = map.getSize();
    const occupied = [];
    for (const airport of visibleAirports()) {
      if (airport.lat < south || airport.lat > north || airport.lon < west || airport.lon > east) continue;
      const { x, y } = map.latLngToContainerPoint([airport.lat, airport.lon]);
      occupied.push([x - 49, y - 16, x + 49, y + 16]);
    }
    // Keep place names clear of the flight paths and map controls.
    for (const point of routePoints) {
      const { x, y } = map.latLngToContainerPoint(point);
      occupied.push([x - 6, y - 6, x + 6, y + 6]);
    }
    occupied.push([0, 0, 205, 51], [size.x - 55, 0, size.x, 55], [size.x - 55, size.y - 110, size.x, size.y]);
    function add(label, lat, lng, type) {
      if (lat < south || lat > north || lng < west || lng > east) return;
      const { x, y } = map.latLngToContainerPoint([lat, lng]);
      const halfWidth = label.length * (type === 'country' ? 3.8 : 3.15) + 5;
      if (x < halfWidth || x > size.x - halfWidth || y < 18 || y > size.y - 20) return;
      const box = [x - halfWidth, y - 8, x + halfWidth, y + 8];
      if (occupied.some(([l, t, r, b]) => box[0] < r && box[1] < b && box[2] > l && box[3] > t)) return;
      occupied.push(box);

      const key = [label, lat, lng].join('|');
      visible.add(key);
      if (labels.has(key)) return;
      const name = document.createElement('span');
      name.textContent = label;
      const icon = L.divIcon({ className: 'geo-label ' + type, html: name, iconSize: [0, 0] });
      labels.set(key, L.marker([lat, lng], { pane: 'mapLabels', icon, interactive: false, keyboard: false }).addTo(map));
    }

    if (zoom < 10) {
      for (const [label, lat, lng, minZoom] of data.countries) {
        if (minZoom <= zoom - 1) add(label, lat, lng, 'country');
      }
    }
    const minPopulation = zoom < 5 ? 2_500_000 : zoom < 6 ? 500_000 : zoom < 8 ? 100_000 : 0;
    for (const [label, lat, lng, population, capital] of data.places) {
      if (population >= minPopulation || (zoom >= 5 && capital)) add(label, lat, lng, 'city');
    }
    for (const [key, marker] of labels) {
      if (!visible.has(key)) {
        marker.remove();
        labels.delete(key);
      }
    }
  }

  function scheduleLabels() {
    if (!labelFrame) labelFrame = requestAnimationFrame(renderLabels);
  }

  function updateGeography() {
    if (!worker) return;
    const bounds = map.getBounds();
    const zoom = map.getZoom();
    if (requested?.zoom === zoom && requested.bounds.contains(bounds)) return;
    const area = bounds.pad(.4);
    requested = { bounds: area, zoom };
    worker.postMessage({ id: ++viewId, zoom, west: area.getWest(), east: area.getEast(), north: area.getNorth(), south: area.getSouth() });
  }

  function finish(ok) {
    clearTimeout(loadingTimeout);
    retry.hidden = ok;
    mapElement.setAttribute('aria-busy', 'false');
    if (!ok) {
      worker?.terminate();
      worker = null;
    }
  }

  async function fallback() {
    // Older or restricted browsers can still use the local vector map.
    worker?.terminate();
    worker = null;
    const abortController = window.AbortController ? new window.AbortController() : null;
    clearTimeout(loadingTimeout);
    loadingTimeout = abortController ? setTimeout(() => abortController.abort(), 12000) : null;
    try {
      const response = await fetch('/static/world.json', abortController ? { signal: abortController.signal } : undefined);
      if (!response.ok) throw new Error();
      const world = await response.json();
      land.setLatLngs([]);
      rivers.setLatLngs([]);
      fallbackLayers.clearLayers();
      L.geoJSON(world.land, landStyle).addTo(fallbackLayers);
      L.geoJSON(world.rivers, riverStyle).addTo(fallbackLayers);
      data = world;
      scheduleLabels();
      finish(true);
    } catch {
      finish(false);
    }
  }

  function reload() {
    clearTimeout(loadingTimeout);
    worker?.terminate();
    worker = null;
    fallbackLayers.clearLayers();
    mapElement.setAttribute('aria-busy', 'true');
    retry.hidden = true;
    requested = null;
    try {
      worker = new Worker('/static/geography.js');
      loadingTimeout = setTimeout(() => finish(false), 12000);
      worker.onerror = event => {
        event.preventDefault();
        fallback();
      };
      worker.onmessage = ({ data: result }) => {
        if (result.failed) return finish(false);
        if (result.countries) data = { countries: result.countries, places: result.places };
        if (result.view.id !== viewId) return;
        land.setLatLngs(result.land);
        rivers.setLatLngs(result.rivers);
        scheduleLabels();
        finish(true);
      };
      updateGeography();
    } catch {
      fallback();
    }
  }

  map.attributionControl.addAttribution('<a href="https://www.naturalearthdata.com/" target="_blank" rel="noopener noreferrer">Natural Earth</a>');
  map.on('moveend routerender', scheduleLabels);
  map.on('moveend', updateGeography);
  reload();
  return reload;
}

function createAirportMap({ airports, getCodes, setCodes }) {
  const el = id => document.getElementById(id);
  const styles = getComputedStyle(el('map'));
  const colors = {
    origins: styles.getPropertyValue('--origin').trim() || '#1755e8',
    destinations: styles.getPropertyValue('--destination').trim() || '#0076b4',
  };
  const sides = Object.keys(colors);
  const browseHint = window.matchMedia('(pointer: coarse)').matches
    ? 'Usa due dita per lo zoom. Disegna un’area per scegliere gli aeroporti.'
    : el('mapHint').textContent;
  const width = el('map').clientWidth;
  const motion = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const map = L.map('map', {
    zoomAnimation: motion, fadeAnimation: motion, markerZoomAnimation: motion, inertia: motion,
    zoomControl: false, scrollWheelZoom: true, doubleClickZoom: false, minZoom: 2, maxZoom: 12, zoomSnap: 0.5,
    maxBounds: [[-85, -180], [85, 180]],
  }).setView([44.8, 7.7], width < 300 ? 4 : width < 500 ? 4.5 : 5);
  map.attributionControl.setPrefix(false);
  // The trip options and estimates can resize the map without a window resize.
  if (window.ResizeObserver) {
    let resizeFrame = 0;
    new ResizeObserver(() => {
      if (resizeFrame) return;
      resizeFrame = requestAnimationFrame(() => {
        resizeFrame = 0;
        map.invalidateSize({ animate: false });
      });
    }).observe(el('map'));
  }
  L.control.zoom({ position: 'bottomright', zoomInTitle: 'Ingrandisci', zoomOutTitle: 'Riduci' }).addTo(map);

  const routeLayers = L.layerGroup().addTo(map);
  const denseMarkers = L.canvas({ padding: .3 });
  const routePoints = [];
  const draftLayer = L.layerGroup().addTo(map);
  const areas = {};
  const areaLayers = {};
  const radiusBySide = { origins: DEFAULT_RADIUS, destinations: DEFAULT_RADIUS };
  let mode = 'browse';
  let vertices = [];
  let previewLine = null;
  let routeKey = '';

  const side = () => el('side').value;
  const selectedAirports = id => [...new Set(getCodes(id))].map(code => airports.get(code)).filter(Boolean);

  function arc(start, end) {
    const from = map.project([start.lat, start.lon], 0);
    const to = map.project([end.lat, nearestLongitude(end.lon, start.lon)], 0);
    const bend = Math.hypot(to.x - from.x, to.y - from.y) * 0.18;
    return Array.from({ length: 25 }, (_, i) => {
      const t = i / 24;
      return map.unproject([
        from.x + t * (to.x - from.x),
        from.y + t * (to.y - from.y) - 4 * bend * t * (1 - t),
      ], 0);
    });
  }

  function refreshRoutes(force = false) {
    const origins = selectedAirports('origins');
    const destinations = selectedAirports('destinations');
    const key = JSON.stringify([origins.map(airport => airport.iata), destinations.map(airport => airport.iata)]);
    if (!force && key === routeKey) return;
    routeKey = key;
    routeLayers.clearLayers();
    routePoints.length = 0;
    const showCodes = origins.length + destinations.length <= 10;
    const labelBoxes = [];
    const planes = [];

    if (origins.length * destinations.length <= 8) {
      for (const origin of origins) {
        for (const destination of destinations) {
          if (origin.iata === destination.iata) continue;
          const path = arc(origin, destination);
          const offsets = [0];
          if (path.at(-1).lng > 180) offsets.push(-360);
          if (path.at(-1).lng < -180) offsets.push(360);
          for (const offset of offsets) {
            const line = path.map(({ lat, lng }) => L.latLng(lat, lng + offset));
            routePoints.push(...line);
            L.polyline(line, {
              color: '#101217', opacity: .85, weight: 2.4, dashArray: '5 7', interactive: false,
              className: force ? '' : 'route-arc',
            }).addTo(routeLayers);
            const middle = line[Math.floor(line.length / 2)];
            const point = map.project(middle);
            const delta = map.project(path.at(-1)).subtract(map.project(path[0]));
            if (delta.distanceTo([0, 0]) < 115 || planes.some(p => p.distanceTo(point) < 44)) continue;
            planes.push(point);
            const angle = Math.atan2(delta.y, delta.x) * 180 / Math.PI + 45;
            const icon = L.divIcon({
              className: 'route-plane', iconSize: [26, 26],
              html: `<svg aria-hidden="true" style="transform:rotate(${angle}deg)"><use href="#i-plane"/></svg>`,
            });
            L.marker(middle, { icon, interactive: false, keyboard: false }).addTo(routeLayers);
          }
        }
      }
    }

    for (const [id, rows] of [['origins', origins], ['destinations', destinations]]) {
      for (const airport of rows) {
        const color = colors[id];
        const point = [airport.lat, airport.lon];
        const renderer = showCodes ? undefined : denseMarkers;
        L.circleMarker(point, {
          renderer, radius: showCodes ? 9 : 6, color, weight: 1, opacity: 0.35,
          fillColor: color, fillOpacity: 0.2, interactive: false,
        }).addTo(routeLayers);
        const airportDot = L.circleMarker(point, {
          renderer, radius: showCodes ? 4.5 : 3, color: '#fff', weight: 1.5, fillColor: color, fillOpacity: 1,
        }).addTo(routeLayers);
        const { x, y } = map.latLngToLayerPoint(point);
        const preferred = id === 'origins' ? ['right', 'left'] : ['left', 'right'];
        const boxes = {
          left: [x - 50, y - 13, x - 7, y + 13],
          right: [x + 7, y - 13, x + 50, y + 13],
          top: [x - 22, y - 34, x + 22, y - 7],
          bottom: [x - 22, y + 7, x + 22, y + 34],
        };
        const direction = showCodes && [...preferred, 'top', 'bottom'].find(key => {
          const [l, t, r, b] = boxes[key];
          return !labelBoxes.some(([left, top, right, bottom]) => l < right && t < bottom && r > left && b > top);
        });
        if (direction) labelBoxes.push(boxes[direction]);
        const label = document.createElement('span');
        label.textContent = direction ? airport.iata : [airport.iata, airport.city].filter(Boolean).join(' · ');
        airportDot.bindTooltip(label, {
          permanent: Boolean(direction), direction: direction || 'auto',
          className: 'airport-map-label ' + id,
        });
      }
    }
    el('fitAirports').disabled = origins.length + destinations.length === 0;
    map.fire('routerender');
  }

  function renderArea(id) {
    if (areaLayers[id]) map.removeLayer(areaLayers[id]);
    const area = areas[id];
    if (!area) {
      delete areaLayers[id];
      return;
    }
    const layers = L.layerGroup().addTo(map);
    areaLayers[id] = layers;
    const style = {
      color: colors[id], weight: 2, fillOpacity: 0.14, dashArray: '6 5', interactive: false,
    };
    if (area.type === 'polygon') {
      L.polygon(area.vertices, style).addTo(layers).bringToBack();
      return;
    }

    L.circle(area.center, { ...style, radius: area.radius * 1000 }).addTo(layers).bringToBack();
    const marker = L.marker(area.center, {
      draggable: true,
      title: 'Trascina per spostare il cerchio',
      alt: 'Centro del cerchio, trascina per spostare',
      icon: L.divIcon({ className: 'area-handle ' + id, iconSize: [20, 20] }),
    }).addTo(layers);
    marker.on('dragend', () => {
      el('side').value = id;
      resetDraft();
      commitArea(id, { ...area, center: marker.getLatLng() });
    });
  }

  function commitArea(id, area) {
    let contains;
    if (area.type === 'circle') {
      contains = airport => map.distance(area.center, [airport.lat, airport.lon]) <= area.radius * 1000;
    } else {
      const points = area.vertices.map(vertex => map.project(vertex, 0));
      const reference = area.vertices.reduce((sum, vertex) => sum + vertex.lng, 0) / area.vertices.length;
      contains = airport => polygonContains(
        points, map.project([airport.lat, nearestLongitude(airport.lon, reference)], 0),
      );
    }
    const codes = [...airports.values()].filter(contains).map(airport => airport.iata);
    areas[id] = { ...area, codes };
    setCodes(id, codes);
    renderArea(id);
    renderTools();
    refreshRoutes();
  }

  function resetDraft() {
    vertices = [];
    previewLine = null;
    draftLayer.clearLayers();
  }

  function canClosePolygon() {
    if (vertices.length < 3) return false;
    const [a, b, ...rest] = vertices.map(vertex => map.project(vertex, 0));
    return rest.some(p => Math.abs((b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x)) > 1e-8);
  }

  function renderDraft() {
    draftLayer.clearLayers();
    previewLine = null;
    const color = colors[side()];
    if (vertices.length > 1) {
      L.polyline(vertices, { color, weight: 2, interactive: false }).addTo(draftLayer);
    }
    for (const vertex of vertices) {
      L.circleMarker(vertex, {
        radius: 4, color, fillColor: '#fff', fillOpacity: 1, weight: 2, interactive: false,
      }).addTo(draftLayer);
    }
  }

  function renderTools() {
    const circle = mode === 'circle';
    const id = side();
    const area = areas[id];
    el('map').classList.toggle('drawing-map', mode !== 'browse');
    for (const [tool, value] of [['browseTool', 'browse'], ['circleTool', 'circle'], ['polygonTool', 'polygon']]) {
      el(tool).classList.toggle('active', mode === value);
      el(tool).setAttribute('aria-pressed', mode === value);
    }
    el('radiusControl').hidden = !circle;
    el('radius').value = radiusBySide[id];
    el('radius').setAttribute('aria-valuetext', radiusBySide[id] + ' km');
    el('radiusText').textContent = radiusBySide[id] + ' km';
    el('polygonActions').hidden = mode !== 'polygon' || !vertices.length;
    el('undoVertex').disabled = !vertices.length;
    el('finishPolygon').disabled = !canClosePolygon();
    el('clearArea').hidden = el('clearArea').disabled = !area && !vertices.length;
    el('clearArea').textContent = vertices.length ? 'Annulla disegno' : 'Rimuovi area';
    el('mapHint').textContent = circle
      ? 'Tocca la mappa o premi Invio per posizionare il cerchio. Trascina il centro per spostarlo.'
      : mode === 'polygon'
        ? 'Aggiungi almeno tre vertici sulla mappa, poi scegli Chiudi area.'
        : browseHint;
    if (airports.size) {
      const count = area?.codes.length;
      const label = count == null
        ? airports.size.toLocaleString('it-IT', { useGrouping: 'always' }) + ' aeroporti nel catalogo'
        : `${count.toLocaleString('it-IT')} ${count === 1 ? 'aeroporto' : 'aeroporti'} nell’area ${id === 'origins' ? 'di partenza' : 'di destinazione'}`;
      if (el('catalog').textContent !== label) el('catalog').textContent = label;
    }
  }

  function setMode(value) {
    if (mode !== value) resetDraft();
    mode = value;
    renderTools();
  }

  function addPoint(point) {
    if (!airports.size || mode === 'browse') return;
    const id = side();
    if (mode === 'circle') {
      commitArea(id, { type: 'circle', center: point, radius: radiusBySide[id] });
    } else {
      if (vertices.length) point = L.latLng(point.lat, nearestLongitude(point.lng, vertices.at(-1).lng));
      if (vertices.some(vertex => vertex.equals(point))) return;
      vertices.push(point);
      renderDraft();
      renderTools();
    }
  }

  map.on('zoomend', () => refreshRoutes(true));
  map.on('click', event => addPoint(event.latlng));
  map.on('mousemove', event => {
    if (!vertices.length) return;
    const pointer = L.latLng(event.latlng.lat, nearestLongitude(event.latlng.lng, vertices.at(-1).lng));
    const path = [vertices.at(-1), pointer];
    if (previewLine) previewLine.setLatLngs(path);
    else previewLine = L.polyline(path, {
      color: colors[side()], weight: 1, dashArray: '4 5', interactive: false,
    }).addTo(draftLayer);
  });
  el('map').addEventListener('keydown', event => {
    if (event.target !== el('map') || mode === 'browse') return;
    if (event.key === 'Enter') {
      event.preventDefault();
      addPoint(map.getCenter());
    } else if (event.key === 'Backspace' && mode === 'polygon' && vertices.length) {
      event.preventDefault();
      vertices.pop();
      renderDraft();
      renderTools();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      setMode('browse');
    }
  });

  el('browseTool').onclick = () => setMode('browse');
  el('circleTool').onclick = () => setMode('circle');
  el('polygonTool').onclick = () => setMode('polygon');
  el('side').onchange = () => {
    resetDraft();
    setMode(mode === 'browse' ? mode : areas[side()]?.type || mode);
  };
  let radiusFrame;
  el('radius').oninput = () => {
    const label = el('radius').value + ' km';
    el('radiusText').textContent = label;
    el('radius').setAttribute('aria-valuetext', label);
    if (!radiusFrame) radiusFrame = requestAnimationFrame(applyRadius);
  };
  el('radius').onchange = () => {
    if (radiusFrame) {
      cancelAnimationFrame(radiusFrame);
      applyRadius();
    }
  };
  function applyRadius() {
    radiusFrame = null;
    const id = side();
    radiusBySide[id] = Number(el('radius').value);
    const area = areas[id];
    if (area?.type === 'circle') commitArea(id, { ...area, radius: radiusBySide[id] });
    else renderTools();
  }
  el('undoVertex').onclick = () => {
    vertices.pop();
    renderDraft();
    renderTools();
  };
  el('finishPolygon').onclick = () => {
    if (!canClosePolygon()) return;
    const shape = { type: 'polygon', vertices };
    resetDraft();
    commitArea(side(), shape);
  };
  el('clearArea').onclick = () => {
    if (vertices.length) {
      resetDraft();
    } else {
      const id = side();
      const area = areas[id];
      if (!area) return;
      const codes = getCodes(id).filter(code => !area.codes.includes(code));
      setCodes(id, codes);
      delete areas[id];
      renderArea(id);
      refreshRoutes();
    }
    renderTools();
  };
  function revealRoutes(force = false) {
    const points = sides.flatMap(id => selectedAirports(id).map(airport => [airport.lat, airport.lon]));
    if (!points.length) return;
    const bounds = L.latLngBounds(points);
    if (!force && map.getBounds().pad(-.08).contains(bounds)) return;
    map.fitBounds(bounds, { padding: [50, 50], maxZoom: 8, animate: motion });
  }
  el('fitAirports').onclick = () => revealRoutes(true);

  renderTools();
  const reloadBasemap = loadBasemap(map, () => sides.flatMap(selectedAirports), routePoints);
  let refreshFrame;
  return {
    refreshRoutes, revealRoutes, reloadBasemap,
    editRoute(id, reveal = false) {
      // Manual changes detach a drawn area, preventing a later radius change
      // or clear action from silently overriding the user's new airport list.
      if (areas[id]) {
        delete areas[id];
        renderArea(id);
        renderTools();
      }
      if (refreshFrame) cancelAnimationFrame(refreshFrame);
      refreshFrame = requestAnimationFrame(() => {
        refreshFrame = null;
        refreshRoutes();
        if (reveal) revealRoutes();
      });
    },
    swapAreas() {
      [areas.origins, areas.destinations] = [areas.destinations, areas.origins];
      [radiusBySide.origins, radiusBySide.destinations] = [radiusBySide.destinations, radiusBySide.origins];
      resetDraft();
      setMode(mode === 'browse' ? mode : areas[side()]?.type || mode);
      sides.forEach(renderArea);
      refreshRoutes();
    },
    clearAreas() {
      for (const id of sides) {
        delete areas[id];
        renderArea(id);
      }
      setMode('browse');
      refreshRoutes();
      revealRoutes();
    },
  };
}
