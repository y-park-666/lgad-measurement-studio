/* Offline contract checks for the actual Results Analysis frontend. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const nodes=new Map();
function option(text,value){
  this.textContent=String(text);this.value=String(value);this.disabled=false;
  this.cloneNode=()=>Object.assign(new option(this.textContent,this.value),{disabled:this.disabled});
}
function node(id){
  if(!nodes.has(id)){
    const element={id,_value:'',checked:false,hidden:false,disabled:false,children:[],options:[],events:new Map(),attributes:new Map(),classList:{toggle(){}},dataset:{},style:{setProperty(){}},
      get value(){return this._value;},
      set value(value){const next=String(value);this._value=id.endsWith('-select')&&this.options.length&&!this.options.some(item=>item.value===next)?'':next;},
      addEventListener(type,callback){if(!this.events.has(type))this.events.set(type,[]);this.events.get(type).push(callback);},
      dispatch(type){return(this.events.get(type)||[]).map(callback=>callback({type,target:this,preventDefault(){}}));},
      focus(){this.focused=true;},
      setAttribute(name,value){this.attributes.set(name,String(value));},getAttribute(name){return this.attributes.get(name)??null;},querySelectorAll(){return[];},
      add(item){this.children.push(item);this.options.push(item);if(this.options.length===1)this._value=item.value;},
      append(...items){this.children.push(...items);},
      replaceChildren(...items){this.children=[...items];this.options=[...items];this._value=this.options[0]?.value||'';},
      set innerHTML(html){this.replaceChildren();for(const match of html.matchAll(/<option value="([^"]*)"[^>]*>([^<]*)<\/option>/g))this.add(new option(match[2],match[1]));},
      getBoundingClientRect(){return{width:600,height:300};}};
    nodes.set(id,element);
  }
  return nodes.get(id);
}
let fetchCalls=0;
const sandbox={window:{},location:{search:'',href:'http://127.0.0.1:8770/analysis',origin:'http://127.0.0.1:8770'},URL,URLSearchParams,Intl,Date,console,Option:option,fetch:async()=>{fetchCalls++;throw new Error('Unexpected network request in offline frontend check.');},ResizeObserver:class{observe(){}},document:{getElementById:node,querySelectorAll(){return[];},body:{classList:{toggle(){}}}}};
const source=fs.readFileSync(path.join(__dirname,'../static/analysis.js'),'utf8');
assert.equal(source.split('  initialize();').length,2,'Replace application bootstrap exactly once.');
vm.runInNewContext(source.replace('  initialize();','  window.test={state,settings,matchingSessions,sessionMatches,renderSessionOptions,populateSessions,defaultSession,chartPoint,chartSeries,metricValue,loopbackURL,cvStats,sourceStatus};'),sandbox);
const ui=sandbox.window.test;
for(const [id,value] of Object.entries({'session-select':'cv-session','comparison-select':'','current-channel':'smu','voltage-axis':'measured','reference-voltage':'50','threshold-current':'1','k-threshold':'20','k-min-voltage':'100','sweep-branch':'outward','cv-min-r2':'.95','cv-fit-mode':'auto','map-metric':'vgl'}))node(id).value=value;
let settings=ui.settings();
assert.equal(settings.analysis_kind,'CV');assert.equal(settings.cv_fit_windows,null);assert.equal(settings.reference_voltage,50);
node('cv-fit-mode').value='manual';
for(const [i,bounds]of[[1,[30,45]],[2,[49,51]],[3,[54,60]]]){node(`cv-window-${i}-min`).value=String(bounds[0]);node(`cv-window-${i}-max`).value=String(bounds[1]);}
assert.equal(JSON.stringify(ui.settings().cv_fit_windows),'[[30,45],[49,51],[54,60]]');
ui.state.sessions=[{id:'iv',kind:'IV'},{id:'cv',kind:'CV'},{id:'mixed',kind:'mixed'}];
assert.equal(ui.matchingSessions().map(s=>s.id).join(','),'cv,mixed');
ui.state.kind='IV';assert.equal(ui.matchingSessions().map(s=>s.id).join(','),'iv,mixed');
ui.state.kind='CV';
const full={id:'complete-row-column',kind:'CV',simulation:false,status:'completed',selection_mode:'mixed',date:'2026-12-02T12:48:03+09:00'};
assert.equal(ui.defaultSession([{id:'active-row-only',kind:'CV',simulation:false,status:'running',selection_mode:'row',date:'2026-12-02T14:20:00+09:00'},full]).id,full.id,'Default CV analysis must not select a later partial acquisition over the completed row+column scan.');
const searchSession={id:'search-cv',sensor_name:'FBK_LC2_W10',kind:'CV',simulation:false,status:'completed',selection_mode:'row',date:'2026-12-02T12:48:03+09:00',source:'legacy',relative_path:'2026-12-02/FBK_LC2_W10/CV_ROW_2026-12-02T124803',pad_name:'R01C03',campaign:'Winter_2026',measurement_system:'matrix'};
assert.equal(ui.sessionMatches(searchSession,''),true);
assert.equal(ui.sessionMatches(searchSession,'   fBk lc2 w10   '),true,'Search normalizes case, punctuation, and whitespace.');
for(const query of ['search-cv','2026-12-02','CV_ROW_2026-12-02T124803','legacy','completed','R01C03','Winter_2026','rows'])assert.equal(ui.sessionMatches(searchSession,query),true,`Search includes session metadata and visible label: ${query}`);
assert.equal(ui.sessionMatches(searchSession,'lc2 r01c03 winter completed'),true,'Every search term can match a different metadata field.');
assert.equal(ui.sessionMatches(searchSession,'lc2 nonexistent'),false,'Search requires every term, rather than any term.');
assert.equal(ui.sessionMatches({id:'minimal',kind:'CV'},'missing'),false,'Missing optional metadata is safe.');
const comparisonSession={...searchSession,id:'compare-cv',sensor_name:'HPK_REF',selection_mode:'column',relative_path:'reference/CV_COLUMN',pad_name:'R02C04',campaign:'Reference'};
const importedSession={...searchSession,id:'imported-cv',sensor_name:'Imported DUT',source:'imported',relative_path:'imports/new-data',campaign:'New'};
ui.state.sessions=[searchSession,comparisonSession,{...searchSession,id:'iv-only',kind:'IV',sensor_name:'IV_ONLY'},importedSession];
node('session-search').value='';
ui.populateSessions(searchSession.id);node('comparison-select').value=comparisonSession.id;
const sessionOptionIds=()=>node('session-select').options.map(item=>item.value).filter(Boolean);
const comparisonOptionIds=()=>node('comparison-select').options.map(item=>item.value).filter(Boolean);
assert.deepEqual(sessionOptionIds(),['search-cv','compare-cv','imported-cv'],'Initial session options retain workspace isolation.');
assert.deepEqual(comparisonOptionIds(),sessionOptionIds());
const displayedData={session:{id:searchSession.id},traces:[{id:'visible-trace'}]};
ui.state.data=displayedData;ui.state.selected=new Set(['visible-trace']);ui.state.dirty=false;
const selectedBeforeSearch=ui.state.selected,requestBeforeSearch=ui.state.request;
node('session-search').value='imported';node('session-search').dispatch('input');
assert.equal(node('session-select').value,searchSession.id,'Typing search preserves the current primary session.');
assert.equal(node('comparison-select').value,comparisonSession.id,'Typing search preserves the current comparison session.');
assert.equal(sessionOptionIds().includes(importedSession.id),true,'Matching sessions remain selectable alongside pinned selections.');
assert.match(node('session-select').options.find(item=>item.value===searchSession.id).textContent,/^Current selection · /);
assert.match(node('comparison-select').options.find(item=>item.value===comparisonSession.id).textContent,/^Current selection · /);
assert.equal(ui.state.data,displayedData,'Search leaves the analyzed data object unchanged.');
assert.equal(ui.state.selected,selectedBeforeSearch,'Search preserves curve selection.');
assert.equal(ui.state.dirty,false,'Searching is not a change to analysis settings.');
assert.equal(ui.state.request,requestBeforeSearch,'Searching does not begin another analysis request.');
assert.equal(fetchCalls,0,'Searching runs entirely in the browser.');
assert.equal(node('session-search-clear').disabled,false,'A nonempty search can be cleared.');
assert.match(node('session-search-count').textContent,/1/,'Search reports the matching-session count.');
node('session-search').value='nothing-matches-this';node('session-search').dispatch('input');
assert.equal(node('session-select').value,searchSession.id);assert.equal(node('comparison-select').value,comparisonSession.id);
assert.equal(sessionOptionIds().includes(importedSession.id),false,'Unselected nonmatches are hidden.');
assert.match(node('session-search-count').textContent,/0/,'No-match search is reported without losing the current session.');
node('session-search-clear').dispatch('click');
assert.equal(node('session-search').value,'');assert.equal(node('session-search-clear').disabled,true);
assert.equal(node('session-search').focused,true,'Clearing search returns focus to its input.');
assert.deepEqual(sessionOptionIds(),['search-cv','compare-cv','imported-cv'],'Clearing search restores all sessions in the workspace.');
assert.equal(node('session-select').value,searchSession.id);assert.equal(node('comparison-select').value,comparisonSession.id);
assert.equal(node('session-select').options.some(item=>item.textContent.startsWith('Current selection · ')),false,'Cleared filters remove pin labels.');
node('session-search').value='lc2';
assert.equal(ui.populateSessions(importedSession.id).id,importedSession.id,'Explicitly preferred imported sessions override a filter that excludes them.');
assert.equal(node('session-select').value,importedSession.id);assert.equal(node('comparison-select').value,comparisonSession.id);
assert.match(node('session-select').options.find(item=>item.value===importedSession.id).textContent,/^Current selection · /);
node('session-search').value='iv-only';ui.renderSessionOptions();
assert.equal(ui.matchingSessions().length,3,'Session search does not change the kind-only availability list.');
assert.equal(sessionOptionIds().includes('iv-only'),false,'Search cannot expose another workspace\'s sessions.');
node('session-search').value='';ui.state.data=null;ui.state.selected=new Set();
const trace={id:'r',label:'Row A',kind:'CV',selection_mode:'row',target:0,cv_fit:{vgl:49.5,vfd:51,status:'provisional'},points:[{voltage:50,capacitance:100e-12,sweep_leg:0},{voltage:51,capacitance:null,sweep_leg:0}]};
ui.state.data={session:{kind:'CV'},settings:ui.settings(),traces:[trace]};
assert.equal(ui.metricValue(trace,'vgl'),49.5);assert.equal(ui.metricValue(trace,'vfd'),51);assert.equal(ui.metricValue({cv_fit:{vgl:null}},'vgl'),null,'Unidentifiable fits remain missing.');
ui.state.selected=new Set(['r']);ui.state.chart='cv_dual';
const dual=ui.chartSeries(false);assert.equal(dual.length,2);assert.equal(dual[1].axis,'right');assert.equal(dual[1].pointKind,'inverse_c2');
assert.equal(dual[0].points[0].y,100);assert.equal(dual[1].points[0].y,1e-4);assert.equal(dual[1].points[1].y,null,'Missing C must remain a gap on both axes.');
const signed=ui.chartPoint({voltage:-250,current_smu:-1e-6},'iv',{},false),absolute=ui.chartPoint({voltage:-250,current_smu:-1e-6},'iv',{},true);
assert.equal(signed.x,-250);assert.equal(signed.y,-1);assert.equal(absolute.x,250);assert.equal(absolute.y,1);
assert.equal(ui.loopbackURL('http://127.0.0.1:8770/analysis').port,'8770');assert.equal(ui.loopbackURL('https://attacker.example/analysis'),null);assert.equal(ui.loopbackURL('http://user:secret@localhost:8770/analysis'),null);
assert.match(ui.cvStats([{vgl:1},{vgl:3}]),/sample SD 1.41 V/);
assert.match(ui.cvStats([{vgl:2}]),/sample SD NA/);
ui.state.data={session:{simulation:false},traces:[{simulation:false},{simulation:true}]};assert.equal(ui.sourceStatus(),'MIXED PROVENANCE');
ui.state.data={session:{simulation:false},traces:[{simulation:null}]};assert.equal(ui.sourceStatus(),'UNVERIFIED SOURCE');
const html=fs.readFileSync(path.join(__dirname,'../static/analysis.html'),'utf8');
assert.match(html,/id="analysis-tab-cv"[^>]*role="tab"/);assert.match(html,/id="analysis-tab-iv"[^>]*role="tab"/);
assert.match(html,/individual PAD Vgl is not measured here/);assert.match(html,/fit-window sensitivity is not a statistical error bar/);
assert.match(html,/id="current-channel"/);assert.match(html,/data-analysis-kind="IV"[^>]*>Current threshold/);
console.log('PASS: analysis session search/selection preservation, workspace isolation, completed-screening default, fit settings, dual-axis units/gaps, preserved IV polarity, and trusted runtime redirect.');
