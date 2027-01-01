'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');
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

async function checkPersonConsolidation(browser) {
  const {page, errors} = await fixturePage(browser,1280,1);
  const loc = selector => page.locator(selector);
  await page.goto(base+'/studio?profile=fixture');
  await loc('#managed-files').waitFor({state:'attached'});
  await loc('#library-management-toggle').click();
  await loc('#person-preview summary').click();
  await loc('#pp-name').fill('Sample');
  await loc('#pp-sources select').selectOption('demo');
  await loc('#pp-sources input').fill('set_1');
  await loc('#pp-mode').selectOption('move');
  await loc('#pp-target select').selectOption('demo_destination');
  await loc('#pp-target input').fill('people/example');
  const source = {root_id:'demo', name:'Source', available:true};
  const destination = {root_id:'demo_destination', name:'Destination', available:true};
  const alternate = {root_id:'alternate', name:'Alternate', available:true};
  const refreshRoots = roots => page.evaluate(values => StudioPersonPreview.populate(values, {}), roots);
  const acknowledgePreview = async () => {
    await loc('#pp-start').click();
    await loc('#pp-prepare-moves').waitFor({timeout:20000});
    assert.ok(await loc('#pp-prepare-moves').isDisabled());
    assert.match(await loc('#pp-prepare').innerText(), /7 files to review for moving/);
    await loc('#pp-approve').check();
  };
  try {
    for (const [roots, field, expected] of [
      [[source], '#pp-target', 'demo'],
      [[destination, alternate], '#pp-sources', ''],
      [[source, {...destination, available:false}, alternate], '#pp-target', ''],
    ]) {
      await acknowledgePreview();
      await refreshRoots(roots);
      assert.equal(await loc(field + ' select').inputValue(), expected);
      assert.ok(await loc('#pp-review').isHidden(), `${field} changed after refreshing roots`);
      assert.ok(await loc('#pp-approve').isHidden());
      assert.ok(await loc('#pp-prepare-moves').isHidden());
      await loc('#pp-prepare-moves').dispatchEvent('click');
      assert.ok(await loc('#pp-start').isEnabled());
      assert.equal(await loc('#pp-status').textContent(), '');
      await refreshRoots([source, destination]);
      await loc('#pp-sources select').selectOption('demo');
      await loc('#pp-target select').selectOption('demo_destination');
    }

    await acknowledgePreview();
    await refreshRoots([destination, alternate, source]);
    assert.equal(await loc('#pp-sources select').inputValue(), 'demo');
    assert.equal(await loc('#pp-target select').inputValue(), 'demo_destination');
    assert.ok(await loc('#pp-review').isVisible());
    assert.ok(await loc('#pp-approve').isChecked());
    assert.ok(await loc('#pp-prepare-moves').isEnabled());
    await loc('#pp-prepare-moves').click();
    await loc('#managed-apply').waitFor({timeout:30000});
    assert.ok(await loc('#managed-apply').isDisabled());
    assert.ok(!(await loc('#managed-confirm').isChecked()));
    assert.match(await loc('#pp-status').textContent(), /Preparation backup verified/);
    for (const expected of [/Preparation backup verified/, /No preparation backup needed/]) {
      await loc('#pp-review').waitFor({state:'hidden',timeout:30000});
      await loc('#pp-start').click();
      await loc('#pp-prepare-moves').waitFor({timeout:20000});
      assert.match(await loc('#pp-prepare').innerText(), /If a new inventory is needed/);
      assert.ok(await loc('#pp-prepare-moves').isDisabled());
      await loc('#pp-approve').check();
      await loc('#pp-prepare-moves').click();
      await loc('#pp-review').waitFor({state:'hidden',timeout:30000});
      assert.match(await loc('#pp-status').textContent(), expected);
      assert.ok(await loc('#managed-apply').isDisabled());
      assert.ok(!(await loc('#managed-confirm').isChecked()));
    }
    assert.equal(await loc('#managed-preview-output article').count(),7);
    assert.match(await loc('#managed-preview-output').innerText(),/new\.jpg/);
    assert.doesNotMatch(await loc('#managed-preview-output').innerText(),/hold\.mp4/);
    await loc('#managed-confirm').check();
    await loc('#managed-apply').click();
    await loc('#managed-status-name').filter({hasText: /^Complete$/}).waitFor({timeout:30000});
  } catch(error) {
    console.error(await loc('#pp-status').textContent(),await loc('#pp-notes').textContent(),
      await loc('#pp-prepare').textContent(),await loc('#managed-message').textContent());
    throw error;
  }
  assert.deepEqual(errors,[]);
  await page.close();
}

