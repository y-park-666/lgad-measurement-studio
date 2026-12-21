/* Explicit user-initiated continuation controls; no browser or hardware I/O. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const nodes=new Map(),created=[],requests=[],notices=[],storage=new Map();
function element(id=''){
  let value='';
  const item={id,type:'text',checked:false,disabled:false,hidden:false,children:[],dataset:{},attributes:{},events:{},className:'',textContent:'',
    classList:{toggle(){}},append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;},
    setAttribute(name,value){this.attributes[name]=value;},addEventListener(name,fn){this.events[name]=fn;}};
  Object.defineProperty(item,'value',{get(){return value;},set(next){value=String(next);}});
  created.push(item);return item;
}
function node(id){if(!nodes.has(id))nodes.set(id,element(id));return nodes.get(id);}
let kind='IV';const radios={};
for(const value of ['IV','CV']){radios[value]={value};Object.defineProperty(radios[value],'checked',{get(){return kind===value;},set(next){if(next)kind=value;}});}
node('measurement-form').elements=[];
node('measurement-form').querySelector=selector=>selector.includes(':checked')?radios[kind]:radios[selector.match(/value="([^"]+)"/)[1]];
for(const id of ['pau_enabled','return_sweep'])node(id).type='checkbox';
const sandbox={window:{},console,document:{getElementById:node,createElement:()=>element(),createTextNode:text=>String(text),
  querySelector:()=>node('fake-query-control'),querySelectorAll:selector=>selector==='[data-resume-run]'?created.filter(item=>item.attributes['data-resume-run']):[]},
  localStorage:{getItem:key=>storage.get(key)||null,setItem:(key,value)=>storage.set(key,value)},fetch:async(url,options)=>{requests.push({url,options});throw Error('Unexpected request');}};
const source=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8');
assert.equal(source.split('  initialize();').length,2);
vm.runInNewContext(source.replace('  initialize();',`
  renderRunStatus=()=>{};renderForm=()=>renderControls();scheduleQcPlan=()=>{};schedulePoll=()=>{};
  render=()=>{renderHistory();renderControls();};toast=(message,error)=>window.notices.push({message,error});
  window.test={canResumeRun,resumeRunTitle,resumeSavedRun,renderHistory,renderControls,applySettings,readConfig,
    setup(next){state=next;serverOnline=true;config={hardware_enabled:true,engine_available:true};mutationPending=false;lastHistoryKey='';csrfToken='test-token';},
    setBusy(busy){state.busy=busy;renderControls();},setOnline(online){serverOnline=online;renderControls();},
    state(){return state;}};`),Object.assign(sandbox,{window:{notices}}));
const ui=sandbox.window.test;
const savedConfig={measurement_system:'matrix',kind:'CV',mode:'hardware',selection_mode:'channel',targets:[0,1,8,9],
  sensor_name:'SENSOR_CV',sweep_profile:'qc',qc_ugl:48,qc_ufd:50,qc_ubd:null,start_voltage:0,end_voltage:-100,voltage_step:.5,
  frequency:10000,ac_level:.1,lcr_speed:'MED',current_compliance:250e-6,pau_enabled:true,cv_acquisition:'sweep',return_sweep:false};
const failed={id:'20261203-133523-0aca4d2c',status:'failed',kind:'CV',mode:'hardware',measurement_system:'matrix',selection_mode:'channel',
  sensor_name:'SENSOR_CV',created_at:'2026-12-03T13:35:23+09:00',completed_count:8,point_count:952,config:savedConfig};
function idle(history=[failed]){return{status:'idle',busy:false,history,points:[],logs:[],completed_targets:[],devices:{}};}
function activeButtons(){return node('results-body').children.flatMap(row=>row.children).flatMap(cell=>cell.children||[]).filter(item=>item&&item.className?.includes('resume-run-button'));}
for(const status of ['failed','stopped','interrupted'])assert(ui.canResumeRun({...failed,status}));
for(const change of [{status:'running'},{status:'completed'},{config:null},{measurement_system:'single_pad'},
  {mode:'simulation'},{config:{...savedConfig,selection_mode:'single'}},{config:{...savedConfig,cv_acquisition:'stability'}},
  {config:{...savedConfig,mode:'unknown'}},{id:'../not-a-run'}])assert.equal(ui.canResumeRun({...failed,...change}),false,JSON.stringify(change));
for(const selection_mode of ['row','column','screening'])assert(ui.canResumeRun({...failed,selection_mode,config:{...savedConfig,selection_mode}}));
const title=ui.resumeRunTitle(failed);
assert.match(title,/SENSOR_CV/);assert.match(title,/hardware C–V Pixel/);assert.match(title,/8 completed targets, 952 saved points/);
assert.match(title,/Ugl\| 48 V/);assert.match(title,/Ufd\| 50 V/);assert.match(title,/endpoint -60 V/,'QC endpoint comes from nominal Ufd, not the dormant Manual end-voltage field.');
assert.match(title,/10000 Hz/);assert.match(title,/250 µA/);
ui.applySettings({kind:'IV',mode:'simulation',selection_mode:'channel',targets:[0],sensor_name:'CURRENT_FORM',sweep_profile:'manual',current_compliance:1e-3});
ui.setup(idle([failed,{...failed,id:'20261203-133523-aaaa',status:'completed'},{...failed,id:'20261203-133523-bbbb',config:null}]));
ui.renderHistory();assert.equal(activeButtons().length,1);assert.equal(requests.length,0,'Rendering failure history must never start continuation.');
const resumeButton=activeButtons()[0];assert.equal(resumeButton.disabled,false);assert.equal(typeof resumeButton.events.click,'function');
ui.setBusy(true);assert.equal(resumeButton.disabled,true);ui.setBusy(false);assert.equal(resumeButton.disabled,false);
ui.setOnline(false);assert.equal(resumeButton.disabled,true);ui.setOnline(true);

async function verifyExplicitResume(){
  ui.setBusy(true);assert.equal(await ui.resumeSavedRun(failed),null);assert.equal(requests.length,0);ui.setBusy(false);
  const before=JSON.stringify(ui.readConfig()),storedBefore=JSON.stringify([...storage]);
  sandbox.fetch=async(url,options)=>{requests.push({url,options});return{ok:false,json:async()=>({error:'The source grid is incomplete or changed.'})};};
  assert.equal(await ui.resumeSavedRun(failed),null);
  assert.equal(JSON.stringify(ui.readConfig()),before,'Rejected resume must not overwrite the current measurement form.');
  assert.equal(JSON.stringify([...storage]),storedBefore);
  assert.match(notices.at(-1).message,/source grid/);assert.equal(notices.at(-1).error,true);
  requests.length=0;notices.length=0;
  const resumedId='20261203-150000-1234abcd',backendConfig={...savedConfig,targets:[8,9],resume_from:failed.id};
  const accepted={...idle([{id:resumedId,config:backendConfig},failed]),run_id:resumedId,resume_from:failed.id,status:'starting',busy:true,operation:'measurement',
    kind:'CV',mode:'hardware',selection_mode:'channel',targets:[8,9]};
  let finish;
  sandbox.fetch=(url,options)=>{requests.push({url,options});return new Promise(resolve=>{finish=resolve;});};
  const first=ui.resumeSavedRun(failed);
  assert.equal(await ui.resumeSavedRun(failed),null,'A second click while the first request is pending must be ignored.');
  assert.equal(requests.length,1);assert.equal(requests[0].url,'/api/resume');
  assert.equal(requests[0].options.method,'POST');assert.equal(requests[0].options.headers['X-LGAD-Token'],'test-token');
  assert.deepEqual(JSON.parse(requests[0].options.body),{run_id:failed.id},'Only saved identity, never UI conditions or skip targets, may be posted.');
  finish({ok:true,json:async()=>accepted});await first;
  const restored=ui.readConfig();assert.equal(restored.sensor_name,'SENSOR_CV');assert.equal(restored.kind,'CV');assert.equal(restored.mode,'hardware');
  assert.equal(restored.frequency,10000);assert.equal(restored.current_compliance,250e-6);assert.equal(restored.qc_ugl,48);assert.equal(restored.qc_ufd,50);
  assert.equal(Array.from(restored.targets).join(','),'8,9','The form must reflect server-derived remaining Pixel targets after acceptance.');
  assert.equal(ui.state().run_id,resumedId);assert.match(notices.at(-1).message,/Original data are preserved/);
  assert.equal(JSON.parse(storage.get('lgad-browser-settings-v1')).sensor_name,'SENSOR_CV');
  assert.equal(activeButtons().find(button=>button.dataset.resumeRun===failed.id).disabled,true,'Existing resume actions stay disabled while acquisition is active.');
  assert.equal(requests.length,1,'Continuation never auto-retries or starts another run.');
  console.log('PASS: explicit Pixel resume, eligibility, saved-condition tooltip, server-only target derivation, unchanged form on rejection and busy/double-click guards.');
}
verifyExplicitResume().catch(error=>{console.error(error);process.exitCode=1;});
