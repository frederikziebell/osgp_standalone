"""Built-in LAN dashboard: a stdlib-only HTTP server exposing the meter reader's live
readings as JSON, plus a static HTML page that polls them.

No third-party dependencies (Flask, etc.) - just http.server, so it costs nothing extra
to run on a Pi. Not authenticated: anyone on the LAN that can reach the bound
address/port can view live readings. Keep it off a network you don't trust, or bind it
to localhost and reach it over an SSH tunnel / VPN instead.
"""

import json
import logging
import sqlite3
import threading
import time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from history import RANGE_PRESETS, meter_reading_at, query_bars, query_range_preset
from sysinfo import get_system_stats

logger = logging.getLogger("Dashboard")

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EcoTracker Live Dashboard</title>
<style>
  :root {
    color-scheme: light;
    --page:      #f9f9f7;
    --surface:   #fcfcfb;
    --text:      #0b0b0b;
    --text-2:    #52514e;
    --muted:     #898781;
    --border:    rgba(11,11,11,0.10);
    --accent:    #2a78d6;
    --good:      #0ca30c;
    --warning:   #fab219;
    --critical:  #d03b3b;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --page:      #0d0d0d;
      --surface:   #1a1a19;
      --text:      #ffffff;
      --text-2:    #c3c2b7;
      --muted:     #898781;
      --border:    rgba(255,255,255,0.10);
      --accent:    #3987e5;
      --good:      #0ca30c;
      --critical:  #e66767;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--page);
    color: var(--text);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .wrap { max-width: 900px; margin: 0 auto; padding: 24px 16px 48px; }
  header { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 8px 16px; margin-bottom: 20px; }
  h1 { font-size: 20px; font-weight: 600; margin: 0; }
  .status-col { display: flex; flex-direction: column; align-items: flex-end; gap: 3px; }
  @media (max-width: 480px) {
    /* Once the title no longer fits alongside it, .status-col wraps onto its own line -
       a lone item on a wrapped flex line doesn't reliably stay pinned to the end edge
       under space-between, which is what left it stranded near the center. Stack and
       stretch explicitly instead of relying on that fallback. */
    header { flex-direction: column; align-items: stretch; }
    .status-col { width: 100%; }
  }
  .status { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--text-2); }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); flex: none; }
  .dot.good { background: var(--good); }
  .dot.critical { background: var(--critical); }
  .sysinfo { font-size: 11px; color: var(--text-2); }
  .sysinfo .stat-warning { color: var(--warning); font-weight: 600; }
  .sysinfo .stat-critical { color: var(--critical); font-weight: 700; }
  .hero {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 24px;
    margin-bottom: 16px;
  }
  .hero .label { font-size: 13px; color: var(--text-2); margin-bottom: 6px; }
  .hero .value { font-size: 48px; font-weight: 600; line-height: 1.1; }
  .hero .value .unit { font-size: 20px; font-weight: 500; color: var(--text-2); margin-left: 6px; }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
    gap: 12px;
  }
  /* Sections with a fixed triplet (Power/Current/Voltage: 3 tiles each) use a fixed
     3-column grid instead of auto-fit - auto-fit wraps an odd tile count onto its own
     half-empty row on narrow screens (2 tiles, then 1 alone), which looks broken on a
     phone. Fixed columns just shrink each tile instead of ever wrapping. */
  .grid-3 { grid-template-columns: repeat(3, 1fr); }
  .tile {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .tile .label { font-size: 13px; color: var(--text-2); margin-bottom: 4px; }
  .tile .value { font-size: 22px; font-weight: 600; }
  .tile .value .unit { font-size: 13px; font-weight: 500; color: var(--text-2); margin-left: 4px; }
  @media (max-width: 480px) {
    .grid-3 { gap: 8px; }
    .grid-3 .tile { padding: 10px; }
    .grid-3 .tile .value { font-size: 17px; }
    .grid-3 .tile .value .unit { font-size: 11px; margin-left: 2px; }
  }
  .section-title { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin: 24px 0 10px; }
  footer { margin-top: 24px; font-size: 12px; color: var(--muted); }

  .chart-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    margin-top: 24px;
  }
  .chart-controls { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .chart-controls select {
    font: inherit; font-size: 13px; color: var(--text); background: var(--page);
    border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px;
  }
  .chart-picker { display: flex; align-items: center; gap: 8px; }
  .range-buttons { display: flex; gap: 4px; }
  .range-buttons button {
    font: inherit; font-size: 13px; color: var(--text-2); background: transparent;
    border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; cursor: pointer;
  }
  .range-buttons button.active { color: var(--text); background: var(--page); border-color: var(--accent); }
  .chart-svg-wrap { position: relative; touch-action: none; }
  .chart-svg-wrap svg { display: block; width: 100%; height: 260px; overflow: visible; }
  .chart-gridline { stroke: var(--border); stroke-width: 1; }
  .chart-axis-label { fill: var(--muted); font-size: 11px; }
  .chart-line { fill: none; stroke: var(--accent); stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
  .chart-area { fill: var(--accent); opacity: 0.10; }
  .chart-bar { fill: var(--accent); opacity: 0.75; }
  .chart-bar.hover { opacity: 1; }
  .chart-zero { stroke: var(--muted); stroke-width: 1; }
  .chart-crosshair { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 3; }
  .chart-dot { fill: var(--accent); stroke: var(--surface); stroke-width: 2; }
  .chart-empty { fill: var(--muted); font-size: 13px; }
  .chart-tooltip {
    position: absolute; pointer-events: none; background: var(--surface); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 10px; font-size: 12px; color: var(--text); white-space: nowrap;
    box-shadow: 0 2px 8px rgba(0,0,0,0.15); top: 0;
  }
  .chart-tooltip .t-time { color: var(--text-2); }

  .meter-reading { margin-top: 12px; font-size: 14px; color: var(--text-2); display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; }
  .meter-reading input {
    font: inherit; font-size: 13px; color: var(--text); background: var(--surface);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px;
  }
  .meter-reading .value { color: var(--text); font-weight: 600; }
  .meter-reading .note { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>EcoTracker Live Dashboard</h1>
    <div class="status-col">
      <div class="status"><span class="dot" id="dot"></span><span id="status-text">Loading...</span></div>
      <div class="sysinfo" id="sysinfo"></div>
    </div>
  </header>

  <div class="hero">
    <div class="label">Total power</div>
    <div class="value" id="hero-power">&#8211;<span class="unit">W</span></div>
  </div>

  <div class="section-title">Power</div>
  <div class="grid">
    <div class="tile"><div class="label">Average power</div><div class="value" id="power-avg">&#8211;<span class="unit">W</span></div></div>
    <div class="tile"><div class="label">L1</div><div class="value" id="phase1-power">&#8211;<span class="unit">W</span></div></div>
    <div class="tile"><div class="label">L2</div><div class="value" id="phase2-power">&#8211;<span class="unit">W</span></div></div>
    <div class="tile"><div class="label">L3</div><div class="value" id="phase3-power">&#8211;<span class="unit">W</span></div></div>
  </div>

  <div class="section-title">Energy (cumulative)</div>
  <div class="grid">
    <div class="tile"><div class="label">Energy in</div><div class="value" id="energy-in-kwh">&#8211;<span class="unit">kWh</span></div></div>
    <div class="tile"><div class="label">Energy out</div><div class="value" id="energy-out-kwh">&#8211;<span class="unit">kWh</span></div></div>
  </div>

  <footer id="footer">Waiting for first reading&hellip;</footer>

  <div class="chart-card">
    <div class="chart-controls">
      <div class="chart-picker">
        <select id="metric-select"></select>
        <div class="range-buttons" id="mode-buttons">
          <button data-mode="line" class="active">Line</button>
          <button data-mode="bars">Bars</button>
        </div>
      </div>
      <div class="range-buttons" id="range-buttons">
        <button data-range="24h" class="active">24h</button>
        <button data-range="week">Week</button>
        <button data-range="month">Month</button>
        <button data-range="year">Year</button>
      </div>
    </div>
    <div class="chart-svg-wrap" id="chart-wrap">
      <svg id="chart-svg" viewBox="0 0 800 260" preserveAspectRatio="none"></svg>
      <div class="chart-tooltip" id="chart-tooltip" hidden></div>
    </div>
  </div>

  <div class="meter-reading">
    <label for="meter-date">Meter reading on</label>
    <input type="date" id="meter-date">
    <span id="meter-value">&#8211;</span>
  </div>
</div>

<script>
const STALE_AFTER_MS = 30000;

function fmt(n, digits) {
  if (n === null || n === undefined) return "–";
  return Number(n).toLocaleString(undefined, {
    minimumFractionDigits: digits, maximumFractionDigits: digits
  });
}

function setValue(id, text) {
  const el = document.getElementById(id);
  const unit = el.querySelector(".unit");
  el.firstChild.textContent = text;
  if (unit) el.appendChild(unit);
}

async function poll() {
  let data;
  try {
    const res = await fetch("/api/live", { cache: "no-store" });
    data = await res.json();
  } catch (e) {
    setStatus(false, "Dashboard lost contact with the reader process");
    return;
  }

  setValue("hero-power", fmt(data.power_w, 0));
  setValue("power-avg", fmt(data.power_avg_w, 0));
  setValue("phase1-power", fmt(data.power_phase1_w, 0));
  setValue("phase2-power", fmt(data.power_phase2_w, 0));
  setValue("phase3-power", fmt(data.power_phase3_w, 0));
  setValue("energy-in-kwh", data.energy_in_wh != null ? fmt(data.energy_in_wh / 1000, 0) : null);
  setValue("energy-out-kwh", data.energy_out_wh != null ? fmt(data.energy_out_wh / 1000, 0) : null);

  const footer = document.getElementById("footer");
  if (data.last_update) {
    const age = Date.now() - new Date(data.last_update).getTime();
    const stale = age > STALE_AFTER_MS;
    let text = "Last EcoTracker poll: " + new Date(data.last_update).toLocaleString();
    if (data.age_power_ms != null) {
      text += " · meter reading age: " + Math.round(data.age_power_ms / 1000) + "s";
    }
    if (data.ssid) {
      text += " · EcoTracker WiFi: " + data.ssid;
      if (data.rssi_dbm != null) text += " (" + Math.round(data.rssi_dbm) + " dBm)";
    }
    footer.textContent = text;
    if (!data.connected && stale) {
      setStatus(false, "No contact with the EcoTracker - last good reading " + Math.round(age / 1000) + "s ago");
    } else if (stale) {
      setStatus(false, "Readings are stale (" + Math.round(age / 1000) + "s old)");
    } else {
      setStatus(true, "Connected");
    }
  } else {
    setStatus(false, "No readings yet");
  }
}

function setStatus(good, text) {
  document.getElementById("dot").className = "dot " + (good ? "good" : "critical");
  document.getElementById("status-text").textContent = text;
}

poll();
setInterval(poll, 2000);

// ---------------------------------------------------------------------
// System health - small, muted by default; only calls attention to itself
// (color) when a value is actually out of the ordinary for a Pi.
// ---------------------------------------------------------------------

const TEMP_WARN_C = 70, TEMP_CRIT_C = 80;
const MEM_WARN_PCT = 85, MEM_CRIT_PCT = 95;
// dBm is negative - less negative is a better signal, so the "warn/crit" thresholds
// below are ceilings a *weakening* signal falls past, not floors it rises past.
const WIFI_WARN_DBM = -70, WIFI_CRIT_DBM = -80;

function severityClass(value, warnAt, critAt) {
  if (value === null || value === undefined) return "";
  if (value >= critAt) return "stat-critical";
  if (value >= warnAt) return "stat-warning";
  return "";
}

function formatBytes(bytes) {
  if (bytes < 1024) return Math.round(bytes) + " B";
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024, i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
  let rounded = Math.round(value);
  // Rounding can itself push a value like 1023.6 up to 1024 - right at the threshold
  // where it should already read as the next unit ("1 MB", not "1024 KB").
  if (rounded >= 1024 && i < units.length - 1) { i++; rounded = Math.round(rounded / 1024); }
  return rounded + " " + units[i];
}

async function pollSystem() {
  let data;
  try {
    const res = await fetch("/api/system", { cache: "no-store" });
    data = await res.json();
  } catch (e) {
    return; // leave whatever was last shown - a failed system-stats fetch isn't worth alarming over
  }

  const parts = [];
  if (data.temp_c !== null && data.temp_c !== undefined) {
    const cls = severityClass(data.temp_c, TEMP_WARN_C, TEMP_CRIT_C);
    parts.push(`<span class="${cls}">${data.temp_c.toFixed(1)}&deg;C</span>`);
  }
  if (data.cpu_load_1m !== null && data.cpu_load_1m !== undefined) {
    // Unix load average is "cores wanted", not a percentage - a 1-min load of 1.0 on
    // a quad-core Pi is one core's worth of work, i.e. ~25% of total capacity. Scale
    // by core count so this reads as the "% of total CPU capacity" a percentage sign
    // implies (100% = all cores fully busy), same thresholds as before just rescaled.
    const cores = data.cpu_count || 4;
    const loadPercent = (data.cpu_load_1m / cores) * 100;
    const cls = severityClass(loadPercent, 100, 200);
    parts.push(`<span class="${cls}">CPU ${Math.round(loadPercent)}%</span>`);
  }
  if (data.mem_percent !== null && data.mem_percent !== undefined) {
    const cls = severityClass(data.mem_percent, MEM_WARN_PCT, MEM_CRIT_PCT);
    parts.push(`<span class="${cls}">MEM ${Math.round(data.mem_percent)}%</span>`);
  }
  if (data.wifi_signal_dbm !== null && data.wifi_signal_dbm !== undefined) {
    let cls = "";
    if (data.wifi_signal_dbm <= WIFI_CRIT_DBM) cls = "stat-critical";
    else if (data.wifi_signal_dbm <= WIFI_WARN_DBM) cls = "stat-warning";
    parts.push(`<span class="${cls}">WiFi ${Math.round(data.wifi_signal_dbm)} dBm</span>`);
  }
  if (data.db_bytes !== null && data.db_bytes !== undefined) {
    parts.push(`DB ${formatBytes(data.db_bytes)}`);
  }
  if (data.power) {
    const p = data.power;
    let cls = "", label = "PWR OK";
    if (p.undervoltage_now || p.throttled_now) {
      cls = "stat-critical";
      label = "PWR " + (p.undervoltage_now ? "undervoltage" : "throttled") + " now";
    } else if (p.issue_recent) {
      cls = "stat-warning";
      label = "PWR issue recently";
    }
    parts.push(`<span class="${cls}">${label}</span>`);
  }
  document.getElementById("sysinfo").innerHTML = parts.join(" &middot; ");
}

pollSystem();
setInterval(pollSystem, 5000);

// ---------------------------------------------------------------------
// History chart - hand-drawn SVG line or bar chart, no charting library needed.
// ---------------------------------------------------------------------

const METRICS = [
  { field: "power_w", label: "Total power", unit: "W", digits: 0 },
  { field: "power_avg_w", label: "Average power", unit: "W", digits: 0 },
  { field: "power_phase1_w", label: "L1 power", unit: "W", digits: 0 },
  { field: "power_phase2_w", label: "L2 power", unit: "W", digits: 0 },
  { field: "power_phase3_w", label: "L3 power", unit: "W", digits: 0 },
  { field: "energy_in_wh", label: "Energy in", unit: "Wh", digits: 0, integer: true },
  { field: "energy_out_wh", label: "Energy out", unit: "Wh", digits: 0, integer: true },
];

const metricSelect = document.getElementById("metric-select");
for (const m of METRICS) {
  const opt = document.createElement("option");
  opt.value = m.field;
  opt.textContent = m.label;
  metricSelect.appendChild(opt);
}

let currentRange = "24h";
let currentMode = "line";
let currentHistory = null;

function rangeLabel(range, ts) {
  const d = new Date(ts * 1000);
  if (range === "24h") return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (range === "week") return d.toLocaleDateString([], { weekday: "short" }) + " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (range === "year") return d.toLocaleDateString([], { month: "short", year: "2-digit" });
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}

// Bars summarize a period: average power, but energy *used* in it (the server already
// turned the cumulative counters into per-bar consumption) - shown in kWh, since a week's
// worth reads badly as tens of thousands of Wh.
function barMetric(metric) {
  if (!metric.field.startsWith("energy_")) return metric;
  return { ...metric, unit: "kWh", digits: currentRange === "24h" ? 2 : 1, integer: false,
           scale: 0.001 };
}

function barLabel(period, ts) {
  const d = new Date(ts * 1000);
  const time = { hour: "2-digit", minute: "2-digit" };
  if (period === "hour") return d.toLocaleTimeString([], time);
  if (period === "4h") return d.toLocaleDateString([], { weekday: "short" }) + " " + d.toLocaleTimeString([], time);
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}

function barTooltipTime(period, bar) {
  const start = new Date(bar.start_ts * 1000), end = new Date(bar.end_ts * 1000);
  const time = { hour: "2-digit", minute: "2-digit" };
  if (period === "hour" || period === "4h") {
    return start.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" }) + ", " +
      start.toLocaleTimeString([], time) + "–" + end.toLocaleTimeString([], time);
  }
  const date = { weekday: "short", month: "short", day: "numeric" };
  if (period === "day") return start.toLocaleDateString([], { ...date, year: "numeric" });
  const last = new Date(end.getTime() - 1);
  return start.toLocaleDateString([], date) + " – " + last.toLocaleDateString([], { ...date, year: "numeric" });
}

// Counts requests so a slow response for a range/mode the user has already switched away
// from can't land after (and overwrite) the one they actually asked for last.
let historyRequestSeq = 0;

async function loadHistory() {
  const seq = ++historyRequestSeq;
  let result = null;
  try {
    const res = await fetch("/api/history?range=" + encodeURIComponent(currentRange) +
                            "&mode=" + currentMode, { cache: "no-store" });
    if (res.ok) result = await res.json();
  } catch (e) {
    result = null;
  }
  if (seq !== historyRequestSeq) return;
  currentHistory = result;
  drawChart();
}

// "Nice numbers for graph labels" (Heckbert) - picks round tick steps (1/2/5 x 10^n)
// instead of dividing the range into arbitrary equal parts, so the gap between any
// two axis labels is always something like 500 or 0.2, never 405.8.
function niceNumber(range, round) {
  const exponent = Math.floor(Math.log10(range));
  const fraction = range / Math.pow(10, exponent);
  let niceFraction;
  if (round) {
    if (fraction < 1.5) niceFraction = 1;
    else if (fraction < 3) niceFraction = 2;
    else if (fraction < 7) niceFraction = 5;
    else niceFraction = 10;
  } else {
    if (fraction <= 1) niceFraction = 1;
    else if (fraction <= 2) niceFraction = 2;
    else if (fraction <= 5) niceFraction = 5;
    else niceFraction = 10;
  }
  return niceFraction * Math.pow(10, exponent);
}

function niceAxisTicks(dataMin, dataMax, targetTicks, integerOnly) {
  if (dataMin === dataMax) dataMax = dataMin + 1;
  const range = niceNumber(dataMax - dataMin, false);
  let step = niceNumber(range / (targetTicks - 1), true);
  // Cumulative energy is a whole-Wh counter at the protocol level (a 4-byte integer
  // on the wire) - never let a near-zero range (e.g. a household that rarely exports)
  // pick a sub-1 step, which would show fractional Wh on the axis.
  if (integerOnly) step = Math.max(1, Math.round(step));
  const min = Math.floor(dataMin / step) * step;
  const max = Math.ceil(dataMax / step) * step;
  const decimals = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
  return { min, max, step, decimals };
}

const SVG_NS = "http://www.w3.org/2000/svg";

function svgAdder(svg) {
  return (tag, attrs) => {
    const el = document.createElementNS(SVG_NS, tag);
    for (const k in attrs) el.setAttribute(k, attrs[k]);
    svg.appendChild(el);
    return el;
  };
}

function drawEmpty(add, W, H) {
  add("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "chart-empty" })
    .textContent = "Not enough history yet for this view";
}

// Horizontal gridlines + y-axis labels, at the "nice" step from niceAxisTicks - so the
// gap between any two labels is always a round number (e.g. steps of 500, not 405.8).
function drawYAxis(add, axis, yScale, x1, x2, unit) {
  const tickCount = Math.round((axis.max - axis.min) / axis.step);
  for (let i = 0; i <= tickCount; i++) {
    const y = axis.min + i * axis.step;
    const yPix = yScale(y);
    add("line", { x1, x2, y1: yPix, y2: yPix, class: "chart-gridline" });
    add("text", { x: x1 - 8, y: yPix + 4, "text-anchor": "end", class: "chart-axis-label" })
      .textContent = fmt(y, axis.decimals) + " " + unit;
  }
}

// The tooltip sits at a fixed height at the top of the chart and only follows the pointer
// sideways, so the eye doesn't have to chase it up and down the line. It's clamped to
// the chart's width: centered on a point near either edge it would stick out past the
// card, which on a phone widens the page and brings back horizontal scrolling.
function showTooltip(svg, W, xPix, html) {
  const tooltip = document.getElementById("chart-tooltip");
  const wrapRect = document.getElementById("chart-wrap").getBoundingClientRect();
  const svgRect = svg.getBoundingClientRect();
  tooltip.innerHTML = html;
  tooltip.hidden = false;
  const center = svgRect.left - wrapRect.left + (xPix / W) * svgRect.width;
  const maxLeft = Math.max(0, wrapRect.width - tooltip.offsetWidth);
  tooltip.style.left = Math.min(maxLeft, Math.max(0, center - tooltip.offsetWidth / 2)) + "px";
}

function hideTooltip() {
  document.getElementById("chart-tooltip").hidden = true;
}

// Mouse and touch scrubbing over the plot area. Touch: without preventDefault, a
// horizontal drag over the chart gets claimed by the browser as a page-scroll/pan
// gesture, so only a single stationary tap ever registered - no dragging-to-scrub like
// on desktop. { passive: false } is required for preventDefault to have any effect on a
// touch listener. touch-action: none on .chart-svg-wrap (above) reinforces the same
// intent declaratively, since some browsers decide "is this a scroll" before JS runs.
function attachScrub(hitRect, onMove, onLeave) {
  hitRect.addEventListener("mousemove", (ev) => onMove(ev.clientX));
  hitRect.addEventListener("mouseleave", onLeave);
  const onTouch = (ev) => { onMove(ev.touches[0].clientX); ev.preventDefault(); };
  hitRect.addEventListener("touchstart", onTouch, { passive: false });
  hitRect.addEventListener("touchmove", onTouch, { passive: false });
  hitRect.addEventListener("touchend", onLeave);
  hitRect.addEventListener("touchcancel", onLeave);
}

// Pointer position -> fraction across the plot area. The plot only spans [padL, W-padR]
// in SVG user units, not the full [0, W] of the element - map against that same range,
// clamped, or the hover position drifts away from the actual pointer (worse the narrower
// the chart, since the axis-label margins are a bigger share of the total width).
function pointerFraction(svg, clientX, padL, plotW) {
  const plotX = clientX - svg.getBoundingClientRect().left;
  return Math.max(0, Math.min(1, (plotX - padL) / plotW));
}

function drawChart() {
  const svg = document.getElementById("chart-svg");
  // A mode switch redraws before the matching data has arrived - keep showing the old
  // chart until it does, instead of flashing the "no data" message.
  if (currentHistory && (currentMode === "bars") !== ("bars" in currentHistory)) return;
  // Match the viewBox to the actual rendered width instead of a fixed 800 - with
  // preserveAspectRatio="none", a fixed viewBox gets non-uniformly stretched/squeezed
  // to fit whatever box the CSS actually gives it, which distorts strokes and (most
  // visibly) axis label text on any screen narrower than 800 CSS pixels, like a phone.
  // Measuring first keeps 1 user unit == 1 real pixel, so nothing gets stretched.
  const measuredWidth = Math.round(svg.getBoundingClientRect().width);
  const W = measuredWidth > 0 ? measuredWidth : 800, H = 260;
  const padL = 58, padR = 10, padT = 14, padB = 24;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.innerHTML = "";
  hideTooltip();

  const metric = METRICS.find(m => m.field === metricSelect.value) || METRICS[0];
  const geometry = { svg, add: svgAdder(svg), W, H, padL, padR, padT, padB };
  if (currentMode === "bars") drawBars(geometry, barMetric(metric));
  else drawLine(geometry, metric);
}

function drawLine({ svg, add, W, H, padL, padR, padT, padB }, metric) {
  const points = (currentHistory && currentHistory.points || [])
    .filter(p => p[metric.field] !== null && p[metric.field] !== undefined);
  if (points.length < 2) { drawEmpty(add, W, H); return; }

  const xs = points.map(p => p.bucket_ts);
  const ys = points.map(p => p[metric.field]);
  const minX = xs[0], maxX = xs[xs.length - 1];
  // Y-axis always includes zero as its baseline - energy is never negative anyway, but
  // power fields can be (exporting rather than importing), so pin to zero rather than
  // assuming, and only pad below it when there's actual negative data to show.
  const dataMin = Math.min(0, ...ys), dataMax = Math.max(0, ...ys);
  const axis = niceAxisTicks(dataMin, dataMax, 5, metric.integer);
  const minY = axis.min, maxY = axis.max;
  const plotW = W - padL - padR;

  const xScale = x => padL + plotW * (x - minX) / (maxX - minX);
  const yScale = y => padT + (H - padT - padB) * (1 - (y - minY) / (maxY - minY));

  drawYAxis(add, axis, yScale, padL, W - padR, metric.unit);

  // x-axis labels (5 ticks).
  const ticks = 5;
  for (let i = 0; i <= ticks; i++) {
    const x = minX + (maxX - minX) * i / ticks;
    add("text", { x: xScale(x), y: H - 4, "text-anchor": i === 0 ? "start" : (i === ticks ? "end" : "middle"), class: "chart-axis-label" })
      .textContent = rangeLabel(currentRange, x);
  }

  // Area + line.
  const linePath = points.map((p, i) => (i === 0 ? "M" : "L") + xScale(p.bucket_ts) + "," + yScale(p[metric.field])).join(" ");
  const areaPath = linePath + ` L${xScale(maxX)},${yScale(minY)} L${xScale(minX)},${yScale(minY)} Z`;
  add("path", { d: areaPath, class: "chart-area" });
  add("path", { d: linePath, class: "chart-line" });

  // Hover layer: an invisible full-height rect capturing pointer movement, plus a
  // crosshair line and dot that get repositioned to the nearest point.
  const crosshair = add("line", { x1: 0, x2: 0, y1: padT, y2: H - padB, class: "chart-crosshair" });
  crosshair.style.display = "none";
  const dot = add("circle", { r: 4, class: "chart-dot" });
  dot.style.display = "none";
  const hitRect = add("rect", { x: padL, y: padT, width: plotW, height: H - padT - padB, fill: "transparent" });

  attachScrub(hitRect, (clientX) => {
    const x = minX + (maxX - minX) * pointerFraction(svg, clientX, padL, plotW);
    let closest = 0, best = Infinity;
    for (let i = 0; i < points.length; i++) {
      const d = Math.abs(points[i].bucket_ts - x);
      if (d < best) { best = d; closest = i; }
    }
    const p = points[closest];
    const xPix = xScale(p.bucket_ts), yPix = yScale(p[metric.field]);
    crosshair.setAttribute("x1", xPix); crosshair.setAttribute("x2", xPix);
    crosshair.style.display = "";
    dot.setAttribute("cx", xPix); dot.setAttribute("cy", yPix);
    dot.style.display = "";
    showTooltip(svg, W, xPix, fmt(p[metric.field], metric.digits) + " " + metric.unit +
      '<br><span class="t-time">' + new Date(p.bucket_ts * 1000).toLocaleString() + "</span>");
  }, () => {
    crosshair.style.display = "none";
    dot.style.display = "none";
    hideTooltip();
  });
}

function drawBars({ svg, add, W, H, padL, padR, padT, padB }, metric) {
  const period = currentHistory && currentHistory.period;
  const bars = (currentHistory && currentHistory.bars || []).map(b => ({
    ...b,
    value: b[metric.field] === null || b[metric.field] === undefined ? null : b[metric.field] * (metric.scale || 1),
  }));
  const values = bars.filter(b => b.value !== null).map(b => b.value);
  if (values.length === 0) { drawEmpty(add, W, H); return; }

  // Every bar gets an equal-width slot, empty or not, so the time axis stays regular.
  const dataMin = Math.min(0, ...values), dataMax = Math.max(0, ...values);
  const axis = niceAxisTicks(dataMin, dataMax, 5, metric.integer);
  const plotW = W - padL - padR;
  const slot = plotW / bars.length;
  const barW = Math.max(1, slot * 0.75);
  const yScale = y => padT + (H - padT - padB) * (1 - (y - axis.min) / (axis.max - axis.min));

  drawYAxis(add, axis, yScale, padL, W - padR, metric.unit);

  // x-axis labels: about 6 of them, on evenly spaced bars, centered under their bar.
  const labelEvery = Math.max(1, Math.ceil(bars.length / 6));
  for (let i = 0; i < bars.length; i += labelEvery) {
    add("text", { x: padL + slot * (i + 0.5), y: H - 4, "text-anchor": "middle", class: "chart-axis-label" })
      .textContent = barLabel(period, bars[i].start_ts);
  }

  const zeroPix = yScale(0);
  const rects = bars.map((b, i) => {
    if (b.value === null) return null;
    const yPix = yScale(b.value);
    return add("rect", {
      x: padL + slot * i + (slot - barW) / 2, width: barW,
      y: Math.min(yPix, zeroPix), height: Math.max(1, Math.abs(zeroPix - yPix)),
      class: "chart-bar",
    });
  });
  if (dataMin < 0) add("line", { x1: padL, x2: W - padR, y1: zeroPix, y2: zeroPix, class: "chart-zero" });

  const hitRect = add("rect", { x: padL, y: padT, width: plotW, height: H - padT - padB, fill: "transparent" });
  let hovered = null;
  const unhover = () => { if (hovered) hovered.classList.remove("hover"); hovered = null; };
  attachScrub(hitRect, (clientX) => {
    const i = Math.min(bars.length - 1, Math.floor(pointerFraction(svg, clientX, padL, plotW) * bars.length));
    const b = bars[i];
    unhover();
    if (rects[i]) { hovered = rects[i]; hovered.classList.add("hover"); }
    const value = b.value === null ? "no data" : fmt(b.value, metric.digits) + " " + metric.unit;
    showTooltip(svg, W, padL + slot * (i + 0.5), value + '<br><span class="t-time">' + barTooltipTime(period, b) + "</span>");
  }, () => { unhover(); hideTooltip(); });
}

metricSelect.addEventListener("change", drawChart);
document.getElementById("range-buttons").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-range]");
  if (!btn) return;
  for (const b of document.querySelectorAll("#range-buttons button")) b.classList.remove("active");
  btn.classList.add("active");
  currentRange = btn.dataset.range;
  loadHistory();
});
document.getElementById("mode-buttons").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-mode]");
  if (!btn || btn.dataset.mode === currentMode) return;
  for (const b of document.querySelectorAll("#mode-buttons button")) b.classList.remove("active");
  btn.classList.add("active");
  currentMode = btn.dataset.mode;
  loadHistory();
});

