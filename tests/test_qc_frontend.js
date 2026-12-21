/* Run with: node tests/test_qc_frontend.js
 * Exercises the real UI serialization/filter/preview functions without opening
 * a browser, starting the application, or making HTTP/instrument requests.
 */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function harness(filename, formId, exports) {
  const nodes = new Map();
  const storage = new Map();
  function element(id = '') {
    let value = '';
    const item = {id,type:'text',checked:false,children:[],classList:{toggle() {}},
      append(...children) {this.children.push(...children);},
      replaceChildren(...children) {this.children = children;}};
    Object.defineProperty(item,'value',{get() {return value;},set(next) {value = String(next);}});
    return item;
  }
  function node(id) {if (!nodes.has(id)) nodes.set(id,element(id)); return nodes.get(id);}
  let kind = 'IV';
  const radios = {};
  for (const value of ['IV','CV']) {
    radios[value] = {value};
    Object.defineProperty(radios[value],'checked',{set(checked) {if (checked) kind = value;}});
  }
  node(formId).querySelector = selector => selector.includes(':checked')
    ? {value:kind} : radios[selector.match(/value="([^"]+)"/)[1]];
  for (const id of ['return_sweep','pau_enabled','coarse_enabled','stop_on_compliance']) node(id).type = 'checkbox';
  const sandbox = {window:{},document:{getElementById:node,createElement:() => element()},console,
    localStorage:{getItem(key) {return storage.get(key)??null;},setItem(key,value) {storage.set(key,String(value));}}};
  const source = fs.readFileSync(path.join(__dirname,'..','static',filename),'utf8');
  assert.equal(source.split('  initialize();').length,2,'The test must replace exactly the application bootstrap.');
  vm.runInNewContext(source.replace('  initialize();',`  window.test = {${exports}};`),sandbox,{filename});
  return {ui:sandbox.window.test,node,storage};
}

const matrix = harness('app.js','measurement-form',
  'readConfig,applySettings,selectedChannels,targetName,targetContains,stabilitySelected,matchesMeasurement,qcBounds,renderQcPlan,stabilityPoints,screeningFinite,setPlan(value){qcPlan=value;}');
const m = matrix.ui;
m.applySettings({kind:'IV',mode:'simulation',sweep_profile:'qc',qc_ugl:null,qc_ufd:null,qc_ubd:null,
  current_compliance:1e-3,selection_mode:'screening',screening_current_channel:'unassigned',return_sweep:true,cv_acquisition:'stability'});
let config = m.readConfig();
assert.equal(config.qc_ufd,null,'Blank references must not turn into a guessed zero.');
assert.equal(config.qc_ubd,null);
assert.equal(config.return_sweep,true,'The QC preset allows the explicit measured return.');
assert.equal(config.cv_acquisition,'sweep');
assert.equal(config.screening_current_channel,'unassigned','The UI must not invent the COM current wiring.');
assert.deepEqual(Array.from(config.targets),Array.from({length:32},(_,i) => i));
assert.equal(m.selectedChannels().size,256);
assert.equal(m.targetName(0),'Row A');
assert.equal(m.targetName(15),'Row P');
assert.equal(m.targetName(16),'Column 00');
assert.equal(m.targetName(31),'Column 15');
assert(m.targetContains(255,15,'screening'));
assert(m.targetContains(255,31,'screening'));
assert(!m.targetContains(0,31,'screening'));
assert(!m.screeningFinite(null),'Missing projections must remain missing.');
assert(m.screeningFinite(0),'A measured zero is distinct from a missing projection.');

