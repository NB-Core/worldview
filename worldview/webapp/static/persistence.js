/* Persistence page — display-only. Data: /api/persistence.json, /api/persistence_prices.json */
(function () {
  "use strict";
  const $ = id => document.getElementById(id);
  const CAT_ORDER = ["valuation", "sentiment", "breadth", "macro", "geo", "energy"];
  const CAT_LABEL = { valuation: "Valuation", sentiment: "Sentiment", breadth: "Breadth", macro: "Macro", geo: "Geopolitics", energy: "Energy" };
  const RED = "192,57,43", BLUE = "26,108,176", PURPLE = "108,52,131";
  const PALETTE = ["#1a6cb0", "#c0392b", "#2e7d32", "#8e44ad", "#d68910", "#16a085", "#5d6d7e", "#a04000", "#2874a6", "#7d3c98"];
  const DEFAULT_IDS = ["us_market_cap_gdp", "shiller_cape_us", "vix", "aaii_bull_bear_spread", "xlk_xlu_ratio", "gpr_daily"];
  const LS_KEY = "wv_persistence_ids";
  let P = null;

  // ── helpers ───────────────────────────────────────────────────────────────
  const fmtInt = n => Math.round(n).toLocaleString("en-US");
  function fmtDur(d) { return d > 365 ? fmtInt(d) + " d (" + (d / 365.25).toFixed(1) + " y)" : fmtInt(d) + " d"; }
  function fmtPct(f) { return f == null ? "—" : (f >= 0 ? "+" : "") + (f * 100).toFixed(1) + "%"; }
  function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
  function trunc(t, n) {
    if (t.length <= n) return t;
    const head = t.slice(0, n), k = head.lastIndexOf(" ");
    return (k >= n * 0.5 ? head.slice(0, k) : head).replace(/[ ,:;\-\u2014]+$/, "") + "\u2026";
  }
  function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* ignore */ } }
  const metricsById = () => Object.fromEntries(P.metrics.map(m => [m.id, m]));
  const mlabel = m => m.label + (m.transform === "yoy_return" ? " (1Y return)" : "");

  // Stacked subplots sharing ONE x axis (zoom one = zoom all).
  // panel: {title, traces, yrange, ytitle, shapes (use yref:"PANEL"), tickvals}
  function stacked(divId, panels, opts) {
    opts = opts || {};
    const per = opts.panelHeight || 120, gapPx = 22, top = opts.legend ? 58 : 8, bottom = 38;
    const H = top + bottom + panels.length * per + (panels.length - 1) * gapPx;
    const ph = per / H, gap = gapPx / H;
    const layout = { height: H, margin: { l: 56, r: 16, t: top, b: bottom }, showlegend: !!opts.legend,
                     hovermode: "closest", shapes: [], annotations: [], legend: { orientation: "h", x: 0, y: 1, yanchor: "bottom" } };
    const traces = [];
    panels.forEach((p, i) => {
      const suf = i === 0 ? "" : String(i + 1), ref = "y" + suf;
      const hi = 1 - (top / H) - i * (ph + gap), lo = hi - ph;
      layout["yaxis" + suf] = Object.assign({ domain: [lo, hi], anchor: "x", range: p.yrange, zeroline: false,
                                              title: p.ytitle ? { text: p.ytitle, font: { size: 10 } } : undefined,
                                              tickvals: p.tickvals, fixedrange: true, tickfont: { size: 10 } }, p.yaxis || {});
      p.traces.forEach(t => traces.push(Object.assign({}, t, { xaxis: "x", yaxis: ref })));
      (p.shapes || []).forEach(sh => layout.shapes.push(Object.assign({}, sh, { yref: sh.yref === "PANEL" ? ref : (sh.yref === "PANELD" ? ref + " domain" : sh.yref) })));
      layout.annotations.push({ xref: "paper", yref: "paper", x: 0.004, y: hi - 0.004, xanchor: "left", yanchor: "top",
                                text: esc(p.title), showarrow: false, font: { size: 11, color: "#333" },
                                bgcolor: "rgba(255,255,255,0.75)" });
    });
    layout.xaxis = { anchor: "y" + (panels.length === 1 ? "" : String(panels.length)), type: "date", showgrid: true,
                     gridcolor: "#eee", rangeslider: { visible: false } };
    return WVOverlays.plot(divId, traces, layout, { baseAxis: "y" });
  }

  function episodeShapes(episodes, color, ongoingAlpha, alpha, extra) {
    return (episodes || []).map(e => Object.assign({
      type: "rect", xref: "x", yref: "PANELD", x0: e.start, x1: e.exit || e.end, y0: 0, y1: 1,
      fillcolor: "rgba(" + color + "," + (e.ongoing ? ongoingAlpha : alpha) + ")", line: { width: 0 }, layer: "below",
    }, extra || {}));
  }
  const ordinal = (n) => {
    const m100 = n % 100, m10 = n % 10;
    const suf = (m100 >= 11 && m100 <= 13) ? "th" : m10 === 1 ? "st" : m10 === 2 ? "nd" : m10 === 3 ? "rd" : "th";
    return n + suf;
  };
  const hline = (y, color, dash, w) => ({ type: "line", xref: "paper", yref: "PANEL", x0: 0, x1: 1, y0: y, y1: y,
                                          line: { color: color, width: w || 1, dash: dash } });

  // ── Running now ───────────────────────────────────────────────────────────
  function runningRows() {
    return P.metrics.filter(m => m.current).map(m => {
      const c = m.current, o = c.outlook || { forward: {} };
      const fwd = h => (o.forward && o.forward[h]) || { median: null, n: 0 };
      return { id: m.id, m, c, label: mlabel(m), category: m.category, side: c.side, since: c.start,
        duration: c.duration_days, drank: c.duration_rank == null ? -1 : c.duration_rank, erank: c.excess_rank == null ? -1 : c.excess_rank,
        peak: c.peak, remaining: o.median_remaining_days == null ? -1 : o.median_remaining_days,
        f91: fwd("91").median, f182: fwd("182").median, f365: fwd("365").median, fwd, o };
    });
  }
  function rankCell(rank, n, word) {
    if (!n) return '<span class="dim">first episode</span>';
    const thin = n < 3 ? '<span class="thin" title="Fewer than 3 prior episodes: very thin comparison">thin</span>' : "";
    return word + " " + Math.round(rank) + "% of " + n + " prior episode" + (n === 1 ? "" : "s") + thin;
  }
  function fwdCell(f) {
    return f.median == null ? '<span class="dim">—</span>' : fmtPct(f.median) + '<span class="sub">n=' + f.n + "</span>";
  }
  let sortKey = "drank", sortDir = -1, runRows = [];
  function renderRunning() {
    const tb = document.querySelector("#running-table tbody");
    if (!runRows.length) { tb.innerHTML = '<tr><td colspan="12" class="dim">No indicator is currently in an extreme zone (or no data).</td></tr>'; return; }
    const k = sortKey, dir = sortDir;
    const rows = runRows.slice().sort((a, b) => {
      let x = a[k], y = b[k];
      if (typeof x === "string") { const r = x.localeCompare(y); if (r) return r * dir; }
      else { x = x == null ? -Infinity : x; y = y == null ? -Infinity : y; if (x !== y) return (x < y ? -1 : 1) * dir; }
      return b.duration - a.duration;
    });
    const sel = new Set(currentIds());
    tb.innerHTML = rows.map(r => {
      const o = r.o;
      const rem = o.median_remaining_days == null ? '<span class="dim">—</span>'
        : fmtDur(o.median_remaining_days) + '<span class="sub">n=' + o.n + "</span>";
      return '<tr data-id="' + esc(r.id) + '"' + (sel.has(r.id) ? ' class="added"' : "") + ">" +
        '<td><a href="/metric/' + encodeURIComponent(r.id) + '">' + esc(r.m.label) + "</a>" +
        (r.m.transform === "yoy_return" ? '<span class="tnote">1Y return</span>' : "") +
        (r.m.stale ? '<span class="stale-note" title="Last observation is older than this metric\'s maximum age">stale since ' + esc(r.m.last_date || "?") + "</span>" : "") + "</td>" +
        "<td>" + esc(CAT_LABEL[r.category] || r.category) + "</td>" +
        '<td class="side-' + r.side + '">' + (r.side === "high" ? "High" : "Low") + "</td>" +
        "<td>" + esc(r.since) + "</td>" +
        '<td class="num">' + fmtDur(r.duration) + "</td>" +
        "<td>" + rankCell(r.c.duration_rank, r.c.duration_rank_n, "longer than") + "</td>" +
        "<td>" + rankCell(r.c.excess_rank, r.c.excess_rank_n, "above") + "</td>" +
        '<td class="num">' + (r.peak == null ? "—" : r.peak.toFixed(0)) + "</td>" +
        "<td>" + rem + "</td><td>" + fwdCell(r.fwd("91")) + "</td><td>" + fwdCell(r.fwd("182")) + "</td><td>" + fwdCell(r.fwd("365")) + "</td></tr>";
    }).join("");
    document.querySelectorAll("#running-table th").forEach(th => {
      th.classList.toggle("sort-asc", th.dataset.key === sortKey && sortDir === 1);
      th.classList.toggle("sort-desc", th.dataset.key === sortKey && sortDir === -1);
    });
  }
  function initRunning() {
    runRows = runningRows();
    document.querySelectorAll("#running-table th").forEach(th => th.addEventListener("click", () => {
      const key = th.dataset.key;
      if (sortKey === key) sortDir = -sortDir; else { sortKey = key; sortDir = (key === "label" || key === "category" || key === "side" || key === "since") ? 1 : -1; }
      renderRunning();
    }));
    document.querySelector("#running-table tbody").addEventListener("click", ev => {
      if (ev.target.closest("a")) return;
      const tr = ev.target.closest("tr[data-id]");
      if (!tr) return;
      const ids = currentIds();
      if (!ids.includes(tr.dataset.id)) setIds(ids.concat([tr.dataset.id]));
      $("compare").scrollIntoView({ behavior: "smooth", block: "center" });
    });
    renderRunning();
  }

  // ── Heatmap ───────────────────────────────────────────────────────────────
  function initHeatmap() {
    const H = P.heatmap, el = $("heatmap");
    if (!H.rows.length) { el.innerHTML = '<p class="dim" style="padding:24px">No data.</p>'; return; }
    const ylab = H.rows.map(r => r.label + (r.transform === "yoy_return" ? " (1Y return)" : ""));
    const ytxt = ylab.map((t, i) => {
      const short = esc(trunc(t, 44));
      return H.rows[i].stale || (metricsById()[H.rows[i].id] || {}).stale ? '<span style="color:#aaa">' + short + "</span>" : short;
    });
    const ypos = ylab.map((_, i) => i);
    const shapes = [], ann = [];
    let start = 0;
    H.rows.forEach((r, i) => {
      const last = i === H.rows.length - 1 || H.rows[i + 1].category !== r.category;
      if (last) {
        ann.push({ xref: "paper", yref: "y", x: 1.004, y: (start + i) / 2, xanchor: "left", yanchor: "middle", showarrow: false,
                   text: "<b>" + esc(CAT_LABEL[r.category] || r.category) + "</b>", font: { size: 10, color: "#555" } });
        if (i < H.rows.length - 1) shapes.push({ type: "line", xref: "paper", yref: "y", x0: 0, x1: 1, y0: i + 0.5, y1: i + 0.5, line: { color: "#fff", width: 4 } });
        start = i + 1;
      }
    });
    const rowH = 15;
    const h = H.rows.length * rowH + 90;
    el.style.height = h + "px";
    const trace = { type: "heatmap", x: H.dates, y: ypos, text: ylab.map(t => H.dates.map(() => esc(t))), z: H.rows.map(r => r.z), zmin: 0, zmax: 100, hoverongaps: false,
      colorscale: [[0, "#2166ac"], [0.25, "#92c5de"], [0.5, "#f7f7f7"], [0.75, "#f4a582"], [1, "#b2182b"]],
      colorbar: { title: { text: "pct", side: "top" }, thickness: 10, len: 0.25, y: 1, yanchor: "top", x: 1.06, tickvals: [0, 50, 100] },
      hovertemplate: "%{text}<br>%{x|%Y-%m-%d}<br>percentile %{z:.0f}<extra></extra>" };
    const layout = { height: h, margin: { l: 290, r: 120, t: 6, b: 34 }, shapes, annotations: ann,
      yaxis: { tickmode: "array", tickvals: ypos, ticktext: ytxt, range: [H.rows.length - 0.5, -0.5],
               tickfont: { size: 10 }, automargin: false, fixedrange: true, showgrid: false, zeroline: false },
      xaxis: { type: "date" } };
    WVOverlays.plot("heatmap", [trace], layout, { baseAxis: "y", strip: true, stripPx: 26 });
  }

  // ── Compare ───────────────────────────────────────────────────────────────
  let selIds = [];
  function currentIds() { return selIds; }
  function setIds(ids, noPersist) {
    const known = metricsById();
    selIds = ids.filter(i => known[i]);
    // keep picker order (category, then payload order) for stable stacking
    const order = P.metrics.map(m => m.id);
    selIds.sort((a, b) => order.indexOf(a) - order.indexOf(b));
    if (!noPersist) {
      lsSet(LS_KEY, selIds.join(","));
      try {
        const u = new URL(location.href);
        if (selIds.length) u.searchParams.set("ids", selIds.join(",")); else u.searchParams.delete("ids");
        history.replaceState(null, "", u);
      } catch (e) { /* ignore */ }
    }
    document.querySelectorAll("#pick-list input").forEach(cb => { cb.checked = selIds.includes(cb.value); });
    renderCompare();
    renderRunning();
  }
  function initPicker() {
    const by = {};
    P.metrics.forEach(m => { (by[m.category] = by[m.category] || []).push(m); });
    const cats = CAT_ORDER.filter(c => by[c]).concat(Object.keys(by).filter(c => !CAT_ORDER.includes(c)));
    $("pick-list").innerHTML = cats.map(c =>
      '<div class="pick-group" data-cat="' + esc(c) + '"><h4>' + esc(CAT_LABEL[c] || c) + "</h4>" +
      by[c].map(m => '<label' + (m.stale ? ' class="stale" title="stale since ' + esc(m.last_date || "?") + '"' : "") + ' data-text="' + esc((mlabel(m) + " " + m.id).toLowerCase()) + '"><input type="checkbox" value="' + esc(m.id) + '"> <span>' +
        esc(mlabel(m)) + "</span></label>").join("") + "</div>").join("");
    $("pick-list").addEventListener("change", ev => {
      const cb = ev.target; if (!cb.value) return;
      setIds(cb.checked ? selIds.concat([cb.value]) : selIds.filter(i => i !== cb.value));
    });
    $("pick-filter").addEventListener("input", () => {
      const q = $("pick-filter").value.trim().toLowerCase();
      document.querySelectorAll("#pick-list .pick-group").forEach(g => {
        let any = false;
        g.querySelectorAll("label").forEach(l => { const v = !q || l.dataset.text.includes(q); l.style.display = v ? "" : "none"; any = any || v; });
        g.style.display = any ? "" : "none";
      });
    });
    $("pick-clear").addEventListener("click", () => setIds([]));
    $("pick-defaults").addEventListener("click", () => setIds(DEFAULT_IDS));
    let ids = null;
    try { const q = new URL(location.href).searchParams.get("ids"); if (q) ids = q.split(",").filter(Boolean); } catch (e) { /* ignore */ }
    if (!ids) { const s = lsGet(LS_KEY); if (s !== null && s !== "") ids = s.split(","); }
    if (!ids || !ids.length) ids = DEFAULT_IDS;
    setIds(ids, true);
  }
  function renderCompare() {
    const el = $("compare"), by = metricsById();
    if (!selIds.length) {
      WVOverlays.unplot("compare");
      el.style.height = "120px";
      el.innerHTML = '<p class="dim" style="padding:24px">Select indicators on the left, or click a row in &ldquo;Running now&rdquo;.</p>';
      return;
    }
    if (el.firstElementChild && el.firstElementChild.tagName === "P") el.innerHTML = "";
    const panels = selIds.map(id => {
      const m = by[id];
      const shapes = episodeShapes(m.episodes.filter(e => e.side === "high"), RED, 0.30, 0.13)
        .concat(episodeShapes(m.episodes.filter(e => e.side === "low"), BLUE, 0.30, 0.13));
      shapes.push(hline(m.enter_high, "rgba(" + RED + ",0.7)", "dot"), hline(m.exit_high, "rgba(" + RED + ",0.4)", "dash"),
                  hline(m.enter_low, "rgba(" + BLUE + ",0.7)", "dot"), hline(m.exit_low, "rgba(" + BLUE + ",0.4)", "dash"));
      return { title: mlabel(m) + (m.current ? "  —  " + m.current.side + " for " + fmtDur(m.current.duration_days) : ""),
        yrange: [0, 100], tickvals: [0, 50, 100], shapes,
        traces: [{ type: "scatter", mode: "lines", x: m.dates, y: m.pct, line: { color: "#222", width: 1.3 }, name: m.id,
                   hovertemplate: esc(m.label) + "<br>%{x|%Y-%m-%d}<br>percentile %{y:.0f}<extra></extra>" }] };
    });
    stacked("compare", panels, { panelHeight: 110 });
  }

  // ── Special indicators ────────────────────────────────────────────────────
  function initCurve() {
    const cs = P.curve_inversion || [];
    if (!cs.length) { $("curve").innerHTML = '<p class="dim" style="padding:24px">No curve data.</p>'; $("curve").style.height = "80px"; return; }
    const lines = cs.map(c => {
      const cur = c.current, last = cur.last_episode;
      if (!cur.inverted && !last) return "<div><strong>" + esc(c.label) + ":</strong> no inversion in the sample.</div>";
      if (cur.inverted) return "<div><strong>" + esc(c.label) + ":</strong> inverted for " + fmtDur(cur.days_inverted) + ".</div>";
      return "<div><strong>" + esc(c.label) + ":</strong> positive again for " + fmtDur(cur.days_since_last_end || 0) +
        "; last inversion lasted " + fmtDur(last.duration_days) + " (" + esc(last.start) + " \u2192 " + esc(last.end) + ").</div>";
    });
    $("curve-text").innerHTML = lines.join("");
    const shapes = [hline(0, "#444", "solid", 1)];
    const traces = cs.map((c, i) => {
      episodeShapes(c.episodes, PURPLE, 0.22, 0.12).forEach(s => shapes.push(s));
      return { type: "scatter", mode: "lines", x: c.dates, y: c.values, name: c.label, line: { color: PALETTE[i], width: 1.4 },
               hovertemplate: esc(c.label) + "<br>%{x|%Y-%m-%d}<br>%{y:.2f} pp<extra></extra>" };
    });
    stacked("curve", [{ title: "Yield-curve spread (pp)  —  purple = inverted", traces, shapes, ytitle: "pp", yrange: undefined }],
      { panelHeight: 300, legend: true });
  }

  function initSyndrome() {
    const S = P.syndrome;
    if (!S) { $("syn-def").textContent = "Not enough data."; $("syndrome").style.height = "60px"; return; }
    $("syn-def").textContent = S.definition;
    const last = S.count.length - 1, avail = S.available[last];
    $("syn-text").innerHTML = "<div><strong>Now:</strong> " + S.current.count + " of " + avail + " signals on, unchanged for " +
      fmtDur(S.current.days_in_state) + ".</div>";
    const stepTrace = (y, name, color, fill) => ({ type: "scatter", mode: "lines", x: S.dates, y, name,
      line: { shape: "hv", color, width: 1.3 }, fill: fill ? "tozeroy" : undefined, fillcolor: fill ? color + "33" : undefined,
      hovertemplate: name + "<br>%{x|%Y-%m-%d}<br>%{y}<extra></extra>" });
    const lane = (key, name, color) => ({ title: name, yrange: [0, 1.15], tickvals: [0, 1], traces: [stepTrace(S[key].map(b => (b ? 1 : 0)), name, color, true)] });
    const panels = [{ title: "Signals on (count, 0–3)", yrange: [-0.1, 3.3], tickvals: [0, 1, 2, 3],
      shapes: episodeShapes(S.episodes, RED, 0.3, 0.15),
      traces: [stepTrace(S.count, "count", "#222", false)] },
      lane("overvalued", "Overvalued (CAPE pct ≥ 80)", PALETTE[0]),
      lane("overbought", "Overbought (S&P vs 200-obs avg)", PALETTE[4]),
      lane("overbullish", "Overbullish (AAII 4-wk avg)", PALETTE[1])];
    stacked("syndrome", panels, { panelHeight: 80 });
  }

  function initAccel() {
    const A = P.acceleration || [];
    if (!A.length) { $("accel").innerHTML = '<p class="dim" style="padding:24px">No data.</p>'; $("accel").style.height = "80px"; return; }
    const traces = A.map((a, i) => ({ type: "scatter", mode: "lines", x: a.dates, y: a.tstat, name: a.label,
      line: { color: PALETTE[i % PALETTE.length], width: 1.2 },
      hovertemplate: esc(a.label) + "<br>%{x|%Y-%m-%d}<br>curvature t-stat %{y:.1f}<extra></extra>" }));
    const shapes = [hline(2, "#c0392b", "dot"), hline(-2, "#1a6cb0", "dot"), hline(0, "#888", "solid", 0.6)];
    stacked("accel", [{ title: "Curvature t-statistic of log-price (±2 = reference only)", traces, shapes, ytitle: "t-stat" }],
      { panelHeight: 340, legend: true });
  }

  function initRunups() {
    const R = P.run_ups || [], sel = $("runup-sel");
    if (!R.length) { $("runups").innerHTML = '<p class="dim" style="padding:24px">No data.</p>'; $("runups").style.height = "80px"; return; }
    sel.innerHTML = '<option value="__all">All series</option>' + R.map(r => '<option value="' + esc(r.id) + '">' + esc(r.label) + "</option>").join("");
    const draw = () => {
      const pick = sel.value, shapes = [hline(2, "#c0392b", "dash", 2)], traces = [];
      R.forEach((r, i) => {
        if (pick !== "__all" && pick !== r.id) return;
        const col = PALETTE[i % PALETTE.length];
        traces.push({ type: "scatter", mode: "lines", x: r.dates, y: r.ret.map(v => (v == null ? null : 1 + v)), customdata: r.ret.map(v => (v == null ? null : v * 100)), name: r.label,
          line: { color: col, width: 1.2 }, hovertemplate: esc(r.label) + "<br>%{x|%Y-%m-%d}<br>2y return %{customdata:+.0f}%<extra></extra>" });
        const rgb = col.length === 7 ? [1, 3, 5].map(k => parseInt(col.slice(k, k + 2), 16)).join(",") : RED;
        const a = pick === "__all" ? 0.07 : 0.18;
        episodeShapes(r.episodes, rgb, a * 1.6, a).forEach(s => shapes.push(s));
      });
      stacked("runups", [{ title: "Trailing 2-year return (log scale)  \u2014  dashed = +100%", traces, shapes,
        yaxis: { type: "log", tickvals: [0.25, 0.5, 1, 2, 4, 11, 31], ticktext: ["\u221275%", "\u221250%", "0%", "+100%", "+300%", "+1000%", "+3000%"], tickfont: { size: 10 }, showgrid: true, gridcolor: "#eee" } }],
        { panelHeight: 340, legend: true });
    };
    sel.addEventListener("change", draw);
    draw();
  }

  function initBreadth() {
    const B = P.breadth || [], sel = $("breadth-sel");
    if (!B.length) { $("breadth").innerHTML = '<p class="dim" style="padding:24px">No data.</p>'; $("breadth").style.height = "80px"; return; }
    const fields = []; B.forEach(b => { if (!fields.some(f => f.id === b.field)) fields.push({ id: b.field, label: b.field_label }); });
    sel.innerHTML = fields.map(f => '<option value="' + esc(f.id) + '">' + esc(f.label) + "</option>").join("");
    const BL = { valuation: "Valuation", sentiment: "Sentiment", macro_risk: "Macro / risk" };
    const M = P.method || {};
    const thr = M.breadth_threshold != null ? M.breadth_threshold : 75;
    const shr = M.breadth_share != null ? M.breadth_share : 0.5;
    const thrTxt = ordinal(+thr.toFixed(1)), shrTxt = +(shr * 100).toFixed(1);
    const bn = $("breadth-note");
    if (bn) bn.textContent = "Share of a field\u2019s block metrics at or above the " + thrTxt + " (risk-oriented) percentile. Shaded where the share was above " + shrTxt + "%.";
    const draw = () => {
      const panels = B.filter(b => b.field === sel.value).map((b, i) => ({
        title: (BL[b.block] || b.block) + " — share of metrics ≥ " + thrTxt + " pct" + (b.current ? "  (above " + shrTxt + "% for " + fmtDur(b.current.duration_days) + ")" : ""),
        yrange: [0, 100], tickvals: [0, 50, 100], ytitle: "%",
        shapes: episodeShapes(b.episodes, RED, 0.28, 0.12).concat([hline(shr * 100, "#888", "dot")]),
        traces: [{ type: "scatter", mode: "lines", x: b.dates, y: b.share.map(v => (v == null ? null : v * 100)), customdata: b.n,
          line: { color: PALETTE[i % PALETTE.length], width: 1.4, shape: "hv" }, name: b.block,
          hovertemplate: (BL[b.block] || b.block) + "<br>%{x|%Y-%m-%d}<br>%{y:.0f}% of %{customdata} metrics<extra></extra>" }] }));
      stacked("breadth", panels, { panelHeight: 120 });
    };
    sel.addEventListener("change", draw);
    draw();
  }

  // ── Drawdowns ─────────────────────────────────────────────────────────────
  async function initDrawdowns() {
    const wrap = $("dd-wrap"), dds = P.drawdowns || [];
    if (!dds.length) { wrap.innerHTML = '<p class="dim">No price data.</p>'; return; }
    let prices = {};
    try {
      const r = await fetch("/api/persistence_prices.json?ids=" + dds.map(d => d.id).join(","));
      (await r.json()).series.forEach(s => { prices[s.id] = s; });
    } catch (e) { /* tables only */ }
    wrap.innerHTML = dds.map((d, i) => {
      const first = prices[d.id] && prices[d.id].dates[0];
      const rows = d.items.map(x => "<tr><td>" + esc(x.peak) +
        (first && x.peak === first ? ' <span class="dim">(start of data \u2014 actual peak may be earlier)</span>' : "") + "</td><td>" + esc(x.trough) + "</td><td>" +
        (x.recovery ? esc(x.recovery) : '<span class="dim">not recovered</span>') + '</td><td class="num">' +
        (x.depth * 100).toFixed(1) + "%</td><td>" + (x.bear ? "bear (≥20%)" : "correction") + "</td></tr>").join("");
      return '<div class="dd-block"><h3>' + esc(d.label) + '</h3><div id="dd-chart-' + i + '" class="chart" style="height:340px"></div>' +
        '<div class="table-scroll" style="margin-top:8px"><table><thead><tr><th>Peak</th><th>Trough</th><th>Recovery</th><th class="num">Depth</th><th>Type</th></tr></thead><tbody>' +
        (rows || '<tr><td colspan="5" class="dim">No drawdown of 10% or more.</td></tr>') + "</tbody></table></div></div>";
    }).join("");
    dds.forEach((d, i) => {
      const s = prices[d.id];
      if (!s) { $("dd-chart-" + i).style.display = "none"; return; }
      const at = {}; s.dates.forEach((dt, k) => { at[dt] = s.values[k]; });
      const pk = d.items.map(x => x.peak), tr = d.items.map(x => x.trough);
      const traces = [
        { type: "scatter", mode: "lines", x: s.dates, y: s.values, name: d.label, line: { color: "#333", width: 1.1 },
          hovertemplate: esc(d.label) + "<br>%{x|%Y-%m-%d}<br>%{y:,.1f}<extra></extra>" },
        { type: "scatter", mode: "markers", x: pk, y: pk.map(x => at[x]), name: "Peak", marker: { symbol: "triangle-down", size: 10, color: "#c0392b" },
          text: d.items.map(x => "peak " + x.peak + "<br>depth " + (x.depth * 100).toFixed(1) + "%"), hovertemplate: "%{text}<extra></extra>" },
        { type: "scatter", mode: "markers", x: tr, y: tr.map(x => at[x]), name: "Trough", marker: { symbol: "triangle-up", size: 10, color: "#2e7d32" },
          text: d.items.map(x => "trough " + x.trough + "<br>depth " + (x.depth * 100).toFixed(1) + "%" + (x.recovery ? "<br>recovered " + x.recovery : "<br>not recovered")),
          hovertemplate: "%{text}<extra></extra>" },
      ];
      WVOverlays.plot("dd-chart-" + i, traces, { height: 340, margin: { l: 56, r: 16, t: 8, b: 38 }, showlegend: true,
        legend: { orientation: "h", y: 1.08 }, yaxis: { type: "log", tickformat: ",.0f", exponentformat: "none", title: { text: "price (log)", font: { size: 10 } } }, xaxis: { type: "date" } },
        { baseAxis: "y" });
    });
  }

  // ── boot ──────────────────────────────────────────────────────────────────
  async function boot() {
    WVOverlays.mount("#overlay-toggles");
    try {
      const r = await fetch("/api/persistence.json");
      if (!r.ok) throw new Error("HTTP " + r.status);
      P = await r.json();
    } catch (e) {
      const box = $("p-error"); box.hidden = false; box.textContent = "Could not load persistence data: " + e.message; return;
    }
    $("p-asof").textContent = P.asof || "no data";
    if (P.error) {
      const box = $("p-error"); box.hidden = false; box.textContent = "Database problem: " + P.error;
    } else if (!P.metrics.length) {
      const box = $("p-error"); box.hidden = false; box.textContent = "No data in the database yet — run a snapshot first.";
    }
    initPicker();
    initRunning();
    initHeatmap();
    initCurve(); initSyndrome(); initAccel(); initRunups(); initBreadth();
    initDrawdowns();
  }
  boot();
})();
