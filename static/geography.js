// Keep the full Natural Earth dataset off the main thread. Leaflet only
// receives paths intersecting the padded viewport, at screen resolution.
let dataset;
let latest;
let sentLabels = false;

function indexShape(paths) {
  let west = Infinity, north = -Infinity, east = -Infinity, south = Infinity;
  const ring = paths?.[0];
  if (!ring?.length) return { paths: [], west, north, east, south };
  for (const [x, y] of ring) {
    if (x < west) west = x;
    if (x > east) east = x;
    if (y < south) south = y;
    if (y > north) north = y;
  }
  return { paths, west, north, east, south };
}

async function load() {
  const response = await fetch('/static/world.json');
  if (!response.ok) throw new Error('Cartografia non disponibile');
  const { land, rivers, countries, places } = await response.json();
  return {
    land: land.flatMap(shape => shape.type === 'Polygon' ? [shape.coordinates] : shape.coordinates).map(indexShape),
    rivers: rivers.flatMap(shape => shape.type === 'LineString' ? [shape.coordinates] : shape.coordinates)
      .map(path => indexShape([path])),
    countries, places,
  };
}

function visible(shapes, view, polygon) {
  const tolerance = 360 * .36 / (256 * 2 ** view.zoom);
  const result = [];
  for (const { west, north, east, south, paths } of shapes) {
    if (west > view.east || east < view.west || south > view.north || north < view.south) continue;
    const latTolerance = tolerance * Math.cos(Math.min(85, Math.max(Math.abs(south), Math.abs(north))) * Math.PI / 180);
    if (east - west < tolerance && north - south < latTolerance) continue;
    const rings = [];
    for (const path of paths) {
      const points = [];
      let prevX = Infinity, prevY = Infinity;
      for (let i = 0; i < path.length; i++) {
        const [x, y] = path[i];
        if (i < path.length - 1 && Math.abs(x - prevX) < tolerance && Math.abs(y - prevY) < latTolerance) continue;
        points.push([y, x]);
        prevX = x;
        prevY = y;
      }
      if (points.length >= (polygon ? 4 : 2)) rings.push(points);
    }
    if (rings.length) result.push(polygon ? rings : rings[0]);
  }
  return result;
}

self.onmessage = async ({ data: view }) => {
  latest = view;
  try {
    const world = await (dataset ??= load());
    if (latest !== view) return;
    const labels = sentLabels ? {} : { countries: world.countries, places: world.places };
    self.postMessage({
      view, land: visible(world.land, view, true), rivers: visible(world.rivers, view, false), ...labels,
    });
    sentLabels = true;
  } catch {
    dataset = null;
    self.postMessage({ failed: true });
  }
};
