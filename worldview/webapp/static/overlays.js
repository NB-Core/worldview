/* Shared event-overlay layer for Plotly time-axis charts.
 *
 * Usage:  WVOverlays.mount("#overlay-toggles");
 *         WVOverlays.plot("chart-div", traces, layout, {baseAxis: "y", config: {...}});
 *
 * plot() appends (a) background shapes for crises / recessions / S&P 500
 * drawdowns >= 20% / single-day events and (b) one invisible scatter trace of
 * markers carrying the event label for hover (Plotly shapes do not hover).
 * Toggling a checkbox re-renders every chart registered through plot().
 * Data: GET /api/events.json (display-only curated events + computed drawdowns).
 */
(function () {
  const KEY = "wv_overlay_toggles";
  const KINDS = [
    { id: "crisis",    label: "Crises",             on: true  },
    { id: "recession", label: "Recessions",         on: true  },
    { id: "event",     label: "Events",             on: false },
    { id: "dd20",      label: "S&P 500 drawdowns ≥20%", on: false },
  ];
  const STYLE = {
    crisis:    { fill: "rgba(214,137,16,0.16)", strip: "rgba(214,137,16,0.85)" },
    recession: { fill: "rgba(110,110,110,0.16)", strip: "rgba(110,110,110,0.75)" },
    dd20:      { fill: "rgba(192,57,43,0.07)", strip: "rgba(192,57,43,0.6)" },
    event:     { line: "rgba(60,60,60,0.55)", fill: "rgba(60,60,60,0.12)" },
  };
  const state = {};
  KINDS.forEach(k => { state[k.id] = k.on; });
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || "null");
    if (saved) KINDS.forEach(k => { if (typeof saved[k.id] === "boolean") state[k.id] = saved[k.id]; });
  } catch (e) { /* storage unavailable */ }

  let data = { events: [], drawdowns: [] };
  const ready = fetch("/api/events.json")
    .then(r => (r.ok ? r.json() : data))
    .then(d => { data = d || data; })
    .catch(() => {});
  const registry = new Map(); // divId -> {traces, layout, opts}

  function dayMs(s) { return Date.parse(s + "T00:00:00Z"); }
  function iso(ms) { return new Date(ms).toISOString().slice(0, 10); }

  // Items to draw: {kind, label, start, end|null, text}
  function items() {
    const out = [];
    for (const ev of data.events || []) {
      if (!state[ev.kind]) continue;
      out.push({ kind: ev.kind, label: ev.label, start: ev.start, end: ev.end,
                 text: ev.label + (ev.end ? " (" + ev.start + " → " + ev.end + ")" : " (" + ev.start + ")") +
                       (ev.note ? "<br>" + ev.note : "") });
    }
    if (state.dd20) {
      const sp = (data.drawdowns || []).find(d => d.id === "sp500_close");
      for (const d of (sp ? sp.items : [])) {
        if (d.depth > -0.20) continue;
        out.push({ kind: "dd20", label: "S&P 500 drawdown", start: d.peak, end: d.trough,
                   text: "S&P 500 drawdown " + (d.depth * 100).toFixed(0) + "%<br>peak " + d.peak +
                         " → trough " + d.trough + (d.recovery ? "<br>recovered " + d.recovery : "<br>not recovered"),
                 });
      }
    }
    return out;
  }

  // ISO min/max over the chart's own (non-overlay) x data, so spans never stretch the axis.
  function dataRange(traces) {
    let lo = null, hi = null;
    for (const t of traces) {
      const xs = t.x;
      if (!xs || !xs.length || typeof xs[0] !== "string") continue;
      const a = xs[0], b = xs[xs.length - 1];
      if (lo === null || a < lo) lo = a;
      if (hi === null || b > hi) hi = b;
    }
    return [lo, hi];
  }

  let _H = 600;
  function stripFrac(opts) { return (opts.stripPx || 26) / _H; }

  // Union of the chart's y-axis domains (paper coords): spans must not leave the plot area.
  function plotDomain(layout) {
    let lo = null, hi = null;
    for (const k of Object.keys(layout)) {
      if (!/^yaxis\d*$/.test(k) || k === "yaxis90") continue;
      const d = layout[k] && layout[k].domain;
      if (!d) continue;
      lo = lo === null ? d[0] : Math.min(lo, d[0]);
      hi = hi === null ? d[1] : Math.max(hi, d[1]);
    }
    return lo === null ? [0, 1] : [lo, hi];
  }

  function layer(opts, traces, dom) {
    const shapes = [], x = [], text = [];
    const strip = !!opts.strip;   // heatmap mode: thin strip track above the plot, no rectangles over the data
    const [lo, hi] = dataRange(traces);
    for (let it of items()) {
      const st = STYLE[it.kind];
      if (lo !== null) {
        if ((it.end || it.start) < lo || it.start > hi) continue;
        if (it.end) it = Object.assign({}, it, { start: it.start < lo ? lo : it.start, end: it.end > hi ? hi : it.end });
      }
      if (it.end) {
        if (strip) {
          shapes.push({ type: "rect", xref: "x", yref: "y90", x0: it.start, x1: it.end, y0: 0.1, y1: 0.9,
                        fillcolor: st.strip || st.fill, line: { width: 0 } });
          for (const d of [it.start, it.end]) {
            shapes.push({ type: "line", xref: "x", yref: "paper", x0: d, x1: d, y0: 0, y1: 1 - stripFrac(opts),
                          line: { color: "rgba(40,40,40,0.35)", width: 0.7, dash: "dot" } });
          }
        } else {
          shapes.push({ type: "rect", xref: "x", yref: "paper", x0: it.start, x1: it.end, y0: 0, y1: 1,
                        fillcolor: st.fill, line: { width: 0 }, layer: "below" });
          const sh = shapes[shapes.length - 1]; sh.y0 = dom[0]; sh.y1 = dom[1];
        }
        // several hover anchors along the span so the label is easy to hit
        const a = dayMs(it.start), b = dayMs(it.end);
        const n = Math.max(2, Math.min(12, Math.round((b - a) / 86400000 / 20) + 2));
        for (let i = 0; i < n; i++) { x.push(iso(a + (b - a) * i / (n - 1))); text.push(it.text); }
      } else {
        if (strip) {
          shapes.push({ type: "line", xref: "x", yref: "y90", x0: it.start, x1: it.start, y0: 0, y1: 1,
                        line: { color: "rgba(40,40,40,0.8)", width: 1.2 } });
        } else {
          shapes.push({ type: "line", xref: "x", yref: "paper", x0: it.start, x1: it.start, y0: 0, y1: 1,
                        line: { color: st.line, width: 1, dash: "dot" }, layer: "below" });
          const sh = shapes[shapes.length - 1]; sh.y0 = dom[0]; sh.y1 = dom[1];
        }
        x.push(it.start); text.push(it.text);
      }
    }
    const axisKey = "yaxis90";
    const trace = {
      type: "scatter", mode: "markers", x, y: x.map(() => (strip ? 0.5 : 0.985)), yaxis: "y90",
      marker: { size: 9, opacity: 0, color: "#000" }, text, hovertemplate: "%{text}<extra></extra>",
      showlegend: false, name: "events", cliponaxis: false,
    };
    const axis = { overlaying: opts.baseAxis || "y", range: [0, 1], visible: false,
                   fixedrange: true, showgrid: false, zeroline: false };
    if (strip) { delete axis.overlaying; axis.domain = [1 - stripFrac(opts), 1]; }
    return { shapes, trace: x.length ? trace : null, axisKey, axis };
  }

  function render(divId) {
    const r = registry.get(divId);
    const el = document.getElementById(divId);
    if (!r || !el) return Promise.resolve();
    _H = r.layout.height || 600;
    const L = layer(r.opts, r.traces, plotDomain(r.layout));
    const layout = Object.assign({}, r.layout, { shapes: L.shapes.concat(r.layout.shapes || []) });
    const traces = r.traces.slice();
    if (r.opts.strip) {
      layout[L.axisKey] = L.axis;
      layout.yaxis = Object.assign({}, r.layout.yaxis, { domain: [0, 1 - stripFrac(r.opts)] });
    }
    if (L.trace) {
      layout[L.axisKey] = L.axis;
      traces.push(L.trace);
    }
    layout.uirevision = layout.uirevision || "keep";
    return Plotly.react(el, traces, layout, Object.assign({ responsive: true, displaylogo: false }, r.opts.config || {}));
  }

  window.WVOverlays = {
    state,
    unplot(divId) {
      registry.delete(divId);
      const el = document.getElementById(divId);
      if (el && window.Plotly) { try { Plotly.purge(el); } catch (e) { /* ignore */ } }
    },
    plot(divId, traces, layout, opts) {
      registry.set(divId, { traces, layout, opts: opts || {} });
      return ready.then(() => render(divId));
    },
    mount(sel) {
      const box = typeof sel === "string" ? document.querySelector(sel) : sel;
      if (!box) return;
      box.classList.add("overlay-controls");
      box.innerHTML = "<strong>Mark on charts:</strong>";
      for (const k of KINDS) {
        const lab = document.createElement("label");
        const cb = document.createElement("input");
        cb.type = "checkbox"; cb.checked = state[k.id];
        cb.addEventListener("change", () => {
          state[k.id] = cb.checked;
          try { localStorage.setItem(KEY, JSON.stringify(state)); } catch (e) { /* ignore */ }
          registry.forEach((_, id) => render(id));
        });
        lab.appendChild(cb);
        lab.appendChild(document.createTextNode(" " + k.label));
        box.appendChild(lab);
      }
    },
  };
})();
