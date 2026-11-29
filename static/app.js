"use strict";

const byId = id => document.getElementById(id);
const clock = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"
});
const timestamp = value => clock.format(new Date(value));
const dayClock = value => new Date(value).toLocaleString();
const scenarios = Array.from(document.querySelectorAll("[data-scenario]"));
const metricButtons = Array.from(document.querySelectorAll("[data-metric]"));
const form = byId("twin-form");
const incidentFilter = byId("incident-filter");
const chartHold = byId("chart-hold");
let metric = "temperature";
let snapshot = null;
let heldChart = null;
let gatewayOnline = false;
let changingScenario = false;
let lastVersion = null;
let editingLimits = false;
let saving = false;
let refreshToken = 0;
let incidentFingerprint = "";
let latestTableId = -1;

function showFeedback(id, message, failed = false) {
  const element = byId(id);
  if (element.textContent !== message) element.textContent = message;
  element.hidden = !message;
  element.classList.toggle("error", failed);
}

async function requestJSON(path, body) {
  const controller = new AbortController();
  const options = {cache: "no-store", signal: controller.signal};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(body);
  }
  const timer = window.setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch(path, options);
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      throw new Error(problem.error || "Request failed (" + response.status + ").");
    }
    return await response.json();
  } catch (error) {
    if (controller.signal.aborted) throw new Error("The gateway did not respond in time.");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function addText(parent, tag, value, className) {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  parent.appendChild(element);
  return element;
}

function renderIncidents(alerts) {
  const filter = incidentFilter.value;
  const visible = filter === "all" ? alerts : alerts.filter(item => item.status === filter);
  const fingerprint = filter + JSON.stringify(visible);
  if (fingerprint === incidentFingerprint) return;
  incidentFingerprint = fingerprint;
  const list = byId("incidents");
  list.replaceChildren();
  if (!visible.length) {
    const empty = {all: "No incidents recorded yet.", open: "No open incidents.", resolved: "No resolved incidents yet."};
    addText(list, "p", empty[filter], "empty");
    return;
  }
  const names = {heat: "High temperature", humidity: "High humidity", offline: "Device offline"};
  for (const incident of visible) {
    const row = document.createElement("article");
    row.className = "incident";
    const head = document.createElement("header");
    addText(head, "h3", names[incident.kind] || incident.kind);
    const open = incident.status === "open";
    addText(head, "span", open ? "Open" : "Resolved", "incident-flag" + (open ? " open" : ""));
    row.appendChild(head);
    const info = "Opened " + dayClock(incident.opened_at) +
      (incident.closed_at ? " · Resolved " + dayClock(incident.closed_at) : "");
    addText(row, "p", info, "incident-meta");
    if (incident.message) addText(row, "p", incident.message, "incident-meta");
    list.appendChild(row);
  }
}

function renderTable(state) {
  const latestId = state.latest ? state.latest.id : 0;
  if (latestId === latestTableId) return;
  latestTableId = latestId;
  const body = byId("recent-body");
  body.replaceChildren();
  for (const sample of state.history.slice(-10).reverse()) {
    const row = document.createElement("tr");
    for (const value of [sample.id, dayClock(sample.timestamp), sample.temperature.toFixed(1), sample.humidity.toFixed(1)]) {
      addText(row, "td", value);
    }
    body.appendChild(row);
  }
}

function renderTwin(twin) {
  const desired = twin.desired;
  const reported = twin.reported;
  const synced = reported && reported.version === desired.version;
  byId("twin-state").textContent = synced ? "In sync" : "Awaiting device";
  byId("twin-state").classList.toggle("warn", !synced);
  if (!editingLimits && desired.version !== lastVersion) {
    byId("temperature-field").value = desired.temperature_limit;
    byId("humidity-field").value = desired.humidity_limit;
    lastVersion = desired.version;
  }
  const describe = config => config.temperature_limit + " °C / " + config.humidity_limit + "% RH · v" + config.version;
  byId("twin-desired").textContent = describe(desired);
  byId("twin-reported").textContent = reported ? describe(reported) : "Awaiting first report";
}

function sampleAge(when) {
  const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(when)) / 1000));
  if (seconds < 1) return "just now";
  if (seconds < 60) return seconds + " s ago";
  if (seconds < 3600) return Math.floor(seconds / 60) + " min ago";
  return dayClock(when);
}

