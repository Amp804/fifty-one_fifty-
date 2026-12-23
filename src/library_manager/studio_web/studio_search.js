'use strict';
const StudioSearch=(()=>{
  const fresh=()=>({mode:'catalog',rules:[],branches:[],parents:[],result_limit:48,candidates:500,min_score:null,duplicates:false});
  let spec=fresh(), inventory, inventoryPromise, external, previewURL, pasted, computed, facePick=null, indexedMulti=false;
  let referenceLabel='',history=[],lastResult,lastRequest,lastInference='',version=0,suggestId=0;
  const prefs={device:'auto',fallback:false,warm:false};
  const modes={catalog:'Catalog fields',face:'Same person',crop:'Similar-looking face',dino:'Similar whole photo',siglip:'Describe a photo'};
  const prefix=()=>storageKey+':search:';
  const read=(key,alt)=>{try{return JSON.parse(localStorage.getItem(prefix()+key))??alt;}catch{return alt;}};
  const save=(key,value)=>localStorage.setItem(prefix()+key,JSON.stringify(value));
  const countries=new Map();
  const countryAliases={columbia:['CO'],america:['US'],usa:['US'],uk:['GB'],korea:['KR','KP'],congo:['CG','CD'],russia:['RU']};
  function button(label,action) {
    const b=element('button',label);b.type='button';b.onclick=()=>Promise.resolve().then(action).catch(e=>notice(e.message,true));return b;
  }
  async function catalog() {
    if(!inventoryPromise) inventoryPromise=api('search/inventory').then(data=>inventory=data).catch(e=>{inventoryPromise=null;throw e;});
    return inventoryPromise;
  }
  function openDropdown(groupId) {
    StudioScans.dismiss();
    const panel = $('#search-dropdown');
    if (panel.hidden) {
      for (const menu of document.querySelectorAll('.browse-controls > details[open], #ai-tools[open]')) {
        menu.open = false;
      }
    }
    const group = groupId && $('#' + groupId).closest('details');
    // Opening a different group fires its native toggle event.
    const groupAlreadyOpen = !group || group.open;
    if (group) group.open = true;
    panel.hidden = false;
    $('#filter-toggle').setAttribute('aria-expanded', 'true');
    if (groupAlreadyOpen && $('#filter-fields').closest('details').open) {
      loadFields().catch(error => notice(error.message, true));
    }
  }
  function dismissDropdown(returnFocus = false) {
    const panel = $('#search-dropdown');
    if (panel.hidden) return false;
    const trigger = $('#filter-toggle');
    const focusInside = panel.contains(document.activeElement);
    panel.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (returnFocus || focusInside) trigger.focus({preventScroll:true});
    return true;
  }
  async function loadModes() {
    const data=await catalog(), box=$('#inventory');box.replaceChildren();
    const sel=$('#region-type');
    if(!sel.options.length)for(const type of data.region_types)sel.append(element('option',type));
    $('#browse-region').disabled=!data.fields['pose_derived_regions.region_type'];
    $('#browse-pose').disabled=!data.fields['pose_derived_person_metrics.pose_label'];
    $('#region-review').href='/search/review/body_crop_candidate_search.html?'+new URLSearchParams({profile,limit:25,candidate_limit:100,region_type:sel.value});
    for(const mode of Object.values(data.modes)) box.append(element('p',mode.title+' · '+mode.status+' · '+mode.sample_covered+' of first '+mode.sample_files+' file IDs'));
    box.append(element('p','Searchable scalar fields ('+Object.keys(data.fields).length+')'),element('small',Object.keys(data.fields).join(', ')));
    box.append(element('p','Tables observed'),element('small',data.tables.join(', ')));
    box.append(element('p',[
      data.uuid_ready?'Verified UUID lookup available':'Verified UUID mapping unavailable for this schema',
      data.fields.country?'Person country of origin available':'Person country of origin needs a sourced SQLite field',
      data.fields['file_captions.caption_text']?'Stored captions available':'Linked photo captions unavailable',
      'Other listed tables need a file-linked search adapter before their fields can be filtered.'
    ].join(' · ')));
    const link=safeLink('Full search capability inventory','/search/capabilities?profile='+profile);box.append(link);
  }
  async function loadFields() {
    const data = await catalog();
    const fields = [...new Set([...Object.keys(data.fields), 'country'])].sort();
    $('#search-fields').replaceChildren(...fields.map(value => element('option', value)));
    savedList();
  }
  function newSearch() {state.offset=0;state.scroll=0;persist();load(true);}
  function changed() {version++;lastResult=null;renderActiveFilters();}
  function clearRef() {
    version++;external=null;pasted=null;computed=null;facePick=null;indexedMulti=false;
    delete spec.anchor;referenceLabel='';
    if(previewURL) URL.revokeObjectURL(previewURL);previewURL=null;
    $('#reference-thumb').hidden=true;$('#reference-thumb').removeAttribute('src');$('#ref-file').value='';
    $('#face-choices').replaceChildren();$('#ref-label').textContent='';$('#ref-choices').replaceChildren();
  }
  function preview(src,label) {
    referenceLabel=label;$('#ref-label').textContent=label;
    const img=$('#reference-thumb');img.src=src;img.hidden=false;
  }
  async function chooseIndexed(id, detail) {
    clearRef();spec.anchor=id;const stamp=version;
    const row=detail || await api('files/'+id);
    if(stamp!==version)return;
    preview(media(id,256),row.filename+' · #'+id);
    indexedMulti=(row.face_count||0)>1;
    if(indexedMulti) $('#ref-label').append(button('Choose detected face',()=>analyze('',undefined,true)));
    if(spec.mode==='catalog') setMode('dino');
    openDropdown('mode-panel');renderActiveFilters();
  }
  function chooseFile(file) {
    if(!file)return;
    if(file.size>12*1024*1024 || !file.type.startsWith('image/'))throw Error('Choose an image up to 12 MiB.');
    clearRef();external=file;previewURL=URL.createObjectURL(file);preview(previewURL,file.name+' · temporary');
    if(spec.mode==='catalog')setMode('dino');
    openDropdown('mode-panel');renderActiveFilters();
  }
  function setMode(mode) {
    const limits=read('limits',{})[mode]||{result_limit:48,candidates:500,min_score:null};
    Object.assign(spec,limits);spec.mode=mode;sync();computed=null;pasted=null;facePick=null;$('#face-choices').replaceChildren();
    changed();
  }
  function performanceNote(result) {
    const option=[...$('#gpu-device').options].find(o=>o.value===result.actual_device);
    lastInference='Last inference used '+(option?.textContent||result.actual_device)+' · model load '+result.load_ms+' ms · embedding '+result.embedding_ms+' ms'+(result.fallback_reason?' · '+result.fallback_reason:'');
    $('#device-status').textContent='Preferred: '+($('#gpu-device').selectedOptions[0]?.textContent||prefs.device)+' · '+lastInference;
  }
  async function wire(route,query,body,signal,raw=false) {
    let response;
    try {response=await fetch('/studio/search/'+route+'?'+new URLSearchParams({...query,profile}),{
      method:'POST',headers:raw?{}:{'Content-Type':'application/json'},body:raw?body:JSON.stringify(body),signal});}
    catch(error){if(error.name==='AbortError')throw error;throw Error('Cannot reach the local Studio service. Check the launcher window and retry.');}
    let data;try{data=await response.json();}catch{throw Error(`Studio returned an unreadable response (HTTP ${response.status}). Check the launcher window.`);}
    if(!response.ok){const detail=Array.isArray(data.detail)?data.detail.map(item=>[...(item.loc||[]).filter(x=>x!=='body'),item.msg].filter(Boolean).join(': ')).join('; '):data.detail;throw Error(typeof detail==='string'&&detail?detail:`Search failed (HTTP ${response.status}).`);}
    return data.data;
  }
  async function analyze(description,signal,force=false) {
    const stamp=version, key=[spec.mode,description,facePick,prefs.device,force].join('|');
    if(computed?.key===key)return computed.packet;
    const args={mode:spec.mode,preferred:prefs.device,fallback:prefs.fallback,warm:prefs.warm,description};
    if(facePick!==null)args.face_index=facePick;
    if(!external && spec.anchor)args.file_id=spec.anchor;
    notice('Loading model and analyzing reference…');
    const timer=setInterval(async()=>{try{const p=await api('search/progress',{},signal);if(stamp===version&&p.stage!=='Idle')notice(p.stage+'…');}catch{}},1000);
    let result;
    try{result=await wire('analyze',args,external||null,signal,true);}finally{clearInterval(timer);}
    if(stamp!==version)throw new DOMException('Reference changed','AbortError');
    performanceNote(result);
    const choices=$('#face-choices');choices.replaceChildren();
    if(result.status==='choose face'){
      openDropdown('mode-panel');
      const canvas=element('div',undefined,'face-picker'),image=element('img');
      image.src=external?previewURL:media(spec.anchor,512);image.alt='Detected faces in the reference';canvas.append(image);choices.append(canvas);
      result.faces.forEach(([x1,y1,x2,y2],i)=>{
        const b=button(String(i+1),()=>{facePick=i;computed=null;version++;dismissDropdown();newSearch();});
        b.setAttribute('aria-label','Use face '+(i+1));b.style.left=(100*x1/result.width)+'%';b.style.top=(100*y1/result.height)+'%';
        b.style.width=(100*(x2-x1)/result.width)+'%';b.style.height=(100*(y2-y1)/result.height)+'%';canvas.append(b);
      });
      throw Error('Choose a numbered face in Search by.');
    }
    if(!result.packet)throw Error(result.status);
    computed={key,packet:result.packet};return result.packet;
  }
  async function run(params,signal) {
    const body=structuredClone(spec);
    params={...params};
    // Treat an alias and its canonical spelling as one predicate. A separate
    // layer preserves the meaning of an independent Any group in Filters.
    const aliases=read('aliases',{});
    for(const key of ['include','exclude','person']){
      const values=(params[key]||'').split(',').map(t=>t.trim()).filter(Boolean);
      const field=key==='person'?'person':'tag';
      if(!values.some(v=>Object.entries(aliases).some(([k,alt])=>k.startsWith(field+'|')&&(k===field+'|'+v.toLowerCase()||alt.toLowerCase()===v.toLowerCase()))))continue;
      const group=key==='exclude'?'exclude':key==='include'&&params.tag_mode==='any'?'any':'all';
      const layer={rules:values.map(v=>rule(field,'is',v,group))};expandAliases(layer);body.parents.push(layer);params[key]='';
    }
    expandAliases(body);
    if(body.mode!=='catalog') {
      const description=body.mode==='siglip' && !external && !body.anchor && !pasted ? params.q||'' : '';
      if(description)params={...params,q:''};
      body.packet=pasted || (external || description || facePick!==null ? await analyze(description,signal) : null);
      if(!body.packet&&!body.anchor)throw Error('Select a reference or enter a SigLIP description.');
      notice('Searching catalog…');
    }
    const result=await wire('query',params,body,signal);
    if(signal?.aborted)throw new DOMException('Search changed','AbortError');
    lastResult=result;lastRequest={body,params:{...params}};
    if(result.coverage)notice(result.coverage+' · '+result.scanned+' vectors · '+result.below+' below cutoff · '+result.invalid+' invalid · '+result.catalog_ms+' ms · CPU cosine ranking');
    return result;
  }
  function chip(holder,label,remove) {
    const b=button(label+' ×',()=>{remove();changed();newSearch();});b.className='filter-chip';b.title='Remove '+label;holder.append(b);
  }
  function chips(holder) {
    for(const branch of spec.branches)chip(holder,(branch.exclude?'Exclude ':'')+branch.root+'/'+branch.path+(branch.recursive?'/**':'/*'),()=>spec.branches.splice(spec.branches.indexOf(branch),1));
    for(const r of spec.rules){
      const edit=button([r.group,r.field,r.op,r.value].filter(Boolean).join(' '),async()=>{
        $('#rule-field').value=r.field;$('#rule-op').value=r.op;$('#rule-value').value=r.value;$('#rule-group').value=r.group;
        editing=r;openDropdown('filter-fields');$('#rule-value').focus();$('#add-rule').textContent='Update filter';
      });
      const group=element('span',undefined,'rule-chip');
      edit.className='filter-chip';edit.title='Edit filter';group.append(edit);
      const remove=button('×',()=>{spec.rules.splice(spec.rules.indexOf(r),1);changed();newSearch();});
      remove.className='filter-chip';remove.setAttribute('aria-label','Remove '+r.field+' rule');group.append(remove);holder.append(group);
    }
    if(spec.mode!=='catalog')chip(holder,modes[spec.mode],()=>setMode('catalog'));
    if(spec.anchor||external||pasted)chip(holder,referenceLabel||'Embedding reference',clearRef);
    if(history.length)chip(holder,'Within previous results',back);
    $('#back-results').hidden=!history.length;
  }
  async function tree() {
    const box=$('#branch-tree');box.replaceChildren();
    for(const root of (caps?.roots||[]).filter(r=>r.available))node(box,root.root_id,'',root.name);
  }
  function node(parent,root,path,label) {
    const d=element('details'),s=element('summary',label),children=element('div');
    d.append(s);parent.append(d);const controls=element('div',undefined,'tree-actions');d.append(controls,children);
    for(const exclude of [false,true])controls.append(button(exclude?'Exclude':'Include',()=>{
      const branch={root,path,exclude,recursive:$('#branch-recursive').checked};
      spec.branches=spec.branches.filter(b=>b.root!==root||b.path!==path||b.exclude!==exclude);
      spec.branches.push(branch);changed();newSearch();
    }));
    let loaded=false;
    async function page(offset) {
      const res=await api('search/folders',{root,path,offset});
      res.items.forEach(name=>node(children,root,path?path+'/'+name:name,name+(res.counts?' · '+res.counts[name]+' in branch':'')));
      if(res.has_more){const more=button('More folders',async()=>{await page(offset+100);more.remove();});children.append(more);}
    }
    d.ontoggle=async()=>{if(d.open&&!loaded){loaded=true;try{await page(0);}catch(e){loaded=false;notice(e.message,true);}}};
  }
  function countryOptions(input) {
    const key=input.toLowerCase(),alts=countryAliases[key]||[];
    return [...countries].filter(([code,name])=>alts.includes(code)||code.toLowerCase()===key||name.toLowerCase().includes(key)).slice(0,12);
  }
  async function suggest() {
    const id=++suggestId,field=$('#rule-field').value,original=$('#rule-value').value.trim();
    const list=$('#vocabulary'),box=$('#spelling-review');list.replaceChildren();box.replaceChildren();
    if(!original)return;
    if(field==='country') {
      for(const [code,name] of countryOptions(original)){
        const o=element('option',name);o.value=code;list.append(o);
        box.append(button(name+' ('+code+')',()=>{$('#rule-value').value=code;}));
      }
      return;
    }
    if(!['tag','person'].includes(field))return;
    const rows=await api('search/suggestions',{field,term:original});if(id!==suggestId)return;
    for(const row of rows){
      const o=element('option');o.value=row.value;list.append(o);
      if(row.value.toLowerCase()!==original.toLowerCase())box.append(button('Approve alias · '+original+' ('+row.original_count+') → '+row.value+' ('+row.count+' catalog records)',()=>{
        const aliases=read('aliases',{});aliases[field+'|'+original.toLowerCase()]=row.value;save('aliases',aliases);
        notice('Search alias approved in this browser. Both spellings will be included.');
      }));
    }
  }
  function rule(field,op,value,group='all'){
    if(field==='country'){
      value=value.toUpperCase();
      if(!countries.has(value))throw Error('Choose a country code. Review matching countries in Spelling review.');
    }
    if(!value&&!['missing','present'].includes(op))throw Error('Enter a filter value.');
    return {field,op,value,group};
  }
  let editing=null;
  function interpret(){
    const natural=$('#q').value.trim().match(/^(?:photos? (?:tagged|with tag)\s+(.+)|photos? of\s+(.+))$/i);
    if(natural){spec.rules.push(rule(natural[1]?'tag':'person','is',(natural[1]||natural[2]).trim()));$('#q').value='';return;}
    const pattern=/(?:^|\s)(-?)([a-zA-Z_][\w.]*)(:|>=|<=|=)(?:"([^"]+)"|([^\s]+))/g;
    const added=[];
    const rest=$('#q').value.replace(pattern,(whole,minus,key,operator,quoted,plain)=>{
      const field=({id:'file_id',name:'person',alias:'person',tags:'tag',type:'extension'})[key]||key;
      if(!inventory?.fields[field] && field!=='country')return whole;
      const val=quoted||plain;added.push(rule(field,val==='missing'?'missing':val==='present'?'present':({'>=':'min','<=':'max'})[operator]||'is',val,minus?'exclude':'all'));return ' ';
    }).trim();
    spec.rules.push(...added);$('#q').value=rest;
  }
  function expandAliases(body) {
    const aliases=read('aliases',{});
    for(const r of body.rules){
      if(!['tag','person'].includes(r.field)||r.op!=='is')continue;
      const entries=Object.entries(aliases).filter(([k,v])=>k.startsWith(r.field+'|')&&(k===r.field+'|'+r.value.toLowerCase()||v.toLowerCase()===r.value.toLowerCase()));
      const canonical=entries[0]?.[1];if(!canonical)continue;
      r.alternatives=[...new Set([canonical,...Object.entries(aliases).filter(([k,v])=>k.startsWith(r.field+'|')&&v===canonical).map(([k])=>k.split('|')[1])])].slice(0,20);
    }
  }
  function capture(){return {spec:structuredClone(spec),filters:{...state.filters},personId:state.personId,sameNameAs:state.sameNameAs,personName:state.personName,
    direction:state.direction,ref:referenceLabel,packet:pasted||((external||facePick!==null)?computed?.packet:null),description:$('#q').value};}
  function restore(s){
    clearRef();spec=structuredClone(s.spec);state.filters={...s.filters};state.personId=s.personId;state.sameNameAs=s.sameNameAs;state.personName=s.personName;
    state.direction=s.direction||'asc';referenceLabel=s.ref||'';pasted=s.packet||null;
    $('#filters').reset();restoreForm();sync();
    if(spec.anchor)preview(media(spec.anchor,256),referenceLabel);else $('#ref-label').textContent=referenceLabel;
    changed();
  }
  function back(){const prior=history.pop();if(prior)restore(prior);}
  function sync(){
    $('#search-mode').value=spec.mode;$('#search-by').textContent=spec.mode==='catalog'?'Search by':'Search by · '+modes[spec.mode];
    $('#sort').closest('label').hidden=spec.mode!=='catalog';$('#direction').hidden=spec.mode!=='catalog';
    $('#rank-limit').value=spec.result_limit;$('#scan-limit').value=spec.candidates;$('#min-score').value=spec.min_score??'';$('#stacks').checked=spec.duplicates;
  }
  function refine(){
    if(!lastResult||!lastRequest)throw Error('Run a search first.');
    if(history.length>=8)throw Error('Up to eight levels of refinement are supported.');
    const prior=capture(),{body,params}=lastRequest;history.push(prior);
    const parents=[...body.parents];
    if(body.mode==='catalog'){
      const layer={rules:body.rules,branches:body.branches,within:body.within||null};
      for(const key of ['q','root','folder','person','person_id','assignment','extension','tag_mode','same_name_as'])if(params[key])layer[key]=params[key];
      for(const key of ['include','exclude'])layer[key]=(params[key]||'').split(',').map(v=>v.trim().toLowerCase()).filter(Boolean);
      parents.push(layer);
    }
    const within=lastResult.ranked_ids;
    clearRef();spec=fresh();spec.parents=parents;if(within)spec.within=within;
    state.personId=null;state.sameNameAs=null;state.filters={};$('#filters').reset();restoreForm();sync();changed();newSearch();
  }
  function savedList(){const s=$('#saved-searches');s.replaceChildren();for(const name of Object.keys(read('live',{})))s.append(element('option',name));}
  function bind(id,action){$('#'+id).onclick=e=>{e.preventDefault();Promise.resolve().then(action).catch(exc=>notice(exc.message,true));};}
  async function refreshDevices(){
    const rows=await api('search/devices'),s=$('#gpu-device');s.replaceChildren();
    const choices=[['auto','Auto'],['cpu','CPU'],...rows.map(r=>[r.id,r.name+' · '+Math.round(r.mib/1024)+' GB'])];
    if(!choices.some(([id])=>id===prefs.device))choices.push([prefs.device,'Preferred GPU unavailable']);
    for(const [id,name] of choices){const o=element('option',name);o.value=id;s.append(o);}s.value=prefs.device;
    $('#device-status').textContent='Preferred: '+s.selectedOptions[0].textContent+(choices.at(-1)[1]==='Preferred GPU unavailable'&&!prefs.fallback?' · GPU inference blocked until fallback is enabled or another device is selected.':'')+(lastInference?' · '+lastInference:'');
  }
  function cards(rows){
    if(!spec.duplicates)return rows.map(renderPhoto);
    const groups=new Map(rows.map(r=>[r.file_id,new Set([r.file_id])]));
    const hashes=new Map();
    function join(a,b){if(!groups.has(b))return;const set=groups.get(a);for(const id of groups.get(b)){set.add(id);groups.set(id,set);}}
    for(const r of rows){
      if(r.exact_hash){if(hashes.has(r.exact_hash))join(r.file_id,hashes.get(r.exact_hash));hashes.set(r.exact_hash,r.file_id);}
      for(const [id] of r.variant_candidates||[])join(r.file_id,id);
    }
    const seen=new Set(),out=[];
    for(const r of rows){
      const group=groups.get(r.file_id);if(seen.has(group))continue;seen.add(group);
      if(group.size===1){out.push(renderPhoto(r));continue;}
      const members=rows.filter(row=>group.has(row.file_id));
      const exact=members.every(m=>m.exact_hash&&m.exact_hash===r.exact_hash);
      const d=element('details',undefined,'photo-card related-stack');
      d.append(element('summary',(exact?'Exact file matches':'Possible variants')+' · '+group.size));
      const image=element('img');image.src=media(r.file_id,256);image.alt='Representative photo';$('summary',d).prepend(image);
      for(const member of members){
        const card=renderPhoto(member),info=$('.extra-fields',card);
        const siblings=members.filter(m=>m!==member&&m.exact_hash&&m.exact_hash===member.exact_hash);
        if(siblings.length)info.append(element('p','Same stored SHA-256 as '+siblings.map(m=>'#'+m.file_id).join(', '),'compact-field'));
        for(const m of members)for(const [other,tier] of m.variant_candidates||[]){
          if(m.file_id===member.file_id||other===member.file_id)info.append(element('p','Candidate · '+tier+' · #'+(other===member.file_id?m.file_id:other),'compact-field'));
        }
        d.append(card);
      }out.push(d);
    }return out;
  }
  function init(){
    const panel = $('#search-dropdown');
    new ResizeObserver(([entry]) => {
      panel.style.setProperty('--gallery-height', Math.max(0, entry.contentRect.height - 6) + 'px');
    }).observe($('#gallery-scroll'));
    bind('filter-toggle', () => {
      if (dismissDropdown()) return;
      openDropdown();
    });
    function onGroupOpen(id, loadGroup) {
      const group = $(id).closest('details');
      group.addEventListener('toggle', () => {
        if (group.open && !panel.hidden) loadGroup().catch(error => notice(error.message, true));
      });
    }
    onGroupOpen('#filter-fields', loadFields);
    onGroupOpen('#mode-panel', loadModes);
    onGroupOpen('#folder-panel', tree);
    document.addEventListener('click', event => {
      if (!panel.hidden && !panel.contains(event.target) && !$('#filter-toggle').contains(event.target)) {
        dismissDropdown(document.activeElement === document.body);
      }
    }, true);
    const display=new Intl.DisplayNames(['en'],{type:'region'});countryCodes.forEach(code=>countries.set(code,display.of(code)));
    Object.assign(prefs,read('gpu',{}));$('#gpu-fallback').checked=prefs.fallback;$('#gpu-warm').checked=prefs.warm;
    $('#gpu-settings').ontoggle=()=>{if($('#gpu-settings').open)refreshDevices().catch(e=>notice(e.message,true));};
    for(const id of ['gpu-device','gpu-fallback','gpu-warm'])$('#'+id).onchange=()=>{
      prefs.device=$('#gpu-device').value;prefs.fallback=$('#gpu-fallback').checked;prefs.warm=$('#gpu-warm').checked;
      computed=null;save('gpu',prefs);refreshDevices().catch(e=>notice(e.message,true));
    };
    bind('release-model',async()=>{await wire('release',{},{});computed=null;$('#device-status').textContent='Search models released.';});
    bind('browse-region',()=>{setMode('catalog');spec.rules.push(rule('pose_derived_regions.region_type','is',$('#region-type').value));dismissDropdown();newSearch();});
    bind('browse-pose',()=>{setMode('catalog');spec.rules.push(rule('pose_derived_person_metrics.pose_label','is',$('#pose-label').value));dismissDropdown();newSearch();});
    $('#region-type').onchange=e=>{$('#region-review').href='/search/review/body_crop_candidate_search.html?'+new URLSearchParams({profile,limit:25,candidate_limit:100,region_type:e.target.value});};
    $('#search-mode').onchange=e=>setMode(e.target.value);
    for(const [id,key] of [['rank-limit','result_limit'],['scan-limit','candidates'],['min-score','min_score']])$('#'+id).onchange=e=>{
      spec[key]=e.target.value===''?null:Number(e.target.value);
      const all=read('limits',{});all[spec.mode]={result_limit:spec.result_limit,candidates:spec.candidates,min_score:spec.min_score};save('limits',all);changed();
    };
    bind('resolve-ref',async()=>{const choices=await api('search/reference',{value:$('#ref-lookup').value.trim()});
      if(choices.length===1)return chooseIndexed(choices[0].file_id);
      const box=$('#ref-choices');box.replaceChildren(element('p',choices.length?'Choose a file (first 51 matches)':'No reference found'));
      for(const r of choices)box.append(button('#'+r.file_id+' · '+r.relative_path,()=>chooseIndexed(r.file_id)));});
    $('#ref-file').onchange=e=>{try{chooseFile(e.target.files[0]);}catch(err){notice(err.message,true);}};
    bind('clear-ref',()=>{clearRef();changed();});
    bind('copy-vector',async()=>{
      const packet=pasted||computed?.packet||(spec.anchor?await api('search/embedding',{file_id:spec.anchor,mode:spec.mode}):null);
      if(!packet)throw Error('Select a stored reference or analyze an outside image first.');
      await navigator.clipboard.writeText(JSON.stringify(packet));notice('Copied embedding and model contract.');
    });
    bind('paste-vector',async()=>{const packet=JSON.parse(await navigator.clipboard.readText()),data=await catalog();
      if(packet.contract!==data.modes[spec.mode]?.contract||!Array.isArray(packet.vector)||packet.vector.length!==({dino:1024,crop:1024,face:512,siglip:1152})[spec.mode]||!packet.vector.every(Number.isFinite))throw Error('Incompatible model, dimensions or preprocessing.');
      clearRef();pasted=packet;referenceLabel='Pasted embedding';$('#ref-label').textContent=referenceLabel;changed();});
    const bar=$('#filters');
    bar.ondragover=e=>{e.preventDefault();bar.classList.add('drag-reference');e.dataTransfer.dropEffect='copy';};
    bar.ondragleave=e=>{if(!bar.contains(e.relatedTarget))bar.classList.remove('drag-reference');};
    bar.ondrop=async e=>{e.preventDefault();bar.classList.remove('drag-reference');try{
      const fid=e.dataTransfer.getData('application/x-studio-'+profile);
      if(fid)await chooseIndexed(Number(fid));else chooseFile(e.dataTransfer.files[0]);
    }catch(err){notice(err.message,true);}};
    function nearBar(e){
      if(bar.hidden || !['Files','application/x-studio-'+profile].some(t=>e.dataTransfer.types.includes(t)))return false;
      const b=bar.getBoundingClientRect();
      return e.clientX>=b.left-16 && e.clientX<=b.right+16 && e.clientY>=b.top-24 && e.clientY<=b.bottom+24;
    }
    document.addEventListener('dragover',e=>{if(!bar.contains(e.target)){const near=nearBar(e);bar.classList.toggle('drag-reference',near);if(near)e.preventDefault();}});
    document.addEventListener('drop',e=>{if(!bar.contains(e.target)&&nearBar(e))bar.ondrop(e);});
    document.addEventListener('dragend',()=>bar.classList.remove('drag-reference'));
    bind('add-rule',()=>{
      const value=rule($('#rule-field').value,$('#rule-op').value,$('#rule-value').value,$('#rule-group').value);
      const index=spec.rules.indexOf(editing);
      if(index>=0)spec.rules[index]=value;else spec.rules.push(value);
      editing=null;$('#add-rule').textContent='Add filter';changed();newSearch();
    });
    let timer;$('#rule-value').oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>suggest().catch(e=>notice(e.message,true)),220);};
    for(const name of ['person','include','exclude']){
      const input=bar.elements.namedItem(name),list=element('datalist');list.id='suggest-'+name;bar.append(list);input.setAttribute('list',list.id);
      let debounce;
      input.oninput=()=>{clearTimeout(debounce);const text=input.value,parts=text.split(','),term=parts.pop().trim();list.replaceChildren();
        if(!term)return;
        debounce=setTimeout(async()=>{try{const rows=await api('search/suggestions',{field:name==='person'?'person':'tag',term});
          if(input.value===text)for(const row of rows){const o=element('option');o.value=[...parts,row.value].join(',');list.append(o);}
        }catch{}},250);
      };
    }
    $('#stacks').onchange=e=>{spec.duplicates=e.target.checked;newSearch();};
    bind('within-results',refine);bind('back-results',()=>{back();newSearch();});
    bind('save-live',()=>{const name=$('#search-name').value.trim();if(!name)throw Error('Enter a search name.');
      if((external||pasted)&&!computed&&!pasted)throw Error('Analyze the external reference before saving its search.');
      const all=read('live',{});Object.defineProperty(all,name,{enumerable:true,configurable:true,value:capture()});save('live',all);savedList();notice('Live search saved in this browser.');});
    bind('run-live',()=>{const s=read('live',{})[$('#saved-searches').value];if(!s)throw Error('Select a saved search.');history=[];restore(s);newSearch();});
    bind('export-uuids',()=>{const refs=[...selectedFiles.values()];if(!refs.length||refs.some(r=>!r.asset_id))throw Error('Select photos with verified UUIDs for a fixed dataset list.');
      downloadJson('dataset-selection.json',{schema:'studio.fixed_uuid_selection.v1',profile,asset_ids:refs.map(r=>r.asset_id)});});
    const hidden=read('hidden-inspector',[]);
    for(const title of ['People','Tags & attributes','Embedding metadata','File information','Stored identity evidence','Captions and notes','Search score']){
      const label=element('label',undefined,'inline-check'),check=element('input');check.type='checkbox';check.checked=!hidden.includes(title);
      check.onchange=()=>{const values=read('hidden-inspector',[]).filter(v=>v!==title);if(!check.checked)values.push(title);save('hidden-inspector',values);};
      label.append(check,element('span',title));$('#inspector-fields').append(label);
    }
  }
  return {init,run,cards,chips,expandAliases,interpret,catalog,chooseIndexed,dismissDropdown,inspectorVisible:title=>!read('hidden-inspector',[]).includes(title),
    submit:async()=>{await catalog();if(spec.mode==='catalog')interpret();dismissDropdown();},
    reset:()=>{clearRef();spec=fresh();history=[];editing=null;$('#add-rule').textContent='Add filter';sync();lastResult=null;},
    drag:(event,id)=>event.dataTransfer.setData('application/x-studio-'+profile,String(id)),
    moreFaces:()=>indexedMulti&&['face','crop'].includes(spec.mode)&&facePick===null,
    detect:async()=>{await analyze('',undefined,true);}
  };
})();
