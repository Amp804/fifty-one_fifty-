'use strict';
const $ = (selector, parent = document) => parent.querySelector(selector);
const launchParams = new URLSearchParams(location.search);
const requestedProfile = launchParams.get('profile');
const profile = ['fixture','organization'].includes(requestedProfile) ? requestedProfile : 'production';
const isolated = profile === 'organization';
const pilot = isolated || launchParams.get('pilot') === '1';
const catalogBadge = isolated ? 'CATALOG · READ ONLY' : profile === 'fixture' ? 'DEMO · SYNTHETIC CATALOG' : 'LOCAL CATALOG';
const storageKey = `fifty-one-fifty:studio:v1:${profile}`;
$('.brand').href=`/studio?profile=${profile}`;
const defaults = {view:'photos', filters:{}, peopleQuery:'', peopleFilters:{}, offset:0, direction:'asc', selected:null, inspectorOpen:false, personId:null, personName:'', size:180, scroll:0};
const selectedFiles = new Map();
try { $('#show-borders').checked = localStorage.getItem('studio:module-borders') === 'true'; } catch {}
function applyBorders() { document.body.classList.toggle('module-borders', $('#show-borders').checked); }
applyBorders();
$('#show-borders').onchange = () => {
  applyBorders();
  try { localStorage.setItem('studio:module-borders', String($('#show-borders').checked)); } catch {}
};
let saved = {};
try { saved = JSON.parse(sessionStorage.getItem(storageKey) || '{}'); } catch {}
let state = {...defaults, ...saved}, caps = null, controller = null, detailController = null, lastFocus = null, items = [], serial = 0;
let displayPrefs={mode:'justified',size:180};try{displayPrefs={...displayPrefs,...JSON.parse(localStorage.getItem('studio:gallery-display:v1')||'{}')};}catch{}
if(!['justified','square','original'].includes(displayPrefs.mode))displayPrefs.mode='justified';
if(!Number.isFinite(Number(displayPrefs.size)))displayPrefs.size=180;displayPrefs.size=Math.max(180,Math.min(340,Number(displayPrefs.size)));state.size=displayPrefs.size;
function saveDisplay(){try{localStorage.setItem('studio:gallery-display:v1',JSON.stringify(displayPrefs));}catch{}}
function applyDisplay(){$('#grid').dataset.layout=['photos','tags'].includes(state.view)||(state.view==='datasets'&&state.draftName)?displayPrefs.mode:'other';$('#display-mode').value=displayPrefs.mode;document.documentElement.style.setProperty('--tile',`${displayPrefs.size}px`);if(displayPrefs.mode==='original')requestAnimationFrame(()=>document.querySelectorAll('#grid > .photo-card').forEach(sizeOriginalCard));}
function sizeOriginalCard(card){if($('#grid').dataset.layout==='original'){const span=Math.max(1,Math.ceil(card.getBoundingClientRect().height+8));if(card.style.getPropertyValue('--masonry-span')!==String(span))card.style.setProperty('--masonry-span',String(span));}}
const originalCardObserver=new ResizeObserver(entries=>{for(const entry of entries)sizeOriginalCard(entry.target);});
new MutationObserver(records=>{for(const record of records){for(const node of record.removedNodes)if(node.nodeType===1)originalCardObserver.unobserve(node);for(const node of record.addedNodes)if(node.nodeType===1&&node.classList.contains('photo-card'))originalCardObserver.observe(node);}}).observe($('#grid'),{childList:true});
if (!['photos','people','folders','tags','datasets','suggestions','collections'].includes(state.view)) state.view = 'photos';
let pageState = {};
function persist() { try { sessionStorage.setItem(storageKey, JSON.stringify(state)); } catch {} }
function element(tag, text, className) { const node = document.createElement(tag); if(text !== undefined) node.textContent = text; if(className) node.className=className; return node; }
function notice(text='', error=false) { $('#notice').textContent=text; $('#notice').hidden=!text; $('#notice').classList.toggle('error',error); }
function empty(title, description, retry=false) { $('#empty-title').textContent=title; $('#empty-description').textContent=description; $('#empty').hidden=false; $('#retry').hidden=!retry; $('#reset-search').hidden=!retry || !['photos','tags'].includes(state.view); }
async function api(route, params={}, signal) {
  const query = new URLSearchParams({profile});
  for (const [key,value] of Object.entries(params)) {
    for (const term of Array.isArray(value) ? value : [value]) query.append(key, term);
  }
  const response = await fetch(`/studio/${route}?${query}`, {signal, cache:'no-store'});
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Request was not valid. Check the filters and retry.');
  if (!data.ok) throw new Error('The local service could not complete this request.');
  return data.data;
}
function restoreForm() {
  for (const [key,value] of Object.entries(state.filters)) {
    const input = $('#filters').elements.namedItem(key);
    if(input) input.value=value;
  }
  $('#q').value=state.view==='people'?state.peopleQuery:(state.filters.q||'');
  $('#thumbnail-size').value=displayPrefs.size;applyDisplay();
  const pf=state.peopleFilters||{};$('#people-filter-image_class').value=pf.image_class||'all';for(const key of ['name','alias','min','max']) $('#people-filter-'+key).value=pf[key]||'';for(const key of ['favorite','pinned']) $('#people-filter-'+key).checked=Boolean(pf[key]);
  $('#direction').textContent=state.direction==='asc'?'↑':'↓';
}
function collect() { if(state.view==='people') {state.peopleQuery=$('#q').value;state.peopleFilters={};if($('#people-filter-image_class').value!=='all')state.peopleFilters.image_class=$('#people-filter-image_class').value;for(const key of ['name','alias','min','max']){const value=$('#people-filter-'+key).value.trim();if(value!=='')state.peopleFilters[key]=value;}for(const key of ['favorite','pinned'])if($('#people-filter-'+key).checked)state.peopleFilters[key]=true;} else state.filters=Object.fromEntries(new FormData($('#filters'))); state.offset=0; state.scroll=0; persist(); }
function media(id,size=512,face=false) { return `/studio/files/${id}/thumbnail?${new URLSearchParams({profile,size,face})}`; }
function safeLink(text, uri) {
  // Only backend-verified local locations; textContent prevents catalog HTML execution.
  const link = element('a',text); link.href=uri; link.target='_blank'; link.rel='noopener noreferrer'; return link;
}
function imageError(img, fallback) { img.addEventListener('error', () => { img.hidden=true; if(fallback) fallback.hidden=false; }); }
function renderPhoto(row) {
  const card = $('#photo-card').content.firstElementChild.cloneNode(true);
  card.dataset.fileId=row.file_id;
  const width=Number(row.width),height=Number(row.height),ratio=width>0&&height>0?width/height:1;
  card.style.setProperty('--aspect',String(Number.isFinite(ratio)&&ratio>0?ratio:1));
  const photo=$('.photo-open',card);photo.draggable=true;photo.ondragstart=e=>StudioSearch.drag(e,row.file_id);
  const image=$('img',card);image.draggable=false;image.src=media(row.file_id);image.alt=row.filename;
  imageError(image,$('.preview-fallback',card));
  if(!row.available){image.removeAttribute('src');image.hidden=true;$('.preview-fallback',card).hidden=false;}
  const names=row.people.map(p=>p.canonical_label||'Unnamed person');
  const remainder=names.length-2,peopleLabel=$('.person-label',card);
  peopleLabel.append(element('span',names.slice(0,2).join(', '),'person-names'));
  if(remainder>0||row.people_truncated){const more=element('span',row.people_truncated?' + more':` +${remainder}`,'people-overflow');more.setAttribute('aria-label',row.people_truncated?'More people':`${remainder} more people`);peopleLabel.append(more);}
  $('.card-info',card).hidden=!names.length;
  card.classList.toggle('selected',state.selected===row.file_id);
  photo.setAttribute('aria-label',`Inspect ${row.filename}`);photo.onclick=()=>openInspector(row.file_id);
  const check=$('.photo-check',card);check.setAttribute('aria-label',`Select ${row.filename}`);check.checked=selectedFiles.has(row.file_id);
  check.onchange=e=>{
    if(e.target.checked && selectedFiles.size>=500){e.target.checked=false;notice('Selection is limited to 500 files. Clear some files before adding more.');return;}
    if(e.target.checked)selectedFiles.set(row.file_id,StudioDrafts.member(row));else selectedFiles.delete(row.file_id);
    card.classList.toggle('batch-selected',e.target.checked);updateSelection();
  };
  card.classList.toggle('batch-selected',selectedFiles.has(row.file_id));
  return card;
}
function embeddingText(row) {
  return row.embedding_info?.length ? row.embedding_info.map(e=>`${e.model||e.model_name}${e.model_version?' '+e.model_version:''} · ${e.embedding_dim??'?'}D · ${e.status||'status unspecified'}${e.preprocess_policy?' · '+e.preprocess_policy:''}`).join('; ') : 'No stored embedding metadata';
}
function updateSelection() {
  document.body.classList.toggle('selection-active',selectedFiles.size>0);
  $('#selection-count').textContent=`${selectedFiles.size} selected`;
  $('#ai-selection-note').textContent=selectedFiles.size?`${selectedFiles.size} file${selectedFiles.size===1?'':'s'} selected across pages. Tool execution is unavailable until a controlled adapter is connected.`:'Select one or more files. Selection is retained across pages (up to 500).';
  $('#clear-selection').disabled=!selectedFiles.size;
  $('#assign-people').hidden=!(selectedFiles.size && StudioPeopleEditor.available());
  $('#classification-selection').hidden=$('#classify-selected').hidden=!(selectedFiles.size && caps?.image_classification && StudioPeopleEditor.available());
  $('#add-draft').disabled=!selectedFiles.size;
  $('#consolidation-preview').hidden=state.view!=='photos' || !state.personId;
  updateTagScope();
  StudioMoves.selectionChanged();
}
function openPeopleAssignment(refs) {
  const wasInspector=state.inspectorOpen && state.selected;
  if(wasInspector) $('#inspector').hidden=true;
  StudioPeopleAssign.open(refs,changed=>{
    if(changed){state.scroll=$('#gallery-scroll').scrollTop;load(true);}
    else if(wasInspector)openInspector(state.selected,false);
  });
}
$('#assign-people').onclick=()=>openPeopleAssignment([...selectedFiles.values()]);
async function classifyImages(refs, value) {
  if(refs.length>200||refs.some(x=>!x.asset_id))throw Error('Select up to 200 registered photos with UUIDs.');
  const response=await fetch(`/studio/image-classification?profile=${profile}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({image_uuids:refs.map(x=>x.asset_id),classification:value})});
  const data=await response.json();if(!response.ok)throw Error(data.detail||'Classification could not be saved.');return data.data;
}
$('#classify-selected').onclick=async()=>{const button=$('#classify-selected');button.disabled=true;try{const result=await classifyImages([...selectedFiles.values()],$('#classification-choice').value);state.scroll=$('#gallery-scroll').scrollTop;await load(true);notice(`${result.changed} photo classifications saved.`);}catch(error){notice(error.message,true);}finally{button.disabled=false;}};
function renderActiveFilters() {
  const chips=$('#active-filters');
  const overflowWasOpen = Boolean(chips.querySelector('details[open]'));
  chips.replaceChildren();
  StudioAttributeFilters.chips(chips);
  if(state.view==='people'){
    const pf=state.peopleFilters||{}, labels={name:'Name',alias:'Alias',favorite:'Favorite',pinned:'Pinned',min:'Minimum photos',max:'Maximum photos',image_class:'Photo classification'};
    if(state.peopleQuery){const chip=element('button',`People: ${state.peopleQuery} ×`,'filter-chip');chip.type='button';chip.onclick=()=>{state.peopleQuery='';$('#q').value='';state.offset=0;persist();load();};chips.append(chip);}
    for(const [key,label] of Object.entries(labels)){if(pf[key]===undefined||pf[key]===false||pf[key]==='')continue;const chip=element('button',`${label}${pf[key]===true?'':': '+pf[key]} ×`,'filter-chip');chip.type='button';chip.onclick=()=>{delete state.peopleFilters[key];state.offset=0;restoreForm();persist();load();};chips.append(chip);}
    chips.hidden=!chips.childNodes.length;return;
  }
  const labels={classification:'Image classification',q:'Filename',root:'Root',folder:'Folder',person:'Person / alias',assignment:'Assignment',extension:'Type',include:state.filters.tag_mode==='any'?'Any tags':'All tags',exclude:'Exclude tags'};
  for(const [key,label] of Object.entries(labels)) {
    const value=state.filters[key]; if(!value||(['assignment','classification'].includes(key)&&value==='all')) continue;
    const chip=element('button',`${label}: ${value} ×`,'filter-chip'); chip.type='button'; chip.setAttribute('aria-label',`Remove ${label} filter`);
    chip.onclick=()=>{delete state.filters[key]; const input=$('#filters').elements.namedItem(key); if(input) input.value=['assignment','classification'].includes(key)?'all':'';state.offset=0;persist();load();};chips.append(chip);
  }
  if(state.personId) chips.append(element('span',`Person: ${state.personName}`,'filter-chip'));
  if(state.sameNameAs) {
    const chip=element('button',`Same filename as #${state.sameNameAs} ×`,'filter-chip');
    chip.type='button';
    chip.onclick=()=>{state.sameNameAs=null;state.offset=0;persist();load();};
    chips.append(chip);
  }
  StudioSearch.chips(chips);
  const extra = Array.from(chips.children).slice(3);
  if (extra.length) {
    const overflow = element('details', undefined, 'chip-overflow');
    overflow.open = overflowWasOpen;
    overflow.append(element('summary', '+' + extra.length + ' more', 'filter-chip'), ...extra);
    chips.append(overflow);
  }
  chips.hidden=!chips.childNodes.length;
}
function renderPerson(row) {
  const card=element('article',undefined,'photo-card people-card');
  const name=row.canonical_label||'Unnamed person',portrait=element('button',undefined,'portrait-open');
  portrait.type='button';portrait.setAttribute('aria-label','Open photos of '+name);
  portrait.onclick=()=>{state.personId=row.identity_id;state.personName=name;resetPhotoFilters();navigate('photos',true);};
  const fallback=element('div',name==='Unnamed person'?'?':name.slice(0,1).toUpperCase(),'initial');
  if(row.representative_file_id){const img=element('img');img.src=media(row.representative_file_id,256,row.use_face_crop);img.alt='';img.loading='lazy';fallback.hidden=true;imageError(img,fallback);portrait.append(img);}
  portrait.append(fallback);card.append(portrait,element('h3',name),element('p',`${row.photo_count} confirmed photo${row.photo_count===1?'':'s'}`));
  if((profile==='fixture'||profile==='organization')&&row.person_uuid){
    const status=element('p',undefined,'person-edit-status');
    status.setAttribute('role','status');status.setAttribute('aria-live','polite');
    const readiness=StudioPeopleEditor.status();
    status.textContent=readiness==='loading'?'Profile editing is loading…':readiness==='unavailable'?'Profile editing is unavailable.':'';
    status.hidden=readiness==='ready';
    const edit=()=>{
      if(StudioPeopleEditor.status()==='ready')StudioPeopleEditor.open(row.person_uuid);
      else {status.textContent=StudioPeopleEditor.status()==='loading'?'Profile editing is loading…':'Profile editing is unavailable.';status.hidden=false;}
    };
    portrait.title='Right-click for profile actions';
    if(readiness==='ready')portrait.classList.add('has-person-actions');
    portrait.oncontextmenu=e=>{e.preventDefault();edit();};
    portrait.onkeydown=e=>{if(e.key==='ContextMenu'||(e.shiftKey&&e.key==='F10')){e.preventDefault();edit();}};
    const menu=element('details',undefined,'person-actions'),summary=element('summary','⋯');summary.setAttribute('aria-label',`Actions for ${name}`);
    const button=element('button','Edit profile');button.type='button';button.onclick=()=>{menu.open=false;summary.focus();edit();};menu.append(summary,button);card.append(menu,status);
  }
  return card;
}
function viewChrome() {
  StudioAttributeFilters.render();
  const titles={collections:'Collections',photos:'All Photos',people:'People',folders:'Folders',datasets:'Datasets',tags:'Tags & Attributes',suggestions:'Suggestions'};
  $('#title').textContent=state.personId && state.view==='photos' ? state.personName : titles[state.view];
  $('#breadcrumb').textContent=titles[state.view].toUpperCase();
  $('#subtitle').textContent={photos:state.personId?'Manually assigned photos.':'Browse photos across your library.',people:'Open a portrait to browse confirmed photos.',folders:'Browse your library through its current logical roots.',datasets:'Working selections saved in this browser and catalog profile. Registering a dataset version requires a catalog writer.',tags:'Explore stored tags and their sources.',suggestions:'Review the evidence for possible assignments.'}[state.view];
  const draftOpen=state.view==='datasets' && Boolean(state.draftName);
  if(draftOpen) $('#title').textContent=state.draftName;
  $('#draft-navigation').hidden=!draftOpen;
  document.querySelectorAll('nav button[data-view]').forEach(b=>{ b.classList.toggle('active',b.dataset.view===state.view); b.setAttribute('aria-current',b.dataset.view===state.view?'page':'false'); });
  const browsing=['photos','tags'].includes(state.view), people=state.view==='people';
  $('#people-create').hidden=!(people && StudioPeopleEditor.available());
  $('#filters').hidden=!browsing && !people;
  if(!browsing&&!people) StudioSearch.dismissDropdown();
  $('#filter-toggle').hidden=!browsing&&!people;
  $('#photo-filter-groups').hidden=people;$('#people-filter-groups').hidden=!people;
  $('#people-favorite-filter').hidden=!caps?.people_preferences;$('#people-pinned-filter').hidden=!caps?.people_preferences;
  $('#people-filter-alias').closest('label').hidden=!caps?.aliases;$('#people-classification-filter').hidden=!caps?.image_classification;applyDisplay();
  $('#q').placeholder=people?'Search people and aliases…':'Filename, tag:portrait, width>=1200…';
  $('#q').setAttribute('aria-label',people?'Search people and aliases':'Search filenames');
  $('.view-options').hidden=!browsing;
  $('#clear-person').hidden=!state.personId || !browsing;
  $('#attribute-manager').hidden=state.view!=='tags' || profile==='production';
  $('#view-note').hidden=state.view!=='tags' || profile!=='production';
  $('#view-note').textContent='Search includes stored tag values and their normalized values. Tag provenance appears in the inspector. Sex, race, caption editing and tag normalization are unavailable until their sourced contracts are implemented.';
  $('.browse-controls').hidden=!browsing&&!people&&!draftOpen;
  $('#organize').hidden=!browsing;
  $('.selection-tools').hidden=!browsing;
  $('#settings').hidden=!browsing;
  $('footer').hidden=!browsing&&!people&&!draftOpen;
  renderActiveFilters();updateSelection();StudioSavedSearches.title();
  if(state.view==='collections')$('footer').hidden=false;
}
async function load(restoreScroll=false) {
  const requestId=++serial;
  controller?.abort(); controller=new AbortController();
  detailController?.abort(); $('#inspector').hidden=true;
  const signal=controller.signal;
  items=[];
  viewChrome(); notice(); $('#empty').hidden=true; $('#grid').replaceChildren();
  $('#previous').disabled=true; $('#next').disabled=true;
  $('#select-page').disabled=true;$('#clear-selection').disabled=true;
  $('#previous-top').disabled=true; $('#next-top').disabled=true;$('#go-page').disabled=true;
  $('#grid').setAttribute('aria-busy','true'); $('#result-count').textContent='Loading…';
  for(let n=0;n<6;n++) $('#grid').append(element('div',undefined,'loading-card'));
  try {
    if(!caps) {
      caps=await api('capabilities',{},signal);
      $('#root').replaceChildren(element('option','All configured roots')); $('#root').firstChild.value='';
      for(const r of caps.roots) { const option=element('option',r.name+(r.available?'':' · unavailable')); option.value=r.root_id; option.disabled=!r.available; $('#root').append(option); }
      for(const option of $('#sort').options) option.disabled=!caps.sorts.includes(option.value);
      for(const key of ['person','assignment']) $('#filters').elements.namedItem(key).disabled=!caps.people;
      for(const key of ['include','exclude','tag_mode']) $('#filters').elements.namedItem(key).disabled=!caps.tags;
      $('#root').value = state.filters.root || '';
      $('#classification-filter-label').hidden=!caps.image_classification;
      $('#profile-badge').textContent=catalogBadge;
      viewChrome();
    }
    if(state.view==='tags' && profile!=='production') { await StudioAttributeManager.refresh(); $('#grid').replaceChildren(); $('#result-count').textContent='Attributes';
    } else if(state.view==='collections') { await StudioSavedSearches.collections(signal);
    } else if(state.view==='suggestions') {
      $('#grid').replaceChildren(); $('#result-count').textContent='Review workflow unavailable';
      empty('Review identity clues','Open a photo in the inspector and choose Find same filename to review candidates across folders. Ranked face clues need search wiring. Same-minute clues need a recorded download time. Confirming or dismissing a suggestion requires a review service.');
      $('#page-number').textContent='—';
    } else if(state.view==='folders') {
      $('#grid').replaceChildren();
      for(const root of caps.roots) {
        const card=element('article',undefined,'photo-card folder-card'); card.append(element('span','▱'),element('h3',root.name),element('p',root.root_id));
        const button=element('button',root.available?'Browse root →':'Mapping unavailable'); button.disabled=!root.available;
        button.onclick=()=>{resetPhotoFilters();state.filters.root=root.root_id;state.personId=null;navigate('photos',true);};
        card.append(button); $('#grid').append(card);
      }
      $('#result-count').textContent=`${caps.roots.length} configured logical roots`; $('#page-number').textContent='—';
    } else if(state.view==='datasets') {
      await loadDrafts(requestId,signal);
    } else {
      const people=state.view==='people';
      const pf=state.peopleFilters||{};
      const params=people?{q:state.peopleQuery||'',offset:state.offset,limit:48,...(pf.name?{name:pf.name}:{}),...(pf.alias?{alias:pf.alias}:{}),...(pf.favorite?{favorite:true}:{}),...(pf.pinned?{pinned:true}:{}),...(pf.min!==undefined?{min_photos:pf.min}:{}),...(pf.max!==undefined?{max_photos:pf.max}:{}),...(pf.image_class?{image_class:pf.image_class}:{})}:{...state.filters,offset:state.offset,limit:48,direction:state.direction};
      if(!people && state.personId) params.person_id=state.personId;
      if(!people && state.sameNameAs) params.same_name_as=state.sameNameAs;
      const result=StudioSavedSearches.active()?await StudioSavedSearches.evaluate(signal):people?await StudioAttributeFilters.people(params,signal):await StudioSearch.run(params,signal);
      if(requestId!==serial) return;
      items=result.items;
      $('#grid').replaceChildren(...(people?items.map(renderPerson):StudioSearch.cards(items)));
      if(!items.length) empty(people?'No person profiles found':'No photos found',people?'Folder identities and model candidates are not person profiles. No records are promoted or invented for this view.':'Try fewer tags, a different root, or clear the person filter.');
      $('#result-count').textContent=items.length ? `${state.offset+1}–${state.offset+items.length} ${people?'people':'photos'}${result.has_more?' · more available':''}` : `0 ${people?'people':'photos'} in this view`;
      showPage(result.has_more);
      if(result.alias_matches?.length>1){
        notice('Several profiles match this name or alias. Choose a person to narrow these results.');
        for(const person of result.alias_matches){
          const choose=element('button',person.canonical_label+' (#'+person.identity_id+')','filter-chip');
          choose.onclick=()=>{state.personId=person.identity_id;state.personName=person.canonical_label;state.offset=0;persist();load();};
          $('#notice').append(choose);
        }
      }
    }
    if(restoreScroll) requestAnimationFrame(()=>$('#gallery-scroll').scrollTop=state.scroll);
    if(state.inspectorOpen && state.selected && ['photos','tags'].includes(state.view)) openInspector(state.selected,false);
  } catch(error) {
    if(error.name==='AbortError' || requestId!==serial) return;
    $('#grid').replaceChildren(); $('#result-count').textContent='Unable to load';
    notice(error.message,true); empty('Search could not finish',`${error.message} You can retry or explicitly clear the search and filters.`,true);
    $('#profile-badge').textContent=catalogBadge;
  } finally { if(requestId===serial) {$('#grid').setAttribute('aria-busy','false');$('#select-page').disabled=!items.length;updateSelection();} }
}
function showPage(hasMore) {
  const page=Math.floor(state.offset/48)+1;
  for (const id of ['previous','previous-top']) $('#'+id).disabled=state.offset===0;
  for (const id of ['next','next-top']) $('#'+id).disabled=!hasMore;
  for (const id of ['page-number','page-number-top']) $('#'+id).textContent='Page '+page;
  $('#jump-page').value=page; $('#go-page').disabled=false;
}

