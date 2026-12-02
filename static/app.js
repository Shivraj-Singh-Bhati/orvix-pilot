"use strict";

const state = {
  user: null,
  status: null,
  cameras: [],
  rules: [],
  alerts: [],
  issues: [],
  overlay: true,
  zonePoints: [],
  zoneBgImage: null,
  selectedAlertId: null,
  ws: null,
};

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("Unauthorized");
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `Request failed (${res.status})`);
  }
  return res.json();
}

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatIST(isoStr) {
  if (!isoStr) return "--";
  try {
    const d = new Date(isoStr);
    return d.toLocaleString("en-IN", {
      timeZone: "Asia/Kolkata",
      hour12: false,
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return isoStr;
  }
}

function statusPillClass(status) {
  if (status === "online" || status === "resolved") return "pill-ok";
  if (status === "connecting" || status === "acknowledged" || status === "in_progress") return "pill-warn";
  if (status === "offline" || status === "new" || status === "open") return "pill-danger";
  return "";
}

function applyRoleVisibility() {
  const role = state.user?.role || "viewer";
  document.querySelectorAll(".admin-only").forEach((el) => {
    el.classList.toggle("hidden", role !== "admin");
  });
  document.querySelectorAll(".operator-only").forEach((el) => {
    el.classList.toggle("hidden", role !== "admin" && role !== "operator");
  });
}

function switchToTab(tab) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("hidden", p.id !== `tab-${tab}`);
  });
  if (tab === "rules") {
    loadZoneSnapshot();
  }
}

function setupTabs() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchToTab(btn.dataset.tab));
  });
}

function renderTopStatus(health) {
  if (!health) return;
  state.status = health;
  state.cameras = health.cameras || [];

  const clockEl = document.getElementById("ist-clock");
  clockEl.textContent = `IST ${formatIST(health.ist_now)}`;

  const schedPill = document.getElementById("schedule-mode-pill");
  schedPill.classList.toggle("hidden", !health.ignore_schedule);

  const onlineCount = state.cameras.filter((c) => c.status === "online").length;
  document.getElementById("stat-cams").textContent = `${onlineCount} / ${state.cameras.length}`;
  document.getElementById("stat-new-alerts").textContent = health.alert_counts?.new ?? 0;
  document.getElementById("stat-ack-alerts").textContent = health.alert_counts?.acknowledged ?? 0;
  const openIssues = (health.issue_counts?.open ?? 0) + (health.issue_counts?.in_progress ?? 0);
  document.getElementById("stat-open-issues").textContent = openIssues;
  const badgeEl = document.getElementById("tab-issues-badge");
  badgeEl.textContent = String(openIssues);
  badgeEl.classList.toggle("hidden", openIssues === 0);
  document.getElementById("stat-cooldown").textContent = `${health.cooldown_s ?? 300}s`;

  renderCameraHealthTable();
  updateCameraCardsMeta();
}

function renderCameraCardsInitial() {
  const grid = document.getElementById("cameras-grid");
  if (!state.cameras.length) {
    grid.innerHTML = `<div style="color:var(--muted)">No cameras configured.</div>`;
    return;
  }

  grid.innerHTML = state.cameras
    .map((cam) => {
      const streamUrl = `/api/cameras/${cam.camera_id}/stream?overlay=${state.overlay ? "1" : "0"}&t=${Date.now()}`;
      return `
      <div class="cam-card" id="cam-card-${cam.camera_id}">
        <div class="cam-feed-wrap">
          <img id="cam-img-${cam.camera_id}" src="${streamUrl}" alt="${escapeHtml(cam.name)}" />
        </div>
        <div class="cam-meta">
          <div class="cam-meta-top">
            <strong>${escapeHtml(cam.name)}</strong>
            <div style="display:flex; gap:6px; align-items:center">
              <button class="btn btn-sm" data-report-cam="${cam.camera_id}">Report Issue</button>
              <span id="cam-status-${cam.camera_id}" class="pill ${statusPillClass(cam.status)}">${escapeHtml(cam.status)}</span>
            </div>
          </div>
          <div class="cam-sub" id="cam-sub-${cam.camera_id}">
            <span>FPS: ${cam.measured_fps}</span>
            <span>Res: ${escapeHtml(cam.resolution)}</span>
            <span>People: ${cam.people_count ?? 0}</span>
            <span>AI: ${cam.ai_fps} fps</span>
          </div>
        </div>
      </div>`;
    })
    .join("");

  grid.querySelectorAll("[data-report-cam]").forEach((btn) => {
    btn.addEventListener("click", () => openReportIssueForm(Number(btn.dataset.reportCam), null));
  });
}

