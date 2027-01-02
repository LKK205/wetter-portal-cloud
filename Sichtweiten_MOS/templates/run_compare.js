(() => {
  const RUN_COLORS = ["#0284c7", "#ea580c", "#16a34a", "#9333ea", "#db2777"];
  const MEAN_COLOR = "#0f172a";

  function escHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function injectStyles() {
    if (document.getElementById("rcSharedStyles")) return;
    const st = document.createElement("style");
    st.id = "rcSharedStyles";
    st.textContent = `
      .compare-toggle-btn {
        display: inline-flex; align-items: center; gap: 6px;
        padding: 5px 11px; border-radius: 8px;
        border: 1px solid var(--border); background: #fff; color: var(--text);
        font-size: 0.8rem; font-weight: 600; cursor: pointer; white-space: nowrap;
        transition: background 0.14s, border-color 0.14s, color 0.14s;
      }
      .compare-toggle-btn:hover { background: #f0f4f8; border-color: #93c5fd; }
      .compare-toggle-btn.active {
        background: var(--accent); color: #fff; border-color: var(--accent);
      }
      .compare-toggle-btn.mean-active {
        background: #0f766e; color: #fff; border-color: #0f766e;
      }
      .compare-toggle-btn.merge-active {
        background: #7c3aed; color: #fff; border-color: #7c3aed;
      }
      html.dark-mode .compare-toggle-btn { background: #162235; border-color: #2c405c; color: #dbe7f5; }
      html.dark-mode .compare-toggle-btn:hover { background: #1e2f47; border-color: #3b82f6; }
      html.dark-mode .compare-toggle-btn.active { background: #2563eb; border-color: #3b82f6; color: #fff; }
      html.dark-mode .compare-toggle-btn.mean-active { background: #0d9488; border-color: #14b8a6; color: #fff; }
      html.dark-mode .compare-toggle-btn.merge-active { background: #7c3aed; border-color: #a78bfa; color: #fff; }

      .compare-bar {
        display: none; flex-wrap: wrap; align-items: center; gap: 8px 10px;
        padding: 8px 12px; border-radius: 10px;
        background: #f0f6ff; border: 1px solid #bfdbfe;
        font-size: 0.8rem; color: var(--text);
      }
      .compare-bar.show { display: flex; }
      .compare-bar.mean-mode { background: #ecfdf5; border-color: #99f6e4; }
      .compare-bar.merge-mode { background: #f5f3ff; border-color: #c4b5fd; }
      html.dark-mode .compare-bar { background: #111f33; border-color: #25436e; color: #e2e8f0; }
      html.dark-mode .compare-bar.mean-mode { background: #0c2626; border-color: #115e59; }
      html.dark-mode .compare-bar.merge-mode { background: #1e1638; border-color: #5b21b6; }

      .compare-bar-title { font-weight: 700; color: #1d4ed8; white-space: nowrap; }
      .compare-bar.mean-mode .compare-bar-title { color: #0f766e; }
      .compare-bar.merge-mode .compare-bar-title { color: #6d28d9; }
      html.dark-mode .compare-bar-title { color: #93c5fd; }
      html.dark-mode .compare-bar.mean-mode .compare-bar-title { color: #5eead4; }
      html.dark-mode .compare-bar.merge-mode .compare-bar-title { color: #c4b5fd; }

      .compare-overlap-badge {
        display: inline-flex; align-items: center; gap: 4px;
        padding: 2px 8px; border-radius: 999px;
        font-size: 0.72rem; font-weight: 600;
        background: rgba(124, 58, 237, 0.12); color: #5b21b6;
        border: 1px solid rgba(124, 58, 237, 0.25);
        white-space: nowrap;
      }
      html.dark-mode .compare-overlap-badge {
        background: rgba(139, 92, 246, 0.22); color: #ddd6fe;
        border-color: rgba(167, 139, 250, 0.35);
      }

      .compare-run-list { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px; }
      .compare-run-chip {
        display: inline-flex; align-items: center; gap: 6px;
        padding: 4px 9px; border-radius: 999px;
        border: 1px solid var(--border); background: #fff; color: var(--text);
        font-size: 0.77rem; font-weight: 500; cursor: pointer; user-select: none;
        transition: border-color 0.14s, background 0.14s, box-shadow 0.14s;
      }
      .compare-run-chip input { margin: 0; cursor: pointer; }
      .compare-run-chip.checked { border-color: #60a5fa; background: #eff6ff; font-weight: 600; }
      .compare-bar.mean-mode .compare-run-chip.checked { border-color: #2dd4bf; background: #f0fdfa; }
      .compare-run-chip.map-primary { box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.25); }
      .compare-run-swatch { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; display: inline-block; }
      .compare-map-pick {
        border: none; background: transparent; color: #2563eb; font-size: 0.7rem;
        font-weight: 700; padding: 1px 5px; border-radius: 4px; cursor: pointer;
      }
      .compare-map-pick:hover { background: rgba(37,99,235,0.12); }
      .compare-map-pick.active { background: #2563eb; color: #fff; }
      html.dark-mode .compare-run-chip { background: #162235; border-color: #2c405c; color: #e2e8f0; }
      html.dark-mode .compare-run-chip.checked { background: #182c47; border-color: #3b82f6; }
      html.dark-mode .compare-bar.mean-mode .compare-run-chip.checked { background: #113636; border-color: #14b8a6; }
      html.dark-mode .compare-map-pick { color: #93c5fd; }
      html.dark-mode .compare-map-pick.active { background: #2563eb; color: #fff; }

      .compare-bar-actions {
        margin-left: auto; display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px;
      }
      .compare-seg {
        display: inline-flex; border: 1px solid var(--border); border-radius: 7px; overflow: hidden; background: #fff;
      }
      .compare-seg button {
        border: none; border-right: 1px solid var(--border); border-radius: 0;
        padding: 3px 8px; font-size: 0.75rem; font-weight: 600; background: transparent; color: var(--text); cursor: pointer;
      }
      .compare-seg button:last-child { border-right: none; }
      .compare-seg button.active { background: var(--accent); color: #fff; }
      .compare-seg button[data-cmap="mean"].active { background: #0f766e; color: #fff; }
      .compare-seg button[data-cmap="merge"].active { background: #7c3aed; color: #fff; }
      html.dark-mode .compare-seg { background: #0f172a; border-color: #2c405c; }
      html.dark-mode .compare-seg button { color: #cbd5e1; border-right-color: #2c405c; }
      html.dark-mode .compare-seg button.active { background: #2563eb; color: #fff; }
      html.dark-mode .compare-seg button[data-cmap="mean"].active { background: #0d9488; color: #fff; }
      html.dark-mode .compare-seg button[data-cmap="merge"].active { background: #7c3aed; color: #fff; }

      .compare-legend-strip {
        display: flex; flex-wrap: wrap; gap: 6px 12px; font-size: 0.73rem;
        color: var(--muted); margin: 2px 0 6px 0;
      }
      .compare-legend-item { display: inline-flex; align-items: center; gap: 5px; }
      .compare-mean-dash {
        width: 14px; height: 0; border-top: 2.5px dashed #0f172a; display: inline-block;
      }
      html.dark-mode .compare-mean-dash { border-top-color: #e2e8f0; }

      .compare-table {
        width: 100%; border-collapse: collapse; margin-top: 8px;
        font-size: 0.75rem; font-variant-numeric: tabular-nums;
      }
      .compare-table th, .compare-table td {
        padding: 4px 6px; border-bottom: 1px solid var(--border); text-align: left;
      }
      .compare-table th { font-weight: 600; color: var(--muted); font-size: 0.71rem; }
      .compare-table td.num, .compare-table th.num { text-align: right; }
      .compare-table tr.compare-mean-row td {
        background: rgba(15, 118, 110, 0.08); font-weight: 700; border-top: 1.5px solid #0f766e;
      }
      html.dark-mode .compare-table tr.compare-mean-row td {
        background: rgba(20, 184, 166, 0.14); border-top-color: #14b8a6;
      }
      .compare-delta-pos { color: #dc2626; font-weight: 700; }
      .compare-delta-neg { color: #2563eb; font-weight: 700; }
      html.dark-mode .compare-delta-pos { color: #f87171; }
      html.dark-mode .compare-delta-neg { color: #60a5fa; }
      .kpi-delta {
        display: inline-block; margin-left: 5px; font-size: 0.74rem; font-weight: 700;
        padding: 1px 5px; border-radius: 5px; vertical-align: middle;
      }
      .kpi-delta.pos { background: rgba(220,38,38,0.12); color: #dc2626; }
      .kpi-delta.neg { background: rgba(37,99,235,0.12); color: #2563eb; }
      .kpi-delta.zero { background: rgba(100,116,139,0.14); color: var(--muted); }
      .kpi-delta.mean { background: rgba(15,118,110,0.14); color: #0f766e; }
      html.dark-mode .kpi-delta.pos { background: rgba(248,113,113,0.18); color: #fca5a5; }
      html.dark-mode .kpi-delta.neg { background: rgba(96,165,250,0.18); color: #93c5fd; }
      html.dark-mode .kpi-delta.mean { background: rgba(20,184,166,0.22); color: #5eead4; }

      /* Multi-Diff Großformat Modal */
      .mdiff-backdrop {
        position: fixed; inset: 0; z-index: 9500;
        background: rgba(15, 23, 42, 0.80);
        display: none; align-items: center; justify-content: center; padding: 14px;
      }
      .mdiff-backdrop.open { display: flex; }
      .mdiff-modal {
        background: var(--panel, #fff); color: var(--text, #1c2733);
        border: 1px solid var(--border, #d8e1eb); border-radius: 14px;
        width: min(1520px, 97vw); max-height: 94vh;
        display: flex; flex-direction: column; overflow: hidden;
        box-shadow: 0 24px 60px rgba(0, 0, 0, 0.35);
      }
      .mdiff-head {
        display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
        padding: 12px 16px; border-bottom: 1px solid var(--border, #d8e1eb);
        background: var(--panel, #fff);
      }
      .mdiff-head h3 { margin: 0; font-size: 1rem; color: var(--text, #1c2733); }
      .mdiff-sub { font-size: 0.78rem; color: var(--muted, #5c6c7d); margin-top: 2px; }
      .mdiff-tools { display: inline-flex; align-items: center; gap: 7px; flex-wrap: wrap; }
      .mdiff-zoom-group {
        display: inline-flex; align-items: center; gap: 3px;
        padding: 2px 4px; border-radius: 8px;
        border: 1px solid var(--border, #d8e1eb); background: var(--bg, #f4f6f9);
      }
      .mdiff-zoom-group button {
        border: none; background: transparent; color: var(--text, #1c2733);
        width: 26px; height: 24px; border-radius: 5px; font-weight: 700; font-size: 0.88rem;
        cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
      }
      .mdiff-zoom-group button:hover:not(:disabled) { background: rgba(37, 99, 235, 0.14); color: #1d4ed8; }
      .mdiff-zoom-group button:disabled { opacity: 0.38; cursor: default; }
      .mdiff-zoom-val {
        font-size: 0.76rem; font-weight: 700; min-width: 38px; text-align: center;
        font-variant-numeric: tabular-nums;
      }
      html.dark-mode .mdiff-backdrop { background: rgba(4, 9, 20, 0.84); }
      html.dark-mode .mdiff-modal {
        background: #111c2e; color: #e2e8f0; border-color: #2c415e;
        box-shadow: 0 28px 68px rgba(0, 0, 0, 0.62);
      }
      html.dark-mode .mdiff-head { background: #132036; border-bottom-color: #24344d; }
      html.dark-mode .mdiff-head h3 { color: #f1f5f9; }
      html.dark-mode .mdiff-sub { color: #94a3b8; }
      html.dark-mode .mdiff-body { background: #0d1626; }
      html.dark-mode .mdiff-panel { background: #0f1a2c; border-color: #263954; }
      html.dark-mode .mdiff-panel-head {
        background: #142238; border-bottom-color: #24344d; color: #e2e8f0;
      }
      html.dark-mode .mdiff-stage { background: #0b1525; }
      html.dark-mode .mdiff-foot { background: #132036; border-top-color: #24344d; color: #e2e8f0; }
      html.dark-mode .mdiff-leg-bar { border-color: rgba(148, 163, 184, 0.35); }
      html.dark-mode .mdiff-leg-ticks { color: #94a3b8; }
      html.dark-mode #mdiffTimeBadge { color: #f1f5f9; }
      html.dark-mode #mdiffLegTitle { color: #e2e8f0; }
      html.dark-mode .mdiff-zoom-group { background: #0f172a; border-color: #2c405c; }
      html.dark-mode .mdiff-zoom-group button { color: #e2e8f0; }
      html.dark-mode .mdiff-zoom-group button:hover:not(:disabled) { background: rgba(59, 130, 246, 0.22); color: #93c5fd; }
      html.dark-mode .mdiff-modal .small-btn { background: #162338; color: #e2e8f0; border-color: #2c405c; }
      html.dark-mode .mdiff-modal .small-btn:hover:not(:disabled) { background: #1e304c; border-color: #3b82f6; }
      html.dark-mode .mdiff-modal .chart-modal-close { background: #162338; color: #e2e8f0; border-color: #2c405c; }
      html.dark-mode .mdiff-modal .chart-modal-close:hover { background: #1e304c; color: #fff; }
      .rc-mean-line { stroke: #0f172a; }
      .rc-mean-dot { fill: #0f172a; }
      .rc-pt-dot { stroke: #ffffff; }
      html.dark-mode .rc-mean-line { stroke: #f8fafc; }
      html.dark-mode .rc-mean-dot { fill: #f8fafc; }
      html.dark-mode .rc-pt-dot { stroke: #111c2e; }
      html.dark-mode .compare-table th { color: #94a3b8; border-bottom-color: #24344d; }
      html.dark-mode .compare-table td { color: #e2e8f0; border-bottom-color: #1e2d44; }

      .mdiff-body {
        padding: 14px 16px; overflow-y: auto; flex: 1;
      }
      .mdiff-grid {
        display: grid; gap: 12px;
        grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
      }
      .mdiff-grid.cols-1 { grid-template-columns: minmax(320px, 920px); justify-content: center; }
      .mdiff-grid.cols-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .mdiff-grid.cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .mdiff-grid.cols-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .mdiff-grid.cols-5 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      @media (max-width: 1020px) {
        .mdiff-grid.cols-2, .mdiff-grid.cols-3, .mdiff-grid.cols-4, .mdiff-grid.cols-5 { grid-template-columns: 1fr; }
      }
      .mdiff-panel {
        border: 1px solid var(--border, #d8e1eb); border-radius: 10px;
        overflow: hidden; background: var(--bg, #f4f6f9);
        display: flex; flex-direction: column;
      }
      .mdiff-panel-head {
        display: flex; align-items: center; justify-content: space-between; gap: 8px;
        padding: 7px 10px; font-size: 0.8rem; font-weight: 600;
        border-bottom: 1px solid var(--border, #d8e1eb); background: var(--panel, #fff);
      }
      .mdiff-stage {
        position: relative; width: 100%; background: #dbe5f0; overflow: hidden;
        cursor: zoom-in; user-select: none; touch-action: none;
      }
      .mdiff-stage.zoomed { cursor: grab; }
      .mdiff-stage.dragging { cursor: grabbing; }
      .mdiff-raster-wrap {
        position: absolute; inset: 0; width: 100%; height: 100%;
        transform-origin: 0 0; pointer-events: none;
      }
      .mdiff-stage.zoomed .mdiff-raster-wrap,
      .mdiff-stage.dragging .mdiff-raster-wrap {
        will-change: transform;
      }
      .mdiff-zoomed-wrap {
        position: absolute; inset: 0; width: 100%; height: 100%;
        display: none; pointer-events: none; z-index: 2;
      }
      .mdiff-zoomed-wrap.show { display: block; }
      .mdiff-raster-wrap img, .mdiff-zoomed-wrap img, .mdiff-stage svg.mdiff-vectors {
        position: absolute; inset: 0; width: 100%; height: 100%; display: block;
        pointer-events: none;
      }
      .mdiff-stage svg.mdiff-vectors { z-index: 3; }
      .mdiff-msg {
        position: absolute; inset: 0; z-index: 4; display: flex; align-items: center; justify-content: center;
        text-align: center; padding: 18px; font-size: 0.84rem; font-weight: 600;
        background: rgba(15, 23, 42, 0.56); color: #f8fafc;
      }
      .mdiff-zoom-hint {
        position: absolute; right: 8px; bottom: 7px; z-index: 3;
        background: rgba(15, 23, 42, 0.62); color: #f8fafc;
        font-size: 0.69rem; padding: 2px 7px; border-radius: 5px;
        pointer-events: none;
      }
      .mdiff-foot {
        padding: 10px 16px; border-top: 1px solid var(--border, #d8e1eb);
        background: var(--panel, #fff);
      }
      .mdiff-leg-bar {
        height: 14px; border-radius: 6px; border: 1px solid var(--border, #d8e1eb); margin: 5px 0 3px 0;
        display: flex; overflow: hidden;
      }
      .mdiff-leg-bin { flex: 1 1 0; height: 100%; }
      .mdiff-leg-bin.neutral { opacity: 0.45; }
      .mdiff-leg-ticks {
        display: flex; justify-content: space-between; font-size: 0.74rem;
        color: var(--muted, #5c6c7d); font-variant-numeric: tabular-nums;
      }
    `;
    document.head.appendChild(st);
  }

  function metricInfo(cmpData, mode) {
    const dec = Number.isFinite(Number(cmpData?.decimals)) ? Number(cmpData.decimals) : 1;
    const unit = cmpData?.unit || "";
    const sym = cmpData?.op === "le" ? "≤" : "≥";
    const thrStr = String(cmpData?.threshold ?? "").replace(".", ",");
    if (mode === "eps_prob") {
      return { key: "eps_prob", label: `Wahrsch. P(${sym} ${thrStr} ${unit})`, unit: "%", diffUnit: "%-Pkt.", dec: 0 };
    }
    const labels = {
      det: "Hauptlauf",
      aicon: "AICON",
      eps_mean: "EPS Mittel",
      eps_p50: "EPS Median (P50)",
      eps_p10: "EPS P10",
      eps_p90: "EPS P90",
      eps_spread: "EPS Spread (P90−P10)",
    };
    const key = (mode === "aicon") ? "det" : (labels[mode] ? mode : "det");
    return { key, label: labels[mode] || labels[key] || "Hauptlauf", unit, diffUnit: unit, dec };
  }

  function fmtSigned(v, unit, dec) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
    const n = Number(v);
    const sign = n > 0 ? "+" : (n < 0 ? "−" : "±");
    const absTxt = Math.abs(n).toFixed(dec).replace(".", ",");
    return `${sign}${absTxt}${unit ? " " + unit : ""}`;
  }

  function fmtPlain(v, unit, dec) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
    return `${Number(v).toFixed(dec).replace(".", ",")}${unit ? " " + unit : ""}`;
  }

  function getMeanSeries(cmpData, key) {
    const tlLen = Array.isArray(cmpData?.timeline) ? cmpData.timeline.length : 0;
    if (cmpData?.mean_run && Array.isArray(cmpData.mean_run[key])) {
      return {
        vals: cmpData.mean_run[key],
        counts: key === "det" ? (cmpData.mean_run.counts_det || []) : (cmpData.mean_run.counts_eps || []),
      };
    }
    const runs = Array.isArray(cmpData?.runs) ? cmpData.runs : [];
    const vals = [];
    const counts = [];
    for (let i = 0; i < tlLen; i++) {
      let s = 0, c = 0;
      for (const r of runs) {
        const v = r[key]?.[i];
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          s += Number(v);
          c += 1;
        }
      }
      vals.push(c > 0 ? s / c : null);
      counts.push(c);
    }
    return { vals, counts };
  }

  function computeNiceAxis(rawMin, rawMax, isProb, isDiff) {
    if (isProb && !isDiff) return { yMin: 0, yMax: 100, ticks: [0, 25, 50, 75, 100] };
    let lo = rawMin, hi = rawMax;
    if (isDiff) {
      const m = Math.max(Math.abs(lo), Math.abs(hi), isProb ? 10 : 0.5);
      lo = -m;
      hi = m;
    } else if (lo === hi) {
      lo -= 1;
      hi += 1;
    }
    const span = Math.max(hi - lo, 1e-6);
    const rawStep = span / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
    const norm = rawStep / mag;
    let step = mag;
    if (norm > 5) step = 10 * mag;
    else if (norm > 2.5) step = 5 * mag;
    else if (norm > 1.5) step = 2 * mag;
    let yMin, yMax;
    if (isDiff) {
      const half = Math.ceil(Math.max(Math.abs(lo), Math.abs(hi)) / step) * step;
      const cap = isProb ? Math.min(100, half) : half;
      yMin = -cap;
      yMax = cap;
      const dStep = isProb && cap === 100 ? 50 : step;
      const ticks = [];
      for (let t = yMin; t <= yMax + dStep * 0.001; t += dStep) {
        ticks.push(Math.round(t * 1000) / 1000);
      }
      if (!ticks.includes(0)) ticks.push(0);
      ticks.sort((a, b) => a - b);
      return { yMin, yMax, ticks };
    }
    yMin = Math.floor(lo / step) * step;
    yMax = Math.ceil(hi / step) * step;
    if (yMin === yMax) yMax = yMin + step;
    const ticks = [];
    for (let t = yMin; t <= yMax + step * 0.001; t += step) {
      ticks.push(Math.round(t * 1000) / 1000);
    }
    return { yMin, yMax, ticks };
  }

  function buildLineChartSvg(cmpData, mode, chartStyle, opts = {}) {
    const large = Boolean(opts.large);
    const isDiff = chartStyle === "diff";
    const mInfo = metricInfo(cmpData, mode);
    const tl = Array.isArray(cmpData?.timeline) ? cmpData.timeline : [];
    const runs = Array.isArray(cmpData?.runs) ? cmpData.runs : [];
    const activeHour = Number(cmpData?.hour ?? 0);
    const isDark = document.documentElement.classList.contains("dark-mode");

    if (!tl.length || !runs.length) {
      return `<div class="placeholder" style="padding:18px 8px;">Keine Daten für den Laufvergleich vorhanden.</div>`;
    }

    const baseRun = runs[0];
    const baseSeries = Array.isArray(baseRun[mInfo.key]) ? baseRun[mInfo.key] : [];
    const plotSeries = [];

    if (isDiff) {
      for (let rIdx = 1; rIdx < runs.length; rIdx++) {
        const r = runs[rIdx];
        const arr = Array.isArray(r[mInfo.key]) ? r[mInfo.key] : [];
        const pts = [];
        for (let i = 0; i < tl.length; i++) {
          const va = baseSeries[i];
          const vb = arr[i];
          if (va !== null && va !== undefined && vb !== null && vb !== undefined) {
            pts.push({ idx: i, hour: tl[i].hour, timeShort: tl[i].time_short, val: Number(va) - Number(vb), va: Number(va), vb: Number(vb) });
          }
        }
        plotSeries.push({
          color: RUN_COLORS[rIdx % RUN_COLORS.length],
          label: `${baseRun.label} − ${r.label}`,
          shortLabel: `− ${r.label}`,
          dash: rIdx === 1 ? "" : (rIdx === 2 ? "6,3" : (rIdx === 3 ? "2,3" : "8,3,2,3")),
          width: large ? 2.6 : 2.1,
          pts,
        });
      }
    } else {
      for (let rIdx = 0; rIdx < runs.length; rIdx++) {
        const r = runs[rIdx];
        const arr = Array.isArray(r[mInfo.key]) ? r[mInfo.key] : [];
        const pts = [];
        for (let i = 0; i < tl.length; i++) {
          const v = arr[i];
          if (v !== null && v !== undefined) {
            pts.push({ idx: i, hour: tl[i].hour, timeShort: tl[i].time_short, val: Number(v) });
          }
        }
        plotSeries.push({
          color: RUN_COLORS[rIdx % RUN_COLORS.length],
          label: r.is_base ? `${r.label} (Akt.)` : `${r.label} (-${r.delta_h}h)`,
          shortLabel: r.label,
          dash: rIdx === 0 ? "" : (rIdx === 1 ? "" : (rIdx === 2 ? "6,3" : (rIdx === 3 ? "2,3" : "8,3,2,3"))),
          width: rIdx === 0 ? (large ? 2.8 : 2.2) : (large ? 2.0 : 1.65),
          isBase: rIdx === 0,
          pts,
        });
      }
      // Laufübergreifendes Mittel über alle ausgewählten Läufe
      if (runs.length >= 2) {
        const ms = getMeanSeries(cmpData, mInfo.key);
        const mPts = [];
        for (let i = 0; i < tl.length; i++) {
          const mv = ms.vals[i];
          if (mv !== null && mv !== undefined && Number.isFinite(Number(mv)) && (ms.counts[i] ?? 2) >= 2) {
            mPts.push({ idx: i, hour: tl[i].hour, timeShort: tl[i].time_short, val: Number(mv), cnt: ms.counts[i] });
          }
        }
        if (mPts.length) {
          plotSeries.unshift({
            color: MEAN_COLOR,
            label: `⌀ Lauf-Mittel (${runs.length} Läufe)`,
            shortLabel: "⌀ Mittel",
            dash: "7,3.5",
            width: large ? 3.2 : 2.6,
            isMean: true,
            pts: mPts,
          });
        }
      }
    }

    const allVals = [];
    for (const s of plotSeries) for (const p of s.pts) allVals.push(p.val);
    if (!allVals.length) {
      const hint = isDiff
        ? "Noch keine überlappenden Schritte beider Läufe im Cache. Lade den gewählten Zeitpunkt oder nutze „Daten & Cache“."
        : "Für diesen Modus liegen für die gewählten Läufe noch keine Werte im Cache.";
      return `<div class="placeholder" style="padding:18px 8px;">${escHtml(hint)}</div>`;
    }

    const W = large ? 960 : 440;
    const H = large ? 380 : 210;
    const padL = large ? 58 : 44;
    const padR = large ? 22 : 14;
    const padT = large ? 18 : 14;
    const padB = large ? 42 : 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxHour = Math.max(1, tl[tl.length - 1].hour);
    const minHour = tl[0].hour;
    const hourSpan = Math.max(1, maxHour - minHour);

    const { yMin, yMax, ticks } = computeNiceAxis(
      Math.min(...allVals),
      Math.max(...allVals),
      mInfo.key === "eps_prob",
      isDiff
    );
    const xOf = h => padL + ((h - minHour) / hourSpan) * plotW;
    const yOf = v => padT + (1 - (v - yMin) / Math.max(yMax - yMin, 1e-6)) * plotH;
    const dispUnit = isDiff ? mInfo.diffUnit : mInfo.unit;
    const fsY = large ? 12 : 9.5;
    const fsX = large ? 12 : 9;

    const parts = [];
    for (const tv of ticks) {
      const y = yOf(tv);
      const isZero = Math.abs(tv) < 1e-9;
      const stroke = (isDiff && isZero) ? "#64748b" : "#e2e8f0";
      const sw = (isDiff && isZero) ? 1.5 : 1;
      parts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="${stroke}" stroke-width="${sw}"/>`);
      const lbl = (isDiff && tv > 0 ? "+" : "") + String(tv).replace(".", ",") + (mInfo.key === "eps_prob" ? (isDiff ? "" : "%") : "");
      parts.push(`<text x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="${fsY}" fill="#64748b">${escHtml(lbl)}</text>`);
    }

    const tickStride = maxHour <= 48 ? 12 : (maxHour > 120 && !large ? 48 : 24);
    const xTickHours = tl.length <= 6
      ? tl.map(t => t.hour)
      : tl.filter(t => t.hour % tickStride === 0 || t.hour === minHour || t.hour === maxHour).map(t => t.hour);
    const usedX = new Set();
    for (const th of xTickHours) {
      if (usedX.has(th)) continue;
      usedX.add(th);
      const x = xOf(th);
      const tm = tl.find(t => t.hour === th);
      parts.push(`<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${H - padB}" stroke="#f1f5f9" stroke-width="1"/>`);
      if (tm) {
        const mShort = (!large && maxHour > 120) ? String(tm.time_short || "").match(/^([A-Za-zÄÖÜäöü]{2}),?\s+\d{2}\.\d{2}\.\s+(\d{2}:\d{2})/) : null;
        const xLbl = mShort ? `${mShort[1]} ${mShort[2]}` : tm.time_short;
        parts.push(`<text x="${x.toFixed(1)}" y="${H - padB + (large ? 15 : 12)}" text-anchor="middle" font-size="${fsX}" fill="#64748b">${escHtml(xLbl)}</text>`);
      }
      parts.push(`<text x="${x.toFixed(1)}" y="${H - (large ? 8 : 6)}" text-anchor="middle" font-size="${large ? 10.5 : 8}" fill="#94a3b8">+${th}h</text>`);
    }

    if (activeHour >= minHour && activeHour <= maxHour) {
      const ax = xOf(activeHour);
      parts.push(`<line x1="${ax.toFixed(1)}" y1="${padT}" x2="${ax.toFixed(1)}" y2="${H - padB}" stroke="#475569" stroke-width="1.2" stroke-dasharray="4,3"/>`);
    }

    // Draw older runs first, base run, then mean on top
    const drawOrder = isDiff ? plotSeries : [...plotSeries].reverse();
    for (const s of drawOrder) {
      if (s.pts.length >= 2) {
        const poly = s.pts.map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.val).toFixed(1)}`).join(" ");
        const dashAttr = s.dash ? ` stroke-dasharray="${s.dash}"` : "";
        const lineCls = s.isMean ? ` class="rc-mean-line"` : "";
        const strokeAttr = s.isMean ? "" : ` stroke="${s.color}"`;
        parts.push(`<polyline${lineCls} points="${poly}" fill="none"${strokeAttr} stroke-width="${s.width}"${dashAttr} stroke-linejoin="round" stroke-linecap="round"/>`);
      }
      for (const p of s.pts) {
        const isAct = p.hour === activeHour;
        const r = isAct ? (large ? 5.6 : 4.5) : (s.pts.length <= 24 ? (large ? 3.5 : 2.6) : (large ? 2.5 : 1.9));
        const valTxt = isDiff ? fmtSigned(p.val, dispUnit, mInfo.dec) : fmtPlain(p.val, dispUnit, mInfo.dec);
        const extra = isDiff
          ? ` (${fmtPlain(p.va, mInfo.unit, mInfo.dec)} vs. ${fmtPlain(p.vb, mInfo.unit, mInfo.dec)})`
          : (s.isMean && p.cnt ? ` (${p.cnt} Läufe)` : "");
        const dotCls = s.isMean ? ` class="rc-pt-dot rc-mean-dot"` : ` class="rc-pt-dot"`;
        const fillAttr = s.isMean ? "" : ` fill="${s.color}"`;
        parts.push(
          `<circle${dotCls} cx="${xOf(p.hour).toFixed(1)}" cy="${yOf(p.val).toFixed(1)}" r="${r}"${fillAttr} stroke-width="1">` +
          `<title>${escHtml(s.label)} · +${p.hour}h (${escHtml(p.timeShort)}): ${escHtml(valTxt)}${escHtml(extra)}</title></circle>`
        );
      }
    }

    parts.push(`<rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="none" stroke="#cbd5e1" stroke-width="1"/>`);
    return `<svg viewBox="0 0 ${W} ${H}">${parts.join("")}</svg>`;
  }

  function buildCompareBoxHtml(cmpData, mode, chartStyle) {
    if (!cmpData || !Array.isArray(cmpData.runs) || cmpData.runs.length < 2) return "";
    const mInfo = metricInfo(cmpData, mode);
    const tl = cmpData.timeline || [];
    const actIdx = tl.findIndex(t => t.hour === cmpData.hour);
    const baseRun = cmpData.runs[0];
    const baseVal = actIdx >= 0 ? baseRun[mInfo.key]?.[actIdx] : null;
    const isDiff = chartStyle === "diff";

    const meanSeries = getMeanSeries(cmpData, mInfo.key);
    const meanValAtAct = actIdx >= 0 ? meanSeries.vals[actIdx] : null;
    const meanCntAtAct = actIdx >= 0 ? (meanSeries.counts[actIdx] ?? 0) : 0;

    const legendItems = isDiff
      ? cmpData.runs.slice(1).map((r, i) => {
          const col = RUN_COLORS[(i + 1) % RUN_COLORS.length];
          return `<span class="compare-legend-item"><span class="compare-run-swatch" style="background:${col}"></span>${escHtml(baseRun.label)} − ${escHtml(r.label)}</span>`;
        }).join("")
      : cmpData.runs.map((r, i) => {
          const col = RUN_COLORS[i % RUN_COLORS.length];
          const tag = r.is_base ? " (Akt.)" : ` (-${r.delta_h}h)`;
          return `<span class="compare-legend-item"><span class="compare-run-swatch" style="background:${col}"></span>${escHtml(r.label)}${tag}</span>`;
        }).join("") + `<span class="compare-legend-item"><span class="compare-mean-dash"></span><strong>⌀ Lauf-Mittel</strong></span>`;

    const rows = cmpData.runs.map((r, i) => {
      const col = RUN_COLORS[i % RUN_COLORS.length];
      const v = actIdx >= 0 ? r[mInfo.key]?.[actIdx] : null;
      let deltaCell = `<td class="num" style="color:var(--muted);">Basis</td>`;
      if (!r.is_base) {
        if (baseVal !== null && baseVal !== undefined && v !== null && v !== undefined) {
          const dVal = Number(baseVal) - Number(v);
          const cls = dVal > 1e-6 ? "compare-delta-pos" : (dVal < -1e-6 ? "compare-delta-neg" : "");
          deltaCell = `<td class="num ${cls}">${escHtml(fmtSigned(dVal, mInfo.diffUnit, mInfo.dec))}</td>`;
        } else {
          deltaCell = `<td class="num" style="color:var(--muted);">–</td>`;
        }
      }
      const cacheCnt = (mInfo.key === "det") ? r.cached_det : r.cached_eps;
      const cacheHint = cacheCnt <= 1 ? `<span title="Wenige Schritte dieses Laufs im Cache – über Daten &amp; Cache vorladbar" style="color:#d97706;">(${cacheCnt} im Cache)</span>` : `<span style="color:var(--muted);">(${cacheCnt} Std.)</span>`;
      return `<tr>
        <td><span class="compare-run-swatch" style="background:${col};margin-right:5px;"></span>${escHtml(r.label)}${r.is_base ? " <strong>(Akt.)</strong>" : ` <small style="color:var(--muted);">(-${r.delta_h}h)</small>`} ${cacheHint}</td>
        <td class="num"><strong>${escHtml(fmtPlain(v, mInfo.unit, mInfo.dec))}</strong></td>
        ${deltaCell}
      </tr>`;
    }).join("");

    let meanDeltaCell = `<td class="num" style="color:var(--muted);">–</td>`;
    if (baseVal !== null && baseVal !== undefined && meanValAtAct !== null && meanValAtAct !== undefined) {
      const dMean = Number(baseVal) - Number(meanValAtAct);
      const cls = dMean > 1e-6 ? "compare-delta-pos" : (dMean < -1e-6 ? "compare-delta-neg" : "");
      meanDeltaCell = `<td class="num ${cls}" title="Aktueller Lauf minus Lauf-Mittel">${escHtml(fmtSigned(dMean, mInfo.diffUnit, mInfo.dec))}</td>`;
    }
    const meanRow = `<tr class="compare-mean-row">
      <td>⌀ Lauf-Mittel <small style="font-weight:500;color:var(--muted);">(${meanCntAtAct}/${cmpData.runs.length} Läufe)</small></td>
      <td class="num">${escHtml(fmtPlain(meanValAtAct, mInfo.unit, mInfo.dec))}</td>
      ${meanDeltaCell}
    </tr>`;

    return `
      <div class="chart-box" id="runCompareChartBox">
        <div class="chart-title">
          <span>Lauf-Vergleich &amp; ⌀ Mittel (${escHtml(mInfo.label)})</span>
          <span class="chart-title-tools">
            <span class="compare-seg" role="group" aria-label="Darstellung Laufvergleich">
              <button type="button" data-rc-style="abs" class="${!isDiff ? "active" : ""}">Läufe</button>
              <button type="button" data-rc-style="diff" class="${isDiff ? "active" : ""}">Δ Diff</button>
            </span>
            <button type="button" class="chart-tool-btn" data-expand-chart="compare" title="Lauf-Vergleich in Großansicht öffnen">⛶</button>
          </span>
        </div>
        <div class="compare-legend-strip">${legendItems}</div>
        ${buildLineChartSvg(cmpData, mode, chartStyle, { large: false })}
        <table class="compare-table">
          <thead><tr><th>Lauf (+${cmpData.hour}h Zielzeit)</th><th class="num">Wert</th><th class="num">Δ Akt − Lauf</th></tr></thead>
          <tbody>${rows}${meanRow}</tbody>
        </table>
      </div>
    `;
  }

  function getActiveDeltaBadgeHtml(cmpData, mode, refRunId) {
    if (!cmpData || !Array.isArray(cmpData.runs) || cmpData.runs.length < 2) return "";
    const mInfo = metricInfo(cmpData, mode);
    const tl = cmpData.timeline || [];
    const actIdx = tl.findIndex(t => t.hour === cmpData.hour);
    if (actIdx < 0) return "";
    const baseVal = cmpData.runs[0]?.[mInfo.key]?.[actIdx];
    const refRun = cmpData.runs.find(r => !r.is_base && r.run_id === refRunId) || cmpData.runs[1];
    const refVal = refRun?.[mInfo.key]?.[actIdx];
    if (baseVal === null || baseVal === undefined || refVal === null || refVal === undefined) return "";
    const dVal = Number(baseVal) - Number(refVal);
    const cls = dVal > 1e-6 ? "pos" : (dVal < -1e-6 ? "neg" : "zero");
    return `<span class="kpi-delta ${cls}" title="Differenz ${escHtml(cmpData.runs[0].label)} minus ${escHtml(refRun.label)}">Δ ${escHtml(fmtSigned(dVal, mInfo.diffUnit, mInfo.dec))}</span>`;
  }

  function getActiveMeanBadgeHtml(cmpData, mode) {
    if (!cmpData || !Array.isArray(cmpData.runs) || cmpData.runs.length < 2) return "";
    const mInfo = metricInfo(cmpData, mode);
    const tl = cmpData.timeline || [];
    const actIdx = tl.findIndex(t => t.hour === cmpData.hour);
    if (actIdx < 0) return "";
    const ms = getMeanSeries(cmpData, mInfo.key);
    const mv = ms.vals[actIdx];
    const cnt = ms.counts[actIdx] ?? 0;
    if (mv === null || mv === undefined || !Number.isFinite(Number(mv)) || cnt < 2) return "";
    return `<span class="kpi-delta mean" title="Laufübergreifendes Mittel über ${cnt} Läufe">⌀ ${escHtml(fmtPlain(mv, mInfo.unit, mInfo.dec))} (${cnt}×)</span>`;
  }

  // ---------------- Multi-Diff Karten-Großformat Modal (mit synchronem Zoom & Pan) ----------------
  let _mdiffEl = null;
  let _mdiffOpen = false;
  let _mdiffAbort = null;
  let _mdiffZoomAbort = null;
  let _mdiffZoomTimer = null;
  let _mdiffUrls = [];
  let _mdiffZoomUrls = [];
  let _mdiffCfg = null;
  let _mdiffZoom = { zoom: 1, fx0: 0, fy0: 0 };
  let _mdiffDrag = { active: false, startX: 0, startY: 0, startFx0: 0, startFy0: 0, stageW: 1, stageH: 1 };
  let _mdiffZoomReqId = 0;
  let _mdiffPanelsLoaded = [];
  let _mdiffLastVecZoom = 0;

  const MDIFF_MIN_ZOOM = 1;
  const MDIFF_MAX_ZOOM = 6;

  function _revokeUrls(arr) {
    for (const u of arr) {
      try { URL.revokeObjectURL(u); } catch (_e) {}
    }
    arr.length = 0;
  }

  function _clampMdiffZoom() {
    _mdiffZoom.zoom = Math.max(MDIFF_MIN_ZOOM, Math.min(MDIFF_MAX_ZOOM, Number(_mdiffZoom.zoom) || 1));
    if (_mdiffZoom.zoom <= 1.001) {
      _mdiffZoom.zoom = 1;
      _mdiffZoom.fx0 = 0;
      _mdiffZoom.fy0 = 0;
      return;
    }
    const span = 1 / _mdiffZoom.zoom;
    _mdiffZoom.fx0 = Math.max(0, Math.min(1 - span, _mdiffZoom.fx0));
    _mdiffZoom.fy0 = Math.max(0, Math.min(1 - span, _mdiffZoom.fy0));
  }

  function _getMdiffVisibleBounds() {
    const b = _mdiffCfg?.bounds;
    const z = _mdiffZoom.zoom;
    const span = 1 / z;
    const fx0 = _mdiffZoom.fx0;
    const fy0 = _mdiffZoom.fy0;
    const fx1 = Math.min(1, fx0 + span);
    const fy1 = Math.min(1, fy0 + span);
    if (!b) return { fx0, fy0, fx1, fy1 };
    const lonMin = b.lon_min + fx0 * (b.lon_max - b.lon_min);
    const lonMax = b.lon_min + fx1 * (b.lon_max - b.lon_min);
    const latMax = b.lat_max - fy0 * (b.lat_max - b.lat_min);
    const latMin = b.lat_max - fy1 * (b.lat_max - b.lat_min);
    return { fx0, fy0, fx1, fy1, lat_min: latMin, lat_max: latMax, lon_min: lonMin, lon_max: lonMax };
  }

  function _hideMdiffZoomedLayers() {
    if (!_mdiffEl) return;
    _mdiffEl.querySelectorAll(".mdiff-zoomed-wrap").forEach(w => w.classList.remove("show"));
  }

  function _applyMdiffSyncZoom(rerenderVectors = true, triggerHighRes = true) {
    if (!_mdiffEl || !_mdiffCfg) return;
    _clampMdiffZoom();
    const z = _mdiffZoom.zoom;
    const span = 1 / z;
    const fx0 = _mdiffZoom.fx0;
    const fy0 = _mdiffZoom.fy0;
    const isZoomed = z > 1.001;
    const svgW = Number(_mdiffCfg.svgW || 1000);
    const svgH = Number(_mdiffCfg.svgH || 1000);
    const vbStr = `${(fx0 * svgW).toFixed(2)} ${(fy0 * svgH).toFixed(2)} ${(span * svgW).toFixed(2)} ${(span * svgH).toFixed(2)}`;
    const shouldRebuildVec =
      rerenderVectors &&
      typeof _mdiffCfg.buildVectorsHtml === "function" &&
      (!_mdiffLastVecZoom || Math.abs(z - _mdiffLastVecZoom) / _mdiffLastVecZoom >= 0.08);
    const vecHtml = shouldRebuildVec ? _mdiffCfg.buildVectorsHtml(z) : null;
    if (shouldRebuildVec) _mdiffLastVecZoom = z;

    const stages = Array.from(_mdiffEl.querySelectorAll(".mdiff-stage"));
    // Pass 1: Layout-Messungen (kein Reflow durch gemischtes Lesen/Schreiben)
    const rects = stages.map(stage => stage.getBoundingClientRect());
    const hintText = isZoomed
      ? `${z.toFixed(1).replace(".", ",")}× · Ziehen: synchron verschieben`
      : "Mausrad / Doppelklick: synchron zoomen";

    // Pass 2: DOM-Schreibvorgänge
    for (let i = 0; i < stages.length; i++) {
      const stage = stages[i];
      const rect = rects[i];
      const tx = -fx0 * z * rect.width;
      const ty = -fy0 * z * rect.height;
      const rw = stage.querySelector(".mdiff-raster-wrap");
      if (rw) rw.style.transform = `translate(${tx.toFixed(2)}px, ${ty.toFixed(2)}px) scale(${z.toFixed(4)})`;
      stage.classList.toggle("zoomed", isZoomed);
      const svg = stage.querySelector("svg.mdiff-vectors");
      if (svg) {
        svg.setAttribute("viewBox", vbStr);
        if (vecHtml !== null) svg.innerHTML = vecHtml;
      }
      const hint = stage.querySelector(".mdiff-zoom-hint");
      if (hint && hint.textContent !== hintText) hint.textContent = hintText;
    }

    const lbl = _mdiffEl.querySelector("#mdiffZoomVal");
    if (lbl) lbl.textContent = `${z.toFixed(1).replace(".", ",")}×`;
    const btnOut = _mdiffEl.querySelector("#mdiffZoomOut");
    const btnReset = _mdiffEl.querySelector("#mdiffZoomReset");
    const btnIn = _mdiffEl.querySelector("#mdiffZoomIn");
    if (btnOut) btnOut.disabled = !isZoomed;
    if (btnReset) btnReset.disabled = !isZoomed;
    if (btnIn) btnIn.disabled = z >= MDIFF_MAX_ZOOM - 0.001;

    if (triggerHighRes) {
      _hideMdiffZoomedLayers();
      _scheduleMdiffHighResRefresh(210);
    }
  }

  function _zoomMdiffAt(newZoom, relX = 0.5, relY = 0.5) {
    const oldZ = _mdiffZoom.zoom;
    const clamped = Math.max(MDIFF_MIN_ZOOM, Math.min(MDIFF_MAX_ZOOM, newZoom));
    if (Math.abs(clamped - oldZ) < 0.0005) return;
    const mapFracX = _mdiffZoom.fx0 + relX / oldZ;
    const mapFracY = _mdiffZoom.fy0 + relY / oldZ;
    _mdiffZoom.zoom = clamped;
    _mdiffZoom.fx0 = mapFracX - relX / clamped;
    _mdiffZoom.fy0 = mapFracY - relY / clamped;
    _applyMdiffSyncZoom(true, true);
  }

  function _scheduleMdiffHighResRefresh(delayMs = 210) {
    if (_mdiffZoomTimer) { clearTimeout(_mdiffZoomTimer); _mdiffZoomTimer = null; }
    if (!_mdiffOpen || !_mdiffCfg || !_mdiffCfg.bounds || _mdiffZoom.zoom <= 1.15) {
      _hideMdiffZoomedLayers();
      return;
    }
    _mdiffZoomTimer = setTimeout(() => {
      _mdiffZoomTimer = null;
      _refreshMdiffHighRes();
    }, delayMs);
  }

  function _getMdiffPanels(cfg) {
    const viewType = cfg?.viewType === "normal" ? "normal" : "diff";
    const refRuns = (cfg?.refRuns || []).slice(0, 4);
    if (viewType === "normal") {
      const basePanel = {
        run_id: cfg.baseRunId || "",
        label: cfg.baseRunLabel || cfg.baseRunId || "Aktuell",
        isBase: true,
        deltaH: 0,
        maxHour: Number.isFinite(Number(cfg.baseMaxHour)) ? Number(cfg.baseMaxHour) : 999,
      };
      const others = refRuns.map(r => ({
        run_id: r.run_id,
        label: r.label,
        isBase: false,
        deltaH: Number.isFinite(Number(r.deltaH)) ? Number(r.deltaH) : 0,
        deltaText: r.deltaText || "",
        maxHour: Number.isFinite(Number(r.maxHour)) ? Number(r.maxHour) : 999,
      }));
      return { viewType, panels: [basePanel, ...others] };
    }
    return { viewType, panels: refRuns };
  }

  function _isPanelHourValid(cfg, p, targetHour) {
    if (targetHour < 0 || targetHour > p.maxHour) return false;
    if (cfg.noZeroHour && targetHour <= 0) return false;
    if (cfg.stepMod === 24) {
      if (targetHour <= 0) return false;
      const m = String(p.run_id || "").match(/T(\d{2}):/);
      if (m) {
        const runHourUtc = Number(m[1]);
        if (Number.isFinite(runHourUtc)) return ((runHourUtc + targetHour) % 24) === 0;
      }
      return targetHour % 24 === 0;
    }
    if (cfg.stepMod === 3 && Number(p.maxHour) > 144) {
      return targetHour <= 144 ? (targetHour % 3 === 0) : (targetHour % 6 === 0);
    }
    if (cfg.stepMod > 1 && targetHour % cfg.stepMod !== 0) return false;
    return true;
  }

  async function _refreshMdiffHighRes() {
    if (!_mdiffOpen || !_mdiffCfg || !_mdiffCfg.bounds || _mdiffZoom.zoom <= 1.15) {
      _hideMdiffZoomedLayers();
      return;
    }
    if (_mdiffZoomAbort) { try { _mdiffZoomAbort.abort(); } catch (_e) {} }
    _mdiffZoomAbort = new AbortController();
    const signal = _mdiffZoomAbort.signal;
    const reqId = ++_mdiffZoomReqId;
    const cfg = _mdiffCfg;
    const { viewType, panels } = _getMdiffPanels(cfg);
    const vb = _getMdiffVisibleBounds();
    const outW = panels.length === 1 ? 1200 : (panels.length === 2 ? 840 : 680);
    const showRelief = cfg.showRelief !== false;
    const showContours = Boolean(cfg.showContours);
    const newUrls = [];
    const baseLP = viewType === "normal" ? (cfg.normalLayerParams || cfg.baseLayerParams) : (cfg.diffLayerParams || cfg.baseLayerParams);
    const baseCP = viewType === "normal" ? (cfg.normalContourParams || cfg.baseContourParams) : (cfg.diffContourParams || cfg.baseContourParams);

    try {
      let sharedReliefBlob = null;
      if (showRelief && cfg.apiPrefix) {
        const rqs = new URLSearchParams({
          lat_min: vb.lat_min.toFixed(5),
          lat_max: vb.lat_max.toFixed(5),
          lon_min: vb.lon_min.toFixed(5),
          lon_max: vb.lon_max.toFixed(5),
          w: String(outW),
        });
        const rResp = await fetch(`${cfg.apiPrefix}/base-relief.png?${rqs.toString()}`, { signal });
        if (signal.aborted || reqId !== _mdiffZoomReqId) return;
        if (rResp.ok) {
          sharedReliefBlob = await rResp.blob();
          if (signal.aborted || reqId !== _mdiffZoomReqId) return;
        }
      }

      const fetched = await Promise.all(panels.map(async (p, idx) => {
        if (!_mdiffPanelsLoaded[idx]) return null;
        const zWrap = _mdiffEl.querySelector(`#mdiffZoomWrap_${idx}`);
        const zRel = _mdiffEl.querySelector(`#mdiffZRel_${idx}`);
        const zOv = _mdiffEl.querySelector(`#mdiffZOv_${idx}`);
        const zCt = _mdiffEl.querySelector(`#mdiffZCt_${idx}`);
        if (!zWrap || !zOv) return null;
        const lqs = new URLSearchParams(baseLP);
        lqs.delete("ref_run");
        lqs.delete("mean_runs");
        lqs.delete("merge_runs");
        if (viewType === "normal") {
          const th = Number(cfg.hour) + Number(p.deltaH || 0);
          if (!_isPanelHourValid(cfg, p, th)) return null;
          lqs.set("run", p.run_id);
          lqs.set("hour", String(th));
        } else {
          lqs.set("ref_run", p.run_id);
        }
        lqs.set("lat_min", vb.lat_min.toFixed(5));
        lqs.set("lat_max", vb.lat_max.toFixed(5));
        lqs.set("lon_min", vb.lon_min.toFixed(5));
        lqs.set("lon_max", vb.lon_max.toFixed(5));
        lqs.set("w", String(outW));

        const promises = [fetch(`${cfg.apiPrefix}/layer.png?${lqs.toString()}`, { signal })];
        if (showContours) {
          const cqs = new URLSearchParams(baseCP);
          cqs.delete("ref_run");
          cqs.delete("mean_runs");
          cqs.delete("merge_runs");
          if (viewType === "normal") {
            const th = Number(cfg.hour) + Number(p.deltaH || 0);
            cqs.set("run", p.run_id);
            cqs.set("hour", String(th));
          } else {
            cqs.set("ref_run", p.run_id);
          }
          cqs.set("lat_min", vb.lat_min.toFixed(5));
          cqs.set("lat_max", vb.lat_max.toFixed(5));
          cqs.set("lon_min", vb.lon_min.toFixed(5));
          cqs.set("lon_max", vb.lon_max.toFixed(5));
          cqs.set("w", String(outW));
          promises.push(fetch(`${cfg.apiPrefix}/contours.png?${cqs.toString()}`, { signal }));
        }
        const resps = await Promise.all(promises);
        if (signal.aborted || reqId !== _mdiffZoomReqId || !resps[0].ok) return null;
        const ovBlob = await resps[0].blob();
        const ctBlob = (showContours && resps[1] && resps[1].ok) ? await resps[1].blob() : null;
        if (signal.aborted || reqId !== _mdiffZoomReqId || _mdiffZoom.zoom <= 1.15) return null;
        return { zWrap, zRel, zOv, zCt, ovBlob, ctBlob };
      }));

      if (reqId !== _mdiffZoomReqId || signal.aborted || _mdiffZoom.zoom <= 1.15) return;

      let sharedReliefUrl = "";
      if (sharedReliefBlob) {
        sharedReliefUrl = URL.createObjectURL(sharedReliefBlob);
        newUrls.push(sharedReliefUrl);
      }
      const prevUrls = _mdiffZoomUrls.slice();
      for (const item of fetched) {
        if (!item) continue;
        const ovUrl = URL.createObjectURL(item.ovBlob);
        newUrls.push(ovUrl);
        if (item.zRel && sharedReliefUrl) item.zRel.src = sharedReliefUrl;
        item.zOv.src = ovUrl;
        if (item.zCt) {
          if (item.ctBlob) {
            const ctUrl = URL.createObjectURL(item.ctBlob);
            newUrls.push(ctUrl);
            item.zCt.src = ctUrl;
            item.zCt.style.display = "block";
          } else {
            item.zCt.style.display = "none";
          }
        }
        item.zWrap.classList.add("show");
      }
      _mdiffZoomUrls.length = 0;
      _mdiffZoomUrls.push(...newUrls);
      _revokeUrls(prevUrls);
    } catch (_e) {
      _revokeUrls(newUrls);
    }
  }

  function ensureMultiDiffModal() {
    if (_mdiffEl) return _mdiffEl;
    _mdiffEl = document.createElement("div");
    _mdiffEl.id = "multiDiffBackdrop";
    _mdiffEl.className = "mdiff-backdrop";
    _mdiffEl.setAttribute("aria-hidden", "true");
    _mdiffEl.innerHTML = `
      <div class="mdiff-modal" role="dialog" aria-modal="true" aria-labelledby="mdiffTitle">
        <div class="mdiff-head">
          <div>
            <h3 id="mdiffTitle">Lauf-Differenzkarten (Großformat)</h3>
            <div id="mdiffSub" class="mdiff-sub"></div>
          </div>
          <div class="mdiff-tools">
            <span class="compare-seg" id="mdiffModeSeg" role="group" aria-label="Ansicht">
              <button type="button" data-mdiff-mode="diff" class="active" title="Differenzkarten (Aktuell − Vergleichslauf)">Δ Diff</button>
              <button type="button" data-mdiff-mode="normal" title="Normale Karten nebeneinander ohne Differenz">Normal</button>
            </span>
            <div class="mdiff-zoom-group" aria-label="Synchroner Karten-Zoom">
              <button type="button" id="mdiffZoomOut" title="Synchron herauszoomen" disabled>−</button>
              <span id="mdiffZoomVal" class="mdiff-zoom-val">1,0×</span>
              <button type="button" id="mdiffZoomIn" title="Synchron hineinzoomen">＋</button>
              <button type="button" id="mdiffZoomReset" title="Zoom für alle Karten zurücksetzen (1×)" disabled>↺</button>
            </div>
            <button type="button" class="small-btn" id="mdiffPrev" title="Vorheriger Zeitschritt (←)">◀ Zurück</button>
            <span id="mdiffTimeBadge" style="font-weight:700;font-size:0.82rem;min-width:130px;text-align:center;">—</span>
            <button type="button" class="small-btn" id="mdiffNext" title="Nächster Zeitschritt (→)">Weiter ▶</button>
            <button type="button" class="chart-modal-close" id="mdiffClose" title="Schließen (Esc)">✕</button>
          </div>
        </div>
        <div class="mdiff-body">
          <div id="mdiffGrid" class="mdiff-grid"></div>
        </div>
        <div class="mdiff-foot" id="mdiffFoot" style="display:none;">
          <div id="mdiffLegTitle" style="font-size:0.78rem;font-weight:600;"></div>
          <div id="mdiffLegBar" class="mdiff-leg-bar"></div>
          <div id="mdiffLegTicks" class="mdiff-leg-ticks"></div>
        </div>
      </div>
    `;
    document.body.appendChild(_mdiffEl);
    _mdiffEl.addEventListener("click", ev => { if (ev.target === _mdiffEl) closeMultiDiffModal(); });
    _mdiffEl.querySelector("#mdiffClose").addEventListener("click", closeMultiDiffModal);
    _mdiffEl.querySelector("#mdiffPrev").addEventListener("click", () => {
      if (_mdiffCfg && typeof _mdiffCfg.onStep === "function") _mdiffCfg.onStep(-1);
    });
    _mdiffEl.querySelector("#mdiffNext").addEventListener("click", () => {
      if (_mdiffCfg && typeof _mdiffCfg.onStep === "function") _mdiffCfg.onStep(1);
    });
    _mdiffEl.querySelector("#mdiffZoomIn").addEventListener("click", () => _zoomMdiffAt(_mdiffZoom.zoom * 1.45, 0.5, 0.5));
    _mdiffEl.querySelector("#mdiffZoomOut").addEventListener("click", () => _zoomMdiffAt(_mdiffZoom.zoom / 1.45, 0.5, 0.5));
    _mdiffEl.querySelector("#mdiffZoomReset").addEventListener("click", () => {
      _mdiffZoom = { zoom: 1, fx0: 0, fy0: 0 };
      _applyMdiffSyncZoom(true, true);
    });
    _mdiffEl.querySelectorAll("#mdiffModeSeg button").forEach(btn => {
      btn.addEventListener("click", () => {
        if (!_mdiffCfg) return;
        const nextType = btn.dataset.mdiffMode === "normal" ? "normal" : "diff";
        if ((_mdiffCfg.viewType === "normal" ? "normal" : "diff") === nextType) return;
        _mdiffCfg = { ..._mdiffCfg, viewType: nextType };
        renderMultiDiffModal(_mdiffCfg);
      });
    });

    let _mdiffMoveRaf = 0;
    let _mdiffWheelRaf = 0;
    let _mdiffPendingWheel = null;
    window.addEventListener("pointermove", ev => {
      if (!_mdiffDrag.active || !_mdiffOpen) return;
      const dx = ev.clientX - _mdiffDrag.startX;
      const dy = ev.clientY - _mdiffDrag.startY;
      _mdiffZoom.fx0 = _mdiffDrag.startFx0 - dx / (_mdiffDrag.stageW * _mdiffZoom.zoom);
      _mdiffZoom.fy0 = _mdiffDrag.startFy0 - dy / (_mdiffDrag.stageH * _mdiffZoom.zoom);
      if (!_mdiffMoveRaf) {
        _mdiffMoveRaf = requestAnimationFrame(() => {
          _mdiffMoveRaf = 0;
          if (_mdiffOpen) _applyMdiffSyncZoom(false, false);
        });
      }
    });
    window.addEventListener("pointerup", () => {
      if (!_mdiffDrag.active) return;
      _mdiffDrag.active = false;
      if (_mdiffMoveRaf) { cancelAnimationFrame(_mdiffMoveRaf); _mdiffMoveRaf = 0; }
      if (_mdiffEl) _mdiffEl.querySelectorAll(".mdiff-stage").forEach(s => s.classList.remove("dragging"));
      if (_mdiffOpen && _mdiffZoom.zoom > 1.001) {
        _applyMdiffSyncZoom(true, true);
      }
    });
    window.addEventListener("resize", () => {
      if (_mdiffOpen) _applyMdiffSyncZoom(false, false);
    });
    document.addEventListener("keydown", ev => {
      if (!_mdiffOpen) return;
      if (ev.key === "Escape") {
        closeMultiDiffModal();
        return;
      }
      if ((ev.key === "ArrowLeft" || ev.key === "ArrowRight") && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
        const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
        if (tag === "TEXTAREA" || tag === "SELECT" || (ev.target && ev.target.isContentEditable)) return;
        if (tag === "INPUT" && ev.target.type !== "range" && ev.target.type !== "button") return;
        if (_mdiffCfg && typeof _mdiffCfg.onStep === "function") {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          _mdiffCfg.onStep(ev.key === "ArrowLeft" ? -1 : 1);
        }
      }
    });
    return _mdiffEl;
  }

  function closeMultiDiffModal() {
    _mdiffOpen = false;
    _mdiffDrag.active = false;
    if (_mdiffZoomTimer) { clearTimeout(_mdiffZoomTimer); _mdiffZoomTimer = null; }
    if (_mdiffAbort) { try { _mdiffAbort.abort(); } catch (_e) {} _mdiffAbort = null; }
    if (_mdiffZoomAbort) { try { _mdiffZoomAbort.abort(); } catch (_e) {} _mdiffZoomAbort = null; }
    _revokeUrls(_mdiffUrls);
    _revokeUrls(_mdiffZoomUrls);
    _mdiffZoom = { zoom: 1, fx0: 0, fy0: 0 };
    if (_mdiffEl) {
      _mdiffEl.classList.remove("open");
      _mdiffEl.setAttribute("aria-hidden", "true");
    }
  }

  function renderMdiffLegend(leg) {
    if (!_mdiffEl || !leg) return;
    const barEl = _mdiffEl.querySelector("#mdiffLegBar");
    const ticksEl = _mdiffEl.querySelector("#mdiffLegTicks");
    const foot = _mdiffEl.querySelector("#mdiffFoot");
    const isDiff = Boolean(leg.diff);

    if (leg.discrete && Array.isArray(leg.bins) && leg.bins.length > 0) {
      foot.style.display = "block";
      _mdiffEl.querySelector("#mdiffLegTitle").textContent = leg.title || "Legende";
      barEl.style.background = "transparent";
      const unit = leg.unit || "";
      barEl.innerHTML = leg.bins.map(b => {
        const loStr = String(b.lo).replace(".", ",");
        const tip = b.hi !== null && b.hi !== undefined ? `${loStr} – ${String(b.hi).replace(".", ",")} ${unit}` : `≥ ${loStr} ${unit}`;
        return `<span class="mdiff-leg-bin${b.neutral ? " neutral" : ""}" style="background:${b.color}" title="${escHtml(tip)}"></span>`;
      }).join("");
      const rawTicks = Array.isArray(leg.tickPositions) && leg.tickPositions.length
        ? leg.tickPositions.map(tp => tp.label)
        : (Array.isArray(leg.ticks) ? leg.ticks : []);
      const stride = rawTicks.length > 14 ? 2 : 1;
      ticksEl.innerHTML = rawTicks
        .filter((_t, i) => i === 0 || i === rawTicks.length - 1 || i % stride === 0)
        .map(t => `<span>${escHtml(String(t).replace(".", ","))}</span>`)
        .join("");
      return;
    }

    if (!Array.isArray(leg.stops) || leg.stops.length < 2) return;
    foot.style.display = "block";
    _mdiffEl.querySelector("#mdiffLegTitle").textContent = leg.title || (isDiff ? "Lauf-Differenz" : "Legende");
    barEl.innerHTML = "";
    const sMin = Number(leg.stops[0][0]);
    const sMax = Number(leg.stops[leg.stops.length - 1][0]);
    const span = Math.max(sMax - sMin, 1e-6);
    const grad = leg.stops.map(s => {
      const pct = ((Number(s[0]) - sMin) / span) * 100;
      const a = Math.max(0.25, Number(s[4]) / 255);
      return `rgba(${s[1]},${s[2]},${s[3]},${a.toFixed(2)}) ${pct.toFixed(1)}%`;
    }).join(", ");
    barEl.style.background = `linear-gradient(90deg, ${grad})`;
    const ticks = Array.isArray(leg.ticks) ? leg.ticks : [leg.vmin ?? sMin, leg.vmax ?? sMax];
    ticksEl.innerHTML = ticks.map(t => {
      const n = Number(t);
      const txt = (isDiff && n > 0 ? "+" : "") + String(t).replace(".", ",") + (leg.unit ? ` ${leg.unit}` : "");
      return `<span>${escHtml(txt)}</span>`;
    }).join("");
  }

  function _bindMdiffStageEvents(stage) {
    let _stWheelRaf = 0;
    let _stWheelAcc = 1;
    let _stWheelRelX = 0.5;
    let _stWheelRelY = 0.5;
    stage.addEventListener("wheel", ev => {
      ev.preventDefault();
      const r = stage.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return;
      _stWheelRelX = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
      _stWheelRelY = Math.max(0, Math.min(1, (ev.clientY - r.top) / r.height));
      _stWheelAcc *= ev.deltaY < 0 ? 1.24 : (1 / 1.24);
      if (!_stWheelRaf) {
        _stWheelRaf = requestAnimationFrame(() => {
          const factor = _stWheelAcc;
          _stWheelAcc = 1;
          _stWheelRaf = 0;
          _zoomMdiffAt(_mdiffZoom.zoom * factor, _stWheelRelX, _stWheelRelY);
        });
      }
    }, { passive: false });

    stage.addEventListener("dblclick", ev => {
      ev.preventDefault();
      const r = stage.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return;
      const relX = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
      const relY = Math.max(0, Math.min(1, (ev.clientY - r.top) / r.height));
      if (_mdiffZoom.zoom >= 4.5) {
        _mdiffZoom = { zoom: 1, fx0: 0, fy0: 0 };
        _applyMdiffSyncZoom(true, true);
      } else {
        _zoomMdiffAt(_mdiffZoom.zoom * 1.8, relX, relY);
      }
    });

    stage.addEventListener("pointerdown", ev => {
      if (ev.button !== 0 || _mdiffZoom.zoom <= 1.001) return;
      ev.preventDefault();
      const r = stage.getBoundingClientRect();
      _mdiffDrag = {
        active: true,
        startX: ev.clientX,
        startY: ev.clientY,
        startFx0: _mdiffZoom.fx0,
        startFy0: _mdiffZoom.fy0,
        stageW: Math.max(1, r.width),
        stageH: Math.max(1, r.height),
      };
      _hideMdiffZoomedLayers();
      if (_mdiffEl) _mdiffEl.querySelectorAll(".mdiff-stage").forEach(s => s.classList.add("dragging"));
    });
  }

  async function renderMultiDiffModal(cfg) {
    const wasOpen = _mdiffOpen;
    _mdiffCfg = cfg;
    const el = ensureMultiDiffModal();
    if (_mdiffAbort) { try { _mdiffAbort.abort(); } catch (_e) {} }
    if (_mdiffZoomAbort) { try { _mdiffZoomAbort.abort(); } catch (_e) {} }
    if (_mdiffZoomTimer) { clearTimeout(_mdiffZoomTimer); _mdiffZoomTimer = null; }
    _mdiffAbort = new AbortController();
    const signal = _mdiffAbort.signal;
    _revokeUrls(_mdiffUrls);
    _revokeUrls(_mdiffZoomUrls);

    const { viewType, panels } = _getMdiffPanels(cfg);
    if (!panels.length) {
      closeMultiDiffModal();
      return;
    }
    el.querySelectorAll("#mdiffModeSeg button").forEach(b => {
      b.classList.toggle("active", b.dataset.mdiffMode === viewType);
    });

    // Bei erstmaligem Öffnen ggf. aktuellen Zoom der Hauptkarte übernehmen; beim Zeitsteppen Zoom beibehalten!
    if (!wasOpen) {
      if (cfg.initialZoom && Number(cfg.initialZoom.zoom) > 1.001) {
        _mdiffZoom = {
          zoom: Number(cfg.initialZoom.zoom),
          fx0: Number(cfg.initialZoom.fx0 || 0),
          fy0: Number(cfg.initialZoom.fy0 || 0),
        };
      } else {
        _mdiffZoom = { zoom: 1, fx0: 0, fy0: 0 };
      }
      _clampMdiffZoom();
    }

    _mdiffPanelsLoaded = panels.map(() => false);

    const isNormal = viewType === "normal";
    el.querySelector("#mdiffTitle").textContent = isNormal
      ? `Multi-Ansicht Normal (${cfg.modelLabel}) – ${cfg.paramLabel}`
      : `Lauf-Differenzkarten (${cfg.modelLabel}) – ${cfg.paramLabel}`;
    el.querySelector("#mdiffSub").textContent = isNormal
      ? `${cfg.modeLabel} · Nebeneinander ohne Differenz: ${panels.map(p => p.label).join(" · ")}`
      : `${cfg.modeLabel} · Basis: ${cfg.baseRunLabel} minus ${panels.map(r => r.label).join(" / ")}`;
    el.querySelector("#mdiffTimeBadge").textContent = cfg.timeText || `+${cfg.hour}h`;
    const grid = el.querySelector("#mdiffGrid");
    const colCls = panels.length === 1 ? "cols-1" : (panels.length === 2 ? "cols-2" : (panels.length === 3 ? "cols-3" : (panels.length === 4 ? "cols-4" : "cols-5")));
    grid.className = `mdiff-grid ${colCls}`;
    el.querySelector("#mdiffFoot").style.display = "none";

    const ar = Number(cfg.aspectRatio || 1);
    const reliefUrl = cfg.reliefUrl || "";
    const vectorsHtml = (typeof cfg.buildVectorsHtml === "function")
      ? cfg.buildVectorsHtml(_mdiffZoom.zoom)
      : (cfg.vectorsSvgHtml || "");
    const opVal = String(cfg.opacity ?? 0.85);
    const showRelief = cfg.showRelief !== false;
    const showContours = Boolean(cfg.showContours);
    const outW = panels.length === 1 ? 1150 : (panels.length === 2 ? 780 : 620);
    const baseLP = isNormal ? (cfg.normalLayerParams || cfg.baseLayerParams) : (cfg.diffLayerParams || cfg.baseLayerParams);
    const baseCP = isNormal ? (cfg.normalContourParams || cfg.baseContourParams) : (cfg.diffContourParams || cfg.baseContourParams);

    grid.innerHTML = panels.map((p, idx) => {
      const swatchColor = isNormal ? RUN_COLORS[idx % RUN_COLORS.length] : RUN_COLORS[(idx + 1) % RUN_COLORS.length];
      const th = isNormal ? (Number(cfg.hour) + Number(p.deltaH || 0)) : Number(cfg.hour);
      const headTitle = isNormal
        ? `${escHtml(p.label)}${p.isBase ? " (Akt.)" : ""}`
        : `${escHtml(cfg.baseRunLabel)} − ${escHtml(p.label)}`;
      const headMeta = isNormal
        ? (p.isBase ? `+${th}h` : (p.deltaH > 0 ? `+${th}h (-${p.deltaH}h Lauf)` : `+${th}h`))
        : `Δ ${escHtml(p.deltaText || "")}`;
      return `
      <div class="mdiff-panel" data-mdiff-idx="${idx}">
        <div class="mdiff-panel-head">
          <span><span class="compare-run-swatch" style="background:${swatchColor};margin-right:6px;"></span>${headTitle}</span>
          <span style="color:var(--muted);font-weight:500;font-size:0.75rem;">${headMeta}</span>
        </div>
        <div class="mdiff-stage" style="aspect-ratio:${ar};" data-stage-idx="${idx}">
          <div class="mdiff-raster-wrap">
            ${showRelief && reliefUrl ? `<img src="${escHtml(reliefUrl)}" alt="" />` : ""}
            <img class="mdiff-overlay" id="mdiffOv_${idx}" alt="" style="opacity:${opVal};" />
            <img class="mdiff-contours" id="mdiffCt_${idx}" alt="" style="display:none;" />
          </div>
          <div class="mdiff-zoomed-wrap" id="mdiffZoomWrap_${idx}">
            ${showRelief ? `<img id="mdiffZRel_${idx}" alt="" />` : ""}
            <img id="mdiffZOv_${idx}" alt="" style="opacity:${opVal};" />
            <img id="mdiffZCt_${idx}" alt="" style="display:none;" />
          </div>
          ${vectorsHtml ? `<svg class="mdiff-vectors" viewBox="${escHtml(cfg.viewBox || "0 0 1000 1000")}" preserveAspectRatio="none">${vectorsHtml}</svg>` : ""}
          <div class="mdiff-zoom-hint">Mausrad / Doppelklick: synchron zoomen</div>
          <div class="mdiff-msg" id="mdiffMsg_${idx}">${isNormal ? "⏳ Lade Karte…" : "⏳ Berechne Differenz…"}</div>
        </div>
      </div>`;
    }).join("");

    grid.querySelectorAll(".mdiff-stage").forEach(_bindMdiffStageEvents);

    el.classList.add("open");
    el.setAttribute("aria-hidden", "false");
    _mdiffOpen = true;
    requestAnimationFrame(() => _applyMdiffSyncZoom(false, false));

    let legendRendered = false;
    await Promise.all(panels.map(async (p, idx) => {
      const ovImg = el.querySelector(`#mdiffOv_${idx}`);
      const ctImg = el.querySelector(`#mdiffCt_${idx}`);
      const msgEl = el.querySelector(`#mdiffMsg_${idx}`);
      try {
        const lqs = new URLSearchParams(baseLP);
        lqs.delete("ref_run");
        lqs.delete("mean_runs");
        lqs.delete("merge_runs");
        if (isNormal) {
          const th = Number(cfg.hour) + Number(p.deltaH || 0);
          if (!_isPanelHourValid(cfg, p, th)) {
            if (msgEl) msgEl.textContent = "Zielzeitpunkt liegt außerhalb des Lauf-Horizonts";
            return;
          }
          lqs.set("run", p.run_id);
          lqs.set("hour", String(th));
        } else {
          lqs.set("ref_run", p.run_id);
        }
        lqs.set("w", String(outW));
        const resp = await fetch(`${cfg.apiPrefix}/layer.png?${lqs.toString()}`, { signal });
        if (signal.aborted) return;
        if (!resp.ok) {
          let errTxt = `HTTP ${resp.status}`;
          try { const j = await resp.json(); if (j.error) errTxt = j.error; } catch (_e) {}
          if (msgEl) msgEl.textContent = errTxt;
          return;
        }
        const legHdr = resp.headers.get("X-Legend-JSON");
        if (legHdr && !legendRendered) {
          legendRendered = true;
          try { renderMdiffLegend(JSON.parse(decodeURIComponent(legHdr))); } catch (_e) {}
        }
        const blob = await resp.blob();
        if (signal.aborted) return;
        const url = URL.createObjectURL(blob);
        _mdiffUrls.push(url);
        if (ovImg) ovImg.src = url;
        if (msgEl) msgEl.style.display = "none";
        _mdiffPanelsLoaded[idx] = true;

        if (showContours) {
          const cqs = new URLSearchParams(baseCP);
          cqs.delete("ref_run");
          cqs.delete("mean_runs");
          cqs.delete("merge_runs");
          if (isNormal) {
            const th = Number(cfg.hour) + Number(p.deltaH || 0);
            cqs.set("run", p.run_id);
            cqs.set("hour", String(th));
          } else {
            cqs.set("ref_run", p.run_id);
          }
          cqs.set("w", String(outW));
          const cResp = await fetch(`${cfg.apiPrefix}/contours.png?${cqs.toString()}`, { signal });
          if (!signal.aborted && cResp.ok) {
            const cBlob = await cResp.blob();
            if (!signal.aborted) {
              const cUrl = URL.createObjectURL(cBlob);
              _mdiffUrls.push(cUrl);
              if (ctImg) { ctImg.src = cUrl; ctImg.style.display = "block"; }
            }
          }
        }
      } catch (err) {
        if (err && err.name === "AbortError") return;
        if (msgEl) msgEl.textContent = err?.message || "Fehler beim Laden";
      }
    }));

    if (!signal.aborted && _mdiffOpen && _mdiffZoom.zoom > 1.15) {
      _refreshMdiffHighRes();
    }
  }

  function isMultiDiffOpen() { return _mdiffOpen; }

  injectStyles();
  window.RunCompare = {
    RUN_COLORS,
    metricInfo,
    fmtSigned,
    fmtPlain,
    buildLineChartSvg,
    buildCompareBoxHtml,
    getActiveDeltaBadgeHtml,
    getActiveMeanBadgeHtml,
    openMultiDiffModal: renderMultiDiffModal,
    closeMultiDiffModal,
    isMultiDiffOpen,
  };
})();
