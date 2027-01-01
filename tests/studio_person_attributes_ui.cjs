'use strict';
const assert=require('node:assert/strict'),path=require('node:path'),{chromium}=require('playwright-core');
(async()=>{
 const b=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});const p=await b.newPage({viewport:{width:1280,height:850},reducedMotion:'reduce'});p.setDefaultTimeout(10000);const errors=[];p.on('pageerror',e=>errors.push(e.message));
 const field=key=>p.locator(`.attribute-entry[data-attribute="${key}"]`);
 async function waitForPerson(expectedName) {
  await p.locator('#people-save:not(:disabled)').waitFor({state:'visible'});
  assert.equal(await p.locator('#people-name').inputValue(), expectedName);
 }
 const openPerson=async()=>{const card=p.locator('.people-card').filter({hasText:'Synthetic Attribute Editor'});await card.locator('.portrait-open.has-person-actions').waitFor({state:'visible'});await card.locator('.portrait-open').click({button:'right'});await waitForPerson('Synthetic Attribute Editor');};
 const save=async()=>{await p.locator('#people-save').click();await p.locator('#people-editor').waitFor({state:'hidden'});};
 try{
  await p.goto(process.argv[2]+'/studio?profile=fixture');await p.locator('[data-view=people]').click();await p.locator('#people-create').waitFor({state:'visible'});
  await p.locator('.people-card').filter({hasText:'Demo Alex'}).locator('.portrait-open.has-person-actions').waitFor({state:'visible'});await p.locator('.people-card').filter({hasText:'Demo Alex'}).locator('.portrait-open').click({button:'right'});await waitForPerson('Demo Alex');
  const originalUuid=await p.locator('#people-uuid').textContent();const original=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+originalUuid+'?profile=fixture')).json()).data.items.find(x=>x.key==='height');
  await p.locator('.attribute-category').filter({hasText:'Physical characteristics'}).locator('summary').click();await field('height').getByLabel('Height units').selectOption('ftin');await field('height').getByLabel('Height units').selectOption('cm');await save();
  const preserved=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+originalUuid+'?profile=fixture')).json()).data.items.find(x=>x.key==='height');assert.deepEqual(preserved,original);assert.equal(preserved.unit,'m');assert.equal(preserved.source,'reviewed');
  await p.locator('.people-card').filter({hasText:'Demo Alex'}).locator('.portrait-open').click({button:'right'});await waitForPerson('Demo Alex');
  await p.locator('.attribute-category').filter({hasText:'Hair'}).locator('summary').click();await field('natural_hair_color').getByLabel('Natural hair color value',{exact:true}).nth(1).fill('Changed');await save();
  const hair=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+originalUuid+'?profile=fixture')).json()).data.items.find(x=>x.key==='natural_hair_color');assert.deepEqual(hair.value,['Line one\r\nLine two','Changed']);
  await p.locator('#people-create').click();await p.locator('#people-save:not(:disabled)').waitFor();
  await p.locator('#people-name').fill('Synthetic Attribute Editor');
  await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();
  await field('sex').getByLabel('Sex status').selectOption('unknown');
  await field('race').getByLabel('Race status').selectOption('known');await field('race').getByLabel('Race value',{exact:true}).first().fill('Example A');
  await field('race').getByRole('button',{name:'Add Race value'}).click();await field('race').getByLabel('Race value',{exact:true}).nth(1).fill('Example B');
  await field('country_of_origin').getByLabel('Country of origin status').selectOption('known');await field('country_of_origin').getByLabel('Country of origin value',{exact:true}).fill('Canada');
  assert.equal(await field('country_of_origin').getByLabel('Country of origin value',{exact:true}).getAttribute('list'),'attribute-suggestions-country_of_origin');
  await p.locator('.attribute-category').filter({hasText:'Other attributes'}).locator('summary').click();await field('favorite_sport').getByLabel('Favorite sport status').selectOption('known');await field('favorite_sport').getByLabel('Favorite sport value').selectOption('Hiking');await p.locator('.attribute-category').filter({hasText:'Other attributes'}).locator('summary').click();
  await p.locator('.attribute-category').filter({hasText:'Physical characteristics'}).locator('summary').click();
  await field('height').getByLabel('Height status').selectOption('known');await field('height').getByLabel('Height centimeters').fill('180');
  await field('height').getByLabel('Height units').selectOption('ftin');assert.equal(await field('height').getByLabel('Height feet').inputValue(),'5');assert.ok(Math.abs(Number(await field('height').getByLabel('Height inches').inputValue())-10.866141732)<1e-7);
  await field('height').getByLabel('Height units').selectOption('cm');assert.ok(Math.abs(Number(await field('height').getByLabel('Height centimeters').inputValue())-180)<1e-8);
  await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();await p.setViewportSize({width:1280,height:1450});await p.locator('#people-editor').evaluate(e=>e.scrollTop=0);await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'person-attribute-editor.png'),animations:'disabled'});
  await save();await p.getByRole('heading',{name:'Synthetic Attribute Editor',exact:true}).waitFor();await p.reload();await p.getByRole('heading',{name:'Synthetic Attribute Editor',exact:true}).waitFor();await openPerson();
  await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();assert.equal(await field('sex').getByLabel('Sex status').inputValue(),'unknown');assert.deepEqual(await field('race').getByLabel('Race value',{exact:true}).evaluateAll(nodes=>nodes.map(node=>node.value)),['Example A','Example B']);
  await p.locator('.attribute-category').filter({hasText:'Other attributes'}).locator('summary').click();assert.equal(await field('favorite_sport').getByLabel('Favorite sport value').inputValue(),'Hiking');await p.locator('.attribute-category').filter({hasText:'Other attributes'}).locator('summary').click();
  await p.locator('.attribute-category').filter({hasText:'Physical characteristics'}).locator('summary').click();assert.equal(await field('height').getByLabel('Height centimeters').inputValue(),'180');
  const uuid=await p.locator('#people-uuid').textContent();const history=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+uuid+'/history?profile=fixture')).json()).data.items;assert.equal(new Set(history.filter(x=>['sex','race','country_of_origin','height'].includes(x.key)).map(x=>x.operation_id)).size,1);const before=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+uuid+'?profile=fixture')).json()).data.items.find(x=>x.key==='height');
  await field('height').getByLabel('Height units').selectOption('ftin');await field('height').getByLabel('Height units').selectOption('cm');await save();
  const after=(await (await p.request.get(process.argv[2]+'/studio/person-attributes/people/'+uuid+'?profile=fixture')).json()).data.items.find(x=>x.key==='height');assert.deepEqual(after,before);
  await openPerson();await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();await field('race').getByRole('button',{name:'Remove Race value'}).first().click();
  p.once('dialog',async dialog=>{assert.match(dialog.message(),/unsaved/i);await dialog.dismiss();});await p.locator('#people-cancel').click();assert.equal(await p.locator('#people-editor').isVisible(),true);
  p.once('dialog',dialog=>dialog.accept());await p.locator('#people-cancel').click();await p.locator('#people-editor').waitFor({state:'hidden'});
  await openPerson();await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();assert.deepEqual(await field('race').getByLabel('Race value',{exact:true}).evaluateAll(nodes=>nodes.map(node=>node.value)),['Example A','Example B']);
  await field('race').getByRole('button',{name:'Add Race value'}).click();await field('race').getByLabel('Race value',{exact:true}).nth(2).fill('Example C');
  await field('sex').getByLabel('Sex status').selectOption('missing');await field('ethnicity').getByLabel('Ethnicity status').selectOption('unknown');
  await p.locator('.attribute-category').filter({hasText:'Physical characteristics'}).locator('summary').click();await field('height').getByLabel('Height units').selectOption('ftin');await field('height').getByLabel('Height feet').fill('5');await field('height').getByLabel('Height inches').fill('11');await save();
  await p.reload();await p.getByRole('heading',{name:'Synthetic Attribute Editor',exact:true}).waitFor();await openPerson();
  await p.locator('.attribute-category').filter({hasText:'Demographics'}).locator('summary').click();assert.equal(await field('sex').getByLabel('Sex status').inputValue(),'missing');assert.equal(await field('ethnicity').getByLabel('Ethnicity status').inputValue(),'unknown');assert.deepEqual(await field('race').getByLabel('Race value',{exact:true}).evaluateAll(nodes=>nodes.map(node=>node.value)),['Example A','Example B','Example C']);
  await p.locator('.attribute-category').filter({hasText:'Physical characteristics'}).locator('summary').click();assert.equal(await field('height').getByLabel('Height units').inputValue(),'ftin');assert.equal(await field('height').getByLabel('Height feet').inputValue(),'5');assert.ok(Math.abs(Number(await field('height').getByLabel('Height inches').inputValue())-11)<1e-8);
  assert.deepEqual(errors,[]);console.log('Attribute creation, atomic saves, cancellation, unknown/missing, conversion and reload passed.');
 }finally{await b.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
