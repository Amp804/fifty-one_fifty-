'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require('playwright-core');

(async () => {
  const [base, browserExecutable, output] = process.argv.slice(2);
  if (!base || !browserExecutable || !output) throw Error('Pass the local base URL, Chromium path and screenshot folder.');
  const browser = await chromium.launch({headless:true, executablePath:browserExecutable});
  const page = await browser.newPage({viewport:{width:1440,height:960},reducedMotion:'reduce'});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', route => new URL(route.request().url()).origin === base ? route.continue() : route.abort());
  try {
    await page.goto(base+'/studio?profile=fixture');
    await page.locator('#grid[aria-busy=false]').waitFor();
    assert.match(await page.locator('#result-count').innerText(), /24 photos/);
    await page.getByRole('button',{name:'Inspect demo_landscape_001.jpg'}).waitFor();
    await page.waitForFunction(() => [...document.querySelectorAll('#grid img')]
      .filter(image => image.getBoundingClientRect().top < innerHeight && image.getBoundingClientRect().bottom > 0)
      .every(image => image.complete && image.naturalWidth > 0));
    await page.screenshot({path:path.join(output,'5150-demo-gallery.png')});

    await page.locator('[data-view=people]').click();
    await page.getByRole('button',{name:'Create person'}).waitFor();
    await page.getByRole('button',{name:/Open photos of Demo Alex/}).waitFor();
    await page.screenshot({path:path.join(output,'5150-demo-people.png')});

    await page.locator('[data-view=tags]').click();
    await page.getByRole('button',{name:'Create attribute'}).waitFor();
    await page.getByText('Build',{exact:true}).waitFor();
    await page.screenshot({path:path.join(output,'5150-demo-attributes.png')});
    assert.deepEqual(errors,[]);
    process.stdout.write('Synthetic gallery, People, and custom attribute manager passed.\n');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
