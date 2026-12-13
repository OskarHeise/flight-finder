// Invoked by scripts/check_browser.py against its disposable loopback database.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright-core');
const [url, departure] = process.argv.slice(2);
const screenshotDir = process.env.FLIGHT_FINDER_SCREENSHOTS;
const errors = [];
const shot = async (page, name, locator) => {
  if (!screenshotDir) return;
  const options = { path: path.join(screenshotDir, name + '.png'), animations: 'disabled' };
  if (locator) await page.locator(locator).screenshot(options);
  else await page.screenshot({ ...options, fullPage: true });
};

async function open(browser, width, reducedMotion = 'no-preference') {
  const mobile = width < 600;
  const page = await browser.newPage({
    locale: 'it-IT', viewport: { width, height: mobile ? 844 : 900 },
    isMobile: mobile, hasTouch: mobile, reducedMotion,
  });
  page.setDefaultTimeout(10000);
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', request => {
    if (!request.url().startsWith(url + '/')) errors.push('Unexpected request: ' + request.url());
  });
  await page.goto(url);
  await page.locator('#catalog').filter({ hasText: 'nel catalogo' }).waitFor();
  await page.evaluate(() => document.fonts.ready);
  return page;
}

async function checkWidth(page) {
  const { width, scrollWidth, clipped } = await page.evaluate(() => ({
    width: innerWidth, scrollWidth: document.documentElement.scrollWidth,
    clipped: Array.from(document.querySelectorAll('button, .panel, .offer, .offer-buy, .metrics strong, .price'))
      .filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 2)
      .map(el => el.id || el.className),
  }));
  assert.equal(scrollWidth, width, 'Horizontal page overflow');
  assert.deepEqual(clipped, [], 'Clipped content at width ' + width + ': ' + clipped.join(', '));
}

async function checkMap(page) {
  await page.locator('#mappa').scrollIntoViewIfNeeded();
  await page.locator('.geo-label').first().waitFor({ state: 'attached' });
  await page.locator('#circleTool').click();
  await page.locator('#map').click({ position: { x: 115, y: 120 } });
  await page.locator('#clearArea').waitFor();
  await page.locator('#radius').focus();
  await page.keyboard.press('ArrowRight');
  await page.locator('#radiusText').filter({ hasText: '175 km' }).waitFor();
  await page.locator('#clearArea').click();
  await page.locator('#polygonTool').click();
  for (const [x, y] of [[85, 90], [195, 90], [195, 195]]) {
    await page.locator('#map').click({ position: { x, y } });
  }
  await page.locator('#finishPolygon').click();
  await page.locator('#clearArea').click();
  await page.locator('#browseTool').click();
}

async function checkSearch(page) {
  const requests = [];
  const updates = [];
  page.on('request', req => {
    if (req.method() === 'POST' && req.url() === url + '/api/searches') requests.push(req);
    if (req.url().includes('since=')) updates.push(req);
  });
  await page.fill('#start', departure);
  await page.locator('#start').blur();
  await page.locator('[data-days="7"]').click();
  await page.fill('#budget', '70');
  const begin = Date.now();
  await page.click('#search');
  await page.locator('.offer').first().waitFor();
  console.log('First offer visible after ' + (Date.now() - begin) + ' ms (simulated source)');
  await page.click('#cancel');
  await page.locator('[data-state="cancelled"]#searchProgress').waitFor();
  await page.click('#resume');
  await page.locator('[data-state="complete"]#searchProgress').waitFor();
  await page.locator('#refreshPrices:enabled').waitFor();
  assert.equal(await page.textContent('#completion'), '100%');
  assert.match(await page.textContent('#bestPrice'), /60,00/);
  assert.equal(await page.locator('.offer').count(), 5);
  assert.equal(await page.locator('.offer.cheapest').count(), 1);
  assert.match(await page.locator('.offer .breakdown').first().textContent(), /30,00.*30,00/);
  assert.equal(requests.length, 1);
  assert.match(requests[0].headers()['idempotency-key'], /^[0-9a-f-]{32,36}$/);
  assert.ok(updates.length > 0, 'No long poll sent');
  await page.locator('.offer-details > summary').first().click();
  await shot(page, 'results', '#offerte');
  await page.click('#next');
  await page.locator('#pageText').filter({ hasText: 'Pagina 2' }).waitFor();
  await page.check('#direct');
  await page.locator('#pageText').filter({ hasText: 'Pagina 1' }).waitFor();
  const within = Number(await page.textContent('#offerCount'));
  await page.check('#expandBudget');
  await page.waitForFunction(count => Number(document.querySelector('#offerCount').textContent) > count, within);
  assert.equal(requests.length, 1, 'Result filters should never call the provider');
  await page.uncheck('#direct');
  await page.locator('#results:not([aria-busy])').waitFor();
  await page.click('#editTrip');
  await page.click('#one');
  await page.locator('[data-days="1"]').click();
  await page.check('#direct');
  await page.click('#search');
  await page.locator('#results .offer:not(.offer-split)').first().waitFor();
  await page.locator('#searchProgress[data-state="complete"]').waitFor();
  await page.locator('#refreshPrices:enabled').waitFor();
  await page.click('#refreshPrices');
  await page.locator('#priceChange').filter({ hasText: 'Minimo invariato' }).waitFor();
  assert.equal(requests.length, 3);
  await page.click('#historyToggle');
  await page.locator('.history-row').nth(2).waitFor();
  await shot(page, 'history');
  await page.locator('.history-row').nth(2).click();
  await page.locator('.offer-split').first().waitFor();
  assert.equal(await page.locator('#historyPanel').isVisible(), false);
  assert.equal(await page.inputValue('#budget'), '70');
  assert.equal(await page.isChecked('#expandBudget'), false);
}

