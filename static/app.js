/* HTTP에서는 작업만 요청합니다. 지문 취득·서보·닫힘 판정은 Pi 작업자가 수행합니다. */
(() => {
  "use strict";
  const page = document.body.dataset.page;
  const adminPage = document.body.dataset.admin === "true";
  const el = id => document.getElementById(id);
  const put = (id, value) => { const node = el(id); if (node && node.textContent !== String(value)) node.textContent = String(value); };
  const show = (id, visible) => { const node = el(id); if (node) node.hidden = !visible; };
  const dateFormat = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", dateStyle: "short", timeStyle: "medium" });
  const date = value => { const stamp = typeof value === "string" ? Date.parse(value) : NaN; return Number.isFinite(stamp) ? dateFormat.format(stamp) : "시각 미확인"; };
  const phases = { INIT: "초기 닫힘 확인", IDLE: "사용 대기", AUTHENTICATING: "지문 인증 중", DOOR_OPEN: "열림 명령 상태", VERIFYING: "닫힘·물품 확인", OCCUPIED: "사용 중", ENROLLING: "지문 등록 중", ERROR: "확인 필요", STOPPED: "장치 중지" };
  const stages = { QUEUED: "작업 대기", WAIT_FINGER: "센서에 손가락을 올려 주세요", CAPTURE: "지문 취득 중", SEARCH: "등록 지문 검색 중", AUTHENTICATING: "지문 인증 중", VERIFY_PERMISSION: "사용 권한 확인 중", OPENING: "열림 명령 중", WAIT_FIRST_FINGER: "첫 번째 지문을 올려 주세요", FIRST_CAPTURE: "첫 번째 지문 취득", REMOVE_FINGER: "손가락을 완전히 떼어 주세요", WAIT_REMOVE: "손가락을 완전히 떼어 주세요", WAIT_SECOND_FINGER: "같은 손가락을 다시 올려 주세요", SECOND_CAPTURE: "두 번째 지문 취득", CREATE_MODEL: "두 지문 일치 확인", STORE: "센서에 지문 저장 중", STORE_MODEL: "센서에 지문 저장 중", ACTIVATE: "사용자 등록 활성화", CONFIRM: "센서 슬롯 확인", WAIT_CLOSE: "물품을 넣거나 꺼낸 뒤 물리 스위치로 닫아 주세요", VERIFYING: "새 센서 측정 확인 중", DONE: "작업 완료" };
  Object.assign(stages, { WAIT_REMOVE_FIRST: "먼저 손가락을 센서에서 떼어 주세요", CAPTURE_FIRST: "첫 번째 지문을 올려 주세요", WAIT_REMOVE_SECOND: "첫 지문 완료 · 손가락을 완전히 떼어 주세요", CAPTURE_SECOND: "같은 손가락을 다시 올려 주세요", RETRY_FIRST_REMOVE: "손가락을 떼고 첫 지문을 다시 올려 주세요", RETRY_SECOND_REMOVE: "손가락을 떼고 두 번째 지문을 다시 올려 주세요", RETRY_REMOVE: "손가락을 떼고 다시 인증해 주세요", COMPLETE: "작업 완료", FAILED: "작업 실패", CANCELLED: "대기 취소" });
  const eventNames = { AUTH_SUCCESS: "인증 성공", AUTH_DENIED: "인증 거절", AUTH_QUALITY_ERROR: "이미지 품질 오류", AUTH_SENSOR_ERROR: "센서 오류", SERVO_OPEN: "열림 명령", SERVO_CLOSE: "닫힘 명령", PACKAGE_PRESENT: "물품 감지", PACKAGE_EMPTY: "빈 상태 감지", PICKUP: "수령 완료", USE: "사용 시작", ERROR: "오류", START: "시스템 시작", ENROLL_SUCCESS: "사용자 등록", ENROLL_PENDING: "등록 확인 필요", RECOVER: "상태 재확인", OPEN_BLOCKED: "열림 보류", DISTANCE_UNKNOWN: "측정 미확인", NOT_PICKED_UP: "물품 남아 있음" };
  const lookup = (map, key) => Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
  phases.MANUAL_OPEN = "관리자 수동 열기";
  let sessionInfo = null, status = null, statusAt = 0, healthy = false;
  let jobId = new URLSearchParams(location.search).get("job_id"), job = null;
  let intent = new URLSearchParams(location.search).get("intent");
  let actionBusy = false, adminJob = null;
  const pending = new Set();
  const terminal = value => ["SUCCEEDED", "FAILED", "CANCELLED"].includes(value);
  function explainBlocked(action) {
    let message;
    if (!connectionFresh()) {
      message = "서버 연결을 확인하지 못했습니다. 연결이 복구된 뒤 다시 눌러 주세요.";
    } else if (status.phase === "INIT") {
      message = "아직 초기 닫기 확인을 하지 않았습니다. 문 주변에 걸리는 것이 없는지 확인하고, 보관함의 물리 스위치를 한 번 눌렀다 떼어 주세요. 닫기 명령 후 새 거리 측정을 확인합니다.";
    } else {
      message = status.message || "진행 중인 작업이 끝나고 장치 상태가 확인되면 다시 시도해 주세요.";
    }
    put("action-notice-title", `${action} 시작 전 확인`);
    put("action-notice-message", message);
    const notice = el("action-notice");
    if (notice && !notice.open) notice.showModal();
  }

  async function request(path, method = "GET", data) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    try {
      const headers = { Accept: "application/json" };
      if (method !== "GET") { headers["Content-Type"] = "application/json"; headers["X-CSRF-Token"] = sessionInfo.csrf_token; }
      const response = await fetch(path, { method, headers, body: data === undefined ? undefined : JSON.stringify(data), credentials: "same-origin", cache: "no-store", signal: controller.signal });
      const result = await response.json().catch(() => { throw new Error("서버의 응답을 확인하지 못했습니다. 다시 조회해 주세요."); });
      if (!response.ok) { const error = new Error(typeof result.error === "string" ? result.error : "요청을 처리하지 못했습니다."); error.status = response.status; throw error; }
      return result;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("서버 응답을 확인하지 못했습니다. 같은 요청을 다시 확인하거나 관리자 기록을 확인해 주세요.");
      throw error;
    } finally { clearTimeout(timer); }
  }
  async function once(key, callback) {
    if (pending.has(key)) return;
    pending.add(key);
    try { await callback(); } finally { pending.delete(key); }
  }
  function nonce() {
    const values = new Uint8Array(16);
    crypto.getRandomValues(values);
    return Array.from(values, value => value.toString(16).padStart(2, "0")).join("");
  }
  function operationKey(key) {
    let value = sessionStorage.getItem(key);
    if (!value) { value = nonce(); sessionStorage.setItem(key, value); }
    return value;
  }
  function connectionFresh() { return healthy && statusAt > 0 && performance.now() - statusAt < 4500; }
  function renderLocker(fresh) {
    const badge = el("locker-badge");
    if (!badge) return;
    const settled = fresh && status.running && !["INIT", "ERROR", "STOPPED", "VERIFYING"].includes(status.phase);
    const occupied = fresh && (Number.isInteger(status.current_user_id) || (settled && status.package_state === "OCCUPIED"));
    const empty = fresh && !occupied && status.package_state === "EMPTY" && status.running &&
      ["IDLE", "ENROLLING"].includes(status.phase);
    put("locker-state", occupied ? "사용중" : empty ? "비어있음" : "확인 중");
    badge.classList.toggle("is-occupied", occupied);
    badge.classList.toggle("is-empty", empty);
    badge.classList.toggle("is-unknown", !occupied && !empty);
  }
  function renderConnection() {
    const fresh = connectionFresh();
    put("live-text", fresh ? "API 연결됨" : "연결 확인 필요");
    if (el("live-badge")) { el("live-badge").classList.toggle("is-live", fresh); el("live-badge").classList.toggle("is-offline", !fresh); }
    show("connection-notice", !fresh);
    put("connection-notice", status ? "연결이 끊겨 마지막 확인 값을 표시합니다. 새 요청은 연결이 복구된 후 가능합니다." : "장치 서버에 연결하고 있습니다. 연결되지 않으면 현재 상태를 판단할 수 없습니다.");
    renderLocker(fresh);
    // 등록 화면 이동과 장치 작업 시작은 별개입니다. 준비 전에도 눌러 안내를 볼 수 있습니다.
    if (el("recognize-button")) el("recognize-button").disabled = actionBusy;
    for (const id of ["manual-open-button", "manual-close-button"]) if (el(id)) el(id).disabled = actionBusy;
    put("recognize-next", fresh && (status.can_use || status.can_pickup) ? "인식 시작하기 →" : "시작 전 안내 보기 →");
    if (el("recover-button")) el("recover-button").disabled = !fresh || actionBusy || !status.can_recover;
    if (el("enroll-start-button")) el("enroll-start-button").disabled = actionBusy || !!(job && !terminal(job.status));
    if (el("retry-auth-button")) el("retry-auth-button").disabled = !fresh || actionBusy || !(status.can_use || status.can_pickup);
    if (status) put("last-update", `${fresh ? "상태 갱신" : "마지막 확인"}: ${date(status.updated_at)} · 한국 시간`);
  }
  function renderStatus() {
    put("mode-badge", status.mode === "HARDWARE" || status.mode === "hardware" ? "실제 하드웨어" : "테스트 장치");
    const owner = Number.isInteger(status.current_user_id);
    put("recognize-description", owner ? "물건을 보관한 이용자의 지문으로만 열 수 있습니다." : "등록한 지문으로 인증하고 물건을 보관하세요.");
    put("main-message", typeof status.message === "string" ? status.message : "현재 상태를 확인해 주세요.");
    put("package-value", lookup({ EMPTY: "비어 있음", OCCUPIED: "물품 감지", UNKNOWN: "미확인" }, status.package_state) || "미확인");
    const threshold = status.config && status.config.threshold_cm;
    put("package-detail", status.package_state === "UNKNOWN" ? "측정이 불명확합니다. 비어 있다고 판단하지 않습니다." : `감지 기준 ${typeof threshold === "number" ? `${threshold}cm 미만` : "확인 중"} · 닫기 후 새 측정으로 확정`);
    const distance = typeof status.distance_cm === "number" && Number.isFinite(status.distance_cm);
    put("distance-value", distance ? status.distance_cm.toFixed(1) : "—");
    const age = typeof status.distance_age_seconds === "number" ? status.distance_age_seconds : null;
    put("distance-detail", distance ? `${age === null ? "최근 거리" : `${age.toFixed(1)}초 전 측정`} · 센서에서 반사체까지` : "유효한 거리 측정 없음");
    const servoLabel = lookup({ OPEN: "열림 명령", CLOSE: "닫힘 명령", UNKNOWN: "미확인" }, status.servo_command) || "미확인";
    const servoResult = lookup({ NOT_SENT: "미전송", IN_PROGRESS: "전송 중", FAILED: "실패", COMPLETED: "전송 완료" }, status.servo_command_result) || "결과 미확인";
    put("servo-value", status.servo_command_result === "FAILED" ? `${servoLabel} 실패` : servoLabel);
    put("servo-detail", `${servoResult} · 실제 문 위치 미확인`);
    if (el("servo-value")) el("servo-value").classList.toggle("is-error", status.servo_command_result === "FAILED");
    put("phase-value", lookup(phases, status.phase) || "상태 미확인");
    put("phase-detail", typeof status.message === "string" ? status.message : "");
    show("error-notice", !!status.error);
    put("error-notice", typeof status.error === "string" ? status.error : "");
    put("admin-message", status.message || "장치 상태를 확인하고 있습니다.");
    put("enroll-form-message", status.can_enroll ? "사용자 이름을 입력하고 등록을 시작하세요." : status.message || "초기 닫힘과 유효한 측정을 기다립니다.");
    renderConnection();
  }
  async function pollStatus() {
    await once("status", async () => {
      try { const result = await request("/api/status"); if (!result || typeof result.running !== "boolean") throw new Error("상태 응답 형식 오류"); status = result; statusAt = performance.now(); healthy = true; renderStatus(); }
      catch (_) { healthy = false; renderConnection(); }
    });
  }
  async function startAuth(value) {
    if (actionBusy) return;
    if (!connectionFresh() || !(status.can_use || status.can_pickup)) {
      explainBlocked("지문 인식");
      return;
    }
    actionBusy = true; renderConnection();
    const key = `locker-auth-${value}`;
    try {
      const result = await request("/api/auth/start", "POST", { intent: value, request_id: operationKey(key) });
      sessionStorage.removeItem(key);
      const resolved = result.job.kind === "AUTH_PICKUP" ? "PICKUP" : "USE";
      location.assign(`/authenticate?job_id=${encodeURIComponent(result.job_id)}&intent=${resolved}`);
    } catch (error) { if (error.status) sessionStorage.removeItem(key); put(page === "authenticate" ? "job-message" : "main-message", error.message); }
    finally { actionBusy = false; renderConnection(); }
  }
  function renderJob(current, enrollment = false) {
    if (!enrollment && ["AUTH_USE", "AUTH_PICKUP"].includes(current.kind)) intent = current.kind === "AUTH_PICKUP" ? "PICKUP" : "USE";
    const state = current.status || current.state;
    const prefix = enrollment ? "enroll-job-" : "job-";
    put(`${prefix}stage`, lookup(stages, current.stage) || current.stage || "처리 중");
    put(`${prefix}message`, current.message || "작업자의 안내를 기다립니다.");
    put("job-title", intent === "PICKUP" ? "수령 사용자 지문 인증" : "사용자 지문 인증");
    const done = terminal(state);
    show(`${prefix}result`, done);
    const id = Number.isInteger(current.fingerprint_id) ? current.fingerprint_id : current.user_id;
    const warning = ["ITEM_REMAINS", "DEPOSIT_FAILED"].includes(current.outcome);
    const outcomeLabel = lookup({ DEPOSITED: "보관 완료", PICKED_UP: "수령 완료", ITEM_REMAINS: "물건이 남아 있습니다", DEPOSIT_FAILED: "보관되지 않았습니다" }, current.outcome);
    put(`${prefix}result`, state === "SUCCEEDED" ? `${enrollment ? "등록 완료" : outcomeLabel || "절차 완료"}${Number.isInteger(id) ? ` · 사용자 ID ${id}` : ""}. ${current.message || ""}` : current.message || (state === "CANCELLED" ? "대기를 취소했습니다." : "작업이 완료되지 않았습니다."));
    if (el(`${prefix}result`)) el(`${prefix}result`).classList.toggle("is-error", state === "FAILED");
    if (el(`${prefix}result`)) el(`${prefix}result`).classList.toggle("is-warning", warning);
    if (enrollment) show("enroll-done-link", state === "SUCCEEDED");
    show(enrollment ? "cancel-enroll-button" : "cancel-auth-button", !done && !["OPENING", "STORE_MODEL", "WAIT_CLOSE", "VERIFYING"].includes(current.stage));
    if (!enrollment) show("retry-auth-button", done && state !== "SUCCEEDED" && ["USE", "PICKUP"].includes(intent));
    const track = document.querySelector(enrollment ? ".enroll-track" : ".auth-track");
    if (track) {
      let step = 0;
      if (enrollment) { if (current.stage === "WAIT_REMOVE_SECOND") step = 1; else if (/SECOND/.test(current.stage)) step = 2; else if (/STORE|MODEL/.test(current.stage)) step = 3; else if (/ACTIVATE|DONE|COMPLETE/.test(current.stage) || state === "SUCCEEDED") step = 4; }
      else { if (state === "SUCCEEDED") step = 5; else if (current.stage === "VERIFYING") step = 4; else if (current.stage === "WAIT_CLOSE") step = 3; else if (current.stage === "OPENING") step = 2; else if (/SEARCH|PERMISSION/.test(current.stage)) step = 1; }
      Array.from(track.children).forEach((node, index) => { node.classList.toggle("is-current", index === step && state !== "FAILED" && state !== "CANCELLED"); node.classList.toggle("is-complete", index < step); if (index === step && !done) node.setAttribute("aria-current", "step"); else node.removeAttribute("aria-current"); });
    }
    renderConnection();
  }
  async function pollJob() {
    if (!jobId || terminal(job && job.status)) return;
    await once("job", async () => {
      try { const result = await request(`/api/jobs/${encodeURIComponent(jobId)}`); job = result.job; renderJob(job, page === "enroll"); }
      catch (error) { put(page === "enroll" ? "enroll-job-message" : "job-message", error.message); if (error.status === 401) put("enroll-job-message", "관리자 로그인이 만료되었습니다. 관리자 화면에서 다시 로그인하세요."); }
    });
  }
  async function cancelJob() {
    if (!jobId || actionBusy) return;
    actionBusy = true;
    try { const result = await request(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, "POST", {}); job = result.job; renderJob(job, page === "enroll"); }
    catch (error) { put(page === "enroll" ? "enroll-job-message" : "job-message", error.message); }
    finally { actionBusy = false; renderConnection(); }
  }
  function cell(value) { const node = document.createElement("td"); node.textContent = String(value); return node; }
  function emptyRow(id, columns, message) { const row = document.createElement("tr"); const item = cell(message); item.colSpan = columns; row.append(item); el(id).replaceChildren(row); }
  async function adminAction(path, message, fields = {}) {
    if (actionBusy || !connectionFresh()) return;
    actionBusy = true; renderConnection();
    const key = `locker-admin-${path}-${fields.command || ""}`;
    try { const result = await request(path, "POST", { ...fields, request_id: operationKey(key) }); sessionStorage.removeItem(key); adminJob = result.job_id; put("admin-job-message", message); }
    catch (error) { if (error.status) sessionStorage.removeItem(key); put("admin-job-message", error.message); }
    finally { actionBusy = false; renderConnection(); }
  }
  async function pollAdmin() {
    if (!adminPage || page !== "admin") return;
    await once("admin", async () => {
      try {
        const users = await request("/api/admin/users");
        const pendingDeletions = users.pending_deletions || [];
        put("user-count", `${users.users.length}명${pendingDeletions.length ? ` · 남은 지문 ${pendingDeletions.length}건` : ""}`);
        const fragment = document.createDocumentFragment();
        users.users.forEach(user => {
          const row = document.createElement("tr");
          row.append(cell(user.fingerprint_id), cell(user.name), cell(user.status === "ACTIVE" ? "사용 가능" : "등록 확인 필요"), cell(date(user.created_at)));
          const action = cell("—");
          if (user.status !== "ACTIVE") { const button = document.createElement("button"); button.className = "plain-button"; button.type = "button"; button.textContent = "센서 슬롯 확인"; button.disabled = actionBusy || !connectionFresh(); button.addEventListener("click", () => adminAction(`/api/admin/users/${encodeURIComponent(user.fingerprint_id)}/confirm`, "센서 슬롯의 등록 상태를 확인합니다.")); action.replaceChildren(button); }
          else {
            const button = document.createElement("button"); button.className = "plain-button"; button.type = "button";
            const owner = status && status.current_user_id === user.fingerprint_id;
            button.textContent = owner ? "현재 이용중" : "사용자·지문 삭제";
            button.disabled = owner || actionBusy || !connectionFresh() || !status.can_delete_user;
            button.addEventListener("click", () => {
              if (confirm(`${user.name} (지문 ID ${user.fingerprint_id})의 사용자 정보와 센서 지문을 삭제할까요? 삭제한 지문은 복구할 수 없으며 같은 손가락으로 새로 등록해야 합니다.`))
                adminAction(`/api/admin/users/${encodeURIComponent(user.fingerprint_id)}/delete`, "사용자 정보와 센서 지문을 삭제하고 있습니다.");
            });
            action.replaceChildren(button);
          }
          row.append(action); fragment.append(row);
        });
        pendingDeletions.forEach(item => {
          const row = document.createElement("tr");
          row.append(cell(item.fingerprint_id), cell("웹 정보 삭제됨"), cell("센서 삭제 확인 필요"), cell(date(item.deleted_at)));
          const action = cell(""); const button = document.createElement("button");
          button.className = "plain-button"; button.type = "button"; button.textContent = "남은 지문 삭제";
          button.disabled = actionBusy || !connectionFresh() || !status.can_delete_user || status.current_user_id === item.fingerprint_id;
          button.addEventListener("click", () => {
            if (confirm(`이미 웹 정보가 삭제된 ID ${item.fingerprint_id}의 센서 지문도 삭제할까요? 삭제 후 같은 손가락으로 새로 등록할 수 있습니다.`))
              adminAction(`/api/admin/users/${encodeURIComponent(item.fingerprint_id)}/delete`, "남은 센서 지문을 삭제하고 확인합니다.");
          });
          action.append(button); row.append(action); fragment.append(row);
        });
        if (users.users.length || pendingDeletions.length) el("users-body").replaceChildren(fragment); else emptyRow("users-body", 5, "등록된 사용자가 없습니다. 신규 지문을 등록해 주세요.");
      } catch (error) { put("admin-message", error.message); if (error.status === 401) location.replace("/admin"); }
      if (adminJob) {
        try { const result = await request(`/api/jobs/${encodeURIComponent(adminJob)}`); put("admin-job-message", result.job.message || "처리 중"); if (terminal(result.job.status)) adminJob = null; }
        catch (error) { put("admin-job-message", error.message); }
      }
    });
  }
  function bind() {
    for (const [id, command, allowed] of [["manual-open-button", "OPEN", "can_manual_open"], ["manual-close-button", "CLOSE", "can_manual_close"]]) {
      if (el(id)) el(id).addEventListener("click", () => {
        if (!connectionFresh() || !status[allowed]) { explainBlocked("모터 수동 조작"); return; }
        adminAction("/api/admin/motor", `${command === "OPEN" ? "열기" : "닫기"} 명령을 요청했습니다.`, { command });
      });
    }
    if (el("recognize-button")) el("recognize-button").addEventListener("click", () => startAuth("AUTO"));
    if (el("retry-auth-button")) el("retry-auth-button").addEventListener("click", () => startAuth("AUTO"));
    ["cancel-auth-button", "cancel-enroll-button"].forEach(id => { if (el(id)) el(id).addEventListener("click", cancelJob); });
    if (el("admin-login-form")) el("admin-login-form").addEventListener("submit", async event => {
      event.preventDefault(); if (actionBusy) return; actionBusy = true;
      try { await request("/api/admin/login", "POST", { password: el("admin-password").value }); el("admin-password").value = ""; location.replace("/admin/panel"); }
      catch (error) { put("login-message", error.message); }
      finally { actionBusy = false; }
    });
    if (el("recover-button")) el("recover-button").addEventListener("click", () => adminAction("/api/admin/recover", "물리 닫힘 입력과 새 측정을 기다립니다."));
    if (el("enroll-form")) el("enroll-form").addEventListener("submit", async event => {
      event.preventDefault(); if (actionBusy || (job && !terminal(job.status))) return;
      if (!connectionFresh() || !status.can_enroll) { explainBlocked("지문 등록"); return; }
      const name = el("user-name").value.trim(); if (!name) return;
      actionBusy = true; renderConnection(); const key = `locker-enroll-${name}`;
      try { const result = await request(el("enroll-form").getAttribute("action"), "POST", { name, request_id: operationKey(key) }); sessionStorage.removeItem(key); jobId = result.job_id; job = result.job; history.replaceState(null, "", `${location.pathname}?job_id=${encodeURIComponent(jobId)}`); renderJob(job, true); }
      catch (error) { if (error.status) sessionStorage.removeItem(key); put("enroll-form-message", error.message); }
      finally { actionBusy = false; renderConnection(); }
    });
  }
  async function start() {
    bind();
    renderConnection();
    try { sessionInfo = await request("/api/session"); await pollStatus(); await pollJob(); await pollAdmin(); }
    catch (_) { put("connection-notice", "브라우저 세션을 준비하지 못했습니다. 페이지를 새로 고쳐 주세요."); show("connection-notice", true); return; }
    if (page === "authenticate" && !jobId) { put("job-stage", "인증 요청 없음"); put("job-message", "먼저 메인 화면에서 지문 인식을 눌러 주세요."); }
    setInterval(() => { renderConnection(); if (!document.hidden) { pollStatus(); if (["authenticate", "enroll"].includes(page)) pollJob(); } }, 1000);
    setInterval(() => { if (!document.hidden) pollAdmin(); }, 2000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) { pollStatus(); pollJob(); pollAdmin(); } });
  }
  start();
})();
