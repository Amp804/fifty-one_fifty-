'use strict';
const StudioSavedSearches=(()=>{
 let enabled=false,selected=null,page=0,lastFocus,original='',cover=null;
 const el=(tag,text)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;return e;};
 const button=(text,fn)=>{const b=el('button',text);b.type='button';b.onclick=()=>Promise.resolve().then(fn).catch(e=>notice(e.message,true));return b;};
 async function request(route='',method='GET',body){const r=await fetch('/studio/saved-searches'+route+(route.includes('?')?'&':'?')+'profile='+profile,{method,headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'This saved definition is invalid or outdated. Review its conditions.');return data.data;}
 function fields(){return {name:$('#saved-name').value,description:$('#saved-description').value,kind:$('#saved-kind').value,favorite:$('#saved-favorite').checked,pinned:$('#saved-pinned').checked,cover_uuid:cover};}
 function capture(){const s=StudioSearch.capture(),people=state.view==='people';const f={...s.filters};
   for(const k of ['include','exclude'])f[k]=(f[k]||'').split(',').map(v=>v.trim()).filter(Boolean);
   for(const k of ['assignment','classification'])if(!f[k])delete f[k];
   if(!f.sort)f.sort='file_id';if(s.personId)f.person_id=s.personId;if(s.sameNameAs)f.same_name_as=s.sameNameAs;
   const pf=state.peopleFilters||{},peopleFilters={q:state.peopleQuery||''};
   for(const k of ['name','alias','favorite','pinned'])if(pf[k]!==undefined)peopleFilters[k]=pf[k];
   if(pf.min!==undefined)peopleFilters.min_photos=Number(pf.min);if(pf.max!==undefined)peopleFilters.max_photos=Number(pf.max);if(pf.image_class)peopleFilters.image_class=pf.image_class;
   const gallery=s.spec;gallery.attributes=null;if(s.packet)gallery.packet=s.packet;
   return {version:'studio.saved.v1',target:people?'people':'gallery',gallery:people?{mode:'catalog'}:gallery,filters:people?{}:f,people:peopleFilters,attributes:StudioAttributeFilters.current(people?'people':'gallery'),direction:state.direction};
 }
 function fingerprint(){return JSON.stringify(capture());}
 function matches(){return Boolean(state.activeSaved&&state.activeSaved.fingerprint===fingerprint());}
 function title(){const a=state.activeSaved;if(!a||!['photos','people'].includes(state.view))return;$('#title').textContent=a.name+(matches()?'':' · temporary changes');}
 function close(){const panel=$('#saved-panel');if(!panel.hidden&&original!==JSON.stringify(fields())&&!confirm('Discard unsaved search details?'))return;panel.hidden=true;lastFocus?.focus();}
 async function panel(item=null,definition=null){if(item?.search_uuid&&!item.definition)item=await request('/'+item.search_uuid);lastFocus=document.activeElement;StudioSearch.dismissDropdown();$('#saved-panel').hidden=false;selected=item;cover=item?.cover_uuid||null;
   $('#saved-editor').hidden=!definition&&!item;$('#saved-name').value=item?.name||'';$('#saved-description').value=item?.description||'';$('#saved-kind').value=item?.kind||'saved';$('#saved-favorite').checked=Boolean(item?.favorite);$('#saved-pinned').checked=Boolean(item?.pinned);
   $('#saved-panel').definition=definition||item?.definition;$('#saved-cover-label').textContent=cover?'Cover photograph selected':'No cover selected';original=JSON.stringify(fields());await listing();$('#saved-close').focus();}
 async function saveCurrent(){StudioAttributeFilters.commit();if(state.view!=='people')await StudioSearch.submit();collect();await panel(null,capture());$('#saved-name').focus();}
 async function store(asNew=false){if(!$('#saved-form').reportValidity())return;
   const editing=Boolean(selected?.search_uuid&&!asNew);const body={...fields(),definition:$('#saved-panel').definition};if(editing)body.revision=selected.revision;
   const result=await request(editing?'/'+selected.search_uuid:'',editing?'PUT':'POST',body);selected=result;
   if(state.activeSaved?.search_uuid===result.search_uuid){state.activeSaved.name=result.name;state.activeSaved.revision=result.revision;persist();title();}
   original=JSON.stringify(fields());$('#saved-editor').hidden=true;await listing();notice('Saved. Changes to filters stay temporary until you choose Save Changes.');}
 async function openItem(item){
   if(!item.definition)item=await request('/'+item.search_uuid);
   // Validate and evaluate once through the server on the next normal load.
   const d=item.definition;if(d.version!=='studio.saved.v1')throw Error('This saved definition needs a supported version before it can run.');
   const target=d.target==='people'?'people':'photos';state.view=target;state.offset=0;state.personId=d.filters.person_id||null;state.sameNameAs=d.filters.same_name_as||null;state.personName='Saved person scope';state.direction=d.direction;
   const filters={...d.filters};for(const k of ['include','exclude'])filters[k]=(filters[k]||[]).join(',');for(const k of ['rules','branches','within','attributes','person_id','same_name_as'])delete filters[k];
   const attr=d.attributes||d.gallery.attributes,scope=d.target;
   state.attributeFilters={...(state.attributeFilters||{}),[scope]:attr};state.attributeUI={...(state.attributeUI||{}),[scope]:{simple:[],advanced:attr?.person?.type==='group'?attr.person:{type:'group',op:'and',children:attr?.person?[attr.person]:[]},classifications:attr?.classifications||[]}};
   StudioSearch.restore({spec:d.gallery,filters,direction:d.direction,attributeFilters:state.attributeFilters,attributeUI:state.attributeUI,personId:state.personId,sameNameAs:state.sameNameAs,personName:state.personName,packet:d.gallery.packet});
   const p=d.people;state.peopleQuery=p.q;state.peopleFilters={name:p.name,alias:p.alias,favorite:p.favorite,pinned:p.pinned,image_class:p.image_class};if(p.min_photos!==null)state.peopleFilters.min=p.min_photos;if(p.max_photos!==null)state.peopleFilters.max=p.max_photos;
   restoreForm();state.activeSaved={search_uuid:item.search_uuid,name:item.name,kind:item.kind,revision:item.revision};state.activeSaved.fingerprint=fingerprint();original=JSON.stringify(fields());$('#saved-panel').hidden=true;persist();load();
 }
 async function listing(){const box=$('#saved-list');box.replaceChildren(el('p','Loading saved items…'));try{const result=await request('?kind='+$('#saved-list-kind').value+'&offset='+page+'&limit=20');box.replaceChildren();
   for(const item of result.items){const row=el('section');row.className='saved-item';row.append(el('h3',(item.pinned?'📌 ':'')+(item.favorite?'★ ':'')+item.name),el('p',item.description));row.append(button('Run',()=>openItem(item)),button('Edit details',()=>panel(item)),button('Edit conditions',async()=>{await openItem(item);StudioSearch.dismissDropdown();$('#filter-toggle').click();}),button('Duplicate',async()=>{const full=await request('/'+item.search_uuid);await panel({...full,search_uuid:null,revision:null,name:item.name+' copy'});}),button('Make smart collection',async()=>{const full=await request('/'+item.search_uuid);await panel({...full,search_uuid:null,revision:null,kind:'smart',name:item.name+' collection'});}),button('Delete',async()=>{if(confirm('Delete '+item.name+'? Photographs and people are kept.')){await request('/'+item.search_uuid+'?revision='+item.revision+'&confirm=true','DELETE');if(state.activeSaved?.search_uuid===item.search_uuid)delete state.activeSaved;await listing();}}));box.append(row);}
   if(!result.items.length)box.append(el('p','No saved items yet. Save a search from Filters.'));
   $('#saved-prev').disabled=page===0;$('#saved-next').disabled=!result.has_more;
   if($('#saved-list-kind').value==='saved')for(const [name,snapshot] of Object.entries(StudioSearch.legacy()))box.append(button('Open browser search: '+name,()=>{StudioSearch.restore(snapshot);state.view='photos';state.offset=0;delete state.activeSaved;persist();$('#saved-panel').hidden=true;load();}));
 }catch(e){box.replaceChildren(el('p',e.message));}}
 async function collections(signal){const result=await request('?kind=smart&offset='+state.offset+'&limit=48');if(signal.aborted)return;const grid=$('#grid');grid.replaceChildren();
   for(const item of result.items){const card=el('article');card.className='photo-card folder-card';if(item.cover_file_id){const img=el('img');img.src=media(item.cover_file_id);img.alt='';img.loading='lazy';card.append(img);}
     card.append(el('h3',(item.pinned?'📌 ':'')+(item.favorite?'★ ':'')+item.name),el('p',item.description),button('Open collection',()=>openItem(item)),button('Edit collection',()=>panel(item)));grid.append(card);}
   $('#result-count').textContent=result.items.length+' collections on this page';showPage(result.has_more);
 }
 async function init(){if(profile!=='fixture'&&profile!=='organization')return;try{if(profile==='fixture')await request('/migrate','POST');enabled=true;}catch(e){notice('Saved searches unavailable: '+e.message,true);return;}
   const nav=button('Collections',()=>{delete state.activeSaved;});nav.dataset.view='collections';document.querySelector('nav').append(nav);
   $('#search-controls').append(button('Saved searches',()=>panel()));
   const controls=el('div');controls.className='saved-filter-actions';controls.append(button('Save Search',saveCurrent),button('Save Changes',async()=>{
     if(!state.activeSaved)throw Error('Run a saved item first, or choose Save As.');StudioAttributeFilters.commit();collect();const item=await request('/'+state.activeSaved.search_uuid);
     if(item.revision!==state.activeSaved.revision)throw Error('This saved item changed. Reopen it before saving.');selected=item;const {search_uuid,created_at,updated_at,...body}=item;await request('/'+item.search_uuid,'PUT',{...body,definition:capture()});
     const updated=await request('/'+item.search_uuid);state.activeSaved.revision=updated.revision;state.activeSaved.fingerprint=fingerprint();persist();title();notice('Saved definition updated.');
   }),button('Save As',saveCurrent));$('#search-dropdown').append(controls);
   $('#saved-close').onclick=close;$('#saved-form').onsubmit=e=>{e.preventDefault();store(!selected?.search_uuid).catch(e=>notice(e.message,true));};$('#saved-save-as').onclick=()=>store(true).catch(e=>notice(e.message,true));
   $('#saved-list-kind').onchange=()=>{page=0;listing();};$('#saved-prev').onclick=()=>{page=Math.max(0,page-20);listing();};$('#saved-next').onclick=()=>{page+=20;listing();};
   $('#saved-use-cover').onclick=()=>{const refs=[...selectedFiles.values()];if(refs.length!==1||!refs[0].asset_id){notice('Select exactly one registered photograph before choosing a cover.',true);return;}cover=refs[0].asset_id;$('#saved-cover-label').textContent='Selected photograph will be the cover';};$('#saved-clear-cover').onclick=()=>{cover=null;$('#saved-cover-label').textContent='No cover selected';};
   document.addEventListener('keydown',e=>{if($('#saved-panel').hidden)return;
     if(e.key==='Escape'){e.preventDefault();e.stopImmediatePropagation();close();}
     if(e.key==='Tab'){const list=[...$('#saved-panel').querySelectorAll('button,input,textarea,select,summary')].filter(e=>!e.disabled&&e.getClientRects().length);
       if((e.shiftKey&&document.activeElement===list[0])||(!e.shiftKey&&document.activeElement===list.at(-1))){e.preventDefault();(e.shiftKey?list.at(-1):list[0])?.focus();}}
   },true);
   if(state.activeSaved)await openItem(await request('/'+state.activeSaved.search_uuid));
 }
 return {init,collections,title,matches,active:()=>enabled&&matches(),evaluate:signal=>api('saved-searches/'+state.activeSaved.search_uuid+'/run',{offset:state.offset,limit:48},signal)};
})();
