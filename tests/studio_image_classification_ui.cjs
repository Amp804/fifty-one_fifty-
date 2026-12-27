'use strict';
const assert=require('node:assert/strict'),path=require('node:path'),{chromium}=require('playwright-core');
(async()=>{const browser=await chromium.launch({headless:true,executablePath:process.env.STUDIO_TEST_CHROMIUM});const page=await browser.newPage({viewport:{width:1280,height:850},reducedMotion:'reduce'});page.setDefaultTimeout(10000);const errors=[];page.on('pageerror',e=>errors.push(e.message));try{
 await page.goto(process.argv[2]+'/studio?profile=fixture');await page.locator('#grid[aria-busy=false] .photo-card').first().waitFor();
 await page.locator('.photo-card[data-file-id="1"] .photo-check').check();await page.locator('.photo-card[data-file-id="2"] .photo-check').check();
 await page.locator('#classification-choice').selectOption('sfw');const saved=page.waitForResponse(r=>r.url().includes('/studio/image-classification?')&&r.request().method()==='POST');await page.locator('#classify-selected').click();await saved;await page.locator('#grid[aria-busy=false] .photo-card').first().waitFor();
 await page.locator('#clear-selection').click();await page.locator('.photo-card[data-file-id="1"] .photo-open').click();
 const classification=page.locator('#inspector').getByLabel('Image classification');await classification.waitFor();assert.equal(await classification.inputValue(),'sfw');
 await classification.selectOption('nsfw');await classification.scrollIntoViewIfNeeded();await page.screenshot({path:path.join(process.env.STUDIO_TEST_SCREENSHOTS,'image-classification.png'),animations:'disabled'});
 await page.getByRole('button',{name:'Save classification',exact:true}).click();await page.getByText('Image classification saved.').waitFor();
 await page.locator('#close-inspector').click();await page.locator('#filter-toggle').click();await page.locator('select[name=classification]').selectOption('nsfw');await page.locator('#filters button[type=submit]').click();
 await page.getByText('1–1 photos').waitFor();assert.equal(await page.locator('#grid .photo-card').first().getAttribute('data-file-id'),'1');
 await page.reload();await page.getByText('1–1 photos').waitFor();assert.equal(await page.locator('#grid .photo-card').first().getAttribute('data-file-id'),'1');assert.deepEqual(errors,[]);
 }finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