function renderReadings() {
  const latest = snapshot?.latest;
  const limits = snapshot?.twin.reported;
  const online = gatewayOnline && snapshot.device.online;
  const openKinds = new Set(snapshot?.alerts.filter(item => item.status === "open").map(item => item.kind));
  const offline = gatewayOnline && !online && (latest || openKinds.has("offline"));
  let link = "Waiting";
  if (!gatewayOnline) link = "Unknown";
  else if (online) link = "Online";
  else if (offline) link = "Offline";
  byId("link-state").textContent = link;
  byId("link-card").dataset.state = link === "Online" ? "online" : "stale";
  byId("last-seen").textContent = latest ? "Last sample " + sampleAge(latest.timestamp) : "Waiting for a sample";
  if (latest) byId("last-seen").title = dayClock(latest.timestamp);

  for (const field of ["temperature", "humidity"]) {
    const kind = field === "temperature" ? "heat" : "humidity";
    const unit = field === "temperature" ? " °C" : "% RH";
    const high = online && openKinds.has(kind);
    const stale = Boolean(latest && !online);
    byId("current-" + field).textContent = latest ? latest[field].toFixed(1) : "—";
    byId(field + "-card").dataset.state = stale ? "stale" : high ? "high" : "normal";
    byId(field + "-status").textContent = stale ? "Last known" : high ? "Alert open" : latest ? "Normal" : "Waiting";
    byId(field + "-limit").textContent = limits ? "Limit " + limits[field + "_limit"] + unit : "Awaiting limits";
  }
}

function updateControls() {
  for (const button of scenarios) button.disabled = !gatewayOnline || changingScenario;
  form.querySelector('[type="submit"]').disabled = !gatewayOnline || saving;
  for (const field of form.querySelectorAll("input")) field.readOnly = saving;
  chartHold.disabled = !snapshot?.latest;
}

function render(state) {
  snapshot = state;
  byId("device-id").textContent = state.device.id;
  renderReadings();
  byId("open-count").textContent = state.stats.open_alerts + " open";
  byId("open-count").classList.toggle("warn", state.stats.open_alerts > 0);
  byId("sample-count").textContent = state.stats.samples.toLocaleString() + " stored";
  for (const button of scenarios) {
    button.setAttribute("aria-pressed", String(button.dataset.scenario === state.scenario));
  }
  renderTwin(state.twin);
  renderIncidents(state.alerts);
  renderTable(state);
  if (!heldChart) drawPlot();
}

async function refresh() {
  const token = ++refreshToken;
  let state;
  try {
    state = await requestJSON("/api/state");
  } catch {
    if (token !== refreshToken) return;
    gatewayOnline = false;
    renderReadings();
    byId("twin-state").textContent = snapshot ? "Last known" : "Unknown";
    byId("twin-state").classList.add("warn");
    showFeedback("server-status", "Gateway unavailable. Retrying the local connection…", true);
    updateControls();
    return;
  }
  if (token !== refreshToken) return;
  gatewayOnline = true;
  render(state);
  showFeedback("server-status", "");
  updateControls();
}

incidentFilter.addEventListener("change", () => {
  if (snapshot) renderIncidents(snapshot.alerts);
});

for (const button of scenarios) {
  button.addEventListener("click", async () => {
    if (button.getAttribute("aria-pressed") === "true") return;
    changingScenario = true;
    updateControls();
    showFeedback("scenario-feedback", "");
    try {
      await requestJSON("/api/scenario", {scenario: button.dataset.scenario});
      await refresh();
    } catch (error) {
      showFeedback("scenario-feedback", error.message, true);
    } finally {
      changingScenario = false;
      updateControls();
    }
  });
}
form.addEventListener("input", () => {
  editingLimits = true;
  showFeedback("twin-feedback", "");
});
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (saving || !gatewayOnline || !form.reportValidity()) return;
  saving = true;
  updateControls();
  try {
    await requestJSON("/api/twin", {
      temperature_limit: byId("temperature-field").valueAsNumber,
      humidity_limit: byId("humidity-field").valueAsNumber
    });
    editingLimits = false;
    lastVersion = null;
    showFeedback("twin-feedback", "Desired limits saved.");
    await refresh();
  } catch (error) {
    showFeedback("twin-feedback", error.message, true);
  } finally {
    saving = false;
    updateControls();
  }
});

chartHold.addEventListener("click", () => {
  heldChart = heldChart ? null : snapshot;
  chartHold.textContent = heldChart ? "Resume chart" : "Pause chart";
  drawPlot();
});

for (const button of metricButtons) {
  button.addEventListener("click", () => {
    metric = button.dataset.metric;
    for (const option of metricButtons) option.setAttribute("aria-pressed", String(option === button));
    drawPlot();
  });
}

