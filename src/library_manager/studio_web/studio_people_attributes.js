'use strict';
const StudioPeopleAttributes = (() => {
  const groups = [
    ['Demographics',['sex','race','ethnicity','country_of_origin']],
    ['Physical characteristics',['height','build','complexion']],
    ['Facial characteristics',['head_shape','eye_shape','nose_shape','lip_shape']],
    ['Hair',['natural_hair_color','natural_hair_texture']]
  ];
  let profile, definitions=[], entries=new Map(), touched=new Set(), markDirty=()=>{}, generation=0;
  const el=id=>document.getElementById(id);
  const node=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;};
  async function request(route,method='GET',body) {
    const response=await fetch(`/studio/person-attributes${route}${route.includes('?')?'&':'?'}profile=${encodeURIComponent(profile)}`,{
      method,cache:'no-store',headers:body===undefined?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
    const data=await response.json();if(!response.ok||!data.ok)throw Error(typeof data.detail==='string'?data.detail:'Attributes are unavailable.');return data.data;
  }
  async function pages(route) {
    const items=[];let offset=0;
    do{const page=await request(`${route}${route.includes('?')?'&':'?'}limit=100&offset=${offset}`);items.push(...page.items);offset+=page.items.length;if(!page.has_more)break;if(!page.items.length||offset>=1000)throw Error('Too many attributes to load safely.');}while(true);
    return items;
  }
  function format(n){return String(Number(Number(n).toPrecision(14)));}
  function addOption(select,value,label){const o=node('option',label);o.value=value;select.append(o);}
  function watch(key,control){for(const event of ['input','change'])control.addEventListener(event,()=>{touched.add(key);markDirty();});}
  function labelFor(text,control){const label=node('label',text);label.append(control);return label;}
  function suggestions(def,wrapper) {
    let values=def.choices||[];
    if(def.key==='country_of_origin' && !values.length && typeof countryCodes!=='undefined'){
      const names=new Intl.DisplayNames(['en'],{type:'region'});values=countryCodes.map(code=>names.of(code)).filter(Boolean).sort();
    }
    if(!values.length)return null;
    const list=node('datalist');list.id='attribute-suggestions-'+def.key;
    for(const value of values){const option=node('option');option.value=value;list.append(option);}wrapper.append(list);return list.id;
  }
  function numericInput(name,value='') {const input=node('input');input.type='number';input.step='any';input.value=value??'';input.setAttribute('aria-label',name);return input;}
  function build(def,stored) {
    const key=def.key, box=node('div');box.className='attribute-entry';box.dataset.attribute=key;
    const heading=node('h4',def.label);box.append(heading);
    const state=node('select');state.setAttribute('aria-label',`${def.label} status`);
    addOption(state,'missing','Not set');addOption(state,'unknown','Unknown');addOption(state,'known','Entered');state.value=stored?.state||'missing';
    box.append(labelFor('Status',state));
    if(stored?.source==='reviewed') {const note=node('small','Previously reviewed; changes are saved as manual.');box.append(note);}
    const fields=node('div');fields.className='attribute-fields';box.append(fields);const entry={def,state,fields};
    function sync(){const enabled=state.value==='known';fields.hidden=!enabled;for(const control of fields.querySelectorAll('input,select,textarea,button'))control.disabled=!enabled;}
    watch(key,state);state.addEventListener('change',sync);
    if(key==='height'){
      const view=node('select');view.setAttribute('aria-label','Height units');addOption(view,'cm','Centimeters');addOption(view,'ftin','Feet and inches');
      const cm=numericInput('Height centimeters'),feet=numericInput('Height feet'),inches=numericInput('Height inches');feet.step='1';feet.min='0';inches.min='0';inches.max='11.9999999999';
      const cmBox=labelFor('Centimeters',cm),ftBox=labelFor('Feet',feet),inBox=labelFor('Inches',inches),message=node('small');message.className='height-message';
      fields.append(labelFor('Units',view),cmBox,ftBox,inBox,message);
      let lastView=stored?.unit==='in'||stored?.unit==='ft'?'ftin':'cm';view.value=lastView;
      function visible(){cmBox.hidden=view.value!=='cm';ftBox.hidden=inBox.hidden=view.value!=='ftin';}
      function currentCm(which){
        if(which==='cm')return cm.value===''?null:Number(cm.value);
        if(feet.value===''&&inches.value==='')return null;
        const f=feet.value===''?0:Number(feet.value),i=inches.value===''?0:Number(inches.value);
        if(!Number.isFinite(f)||!Number.isFinite(i)||!Number.isInteger(f)||f<0||i<0||i>=12)throw Error('Use whole feet and inches from 0 to less than 12.');
        return (f*12+i)*2.54;
      }
      function showCm(value){if(value===null){cm.value=feet.value=inches.value='';return;}cm.value=format(value);const total=value/2.54,f=Math.floor(total/12+1e-12);feet.value=String(f);inches.value=format(Math.max(0,total-f*12));}
      if(stored?.state==='known')showCm(stored.normalized);visible();
      for(const input of [cm,feet,inches])watch(key,input);
      view.onchange=()=>{try{const value=currentCm(lastView);if(value!==null&&(!Number.isFinite(value)||value<=0||value>1000))throw Error('Enter a positive height no greater than 1000 cm before converting.');showCm(value);lastView=view.value;visible();message.textContent='';}catch(error){view.value=lastView;message.textContent=error.message;}};
      entry.read=()=>{const value=currentCm(view.value);if(value===null||!Number.isFinite(value)||value<=0||value>1000)throw Error('Enter a positive height no greater than 1000 cm.');return view.value==='cm'?{value:Number(cm.value),unit:'cm'}:{value:(Number(feet.value||0)*12+Number(inches.value||0)),unit:'in'};};
    } else if(def.kind==='multi') {
      const rows=node('div'),add=node('button','Add value');add.type='button';add.setAttribute('aria-label',`Add ${def.label} value`);fields.append(rows,add);const list=suggestions(def,fields);
      function addRow(value=''){
        const row=node('div');row.className='attribute-value-row';const input=node(value.includes('\n')||value.includes('\r')?'textarea':'input');if(input.tagName==='INPUT')input.type='text';else input.rows=2;input.maxLength=500;input.value=value;input._originalAttributeValue=value;input._attributeEdited=false;input.addEventListener('input',()=>{input._attributeEdited=true;});input.setAttribute('aria-label',`${def.label} value`);if(list&&input.tagName==='INPUT')input.setAttribute('list',list);
        const remove=node('button','Remove');remove.type='button';remove.setAttribute('aria-label',`Remove ${def.label} value`);remove.onclick=()=>{row.remove();touched.add(key);markDirty();};watch(key,input);row.append(input,remove);rows.append(row);sync();
      }
      for(const value of stored?.state==='known'?stored.value:[])addRow(value);
      if(!rows.childNodes.length)addRow();
      add.onclick=()=>{addRow();touched.add(key);markDirty();rows.lastChild.querySelector('input').focus();};
      entry.read=()=>{const values=[...rows.querySelectorAll('input,textarea')].map(x=>x._attributeEdited?x.value:x._originalAttributeValue).filter(x=>x.trim());if(!values.length)throw Error(`Enter at least one ${def.label} value.`);return {value:values,unit:null};};
    } else if(def.kind==='single') {
      const choice=node('select');choice.setAttribute('aria-label',def.label+' value');addOption(choice,'','Choose a value');for(const value of def.choices||[])addOption(choice,value,value);if(stored?.state==='known'&&![...choice.options].some(option=>option.value===stored.value))addOption(choice,stored.value,stored.value+' (saved)');choice.value=stored?.value??'';fields.append(labelFor('Value',choice));watch(key,choice);entry.read=()=>{if(!choice.value)throw Error(`Choose a ${def.label} value.`);return {value:choice.value,unit:null};};
    } else if(def.kind==='boolean') {
      const choice=node('select');choice.setAttribute('aria-label',def.label+' value');addOption(choice,'','Choose');addOption(choice,'true','Yes');addOption(choice,'false','No');if(stored?.state==='known')choice.value=String(stored.value);fields.append(labelFor('Value',choice));watch(key,choice);entry.read=()=>{if(!choice.value)throw Error(`Choose a ${def.label} value.`);return {value:choice.value==='true',unit:null};};
    } else {
      const isRange=def.kind==='range',numeric=['number','range','measurement'].includes(def.kind);
      const textValue=!numeric&&typeof stored?.value==='string'?stored.value:'';
      const a=numeric?numericInput(`${def.label} ${isRange?'minimum':'value'}`,isRange?stored?.value?.min:stored?.value):node(/[\r\n]/.test(textValue)?'textarea':'input');if(!numeric){if(a.tagName==='INPUT')a.type='text';else a.rows=2;a.maxLength=500;a.value=textValue;a._originalAttributeValue=textValue;a._attributeEdited=false;a.addEventListener('input',()=>{a._attributeEdited=true;});a.setAttribute('aria-label',def.label+' value');}
      fields.append(labelFor(isRange?'Minimum':'Value',a));watch(key,a);let b=null;
      if(isRange){b=numericInput(`${def.label} maximum`,stored?.value?.max);fields.append(labelFor('Maximum',b));watch(key,b);}
      let unit=null;if(def.units?.length){unit=node('select');unit.setAttribute('aria-label',def.label+' units');for(const value of def.units)addOption(unit,value,value);unit.value=stored?.unit||def.units[0];fields.append(labelFor('Units',unit));watch(key,unit);}
      entry.read=()=>{if(!a.value.trim()||(b&&!b.value.trim()))throw Error(`Enter a ${def.label} value.`);let value=numeric?Number(a.value):(a._attributeEdited?a.value:a._originalAttributeValue);if(numeric&&!Number.isFinite(value))throw Error(`Enter a valid ${def.label} number.`);if(b){const max=Number(b.value);if(!Number.isFinite(max)||value>max)throw Error(`Check the ${def.label} range.`);value={min:value,max};}return {value,unit:unit?unit.value:null};};
    }
    sync();
    if (def.archived || def.enabled === false) {
      state.disabled=true;
      for (const control of fields.querySelectorAll('input,select,textarea,button')) control.disabled=true;
      box.append(node('small',def.archived?'Archived attribute. Existing values are retained.':'Disabled attribute. Existing values are retained.'));
    }
    entries.set(key,entry);return box;
  }
  async function load(currentProfile,uuid,onChange) {
    const token=++generation;profile=currentProfile;markDirty=onChange;entries=new Map();touched=new Set();const container=el('people-attributes');container.replaceChildren(node('p','Loading attributes…'));
    try{
      const [defs,values]=await Promise.all([pages('/definitions'),uuid?pages('/people/'+encodeURIComponent(uuid)):Promise.resolve([])]);if(token!==generation)return;
      definitions=defs;const byKey=new Map(values.map(value=>[value.key,value]));container.replaceChildren();
      const known=new Set(groups.flatMap(group=>group[1]));const sections=[...groups,['Other attributes',defs.filter(d=>!known.has(d.key)).map(d=>d.key)]];
      for(const [title,keys] of sections){const selected=keys.map(key=>defs.find(d=>d.key===key)).filter(Boolean);if(!selected.length)continue;const details=node('details');details.className='attribute-category';details.append(node('summary',title));for(const def of selected)details.append(build(def,byKey.get(def.key)));container.append(details);}
      const note=node('small','Enter information manually. Attributes do not infer anything from photos.');container.prepend(note);
    }catch(error){if(token!==generation)return;definitions=[];entries.clear();container.replaceChildren(node('p',`Attributes unavailable: ${error.message}`));}
  }
  function changes(){
    if(touched.size>32)throw Error('Save at most 32 changed attributes at a time.');
    const result=[];for(const key of touched){const entry=entries.get(key);if(!entry)continue;const change={key,state:entry.state.value,source:'manual'};if(change.state==='known')Object.assign(change,entry.read());result.push(change);}return result;
  }
  async function save(uuid,items){if(items.length)await request('/people/'+encodeURIComponent(uuid),'PUT',{changes:items});touched.clear();}
  function reset(){generation++;entries.clear();touched.clear();el('people-attributes').replaceChildren();}
  return {load,changes,save,reset};
})();
