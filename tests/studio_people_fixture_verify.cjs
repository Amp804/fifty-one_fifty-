'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),{chromium}=require('playwright-core');
const base=process.argv[2], phase=process.argv[3], dir=process.env.STUDIO_TEST_SCREENSHOTS, manifest=path.join(dir,'fixture-verification.json');
(async()=>{
 const b=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});
 const page=await b.newPage({viewport:{width:1280,height:850},reducedMotion:'reduce'});page.setDefaultTimeout(12000);
 const errors=[];page.on('pageerror',e=>errors.push(e.message));page.on('response',r=>{if(r.status()>=400&&!r.url().endsWith('/favicon.ico')&&!(phase==='saved'&&r.status()===422))errors.push(`${r.status()} ${r.url()}`);});
 await page.route('**/*',route=>{const u=new URL(route.request().url());if(u.origin!==base||u.searchParams.get('profile')==='production'||u.pathname==='/studio/search/analyze')return route.abort();return route.continue();});
 try {
  if(phase==='saved') await page.addInitScript(()=>{if(!sessionStorage.getItem('verification-seeded')){sessionStorage.setItem('verification-seeded','yes');sessionStorage.setItem('fifty-one-fifty:studio:v1:fixture',JSON.stringify({view:'photos',filters:{sort:'unknown'},offset:0}));localStorage.setItem('studio:module-borders','true');}});
  await page.goto(base+'/studio?profile=fixture');
  if(phase==='saved'){
   await page.getByText('Search could not finish').waitFor();assert.match(await page.locator('#empty-description').innerText(),/selected sort is unavailable/i);
   assert.equal(await page.locator('#show-borders').isChecked(),true);await page.locator('#reset-search').click();await page.getByText('1–24 photos').waitFor();
   await page.reload();await page.getByText('1–24 photos').waitFor();assert.equal(await page.locator('#show-borders').isChecked(),true);
   console.log('Simulated saved filters: specific error, explicit reset and unrelated preference retained.');
  } else if(phase==='restart'){
   await page.locator('#grid[aria-busy="false"] .photo-card').first().waitFor();
   const saved=JSON.parse(fs.readFileSync(manifest,'utf8'));
   await page.locator('[data-view="people"]').click();await page.getByRole('heading',{name:saved.name,exact:true}).waitFor();
   const card=page.locator('.people-card').filter({hasText:saved.name});await card.locator('.person-actions summary').click();await card.getByRole('button',{name:'Edit profile'}).click();
   await page.waitForFunction(value=>document.querySelector('#people-name').value===value,saved.name);
   assert.equal(await page.locator('#people-notes').inputValue(),'Synthetic verification after edit');
   assert.match(await page.locator('#people-alias-list').innerText(),/verify-alias/);await page.locator('#people-cancel').click();
   await page.locator('[data-view="photos"]').click();await page.locator(`.photo-card[data-file-id="${saved.fileId}"] .photo-open`).click();
   await page.locator('.inspector-person').filter({hasText:saved.second}).getByText('confirmed').waitFor();
   assert.equal(await page.locator('.inspector-person').filter({hasText:saved.name}).count(),0);
   console.log('Restart: profiles, edits, alias and reviewed association persist.');
  } else {
   await page.locator('#grid[aria-busy="false"] .photo-card').first().waitFor();
   assert.equal(await page.locator('#grid .photo-card').count(),24);
   await page.waitForFunction(()=>[...document.querySelectorAll('#grid img')].filter(i=>i.getBoundingClientRect().top<innerHeight).every(i=>i.complete&&i.naturalWidth>0));
   await page.screenshot({path:path.join(dir,'fixture-working-gallery.png'),animations:'disabled'});
   await page.locator('#q').fill('demo_landscape_001');await page.locator('#filters button[type=submit]').click();await page.getByText('1–1 photos').waitFor();
   await page.locator('#filter-toggle').click();await page.locator('#filter-fields input[name=include]').fill('warm');await page.locator('#filters button[type=submit]').click();await page.getByText('1–1 photos').waitFor();
   await page.locator('#filter-toggle').click();await page.locator('#clear').click();await page.getByText('1–24 photos').waitFor();await page.keyboard.press('Escape');
   await page.locator('#sort').selectOption('filename');await page.getByText('1–24 photos').waitFor();
   const apiPage=await page.request.get(base+'/studio/files?profile=fixture&sort=file_id&offset=5&limit=5');const slice=(await apiPage.json()).data;assert.deepEqual(slice.items.map(x=>x.file_id),[6,7,8,9,10]);assert.equal(slice.has_more,true);
   await page.locator('#jump-page').fill('2');await page.locator('#go-page').click();await page.getByText('No photos found').waitFor();await page.locator('#previous').click();await page.getByText('1–24 photos').waitFor();
   await page.locator('[data-view="people"]').click();await page.getByRole('heading',{name:'Synthetic Demo Avery'}).waitFor();
   await page.screenshot({path:path.join(dir,'fixture-working-people.png'),animations:'disabled'});
   await page.locator('.people-card').filter({hasText:'Synthetic Demo Avery'}).locator('.portrait-open').click();await page.getByRole('heading',{name:'Synthetic Demo Avery',exact:true}).waitFor();
   await page.locator('#grid[aria-busy="false"] .photo-card').first().waitFor();await page.screenshot({path:path.join(dir,'fixture-working-profile.png'),animations:'disabled'});
   await page.locator('[data-view="people"]').click();await page.locator('#people-create').waitFor({state:'visible'});
   const stamp=Date.now();const name='Synthetic Verification '+stamp, second='Synthetic Verification Partner '+stamp;
   async function create(value,alias){await page.locator('#people-create').click();await page.locator('#people-name').fill(value);await page.locator('#people-notes').fill('Synthetic verification');if(alias){await page.locator('#people-alias-input').fill(alias);await page.locator('#people-alias-add').click();}await page.locator('#people-save').click();await page.locator('#people-editor').waitFor({state:'hidden'});await page.getByRole('heading',{name:value,exact:true}).waitFor();}
   await create(name,'verify-alias-'+stamp);await create(second,null);
   let person=page.locator('.people-card').filter({hasText:name}).filter({hasNotText:second});await person.locator('.person-actions summary').click();await person.getByRole('button',{name:'Edit profile'}).click();
   await page.waitForFunction(v=>document.querySelector('#people-name').value===v,name);await page.locator('#people-notes').fill('Synthetic verification after edit');await page.locator('#people-save').click();await page.locator('#people-editor').waitFor({state:'hidden'});
   await page.locator('#q').fill('verify-alias-'+stamp);await page.locator('#filters button[type=submit]').click();await page.getByRole('heading',{name,exact:true}).waitFor();
   await page.locator('[data-view="photos"]').click();
   const files=await page.request.get(base+'/studio/files?profile=fixture&assignment=unassigned&limit=1');const rows=(await files.json()).data.items;assert.ok(rows.length,'fixture needs an unassigned image');const fileId=rows[0].file_id;
   await page.locator(`.photo-card[data-file-id="${fileId}"] .photo-check`).check();await page.locator('#assign-people').click();
   await page.getByRole('checkbox',{name:new RegExp('^Select '+name+' \\(person ')}).check();await page.getByRole('checkbox',{name:new RegExp('^Select '+second+' \\(person ')}).check();
   await page.locator('#assignment-preview').click();await page.locator('#assignment-confirm').waitFor({state:'visible'});await page.screenshot({path:path.join(dir,'fixture-working-assignment.png'),animations:'disabled'});
   await page.locator('#assignment-confirm').click();await page.getByText('2 associations changed. You can undo this operation.').waitFor();await page.locator('#assignment-cancel').click();
   await page.locator(`.photo-card[data-file-id="${fileId}"] .photo-open`).click();await page.locator('.inspector-person').filter({hasText:second}).getByText('confirmed').waitFor();await page.locator('.inspector-person').filter({hasText:name}).getByText('confirmed').waitFor();
   await page.getByRole('button',{name:'Manage people'}).click();await page.getByRole('checkbox',{name:new RegExp('^Select '+name+' \\(person ')}).check();await page.locator('#assignment-action').selectOption('remove');await page.locator('#assignment-preview').click();await page.locator('#assignment-confirm').click();await page.getByText('1 association changed. You can undo this operation.').waitFor();await page.locator('#assignment-cancel').click();
   await page.locator('.inspector-person').filter({hasText:second}).waitFor();assert.equal(await page.locator('.inspector-person').filter({hasText:name}).count(),0);
   fs.writeFileSync(manifest,JSON.stringify({name,second,fileId},null,2));
   console.log('Fresh fixture: gallery, thumbnails, search, filters, reset, sorting, paged API, people, profile, create/edit, alias, group assignment and removal passed.');
  }
  assert.deepEqual(errors,[]);
 } finally {await b.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