async function loadDrafts(requestId,signal) {
  const grid=$('#grid');
  if(!state.draftName) {
    const drafts=await StudioDrafts.list(profile);
    if(requestId!==serial) return;
    grid.replaceChildren(); $('#result-count').textContent=drafts.length+' saved drafts';
    if(!drafts.length) empty('Create your first dataset draft','Select photos in the library, open Organize, and give the draft a name.');
    for(const draft of drafts) {
      const card=element('article',undefined,'photo-card folder-card');
      const button=element('button','Open draft →');
      button.onclick=()=>{state.draftName=draft.name;navigate('datasets',true);};
      card.append(element('h3',draft.name),element('p',draft.count+' photos'),button);
      grid.append(card);
    }
    return;
  }
  const draft=await StudioDrafts.get(profile,state.draftName);
  if(requestId!==serial) return;
  if(!draft) {state.draftName=null;navigate('datasets',true);return;}
  const refs=draft.members.slice(state.offset,state.offset+48);
  const rows=refs.length ? (await api('files',{member_id:refs.map(ref=>ref.file_id)},signal)).items : [];
  if(requestId!==serial) return;
  const byId=new Map(rows.map(row=>[row.file_id,row]));
  grid.replaceChildren();
  for(const ref of refs) {
    const row=byId.get(ref.file_id);
    let card;
    if(!StudioDrafts.matches(ref,row)) {
      card=element('article',undefined,'photo-card folder-card');
      card.append(element('h3','Unresolved member'),element('p',ref.asset_id || 'File #'+ref.file_id));
    } else {
      card=renderPhoto(row);
      $('.select-photo',card).hidden=true;
    }
    const remove=element('button','Remove from draft','text-button');
    remove.onclick=async()=>{
      try {
        const count=await StudioDrafts.remove(profile,draft.name,ref);
        if(requestId!==serial) return;
        state.offset=Math.min(state.offset,Math.max(0,Math.floor((count-1)/48)*48));
        persist();load();
      } catch(error) {notice(error.message,true);}
    };
    ($('.card-info',card)||card).append(remove);
    grid.append(card);
  }
  $('#result-count').textContent=draft.members.length+' draft members';
  if(!refs.length) empty('No members on this page','Use the page controls to return to the draft.');
  showPage(state.offset+48<draft.members.length);
}