function updateCameraCardsMeta() {
  const grid = document.getElementById("cameras-grid");
  const existingCards = grid.querySelectorAll(".cam-card").length;
  if (existingCards !== state.cameras.length) {
    renderCameraCardsInitial();
    populateRuleCameraSelect();
    return;
  }
  for (const cam of state.cameras) {
    const pill = document.getElementById(`cam-status-${cam.camera_id}`);
    const sub = document.getElementById(`cam-sub-${cam.camera_id}`);
    if (pill) {
      pill.className = `pill ${statusPillClass(cam.status)}`;
      pill.textContent = cam.status;
    }
    if (sub) {
      sub.innerHTML = `
        <span>FPS: ${cam.measured_fps}</span>
        <span>Res: ${escapeHtml(cam.resolution)}</span>
        <span>People: ${cam.people_count ?? 0}</span>
        <span>AI: ${cam.ai_fps} fps</span>
      `;
    }
  }
}

function renderAlerts() {
  const listEl = document.getElementById("alerts-list");
  const filterStatus = document.getElementById("alert-filter-status").value;
  const filtered = filterStatus
    ? state.alerts.filter((a) => a.status === filterStatus)
    : state.alerts;

  if (!filtered.length) {
    listEl.innerHTML = `<div style="color:var(--muted); font-size:0.86rem">No alerts matching filter.</div>`;
    return;
  }

  const canAct = state.user?.role === "admin" || state.user?.role === "operator";
  listEl.innerHTML = filtered
    .map((a) => {
      const snapSrc = a.snapshot_path ? `/api/alerts/${a.id}/snapshot` : "";
      const clipText =
        a.clip_status === "ready"
          ? "Watch Clip"
          : a.clip_status === "recording"
          ? "Recording clip..."
          : "No clip";
      return `
      <div class="alert-item sev-${escapeHtml(a.severity)}">
        <div class="alert-top">
          <div>
            <strong>#${a.id} · ${escapeHtml(a.rule_name)}</strong>
            <div style="font-size:0.78rem; color:var(--muted)">
              ${escapeHtml(a.camera_name)} · Track #${a.track_id} · Dwell ${Number(a.dwell_s).toFixed(1)}s
            </div>
          </div>
          <span class="pill ${statusPillClass(a.status)}">${escapeHtml(a.status)}</span>
        </div>
        <div class="alert-body">
          ${snapSrc ? `<img class="alert-thumb" src="${snapSrc}" data-open-alert="${a.id}" alt="Snapshot" />` : ""}
          <div class="alert-info">
            <div>Severity: <strong>${escapeHtml(a.severity.toUpperCase())}</strong></div>
            <div>Time: ${formatIST(a.triggered_at)}</div>
            ${a.ack_by ? `<div>Updated by ${escapeHtml(a.ack_by)}</div>` : ""}
          </div>
        </div>
        <div class="alert-actions">
          <button class="btn btn-sm btn-primary" data-open-alert="${a.id}">${clipText}</button>
          ${
            canAct && a.status === "new"
              ? `<button class="btn btn-sm" data-ack-alert="${a.id}">Acknowledge</button>`
              : ""
          }
          ${
            canAct && a.status !== "resolved"
              ? `<button class="btn btn-sm" data-res-alert="${a.id}">Resolve</button>`
              : ""
          }
        </div>
      </div>`;
    })
    .join("");

  listEl.querySelectorAll("[data-open-alert]").forEach((el) => {
    el.addEventListener("click", () => openAlertModal(Number(el.dataset.openAlert)));
  });
  listEl.querySelectorAll("[data-ack-alert]").forEach((el) => {
    el.addEventListener("click", () => patchAlertStatus(Number(el.dataset.ackAlert), "acknowledged"));
  });
  listEl.querySelectorAll("[data-res-alert]").forEach((el) => {
    el.addEventListener("click", () => patchAlertStatus(Number(el.dataset.resAlert), "resolved"));
  });
}

