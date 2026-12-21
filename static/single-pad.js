(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const completionCelebration = window.measurementCelebration?.create({toggle: $('completion-celebration'), workspace: 'single_pad'});
  const form = $('single-pad-form');
  const instrumentSection = $('instrument-connections');
  const storageKey = 'lgad-single-pad-settings-v1';
  const QC_DEFAULTS_REVISION = 1;
  const fields = ['sensor_name','pad_name','campaign','start_voltage','end_voltage','voltage_step','return_sweep','coarse_enabled','coarse_start','coarse_end','coarse_step','iterations','settle_time','startup_delay','integration_nplc','stop_on_compliance','pau_enabled','smu_resource','pau_resource','lcr_resource','result_path','ac_level','frequency','lcr_speed','sweep_profile','qc_ugl','qc_ufd','qc_ubd'];
  const nullableNumbers = new Set(['qc_ugl','qc_ufd','qc_ubd']);
  const numeric = new Set(['start_voltage','end_voltage','voltage_step','coarse_start','coarse_end','coarse_step','iterations','settle_time','startup_delay','integration_nplc','ac_level','frequency']);
  const kindDefaults = {
    IV:{start_voltage:0,end_voltage:-250,voltage_step:2,current_compliance:100e-6,coarse_enabled:true,coarse_start:-50,coarse_end:-200,coarse_step:10},
    CV:{start_voltage:0,end_voltage:-50,voltage_step:1,current_compliance:25e-6,coarse_enabled:false,pau_enabled:true}
  };
  const kindFields = ['start_voltage','end_voltage','voltage_step','current_compliance','coarse_enabled','coarse_start','coarse_end','coarse_step','pau_enabled'];
  const statusNames = {idle:'Idle',starting:'Initializing',running:'Measuring',stopping:'Stopping',stopped:'Stopped',completed:'Completed',failed:'Error',interrupted:'Interrupted',discovering:'Finding instruments',checking:'Checking connection',resetting:'Resetting matrix'};
  const finishedStatuses = ['completed','stopped','failed','interrupted'];
  const automaticDiscovery = new Set();
  let serverConfig = {hardware_enabled:false,engine_available:false};
  let state = {busy:false,status:'idle',points:[],logs:[],history:[],devices:{}};
  let online = false, pending = false, openingFolder = false, csrf = '', plan = null, planError = '', planPending = true;
  let planTimer, pollTimer, toastTimer, planRequest = 0, lastLogs = '', lastHistory = '', previousKind = 'IV';
  let kindSettings = {};
  const kind = () => form.querySelector('input[name="kind"]:checked').value;
  const qcSelected = () => $('sweep_profile').value === 'qc';
  function plannedBounds() {const points=plan?.points||[];return qcSelected()?{start:points.length?Math.max(...points):0,end:points.length?Math.min(...points):0}:{start:Number($('start_voltage').value),end:Number($('end_voltage').value)};}
  const mode = () => $('mode').value;
  const isSingle = data => data?.measurement_system === 'single_pad' || data?.selection_mode === 'single' || data?.config?.measurement_system === 'single_pad';
  const matches = run => isSingle(run) && run.kind === kind() && run.mode === mode() && (run.sweep_profile||run.config?.sweep_profile||'manual') === $('sweep_profile').value;
  const runRecord = () => state.history?.find(item => item.id === state.run_id);
  const complianceInput = selectedKind => $(selectedKind === 'CV' ? 'cv_compliance_ua' : 'compliance_ua');
  const hardwareBlocked = () => mode() === 'hardware' && (!serverConfig.hardware_enabled || !serverConfig.engine_available);
  const finite = value => value !== null && value !== undefined && Number.isFinite(Number(value));

  function visibleRun() {
    const record = runRecord();
    if (state.busy) return state.operation === 'measurement' && matches(state) ? state : null;
    if (record && finishedStatuses.includes(record.status)) return matches(record) ? record : null;
    return state.ended_at && finishedStatuses.includes(state.status) && matches(state) ? state : null;
  }

  function toast(message, error = false) {
    const node = $('toast'); node.textContent = String(message); node.classList.toggle('error',error); node.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => {node.hidden = true;},error ? 7000 : 3200);
  }
  async function api(path, body) {
    const options = {cache:'no-store'};
    if (body !== undefined) Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json','X-LGAD-Token':csrf},body:JSON.stringify(body)});
    const response = await fetch(path,options);
    let result;
    try {result = await response.json();} catch {throw new Error('Unable to read the server response.');}
    if (!response.ok) throw new Error(typeof result.error === 'string' ? result.error : `Request failed (${response.status}).`);
    return result;
  }
  function readConfig(selectedKind = kind()) {
    const value = {kind:selectedKind,mode:mode(),measurement_system:'single_pad',selection_mode:'single',targets:[0],current_compliance:Number((Number(complianceInput(selectedKind).value) * 1e-6).toPrecision(12))};
    for (const key of fields) value[key] = nullableNumbers.has(key) ? $(key).value.trim()===''?null:Number($(key).value) : $(key).type === 'checkbox' ? $(key).checked : numeric.has(key) ? Number($(key).value) : $(key).value.trim();
    if (selectedKind === 'CV') {value.pau_enabled = true; value.coarse_enabled = false;}
    if(qcSelected()){value.coarse_enabled=false;value.cv_acquisition='sweep';if(selectedKind==='CV')value.frequency=10000;}
    return value;
  }
  function applySettings(values) {
    if (!values || typeof values !== 'object') return;
    if (['IV','CV'].includes(values.kind)) form.querySelector(`input[name="kind"][value="${values.kind}"]`).checked = true;
    if (['simulation','hardware'].includes(values.mode)) $('mode').value = values.mode;
    for (const key of fields) {
      if (!(key in values)) continue;
      if(values[key]===null){if(nullableNumbers.has(key))$(key).value='';continue;}
      if ($(key).type === 'checkbox') $(key).checked = values[key] === true;
      else if (['number','string'].includes(typeof values[key])) $(key).value = values[key];
    }
    if (finite(values.current_compliance)) complianceInput(kind()).value = Number((Number(values.current_compliance) * 1e6).toPrecision(12));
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
  function persist() {
    try {localStorage.setItem(storageKey,JSON.stringify({...readConfig(),kind_settings:kindSettings,ui_defaults_revision:QC_DEFAULTS_REVISION}));} catch { /* Storage may be unavailable. */ }
  }
  function format(value, unit, scale = 1) {
    if (!finite(value)) return `— ${unit}`;
    return `${Number((Number(value) * scale).toPrecision(4))} ${unit}`;
  }
  function updateForm() {
    const cv = kind() === 'CV', hardware = mode() === 'hardware',qc=qcSelected();
    $('qc-fields').hidden=!qc;$('qc-ugl-field').hidden=!cv;$('qc-ubd-field').hidden=cv;$('qc-cv-help').hidden=!cv;
    $('qc_ugl').required=qc&&cv;$('qc_ufd').required=qc;$('qc_ubd').required=qc&&!cv;
    $('single-voltage-range-fields').hidden=qc;$('single-voltage-step-field').hidden=qc;
    $('start_voltage').required=!qc;$('end_voltage').required=!qc;$('voltage_step').required=!qc;
    $('sweep-options').hidden=false;
    if(qc&&cv)$('frequency').value='10000';
    $('cv-fields').hidden = !cv; $('lcr-field').hidden = !cv; $('smu-field').hidden = cv;
    $('coarse-section').hidden = cv||qc; $('coarse-fields').hidden = !$('coarse_enabled').checked;
    $('settle_time').closest('label').hidden=qc;
    $('compliance-stop-field').hidden = cv;
    $('iv-compliance-field').hidden = cv; $('cv-compliance-field').hidden = !cv;
    $('pau-toggle').hidden = cv; $('pau-role').hidden = !cv;
    if (cv) $('pau_enabled').checked = true;
    const highestCvLimit = $('cv_compliance_ua').querySelector('option[value="25000"]');
    const bounds=plannedBounds();highestCvLimit.disabled = Math.max(Math.abs(bounds.start),Math.abs(bounds.end)) > 10;
    instrumentSection.querySelectorAll('[data-hardware-resource]').forEach(row => {row.hidden = !hardware;});
    $('pau-address').hidden = !hardware || !$('pau_enabled').checked;
    $('instrument-mode').textContent = hardware ? 'Hardware' : 'Simulation';
    $('mode-caption').textContent = hardware ? 'Hardware · direct instrument acquisition' : 'Simulation · no instrument output';
    $('plot-subtitle').textContent = cv ? 'Capacitance, resistance, and 1/C² versus bias' : 'Current–voltage characteristics';
    $('plot-a-title').textContent = cv ? 'Capacitance + 1/C²' : 'SMU current';
    $('plot-b-title').textContent = cv ? 'Resistance' : 'PAU current';
    $('plot-a').setAttribute('aria-label',cv ? 'Capacitance and inverse capacitance squared: left axis pF, right axis pF⁻²' : 'SMU current in microamps');
    $('plot-b').setAttribute('aria-label',cv ? 'Resistance in ohms' : 'PAU current in microamps');
    const sensorDirectory = $('sensor_name').value.trim() || 'sensor';
    const campaign = $('campaign').value.trim() || 'campaign';
    $('output-preview').textContent = hardware ? `Hardware layout · YYYY-MM-DD / ${sensorDirectory} / ${kind()}_SINGLE_…_${campaign}_…` : 'Simulation CSV is saved in the server session directory.';
    $('result_path').title = $('result_path').value;
    $('legacy-timing').classList.toggle('selected',Number($('settle_time').value) === 0.5 && Number($('startup_delay').value) === 10);
    $('browser-timing').classList.toggle('selected',Number($('settle_time').value) === 0 && Number($('startup_delay').value) === 1);
    renderControls(); renderMetrics(); renderDevices(); renderCharts();
  }
  function renderControls() {
    const locked = Boolean(state.busy || pending);
    for (const node of form.elements) node.disabled = locked;
    $('mode').disabled = locked;
    if (!locked) {
      const cv = kind() === 'CV';
      $('pau_enabled').disabled = cv;
      $('compliance_ua').disabled = cv;
      $('cv_compliance_ua').disabled = !cv;
      const bounds=plannedBounds();$('cv_compliance_ua').querySelector('option[value="25000"]').disabled=Math.max(Math.abs(bounds.start),Math.abs(bounds.end))>10;
      $('pau_resource').disabled = !$('pau_enabled').checked;
      document.querySelector('[data-instrument="pau"]').disabled = !$('pau_enabled').checked;
      for (const name of ['coarse_start','coarse_end','coarse_step']) $(name).disabled = cv || !$('coarse_enabled').checked;
      if(qcSelected()){
        for(const name of ['start_voltage','end_voltage','voltage_step','coarse_enabled','coarse_start','coarse_end','coarse_step','settle_time'])$(name).disabled=true;
        $('legacy-timing').disabled=true;$('browser-timing').disabled=true;
        if(cv)$('frequency').disabled=true;
      }
      if (hardwareBlocked()) instrumentSection.querySelectorAll('.discover').forEach(node => {node.disabled = true;});
    }
    $('start-button').disabled = locked || !online || hardwareBlocked() || planPending || !plan || Boolean(planError);
    $('start-button').textContent = mode() === 'simulation' ? 'Start simulation' : 'Start measurement';
    $('stop-button').disabled = !state.busy || state.operation !== 'measurement' || state.status === 'stopping' || pending;
    $('stop-button').textContent = state.busy && state.operation === 'measurement' && !matches(state) ? 'Stop active measurement' : 'Stop measurement';
    $('open-result-directory').disabled = !online || openingFolder || !$('result_path').value.trim();
    $('open-run-directory').disabled = !online || openingFolder;
    $('hardware-notice').hidden = !hardwareBlocked();
    $('hardware-notice').textContent = !serverConfig.hardware_enabled ? 'Hardware control is disabled. Start the server with --allow-hardware to enable instrument acquisition.' : 'The existing LGAD instrument engine is unavailable. Check LGAD_ENGINE_ROOT.';
  }
  function schedulePlan() {
    clearTimeout(planTimer); planRequest += 1; planPending = true; planError = ''; renderControls();
    renderPlan();
    renderMetrics();
    planTimer = setTimeout(requestPlan,220);
  }
  async function requestPlan() {
    const request = planRequest;
    try {
      const result = await api('/api/plan',readConfig());
      if (request !== planRequest) return;
      if (!Array.isArray(result.points) || !result.points.length) throw new Error('The voltage plan is empty.');
      plan = result; planError = '';
    } catch (error) {if (request !== planRequest) return; plan = null; planError = error.message;}
    finally {if (request === planRequest) {planPending = false; renderPlan(); renderControls(); renderMetrics();}}
  }
  function renderPlan() {
    const cfg = readConfig();
    $('sweep-summary').classList.toggle('plan-invalid',Boolean(planError));
    if (planPending) $('sweep-summary').textContent = 'Checking measurement conditions…';
    else if (planError) $('sweep-summary').textContent = planError;
    else if (plan) {
      const sampleCount = plan.sample_count ?? plan.points.length * cfg.iterations;
      const bounds=plannedBounds();$('sweep-summary').textContent = `${plan.point_count ?? plan.points.length} voltage points · ${sampleCount} readings · ${bounds.start} to ${bounds.end} V${cfg.return_sweep?' · return to 0 V':''}`;
    }
    const coarse = qcSelected()?'QC segmented sweep':cfg.coarse_enabled ? `Coarse ${cfg.coarse_start} to ${cfg.coarse_end} V by ${cfg.coarse_step} V` : 'Uniform steps';
    $('sweep-options-description').textContent = `${coarse} · ${cfg.return_sweep ? 'using return sweep' : 'outbound sweep only'}`;
    $('plan-detail').textContent = qcSelected()?`${cfg.iterations} sample${cfg.iterations===1?'':'s'}/point · ${cfg.integration_nplc} NPLC · QC segment settling`:`${cfg.iterations} sample${cfg.iterations === 1 ? '' : 's'}/point · ${cfg.integration_nplc} NPLC · ${cfg.settle_time} s settling · ${cfg.startup_delay} s startup`;
    renderQcPlan();
    drawPreview();
  }
  function renderQcPlan() {
    if(!qcSelected())return;
    const status=$('qc-plan-status');status.textContent=planPending?'Checking QC schedule…':planError||`${plan?.point_count??plan?.points?.length??0} voltage points · manual voltage steps and settling are ignored`;
    status.classList.toggle('plan-invalid',Boolean(planError));
    const body=$('qc-schedule-body');body.replaceChildren();const groups=[];
    for(const point of plan?.schedule||[]){const key=JSON.stringify([point.segment,point.step,point.settle_time,point.max_rate]),previous=groups.at(-1);if(previous?.key===key)previous.end=point.voltage;else groups.push({key,...point,start:previous?.end??point.voltage,end:point.voltage});}
    for(const group of groups){const row=document.createElement('tr');for(const value of [String(group.segment||'Sweep').replaceAll('_',' '),`${group.start} → ${group.end}`,group.step??'—',group.settle_time??'—',group.max_rate??'—']){const cell=document.createElement('td');cell.textContent=String(value);row.append(cell);}body.append(row);}
    const reference=plan?.qc_reference,pages=reference?.pages?.[kind()]??reference?.pages;
    $('qc-reference').textContent=reference?[reference.source,reference.date,pages?`Page ${Array.isArray(pages)?pages.join(', '):pages}`:'','Rate cap applies to command dispatch; physical slew is not verified.'].filter(Boolean).join(' · '):'';
  }
  async function mutate(path,body) {
    if (pending) return;
    pending = true; renderControls();
    try {const result = await api(path,body); state = result && typeof result.status === 'string' ? result : await api('/api/state'); render(); return true;}
    catch (error) {toast(error.message,true); return false;}
    finally {pending = false; renderControls(); schedulePoll(100);}
  }
  function renderDevices() {
    let foundResource = false;
    for (const name of ['smu','pau','lcr']) {
      const node = $(`${name}-device-status`), input = $(`${name}_resource`);
      const device = state.mode === mode() ? state.devices?.[name] : null;
      const verified = ['connected','ready','found','ok'].includes(device?.status);
      if (!pending && !state.busy && automaticDiscovery.delete(name) && verified && device.resource && !input.value.trim()) {
        input.value = device.resource;
        foundResource = true;
      }
      const matchingResource = (device?.resource || '') === input.value.trim();
      const enabled = name !== 'pau' || $('pau_enabled').checked;
      const connected = enabled && mode() === 'hardware' && matchingResource && verified;
      node.textContent = !enabled ? 'Disabled' : mode() === 'simulation' ? 'Simulated' : connected ? (online ? 'Verified' : 'Last verified') : matchingResource && device?.status === 'error' ? 'Error' : 'Unchecked';
      node.classList.toggle('connected',connected && online);
      node.classList.toggle('device-error',node.textContent === 'Error');
      node.title = connected ? device.identity || '' : '';
    }
    if (foundResource) {persist(); schedulePlan();}
  }
  function renderElapsed() {
    const run = visibleRun();
    const start = Date.parse(run?.started_at || run?.created_at), end = Date.parse(run?.ended_at);
    const duration = (run?.busy ? Date.now() : end) - start;
    const seconds = Number.isFinite(duration) ? Math.max(0,Math.floor(duration / 1000)) : 0;
    $('elapsed').replaceChildren(document.createTextNode(`${String(Math.floor(seconds/60)).padStart(2,'0')}:${String(seconds%60).padStart(2,'0')}`));
    const unit = document.createElement('small'); unit.textContent = ' min:sec'; $('elapsed').append(unit);
  }
  function renderOutput(run) {
    const result = run?.result_path ? run : state.history?.find(item => matches(item) && finishedStatuses.includes(item.status) && item.result_path);
    $('run-output').hidden = !result;
    $('run-output-label').textContent = result?.busy ? 'Run folder' : 'Last run folder';
    $('run-output-path').textContent = result?.result_path || '';
  }
  function renderMetrics() {
    const run = visibleRun(), last = run ? state.points?.at(-1) : null;
    const voltage = finite(last?.voltage_measured) ? last.voltage_measured : last?.voltage;
    $('live-voltage').textContent = finite(voltage) ? Number(voltage).toFixed(2) : '—';
    const count = run?.point_count || 0;
    const total = run ? state.total_points : planPending ? 0 : plan?.point_count || 0;
    $('point-progress').textContent = count; $('point-total').textContent = ` / ${total || '—'} points`;
    $('run-progress-bar').style.width = `${total ? Math.min(100,count / total * 100) : 0}%`;
    let message = 'Ready to measure';
    const measurementType = kind() === 'CV' ? 'C–V' : 'I–V';
    const bounds=plannedBounds();let detail = `${measurementType} · ${bounds.start} to ${bounds.end} V · ${total} points`;
    if (!online) {
      message = 'Server disconnected';
      detail = 'Waiting for the local measurement server.';
    } else if (state.busy && state.operation === 'resistance') {
      message = 'Measuring resistance';
      detail = 'The WK43100 will be available when this measurement finishes.';
    } else if (state.busy) {
      message = statusNames[state.status] || 'Operation in progress';
      if (state.operation === 'measurement') {
        const system = isSingle(state) ? 'Single pad' : 'Matrix';
        const activeKind = state.kind === 'CV' ? 'C–V' : 'I–V';
        const activeMode = state.mode === 'hardware' ? 'Hardware' : 'Simulation';
        detail = `${system} ${activeKind} · ${activeMode}`;
      } else {
        detail = 'Measurement controls unlock when the connection operation finishes.';
      }
    } else if (planError || hardwareBlocked()) {
      message = hardwareBlocked() ? 'Hardware unavailable' : 'Check measurement settings';
      detail = hardwareBlocked() ? $('hardware-notice').textContent : planError;
    } else if (run) {
      message = run.status === 'failed' ? 'Measurement failed' : `Measurement ${(statusNames[run.status] || run.status).toLowerCase()}`;
      detail = run.error || run.stop_reason || `${count} points saved`;
    } else if (planPending) {
      message = 'Checking measurement conditions';
      detail = `${measurementType} · validating voltage plan`;
    }
    $('run-dot').className = `status-dot ${state.busy && online ? 'running' : !online || planError || run?.status === 'failed' ? 'failed' : ''}`;
    if ($('run-message').textContent !== message) $('run-message').textContent = message;
    if ($('run-detail').textContent !== detail) $('run-detail').textContent = detail;
    $('run-detail').title = detail;
    renderElapsed(); renderOutput(run);
  }
  function renderLogs() {
    const logs = Array.isArray(state.logs) ? state.logs : [], key = JSON.stringify(logs);
    if (key === lastLogs) return;
    lastLogs = key; $('log-count').textContent = logs.length;
    const node = $('status-log'), nearBottom = node.scrollHeight - node.scrollTop - node.clientHeight < 40;
    node.replaceChildren();
    for (const log of logs) {
      const row = document.createElement('div'); row.className = 'log-entry';
      const time = document.createElement('span'); time.className = 'log-time'; const date = new Date(log.time); time.textContent = Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString('en-GB',{hour12:false});
      const level = document.createElement('span'); level.className = `log-level ${log.level || 'info'}`; level.textContent = String(log.level || 'info').toUpperCase();
      const message = document.createElement('span'); message.className = 'log-message'; message.textContent = String(log.message || '');
      row.append(time,level,message); node.append(row);
    }
    if (!logs.length) {const row = document.createElement('div'); row.className = 'log-placeholder'; row.textContent = 'Acquisition and connection events appear here.'; node.append(row);}
    if (nearBottom) node.scrollTop = node.scrollHeight;
  }
  function cell(row,value,className = '') {const node = document.createElement('td'); node.textContent = value; node.className = className; row.append(node); return node;}
  function renderHistory() {
    const history = (state.history || []).filter(isSingle), key = JSON.stringify(history);
    if (key === lastHistory) return;
    lastHistory = key; $('result-count').textContent = `${history.length} sessions`; const body = $('results-body'); body.replaceChildren();
    if (!history.length) {const row = document.createElement('tr'); cell(row,'No saved single pad measurements.','empty-results').colSpan = 7; body.append(row); return;}
    for (const item of history.slice(0,20)) {
      const row = document.createElement('tr');
      cell(row,`${item.sensor_name || 'sensor'} / ${item.pad_name || item.config?.pad_name || '1'}`,'sensor-cell');
      cell(row,item.simulation || item.mode === 'simulation' ? 'Simulation' : 'Hardware','result-environment');
      cell(row,item.kind === 'CV' ? 'C–V' : 'I–V'); cell(row,Number(item.point_count || 0).toLocaleString());
      const badge = document.createElement('span'); badge.className = `status-pill ${item.status}`; badge.textContent = statusNames[item.status] || item.status; cell(row,'').append(badge);
      const date = new Date(item.created_at); cell(row,Number.isNaN(date.getTime()) ? '—' : date.toLocaleString('en-GB',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}));
      const link = document.createElement('a'); link.href = `/api/results/${encodeURIComponent(item.id)}/download`; link.className = 'download-link'; link.textContent = 'CSV'; link.download = ''; link.setAttribute('aria-label',`${item.sensor_name || 'sensor'} pad ${item.pad_name || item.config?.pad_name || '1'} CSV download`); cell(row,'','align-right').append(link); body.append(row);
    }
  }
  function niceTicks(min,max,desired = 5) {
    if (min === max) {min -= 1; max += 1;}
    const rough = (max - min) / desired, scale = 10 ** Math.floor(Math.log10(rough));
    const step = [1,2,2.5,5,10].find(value => value * scale >= rough) * scale;
    const low = Math.floor(min / step) * step, high = Math.ceil(max / step) * step;
    const ticks = []; for (let v = low,i = 0; v <= high + step * 1e-8 && i < 30; v += step,i++) ticks.push(Number(v.toPrecision(12)));
    return {min:low,max:high,ticks};
  }
  function canvasContext(canvas) {
    const box = canvas.getBoundingClientRect(); if (box.width < 10 || box.height < 10) return null;
    const ratio = Math.min(window.devicePixelRatio || 1,2);
    canvas.width = Math.round(box.width * ratio); canvas.height = Math.round(box.height * ratio);
    const context = canvas.getContext('2d'); context.setTransform(ratio,0,0,ratio,0,0);
    return {context,width:box.width,height:box.height};
  }
  function drawPreview() {
    const frame = canvasContext($('sweep-preview')); if (!frame) return;
    const {context:c,width,height} = frame, values = planPending ? [] : plan?.points || [], left = 48, right = 12, top = 8, bottom = 18;
    c.font = '10px Consolas,monospace'; c.fillStyle = '#8bc79a'; c.strokeStyle = '#153a22';
    if (!values.length) {c.fillText('Voltage preview follows the validated acquisition plan.',left,height / 2); return;}
    const axis = niceTicks(Math.min(...values),Math.max(...values),3), x = i => left + i / Math.max(1,values.length - 1) * (width - left - right), y = v => top + (axis.max - v) / (axis.max - axis.min) * (height - top - bottom);
    for (const tick of axis.ticks) {c.beginPath(); c.moveTo(left,y(tick)); c.lineTo(width - right,y(tick)); c.stroke(); c.textAlign = 'right'; c.fillText(String(tick),left - 8,y(tick) + 3);}
    c.beginPath(); c.strokeStyle = '#39ff7a'; c.lineWidth = 1.8;
    values.forEach((v,i) => i ? c.lineTo(x(i),y(v)) : c.moveTo(x(i),y(v))); c.stroke();
    c.fillStyle = '#8bc79a'; c.textAlign = 'left'; c.fillText('1',left,height - 2); c.textAlign = 'right'; c.fillText(String(values.length),width - right,height - 2);
  }
  function drawChart(canvas,data,key,color,unit,scale) {
    const frame = canvasContext(canvas); if (!frame) return;
    const {context:c,width,height} = frame, log = $('log-scale').checked, absoluteX = log && kind() === 'IV';
    const left = 65, right = 18, top = 24, bottom = 35, plotWidth = width - left - right, plotHeight = height - top - bottom;
    const values = data.map(p => {
      if (!finite(p.voltage)) return {x:NaN,y:NaN};
      const bias = kind() === 'IV' && finite(p.voltage_measured) ? Number(p.voltage_measured) : Number(p.voltage);
      const value = finite(p[key]) ? Number(p[key]) * scale : null;
      const raw = finite(value) ? Number(value) : NaN;
      return {x:absoluteX ? Math.abs(bias) : bias,y:log ? Math.abs(raw) > 0 ? Math.log10(Math.abs(raw)) : NaN : raw};
    });
    const usable = values.filter(p => Number.isFinite(p.x) && Number.isFinite(p.y));
    const {start,end}=plannedBounds();
    let xlow = absoluteX ? 0 : Math.min(start,end), xhigh = absoluteX ? Math.max(Math.abs(start),Math.abs(end)) : Math.max(start,end);
    if (usable.length) {xlow = Math.min(xlow,...usable.map(p => p.x)); xhigh = Math.max(xhigh,...usable.map(p => p.x));}
    const xaxis = niceTicks(Number.isFinite(xlow) ? xlow : -100,Number.isFinite(xhigh) ? xhigh : 0,5);
    let low = usable.length ? Math.min(...usable.map(p => p.y)) : log ? -4 : 0, high = usable.length ? Math.max(...usable.map(p => p.y)) : log ? 2 : 1;
    if (!log) {low = Math.min(0,low); high = Math.max(0,high);}
    let yaxis;
    if (log) {
      if (low === high) {low -= 1; high += 1;} low = Math.floor(low); high = Math.ceil(high);
      const step = Math.max(1,Math.ceil((high - low) / Math.max(1,Math.floor(plotHeight / 35))));
      const ticks = []; for (let v = low;v <= high;v += step) ticks.push(v); yaxis = {min:low,max:high,ticks};
    } else yaxis = niceTicks(low,high,4);
    const x = v => left + (v - xaxis.min) / (xaxis.max - xaxis.min) * plotWidth, y = v => top + (yaxis.max - v) / (yaxis.max - yaxis.min) * plotHeight;
    c.font = '10px Consolas,monospace'; c.fillStyle = '#8bc79a'; c.fillText(unit,10,12); c.strokeStyle = '#12301d'; c.lineWidth = 1;
    for (const v of xaxis.ticks) {c.beginPath(); c.moveTo(x(v),top); c.lineTo(x(v),height - bottom); c.stroke(); c.textAlign = 'center'; c.fillText(String(v),x(v),height - bottom + 17);}
    for (const v of yaxis.ticks) {
      c.beginPath();
      c.moveTo(left,y(v));
      c.lineTo(width - right,y(v));
      c.stroke();
      c.textAlign = 'right';
      const rounded = Number(v.toPrecision(3));
      const exponential = Math.abs(rounded) >= 1e6 || (rounded !== 0 && Math.abs(rounded) < 1e-3);
      const label = log ? `1e${v >= 0 ? '+' : ''}${v}` : exponential ? rounded.toExponential() : String(rounded);
      c.fillText(label,left - 9,y(v) + 3);
    }
    c.strokeStyle = '#285d38'; c.beginPath(); c.moveTo(left,top); c.lineTo(left,height - bottom); c.lineTo(width - right,height - bottom); c.stroke();
    c.save(); c.beginPath(); c.rect(left,top,plotWidth,plotHeight); c.clip(); c.beginPath(); c.strokeStyle = color; c.lineWidth = 1.8;
    let drawing = false;
    for (const point of values) {if (!Number.isFinite(point.y)) {drawing = false; continue;} if (drawing) c.lineTo(x(point.x),y(point.y)); else {c.moveTo(x(point.x),y(point.y)); drawing = true;}}
    c.stroke(); c.restore();
  }
  function renderCharts() {
    const run = visibleRun();
    const data = run && Array.isArray(state.points) ? state.points : [];
    const cv = kind() === 'CV', last = data.at(-1);
    const recordedPau = run ? (run.config || runRecord()?.config)?.pau_enabled : undefined;
    const showSecondary = cv || (recordedPau ?? (data.length ? data.some(point => finite(point.current_pau)) : $('pau_enabled').checked));
    $('secondary-plot').hidden = !showSecondary;
    $('inverse-c2-readout').hidden = !cv;
    $('plots-panel').classList.toggle('one-plot',!showSecondary);
    $('plots-panel').classList.toggle('cv-overlay',cv);
    $('live-label').hidden = !(run?.busy && state.status === 'running' && online);
    if (cv) {const bounds=plannedBounds();window.LGADCV.draw($('plot-a'),data,{logY:$('log-scale').checked,startVoltage:bounds.start,endVoltage:bounds.end});}
    else drawChart($('plot-a'),data,'current_smu','#39ff7a','µA',1e6);
    if (showSecondary) drawChart($('plot-b'),data,cv ? 'resistance' : 'current_pau','#c7ff68',cv ? 'Ω' : 'µA',cv ? 1 : 1e6);
    $('plot-a-value').textContent = cv ? format(last?.capacitance,'pF',1e12) : format(last?.current_smu,'µA',1e6);
    $('plot-b-value').textContent = cv ? format(last?.resistance,'Ω') : format(last?.current_pau,'µA',1e6);
    $('plot-c-value').textContent = format(cv ? window.LGADCV.inverse(last?.capacitance) : null,'pF⁻²');
    $('chart-empty').hidden = data.length > 0;
    const measured = kind() === 'IV' && data.some(p => finite(p.voltage_measured));
    $('bias-axis-label').textContent = `${$('log-scale').checked && !cv ? '|' : ''}${measured ? 'Measured bias' : 'Bias voltage'}${$('log-scale').checked && !cv ? '|' : ''} / V`;
  }
  function render() {
    renderControls(); renderMetrics(); renderDevices(); renderLogs(); renderHistory(); renderCharts();
    if ('run_id' in state) completionCelebration?.update(state, {mode: mode(), kind: kind()});
  }
  function schedulePoll(delay) {clearTimeout(pollTimer); pollTimer = setTimeout(poll,delay ?? (state.busy ? 350 : 1500));}
  async function poll() {
    try {state = await api('/api/state'); online = true; render();}
    catch {online = false; renderControls(); renderMetrics(); renderDevices(); renderCharts();}
    finally {$('server-indicator').className = `connection ${online ? 'online' : 'offline'}`; $('server-indicator').replaceChildren(document.createElement('i'),document.createTextNode(online ? 'Local server connected' : 'Server disconnected')); schedulePoll();}
  }
  async function openFolder(path) {
    if (openingFolder || !online || !path) return;
    openingFolder = true; renderControls();
    try {await api('/api/open-result-directory',{result_path:path}); toast('Result directory opened.');}
    catch (error) {toast(error.message,true);}
    finally {openingFolder = false; renderControls();}
  }
  function attachEvents() {
    form.addEventListener('input',event => {if (event.target.name === 'kind') return; updateForm(); persist(); schedulePlan();});
    form.addEventListener('change',event => {
      if (event.target.name === 'kind') {
        const current = readConfig(previousKind); kindSettings[previousKind] = Object.fromEntries(kindFields.map(key => [key,current[key]]));
        applySettings(kindSettings[kind()] || kindDefaults[kind()]); previousKind = kind();
      }
      updateForm(); persist(); schedulePlan();
    });
    instrumentSection.addEventListener('input',() => {updateForm(); persist(); schedulePlan();});
    form.addEventListener('invalid',event => {
      const details = event.target.closest('details');
      if (details) details.open = true;
    },true);
    $('mode').addEventListener('change',() => {updateForm(); persist(); schedulePlan();});
    form.addEventListener('submit',event => {event.preventDefault(); if ($('start-button').disabled || !form.reportValidity()) return; persist(); mutate('/api/start',readConfig());});
    $('stop-button').addEventListener('click',() => mutate('/api/stop',{}));
    $('legacy-timing').addEventListener('click',() => {applySettings({settle_time:0.5,startup_delay:10}); updateForm(); persist(); schedulePlan();});
    $('browser-timing').addEventListener('click',() => {applySettings({settle_time:0,startup_delay:1}); updateForm(); persist(); schedulePlan();});
    document.querySelectorAll('.discover').forEach(button => button.addEventListener('click',async () => {
      const name = button.dataset.instrument, resource = $(`${name}_resource`).value.trim();
      if (!resource) automaticDiscovery.add(name);
      if (!await mutate('/api/discover',{instrument:name,mode:mode(),resource})) automaticDiscovery.delete(name);
    }));
    $('open-result-directory').addEventListener('click',() => openFolder($('result_path').value.trim()));
    $('open-run-directory').addEventListener('click',() => openFolder($('run-output-path').textContent));
    $('log-scale').addEventListener('change',renderCharts);
    $('voltage-preview').addEventListener('toggle',drawPreview);
    $('copy-log').addEventListener('click',async () => {try {await navigator.clipboard.writeText((state.logs || []).map(log => `${log.time || ''} [${log.level || 'info'}] ${log.message || ''}`).join('\n')); toast('Log copied.');} catch {toast('Clipboard access is unavailable.',true);}});
    new ResizeObserver(() => {renderCharts(); drawPreview();}).observe($('plots-panel'));
    setInterval(renderElapsed,1000);
  }
  async function initialize() {
    attachEvents(); $('today').textContent = new Date().toLocaleDateString('en-GB',{day:'2-digit',month:'short',year:'numeric'}).toUpperCase();
    let stored = null; try {stored = JSON.parse(localStorage.getItem(storageKey) || 'null');} catch { /* Ignore invalid stored settings. */ }
    const migrate=stored?.ui_defaults_revision!==QC_DEFAULTS_REVISION;stored=migrateDefaultProfile(stored);
    if(migrate)try{localStorage.setItem(storageKey,JSON.stringify(stored));}catch{/* Storage may be unavailable. */}
    try {serverConfig = await api('/api/config'); csrf = serverConfig.csrf_token || ''; applySettings(serverConfig.defaults); applySettings({...kindDefaults.IV,measurement_system:'single_pad',pad_name:'1',campaign:'LGADtest',iterations:1,settle_time:0.5,startup_delay:10,integration_nplc:1,stop_on_compliance:true,lcr_speed:'MED',lcr_resource:'GPIB0::6::INSTR',sensor_name:'single_pad_LGAD'}); applySettings(stored); online = true;}
    catch (error) {applySettings(stored); toast(error.message,true);}
    kindSettings = stored?.kind_settings && typeof stored.kind_settings === 'object' ? stored.kind_settings : {}; previousKind = kind();
    updateForm(); render(); schedulePlan(); poll();
  }
  initialize();
})();
