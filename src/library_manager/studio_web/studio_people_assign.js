'use strict';
const StudioPeopleAssign = (() => {
  const el=id=>document.getElementById(id);
  let profile, refs=[], selected=new Map(), offset=0, more=false, query='', associations=new Map();
  let preview=null, lastOperation=null, origin=null, onClose=()=>{}, changed=false, busy=false, searchSerial=0, panelEpoch=0;
  async function request(route, method='GET', body, params={}) {
    const qs=new URLSearchParams({profile,...params});
    const response=await fetch(`/studio/${route}?${qs}`,{method,cache:'no-store',headers:body===undefined?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
    const data=await response.json();if(!response.ok||!data.ok)throw Error(typeof data.detail==='string'?data.detail:'The fixture request could not be completed.');return data.data;
  }
  const text=(tag,value,cls)=>{const n=document.createElement(tag);if(value!==undefined)n.textContent=value;if(cls)n.className=cls;return n;};
  function invalidate(){preview=null;el('assignment-confirm').hidden=true;el('assignment-review').textContent='';}
  function setBusy(value){busy=value;for(const id of ['assignment-preview','assignment-confirm','assignment-undo','assignment-close','assignment-cancel','assignment-search','assignment-search-button','assignment-create','assignment-action','assignment-replace'])el(id).disabled=value;for(const check of el('assignment-people').querySelectorAll('input'))check.disabled=value;el('assignment-prev').disabled=value||offset===0;el('assignment-next').disabled=value||!more;}
  function close(){if(busy)return;panelEpoch++;searchSerial++;el('people-assignment').hidden=true;const cb=onClose;onClose=()=>{};cb(changed);if(origin?.isConnected)origin.focus({preventScroll:true});}
  function selection(){const action=el('assignment-action').value;return {image_uuids:refs.map(r=>r.asset_id),person_uuids:[...selected.keys()],action:action==='remove'?'remove':'assign',status:action==='remove'?null:action,replace:el('assignment-replace').checked,faces:[]};}
  function updateSelected(){el('assignment-selected').textContent=`${selected.size} ${selected.size===1?'person':'people'} selected${selected.size?' · '+[...selected.values()].join(', '):''}`;}
  function showMessage(message){el('assignment-review').textContent=message;}
  async function loadAssociations(){
    const found=new Map();
    if(refs.length!==1 || !refs[0].asset_id)return found;
    let start=0;
    do {const result=await request(`people-associations/images/${encodeURIComponent(refs[0].asset_id)}/people`,'GET',undefined,{offset:start,limit:100});for(const row of result.items)found.set(row.person_uuid,row.status);start+=result.items.length;if(!result.has_more)break;if(start>=1000)throw Error('Too many existing links to show here.');}while(true);
    return found;
  }
  async function list(){
    const serial=++searchSerial;el('assignment-people').replaceChildren(text('p','Loading people…'));
    try {
      const result=await request('people','GET',undefined,{q:query,offset,limit:48});if(serial!==searchSerial)return;
      more=result.has_more;el('assignment-people').replaceChildren();
      for(const person of result.items){
        if(!person.person_uuid)continue;
        const row=text('div',undefined,'assignment-person'), label=document.createElement('label'), check=document.createElement('input');check.type='checkbox';check.disabled=busy;check.value=person.person_uuid;check.checked=selected.has(person.person_uuid);
        const name=person.canonical_label||'Unnamed person';check.setAttribute('aria-label',`Select ${name} (person ${person.identity_id})`);
        check.onchange=()=>{if(check.checked){if(selected.size>=20){check.checked=false;showMessage('Choose at most 20 people.');return;}selected.set(person.person_uuid,name);}else selected.delete(person.person_uuid);invalidate();updateSelected();};
        if(person.representative_file_id){const img=document.createElement('img');img.loading='lazy';img.alt='';img.src=`/studio/files/${person.representative_file_id}/thumbnail?${new URLSearchParams({profile,size:256,face:String(person.use_face_crop)})}`;img.onerror=()=>{img.replaceWith(text('span',name.slice(0,1).toUpperCase(),'assignment-initial'));};row.append(img);}
        else row.append(text('span',name.slice(0,1).toUpperCase(),'assignment-initial'));
        const info=text('span',name);const details=[`#${person.identity_id}`,...person.aliases.slice(0,2).map(a=>a.alias_text)];const state=associations.get(person.person_uuid);if(state)details.push(state);info.append(text('small',` · ${details.join(' · ')}`));label.append(check,info);row.append(label);el('assignment-people').append(row);
      }
      if(!result.items.length)el('assignment-people').append(text('p','No people found.'));
      el('assignment-prev').disabled=offset===0;el('assignment-next').disabled=!more;el('assignment-page').textContent=`Page ${Math.floor(offset/48)+1}`;
    }catch(error){if(serial===searchSerial)el('assignment-people').replaceChildren(text('p',error.message));}
  }
  async function open(files, callback, initialPeople=[]){
    const epoch=++panelEpoch;searchSerial++;origin=document.activeElement;onClose=callback;changed=false;refs=files.map(r=>({...r}));selected=new Map(initialPeople.map(p=>[p.person_uuid,p.canonical_label||'Unnamed person']));offset=0;query='';lastOperation=null;el('assignment-search').value='';el('assignment-action').value='confirmed';el('assignment-replace').checked=false;el('assignment-undo').hidden=true;invalidate();updateSelected();
    el('assignment-count').textContent=`${refs.length} selected photo${refs.length===1?'':'s'}. ${refs.length>1?'Existing links are counted in the review.':''}`;
    el('assignment-people').replaceChildren(text('p','Loading people…'));el('people-assignment').hidden=false;el('assignment-search').focus();
    if(refs.length>200||refs.some(r=>!r.asset_id)){showMessage('Choose at most 200 registered photos with image UUIDs.');return;}
    try{const found=await loadAssociations();if(epoch!==panelEpoch)return;associations=found;await list();}catch(error){if(epoch===panelEpoch)showMessage(error.message);}
  }
  async function review(){
    invalidate();if(!selected.size){showMessage('Select at least one person.');return;}if(refs.length>200||refs.some(r=>!r.asset_id)){showMessage('Choose at most 200 registered photos with image UUIDs.');return;}
    if(refs.length*selected.size>1000){showMessage('Choose at most 1,000 photo-person pairs.');return;}
    setBusy(true);
    try{const body=selection(), result=await request('people-associations/preview','POST',body);preview={body,digest:result.preview_digest};
      const problems=[...result.conflicts.map(c=>`${selected.get(c.person_uuid)||c.person_uuid} · ${c.image_uuid}: ${c.reason}`),...result.missing_images.map(x=>`Missing photo ${x}`),...result.missing_people.map(x=>`Missing person ${x}`),...result.invalid_images.map(x=>`Invalid photo ${x}`),...result.invalid_people.map(x=>`Invalid person ${x}`)];
      showMessage(`${result.selected_image_count} photos · ${selected.size} people\n${result.new_associations} new · ${result.existing_associations} existing${problems.length?'\n'+problems.join('\n'):'\nReady to confirm.'}`);
      el('assignment-confirm').hidden=Boolean(problems.length);
    }catch(error){showMessage(error.message);}finally{setBusy(false);}
  }
  async function confirm(){if(!preview)return;setBusy(true);try{const result=await request('people-associations/apply','POST',{selection:preview.body,preview_digest:preview.digest});lastOperation=result.operation_id;changed=true;preview=null;el('assignment-confirm').hidden=true;el('assignment-undo').hidden=false;showMessage(`${result.changed_pairs} association${result.changed_pairs===1?'':'s'} changed. You can undo this operation.`);associations=await loadAssociations();await list();}catch(error){preview=null;el('assignment-confirm').hidden=true;showMessage(`${error.message} Review again before confirming.`);}finally{setBusy(false);}}
  async function undo(){if(!lastOperation)return;setBusy(true);try{await request(`people-associations/operations/${encodeURIComponent(lastOperation)}/reverse`,'POST');lastOperation=null;changed=true;el('assignment-undo').hidden=true;invalidate();showMessage('Operation reversed.');associations=await loadAssociations();await list();}catch(error){showMessage(error.message);}finally{setBusy(false);}}
  async function attach(container,row,navigate){
    if(!row.asset_id)return;
    const listing=text('div','Loading associations…');container.append(listing);
    try{const result=await request(`people-associations/images/${encodeURIComponent(row.asset_id)}/people`,'GET',undefined,{limit:100});listing.replaceChildren();
      if(!result.items.length)listing.append(text('p','No reviewed associations.'));
      for(const person of result.items){const entry=text('div',undefined,'inspector-person'),name=person.canonical_label||'Unnamed person',button=text('button',name);let portrait=text('span',name.slice(0,1).toUpperCase(),'assignment-initial');if(person.representative_file_id){const img=document.createElement('img');img.alt='';img.loading='lazy';img.src=`/studio/files/${person.representative_file_id}/thumbnail?${new URLSearchParams({profile,size:256})}`;img.onerror=()=>img.replaceWith(text('span',name.slice(0,1).toUpperCase(),'assignment-initial'));portrait=img;}button.type='button';button.onclick=()=>navigate(person);entry.append(portrait,button,text('span',person.status));listing.append(entry);}
      if(result.has_more)listing.append(text('p','Showing the first 100 associations.'));
    }catch(error){listing.textContent=error.message;}
  }
  function init(currentProfile){profile=currentProfile;
    el('assignment-close').onclick=close;el('assignment-cancel').onclick=close;el('assignment-preview').onclick=review;el('assignment-confirm').onclick=confirm;el('assignment-undo').onclick=undo;
    el('assignment-search-button').onclick=()=>{query=el('assignment-search').value.trim();offset=0;list();};
    el('assignment-search').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();el('assignment-search-button').click();}};
    el('assignment-prev').onclick=()=>{offset=Math.max(0,offset-48);list();};el('assignment-next').onclick=()=>{if(more){offset+=48;list();}};
    el('assignment-action').onchange=invalidate;el('assignment-replace').onchange=invalidate;
    el('assignment-create').onclick=()=>{if(selected.size>=20){showMessage('Choose at most 20 people.');return;}el('people-assignment').hidden=true;StudioPeopleEditor.open(null,person=>{el('people-assignment').hidden=false;if(person){selected.set(person.person_uuid,person.display_name||'Unnamed person');invalidate();updateSelected();}list();el('assignment-create').focus();});};
    document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!el('people-assignment').hidden){e.preventDefault();e.stopImmediatePropagation();close();}},true);
  }
  return {init,open,attach};
})();
