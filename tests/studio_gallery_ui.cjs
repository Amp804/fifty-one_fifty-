'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright-core');
const base = process.argv[2];

async function fixturePage(browser, width, scale) {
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
  return {page, errors};
}

async function checkGallery(browser, width, scale) {
  const {page, errors} = await fixturePage(browser, width, scale);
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

async function checkReferenceSearch(browser, entry) {
  const {page, errors} = await fixturePage(browser, 1280, 1);
  const loc = selector => page.locator(selector);
  const readyGrid = loc('#grid[aria-busy="false"]');
  const rail = loc('#search-dropdown');
  const anchor = readyGrid.locator('.photo-card[data-file-id="1"]');
  const inspect = anchor.getByRole('button', {name: 'Inspect demo_landscape_001.jpg'});
  const search = loc('#search-controls').getByRole('button', {name: 'Search', exact: true});
  const submit = async () => {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === '/studio/search/query');
    await search.click();
    const result = await response;
    assert.equal(result.status(), 200);
    await readyGrid.waitFor();
    return result;
  };
  await page.goto(base + '/studio?profile=fixture');
  await inspect.waitFor();
  const uuid = await anchor.locator('.identity-link a').innerText();
  assert.match(uuid, /^[0-9a-f-]{36}$/i);
  await loc('#filter-toggle').click();
  await loc('input[name=include]').fill('warm');
  await submit();
  await loc('#active-filters').getByRole('button', {name: 'Remove All tags filter'}).waitFor();

  await loc('#filter-toggle').click();
  await loc('#search-by').click();
  await loc('#search-mode').selectOption('dino');
  await rail.getByText('Ranking and embedding', {exact: true}).click();
  const options = {'#rank-limit': '2', '#scan-limit': '5', '#min-score': '0.8'};
  for (const [selector, value] of Object.entries(options)) {
    await loc(selector).fill(value);
    await loc(selector).press('Tab');
  }
  await page.keyboard.press('Escape');
  assert.ok(await rail.isHidden());

  const queries = [];
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/studio/search/query') queries.push(request);
  });
  const barTop = async () => Math.round((await loc('#filters').boundingBox()).y);
  const initialTop = await barTop();
  if (entry === 'inspector') {
    await inspect.focus();
    await page.keyboard.press('Enter');
    const inspector = loc('#inspector');
    const action = inspector.getByRole('button', {name: 'Use as reference', exact: true});
    await action.waitFor();
    assert.equal(await action.evaluate(el => el.tagName), 'BUTTON');
    assert.ok(await loc('#close-inspector').evaluate(el => el === document.activeElement));
    const focused = node => node.evaluate(el => el === document.activeElement);
    for (let tabs = 0; tabs < 20 && !await focused(action); tabs++) {
      await page.keyboard.press('Tab');
    }
    assert.ok(await focused(action), 'Tab reaches Use as reference');
    await page.keyboard.press('Enter');
    await inspector.waitFor({state: 'hidden'});
    await page.waitForFunction(() => document.activeElement?.id === 'search-mode');
  } else if (entry === 'uuid') {
    await loc('#filter-toggle').click();
    await loc('#ref-lookup').fill(uuid);
    await loc('#resolve-ref').click();
  } else {
    await inspect.dragTo(loc('#q'));
  }

  await loc('#reference-thumb:not([hidden])').waitFor();
  await rail.waitFor();
  assert.equal(await loc('#filter-toggle').getAttribute('aria-expanded'), 'true');
  assert.ok(await loc('#search-mode').isVisible(), 'The comparison chooser opens');
  assert.equal(await loc('#search-mode').inputValue(), 'dino');
  assert.match(await loc('#ref-label').innerText(), /demo_landscape_001\.jpg · #1$/);
  assert.equal(await barTop(), initialTop);
  for (const [selector, value] of Object.entries(options)) {
    assert.equal(await loc(selector).inputValue(), value);
  }
  assert.equal(await loc('input[name=include]').inputValue(), 'warm');
  assert.deepEqual(queries, [], 'Choosing a reference waits for Search');
  const response = await submit();
  assert.equal(queries.length, 1);
  const request = response.request();
  const body = request.postDataJSON();
  assert.equal(new URL(request.url()).searchParams.get('include'), 'warm');
  assert.equal(body.anchor, 1);
  assert.equal(body.mode, 'dino');
  assert.equal(body.result_limit, 2);
  assert.equal(body.candidates, 5);
  assert.equal(body.min_score, 0.8);
  const {data} = await response.json();
  assert.equal(data.scanned, 5);
  assert.equal(data.below, 1);
  assert.equal(data.coverage, 'bounded sample');
  assert.deepEqual(data.ranked_ids, [7, 5]);
  assert.deepEqual(await readyGrid.locator('.photo-card').evaluateAll(
    cards => cards.map(card => Number(card.dataset.fileId))
  ), [7, 5]);
  assert.ok(await rail.isHidden());
  assert.equal(await barTop(), initialTop);
  assert.deepEqual(errors, []);
  console.log(`Studio reference (${entry}): ranked IDs ${data.ranked_ids.join(', ')}`);
  await page.close();
}

