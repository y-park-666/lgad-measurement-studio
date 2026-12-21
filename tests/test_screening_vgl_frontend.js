/* Main measurement-card checks, using its actual rendering functions offline. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const nodes=new Map(),calls=[];
function element(id=''){
  return {id,value:'',hidden:false,disabled:false,textContent:'',children:[],style:{},className:'',attributes:{},events:{},classList:{toggle(){}},
    append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;},setAttribute(name,value){this.attributes[name]=value;},
    addEventListener(name,fn){this.events[name]=fn;},getBoundingClientRect(){return{width:0,height:0};}};
}
function node(id){if(!nodes.has(id))nodes.set(id,element(id));return nodes.get(id);}
let kind='CV';node('measurement-form').querySelector=()=>({value:kind});node('mode').value='hardware';node('sweep_profile').value='qc';node('screening-view').value='vgl';
const sandbox={window:{},document:{getElementById:node,createElement:()=>element()},console,fetch(){calls.push('fetch');throw Error('Unexpected request');}};
const source=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8');
vm.runInNewContext(source.replace('  initialize();',`  window.test={screeningRunCandidates,screeningPanelVisible,screeningRunRecord,screeningVglView,screeningComparisonVoltage,screeningFitStats,renderScreening,renderScreeningCell,handleScreeningViewChange,getData(){return screeningData;},
    setState(next){state=next;},setSelection(mode){selectionMode=mode;},setSource(id){screeningChosenRunId=id;},
    setPayload(data,id){screeningData=data;screeningRunId=id;screeningKey='loaded';},selectCell(row,col){screeningSelectedCell=[row,col];}};`),sandbox);
const ui=sandbox.window.test;
const rowRun={id:'recent-row',kind:'CV',mode:'hardware',selection_mode:'row',sensor_name:'SENSOR',sweep_profile:'qc',status:'stopped'};
const complete={id:'complete-combined',kind:'CV',mode:'hardware',selection_mode:'screening',sensor_name:'SENSOR',sweep_profile:'manual',status:'completed'};
const ignored=[{...complete,id:'sim',mode:'simulation'},{...complete,id:'single',measurement_system:'single_pad'},{...complete,id:'iv',kind:'IV'},{...complete,id:'pixel',selection_mode:'channel'}];
assert.equal(ui.screeningRunCandidates([rowRun,complete,...ignored],{},'CV','hardware').map(x=>x.id).join(','),'recent-row,complete-combined','Saved sources must retain older Manual scans while QC is selected.');
ui.setState({history:[rowRun,complete,...ignored],busy:false});ui.setSelection('row');
assert(ui.screeningPanelVisible());assert.equal(ui.screeningRunRecord().id,'recent-row');
ui.setSource('complete-combined');assert.equal(ui.screeningRunRecord().id,'complete-combined','Choosing a saved source must work across acquisition profiles and group modes.');
assert.equal(node('sweep_profile').value,'qc');
node('screening-voltage').value='50';assert.equal(ui.screeningComparisonVoltage(),0,'Vgl must be independent of a hidden invalid capacitance-comparison voltage.');
assert.equal(node('screening-voltage').value,'50','Viewing Vgl must not rewrite acquisition or comparison inputs.');
const rows=[{target:0,axis_index:0,label:'Row A',vgl:49,vfd:51,status:'valid',point_count:121},{target:1,axis_index:1,label:'Row B',vgl:null,vfd:null,status:'unavailable',point_count:20},{target:2,axis_index:2,label:'Row C',vgl:50,vfd:52,status:'provisional',flags:['Sparse transition'],point_count:121}];
const columns=[{target:0,axis_index:0,label:'Column 00',vgl:49.5,vfd:51.5,status:'provisional',point_count:121}];
const data={kind:'CV',unit:'F',rows:[],columns:[],cv_analysis:{rows,columns,distributions:{row:{mean:49.5,std:Math.SQRT1_2,valid_count:1,provisional_count:1,unavailable_count:1},column:{mean:49.5,std:null,valid_count:0,provisional_count:1,unavailable_count:0}},projection:{values:[{row:0,column:0,value:49.25},{row:2,column:0,value:50.25}]}}};
ui.setPayload(data,'complete-combined');ui.renderScreening();
assert.equal(node('screening-results').hidden,false);assert.equal(node('screening-bias-controls').hidden,true);assert.equal(node('screening-vgl-distributions').hidden,false);
assert.equal(node('screening-row-count').textContent,'Rows: 2 / 16 Vgl fits');assert.equal(node('screening-column-count').textContent,'Columns: 1 / 16 Vgl fits');
assert.match(node('screening-row-stat').textContent,/sample SD 0\.7071 V/);assert.match(node('screening-row-stat').textContent,/1 valid · 1 provisional · 1 unavailable/);
assert.match(node('screening-column-stat').textContent,/sample SD —/,'Singleton spread must remain undefined.');
assert.equal(node('screening-map-title').textContent,'Vgl spatial projection');assert.equal(node('screening-map-badge').textContent,'ESTIMATE');
const cells=node('screening-score-map').children.filter(x=>x.attributes.role==='gridcell');
assert.equal(cells.length,256);assert.equal(cells.filter(x=>!x.className.includes('missing')).length,2);assert.match(cells[0].title,/49\.25 V · not individually measured/);
assert(cells[16].className.includes('missing'),'Unavailable row intersections must stay blank.');
ui.selectCell(0,0);ui.renderScreeningCell();assert.match(node('screening-score-detail').textContent,/Row A 49 V \(valid\)/);assert.match(node('screening-score-detail').textContent,/Not individually measured/);
node('screening-view').value='bias';assert.equal(ui.screeningComparisonVoltage(),50);ui.renderScreening();assert.equal(node('screening-bias-controls').hidden,false);assert.equal(node('screening-vgl-distributions').hidden,true);assert.equal(node('screening-map-title').textContent,'Suspect score');
ui.setSelection('channel');assert.equal(ui.screeningPanelVisible(),false,'Pixel scans should not expose a group screening card.');
kind='IV';ui.setSelection('row');assert.equal(ui.screeningPanelVisible(),false);ui.setSelection('screening');assert(ui.screeningPanelVisible());assert.equal(ui.screeningVglView(),false);
assert.deepEqual(calls,[],'Viewing saved Vgl distributions must not initiate acquisition or instrument requests.');
const html=fs.readFileSync(path.join(__dirname,'../static/index.html'),'utf8');
assert.match(html,/id="screening-row-histogram"/);assert.match(html,/id="screening-column-histogram"/);assert.match(html,/Vgl distribution/);
async function verifyViewRequests(){
  kind='CV';ui.setSelection('row');ui.setSource('complete-combined');ui.setPayload(data,'complete-combined');
  node('screening-voltage').value='-60';node('screening-view').value='bias';
  sandbox.fetch=async url=>{calls.push(url);return{ok:true,json:async()=>({...data,voltage:-60})};};
  await ui.handleScreeningViewChange();
  assert.match(calls.at(-1),/voltage=-60/,'Switching Vgl to capacitance must fetch the visible bias automatically.');
  assert.match(node('screening-bias-readout').textContent,/-60 V/);
  const pending=[];
  sandbox.fetch=url=>new Promise(resolve=>{pending.push({url,resolve});});
  node('screening-view').value='bias';const oldRequest=ui.handleScreeningViewChange();
  node('screening-view').value='vgl';node('screening-voltage').value='50';const newRequest=ui.handleScreeningViewChange();
  assert.match(pending[0].url,/voltage=-60/);assert.match(pending[1].url,/voltage=0/,'Hidden invalid bias must never block the Vgl request.');
  pending[1].resolve({ok:true,json:async()=>({...data,marker:'new-vgl'})});await newRequest;
  pending[0].resolve({ok:true,json:async()=>({...data,marker:'old-bias'})});await oldRequest;
  assert.equal(ui.getData().marker,'new-vgl','A stale response cannot overwrite a later view.');
  console.log('PASS: main screening-card Vgl view, saved-source isolation, partial groups, fit-quality statistics, missing projection cells, automatic bias refresh and view-request race handling.');
}
verifyViewRequests().catch(error=>{console.error(error);process.exitCode=1;});
