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
    input.placeholder = target ? 'People/Name' : 'Folder within root';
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
      let selectionChanged = false;
      for (const select of document.querySelectorAll('#pp-fields .pp-folder select')) {
        const previous = select.value;
        fillRoots(select, previous);
        if (!select.disabled && select.value !== previous) selectionChanged = true;
      }
      if (selectionChanged && !$('#pp-review').hidden) invalidate();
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

  const explanations = new Map([
    ['Cheap evidence matches the existing file row.', 'File size and modification time match the catalog.'],
    ['New file in source dry run.', 'New in this folder. Eligible for registration.'],
    ['Recognized image signature does not match the filename extension.', 'The image format differs from its filename extension.'],
    ['File extension is not in the supported image list.', 'This file type is outside image registration.']
  ]);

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
    text.append(element('small','Source folder · file '+item.source_sequence+' of '+item.source_count+' in this inventory'));
    if (item.destination && item.classification !== 'deferred') text.append(element('p','→ ' + item.destination));
    text.append(element('small',labels[item.classification] + (item.duplicate ? ' · Duplicate' : '')),
      element('p',explanations.get(item.reason) || item.reason));
    if (item.asset_id) text.append(item.location_uri ? safeLink(item.asset_id,item.location_uri) : element('small',item.asset_id));
    article.append(text);
    return article;
  }

  async function page(start = 0, showSummary = false) {
    const current = ++version;
    $('#pp-items').replaceChildren();
    $('#pp-range').textContent = 'Loading…';
    $('#pp-prev').disabled = $('#pp-next').disabled = true;
    try {
      const data = await request('/'+scanId+'/results',{offset:start,limit:pageSize,...(filter ? {classification:filter} : {})});
      if (current !== version) return;
      offset = start;
      $('#pp-items').replaceChildren(...data.items.map(card));
      if (showSummary && !$('#library-management').hidden && $('#person-preview').open &&
          !$('#pp-form').contains(document.activeElement)) {
        $('#pp-status').scrollIntoView({block:'start'});
      }
      $('#pp-range').textContent = data.total ? (start+1)+'–'+(start+data.items.length)+' of '+data.total : 'No files';
      $('#pp-prev').disabled = start === 0;
      $('#pp-next').disabled = start + data.items.length >= data.total;
    } catch (error) {
      if (current === version) { invalidate(); report(error.message,true); }
    }
  }

  function preparation(job, selection) {
    const area = $('#pp-prepare');
    const plan = job.summary.consolidation;
    area.replaceChildren();
    if (job.summary.preparation_issue) area.append(element('p',job.summary.preparation_issue,'warning'));
    if (!plan || job.status !== 'complete' || profile !== 'fixture') return;
    const label = element('label',undefined,'inline-check');
    const check = element('input');
    check.type = 'checkbox';
    check.id = 'pp-approve';
    label.append(check, plan.register
      ? 'Back up the fixture, save source history and register '+plan.register+' new files in place.'
      : 'Verify source history. If a new inventory is needed, back up the fixture before saving it.');
    const button = element('button','Prepare move review','primary');
    button.type = 'button';
    button.id = 'pp-prepare-moves';
    button.disabled = true;
    check.onchange = () => { button.disabled = !check.checked; };
    const status = element('p');
    status.setAttribute('role','status');
    area.append(element('p',plan.moves+' files to review for moving · '+plan.held+' held in place. Moving requires separate confirmation.'),
      label,button,status);
    button.onclick = async () => {
      if (active || !check.checked || scanId !== job.scan_id) return;
      if (!StudioMoves.canPrepare()) {
        status.textContent = 'Finish the active managed operation before preparing another.';
        return;
      }
      active = true;
      ++version;
      check.disabled = button.disabled = $('#pp-fields').disabled = true;
      for (const node of document.querySelectorAll('#pp-review button')) node.disabled = true;
      status.textContent = 'Checking the selection and preparing source history…';
      report('Preparing consolidation…');
      try {
        const result = await request('/'+scanId+'/prepare',{},{
          selection,preview_digest:plan.digest,acknowledgement:'REGISTER_NEW_FILES'
        });
        const backup = result.backup === null ? 'Source history unchanged. No preparation backup needed. ' : 'Preparation backup verified. ';
        report(backup+result.registered+' registered · '+result.planned_moves+' ready for move review. No files moved.');
        await StudioMoves.reviewPrepared(result.operation_id);
      } catch (error) {
        report(error.message+' Check saved operations and preview again before retrying.',true);
        $('#pp-status').scrollIntoView({block:'center'});
      } finally {
        scanId = null;
        active = false;
        $('#pp-edit').disabled = $('#pp-fields').disabled = false;
        $('#pp-review').hidden = true;
      }
    };
  }

  function review(job, selection) {
    const summary = job.summary;
    $('#pp-review').hidden = false;
    $('#pp-edit').disabled = false;
    $('#pp-title').textContent = summary.label + ' · ' + job.result_count + (job.result_count === 1 ? ' file' : ' files');
    const counts = $('#pp-counts');
    counts.replaceChildren();
    for (const [key,name] of Object.entries(labels)) {
      const btn = element('button',name);
      btn.type = 'button';
      const n = key === 'duplicate' ? summary.duplicates : key ? summary.counts[key] || 0 : job.result_count;
      btn.dataset.filter = key;
      btn.disabled = !n && key !== '';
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
    if (summary.provisional && !summary.consolidation) notes.append(element('p',
      'Provisional · '+summary.proposed_moves+' paths compared. '+(summary.create_folder ? 'Would create ' : 'Destination ')+
      summary.destination+'. Recheck registration at the destination.', 'warning'));
    if (summary.missing) notes.append(element('p',summary.missing+' catalog paths missing from disk.', 'warning'));
    for (const issue of summary.issues) notes.append(element('p',issue,'warning'));
    if (summary.issue_count > summary.issues.length) notes.append(element('p',summary.issue_count+' issues in total.', 'warning'));
    notes.append(element('small','Duplicates are included in the counts. Analysis coverage has not been checked.'));
    preparation(job, selection);
    filter = '';
    const drawer = $('#library-management');
    if (!drawer.hidden && $('#person-preview').open && drawer.contains(document.activeElement)) {
      $('#pp-title').focus({preventScroll:true});
    }
    page(0, true);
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
      if (document.activeElement === document.body && !$('#library-management').hidden &&
          $('#person-preview').open) $('#pp-cancel').focus({preventScroll:true});
      while (['queued','running'].includes(job.status)) {
        const p = job.progress;
        report((p.phase || 'Checking folders') + (p.files ? ' · '+p.files+' files' : '')+'…');
        await new Promise(resolve => setTimeout(resolve,500));
        job = await request('/'+scanId);
      }
      const complete = job.status === 'complete';
      const blocked = job.summary?.counts?.blocked || 0;
      const outcome = blocked ? blocked + ' blocked. No changes made.' : 'Preview complete. No changes made.';
      report(job.error || (complete ? outcome :
        job.status === 'cancelled' ? 'Preview cancelled.' : 'Incomplete preview. Review the issues below.'), !complete || blocked > 0);
      if (job.summary && !job.error && job.status !== 'cancelled') review(job, body);
    } catch (error) {
      report(error.message,true);
    } finally {
      active = false;
      $('#pp-fields').disabled = false;
      $('#pp-cancel').hidden = true;
    }
  }

  function init() {
    $('#pp-edit').onclick = () => {
      $('#pp-name').focus({preventScroll:true});
      $('#person-preview').scrollIntoView({block:'start'});
    };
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