async function patchAlertStatus(alertId, newStatus, notes = undefined) {
  try {
    const updated = await api(`/api/alerts/${alertId}`, {
      method: "PATCH",
      body: JSON.stringify({ status: newStatus, notes }),
    });
    upsertAlert(updated);
    if (state.selectedAlertId === alertId) {
      openAlertModal(alertId);
    }
  } catch (err) {
    alert(err.message);
  }
}

function upsertAlert(alertObj) {
  const idx = state.alerts.findIndex((a) => a.id === alertObj.id);
  if (idx >= 0) {
    state.alerts[idx] = alertObj;
  } else {
    state.alerts.unshift(alertObj);
  }
  renderAlerts();
  refreshStatusSummary();
}

async function refreshStatusSummary() {
  try {
    const st = await api("/api/status");
    renderTopStatus(st);
  } catch {
    // ignore transient error
  }
}

function openAlertModal(alertId) {
  const a = state.alerts.find((x) => x.id === alertId);
  if (!a) return;
  state.selectedAlertId = alertId;
  document.getElementById("modal-title").textContent = `Alert #${a.id} — ${a.rule_name}`;
  document.getElementById("modal-meta").textContent =
    `${a.camera_name} | Track #${a.track_id} | Dwell ${Number(a.dwell_s).toFixed(1)}s | ` +
    `Severity: ${a.severity.toUpperCase()} | Status: ${a.status} | ${formatIST(a.triggered_at)}`;

  const snapEl = document.getElementById("modal-snapshot");
  snapEl.src = a.snapshot_path ? `/api/alerts/${a.id}/snapshot?t=${Date.now()}` : "";

  const videoEl = document.getElementById("modal-video");
  const clipStatusEl = document.getElementById("modal-clip-status");
  if (a.clip_status === "ready" && a.clip_path) {
    videoEl.src = `/api/alerts/${a.id}/clip`;
    videoEl.classList.remove("hidden");
    clipStatusEl.innerHTML = `Ready · <a href="/api/alerts/${a.id}/clip" download style="color:var(--accent)">Download clip</a>`;
  } else if (a.clip_status === "recording") {
    videoEl.removeAttribute("src");
    videoEl.classList.add("hidden");
    clipStatusEl.textContent = "Recording post-event evidence clip...";
  } else {
    videoEl.removeAttribute("src");
    videoEl.classList.add("hidden");
    clipStatusEl.textContent = "Evidence clip unavailable.";
  }

  document.getElementById("modal-notes").value = a.notes || "";
  document.getElementById("alert-modal").classList.remove("hidden");
}

function renderRulesTable() {
  const tbody = document.getElementById("rules-tbody");
  const activeCount = state.rules.filter((r) => r.enabled).length;
  document.getElementById("stat-rules").textContent = String(activeCount);

  if (!state.rules.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--muted)">No rules configured.</td></tr>`;
    return;
  }
  const isAdmin = state.user?.role === "admin";
  tbody.innerHTML = state.rules
    .map(
      (r) => `
    <tr>
      <td><strong>${escapeHtml(r.name)}</strong><div style="font-size:0.75rem;color:var(--muted)">${r.zone.length} pts</div></td>
      <td>${escapeHtml(r.camera_name)}</td>
      <td>${escapeHtml(r.start_time)}–${escapeHtml(r.end_time)}
        <div><span class="pill ${r.in_schedule ? "pill-ok" : ""}">${r.in_schedule ? "Active now" : "Outside window"}</span></div>
      </td>
      <td>${r.min_dwell_s}s</td>
      <td><span class="pill ${r.severity === "high" ? "pill-danger" : r.severity === "medium" ? "pill-warn" : "pill-info"}">${escapeHtml(r.severity)}</span></td>
      <td><span class="pill ${r.enabled ? "pill-ok" : ""}">${r.enabled ? "Enabled" : "Disabled"}</span></td>
      <td class="${isAdmin ? "" : "hidden"}">
        <div style="display:flex; gap:6px; flex-wrap:wrap">
          <button class="btn btn-sm" data-toggle-rule="${r.id}" data-enabled="${r.enabled ? "0" : "1"}">${r.enabled ? "Disable" : "Enable"}</button>
          <button class="btn btn-sm btn-danger" data-del-rule="${r.id}">Delete</button>
        </div>
      </td>
    </tr>`
    )
    .join("");

  tbody.querySelectorAll("[data-toggle-rule]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/rules/${btn.dataset.toggleRule}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: btn.dataset.enabled === "1" }),
      });
      await loadRules();
    });
  });

  tbody.querySelectorAll("[data-del-rule]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Delete this rule?")) return;
      await api(`/api/rules/${btn.dataset.delRule}`, { method: "DELETE" });
      await loadRules();
    });
  });
}

