'use strict';

const StudioPersonPreview = (() => {
  const labels = {'': 'All files', registered: 'Registered', eligible: 'Eligible',
    deferred: 'Deferred', blocked: 'Blocked', duplicate: 'Duplicates'};
  const pageSize = 24;
  let roots = [], scanId, active = false, filter = '', offset = 0, version = 0;
  let targetEdited = false;

  function report(message, error = false) {
    $('#pp-status').textContent = message;
    $('#pp-status').classList.toggle('error', error);
  }

  function invalidate() {
    if (active) return;
    version++;
    scanId = null;
    $('#pp-review').hidden = true;
    report('');
  }

  function fillRoots(select, requested) {
    const empty = element('option', 'Choose a root');
    empty.value = '';
    select.replaceChildren(empty);
    for (const root of roots) {
      const option = element('option', root.name + (root.available ? '' : ' · unavailable'));
      option.value = root.root_id;
      option.disabled = !root.available;
      select.append(option);
    }
    const available = roots.filter(r => r.available);
    select.value = available.some(r => r.root_id === requested) ? requested :
      available.length === 1 ? available[0].root_id : '';
  }

  function suggest() {
    if (!targetEdited) $('#pp-target input').value = $('#pp-name').value.trim();
  }

  function addFolder(target = false, root = '', folder = '') {
    const box = element('div', undefined, 'pp-folder');
    const heading = element('header');
    const select = element('select');
    const input = element('input');
    input.required = select.required = true;
    input.maxLength = 1000;
    input.placeholder = target ? 'People / name' : 'Folder within root';
    input.value = folder;
    fillRoots(select, root);
    const rootLabel = element('label','Root'), pathLabel = element('label','Folder');
    rootLabel.append(select);
    pathLabel.append(input);
    const action = element('button',target ? 'Use name' : 'Remove');
    action.type = 'button';
    if (target) {
      input.oninput = () => { targetEdited = true; };
      action.onclick = () => { targetEdited = false; suggest(); invalidate(); input.focus(); };
    } else {
      action.onclick = () => { box.remove(); mode(); invalidate(); $('#pp-add').focus(); };
    }
    heading.append(element('strong',target ? 'Destination' : 'Source'), action);
    box.append(heading,rootLabel,pathLabel);
    $(target ? '#pp-target' : '#pp-sources').append(box);
    return input;
  }

  function mode() {
    const here = $('#pp-mode').value === 'here';
    const sources = [...$('#pp-sources').children];
    sources.forEach((box,i) => {
      $('strong',box).textContent = here ? 'Current location' : 'Source ' + (i+1);
      $('button',box).hidden = sources.length === 1;
    });
    $('#pp-mode option').disabled = sources.length > 1;
    $('#pp-add').hidden = here;
    $('#pp-add').disabled = sources.length >= 8;
    $('#pp-target').hidden = here;
    for (const field of document.querySelectorAll('#pp-target input,#pp-target select')) field.disabled = here;
    suggest();
  }

  function populate(values, applied) {
    if (active) return;
    roots = values;
    if (!$('#pp-sources').children.length) {
      addFolder(false, applied.root, applied.folder);
      addFolder(true, applied.root);
      mode();
    } else {
      for (const select of document.querySelectorAll('#pp-fields .pp-folder select')) {
        fillRoots(select, select.value);
      }
    }
  }

  function read(box) {
    return {root_id:$('select',box).value, folder:$('input',box).value};
  }

  async function request(suffix, params = {}, body) {
    const query = new URLSearchParams({profile, ...params});
    const options = {cache:'no-store'};
    if (body) Object.assign(options, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const response = await fetch('/studio/person-previews'+suffix+'?'+query, options);
    const result = await response.json();
    if (!response.ok || !result.ok) {
      throw Error(typeof result.detail === 'string' ? result.detail :
        result.detail?.[0]?.msg || 'Could not load preview. Check the folders and retry.');
    }
    return result.data;
  }

  function card(item) {
    const article = element('article');
    if (item.asset_id && item.classification === 'registered') {
      const img = element('img');
      img.loading = 'lazy';
      img.src = media(item.file_id,256);
      img.alt = '';
      img.onerror = () => img.remove();
      article.append(img);
    }
    const text = element('div');
    text.append(element('strong',item.root_id + ' / ' + item.relative_path));
    if (item.destination) text.append(element('p','→ ' + item.destination));
    text.append(element('small',labels[item.classification] + (item.duplicate ? ' · Duplicate' : '')),
      element('p',item.reason));
    if (item.asset_id) text.append(item.location_uri ? safeLink(item.asset_id,item.location_uri) : element('small',item.asset_id));
    article.append(text);
    return article;
  }

  async function page(start = 0) {
    const current = ++version;
    $('#pp-items').replaceChildren();
    $('#pp-range').textContent = 'Loading…';
    $('#pp-prev').disabled = $('#pp-next').disabled = true;
    try {
      const data = await request('/'+scanId+'/results',{offset:start,limit:pageSize,...(filter ? {classification:filter} : {})});
      if (current !== version) return;
      offset = start;
      $('#pp-items').replaceChildren(...data.items.map(card));
      $('#pp-range').textContent = data.total ? (start+1)+'–'+(start+data.items.length)+' of '+data.total : 'No files';
      $('#pp-prev').disabled = start === 0;
      $('#pp-next').disabled = start + data.items.length >= data.total;
    } catch (error) {
      if (current === version) { invalidate(); report(error.message,true); }
    }
  }

  function review(job) {
    const summary = job.summary;
    $('#pp-review').hidden = false;
    $('#pp-title').textContent = summary.label + ' · ' + job.result_count + ' files';
    const counts = $('#pp-counts');
    counts.replaceChildren();
    for (const [key,name] of Object.entries(labels)) {
      const btn = element('button',name);
      btn.type = 'button';
      const n = key === 'duplicate' ? summary.duplicates : key ? summary.counts[key] || 0 : job.result_count;
      btn.append(element('strong',String(n)));
      btn.setAttribute('aria-pressed',String(!key));
      btn.onclick = () => {
        filter = key;
        for (const b of counts.children) b.setAttribute('aria-pressed',String(b === btn));
        page();
      };
      counts.append(btn);
    }
    const notes = $('#pp-notes');
    notes.replaceChildren();
    if (summary.provisional) notes.append(element('p',
      'Provisional · '+summary.proposed_moves+' paths compared. '+(summary.create_folder ? 'Would create ' : 'Destination ')+
      summary.destination+'. Recheck registration at the destination.', 'warning'));
    if (summary.missing) notes.append(element('p',summary.missing+' catalog paths missing from disk.', 'warning'));
    for (const issue of summary.issues) notes.append(element('p',issue,'warning'));
    if (summary.issue_count > summary.issues.length) notes.append(element('p',summary.issue_count+' issues in total.', 'warning'));
    notes.append(element('small','Duplicates overlap other totals. Analysis coverage unknown. Refresh after any changes.'));
    filter = '';
    $('#pp-title').focus();
    page();
  }

  async function start(event) {
    event.preventDefault();
    if (active) return;
    invalidate();
    const here = $('#pp-mode').value === 'here';
    const body = {label:$('#pp-name').value.trim(),in_place:here,recursive:$('#pp-recursive').checked,
      sources:[...$('#pp-sources').children].map(read), destination:here ? null : read($('#pp-target'))};
    active = true;
    $('#pp-fields').disabled = true;
    report('Starting preview…');
    try {
      let job = await request('',{},body);
      scanId = job.scan_id;
      $('#pp-cancel').hidden = false;
      while (['queued','running'].includes(job.status)) {
        const p = job.progress;
        report((p.phase || 'Checking folders') + (p.files ? ' · '+p.files+' files' : '')+'…');
        await new Promise(resolve => setTimeout(resolve,500));
        job = await request('/'+scanId);
      }
      const complete = job.status === 'complete';
      report(job.error || (complete ? 'Preview complete. No changes made.' :
        job.status === 'cancelled' ? 'Preview cancelled.' : 'Incomplete preview. Review the issues below.'), !complete);
      if (job.summary && !job.error && job.status !== 'cancelled') review(job);
    } catch (error) {
      report(error.message,true);
    } finally {
      active = false;
      $('#pp-fields').disabled = false;
      $('#pp-cancel').hidden = true;
    }
  }

  function init() {
    $('#pp-form').onsubmit = start;
    $('#pp-form').oninput = invalidate;
    $('#pp-name').oninput = suggest;
    $('#pp-mode').onchange = () => { mode(); invalidate(); };
    $('#pp-add').onclick = () => { const input = addFolder(); mode(); invalidate(); input.focus(); };
    $('#pp-prev').onclick = () => page(Math.max(0, offset-pageSize));
    $('#pp-next').onclick = () => page(offset+pageSize);
    $('#pp-cancel').onclick = async () => {
      try { await request('/'+scanId+'/cancel',{},{}); }
      catch (error) { if (active) report(error.message,true); }
    };
  }
  return {init,populate};
})();
