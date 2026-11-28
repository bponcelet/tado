"use strict";

const RANGES = [["24h", "24 h"], ["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"], ["365d", "1 year"]];
const TIME_UNITS = { "24h": "hour", "7d": "day", "30d": "week", "90d": "week", "365d": "month" };
const HEAT_EDGES =[40, 45, 50, 55, 60, 65, 70, 75]; // 9 bins -> --seq-1 .. --seq-9
const STATUS_REFRESH_MS = 60_000;
const PENDING_REFRESH_MS = 3_000;
const DASHBOARD_REFRESH_MS = 5 * 60_000;

// Static icon markup (never built from data).
const ICONS = {
  check: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2 6.5l2.5 2.5L10 3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  up: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1.5L11 10.5H1z" fill="currentColor"/></svg>',
  alert: '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="5.5" fill="currentColor"/><path d="M6 3v3.5" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/><circle cx="6" cy="8.7" r="0.9" fill="#fff"/></svg>',
  down: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M6 10.5L11 1.5H1z" fill="currentColor"/></svg>',
  none: '<svg viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.5" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>',
};
const STATUS = {
  ok: { level: "good", label: "OK", icon: ICONS.check },
  elevated: { level: "warning", label: "Elevated", icon: ICONS.up },
  high: { level: "critical", label: "Too humid", icon: ICONS.alert },
  dry: { level: "serious", label: "Too dry", icon: ICONS.down },
  unknown: { level: "", label: "No data", icon: ICONS.none },
};

const $ = (sel) => document.querySelector(sel);

// ----- preferences (per browser, optional) ----------------------------------

function loadPref(key, fallback) {
  try {
    const raw = localStorage.getItem(`tado-monitor:${key}`);
    return raw == null ? fallback : JSON.parse(raw);
  } catch {
    return fallback;
  }
}

function savePref(key, value) {
  try {
    localStorage.setItem(`tado-monitor:${key}`, JSON.stringify(value));
  } catch {
    /* storage unavailable: preferences just aren't remembered */
  }
}

const state = {
  range: loadPref("range", "7d"),
  hidden: new Set(loadPref("hidden", [])),
  status: null,
  data: null,
  charts: {},
  statusTimer: null,
  lastAuthState: null,
};

// ----- helpers ---------------------------------------------------------------

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function seriesStyle(index) {
  return { color: css(`--series-${(index % 8) + 1}`), dashed: index >= 8 };
}

function el(tag, attrs = {}, text) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else node.setAttribute(key, value);
  }
  if (text != null) node.textContent = text;
  return node;
}

function lineKey(style) {
  const key = el("span", { class: style.dashed ? "key dashed" : "key" });
  key.style.borderTopColor = style.color;
  return key;
}

function badge(statusKey) {
  const status = STATUS[statusKey] || STATUS.unknown;
  const node = el("span", { class: `badge ${status.level}` });
  node.innerHTML = status.icon; // static markup only
  node.append(document.createTextNode(status.label));
  return node;
}

const fmtHum = (v) => (v == null ? "—" : `${Math.round(v)}%`);
const fmtTemp = (v) => (v == null ? "—" : `${v.toFixed(1)} °C`);
const fmtShare = (v) => (v == null ? "—" : `${Math.round(v * 100)}%`);