function renderCameraHealthTable() {
  const tbody = document.getElementById("cameras-tbody");
  if (!state.cameras.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--muted)">No cameras configured.</td></tr>`;
    return;
  }
  const isAdmin = state.user?.role === "admin";
  tbody.innerHTML = state.cameras
    .map(
      (c) => `
    <tr>
      <td><strong>${escapeHtml(c.name)}</strong><div style="font-size:0.75rem;color:var(--muted)">${escapeHtml(c.location || "")}</div></td>
      <td style="font-family:monospace; font-size:0.78rem">${escapeHtml(c.url_hint)}</td>
      <td><span class="pill ${statusPillClass(c.status)}">${escapeHtml(c.status)}</span></td>
      <td>${c.measured_fps} fps<div style="font-size:0.75rem;color:var(--muted)">${escapeHtml(c.resolution)}</div></td>
      <td>${c.ai_fps}</td>
      <td style="font-size:0.78rem; color:var(--muted)">
        Reconnects: ${c.reconnect_count}
        ${c.last_error ? `<div style="color:#fca5a5">${escapeHtml(c.last_error)}</div>` : ""}
        ${c.next_retry_time ? `<div>Retry: ${formatIST(c.next_retry_time)}</div>` : ""}
      </td>
      <td class="${isAdmin ? "" : "hidden"}">
        <div style="display:flex; gap:6px; flex-wrap:wrap">
          <button class="btn btn-sm" data-toggle-cam="${c.camera_id}" data-enabled="${c.enabled ? "0" : "1"}">${c.enabled ? "Disable" : "Enable"}</button>
          <button class="btn btn-sm btn-danger" data-del-cam="${c.camera_id}">Delete</button>
        </div>
      </td>
    </tr>`
    )
    .join("");

  tbody.querySelectorAll("[data-toggle-cam]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/cameras/${btn.dataset.toggleCam}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: btn.dataset.enabled === "1" }),
      });
      await refreshStatusSummary();
      renderCameraCardsInitial();
    });
  });

  tbody.querySelectorAll("[data-del-cam]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Delete this camera and its rules?")) return;
      await api(`/api/cameras/${btn.dataset.delCam}`, { method: "DELETE" });
      await Promise.all([refreshStatusSummary(), loadRules()]);
      renderCameraCardsInitial();
    });
  });
}

function populateRuleCameraSelect() {
  const sel = document.getElementById("rule-camera");
  const prev = sel.value;
  sel.innerHTML = state.cameras
    .map((c) => `<option value="${c.camera_id}">${escapeHtml(c.name)}</option>`)
    .join("");
  if (prev && state.cameras.some((c) => String(c.camera_id) === prev)) {
    sel.value = prev;
  }

  const issueSel = document.getElementById("issue-camera");
  if (issueSel) {
    const prevIss = issueSel.value;
    issueSel.innerHTML =
      `<option value="">-- None / General --</option>` +
      state.cameras.map((c) => `<option value="${c.camera_id}">${escapeHtml(c.name)}</option>`).join("");
    if (prevIss && state.cameras.some((c) => String(c.camera_id) === prevIss)) {
      issueSel.value = prevIss;
    }
  }
}

// --- Zone Polygon Canvas ---

function loadZoneSnapshot() {
  const camId = document.getElementById("rule-camera").value || state.cameras[0]?.camera_id;
  if (!camId) return;
  const img = new Image();
  img.onload = () => {
    state.zoneBgImage = img;
    drawZoneCanvas();
  };
  img.src = `/api/cameras/${camId}/snapshot?t=${Date.now()}`;
}

