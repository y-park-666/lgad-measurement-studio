(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const completionCelebration = window.measurementCelebration?.create({toggle: $('completion-celebration'), workspace: 'matrix'});
  const form = $('measurement-form');
  const STORAGE_KEY = 'lgad-browser-settings-v1';
  const QC_DEFAULTS_REVISION = 1;
  const letters = 'ABCDEFGHIJKLMNOP';
  const MICROAMPS_PER_AMP = 1e6;
  const cvProfiles = {
    baseline:{label:'Baseline · MED',color:'#39ff7a'},
    slow:{label:'SLOW',color:'#73caff'},
    settled:{label:'Extra 0.5 s',color:'#ffca70'},
    averaged:{label:'Averaged',color:'#d2a4ff'},
  };
  const fieldNames = ['campaign','sensor_name','start_voltage','end_voltage','voltage_step','current_compliance','return_sweep','pau_enabled','smu_resource','pau_resource','lcr_resource','matrix_uri','result_path','ac_level','frequency','lcr_speed','settle_time','iterations','cv_acquisition','cv_hold_voltages','cv_hold_readings','cv_hold_interval','cv_average_samples','cv_calibration_status','sweep_profile','qc_ugl','qc_ufd','qc_ubd','screening_current_channel'];
  const nullableNumbers = new Set(['qc_ugl','qc_ufd','qc_ubd']);
  const numericFields = new Set(['start_voltage','end_voltage','voltage_step','current_compliance','ac_level','frequency','settle_time','iterations','cv_hold_readings','cv_hold_interval','cv_average_samples']);
  const statusNames = {idle:'Idle',starting:'Initializing',running:'Measuring',stopping:'Stopping',stopped:'Stopped',completed:'Completed',failed:'Error',discovering:'Finding instruments',checking:'Checking connection',resetting:'Resetting matrix',interrupted:'Interrupted'};
  let config = {hardware_enabled:false,engine_available:false};
  let state = {status:'idle',busy:false,points:[],logs:[],history:[],completed_targets:[],devices:{}};
  let selectionMode = 'channel';
  let selected = new Set([0]);
  let mutationPending = false;
  let openingResultDirectory = false;
  let runOutputPath = '';
  let serverOnline = false;
  let csrfToken = '';
  let pollTimer;
  let toastTimer;
  let lastLogsKey = '';
  let lastHistoryKey = '';
  let pendingDiscovery = null;
  let qcPlan=null,qcPlanError='',qcPlanPending=false,qcPlanTimer,qcPlanRequest=0;
  let screeningData=null,screeningError='',screeningPending=false,screeningKey='',screeningRunId='',screeningRequest=0;
  let screeningSelectedCell=null,screeningChosenRunId='',screeningSourceKey='';
  const gridButtons = [];

  function chosenKind() { return form.querySelector('input[name="kind"]:checked').value; }
  function chosenMode() { return $('mode').value; }
  function qcSelected() { return $('sweep_profile').value === 'qc'; }
  function qcBounds() {const points=qcPlan?.points||[];return {start:points.length?Math.max(...points):0,end:points.length?Math.min(...points):0};}
  function chosenCvAcquisition() { return !qcSelected() && selectionMode!=='screening' && $('cv_acquisition').value === 'stability' ? 'stability' : 'sweep'; }
  function stabilitySelected() { return chosenKind() === 'CV' && chosenCvAcquisition() === 'stability'; }
  function stabilitySelectionValid() { return !stabilitySelected() || selectionMode === 'channel' && selected.size === 1; }
  function matchesMeasurement(run) {
    const acquisition = run.cv_acquisition || run.config?.cv_acquisition || (run.points?.some(point=>point.profile) ? 'stability' : 'sweep');
    return run.measurement_system !== 'single_pad' && run.kind === chosenKind() && run.mode === chosenMode()
      && (run.sweep_profile||run.config?.sweep_profile||'manual') === $('sweep_profile').value
      && (run.selection_mode==='screening') === (selectionMode==='screening')
      && (chosenKind() !== 'CV' || acquisition === chosenCvAcquisition());
  }
  function previousMeasurement() {
    if (state.busy || !state.run_id) return null;
    const saved = state.history?.find(item=>item.id===state.run_id);
    const run = saved && saved.status!=='starting' ? saved : state;
    return matchesMeasurement(run) ? run : null;
  }
  function channelName(channel) { return `${letters[Math.floor(Number(channel) / 16)]}${String(Number(channel) % 16).padStart(2, '0')}`; }
  function targetName(target, mode=selectionMode) { return mode === 'screening' ? Number(target)<16?`Row ${letters[Number(target)]}`:`Column ${String(Number(target)-16).padStart(2,'0')}` : mode === 'row' ? `Row ${letters[Number(target)]}` : mode === 'column' ? `Column ${String(target).padStart(2,'0')}` : channelName(target); }
  function activeTarget() {return state.selection_mode==='screening'?state.current_screening_target??(state.current_target==null?null:Number(state.current_target)+(state.current_selection_mode==='column'?16:0)):state.current_target;}
  function isLocked() { return Boolean(state.busy || mutationPending); }
  function englishMessage(message) {
    const text=String(message||'');
    // Present known legacy messages in English without changing saved records.
    const legacy={"\ube0c\ub77c\uc6b0\uc800 \uce21\uc815 \uc791\uc5c5 \uacf5\uac04\uc774 \uc900\ube44\ub418\uc5c8\uc2b5\ub2c8\ub2e4. \uc2dc\ubbac\ub808\uc774\uc158 \ubaa8\ub4dc\uc785\ub2c8\ub2e4.":"Measurement workspace ready. Simulation mode is active.","\uc2dc\ubbac\ub808\uc774\uc158 \uce21\uc815\uc744 \uc2dc\uc791\ud569\ub2c8\ub2e4. \uc2e4\uc81c \uc7a5\ube44\ub294 \uc0ac\uc6a9\ud558\uc9c0 \uc54a\uc2b5\ub2c8\ub2e4.":"Starting a simulated measurement. No hardware will be used.","\uc2e4\uc81c \uc7a5\ube44 \uce21\uc815 \uc138\uc158\uc744 \uc2dc\uc791\ud569\ub2c8\ub2e4.":"Starting a hardware measurement session.","\uce21\uc815\uc774 \uc911\uc9c0\ub418\uc5c8\uc2b5\ub2c8\ub2e4. \uc218\uc9d1\ub41c \ud3ec\uc778\ud2b8\ub97c \uc800\uc7a5\ud588\uc2b5\ub2c8\ub2e4.":"Measurement stopped. Collected points have been saved.","\ubaa8\ub4e0 \uce21\uc815\uc774 \uc644\ub8cc\ub418\uc5c8\uc2b5\ub2c8\ub2e4.":"All measurements completed.","\uc911\uc9c0 \uc694\uccad\uc744 \uc804\ub2ec\ud588\uc2b5\ub2c8\ub2e4. \ucd9c\ub825 \uc885\ub8cc\uc640 \ud30c\uc77c \uc800\uc7a5\uc774 \ub05d\ub0a0 \ub54c\uae4c\uc9c0 \uae30\ub2e4\ub824 \uc8fc\uc138\uc694.":"Stop requested. Waiting for output shutdown and result saving.","\uc2dc\ubbac\ub808\uc774\uc158 \uc5f0\uacb0 \ud655\uc778 \uc644\ub8cc. \uc2e4\uc81c \uc7a5\ube44 \uba85\ub839\uc740 \ubcf4\ub0b4\uc9c0 \uc54a\uc558\uc2b5\ub2c8\ub2e4.":"Simulation connection check complete. No hardware commands were sent.","\uc7a5\ube44 \uac80\uc0c9\uc774 \uc644\ub8cc\ub418\uc5c8\uc2b5\ub2c8\ub2e4.":"Instrument discovery completed.","\uc2a4\uc704\uce6d \ub9e4\ud2b8\ub9ad\uc2a4 \uc791\uc5c5\uc774 \uc644\ub8cc\ub418\uc5c8\uc2b5\ub2c8\ub2e4.":"Switching matrix operation completed."};
    if(Object.prototype.hasOwnProperty.call(legacy,text)) return legacy[text];
    let translated=text;
    translated=translated.replace(" \uce21\uc815 \uc2dc\uc791 ("," measurement started (");
    translated=translated.replace(" \uce21\uc815 \uc644\ub8cc"," measurement completed");
    translated=translated.replace("\uce21\uc815 \uacb0\uacfc \uacbd\ub85c: ","Measurement result path: ");
    translated=translated.replace("\uce21\uc815 \uc2e4\ud328: ","Measurement failed: ");
    translated=translated.replace(". \uc218\uc9d1\ub41c \ud3ec\uc778\ud2b8\ub294 CSV\uc5d0 \ubcf4\uc874\ub429\ub2c8\ub2e4.",". Collected points are preserved in the CSV.");
    translated=translated.replace("\uce21\uc815\uc744 \uc2dc\uc791\ud558\uc9c0 \ubabb\ud588\uc2b5\ub2c8\ub2e4: ","Unable to start measurement: ");
    translated=translated.replace("\uc5f0\uacb0 \uc791\uc5c5\uc744 \uc2dc\uc791\ud558\uc9c0 \ubabb\ud588\uc2b5\ub2c8\ub2e4: ","Unable to start connection task: ");
    return translated;
  }
  function errorText(error) { return englishMessage(error instanceof Error ? error.message : String(error)); }
  function toast(message, error=false) {
    const node = $('toast');
    node.textContent = message;
    node.classList.toggle('error',error);
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, error ? 6500 : 3300);
  }
  async function api(path, body) {
    const options = {cache:'no-store'};
    if (body !== undefined) {
      options.method = 'POST';
      options.headers = {'Content-Type':'application/json','X-LGAD-Token':csrfToken};
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    let result;
    try { result = await response.json(); }
    catch { throw new Error('Unable to read the server response. Check the connection.'); }
    if (!response.ok) throw new Error(typeof result.error === 'string' ? result.error : `Request failed (${response.status})`);
    return result;
  }
  async function mutate(path, body) {
    if (mutationPending) return null;
    mutationPending = true;
    renderControls();
    try {
      const result = await api(path, body);
      if (result && typeof result.status === 'string') state = result;
      else state = await api('/api/state');
      render();
      return state;
    } catch (error) { toast(errorText(error), true); return null; }
    finally { mutationPending = false; renderControls(); schedulePoll(100); }
  }
  async function openResultDirectory(resultPath) {
    if (!serverOnline || openingResultDirectory || !resultPath) return;
    openingResultDirectory = true;
    renderControls();
    try {
      await api('/api/open-result-directory', {result_path:resultPath});
      toast('Result directory opened.');
    } catch (error) {
      toast(errorText(error), true);
    } finally {
      openingResultDirectory = false;
      renderControls();
    }
  }
  function readConfig() {
    const result = {kind:chosenKind(),mode:chosenMode(),selection_mode:selectionMode,targets:[...selected].sort((a,b)=>a-b)};
    for (const name of fieldNames) {
      const field = $(name);
      result[name] = nullableNumbers.has(name) ? field.value.trim()===''?null:Number(field.value) : name === 'cv_hold_voltages' ? parseHoldVoltages(field.value) : field.type === 'checkbox' ? field.checked : numericFields.has(name) ? Number(field.value) : field.value.trim();
    }
    if (chosenKind() === 'CV' && $('pau_enabled').checked) result.current_compliance = Number($('cv_current_compliance').value);
    if (chosenKind() !== 'CV') result.cv_acquisition = 'sweep';
    if (qcSelected()) {result.cv_acquisition='sweep';if(chosenKind()==='CV')result.frequency=10000;}
    if (selectionMode==='screening') {result.targets=Array.from({length:32},(_,i)=>i);result.cv_acquisition='sweep';}
    if (stabilitySelected()) result.return_sweep = false;
    return result;
  }
  function parseHoldVoltages(value) {
    return String(value).trim().split(/[,;\s]+/).filter(Boolean).map(token=>Number(token.replaceAll('−','-')));
  }
  function migrateDefaultProfile(stored) {
    const settings=stored&&typeof stored==='object'&&!Array.isArray(stored)?{...stored}:{};
    if(settings.ui_defaults_revision===QC_DEFAULTS_REVISION)return settings;
    settings.sweep_profile='qc';settings.cv_acquisition='sweep';settings.frequency=10000;
    const amplitude=Number(settings.ac_level);
    if(!Number.isFinite(amplitude)||amplitude<.001||amplitude>=.6)settings.ac_level=.1;
    for(const name of ['qc_ugl','qc_ufd','qc_ubd']){
      const magnitude=Number(settings[name]);settings[name]=Number.isFinite(magnitude)&&magnitude>0&&magnitude<=1000?magnitude:null;
    }
    settings.ui_defaults_revision=QC_DEFAULTS_REVISION;
    return settings;
  }
  function persistSettings() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify({...readConfig(),ui_defaults_revision:QC_DEFAULTS_REVISION})); }
    catch { /* Private browser sessions may disable local storage. */ }
  }
  function applySettings(values) {
    if (!values || typeof values !== 'object') return;
    if (['IV','CV'].includes(values.kind)) form.querySelector(`input[name="kind"][value="${values.kind}"]`).checked = true;
    if (['simulation','hardware'].includes(values.mode)) $('mode').value = values.mode;
    if (['channel','row','column','screening'].includes(values.selection_mode)) selectionMode = values.selection_mode;
    if (Array.isArray(values.targets)) {
      const limit = selectionMode === 'screening' ? 32 : selectionMode === 'channel' ? 256 : 16;
      selected = new Set(values.targets.filter(x=>Number.isInteger(x)&&x>=0&&x<limit));
    }
    if(selectionMode==='screening')selected=new Set(Array.from({length:32},(_,i)=>i));
    for (const name of fieldNames) {
      if (!(name in values)) continue;
      const field = $(name);
      if(values[name]===null){if(nullableNumbers.has(name))field.value='';continue;}
      if (name === 'cv_hold_voltages' && Array.isArray(values[name])) field.value = values[name].join(', ');
      else if (field.type === 'checkbox') field.checked = values[name] === true;
      else if (['string','number'].includes(typeof values[name])) field.value = values[name];
    }
    if ('current_compliance' in values) {
      const limit = Number(values.current_compliance);
      const allowed = [25e-6,250e-6,2.5e-3,25e-3].find(value=>Math.abs(value-limit) <= value*1e-10);
      $('cv_current_compliance').value = allowed === undefined ? '' : String(allowed);
    }
  }
  function selectedChannels() {
    if (selectionMode === 'screening') return new Set(Array.from({length:256},(_,i)=>i));
    if (selectionMode === 'channel') return new Set(selected);
    const channels = new Set();
    for (const target of selected) for (let i=0;i<16;i++) channels.add(selectionMode==='row' ? target*16+i : i*16+target);
    return channels;
  }
  function targetContains(channel, target, mode) {
    if(mode==='screening') return Number(target)<16?Math.floor(channel/16)===Number(target):channel%16===Number(target)-16;
    return mode === 'row' ? Math.floor(channel/16)===Number(target) : mode === 'column' ? channel%16===Number(target) : channel===Number(target);
  }
  function toggleGroup(target, mode) {
    if (isLocked() || selectionMode==='screening') return;
    if (selectionMode === mode) {
      selected.has(target) ? selected.delete(target) : selected.add(target);
    } else {
      const channels = selectedChannels();
      const group = Array.from({length:16}, (_,i)=>mode==='row'?target*16+i:i*16+target);
      const remove = group.every(channel=>channels.has(channel));
      for (const channel of group) remove ? channels.delete(channel) : channels.add(channel);
      if (selectionMode === 'channel') selected = channels;
      else {
        selected = new Set();
        for (const channel of channels) selected.add(selectionMode==='row'?Math.floor(channel/16):channel%16);
      }
    }
    renderSelection(); renderControls(); persistSettings();
  }
  function createGrid() {
    const grid = $('channel-grid');
    const corner=document.createElement('span'); corner.className='grid-corner'; corner.textContent='R/C'; grid.append(corner);
    for (let col=0;col<16;col++) {
      const header=document.createElement('button'); header.type='button'; header.className='grid-header';header.textContent=String(col).padStart(2,'0');header.title=`Select column ${String(col).padStart(2,'0')}`;header.setAttribute('aria-label',header.title);header.addEventListener('click',()=>toggleGroup(col,'column'));grid.append(header);
    }
    for (let row=0;row<16;row++) {
      const header=document.createElement('button');header.type='button';header.className='grid-header';header.textContent=letters[row];header.title=`Select row ${letters[row]}`;header.setAttribute('aria-label',header.title);header.addEventListener('click',()=>toggleGroup(row,'row'));grid.append(header);
      for (let col=0;col<16;col++) {
        const channel=row*16+col;
        const button=document.createElement('button');button.type='button';button.className='channel-cell';button.textContent=channel;button.title=`${channelName(channel)} · Channel ${channel}`;button.setAttribute('aria-label',button.title);button.setAttribute('aria-pressed','false');
        button.addEventListener('click',()=>{
          if (isLocked() || selectionMode==='screening') return;
          const target=selectionMode==='row'?row:selectionMode==='column'?col:channel;
          selected.has(target)?selected.delete(target):selected.add(target);
          renderSelection();renderControls();persistSettings();
        });
        gridButtons.push(button);grid.append(button);
      }
    }
  }
  function renderSelection() {
    const channels=selectedChannels();
    const runningHere = measurementBusy() && matchesMeasurement(state);
    const completed=(runningHere||previousMeasurement())&&Array.isArray(state.completed_targets)?state.completed_targets:[];
    const active=runningHere?(state.selection_mode==='screening'?state.current_screening_target??(state.current_target===null?null:Number(state.current_target)+(state.current_selection_mode==='column'?16:0)):state.current_target??null):null;
    const activeSelection = state.selection_mode || selectionMode;
    gridButtons.forEach((button,channel)=>{
      button.classList.toggle('is-selected',channels.has(channel));
      button.classList.toggle('is-complete',completed.some(target=>targetContains(channel,target,activeSelection)));
      button.classList.toggle('is-active',active!==null&&targetContains(channel,active,activeSelection));
      button.setAttribute('aria-pressed',String(channels.has(channel)));
      button.disabled=isLocked()||selectionMode==='screening';
    });
    document.querySelectorAll('[data-selection]').forEach(button=>{
      button.classList.toggle('selected',button.dataset.selection===selectionMode);
      button.setAttribute('aria-pressed',String(button.dataset.selection===selectionMode));
    });
    if(selectionMode==='screening'){
      $('selected-count').textContent='16 rows + 16 columns';
      $('target-summary').textContent='32 group measurements · 16 channels per group · inferred screening only';
      return;
    }
    const suffix=selectionMode==='row'?'rows':selectionMode==='column'?'columns':'selected';
    $('selected-count').textContent=`${selected.size} ${suffix}`;
    const names=[...selected].sort((a,b)=>a-b).slice(0,4).map(target=>targetName(target));
    const kind=selectionMode==='row'?'row':selectionMode==='column'?'column':'channel';
    $('target-summary').textContent=selected.size?`${names.join(', ')}${selected.size>4?' …':''} · ${selected.size} ${kind}${selected.size===1?'':'s'} selected${selectionMode!=='channel'?` (${channels.size} channels)`:''}`:'Select a measurement channel.';
  }
  function estimatedPoints() {
    if(qcSelected())return qcPlan?.point_count||qcPlan?.points?.length||0;
    if (stabilitySelected()) {
      const volts = parseHoldVoltages($('cv_hold_voltages').value);
      const repeats = Number($('cv_hold_readings').value);
      return volts.length && volts.every(Number.isFinite) && Number.isInteger(repeats) && repeats > 0 ? volts.length * repeats * 4 : 0;
    }
    const start=Number($('start_voltage').value),end=Number($('end_voltage').value),step=Number($('voltage_step').value);
    if (!Number.isFinite(start+end+step)||step<=0) return 0;
    const count=Math.ceil(Math.abs(end-start)/step)+1;
    return $('return_sweep').checked ? count+Math.ceil(Math.abs(end)/step) : count;
  }
  function scheduleQcPlan() {
    clearTimeout(qcPlanTimer);const request=++qcPlanRequest;
    if(!qcSelected()){qcPlan=null;qcPlanError='';qcPlanPending=false;renderControls();return;}
    qcPlanPending=true;qcPlanError='';renderQcPlan();renderControls();
    qcPlanTimer=setTimeout(async()=>{
      try{
        const value=await api('/api/plan',readConfig());
        if(request!==qcPlanRequest||!qcSelected())return;
        if(!Array.isArray(value.points)||!value.points.length)throw new Error('The QC voltage schedule is empty.');
        qcPlan=value;qcPlanError='';
      }catch(error){if(request===qcPlanRequest){qcPlan=null;qcPlanError=errorText(error);}}
      finally{if(request===qcPlanRequest){qcPlanPending=false;renderQcPlan();renderControls();renderMetrics();renderCharts();}}
    },220);
  }
  function renderQcPlan() {
    if(!qcSelected())return;
    const status=$('qc-plan-status');status.textContent=qcPlanPending?'Checking QC schedule…':qcPlanError||`${qcPlan?.point_count??qcPlan?.points?.length??0} voltage points · manual step and settling fields are ignored`;
    status.classList.toggle('plan-invalid',Boolean(qcPlanError));
    $('sweep-summary').textContent=status.textContent;
    const body=$('qc-schedule-body');body.replaceChildren();
    const groups=[];
    for(const point of qcPlan?.schedule||[]){
      const key=JSON.stringify([point.segment,point.step,point.settle_time,point.max_rate]);const previous=groups.at(-1);
      if(previous?.key===key)previous.end=point.voltage;else groups.push({key,...point,start:previous?.end??point.voltage,end:point.voltage});
    }
    for(const group of groups){const row=document.createElement('tr');for(const value of [String(group.segment||'Sweep').replaceAll('_',' '),`${group.start} → ${group.end}`,group.step??'—',group.settle_time??'—',group.max_rate??'—'])appendCell(row,String(value));body.append(row);}
    const reference=qcPlan?.qc_reference;
    const pages=reference?.pages?.[chosenKind()]??reference?.pages;
    $('qc-reference').textContent=reference?[reference.source,reference.date,pages?`Page ${Array.isArray(pages)?pages.join(', '):pages}`:'','Rate cap applies to command dispatch; physical slew is not verified.'].filter(Boolean).join(' · '):'';
  }
  function renderForm() {
    const cv=chosenKind()==='CV', stability=stabilitySelected(),qc=qcSelected();
    $('qc-fields').hidden=!qc;$('qc-ugl-field').hidden=!cv;$('qc-ubd-field').hidden=cv;$('qc-cv-help').hidden=!cv;
    $('qc_ugl').required=qc&&cv;$('qc_ufd').required=qc;$('qc_ubd').required=qc&&!cv;
    $('screening-selection-help').hidden=selectionMode!=='screening';$('screening-current-field').hidden=cv;$('screening-current-help').hidden=cv;
    if(qc&&cv)$('frequency').value='10000';
    $('cv-fields').hidden=!cv; $('compliance-field').hidden=cv; $('cv-compliance-field').hidden=!cv; $('smu-field').hidden=cv;$('lcr-field').hidden=!cv;
    $('current_compliance').required=!cv;
    $('cv_current_compliance').required=cv&&$('pau_enabled').checked;
    $('cv-sweep-controls').hidden=stability;
    $('settle_time').closest('label').hidden=qc;
    $('cv-stability-controls').hidden=!stability;
    $('cv_acquisition').closest('label').hidden=qc||selectionMode==='screening';
    $('voltage-range-fields').hidden=stability||qc;
    $('voltage-step-field').hidden=stability||qc;
    $('return-sweep-field').hidden=stability;
    $('start_voltage').required=!stability&&!qc; $('end_voltage').required=!stability&&!qc; $('voltage_step').required=!stability&&!qc;
    $('cv-selection-notice').hidden=stabilitySelectionValid();
    $('plot-subtitle').textContent=stability?'Fixed-bias readings · compare one condition at a time':cv?'Capacitance–voltage characteristics':'Current–voltage characteristics';
    $('plot-a-title').textContent=cv?'Capacitance':'SMU current';$('plot-b-title').textContent=cv?'Parallel resistance':'PAU current';
    $('plot-a').setAttribute('aria-label',cv?'Live capacitance and inverse capacitance squared chart; left axis pF, right axis pF⁻²':'Live SMU current chart (µA)');
    $('plot-b').setAttribute('aria-label',cv?'Live resistance chart':'Live PAU current chart (µA)');
    const points=estimatedPoints();
    $('sweep-summary').textContent=qc ? qcPlanPending?'Checking QC schedule…':qcPlanError||`${points.toLocaleString()} voltage points per group · QC preset timing` : stability ? `${points.toLocaleString()} points · ${parseHoldVoltages($('cv_hold_voltages').value).join(', ')} V · 4 conditions` : `${points.toLocaleString()} points · ${$('start_voltage').value} → ${$('end_voltage').value} V${$('return_sweep').checked?' · return':''}`;
    renderQcPlan();
    const simulation=chosenMode()==='simulation';
    $('output-preview').textContent=simulation?'Simulation saves its own session folder. The directory above is used for hardware results.':'Hardware results are grouped by date and sensor.';
    $('instrument-mode').textContent=simulation?'Simulation':'Hardware';
    $('mode-caption').textContent=simulation?'Simulation · no instrument output':'Hardware · physical instrument control';
    let notice='';
    if (!simulation&&!config.hardware_enabled) notice='This server is running in simulation mode. Hardware control is disabled.';
    else if (!simulation&&!config.engine_available) notice='The LGAD measurement engine was not found. Check its server path.';
    $('hardware-notice').textContent=notice;$('hardware-notice').hidden=!notice;
    renderMetrics();renderOutput();renderSelection();renderDevices();renderControls();renderCharts();
  }
  function displayStatus(status) { return statusNames[status] || status || 'Idle'; }
  function measurementBusy() { return state.busy && state.operation === 'measurement'; }
  function renderControls() {
    const locked=isLocked();
    document.querySelectorAll('[data-resume-run]').forEach(button=>{
      button.disabled=locked||!serverOnline||button.dataset.resumeMode==='hardware'&&(!config.hardware_enabled||!config.engine_available);
    });
    for (const control of form.elements) control.disabled=locked;
    $('open-result-directory').disabled = !serverOnline || openingResultDirectory || !$('result_path').value.trim();
    $('open-run-folder').disabled = !serverOnline || openingResultDirectory || !runOutputPath;
    $('mode').disabled=locked;
    document.querySelectorAll('[data-selection],.grid-header,#select-all,#clear-all,#check-matrix,#reset-matrix').forEach(button=>{button.disabled=locked;});
    gridButtons.forEach(button=>{button.disabled=locked||selectionMode==='screening';});
    if(selectionMode==='screening')document.querySelectorAll('.grid-header,#select-all,#clear-all').forEach(button=>{button.disabled=true;});
    if (!locked) {
      const pauDisabled=!$('pau_enabled').checked;
      $('current_compliance').disabled=chosenKind()==='CV';
      $('cv_current_compliance').disabled=chosenKind()!=='CV'||pauDisabled;
      if(qcSelected()){
        for(const key of ['start_voltage','end_voltage','voltage_step','settle_time','cv_acquisition'])$(key).disabled=true;
        $('frequency').disabled=chosenKind()==='CV';
      }
      $('pau_resource').disabled=pauDisabled;
      document.querySelector('[data-instrument="pau"]').disabled=pauDisabled;
      if (chosenMode()==='hardware'&&(!config.hardware_enabled||!config.engine_available)) {
        document.querySelectorAll('.discover,#check-matrix,#reset-matrix').forEach(button=>{button.disabled=true;});
      }
    }
    const hardwareBlocked=chosenMode()==='hardware'&&(!config.hardware_enabled||!config.engine_available);
    $('cv-selection-notice').hidden=stabilitySelectionValid();
    const screeningAssignmentMissing=selectionMode==='screening'&&chosenKind()==='IV'&&$('screening_current_channel').value==='unassigned';
    $('start-button').disabled=locked||!serverOnline||hardwareBlocked||selected.size===0||!stabilitySelectionValid()||qcSelected()&&(qcPlanPending||!qcPlan||Boolean(qcPlanError))||screeningAssignmentMissing;
    $('stop-button').disabled=!measurementBusy()||mutationPending||state.status==='stopping';
    $('start-label').textContent=chosenMode()==='simulation'?'Start simulation':'Start measurement';
    $('stop-label').textContent=measurementBusy()&&state.measurement_system==='single_pad'?'Stop active measurement':'Stop measurement';
    renderRunStatus(hardwareBlocked);
  }
  function renderOutput() {
    const active = measurementBusy() && matchesMeasurement(state);
    const last = state.history?.find(item=>matchesMeasurement(item) && item.result_path && ['completed','stopped','failed','interrupted'].includes(item.status));
    runOutputPath = active ? state.result_path : last?.result_path || '';
    $('run-output').hidden = !runOutputPath;
    $('run-output-label').textContent = active ? 'Run folder' : 'Last run folder';
    $('run-output-path').textContent = runOutputPath;
  }
  function renderDevices() {
    const simulation=chosenMode()==='simulation';
    const viewMatches=state.mode===chosenMode();
    for (const instrument of ['smu','pau','lcr']) {
      const device=viewMatches?state.devices?.[instrument]:null;
      const node=$(`${instrument}-device-status`);
      if (!node) continue;
      const resource=$(`${instrument}_resource`);
      if (serverOnline && pendingDiscovery===instrument && !state.busy && device?.resource && device?.identity) {
        resource.value=device.resource;
        pendingDiscovery=null;persistSettings();
      }
      const applies=device && (device.resource || '')===resource.value.trim();
      const enabled=instrument!=='pau'||$('pau_enabled').checked;
      const connected=enabled&&applies&&['connected','ready','found','ok'].includes(String(device.status).toLowerCase());
      node.textContent=!enabled?'Disabled':simulation?'Simulated':connected?(serverOnline?'Verified':'Last verified'):applies&&device.status==='error'?'Error':'Unchecked';
      node.classList.toggle('connected',!simulation&&connected&&serverOnline);
      node.classList.toggle('device-error',node.textContent==='Error');
      node.title=connected?device.identity||'':'';
    }
    for (const name of ['gateway','pico']) {
      const device=viewMatches?state.devices?.[name]:null;
      const raw=typeof device==='string'?device:device?.status;
      const connected=['connected','ready','ok'].includes(String(raw).toLowerCase());
      $(`${name}-status`).textContent=simulation?'Simulated':connected?(serverOnline?'Connected':'Last verified'):raw==='disconnected'?'Disconnected':raw==='error'?'Error':'Unchecked';
      $(`${name}-dot`).classList.toggle('online',!simulation&&connected&&serverOnline);
    }
  }
  function timestamp(value) {
    if (!value) return null;
    const date=new Date(typeof value==='number'&&value<1e12?value*1000:value);
    return Number.isNaN(date.getTime())?null:date;
  }
  function renderElapsed() {
    const active=measurementBusy(),run=active?state:previousMeasurement();
    const start=timestamp(run?.started_at || run?.created_at),end=timestamp(run?.ended_at);
    const seconds=start && (active||end)?Math.max(0,Math.floor(((active?new Date():end)-start)/1000)):0;
    $('elapsed').replaceChildren(document.createTextNode(`${String(Math.floor(seconds/60)).padStart(2,'0')}:${String(seconds%60).padStart(2,'0')}`));
    const unit=document.createElement('small');unit.textContent=' min:sec';$('elapsed').append(unit);
  }
  function engineering(value,unit='',decimals=3) {
    if (value===null||value===undefined||!Number.isFinite(Number(value))) return `—${unit?' '+unit:''}`;
    const number=Number(value),absolute=Math.abs(number);
    const scales=[[1e9,'G'],[1e6,'M'],[1e3,'k'],[1,''],[1e-3,'m'],[1e-6,'µ'],[1e-9,'n'],[1e-12,'p'],[1e-15,'f']];
    if (number===0) return `0 ${unit}`;
    const scale=scales.find(([size])=>absolute>=size)||scales[scales.length-1];
    return `${Number((number/scale[0]).toPrecision(decimals))} ${scale[1]}${unit}`;
  }
  function currentReadout(amps) {
    if (!Number.isFinite(amps)) return '— µA';
    return `${Number((amps * MICROAMPS_PER_AMP).toPrecision(4))} µA`;
  }
  function relevantPoints() {
    const matching=measurementBusy()?matchesMeasurement(state):previousMeasurement();
    return matching&&Array.isArray(state.points)?state.points:[];
  }
  function renderMetrics() {
    const active=measurementBusy(),showRun=active||previousMeasurement();
    const single=active&&state.measurement_system==='single_pad';
    const target=showRun?activeTarget():null;
    const valid=target!==null&&target!==undefined&&target>=0;
    const targetLabel=valid?(single?`Pad ${state.pad_name||'1'}`:targetName(target,state.selection_mode||selectionMode)):'';
    $('active-channel').replaceChildren(document.createTextNode(targetLabel||'—'));
    const small=document.createElement('span');small.textContent=single?' / single':valid&&state.selection_mode&&state.selection_mode!=='channel'?' / group':' / 256';$('active-channel').append(small);
    const points=showRun&&Array.isArray(state.points)?state.points:[],last=points.at(-1);
    const voltage=last?.voltage_measured ?? last?.voltage;
    $('live-voltage').textContent=Number.isFinite(voltage)?voltage.toFixed(1):'—';
    $('point-progress').textContent=showRun?(state.point_index||points.length||0):0;
    const totalPoints=(showRun&&state.total_points)||estimatedPoints();
    $('point-total').textContent=` / ${totalPoints||'—'} points`;
    const targets=(showRun&&state.total_targets)||selected.size;
    const fraction=showRun?Math.min(1,(state.point_count||0)/(Math.max(1,totalPoints)*Math.max(1,targets))):0;
    $('run-progress-bar').style.width=`${fraction*100}%`;
    renderElapsed();
  }
  function renderRunStatus(hardwareBlocked) {
    const active=measurementBusy(), previous=previousMeasurement();
    const status=state.busy?state.status:previous?.status||'idle';
    const kind=(active?state.kind:chosenKind())==='CV'?'C–V':'I–V';
    const environment=(active?state.mode:chosenMode())==='simulation'?'Simulation':'Hardware';
    const single=active && state.measurement_system==='single_pad';
    const target=activeTarget();
    const targetLabel=target==null?'':single?`Pad ${state.pad_name||'1'}`:targetName(target,state.selection_mode||selectionMode);
    const completed=Array.isArray(state.completed_targets)?state.completed_targets.length:0;
    const group=selectionMode==='channel'?'pixel':selectionMode;
    const selection=selected.size?`${selected.size} ${group}${selected.size===1?'':'s'} selected`:'Select a measurement target';
    let runTitle='Ready to measure';
    let runDetail=`${kind} · ${selection}${environment==='Simulation'?' · no instrument output':''}`;
    if (!serverOnline) {
      runTitle='Server disconnected';
      runDetail='Waiting for the local measurement server.';
    } else if (active) {
      runTitle=`${single?'Single pad':'Matrix'} ${kind} · ${displayStatus(status)}`;
      runDetail=`${environment} · ${targetLabel?targetLabel+' · ':''}${completed} / ${state.total_targets||0} targets${status==='stopping'?' · waiting for output shutdown':''}`;
    } else if (state.busy && state.operation==='resistance') {
      runTitle='Measuring resistance';
      runDetail='The WK43100 will be available when this measurement finishes.';
    } else if (state.busy) {
      runTitle=displayStatus(status);
      runDetail='Measurement controls unlock when the connection operation finishes.';
    } else if (hardwareBlocked) {
      runTitle='Hardware unavailable';
      runDetail=$('hardware-notice').textContent;
    } else if (qcSelected()&&(qcPlanPending||qcPlanError||!qcPlan)) {
      runTitle=qcPlanPending?'Checking QC schedule':'QC settings need attention';
      runDetail=qcPlanPending?'The voltage schedule is being validated.':qcPlanError||'Enter the required sensor-reference voltages.';
    } else if (selectionMode==='screening'&&chosenKind()==='IV'&&$('screening_current_channel').value==='unassigned') {
      runTitle='Assign the COM current channel';
      runDetail='Choose PAU or SMU according to the selected-COM wiring.';
    } else if (!stabilitySelectionValid()) {
      runTitle='Select one pixel';
      runDetail='Fixed-bias comparison requires exactly one pixel in Pixel mode.';
    } else if (state.mode===chosenMode() && state.status==='failed' && state.error && (!state.run_id || (previous && previous.error!==state.error))) {
      runTitle='Connection operation failed';
      runDetail=englishMessage(state.error);
    } else if (previous) {
      runTitle=status==='failed'?'Measurement failed':`Measurement ${displayStatus(status).toLowerCase()}`;
      runDetail=englishMessage(previous.error)||previous.stop_reason||`${kind} · ${environment} · ${state.point_count||0} points saved`;
    }
    $('run-dot').className=`status-dot ${state.busy&&serverOnline?'running':!serverOnline||hardwareBlocked||status==='failed'?'failed':''}`;
    if ($('run-message').textContent!==runTitle) $('run-message').textContent=runTitle;
    if ($('run-detail').textContent!==runDetail) $('run-detail').textContent=runDetail;
    $('run-detail').title=runDetail;
  }
  function renderLogs() {
    const logs=Array.isArray(state.logs)?state.logs:[];
    const key=JSON.stringify(logs);
    if(key===lastLogsKey)return;lastLogsKey=key;
    const node=$('status-log'),atBottom=node.scrollHeight-node.scrollTop-node.clientHeight<35;
    node.replaceChildren();$('log-count').textContent=logs.length;
    if(!logs.length){const empty=document.createElement('div');empty.className='log-placeholder';empty.textContent='Measurement and connection events appear here.';node.append(empty);return;}
    for(const log of logs){
      const line=document.createElement('div');line.className='log-entry';
      const time=document.createElement('span');time.className='log-time';const date=timestamp(log.time);time.textContent=date?date.toLocaleTimeString('en-GB',{hour12:false}):String(log.time||'').slice(0,8);
      const level=document.createElement('span');const severity=String(log.level||'info').toLowerCase();level.className=`log-level ${severity}`;level.textContent=severity.toUpperCase();
      const message=document.createElement('span');message.className='log-message';message.textContent=englishMessage(log.message);
      line.append(time,level,message);node.append(line);
    }
    if(atBottom)node.scrollTop=node.scrollHeight;
  }
  function appendCell(row,text,className='') {const cell=document.createElement('td');cell.textContent=text;cell.className=className;row.append(cell);return cell;}
  function canResumeRun(item) {
    const saved=item?.config;
    return Boolean(saved&&typeof saved==='object'&&!Array.isArray(saved)&&
      typeof item.id==='string'&&/^[0-9a-f-]{1,80}$/.test(item.id)&&
      ['failed','stopped','interrupted'].includes(item.status)&&
      (saved.measurement_system||'matrix')==='matrix'&&(item.measurement_system||'matrix')==='matrix'&&
      ['IV','CV'].includes(saved.kind)&&(!item.kind||item.kind===saved.kind)&&
      ['hardware','simulation'].includes(saved.mode)&&(!item.mode||item.mode===saved.mode)&&
      ['channel','row','column','screening'].includes(saved.selection_mode)&&
      (!item.selection_mode||item.selection_mode===saved.selection_mode)&&
      (saved.cv_acquisition||'sweep')==='sweep'&&Array.isArray(saved.targets)&&saved.targets.length);
  }
  function resumeRunTitle(item) {
    const saved=item.config,format=value=>value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value))?String(Number(Number(value).toPrecision(5))):'not recorded';
    const mode={channel:'Pixel',row:'row',column:'column',screening:'row + column'}[saved.selection_mode];
    const lines=[`Resume ${saved.mode} ${saved.kind==='CV'?'C–V':'I–V'} ${mode} scan for ${saved.sensor_name||item.sensor_name||'sensor'}.`,
      `Saved run: ${item.created_at||item.id}; ${item.completed_count??'unknown'} completed targets, ${item.point_count??'unknown'} saved points.`,
      'Uses the saved conditions. Completed data are retained in a new result; the server validates which targets remain.'];
    if(saved.sweep_profile==='qc'){
      const nominals=saved.kind==='CV'?`|Ugl| ${format(saved.qc_ugl)} V, |Ufd| ${format(saved.qc_ufd)} V`:`|Ufd| ${format(saved.qc_ufd)} V, |UBD| ${format(saved.qc_ubd)} V`;
      const end=saved.kind==='CV'&&Number.isFinite(saved.qc_ufd)?-(saved.qc_ufd+10):saved.kind==='IV'&&Number.isFinite(saved.qc_ubd)?-saved.qc_ubd:null;
      lines.push(`QC: ${nominals}; endpoint ${format(end)} V.`);
    }else lines.push(`Manual: ${format(saved.start_voltage)} to ${format(saved.end_voltage)} V, step ${format(saved.voltage_step)} V.`);
    if(saved.kind==='CV')lines.push(`LCR: ${format(saved.frequency)} Hz, AC ${format(saved.ac_level)} V, ${saved.lcr_speed||'saved speed'}.`);
    lines.push(`Current limit: ${format(saved.current_compliance==null?null:Number(saved.current_compliance)*1e6)} µA.`);
    return lines.join('\n');
  }
  async function resumeSavedRun(item) {
    if(!canResumeRun(item)||isLocked()||!serverOnline)return null;
    if(item.config.mode==='hardware'&&(!config.hardware_enabled||!config.engine_available))return null;
    // The POST carries only the source identity. The server derives acquisition
    // conditions, complete grids and remaining targets from the saved files.
    const result=await mutate('/api/resume',{run_id:item.id});
    if(!result)return null;
    const created=result.history?.find(run=>run.id===result.run_id)?.config;
    const restored=created||{...item.config,targets:result.targets||item.config.targets};
    applySettings(restored);persistSettings();renderForm();scheduleQcPlan();render();
    toast(`Resuming ${restored.sensor_name||item.sensor_name||'sensor'} from saved conditions. Original data are preserved.`);
    return result;
  }
  function renderHistory() {
    const history=Array.isArray(state.history)?state.history:[];
    const key=JSON.stringify(history);if(key===lastHistoryKey)return;lastHistoryKey=key;
    $('result-count').textContent=`${history.length} sessions`;
    const body=$('results-body');body.replaceChildren();
    if(!history.length){const row=document.createElement('tr');const cell=appendCell(row,'No saved measurements. Start your first run.','empty-results');cell.colSpan=7;body.append(row);return;}
    for(const item of history.slice(0,20)){
      const row=document.createElement('tr');
      const sensor=appendCell(row,item.sensor_name||'sensor','sensor-cell');const kind=document.createElement('span');kind.textContent=item.kind||'IV';sensor.append(kind);
      const simulation=item.simulation===true||item.mode==='simulation';appendCell(row,simulation?'Simulation':'Hardware','result-environment');
      appendCell(row,`${item.target_count??'—'} ${item.target_count===1?'target':'targets'}`);appendCell(row,Number(item.point_count||0).toLocaleString());
      const status=appendCell(row,'');const badge=document.createElement('span');badge.className=`status-pill ${item.status||'idle'}`;badge.textContent=displayStatus(item.status);status.append(badge);
      const date=timestamp(item.created_at);appendCell(row,date?date.toLocaleString('en-GB',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'—');
      const download=appendCell(row,'','align-right');const link=document.createElement('a');link.href=`/api/results/${encodeURIComponent(item.id)}/download`;link.className='download-link';link.setAttribute('download','');link.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m-4-4 4 4 4-4M5 16v5h14v-5"/></svg>';link.append(document.createTextNode('CSV'));link.setAttribute('aria-label',`${item.sensor_name||'sensor'} ${item.kind||'IV'} CSV download`);download.append(link);
      if (Number(item.cv_reading_count)>0) {
        const raw=document.createElement('a');raw.href=`/api/results/${encodeURIComponent(item.id)}/readings`;raw.className='download-link raw-readings-link';raw.setAttribute('download','');raw.textContent='Raw readings';raw.setAttribute('aria-label',`${item.sensor_name||'sensor'} raw C–V readings CSV download`);download.append(raw);
      }
      if(canResumeRun(item)){
        const resume=document.createElement('button');resume.type='button';resume.className='button compact resume-run-button';resume.textContent='Resume';
        resume.dataset.resumeRun=item.id;resume.dataset.resumeMode=item.config.mode;resume.setAttribute('data-resume-run',item.id);
        resume.setAttribute('aria-label',`Resume ${item.config.mode} ${item.config.kind} ${item.sensor_name||item.config.sensor_name||'sensor'} scan${item.created_at?` from ${item.created_at}`:''}`);
        resume.title=resumeRunTitle(item);resume.disabled=isLocked()||!serverOnline||item.config.mode==='hardware'&&(!config.hardware_enabled||!config.engine_available);
        resume.addEventListener('click',()=>resumeSavedRun(item));download.append(resume);
      }
      body.append(row);
    }
  }
  function screeningPanelVisible() {
    return selectionMode==='screening'||chosenKind()==='CV'&&['row','column'].includes(selectionMode);
  }
  function screeningRunCandidates(history, active, kind, environment) {
    const items=[...(history||[])];
    if(active?.run_id){const old=items.find(item=>item.id===active.run_id);items.unshift({...old,...active,id:active.run_id});}
    const seen=new Set();return items.filter(run=>{
      if(!run?.id||seen.has(run.id))return false;seen.add(run.id);
      return run.measurement_system!=='single_pad'&&run.kind===kind&&run.mode===environment&&
        (kind==='CV'?['row','column','screening'].includes(run.selection_mode):run.selection_mode==='screening');
    });
  }
  function screeningSources(){return screeningRunCandidates(state.history,state,chosenKind(),chosenMode());}
  function screeningRunRecord() {
    if(!screeningPanelVisible())return null;
    const items=screeningSources();
    if(screeningChosenRunId){const chosen=items.find(item=>item.id===screeningChosenRunId);if(chosen)return chosen;screeningChosenRunId='';}
    return items.find(item=>item.id===state.run_id&&item.selection_mode===selectionMode)||
      items.find(item=>item.selection_mode===selectionMode)||items[0]||null;
  }
  function screeningSourceLabel(run) {
    const scan={screening:'row + column',row:'rows',column:'columns'}[run.selection_mode]||run.selection_mode;
    return `${run.sensor_name||'sensor'} · ${scan} · ${String(run.created_at||run.id).replace('T',' ').slice(0,19)} · ${run.sweep_profile||run.config?.sweep_profile||'manual'} · ${displayStatus(run.status)}`;
  }
  function renderScreeningSources() {
    const items=screeningSources(),key=items.map(run=>`${run.id}|${screeningSourceLabel(run)}`).join(';');
    if(screeningSourceKey!==key){
      const select=$('screening-source');select.replaceChildren();
      const latest=document.createElement('option');latest.value='';latest.textContent=items.length?'Latest matching scan':'No group scans yet';select.append(latest);
      for(const run of items){const option=document.createElement('option');option.value=run.id;option.textContent=screeningSourceLabel(run);select.append(option);}
      screeningSourceKey=key;
    }
    $('screening-source').value=screeningChosenRunId;
  }
  function screeningFinite(value) {return value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value));}
  function screeningVglView(){return chosenKind()==='CV'&&$('screening-view').value!=='bias';}
  function screeningComparisonVoltage(){return screeningVglView()?0:Number($('screening-voltage').value);}
  function screeningVoltage(value){return screeningFinite(value)?`${Number(Number(value).toPrecision(4))} V`:'—';}
  function screeningValue(value) {
    if(!screeningFinite(value))return '—';
    return `${Number((Number(value)*(screeningData?.unit==='A'?1e6:1e12)).toPrecision(4))} ${screeningData?.unit==='A'?'µA':'pF'}`;
  }
  function screeningFitGroups(axis){return screeningData?.cv_analysis?.[axis==='row'?'rows':'columns']||[];}
  function screeningFitStats(axis) {
    const groups=screeningFitGroups(axis),summary=screeningData?.cv_analysis?.distributions?.[axis]||{},available=groups.filter(group=>screeningFinite(group.vgl));
    return `${available.length} / ${groups.length} fits · mean ${screeningVoltage(summary.mean)} · sample SD ${screeningVoltage(summary.std)} · ${summary.valid_count||0} valid · ${summary.provisional_count||0} provisional · ${summary.unavailable_count||0} unavailable`;
  }
  async function loadScreening(force=false) {
    const run=screeningRunRecord();if(!run||state.busy&&run.id===state.run_id)return;
    const voltage=screeningComparisonVoltage();
    if(!Number.isFinite(voltage)||voltage>0){screeningError='Enter a finite, nonpositive comparison voltage.';renderScreening();return;}
    const key=`${run.id}|${voltage}|${run.point_count||0}|${run.status}`;
    if(!force&&(screeningPending||screeningKey===key))return;
    const request=++screeningRequest;screeningKey=key;screeningPending=true;screeningError='';renderScreening();
    try{const result=await api(`/api/screening/${encodeURIComponent(run.id)}?voltage=${encodeURIComponent(voltage)}`);if(request===screeningRequest)screeningData=result;}
    catch(error){if(request===screeningRequest){screeningData=null;screeningError=errorText(error);}}
    finally{if(request===screeningRequest){screeningPending=false;renderScreening();}}
  }
  async function handleScreeningViewChange() {
    // Vgl requests use a neutral bias; the bias view must fetch its own value.
    // Invalidate any prior request so a slow response cannot restore that view.
    screeningRequest++;screeningPending=false;screeningKey='';screeningError='';screeningData=null;
    const run=screeningRunRecord();
    if(!run||state.busy&&run.id===state.run_id){renderScreening();return;}
    await loadScreening(true);
  }
  function renderScreening() {
    const panel=$('screening-results');panel.hidden=!screeningPanelVisible();$('screening-shortcut').hidden=panel.hidden;if(panel.hidden)return;
    const run=screeningRunRecord(),id=run?.id||'',vgl=screeningVglView();renderScreeningSources();
    if(screeningRunId!==id){
      screeningRunId=id;screeningData=null;screeningKey='';screeningError='';screeningRequest++;screeningPending=false;screeningSelectedCell=null;
      const endpoint=run?.config?.end_voltage??run?.end_voltage??(qcSelected()?qcBounds().end:Number($('end_voltage').value));
      if(Number.isFinite(Number(endpoint)))$('screening-voltage').value=String(endpoint);
    }
    const running=Boolean(run&&state.busy&&run.id===state.run_id);
    $('screening-update').disabled=!run||running||screeningPending;$('screening-voltage').disabled=running||screeningPending;
    $('screening-source').disabled=screeningPending;$('screening-view-label').hidden=chosenKind()!=='CV';$('screening-bias-controls').hidden=vgl;
    $('screening-subtitle').textContent=vgl?'Gain-layer depletion from measured row / column C–V curves':'Measured groups and inferred suspect scores';
    $('screening-status').textContent=running?'This scan is active. Saved group analysis becomes available when acquisition stops.':screeningPending?'Reading saved group curves…':screeningError||(!run?'Select or acquire a row / column scan to show its distribution.':screeningData?`${screeningSourceLabel(run)}. ${vgl?'Vgl uses each complete outward curve; provisional fits remain flagged.':'One common commanded bias is used for all groups.'}`:'Reading saved group curves…');
    $('screening-environment').textContent=screeningData?.simulation?'Simulation':run?.mode==='hardware'?'Hardware':'';
    const rows=vgl?screeningFitGroups('row'):screeningData?.rows||[],columns=vgl?screeningFitGroups('column'):screeningData?.columns||[];
    const available=group=>screeningFinite(vgl?group.vgl:group.value);
    $('screening-row-count').textContent=`Rows: ${rows.filter(available).length} / 16${vgl?' Vgl fits':''}`;
    $('screening-column-count').textContent=`Columns: ${columns.filter(available).length} / 16${vgl?' Vgl fits':''}`;
    $('screening-metric').textContent=vgl?'Effective group |Vgl| · V':screeningData?`${screeningData.metric||'Group value'}${screeningData.kind==='IV'?` · ${String(screeningData.current_channel||'unassigned').toUpperCase()}`:''}`:'—';
    $('screening-bias-readout').textContent=screeningData&&screeningFinite(screeningData.voltage)?`Commanded bias: ${screeningData.voltage} V`:'';
    $('screening-value-heading').textContent=vgl?'Vfd · total bias (V)':screeningData?.unit==='A'?'Measured current (µA)':'Measured capacitance (pF)';
    $('screening-table-bias').textContent=vgl?'Vgl (V)':'Commanded bias (V)';$('screening-table-ratio').textContent=vgl?'Fit status':'Relative to median';
    $('screening-group-title').textContent=vgl?'Effective Vgl by row / column':'Measured row / column groups';
    $('screening-group-chart').setAttribute('aria-label',vgl?'Effective Vgl by row and column':'Measured row and column group values');
    $('screening-fit-legend').hidden=!vgl;$('screening-vgl-distributions').hidden=!vgl;
    $('screening-row-stat').textContent=screeningFitStats('row');$('screening-column-stat').textContent=screeningFitStats('column');
    $('screening-map-title').textContent=vgl?'Vgl spatial projection':'Suspect score';$('screening-map-badge').textContent=vgl?'ESTIMATE':'INFERRED';
    const values=$('screening-group-values');values.replaceChildren();
    for(const [groups,prefix] of [[rows,'Row'],[columns,'Column']])for(const group of groups){
      const tr=document.createElement('tr'),cells=vgl?[group.label||`${prefix} ${group.target}`,screeningVoltage(group.vgl),screeningVoltage(group.vfd),group.status||'unavailable',String(group.point_count??'—')]:[group.label||`${prefix} ${group.target}`,screeningFinite(group.voltage)?String(group.voltage):'—',screeningValue(group.value),screeningFinite(group.relative_to_median)?`${Number(Number(group.relative_to_median).toPrecision(4))}×`:'—',String(group.point_count??0)];
      for(const text of cells)appendCell(tr,text);if(vgl){tr.title=(group.flags||[]).join(' · ');tr.className=`screening-fit-${group.status||'unavailable'}`;}values.append(tr);
    }
    const warnings=$('screening-warnings');warnings.replaceChildren();
    const messages=vgl?[...(screeningData?.cv_analysis?.warnings||[]),...(screeningData&&!screeningData.cv_analysis?['Vgl analysis is unavailable from this server. Refresh after the server update.']:[])]:screeningData?.warnings||[];
    for(const text of messages){const line=document.createElement('p');line.textContent=String(text);warnings.append(line);}
    const rank=screeningData?.identifiability;
    $('screening-identifiability').textContent=vgl?'Three-line 1/C² fit · first intersection: Vgl · second: total Vfd. Provisional values are included in the displayed distributions.':rank?`Ideal additive model: ${rank.independent_projections} independent projections, ${rank.unknown_pads} unknown pad values, ${rank.free_dimensions} unresolved degrees of freedom.${screeningData.kind==='CV'?' C–V group capacitance is not guaranteed to be additive.':''}`:'';
    renderScreeningMap();drawScreeningGroups();drawScreeningHistograms();
    if(run&&!running&&!screeningPending&&!screeningKey&&!screeningError)loadScreening();
  }
  function renderScreeningMap() {
    const map=$('screening-score-map');map.replaceChildren();map.setAttribute('role','grid');
    const vgl=screeningVglView(),projection=screeningData?.cv_analysis?.projection,byCell=new Map((projection?.values||[]).map(point=>[`${point.row}:${point.column}`,point]));
    const scores=vgl?Array.from({length:16},(_,row)=>Array.from({length:16},(_,col)=>byCell.get(`${row}:${col}`)?.value)):screeningData?.suspect_scores||[];
    const finite=scores.flat().filter(screeningFinite).map(Number),peak=Math.max(1,...finite),min=finite.length?Math.min(...finite):0,max=finite.length?Math.max(...finite):0;
    map.setAttribute('aria-label',vgl?'Estimated Vgl spatial projection, not individually measured PAD values':'Inferred suspect score from measured row and column groups');
    $('screening-map-scale').hidden=!vgl||!finite.length;$('screening-map-scale').textContent=`Estimate: ${screeningVoltage(min)} – ${screeningVoltage(max)} · ${finite.length} projected locations`;
    const corner=document.createElement('span');corner.className='screening-map-header';corner.textContent='R/C';map.append(corner);
    for(let col=0;col<16;col++){const label=document.createElement('span');label.className='screening-map-header';label.textContent=String(col).padStart(2,'0');map.append(label);}
    for(let row=0;row<16;row++){
      const label=document.createElement('span');label.className='screening-map-header';label.textContent=letters[row];map.append(label);
      for(let col=0;col<16;col++){
        const score=scores[row]?.[col],known=screeningFinite(score),cell=document.createElement('button');cell.type='button';cell.className=`screening-score-cell${known?'':' missing'}`;cell.setAttribute('role','gridcell');
        cell.textContent=known?Number(Number(score).toPrecision(vgl?3:2)).toString():'—';
        const name=`${letters[row]}${String(col).padStart(2,'0')}`;cell.title=`${name} · ${vgl?'Vgl estimate':'inferred suspect score'} ${known?Number(score).toPrecision(4)+(vgl?' V':''):'unavailable'}${vgl?' · not individually measured':''}`;cell.setAttribute('aria-label',cell.title);
        if(known){const heat=vgl?(max>min?(Number(score)-min)/(max-min):.5):peak>1?Math.max(0,Math.min(1,(Number(score)-1)/(peak-1))):0;cell.style.backgroundColor=`hsl(${140-heat*130} 50% ${13+heat*12}%)`;cell.style.borderColor=`hsl(${140-heat*130} 50% 35%)`;}
        cell.addEventListener('click',()=>{screeningSelectedCell=[row,col];renderScreeningCell();});map.append(cell);
      }
    }
    renderScreeningCell();
  }
  function renderScreeningCell() {
    if(!screeningSelectedCell){$('screening-score-detail').textContent=screeningVglView()?'Select a location to inspect its row and column Vgl. The map is an additive estimate, not individual PAD data.':'Select a map cell to inspect its row and column projections.';return;}
    const [row,col]=screeningSelectedCell;
    if(screeningVglView()){
      const r=screeningFitGroups('row').find(g=>Number(g.target)===row),c=screeningFitGroups('column').find(g=>Number(g.target)===col),point=screeningData?.cv_analysis?.projection?.values?.find(p=>p.row===row&&p.column===col);
      $('screening-score-detail').textContent=`${letters[row]}${String(col).padStart(2,'0')} · estimate ${screeningVoltage(point?.value)} · Row ${letters[row]} ${screeningVoltage(r?.vgl)} (${r?.status||'not measured'}) · Column ${String(col).padStart(2,'0')} ${screeningVoltage(c?.vgl)} (${c?.status||'not measured'}). Not individually measured.`;return;
    }
    const score=screeningData?.suspect_scores?.[row]?.[col],known=screeningFinite(score),r=screeningData?.rows?.[row],c=screeningData?.columns?.[col];
    $('screening-score-detail').textContent=`${letters[row]}${String(col).padStart(2,'0')} · inferred score ${known?Number(Number(score).toPrecision(4)):'unavailable'} · Row ${letters[row]} ${screeningValue(r?.value)} · Column ${String(col).padStart(2,'0')} ${screeningValue(c?.value)}. No individual-pad measurement.`;
  }
  function screeningCanvas(id){
    const canvas=$(id),rect=canvas.getBoundingClientRect();if(rect.width<10||rect.height<10)return null;
    const ratio=Math.min(window.devicePixelRatio||1,2),width=rect.width,height=rect.height;canvas.width=Math.round(width*ratio);canvas.height=Math.round(height*ratio);
    const c=canvas.getContext('2d');c.setTransform(ratio,0,0,ratio,0,0);c.clearRect(0,0,width,height);c.font='9px Consolas,monospace';return {c,width,height};
  }
  function drawScreeningGroups() {
    const prepared=screeningCanvas('screening-group-chart');if(!prepared)return;const {c,width,height}=prepared,vgl=screeningVglView();
    const unit=vgl?'V':screeningData?.unit==='A'?'µA':'pF',scale=screeningData?.unit==='A'?1e6:1e12;
    const series=[{groups:vgl?screeningFitGroups('row'):screeningData?.rows||[],color:'#39ff7a'},{groups:vgl?screeningFitGroups('column'):screeningData?.columns||[],color:'#73caff'}];
    const value=group=>screeningFinite(vgl?group?.vgl:group?.magnitude)?Number(vgl?group.vgl:group.magnitude)*(vgl?1:scale):NaN;
    const finite=series.flatMap(set=>set.groups.map(value)).filter(Number.isFinite),min=vgl&&finite.length?Math.min(...finite):0,max=finite.length?Math.max(...finite):1,margin=vgl?Math.max(.1,(max-min)*.15):Math.max(.01,max*.12),low=vgl?min-margin:0,high=max+margin||1,pad={left:55,right:15,top:22,bottom:32},pw=width-pad.left-pad.right,ph=height-pad.top-pad.bottom;
    const x=v=>pad.left+v/15*pw,y=v=>pad.top+(1-(v-low)/(high-low))*ph;c.fillStyle='#8bc79a';c.fillText(vgl?'Effective |Vgl| / V':`|Group value| / ${unit}`,5,11);
    for(let i=0;i<=4;i++){const v=low+(high-low)*i/4,py=y(v);c.strokeStyle='#12301d';c.beginPath();c.moveTo(pad.left,py);c.lineTo(width-pad.right,py);c.stroke();c.textAlign='right';c.fillStyle='#8bc79a';c.fillText(Number(v.toPrecision(4)).toString(),pad.left-6,py+3);}
    c.font='8px Consolas,monospace';for(let i=0;i<16;i++){c.textAlign='center';c.fillText(letters[i],x(i),height-18);c.fillText(String(i).padStart(2,'0'),x(i),height-7);}c.font='9px Consolas,monospace';
    c.strokeStyle='#285d38';c.beginPath();c.moveTo(pad.left,pad.top);c.lineTo(pad.left,height-pad.bottom);c.lineTo(width-pad.right,height-pad.bottom);c.stroke();
    for(const set of series){const indexed=new Map(set.groups.map(g=>[Number(g.axis_index??g.target),g]));c.strokeStyle=set.color;c.lineWidth=1.7;c.beginPath();let started=false;for(let i=0;i<16;i++){const v=value(indexed.get(i));if(!Number.isFinite(v)){started=false;continue;}if(started)c.lineTo(x(i),y(v));else{c.moveTo(x(i),y(v));started=true;}}c.stroke();for(let i=0;i<16;i++){const group=indexed.get(i),v=value(group);if(Number.isFinite(v)){c.beginPath();c.arc(x(i),y(v),vgl&&group.status==='provisional'?3.4:2.5,0,Math.PI*2);c.fillStyle=vgl&&group.status==='provisional'?'#041009':set.color;c.fill();c.strokeStyle=set.color;c.stroke();}}}
    if(!finite.length){c.fillStyle='#8bc79a';c.textAlign='center';c.fillText(vgl?'No identifiable Vgl fits in this scan':'No group values at this bias',width/2,height/2);}
  }
  function drawScreeningHistograms(){
    if(!screeningVglView())return;
    const all=[...screeningFitGroups('row'),...screeningFitGroups('column')].map(g=>g.vgl).filter(screeningFinite).map(Number),min=all.length?Math.min(...all):0,max=all.length?Math.max(...all):1,padding=Math.max(.05,(max-min)*.05),low=min-padding,high=max+padding;
    for(const [axis,color] of [['row','#39ff7a'],['column','#73caff']]){
      const prepared=screeningCanvas(`screening-${axis}-histogram`);if(!prepared)continue;const {c,width,height}=prepared,values=screeningFitGroups(axis).map(g=>g.vgl).filter(screeningFinite).map(Number),pad={left:25,right:10,top:17,bottom:31},pw=width-pad.left-pad.right,ph=height-pad.top-pad.bottom;
      if(!values.length){c.fillStyle='#8bc79a';c.textAlign='center';c.fillText(`No ${axis} Vgl fits`,width/2,height/2);continue;}
      const bins=8,counts=Array(bins).fill(0);for(const value of values)counts[Math.min(bins-1,Math.max(0,Math.floor((value-low)/(high-low)*bins)))]++;
      const peak=Math.max(1,...counts);c.fillStyle=color;counts.forEach((count,index)=>{const h=count/peak*ph;c.globalAlpha=.7;c.fillRect(pad.left+index/bins*pw+1,pad.top+ph-h,pw/bins-2,h);});c.globalAlpha=1;
      c.fillStyle='#8bc79a';c.textAlign='right';c.fillText(String(peak),pad.left-5,pad.top+5);c.fillText('0',pad.left-5,pad.top+ph);c.textAlign='center';for(let i=0;i<3;i++)c.fillText(Number((low+(high-low)*i/2).toPrecision(4)).toString(),pad.left+pw*i/2,height-17);c.fillText('|Vgl| / V',pad.left+pw/2,height-3);c.textAlign='left';c.fillText('Groups',2,10);
    }
  }
  function render(){
    renderMetrics();renderOutput();renderSelection();renderDevices();renderControls();renderLogs();renderHistory();renderCharts();renderScreening();
    if ('run_id' in state) completionCelebration?.update(state, {mode: chosenMode(), kind: chosenKind()});
  }
  function setOnline(online){serverOnline=online;const node=$('server-indicator');node.className=`connection ${online?'online':'offline'}`;node.replaceChildren(document.createElement('i'),document.createTextNode(online?'Local server connected':'Server disconnected'));renderControls();if(!online)renderDevices();}
  function schedulePoll(delay){clearTimeout(pollTimer);pollTimer=setTimeout(poll,delay===undefined?(state.busy?350:1500):delay);}
  async function poll(){
    try{state=await api('/api/state');setOnline(true);render();}
    catch{setOnline(false);}
    finally{schedulePoll();}
  }
  function drawChart(canvas, points, key, color, options={}) {
    const rect=canvas.getBoundingClientRect();if(rect.width<10||rect.height<10)return;
    const ratio=Math.min(window.devicePixelRatio||1,2);
    const width=rect.width,height=rect.height;
    if(canvas.width!==Math.round(width*ratio)||canvas.height!==Math.round(height*ratio)){canvas.width=Math.round(width*ratio);canvas.height=Math.round(height*ratio);}
    const context=canvas.getContext('2d');context.setTransform(ratio,0,0,ratio,0,0);context.clearRect(0,0,width,height);
    const palette=getComputedStyle(document.documentElement);
    const gridColor=palette.getPropertyValue('--chart-grid').trim()||'#12301d';
    const axisColor=palette.getPropertyValue('--chart-axis').trim()||'#285d38';
    const labelColor=palette.getPropertyValue('--chart-label').trim()||'#8bc79a';
    const surfaceColor=palette.getPropertyValue('--surface').trim()||'#07110b';
    const padding={left:52,right:14,top:16,bottom:28};
    const plotWidth=width-padding.left-padding.right,plotHeight=height-padding.top-padding.bottom;
    if(plotWidth<=0||plotHeight<=0)return;
    let start=qcSelected()?qcBounds().start:Number($('start_voltage').value),end=qcSelected()?qcBounds().end:Number($('end_voltage').value);
    if(!Number.isFinite(start))start=0;if(!Number.isFinite(end))end=-100;
    // Keep invalid samples as gaps instead of joining the points around them.
    const valid=points.filter(point=>point.voltage!==null&&point.voltage!==undefined&&Number.isFinite(Number(point.voltage))).map(point=>{
      const raw=point[key]!==null&&point[key]!==undefined&&Number.isFinite(Number(point[key]))?Number(point[key]):NaN;
      return {x:Number(point.voltage),raw,y:raw*(options.scale||1)};
    });
    const log=$('log-scale').checked;
    for(const point of valid)point.y=log?(Math.abs(point.y)>0?Math.log10(Math.abs(point.y)):NaN):point.y;
    const usable=valid.filter(point=>Number.isFinite(point.y));
    let xMin=Math.min(start,end,...usable.map(point=>point.x)),xMax=Math.max(start,end,...usable.map(point=>point.x));
    let xTicks;
    if (options.absoluteVoltage) {
      const peak = Math.max(Math.abs(xMin), Math.abs(xMax)) || 1;
      const roughStep = peak / 5;
      const scale = 10 ** Math.floor(Math.log10(roughStep));
      const step = [1, 2, 2.5, 5, 10].find(factor => factor * scale >= roughStep) * scale;
      const intervals = Math.ceil(peak / step);
      xMin = 0;
      xMax = intervals * step;
      xTicks = Array.from({length: intervals + 1}, (_, index) => index * step);
    } else {
      if (xMin === xMax) {
        xMin -= 1;
        xMax += 1;
      }
      xTicks = Array.from({length: 5}, (_, index) => xMin + (xMax - xMin) * index / 4);
    }
    let yMin=0,yMax=1;
    if(usable.length){yMin=Math.min(...usable.map(point=>point.y));yMax=Math.max(...usable.map(point=>point.y));if(!log){yMin=Math.min(0,yMin);yMax=Math.max(0,yMax);}if(yMin===yMax){const extra=Math.abs(yMin)*.2||1;yMin-=extra;yMax+=extra;}else{const extra=(yMax-yMin)*.13;yMin-=extra;yMax+=extra;}}
    else if(log){yMin=-12;yMax=-6;}
    let yTicks = Array.from({length:5}, (_, i) => yMax - (yMax - yMin) * i / 4);
    if (log) {
      // Tick positions are logarithms, but their labels are values in the axis unit.
      yMin = !usable.length && options.unit === 'µA' ? -6 : Math.floor(yMin);
      yMax = !usable.length && options.unit === 'µA' ? 0 : Math.ceil(yMax);
      const intervals = Math.max(1, Math.floor(plotHeight / 16));
      const step = Math.max(1, Math.ceil((yMax - yMin) / intervals));
      yTicks = [];
      for (let value = yMax; value >= yMin; value -= step) yTicks.push(value);
    }
    const x=value=>padding.left+(value-xMin)/(xMax-xMin)*plotWidth;
    const pointX = point => x(options.absoluteVoltage ? Math.abs(point.x) : point.x);
    const y=value=>padding.top+(1-(value-yMin)/(yMax-yMin))*plotHeight;
    context.font='8px "SFMono-Regular",Consolas,monospace';context.textBaseline='middle';context.lineWidth=1;
    context.textAlign='left';context.fillStyle=labelColor;context.fillText(options.unit||'',8,8);
    for(const value of yTicks){
      const position=y(value);
      context.strokeStyle=gridColor;context.beginPath();context.moveTo(padding.left,position+.5);context.lineTo(width-padding.right,position+.5);context.stroke();
      context.fillStyle=labelColor;context.textAlign='right';
      let label;
      if (!usable.length && !log) label = value === 0 ? '0' : '—';
      else if (options.absoluteVoltage || (log && options.scientificLog)) label = `1e${value >= 0 ? '+' : ''}${value}`;
      else if (log) label = Number((10 ** value).toPrecision(3)).toString();
      else if (options.scale) label = Number(value.toPrecision(3)).toString();
      else label = engineering(value,'',2).trim();
      context.fillText(label,padding.left-8,position);
    }
    for(const value of xTicks){
      const position=x(value);
      context.strokeStyle=gridColor;context.beginPath();context.moveTo(position+.5,padding.top);context.lineTo(position+.5,height-padding.bottom);context.stroke();
      const label = options.absoluteVoltage ? Number(value.toPrecision(12)) : Number(value.toFixed(1));
      context.textAlign='center';context.fillStyle=labelColor;context.fillText(String(label),position,height-padding.bottom+15);
    }
    context.strokeStyle=axisColor;context.beginPath();context.moveTo(padding.left,padding.top);context.lineTo(padding.left,height-padding.bottom);context.lineTo(width-padding.right,height-padding.bottom);context.stroke();
    context.save();context.beginPath();context.rect(padding.left,padding.top,plotWidth,plotHeight);context.clip();
    if(usable.length){
      context.strokeStyle=color;context.lineWidth=1.8;context.lineJoin='round';context.beginPath();let started=false;
      for(const point of valid){if(!Number.isFinite(point.y)){started=false;continue;}if(started)context.lineTo(pointX(point),y(point.y));else{context.moveTo(pointX(point),y(point.y));started=true;}}
      context.stroke();
      const last=usable[usable.length-1];context.fillStyle=color;context.beginPath();context.arc(pointX(last),y(last.y),3,0,Math.PI*2);context.fill();context.strokeStyle=surfaceColor;context.lineWidth=1;context.stroke();
    }
    context.restore();
  }
  function inverseCapacitanceSquared(value) {
    return window.LGADCV.inverse(value);
  }
  function holdVoltage(point) {
    const value=point.hold_voltage ?? point.voltage;
    return value!==null && value!==undefined && Number.isFinite(Number(value)) ? Number(value) : null;
  }
  function stabilityPoints(points, voltageView='all') {
    const last=points.findLast(point=>holdVoltage(point)!==null);
    const selectedVoltage=voltageView==='active'?holdVoltage(last||{}):voltageView==='all'?null:Number(voltageView);
    return points.filter(point=>holdVoltage(point)!==null&&(selectedVoltage===null||holdVoltage(point)===selectedVoltage));
  }
  function stabilitySeries(points, key, voltageView='all') {
    const groups=new Map();
    for(const point of stabilityPoints(points,voltageView)) {
      const voltage=holdVoltage(point);
      const profile=String(point.profile||'baseline'),groupKey=`${profile}|${voltage}|${point.block_index??''}`;
      if(!groups.has(groupKey)) groups.set(groupKey,{profile,voltage,label:`${cvProfiles[profile]?.label||profile} · ${voltage} V`,color:cvProfiles[profile]?.color||'#c7ffd6',rows:[]});
      const time=point.elapsed_time!==null && point.elapsed_time!==undefined ? Number(point.elapsed_time) : NaN;
      const value=point[key]!==null && point[key]!==undefined ? Number(point[key]) : NaN;
      groups.get(groupKey).rows.push({x:Number.isFinite(time)?time:NaN,y:Number.isFinite(value)?value:NaN});
    }
    return [...groups.values()];
  }
  function renderStabilityControls(points) {
    const select=$('stability-voltage-view');
    const voltages=[...new Set([...parseHoldVoltages($('cv_hold_voltages').value),...points.map(holdVoltage)].filter(value=>value!==null&&Number.isFinite(value)))].sort((a,b)=>Math.abs(a)-Math.abs(b));
    const key=voltages.join(',');
    if(select.dataset.voltages!==key) {
      const chosen=select.value;select.replaceChildren();
      for(const [value,label] of [['active','Current hold'],['all','All holds'],...voltages.map(v=>[String(v),`${v} V`])]) {
        const option=document.createElement('option');option.value=value;option.textContent=label;select.append(option);
      }
      select.value=[...select.options].some(option=>option.value===chosen)?chosen:'active';select.dataset.voltages=key;
    }
    const series=stabilitySeries(points,'capacitance',select.value);
    const legend=$('stability-legend');legend.replaceChildren();
    const shown=series.length?series:Object.entries(cvProfiles).map(([profile,info])=>({profile,...info,label:info.label}));
    for(const item of shown) {
      const entry=document.createElement('span'),swatch=document.createElement('i');swatch.style.background=item.color;entry.append(swatch,document.createTextNode(item.label));legend.append(entry);
    }
    const last=stabilityPoints(points,select.value).at(-1),info=cvProfiles[last?.profile];
    $('stability-current-condition').textContent=last?`${info?.label||last.profile||'Reading'} · ${holdVoltage(last)} V · ${last.samples||1} valid reading${last.samples===1?'':'s'}`:'';
  }
  function drawStabilityChart(canvas, points, key, scale, unit) {
    const rect=canvas.getBoundingClientRect();if(rect.width<10||rect.height<10)return;
    const ratio=Math.min(window.devicePixelRatio||1,2),width=rect.width,height=rect.height;
    if(canvas.width!==Math.round(width*ratio))canvas.width=Math.round(width*ratio);
    if(canvas.height!==Math.round(height*ratio))canvas.height=Math.round(height*ratio);
    const c=canvas.getContext('2d');c.setTransform(ratio,0,0,ratio,0,0);c.clearRect(0,0,width,height);
    const palette=getComputedStyle(document.documentElement),grid=palette.getPropertyValue('--chart-grid').trim()||'#12301d',axis=palette.getPropertyValue('--chart-axis').trim()||'#285d38',label=palette.getPropertyValue('--chart-label').trim()||'#8bc79a';
    const series=stabilitySeries(points,key,$('stability-voltage-view').value);
    const usable=series.flatMap(group=>group.rows).filter(row=>Number.isFinite(row.x)&&Number.isFinite(row.y));
    let maxX=usable.length?Math.max(...usable.map(row=>row.x)):1;
    if(maxX<=0)maxX=1;
    let minY=usable.length?Math.min(...usable.map(row=>row.y*scale)):0,maxY=usable.length?Math.max(...usable.map(row=>row.y*scale)):1;
    const extra=(maxY-minY)*.13||Math.abs(maxY)*.02||1;minY-=extra;maxY+=extra;
    const pad={left:58,right:15,top:21,bottom:31},pw=width-pad.left-pad.right,ph=height-pad.top-pad.bottom;if(pw<10||ph<10)return;
    const x=value=>pad.left+value/maxX*pw,y=value=>pad.top+(maxY-value)/(maxY-minY)*ph;
    c.font='9px Consolas,monospace';c.textBaseline='middle';c.lineWidth=1;
    c.fillStyle=label;c.textAlign='left';c.fillText(unit,6,9);
    for(let i=0;i<=4;i++) {
      const value=minY+(maxY-minY)*i/4,py=y(value);c.strokeStyle=grid;c.beginPath();c.moveTo(pad.left,py);c.lineTo(width-pad.right,py);c.stroke();
      c.fillStyle=label;c.textAlign='right';c.fillText(Number(value.toPrecision(4)).toString(),pad.left-7,py);
      const t=maxX*i/4,px=x(t);c.strokeStyle=grid;c.beginPath();c.moveTo(px,pad.top);c.lineTo(px,height-pad.bottom);c.stroke();
      c.fillStyle=label;c.textAlign='center';c.fillText(Number(t.toPrecision(3)).toString(),px,height-pad.bottom+16);
    }
    c.strokeStyle=axis;c.beginPath();c.moveTo(pad.left,pad.top);c.lineTo(pad.left,height-pad.bottom);c.lineTo(width-pad.right,height-pad.bottom);c.stroke();
    c.save();c.beginPath();c.rect(pad.left,pad.top,pw,ph);c.clip();
    const voltages=[...new Set(series.map(group=>group.voltage))].sort((a,b)=>Math.abs(a)-Math.abs(b));
    for(const group of series) {
      c.strokeStyle=group.color;c.fillStyle=group.color;c.lineWidth=1.7;c.setLineDash([[],[6,3],[2,3]][voltages.indexOf(group.voltage)%3]);c.beginPath();let started=false;
      for(const row of group.rows) {
        if(!Number.isFinite(row.x)||!Number.isFinite(row.y)){started=false;continue;}
        if(started)c.lineTo(x(row.x),y(row.y*scale));else{c.moveTo(x(row.x),y(row.y*scale));started=true;}
      }
      c.stroke();c.setLineDash([]);
      for(const row of group.rows)if(Number.isFinite(row.x)&&Number.isFinite(row.y)){c.beginPath();c.arc(x(row.x),y(row.y*scale),1.7,0,Math.PI*2);c.fill();}
    }
    c.restore();c.setLineDash([]);
  }
  function renderCharts(){
    const points=relevantPoints(),cv=chosenKind()==='CV',stability=stabilitySelected();
    let last=points.at(-1),displayPoints=points;
    $('plots-panel').classList.toggle('cv-plots',cv);
    $('plots-panel').classList.toggle('stability-plots',stability);
    $('inverse-readout').hidden=!cv||stability;
    $('stability-chart-controls').hidden=!stability;$('stability-legend').hidden=!stability;
    $('log-scale-field').hidden=stability;$('stability-y-note').hidden=!stability;
    $('plot-a-title').textContent=stability?'Capacitance vs time':cv?'Capacitance':'SMU current';
    $('plot-b-title').textContent=stability?'Resistance vs time':cv?'Parallel resistance':'PAU current';
    $('plot-a').setAttribute('aria-label',stability?'Capacitance versus time after bias command, separate comparison conditions, signed linear pF axis':cv?'Live capacitance and inverse capacitance squared chart; left axis pF, right axis pF⁻²':'Live SMU current chart (µA)');
    $('plot-b').setAttribute('aria-label',stability?'Resistance versus time after bias command, separate comparison conditions, signed linear ohm axis':cv?'Live resistance chart':'Live PAU current chart (µA)');
    $('plot-live').hidden=!(measurementBusy() && matchesMeasurement(state) && state.status==='running');
    const palette=getComputedStyle(document.documentElement);
    const absoluteVoltage = !cv && $('log-scale').checked;
    const currentAxis = {scale: MICROAMPS_PER_AMP, unit: 'µA', absoluteVoltage};
    $('bias-axis-label').textContent = stability ? 'Time after bias command / s' : absoluteVoltage ? '|Bias voltage| / V' : 'Bias voltage / V';
    if (stability) {renderStabilityControls(points);displayPoints=stabilityPoints(points,$('stability-voltage-view').value);last=displayPoints.at(-1);drawStabilityChart($('plot-a'),points,'capacitance',1e12,'C / pF');drawStabilityChart($('plot-b'),points,'resistance',1,'R / Ω');}
    else if (cv) window.LGADCV.draw($('plot-a'),points,{logY:$('log-scale').checked,startVoltage:qcSelected()?qcBounds().start:Number($('start_voltage').value),endVoltage:qcSelected()?qcBounds().end:Number($('end_voltage').value)});
    else drawChart($('plot-a'),points,'current_smu',palette.getPropertyValue('--cyan').trim()||'#39ff7a',currentAxis);
    if (!stability) drawChart($('plot-b'),points,cv?'resistance':'current_pau',palette.getPropertyValue('--amber').trim()||'#c7ff68',cv?{unit:'Ω'}:currentAxis);
    $('chart-empty').hidden=displayPoints.length>0;
    $('chart-empty').textContent=stability?'No readings for this hold voltage yet.':'Data appears when a measurement starts.';
    $('plot-a-value').textContent=cv?(last?`${Number((Number(last.capacitance)*1e12).toPrecision(4))} pF`:'— pF'):currentReadout(last?.current_smu);
    $('plot-b-value').textContent=cv?engineering(last?.resistance,'Ω',4):currentReadout(last?.current_pau);
    const inverse=cv?inverseCapacitanceSquared(last?.capacitance):null;
    $('plot-inverse-value').textContent=inverse===null?'— pF⁻²':`${Number(inverse.toPrecision(4))} pF⁻²`;
  }
  function attachEvents(){
    const settingsChanged=()=>{renderForm();persistSettings();scheduleQcPlan();renderScreening();};
    for (const section of [form,$('instrument-connections')]) {
      section.addEventListener('input',settingsChanged);
      section.addEventListener('change',settingsChanged);
    }
    form.addEventListener('submit',event=>{
      event.preventDefault();if(isLocked())return;
      if(!selected.size){toast('Select a measurement channel.',true);return;}
      if(!stabilitySelectionValid()){toast('Select exactly one pixel in Pixel mode for the fixed-bias comparison.',true);return;}
      if(qcSelected()&&(qcPlanPending||qcPlanError||!qcPlan)){toast(qcPlanError||'Wait for a valid QC schedule.',true);return;}
      if(selectionMode==='screening'&&chosenKind()==='IV'&&$('screening_current_channel').value==='unassigned'){toast('Assign the selected-COM current channel before screening.',true);return;}
      const values=readConfig();
      for(const key of numericFields)if(!Number.isFinite(values[key])){toast('Enter valid numbers in the measurement settings.',true);return;}
      if(stabilitySelected()&&(!values.cv_hold_voltages.length||values.cv_hold_voltages.some(value=>!Number.isFinite(value)||value>0))){toast('Enter comma-separated, finite, nonpositive hold voltages.',true);return;}
      if(chosenKind()==='CV'&&$('pau_enabled').checked&&!$('cv_current_compliance').value){toast('Select a supported 6487 current limit.',true);return;}
      persistSettings();mutate('/api/start',values);
    });
    $('mode').addEventListener('change',()=>{renderForm();persistSettings();scheduleQcPlan();renderScreening();});
    $('stop-button').addEventListener('click',()=>mutate('/api/stop',{}));
    $('open-result-directory').addEventListener('click',()=>openResultDirectory($('result_path').value.trim()));
    $('open-run-folder').addEventListener('click',()=>openResultDirectory(runOutputPath));
    $('select-all').addEventListener('click',()=>{if(isLocked()||selectionMode==='screening')return;selected=new Set(Array.from({length:selectionMode==='channel'?256:16},(_,index)=>index));renderSelection();persistSettings();renderControls();});
    $('clear-all').addEventListener('click',()=>{if(isLocked()||selectionMode==='screening')return;selected.clear();renderSelection();persistSettings();renderControls();});
    document.querySelectorAll('[data-selection]').forEach(button=>button.addEventListener('click',()=>{
      if(isLocked())return;
      const channels=selectedChannels();selectionMode=button.dataset.selection;
      selected=selectionMode==='screening'?new Set(Array.from({length:32},(_,i)=>i)):selectionMode==='channel'?channels:new Set([...channels].map(channel=>selectionMode==='row'?Math.floor(channel/16):channel%16));
      renderForm();persistSettings();scheduleQcPlan();renderScreening();
    }));
    $('screening_current_channel').addEventListener('change',()=>{if($('screening_current_channel').value==='pau')$('pau_enabled').checked=true;renderForm();persistSettings();scheduleQcPlan();});
    $('screening-update').addEventListener('click',()=>loadScreening(true));
    $('screening-source').addEventListener('change',()=>{screeningChosenRunId=$('screening-source').value;screeningRunId='';renderScreening();});
    $('screening-view').addEventListener('change',handleScreeningViewChange);
    document.querySelectorAll('.discover').forEach(button=>button.addEventListener('click',async()=>{
      const instrument=button.dataset.instrument;
      pendingDiscovery=instrument;
      await mutate('/api/discover',{instrument,mode:chosenMode(),resource:$(`${instrument}_resource`).value.trim()});
      const device=state.devices?.[instrument];
      if(device?.resource){$(`${instrument}_resource`).value=device.resource;persistSettings();}
    }));
    $('check-matrix').addEventListener('click',()=>mutate('/api/matrix',{action:'status',mode:chosenMode(),matrix_uri:$('matrix_uri').value.trim()}));
    $('reset-matrix').addEventListener('click',()=>mutate('/api/matrix',{action:'reset',mode:chosenMode(),matrix_uri:$('matrix_uri').value.trim()}));
    $('log-scale').addEventListener('change',renderCharts);
    $('stability-voltage-view').addEventListener('change',renderCharts);
    $('copy-log').addEventListener('click',async()=>{
      const text=(state.logs||[]).map(log=>`${log.time||''} [${String(log.level||'info').toUpperCase()}] ${englishMessage(log.message)}`).join('\n');
      try{await navigator.clipboard.writeText(text);toast('Log copied.');}catch{toast('Clipboard access is unavailable in this browser.',true);}
    });
    new ResizeObserver(()=>{renderCharts();if(screeningData){drawScreeningGroups();drawScreeningHistograms();}}).observe($('plots-panel')||document.querySelector('.plots-panel'));
    setInterval(renderElapsed,1000);
  }
  async function initialize(){
    createGrid();attachEvents();
    $('today').textContent=new Date().toLocaleDateString('en-GB',{day:'2-digit',month:'short',year:'numeric'}).toUpperCase();
    let stored;
    try{stored=JSON.parse(localStorage.getItem(STORAGE_KEY)||'null');}catch{stored=null;}
    const migrate=stored?.ui_defaults_revision!==QC_DEFAULTS_REVISION;stored=migrateDefaultProfile(stored);
    // Store the revision even if the server is unavailable, without persisting
    // empty bootstrap resource/path fields over future server defaults.
    if(migrate)try{localStorage.setItem(STORAGE_KEY,JSON.stringify(stored));}catch{/* Storage may be unavailable. */}
    try{config=await api('/api/config');csrfToken=config.csrf_token||'';applySettings(config.defaults);applySettings(stored);setOnline(true);}
    catch(error){applySettings(stored);setOnline(false);toast(errorText(error),true);}
    renderForm();render();scheduleQcPlan();poll();
  }
  initialize();
})();
