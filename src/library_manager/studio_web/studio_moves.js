'use strict';
const StudioMoves = (() => {
  let enabled = false, initialized = false, roots = [], fileIds = [], operation = null, busy = false;
  let timer, version = 0, folderVersion = 0, historyVersion = 0, opener = null;
  const key = () => storageKey + ':managed-operation';
  const running = value => ['running','queued','cancelling'].includes(value);
  const ready = value => ['ready','previewed'].includes(value);
  const resumable = value => ['paused','indeterminate'].includes(value);
  const unresolved = value => running(value) || resumable(value);
  const locationText = (root,path) => [root,path].filter(Boolean).join(' / ');
  const $m = id => $('#managed-' + id);
  function button(text, action) {
    const node = element('button',text);
    node.type = 'button'; node.onclick = action;
    return node;
  }
  async function request(suffix='',method='GET',body,params={}) {
    const query = new URLSearchParams({profile,...params});
    const options = {method,cache:'no-store'};
    if (body !== undefined) {
      options.headers = {'Content-Type':'application/json'};
      options.body = JSON.stringify(body);
    }
    const response = await fetch('/studio/file-operations'+suffix+'?'+query,options);
    const result = await response.json();
    if (!response.ok || !result.ok) throw Error(typeof result.detail === 'string' ? result.detail : 'Managed file request failed.');
    return result.data;
  }
  function report(text='',error=false) {
    $m('message').textContent = text;
    $m('message').classList.toggle('error',error);
  }
  function remember(id) {
    try { if (id) sessionStorage.setItem(key(),id); else sessionStorage.removeItem(key()); } catch {}
  }
  function controls() {
    const status = operation?.status, confirmed = $m('confirm').checked;
    const exact = Boolean(operation?.preview_digest && operation?.moves?.length && !operation?.blocked?.length);
    const canApply = ready(status) && exact;
    const canResume = resumable(status) && exact;
    $m('confirm-label').hidden = !(canApply || canResume);
    $m('apply').hidden = !canApply; $m('apply').disabled = busy || !confirmed;
    $m('resume').hidden = !canResume; $m('resume').disabled = busy || !confirmed;
    $m('cancel').hidden = !running(status); $m('cancel').disabled = busy;
    $m('preview').disabled = busy || unresolved(status);
    $m('saved').disabled = busy || unresolved(status);
    for (const input of $m('form').querySelectorAll('input,select')) input.disabled = busy || unresolved(status);
    $m('open-selection').disabled = busy || unresolved(status);
  }
  function selectionChanged() {
    const visible = initialized && selectedFiles.size > 0 && ['photos','tags'].includes(state.view);
    $('#move-selection').hidden = !visible;
    $m('open-selection').hidden = !visible;
  }
  function inspectorActions(actions,row) {
    const manage = button('Move or rename',() => begin([row.file_id],manage));
    const history = button('File location history',() => openHistory(row.file_id,history));
    for (const control of [manage,history]) {
      control.dataset.managedControl = '';
      control.hidden = !initialized;
      actions.append(control);
    }
  }
  function fieldChanges() {
    const isMove = $m('action').value === 'move', select = $m('mode');
    $m('destination').hidden = !isMove;
    select.querySelector('[value=keep]').disabled = !isMove;
    select.querySelector('[value=name]').disabled = fileIds.length !== 1;
    if (select.selectedOptions[0]?.disabled) select.value = fileIds.length === 1 ? 'name' : 'uuid';
    $m('name-label').hidden = select.value !== 'name';
    $m('pattern-label').hidden = select.value !== 'batch';
  }
  function showPanel(trigger) {
    opener = trigger;
    StudioScans.open(true);

    $m('heading').scrollIntoView({block:'start'});
  }
  function dismissFocus() {
    const previous = opener;
    opener = null;
    if (previous?.isConnected && previous.getClientRects().length) {
      previous.focus({preventScroll:true});
      return true;
    }
    return false;
  }
  function begin(ids,trigger) {
    if (!initialized || !ids.length) return;
    showPanel(trigger);
    if (unresolved(operation?.status)) {
      report('Finish the current operation before preparing another.');
      return;
    }
    ++version; clearTimeout(timer); operation = null; remember(null);
    fileIds = [...new Set(ids)];
    report(); $m('scope').textContent = fileIds.length + (fileIds.length === 1 ? ' file' : ' files') + ' selected for review';
    $m('form').hidden = false; $m('preview-output').hidden = true; $m('status').hidden = true;
    $m('history').hidden = true; ++historyVersion;
    $m('form').reset(); $m('saved').value = '';
    $m('confirm').checked = false;
    if (roots.some(root => root.root_id === state.filters.root && root.available)) {
      $m('root').value = state.filters.root;
      $m('folder').value = state.filters.folder || '';
    }
    fieldChanges(); folderTree(); controls();
    $m('action').focus({preventScroll:true});
  }
  function manifest(data) {
    const output = $m('preview-output');
    output.replaceChildren();
    const moves = data.moves || [], blocked = data.blocked || [];
    output.append(element('h3','Exact file change preview'),element('p',moves.length + ' planned · '+blocked.length+' blocked'));
    for (const row of moves) {
      const card = element('article',undefined,'scan-result');
      card.append(element('strong','File '+row.file_id+(row.asset_id ? ' · '+row.asset_id : '')));
      const list = element('dl',undefined,'details-list');
      list.append(element('dt','Source'),element('dd',locationText(row.old_root_id,row.old_relative_path)),
        element('dt','Destination'),element('dd',locationText(row.destination_root_id,row.destination_relative_path)));
      card.append(list); output.append(card);
    }
    for (const folder of data.folder_creations || []) output.append(element('p','Create folder: '+locationText(folder.root_id,folder.relative_path)));
    for (const entry of blocked) output.append(element('p',(entry.file_id != null ? 'File '+entry.file_id+' · ' : '')+(entry.reason || String(entry)),'error'));
    if (data.message) output.append(element('p',String(data.message)));
    output.hidden = false;
  }
  function update(data) {
    const before = operation?.status;
    if (operation?.operation_id === data.operation_id) operation = {...operation,...data};
    else operation = data;
    const status = operation.status, progress = operation.progress || {};
    $m('status').hidden = false;
    $m('status-name').textContent = String(status).replaceAll('_',' ').replace(/^./,c => c.toUpperCase());
    $m('details').textContent = [
      progress.phase, Number.isFinite(progress.completed) && Number.isFinite(progress.total) ? progress.completed+' of '+progress.total+' files' : '',
      operation.recovery_required ? 'Recovery review required.' : '', operation.message
    ].filter(Boolean).join(' · ');
    const bar = $m('progress'); bar.hidden = !running(status) && progress.total == null;
    if (Number.isFinite(progress.total) && progress.total > 0 && Number.isFinite(progress.completed)) {
      bar.max = progress.total; bar.value = Math.min(progress.completed,progress.total);
    } else bar.removeAttribute('value');
    if (before !== status) $m('confirm').checked = false;
    controls();
    if (status === 'complete' && before && before !== 'complete') {
      // Existing filters, inspector, scroll, and selected file IDs remain active.
      state.scroll = $('#gallery-scroll').scrollTop; persist(); load(true);
      refreshSelection(operation.moves || []);
    }
  }
  async function refreshSelection(moves) {
    const affected = moves.map(row => row.file_id).filter(id => selectedFiles.has(id));
    try {
      for (let offset=0; offset<affected.length; offset+=48) {
        const data = await api('files',{member_id:affected.slice(offset,offset+48)});
        for (const row of data.items || []) {
          const previous = selectedFiles.get(row.file_id);
          if (previous && StudioDrafts.matches(previous,row)) selectedFiles.set(row.file_id,StudioDrafts.member(row));
        }
      }
    } catch (error) { report('Completed operation; selected file details could not refresh: '+error.message,true); }
  }
  async function list() {
    if (!enabled) return [];
    try {
      const data = await request();
      const select = $m('saved'), old = operation?.operation_id || select.value;
      select.replaceChildren(element('option','Choose an operation'));
      select.firstElementChild.value = '';
      for (const item of data.items || []) {
        const option = element('option',item.status+' · '+item.operation_id);
        option.value = item.operation_id; select.append(option);
      }
      if ([...select.options].some(option => option.value === old)) select.value = old;
      return data.items || [];
    } catch (error) { report(error.message,true); return []; }
  }
  async function preview(event) {
    event.preventDefault();
    if (!fileIds.length || busy || unresolved(operation?.status)) return;
    const action = $m('action').value, mode = $m('mode').value;
    if (action === 'move' && !$m('root').value) { report('Choose a destination root.',true); return; }
    const body = {file_ids:fileIds,action,destination_root_id:action === 'move' ? $m('root').value : null,
      folder:action === 'move' ? $m('folder').value.trim() : null,create_folders:action === 'move' && $m('create').checked,rename_mode:mode};
    if (mode === 'name') body.new_name = $m('name').value.trim();
    if (mode === 'batch') body.pattern = $m('pattern').value.trim();
    busy = true; controls(); report(); $m('confirm').checked = false;
    operation = null; remember(null); $m('status').hidden = true; $m('preview-output').hidden = true;
    try {
      const data = await request('/preview','POST',body);
      manifest(data); update(data); if (ready(data.status)) remember(data.operation_id);
      if (!$('#library-management').hidden) {
        $m('preview-output').scrollIntoView({block:'start'});
        $m('preview-output').focus({preventScroll:true});
      }
      await list();
    } catch (error) { report(error.message,true); }
    finally { busy = false; controls(); }
  }
  function schedule(id) {
    clearTimeout(timer);
    if (running(operation?.status)) timer = setTimeout(() => poll(id),500);
  }
  async function poll(id) {
    const token = version;
    try {
      const data = await request('/'+encodeURIComponent(id));
      if (token !== version || operation?.operation_id !== id) return;
      update(data);
      if (running(data.status)) schedule(id);
      else await list();
    } catch (error) {
      if (token !== version) return;
      report(error.message,true); schedule(id);
    }
  }
  async function restore(id) {
    if (!id || busy || unresolved(operation?.status)) return;
    const token = ++version; clearTimeout(timer);
    busy = true; controls(); report();
    try {
      const data = await request('/'+encodeURIComponent(id));
      if (token !== version) return;
      $m('form').hidden = true; $m('confirm').checked = false;
      remember(id); manifest(data); update(data);
      if (running(data.status)) schedule(id);
    } catch (error) { report(error.message,true); }
    finally { busy = false; controls(); }
  }
  async function run(action) {
    const id = operation?.operation_id;
    if (!id || busy || (action !== 'cancel' && !$m('confirm').checked)) return;
    const digest = operation.preview_digest;
    if (action !== 'cancel' && (!digest || !operation.moves?.length || operation.blocked?.length)) return;
    clearTimeout(timer); ++version;
    busy = true; report(); controls(); $m('confirm').checked = false;
    try {
      const data = await request('/'+encodeURIComponent(id)+'/'+action,'POST',
        action === 'cancel' ? undefined : {preview_digest:digest,acknowledgement:'MOVE_MANAGED_FILES'});
      update(data);
      if (running(data.status)) schedule(id);
      else await list();
    } catch (error) {
      report(error.message,true);
      // A response can be lost after the server committed the request.
      await poll(id);
    } finally { busy = false; controls(); }
  }
  function invalidate() {
    if (!operation || !ready(operation.status) && operation.status !== 'blocked') return;
    operation = null; remember(null); $m('confirm').checked = false;
    $m('status').hidden = true; $m('preview-output').hidden = true;
    controls();
  }
  function folderTree() {
    const target = $m('folder-tree'), root = $m('root').value, token = ++folderVersion;
    target.replaceChildren();
    if (!root) return;
    function branch(parent,path,label) {
      const details = element('details'), summary = element('summary',label);
      const chooser = button(path ? 'Choose this folder' : 'Choose root',() => {
        $m('folder').value = path; $m('folder-browser').open = false; invalidate();
      });
      const children = element('div',undefined,'managed-folder-children');
      details.append(summary,chooser,children);
      parent.append(details);
      let loaded = false;
      async function page(offset) {
        const data = await api('search/folders',{root,path,offset});
        if (token !== folderVersion) return;
        for (const name of data.items) branch(children,path ? path+'/'+name : name,name);
        if (data.has_more) {
          const more = button('More folders',async () => {
            try { await page(offset+100); more.remove(); } catch(error) { report(error.message,true); }
          });
          children.append(more);
        }
      }
      details.ontoggle = async () => {
        if (!details.open || loaded) return;
        loaded = true;
        try { await page(0); } catch(error) { loaded = false; report(error.message,true); }
      };
    }
    branch(target,'','Root');
  }
  async function openHistory(id,trigger) {
    if (!enabled) return;
    showPanel(trigger);
    const token = (++historyVersion);
    $m('history').hidden = false;
    $m('history-items').replaceChildren(element('p','Loading file '+id+' history…'));
    try {
      const data = await request('/history','GET',undefined,{file_id:id});
      if (token !== historyVersion) return;
      const target = $m('history-items'); target.replaceChildren();
      for (const row of data.items || []) {
        const card = element('article',undefined,'scan-result');
        card.append(element('strong',row.operation_type+' · '+row.timestamp),
          element('p','File '+row.file_id+' · '+row.asset_id),
          element('p','Original filename: '+row.original_filename),
          element('p',locationText(row.old_root_id,row.old_relative_path)+' → '+locationText(row.destination_root_id,row.destination_relative_path)),
          element('p','Operation '+row.operation_id+' · '+row.verification_status+' · '+row.recovery_status));
        target.append(card);
      }
      if (!target.children.length) target.append(element('p','No managed file history for file '+id+'.'));
      $m('history').scrollIntoView({block:'nearest'});
    } catch (error) { if (token === historyVersion) $m('history-items').replaceChildren(element('p',error.message)); }
  }
  async function init() {
    // Fixture-only gate; production never requests or exposes managed controls.
    if (profile !== 'fixture') return;
    try {
      const capabilities = await request('/capabilities');
      if (capabilities.enabled !== true) return;
      enabled = true; roots = capabilities.roots || [];
      $('.header-right .badge').textContent = 'FIXTURE OPERATIONS';
      for (const root of roots) {
        const option = element('option',root.name+(root.available ? '' : ' · unavailable'));
        option.value = root.root_id; option.disabled = !root.available;
        $m('root').append(option);
      }
      $('#move-selection').onclick = event => begin([...selectedFiles.keys()],event.currentTarget);
      $m('open-selection').onclick = event => begin([...selectedFiles.keys()],event.currentTarget);
      $m('form').onsubmit = preview;
      $m('form').addEventListener('input',invalidate);
      $m('action').onchange = fieldChanges; $m('mode').onchange = fieldChanges;
      $m('root').onchange = () => { $m('folder').value = ''; folderTree(); };
      $m('confirm').onchange = controls;
      $m('apply').onclick = () => run('apply'); $m('resume').onclick = () => run('resume');
      $m('cancel').onclick = () => run('cancel');
      $m('saved').onchange = () => restore($m('saved').value);
      document.addEventListener('contextmenu',event => {
        const card = event.target.closest('.photo-card[data-file-id]');
        if (!card || !initialized) return;
        const id = Number(card.dataset.fileId);
        if (!Number.isInteger(id)) return;
        event.preventDefault();
        begin(selectedFiles.has(id) ? [...selectedFiles.keys()] : [id],$('.photo-open',card));
      });
      const items = await list();
      let previous; try { previous = sessionStorage.getItem(key()); } catch {}
      const recovery = items.find(item => running(item.status) || resumable(item.status));
      if (recovery || previous) await restore(recovery?.operation_id || previous);
      initialized = true;
      $m('files').hidden = false;
      for (const control of document.querySelectorAll('[data-managed-control]')) control.hidden = false;
      selectionChanged();
    } catch (error) { /* Capability errors leave the read-only UI available. */ }
  }
  const canPrepare = () => initialized && !busy && !unresolved(operation?.status);
  async function reviewPrepared(id) {
    await list();
    if (!canPrepare()) throw Error('The preview is available under Saved operation.');
    await restore(id);
    if (operation?.operation_id !== id) throw Error('Open the prepared move from Saved operation.');
    if (!$('#library-management').hidden) {
      $m('preview-output').scrollIntoView({block:'start'});
      $m('preview-output').focus({preventScroll:true});
    }
  }
  return {init,selectionChanged,inspectorActions,dismissFocus,list,canPrepare,reviewPrepared};
})();