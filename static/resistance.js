(() => {
  "use strict";

  const element = name => document.getElementById("resistance-" + name);
  const form = element("form");
  const mode = element("mode");
  const kind = element("kind");
  const direct = element("direct");
  const resultPath = element("result-path");
  const openFolder = element("open-folder");
  const measure = element("measure");
  const feedback = element("feedback");
  const errorMessage = element("error");
  const number = new Intl.NumberFormat("ko-KR", {maximumSignificantDigits: 7});
  const date = new Intl.DateTimeFormat("ko-KR", {
    dateStyle: "short",
    timeStyle: "medium",
    timeZone: "Asia/Seoul",
  });
  const readingStates = {ok: "유효", overrange: "범위 초과", invalid: "무효"};
  const resistanceUnits = [
    {scale: 1e9, unit: "GΩ"},
    {scale: 1e6, unit: "MΩ"},
    {scale: 1e3, unit: "kΩ"},
    {scale: 1, unit: "Ω"},
    {scale: 1e-3, unit: "mΩ"},
    {scale: 1e-6, unit: "µΩ"},
  ];

  let csrfToken = "";
  let serverStatus = null;
  let serverError = "";
  let checking = true;
  let measuring = false;
  let openingFolder = false;
  let currentResult = null;
  const savePathKey = "lgad-resistance-result-path";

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
      throw new Error(typeof result.error === "string" ? result.error : `요청 실패 (${response.status})`);
    }
    return result;
  }

  function updateControls() {
    const hardwareMode = mode.value === "hardware";
    const acMeasurement = kind.value === "ac_bias";
    const ready = Boolean(csrfToken && serverStatus);
    const available = hardwareMode
      ? serverStatus?.hardware_allowed === true && direct.checked
      : serverStatus?.simulation_allowed === true;

    element("fields").disabled = measuring;
    resultPath.disabled = measuring;
    openFolder.disabled = !ready || measuring || openingFolder || !currentResult?.result_path;
    element("hardware").hidden = !hardwareMode;
    element("ac-fields").hidden = !acMeasurement;
    element("ac-drive").disabled = !acMeasurement;
    element("frequency").disabled = !acMeasurement;
    element("dc-fields").hidden = acMeasurement;
    element("drive-help").hidden = acMeasurement;
    element("sample-label").textContent = acMeasurement ? "반복 횟수 (바이어스당)" : "반복 횟수";
    element("refresh").disabled = checking || measuring;
    direct.disabled = checking || serverStatus?.hardware_allowed !== true;
    measure.disabled = checking || measuring || !ready || !available;
    measure.textContent = measuring ? "측정 중…" : hardwareMode ? "실측 시작" : "시뮬레이션 시작";

    const server = element("server");
    server.classList.toggle("online", ready);
    server.classList.toggle("offline", !checking && !ready);
    server.lastElementChild.textContent = checking ? "서버 확인 중" : ready ? "서버 연결됨" : "서버 연결 실패";

    const hardwareStatus = element("hardware-status");
    if (checking) {
      hardwareStatus.textContent = "실측 상태 확인 중";
    } else if (serverStatus?.hardware_allowed) {
      hardwareStatus.textContent = serverStatus.lcr_resource || "WK43100 실측 가능";
    } else {
      hardwareStatus.textContent = serverStatus?.hardware_block_reason || serverError || "실측 모드가 비활성화되어 있습니다.";
    }
    hardwareStatus.classList.toggle("hardware-unavailable", !checking && !serverStatus?.hardware_allowed);
  }

  async function checkServer() {
    checking = true;
    updateControls();
    try {
      const [config, status] = await Promise.all([api("/api/config"), api("/api/resistance/status")]);
      if (!config.csrf_token) throw new Error("측정 서버 인증을 확인할 수 없습니다.");
      csrfToken = config.csrf_token;
      serverStatus = status;
      serverError = "";
      resultPath.placeholder = status.default_result_directory || "기본 저장 폴더";
      if (status.default_result_directory) {
        element("save-help").textContent = `기본 폴더 · ${status.default_result_directory}`;
      }
    } catch (error) {
      csrfToken = "";
      serverStatus = null;
      serverError = error.message;
    } finally {
      checking = false;
      updateControls();
      if (!currentResult) describeMode();
    }
  }

  function describeMode() {
    if (serverError) {
      feedback.textContent = serverError;
    } else if (mode.value === "hardware") {
      feedback.textContent = kind.value === "ac_bias"
        ? "WK43100 설정값을 확인하며 0 V와 0.5 V를 차례로 측정합니다."
        : "WK43100의 내부 바이어스 OFF 상태를 측정 전에 확인합니다.";
    } else if (serverStatus?.simulation_allowed === false) {
      feedback.textContent = "이 서버에서는 분석 작업만 사용할 수 있습니다.";
    } else {
      feedback.textContent = "시뮬레이션은 기기를 구동하지 않습니다.";
    }
  }

  function resistanceParts(value, preferredUnit) {
    if (!Number.isFinite(value)) return {value: "—", unit: "Ω"};
    const magnitude = Math.abs(value);
    const chosen = preferredUnit || (value === 0
      ? {scale: 1, unit: "Ω"}
      : resistanceUnits.find(entry => magnitude >= entry.scale) || resistanceUnits.at(-1));
    return {value: number.format(value / chosen.scale), scale: chosen.scale, unit: chosen.unit};
  }

  function shortResistance(value, preferredUnit) {
    const parts = resistanceParts(value, preferredUnit);
    return Number.isFinite(value) ? `${parts.value} ${parts.unit}` : parts.value;
  }

  function acGroups(result) {
    return result?.kind === "ac_bias" && Array.isArray(result.groups) ? result.groups : [];
  }

  function renderResult(result = null) {
    const acMeasurement = result ? result.kind === "ac_bias" : kind.value === "ac_bias";
    const groups = acGroups(result);
    const samples = acMeasurement
      ? groups.flatMap(group => group.readings.map(sample => ({
        ...sample, bias: group.bias_setpoint_v ?? group.bias_requested_v,
      })))
      : result?.readings || [];
    element("ac-result").hidden = !acMeasurement;
    element("dc-result").hidden = acMeasurement;
    element("bias-column").hidden = !acMeasurement;
    if (!result) {
      element("rows").firstElementChild.firstElementChild.colSpan = acMeasurement ? 4 : 3;
      return;
    }

    const hardware = result.mode === "hardware";
    const heading = element("result-mode");
    heading.textContent = hardware ? "WK43100 실측" : "시뮬레이션";
    heading.classList.toggle("hardware-result", hardware);
    heading.hidden = false;

    const completed = new Date(result.completed_at);
    const timestamp = Number.isNaN(completed.getTime()) ? null : `${date.format(completed)} KST`;
    if (acMeasurement) {
      for (const [index, bias] of [0, 0.5].entries()) {
        const group = groups.find(entry => entry.bias_requested_v === bias);
        const typical = resistanceParts(group?.median_ohm);
        element(`ac-${index}-value`).textContent = typical.value;
        element(`ac-${index}-unit`).textContent = typical.unit;
        const count = group?.valid_count ?? 0;
        const limit = result.requested_samples ?? "—";
        const range = count ? `${shortResistance(group.min_ohm, typical)} ~ ${shortResistance(group.max_ohm, typical)} · ` : "";
        element(`ac-${index}-note`).textContent = `${range}유효 ${count} / ${limit}회`;
      }
      element("ac-result-note").textContent = [
        result.sample_name,
        Number.isFinite(result.frequency_hz) ? `${number.format(result.frequency_hz)} Hz` : "",
        Number.isFinite(result.ac_drive_v) ? `${number.format(result.ac_drive_v * 1000)} mV RMS` : "",
        timestamp, "WK43100 바이어스 설정값 기준",
      ].filter(Boolean).join(" · ");
    } else {
      const resistance = resistanceParts(result.median_ohm);
      element("value").textContent = resistance.value;
      element("unit").textContent = resistance.unit;
      element("min").textContent = shortResistance(result.min_ohm, resistance);
      element("max").textContent = shortResistance(result.max_ohm, resistance);
      element("count").textContent = `${result.valid_count ?? 0} / ${result.requested_samples ?? "—"}`;
      const drive = Number.isFinite(result.drive_level_v) ? `${result.drive_level_v} V 구동` : "";
      element("result-note").textContent = [result.sample_name, drive, timestamp]
        .filter(Boolean).join(" · ");
    }

    const validCount = acMeasurement ? groups.reduce((sum, group) => sum + group.valid_count, 0) : result.valid_count;
    const notes = [];
    if (validCount === 0) notes.push("유효 저항값이 없습니다. 각 회차의 상태를 확인하세요.");
    if (hardware && result.fixture_trim_verified === false) notes.push(`현재 배선의 ${acMeasurement ? "AC" : "DC"} 트림 상태는 확인되지 않았습니다.`);
    if (hardware && result.settings_restored === false) notes.push("이전 계측기 설정의 복원 상태를 확인하세요.");
    const detail = element("result-detail");
    detail.textContent = notes.join(" ");
    detail.hidden = notes.length === 0;

    const rows = samples.map(sample => {
      const row = document.createElement("tr");
      if (acMeasurement) row.insertCell().textContent = Number.isFinite(sample.bias) ? number.format(sample.bias) : "—";
      const indexCell = row.insertCell();
      indexCell.textContent = String(sample.index);
      const valueCell = row.insertCell();
      valueCell.className = "resistance-table-value";
      valueCell.textContent = Number.isFinite(sample.resistance_ohm) ? number.format(sample.resistance_ohm) : "—";
      const status = document.createElement("span");
      status.className = sample.status === "ok" ? "reading-state valid" : "reading-state";
      status.textContent = Object.hasOwn(readingStates, sample.status) ? readingStates[sample.status] : "무효";
      row.insertCell().append(status);
      return row;
    });
    if (!rows.length) {
      const empty = document.createElement("tr");
      const cell = empty.insertCell();
      cell.colSpan = acMeasurement ? 4 : 3;
      cell.className = "resistance-empty";
      cell.textContent = "측정 기록이 없습니다.";
      rows.push(empty);
    }
    element("rows").replaceChildren(...rows);
    element("download").disabled = samples.length === 0;
    const savedFile = result.result_csv_path || result.result_path;
    element("saved").hidden = !savedFile;
    element("saved-path").textContent = savedFile || "";
    element("saved-path").title = savedFile || "";
  }

  async function startMeasurement(event) {
    event.preventDefault();
    if (measure.disabled || measuring) return;

    const acMeasurement = kind.value === "ac_bias";
    const payload = {
      kind: kind.value,
      mode: mode.value,
      samples: Number(element("samples").value),
      sample_name: element("sample-name").value.trim(),
      result_path: resultPath.value.trim(),
      direct_connection_confirmed: mode.value === "hardware" && direct.checked,
    };
    if (acMeasurement) {
      payload.frequency_hz = Number(element("frequency").value);
      payload.ac_drive_v = Number(element("ac-drive").value) / 1000;
    } else {
      payload.drive_level_v = Number(element("drive").value);
    }

    measuring = true;
    errorMessage.hidden = true;
    element("save-feedback").hidden = true;
    feedback.textContent = acMeasurement ? `0 V → 0.5 V 측정 중 · 각 ${payload.samples}회…` : `${payload.samples}회 측정 중…`;
    element("result").setAttribute("aria-busy", "true");
    updateControls();
    try {
      const result = await api("/api/resistance/measure", payload);
      renderResult(result);
      currentResult = result;
      const count = acMeasurement ? acGroups(result).reduce((sum, group) => sum + group.valid_count, 0) : result.valid_count;
      const total = payload.samples * (acMeasurement ? 2 : 1);
      feedback.textContent = result.error ? (count ? `측정 일부 완료 · 유효 ${count} / ${total}회` : "측정 실패")
        : count ? `측정 완료 · 유효 ${count} / ${total}회` : "측정 완료 · 유효 값 없음";
      if (result.error) {
        errorMessage.textContent = result.error;
        errorMessage.hidden = false;
      }
    } catch (error) {
      errorMessage.textContent = error.message;
      errorMessage.hidden = false;
      feedback.textContent = "측정 요청 실패";
    } finally {
      measuring = false;
      direct.checked = false;
      element("result").setAttribute("aria-busy", "false");
      updateControls();
    }
  }

  function csvCell(value) {
    if (value === null || value === undefined) return "";
    const text = String(value);
    const numericLiteral = /^[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?,?$/i.test(text);
    const formula = typeof value === "string" && /^\s*[=+@-]/.test(text) && !numericLiteral;
    return '"' + (formula ? "'" : "") + text.replaceAll('"', '""') + '"';
  }

  function downloadCsv() {
    if (!currentResult) return;
    const result = currentResult;
    const acMeasurement = result.kind === "ac_bias";
    const groups = acMeasurement ? acGroups(result) : [result];
    const values = groups.flatMap(group => group.readings.map(reading => [
      result.sample_name, result.mode, result.kind || "dc", result.drive_level_v, result.ac_drive_v, result.frequency_hz,
      group.bias_requested_v, group.bias_setpoint_v, result.started_at, result.completed_at, result.instrument,
      reading.index, reading.resistance_ohm, reading.status, reading.raw,
    ]));
    const rows = [
      ["sample_name", "mode", "kind", "drive_level_v", "ac_drive_v", "frequency_hz",
        "bias_requested_v", "bias_setpoint_v", "started_at", "completed_at", "instrument",
        "reading_index", "resistance_ohm", "status", "instrument_response"],
      ...values,
    ];
    const csv = rows.map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
    const url = URL.createObjectURL(new Blob(["\uFEFF", csv], {type: "text/csv;charset=utf-8"}));
    const link = document.createElement("a");
    const timestamp = (result.completed_at || new Date().toISOString()).slice(0, 19).replace(/[-:]/g, "");
    link.href = url;
    link.download = `${acMeasurement ? "rs-bias" : "rdc"}-${result.mode}-${timestamp}.csv`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function openResultFolder() {
    if (!currentResult?.result_path || openingFolder) return;
    openingFolder = true;
    updateControls();
    const status = element("save-feedback");
    status.hidden = false;
    status.textContent = "결과 폴더를 여는 중…";
    try {
      await api("/api/open-result-directory", {result_path: currentResult.result_path});
      status.textContent = "결과 폴더를 열었습니다.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      openingFolder = false;
      updateControls();
    }
  }

  form.addEventListener("submit", startMeasurement);
  kind.addEventListener("change", () => {
    direct.checked = false;
    errorMessage.hidden = true;
    if (!currentResult) renderResult();
    describeMode();
    updateControls();
  });
  mode.addEventListener("change", () => {
    direct.checked = false;
    errorMessage.hidden = true;
    describeMode();
    if (mode.value === "hardware") checkServer();
    else updateControls();
  });
  direct.addEventListener("change", updateControls);
  element("refresh").addEventListener("click", checkServer);
  element("download").addEventListener("click", downloadCsv);
  openFolder.addEventListener("click", openResultFolder);
  try {
    resultPath.value = localStorage.getItem(savePathKey) || "";
  } catch { /* Local storage may be unavailable. */ }
  resultPath.addEventListener("input", () => {
    try {
      localStorage.setItem(savePathKey, resultPath.value);
    } catch { /* The field still works when local storage is unavailable. */ }
  });
  checkServer();
})();