function resetPhotoFilters() {
  StudioAttributeFilters.reset('gallery');
  StudioSearch.reset();
  $('#filters').reset(); state.filters={}; state.sameNameAs=null;state.direction='asc';
}

function updateTagScope() {
  const person=Boolean(state.personId), folder=Boolean(state.filters.root && state.filters.folder);
  const select=$('#tag-scope');
  select.querySelector('[value=person]').disabled=!person;
  select.querySelector('[value=folder]').disabled=!folder;
  if(select.selectedOptions[0]?.disabled) select.value='selection';
  const label={selection:selectedFiles.size+' selected photos across pages',person:'Every confirmed photo of '+state.personName+' (#'+state.personId+')',folder:state.filters.root+' / '+state.filters.folder+' including subfolders'};
  $('#scope-note').textContent=label[select.value]+(select.value==='selection'?'.':'. Other active filters are ignored.');
  $('#export-proposal').disabled=select.value==='selection'&&!selectedFiles.size;
  $('#export-handoff').disabled=!selectedFiles.size;
}
$('#tag-scope').onchange=updateTagScope;
$('#all-drafts').onclick=()=>{state.draftName=null;navigate('datasets',true);};
$('#organize').ontoggle=async()=>{
  if(!$('#organize').open) return;
  try {
    const drafts=await StudioDrafts.list(profile);
    $('#draft-names').replaceChildren(...drafts.map(draft=>element('option',draft.name)));
  } catch { notice('Browser draft storage is unavailable.',true); }
};
$('#save-draft').onsubmit=async event=>{
  event.preventDefault();
  const name=$('#draft-name').value.trim();
  if(!name || !selectedFiles.size) {notice('Choose photos and enter a draft name.');return;}
  try {
    await StudioDrafts.add(profile,name,[...selectedFiles.values()]);
    $('#organize').open=false;state.draftName=name;navigate('datasets',true);
  } catch(error) {notice('Could not save draft. '+error.message,true);}
};
function downloadJson(filename,data) {
  const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
  const link=element('a');link.href=url;link.download=filename;link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
$('#tag-proposal').onsubmit=event=>{
  event.preventDefault();
  const tags=[...new Set($('#proposed-tags').value.split(',').map(tag=>tag.trim()).filter(Boolean))];
  if(!tags.length) {notice('Enter at least one tag.');return;}
  const kind=$('#tag-scope').value;
  let scope;
  if(kind==='selection' && selectedFiles.size) scope={kind,files:[...selectedFiles.values()]};
  if(kind==='person' && state.personId) scope={kind,person_id:state.personId,assignment:'manual/manual_confirmed'};
  if(kind==='folder' && state.filters.root && state.filters.folder) scope={kind,logical_root_id:state.filters.root,relative_folder:state.filters.folder,include_subfolders:true};
  if(!scope) return;
  downloadJson('tag-proposal.json',{schema:'studio.tag_proposal.v1',status:'proposed',profile,tags,scope});
  $('#organize').open=false;notice('Tag proposal downloaded. Catalog tags are unchanged.');
};
$('#export-handoff').onclick=async()=>{
  const refs=[...selectedFiles.values()], files=[];
  try {
    for(let start=0;start<refs.length;start+=48) {
      const group=refs.slice(start,start+48);
      const result=await api('files',{member_id:group.map(ref=>ref.file_id)});
      const rows=new Map(result.items.map(row=>[row.file_id,row]));
      for(const ref of group) {
        const row=rows.get(ref.file_id);
        if(!StudioDrafts.matches(ref,row)) {files.push({...ref,status:'unresolved'});continue;}
        files.push({...StudioDrafts.member(row),location_uri:row.location_uri,status:row.available?'available':'unavailable',tags:row.tags,tags_truncated:row.tags_truncated});
      }
    }
    downloadJson('selected-file-tags.json',{schema:'studio.local_tag_handoff.v1',profile,files});
    $('#organize').open=false;notice('Downloaded file locations and stored tag dictionaries.');
  } catch(error) {notice(error.message,true);}
};
$('#consolidation-preview').onclick=async event=>{
  const button=event.currentTarget, personId=state.personId, personName=state.personName;
  const signal=controller.signal;
  if(!personId || button.disabled) return;
  button.disabled=true;
  $('#organize').open=false;
  const members=[], byName=new Map();
  const limit=48, maxMembers=5000;
  try {
    let more=true;
    while(more && members.length<maxMembers) {
      notice('Preparing consolidation preview · '+members.length+' photos checked');
      const page=await api('files',{person_id:personId,limit:Math.min(limit,maxMembers-members.length),offset:members.length},signal);
      for(const row of page.items) {
        const issues=[];
        if(!row.available) issues.push('source_unavailable');
        if(!row.asset_id) issues.push('uuid_unavailable');
        if(row.people.length>1 || row.people_truncated) issues.push('multiple_people');
        const candidate={...StudioDrafts.member(row),filename:row.filename,source_uri:row.location_uri,review:issues};
        members.push(candidate);
        // Conservative grouping for a prospective Windows destination.
        const name=row.filename.toLowerCase();
        if(!byName.has(name)) byName.set(name,[]);
        byName.get(name).push(candidate);
      }
      more=page.has_more;
    }
    for(const group of byName.values()) {
      if(group.length>1) for(const item of group) item.review.push('shared_filename');
    }
    const report={schema:'studio.person_folder_preview.v1',profile,person_id:personId,person_name:personName,
      scope:'all manual/manual_confirmed photos of this person',truncated:more,limit:maxMembers,
      destination:null,destination_checked:false,files:members};
    downloadJson('person-folder-preview.json',report);
    const flagged=members.filter(item=>item.review.length).length;
    notice(`Preview downloaded for ${personName}: ${members.length} photos, ${flagged} flagged for review.${more?' Limited to the first 5,000 photos.':''} Destination checks and file moves require the relocation service.`);
  } catch(error) {if(error.name!=='AbortError') notice(error.message,true);}
  finally {button.disabled=false;}
};
function section(title) { const s=element('section',undefined,'inspector-section'); s.hidden=!StudioSearch.inspectorVisible(title);s.append(element('h3',title)); return s; }
function originHistory(id, signal) {
  const panel = section('Origin & History');
  const toggle = element('button','Show origin and history');
  toggle.type = 'button';
  toggle.setAttribute('aria-expanded','false');
  const body = element('div');
  body.hidden = true;
  const more = element('button','Show more companions');
  more.type = 'button';
  more.hidden = true;
  let offset = 0, loaded = false;

  function describe(result) {
    const source = result.origin;
    if (!source) {
      body.append(element('p','No source context or recorded location history is available.'));
      return;
    }
    body.append(element('h4',source.source === 'checkpoint' ? 'Earliest recorded move' : 'Original inventory'),
      element('p',source.root_id+' / '+source.relative_path));
    if (source.sequence != null) body.append(element('small','Folder position '+source.sequence+' in inventory order'));
    body.append(element('p','Recorded '+source.recorded_at));
    if (source.download_event) body.append(element('p','Download event · '+source.download_event));
    body.append(element('p',source.downloaded_at ? 'Downloaded '+source.downloaded_at : 'Download time unknown'));
    for (const move of result.moves) {
      body.append(element('p',move.from_path+' → '+move.to_path), element('small',move.recorded_at));
    }
    if (result.moves_truncated) body.append(element('small','Showing the first 100 moves.'));
    if (result.items.length) body.append(element('h4','Source companions'));
    body.append(element('small','Source context alone cannot confirm who appears in a photo.'));
  }

  async function load() {
    if (more.disabled) return;
    more.disabled = true;
    body.querySelector('.error')?.remove();
    const status = element('p','Loading source context…');
    body.append(status);
    try {
      const result = await api('files/'+id+'/source-history',{offset,limit:12},signal);
      if (signal.aborted || !panel.isConnected) return;
      if (!loaded) describe(result);
      for (const item of result.items) {
        const entry = element('p',undefined,'origin-history-item');
        entry.append(element('span',item.root_id+' / '+item.relative_path));
        if (item.same_download) entry.append(element('small',' · Same download'));
        if (item.status === 'available' && Number.isSafeInteger(item.file_id)) {
          const open = element('button','Open file #'+item.file_id);
          open.type = 'button';
          open.onclick = () => openInspector(item.file_id);
          const thumbnail = element('img');
          thumbnail.loading = 'lazy';
          thumbnail.alt = '';
          thumbnail.onerror = () => thumbnail.remove();
          thumbnail.src = media(item.file_id,256);
          open.prepend(thumbnail);
          if (item.current_root_id !== item.root_id || item.current_relative_path !== item.relative_path) {
            entry.append(element('small',' → '+item.current_root_id+' / '+item.current_relative_path));
          }
          entry.append(' ',open);
        } else {
          entry.append(element('small',item.status === 'unregistered' ? ' · Unregistered' : ' · Location unverified'));
        }
        body.append(entry);
      }
      loaded = true;
      offset += result.items.length;
      more.hidden = !result.has_more;
      more.textContent = 'Show more companions';
    } catch (error) {
      if (!signal.aborted) {
        body.append(element('p',error.message,'error'));
        more.textContent = 'Retry';
        more.hidden = false;
      }
    } finally {
      status.remove();
      more.disabled = false;
      body.append(more);
    }
  }
  more.onclick = load;
  toggle.onclick = () => {
    body.hidden = !body.hidden;
    toggle.setAttribute('aria-expanded',String(!body.hidden));
    toggle.textContent = body.hidden ? 'Show origin and history' : 'Hide origin and history';
    if (!body.hidden && !loaded) load();
  };
  panel.append(toggle,body);
  return panel;
}

async function openInspector(id, focus=true) {
  if (focus) StudioSearch.dismissDropdown();
  detailController?.abort(); detailController=new AbortController();
  state.selected=id; state.inspectorOpen=true; persist();
  if(focus) lastFocus=document.activeElement;
  $('#inspector').hidden=false; $('#inspector-content').replaceChildren(element('p','Loading photo details…'));
  document.querySelectorAll('.photo-card[data-file-id]').forEach(c=>c.classList.toggle('selected',Number(c.dataset.fileId)===id));
  if(focus) $('#close-inspector').focus({preventScroll:true});
  try {
    const row=await api(`files/${id}`,{},detailController.signal);
    if(state.selected!==id) return;
    const content=$('#inspector-content'); content.replaceChildren();
    if(row.available) { const img=element('img'); img.src=media(id,1024); img.alt=row.filename; const fallback=element('p','Preview unavailable'); fallback.hidden=true; imageError(img,fallback); content.append(img,fallback); }
    content.append(element('h2',row.filename));
    const ranked=items.find(item=>item.file_id===id);
    if(ranked?.score!=null){
      const score=section('Search score');
      score.append(element('p',ranked.score.toFixed(6)+' cosine similarity · '+ranked.score_model));content.append(score);
    }
    if(ranked){
      const same=items.filter(other=>other.file_id!==id&&ranked.exact_hash&&other.exact_hash===ranked.exact_hash);
      const candidates=[];for(const item of items)for(const [other,tier] of item.variant_candidates||[]){if(item.file_id===id||other===id)candidates.push(`${tier} · #${item.file_id===id?other:item.file_id}`);}
      if(same.length||candidates.length){const related=section('Related photos');if(same.length)related.append(element('p','Same stored SHA-256 as '+same.map(x=>'#'+x.file_id).join(', ')));for(const candidate of new Set(candidates))related.append(element('p','Candidate · '+candidate));content.append(related);}
    }
    const identifier=element('div',undefined,'identity-link');
    const label=row.asset_id||`file_id ${id} (UUID unavailable)`;
    identifier.append(row.available?safeLink(label,row.location_uri):element('span',label)); content.append(identifier);
    const actions=element('div',undefined,'inspector-actions');
    const useReference=element('button','Use as reference');
    useReference.type='button';
    useReference.onclick=async()=>{
      closeInspector();
      if(state.view==='datasets') navigate('photos',true);
      try {
        await StudioSearch.chooseIndexed(id,row);
        $('#search-mode').focus();
      } catch(error) { notice(error.message,true); }
    };
    actions.append(useReference);
    if(row.available) actions.append(safeLink('Open file ↗',row.location_uri),safeLink('Folder ↗',row.folder_uri));
    else actions.append(element('span',row.availability_reason));
    StudioMoves.inspectorActions(actions,row);
    content.append(actions);
    const browseFolder=element('button','Browse this folder');
    const folder=row.relative_path.split(/[\\/]/).slice(0,-1).join('/');
    if(row.logical_root_id && folder) {
      browseFolder.onclick=()=>{resetPhotoFilters();state.filters={root:row.logical_root_id,folder};state.personId=null;navigate('photos',true);};
      content.append(browseFolder);
    }
    const linkNote=element('small','Local file links may require opening this workspace in a browser that permits file links. Folder opens the directory, without selecting the file.'); content.append(linkNote);
    const people=section('People');
    const origins=row.people.filter(p=>p.country_of_origin_code);
    for(const p of origins) people.append(element('p',p.canonical_label+' · country of origin '+p.country_of_origin_code));
    if(origins.length&&!row.people_truncated)people.append(safeLink('Download person-origin XMP','/studio/files/'+id+'/origin.xmp?profile='+profile));
    if(StudioPeopleEditor.available() && row.asset_id) {
      StudioPeopleAssign.attach(people,row,person=>{closeInspector();state.personId=person.identity_id;state.personName=person.canonical_label||'Unnamed person';resetPhotoFilters();navigate('photos',true);});
      const manage=element('button','Manage people');manage.type='button';manage.onclick=()=>openPeopleAssignment([StudioDrafts.member(row)]);people.append(manage);
    } else {
      people.append(element('p',row.people.map(p=>`${p.canonical_label} (#${p.identity_id})`).join(', ')||'No manual assignment'));
      people.append(element('small','Only manual / manual_confirmed links to person profiles appear here. More than one person can be assigned.'));
    }
    people.append(element('p',`Aliases: ${row.aliases.map(a=>`${a.alias_text} (#${a.identity_id})`).join(', ')||'None stored'}`)); content.append(people);
    if(caps?.image_classification && StudioPeopleEditor.available() && row.asset_id){
      const classification=section('Image classification');
      try{const current=await api('image-classification/'+row.asset_id,{},detailController.signal);if(state.selected!==id)return;
        const label=element('label','Classification'),choice=element('select');choice.setAttribute('aria-label','Image classification');
        for(const value of ['unclassified','sfw','nsfw']){const option=element('option',value==='unclassified'?'Unclassified':value.toUpperCase());option.value=value;choice.append(option);}choice.value=current.classification;
        const save=element('button','Save classification');save.type='button';save.onclick=async()=>{save.disabled=true;try{await classifyImages([StudioDrafts.member(row)],choice.value);notice('Image classification saved.');}catch(error){notice(error.message,true);}finally{save.disabled=false;}};
        label.append(choice);classification.append(label,save);content.append(classification);
      }catch(error){if(error.name!=='AbortError'){classification.append(element('p',error.message));content.append(classification);}}
    }
    const tags=section('Tags & attributes');
    if(row.tags.length) for(const tag of row.tags) { const chip=element('span',tag.tag_norm||tag.tag,'chip'); chip.title=`Original: ${tag.tag || 'not stored'} · Source: ${tag.source || 'unspecified'}`; tags.append(chip); }
    else tags.append(element('p','No stored tags'));
    tags.append(element('small','Hover a tag to inspect its original value and source. Stored assertions are not automatically confirmed.'));
    tags.append(element('p','Sex: unavailable · Race: unavailable')); tags.append(element('small','No verified sourced demographic contract. Face similarity never populates these fields.'));
    if(row.tags_truncated) tags.append(element('small','Showing the first 50 tags.'));
    content.append(tags);
    const notes=section('Captions and notes');
    for(const c of row.captions||[]) notes.append(element('p',c.caption_text+' · '+c.source));
    const edit=element('textarea');edit.spellcheck=true;edit.maxLength=4000;edit.rows=3;
    edit.placeholder='Temporary review text';edit.setAttribute('aria-label','Caption or note to proofread');
    const proof=element('button','Check Windows spelling'),out=element('p');
    proof.onclick=async()=>{
      if(!edit.value.trim())return;
      try{
        const response=await fetch('/studio/search/proofread?profile='+profile,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:edit.value})});
        const data=await response.json();if(!response.ok)throw Error(data.detail||'Spellcheck unavailable.');
        out.textContent=data.data.map(i=>i.word+' → '+(i.suggestions.join(', ')||'Review spelling')).join(' · ')||'No spelling issues found.';
      }catch(error){out.textContent=error.message;}
    };
    notes.append(edit,proof,out);content.append(notes);
    const embeddings=section('Embedding metadata');embeddings.append(element('p',embeddingText(row)),element('small','Stored model, dimensions, status and preprocessing when available. No embedding vectors are loaded into the grid. Metadata presence does not prove model compatibility.'));content.append(embeddings);
    const info=section('File information'), list=element('dl',undefined,'details-list');
    for(const [key,value] of Object.entries({'File ID':id,'Logical location':`${row.root_name}:${row.relative_path}`,'Dimensions':row.width&&row.height?`${row.width} × ${row.height}`:'Not indexed','Size':row.size_bytes?`${(row.size_bytes/1024/1024).toFixed(2)} MB`:'Not indexed','Date added':row.first_seen||'Not indexed','Faces detected':row.face_count ?? 'Not indexed'})) { list.append(element('dt',key),element('dd',String(value))); }
    info.append(list,element('small','Date added is the catalog’s first_seen value. Download time is unavailable; filesystem modification time is not substituted.')); content.append(info);
    const evidence=section('Stored identity evidence');
    const related=element('button','Find same filename');
    related.onclick=()=>{resetPhotoFilters();state.personId=null;state.sameNameAs=id;navigate('photos',true);};
    evidence.append(related,element('small','Find other files with this complete filename across folders. Matching names are a clue for review.'));
    for(const e of row.identity_evidence) evidence.append(element('p',`${e.canonical_label} · ${e.identity_type} · ${e.source} / ${e.link_type}`));
    if(!row.identity_evidence.length) evidence.append(element('p','No stored identity links'));
    evidence.append(element('small','Folder and model links are evidence, separate from assignments. Face instances and image identities are different concepts.')); content.append(evidence);
    content.append(originHistory(id,detailController.signal));
  } catch(error) { if(error.name!=='AbortError') $('#inspector-content').replaceChildren(element('p',error.message)); }
}
function closeInspector() { detailController?.abort(); state.inspectorOpen=false; persist(); $('#inspector').hidden=true; if(lastFocus?.isConnected) lastFocus.focus({preventScroll:true}); }
function navigate(view, reset=false) {
  StudioSearch.dismissDropdown();
  StudioScans.dismiss();
  pageState[state.view]={offset:state.offset,scroll:$('#gallery-scroll').scrollTop,selected:state.selected,inspectorOpen:state.inspectorOpen};
  detailController?.abort(); $('#inspector').hidden=true;
  state.view=view;
  Object.assign(state,reset?{offset:0,scroll:0,selected:null,inspectorOpen:false}:(pageState[view]||{offset:0,scroll:0,selected:null,inspectorOpen:false}));
  restoreForm(); persist(); load(true);
}
$('#navigation').onclick=e=>{
  const button=e.target.closest('button[data-view]'); if(!button) return;
  if(button.dataset.view==='datasets') {state.draftName=null;navigate('datasets',true);return;}
  if(button.dataset.view==='photos' && (state.personId || state.sameNameAs)) {
    resetPhotoFilters();state.personId=null;navigate('photos',true);return;
  }
  navigate(button.dataset.view);
};
$('#filters').onsubmit=async e=>{e.preventDefault();try{StudioAttributeFilters.commit();if(state.view!=='people')await StudioSearch.submit();collect();closeInspector();load();}catch(err){notice(err.message,true);}};
$('#clear').onclick=()=>{ resetPhotoFilters(); state.personId=null; state.offset=0;closeInspector();restoreForm();persist();load(); };
$('#clear-person').onclick=()=>{state.personId=null;state.offset=0;closeInspector();persist();load();};
$('#thumbnail-size').oninput=e=>{state.size=displayPrefs.size=Number(e.target.value);saveDisplay();applyDisplay();persist();};
$('#display-mode').onchange=e=>{displayPrefs.mode=e.target.value;saveDisplay();applyDisplay();};
$('#people-apply').onclick=()=>{try{StudioAttributeFilters.commit();collect();load();}catch(e){notice(e.message,true);}};
$('#people-clear').onclick=()=>{StudioAttributeFilters.reset('people');state.peopleQuery='';state.peopleFilters={};state.offset=0;restoreForm();persist();load();};
$('#sort').onchange=()=>{collect();closeInspector();load();};
$('#direction').onclick=()=>{collect();state.direction=state.direction==='asc'?'desc':'asc';restoreForm();closeInspector();persist();load();};
function changePage(offset) {state.offset=offset;state.scroll=0;closeInspector();persist();load(true);}
for(const [id,change] of [['previous',-48],['next',48],['previous-top',-48],['next-top',48]]) $(`#${id}`).onclick=()=>changePage(Math.max(0,state.offset+change));
$('#go-page').onclick=()=>{const page=Number($('#jump-page').value);const offset=(page-1)*48;if(!Number.isSafeInteger(page)||page<1||offset>9007199254740000){notice('Enter a valid positive page number.',true);return;}changePage(offset);};
$('#jump-page').onkeydown=e=>{if(e.key==='Enter') {e.preventDefault();$('#go-page').click();}};
$('#select-page').onclick=()=>{for(const row of items) if(selectedFiles.size<500) selectedFiles.set(row.file_id,StudioDrafts.member(row));$('#grid').replaceChildren(...StudioSearch.cards(items));updateSelection();};
$('#clear-selection').onclick=()=>{selectedFiles.clear();$('#grid').replaceChildren(...StudioSearch.cards(items));updateSelection();};
$('#refresh').onclick=()=>{caps=null;load();}; $('#retry').onclick=()=>load(); $('#reset-search').onclick=()=>$('#clear').click();
$('#close-inspector').onclick=closeInspector;
document.addEventListener('keydown',e=>{
  if(e.key!=='Escape') return;
  if(StudioScans.dismiss(true)) { e.preventDefault(); return; }
  if(StudioSearch.dismissDropdown(true)) { e.preventDefault(); return; }
  const peopleMenu=$('.person-actions[open]');if(peopleMenu){peopleMenu.open=false;$('summary',peopleMenu).focus();e.preventDefault();return;}
  if(!$('#inspector').hidden) closeInspector();
  for(const menu of document.querySelectorAll('.browse-controls > details[open], #ai-tools[open]')){menu.open=false;$('summary',menu).focus();}
});
window.addEventListener('pagehide',()=>{state.scroll=$('#gallery-scroll').scrollTop;persist();});
if (isolated) StudioBackup.init();
if (profile!=='production') StudioAttributeManager.init();
StudioPeopleAssign.init(profile);
StudioPeopleEditor.init(profile,()=>load()).then(enabled=>{if(enabled){$('.header-right .badge').textContent=isolated?'ORGANIZATION · EDITABLE':'FIXTURE EDITING';$('.sidebar-bottom p').textContent=isolated?'Edits are saved separately. Your catalog and photos stay read-only.':'Fixture editing enabled. Original files stay in your library.';}if(state.view==='people')load();else updateSelection();});
StudioSearch.init();
StudioAttributeFilters.init();
StudioSavedSearches.init();
if (pilot) {
  $('#library-management-toggle').hidden=true;
  $('#gpu-settings').hidden=true;
  $('#ai-tools').hidden=true;
  $('#search-by').closest('details').hidden=true;
  $('.brand').href=location.href;
} else StudioScans.init();
StudioMoves.init();
$('#studio-start').hidden=true;
$('.workspace').hidden=false;
restoreForm(); load(true);
