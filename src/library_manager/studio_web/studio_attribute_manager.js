'use strict';
const StudioAttributeManager = (() => {
  let definitions = [], editing = null, focus = null, dirty = false, busy = false;
  const el = id => document.getElementById(id);
  const node = (tag, text) => { const item = document.createElement(tag); if (text !== undefined) item.textContent = text; return item; };
  async function request(path='', method='GET', body) {
    const mode = new URLSearchParams(location.search).get('profile');
    const response = await fetch('/studio/person-attributes/definitions'+path+'?profile='+encodeURIComponent(mode), {
      method, cache:'no-store', headers:body ? {'Content-Type':'application/json'} : {},
      body:body ? JSON.stringify(body) : undefined
    });
    const result = await response.json();
    if (!response.ok) throw Error(typeof result.detail === 'string' ? result.detail : 'Check the attribute fields.');
    return result.data;
  }
  async function refresh() {
    definitions = await StudioAttributeFilters.reloadDefinitions();
    render();
  }
  function render() {
    const list = el('attribute-manager-list');
    const query = el('attribute-manager-search').value.trim().toLowerCase();
    list.replaceChildren();
    for (const item of definitions.filter(d => [d.label,d.key,d.category,d.subcategory].some(v => (v||'').toLowerCase().includes(query)))) {
      const row = node('div'); row.className='attribute-manager-row';
      const name = node('strong',item.label), detail = node('small', [item.category,item.subcategory,item.builtin?'Built-in':'Custom',item.archived?'Archived':item.enabled===false?'Disabled':''].filter(Boolean).join(' · '));
      row.append(name,detail);
      if (!item.builtin) {
        const button=node('button','Edit'); button.type='button'; button.setAttribute('aria-label','Edit '+item.label);
        button.onclick=()=>open(item); row.append(button);
      }
      list.append(row);
    }
    if (!list.childNodes.length) list.append(node('p','No attributes found.'));
  }
  function close(force=false) {
    if (busy) return false;
    if (dirty && !force && !confirm('Discard unsaved changes?')) return false;
    el('attribute-editor').hidden=true; dirty=false;
    if (focus?.isConnected) focus.focus(); return true;
  }
  function toggleFields() {
    const kind=el('attribute-kind').value;
    el('attribute-numeric').hidden=!['number','measurement','range'].includes(kind);
    el('attribute-choices-group').hidden=!['single','multi'].includes(kind);
    el('attribute-units-group').hidden=!['number','measurement','range'].includes(kind);
  }
  function open(item=null) {
    editing=item; focus=document.activeElement; dirty=false;
    const form=el('attribute-editor-form'); form.reset();
    for (const key of ['label','description','category','subcategory','display_order','minimum','maximum','precision','default_unit']) {
      form.elements.namedItem(key).value=item?.[key] ?? (key==='display_order'?0:'');
    }
    form.elements.namedItem('kind').value=item?.kind || 'text';
    form.elements.namedItem('choices').value=(item?.choices||[]).join('\n');
    form.elements.namedItem('units').value=(item?.units||[]).join('\n');
    form.elements.namedItem('enabled').checked=item?.enabled!==false;
    form.elements.namedItem('archived').checked=Boolean(item?.archived);
    el('attribute-key').textContent=item?.key || 'A permanent identifier will be created when saved.';
    el('attribute-editor-title').textContent=item?'Edit attribute':'Create attribute';
    el('attribute-impact').replaceChildren(); el('attribute-message').textContent='';
    el('attribute-editor').hidden=false; toggleFields(); form.elements.namedItem('label').focus();
  }
  function values() {
    const form=el('attribute-editor-form'), get=name=>form.elements.namedItem(name).value.trim();
    const kind=get('kind'), numeric=['number','measurement','range'].includes(kind);
    const split=name=>get(name).split('\n').map(x=>x.trim()).filter(Boolean);
    const num=name=>get(name)===''?null:Number(get(name));
    return {label:get('label'),kind,description:get('description'),category:get('category'),subcategory:get('subcategory'),
      display_order:Number(get('display_order')), choices:['single','multi'].includes(kind)?split('choices'):[],
      units:numeric?split('units'):[], minimum:numeric?num('minimum'):null,maximum:numeric?num('maximum'):null,
      precision:numeric?num('precision'):null,default_unit:numeric?get('default_unit')||null:null,
      enabled:form.elements.namedItem('enabled').checked,archived:form.elements.namedItem('archived').checked};
  }
  async function save(event) {
    event.preventDefault(); if(busy)return;
    const data=values(); if(!data.label) return;
    busy=true; el('attribute-save').disabled=true; el('attribute-message').textContent='Saving…';
    try {
      if (!editing) {
        const base=data.label.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'').slice(0,45);
        const key=(/^[a-z]/.test(base)?base:'attribute')+'_'+crypto.randomUUID().replaceAll('-','').slice(0,12);
        await request('', 'POST', {...data,key});
      } else {
        const patch=Object.fromEntries(Object.entries(data).filter(([key,value])=>JSON.stringify(value)!==JSON.stringify(editing[key])));
        if (Object.keys(patch).length) {
          const impact=await request('/'+editing.key+'/preview','POST',patch);
          const box=el('attribute-impact');box.replaceChildren(node('p','Recorded values: '+impact.known_values+' · Saved searches: '+impact.saved_searches+' · Smart collections: '+impact.smart_collections));
          if (impact.blockers.length) throw Error(impact.blockers.join(' '));
          if (impact.requires_review && !confirm('Apply these changes? Review the affected records shown in the editor.')) {
            el('attribute-message').textContent='Changes were not saved.'; return;
          }
          const reviewedPreview = impact.preview_token;
          await request('/'+editing.key,'PATCH',{...patch,preview_token:reviewedPreview});
        }
      }
      dirty=false;
      try {await refresh();} catch(e) {el('attribute-message').textContent='Saved, but refreshing the list failed. '+e.message;return;}
      busy=false; close(true);
    } catch(error) {el('attribute-message').textContent=error.message;}
    finally {busy=false;el('attribute-save').disabled=false;}
  }
  function init() {
    el('attribute-create').onclick=()=>open();el('attribute-editor-close').onclick=()=>close();el('attribute-cancel').onclick=()=>close();
    el('attribute-manager-search').oninput=render;el('attribute-kind').onchange=toggleFields;
    const form=el('attribute-editor-form');form.onsubmit=save;
    form.addEventListener('input',()=>dirty=true);form.addEventListener('change',()=>dirty=true);
    document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!el('attribute-editor').hidden){event.preventDefault();event.stopImmediatePropagation();close();}},true);
    window.addEventListener('beforeunload',event=>{if(dirty&&!el('attribute-editor').hidden){event.preventDefault();event.returnValue='';}});
  }
  return {init,refresh};
})();