loadHistory();
setInterval(loadHistory, 60000);

// ---------------------------------------------------------------------
// Meter reading on a given day: the import counter as logged at 00:00 that day, for
// when the electricity company asks for a reading of the meter itself.
// ---------------------------------------------------------------------

const meterDate = document.getElementById("meter-date");
const meterValue = document.getElementById("meter-value");

function localIsoDate(d) {
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" +
    String(d.getDate()).padStart(2, "0");
}

function formatMeterReading(reading, midnightTs) {
  // Floored, not rounded: a meter's display never shows a kWh it hasn't reached yet.
  let text = '<span class="value">' + fmt(Math.floor(reading.value / 1000), 0) + " kWh</span>";
  // Only mention when the reading is from noticeably earlier/later than midnight (no
  // row exactly then, e.g. logging was down) - otherwise it's just noise.
  if (Math.abs(reading.ts - midnightTs) > 300) {
    text += ' <span class="note">(logged ' + new Date(reading.ts * 1000).toLocaleString([],
      { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) + ")</span>";
  }
  return text;
}

let meterRequestSeq = 0;

async function loadMeterReading() {
  const seq = ++meterRequestSeq;
  if (!meterDate.value) { meterValue.textContent = "–"; return; }
  let data = null, error = null;
  try {
    const res = await fetch("/api/meter-reading?date=" + encodeURIComponent(meterDate.value), { cache: "no-store" });
    data = await res.json();
    if (!res.ok) error = data.error || "lookup failed";
  } catch (e) {
    error = "lookup failed";
  }
  if (seq !== meterRequestSeq) return;
  if (error) { meterValue.textContent = error; return; }
  meterValue.innerHTML = data.reading ? formatMeterReading(data.reading, data.ts)
                                      : "no reading logged around then";
}

const today = localIsoDate(new Date());
meterDate.value = today;
meterDate.max = today;
meterDate.addEventListener("change", loadMeterReading);
loadMeterReading();

// Redraw on resize/orientation-change so the viewBox keeps matching the real width
// (e.g. rotating a phone, or resizing a desktop window) - debounced since 'resize'
// fires continuously while dragging.
let resizeRedrawTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(resizeRedrawTimer);
  resizeRedrawTimer = setTimeout(drawChart, 150);
});
</script>
</body>
</html>
"""

_DASHBOARD_HTML_BYTES = DASHBOARD_HTML.encode("utf-8")


class _DashboardRequestHandler(BaseHTTPRequestHandler):
    server_version = "OsgpDashboard/1.0"

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, _DASHBOARD_HTML_BYTES, "text/html; charset=utf-8")
        elif parsed.path == "/api/live":
            body = json.dumps(self.server.reader.get_snapshot()).encode("utf-8")
            self._send(200, body, "application/json")
        elif parsed.path == "/api/history":
            self._handle_history(parse_qs(parsed.query))
        elif parsed.path == "/api/meter-reading":
            self._handle_meter_reading(parse_qs(parsed.query))
        elif parsed.path == "/api/system":
            db_path = getattr(self.server, "history_db_path", None)
            self._send(200, json.dumps(get_system_stats(db_path=db_path)).encode("utf-8"),
                       "application/json")
        else:
            self._send(404, b"Not found", "text/plain; charset=utf-8")

    def _handle_history(self, query):
        db_path = getattr(self.server, "history_db_path", None)
        if not db_path:
            self._send(404, b'{"error": "history logging is disabled"}', "application/json")
            return
        range_name = query.get("range", ["24h"])[0]
        mode = query.get("mode", ["line"])[0]
        if mode not in ("line", "bars"):
            self._send(400, b'{"error": "invalid mode"}', "application/json")
            return
        if range_name not in RANGE_PRESETS:
            self._send(400, b'{"error": "invalid range"}', "application/json")
            return
        try:
            if mode == "bars":
                result = query_bars(db_path, range_name)
            else:
                result = query_range_preset(db_path, range_name)
        except sqlite3.Error as e:
            logger.warning("History query failed: %s", e)
            self._send(500, b'{"error": "query failed"}', "application/json")
            return
        self._send(200, json.dumps(result).encode("utf-8"), "application/json")

    def _handle_meter_reading(self, query):
        db_path = getattr(self.server, "history_db_path", None)
        if not db_path:
            self._send_json(404, {"error": "history logging is disabled"})
            return
        try:
            day = date.fromisoformat(query.get("date", [""])[0])
        except ValueError:
            self._send_json(400, {"error": "invalid date"})
            return
        # Midnight in the reader's own local time - the same clock the bar chart's days
        # follow.
        midnight_ts = int(datetime(day.year, day.month, day.day).timestamp())
        if midnight_ts > time.time():
            self._send_json(400, {"error": "that day hasn't started yet"})
            return
        try:
            reading = meter_reading_at(db_path, midnight_ts)
        except sqlite3.Error as e:
            logger.warning("Meter reading lookup failed: %s", e)
            self._send_json(500, {"error": "lookup failed"})
            return
        self._send_json(200, {"date": day.isoformat(), "ts": midnight_ts, "reading": reading})

    def _send_json(self, status, data):
        self._send(status, json.dumps(data).encode("utf-8"), "application/json")

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        logger.debug("%s - %s", self.address_string(), fmt % args)


class DashboardServer:
    """Runs the HTTP server on a background daemon thread."""

    def __init__(self, reader, bind_address, port, history_db_path=None):
        self._httpd = ThreadingHTTPServer((bind_address, port), _DashboardRequestHandler)
        self._httpd.reader = reader
        self._httpd.history_db_path = history_db_path
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="Dashboard", daemon=True)

    def start(self):
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        logger.info("Dashboard listening on http://%s:%d/", host, port)

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