function drawZoneCanvas() {
  const canvas = document.getElementById("zone-canvas");
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, canvas.width, canvas.height);

  if (state.zoneBgImage) {
    ctx.drawImage(state.zoneBgImage, 0, 0, canvas.width, canvas.height);
  } else {
    ctx.fillStyle = "#0b0f17";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
  }

  const pts = state.zonePoints;
  document.getElementById("zone-point-count").textContent = `${pts.length} points`;

  if (pts.length > 0) {
    ctx.beginPath();
    pts.forEach(([nx, ny], i) => {
      const x = nx * canvas.width;
      const y = ny * canvas.height;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    if (pts.length >= 3) {
      ctx.closePath();
      ctx.fillStyle = "rgba(56, 189, 248, 0.25)";
      ctx.fill();
    }
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 2;
    ctx.stroke();

    pts.forEach(([nx, ny], idx) => {
      const x = nx * canvas.width;
      const y = ny * canvas.height;
      ctx.beginPath();
      ctx.arc(x, y, 5, 0, Math.PI * 2);
      ctx.fillStyle = idx === 0 ? "#22c55e" : "#f59e0b";
      ctx.fill();
    });
  }
}

function setupZoneEditor() {
  const canvas = document.getElementById("zone-canvas");
  canvas.addEventListener("click", (e) => {
    const rect = canvas.getBoundingClientRect();
    const nx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const ny = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    state.zonePoints.push([Number(nx.toFixed(4)), Number(ny.toFixed(4))]);
    drawZoneCanvas();
  });

  document.getElementById("undo-point-btn").addEventListener("click", () => {
    state.zonePoints.pop();
    drawZoneCanvas();
  });

  document.getElementById("clear-zone-btn").addEventListener("click", () => {
    state.zonePoints = [];
    drawZoneCanvas();
  });

  document.getElementById("refresh-snap-btn").addEventListener("click", loadZoneSnapshot);
  document.getElementById("rule-camera").addEventListener("change", loadZoneSnapshot);

  document.getElementById("rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("rule-form-err");
    errEl.classList.add("hidden");
    if (state.zonePoints.length < 3) {
      errEl.textContent = "Draw at least 3 polygon points on the snapshot first.";
      errEl.classList.remove("hidden");
      return;
    }
    try {
      await api("/api/rules", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("rule-name").value.trim(),
          camera_id: Number(document.getElementById("rule-camera").value),
          zone: state.zonePoints,
          start_time: document.getElementById("rule-start").value.trim(),
          end_time: document.getElementById("rule-end").value.trim(),
          min_dwell_s: Number(document.getElementById("rule-dwell").value),
          severity: document.getElementById("rule-severity").value,
          enabled: true,
        }),
      });
      document.getElementById("rule-name").value = "";
      state.zonePoints = [];
      drawZoneCanvas();
      await loadRules();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });
}

function setupCameraForm() {
  document.getElementById("camera-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("cam-form-err");
    errEl.classList.add("hidden");
    try {
      await api("/api/cameras", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("cam-name").value.trim(),
          location: document.getElementById("cam-location").value.trim(),
          url: document.getElementById("cam-url").value.trim(),
          ai_fps: Number(document.getElementById("cam-ai-fps").value),
          enabled: true,
        }),
      });
      e.target.reset();
      document.getElementById("cam-ai-fps").value = "5";
      await refreshStatusSummary();
      renderCameraCardsInitial();
      populateRuleCameraSelect();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });
}

function openReportIssueForm(cameraId, alertId) {
  switchToTab("issues");
  if (cameraId) {
    document.getElementById("issue-camera").value = String(cameraId);
  }
  document.getElementById("issue-alert-id").value = alertId ? String(alertId) : "";
  document.getElementById("issue-title").focus();
}