m.applySettings({kind:'CV',selection_mode:'channel',targets:[0],frequency:1000,qc_ugl:40,qc_ufd:50,iterations:10});
matrix.node('pau_enabled').checked = true;
matrix.node('cv_current_compliance').value = '0.000025';
config = m.readConfig();
assert.equal(config.frequency,10000);
assert.equal(config.current_compliance,25e-6);
assert.equal(config.iterations,10,'Independent readout settings must survive a QC selection.');
assert.equal(config.cv_acquisition,'sweep');
m.applySettings({qc_ugl:null});
assert.equal(matrix.node('qc_ugl').value,'');
assert.equal(m.readConfig().qc_ugl,null);
m.applySettings({sweep_profile:'manual'});
assert(m.stabilitySelected(),'The manual stability selection remains available when returning from QC.');
assert.equal(m.readConfig().return_sweep,false);
m.applySettings({kind:'IV'});
assert.equal(m.readConfig().cv_acquisition,'sweep','A remembered C–V comparison must not break I–V.');
assert.equal(m.readConfig().current_compliance,1e-3);

const schedule = [
  {voltage:0,segment:'iv_low',step:2,settle_time:.5,max_rate:5},
  {voltage:-20,segment:'iv_low',step:2,settle_time:.5,max_rate:5},
  {voltage:-30,segment:'iv_middle',step:10,settle_time:2,max_rate:5},
  {voltage:-40,segment:'iv_middle',step:10,settle_time:2,max_rate:5},
  {voltage:-42,segment:'iv_breakdown',step:2,settle_time:.5,max_rate:5},
  {voltage:-70,segment:'iv_breakdown',step:2,settle_time:.5,max_rate:5},
];
m.applySettings({sweep_profile:'qc'});
m.setPlan({points:[0,-20,-40,-70,-40,0],point_count:6,schedule});
assert.equal(m.qcBounds().start,0);
assert.equal(m.qcBounds().end,-70,'Returning to zero must not collapse QC axis bounds.');
m.renderQcPlan();
assert.equal(matrix.node('qc-schedule-body').children[1].children[1].textContent,'-20 → -40',
  'A segment interval starts at the shared previous boundary, not its first new measured point.');

const filtered = m.stabilityPoints([
  {profile:'baseline',voltage:-50,elapsed_time:1,capacitance:8e-12},
  {profile:'averaged',voltage:-60,elapsed_time:2,capacitance:7e-12},
],'-50');
assert.equal(filtered.at(-1).capacitance,8e-12,'Filtered readouts must use the displayed hold.');

const single = harness('single-pad.js','single-pad-form',
  'readConfig,applySettings,plannedBounds,renderQcPlan,setPlan(value){plan=value;planPending=false;}');
const s = single.ui;
s.applySettings({kind:'IV',mode:'simulation',sweep_profile:'qc',qc_ugl:null,qc_ufd:50,qc_ubd:100,
  return_sweep:true,coarse_enabled:true,iterations:5});
single.node('compliance_ua').value = '100';
config = s.readConfig();
assert.equal(config.qc_ugl,null);
assert.equal(config.qc_ufd,50);
assert.equal(config.return_sweep,true);
assert.equal(config.coarse_enabled,false);
assert.equal(single.node('coarse_enabled').checked,true,'QC must not erase the manual coarse choice.');
assert.equal(config.iterations,5);
s.setPlan({points:[0,-20,-40,-70,-40,0],schedule});
assert.equal(s.plannedBounds().start,0);
assert.equal(s.plannedBounds().end,-70,'Single-pad QC axes must retain the outbound extent on return.');
s.renderQcPlan();
assert.equal(single.node('qc-schedule-body').children[1].children[1].textContent,'-20 → -40');
s.applySettings({kind:'CV',frequency:1000});
single.node('cv_compliance_ua').value = '25';
assert.equal(s.readConfig().frequency,10000);
assert.equal(s.readConfig().pau_enabled,true);
assert.equal(s.readConfig().current_compliance,25e-6);
s.applySettings({kind:'IV',sweep_profile:'manual'});
assert.equal(s.readConfig().coarse_enabled,true);

