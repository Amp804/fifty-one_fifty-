'use strict';
const assert = require('node:assert/strict');
const {chromium} = require('playwright-core');

(async () => {
  const browser = await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});
  const page = await browser.newPage({viewport:{width:1280,height:850},reducedMotion:'reduce'});
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    window.__personContextMenus = 0;
    window.__personDetailsFinished = [];
    document.addEventListener('contextmenu', event => {
      if (event.target.closest('.portrait-open')) window.__personContextMenus++;
    }, true);
    const fetchOriginal = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const response = await fetchOriginal(...args);
      const url = String(args[0]);
      if (url.includes('/studio/people-edit/')) {
        const jsonOriginal = response.json.bind(response);
        response.json = async () => {
          const data = await jsonOriginal();
          window.__personDetailsFinished.push(url);
          return data;
        };
      }
      return response;
    };
  });
  const card = name => page.locator('.people-card').filter({hasText:name});
  const ready = name => card(name).locator('.portrait-open.has-person-actions').waitFor({state:'visible'});
  const open = async (name, uuid) => {
    await ready(name);
    await card(name).locator('.portrait-open').click({button:'right'});
    await page.locator('#people-save:not(:disabled)').waitFor({state:'visible'});
    assert.equal(await page.locator('#people-name').inputValue(),name);
    assert.equal(await page.locator('#people-uuid').textContent(),uuid);
  };
  const close = async () => {
    await page.locator('#people-cancel').click();
    await page.locator('#people-editor').waitFor({state:'hidden'});
  };
  const read = async route => {
    const response = await page.request.get(process.argv[2]+route);
    assert.equal(response.status(),200);
    return (await response.json()).data;
  };
  const snapshot = async uuid => ({
    person:await read('/studio/people-edit/'+uuid+'?profile=fixture'),
    history:await read('/studio/people-edit/'+uuid+'/history?profile=fixture'),
    attributes:await read('/studio/person-attributes/people/'+uuid+'?profile=fixture')
  });
  try {
    await page.goto(process.argv[2]+'/studio?profile=fixture');
    await page.locator('[data-view=people]').click();
    await ready('Demo Alex');
    const response = await page.request.get(process.argv[2]+'/studio/people?profile=fixture&limit=48&offset=0');
    assert.equal(response.status(),200);
    const people = (await response.json()).data.items;
    const alex = people.find(person => person.canonical_label==='Demo Alex');
    const sam = people.find(person => person.canonical_label==='Demo Sam');
    assert.ok(alex?.person_uuid && sam?.person_uuid);

    for (let i=0;i<5;i++) {
      await open('Demo Alex',alex.person_uuid);
      await close();
    }
    for (let i=0;i<5;i++) {
      await page.locator('[data-view=photos]').click();
      await page.locator('[data-view=people]').click();
      await ready('Demo Sam');
      await open('Demo Sam',sam.person_uuid);
      await close();
    }

    let release;
    const gate = new Promise(resolve => {release=resolve;});
    await page.route('**/studio/people-edit?profile=fixture',async route => {
      await gate;
      await route.continue();
    });
    await page.reload({waitUntil:'domcontentloaded'});
    await card('Demo Alex').waitFor();
    assert.equal(await card('Demo Alex').locator('.portrait-open.has-person-actions').count(),0);
    await card('Demo Alex').getByText('Profile editing is loading…').waitFor();
    const before = await page.evaluate(() => window.__personContextMenus);
    await card('Demo Alex').locator('.portrait-open').click({button:'right'});
    assert.equal(await page.evaluate(() => window.__personContextMenus),before+1);
    assert.equal(await page.locator('#people-editor').isVisible(),false);
    await card('Demo Alex').locator('.portrait-open').focus();
    await page.keyboard.press('Shift+F10');
    assert.equal(await page.locator('#people-editor').isVisible(),false);
    await card('Demo Alex').locator('.person-actions summary').click();
    await card('Demo Alex').getByRole('button',{name:'Edit profile'}).click();
    await card('Demo Alex').getByText('Profile editing is loading…').waitFor();
    assert.equal(await page.locator('#people-editor').isVisible(),false);
    await card('Demo Alex').locator('.portrait-open').click();
    await page.locator('[data-view=photos].active').waitFor();
    await page.locator('[data-view=people]').click();
    await card('Demo Alex').waitFor();
    assert.equal(await card('Demo Alex').locator('.portrait-open.has-person-actions').count(),0);
    release();
    await ready('Demo Alex');
    await open('Demo Alex',alex.person_uuid);
    await close();
    await open('Demo Sam',sam.person_uuid);
    await close();
    await page.unroute('**/studio/people-edit?profile=fixture');

    const alexDetail = url => url.pathname==='/studio/people-edit/'+alex.person_uuid;
    const alexBefore = await snapshot(alex.person_uuid);
    const samBefore = await snapshot(sam.person_uuid);
    let releaseDetail;
    const detailGate = new Promise(resolve => {releaseDetail=resolve;});
    const delayedDetail = async route => {await detailGate;await route.continue();};
    await page.route(alexDetail,delayedDetail);
    await ready('Demo Alex');
    await card('Demo Alex').locator('.portrait-open').click({button:'right'});
    await page.locator('#people-editor-message').getByText('Loading…').waitFor();
    await page.locator('#people-editor-close').click();
    await open('Demo Sam',sam.person_uuid);
    const completedBefore = await page.evaluate(uuid =>
      window.__personDetailsFinished.filter(url => url.includes(uuid)).length,alex.person_uuid);
    const lateResponse = page.waitForResponse(response =>
      new URL(response.url()).pathname==='/studio/people-edit/'+alex.person_uuid &&
      response.request().method()==='GET');
    releaseDetail();
    await lateResponse;
    await page.waitForFunction(({uuid,count}) =>
      window.__personDetailsFinished.filter(url => url.includes(uuid)).length>count,
      {uuid:alex.person_uuid,count:completedBefore});
    assert.equal(await page.locator('#people-name').inputValue(),'Demo Sam');
    assert.equal(await page.locator('#people-uuid').textContent(),sam.person_uuid);
    await page.locator('#people-notes').fill('Saved for Sam after Alex completed');
    await page.locator('#people-save').click();
    await page.locator('#people-editor').waitFor({state:'hidden'});
    assert.deepEqual(await snapshot(alex.person_uuid),alexBefore);
    const samAfter = await snapshot(sam.person_uuid);
    assert.equal(samAfter.person.person_uuid,sam.person_uuid);
    assert.equal(samAfter.person.notes,'Saved for Sam after Alex completed');
    assert.equal(samAfter.person.display_name,samBefore.person.display_name);
    assert.deepEqual(samAfter.attributes,samBefore.attributes);
    await page.unroute(alexDetail,delayedDetail);

    const samResponse = await page.request.get(process.argv[2]+'/studio/people-edit/'+sam.person_uuid+'?profile=fixture');
    assert.equal(samResponse.status(),200);
    const awaitedSam = await samResponse.json();
    const wrongIdentity = route => route.fulfill({
      status:200,contentType:'application/json',body:JSON.stringify(awaitedSam)
    });
    await page.route(alexDetail,wrongIdentity);
    await card('Demo Alex').locator('.portrait-open').click({button:'right'});
    await page.getByText('The requested person did not match the loaded profile. Close and reopen this profile.').waitFor();
    assert.equal(await page.locator('#people-save').isDisabled(),true);
    await page.locator('#people-editor-close').click();
    await page.unroute(alexDetail,wrongIdentity);

    await page.route('**/studio/people-edit?profile=fixture',route => route.fulfill({
      status:503,contentType:'application/json',body:JSON.stringify({ok:false,detail:'Synthetic initialization failure'})
    }));
    await page.reload({waitUntil:'domcontentloaded'});
    await card('Demo Alex').getByText('Profile editing is unavailable.').waitFor();
    assert.equal(await card('Demo Alex').locator('.portrait-open.has-person-actions').count(),0);
    await card('Demo Alex').locator('.portrait-open').click({button:'right'});
    assert.equal(await page.locator('#people-editor').isVisible(),false);
    await card('Demo Alex').locator('.person-actions summary').click();
    await card('Demo Alex').getByRole('button',{name:'Edit profile'}).click();
    await card('Demo Alex').getByText('Profile editing is unavailable.').waitFor();
    await card('Demo Alex').locator('.portrait-open').click();
    await page.locator('[data-view=photos].active').waitFor();
    await page.unroute('**/studio/people-edit?profile=fixture');
    await page.locator('[data-view=people]').click();
    await page.reload();
    await open('Demo Sam',sam.person_uuid);
    await close();
    assert.deepEqual(errors,[]);
    console.log('Normal, delayed, failed, switched, repeated and identity-checked editor initialization passed.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error);process.exitCode=1;});