function renderIssues() {
  const listEl = document.getElementById("issues-list");
  const filterStatus = document.getElementById("issue-filter-status").value;
  const filtered = filterStatus
    ? state.issues.filter((i) => i.status === filterStatus)
    : state.issues;

  if (!filtered.length) {
    listEl.innerHTML = `<div style="color:var(--muted); font-size:0.86rem">No issues reported yet.</div>`;
    return;
  }

  const isAdmin = state.user?.role === "admin";
  listEl.innerHTML = filtered
    .map((iss) => {
      const snapSrc = iss.snapshot_path ? `/api/issues/${iss.id}/snapshot` : "";
      const statusLabel = iss.status === "in_progress" ? "in progress" : iss.status;
      return `
      <div class="alert-item sev-${escapeHtml(iss.severity)}">
        <div class="alert-top">
          <div>
            <strong>#${iss.id} · ${escapeHtml(iss.title)}</strong>
            <div style="font-size:0.78rem; color:var(--muted)">
              ${escapeHtml(iss.category.replaceAll("_", " "))}
              ${iss.camera_name ? ` · ${escapeHtml(iss.camera_name)}` : ""}
              ${iss.alert_id ? ` · Alert #${iss.alert_id}` : ""}
            </div>
          </div>
          <span class="pill ${statusPillClass(iss.status)}">${escapeHtml(statusLabel)}</span>
        </div>
        <div class="alert-body">
          ${
            snapSrc
              ? `<a href="${snapSrc}" target="_blank" rel="noopener"><img class="alert-thumb" src="${snapSrc}" alt="Issue snapshot" /></a>`
              : ""
          }
          <div class="alert-info">
            ${iss.description ? `<div style="color:var(--text); margin-bottom:4px">${escapeHtml(iss.description)}</div>` : ""}
            <div>Reported by <strong>${escapeHtml(iss.created_by)}</strong> (${escapeHtml(iss.created_role)}) · ${formatIST(iss.created_at)}</div>
            ${
              iss.status === "resolved"
                ? `<div style="color:#86efac; margin-top:3px">Resolved by <strong>${escapeHtml(iss.resolved_by)}</strong> at ${formatIST(iss.resolved_at)}${iss.resolution_notes ? ` — "${escapeHtml(iss.resolution_notes)}"` : ""}</div>`
                : iss.resolved_by
                ? `<div style="color:#fcd34d; margin-top:3px">In progress by <strong>${escapeHtml(iss.resolved_by)}</strong>${iss.resolution_notes ? ` — "${escapeHtml(iss.resolution_notes)}"` : ""}</div>`
                : ""
            }
          </div>
        </div>
        ${
          isAdmin && iss.status !== "resolved"
            ? `
        <div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center; margin-top:4px">
          <input id="issue-res-note-${iss.id}" placeholder="Admin resolution note (optional)..." style="flex:1; min-width:180px; margin:0; padding:6px 9px; font-size:0.8rem" value="${escapeHtml(iss.resolution_notes || "")}" />
          ${
            iss.status === "open"
              ? `<button class="btn btn-sm" data-progress-issue="${iss.id}">In Progress</button>`
              : ""
          }
          <button class="btn btn-sm btn-primary" data-resolve-issue="${iss.id}">Resolve Issue</button>
        </div>`
            : isAdmin && iss.status === "resolved"
            ? `
        <div class="alert-actions">
          <button class="btn btn-sm" data-reopen-issue="${iss.id}">Reopen</button>
        </div>`
            : ""
        }
      </div>`;
    })
    .join("");

  listEl.querySelectorAll("[data-progress-issue]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = Number(btn.dataset.progressIssue);
      const notes = document.getElementById(`issue-res-note-${id}`)?.value || "";
      patchIssueStatus(id, "in_progress", notes);
    });
  });

  listEl.querySelectorAll("[data-resolve-issue]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = Number(btn.dataset.resolveIssue);
      const notes = document.getElementById(`issue-res-note-${id}`)?.value || "";
      patchIssueStatus(id, "resolved", notes);
    });
  });

  listEl.querySelectorAll("[data-reopen-issue]").forEach((btn) => {
    btn.addEventListener("click", () => {
      patchIssueStatus(Number(btn.dataset.reopenIssue), "open", "");
    });
  });
}

function upsertIssue(issueObj) {
  const idx = state.issues.findIndex((i) => i.id === issueObj.id);
  if (idx >= 0) {
    state.issues[idx] = issueObj;
  } else {
    state.issues.unshift(issueObj);
  }
  renderIssues();
  refreshStatusSummary();
}

async function patchIssueStatus(issueId, newStatus, resolutionNotes) {
  try {
    const updated = await api(`/api/issues/${issueId}`, {
      method: "PATCH",
      body: JSON.stringify({ status: newStatus, resolution_notes: resolutionNotes }),
    });
    upsertIssue(updated);
  } catch (err) {
    alert(err.message);
  }
}

function setupIssueForm() {
  document.getElementById("issue-filter-status").addEventListener("change", renderIssues);
  document.getElementById("issue-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("issue-form-err");
    const okEl = document.getElementById("issue-form-ok");
    errEl.classList.add("hidden");
    okEl.classList.add("hidden");

    const camVal = document.getElementById("issue-camera").value;
    const alertVal = document.getElementById("issue-alert-id").value;
    try {
      const created = await api("/api/issues", {
        method: "POST",
        body: JSON.stringify({
          title: document.getElementById("issue-title").value.trim(),
          category: document.getElementById("issue-category").value,
          severity: document.getElementById("issue-severity").value,
          camera_id: camVal ? Number(camVal) : null,
          alert_id: alertVal ? Number(alertVal) : null,
          description: document.getElementById("issue-desc").value.trim(),
          attach_snapshot: document.getElementById("issue-attach-snap").checked,
        }),
      });
      upsertIssue(created);
      e.target.reset();
      document.getElementById("issue-attach-snap").checked = true;
      okEl.textContent = `Issue #${created.id} submitted (${created.status}).`;
      okEl.classList.remove("hidden");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });
}