async function checkDefaultMigration(filename,formId,key,bootOverrides,persistName) {
  const test = harness(filename,formId,`readConfig,applySettings,migrateDefaultProfile,persist:${persistName},async bootOffline(){${bootOverrides};api=async()=>{throw new Error('Offline test');};await initialize();}`);
  let migrated=test.ui.migrateDefaultProfile(null);
  assert.equal(migrated.sweep_profile,'qc');
  assert.equal(migrated.cv_acquisition,'sweep');
  assert.equal(migrated.frequency,10000);
  assert.equal(migrated.ac_level,.1);
  for(const name of ['qc_ugl','qc_ufd','qc_ubd'])assert.equal(migrated[name],null,'Fresh nominal references remain unspecified.');
  await test.ui.bootOffline();
  let saved=JSON.parse(test.storage.get(key));
  assert.equal(saved.ui_defaults_revision,1,'The revision is written during load even when the API is unavailable.');
  assert(!('result_path' in saved),'An offline fresh migration must not save an empty path over later server defaults.');
  const original={kind:'CV',mode:'simulation',sweep_profile:'manual',cv_acquisition:'stability',frequency:1000,ac_level:.8,
    sensor_name:'known_sensor',pau_resource:'GPIB0::23::INSTR',lcr_resource:'GPIB0::6::INSTR',current_compliance:25e-6,
    qc_ugl:40,qc_ufd:'50',qc_ubd:250,kind_settings:{IV:{current_compliance:100e-6,coarse_enabled:true}}};
  test.storage.set(key,JSON.stringify(original));
  await test.ui.bootOffline();
  saved=JSON.parse(test.storage.get(key));
  assert.equal(saved.sweep_profile,'qc');assert.equal(saved.cv_acquisition,'sweep');assert.equal(saved.frequency,10000);assert.equal(saved.ac_level,.1);
  assert.equal(saved.sensor_name,original.sensor_name);assert.equal(saved.pau_resource,original.pau_resource);assert.equal(saved.lcr_resource,original.lcr_resource);assert.equal(saved.current_compliance,original.current_compliance);
  assert.equal(saved.qc_ugl,40);assert.equal(saved.qc_ufd,50);assert.equal(saved.qc_ubd,250);
  assert.deepEqual(saved.kind_settings,original.kind_settings);
  assert.equal(original.sweep_profile,'manual','Migration must not mutate the original settings object.');
  assert.equal(test.node('sweep_profile').value,'qc');assert.equal(test.node('frequency').value,'10000');
  assert(!('ui_defaults_revision' in test.ui.readConfig()),'Schema metadata must never enter the acquisition payload.');
  test.ui.applySettings({sweep_profile:'manual',frequency:1234,ac_level:.8});
  test.ui.persist();
  saved=JSON.parse(test.storage.get(key));
  assert.equal(saved.ui_defaults_revision,1);assert.equal(saved.sweep_profile,'manual');
  await test.ui.bootOffline();
  assert.equal(test.node('sweep_profile').value,'manual','A Manual choice after migration survives reload.');
  assert.equal(test.node('frequency').value,'1234');assert.equal(test.node('ac_level').value,'0.8');
  assert(!test.storage.has(key==='lgad-browser-settings-v1'?'lgad-single-pad-settings-v1':'lgad-browser-settings-v1'),'Workspace storage remains isolated.');
  const html=fs.readFileSync(path.join(__dirname,'..','static',filename==='app.js'?'index.html':'single-pad.html'),'utf8');
  assert.match(html,/<option value="qc" selected>QC preset<\/option>/);
  assert.match(html,/<input[^>]*id="frequency"[^>]*value="10000"/);
}

(async()=>{
  await checkDefaultMigration('app.js','measurement-form','lgad-browser-settings-v1',
    'createGrid=()=>{};attachEvents=()=>{};renderForm=()=>{};render=()=>{};scheduleQcPlan=()=>{};poll=()=>{};setOnline=()=>{};toast=()=>{}','persistSettings');
  await checkDefaultMigration('single-pad.js','single-pad-form','lgad-single-pad-settings-v1',
    'attachEvents=()=>{};updateForm=()=>{};render=()=>{};schedulePlan=()=>{};poll=()=>{};toast=()=>{}','persist');
  console.log('PASS: QC UI serialization, references, return extents, segment boundaries, screening routing, and one-time QC-default migration with explicit Manual persistence.');
})().catch(error=>{console.error(error);process.exitCode=1;});
