'use strict';
(() => {
  const $ = (id) => document.getElementById(id);
  const state = {token: '', sessions: [], data: null, selected: new Set(), kind: new URLSearchParams(location.search).get('kind') === 'IV' ? 'IV' : 'CV', chart: 'cv_dual', busy: false, dirty: false, request: 0, hitPoints: [], remembered: {IV: {}, CV: {}}};
  const MICROAMPS_PER_AMP = 1e6;
  const PALETTE = ['#39ff7a', '#83e6ec', '#c7ff68', '#ad9cf3', '#ffcb78', '#65cda7', '#e4acda', '#8cb3ff', '#bde8c9', '#d4db93', '#77e8c1', '#f19b9f'];
  const finite = (v) => typeof v === 'number' && Number.isFinite(v);
  const valueOrNull = (v) => finite(v) ? v : null;
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const number = (v, digits = 3) => !finite(v) ? 'NA' : v !== 0 && (Math.abs(v) < 1e-4 || Math.abs(v) >= 1e7) ? v.toExponential(digits - 1) : Number(v.toPrecision(digits)).toLocaleString('en-US', {maximumFractionDigits: 8});
  const voltage = (v) => finite(v) ? `${number(v, 4)} V` : 'NA';
  function quantity(v, unit = 'A', digits = 3) {
    if (!finite(v)) return 'NA';
    if (v === 0) return `0 ${unit}`;
    const magnitude = Math.abs(v);
    const powers = [[1e3,'k'],[1,''],[1e-3,'m'],[1e-6,'µ'],[1e-9,'n'],[1e-12,'p'],[1e-15,'f']];
    const [scale,prefix] = powers.find(([scale]) => magnitude >= scale) || powers[powers.length - 1];
    return `${number(v / scale, digits)} ${prefix}${unit}`;
  }
  function labelOf(t) { return String(t.label ?? t.target ?? t.id ?? 'Unknown trace'); }
  function idOf(t) { return String(t.id ?? t.label ?? t.target); }
  function colorOf(t) {
    const key = labelOf(t); let hash = 0;
    for (const ch of key) hash = ((hash << 5) - hash + ch.charCodeAt(0)) | 0;
    return PALETTE[Math.abs(hash) % PALETTE.length];
  }
  function isCV() { return state.kind === 'CV'; }
  function fitOf(trace) { return trace.cv_fit || {}; }
  function sourceStatus() {
    const traces=state.data?.traces||[],origins=new Set(traces.map(t=>t.simulation===true?'simulation':t.simulation===false?'measured':'unknown'));
    if(origins.size>1)return 'MIXED PROVENANCE';
    if(origins.has('simulation')||state.data?.session?.simulation===true)return 'SIMULATION DATA';
    if(origins.has('unknown')||state.data?.session?.simulation===null)return 'UNVERIFIED SOURCE';
    return 'LOCAL FILES';
  }
  function matchingSessions() { return state.sessions.filter(s => !s.kind || s.kind === state.kind || !['IV','CV'].includes(s.kind)); }
  function sessionMatches(session, query) {
    const normalize = value => String(value ?? '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
    const terms = String(query ?? '').trim().split(/\s+/).map(normalize).filter(Boolean);
    const mode = {channel:'pixel pixels channel',row:'row rows',column:'column columns',screening:'row column rows columns screening'}[session.selection_mode] || session.selection_mode;
    const fields = [sessionLabel(session), session.id, session.sensor_name, session.date, session.kind, mode,
      session.relative_path, session.source, session.status, session.measurement_system, session.pad_name, session.campaign,
      session.cv_acquisition, session.frequency, session.lcr_model, session.cv_calibration_status, provenance(session)].map(normalize);
    return terms.every(term => fields.some(field => field.includes(term)));
  }
  function renderSessionOptions(sessionId = $('session-select').value, comparisonId = $('comparison-select').value) {
    const sessions = matchingSessions(), query = $('session-search').value;
    const matches = sessions.filter(session => sessionMatches(session, query));
    let pinned = false;
    for (const [id, selectedId, comparison] of [['session-select', sessionId, false], ['comparison-select', comparisonId, true]]) {
      const select = $(id), selected = sessions.find(session => session.id === selectedId);
      select.replaceChildren();
      if (comparison) select.add(new Option('No comparison', ''));
      if (selected && !matches.some(session => session.id === selectedId)) {
        select.add(new Option(`Current selection · ${sessionLabel(selected)}`, selectedId));
        pinned = true;
      }
      matches.forEach(session => select.add(new Option(sessionLabel(session), session.id)));
      if (!comparison && !select.options.length) select.add(new Option(sessions.length ? 'No sessions match your search' : `No ${isCV() ? 'C–V' : 'I–V'} sessions found`, ''));
      select.value = selected ? selectedId : '';
      select.disabled = state.busy || (!comparison && !selected && !matches.length);
    }
    const kind = isCV() ? 'C–V' : 'I–V';
    $('session-search-count').textContent = `${matches.length} / ${sessions.length} ${kind} sessions${pinned ? ' · Current selection kept' : ''}`;
    $('session-search-clear').disabled = state.busy || !query;
  }
  function cvEntries() { const cv=state.data?.cv_analysis || {};return {rows:cv.rows || [],columns:cv.columns || [],pixels:cv.pixels || []}; }
  function populateSessions(preferred = null) {
    const sessions=matchingSessions(), old=preferred || state.remembered[state.kind].session;
    const selected=sessions.find(s=>s.id===old) || defaultSession(sessions);
    renderSessionOptions(selected?.id || '', $('comparison-select').value);
    return selected;
  }
  function updateWorkspace() {
    document.querySelectorAll('[data-analysis-kind]').forEach(node=>{node.hidden=node.dataset.analysisKind!==state.kind;});
    for(const kind of ['CV','IV']){$(`analysis-tab-${kind.toLowerCase()}`).setAttribute('aria-selected',String(kind===state.kind));$(`analysis-tab-${kind.toLowerCase()}`).disabled=state.busy;}
    $('analysis-workspace').setAttribute('aria-labelledby',`analysis-tab-${state.kind.toLowerCase()}`);
    $('source-title').textContent=`${isCV() ? 'C–V' : 'I–V'} data source`;
    $('distribution-log-control').hidden=isCV();
    $('table-threshold').textContent=isCV()?'Vgl':'Threshold voltage';$('table-k').textContent=isCV()?'Vfd · total bias':'K candidate';$('table-current').textContent=isCV()?'Fit status':'Max |current|';
    $('stat-crossings-label').textContent=isCV()?'DEPLETION FITS':'THRESHOLD CROSSINGS';
    const options=isCV()?[['vgl','Gain-layer depletion Vgl'],['vfd','Full-depletion Vfd'],['current','Capacitance at reference bias']]:[['current','Current at reference bias'],['threshold','Current threshold voltage'],['k','K candidate voltage']];
    const metric=$('map-metric').value;
    $('map-metric').replaceChildren(...options.map(([value,label])=>new Option(label,value)));
    $('map-metric').value=options.some(([v])=>v===metric)&&!(isCV()&&metric==='current')?metric:options[0][0];
    const sorts=isCV()?[['label','Channel / target'],['vgl','Vgl: low to high'],['current_desc','Capacitance: high to low'],['current_asc','Capacitance: low to high']]:[['label','Channel / target'],['current_desc','Current: high to low'],['current_asc','Current: low to high'],['threshold','Threshold voltage']];
    $('trace-sort').replaceChildren(...sorts.map(([value,label])=>new Option(label,value)));
    $('cv-manual-windows').hidden=$('cv-fit-mode').value!=='manual';
    $('analysis-form').querySelectorAll('[data-analysis-kind="IV"] input,[data-analysis-kind="IV"] select').forEach(node=>{node.disabled=isCV()||state.busy;});
    $('analysis-form').querySelectorAll('[data-analysis-kind="CV"] input,[data-analysis-kind="CV"] select').forEach(node=>{node.disabled=!isCV()||state.busy;});
  }
  async function switchWorkspace(kind) {
    if(state.busy||state.kind===kind)return;
    state.remembered[state.kind]={session:$('session-select').value,reference:$('reference-voltage').value,search:$('session-search').value};
    state.kind=kind;state.data=null;state.selected.clear();state.dirty=false;state.request++;
    $('reference-voltage').value=state.remembered[kind].reference || (kind==='CV'?50:200);
    $('session-search').value=state.remembered[kind].search || '';
    $('comparison-select').value='';updateWorkspace();const selected=populateSessions();renderChartOptions();renderAll();setBusy(false);renderSessionDescription();
    if(selected)await analyzeSession();else message(`No ${kind==='CV'?'C–V':'I–V'} measurements were found. Import files or choose another workspace.`);
  }
  function metricValue(trace, metric = $('map-metric').value) {
    const m = trace.metrics || {};
    if (metric === 'vgl' || metric === 'vfd') return valueOrNull(fitOf(trace)[metric]);
    if (metric === 'threshold') return valueOrNull(m.threshold_voltage);
    if (metric === 'k') return valueOrNull(m.k_voltage);
    return valueOrNull(isCV() ? m.capacitance_at_reference : m.current_at_reference);
  }
  function metricUnit() { return $('map-metric').value === 'current' ? isCV() ? 'F' : 'A' : 'V'; }
  function formatMetric(v) { return metricUnit() === 'V' ? voltage(v) : quantity(v, metricUnit()); }
  function statusLabel(status) {
    return {crossed:'Crossed',left_censored:'Already above threshold',not_reached:'Not reached',unavailable:'Unavailable'}[status] || 'Unavailable';
  }
  function message(text, error = false) {
    $('analysis-message').textContent = text;
    $('analysis-message').classList.toggle('error', error);
    $('analysis-message').hidden = !text;
  }
  function setBusy(busy, caption = 'Analyzing measured files…') {
    state.busy = busy;
    document.body.classList.toggle('analysis-loading', busy && !!state.data);
    ['analyze-button','rescan-button','import-button','session-select','comparison-select'].forEach(id => { $(id).disabled = busy || (['session-select','analyze-button'].includes(id) && !matchingSessions().length); });
    $('session-search').disabled = busy;
    $('session-search-clear').disabled = busy || !$('session-search').value;
    $('analysis-form').querySelectorAll('input,select').forEach(control => { control.disabled = busy; });
    for(const kind of ['CV','IV'])$(`analysis-tab-${kind.toLowerCase()}`).disabled=busy;
    $('analysis-form').querySelectorAll('[data-analysis-kind]').forEach(section=>section.querySelectorAll('input,select').forEach(control=>{control.disabled=busy||section.dataset.analysisKind!==state.kind;}));
    $('analyze-button').textContent = busy ? caption : 'Analyze session ↗';
    ['export-csv','export-svg','export-png'].forEach(id => { $(id).disabled = busy || !state.data || state.dirty || (id !== 'export-csv' && !selectedTraces().length); });
    document.querySelectorAll('.cv-export').forEach(button=>{button.disabled=busy||!state.data||state.dirty;});
    $('source-status').textContent = busy ? 'PROCESSING' : state.dirty ? 'SETTINGS CHANGED' : sourceStatus();
  }
  async function api(path, body) {
    const response = await fetch(path, {method: body ? 'POST' : 'GET', headers: body ? {'Content-Type':'application/json','X-LGAD-Token':state.token} : {}, body: body ? JSON.stringify(body) : undefined, cache:'no-store'});
    if (!response.ok) {
      let error; try {error = await response.json();} catch (_) {error = {};}
      throw new Error(error.error || error.message || `Request failed (${response.status}).`);
    }
    return response.json();
  }
  function settings() {
    return {session_id:$('session-select').value, compare_session_id:$('comparison-select').value || null, analysis_kind:state.kind, current_channel:$('current-channel').value, voltage_axis:$('voltage-axis').value, reference_voltage:Number($('reference-voltage').value), threshold_current:Number($('threshold-current').value) * 1e-6, k_threshold:Number($('k-threshold').value), k_min_voltage:Number($('k-min-voltage').value), sweep_branch:$('sweep-branch').value, cv_min_r2:Number($('cv-min-r2').value),cv_fit_windows:isCV()&&$('cv-fit-mode').value==='manual'?[1,2,3].map(index=>['min','max'].map(bound=>Number($(`cv-window-${index}-${bound}`).value))):null};
  }
  function appliedSettings() { return state.data?.settings || settings(); }
  function provenance(s) { return s?.simulation === true ? 'SIMULATION' : s?.simulation === false ? 'MEASURED FILES' : 'UNVERIFIED SOURCE'; }
  function sessionLabel(s) {
    const mode = {channel:'pixels',row:'rows',column:'columns'}[s.selection_mode] || s.selection_mode || '';
    return `${s.simulation === true ? '[SIMULATION] ' : s.simulation === null ? '[UNVERIFIED] ' : ''}${s.sensor_name || s.id} · ${s.kind || 'I–V'} / ${mode} · ${s.date || ''} · ${s.file_count ?? '?'} files`;
  }
  function defaultSession(sessions) {
    const physical = sessions.filter(s => s.simulation === false);
    const full = isCV()?[]:sessions.filter(s => s.simulation !== true).filter(s => s.kind === 'IV' && s.selection_mode === 'channel' && s.file_count >= 100);
    const byDate = (a,b) => String(b.date || b.id).localeCompare(String(a.date || a.id));
    const completeGroups=isCV()?physical.filter(s=>s.status==='completed'&&['mixed','screening'].includes(s.selection_mode)):[];
    return [...completeGroups].sort(byDate)[0] || [...full].sort(byDate)[0] || physical.filter(s=>s.status==='completed').sort(byDate)[0] || [...physical].sort(byDate)[0] || sessions.filter(s => s.simulation !== true).sort(byDate)[0] || sessions[0];
  }
  async function scanSessions(selectId = null, analyze = true) {
    setBusy(true, 'Scanning files…'); message('');
    try {
      const listing = await api('/api/analysis/sessions');
      state.sessions = listing.sessions || [];
      const selected = populateSessions(selectId || $('session-select').value);
      $('source-roots').replaceChildren();
      for (const root of listing.roots || []) {
        const row = document.createElement('div'); row.textContent = `${root.label || root.id}: ${root.path}`; $('source-roots').append(row);
      }
      if (listing.reference) renderReference(listing.reference);
      $('analysis-connection').className = 'connection online'; $('analysis-connection').innerHTML = '<i></i>Local data online';
      setBusy(false); renderSessionDescription();
      if (!selected) {
        state.data = null; renderAll();
        message('No local measurement sessions were found. Import raw TXT or CSV files, or save a run from the measurement workspace.');
      } else if (analyze) await analyzeSession();
      if (listing.warnings?.length) renderWarnings([...(state.data?.warnings || []), ...listing.warnings]);
    } catch (error) {
      setBusy(false); message(error.message, true);
      $('analysis-connection').className = 'connection offline'; $('analysis-connection').innerHTML = '<i></i>Data connection failed';
    }
  }
  function renderSessionDescription() {
    const s = state.sessions.find(s => s.id === $('session-select').value);
    const source=state.data?.session?.id===s?.id?sourceStatus()==='LOCAL FILES'?'MEASURED FILES':sourceStatus():provenance(s);
    $('session-description').textContent = s ? `${source} · ${s.kind || ''} · ${s.selection_mode || 'channel'} measurements · ${s.file_count ?? '?'} files · ${s.source || 'local'}${s.status ? ` · ${s.status}` : ''}` : 'Import raw measurement files to begin.';
    $('session-path').textContent = s?.relative_path || '';
  }
  async function analyzeSession() {
    if (!$('session-select').value || !$('analysis-form').reportValidity()) return;
    const config = settings();
    if (config.compare_session_id === config.session_id) {message('Choose a different session for comparison, or select “No comparison”.', true);return;}
    const request = ++state.request; setBusy(true); message('');
    try {
      const data = await api('/api/analysis/analyze', config);
      if (request !== state.request) return;
      const previousSession = state.data?.session?.id;
      state.dirty = false;
      state.data = data; state.data.traces = data.traces || [];
      if (previousSession !== data.session?.id || !state.selected.size) state.selected = new Set(data.traces.slice(0,8).map(idOf));
      else state.selected = new Set(data.traces.filter(t => state.selected.has(idOf(t))).map(idOf));
      renderChartOptions(); renderAll(); renderSessionDescription();
      if (sourceStatus()==='MIXED PROVENANCE') message('MIXED PROVENANCE · This session contains traces with different acquisition origins. Simulated or unverified traces are identified individually; a mixed-source spatial projection is unavailable.');
      else if (data.session?.simulation === true || data.traces.some(t=>t.simulation===true)) message('SIMULATION DATA · These saved curves are simulated. They are not physical hardware measurements.');
      else if (data.session?.simulation === null) message('UNVERIFIED SOURCE · These files do not record whether acquisition was physical or simulated. Source values and provenance are retained.');
      setBusy(false);
    } catch (error) { if (request === state.request) {setBusy(false);message(error.message, true);} }
  }
  function renderReference(reference) {
    if (reference.commit) $('reference-commit').textContent = reference.commit;
    if (reference.url && /^https:\/\/github\.com\//.test(reference.url)) $('reference-link').href = reference.commit ? `https://github.com/icosivi/Torino_ETL_QAQC/tree/${reference.commit}` : reference.url;
  }
  function renderChartOptions() {
    const kind = state.kind;
    const options = kind === 'CV' ? [['cv_dual','C + inverse C²'],['cv','C–V capacitance'],['inverse_c2','Inverse C²'],['tracking','Voltage tracking']] : [['iv','I–V current'],['k','K factor'],['tracking','Voltage tracking']];
    const old = $('chart-kind').value;
    $('chart-kind').replaceChildren(...options.map(([value,label]) => new Option(label,value)));
    $('chart-kind').value = options.some(([v]) => v === old) ? old : options[0][0];
    state.chart = $('chart-kind').value;
    if (kind === 'CV') $('log-y').checked = false;
    $('current-channel').disabled = kind === 'CV';
    $('threshold-current').disabled = kind === 'CV';
    updateChartMode();
  }
  function renderAll() {renderSummary();renderWarnings(state.data?.warnings || []);renderLegend();renderMap();renderTable();renderCVAnalysis();drawChart();drawDistribution();if (state.data?.reference) renderReference(state.data.reference);if (state.data?.methodology?.length) renderMethodology();}
  function renderSummary() {
    const d = state.data, traces = d?.traces || [], s = d?.summary || {}, ref = Number(appliedSettings().reference_voltage), cv = isCV();
    $('stat-traces').textContent = d ? (s.trace_count ?? traces.length).toLocaleString('en-US') : '—';
    const mode = d?.session?.selection_mode || 'channel';
    const expected = s.expected_targets ?? (mode === 'channel' ? 256 : ['row','column'].includes(mode) ? 16 : null);
    $('stat-coverage').textContent = d ? `${s.observed_targets ?? traces.length}${expected ? ' / ' + expected : ''} ${mode === 'channel' ? 'pixels' : ['row','column'].includes(mode) ? mode + ' groups' : 'targets'} observed${sourceStatus()==='MIXED PROVENANCE'?' · mixed origins':sourceStatus()==='SIMULATION DATA'?' · simulated':sourceStatus()==='UNVERIFIED SOURCE'?' · unverified source':''}` : 'Waiting for a session';
    $('stat-points').textContent = d ? (s.point_count ?? traces.reduce((n,t) => n + (t.metrics?.point_count ?? t.points?.length ?? 0),0)).toLocaleString('en-US') : '—';
    $('stat-branch').textContent = `${{outward:'Outward',return:'Return',all:'All acquired'}[appliedSettings().sweep_branch]} sweep${appliedSettings().sweep_branch === 'all' ? ' branches' : ''}`;
    $('stat-current-label').textContent = cv ? 'MEDIAN EFFECTIVE Vgl' : `MEDIAN |I| AT ${number(ref)} V`;
    const values = traces.map(t => cv ? fitOf(t).vgl : t.metrics?.current_at_reference).filter(finite).sort((a,b) => a-b);
    const median = values.length ? (values[Math.floor((values.length-1)/2)] + values[Math.ceil((values.length-1)/2)]) / 2 : null;
    $('stat-current').textContent = cv ? voltage(median) : quantity(median,'A');
    const cvScope=state.data?.cv_analysis?.quantity_scope || '';
    $('stat-current-detail').textContent = d ? `${values.length} ${cv ? 'fits' : 'in range'} · ${traces.length-values.length} unavailable${cv&&String(cvScope).includes('group')?' · aggregate targets':''}` : 'Within the measured range only';
    const crossed = traces.filter(t => t.metrics?.threshold_status === 'crossed').length, left = traces.filter(t => t.metrics?.threshold_status === 'left_censored').length, unavailable = traces.filter(t => !t.metrics?.threshold_status || t.metrics.threshold_status === 'unavailable').length;
    const valid=traces.filter(t=>fitOf(t).status==='valid').length,provisional=traces.filter(t=>fitOf(t).status==='provisional').length;
    $('stat-crossings').textContent = d ? cv ? `${valid} valid` : String(crossed) : '—';
    $('stat-crossings-detail').textContent = cv ? `${provisional} provisional · ${traces.length-valid-provisional} unavailable` : d ? `${left} already above · ${unavailable} unavailable` : 'Unknown values remain unclassified';
    $('table-reference').textContent = `${cv ? 'C' : '|I|'} at ${number(ref)} V`;
  }
  function renderWarnings(warnings) {
    const all = [...new Set(warnings.map(w => typeof w === 'string' ? w : w.message || String(w)))];
    const d = state.data;
    if (d?.comparison) {
      const keys = new Set(d.traces.map(traceIdentity));
      const matched = d.comparison.traces.filter(t => keys.has(traceIdentity(t))).length;
      if (!matched) all.push('The comparison session has no matching trace identities (measurement type, target mode, and label). No comparison curves are overlaid.');
      else if (matched < d.traces.length || matched < d.comparison.traces.length) all.push(`Comparison overlays match ${matched} trace identities. Unmatched traces remain in their own session and are not paired.`);
      all.push(...(d.comparison.warnings || []).map(w => 'Comparison: ' + (typeof w === 'string' ? w : w.message || String(w))));
    }
    if (d && appliedSettings().voltage_axis === 'measured') {
      const available = d.traces.some(t => t.points?.some(p => finite(p.voltage_measured)));
      if (!available) all.unshift('Measured-voltage readback is unavailable. The displayed axis falls back to command voltage; physical voltage tracking is unknown.');
      else if (d.traces.some(t => t.voltage_source === 'command')) all.unshift('Some traces lack measured-voltage readback and use command voltage. Their physical bias and voltage tracking remain unverified.');
      else if (d.traces.some(t => t.points?.some(p => finite(p.voltage_command) && !finite(p.voltage_measured)))) all.unshift('Some measured-voltage samples are missing. These points remain gaps in the physical-axis plot.');
    }
    $('analysis-warnings').hidden = !all.length;
    $('analysis-warnings').innerHTML = `<ul>${all.map(w => `<li>${esc(w)}</li>`).join('')}</ul>`;
  }
  function renderMethodology() {
    // Fixed interpretation notes remain visible alongside source-derived calculation details.
    let extra = document.getElementById('methodology-source');
    if (!extra) {extra = document.createElement('p');extra.id='methodology-source';$('methodology-list').after(extra);}
    extra.textContent = state.data.methodology.join(' ');
  }
  function traceIdentity(t) { return `${t.kind || state.data?.session?.kind}|${t.selection_mode}|${labelOf(t)}`; }
  function selectedTraces() {return (state.data?.traces || []).filter(t => state.selected.has(idOf(t)));}
  function toggleTrace(id) {
    if (state.selected.has(id)) state.selected.delete(id);else state.selected.add(id);
    renderLegend();renderMap();renderTable();drawChart();
  }
  function renderLegend() {
    const traces = state.data?.traces || [];
    ['export-svg','export-png'].forEach(id => { $(id).disabled = state.busy || state.dirty || !selectedTraces().length; });
    $('curve-count').textContent = `${selectedTraces().length} / ${traces.length} SELECTED`;
    $('legend-note').textContent = state.data?.comparison ? 'SOLID: SESSION · DASHED: COMPARISON' : 'TRACE OVERLAYS · CLICK TO TOGGLE';
    const fragment = document.createDocumentFragment();
    traces.forEach(t => {
      const button = document.createElement('button');button.type='button';button.className='analysis-legend-item';button.setAttribute('aria-pressed',String(state.selected.has(idOf(t))));button.style.setProperty('--series', colorOf(t));
      button.innerHTML=`<i></i>${esc(labelOf(t))}`;button.addEventListener('click',() => toggleTrace(idOf(t)));fragment.append(button);
    });
    $('trace-legend').replaceChildren(fragment);
  }
  function traceSource(t) {return t.relative_path || t.source_file || t.filename || t.file || t.path || '';}
  function renderTable() {
    const query = $('trace-search').value.toLowerCase().trim();
    let traces = (state.data?.traces || []).filter(t => (!query || `${labelOf(t)} ${traceSource(t)} row ${t.row ?? ''} column ${t.column ?? ''}`.toLowerCase().includes(query)) && (!$('selected-only').checked || state.selected.has(idOf(t))));
    const sort = $('trace-sort').value;
    traces = [...traces].sort((a,b) => {
      if (sort === 'label') return labelOf(a).localeCompare(labelOf(b),'en',{numeric:true});
      const av = sort === 'vgl' ? fitOf(a).vgl : sort === 'threshold' ? a.metrics?.threshold_voltage : isCV()?a.metrics?.capacitance_at_reference:a.metrics?.current_at_reference, bv = sort === 'vgl' ? fitOf(b).vgl : sort === 'threshold' ? b.metrics?.threshold_voltage : isCV()?b.metrics?.capacitance_at_reference:b.metrics?.current_at_reference;
      if (!finite(av)) return finite(bv) ? 1 : 0;if (!finite(bv)) return -1;
      return sort === 'current_desc' ? bv-av : av-bv;
    });
    $('table-count').textContent = `${traces.length} / ${state.data?.traces?.length || 0} traces`;
    const cv = isCV();
    const rows = document.createDocumentFragment();
    traces.forEach(t => {
      const m=t.metrics||{}, tr=document.createElement('tr');tr.classList.toggle('is-selected',state.selected.has(idOf(t)));
      const check=document.createElement('td'), input=document.createElement('input');input.type='checkbox';input.checked=state.selected.has(idOf(t));input.setAttribute('aria-label',`Show ${labelOf(t)} in curve plot`);input.addEventListener('change',() => toggleTrace(idOf(t)));check.append(input);tr.append(check);
      const fit=fitOf(t),diagnostics = [t.simulation===true?'SIMULATION':t.simulation!==false?'Acquisition origin unverified':'',!cv&&m.limiting_suspected ? 'Current limiting suspected' : '', finite(m.tracking_error_max) && m.tracking_error_max > 1 ? `Max readback error ${voltage(m.tracking_error_max)}` : '', ...(cv ? fit.flags || [] : []),...(t.warnings || [])].filter(Boolean);
      const source = traceSource(t);
      const cells = [
        `<span class="analysis-trace-label" style="--series:${colorOf(t)}"><i></i>${esc(labelOf(t))}</span><span class="analysis-table-source" title="${esc(source)}">${esc(source || (t.selection_mode || 'channel') + ' measurement')}</span>`,
        quantity(cv ? m.capacitance_at_reference : m.current_at_reference,cv ? 'F' : 'A'),
        cv ? `${voltage(fit.vgl)}${finite(fit.fit_window_sensitivity)?`<span class="analysis-cell-small">window span ${voltage(fit.fit_window_sensitivity)}</span>`:''}` : `${voltage(m.threshold_voltage)}<span class="analysis-cell-small">${esc(statusLabel(m.threshold_status))}</span>`,
        cv ? voltage(fit.vfd) : voltage(m.k_voltage), voltage(m.max_reverse_bias),cv?`<span class="analysis-fit-badge ${esc(fit.status||'unavailable')}">${esc(fit.status||'unavailable')}</span>`:quantity(m.max_abs_current),finite(m.point_count) ? m.point_count.toLocaleString('en-US') : String(t.points?.length || 0),
        `<span class="analysis-flag">${esc(diagnostics.join(' · ') || 'No diagnostic flag')}</span>`
      ];
      const precise = [source, `${cv ? m.capacitance_at_reference : m.current_at_reference} ${cv ? 'F' : 'A'}`, cv?`${fit.vgl} V; fit-window span ${fit.fit_window_sensitivity} V`:`${m.threshold_voltage} V; ${statusLabel(m.threshold_status)}`, `${cv?fit.vfd:m.k_voltage} V`, `${m.max_reverse_bias} V`, cv?fit.status||'unavailable':`${m.max_abs_current} A`, String(m.point_count), diagnostics.join(' · ')];
      cells.forEach((html,i) => {const td=document.createElement('td');td.innerHTML=html;td.title=precise[i].replaceAll('null','unavailable').replaceAll('undefined','unavailable');tr.append(td);});rows.append(tr);
    });
    if (!traces.length) {const row=document.createElement('tr');row.innerHTML='<td colspan="9" class="analysis-empty">No traces match the current filters.</td>';rows.append(row);}
    $('metrics-table').replaceChildren(rows);
    $('table-subtitle').textContent = `${state.selected.size} curves selected. Summary CSV includes every trace${state.data?.comparison ? ' in both sessions' : ' in the session'}.`;
  }
  function traceIndex(t) {
    // The raw switch target is authoritative; row/column display names may vary by file format.
    const numeric = Number(t.target);
    if (t.target !== null && t.target !== undefined && t.target !== '' && Number.isInteger(numeric) && numeric >= 0 && numeric < 256) return numeric;
    const match = labelOf(t).match(/^(?:channel\s*)?([A-P])(\d{1,2})$/i);
    if (match) return (match[1].toUpperCase().charCodeAt(0)-65)*16+Number(match[2]);
    return finite(t.row) && finite(t.column) ? t.row*16+t.column : null;
  }
  function mapColor(value, min, max, linear = false) {
    if (!finite(value)) return '#0a140e';
    let fraction = max > min ? (value-min)/(max-min) : .6;
    if (!linear && (metricUnit() === 'A' || metricUnit() === 'F')) {
      if (min > 0 && max > min && value > 0) fraction=(Math.log10(value)-Math.log10(min))/(Math.log10(max)-Math.log10(min));
    }
    fraction=Math.max(0,Math.min(1,fraction));
    const stops=[[14,50,41],[22,120,82],[54,204,102],[200,252,112]], position=fraction*3, i=Math.min(2,Math.floor(position)), f=position-i;
    return `rgb(${stops[i].map((v,k) => Math.round(v+(stops[i+1][k]-v)*f)).join(',')})`;
  }
  function renderMap() {
    const traces=state.data?.traces || [], mode=state.data?.map?.mode || state.data?.session?.selection_mode || 'channel', pixel=['pixel','channel'].includes(mode);
    const metric=$('map-metric').value, values=traces.map(t => metricValue(t)).filter(finite), min=values.length ? Math.min(...values) : 0, max=values.length ? Math.max(...values) : 0;
    $('map-title').textContent = pixel ? '16 × 16 channel map' : ['row','column'].includes(mode) ? `${mode === 'row' ? 'Row' : 'Column'} group metrics` : 'Observed target metrics';
    $('map-subtitle').textContent = metric === 'current' ? `${isCV() ? 'Capacitance' : 'Current magnitude'} at ${number(Number(appliedSettings().reference_voltage))} V` : metric === 'vgl' ? 'Gain-layer depletion · first intersection of 1/C² fits' : metric === 'vfd' ? 'Full depletion · second intersection at total bias' : metric === 'threshold' ? 'First observed current-threshold crossing' : 'K factor candidate voltage';
    $('map-note').textContent = pixel ? 'Click an observed channel to toggle its curve. The map shows the whole session.' : isCV() ? 'Each bar is one aggregate target. Effective group Vgl is not an individual PAD measurement.' : ['row','column'].includes(mode) ? 'Each bar is one measured group. Group current is not divided across pixels.' : 'Target locations are mixed or unspecified. Values are listed without inferring pixel coordinates.';
    $('map-scale').hidden = !values.length;
    $('map-scale-min').textContent=formatMetric(min);$('map-scale-max').textContent=formatMetric(max);
    const logScale = ['A','F'].includes(metricUnit()) && min > 0 && max > min;
    $('map-scale').title = logScale ? 'Logarithmic color scale' : 'Linear color scale';
    if (values.length) $('map-note').textContent += logScale ? ' Log color scale.' : ' Linear color scale.';
    if (!traces.length) {$('channel-map').innerHTML='<p class="analysis-empty">No channel data loaded.</p>';return;}
    const container=document.createElement('div');
    if (pixel) {
      container.className='analysis-pixel-grid';
      const byTarget=new Map(traces.map(t => [traceIndex(t),t]));
      for(let row=-1;row<16;row++) for(let col=-1;col<16;col++) {
        if(row<0||col<0) {const label=document.createElement('span');label.className='axis-label';label.textContent=row<0 ? col<0 ? '' : String(col).padStart(2,'0') : String.fromCharCode(65+row);container.append(label);continue;}
        const target=row*16+col,trace=byTarget.get(target),value=trace ? metricValue(trace) : null,button=document.createElement('button'),label=`${String.fromCharCode(65+row)}${String(col).padStart(2,'0')}`;
        button.type='button';button.className='analysis-pixel';button.classList.toggle('is-missing',!finite(value));button.classList.toggle('is-selected',!!trace&&state.selected.has(idOf(trace)));button.style.setProperty('--cell',mapColor(value,min,max));button.textContent=label;
        const detail=trace ? `${labelOf(trace)} · ${formatMetric(value)}${metric==='threshold' ? ' · '+statusLabel(trace.metrics?.threshold_status) : ''}` : `${label} · NA · Not observed`;
        button.title=detail;button.setAttribute('aria-label',detail);button.setAttribute('aria-pressed',String(!!trace&&state.selected.has(idOf(trace))));
        if(trace) button.addEventListener('click',() => toggleTrace(idOf(trace)));else button.disabled=true;
        container.append(button);
      }
    } else {
      container.className='analysis-group-map';
      [...traces].sort((a,b) => labelOf(a).localeCompare(labelOf(b),'en',{numeric:true})).forEach(t => {
        const val=metricValue(t),button=document.createElement('button');button.type='button';button.className='analysis-group-row';button.classList.toggle('is-selected',state.selected.has(idOf(t)));button.setAttribute('aria-pressed',String(state.selected.has(idOf(t))));button.title=`${labelOf(t)} · ${formatMetric(val)}`;
        const width=finite(val)&&max>0 ? Math.max(1,val/max*100) : 0;
        button.innerHTML=`<span>${esc(labelOf(t))}</span><span class="analysis-group-track"><i style="width:${width}%;background:${mapColor(val,min,max)}"></i></span><span class="analysis-group-value">${esc(formatMetric(val))}</span>`;
        button.addEventListener('click',()=>toggleTrace(idOf(t)));container.append(button);
      });
    }
    $('channel-map').replaceChildren(container);
  }
  function prepareCanvas(canvas) {
    const box=canvas.getBoundingClientRect(), width=Math.max(250,box.width),height=Math.max(100,box.height),ratio=window.devicePixelRatio||1;
    canvas.width=Math.round(width*ratio);canvas.height=Math.round(height*ratio);
    const ctx=canvas.getContext('2d');ctx.setTransform(ratio,0,0,ratio,0,0);ctx.clearRect(0,0,width,height);ctx.font='9px "Liberation Mono",monospace';
    return {ctx,width,height};
  }
  function cvStats(entries) {
    const values=entries.map(entry=>entry.vgl).filter(finite);
    if(!values.length)return 'No identifiable fits';
    const mean=values.reduce((a,b)=>a+b,0)/values.length,variance=values.length>1?values.reduce((a,b)=>a+(b-mean)**2,0)/(values.length-1):null;
    return `${values.length} fits · mean ${number(mean,4)} V · sample SD ${finite(variance)?number(Math.sqrt(variance),3)+' V':'NA'}`;
  }
  function renderCVAnalysis() {
    if(!isCV())return;
    const groups=cvEntries();
    $('cv-group-panel').hidden=!(groups.rows.length||groups.columns.length);
    $('cv-row-stat').textContent=cvStats(groups.rows);$('cv-column-stat').textContent=cvStats(groups.columns);
    const old=$('cv-fit-trace').value,traces=state.data?.traces||[];
    $('cv-fit-trace').replaceChildren(...traces.map(t=>new Option(`${labelOf(t)} · ${fitOf(t).status||'unavailable'}`,idOf(t))));
    if(traces.some(t=>idOf(t)===old))$('cv-fit-trace').value=old;
    else if(traces.length)$('cv-fit-trace').value=idOf(traces[0]);
    else $('cv-fit-trace').add(new Option('No C–V data loaded',''));
    drawCVProfiles();drawCVFit();renderCVProjection();
  }
  function drawCVProfiles() {
    if(!isCV())return;
    const groups=cvEntries(),all=[...groups.rows,...groups.columns].filter(entry=>finite(entry.vgl));
    let min=all.length?Math.min(...all.map(entry=>entry.vgl)):0,max=all.length?Math.max(...all.map(entry=>entry.vgl)):1;
    const pad=Math.max(.1,(max-min)*.18);min-=pad;max+=pad;
    for(const [name,entries,color] of [['row',groups.rows,'#39ff7a'],['column',groups.columns,'#83e6ec']]){
      const {ctx,width,height}=prepareCanvas($(`cv-${name}-profile`)),margin={left:53,right:15,top:14,bottom:39},pw=width-margin.left-margin.right,ph=height-margin.top-margin.bottom;
      const sx=index=>margin.left+index/15*pw,sy=value=>margin.top+ph-(value-min)/(max-min)*ph;
      ctx.strokeStyle='#12301d';ctx.fillStyle='#78a987';ctx.textAlign='right';ctx.textBaseline='middle';
      ticks(min,max,5).forEach(value=>{const y=sy(value);ctx.beginPath();ctx.moveTo(margin.left,y);ctx.lineTo(width-margin.right,y);ctx.stroke();ctx.fillText(number(value,4),margin.left-7,y);});
      ctx.textAlign='center';ctx.textBaseline='top';for(let index=0;index<16;index++)ctx.fillText(name==='row'?String.fromCharCode(65+index):String(index).padStart(2,'0'),sx(index),height-margin.bottom+10);
      ctx.save();ctx.translate(10,margin.top+ph/2);ctx.rotate(-Math.PI/2);ctx.textAlign='center';ctx.fillText('Effective Vgl (V)',0,0);ctx.restore();
      if(!entries.length){ctx.textAlign='center';ctx.fillText(`No ${name} groups in this session`,width/2,height/2);continue;}
      ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.beginPath();let connected=false,previousIndex=null;
      for(const entry of [...entries].sort((a,b)=>(a.axis_index??0)-(b.axis_index??0))){const index=entry.axis_index??(name==='row'?entry.row:entry.column);if(!finite(entry.vgl)||!finite(index)){connected=false;continue;}const x=sx(index),y=sy(entry.vgl);if(connected&&index===previousIndex+1)ctx.lineTo(x,y);else ctx.moveTo(x,y);connected=true;previousIndex=index;}ctx.stroke();
      for(const entry of entries){const index=entry.axis_index??(name==='row'?entry.row:entry.column);if(!finite(entry.vgl)||!finite(index))continue;const x=sx(index),y=sy(entry.vgl),span=entry.fit_window_sensitivity;
        if(finite(span)&&span>0){ctx.strokeStyle=color;ctx.globalAlpha=.5;ctx.beginPath();ctx.moveTo(x,Math.max(margin.top,sy(entry.vgl+span/2)));ctx.lineTo(x,Math.min(margin.top+ph,sy(entry.vgl-span/2)));ctx.stroke();ctx.globalAlpha=1;}
        ctx.beginPath();ctx.arc(x,y,3.5,0,Math.PI*2);ctx.fillStyle=entry.status==='valid'?color:'#051109';ctx.fill();ctx.strokeStyle=color;ctx.stroke();
      }
    }
  }
  function drawCVFit() {
    if(!isCV())return;
    const trace=(state.data?.traces||[]).find(t=>idOf(t)===$('cv-fit-trace').value),fit=trace?fitOf(trace):{},windows=fit.windows||[];
    $('cv-fit-status').textContent=(fit.status||'no fit').toUpperCase();$('cv-fit-status').className=`analysis-fit-badge ${fit.status||'unavailable'}`;
    $('cv-fit-values').innerHTML=`<span>Vgl<strong>${esc(voltage(fit.vgl))}</strong></span><span>Vfd · total bias<strong>${esc(voltage(fit.vfd))}</strong></span><span>Fit-window span<strong>${esc(voltage(fit.fit_window_sensitivity))}</strong></span>`;
    const detail=windows.map(w=>`${w.name||'Region'}: ${w.count??w.points?.length??0} points, R² ${number(w.r2,3)}`);
    $('cv-fit-flags').textContent=[...(fit.flags||[]),...detail].join(' · ')||'Choose a C–V session to inspect its fit.';
    const {ctx,width,height}=prepareCanvas($('cv-fit-chart')),points=(trace?.points||[]).map(p=>({x:finite(p.voltage)?Math.abs(p.voltage):null,y:finite(p.capacitance)&&p.capacitance>0?1/(p.capacitance/1e-12)**2:null})).filter(p=>finite(p.x)&&finite(p.y));
    if(!points.length){ctx.fillStyle='#78a987';ctx.textAlign='center';ctx.fillText('No valid positive-capacitance samples',width/2,height/2);return;}
    const margin={left:66,right:20,top:23,bottom:40},pw=width-margin.left-margin.right,ph=height-margin.top-margin.bottom,xmin=Math.min(...points.map(p=>p.x)),xmax=Math.max(...points.map(p=>p.x)),ymax=Math.max(...points.map(p=>p.y))*1.1||1,sx=x=>margin.left+(x-xmin)/(xmax-xmin||1)*pw,sy=y=>margin.top+ph-y/ymax*ph;
    ctx.strokeStyle='#12301d';ctx.fillStyle='#78a987';ctx.textAlign='center';ctx.textBaseline='top';ticks(xmin,xmax,6).forEach(v=>{ctx.beginPath();ctx.moveTo(sx(v),margin.top);ctx.lineTo(sx(v),margin.top+ph);ctx.stroke();ctx.fillText(number(v),sx(v),height-margin.bottom+8);});
    ctx.textAlign='right';ctx.textBaseline='middle';ticks(0,ymax,5).forEach(v=>{ctx.beginPath();ctx.moveTo(margin.left,sy(v));ctx.lineTo(width-margin.right,sy(v));ctx.stroke();ctx.fillText(number(v,3),margin.left-7,sy(v));});
    ctx.save();ctx.translate(11,margin.top+ph/2);ctx.rotate(-Math.PI/2);ctx.textAlign='center';ctx.fillText('1 / C² (pF⁻²)',0,0);ctx.restore();ctx.textAlign='center';ctx.fillText('|Bias voltage| (V)',margin.left+pw/2,height-8);
    ctx.save();ctx.beginPath();ctx.rect(margin.left,margin.top,pw,ph);ctx.clip();
    for(const point of points){ctx.fillStyle='#51775e';ctx.beginPath();ctx.arc(sx(point.x),sy(point.y),2.2,0,Math.PI*2);ctx.fill();}
    windows.forEach((window,index)=>{const color=['#39ff7a','#ffcb78','#83e6ec'][index%3];ctx.fillStyle=color;for(const point of window.points||[]){if(!finite(point.voltage)||!finite(point.inverse_c2))continue;ctx.beginPath();ctx.arc(sx(Math.abs(point.voltage)),sy(point.inverse_c2),3,0,Math.PI*2);ctx.fill();}
      if(finite(window.slope)&&finite(window.intercept)){ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.setLineDash([5,3]);ctx.beginPath();ctx.moveTo(sx(xmin),sy(window.slope*xmin+window.intercept));ctx.lineTo(sx(xmax),sy(window.slope*xmax+window.intercept));ctx.stroke();}
    });ctx.setLineDash([2,4]);
    for(const [key,color] of [['vgl','#c7ff68'],['vfd','#cfaaff']])if(finite(fit[key])){ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(sx(fit[key]),margin.top);ctx.lineTo(sx(fit[key]),margin.top+ph);ctx.stroke();ctx.fillStyle=color;ctx.textAlign='left';ctx.fillText(`${key==='vgl'?'Vgl':'Vfd'} ${number(fit[key],4)} V`,sx(fit[key])+4,margin.top+(key==='vgl'?10:24));}
    ctx.restore();ctx.setLineDash([]);
  }
  function renderCVProjection() {
    if(!isCV())return;
    const projection=state.data?.cv_analysis?.projection,values=(projection?.values||[]).filter(p=>finite(p.value)),byCell=new Map(values.map(p=>[`${p.row}:${p.column}`,p]));
    $('cv-projection-scale').hidden=!values.length;
    const min=values.length?Math.min(...values.map(p=>p.value)):0,max=values.length?Math.max(...values.map(p=>p.value)):0;
    $('cv-projection-min').textContent=voltage(min);$('cv-projection-max').textContent=voltage(max);
    $('cv-projection-note').textContent=projection?.warning||'An additive row/column model estimates spatial trends. It cannot recover independent PAD values or local defects.';
    document.querySelectorAll('[data-chart="vgl_projection"]').forEach(button=>{button.disabled=!values.length||state.busy||state.dirty;});
    if(!values.length){$('cv-projection-map').innerHTML='<p class="analysis-empty">Both row and column Vgl fits are required. Missing or unidentifiable groups remain empty.</p>';return;}
    const container=document.createElement('div');container.className='analysis-pixel-grid analysis-projection-grid';
    for(let row=-1;row<16;row++)for(let col=-1;col<16;col++){
      if(row<0||col<0){const label=document.createElement('span');label.className='axis-label';label.textContent=row<0?col<0?'':String(col).padStart(2,'0'):String.fromCharCode(65+row);container.append(label);continue;}
      const point=byCell.get(`${row}:${col}`),cell=document.createElement('span'),label=`${String.fromCharCode(65+row)}${String(col).padStart(2,'0')}`;cell.className=`analysis-pixel analysis-projection-cell${point?'':' is-missing'}`;cell.style.setProperty('--cell',mapColor(point?.value,min,max,true));cell.tabIndex=0;cell.textContent=label;
      const description=`${label} · ${point?voltage(point.value):'NA'} · additive row/column Vgl estimate · not individually measured${point?.status?` · ${point.status}`:''}`;cell.title=description;cell.setAttribute('aria-label',description);container.append(cell);
    }
    $('cv-projection-map').replaceChildren(container);
  }
  function chartPoint(p, kind, trace, logY) {
    if (kind === 'tracking') {
      const polarity = trace.voltage_polarity ?? -1;
      return {
        x: finite(p.voltage_command) ? polarity * p.voltage_command : null,
        y: finite(p.voltage_measured) ? polarity * p.voltage_measured : null,
        p,
      };
    }
    const absoluteIV = kind === 'iv' && logY;
    const x = absoluteIV && finite(p.voltage) ? Math.abs(p.voltage) : p.voltage;
    let y = null;
    if (kind === 'k') {
      y = p.k_factor;
    } else if (kind === 'cv' || kind === 'cv_dual' || kind === 'inverse_c2') {
      if (finite(p.capacitance)) {
        const picofarads = p.capacitance / 1e-12;
        if (kind === 'cv' || kind === 'cv_dual') y = picofarads;
        else if (picofarads > 0) y = 1 / picofarads ** 2;
      }
    } else {
      const current = p[`current_${appliedSettings().current_channel}`];
      if (finite(current)) {
        const microamps = current * MICROAMPS_PER_AMP;
        y = absoluteIV ? Math.abs(microamps) : microamps;
      }
    }
    return {x, y, p};
  }
  function updateChartMode() {
    state.chart=$('chart-kind').value;
    const logAllowed=['iv','cv','cv_dual','inverse_c2'].includes(state.chart);
    $('log-y').disabled=!logAllowed;if(!logAllowed) $('log-y').checked=false;
    const titles={iv:$('log-y').checked ? 'I–V current magnitude' : 'Signed I–V curves',k:'K factor diagnostic',tracking:'Voltage tracking',cv:'Measured C–V curves',cv_dual:'Capacitance + inverse C²',inverse_c2:'Inverse capacitance squared'};
    $('plot-title').textContent=titles[state.chart];
    $('chart-note').textContent=state.chart==='tracking' ? 'Commanded vs measured reverse bias (−V for KNU data), preserving opposite-polarity readback. Dotted diagonal: ideal tracking.' : state.chart==='k' ? 'K = (V/I) × dI/dV. Candidate crossings require the configured threshold and minimum bias; they are not confirmed breakdown voltages.' : state.chart==='cv_dual' ? 'Solid: capacitance on left axis · dashed: 1/C² on right linear axis. Log Y applies to capacitance only. Inspect depletion intersections in the fit review below.' : 'Curves keep acquisition order and branch boundaries. Values are not extrapolated beyond observations.';
    drawChart();
  }
  function chartSeries(logY) {
    const selected=selectedTraces(), kind=state.chart;
    const series=selected.map((t,i)=>({trace:t,label:labelOf(t),color:colorOf(t),comparison:false,dash:i>=PALETTE.length ? [5,2,1,2] : [],points:(t.points||[]).map(p=>chartPoint(p,kind,t,logY))}));
    const comparison=state.data?.comparison;
    if(comparison?.traces) {
      const matchKey = traceIdentity;
      const indexed = new Map(selected.map(t => [matchKey(t),t]));
      comparison.traces.forEach(t=> {
        const matched=indexed.get(matchKey(t)); if (!matched) return;
        series.push({trace:t,label:`${labelOf(t)} · comparison`,color:colorOf(matched),comparison:true,dash:[5,4],points:(t.points||[]).map(p=>chartPoint(p,kind,t,logY))});
      });
    }
    if(kind==='cv_dual'){
      const inverse=series.map(s=>({...s,label:`${s.label} · 1/C²`,axis:'right',pointKind:'inverse_c2',dash:s.comparison?[2,2]:[6,4],points:(s.trace.points||[]).map(p=>chartPoint(p,'inverse_c2',s.trace,false))}));
      series.forEach(s=>{s.pointKind='cv';});series.push(...inverse);
    }
    return series;
  }
  function ticks(min,max,count=6,log=false) {
    if(log){const list=[];for(let power=Math.ceil(min);power<=Math.floor(max);power++)list.push(power);if(!list.length)return[min,max];return list.filter((_,i)=>i%Math.max(1,Math.ceil(list.length/8))===0);}
    const rough=(max-min)/Math.max(1,count-1), power=10**Math.floor(Math.log10(rough||1)), factor=rough/power, step=(factor<=1?1:factor<=2?2:factor<=5?5:10)*power;
    const list=[];for(let v=Math.ceil(min/step)*step;v<=max+step*1e-6&&list.length<30;v+=step)list.push(v);return list;
  }
  function logIVBiasTicks(maxBias) {
    const approximateStep = (maxBias || 1) / 5;
    const magnitude = 10 ** Math.floor(Math.log10(approximateStep));
    const step = [1, 2, 2.5, 5, 10].map(factor => factor * magnitude)
      .find(candidate => candidate >= approximateStep);
    const intervals = Math.ceil((maxBias || 1) / step);
    return Array.from({length: intervals + 1}, (_, index) => index * step);
  }
  function drawChart() {
    const canvas = $('main-chart'), {ctx, width, height} = prepareCanvas(canvas);
    const log = $('log-y').checked && !$('log-y').disabled;
    const kind = state.chart, series = chartSeries(log);
    state.hitPoints=[];
    const dual=kind==='cv_dual',points=series.filter(s=>s.axis!=='right').flatMap(s=>s.points.filter(p=>finite(p.x)&&finite(p.y)&&(!log||p.y>0))),rightPoints=series.filter(s=>s.axis==='right').flatMap(s=>s.points.filter(p=>finite(p.x)&&finite(p.y)));
    const unitLabel=kind==='tracking' ? 'Measured reverse bias (V)' : kind==='k' ? 'K factor (dimensionless)' : ['cv','cv_dual'].includes(kind) ? 'Capacitance (pF)' : kind==='inverse_c2' ? '1 / C² (pF⁻²)' : `${log ? '|' : ''}${appliedSettings().current_channel.toUpperCase()} current${log ? '|' : ''} (µA)`;
    $('plot-subtitle').textContent=state.data ? `${state.data.session?.sensor_name||'Session'} · ${appliedSettings().voltage_axis==='measured' ? 'measured' : 'command'} bias · ${selectedTraces().length} / ${state.data.traces.length} traces${state.data.comparison ? ' + comparison' : ''}` : 'Choose a session to inspect its raw traces.';
    $('chart-empty').hidden=!!points.length;
    $('chart-empty').textContent=!state.data ? 'Select a measurement session to display curves.' : !state.selected.size ? 'Select a channel from the map, legend, or table to display its curve.' : kind==='tracking' ? 'No measured-voltage readback is available for the selected traces.' : 'No valid values for this view and sweep selection.';
    const margin={left:72,right:dual?77:22,top:28,bottom:49}, pw=width-margin.left-margin.right,ph=height-margin.top-margin.bottom;
    let xmin=0,xmax=1,ymin=0,ymax=1;
    if(points.length){
      xmin=Infinity;xmax=-Infinity;ymin=Infinity;ymax=-Infinity;
      for(const p of points){const y=log?Math.log10(p.y):p.y;xmin=Math.min(xmin,p.x);xmax=Math.max(xmax,p.x);ymin=Math.min(ymin,y);ymax=Math.max(ymax,y);}
      xmin=Math.min(0,xmin);xmax=Math.max(0,xmax);if(xmin===xmax)xmax=xmin+1;
      if(log){ymin=Math.floor(ymin);ymax=Math.ceil(ymax);if(ymax===ymin)ymax=ymin+1;}
      else{if(['cv','cv_dual','tracking','inverse_c2'].includes(kind))ymin=Math.min(0,ymin);const pad=(ymax-ymin||Math.abs(ymax)||1)*.08;ymax+=pad;ymin-=pad;}
      if(ymax===ymin)ymax=ymin+1;
    }
    if(kind==='tracking'){const low=Math.min(xmin,ymin),high=Math.max(xmax,ymax);xmin=low;ymin=low;xmax=high;ymax=high;}
    const logIV = kind === 'iv' && log;
    const xTicks = logIV ? logIVBiasTicks(xmax) : ticks(xmin, xmax, Math.floor(width / 100));
    if (logIV) xmax = xTicks[xTicks.length - 1];
    const sx=x=>margin.left+(x-xmin)/(xmax-xmin)*pw,sy=y=>margin.top+ph-((log?Math.log10(y):y)-ymin)/(ymax-ymin)*ph;
    const rightMax=Math.max(1e-12,...rightPoints.map(p=>p.y))*1.08,syRight=y=>margin.top+ph-y/rightMax*ph;
    ctx.lineWidth=1;ctx.strokeStyle='#12301d';ctx.fillStyle='#78a987';ctx.textAlign='center';ctx.textBaseline='top';
    xTicks.forEach(x=>{ctx.beginPath();ctx.moveTo(sx(x),margin.top);ctx.lineTo(sx(x),margin.top+ph);ctx.stroke();ctx.fillText(number(x,3),sx(x),margin.top+ph+10);});
    ctx.textAlign='right';ctx.textBaseline='middle';
    ticks(ymin, ymax, 6, log).forEach(tick => {
      const value = log ? 10 ** tick : tick;
      const position = sy(value);
      let label = number(value);
      if (log) label = logIV ? `1e${tick >= 0 ? '+' : ''}${tick}` : `10^${tick}`;
      ctx.beginPath();
      ctx.moveTo(margin.left, position);
      ctx.lineTo(margin.left + pw, position);
      ctx.stroke();
      ctx.fillText(label, margin.left - 8, position);
    });
    const measured = appliedSettings().voltage_axis === 'measured';
    let xLabel = `${measured ? 'Measured' : 'Commanded'} reverse bias (V)`;
    if (kind === 'tracking') xLabel = 'Commanded reverse bias (V)';
    if (kind === 'iv' && log) {
      const source = measured ? 'measured with command fallback' : 'commanded';
      xLabel = `|Bias voltage| (V) · ${source}`;
    }
    ctx.strokeStyle='#285d38';ctx.strokeRect(margin.left,margin.top,pw,ph);ctx.fillStyle='#8bc79a';ctx.textAlign='center';ctx.textBaseline='bottom';ctx.fillText(xLabel,margin.left+pw/2,height-6);
    ctx.save();ctx.translate(13,margin.top+ph/2);ctx.rotate(-Math.PI/2);ctx.fillText(unitLabel,0,0);ctx.restore();
    if(dual){ctx.fillStyle='#83e6ec';ctx.textAlign='left';ctx.textBaseline='middle';ticks(0,rightMax,5).forEach(value=>ctx.fillText(number(value,3),width-margin.right+8,syRight(value)));ctx.save();ctx.translate(width-10,margin.top+ph/2);ctx.rotate(-Math.PI/2);ctx.textAlign='center';ctx.fillText('1 / C² (pF⁻²)',0,0);ctx.restore();}
    ctx.save();ctx.beginPath();ctx.rect(margin.left,margin.top,pw,ph);ctx.clip();
    if(kind==='tracking'&&points.length){ctx.strokeStyle='#547963';ctx.setLineDash([2,5]);ctx.beginPath();ctx.moveTo(sx(xmin),sy(xmin));ctx.lineTo(sx(xmax),sy(xmax));ctx.stroke();}
    if(kind==='k'&&points.length){const threshold=Number(appliedSettings().k_threshold);if(threshold>=ymin&&threshold<=ymax){ctx.strokeStyle='#a4b87b';ctx.setLineDash([3,5]);ctx.beginPath();ctx.moveTo(sx(0),sy(threshold));ctx.lineTo(sx(xmax),sy(threshold));ctx.stroke();}}
    for(const seriesItem of series){ctx.strokeStyle=seriesItem.color;ctx.lineWidth=seriesItem.comparison?1.4:1.6;ctx.setLineDash(seriesItem.dash);ctx.globalAlpha=seriesItem.comparison?.7:.9;ctx.beginPath();let previous=null;
      const yScale=seriesItem.axis==='right'?syRight:sy,seriesLog=log&&seriesItem.axis!=='right';
      for(const point of seriesItem.points){if(!finite(point.x)||!finite(point.y)||(seriesLog&&point.y<=0)){previous=null;continue;}const x=sx(point.x),y=yScale(point.y),branch=point.p.sweep_leg ?? point.p.leg ?? point.p.branch;
        if(!previous||branch!==previous.branch)ctx.moveTo(x,y);else ctx.lineTo(x,y);previous={branch};state.hitPoints.push({x,y,point,series:seriesItem});}
      ctx.stroke();if(seriesItem.points.filter(p=>finite(p.x)&&finite(p.y)).length===1){const p=seriesItem.points.find(p=>finite(p.x)&&finite(p.y));if(!seriesLog||p.y>0){ctx.beginPath();ctx.arc(sx(p.x),yScale(p.y),2.5,0,Math.PI*2);ctx.fillStyle=seriesItem.color;ctx.fill();}}
    }
    ctx.restore();ctx.globalAlpha=1;ctx.setLineDash([]);
  }
  function drawDistribution() {
    const {ctx,width,height}=prepareCanvas($('distribution-chart')), metric=$('map-metric').value, traces=state.data?.traces||[],values=traces.map(t=>metricValue(t)).filter(finite), log=$('distribution-log').checked&&metric==='current';
    const groups=cvEntries();
    if(isCV()&&['vgl','vfd'].includes(metric)&&(groups.rows.length||groups.columns.length)){
      const series=[{entries:groups.rows,label:'Rows',color:'#39ff7a'},{entries:groups.columns,label:'Columns',color:'#83e6ec'}].map(item=>({...item,values:item.entries.map(e=>e[metric]).filter(finite)}));
      const all=series.flatMap(item=>item.values);$('distribution-empty').hidden=!!all.length;$('distribution-log').disabled=true;
      $('distribution-title').textContent=`Effective group ${metric==='vgl'?'Vgl':'Vfd'} distributions`;
      $('distribution-subtitle').textContent=`Rows (${series[0].values.length}) and columns (${series[1].values.length}) shown separately · includes provisional fits · group values are not PAD values`;
      if(!all.length)return;
      let min=Math.min(...all),max=Math.max(...all);if(min===max){min-=.1;max+=.1;}
      const count=Math.max(3,Math.min(16,Math.ceil(Math.sqrt(all.length)))),step=(max-min)/count;
      series.forEach(item=>{item.bins=Array(count).fill(0);item.values.forEach(v=>item.bins[Math.min(count-1,Math.floor((v-min)/step))]++);});
      const margin={left:48,right:22,top:23,bottom:39},pw=width-margin.left-margin.right,ph=height-margin.top-margin.bottom,maxCount=Math.max(1,...series.flatMap(item=>item.bins)),sx=v=>margin.left+(v-min)/(max-min)*pw;
      ctx.fillStyle='#78a987';ctx.textAlign='right';ctx.textBaseline='middle';ctx.strokeStyle='#12301d';ticks(0,maxCount,4).filter(Number.isInteger).forEach(v=>{const y=margin.top+ph-v/maxCount*ph;ctx.beginPath();ctx.moveTo(margin.left,y);ctx.lineTo(margin.left+pw,y);ctx.stroke();ctx.fillText(String(v),margin.left-8,y);});
      series.forEach((item,j)=>{ctx.fillStyle=item.color;item.bins.forEach((n,i)=>{const h=n/maxCount*ph;ctx.globalAlpha=.7;ctx.fillRect(sx(min+i*step)+j*pw/count/2+1,margin.top+ph-h,Math.max(1,pw/count/2-2),h);});ctx.globalAlpha=1;ctx.fillRect(margin.left+j*135,5,10,4);ctx.textAlign='left';ctx.fillText(item.label,margin.left+16+j*135,8);});
      ctx.textAlign='center';ctx.textBaseline='top';ticks(min,max,Math.floor(width/100)).forEach(v=>ctx.fillText(voltage(v),sx(v),height-margin.bottom+9));
      return;
    }
    $('distribution-empty').hidden=!!values.length;
    const useLog=log&&!isCV();
    $('distribution-log').disabled=metric!=='current'||isCV();
    $('distribution-title').textContent=metric==='current' ? `${isCV()?'Capacitance':'Current'} distribution` : metric==='vgl'?'PAD Vgl distribution':metric==='vfd'?'PAD Vfd distribution':metric==='threshold'?'Threshold-voltage distribution':'K candidate distribution';
    $('distribution-subtitle').textContent=state.data ? `${values.length} available · ${traces.length-values.length} unavailable · whole session${useLog ? ' · logarithmic bins' : ''}` : 'All observed traces in this session, independent of the overlay selection.';
    if(!values.length)return;
    const transformed=values.filter(v=>!useLog||v>0).map(v=>useLog?Math.log10(v):v);
    if(!transformed.length){$('distribution-empty').hidden=false;$('distribution-empty').textContent='No positive values available for logarithmic bins.';return;}
    let min=Math.min(...transformed),max=Math.max(...transformed);if(min===max){const pad=useLog?.5:Math.abs(min)*.1||1;min-=pad;max+=pad;}
    const count=Math.max(3,Math.min(24,Math.ceil(Math.sqrt(transformed.length)))), bins=Array(count).fill(0), step=(max-min)/count;
    transformed.forEach(v=>bins[Math.min(count-1,Math.max(0,Math.floor((v-min)/step)))]++);
    const margin={left:48,right:22,top:10,bottom:39},pw=width-margin.left-margin.right,ph=height-margin.top-margin.bottom,maxCount=Math.max(...bins),sx=v=>margin.left+(v-min)/(max-min)*pw;
    ctx.fillStyle='#78a987';ctx.textAlign='right';ctx.textBaseline='middle';ctx.strokeStyle='#12301d';
    ticks(0,maxCount,4).filter(Number.isInteger).forEach(v=>{const y=margin.top+ph-v/maxCount*ph;ctx.beginPath();ctx.moveTo(margin.left,y);ctx.lineTo(margin.left+pw,y);ctx.stroke();ctx.fillText(String(v),margin.left-8,y);});
    bins.forEach((n,i)=>{const h=n/maxCount*ph;ctx.fillStyle='#1d8c46';ctx.fillRect(sx(min+i*step)+1,margin.top+ph-h,Math.max(1,pw/count-2),h);ctx.strokeStyle='#43cb6f';if(n)ctx.strokeRect(sx(min+i*step)+1,margin.top+ph-h,Math.max(1,pw/count-2),h);});
    ctx.fillStyle='#78a987';ctx.textAlign='center';ctx.textBaseline='top';
    ticks(min,max,Math.floor(width/100),useLog).forEach(v=>ctx.fillText(formatMetric(useLog?10**v:v),sx(v),height-margin.bottom+9));
    ctx.save();ctx.translate(12,margin.top+ph/2);ctx.rotate(-Math.PI/2);ctx.fillText('Trace count',0,0);ctx.restore();
  }
  function hoverChart(event) {
    const box=$('main-chart').getBoundingClientRect(),x=event.clientX-box.left,y=event.clientY-box.top;
    let closest=null,distance=500;
    for(const hit of state.hitPoints){const d=(hit.x-x)**2+(hit.y-y)**2;if(d<distance){closest=hit;distance=d;}}
    const tooltip=$('plot-tooltip');tooltip.hidden=!closest;if(!closest)return;
    const p=closest.point,kind=closest.series.pointKind||state.chart, value=kind==='iv'?`${number(p.y,5)} µA`:kind==='cv'?quantity(p.y*1e-12,'F'):kind==='inverse_c2'?`${number(p.y,5)} pF⁻²`:kind==='tracking'?voltage(p.y):number(p.y,5);
    const source = closest.series.trace.voltage_source;
    let biasLabel = kind === 'tracking' ? 'Commanded bias' : 'Reverse bias';
    if (kind === 'iv' && $('log-y').checked) {
      biasLabel = source === 'command' ? '|Commanded bias voltage|' : '|Measured bias voltage|';
    }
    tooltip.textContent=`${closest.series.label}\n${biasLabel}: ${voltage(p.x)}\n${kind==='iv'?appliedSettings().current_channel.toUpperCase()+($('log-y').checked?' |current|':' current'):kind==='tracking'?'Measured bias':kind==='k'?'K factor':kind==='cv'?'Capacitance':'Inverse C²'}: ${value}\n${p.p.branch || 'Acquired sweep'}${closest.series.comparison?' · comparison':''}${source === 'command' && appliedSettings().voltage_axis === 'measured' ? '\nAxis: command fallback (no readback)' : ''}`;
    const wrap=$('main-chart-wrap').getBoundingClientRect();tooltip.style.left=`${Math.max(4,Math.min(event.clientX-wrap.left+13,wrap.width-230))}px`;tooltip.style.top=`${Math.max(6,Math.min(event.clientY-wrap.top-35,wrap.height-112))}px`;
  }
  async function importFiles(files) {
    if(!files.length)return;
    if(files.length>512){message('Import up to 512 raw files at a time.',true);return;}
    const total=files.reduce((sum,file)=>sum+file.size,0);
    if(total>32*1024*1024||files.some(file=>file.size>2*1024*1024)){message('Import limit: 32 MB total and 2 MB per raw file.',true);return;}
    setBusy(true,'Importing files…');message('');
    try {
      const payload=[];for(const file of files)payload.push({name:file.name,content:await file.text()});
      const result=await api('/api/analysis/import',{files:payload});
      await scanSessions(result.session_id);
      if(result.warnings?.length)renderWarnings([...(state.data?.warnings||[]),...result.warnings]);
    }catch(error){setBusy(false);message(error.message,true);}finally{$('import-files').value='';}
  }
  async function exportData(format, chartOverride=null, sourceButton=null) {
    if(!state.data||state.busy||state.dirty)return;
    const id=`export-${format}`,button=sourceButton||$(id),text=button.textContent;button.disabled=true;button.textContent='Preparing…';
    try {
      const response=await fetch('/api/analysis/export',{method:'POST',headers:{'Content-Type':'application/json','X-LGAD-Token':state.token},body:JSON.stringify({...appliedSettings(),session_id:state.data.session.id,compare_session_id:state.data.comparison?.session?.id || null,format,chart:chartOverride||state.chart,selected_targets:(chartOverride?state.data.traces:selectedTraces()).map(labelOf),log_y:!chartOverride&&$('log-y').checked&&!$('log-y').disabled})});
      if(!response.ok){let error;try{error=await response.json();}catch(_){error={};}throw new Error(error.error||error.message||'Export failed.');}
      const blob=await response.blob(),url=URL.createObjectURL(blob),anchor=document.createElement('a');
      const disposition=response.headers.get('Content-Disposition')||'',match=disposition.match(/filename="?([^";]+)"?/i);
      anchor.href=url;anchor.download=match?match[1]:`lgad-analysis.${format}`;document.body.append(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
      message(`${format.toUpperCase()} ${format==='csv'?'complete session summary':chartOverride?'Vgl analysis chart':'selected curve plot'} exported.`);
    }catch(error){message(error.message,true);}finally{button.disabled=false;button.textContent=text;}
  }
  $('analysis-form').addEventListener('submit',event=>{event.preventDefault();analyzeSession();});
  $('analysis-form').addEventListener('input',()=>{if(!state.data)return;state.dirty=true;['export-csv','export-svg','export-png'].forEach(id=>{$(id).disabled=true;});document.querySelectorAll('.cv-export').forEach(button=>{button.disabled=true;});$('source-status').textContent='SETTINGS CHANGED';message('Settings changed. Select “Analyze session” to apply them. Plots and metrics still show the last analyzed settings.');});
  for(const kind of ['CV','IV'])$(`analysis-tab-${kind.toLowerCase()}`).addEventListener('click',()=>switchWorkspace(kind));
  $('session-search').addEventListener('input',()=>renderSessionOptions());
  $('session-search-clear').addEventListener('click',()=>{$('session-search').value='';renderSessionOptions();$('session-search').focus();});
  $('cv-fit-mode').addEventListener('change',()=>{$('cv-manual-windows').hidden=$('cv-fit-mode').value!=='manual';});
  $('cv-fit-trace').addEventListener('change',drawCVFit);
  document.querySelectorAll('.cv-export').forEach(button=>{button.addEventListener('click',()=>exportData(button.dataset.format,button.dataset.chart,button));});
  $('session-select').addEventListener('change',()=>{if($('comparison-select').value===$('session-select').value)$('comparison-select').value='';renderSessionOptions();renderSessionDescription();analyzeSession();});
  $('comparison-select').addEventListener('change',()=>{renderSessionOptions();analyzeSession();});
  $('rescan-button').addEventListener('click',()=>scanSessions());
  $('import-button').addEventListener('click',()=>$('import-files').click());
  $('import-files').addEventListener('change',event=>importFiles([...event.target.files]));
  $('chart-kind').addEventListener('change',updateChartMode);$('log-y').addEventListener('change',updateChartMode);
  $('map-metric').addEventListener('change',()=>{renderMap();drawDistribution();});$('distribution-log').addEventListener('change',drawDistribution);
  ['trace-search','trace-sort','selected-only'].forEach(id=>$(id).addEventListener(id==='trace-search'?'input':'change',renderTable));
  for(const [id,count] of [['select-first',8],['select-all',Infinity],['select-none',0]])$(id).addEventListener('click',()=>{state.selected=new Set((state.data?.traces||[]).slice(0,count).map(idOf));renderLegend();renderMap();renderTable();drawChart();});
  ['csv','svg','png'].forEach(format=>$(`export-${format}`).addEventListener('click',()=>exportData(format)));
  $('main-chart').addEventListener('pointermove',hoverChart);$('main-chart').addEventListener('pointerleave',()=>{$('plot-tooltip').hidden=true;});
  let resizeFrame=0;const resizeObserver=new ResizeObserver(()=>{cancelAnimationFrame(resizeFrame);resizeFrame=requestAnimationFrame(()=>{drawChart();drawDistribution();drawCVProfiles();drawCVFit();});});resizeObserver.observe($('main-chart-wrap'));resizeObserver.observe($('distribution-chart').parentElement);resizeObserver.observe($('cv-fit-panel'));resizeObserver.observe($('cv-group-panel'));
  $('analysis-date').textContent=new Intl.DateTimeFormat('en-US',{month:'short',day:'2-digit',year:'numeric'}).format(new Date());
  $('export-csv').title='Export metrics for every trace in the analyzed session and comparison, when present';
  function loopbackURL(raw) {
    try{const url=new URL(raw,location.href);if(url.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(url.hostname)&&!url.username&&!url.password)return url;}catch(_){}
    return null;
  }
  async function initialize() {
    updateWorkspace();renderChartOptions();renderAll();
    try{
      const config=await api('/api/config');
      if(!config.analysis_version){
        let runtime;try{runtime=await api('/analysis-runtime.json');}catch(_){}
        const analysisURL=loopbackURL(runtime?.analysis_url);
        if(analysisURL&&analysisURL.origin!==location.origin){analysisURL.searchParams.set('kind',state.kind);const selectedSession=new URLSearchParams(location.search).get('session');if(selectedSession)analysisURL.searchParams.set('session',selectedSession);location.replace(analysisURL.href);return;}
        throw new Error('The measurement process is using an earlier analysis runtime. The updated offline analysis service is not available yet.');
      }
      const acquisitionURL=loopbackURL(config.acquisition_url);
      if(acquisitionURL){document.querySelectorAll('a[href="/"],a[href="/single-pad"],a[href="/resistance"],a[href="/four-point.html"]').forEach(link=>{link.href=new URL(link.getAttribute('href'),acquisitionURL).href;});}
      state.token=config.csrf_token||'';await scanSessions(new URLSearchParams(location.search).get('session'));
    }catch(error){message(error.message,true);setBusy(false);}
  }
  initialize();
})();