function connectWebSocket() {
  const wsPill = document.getElementById("ws-status");
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${window.location.host}/ws`);
  state.ws = ws;

  ws.onopen = () => {
    wsPill.className = "pill pill-ok";
    wsPill.textContent = "WS: Live";
  };

  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.event === "health") {
        renderTopStatus(msg.data);
      } else if (msg.event === "alert" || msg.event === "alert_updated") {
        upsertAlert(msg.data);
        if (state.selectedAlertId === msg.data.id) {
          openAlertModal(msg.data.id);
        }
      } else if (msg.event === "issue" || msg.event === "issue_updated") {
        upsertIssue(msg.data);
      }
    } catch {
      // ignore malformed message
    }
  };

  ws.onclose = (ev) => {
    if (ev.code === 4401) {
      window.location.href = "/login";
      return;
    }
    wsPill.className = "pill pill-warn";
    wsPill.textContent = "WS: Reconnecting";
    setTimeout(connectWebSocket, 2500);
  };
}

async function loadRules() {
  state.rules = await api("/api/rules");
  renderRulesTable();
}

async function loadAlerts() {
  state.alerts = await api("/api/alerts?limit=100");
  renderAlerts();
}

async function loadIssues() {
  state.issues = await api("/api/issues?limit=200");
  renderIssues();
}

async function init() {
  try {
    state.user = await api("/api/auth/me");
  } catch {
    return;
  }

  document.getElementById("user-pill").textContent = `${state.user.username} (${state.user.role})`;
  applyRoleVisibility();
  setupTabs();
  setupIssueForm();
  setupZoneEditor();
  setupCameraForm();

  document.getElementById("logout-btn").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    window.location.href = "/login";
  });

  document.getElementById("overlay-toggle").addEventListener("change", (e) => {
    state.overlay = e.target.checked;
    renderCameraCardsInitial();
  });

  document.getElementById("alert-filter-status").addEventListener("change", renderAlerts);

  document.getElementById("modal-close-btn").addEventListener("click", () => {
    state.selectedAlertId = null;
    const v = document.getElementById("modal-video");
    v.pause();
    document.getElementById("alert-modal").classList.add("hidden");
  });

  document.getElementById("modal-ack-btn").addEventListener("click", () => {
    if (state.selectedAlertId) {
      patchAlertStatus(
        state.selectedAlertId,
        "acknowledged",
        document.getElementById("modal-notes").value
      );
    }
  });

  document.getElementById("modal-res-btn").addEventListener("click", () => {
    if (state.selectedAlertId) {
      patchAlertStatus(
        state.selectedAlertId,
        "resolved",
        document.getElementById("modal-notes").value
      );
    }
  });

  document.getElementById("modal-flag-issue-btn").addEventListener("click", () => {
    const a = state.alerts.find((x) => x.id === state.selectedAlertId);
    document.getElementById("modal-video").pause();
    document.getElementById("alert-modal").classList.add("hidden");
    state.selectedAlertId = null;
    if (a) {
      openReportIssueForm(a.camera_id, a.id);
      document.getElementById("issue-title").value = `Issue on Alert #${a.id}: ${a.rule_name}`;
    } else {
      openReportIssueForm(null, null);
    }
  });

  const status = await api("/api/status");
  renderTopStatus(status);
  renderCameraCardsInitial();
  populateRuleCameraSelect();
  await Promise.all([loadRules(), loadAlerts(), loadIssues()]);
  connectWebSocket();
}

init();