async function run() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, channel: process.env.CHROME_PATH ? undefined : 'chrome' });
  try {
    const page = await open(browser, 1440);
    await page.locator('.geo-label').first().waitFor({ state: 'attached' });
    await checkWidth(page);
    await shot(page, 'desktop');
    await checkSearch(page);
    for (const width of [1920, 1440, 1366, 1280, 1024, 981, 920, 861, 860, 768, 621, 620, 480, 412, 390, 356, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await checkWidth(page);
    }
    await page.close();

    const mobile = await open(browser, 390, 'reduce');
    assert.equal(await mobile.locator('.leaflet-container').count(), 0, 'Map must be lazy below the fold');
    await checkMap(mobile);
    await mobile.locator('#origins').fill('Milano');
    await mobile.locator('#originsSuggestions [role=option]').first().tap();
    assert.match(await mobile.innerText('#originsCities'), /3 aeroporti/);
    await mobile.locator('#destinations').fill('Londra');
    await mobile.keyboard.press('ArrowDown');
    await mobile.keyboard.press('Enter');
    assert.match(await mobile.innerText('#destinationsCities'), /6 aeroporti/);
    await mobile.tap('#swap');
    await mobile.tap('#estimate');
    await mobile.locator('#useFast').waitFor();
    await mobile.tap('#useFast');
    assert.ok(await mobile.isChecked('#splitOnly'));
    await mobile.tap('#historyToggle');
    await mobile.locator('.history-row').last().tap();
    await mobile.locator('.offer-split').first().waitFor();
    assert.equal(await mobile.evaluate(() => document.getAnimations().filter(a => a.playState === 'running').length), 0);
    await checkWidth(mobile);
    await shot(mobile, 'mobile');
    for (const width of [320, 360, 375, 390, 412, 480]) {
      await mobile.setViewportSize({ width, height: 844 });
      await checkWidth(mobile);
      if ([320, 390].includes(width)) await shot(mobile, 'results-' + width, '#offerte');
    }
    await mobile.reload();
    await mobile.locator('.offer-split').first().waitFor();
    await mobile.tap('#search');
    await mobile.locator('#use-cache').waitFor();
    const activeJob = await mobile.evaluate(() => localStorage.getItem('flight-job'));
    await mobile.tap('#use-cache');
    await mobile.locator('#searchProgress[data-state="complete"]').waitFor();
    await mobile.locator('#status').filter({ hasText: 'da cache' }).waitFor();
    assert.equal(await mobile.evaluate(() => localStorage.getItem('flight-job')), activeJob);
    assert.match(await mobile.textContent('#bestPrice'), /60,00/);
    await checkWidth(mobile);
    await mobile.close();
    assert.deepEqual(errors, []);
    console.log('Browser checks passed: live results, cancel/resume, filters, refresh, history, map, mobile and reduced motion');
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
