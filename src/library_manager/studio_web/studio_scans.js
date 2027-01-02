'use strict';
const StudioScans = (() => {
  const labels = {
    unchanged: 'Unchanged', new: 'New', missing: 'Missing',
    potentially_moved: 'Potentially moved', potentially_renamed: 'Potentially renamed',
    modified: 'Modified', suspected_metadata_only: 'Suspected metadata-only change',
    duplicate: 'Duplicate', ambiguous: 'Ambiguous', identity_conflict: 'Identity conflict',
    inaccessible: 'Inaccessible'
  };
  const label = key => labels[key] || String(key).replaceAll('_', ' ');
  const active = status => ['queued', 'running', 'cancelling', 'canceling', 'pending'].includes(status);
  const complete = status => status === 'complete';
  const reviewable = status => ['complete','partial','cancelled'].includes(status);
  const pageSize = 48, previewLimit = 20;
  let scopeInitialized = false, scopeContext = null;
  let scanId = null, status = null, busy = false, pollTimer, offset = 0, resultVersion = 0;
  let pollVersion = 0, cancelRequested = false;
  const selected = new Set();
  const scanStorageKey = () => storageKey + ':library-scan';
  function rememberScan(id) {
    try {
      if (id) sessionStorage.setItem(scanStorageKey(),id);
      else sessionStorage.removeItem(scanStorageKey());
    } catch {}
  }

  async function request(suffix, method = 'GET', body, params = {}) {
    const query = new URLSearchParams({profile, ...params});
    const options = {method, cache:'no-store'};
    if (body !== undefined) {
      options.headers = {'Content-Type':'application/json'};
      options.body = JSON.stringify(body);
    }
    const response = await fetch('/studio/library-scans' + suffix + '?' + query, options);
    const result = await response.json();
    if (!response.ok || !result.ok) {
      const error = Error(typeof result.detail === 'string' ? result.detail : 'The local scan service could not complete this request.');
      error.status = response.status;
      throw error;
    }
    return result.data;
  }
  function report(message = '', error = false) {
    const node = $('#scan-message');
    node.textContent = message;
    node.classList.toggle('error', error);
  }
  function populateRoots(roots = caps?.roots || []) {
    const root = $('#scan-root'), value = root.value;
    const applied = state.view === 'photos' && state.filters.root ? state.filters : {};
    StudioPersonPreview.populate(roots, applied);
    const context = JSON.stringify([applied.root,applied.folder]);
    root.replaceChildren(element('option','Choose a configured root'));
    root.firstElementChild.value = '';
    for (const item of roots) {
      const option = element('option', item.name + (item.available ? '' : ' · unavailable'));
      option.value = item.root_id;
      root.append(option);
    }
    if ((!scopeInitialized || context !== scopeContext) && applied.root &&
        [...root.options].some(option => option.value === applied.root)) {
      root.value = applied.root;
      $('#scan-folder').value = applied.folder || '';
    } else if ([...root.options].some(option => option.value === value)) root.value = value;
    if (roots.length) { scopeInitialized = true; scopeContext = context; }
    $('#scan-selected').disabled = busy || active(status) || !root.value;
  }
  function open(preserveInspector = false) {
    StudioSearch.dismissDropdown();
    if (!preserveInspector && !$('#inspector').hidden) closeInspector();
    for (const menu of document.querySelectorAll('.browse-controls > details[open], #ai-tools[open]')) menu.open = false;
    populateRoots();
    $('#library-management').hidden = false;
    $('#library-management-toggle').setAttribute('aria-expanded','true');
    $('#close-library-management').focus({preventScroll:true});
    StudioMoves.list();
    if (!caps) api('capabilities').then(data => {
      populateRoots(data.roots);
    }).catch(error => report(error.message, true));
  }
  function dismiss(returnFocus = false) {
    const panel = $('#library-management');
    if (panel.hidden) return false;
    const focused = panel.contains(document.activeElement);
    panel.hidden = true;
    $('#library-management-toggle').setAttribute('aria-expanded','false');
    if (!StudioMoves.dismissFocus() && (returnFocus || focused)) $('#library-management-toggle').focus({preventScroll:true});
    return true;
  }
  function showSelection() {
    $('#scan-selection-count').textContent = selected.size + ' of ' + previewLimit + ' selected for preview';
    $('#scan-preview').disabled = !selected.size || !complete(status);
    for (const checkbox of document.querySelectorAll('#scan-results input[type=checkbox]')) {
      checkbox.disabled = !checkbox.checked && selected.size >= previewLimit;
    }
  }
  function clearPreview() {
    $('#scan-preview-output').replaceChildren();
    $('#scan-preview-output').hidden = true;
  }
  function controls() {
    const running = busy || active(status);
    $('#scan-full').disabled = running;
    $('#scan-selected').disabled = running || !$('#scan-root').value;
    $('#scan-cancel').hidden = !active(status);
    $('#scan-cancel').disabled = busy || cancelRequested;
  }
  function formatCount(value) {
    return typeof value === 'number' ? value.toLocaleString() : String(value);
  }
  function update(data) {
    status = data.status;
    if (!active(status)) cancelRequested = false;
    controls();
    $('#scan-status').hidden = false;
    $('#scan-status-text').textContent = cancelRequested ? 'Cancellation requested' : label(status).replace(/^./, c => c.toUpperCase());
    if (data.scope) {
      const {root_id,folder,recursive} = data.scope;
      $('#scan-status-scope').textContent = root_id ? locationText(root_id,folder) + (recursive ? ' · includes subfolders' : ' · this folder only') : 'All configured roots';
    }
    const summary = data.summary || {};
    const progress = data.progress || summary.progress || {};
    const details = $('#scan-progress-details');
    const stats = Object.entries(progress).filter(([,value]) => value != null && typeof value !== 'object');
    if (Number.isFinite(data.elapsed_seconds)) stats.push(['elapsed seconds',data.elapsed_seconds]);
    details.textContent = stats.map(([name,value]) => label(name) + ': ' + formatCount(value)).join(' · ');
    $('#scan-progress').hidden = !active(status);
    const current = progress.processed ?? progress.completed;
    const total = progress.total;
    const bar = $('#scan-progress');
    if (Number.isFinite(current) && Number.isFinite(total) && total > 0) {
      bar.max = total; bar.value = Math.min(current, total);
    } else bar.removeAttribute('value');
    const counts = data.counts || summary.counts || summary.classifications || {};
    const omitted = summary.unchanged_rows_omitted;
    $('#scan-coverage').textContent = complete(status)
      ? (Number.isFinite(omitted) ? formatCount(omitted) + ' unchanged files summarized without detail rows.' : 'Summary includes unchanged files; detail rows may omit them.')
      : 'Incomplete scan. Reconciliation preview is unavailable.';
    const coverage = summary.coverage || [];
    $('#scan-root-coverage').hidden = !coverage.length;
    $('#scan-root-coverage-list').replaceChildren(...coverage.map(root => {
      const scope = root.skipped ? 'Skipped' : (root.complete ? 'Complete' : 'Incomplete');
      const count = root.skipped ? '' : ' · ' + formatCount(root.discovered_files ?? 0) + ' observed';
      const reason = root.reason ? ' · ' + root.reason : '';
      return element('p', root.root_id + ' · ' + scope + count + reason);
    }));
    if (summary.evidence_limited) $('#scan-coverage').textContent += ' Selective identity evidence budget reached.';
    if (Object.keys(counts).length) {
      const classification = $('#scan-classification'), value = classification.value;
      const all = Number.isFinite(data.result_count) ? ' (' + formatCount(data.result_count) + ' detail rows)' : '';
      classification.replaceChildren(element('option','All classifications' + all));
      classification.firstElementChild.value = '';
      for (const [key,count] of Object.entries(counts)) {
        const option = element('option', label(key) + ' (' + formatCount(count) + ')');
        option.value = key;
        classification.append(option);
      }
      classification.value = [...classification.options].some(option => option.value === value) ? value : '';
    }
    if (data.error) report(typeof data.error === 'string' ? data.error : JSON.stringify(data.error), true);
  }
  function schedule(id) {
    clearTimeout(pollTimer);
    if (active(status)) pollTimer = setTimeout(() => poll(id), 700);
  }
  async function poll(id) {
    const token = pollVersion;
    try {
      const data = await request('/' + encodeURIComponent(id));
      if (scanId !== id || token !== pollVersion) return;
      const before = status;
      update(data);
      if (active(status)) schedule(id);
      else if (reviewable(status) && !reviewable(before)) {
        $('#scan-review').hidden = false;
        await results();
      } else if (!complete(status) && !data.error) report('Scan ended before review. Start a new scan to obtain complete results.');
    } catch (error) {
      if (scanId !== id || token !== pollVersion) return;
      report(error.message, true);
      if (error.status === 404) {
        status = 'expired'; cancelRequested = false; controls(); rememberScan(null);
        $('#scan-status-text').textContent = 'Scan expired';
        $('#scan-progress').hidden = true;
      } else schedule(id);
    }
  }
  async function start(scope) {
    if (busy || active(status)) return;
    busy = true;
    controls();
    report();
    clearTimeout(pollTimer);
    ++pollVersion;
    scanId = null; status = null; cancelRequested = false;
    ++resultVersion;
    selected.clear(); showSelection(); clearPreview();
    $('#scan-review').hidden = true;
    $('#scan-status').hidden = true;
    $('#scan-status-scope').textContent = scope.root_id ? locationText(scope.root_id,scope.folder) + (scope.recursive ? ' · includes subfolders' : ' · this folder only') : 'All configured roots';
    $('#scan-scope').open = false;
    $('#scan-classification').replaceChildren(element('option','All classifications'));
    $('#scan-classification').firstElementChild.value = '';
    try {
      const data = await request('', 'POST', scope);
      scanId = data.scan_id;
      rememberScan(scanId);
      update(data);
      if (reviewable(status)) {
        $('#scan-review').hidden = false;
        await results();
      } else schedule(scanId);
    } catch (error) {
      report(error.message, true);
    } finally {
      busy = false;
      controls();
    }
  }
  async function cancel() {
    if (!scanId || busy || cancelRequested || !active(status)) return;
    busy = true;
    controls();
    try {
      clearTimeout(pollTimer);
      ++pollVersion;
      cancelRequested = true;
      update(await request('/' + encodeURIComponent(scanId) + '/cancel', 'POST'));
      if (reviewable(status)) {
        $('#scan-review').hidden = false;
        await results();
      } else schedule(scanId);
    } catch (error) {
      cancelRequested = false;
      report(error.message, true);
      schedule(scanId);
    } finally {
      busy = false;
      controls();
    }
  }
  function locationText(root, path) {
    return [root,path].filter(value => value != null && value !== '').join(' / ') || 'Unavailable';
  }
  function resultCard(item) {
    const card = element('article', undefined, 'scan-result');
    const heading = element('h3', item.classification === 'new' && item.evidence?.exact_evidence_checked === false ? 'New path · identity unverified' : label(item.classification));
    card.append(heading);
    const locations = element('dl', undefined, 'details-list');
    if (item.old_relative_path || item.old_root_id) locations.append(element('dt','Registered'), element('dd',locationText(item.old_root_id, item.old_relative_path)));
    locations.append(element('dt', item.old_relative_path ? 'Discovered' : 'Location'), element('dd',locationText(item.root_id,item.relative_path)));
    if (item.file_id != null) locations.append(element('dt','File ID'), element('dd',String(item.file_id)));
    card.append(locations);
    if (item.reason) card.append(element('p', String(item.reason)));
    if (item.evidence && Object.keys(item.evidence).length) {
      const details = element('details');
      details.append(element('summary','Evidence'),element('pre',JSON.stringify(item.evidence,null,2)));
      card.append(details);
    }
    if (complete(status) && Number.isInteger(item.index) && ['potentially_moved','potentially_renamed','moved','renamed'].includes(item.classification)) {
      const choice = element('label', undefined,'inline-check'), checkbox = element('input');
      checkbox.type = 'checkbox';
      checkbox.checked = selected.has(item.index);
      checkbox.disabled = !checkbox.checked && selected.size >= previewLimit;
      checkbox.onchange = () => {
        if (checkbox.checked) selected.add(item.index);
        else selected.delete(item.index);
        clearPreview(); showSelection();
      };
      choice.append(checkbox,document.createTextNode('Include in reconciliation preview'));
      card.append(choice);
    }
    return card;
  }
  async function results(nextOffset = 0) {
    if (!scanId || !reviewable(status)) return;
    const token = ++resultVersion, id = scanId;
    $('#scan-results').setAttribute('aria-busy','true');
    $('#scan-results').replaceChildren();
    $('#scan-previous').disabled = $('#scan-next').disabled = true;
    try {
      const params = {offset:nextOffset,limit:pageSize};
      const classification = $('#scan-classification').value;
      if (classification) params.classification = classification;
      const page = await request('/' + encodeURIComponent(id) + '/results','GET',undefined,params);
      if (token !== resultVersion || id !== scanId) return;
      const count = page.total, items = page.items || [];
      offset = page.offset ?? nextOffset;
      $('#scan-results').replaceChildren(...items.map(resultCard));
      if (!items.length) $('#scan-results').append(element('p','No results in this classification.'));
      $('#scan-page').textContent = count ? formatCount(offset + 1) + '–' + formatCount(offset + items.length) + ' of ' + formatCount(count) : '0 results';
      $('#scan-previous').disabled = offset === 0;
      $('#scan-next').disabled = offset + items.length >= count || !items.length;
    } catch (error) {
      if (token === resultVersion) report(error.message,true);
    } finally {
      if (token === resultVersion) $('#scan-results').setAttribute('aria-busy','false');
    }
  }
  async function preview() {
    if (!scanId || !complete(status) || !selected.size) return;
    const id = scanId, indices = [...selected].sort((a,b) => a-b);
    $('#scan-preview').disabled = true;
    clearPreview();
    try {
      const data = await request('/' + encodeURIComponent(id) + '/preview','POST',{indices});
      if (scanId !== id || indices.length !== selected.size || indices.some(index => !selected.has(index))) return;
      const output = $('#scan-preview-output');
      const format = value => Array.isArray(value) ? value.length : (value ?? 0);
      output.replaceChildren(
        element('h3','Reconciliation preview'),
        element('p','Status: ' + label(data.status)),
        element('p',format(data.accepted) + ' accepted · ' + format(data.blocked) + ' blocked'),
        element('p','Read-only preview. Locations and original files are unchanged.')
      );
      if (data.message) output.append(element('p',String(data.message)));
      if (Array.isArray(data.blocked)) for (const blocked of data.blocked) {
        const prefix = blocked.index != null ? 'Result ' + (blocked.index + 1) + ': ' : '';
        output.append(element('p',prefix + (typeof blocked === 'string' ? blocked : String(blocked.reason || JSON.stringify(blocked)))));
      }
      if (Array.isArray(data.accepted) && data.accepted.some(row => row.repair)) {
        const changes = element('details');
        changes.append(element('summary','Reviewed location changes'));
        for (const row of data.accepted) if (row.repair) {
          const repair = row.repair;
          changes.append(element('p','File ' + row.file_id + ': ' + locationText(repair.source_root_name,repair.source_relative_path) + ' → ' + locationText(repair.destination_root_id,repair.destination_relative_path)));
        }
        output.append(changes);
      }
      if (data.preview_digest) {
        const details = element('details');
        details.append(element('summary','Preview reference'),element('pre',data.preview_digest));
        output.append(details);
      }
      output.hidden = false;
    } catch (error) {
      if (scanId === id) report(error.message,true);
    } finally {
      showSelection();
    }
  }
  function init() {
    StudioPersonPreview.init();
    $('#library-management-toggle').onclick = () => dismiss() || open();
    $('#close-library-management').onclick = () => dismiss(true);
    $('#scan-full').onclick = () => start({root_id:null,folder:'',recursive:true});
    $('#scan-selected').onclick = () => start({root_id:$('#scan-root').value,folder:$('#scan-folder').value.trim(),recursive:$('#scan-recursive').checked});
    $('#scan-root').onchange = controls;
    $('#scan-cancel').onclick = cancel;
    $('#scan-classification').onchange = () => results();
    $('#scan-previous').onclick = () => results(Math.max(0,offset-pageSize));
    $('#scan-next').onclick = () => results(offset+pageSize);
    $('#scan-preview').onclick = preview;
    try {
      scanId = sessionStorage.getItem(scanStorageKey());
    } catch {}
    if (scanId && scanId.length <= 128) {
      status = 'pending';
      $('#scan-status').hidden = false;
      $('#scan-status-text').textContent = 'Recovering scan';
      controls();
      poll(scanId);
    }
    document.addEventListener('click', event => {
      const panel = $('#library-management');
      if (!panel.hidden && !panel.contains(event.target) && !$('#library-management-toggle').contains(event.target)) dismiss();
    }, true);
  }
  return {init,dismiss,open};
})();