async function checkLiveScan(browser) {
  const {page, errors} = await fixturePage(browser, 1280, 1);
  await page.goto(base + '/studio?profile=fixture');
  await page.locator('#grid[aria-busy="false"] .photo-check').first().waitFor();
  await page.locator('#library-management-toggle').click();
  const start = page.waitForResponse(r => new URL(r.url()).pathname === '/studio/library-scans' && r.request().method() === 'POST');
  await page.locator('#scan-full').click();
  const response = await start;
  assert.equal(response.status(), 200);
  const {data} = await response.json();
  assert.ok(data.scan_id);
  await page.waitForFunction(() => ['Complete','Partial','Failed'].includes(document.querySelector('#scan-status-text').textContent), undefined, {timeout:15000});
  assert.notEqual(await page.locator('#scan-status-text').innerText(),'Failed');
  await page.locator('#scan-review').waitFor();
  await page.waitForFunction(() => document.querySelector('#scan-page').textContent.length > 0);
  assert.equal(await page.locator('#scan-status-scope').innerText(),'All configured roots');
  await page.locator('#scan-classification').selectOption('new');
  await page.getByText('demo / scan-new.png',{exact:true}).waitFor();
  if (process.env.STUDIO_TEST_SCREENSHOTS) await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'library-management-live-scan.png'),animations:'disabled'});
  assert.deepEqual(errors,[]);
  console.log('Studio live fixture scan: ' + await page.locator('#scan-status-text').innerText() + ' · ' + await page.locator('#scan-page').innerText());
  await page.close();
}

