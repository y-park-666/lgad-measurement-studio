(() => {
  "use strict";

  const $ = name => document.getElementById("fp-" + name);
  const form = $("form");
  const mode = $("mode");
  const kind = $("kind");
  const measure = $("measure");
  const stopButton = $("stop");
  const feedback = $("feedback");
  const errorMessage = $("error");
  const FORM_KEY = "lgad-four-point-form";
  const SAVED_FIELDS = ["kind", "sample-name", "currents", "v-limit", "nplc", "cycles", "reads", "settle", "resource"];
  const SAVED_CHECKS = ["adapter-reset", "local"];
  const COLORS = ["#39ff7a", "#c7ff68", "#6ee7ff", "#ffb36b", "#d59bff"];
  const KIND_LABELS = {four_wire: "4단자", two_wire_force: "2단자 (FORCE)"};
  const STATUS_LABELS = {running: "진행 중", completed: "완료", stopped: "중지됨", failed: "실패"};
  const PREFIXES = [[1e9, "G"], [1e6, "M"], [1e3, "k"], [1, ""], [1e-3, "m"], [1e-6, "µ"], [1e-9, "n"], [1e-12, "p"]];
  const date = new Intl.DateTimeFormat("ko-KR", {dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Seoul"});
  const time = new Intl.DateTimeFormat("ko-KR", {timeStyle: "medium", timeZone: "Asia/Seoul"});
  const formatters = new Map();
  const DEVICES_KEY = "lgad-four-point-devices";
  const DEFAULT_DEVICES = [
    "NPLUS L395 W10", "NPLUS L395 W5", "NDEEP L395 W10", "NDEEP L395 W5",
    "PSTOP L395 W10", "PSTOP L395 W5", "PPLUS L395 W10",
  ];
  const MAX_DEVICES = 30;
  const REFERENCE_CURRENT_A = 100e-9;
  const WARNING_SHORT = {
    v_limit_tripped: "V limit 걸림", near_limit: "V limit 근접", nonpositive_resistance: "R ≤ 0",
    spread_high: "편차 큼", zero_offset_large: "0 A 오프셋 큼", zero_drift: "0 A 전압 변화",
    current_dependence: "전류 의존", invalid_readings: "무효 판독", note: "메모",
  };

  let csrfToken = "";
  let serverStatus = null;
  let serverError = "";
  let checking = true;
  let apiMissing = false;
  let starting = false;
  let live = false;
  let followLive = true;
  let liveId = null;
  let pollTimer = null;
  let runs = [];
  let displayed = null;
  let openingFolder = false;
  let devices = [];
  let runsState = "loading";

  // ------------------------------------------------------------ formatting
  const finite = value => typeof value === "number" && Number.isFinite(value);

  function number(digits, sign = false) {
    const key = `${digits}:${sign}`;
    if (!formatters.has(key)) {
      formatters.set(key, new Intl.NumberFormat("ko-KR", {
        maximumSignificantDigits: digits, signDisplay: sign ? "exceptZero" : "auto",
      }));
    }
    return formatters.get(key);
  }

  function prefixFor(value) {
    const magnitude = Math.abs(value);
    if (!magnitude) return [1, ""];
    return PREFIXES.find(([scale]) => magnitude >= scale * 0.99995) || PREFIXES.at(-1);
  }

  function quantity(value, unit, {digits = 5, sign = false} = {}) {
    if (!finite(value)) return "—";
    const [scale, prefix] = prefixFor(value);
    return `${number(digits, sign).format(value / scale)} ${prefix}${unit}`;
  }

  const ohms = (value, digits = 5) => quantity(value, "Ω", {digits});
  const volts = value => quantity(value, "V", {digits: 4, sign: true});
  const amps = (value, digits = 4) => quantity(value, "A", {digits});
  const currentLabel = value => finite(value) ? "±" + amps(Math.abs(value)) : "—";
  const percent = value => finite(value) ? `${number(3).format(value * 100)} %` : "—";

  function stamp(text, formatter = date) {
    const parsed = new Date(text);
    return Number.isNaN(parsed.getTime()) ? "" : formatter.format(parsed);
  }

  // ------------------------------------------------------------ settings
  function parseCurrents(text) {
    const tokens = String(text).split(/[\s,;]+/).filter(Boolean);
    if (!tokens.length) return {error: "전류를 하나 이상 입력하세요."};
    if (tokens.length > 5) return {error: "전류는 최대 5개까지 입력할 수 있습니다."};
    const nano = [];
    for (const token of tokens) {
      const value = Number(token);
      if (!Number.isFinite(value) || value < 1 || value > 1000) {
        return {error: `전류 ${token} nA는 1–1000 nA 범위를 벗어납니다.`};
      }
      if (nano.some(other => Math.abs(other - value) <= 1e-6 * value)) return {error: `${token} nA가 두 번 입력되었습니다.`};
      nano.push(value);
    }
    nano.sort((a, b) => a - b);
    return {values: nano.map(value => Number((value * 1e-9).toPrecision(6)))};
  }

  function readSettings() {
    const currents = parseCurrents($("currents").value);
    const values = {
      v_limit_v: Number($("v-limit").value), nplc: Number($("nplc").value), cycles: Number($("cycles").value),
      reads_per_step: Number($("reads").value), settle_s: Number($("settle").value),
    };
    const problems = [];
    const check = (ok, message) => { if (!ok) problems.push(message); };
    if (currents.error) problems.push(currents.error);
    check(values.v_limit_v >= 0.02 && values.v_limit_v <= 10, "V limit은 0.02–10 V 범위여야 합니다.");
    check(values.nplc >= 0.01 && values.nplc <= 10, "NPLC는 0.01–10 범위여야 합니다.");
    check(Number.isInteger(values.cycles) && values.cycles >= 1 && values.cycles <= 10, "반복은 1–10 사이 정수여야 합니다.");
    check(Number.isInteger(values.reads_per_step) && values.reads_per_step >= 1 && values.reads_per_step <= 20,
      "단계당 판독은 1–20 사이 정수여야 합니다.");
    check(values.settle_s >= 0.1 && values.settle_s <= 5, "안정화 대기는 0.1–5 s 범위여야 합니다.");
    return {
      payload: {kind: kind.value, mode: mode.value, sample_name: $("sample-name").value.trim(),
        currents_a: currents.values || [], ...values},
      problems,
    };
  }

  function planText() {
    const {payload, problems} = readSettings();
    if (problems.length) return problems[0];
    const steps = 2 + 2 * payload.cycles * payload.currents_a.length;
    const perStep = payload.settle_s + payload.reads_per_step * (payload.nplc / 60 + 0.07) + 0.08;
    const seconds = Math.round(steps * perStep + 3);
    return `${steps}단계 · 약 ${seconds < 120 ? seconds + " s" : number(2).format(seconds / 60) + " min"}`;
  }

  function saveForm() {
    const saved = {};
    for (const name of SAVED_FIELDS) saved[name] = $(name).value;
    for (const name of SAVED_CHECKS) saved[name] = $(name).checked;
    try {
      localStorage.setItem(FORM_KEY, JSON.stringify(saved));
    } catch { /* The form still works without local storage. */ }
  }

  function restoreForm() {
    let saved = null;
    try {
      saved = JSON.parse(localStorage.getItem(FORM_KEY) || "null");
    } catch { /* Ignore unreadable saved settings. */ }
    if (!saved || typeof saved !== "object") return;
    for (const name of SAVED_FIELDS) if (typeof saved[name] === "string") $(name).value = saved[name];
    for (const name of SAVED_CHECKS) if (typeof saved[name] === "boolean") $(name).checked = saved[name];
    if (!$("kind").value) $("kind").value = "four_wire";
  }

  // ------------------------------------------------------------ device list
  const deviceKey = name => String(name ?? "").replace(/[\s_]+/g, " ").trim().toUpperCase();

  function cleanDevices(names) {
    const seen = new Set();
    const list = [];
    for (const raw of names) {
      if (typeof raw !== "string") continue;
      const name = raw.replace(/\s+/g, " ").trim().slice(0, 100);
      const key = deviceKey(name);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      list.push(name);
      if (list.length >= MAX_DEVICES) break;
    }
    return list;
  }

  function loadDevices() {
    try {
      const saved = JSON.parse(localStorage.getItem(DEVICES_KEY) || "null");
      if (Array.isArray(saved)) {
        const list = cleanDevices(saved);
        if (list.length) return list;
      }
    } catch { /* Fall back to the default list. */ }
    return [...DEFAULT_DEVICES];
  }

  function storeDevices(list) {
    devices = list.length ? list : [...DEFAULT_DEVICES];
    try {
      if (devices.join("\n") === DEFAULT_DEVICES.join("\n")) localStorage.removeItem(DEVICES_KEY);
      else localStorage.setItem(DEVICES_KEY, JSON.stringify(devices));
    } catch { /* The list still applies until the page is reloaded. */ }
  }

  // Warnings that make a run doubtful. A two-wire R always depends on current (contact), so that one is expected.
  function runFlags(run) {
    const codes = (run.warning_codes || []).filter(code => !(code === "current_dependence" && run.kind === "two_wire_force"));
    if (run.note) codes.push("note");
    return codes;
  }

  function referenceResult(run) {
    const results = (run.results || []).filter(result => finite(result.r_ohm) && finite(result.current_a));
    return results.find(result => Math.abs(Math.abs(result.current_a) - REFERENCE_CURRENT_A) < 1e-12)
      || results.sort((a, b) => Math.abs(a.current_a) - Math.abs(b.current_a))[0] || null;
  }

  // Newest completed hardware run without doubtful warnings; otherwise the newest completed one (runs are newest first).
  function pickRun(key, kindName) {
    const matching = runs.filter(run => run.mode === "hardware" && run.status === "completed" && run.kind === kindName
      && deviceKey(run.sample_name) === key && referenceResult(run));
    const good = matching.find(run => !runFlags(run).length);
    return {run: good || matching[0] || null, good: Boolean(good), count: matching.length};
  }

  function deviceTitle(pick, label) {
    if (!pick.run) return `${label} 실측 기록 없음`;
    const parts = [`${label} 실측 ${pick.count}개`, `표시: ${stamp(pick.run.started_at) || pick.run.id}`];
    const flags = runFlags(pick.run);
    if (flags.length) parts.push(`경고: ${flags.map(code => WARNING_SHORT[code] || code).join(", ")}`);
    if (!pick.good && pick.count) parts.push("경고 없는 기록이 없어 가장 최근 기록을 표시");
    const all = (pick.run.results || []).filter(result => finite(result.r_ohm))
      .map(result => `${ohms(result.r_ohm, 5)} @ ${currentLabel(result.current_a)}`);
    if (all.length > 1) parts.push(`전류별: ${all.join(", ")}`);
    return parts.join("\n");
  }

  function renderDevices() {
    let good4 = 0;
    let good2 = 0;
    const rows = devices.map((name, index) => {
      const key = deviceKey(name);
      const row = document.createElement("tr");
      row.dataset.key = key;
      row.insertCell().textContent = String(index + 1);
      const nameButton = document.createElement("button");
      nameButton.type = "button";
      nameButton.className = "fp-device-name";
      nameButton.textContent = name;
      nameButton.title = "시료 이름 칸에 넣기";
      nameButton.addEventListener("click", () => useDevice(name));
      row.insertCell().append(nameButton);
      const picks = [["four_wire", "4단자"], ["two_wire_force", "2단자"]].map(([kindName, label]) => {
        const pick = pickRun(key, kindName);
        const mark = row.insertCell();
        mark.className = "fp-mark";
        if (runsState !== "ready") {
          mark.textContent = "·";
          mark.title = runsState === "loading" ? "기록을 불러오는 중" : "기록을 불러오지 못했습니다";
          return [pick, label];
        }
        mark.textContent = pick.good ? "✅" : pick.run ? "⚠" : "⬜";
        mark.classList.toggle("fp-warn", !pick.good && Boolean(pick.run));
        mark.title = deviceTitle(pick, label);
        if (pick.good && kindName === "four_wire") good4++;
        if (pick.good && kindName === "two_wire_force") good2++;
        return [pick, label];
      });
      for (const [pick, label] of picks) {
        const cell = row.insertCell();
        cell.className = "resistance-table-value";
        const result = pick.run && referenceResult(pick.run);
        if (!result) {
          cell.textContent = "";
          continue;
        }
        const button = document.createElement("button");
        button.type = "button";
        button.className = pick.good ? "fp-device-r" : "fp-device-r fp-flagged";
        button.dataset.id = pick.run.id;
        button.textContent = ohms(result.r_ohm, 5);
        if (Math.abs(Math.abs(result.current_a) - REFERENCE_CURRENT_A) >= 1e-12) {
          const small = document.createElement("small");
          small.textContent = `@ ${amps(Math.abs(result.current_a))}`;
          button.append(small);
        }
        button.title = `${deviceTitle(pick, label)}\n누르면 이 측정을 엽니다`;
        button.addEventListener("click", () => selectRun(pick.run.id, true));
        cell.append(button);
      }
      return row;
    });
    $("devices").replaceChildren(...rows);
    $("devices-count").textContent = runsState === "ready"
      ? `✅ 4단자 ${good4}/${devices.length} · 2단자 ${good2}/${devices.length}`
      : runsState === "loading" ? "기록 불러오는 중" : "기록 없음";
    highlightDevices();
  }

  function highlightDevices() {
    const current = deviceKey($("sample-name").value);
    const locked = $("fields").disabled;
    for (const row of $("devices").rows) {
      const active = Boolean(current) && row.dataset.key === current;
      row.classList.toggle("fp-device-current", active);
      const name = row.querySelector(".fp-device-name");
      if (name) {
        name.disabled = locked;
        if (active) name.setAttribute("aria-current", "true"); else name.removeAttribute("aria-current");
      }
      for (const button of row.querySelectorAll(".fp-device-r")) {
        if (button.dataset.id === displayed?.id) button.setAttribute("aria-current", "true");
        else button.removeAttribute("aria-current");
      }
    }
  }

  function useDevice(name) {
    if ($("fields").disabled) return;
    $("sample-name").value = name;
    saveForm();
    updateControls();
    $("sample-name").focus();
  }

  function toggleDeviceEditor(open) {
    const editor = $("devices-editor");
    editor.hidden = !open;
    $("devices-edit").setAttribute("aria-expanded", String(open));
    if (open) {
      $("devices-text").value = devices.join("\n");
      $("devices-text").focus();
    }
  }

  function saveDeviceEditor() {
    storeDevices(cleanDevices($("devices-text").value.split("\n")));
    toggleDeviceEditor(false);
    renderDevices();
  }

  // ------------------------------------------------------------ server
  async function api(path, body) {
    const options = {cache: "no-store"};
    if (body !== undefined) {
      options.method = "POST";
      options.headers = {"Content-Type": "application/json", "X-LGAD-Token": csrfToken};
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    const result = await response.json().catch(() => {
      throw new Error("서버 응답을 읽을 수 없습니다. 페이지를 새로고침해 주세요.");
    });
    if (!response.ok) {
      const error = new Error(typeof result.error === "string" ? result.error : `요청 실패 (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return result;
  }

  async function checkServer() {
    checking = true;
    updateControls();
    try {
      const config = await api("/api/config");
      if (!config.csrf_token) throw new Error("측정 서버 인증을 확인할 수 없습니다.");
      csrfToken = config.csrf_token;
      try {
        serverStatus = await api("/api/four-point/status");
        apiMissing = false;
      } catch (error) {
        if (error.status !== 404) throw error;
        serverStatus = null;
        apiMissing = true;
      }
      serverError = "";
    } catch (error) {
      csrfToken = "";
      serverStatus = null;
      serverError = error.message;
    } finally {
      checking = false;
    }
    showNotice();
    if (serverStatus) {
      $("folder").textContent = serverStatus.result_directory || "—";
      if (!$("resource").value.trim()) $("resource").value = serverStatus.smu_resource;
      if (serverStatus.busy && serverStatus.run) {
        liveId = serverStatus.run.id;
        show(serverStatus.run);
        startPolling();
      } else if (!displayed && serverStatus.run) {
        show(serverStatus.run);
      }
    }
    describeMode();
    updateControls();
  }

  function showNotice() {
    const notice = $("notice");
    let text = "";
    if (apiMissing) {
      text = "이 측정 서버 프로세스는 4단자 기능이 추가되기 전에 시작되었습니다. 측정 서버(8768)를 다시 시작하면 측정·기록을 사용할 수 있습니다. 지금은 화면만 표시됩니다.";
    } else if (serverStatus?.simulation_allowed === false) {
      text = "분석 전용 서버입니다. 측정은 측정 작업 공간(8768)에서 하세요.";
    }
    notice.textContent = text;
    notice.hidden = !text;
  }

  function describeMode() {
    if (starting || live) return;
    if (serverError) {
      feedback.textContent = serverError;
    } else if (mode.value === "hardware") {
      feedback.textContent = "OUTPUT OFF를 확인하고 FRONT 단자로 측정한 뒤, 0 A·OUTPUT OFF와 2-wire·원래 단자 복귀를 확인합니다.";
    } else {
      feedback.textContent = "시뮬레이션은 기기를 구동하지 않습니다.";
    }
  }

  function updateControls() {
    const hardware = mode.value === "hardware";
    const ready = Boolean(csrfToken && serverStatus) && !apiMissing;
    const busy = starting || live;
    const {problems} = readSettings();
    const available = hardware
      ? serverStatus?.hardware_allowed === true && $("wiring").checked
      : serverStatus?.simulation_allowed === true;

    $("fields").disabled = busy;
    $("hardware").hidden = !hardware;
    $("refresh").disabled = checking || busy;
    $("wiring").disabled = checking || serverStatus?.hardware_allowed !== true;
    measure.disabled = checking || busy || !ready || !available || problems.length > 0;
    measure.textContent = busy ? "측정 중…" : hardware ? "실측 시작" : "시뮬레이션 시작";
    stopButton.disabled = !live || displayed?.stop_requested === true;
    $("plan").textContent = planText();
    $("open-folder").disabled = !ready || openingFolder || !serverStatus?.result_directory;
    $("reload").disabled = apiMissing;

    const server = $("server");
    server.classList.toggle("online", ready);
    server.classList.toggle("offline", !checking && !ready);
    server.lastElementChild.textContent = checking ? "서버 확인 중" : ready ? "서버 연결됨"
      : apiMissing ? "서버 재시작 필요" : "서버 연결 실패";

    const hardwareStatus = $("hardware-status");
    if (checking) {
      hardwareStatus.textContent = "실측 상태 확인 중";
    } else if (serverStatus?.hardware_allowed) {
      hardwareStatus.textContent = "Keithley 2470 실측 가능";
    } else {
      hardwareStatus.textContent = serverStatus?.hardware_block_reason || serverError
        || (apiMissing ? "서버를 재시작해야 합니다." : "실측 모드를 사용할 수 없습니다.");
    }
    hardwareStatus.classList.toggle("hardware-unavailable", !checking && !serverStatus?.hardware_allowed);

    const link = $("run-csv");
    const downloadable = displayed?.id && displayed.status !== "running" && !apiMissing;
    link.setAttribute("aria-disabled", downloadable ? "false" : "true");
    link.href = downloadable ? `/api/four-point/runs/${encodeURIComponent(displayed.id)}/csv` : "#";
    if (downloadable) link.setAttribute("download", ""); else link.removeAttribute("download");
    const summary = $("summary-csv");
    summary.setAttribute("aria-disabled", apiMissing || !runs.length ? "true" : "false");
    highlightDevices();
  }

  // ------------------------------------------------------------ measurement
  function showError(message) {
    errorMessage.textContent = message;
    errorMessage.hidden = !message;
  }

  async function startMeasurement(event) {
    event.preventDefault();
    if (measure.disabled || starting || live) return;
    const {payload, problems} = readSettings();
    if (problems.length) {
      showError(problems[0]);
      return;
    }
    if (payload.mode === "hardware") {
      Object.assign(payload, {
        wiring_confirmed: $("wiring").checked, smu_resource: $("resource").value.trim(),
        reset_adapter_on_timeout: $("adapter-reset").checked, return_to_local: $("local").checked,
      });
    }
    starting = true;
    showError("");
    feedback.textContent = "측정을 시작하는 중…";
    updateControls();
    try {
      const response = await api("/api/four-point/measure", payload);
      if (response.run) {
        liveId = response.run.id;
        followLive = true;
        show(response.run);
      }
      startPolling();
    } catch (error) {
      showError(error.message);
      feedback.textContent = "측정 요청 실패";
    } finally {
      starting = false;
      $("wiring").checked = false;
      updateControls();
    }
  }

  async function stopMeasurement() {
    if (!live) return;
    stopButton.disabled = true;
    feedback.textContent = "중지 요청 · 현재 단계 후 0 A·OUTPUT OFF로 정리합니다…";
    try {
      const response = await api("/api/four-point/stop", {});
      if (response.run && followLive) show(response.run);
    } catch (error) {
      showError(error.message);
    }
  }

  function startPolling() {
    live = true;
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, 300);
    updateControls();
  }

  async function poll() {
    try {
      const response = await api("/api/four-point/run");
      if (response.run && followLive) show(response.run);
      if (response.busy) {
        const progress = response.run?.progress;
        if (progress) feedback.textContent = `측정 중 · ${progress.completed_steps}/${progress.total_steps} 단계`;
        pollTimer = setTimeout(poll, 400);
        updateControls();
        return;
      }
      live = false;
      finished(response.run);
    } catch (error) {
      feedback.textContent = `상태 확인 실패 (${error.message}) · 다시 시도합니다`;
      pollTimer = setTimeout(poll, 1500);
      return;
    }
    updateControls();
  }

  function finished(run) {
    const primary = run?.results?.[0];
    const value = primary ? ` · R = ${ohms(primary.r_ohm)} @ ${currentLabel(primary.current_a)}` : "";
    feedback.textContent = {
      completed: `측정 완료${value}`,
      stopped: `중지됨${value} · 측정된 단계까지 저장했습니다.`,
      failed: "측정 실패 · 아래 오류와 계측기 상태를 확인하세요.",
    }[run?.status] || "측정이 끝났습니다.";
    if (run?.error) showError(run.error);
    loadRuns(followLive ? run?.id : displayed?.id);
    if (run?.mode === "hardware") refreshStatus();
  }

  async function refreshStatus() {
    try {
      serverStatus = await api("/api/four-point/status");
    } catch { /* Keep the previous status. */ }
    updateControls();
  }

  // ------------------------------------------------------------ result rendering
  function uniqueCurrents(run) {
    if (Array.isArray(run?.currents_a) && run.currents_a.every(finite) && run.currents_a.length) {
      return [...run.currents_a].sort((a, b) => a - b);
    }
    const values = [];
    for (const step of run?.steps || []) {
      const value = Math.abs(step.set_a);
      if (finite(value) && value > 0 && !values.some(other => Math.abs(other - value) <= other * 1e-6)) values.push(value);
    }
    return values.sort((a, b) => a - b);
  }

  function currentIndex(currents, setA) {
    if (!finite(setA) || setA === 0) return -1;
    return currents.findIndex(value => Math.abs(value - Math.abs(setA)) <= value * 1e-6);
  }

  function show(run) {
    displayed = run;
    renderHeader(run);
    renderReadout(run);
    renderResults(run);
    renderNotes(run);
    renderInstrument(run);
    renderSteps(run);
    renderLog(run);
    drawChart(run);
    highlightRun();
    updateControls();
  }

  function renderHeader(run) {
    const kindTag = $("result-kind");
    kindTag.textContent = KIND_LABELS[run.kind] || run.kind || "—";
    kindTag.hidden = false;
    const hardware = run.mode === "hardware";
    const modeTag = $("result-mode");
    modeTag.textContent = hardware ? (run.legacy ? "실측 · 스크립트" : "실측 · 2470") : "시뮬레이션";
    modeTag.classList.toggle("hardware-result", hardware);
    modeTag.hidden = false;
    const statusTag = $("result-status");
    statusTag.className = `status-pill ${run.status || "idle"}`;
    statusTag.textContent = STATUS_LABELS[run.status] || run.status || "—";
    statusTag.hidden = false;
    $("result").setAttribute("aria-busy", run.status === "running" ? "true" : "false");

    const running = run.status === "running";
    const progress = run.progress || {};
    $("progress").hidden = !running;
    if (running) {
      const total = progress.total_steps || 1;
      const done = progress.completed_steps || 0;
      $("progress-bar").style.width = `${Math.min(100, 100 * done / total)}%`;
      const current = progress.current;
      let text = `${done}/${total} 단계`;
      if (current && finite(current.set_a)) {
        text += current.set_a === 0 ? " · 0 A"
          : ` · ${current.set_a > 0 ? "+" : "−"}${amps(Math.abs(current.set_a))} (${(current.cycle ?? 0) + 1}번째 쌍)`;
      }
      if (run.stop_requested) text += " · 중지 요청됨";
      $("progress-text").textContent = text;
    }
  }

  function renderReadout(run) {
    const primary = (run.results || [])[0];
    $("readout-label").textContent = primary
      ? `R · ${KIND_LABELS[run.kind] || run.kind} · ${currentLabel(primary.current_a)}`
      : "저항";
    if (primary && finite(primary.r_ohm)) {
      const [scale, prefix] = prefixFor(primary.r_ohm);
      $("value").textContent = number(6).format(primary.r_ohm / scale);
      $("unit").textContent = `${prefix}Ω`;
    } else {
      $("value").textContent = "—";
      $("unit").textContent = "Ω";
    }
    const pairs = primary?.r_pairs_ohm?.length;
    $("readout-note").textContent = [
      run.sample_name,
      primary ? `쌍별 편차 ${percent(primary.spread)}` : "",
      pairs ? `${pairs}쌍` : "",
      stamp(run.started_at) ? `${stamp(run.started_at)} KST` : "",
    ].filter(Boolean).join(" · ") || "측정값이 아직 없습니다.";
  }

  function renderResults(run) {
    const rows = (run.results || []).map((result, index) => {
      const row = document.createElement("tr");
      const swatch = document.createElement("span");
      swatch.className = "fp-swatch";
      swatch.style.color = COLORS[index % COLORS.length];
      swatch.textContent = "● ";
      const first = row.insertCell();
      first.append(swatch, currentLabel(result.current_a));
      const [scale, prefix] = finite(result.r_ohm) ? prefixFor(result.r_ohm) : [1, ""];
      const pairs = Array.isArray(result.r_pairs_ohm) ? result.r_pairs_ohm.map(value => number(5).format(value / scale)) : [];
      const cells = [
        ohms(result.r_ohm, 6),
        pairs.length ? (pairs.length > 4 ? `${pairs.slice(0, 4).join(" / ")} … (${pairs.length}쌍)` : pairs.join(" / ")) + ` ${prefix}Ω` : "—",
        percent(result.spread), volts(result.v_plus), volts(result.v_minus),
        volts(finite(result.offset_v) ? result.offset_v
          : finite(result.v_plus) && finite(result.v_minus) ? (result.v_plus + result.v_minus) / 2 : NaN),
      ];
      for (const text of cells) {
        const cell = row.insertCell();
        cell.className = "resistance-table-value";
        cell.textContent = text;
      }
      const limit = document.createElement("span");
      limit.className = result.v_limit_tripped ? "reading-state" : "reading-state valid";
      limit.textContent = result.v_limit_tripped ? "걸림" : "정상";
      row.insertCell().append(limit);
      return row;
    });
    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = row.insertCell();
      cell.colSpan = 8;
      cell.className = "resistance-empty";
      cell.textContent = run.status === "running" ? "첫 ± 쌍을 측정하는 중입니다." : "계산된 결과가 없습니다.";
      rows.push(row);
    }
    $("results").replaceChildren(...rows);
  }

  function warningText(warning, run) {
    const current = currentLabel(warning.current_a);
    switch (warning.code) {
      case "v_limit_tripped":
        return `${current} 단계에서 V limit에 걸렸습니다. 이 전류의 R은 신뢰할 수 없습니다 (V limit을 올리거나 전류를 낮추세요).`;
      case "near_limit":
        return `${current}에서 측정 전압이 V limit의 90 %를 넘었습니다.`;
      case "nonpositive_resistance":
        return `${current}의 R이 0 이하입니다. V/I 배선 극성과 접촉을 확인하세요.`;
      case "spread_high":
        return `${current}의 쌍별 R 편차가 ${percent(warning.spread)}입니다 (2 % 초과). 접촉 안정성·잡음을 확인하세요.`;
      case "zero_offset_large":
        return `0 A 전압(${volts(warning.v)})이 신호의 ${number(3).format(warning.ratio)}배입니다. 조명(광전압), 접촉, 전압 단위 설정을 확인하세요.`;
      case "zero_drift":
        return `0 A 전압이 측정 중 ${volts(warning.drift_v)} 변했습니다 (신호 대비 5 % 초과).`;
      case "current_dependence":
        return `전류에 따라 R이 ${percent(warning.relative)} 달라집니다${run.kind === "two_wire_force" ? " (2단자는 접촉저항의 비선형 영향 포함)" : ""}.`;
      case "invalid_readings":
        return `무효 판독 ${warning.count}개(오버플로)를 평균에서 제외했습니다.`;
      default:
        return `경고: ${warning.code}`;
    }
  }

  function counterpart(run) {
    if (!run?.sample_name || run.sample_name === "unlabeled") return null;
    const other = run.kind === "four_wire" ? "two_wire_force" : "four_wire";
    return runs.find(item => item.id !== run.id && item.kind === other && item.sample_name === run.sample_name
      && item.mode === run.mode && item.status !== "failed" && item.results?.length) || null;
  }

  function renderNotes(run) {
    const zero = (run.zero_current_v || []).filter(finite);
    const zeroLine = $("zero");
    if (zero.length) {
      zeroLine.replaceChildren("0 A 전압 · 시작 ", bold(volts(zero[0])));
      if (zero.length > 1) zeroLine.append(" · 끝 ", bold(volts(zero.at(-1))), " · 변화 ", bold(volts(zero.at(-1) - zero[0])));
      zeroLine.append(" (±I 차분으로 상쇄되는 오프셋)");
    }
    zeroLine.hidden = !zero.length;

    const compare = $("compare");
    const other = counterpart(run);
    const parts = [];
    if (other) {
      for (const result of run.results || []) {
        const match = other.results.find(item => finite(item.current_a) && Math.abs(item.current_a - result.current_a) <= result.current_a * 1e-6);
        if (!match || !finite(match.r_ohm) || !finite(result.r_ohm)) continue;
        const twoWire = run.kind === "two_wire_force" ? result.r_ohm : match.r_ohm;
        const fourWire = run.kind === "four_wire" ? result.r_ohm : match.r_ohm;
        parts.push([currentLabel(result.current_a), ohms(twoWire - fourWire, 4)]);
      }
    }
    if (parts.length) {
      compare.replaceChildren(`같은 시료의 ${KIND_LABELS[other.kind]} 측정(${stamp(other.started_at)})과 비교 · 2단자 − 4단자 = `);
      parts.forEach(([current, value], index) => compare.append(index ? ", " : "", bold(value), ` @ ${current}`));
      compare.append(" (두 접촉 + 리드 저항의 합)");
    }
    compare.hidden = !parts.length;

    const items = (run.warnings || []).map(warning => {
      const item = document.createElement("li");
      item.textContent = warningText(warning, run);
      return item;
    });
    for (const [label, text] of [["기록 메모", run.note], ["정리 단계 오류", run.cleanup_error], ["저장 오류", run.save_error]]) {
      if (!text) continue;
      const item = document.createElement("li");
      item.className = "fp-note";
      item.textContent = `${label}: ${text}`;
      items.push(item);
    }
    $("warnings").replaceChildren(...items);
    $("warnings").hidden = !items.length;
    const runError = $("run-error");
    runError.textContent = run.status === "failed" && run.error ? `실패: ${run.error}` : "";
    runError.hidden = !runError.textContent;
  }

  function bold(text) {
    const element = document.createElement("b");
    element.textContent = text;
    return element;
  }

  function renderInstrument(run) {
    const items = [];
    const conditions = `V limit ${run.v_limit_v ?? "—"} V · NPLC ${run.nplc ?? "—"} · ${run.cycles ?? "—"}쌍 × ${run.reads_per_step ?? "—"}판독`
      + (finite(run.settle_s) ? ` · 대기 ${run.settle_s} s` : "");
    if (run.mode === "hardware") {
      const output = run.output_after;
      items.push(["출력 종료", output === "0" ? "OFF 확인" : output == null ? "—" : `확인 안 됨 (${output})`,
        output === "0" ? "fp-ok" : output == null ? "" : "fp-bad"]);
      if (!run.legacy) {
        const before = run.instrument_before;
        const after = run.instrument_after;
        items.push(["측정 전 상태", before
          ? `단자 ${before.terminals} · VOLT RSEN ${before.volt_rsen} · CURR RSEN ${before.curr_rsen} · 단위 ${before.volt_unit}`
          : "—", ""]);
        items.push(["2-wire · 단자 복귀", run.settings_restored === true
          ? `확인 (단자 ${after?.terminals}, RSEN OFF)` : run.settings_restored === false
            ? "확인 실패 — I–V 전에 앞판 확인" : "—",
        run.settings_restored === true ? "fp-ok" : run.settings_restored === false ? "fp-bad" : ""]);
        items.push(["어댑터 USB 재설정", run.adapter_usb_reset ? "실행함" : "없음", ""]);
        items.push(["앞판 LOCAL (GTL)", {sent: "전송함", skipped: "건너뜀"}[run.front_panel_local]
          || run.front_panel_local || "—", ""]);
      }
      items.push(["계측기", run.instrument || run.smu_resource || "—", ""]);
    } else {
      items.push(["계측기", "시뮬레이션 — 기기 명령을 보내지 않았습니다.", ""]);
    }
    items.push(["조건", conditions, ""]);
    items.push(["파일", run.id ? `${run.id}.json` : "—", ""]);
    const nodes = items.map(([label, text, state]) => {
      const wrapper = document.createElement("div");
      const term = document.createElement("dt");
      term.textContent = label;
      const value = document.createElement("dd");
      value.textContent = text;
      if (state) value.className = state;
      wrapper.append(term, value);
      return wrapper;
    });
    $("instrument").replaceChildren(...nodes);
    $("instrument").hidden = false;
  }

  function renderSteps(run) {
    const steps = run.steps || [];
    $("step-count").textContent = steps.length ? `${steps.length}단계` : "";
    const rows = steps.map((step, index) => {
      const row = document.createElement("tr");
      const phase = step.set_a === 0 ? (step.phase === "zero_end" || (index && index === steps.length - 1) ? "0 A (끝)" : "0 A (시작)")
        : `${step.set_a > 0 ? "+I" : "−I"} · ${finite(step.cycle) ? step.cycle + 1 : "—"}번째 쌍`;
      const valid = (step.readings || []).length - (step.invalid_readings || 0);
      const cells = [String(index + 1), phase, quantity(step.set_a, "A", {digits: 4, sign: true}), volts(step.v_mean),
        quantity(step.i_mean, "A", {digits: 6, sign: true}), `${valid}/${(step.readings || []).length}`];
      cells.forEach((text, column) => {
        const cell = row.insertCell();
        if (column >= 2) cell.className = "resistance-table-value";
        cell.textContent = text;
      });
      const limit = document.createElement("span");
      limit.className = step.v_limit_tripped ? "reading-state" : "reading-state valid";
      limit.textContent = step.v_limit_tripped ? "걸림" : "정상";
      row.insertCell().append(limit);
      return row;
    });
    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = row.insertCell();
      cell.colSpan = 7;
      cell.className = "resistance-empty";
      cell.textContent = "측정 단계가 없습니다.";
      rows.push(row);
    }
    $("steps").replaceChildren(...rows);
  }

  function renderLog(run) {
    const entries = Array.isArray(run.log) ? run.log : [];
    $("log-count").textContent = entries.length ? `${entries.length}줄` : "";
    const items = entries.map(entry => {
      const item = document.createElement("li");
      item.className = entry.level || "info";
      item.textContent = `[${stamp(entry.time, time) || "—"}] ${entry.message}`;
      return item;
    });
    if (!items.length) {
      const item = document.createElement("li");
      item.textContent = run.legacy ? "스크립트로 측정한 기록이라 로그가 없습니다." : "로그가 없습니다.";
      items.push(item);
    }
    $("log").replaceChildren(...items);
  }

  // ------------------------------------------------------------ chart
  function niceTicks(min, max, count) {
    if (!(max > min)) {
      const pad = Math.abs(min) * 0.1 || 1;
      min -= pad;
      max += pad;
    }
    const raw = (max - min) / Math.max(1, count);
    const power = 10 ** Math.floor(Math.log10(raw));
    const fraction = raw / power;
    const step = (fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10) * power;
    const low = Math.floor(min / step) * step;
    const high = Math.ceil(max / step) * step;
    const ticks = [];
    for (let value = low, index = 0; value <= high + step * 1e-8 && index < 40; value += step, index++) {
      ticks.push(Number(value.toPrecision(12)));
    }
    return {min: low, max: high, ticks};
  }

  function tickLabel(value) {
    const rounded = Number(value.toPrecision(4));
    return Math.abs(rounded) >= 1e5 || (rounded !== 0 && Math.abs(rounded) < 1e-3) ? rounded.toExponential(1) : String(rounded);
  }

  function canvasContext(canvas) {
    const box = canvas.getBoundingClientRect();
    if (box.width < 10 || box.height < 10) return null;
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(box.width * ratio);
    canvas.height = Math.round(box.height * ratio);
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    return {context, width: box.width, height: box.height};
  }

  function drawChart(run) {
    const frame = canvasContext($("chart"));
    if (!frame) return;
    const {context: c, width, height} = frame;
    const left = 70, right = 18, top = 34, bottom = 38;
    const plotWidth = width - left - right, plotHeight = height - top - bottom;
    c.font = "10px Consolas,monospace";
    c.lineWidth = 1;
    const currents = uniqueCurrents(run);
    const points = [];
    for (const step of run?.steps || []) {
      if (!finite(step.set_a)) continue;
      const index = currentIndex(currents, step.set_a);
      for (const reading of step.readings || []) {
        if (finite(reading.v) && Math.abs(reading.v) < 9.9e37) points.push({x: step.set_a * 1e9, y: reading.v * 1e3, index});
      }
    }
    if (!points.length) {
      c.fillStyle = "#8bc79a";
      c.fillText("측정 점이 여기에 표시됩니다 · 가로 I (nA), 세로 V (mV)", left, height / 2);
      return;
    }
    const lines = (run.results || []).filter(result => finite(result.current_a) && finite(result.v_plus) && finite(result.v_minus));
    const ys = [0, ...points.map(point => point.y), ...lines.flatMap(result => [result.v_plus * 1e3, result.v_minus * 1e3])];
    const xMax = Math.max(1, ...points.map(point => Math.abs(point.x))) * 1.08;
    const xAxis = niceTicks(-xMax, xMax, Math.max(4, Math.floor(plotWidth / 90)));
    const yAxis = niceTicks(Math.min(...ys), Math.max(...ys), Math.max(3, Math.floor(plotHeight / 45)));
    const x = value => left + (value - xAxis.min) / (xAxis.max - xAxis.min) * plotWidth;
    const y = value => top + (yAxis.max - value) / (yAxis.max - yAxis.min) * plotHeight;

    c.strokeStyle = "#12301d";
    c.fillStyle = "#8bc79a";
    for (const value of xAxis.ticks) {
      c.beginPath();
      c.moveTo(x(value), top);
      c.lineTo(x(value), height - bottom);
      c.stroke();
      c.textAlign = "center";
      c.fillText(tickLabel(value), x(value), height - bottom + 16);
    }
    for (const value of yAxis.ticks) {
      c.beginPath();
      c.moveTo(left, y(value));
      c.lineTo(width - right, y(value));
      c.stroke();
      c.textAlign = "right";
      c.fillText(tickLabel(value), left - 8, y(value) + 3);
    }
    c.strokeStyle = "#285d38";
    c.beginPath();
    c.moveTo(left, top);
    c.lineTo(left, height - bottom);
    c.lineTo(width - right, height - bottom);
    if (xAxis.min < 0 && xAxis.max > 0) {
      c.moveTo(x(0), top);
      c.lineTo(x(0), height - bottom);
    }
    if (yAxis.min < 0 && yAxis.max > 0) {
      c.moveTo(left, y(0));
      c.lineTo(width - right, y(0));
    }
    c.stroke();
    c.textAlign = "left";
    c.fillText("V (mV)", 8, 14);
    c.textAlign = "right";
    c.fillText("I (nA)", width - right, height - 6);

    c.save();
    c.beginPath();
    c.rect(left, top, plotWidth, plotHeight);
    c.clip();
    c.setLineDash([5, 4]);
    c.lineWidth = 1.4;
    for (const result of lines) {
      const index = currentIndex(currents, result.current_a);
      c.strokeStyle = COLORS[Math.max(0, index) % COLORS.length];
      c.beginPath();
      c.moveTo(x(-result.current_a * 1e9), y(result.v_minus * 1e3));
      c.lineTo(x(result.current_a * 1e9), y(result.v_plus * 1e3));
      c.stroke();
    }
    c.setLineDash([]);
    for (const point of points) {
      c.fillStyle = point.index < 0 ? "#8bc79a" : COLORS[point.index % COLORS.length];
      c.globalAlpha = 0.85;
      c.beginPath();
      c.arc(x(point.x), y(point.y), 2.6, 0, Math.PI * 2);
      c.fill();
    }
    c.globalAlpha = 1;
    c.restore();

    let legendX = left + 4;
    c.textAlign = "left";
    currents.forEach((current, index) => {
      const result = lines.find(item => Math.abs(item.current_a - current) <= current * 1e-6);
      const label = `${currentLabel(current)}${result && finite(result.r_ohm) ? `  R = ${ohms(result.r_ohm)}` : ""}`;
      c.fillStyle = COLORS[index % COLORS.length];
      c.beginPath();
      c.arc(legendX + 4, 21, 3.2, 0, Math.PI * 2);
      c.fill();
      c.fillStyle = "#c7ffd6";
      c.fillText(label, legendX + 12, 24);
      legendX += c.measureText(label).width + 30;
    });
    if (points.some(point => point.index < 0)) {
      c.fillStyle = "#8bc79a";
      c.beginPath();
      c.arc(legendX + 4, 21, 3.2, 0, Math.PI * 2);
      c.fill();
      c.fillText("0 A", legendX + 12, 24);
    }
  }

  // ------------------------------------------------------------ run list
  async function loadRuns(selectId) {
    const body = $("runs");
    try {
      const response = await api("/api/four-point/runs");
      runs = Array.isArray(response.runs) ? response.runs : [];
      $("folder").textContent = response.directory || $("folder").textContent;
      runsState = "ready";
      renderRuns();
      renderDevices();
    } catch (error) {
      runs = [];
      runsState = "failed";
      renderDevices();
      const row = document.createElement("tr");
      const cell = row.insertCell();
      cell.colSpan = 5;
      cell.className = "resistance-empty";
      cell.textContent = error.status === 404 ? "서버를 재시작하면 측정 기록을 볼 수 있습니다." : `기록을 불러오지 못했습니다: ${error.message}`;
      body.replaceChildren(row);
      updateControls();
      return;
    }
    const target = selectId || (!displayed && runs[0]?.id);
    if (target) await selectRun(target);
    else if (displayed) {
      renderNotes(displayed);
      highlightRun();
    }
    updateControls();
  }

  function renderRuns() {
    const rows = runs.map(run => {
      const row = document.createElement("tr");
      row.tabIndex = 0;
      row.dataset.id = run.id;
      row.insertCell().textContent = stamp(run.started_at) || "—";
      const name = row.insertCell();
      name.textContent = run.sample_name || "—";
      if (run.mode === "simulation") name.append(badge("SIM"));
      if (run.legacy) name.append(badge("스크립트"));
      row.insertCell().textContent = KIND_LABELS[run.kind] || run.kind || "—";
      const values = row.insertCell();
      values.className = "resistance-table-value";
      const list = document.createElement("div");
      list.className = "fp-r-list";
      for (const result of run.results || []) {
        const line = document.createElement("span");
        line.textContent = `${ohms(result.r_ohm, 5)} @ ${currentLabel(result.current_a)}`;
        list.append(line);
      }
      if (!list.childElementCount) list.textContent = "—";
      values.append(list);
      const state = row.insertCell();
      state.textContent = STATUS_LABELS[run.status] || run.status || "—";
      const warnings = (run.warning_codes || []).length + (run.note ? 1 : 0);
      if (warnings) state.append(badge(`⚠ ${warnings}`, true));
      row.addEventListener("click", () => selectRun(run.id, true));
      row.addEventListener("keydown", event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          selectRun(run.id, true);
        }
      });
      return row;
    });
    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = row.insertCell();
      cell.colSpan = 5;
      cell.className = "resistance-empty";
      cell.textContent = "저장된 측정이 없습니다.";
      rows.push(row);
    }
    $("runs").replaceChildren(...rows);
    highlightRun();
  }

  function badge(text, warning = false) {
    const element = document.createElement("span");
    element.className = warning ? "fp-badge fp-warn" : "fp-badge";
    element.textContent = text;
    return element;
  }

  function highlightRun() {
    for (const row of $("runs").rows) {
      if (row.dataset.id) row.setAttribute("aria-selected", String(row.dataset.id === displayed?.id));
    }
  }

  async function selectRun(id, byUser = false) {
    if (byUser && live) followLive = id === liveId;
    if (live && id === liveId) return;
    try {
      const run = await api(`/api/four-point/runs/${encodeURIComponent(id)}`);
      show(run);
    } catch (error) {
      $("runs-feedback").hidden = false;
      $("runs-feedback").textContent = `기록을 열지 못했습니다: ${error.message}`;
    }
  }

  async function openFolder() {
    if (!serverStatus?.result_directory || openingFolder) return;
    openingFolder = true;
    updateControls();
    const status = $("runs-feedback");
    status.hidden = false;
    status.textContent = "폴더를 여는 중…";
    try {
      await api("/api/open-result-directory", {result_path: serverStatus.result_directory});
      status.textContent = "폴더를 열었습니다.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      openingFolder = false;
      updateControls();
    }
  }

  // ------------------------------------------------------------ events
  form.addEventListener("submit", startMeasurement);
  stopButton.addEventListener("click", stopMeasurement);
  form.addEventListener("input", () => {
    saveForm();
    updateControls();
  });
  form.addEventListener("change", () => {
    saveForm();
    updateControls();
  });
  mode.addEventListener("change", () => {
    $("wiring").checked = false;
    showError("");
    describeMode();
    if (mode.value === "hardware") checkServer();
  });
  $("refresh").addEventListener("click", checkServer);
  $("reload").addEventListener("click", () => loadRuns(displayed?.id));
  $("open-folder").addEventListener("click", openFolder);
  $("devices-edit").addEventListener("click", () => toggleDeviceEditor($("devices-editor").hidden));
  $("devices-cancel").addEventListener("click", () => toggleDeviceEditor(false));
  $("devices-save").addEventListener("click", saveDeviceEditor);
  $("devices-default").addEventListener("click", () => {
    $("devices-text").value = DEFAULT_DEVICES.join("\n");
    $("devices-text").focus();
  });
  window.addEventListener("storage", event => {
    if (event.key !== DEVICES_KEY) return;
    devices = loadDevices();
    renderDevices();
  });
  for (const id of ["run-csv", "summary-csv"]) {
    $(id).addEventListener("click", event => {
      if ($(id).getAttribute("aria-disabled") === "true") event.preventDefault();
    });
  }
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => drawChart(displayed), 120);
  });

  devices = loadDevices();
  restoreForm();
  renderDevices();
  updateControls();
  checkServer().then(() => loadRuns());
})();