function fmtDuration(seconds) {
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

function alertBadge(level, icon, text) {
  const node = el("span", { class: `badge ${level}` });
  node.innerHTML = icon; // static markup only
  node.append(document.createTextNode(text));
  return node;
}

function isOfflineAt(room, x) {
  return room.offline.some(([start, end]) => x >= start && x < end);
}

function relTime(ms) {
  if (!ms) return "never";
  const minutes = Math.round((Date.now() - ms) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return new Date(ms).toLocaleDateString();
}

function fmtInstant(ms, withTime) {
  const opts = withTime
    ? { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }
    : { weekday: "short", day: "numeric", month: "short", year: "numeric" };
  return new Intl.DateTimeFormat(undefined, opts).format(new Date(ms));
}

function fmtPeriod(ms, granularity, short) {
  const date = new Date(ms);
  if (granularity === "hour") {
    return new Intl.DateTimeFormat(undefined, short ? { hour: "2-digit", minute: "2-digit" } : { weekday: "short", hour: "2-digit", minute: "2-digit" }).format(date);
  }
  if (granularity === "week") {
    const label = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" }).format(date);
    return short ? label : `Week of ${label}`;
  }
  return new Intl.DateTimeFormat(undefined, short ? { day: "numeric", month: "short" } : { weekday: "short", day: "numeric", month: "short" }).format(date);
}

async function fetchJSON(url, options) {
  const resp = await fetch(url, options);
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
  return body;
}

function visibleRooms() {
  if (!state.data) return [];
  return state.data.rooms
    .map((room, index) => ({ room, index, style: seriesStyle(index) }))
    .filter(({ room }) => !state.hidden.has(room.id));
}

// ----- tooltip ---------------------------------------------------------------

function showTooltip(x, y, build) {
  const tip = $("#tooltip");
  tip.replaceChildren();
  build(tip);
  tip.hidden = false;
  const { width, height } = tip.getBoundingClientRect();
  let left = x + 14;
  if (left + width > window.innerWidth - 8) left = x - width - 14;
  const top = Math.min(Math.max(8, y - height / 2), window.innerHeight - height - 8);
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${top}px`;
}

function hideTooltip() {
  $("#tooltip").hidden = true;
}

// ----- status & login --------------------------------------------------------

async function refreshStatus() {
  clearTimeout(state.statusTimer);
  try {
    state.status = await fetchJSON("/api/status");
    renderStatus();
    const authState = state.status.auth.state;
    if (state.lastAuthState === "pending" && authState === "authenticated") {
      // First data lands a few seconds after login.
      setTimeout(refreshDashboard, 5_000);
      setTimeout(refreshDashboard, 20_000);
    }
    state.lastAuthState = authState;
  } catch (err) {
    $("#sync-status").textContent = `Monitor unreachable: ${err.message}`;
  }
  const delay = state.status?.auth.state === "pending" ? PENDING_REFRESH_MS : STATUS_REFRESH_MS;
  state.statusTimer = setTimeout(refreshStatus, delay);
}

function renderStatus() {
  const s = state.status;
  const demo = s.auth.state === "demo";
  $("#home-name").textContent = s.home ? s.home.name : "";

  const panel = $("#login-panel");
  panel.hidden = s.auth.state === "authenticated";
  $("#login-demo").hidden = !demo;
  $("#login-idle").hidden = s.auth.state !== "unauthenticated";
  $("#login-pending").hidden = s.auth.state !== "pending";
  if (s.auth.state === "pending") {
    $("#login-link").href = s.auth.verification_url;
    $("#login-code").textContent = s.auth.user_code;
  }

  const lines = [];
  if (demo) lines.push("Demo data (not connected to tado°)");
  else if (s.auth.state === "authenticated") {
    lines.push(`Last reading ${relTime(s.collector.last_live_at)} · every ${s.poll_interval_minutes} min`);
    if (s.quota.remaining != null) lines.push(`${s.quota.remaining} of ${s.quota.limit} API requests left today`);
    if (s.history.enabled && s.history.done < s.history.total) {
      lines.push(`Loading history: ${s.history.done} / ${s.history.total} room-days`);
    }
  }
  const box = $("#sync-status");
  box.replaceChildren(...lines.map((line) => el("div", {}, line)));
  if (s.collector.blocked_until) {
    box.append(el("div", { class: "warn" }, `Paused by the tado° rate limit until ${new Date(s.collector.blocked_until).toLocaleTimeString()}`));
  } else if (s.collector.last_error) {
    box.append(el("div", { class: "warn" }, `Last error: ${s.collector.last_error}`));
  }

  const t = s.thresholds;
  $("#hum-elevated-label").textContent = `${t.elevated}%`;
  $("#hum-high-label").textContent = `${t.high}%`;
  $("#th-elevated").textContent = `Time ≥ ${t.elevated}%`;
  $("#th-high").textContent = `Time ≥ ${t.high}%`;
}

async function startLogin() {
  const error = $("#login-error");
  error.hidden = true;
  $("#login-button").disabled = true;
  try {
    const auth = await fetchJSON("/api/auth/start", { method: "POST" });
    if (auth.verification_url) window.open(auth.verification_url, "_blank", "noopener");
    await refreshStatus();
  } catch (err) {
    error.textContent = `Could not start login: ${err.message}`;
    error.hidden = false;
  } finally {
    $("#login-button").disabled = false;
  }
}

// ----- dashboard data --------------------------------------------------------

async function refreshDashboard() {
  const content = $("#content");
  content.classList.add("loading");
  try {
    state.data = await fetchJSON(`/api/dashboard?range=${encodeURIComponent(state.range)}`);
    renderAll();
  } catch (err) {
    $("#sync-status").append(el("div", { class: "warn" }, `Could not load data: ${err.message}`));
  } finally {
    content.classList.remove("loading");
  }
}

function renderAll() {
  if (!state.data) return;
  renderRangePicker();
  renderChips();
  renderCards();
  renderLineChart("humidity");
  renderLineChart("temperature");
  renderHeatmap();
  renderTable();
  $("#export-link").href = `/api/export.csv?range=${encodeURIComponent(state.range)}`;
}

function renderRangePicker() {
  const picker = $("#range-picker");
  picker.replaceChildren(
    ...RANGES.map(([key, label]) => {
      const button = el("button", { type: "button", role: "radio", "aria-checked": String(key === state.range) }, label);
      button.addEventListener("click", () => {
        if (state.range === key) return;
        state.range = key;
        savePref("range", key);
        renderRangePicker();
        refreshDashboard();
      });
      return button;
    }),
  );
}

function renderChips() {
  const chips = $("#room-chips");
  chips.replaceChildren(
    ...state.data.rooms.map((room, index) => {
      const button = el("button", { type: "button", class: "chip", "aria-pressed": String(!state.hidden.has(room.id)) });
      button.append(lineKey(seriesStyle(index)), el("span", {}, room.name));
      button.addEventListener("click", () => {
        if (state.hidden.has(room.id)) state.hidden.delete(room.id);
        else state.hidden.add(room.id);
        savePref("hidden", [...state.hidden]);
        renderAll();
      });
      return button;
    }),
  );
}

function renderCards() {
  const cards = $("#room-cards");
  if (!state.data.rooms.length) {
    cards.replaceChildren(el("p", { class: "muted" }, "No rooms yet. Readings appear after the first poll."));
    return;
  }
  const t = state.status?.thresholds;
  cards.replaceChildren(
    ...visibleRooms().map(({ room, style }) => {
      const c = room.current;
      const card = el("article", { class: "card" });
      const name = el("div", { class: "card-name" });
      name.append(lineKey(style), el("span", { title: room.name }, room.name));
      const head = el("div", { class: "card-head" });
      head.append(name, badge(c.status));

      const hum = el("div", { class: "card-hum" }, c.humidity == null ? "—" : String(Math.round(c.humidity)));
      if (c.humidity != null) hum.append(el("small", {}, "% RH"));

      const meta = el("div", { class: "card-meta" });
      meta.append(el("span", {}, fmtTemp(c.temperature)));
      if (c.dew_point != null) meta.append(el("span", { title: "Surfaces colder than this get condensation" }, `Dew point ${c.dew_point.toFixed(1)} °C`));

      const alerts = el("div", { class: "card-alerts" });
      if (room.health.online === false) {
        alerts.append(alertBadge("critical", ICONS.alert, "Thermostat offline"));
      }
      if (room.health.battery_low) {
        alerts.append(alertBadge("warning", ICONS.up, "Battery low"));
      }

      const foot = el("div", { class: "card-foot" });
      if (room.stats.share_elevated != null && t) {
        foot.append(el("div", {}, `≥ ${t.elevated}% during ${fmtShare(room.stats.share_elevated)} of the period`));
      }
      if (room.stats.offline_count) {
        foot.append(el("div", {}, `Offline ${room.stats.offline_count}× this period (${fmtDuration(room.stats.offline_seconds)})`));
      }
      const lastReading = c.humidity_at || c.temperature_at;
      foot.append(el("div", {}, room.health.online === false ? `Last reading ${relTime(lastReading)}` : `Updated ${relTime(lastReading)}`));

      card.append(head, hum, meta);
      if (alerts.childElementCount) card.append(alerts);
      card.append(foot);
      return card;
    }),
  );
}

// ----- line charts -----------------------------------------------------------

const crosshairPlugin = {
  id: "crosshair",
  afterDatasetsDraw(chart) {
    const active = chart.tooltip?.getActiveElements?.() || [];
    if (!active.length) return;
    const x = active[0].element.x;
    const { ctx, chartArea } = chart;
    ctx.save();
    ctx.strokeStyle = css("--text-muted");
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, chartArea.top);
    ctx.lineTo(x, chartArea.bottom);
    ctx.stroke();
    ctx.restore();
  },
};

const thresholdPlugin = {
  id: "thresholds",
  afterDatasetsDraw(chart, _args, opts) {
    if (!opts?.lines?.length) return;
    const { ctx, chartArea, scales } = chart;
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.lineWidth = 1;
    ctx.font = "11px system-ui, -apple-system, 'Segoe UI', sans-serif";
    ctx.textBaseline = "bottom";
    for (const line of opts.lines) {
      const y = scales.y.getPixelForValue(line.value);
      if (y < chartArea.top || y > chartArea.bottom) continue;
      ctx.strokeStyle = css("--text-muted");
      ctx.beginPath();
      ctx.moveTo(chartArea.left, y);
      ctx.lineTo(chartArea.right, y);
      ctx.stroke();
      // Label on a surface-colored plate so data lines don't run through it.
      const width = ctx.measureText(line.label).width;
      ctx.fillStyle = css("--surface");
      ctx.fillRect(chartArea.left + 2, y - 16, width + 8, 14);
      ctx.fillStyle = css("--text-secondary");
      ctx.fillText(line.label, chartArea.left + 6, y - 3);
    }
    ctx.restore();
  },
};

// Shaded bands where a visible room's thermostat was disconnected.
const offlineBandPlugin = {
  id: "offlineBands",
  beforeDatasetsDraw(chart, _args, opts) {
    if (!opts?.intervals?.length) return;
    const { ctx, chartArea, scales } = chart;
    ctx.save();
    ctx.fillStyle = css("--offline-band");
    for (const [start, end] of opts.intervals) {
      const x0 = Math.max(chartArea.left, scales.x.getPixelForValue(start));
      const x1 = Math.min(chartArea.right, scales.x.getPixelForValue(end));
      if (x1 > x0) ctx.fillRect(x0, chartArea.top, Math.max(1, x1 - x0), chartArea.bottom - chartArea.top);
    }
    ctx.restore();
  },
};

// Direct labels at the end of each line when there are few enough to stay legible.
const endLabelPlugin = {
  id: "endLabels",
  afterDatasetsDraw(chart, _args, opts) {
    if (!opts?.enabled) return;
    const { ctx, chartArea } = chart;
    const labels = [];
    chart.data.datasets.forEach((dataset, i) => {
      const meta = chart.getDatasetMeta(i);
      for (let j = dataset.data.length - 1; j >= 0; j--) {
        if (dataset.data[j].y != null) {
          labels.push({ y: meta.data[j].y, text: dataset.label });
          break;
        }
      }
    });
    labels.sort((a, b) => a.y - b.y);
    for (let k = 1; k < labels.length; k++) {
      if (labels[k].y - labels[k - 1].y < 14) labels[k].y = labels[k - 1].y + 14;
    }
    ctx.save();
    ctx.font = "12px system-ui, -apple-system, 'Segoe UI', sans-serif";
    ctx.fillStyle = css("--text-secondary");
    ctx.textBaseline = "middle";
    for (const label of labels) ctx.fillText(label.text, chartArea.right + 8, label.y);
    ctx.restore();
  },
};

function measureText(text) {
  const ctx = (measureText.canvas ||= document.createElement("canvas")).getContext("2d");
  ctx.font = "12px system-ui, -apple-system, 'Segoe UI', sans-serif";
  return ctx.measureText(text).width;
}

function lineTooltip(metric) {
  return ({ chart, tooltip }) => {
    if (tooltip.opacity === 0 || !tooltip.dataPoints?.length) return hideTooltip();
    const x = tooltip.dataPoints[0].parsed.x;
    const points = tooltip.dataPoints.filter((p) => p.parsed.y != null).sort((a, b) => b.parsed.y - a.parsed.y);
    const offline = visibleRooms().filter(({ room }) => isOfflineAt(room, x));
    if (!points.length && !offline.length) return hideTooltip();
    const rect = chart.canvas.getBoundingClientRect();
    const withTime = state.data.bucket < 86400;
    showTooltip(rect.left + tooltip.caretX, rect.top + tooltip.caretY, (tip) => {
      tip.append(el("div", { class: "tt-title" }, fmtInstant(x, withTime)));
      for (const { room, style } of offline) {
        const row = el("div", { class: "tt-row offline" });
        row.append(lineKey(style), el("strong", {}, "Offline"), el("span", {}, room.name));
        tip.append(row);
      }
      for (const p of points) {
        const row = el("div", { class: "tt-row" });
        const ds = p.dataset;
        row.append(
          lineKey({ color: ds.borderColor, dashed: (ds.borderDash || []).length > 0 }),
          el("strong", {}, metric === "humidity" ? fmtHum(p.parsed.y) : fmtTemp(p.parsed.y)),
          el("span", {}, ds.label),
        );
        tip.append(row);
      }
    });
  };
}

function renderLineChart(metric) {
  const data = state.data;
  const canvas = $(`#${metric}-chart`);
  state.charts[metric]?.destroy();

  const rooms = visibleRooms();
  const datasets = rooms.map(({ room, style }) => ({
    label: room.name,
    data: data.timestamps.map((x, i) => ({ x, y: room.series[metric][i] })),
    borderColor: style.color,
    backgroundColor: style.color,
    borderDash: style.dashed ? [6, 4] : [],
    borderWidth: 2,
    pointRadius: 0,
    pointHoverRadius: 4,
    pointHoverBorderWidth: 2,
    pointHoverBorderColor: css("--surface"),
    tension: 0.25,
    // Bridge short holes (e.g. 30-min live polls on a 15-min grid) but show real outages as gaps.
    spanGaps: data.bucket * 1000 * 4,
    // A bridged stretch is drawn dotted so it never passes for measured data.
    segment: {
      borderDash: (ctx) => (ctx.p1.parsed.x - ctx.p0.parsed.x > data.bucket * 1000 * 1.5 ? [2, 3] : undefined),
    },
  }));
  const offlineIntervals = rooms.flatMap(({ room }) => room.offline);

  const directLabels = rooms.length > 0 && rooms.length <= 4;
  const rightPad = directLabels ? Math.max(...rooms.map(({ room }) => measureText(room.name))) + 14 : 8;
  const t = state.status?.thresholds;
  const grid = css("--grid");
  const muted = css("--text-muted");

  state.charts[metric] = new Chart(canvas, {
    type: "line",
    data: { datasets },
    plugins: [offlineBandPlugin, crosshairPlugin, endLabelPlugin, thresholdPlugin],
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      layout: { padding: { right: rightPad, top: 4 } },
      scales: {
        x: {
          type: "time",
          min: data.from,
          max: data.to,
          time: {
            unit: TIME_UNITS[data.range],
            displayFormats: { hour: "HH:mm", day: "EEE d MMM", week: "d MMM", month: "MMM yyyy" },
          },
          grid: { display: false },
          border: { color: css("--baseline") },
          ticks: { color: muted, maxRotation: 0, autoSkipPadding: 24 },
        },
        y: {
          suggestedMin: metric === "humidity" ? 35 : undefined,
          suggestedMax: metric === "humidity" ? 80 : undefined,
          grace: metric === "temperature" ? "5%" : 0,
          grid: { color: grid, drawTicks: false },
          border: { display: false },
          ticks: { color: muted, padding: 8, callback: (v) => (metric === "humidity" ? `${v}%` : `${v}°`) },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: { enabled: false, external: lineTooltip(metric) },
        thresholds: {
          lines: metric === "humidity" && t
            ? [{ value: t.elevated, label: `${t.elevated}% elevated` }, { value: t.high, label: `${t.high}% mould risk` }]
            : [],
        },
        endLabels: { enabled: directLabels },
        offlineBands: { intervals: offlineIntervals },
      },
    },
  });
}

// ----- heatmap ---------------------------------------------------------------

function heatColor(value) {
  if (value == null) return css("--seq-empty");
  const bin = HEAT_EDGES.filter((edge) => value >= edge).length;
  return css(`--seq-${bin + 1}`);
}

function renderHeatmap() {
  const { periods, granularity } = state.data.calendar;
  const titles = { hour: "Hourly average humidity", day: "Daily average humidity", week: "Weekly average humidity" };
  $("#heatmap-title").textContent = titles[granularity];

  const heatmap = $("#heatmap");
  const minCell = periods.length > 60 ? 6 : 12;
  heatmap.style.gridTemplateColumns = `minmax(90px, 150px) repeat(${periods.length}, minmax(${minCell}px, 1fr))`;
  const nodes = [];

  for (const { room, style } of visibleRooms()) {
    const label = el("div", { class: "row-label", title: room.name });
    label.append(lineKey(style), document.createTextNode(` ${room.name}`));
    nodes.push(label);
    room.calendar.forEach((value, i) => {
      const period = periods[i];
      const text = `${room.name}, ${fmtPeriod(period.start, granularity, false)}: ${value == null ? "no data" : `${value.toFixed(0)}% average`}`;
      const cell = el("div", { class: "cell", tabindex: "0", "aria-label": text });
      cell.style.background = heatColor(value);
      const show = () => {
        const r = cell.getBoundingClientRect();
        showTooltip(r.right, r.top + r.height / 2, (tip) => {
          tip.append(el("div", { class: "tt-title" }, fmtPeriod(period.start, granularity, false)));
          const row = el("div", { class: "tt-row" });
          row.append(lineKey(style), el("strong", {}, value == null ? "—" : `${value.toFixed(0)}%`), el("span", {}, room.name));
          tip.append(row);
        });
      };
      cell.addEventListener("pointerenter", show);
      cell.addEventListener("focus", show);
      cell.addEventListener("pointerleave", hideTooltip);
      cell.addEventListener("blur", hideTooltip);
      nodes.push(cell);
    });
  }

  // Axis row: a label every few columns.
  nodes.push(el("div"));
  const every = Math.max(1, Math.ceil(periods.length / 8));
  periods.forEach((period, i) => {
    nodes.push(el("div", { class: "col-label" }, i % every === 0 ? fmtPeriod(period.start, granularity, true) : ""));
  });
  heatmap.replaceChildren(...nodes);

  const legend = $("#heatmap-legend");
  const stops = el("span", { class: "stops" });
  for (let i = 0; i <= HEAT_EDGES.length; i++) {
    const lo = HEAT_EDGES[i - 1];
    const hi = HEAT_EDGES[i];
    const swatch = el("span", { class: "swatch", title: lo == null ? `< ${hi}%` : hi == null ? `≥ ${lo}%` : `${lo}–${hi}%` });
    swatch.style.background = css(`--seq-${i + 1}`);
    stops.append(swatch);
  }
  const ends = el("span", { class: "ends" });
  ends.append(el("span", {}, `< ${HEAT_EDGES[0]}%`), stops, el("span", {}, `≥ ${HEAT_EDGES.at(-1)}%`), el("span", {}, "· 5-point steps"));
  legend.replaceChildren(ends);
}

// ----- summary table ---------------------------------------------------------

function renderTable() {
  const body = $("#summary-body");
  body.replaceChildren(
    ...visibleRooms().map(({ room, style }) => {
      const s = room.stats;
      const row = el("tr");
      const name = el("td");
      const inner = el("span", { class: "room-cell" });
      inner.append(lineKey(style), el("span", {}, room.name));
      name.append(inner);
      const now = el("td", { class: "num" });
      now.append(el("span", {}, fmtHum(room.current.humidity)), badge(room.current.status));
      row.append(
        name,
        now,
        el("td", { class: "num" }, fmtHum(s.humidity_avg)),
        el("td", { class: "num" }, fmtHum(s.humidity_min)),
        el("td", { class: "num" }, fmtHum(s.humidity_max)),
        el("td", { class: "num" }, fmtShare(s.share_elevated)),
        el("td", { class: "num" }, fmtShare(s.share_high)),
        el("td", { class: "num" }, fmtTemp(s.temperature_avg)),
        el("td", { class: "num" }, s.offline_count ? `${fmtDuration(s.offline_seconds)} (${s.offline_count}×)` : "—"),
      );
      return row;
    }),
  );
}

// ----- boot ------------------------------------------------------------------

function boot() {
  $("#login-button").addEventListener("click", startLogin);
  renderRangePicker();
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", renderAll);
  window.addEventListener("scroll", hideTooltip, { passive: true });
  refreshStatus().then(refreshDashboard);
  setInterval(refreshDashboard, DASHBOARD_REFRESH_MS);
}

boot();
