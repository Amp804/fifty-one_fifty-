'use strict';
const assert=require('node:assert/strict'),path=require('node:path'),{chromium}=require('playwright-core');
(async()=>{
 const base=process.argv[2],browser=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});
 const p=await browser.newPage({viewport:{width:1400,height:1000},reducedMotion:'reduce'});p.setDefaultTimeout(12000);const errors=[];p.on('pageerror',e=>errors.push(e.message));
 await p.route('**/*',r=>{const u=new URL(r.request().url());if(u.origin!==base||u.searchParams.get('profile')==='production'||u.pathname==='/studio/search/analyze')return r.abort();return r.continue();});
 const panel=p.locator('#saved-panel'),root=p.locator('#attribute-filter-groups');
 const item=name=>panel.locator('.saved-item').filter({has:p.getByRole('heading',{name,exact:true})});
 async function wait(){await p.locator('#grid[aria-busy="false"]').waitFor({state:'attached'});}
 async function openFilters(){if(await p.locator('#search-dropdown').isHidden())await p.locator('#filter-toggle').click();await root.waitFor({state:'visible'});}
 async function list(){await p.getByRole('button',{name:'Saved searches',exact:true}).click();await panel.waitFor({state:'visible'});}
 async function save(name){await panel.locator('#saved-name').fill(name);const result=p.waitForResponse(r=>r.url().includes('/saved-searches')&&['POST','PUT'].includes(r.request().method())&&!r.url().includes('migrate'));await panel.getByRole('button',{name:'Save item',exact:true}).click();const r=await result;assert.equal(r.status(),200,await r.text());await panel.locator('#saved-editor').waitFor({state:'hidden'});return (await r.json()).data;}
 async function run(name,expected){const response=p.waitForResponse(r=>r.url().includes('/run?'));await item(name).getByRole('button',{name:'Run',exact:true}).click();const r=await response;assert.equal(r.status(),200,await r.text());assert.deepEqual((await r.json()).data.items.map(r=>r.file_id??r.identity_id),expected);await wait();}
 try{
  await p.goto(base+'/studio?profile=fixture');await p.getByRole('button',{name:'Saved searches',exact:true}).waitFor();await wait();await openFilters();
  await p.locator('#filter-fields').evaluate(e=>e.closest('details').open=true);await p.locator('#search-name').fill('Legacy browser');await p.locator('#save-live').click();await list();await panel.getByRole('button',{name:'Open browser search: Legacy browser',exact:true}).click();await wait();await openFilters();
  const demo=root.locator('details[data-category="Demographics"]');await demo.locator('summary').click();await demo.getByRole('button',{name:'Add demographics condition',exact:true}).click();
  let row=demo.locator('.attribute-condition');await row.getByLabel('Attribute',{exact:true}).fill('Race');await row.getByLabel('Attribute',{exact:true}).press('Tab');await row.getByLabel('Match',{exact:true}).selectOption('all');await row.getByLabel('Value',{exact:true}).fill('example a');await row.getByRole('button',{name:'Add value',exact:true}).click();await row.getByLabel('Value',{exact:true}).nth(1).fill('example b');
  await p.getByRole('button',{name:'Save Search',exact:true}).click();await panel.locator('#saved-description').fill('Synthetic grouped search');await panel.locator('#saved-favorite').check();const saved=await save('Synthetic favorites');assert.equal(saved.favorite,true);
  await item('★ Synthetic favorites').waitFor();await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'saved-searches-panel.png'),animations:'disabled'});
  await run('★ Synthetic favorites',[1,2,6]);await p.reload();await p.getByRole('button',{name:'Saved searches',exact:true}).waitFor();await wait();assert.match(await p.locator('#title').innerText(),/Synthetic favorites/);
  await openFilters();const advanced=root.locator('details[data-category="Advanced conditions"]');if(!await advanced.evaluate(e=>e.open))await advanced.locator('summary').click();assert.equal(await advanced.getByLabel('Match',{exact:true}).inputValue(),'all',JSON.stringify({saved:saved.definition,ui:await p.evaluate(()=>state.attributeUI)}));
  await p.locator('#q').fill('002');await root.getByRole('button',{name:'Apply attribute filters',exact:true}).click();await wait();assert.match(await p.locator('#title').innerText(),/temporary changes/);
  await p.getByRole('button',{name:'Save Changes',exact:true}).click();await p.locator('#notice').filter({hasText:/^Saved definition updated\.$/}).waitFor({state:'attached'});
  await list();await run('★ Synthetic favorites',[2]);await list();await item('★ Synthetic favorites').getByRole('button',{name:'Duplicate',exact:true}).click();await save('Synthetic duplicate');
  await item('★ Synthetic duplicate').getByRole('button',{name:'Edit details',exact:true}).click();await panel.locator('#saved-pinned').check();await save('Synthetic renamed');
  await panel.locator('#saved-close').click();await p.locator('#grid .photo-check').first().check({force:true});await list();
  await item('📌 ★ Synthetic renamed').getByRole('button',{name:'Make smart collection',exact:true}).click();await panel.getByText('Collection cover',{exact:true}).click();await panel.locator('#saved-use-cover').click();await save('Synthetic smart');await panel.locator('#saved-close').click();
  await p.locator('nav [data-view=collections]').click();await p.locator('#grid').getByRole('heading',{name:/Synthetic smart/}).waitFor({state:'visible'});await wait();assert.match(await p.locator('#grid').innerText(),/Synthetic smart/);await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'smart-collections.png'),animations:'disabled'});
  const evaluated=p.waitForResponse(r=>r.url().includes('/run?'));await p.locator('#grid').getByRole('button',{name:'Open collection',exact:true}).click();assert.deepEqual((await (await evaluated).json()).data.items.map(r=>r.file_id),[2]);await wait();
  const person=(await (await p.request.get(base+'/studio/people-edit?profile=fixture')).json()).data.items.find(r=>r.identity_id===1);
  const changed=await p.request.put(base+'/studio/person-attributes/people/'+person.person_uuid+'?profile=fixture',{data:{changes:[{key:'race',state:'known',value:['Changed'],source:'manual'}]}});assert.equal(changed.status(),200);
  const refresh=p.waitForResponse(r=>r.url().includes('/run?'));await p.locator('#refresh').click();assert.equal((await (await refresh).json()).data.items.length,0);await wait();
  await list();await panel.locator('#saved-list-kind').selectOption('smart');await item('📌 ★ Synthetic smart').waitFor();p.once('dialog',d=>d.accept());await item('📌 ★ Synthetic smart').getByRole('button',{name:'Delete',exact:true}).click();await p.locator('#saved-list').filter({hasNotText:/Synthetic smart/}).waitFor({state:'attached'});
  assert.equal((await (await p.request.get(base+'/studio/files?profile=fixture&limit=48')).json()).data.items.length,6);
  await panel.locator('#saved-close').click();await p.locator('nav [data-view=people]').click();await p.locator('#result-count').filter({hasText:/people/}).waitFor({state:'visible'});await wait();await openFilters();await p.getByRole('button',{name:'Save Search',exact:true}).click();await save('People snapshot');await panel.locator('#saved-list-kind').selectOption('saved');await run('People snapshot',[1,2]);
  assert.deepEqual(errors,[]);console.log('Saved searches: create, restore, reload, temporary edits, explicit update, duplicate, rename, favorites/pins, live smart membership, deletion safety and People target passed.');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
