'use strict';
const assert=require('node:assert/strict'),path=require('node:path'),{chromium}=require('playwright-core');
(async()=>{
 const base=process.argv[2],browser=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});
 const p=await browser.newPage({viewport:{width:1400,height:1000},reducedMotion:'reduce'});p.setDefaultTimeout(12000);
 const errors=[];p.on('pageerror',e=>errors.push(e.message));
 await p.route('**/*',route=>{const u=new URL(route.request().url());if(u.origin!==base||u.searchParams.get('profile')==='production'||u.pathname==='/studio/search/analyze')return route.abort();return route.continue();});
 const root=p.locator('#attribute-filter-groups');
 async function open(){if(await p.locator('#search-dropdown').isHidden())await p.locator('#filter-toggle').click();await root.waitFor({state:'visible'});}
 async function section(title){const s=root.locator('details').filter({has:p.locator(`summary:text-is("${title}")`)});if(!await s.evaluate(e=>e.open))await s.locator('summary').click();return s;}
 async function add(category,field,op,values=[]){await open();const s=await section(category);await s.getByRole('button',{name:'Add '+category.toLowerCase()+' condition',exact:true}).click();
   let row=s.locator('.attribute-condition').last();await row.getByLabel('Attribute',{exact:true}).fill(field);await row.getByLabel('Attribute',{exact:true}).press('Tab');
   row=s.locator('.attribute-condition').last();await row.getByLabel('Match',{exact:true}).selectOption(op);
   for(let i=0;i<values.length;i++){if(i>0&&op!=='range')await row.getByRole('button',{name:'Add value',exact:true}).click();const name=op==='range'?(i?'Maximum':'Minimum'):'Value';await row.getByLabel(name,{exact:true}).nth(op==='range'?0:i).fill(String(values[i]));}
   return row;
 }
 async function apply(expected,target='gallery'){
   const response=p.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes(target==='people'?'/search/attributes':'/search/query'));
   await root.getByRole('button',{name:'Apply attribute filters',exact:true}).click();const r=await response;assert.equal(r.status(),200,await r.text());
   const result=(await r.json()).data;assert.deepEqual(result.items.map(x=>target==='people'?x.canonical_label:x.file_id),expected);
   await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');
   if(target==='gallery')assert.deepEqual(await p.locator('#grid .photo-card').evaluateAll(cards=>cards.map(c=>Number(c.dataset.fileId))),expected);
 }
 async function reset(){await open();await root.getByRole('button',{name:'Reset attribute filters',exact:true}).click();await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');}
 const first=[1,2,...Array.from({length:46},(_,i)=>i+6)];
 try{
  await p.goto(base+'/studio?profile=fixture');await p.locator('#grid[aria-busy=false] .photo-card').first().waitFor();
  await add('Demographics','Race','exact',['example a']);await apply(first);
  await p.locator('#filter-toggle').click();await p.reload();await p.locator('#grid[aria-busy=false] .photo-card').first().waitFor();assert.equal(await p.locator('#grid .photo-card').count(),48);await open();
  assert.equal(await root.getByLabel('Value',{exact:true}).first().inputValue(),'example a');
  await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'attribute-gallery-filters.png'),animations:'disabled'});
  const next=p.waitForResponse(r=>r.url().includes('/search/query')&&r.request().method()==='POST');await p.locator('#next').click();assert.deepEqual((await (await next).json()).data.items.map(x=>x.file_id),Array.from({length:9},(_,i)=>i+52));
  await add('Demographics','Sex','exact',['example y']);await apply([]); // Split-person group photo must not match.
  await reset();await add('Demographics','Race','all',['example a','example b']);await apply(first);
  await reset();await add('Demographics','Race','exclude',['example a']);await apply([1,3]);
  await reset();const height=await add('Physical characteristics','Height','range',[175,180]);await height.getByLabel('Units',{exact:true}).selectOption('in');
  assert.equal(await height.getByLabel('Minimum feet',{exact:true}).inputValue(),'5');await height.getByLabel('Units',{exact:true}).selectOption('cm');assert.ok(Math.abs(Number(await height.getByLabel('Minimum',{exact:true}).inputValue())-175)<1e-8);await apply(first);
  await reset();await add('Physical characteristics','Complexion','unknown');await apply(first);
  await reset();await add('Physical characteristics','Complexion','missing');await apply([1,3]);
  await reset();let c=await section('Image classification');await c.getByLabel('SFW',{exact:true}).check();await apply([2]);await c.getByLabel('SFW',{exact:true}).uncheck();await c.getByLabel('NSFW',{exact:true}).check();await apply([1]);
  await reset();await add('Additional attributes','Favorite sport','exact',['Hiking']);await apply(first);
  await p.locator('#active-filters').getByRole('button',{name:/Favorite sport/}).click();await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');
  await p.locator('nav [data-view=people]').click();await p.getByRole('heading',{name:'People',exact:true}).waitFor();
  await add('Demographics','Race','any',['example a','example c']);await apply(['Demo Alex','Demo Sam'],'people');
  await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'attribute-people-filters.png'),animations:'disabled'});
  await p.locator('#people-filter-favorite').check();await apply([],'people');await p.locator('#people-filter-favorite').uncheck();
  await reset();await open();const adv=await section('Advanced conditions');await adv.getByRole('button',{name:'Add group',exact:true}).click();
  const group=adv.locator('.attribute-group .attribute-group');await group.getByLabel('Group logic',{exact:true}).selectOption('or');await group.getByRole('button',{name:'Add condition',exact:true}).click();
  let row=group.locator('.attribute-condition').first();await row.getByLabel('Attribute',{exact:true}).fill('Race');await row.getByLabel('Attribute',{exact:true}).press('Tab');await row.getByLabel('Value',{exact:true}).fill('example a');
  await group.getByRole('button',{name:'Add condition',exact:true}).click();row=group.locator('.attribute-condition').last();await row.getByLabel('Attribute',{exact:true}).fill('Sex');await row.getByLabel('Attribute',{exact:true}).press('Tab');await row.getByLabel('Value',{exact:true}).fill('example y');
  await apply(['Demo Alex','Demo Sam'],'people');await p.setViewportSize({width:1400,height:1300});await adv.locator('summary').evaluate(e=>e.scrollIntoView({block:'start'}));await p.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'attribute-advanced-builder.png'),animations:'disabled'});
  await group.getByLabel('Group logic',{exact:true}).selectOption('not');await root.getByRole('button',{name:'Apply attribute filters',exact:true}).click();assert.match(await p.locator('#notice').innerText(),/exactly one/);await group.getByLabel('Group logic',{exact:true}).selectOption('or');
  await p.keyboard.press('Escape');assert.equal(await p.locator('#filter-toggle').getAttribute('aria-expanded'),'false');assert.equal(await p.locator('#filter-toggle').evaluate(e=>e===document.activeElement),true);await open();assert.equal(await group.locator('.attribute-condition').count(),2);
  await reset();await p.locator('nav [data-view=photos]').click();await p.locator('#grid[aria-busy=false] .photo-card').first().waitFor();await add('Demographics','Race','exact',['example a']);await apply(first);
  await p.locator('#q').fill('002');await apply([2]);await p.locator('#q').fill('');await apply(first);
  await p.locator('#within-results').click();await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');await open();c=await section('Image classification');await c.getByLabel('SFW',{exact:true}).check();await apply([2]);
  await p.locator('#back-results').click();await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');assert.equal(await p.locator('#grid .photo-card').count(),48);
  await p.locator('#grid .photo-open').first().click();await p.locator('#inspector').waitFor({state:'visible'});await p.locator('#close-inspector').click();assert.match(await p.locator('#active-filters').innerText(),/Race/);
  await p.setViewportSize({width:520,height:850});await open();assert.ok(await root.getByRole('button',{name:'Apply attribute filters',exact:true}).isVisible());
  await p.locator('#clear').click();await p.waitForFunction(()=>document.querySelector('#grid').getAttribute('aria-busy')==='false');assert.equal(await p.locator('#active-filters').isHidden(),true);
  assert.deepEqual(errors,[]);console.log('Attribute filters: single, grouped, multi-value, exclusion, height, state, classification, reload, pagination, within-results, keyboard and compact layout passed.');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
