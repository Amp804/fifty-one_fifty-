'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require('playwright-core');
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});
  const page=await browser.newPage({viewport:{width:1280,height:850},reducedMotion:'reduce'});
  async function waitForEditor(expectedName) {
    await page.locator('#people-editor-form:not([inert])').waitFor({state:'visible'});
    if (expectedName !== undefined) {
      assert.equal(await page.locator('#people-name').inputValue(), expectedName);
    }
  }
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  try {
    await page.goto(process.argv[2]+'/studio?profile=fixture');
    await page.locator('[data-view="people"]').click();
    await page.locator('#people-create').waitFor({state:'visible'});
    await page.locator('#people-create').click();
    await waitForEditor();
    await page.locator('#people-name').fill('Fixture Editor Person');
    await page.locator('#people-notes').fill('Saved in the fixture');
    await page.locator('#people-favorite').check();
    await page.locator('#people-alias-input').fill('Editor Alias');
    await page.locator('#people-alias-add').click();
    await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'people-editor-create.png'),animations:'disabled'});
    await page.locator('#people-save').click();
    await page.locator('#people-editor').waitFor({state:'hidden'});
    await page.getByRole('heading',{name:'Fixture Editor Person'}).waitFor();
    await page.reload();
    await page.getByRole('heading',{name:'Fixture Editor Person'}).waitFor();
    await page.locator('#q').fill('Editor Alias');
    await page.locator('#filters button[type=submit]').click();
    const card=page.locator('.people-card').filter({hasText:'Fixture Editor Person'});
    await card.locator('.portrait-open.has-person-actions').waitFor({state:'visible'});await card.locator('.person-actions summary').click();await card.getByRole('button',{name:'Edit profile'}).click();
    await waitForEditor('Fixture Editor Person');
    assert.equal(await page.locator('#people-name').inputValue(),'Fixture Editor Person');
    assert.equal(await page.locator('#people-notes').inputValue(),'Saved in the fixture');
    assert.equal(await page.locator('#people-favorite').isChecked(),true);
    assert.equal(await page.locator('#people-alias-list').innerText().then(x=>x.includes('Editor Alias')),true);
    await page.locator('#people-technical summary').click();
    assert.match(await page.locator('#people-uuid').innerText(),/^[0-9a-f-]{36}$/);
    await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'people-editor-existing.png'),animations:'disabled'});
    await page.locator('#people-name').fill('Fixture Editor Updated');
    await page.locator('#people-save').click();
    await page.locator('#people-editor').waitFor({state:'hidden'});
    await page.getByRole('heading',{name:'Fixture Editor Updated'}).waitFor();
    await page.reload();await page.getByRole('heading',{name:'Fixture Editor Updated'}).waitFor();
    const updated=page.locator('.people-card').filter({hasText:'Fixture Editor Updated'});
    const editButton=updated.getByRole('button',{name:'Edit profile'});
    await updated.locator('.portrait-open.has-person-actions').waitFor({state:'visible'});await updated.locator('.person-actions summary').click();await editButton.click();
    await waitForEditor('Fixture Editor Updated');
    await page.getByRole('button',{name:'Remove alias Editor Alias'}).click();
    page.once('dialog',dialog=>dialog.accept());await page.keyboard.press('Escape');
    assert.equal(await updated.locator('.person-actions summary').evaluate(el=>el===document.activeElement),true);
    await updated.locator('.person-actions summary').click();await editButton.click();
    await page.getByRole('button',{name:'Remove alias Editor Alias'}).waitFor();
    await page.getByRole('button',{name:'Remove alias Editor Alias'}).click();
    await page.locator('#people-save').click();await page.locator('#people-editor').waitFor({state:'hidden'});
    await page.locator('#q').fill('');await page.locator('#filters button[type=submit]').click();
    await page.getByRole('heading',{name:'Fixture Editor Updated'}).waitFor();
    await page.reload();
    const reopened=page.locator('.people-card').filter({hasText:'Fixture Editor Updated'});await reopened.locator('.portrait-open.has-person-actions').waitFor({state:'visible'});await reopened.locator('.person-actions summary').click();await reopened.getByRole('button',{name:'Edit profile'}).click();
    await waitForEditor('Fixture Editor Updated');
    assert.equal(await page.locator('#people-alias-list').innerText(),'No aliases yet.');
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