function axisStep(span) {
  const tentative = Math.max(span / 4, 0.01);
  const size = 10 ** Math.floor(Math.log10(tentative));
  const ratio = tentative / size;
  return (ratio < 1.55 ? 1 : ratio < 3.5 ? 2 : ratio < 7.5 ? 5 : 10) * size;
}

function drawPlot() {
  const canvas = byId("chart");
  const context = canvas.getContext("2d");
  const bounds = canvas.getBoundingClientRect();
  if (!context || !bounds.width || !bounds.height) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 3);
  const width = bounds.width;
  const height = bounds.height;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
  const isTemp = metric === "temperature";
  byId("plot-label").textContent = isTemp ? "Temperature (°C)" : "Relative humidity (%)";
  const chartState = heldChart || snapshot;
  const samples = chartState ? chartState.history : [];
  byId("window-info").textContent = heldChart ? "Paused at " + timestamp(heldChart.latest.timestamp) :
    samples.length + (samples.length === 1 ? " recent sample" : " recent samples");
  if (chartState) byId("sample-rate").textContent = "Local time · " + chartState.interval_seconds + " s interval";
  byId("chart-empty").hidden = samples.length > 0;
  if (!samples.length) return;
  const limit = (chartState.twin.reported || chartState.twin.desired)[metric + "_limit"];
  const values = samples.map(sample => sample[metric]).concat(limit);
  const margin = isTemp ? 1 : 2;
  const low = Math.min(...values) - margin;
  const high = Math.max(...values) + margin;
  const increment = axisStep(high - low);
  const min = Math.floor(low / increment) * increment;
  const max = Math.ceil(high / increment) * increment;
  const left = 30, right = width - 9, top = 9, bottom = height - 23;
  const y = value => bottom - (value - min) * (bottom - top) / (max - min);
  const times = samples.map(sample => new Date(sample.timestamp).getTime());
  const start = times[0];
  const end = samples.length === 1 ? start + 1000 : Math.max(start + 1, times[times.length - 1]);
  const x = time => left + (time - start) * (right - left) / (end - start);
  context.font = '10px "Segoe UI", Arial, sans-serif';
  context.textAlign = "right";
  context.fillStyle = "#c0d1dc";
  for (let n = min; n <= max + increment * 0.01; n += increment) {
    const row = y(n);
    context.fillText(String(Math.round(n * 10) / 10), left - 7, row + 3);
    context.beginPath();
    context.strokeStyle = "#364c61";
    context.lineWidth = 1;
    context.moveTo(left, row);
    context.lineTo(right, row);
    context.stroke();
  }
  context.strokeStyle = "#e8ac83";
  context.setLineDash([5, 5]);
  context.beginPath();
  context.moveTo(left, y(limit));
  context.lineTo(right, y(limit));
  context.stroke();
  context.setLineDash([]);
  const color = "#99e8c7";
  context.lineCap = "round";
  context.lineJoin = "round";
  context.lineWidth = 2.5;
  context.strokeStyle = color;
  context.beginPath();
  samples.forEach((sample, index) => {
    const time = times[index];
    if (!index || time - times[index - 1] >= chartState.stale_seconds * 1000) {
      context.moveTo(x(time), y(sample[metric]));
    } else {
      context.lineTo(x(time), y(sample[metric]));
    }
  });
  context.stroke();
  context.fillStyle = color;
  samples.forEach((sample, index) => {
    if (samples.length <= 18 || index === samples.length - 1 ||
        (index > 0 && times[index] - times[index - 1] >= chartState.stale_seconds * 1000)) {
      context.beginPath();
      context.arc(x(times[index]), y(sample[metric]), index === samples.length - 1 ? 3.5 : 2, 0, 2 * Math.PI);
      context.fill();
    }
  });
  const labels = Math.min(width < 430 ? 3 : 4, Math.max(1, Math.floor((end - start) / 1000) + 1), samples.length);
  context.fillStyle = "#b9cbd5";
  for (let index = 0; index < labels; index++) {
    const time = labels === 1 ? start : start + (end - start) * index / (labels - 1);
    context.textAlign = index === 0 ? "left" : (index === labels - 1 ? "right" : "center");
    context.fillText(timestamp(time), x(time), height - 4);
  }
  canvas.setAttribute("aria-label", byId("plot-label").textContent + " over local time, " +
    samples.length + " samples. The dashed line marks the alert limit, " + limit + ".");
}

if ("ResizeObserver" in window) {
  new ResizeObserver(drawPlot).observe(byId("chart").parentElement);
} else {
  window.addEventListener("resize", drawPlot);
}
async function poll() {
  await refresh();
  window.setTimeout(poll, 1100);
}
updateControls();
poll();
