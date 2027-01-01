'use strict';
const StudioPeopleEditor = (() => {
  const el = id => document.getElementById(id);
  let profile, active = false, initialization = 'unavailable', editorReady = false, person = null, aliases = [], focusBefore = null, busy = false, refresh = () => {}, onDone = null, dirty = false, openSerial = 0;
  async function request(route, method='GET', body) {
    const response = await fetch(`/studio/people-edit${route}?profile=${encodeURIComponent(profile)}`, {
      method, cache:'no-store', headers:body === undefined ? {} : {'Content-Type':'application/json'},
      body:body === undefined ? undefined : JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok || !data.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Studio could not save this change.');
    return data.data;
  }
  function aliasList() {
    const list=el('people-alias-list'); list.replaceChildren();
    aliases.forEach((alias,index)=>{
      const row=document.createElement('div'), text=document.createElement('span'), remove=document.createElement('button');
      text.textContent=alias.alias_text; remove.type='button'; remove.textContent='Remove';
      remove.setAttribute('aria-label',`Remove alias ${alias.alias_text}`);
      remove.onclick=()=>{aliases.splice(index,1);dirty=true;aliasList();}; row.append(text,remove);list.append(row);
    });
    if (!aliases.length) {const text=document.createElement('p');text.textContent='No aliases yet.';list.append(text);}
  }
  function close(saved=null,force=false) {
    if(busy) return false;
    if(!force && dirty && !window.confirm('Discard unsaved changes?'))return false;
    dirty=false;editorReady=false;openSerial++;StudioPeopleAttributes.reset();el('people-editor').hidden=true;
    const callback=onDone;onDone=null;
    if(callback) callback(saved);
    else if(focusBefore?.isConnected) focusBefore.focus({preventScroll:true});
    return true;
  }
  async function open(uuid=null, callback=null) {
    if(!active)return false;
    if(!el('people-editor').hidden && !close())return;
    const serial=++openSerial;dirty=false;editorReady=false;onDone=callback; focusBefore=document.activeElement; person=null; aliases=[];
    el('people-editor').hidden=false; el('people-editor-title').textContent=uuid?'Edit person':'Create person';
    el('people-editor-message').textContent=uuid?'Loading…':''; el('people-editor-form').reset();
    el('people-technical').hidden=true;el('people-save').disabled=true;el('people-editor-form').inert=true;aliasList();el('people-editor-close').focus();
    try {
      if(uuid) {
        const loaded=await request('/'+encodeURIComponent(uuid));if(serial!==openSerial)return;
        if(loaded.person_uuid!==uuid)throw new Error('The requested person did not match the loaded profile. Close and reopen this profile.');
        person=loaded;
        aliases=person.aliases.map(a=>({...a}));
        el('people-name').value=person.display_name || ''; el('people-notes').value=person.notes || '';
        el('people-favorite').checked=person.favorite;el('people-pinned').checked=person.pinned;
        el('people-uuid').textContent=person.person_uuid;el('people-technical').hidden=false;
      }
      aliasList();await StudioPeopleAttributes.load(profile,uuid,()=>{dirty=true;});if(serial!==openSerial)return;
      editorReady=true;el('people-editor-form').inert=false;el('people-editor-message').textContent='';el('people-save').disabled=false;el('people-name').focus();
    } catch(error) {if(serial===openSerial){person=null;el('people-editor-form').inert=false;el('people-save').disabled=true;el('people-editor-message').textContent=error.message;}}
  }
  async function save(event) {
    event.preventDefault(); if(busy||!editorReady)return;
    let attributeChanges;try{attributeChanges=StudioPeopleAttributes.changes();}catch(error){el('people-editor-message').textContent=error.message;return;}
    busy=true;el('people-save').disabled=true;el('people-editor-message').textContent='Saving…';
    const fields={display_name:el('people-name').value.trim()||null,notes:el('people-notes').value||null,
                  favorite:el('people-favorite').checked,pinned:el('people-pinned').checked};
    try {
      if(!person) {person=await request('','POST',fields);el('people-editor-title').textContent='Edit person';el('people-uuid').textContent=person.person_uuid;el('people-technical').hidden=false;}
      else person=await request('/'+person.person_uuid,'PATCH',fields);
      for(const old of [...person.aliases]) {
        if(!aliases.some(a=>a.alias_id===old.alias_id)) person=await request('/'+person.person_uuid+'/aliases/'+old.alias_id,'DELETE');
      }
      for(const alias of aliases.filter(a=>!a.alias_id)) {
        const before=new Set(person.aliases.map(a=>a.alias_id));
        person=await request('/'+person.person_uuid+'/aliases','POST',{alias_text:alias.alias_text});
        const added=person.aliases.find(a=>!before.has(a.alias_id));if(added) alias.alias_id=added.alias_id;
      }
      await StudioPeopleAttributes.save(person.person_uuid,attributeChanges);
      busy=false;const delegated=Boolean(onDone);close(person,true);if(!delegated) refresh();
    } catch(error) {
      el('people-editor-message').textContent=`${error.message} Some changes may already have been saved; retry or reopen this profile.`;
    } finally {busy=false;el('people-save').disabled=false;}
  }
  async function init(currentProfile, onRefresh) {
    profile=currentProfile;refresh=onRefresh;active=false;
    initialization=profile==='fixture'||profile==='organization'?'loading':'unavailable';
    el('people-create').onclick=()=>open();el('people-editor-close').onclick=()=>close();el('people-cancel').onclick=()=>close();
    el('people-editor-form').onsubmit=save;
    for(const event of ['input','change'])el('people-editor-form').addEventListener(event,()=>{dirty=true;});
    window.addEventListener('beforeunload',event=>{if(dirty&&!el('people-editor').hidden){event.preventDefault();event.returnValue='';}});
    el('people-alias-add').onclick=()=>{const input=el('people-alias-input'), value=input.value.trim();if(value){aliases.push({alias_text:value});dirty=true;input.value='';aliasList();input.focus();}};
    el('people-copy-uuid').onclick=async()=>{try{await navigator.clipboard.writeText(el('people-uuid').textContent);el('people-editor-message').textContent='UUID copied.';}catch{el('people-editor-message').textContent='Could not copy; select the UUID to copy it.';}};
    document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!el('people-editor').hidden){e.preventDefault();e.stopImmediatePropagation();close();}},true);
    if(initialization==='loading') {try {await request('');active=true;initialization='ready';} catch {active=false;initialization='unavailable';}}
    return active;
  }
  return {init,open,available:()=>active,status:()=>initialization,close};
})();