async function checkLibraryManagement(browser, width) {
  const {page, errors} = await fixturePage(browser, width, 1);
  const scanRequests = [];
  let run = 0;
  const candidate = {index:0,classification:'potentially_moved',root_id:'fixture',relative_path:'new/photo.jpg',
    old_root_id:'fixture',old_relative_path:'old/photo.jpg',file_id:1,reason:'Hash match',evidence:{sha256:'fixture-hash'}};
  await page.route('**/studio/library-scans**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    assert.equal(url.searchParams.get('profile'),'fixture');
    scanRequests.push({path:url.pathname,method:request.method(),params:Object.fromEntries(url.searchParams),body:request.postDataJSON()});
    let data;
    if (url.pathname === '/studio/library-scans') {
      run += 1;
      data = {scan_id:String(run),status:run === 1 ? 'running' : 'complete',
        progress:{phase:'inventory',files_seen:3},summary:{counts:{unchanged:4,potentially_moved:1,new:1}}};
    } else if (url.pathname.endsWith('/cancel')) {
      data = {scan_id:'1',status:'cancelled'};
    } else if (url.pathname.endsWith('/results')) {
      data = {items:[candidate],total:1,offset:0,limit:48};
    } else if (url.pathname.endsWith('/preview')) {
      data = {status:'ready',accepted:[{index:0}],blocked:[],preview_digest:'fixture-preview'};
    } else {
      data = url.pathname.endsWith('/2') ? {scan_id:'2',status:'complete',summary:{counts:{unchanged:4,potentially_moved:1,new:1}}} : {scan_id:'1',status:'running',progress:{phase:'inventory',files_seen:3}};
    }
    await route.fulfill({json:{ok:true,data}});
  });
  await page.goto(base + '/studio?profile=fixture');
  const loc = selector => page.locator(selector);
  await loc('#grid[aria-busy="false"] .photo-check').first().waitFor();
  await loc('#grid .photo-check').first().check();
  await loc('#filter-toggle').click();
  await loc('input[name=include]').fill('warm');
  const toggle = loc('#library-management-toggle');
  const panel = loc('#library-management');
  await toggle.focus();
  await page.keyboard.press('Enter');
  await panel.waitFor();
  assert.ok(await loc('#search-dropdown').isHidden());
  assert.equal(await toggle.getAttribute('aria-expanded'),'true');
  assert.ok(await loc('#close-library-management').evaluate(el => el === document.activeElement));
  assert.ok(await loc('#scan-recursive').isHidden());
  await loc('#scan-full').click();
  await loc('#scan-cancel').waitFor();
  assert.deepEqual(scanRequests[0].body,{root_id:null,folder:'',recursive:true});
  await loc('#scan-cancel').click();
  await loc('#scan-review').waitFor();
  assert.ok(await loc('#scan-preview').isDisabled());
  assert.match(await loc('#scan-coverage').innerText(), /Incomplete scan/);
  await page.keyboard.press('Escape');
  assert.ok(await panel.isHidden());
  assert.ok(await toggle.evaluate(el => el === document.activeElement));
  assert.equal(await loc('#selection-count').innerText(),'1 selected');
  await loc('#filter-toggle').click();
  assert.equal(await loc('input[name=include]').inputValue(),'warm');
  await page.keyboard.press('Escape');
  await toggle.click();
  await loc('#scan-scope > summary').click();
  const root = await loc('#scan-root option').nth(1).getAttribute('value');
  assert.ok(root);
  await loc('#scan-root').selectOption(root);
  await loc('#scan-folder').fill('selected-folder');
  await loc('#scan-scope details > summary').click();
  await loc('#scan-recursive').uncheck();
  await loc('#scan-selected').click();
  await loc('#scan-results .scan-result').first().waitFor();
  assert.deepEqual(scanRequests.find(r => r.method==='POST' && r.body?.root_id).body,
    {root_id:root,folder:'selected-folder',recursive:false});
  await loc('#scan-classification').selectOption('potentially_moved');
  await loc('#scan-results .scan-result').first().waitFor();
  assert.match(await loc('#scan-results').innerText(), /old\/photo.jpg/);
  assert.match(await loc('#scan-results').innerText(), /new\/photo.jpg/);
  await loc('#scan-results input').check();
  await loc('#scan-preview').click();
  await loc('#scan-preview-output').waitFor();
  assert.match(await loc('#scan-preview-output').innerText(), /1 accepted · 0 blocked/);
  assert.deepEqual(scanRequests.find(r => r.path.endsWith('/preview')).body,{indices:[0]});
  assert.ok(scanRequests.some(r => r.params.classification === 'potentially_moved'));
  assert.equal(await loc('#scan-next').isDisabled(),true);
  if (process.env.STUDIO_TEST_SCREENSHOTS) await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'library-management-' + width + '.png'),animations:'disabled'});
  await loc('#close-library-management').click();
  assert.ok(await panel.isHidden());
  await page.waitForLoadState('networkidle');
  await page.reload();
  await loc('#grid[aria-busy="false"]').waitFor();
  await toggle.click();
  await loc('#scan-review').waitFor();
  await loc('#scan-results .scan-result').first().waitFor();
  assert.ok(scanRequests.some(r => r.path.endsWith('/2') && r.method === 'GET'));
  await page.waitForLoadState('networkidle');
  assert.deepEqual(errors,[]);
  console.log('Studio library management (' + width + 'px): scan, selected folder, cancel, classifications, preview, preserved selection and filters');
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.STUDIO_TEST_CHROMIUM, headless: true });
  try {
    await checkGallery(browser, 1280, 1);
    await checkGallery(browser, 390, 1.5);
    await checkLibraryManagement(browser, 1280);
    await checkLibraryManagement(browser, 390);
    await checkLiveScan(browser);
    if (process.argv.includes('--inspector-reference')) {
      for (const entry of ['inspector', 'uuid', 'drop']) {
        await checkReferenceSearch(browser, entry);
      }
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
