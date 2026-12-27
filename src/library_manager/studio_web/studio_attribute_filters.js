'use strict';
const StudioAttributeFilters=(()=>{
  let definitions=[], ready=false, shown='', drafts={}, expanded=new Set(), seq=0;
  const categories={Demographics:['sex','race','ethnicity','country_of_origin'],
    'Physical characteristics':['height','build','complexion'],
    'Facial characteristics':['head_shape','eye_shape','nose_shape','lip_shape'],
    Hair:['natural_hair_color','natural_hair_texture']};
  const key=()=>state.view==='people'?'people':'gallery';
  const blank=()=>({simple:[],advanced:{type:'group',op:'and',children:[]},classifications:[]});
  const def=field=>definitions.find(d=>d.key===field);
  const node=field=>({type:'attribute',field,op:def(field)?.kind==='range'?'range':'exact',values:def(field)?.kind==='range'?['','']:[''],unit:def(field)?.units[0]||null});
  function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
  function button(text,fn){const e=el('button',text);e.type='button';e.onclick=fn;return e;}
  function label(text,input){input.setAttribute('aria-label',text);const l=el('label',text);l.append(input);return l;}
  function select(choices,value,fn){const s=el('select');for(const [v,t] of choices){const o=el('option',t);o.value=v;s.append(o);}s.value=value;s.onchange=()=>fn(s.value);return s;}
  function draft(){const k=key();if(!drafts[k])drafts[k]=structuredClone(state.attributeUI?.[k]||blank());return drafts[k];}
  function section(title){const d=el('details',undefined,'search-group attribute-filter-category');d.dataset.category=title;d.open=expanded.has(title);d.append(el('summary',title));d.ontoggle=()=>d.open?expanded.add(title):expanded.delete(title);return d;}
  function refresh(){
    const root=document.querySelector('#attribute-filter-groups'),active=document.activeElement;
    const category=active?.closest('details')?.dataset.category;
    const row=active?.closest('.attribute-condition'),index=row&&root?[...root.querySelectorAll('.attribute-condition')].indexOf(row):-1;
    const name=active?.getAttribute('aria-label'),text=active?.tagName==='BUTTON'?active.textContent:null;
    shown='';render();
    const scope=[...root?.querySelectorAll('details')||[]].find(d=>d.dataset.category===category)||root;
    const rows=[...root?.querySelectorAll('.attribute-condition')||[]],replacement=rows[Math.min(index,rows.length-1)];
    let focus=name&&replacement?[...replacement.querySelectorAll('[aria-label]')].find(e=>e.getAttribute('aria-label')===name):null;
    if(!focus&&text?.startsWith('Add '))focus=scope?.querySelector('.attribute-condition:last-of-type input');
    if(!focus&&text)focus=[...scope?.querySelectorAll('button')||[]].find(e=>e.textContent===text);
    (focus||scope?.querySelector('summary'))?.focus({preventScroll:true});
  }
  function operators(d){const numeric=['number','measurement','range'].includes(d.kind);return [
    ...(d.kind==='range'?[]:[['exact','Equals'],['any','ANY selected value'],['all','ALL selected values'],['exclude','EXCLUDE selected values']]),
    ...(numeric?[['min','At least'],['max','At most'],['range','Inclusive range']]:d.kind==='boolean'?[]:[['contains','Contains']]),
    ['missing','Missing information'],['unknown','Explicitly unknown']];}
  function summary(n){if(n.type==='group'){return (n.op==='not'?'Exclude ':'')+'('+n.children.map(summary).join(n.op==='or'?' OR ':' AND ')+')';}
    const words={exact:'equals',contains:'contains',any:'matches ANY of',all:'matches ALL of',exclude:'excludes',min:'at least',max:'at most',range:'between',missing:'is missing',unknown:'is unknown'};
    return `${def(n.field)?.label||n.field} ${words[n.op]||n.op}${n.values?.length?' '+n.values.join(n.op==='range'?' and ':', '):''}${n.unit?' '+n.unit:''}`;}
  function clean(n){if(n.type==='group'){
    const children=n.children.map(clean).filter(Boolean);if(!children.length)return null;
    if(n.op==='not'&&children.length!==1)throw Error('An exclusion group must contain exactly one condition or group. Put combined conditions inside an AND or OR subgroup.');
    return {type:'group',op:n.op,children};
  }
    const d=def(n.field);if(!d)throw Error('Choose an available attribute.');
    let values=['missing','unknown'].includes(n.op)?[]:n.values;
    if(values.some(v=>v===''||v===null))throw Error(`Enter a value for ${d.label}, or choose Missing or Unknown.`);
    if(['number','measurement','range'].includes(d.kind)){values=values.map(Number);if(values.some(v=>!Number.isFinite(v)))throw Error(`${d.label} requires numbers.`);}
    if(d.kind==='boolean')values=values.map(v=>v===true||v==='true');
    return {type:'attribute',field:n.field,op:n.op,values,unit:['missing','unknown'].includes(n.op)?null:n.unit};
  }
  function contract(){const d=draft(), children=[...d.simple,d.advanced].map(clean).filter(Boolean);
    return {version:'studio.attributes.v1',target:key(),person_match:'same_person',person:children.length===1?children[0]:children.length?{type:'group',op:'and',children}:null,classifications:[...d.classifications]};}
  function commit(){if(!ready)return;if(!document.querySelector('#filters').reportValidity())throw Error('Check the highlighted attribute controls.');const c=contract();state.attributeFilters??={};state.attributeUI??={};
    state.attributeFilters[key()]=c;state.attributeUI[key()]=structuredClone(draft());}
  function current(target=key()){const c=state.attributeFilters?.[target];return c&&(c.person||c.classifications?.length)?structuredClone(c):null;}
  function reset(target=key()){drafts[target]=blank();if(state.attributeFilters)delete state.attributeFilters[target];if(state.attributeUI)delete state.attributeUI[target];refresh();}
  function redrawSummary(){const box=document.querySelector('#attribute-summary');if(box){try{const c=contract();box.textContent=[c.person?summary(c.person):'',...c.classifications.map(c=>c.toUpperCase())].filter(Boolean).join(' · ')||'No attribute conditions.';}catch(e){box.textContent=e.message;}}}
  function input(value,oninput,type='text'){const i=el('input');i.type=type;i.value=value??'';i.oninput=()=>{oninput(i.value);redrawSummary();};return i;}
  function condition(n,remove,fields=definitions){
    const box=el('fieldset',undefined,'attribute-condition');box.append(el('legend','Person condition'));
    const existing=def(n.field);
    if(existing?.archived || existing?.enabled===false) box.append(el('p',existing.archived?'Archived attribute · saved conditions remain active.':'Disabled attribute · saved conditions remain active.'));
    const picker=el('input'), fieldOptions=el('datalist');fieldOptions.id='attribute-fields-'+(++seq);
    for(const field of fields){const option=el('option');option.value=field.label;fieldOptions.append(option);}
    picker.setAttribute('list',fieldOptions.id);picker.value=def(n.field)?.label||n.field;
    picker.oninput=()=>picker.setCustomValidity('');
    picker.onchange=()=>{const field=fields.find(d=>d.label.toLowerCase()===picker.value.toLowerCase()||d.key===picker.value);if(!field){picker.setCustomValidity('Choose a listed attribute.');return;}Object.assign(n,node(field.key));refresh();};
    box.append(fieldOptions);
    box.append(label('Attribute',picker));const d=def(n.field);if(!d){box.append(el('p','This definition is unavailable.'),button('Clear condition',()=>{remove();refresh();}));return box;}
    box.append(label('Match',select(operators(d),n.op,v=>{n.op=v;const count=v==='range'?2:1;n.values=['missing','unknown'].includes(v)?[]:(['any','all','exclude'].includes(v)?(n.values.length?n.values:['']):Array.from({length:count},(_,i)=>n.values[i]??''));refresh();})));
    if(!['missing','unknown'].includes(n.op)){
      const height=d.key==='height';
      if(d.units.length){box.append(label('Units',select(height?[['cm','Centimeters'],['in','Feet / inches']]:d.units.map(u=>[u,u]),n.unit,v=>{
        if(height){const factor=n.unit==='cm'?1/2.54:2.54;n.values=n.values.map(x=>x===''?'':Number((Number(x)*factor).toPrecision(14)));}
        n.unit=v;refresh();})));}
      const values=el('div',undefined,'attribute-values');
      n.values.forEach((v,index)=>{
        const line=el('div',undefined,'attribute-value-line');const title=n.op==='range'?(index?'Maximum':'Minimum'):'Value';
        if(height&&n.unit==='in'){
          const feet=input(v===''?'':Math.floor(Number(v)/12),()=>{},'number'), inches=input(v===''?'':Number((Number(v)%12).toPrecision(12)),()=>{},'number');feet.min=0;feet.step=1;inches.min=0;inches.max='11.999999';inches.step='any';
          const update=()=>{if(Number(inches.value)<0||Number(inches.value)>=12||!Number.isInteger(Number(feet.value))) {inches.setCustomValidity('Use whole feet and inches from 0 up to 12.');}else{inches.setCustomValidity('');n.values[index]=feet.value===''&&inches.value===''?'':Number(feet.value||0)*12+Number(inches.value||0);}redrawSummary();};feet.oninput=inches.oninput=update;
          line.append(label(title+' feet',feet),label(title+' inches',inches));
        }else if(d.kind==='boolean')line.append(label(title,select([['','Choose…'],['true','Yes'],['false','No']],String(v),value=>{n.values[index]=value;redrawSummary();})));
        else {
          const numeric=['number','measurement','range'].includes(d.kind),i=input(v,value=>n.values[index]=value,numeric?'number':'text');if(numeric)i.step='any';
          if(d.choices.length){const list=el('datalist');list.id='attribute-options-'+(++seq);for(const c of d.choices){const option=el('option');option.value=c;list.append(option);}i.setAttribute('list',list.id);line.append(list);}
          line.append(label(title,i));
        }
        if(['any','all','exclude'].includes(n.op)&&n.values.length>1)line.append(button('Remove value',()=>{n.values.splice(index,1);refresh();}));values.append(line);
      });box.append(values);
      if(['any','all','exclude'].includes(n.op))box.append(button('Add value',()=>{if(n.values.length>=32)return;n.values.push('');refresh();}));
    }
    box.append(button('Clear condition',()=>{remove();refresh();}));return box;
  }
  function advanced(n,depth=1){const box=el('fieldset',undefined,'attribute-group');box.append(el('legend','Condition group'));
    box.append(label('Group logic',select([['and','AND — all conditions'],['or','OR — any condition'],['not','EXCLUDE — one condition or group']],n.op,v=>{n.op=v;redrawSummary();})));
    n.children.forEach((child,index)=>{const wrap=el('div');if(child.type==='group'){wrap.append(advanced(child,depth+1),button('Remove group',()=>{n.children.splice(index,1);refresh();}));}else wrap.append(condition(child,()=>n.children.splice(index,1)));box.append(wrap);});
    box.append(button('Add condition',()=>{n.children.push(node(definitions[0].key));refresh();}));
    if(depth<4)box.append(button('Add group',()=>{n.children.push({type:'group',op:'and',children:[]});refresh();}));return box;
  }
  function render(){const root=document.querySelector('#attribute-filter-groups');if(!root)return;root.hidden=!ready||!['people','photos','tags'].includes(state.view);if(root.hidden)return;
    if(shown===key())return;shown=key();root.replaceChildren();const d=draft();
    root.append(el('p','Person conditions must match the same confirmed individual. Information is manually recorded.','attribute-help'));
    const assigned=new Set(Object.values(categories).flat());
    for(const [title,keys] of [...Object.entries(categories),['Additional attributes',definitions.filter(x=>!assigned.has(x.key)).map(x=>x.key)]]){
      const fields=definitions.filter(x=>keys.includes(x.key));if(!fields.length)continue;
      const s=section(title);d.simple.forEach((n,index)=>{if(keys.includes(n.field))s.append(condition(n,()=>d.simple.splice(index,1),fields));});
      s.append(button('Add '+title.toLowerCase()+' condition',()=>{d.simple.push(node(fields[0].key));expanded.add(title);refresh();}));root.append(s);
    }
    const classes=section('Image classification');for(const name of ['sfw','nsfw','unclassified']){const check=el('input');check.type='checkbox';check.checked=d.classifications.includes(name);check.onchange=()=>{d.classifications=check.checked?[...d.classifications,name]:d.classifications.filter(x=>x!==name);redrawSummary();};classes.append(label(name.toUpperCase(),check));}root.append(classes);
    const a=section('Advanced conditions');a.append(el('p','Group person conditions with AND, OR or exclusion. These combine with the category conditions using AND.'),advanced(d.advanced));root.append(a);
    const summaryBox=el('p',undefined,'attribute-summary');summaryBox.id='attribute-summary';summaryBox.setAttribute('aria-live','polite');root.append(summaryBox);
    const actions=el('div',undefined,'attribute-filter-actions');actions.append(button('Apply attribute filters',()=>{
      try{if(!document.querySelector('#filters').reportValidity())return;commit();collect();closeInspector();load();}catch(e){notice(e.message,true);}
    }),button('Reset attribute filters',()=>{reset();state.offset=0;persist();load();}));root.append(actions);redrawSummary();
  }
  function chips(holder){const c=current();if(!c)return;
    const applied=state.attributeUI?.[key()];
    const remove=fn=>{fn();drafts[key()]=structuredClone(applied);commit();state.offset=0;persist();refresh();load();};
    if(applied){applied.simple.forEach((n,index)=>holder.append(button(summary(n)+' ×',()=>remove(()=>applied.simple.splice(index,1)))));
      if(applied.advanced.children.length)holder.append(button('Advanced: '+summary(applied.advanced)+' ×',()=>remove(()=>applied.advanced.children=[])));
      for(const value of applied.classifications)holder.append(button(value.toUpperCase()+' ×',()=>remove(()=>applied.classifications=applied.classifications.filter(x=>x!==value))));
    }else holder.append(button('Person attribute conditions ×',()=>{reset();persist();load();}));
    for(const b of holder.querySelectorAll('button:not([class])'))b.className='filter-chip';
  }
  async function people(params,signal){const body=current('people');if(!body)return api('people',params,signal);
    const response=await fetch('/studio/search/attributes?'+new URLSearchParams({...params,profile,cards:true}),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...body,q:params.q,offset:params.offset,limit:params.limit}),signal});
    const data=await response.json();if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'Check attribute types, values, units and condition groups.');return data.data;
  }
  async function reloadDefinitions(){
    const updated=[];let offset=0,more=true;
    while(more){const result=await api('person-attributes/definitions',{offset,limit:100});updated.push(...result.items);offset+=result.items.length;more=result.has_more;if(more&&!result.items.length)throw Error('Unable to load attribute definitions.');if(offset>1000)throw Error('Too many attribute definitions.');}
    definitions=updated;ready=Boolean(definitions.length);shown='';render();
    return definitions;
  }
  async function init(){if(profile!=='fixture'&&profile!=='organization')return;
    const identity=section('People and identity');for(const name of ['person','assignment'])identity.append(document.querySelector('#filters').elements.namedItem(name).closest('label'));
    document.querySelector('#photo-filter-groups').prepend(identity);
    const root=document.createElement('div');root.id='attribute-filter-groups';root.hidden=true;document.querySelector('#search-dropdown').append(root);
    try{await reloadDefinitions();}catch(e){root.hidden=false;root.textContent='Person attribute filters unavailable: '+e.message;}}
  function restore(){drafts={};shown='';render();}
  return {init,render,commit,current,reset,chips,people,restore,reloadDefinitions};
})();
