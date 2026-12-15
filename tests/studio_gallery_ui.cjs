'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright-core');
const base = process.argv[2];

async function checkGallery(browser, width, scale) {
  const page = await browser.newPage({
    viewport: { width, height: 850 }, deviceScaleFactor: scale,
    reducedMotion: width < 500 ? 'reduce' : 'no-preference',
  });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== base || url.pathname === '/studio/search/analyze' ||
        url.searchParams.get('profile') === 'production') {
      errors.push('Unexpected request ' + url.pathname);
      return route.abort();
    }
    return route.continue();
  });
  // Upgrade from a browser profile that had collapsed the old toolbar.
  await page.addInitScript(() => localStorage.setItem('fifty-one-fifty:studio:v1:fixture:search:collapsed', 'true'));
  await page.goto(base + '/studio?profile=fixture');
  const loc = selector => page.locator(selector);
  const waitGrid = () => loc('#grid[aria-busy="false"] .photo-check').first().waitFor();
  await waitGrid();
  assert.equal(await loc('#q').isVisible(), true, 'Search must survive the old collapsed preference');
  const trigger = loc('#filter-toggle');
  const panel = loc('#search-dropdown');
  const bar = loc('#filters');
  const scroller = loc('#gallery-scroll');
  const top = async node => Math.round((await node.boundingBox()).y);
  const originalTop = await top(bar);
  await loc('#grid .photo-check').first().check();
  const uuid = await loc('#grid .identity-link a').first().innerText();
  assert.match(uuid, /^[0-9a-f-]{36}$/i);
  async function screenshot(name) {
    if (width === 1280 && process.env.STUDIO_TEST_SCREENSHOTS) {
      await page.waitForFunction(() => [...document.querySelectorAll('#grid img')]
        .filter(img => img.getBoundingClientRect().top < innerHeight && img.getBoundingClientRect().bottom > 0)
        .every(img => img.complete && img.naturalWidth > 0));
      await page.screenshot({path: path.join(process.env.STUDIO_TEST_SCREENSHOTS, name), animations:'disabled'});
    }
  }
  await screenshot('after-closed.png');
  await scroller.evaluate(el => { el.scrollTop = 420; });
  const position = await scroller.evaluate(el => el.scrollTop);
  assert.ok(position > 0);
  assert.equal(await top(bar), originalTop);
  const gridTop = await top(loc('#grid'));
  await trigger.focus();
  await page.keyboard.press('Enter');
  await panel.waitFor();
  if (width < 500) assert.equal(await panel.evaluate(el => getComputedStyle(el).animationName), 'none');
  await panel.evaluate(el => Promise.all(el.getAnimations().map(animation => animation.finished)));
  assert.equal(await trigger.getAttribute('aria-expanded'), 'true');
  assert.equal(await top(loc('#grid')), gridTop);
  const barBox = await bar.boundingBox();
  assert.ok(await top(panel) >= Math.floor(barBox.y + barBox.height));
  const field = loc('input[name=include]');
  await field.fill('warm');
  await page.keyboard.press('Escape');
  assert.ok(await panel.isHidden());
  assert.ok(await trigger.evaluate(el => el === document.activeElement));
  assert.equal(await scroller.evaluate(el => el.scrollTop), position);
  await scroller.evaluate(el => { el.scrollTop = 0; });
  await trigger.click();
  assert.equal(await field.inputValue(), 'warm');
  await screenshot('after-open.png');
  await loc('#title').click();
  assert.ok(await panel.isHidden());
  assert.ok(await trigger.evaluate(el => el === document.activeElement));
  await trigger.click();
  await page.setViewportSize({width: 390, height: 800});
  const buttonBox = await trigger.boundingBox();
  assert.ok(buttonBox.x >= 0 && buttonBox.x + buttonBox.width <= 390);
  assert.ok(await panel.isVisible());
  await field.focus();
  await page.keyboard.press('Enter');
  await loc('#active-filters').getByRole('button', {name:'Remove All tags filter'}).waitFor();
  await waitGrid();
  assert.equal(await loc('#grid .photo-check').count(), 29);
  assert.equal(await loc('#selection-count').innerText(), '1 selected');
  await trigger.click();
  await loc('#clear').click();
  await waitGrid();
  assert.equal(await field.inputValue(), '');
  assert.equal(await loc('#active-filters .filter-chip').count(), 0);
  assert.equal(await loc('#selection-count').innerText(), '1 selected');
  await page.keyboard.press('Escape');
  for (const sort of ['filename','tags','person','date_added','file_id']) {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === '/studio/search/query');
    await loc('#sort').selectOption(sort);
    assert.equal((await response).status(), 200);
    await waitGrid();
  }
  await loc('#q').fill('tag:warm width>=1 height>=1 file_id>=1');
  await loc('#q').press('Enter');
  await loc('#active-filters .chip-overflow summary').waitFor();
  assert.equal(await loc('.chip-overflow summary').innerText(), '+1 more');
  await loc('.chip-overflow summary').click();
  await loc('#active-filters button[aria-label="Remove file_id rule"]').click();
  await waitGrid();
  await trigger.click();
  await loc('#clear').click();
  await waitGrid();
  await loc('#folders-toggle').click();
  await loc('#branch-tree summary').first().waitFor();
  await loc('#search-by').click();
  for (const reference of ['1', 'demo_landscape_001.jpg', uuid]) {
    await loc('#ref-lookup').fill(reference);
    await loc('#resolve-ref').click();
    await loc('#reference-thumb:not([hidden])').waitFor();
    assert.match(await loc('#ref-label').innerText(), /demo_landscape_001\.jpg · #1/);
    assert.equal(await loc('#search-mode').inputValue(), 'dino');
    await loc('#clear-ref').click();
  }
  const drop = await page.evaluateHandle(() => {
    const data = new DataTransfer();
    data.setData('application/x-studio-fixture', '1');
    return data;
  });
  await bar.dispatchEvent('drop', {dataTransfer: drop});
  await loc('#reference-thumb:not([hidden])').waitFor();
  assert.match(await loc('#ref-label').innerText(), /demo_landscape_001\.jpg · #1/);
  await loc('#ref-file').setInputFiles({
    name: 'reference.png', mimeType: 'image/png',
    buffer: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWGkAAAAASUVORK5CYII=', 'base64'),
  });
  assert.match(await loc('#ref-label').innerText(), /reference\.png · temporary/);
  await page.keyboard.press('Escape');
  assert.ok(await panel.isHidden());
  await page.reload();
  await waitGrid();
  assert.ok(await trigger.isVisible());
  assert.ok(await loc('#q').isVisible());
  await loc('#grid .photo-open').first().click();
  await loc('#inspector .identity-link').waitFor();
  assert.equal(await loc('#inspector .identity-link').innerText(), uuid);
  await page.keyboard.press('Escape');
  await loc('[data-view="people"]').click();
  await loc('#grid .portrait-open').first().waitFor();
  assert.ok(await trigger.isHidden());
  assert.ok(await loc('#q').isVisible());
  await loc('#grid .portrait-open').first().click();
  await waitGrid();
  assert.ok(await trigger.isVisible());
  await loc('#settings > summary').click();
  assert.ok(await loc('#settings').evaluate(el => el.open));
  await trigger.click();
  assert.equal(await loc('#settings').evaluate(el => el.open), false);
  await loc('#q').click();
  assert.ok(await panel.isHidden());
  assert.ok(await loc('#q').evaluate(el => el === document.activeElement));
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.STUDIO_TEST_CHROMIUM, headless: true });
  try {
    await checkGallery(browser, 1280, 1);
    await checkGallery(browser, 390, 1.5);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