async function checkPersonPreview(browser, width) {
  const {page, errors} = await fixturePage(browser, width, 1);
  await page.goto(base + '/studio?profile=fixture');
  const loc = selector => page.locator(selector);
  await loc('#library-management-toggle').click();
  await loc('#person-preview summary').focus();
  await page.keyboard.press('Enter');
  await loc('#pp-name').fill('Sample');
  await loc('#pp-sources input').fill('photos');
  await loc('#pp-mode').selectOption('move');
  assert.equal(await loc('#pp-target input').inputValue(), 'Sample');
  await loc('#pp-target input').fill('Archive');
  await loc('#pp-name').fill('Edited');
  assert.equal(await loc('#pp-target input').inputValue(), 'Archive');
  await loc('#pp-add').click();
  assert.equal(await loc('#pp-sources input').count(), 2);
  await loc('#pp-sources button').last().click();
  const source = {root_id:'ingest_root', name:'Source', available:true};
  const alternate = {root_id:'alternate', name:'Alternate', available:true};
  await page.evaluate(roots => StudioPersonPreview.populate(roots, {}), [source, alternate]);
  await loc('#pp-target select').selectOption('alternate');
  await loc('#pp-mode').selectOption('here');
  await loc('#pp-start').focus();
  await page.keyboard.press('Enter');
  await loc('#pp-items article').first().waitFor({timeout:20000});
  const pager = await loc('#pp-pager').boundingBox();
  const drawer = await loc('#library-management').boundingBox();
  const heading = await loc('#library-management > .inspector-heading').boundingBox();
  assert.ok(pager && drawer && heading && pager.y >= heading.y + heading.height && pager.y + pager.height <= drawer.y + drawer.height,
    'Preview pager should be visible below the sticky heading inside the drawer viewport');
  assert.equal(await loc('#pp-title').innerText(), 'Edited · 26 files');
  assert.equal(await loc('#pp-items article').count(), 24);
  assert.match(await loc('#pp-items article').first().innerText(), /of 26 in this inventory/);
  await loc('#pp-next').click();
  await loc('#pp-items > article:nth-child(2):last-child').waitFor();
  await loc('#pp-counts button').filter({hasText:'Deferred'}).click();
  await loc('#pp-items > article:only-child').waitFor();
  assert.match(await loc('#pp-items').innerText(), /hold\.mp4/);
  assert.ok(await loc('#library-management').evaluate(panel => panel.scrollWidth <= panel.clientWidth + 1));
  await loc('#pp-edit').waitFor({state:'visible'});
  assert.equal(await loc('#pp-name').inputValue(), 'Edited');
  assert.equal(await loc('#pp-sources input').first().inputValue(), 'photos');
  assert.equal(await loc('#pp-mode').inputValue(), 'here');
  await page.evaluate(root => StudioPersonPreview.populate([root], {}), source);
  assert.equal(await loc('#pp-target select').inputValue(), 'ingest_root');
  assert.ok(await loc('#pp-review').isVisible());
  await loc('#pp-edit').click();
  assert.equal(await page.evaluate(() => document.activeElement.id), 'pp-name');
  assert.equal(await loc('#pp-sources input').first().inputValue(), 'photos');
  await loc('#pp-name').fill('Changed');
  assert.ok(await loc('#pp-review').isHidden());
  await page.keyboard.press('Escape');
  assert.ok(await loc('#library-management').isHidden());
  assert.ok(await loc('#q').isVisible());
  assert.deepEqual(errors, []);
  await page.close();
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
  assert.ok(await loc('#move-selection').isHidden(), 'Read-only fixture has no move action');
  assert.ok(await loc('#managed-files').isHidden(), 'Read-only fixture has no managed controls');
  const firstId = await loc('#grid .photo-card[data-file-id]').first().getAttribute('data-file-id');
  const uuid = (await (await page.request.get(base+'/studio/files/'+firstId+'?profile=fixture')).json()).data.asset_id;
  assert.match(uuid, /^[0-9a-f-]{36}$/i);
  async function screenshot(name) {
    if (width === 1280 && process.env.STUDIO_TEST_SCREENSHOTS) {
      const deadline = performance.now() + 5000;
      const images = loc('#grid img');
      while (true) {
        const loaded = await images.evaluateAll(nodes => nodes
          .filter(img => img.getBoundingClientRect().top < innerHeight && img.getBoundingClientRect().bottom > 0)
          .every(img => img.complete && img.naturalWidth > 0));
        if (loaded) break;
        assert.ok(performance.now() < deadline, 'Visible gallery images did not load before the screenshot');
        await delay(16);
      }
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
  let historyRequests=0;
  page.on('request',req=>{ if(new URL(req.url()).pathname.endsWith('/source-history')) historyRequests++; });
  await loc('#grid .photo-open').first().click();
  await loc('#inspector .identity-link').waitFor();
  assert.equal(await loc('#inspector .identity-link').innerText(), uuid);
  const originHistory=loc('#inspector-content').getByRole('button',{name:'Show origin and history'});
  assert.equal(historyRequests,0,'Origin history should load only when expanded');
  await originHistory.click();
  await loc('#inspector-content').getByText('No source context or recorded location history is available.').waitFor();
  assert.equal(historyRequests,1);
  await page.keyboard.press('Escape');
  await loc('[data-view="people"]').click();
  await loc('#grid .portrait-open').first().waitFor();
  assert.ok(await trigger.isVisible());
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
  const uuid = (await (await page.request.get(base+'/studio/files/1?profile=fixture')).json()).data.asset_id;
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
    await loc('#search-mode:focus').waitFor({state:'attached'});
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
  await page.locator('#scan-status-text').filter({hasText:/^(Complete|Partial|Failed)$/}).waitFor({state:'attached', timeout:15000});
  assert.notEqual(await page.locator('#scan-status-text').innerText(),'Failed');
  await page.locator('#scan-review').waitFor();
  await page.locator('#scan-page').filter({hasText:/./s}).waitFor({state:'attached'});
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
  let cancellationRequested = false;
  let cancellationFinished = false;
  const scanPath = '/studio/library-scans';
  const runningScan = {scan_id:'1',status:'running',progress:{phase:'inventory',files_seen:3}};
  const cancelledScan = {...runningScan,status:'cancelled',
    summary:{complete:false,cancelled:true,counts:{potentially_moved:1}}};
  const completeScan = {scan_id:'2',status:'complete',
    summary:{complete:true,counts:{unchanged:4,potentially_moved:1,new:1}}};
  const candidate = {index:0,classification:'potentially_moved',root_id:'fixture',relative_path:'new/photo.jpg',
    old_root_id:'fixture',old_relative_path:'old/photo.jpg',file_id:1,reason:'Hash match',evidence:{sha256:'fixture-hash'}};
  await page.route(url => url.origin === base &&
    (url.pathname === scanPath || url.pathname.startsWith(scanPath + '/')), async route => {
    const request = route.request();
    const url = new URL(request.url());
    assert.equal(url.searchParams.get('profile'),'fixture');
    scanRequests.push({path:url.pathname,method:request.method(),params:Object.fromEntries(url.searchParams),body:request.postDataJSON()});
    let data;
    if (url.pathname === scanPath) {
      run += 1;
      data = run === 1 ? runningScan : completeScan;
    } else if (url.pathname === scanPath + '/1/cancel') {
      assert.equal(request.method(),'POST');
      cancellationRequested = true;
      data = runningScan;
    } else if (url.pathname.endsWith('/results')) {
      const status = url.pathname === scanPath + '/1/results' ? 'cancelled' : 'complete';
      if (status === 'cancelled') assert.ok(cancellationFinished);
      data = {items:[candidate],total:1,offset:0,limit:48,status};
    } else if (url.pathname === scanPath + '/2/preview') {
      data = {status:'ready',accepted:[{index:0}],blocked:[],preview_digest:'fixture-preview'};
    } else if (url.pathname === scanPath + '/1') {
      data = cancellationRequested && cancellationFinished ? cancelledScan : runningScan;
    } else {
      assert.equal(url.pathname,scanPath + '/2');
      data = completeScan;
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
  await loc('#scan-status-text').filter({hasText:/^Cancellation requested$/}).waitFor();
  assert.ok(await loc('#scan-cancel').isDisabled());
  assert.ok(await loc('#scan-full').isDisabled());
  assert.ok(await loc('#scan-review').isHidden());
  cancellationFinished = true;
  await loc('#scan-review').waitFor();
  await loc('#scan-results .scan-result').first().waitFor();
  assert.equal(await loc('#scan-status-text').innerText(),'Cancelled');
  assert.ok(await loc('#scan-cancel').isHidden());
  assert.ok(await loc('#scan-preview').isDisabled());
  assert.equal(await loc('#scan-results input[type=checkbox]').count(),0);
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

async function checkManagedFiles(browser, width) {
  const {page, errors} = await fixturePage(browser, width, 1);
  const requests = [];
  let operation = null, previewCount = 0, selectedIds = [];
  const roots = [{root_id:'fixture',name:'Fixture source',available:true},
    {root_id:'fixture-destination',name:'Fixture destination',available:true},
    {root_id:'unavailable',name:'Unavailable',available:false}];
  const moveRows = ids => ids.map((id,i) => ({file_id:id,asset_id:'fixture-uuid-'+id,
    old_root_id:'fixture',old_relative_path:'old/photo-'+id+'.jpg',
    destination_root_id:'fixture-destination',destination_relative_path:'new/photo-'+(i+1)+'.jpg',
    original_filename:'photo-'+id+'.jpg'}));
  await page.route(url => url.origin === base &&
    (url.pathname === '/studio/file-operations' || url.pathname.startsWith('/studio/file-operations/')), async route => {
    const request = route.request(), url = new URL(request.url()), body = request.postDataJSON();
    assert.equal(url.searchParams.get('profile'),'fixture');
    requests.push({path:url.pathname,method:request.method(),body});
    const suffix = url.pathname.replace('/studio/file-operations','');
    let data;
    if (suffix === '/capabilities') data = {enabled:true,roots};
    else if (suffix === '/history') {
      const row = operation.moves[0];
      data = {items:[{...row,operation_id:operation.operation_id,operation_type:'move',
        timestamp:'2026-12-19T12:00:00Z',verification_status:'verified',recovery_status:'complete'}]};
    } else if (!suffix) data = {items:operation ? [operation] : []};
    else if (suffix === '/preview') {
      previewCount++;
      operation = {operation_id:'operation-'+previewCount,preview_digest:'preview-'+previewCount,
        moves:moveRows(body.file_ids),folder_creations:[{root_id:'fixture-destination',relative_path:'new'}],
        status:previewCount === 1 ? 'blocked' : 'ready',
        blocked:previewCount === 1 ? [{file_id:body.file_ids[0],reason:'Destination collision'}]:[]};
      data = operation;
    } else if (suffix.endsWith('/apply')) {
      assert.deepEqual(body,{preview_digest:operation.preview_digest,acknowledgement:'MOVE_MANAGED_FILES'});
      operation.status = 'running'; operation.progress = {phase:'moving',completed:0,total:2}; data = operation;
    } else if (suffix.endsWith('/cancel')) {
      operation.status = 'paused'; operation.recovery_required = true;
      operation.progress = {phase:'interrupted',completed:1,total:2}; data = operation;
    } else if (suffix.endsWith('/resume')) {
      assert.deepEqual(body,{preview_digest:operation.preview_digest,acknowledgement:'MOVE_MANAGED_FILES'});
      operation.status = 'complete'; operation.recovery_required = false;
      operation.progress = {phase:'verified',completed:2,total:2}; data = operation;
    } else data = operation;
    await route.fulfill({json:{ok:true,data}});
  });
  await page.goto(base+'/studio?profile=fixture');
  const loc = selector => page.locator(selector);
  await loc('#grid[aria-busy=false] .photo-check').first().waitFor();
  assert.ok(await loc('#move-selection').isHidden());
  selectedIds = await loc('#grid .photo-card[data-file-id]').evaluateAll(cards => cards.slice(0,2).map(card => Number(card.dataset.fileId)));
  await loc('#grid .photo-check').nth(0).check();
  await loc('#grid .photo-check').nth(1).check();
  await loc('#move-selection').waitFor();
  const filters = loc('#filters'), scroll = loc('#gallery-scroll');
  const position = await filters.boundingBox();
  await loc('#filter-toggle').click();
  await loc('input[name=include]').fill('warm');
  await page.keyboard.press('Escape');
  const scrolled = await scroll.evaluate(el => {el.scrollTop=130; return el.scrollTop});
  await loc('#move-selection').focus();
  await page.keyboard.press('Enter');
  await loc('#managed-form').waitFor();
  assert.equal(await loc('#managed-scope').innerText(),'2 files selected for review');
  assert.ok(await loc('#search-dropdown').isHidden());
  assert.equal(Math.round((await filters.boundingBox()).y),Math.round(position.y));
  // Check the option itself. Some Playwright versions report its enabled parent select.
  assert.ok(await loc('#managed-root option[value=unavailable]').evaluate(
    option => option.disabled && option.matches(':disabled')));
  await loc('#managed-root').selectOption('fixture-destination');
  await loc('#managed-folder').fill('new');
  await loc('#managed-create').check();
  await loc('#managed-mode').selectOption('batch');
  await loc('#managed-pattern').fill('{stem}_{index}{ext}');
  await loc('#managed-preview').click();
  await loc('#managed-preview-output').waitFor();
  assert.match(await loc('#managed-preview-output').innerText(),/Destination collision/);
  assert.ok(await loc('#managed-apply').isHidden());
  assert.deepEqual(requests.find(r => r.path.endsWith('/preview')).body,
    {file_ids:selectedIds,action:'move',destination_root_id:'fixture-destination',folder:'new',
      create_folders:true,rename_mode:'batch',pattern:'{stem}_{index}{ext}'});
  await loc('#managed-mode').selectOption('uuid');
  await loc('#managed-preview').click();
  await loc('#managed-apply').waitFor();
  assert.match(await loc('#managed-preview-output').innerText(),/old\/photo-/);
  assert.match(await loc('#managed-preview-output').innerText(),/new\/photo-1.jpg/);
  assert.match(await loc('#managed-preview-output').innerText(),/Create folder: fixture-destination \/ new/);
  assert.ok(await loc('#managed-apply').isDisabled());
  await loc('#managed-confirm').check();
  await page.keyboard.press('Escape');
  assert.ok(await loc('#library-management').isHidden());
  assert.equal(await loc('#selection-count').innerText(),'2 selected');
  assert.equal(await scroll.evaluate(el => el.scrollTop),scrolled);
  assert.ok(await loc('#move-selection').evaluate(el => el === document.activeElement));
  assert.equal(requests.filter(r => r.path.endsWith('/apply')).length,0);
  await loc('#library-management-toggle').click();
  await loc('#managed-apply').click();
  await loc('#managed-cancel').waitFor();
  await loc('#managed-cancel').click();
  await loc('#managed-resume').waitFor();
  assert.match(await loc('#managed-details').innerText(),/1 of 2 files/);
  assert.ok(await loc('#managed-resume').isDisabled());
  if (process.env.STUDIO_TEST_SCREENSHOTS) await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'managed-paused-'+width+'.png'),animations:'disabled'});
  await page.reload();
  await loc('#grid[aria-busy=false] .photo-check').first().waitFor();
  await loc('#library-management-toggle').click();
  await loc('#managed-resume').waitFor();
  assert.ok(await loc('#managed-resume').isDisabled());
  assert.match(await loc('#managed-preview-output').innerText(),/new\/photo-1.jpg/);
  await loc('#managed-confirm').check();
  await loc('#managed-resume').click();
  await loc('#managed-status-name').filter({hasText:/^Complete$/}).waitFor({state:'attached'});
  await page.locator('#grid[aria-busy="false"]').waitFor({state:'attached'});
  await loc('#close-library-management').click();
  await loc('#grid .photo-open').first().click();
  await loc('#inspector-content [data-managed-control]').first().waitFor();
  await loc('#inspector-content').getByRole('button',{name:'File location history'}).click();
  await loc('#managed-history .scan-result').waitFor();
  assert.match(await loc('#managed-history').innerText(),/verified/);
  await page.keyboard.press('Escape');
  assert.ok(await loc('#inspector').isVisible());
  await loc('#inspector-content').getByRole('button',{name:'Move or rename'}).click();
  await loc('#managed-form').waitFor();
  await loc('#managed-action').selectOption('rename');
  await loc('#managed-mode').selectOption('name');
  await loc('#managed-name').fill('new-name.jpg');
  await loc('#managed-preview').click();
  await loc('#managed-apply').waitFor();
  assert.deepEqual(requests.filter(r=>r.path.endsWith('/preview')).at(-1).body,
    {file_ids:[selectedIds[0]],action:'rename',destination_root_id:null,folder:null,create_folders:false,rename_mode:'name',new_name:'new-name.jpg'});
  assert.deepEqual(errors,[]);
  console.log('Studio managed files ('+width+'px): exact blocked and ready preview, confirmed cancel and resume, reload restoration, history, individual rename');
  await page.close();
}
async function checkLiveManagedFiles(browser) {
  const {page, errors} = await fixturePage(browser,1280,1);
  const loc = selector => page.locator(selector);
  page.on('response', async response => {
    if (response.url().includes('/studio/file-operations') && response.request().method() === 'POST') {
      try { const result = await response.json(); console.log('Managed fixture '+response.request().method()+' '+new URL(response.url()).pathname+' '+response.status()+' '+JSON.stringify(result.data?.status || result.detail)); } catch {}
    }
  });
  const request = async (suffix, params={}) => {
    const query = new URLSearchParams({profile:'fixture',...params});
    const response = await page.request.get(base+'/studio/'+suffix+'?'+query);
    assert.ok(response.ok(), 'Fixture API request failed: '+suffix);
    return (await response.json()).data;
  };
  await page.goto(base+'/studio?profile=fixture');
  await loc('#grid[aria-busy=false] .photo-card[data-file-id]').first().waitFor();
  const capabilities = await request('file-operations/capabilities');
  assert.equal(capabilities.enabled, true, capabilities.reason);
  const cards = loc('#grid .photo-card[data-file-id]');
  const selected = await cards.evaluateAll(nodes => nodes.slice(0,2).map(node => Number(node.dataset.fileId)));
  const before = await Promise.all(selected.map(id=>request('files/'+id)));
  assert.ok(before.every(row=>row.asset_id));
  const destination = capabilities.roots.find(root => root.available && root.root_id !== before[0].logical_root_id);
  assert.ok(destination,'Fixture requires a second destination root');
  await loc('#grid .photo-check').nth(0).check();
  await loc('#grid .photo-check').nth(1).check();
  await loc('#move-selection').click();
  await loc('#managed-root').selectOption(destination.root_id);
  await loc('#managed-folder').fill('browser-reviewed');
  await loc('#managed-create').check();
  await loc('#managed-preview').click();
  await loc('#managed-apply').waitFor();
  assert.match(await loc('#managed-preview-output').innerText(), /browser-reviewed/);
  assert.ok(await loc('#managed-apply').isDisabled());
  assert.equal((await request('files/'+selected[0])).relative_path,before[0].relative_path);
  if (process.env.STUDIO_TEST_SCREENSHOTS) {
    await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'managed-live-preview.png'),animations:'disabled'});
  }
  await loc('#managed-confirm').check();
  await loc('#managed-apply').click();
  try {
    await loc('#managed-status-name').filter({hasText:/^(Complete|Blocked|Paused|Indeterminate)$/})
      .waitFor({state:'attached', timeout:30000});
    assert.equal(await loc('#managed-status-name').innerText(),'Complete');
  } catch(error) {
    console.error('Managed fixture status',await loc('#managed-status').innerText(),await loc('#managed-message').innerText());
    console.error('Managed fixture saved operations',JSON.stringify(await request('file-operations')));
    throw error;
  }
  await page.locator('#grid[aria-busy="false"]').waitFor({state:'attached'});
  await loc('#close-library-management').click();
  assert.equal(await loc('#selection-count').innerText(),'2 selected');
  const moved = await Promise.all(selected.map(id=>request('files/'+id)));
  for (let i=0;i<moved.length;i++) {
    assert.equal(moved[i].asset_id,before[i].asset_id);
    assert.equal(moved[i].file_id,before[i].file_id);
    assert.equal(moved[i].logical_root_id,destination.root_id);
    assert.equal(moved[i].relative_path.replaceAll('\\','/'),'browser-reviewed/'+before[i].filename);
    assert.equal(moved[i].available,true);
  }
  const card = loc('.photo-card[data-file-id="'+selected[0]+'"]');
  await card.locator('.photo-open').click();
  await loc('#inspector-content [data-managed-control]').first().waitFor();
  await loc('#inspector-content').getByRole('button',{name:'Move or rename'}).click();
  await loc('#managed-action').selectOption('rename');
  await loc('#managed-mode').selectOption('uuid');
  await loc('#managed-preview').click();
  await loc('#managed-apply').waitFor();
  const extension = moved[0].filename.slice(moved[0].filename.lastIndexOf('.'));
  assert.match(await loc('#managed-preview-output').innerText(),new RegExp(moved[0].asset_id));
  await loc('#managed-confirm').check();
  await loc('#managed-apply').click();
  try {
    await loc('#managed-status-name').filter({hasText:/^(Complete|Blocked|Paused|Indeterminate)$/})
      .waitFor({state:'attached', timeout:30000});
    assert.equal(await loc('#managed-status-name').innerText(),'Complete');
  } catch(error) {
    console.error('Managed fixture status',await loc('#managed-status').innerText(),await loc('#managed-message').innerText());
    console.error('Managed fixture saved operations',JSON.stringify(await request('file-operations')));
    throw error;
  }
  await page.locator('#grid[aria-busy="false"]').waitFor({state:'attached'});
  await loc('#close-library-management').click();
  const renamed = await request('files/'+selected[0]);
  assert.equal(renamed.asset_id,before[0].asset_id);
  assert.equal(renamed.filename,renamed.asset_id+extension);
  assert.equal(renamed.available,true);
  const history = await request('file-operations/history',{file_id:selected[0]});
  assert.ok(history.items.length>=2,'Expected both move and rename history');
  assert.ok(history.items.every(row => row.asset_id === renamed.asset_id && row.file_id === selected[0]));
  await loc('#inspector-content').getByRole('button',{name:'Show origin and history'}).click();
  await loc('#inspector-content .origin-history-item').first().waitFor();
  assert.ok((await loc('#inspector-content').innerText()).includes(before[0].relative_path));
  assert.ok((await loc('#inspector-content').innerText()).includes('Download time unknown'));
  assert.ok(await loc('#inspector-content .origin-history-item button img').count());
  await loc('#inspector-content').getByRole('button',{name:'File location history'}).click();
  await loc('#managed-history .scan-result').first().waitFor();
  assert.ok((await loc('#managed-history .scan-result').count())>=2);
  if (process.env.STUDIO_TEST_SCREENSHOTS) {
    await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'managed-live-history.png'),animations:'disabled'});
  }
  assert.deepEqual(errors,[]);
  console.log('Studio live fixture managed moves and UUID rename: stable IDs, current locations, history, and retained selection');
  await page.close();
}
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.STUDIO_TEST_CHROMIUM, headless: true });
  try {
    if (process.argv.includes('--live-managed')) { await checkLiveManagedFiles(browser); return; }
    if (process.argv.includes('--person-consolidation')) { await checkPersonConsolidation(browser); return; }
    if (process.argv.includes('--person-preview')) {
      for (const width of [1280, 390]) await checkPersonPreview(browser, width);
      return;
    }
    await checkGallery(browser, 1280, 1);
    await checkGallery(browser, 390, 1.5);
    await checkLibraryManagement(browser, 1280);
    await checkLibraryManagement(browser, 390);
    await checkLiveScan(browser);
    await checkManagedFiles(browser, 1280);
    await checkManagedFiles(browser, 390);
    if (process.argv.includes('--inspector-reference')) {
      for (const entry of ['inspector', 'uuid', 'drop']) {
        await checkReferenceSearch(browser, entry);
      }
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
