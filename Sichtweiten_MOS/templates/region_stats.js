(() => {
  const LS_REGION_KEY = "portal_selected_region_v1";

  function escHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function fmtVal(v, unit, dec = 1) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
    return `${Number(v).toFixed(dec).replace(".", ",")}${unit ? " " + unit : ""}`;
  }

  function fmtSigned(v, unit, dec = 1) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
    const n = Number(v);
    const sign = n > 0 ? "+" : (n < 0 ? "−" : "±");
    return `${sign}${Math.abs(n).toFixed(dec).replace(".", ",")}${unit ? " " + unit : ""}`;
  }

  function injectStyles() {
    if (document.getElementById("regionStatsStyles")) return;
    const st = document.createElement("style");
    st.id = "regionStatsStyles";
    st.textContent = `
      .detail-tabs {
        display: inline-flex; border: 1px solid var(--border); border-radius: 8px;
        overflow: hidden; background: var(--bg); margin-bottom: 8px; width: 100%;
      }
      .detail-tabs button {
        flex: 1; border: none; border-right: 1px solid var(--border); border-radius: 0;
        padding: 6px 10px; font-size: 0.79rem; font-weight: 700; cursor: pointer;
        background: transparent; color: var(--muted); transition: background 0.14s, color 0.14s;
      }
      .detail-tabs button:last-child { border-right: none; }
      .detail-tabs button.active { background: var(--accent); color: #fff; }
      html.dark-mode .detail-tabs { background: #0f172a; border-color: #2c405c; }
      html.dark-mode .detail-tabs button { color: #94a3b8; border-right-color: #2c405c; }
      html.dark-mode .detail-tabs button.active { background: #2563eb; color: #fff; }

      .reg-controls {
        display: flex; flex-direction: column; gap: 7px;
        padding: 9px 10px; border-radius: 9px;
        background: var(--bg); border: 1px solid var(--border); margin-bottom: 10px;
      }
      .reg-row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
      .reg-search {
        flex: 1; min-width: 120px; padding: 5px 8px; border-radius: 6px;
        border: 1px solid var(--border); background: var(--card); color: var(--text);
        font-size: 0.78rem;
      }
      .reg-select {
        width: 100%; padding: 6px 8px; border-radius: 6px;
        border: 1px solid var(--border); background: var(--card); color: var(--text);
        font-size: 0.8rem; font-weight: 600;
      }
      html.dark-mode .reg-controls { background: #0f1a2b; border-color: #253650; }
      html.dark-mode .reg-search, html.dark-mode .reg-select { background: #162235; border-color: #2c405c; color: #e2e8f0; }

      .reg-action-btn {
        padding: 4px 8px; border-radius: 6px; border: 1px solid var(--border);
        background: var(--card); color: var(--text); font-size: 0.74rem; font-weight: 600;
        cursor: pointer; white-space: nowrap;
      }
      .reg-action-btn:hover { border-color: #60a5fa; background: #eff6ff; }
      .reg-action-btn.active { background: #0f766e; color: #fff; border-color: #0f766e; }
      html.dark-mode .reg-action-btn { background: #162235; border-color: #2c405c; color: #dbe7f5; }
      html.dark-mode .reg-action-btn:hover { background: #1e2f47; border-color: #3b82f6; }
      html.dark-mode .reg-action-btn.active { background: #0d9488; border-color: #14b8a6; color: #fff; }

      .reg-hero {
        padding: 10px 12px; border-radius: 9px; margin-bottom: 10px;
        background: linear-gradient(135deg, rgba(2,132,199,0.08), rgba(15,118,110,0.08));
        border: 1px solid rgba(2,132,199,0.28);
      }
      html.dark-mode .reg-hero {
        background: linear-gradient(135deg, rgba(37,99,235,0.16), rgba(13,148,136,0.16));
        border-color: rgba(56,189,248,0.32);
      }
      .reg-hero-lbl { font-size: 0.73rem; color: var(--muted); font-weight: 600; }
      .reg-hero-val {
        font-size: 1.45rem; font-weight: 800; margin: 2px 0;
        font-variant-numeric: tabular-nums;
      }
      .reg-hero-sub { font-size: 0.74rem; color: var(--muted); line-height: 1.35; }
      .reg-badge {
        display: inline-block; padding: 1px 6px; border-radius: 999px; font-size: 0.7rem; font-weight: 700;
        background: rgba(15,118,110,0.14); color: #0f766e; margin-left: 6px; vertical-align: middle;
      }
      html.dark-mode .reg-badge { background: rgba(20,184,166,0.22); color: #5eead4; }

      .reg-stat-grid {
        display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 7px; margin-bottom: 10px;
      }
      .reg-stat {
        padding: 7px 9px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border);
      }
      .reg-stat .lbl { font-size: 0.7rem; color: var(--muted); font-weight: 600; }
      .reg-stat .val { font-size: 0.92rem; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
      .reg-stat .sub { font-size: 0.7rem; color: var(--muted); margin-top: 2px; }
      html.dark-mode .reg-stat { background: #0f1a2b; border-color: #253650; }

      .reg-draw-banner {
        display: none; padding: 6px 9px; border-radius: 7px; margin-bottom: 8px;
        background: #fef3c7; border: 1px solid #f59e0b; color: #92400e;
        font-size: 0.76rem; font-weight: 600; align-items: center; justify-content: space-between; gap: 6px;
      }
      .reg-draw-banner.show { display: flex; }
      html.dark-mode .reg-draw-banner { background: #3b2a0a; border-color: #d97706; color: #fde68a; }

      .map-stage.region-draw-mode { cursor: crosshair !important; }
      .reg-draw-rect {
        position: absolute; border: 2px dashed #0284c7; background: rgba(14, 165, 233, 0.18);
        pointer-events: none; z-index: 6; display: none;
      }

      .reg-cmp-metric-bar {
        display: flex; flex-wrap: wrap; gap: 4px; margin: 4px 0 6px 0;
      }
      .reg-cmp-metric-btn {
        border: 1px solid var(--border); background: var(--card); color: var(--muted);
        border-radius: 999px; padding: 2px 8px; font-size: 0.71rem; font-weight: 700;
        cursor: pointer; transition: background 0.12s, color 0.12s, border-color 0.12s;
      }
      .reg-cmp-metric-btn:hover { border-color: #60a5fa; color: var(--text); }
      .reg-cmp-metric-btn.active {
        background: #0284c7; border-color: #0284c7; color: #fff;
      }
      .reg-cmp-metric-btn.is-eps.active {
        background: #7c3aed; border-color: #7c3aed; color: #fff;
      }
      html.dark-mode .reg-cmp-metric-btn {
        background: #162235; border-color: #2c405c; color: #94a3b8;
      }
      html.dark-mode .reg-cmp-metric-btn:hover { border-color: #3b82f6; color: #e2e8f0; }
      html.dark-mode .reg-cmp-metric-btn.active {
        background: #0284c7; border-color: #38bdf8; color: #fff;
      }
      html.dark-mode .reg-cmp-metric-btn.is-eps.active {
        background: #7c3aed; border-color: #a78bfa; color: #fff;
      }

      .reg-cmp-table { font-size: 0.71rem; }
      .reg-cmp-table th, .reg-cmp-table td { padding: 3.5px 4px; }
      .reg-cmp-table th { font-size: 0.67rem; white-space: nowrap; }
      .reg-cmp-table td.run-col { white-space: nowrap; }
      .reg-cmp-table .eps-sep { border-left: 1px dashed var(--border); }
      html.dark-mode .reg-cmp-table .eps-sep { border-left-color: #2c405c; }

      .reg-cmp-note {
        margin-top: 6px; font-size: 0.7rem; color: var(--muted); line-height: 1.35;
      }
      .reg-cmp-note.warn {
        color: #b45309; background: rgba(245, 158, 11, 0.10);
        border: 1px solid rgba(245, 158, 11, 0.28); border-radius: 6px;
        padding: 4px 7px;
      }
      html.dark-mode .reg-cmp-note.warn {
        color: #fde68a; background: rgba(217, 119, 6, 0.16);
        border-color: rgba(245, 158, 11, 0.35);
      }

      .reg-cmp-callout {
        display: flex; align-items: center; justify-content: space-between; gap: 8px;
        padding: 7px 10px; border-radius: 8px; margin-bottom: 10px;
        background: #f0f6ff; border: 1px solid #bfdbfe; font-size: 0.75rem; color: var(--text);
      }
      html.dark-mode .reg-cmp-callout {
        background: #111f33; border-color: #25436e; color: #dbe7f5;
      }
    `;
    document.head.appendChild(st);
  }

  let _regionsCache = null;
  async function loadRegionsCatalog() {
    if (_regionsCache) return _regionsCache;
    const resp = await fetch("/api/portal/regions");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const j = await resp.json();
    _regionsCache = Array.isArray(j.regions) ? j.regions : [];
    return _regionsCache;
  }

  function buildRegionTimeseriesSvg(ts, unit, activeHour, dec, opts = {}) {
    const large = Boolean(opts.large);
    if (!Array.isArray(ts) || !ts.length) {
      return `<div class="placeholder" style="padding:16px 8px;">Keine gecachten Zeitschritte für den Gebiets-Verlauf vorhanden.</div>`;
    }
    const vals = [];
    for (const p of ts) {
      for (const k of ["det_mean", "eps_mean", "eps_p10", "eps_p90", "aicon_mean"]) {
        if (p[k] !== null && p[k] !== undefined && Number.isFinite(Number(p[k]))) vals.push(Number(p[k]));
      }
    }
    if (!vals.length) {
      return `<div class="placeholder" style="padding:16px 8px;">Noch keine Zeitschritte im Cache.</div>`;
    }
    const W = large ? 960 : 440;
    const H = large ? 370 : 205;
    const padL = large ? 56 : 42;
    const padR = large ? 20 : 12;
    const padT = large ? 18 : 14;
    const padB = large ? 42 : 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const minH = ts[0].hour;
    const maxH = Math.max(minH + 1, ts[ts.length - 1].hour);
    const spanH = maxH - minH;

    let yMin = Math.min(...vals);
    let yMax = Math.max(...vals);
    if (yMin === yMax) { yMin -= 1; yMax += 1; }
    const padY = (yMax - yMin) * 0.08;
    yMin = (yMin >= 0 && yMin - padY < 0) ? 0 : yMin - padY;
    yMax += padY;
    const rawStep = Math.max(yMax - yMin, 1e-6) / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
    const norm = rawStep / mag;
    const step = (norm > 5 ? 10 : (norm > 2.5 ? 5 : (norm > 1.5 ? 2 : 1))) * mag;
    yMin = Math.floor(yMin / step) * step;
    yMax = Math.ceil(yMax / step) * step;
    if (yMax <= yMin) yMax = yMin + step;

    const xOf = h => padL + ((h - minH) / spanH) * plotW;
    const yOf = v => padT + (1 - (v - yMin) / Math.max(yMax - yMin, 1e-6)) * plotH;
    const fsY = large ? 12 : 9.5;
    const fsX = large ? 12 : 9;
    const parts = [];

    for (let t = yMin; t <= yMax + step * 0.001; t += step) {
      const tv = Math.round(t * 1000) / 1000;
      const y = yOf(tv);
      parts.push(`<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#e2e8f0" stroke-width="1"/>`);
      parts.push(`<text x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="${fsY}" fill="#64748b">${escHtml(String(tv).replace(".", ","))}</text>`);
    }

    const stride = maxH <= 48 ? 12 : (maxH > 120 && !large ? 48 : 24);
    const usedX = new Set();
    for (const p of ts) {
      if (p.hour !== minH && p.hour !== maxH && p.hour % stride !== 0) continue;
      if (usedX.has(p.hour)) continue;
      usedX.add(p.hour);
      const x = xOf(p.hour);
      parts.push(`<line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${H - padB}" stroke="#f1f5f9" stroke-width="1"/>`);
      parts.push(`<text x="${x.toFixed(1)}" y="${H - padB + (large ? 15 : 12)}" text-anchor="middle" font-size="${fsX}" fill="#64748b">${escHtml(p.time_short || "")}</text>`);
      parts.push(`<text x="${x.toFixed(1)}" y="${H - (large ? 8 : 6)}" text-anchor="middle" font-size="${large ? 10.5 : 8}" fill="#94a3b8">+${p.hour}h</text>`);
    }

    if (activeHour >= minH && activeHour <= maxH) {
      const ax = xOf(activeHour);
      parts.push(`<line x1="${ax.toFixed(1)}" y1="${padT}" x2="${ax.toFixed(1)}" y2="${H - padB}" stroke="#475569" stroke-width="1.2" stroke-dasharray="4,3"/>`);
    }

    // EPS P10-P90 Band
    const epsBand = ts.filter(p => p.eps_p10 !== null && p.eps_p90 !== null);
    if (epsBand.length >= 2) {
      const upper = epsBand.map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.eps_p90).toFixed(1)}`).join(" ");
      const lower = [...epsBand].reverse().map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.eps_p10).toFixed(1)}`).join(" ");
      parts.push(`<polygon points="${upper} ${lower}" fill="rgba(124,58,237,0.16)" stroke="none"/>`);
    }

    // EPS Mean line
    const epsPts = ts.filter(p => p.eps_mean !== null);
    if (epsPts.length >= 2) {
      parts.push(`<polyline points="${epsPts.map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.eps_mean).toFixed(1)}`).join(" ")}" fill="none" stroke="#7c3aed" stroke-width="${large ? 2.4 : 1.9}" stroke-dasharray="5,3"/>`);
    }
    for (const p of epsPts) {
      const r = p.hour === activeHour ? (large ? 5 : 4) : (large ? 2.6 : 2);
      parts.push(`<circle cx="${xOf(p.hour).toFixed(1)}" cy="${yOf(p.eps_mean).toFixed(1)}" r="${r}" fill="#7c3aed" stroke="#fff" stroke-width="1"><title>EPS Gebietsmittel +${p.hour}h (${escHtml(p.time_short)}): ${escHtml(fmtVal(p.eps_mean, unit, dec))}</title></circle>`);
    }

    // AICON line (optional)
    const aiPts = ts.filter(p => p.aicon_mean !== null && p.aicon_mean !== undefined);
    if (aiPts.length >= 2) {
      parts.push(`<polyline points="${aiPts.map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.aicon_mean).toFixed(1)}`).join(" ")}" fill="none" stroke="#d97706" stroke-width="${large ? 2.2 : 1.7}"/>`);
    }

    // Det Mean line
    const detPts = ts.filter(p => p.det_mean !== null);
    if (detPts.length >= 2) {
      parts.push(`<polyline points="${detPts.map(p => `${xOf(p.hour).toFixed(1)},${yOf(p.det_mean).toFixed(1)}`).join(" ")}" fill="none" stroke="#0284c7" stroke-width="${large ? 3.0 : 2.3}" stroke-linejoin="round" stroke-linecap="round"/>`);
    }
    for (const p of detPts) {
      const r = p.hour === activeHour ? (large ? 5.5 : 4.4) : (detPts.length <= 24 ? (large ? 3.2 : 2.4) : (large ? 2.2 : 1.7));
      const spanTxt = (p.det_min !== null && p.det_max !== null) ? ` (Min ${fmtVal(p.det_min, unit, dec)} / Max ${fmtVal(p.det_max, unit, dec)})` : "";
      parts.push(`<circle cx="${xOf(p.hour).toFixed(1)}" cy="${yOf(p.det_mean).toFixed(1)}" r="${r}" fill="#0284c7" stroke="#fff" stroke-width="1"><title>Hauptlauf Gebietsmittel +${p.hour}h (${escHtml(p.time_short)}): ${escHtml(fmtVal(p.det_mean, unit, dec))}${escHtml(spanTxt)}</title></circle>`);
    }

    parts.push(`<rect x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="none" stroke="#cbd5e1" stroke-width="1"/>`);
    return `<svg viewBox="0 0 ${W} ${H}">${parts.join("")}</svg>`;
  }

  function mount(opts) {
    injectStyles();
    const detailHeader = opts.detailHeaderEl;
    const detailBody = opts.detailBodyEl;
    const mapStage = opts.mapStageEl;

    let savedRegion = "DE-ST";
    try {
      const r = localStorage.getItem(LS_REGION_KEY);
      if (r) savedRegion = r;
    } catch (_e) {}

    const rState = {
      activeTab: "point", // "point" | "region"
      regions: [],
      selectedRegion: savedRegion,
      searchText: "",
      customBbox: null, // { lat_min, lat_max, lon_min, lon_max }
      drawMode: false,
      drawing: false,
      drawStartX: 0,
      drawStartY: 0,
      lastData: null,
      lastTsKey: "",
      compareMetric: "auto",
      compareChartStyle: "abs",
      lastSeenMode: "",
      lastCompareData: null,
      lastCmpKey: "",
      cmpAbort: null,
      cmpReqId: 0,
      cacheVersion: 0,
      reqId: 0,
      abort: null,
    };

    window.addEventListener("portal-cache-updated", ev => {
      rState.cacheVersion += 1;
      if (!ev?.detail?.running && rState.activeTab === "region") {
        refresh(false);
      }
    });

    // Tabs oben im rechten Detail-Panel einfügen
    const tabBar = document.createElement("div");
    tabBar.className = "detail-tabs";
    tabBar.setAttribute("role", "tablist");
    tabBar.innerHTML = `
      <button type="button" data-dtab="point" class="active" role="tab">📍 Punkt-Analyse</button>
      <button type="button" data-dtab="region" role="tab">🗺️ Gebietsmittel</button>
    `;
    detailHeader.insertBefore(tabBar, detailHeader.firstChild);

    // Separater Container für Gebietsmittel direkt neben detailBody
    const regionPane = document.createElement("div");
    regionPane.id = "regionStatsPane";
    regionPane.className = "detail-body";
    regionPane.style.display = "none";
    detailBody.parentNode.insertBefore(regionPane, detailBody.nextSibling);

    // Rechteck-Auswahl-Overlay auf der Karte
    let drawRectEl = null;
    if (mapStage) {
      drawRectEl = document.createElement("div");
      drawRectEl.className = "reg-draw-rect";
      mapStage.appendChild(drawRectEl);
    }

    function setDrawMode(on) {
      rState.drawMode = Boolean(on);
      if (mapStage) mapStage.classList.toggle("region-draw-mode", rState.drawMode);
      if (!rState.drawMode && drawRectEl) drawRectEl.style.display = "none";
      const btn = regionPane.querySelector("#regBtnDraw");
      if (btn) btn.classList.toggle("active", rState.drawMode);
      const bnr = regionPane.querySelector("#regDrawBanner");
      if (bnr) bnr.classList.toggle("show", rState.drawMode);
      if (typeof opts.onDrawModeChange === "function") opts.onDrawModeChange(rState.drawMode);
    }

    function renderRegionOptions() {
      const sel = regionPane.querySelector("#regSelect");
      if (!sel) return;
      const q = rState.searchText.trim().toLowerCase();
      const match = r => !q || r.name.toLowerCase().includes(q) || r.id.toLowerCase().includes(q);
      const macros = rState.regions.filter(r => r.group === "macro" && match(r));
      const states = rState.regions.filter(r => r.group === "state" && match(r));
      const counties = rState.regions.filter(r => r.group === "county" && match(r));

      let html = "";
      if (rState.customBbox) {
        const b = rState.customBbox;
        html += `<optgroup label="Benutzerdefiniert"><option value="CUSTOM_BBOX"${rState.selectedRegion === "CUSTOM_BBOX" ? " selected" : ""}>📐 Eigener Ausschnitt (${b.lat_min.toFixed(2)}–${b.lat_max.toFixed(2)}°N, ${b.lon_min.toFixed(2)}–${b.lon_max.toFixed(2)}°E)</option></optgroup>`;
      }
      if (states.length) {
        html += `<optgroup label="Bundesländer (${states.length})">` +
          states.map(r => `<option value="${escHtml(r.id)}"${r.id === rState.selectedRegion ? " selected" : ""}>${escHtml(r.name)}</option>`).join("") +
          `</optgroup>`;
      }
      if (macros.length) {
        html += `<optgroup label="Regionen Deutschland (${macros.length})">` +
          macros.map(r => `<option value="${escHtml(r.id)}"${r.id === rState.selectedRegion ? " selected" : ""}>${escHtml(r.name)}</option>`).join("") +
          `</optgroup>`;
      }
      if (counties.length) {
        html += `<optgroup label="Landkreise &amp; Städte (${counties.length})">` +
          counties.map(r => `<option value="${escHtml(r.id)}"${r.id === rState.selectedRegion ? " selected" : ""}>${escHtml(r.name)}</option>`).join("") +
          `</optgroup>`;
      }
      if (!html) {
        html = `<option value="">Kein Gebiet gefunden</option>`;
      }
      sel.innerHTML = html;
      // Falls Suchfilter Treffer liefert und aktueller Wert ausgeblendet wurde, ersten Treffer selektieren
      if (q && sel.value !== rState.selectedRegion && sel.options.length > 0 && sel.options[0].value) {
        sel.selectedIndex = 0;
      }
    }

    function ensureRegionScaffold() {
      if (regionPane.querySelector("#regSelect")) return;
      regionPane.innerHTML = `
        <div class="reg-controls">
          <div class="reg-row">
            <input type="search" id="regSearch" class="reg-search" placeholder="Gebiet suchen (z. B. Sachsen-Anhalt, Harz, Bayern)…" />
          </div>
          <select id="regSelect" class="reg-select" aria-label="Gebiet auswählen"><option>Lade Gebiete…</option></select>
          <div class="reg-row">
            <button type="button" id="regBtnViewport" class="reg-action-btn" title="Aktuell sichtbaren Kartenausschnitt als Gebiet übernehmen">📐 Akt. Ausschnitt</button>
            <button type="button" id="regBtnDraw" class="reg-action-btn" title="Freies Rechteck direkt auf der Karte aufziehen">⬚ Rechteck zeichnen</button>
            <button type="button" id="regBtnCopy" class="reg-action-btn" title="Zusammenfassung in die Zwischenablage kopieren" style="margin-left:auto;">📋 Kopieren</button>
            <button type="button" id="regBtnCsv" class="reg-action-btn" title="Zeitverlauf des Gebietsmittels als CSV exportieren">⬇ CSV</button>
          </div>
        </div>
        <div id="regDrawBanner" class="reg-draw-banner">
          <span>Ziehe ein Rechteck auf der Karte auf…</span>
          <button type="button" id="regDrawCancel" class="small-btn">Abbrechen</button>
        </div>
        <div id="regResultBody"><div class="placeholder">Wähle ein Gebiet, um das Flächenmittel zu berechnen.</div></div>
      `;

      const searchEl = regionPane.querySelector("#regSearch");
      const selEl = regionPane.querySelector("#regSelect");
      searchEl.addEventListener("input", () => {
        rState.searchText = searchEl.value || "";
        renderRegionOptions();
      });
      searchEl.addEventListener("keydown", ev => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          if (selEl.value) {
            rState.selectedRegion = selEl.value;
            try { if (rState.selectedRegion !== "CUSTOM_BBOX") localStorage.setItem(LS_REGION_KEY, rState.selectedRegion); } catch (_e) {}
            refresh(true);
          }
        }
      });
      selEl.addEventListener("change", () => {
        if (!selEl.value) return;
        rState.selectedRegion = selEl.value;
        try { if (rState.selectedRegion !== "CUSTOM_BBOX") localStorage.setItem(LS_REGION_KEY, rState.selectedRegion); } catch (_e) {}
        setDrawMode(false);
        refresh(true);
      });
      regionPane.querySelector("#regBtnViewport").addEventListener("click", () => {
        const ctx = opts.getQueryContext();
        if (!ctx?.visibleBounds) return;
        rState.customBbox = { ...ctx.visibleBounds };
        rState.selectedRegion = "CUSTOM_BBOX";
        setDrawMode(false);
        renderRegionOptions();
        refresh(true);
      });
      regionPane.querySelector("#regBtnDraw").addEventListener("click", () => {
        setDrawMode(!rState.drawMode);
      });
      regionPane.querySelector("#regDrawCancel").addEventListener("click", () => setDrawMode(false));
      regionPane.querySelector("#regBtnCopy").addEventListener("click", copySummary);
      regionPane.querySelector("#regBtnCsv").addEventListener("click", exportCsv);
    }

    function copySummary() {
      const d = rState.lastData;
      if (!d) return;
      const dec = Number.isFinite(Number(d.decimals)) ? Number(d.decimals) : 1;
      const a = d.active_stats || {};
      const lines = [
        `${d.model_label} ${d.run_short} · ${d.label} · ${d.region?.name || ""} · +${d.hour}h (${d.time_short})`,
      ];
      if (d.active_kind === "diff") {
        lines.push(`Gebietsmittel Differenz: ${fmtSigned(a.mean, d.active_unit, dec)} (Min ${fmtSigned(a.min, d.active_unit, dec)} / Max ${fmtSigned(a.max, d.active_unit, dec)})`);
      } else if (d.active_kind === "merge") {
        const mi = d.merged_info || {};
        const epsTxt = mi.eps_member_count > 0 ? ` · ${mi.eps_member_count} EPS-Member` : "";
        lines.push(`Gebietsmittel Kombi-Lauf (${mi.det_count || (d.used_runs || []).length} Läufe${epsTxt}): ${fmtVal(a.mean, d.active_unit, dec)} (Spanne im Gebiet: ${fmtVal(a.min, d.active_unit, dec)} – ${fmtVal(a.max, d.active_unit, dec)})`);
      } else if (d.active_kind === "mean") {
        lines.push(`Gebietsmittel Lauf-Mittel (${(d.used_runs || []).length} Läufe): ${fmtVal(a.mean, d.active_unit, dec)} (Spanne im Gebiet: ${fmtVal(a.min, d.active_unit, dec)} – ${fmtVal(a.max, d.active_unit, dec)})`);
      } else {
        if (d.det_stats && d.det_stats.mean !== null) {
          lines.push(`Hauptlauf Gebietsmittel: ${fmtVal(d.det_stats.mean, d.unit, dec)} (Spanne: ${fmtVal(d.det_stats.min, d.unit, dec)} – ${fmtVal(d.det_stats.max, d.unit, dec)})`);
        }
        if (d.eps_area && d.eps_area.available) {
          lines.push(`EPS-Mittel Gebietsmittel: ${fmtVal(d.eps_area.mean, d.unit, dec)} (EPS P10–P90: ${fmtVal(d.eps_area.p10, d.unit, dec)} – ${fmtVal(d.eps_area.p90, d.unit, dec)})`);
        }
      }
      if (rState.lastCompareData && Array.isArray(rState.lastCompareData.runs) && rState.lastCompareData.runs.length >= 2) {
        const cmp = rState.lastCompareData;
        const tl = cmp.timeline || [];
        const actIdx = tl.findIndex(t => t.hour === cmp.hour);
        const ctx = opts.getQueryContext() || {};
        const refRunId = ctx.comparePrimaryRef || ctx.refRun || ctx.compareRuns?.[0] || "";
        const refRun = cmp.runs.find(r => !r.is_base && r.run_id === refRunId) || cmp.runs[1];
        if (actIdx >= 0 && refRun) {
          const bDet = cmp.runs[0]?.det?.[actIdx];
          const rDet = refRun?.det?.[actIdx];
          if (bDet !== null && bDet !== undefined && rDet !== null && rDet !== undefined) {
            lines.push(`Lauf-Vergleich Hauptlauf (${cmp.runs[0].label} − ${refRun.label}): ${fmtSigned(Number(bDet) - Number(rDet), cmp.unit, dec)}`);
          }
          if (cmp.eps_supported) {
            const bEps = cmp.runs[0]?.eps_mean?.[actIdx];
            const rEps = refRun?.eps_mean?.[actIdx];
            if (bEps !== null && bEps !== undefined && rEps !== null && rEps !== undefined) {
              lines.push(`Lauf-Vergleich EPS-Mittel (${cmp.runs[0].label} − ${refRun.label}): ${fmtSigned(Number(bEps) - Number(rEps), cmp.unit, dec)}`);
            }
          }
        }
      }
      const txt = lines.join("\n");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(() => {
          const b = regionPane.querySelector("#regBtnCopy");
          if (b) { const old = b.textContent; b.textContent = "✓ Kopiert"; setTimeout(() => { b.textContent = old; }, 1400); }
        }).catch(() => {});
      }
    }

    function exportCsv() {
      const d = rState.lastData;
      if (!d || !Array.isArray(d.timeseries) || !d.timeseries.length) return;
      const rows = [["hour", "time_local", "det_mean", "det_min", "det_max", "eps_mean", "eps_p10", "eps_p50", "eps_p90", "aicon_mean"].join(";")];
      for (const p of d.timeseries) {
        rows.push([
          p.hour, `"${p.time_local || ""}"`,
          p.det_mean ?? "", p.det_min ?? "", p.det_max ?? "",
          p.eps_mean ?? "", p.eps_p10 ?? "", p.eps_p50 ?? "", p.eps_p90 ?? "",
          p.aicon_mean ?? ""
        ].join(";"));
      }
      const blob = new Blob([rows.join("\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const slug = (d.region?.id || "gebiet").toLowerCase().replace(/[^a-z0-9_-]+/g, "_");
      a.download = `gebietsmittel_${d.model}_${d.param}_${slug}.csv`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    }

    const VALID_CMP_METRICS = ["det", "eps_mean", "eps_p50", "eps_p10", "eps_p90", "eps_spread", "eps_prob"];
    const MEMBER_EPS_METRICS = ["eps_p50", "eps_p10", "eps_p90", "eps_spread", "eps_prob"];

    function resolveCompareMetric(cmpData, ctxMode) {
      if (!cmpData?.eps_supported) return "det";
      if (rState.compareMetric !== "auto" && VALID_CMP_METRICS.includes(rState.compareMetric)) {
        return rState.compareMetric;
      }
      return VALID_CMP_METRICS.includes(ctxMode) ? ctxMode : "det";
    }

    function needsProbForCompare(ctx, metricOverride) {
      const m = metricOverride && metricOverride !== "auto"
        ? metricOverride
        : (rState.compareMetric !== "auto" ? rState.compareMetric : ctx?.mode);
      return MEMBER_EPS_METRICS.includes(m);
    }

    function buildCmpCacheKey(ctx, needProb) {
      return [
        ctx.run,
        (ctx.compareRuns || []).join(","),
        ctx.param,
        ctx.mode === "aicon" ? "aicon" : "",
        (opts.apiPrefix === "/api/icon-eu" && ctx.hour > 120) ? "gt120" : "",
        rState.selectedRegion || "DE-ST",
        rState.customBbox ? JSON.stringify(rState.customBbox) : "",
        needProb ? (ctx.threshold ?? 0) : "",
        needProb ? (ctx.op || "ge") : "",
        needProb ? 1 : 0,
        ctx.gustFast ? 1 : 0,
        rState.cacheVersion,
        ctx.cacheVersion ?? 0,
      ].join("|");
    }

    function buildCmpQueryParams(ctx, needProb) {
      const cqs = new URLSearchParams({
        run: ctx.run,
        compare_runs: (ctx.compareRuns || []).join(","),
        param: ctx.param,
        hour: String(ctx.hour),
        mode: ctx.mode,
        region: rState.selectedRegion || "DE-ST",
        threshold: String(ctx.threshold ?? 0),
        op: ctx.op || "ge",
        prob: needProb ? "1" : "0",
      });
      if (ctx.gustFast) cqs.set("gust_fast", "1");
      if (rState.selectedRegion === "CUSTOM_BBOX" && rState.customBbox) {
        cqs.set("lat_min", rState.customBbox.lat_min.toFixed(5));
        cqs.set("lat_max", rState.customBbox.lat_max.toFixed(5));
        cqs.set("lon_min", rState.customBbox.lon_min.toFixed(5));
        cqs.set("lon_max", rState.customBbox.lon_max.toFixed(5));
      }
      return cqs;
    }

    function getMeanSeriesLocal(cmpData, key) {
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

    function buildCompareMetricButtonsHtml(cmpData, effMetric) {
      if (!cmpData?.eps_supported) return "";
      const items = [
        ["det", "Hauptlauf", false],
        ["eps_mean", "EPS ⌀", true],
        ["eps_p50", "EPS Med", true],
        ["eps_spread", "Spread", true],
        ["eps_prob", "EPS P(%)", true],
      ];
      if (effMetric === "eps_p10") items.splice(2, 0, ["eps_p10", "P10", true]);
      if (effMetric === "eps_p90") items.splice(3, 0, ["eps_p90", "P90", true]);
      return `<div class="reg-cmp-metric-bar" role="group" aria-label="Metrik Laufvergleich">` +
        items.map(([k, lbl, isEps]) =>
          `<button type="button" class="reg-cmp-metric-btn${isEps ? " is-eps" : ""}${effMetric === k ? " active" : ""}" data-reg-rc-metric="${k}">${escHtml(lbl)}</button>`
        ).join("") +
        `</div>`;
    }

    function buildCompareLegendHtml(cmpData, chartStyle) {
      const colors = window.RunCompare?.RUN_COLORS || ["#0284c7", "#ea580c", "#16a34a", "#9333ea", "#db2777"];
      const runs = Array.isArray(cmpData?.runs) ? cmpData.runs : [];
      if (!runs.length) return "";
      if (chartStyle === "diff") {
        return runs.slice(1).map((r, i) => {
          const col = colors[(i + 1) % colors.length];
          return `<span class="compare-legend-item"><span class="compare-run-swatch" style="background:${col}"></span>${escHtml(runs[0].label)} − ${escHtml(r.label)}</span>`;
        }).join("");
      }
      return runs.map((r, i) => {
        const col = colors[i % colors.length];
        const tag = r.is_base ? " (Akt.)" : ` (-${r.delta_h}h)`;
        return `<span class="compare-legend-item"><span class="compare-run-swatch" style="background:${col}"></span>${escHtml(r.label)}${tag}</span>`;
      }).join("") + `<span class="compare-legend-item"><span class="compare-mean-dash"></span><strong>⌀ Lauf-Mittel</strong></span>`;
    }

    function buildCompareAlignNoteHtml(cmpData) {
      if (!cmpData?.aligned_param || !Array.isArray(cmpData?.runs)) return "";
      const older = cmpData.runs.filter(r => !r.is_base);
      if (!older.length) return "";
      const missingDet = older.filter(r => r.aligned_det === false).map(r => r.label);
      const missingEps = cmpData.eps_supported ? older.filter(r => r.aligned_eps === false).map(r => r.label) : [];
      const warnings = [];
      if (missingDet.length) warnings.push(`Det nicht abgeglichen: ${missingDet.join(", ")}`);
      if (missingEps.length) warnings.push(`EPS nicht abgeglichen: ${missingEps.join(", ")}`);
      const anyAligned = older.some(r => r.aligned_det === true || r.aligned_eps === true);
      if (warnings.length) {
        return `<div class="reg-cmp-note warn">⚠️ Startzeit-Abgleich fehlt (Startschritt nicht im Cache) – ${escHtml(warnings.join(" · "))}</div>`;
      }
      if (anyAligned) {
        return `<div class="reg-cmp-note">Akkumulierte Werte ab Laufstart ${escHtml(cmpData.run_short || cmpData.runs[0]?.label || "")} abgeglichen.</div>`;
      }
      return "";
    }

    function buildRegionCompareBoxHtml(cmpData, ctx) {
      if (!window.RunCompare || !cmpData || !Array.isArray(cmpData.runs) || cmpData.runs.length < 2) return "";
      const effMetric = resolveCompareMetric(cmpData, ctx.mode);
      const mInfo = window.RunCompare.metricInfo(cmpData, effMetric);
      const isDiff = rState.compareChartStyle === "diff";
      const colors = window.RunCompare.RUN_COLORS || ["#0284c7", "#ea580c", "#16a34a", "#9333ea", "#db2777"];
      const tl = cmpData.timeline || [];
      const actIdx = tl.findIndex(t => t.hour === cmpData.hour);
      const baseRun = cmpData.runs[0];
      const dec = Number.isFinite(Number(cmpData.decimals)) ? Number(cmpData.decimals) : 1;
      const fmtDeltaCell = (baseV, runV, unit, dDigits) => {
        if (baseV === null || baseV === undefined || runV === null || runV === undefined) {
          return `<td class="num" style="color:var(--muted);">–</td>`;
        }
        const dv = Number(baseV) - Number(runV);
        const cls = dv > 1e-6 ? "compare-delta-pos" : (dv < -1e-6 ? "compare-delta-neg" : "");
        return `<td class="num ${cls}">${escHtml(fmtSigned(dv, unit, dDigits))}</td>`;
      };

      let tableHtml = "";
      if (cmpData.eps_supported) {
        const epsColKey = (effMetric === "det" || effMetric === "eps_mean") ? "eps_mean" : effMetric;
        const epsInfo = window.RunCompare.metricInfo(cmpData, epsColKey);
        const epsColTitles = {
          eps_mean: "EPS ⌀",
          eps_p50: "EPS Med",
          eps_p10: "EPS P10",
          eps_p90: "EPS P90",
          eps_spread: "Spread",
          eps_prob: "EPS P",
        };
        const epsHeadLbl = epsColTitles[epsColKey] || "EPS";
        const baseDet = actIdx >= 0 ? baseRun.det?.[actIdx] : null;
        const baseEps = actIdx >= 0 ? baseRun[epsColKey]?.[actIdx] : null;
        const meanDetS = getMeanSeriesLocal(cmpData, "det");
        const meanEpsS = getMeanSeriesLocal(cmpData, epsColKey);
        const meanDet = actIdx >= 0 ? meanDetS.vals[actIdx] : null;
        const meanEps = actIdx >= 0 ? meanEpsS.vals[actIdx] : null;
        const meanDetCnt = actIdx >= 0 ? (meanDetS.counts[actIdx] ?? 0) : 0;
        const meanEpsCnt = actIdx >= 0 ? (meanEpsS.counts[actIdx] ?? 0) : 0;

        const rows = cmpData.runs.map((r, i) => {
          const col = colors[i % colors.length];
          const dv = actIdx >= 0 ? r.det?.[actIdx] : null;
          const ev = actIdx >= 0 ? r[epsColKey]?.[actIdx] : null;
          const cacheTip = `Im Cache: Det ${r.cached_det ?? 0} Std. · EPS ${r.cached_eps ?? 0} Std.`;
          const tag = r.is_base ? ` <strong>(Akt.)</strong>` : ` <small style="color:var(--muted);">(-${r.delta_h}h)</small>`;
          const dDetCell = r.is_base
            ? `<td class="num" style="color:var(--muted);">Basis</td>`
            : fmtDeltaCell(baseDet, dv, "", dec);
          const dEpsCell = r.is_base
            ? `<td class="num" style="color:var(--muted);">Basis</td>`
            : fmtDeltaCell(baseEps, ev, epsColKey === "eps_prob" ? "%" : "", epsInfo.dec);
          return `<tr title="${escHtml(cacheTip)}">
            <td class="run-col"><span class="compare-run-swatch" style="background:${col};margin-right:4px;"></span>${escHtml(r.label)}${tag}</td>
            <td class="num"><strong>${escHtml(fmtVal(dv, "", dec))}</strong></td>
            ${dDetCell}
            <td class="num eps-sep"><strong>${escHtml(fmtVal(ev, epsColKey === "eps_prob" ? "%" : "", epsInfo.dec))}</strong></td>
            ${dEpsCell}
          </tr>`;
        }).join("");
        const meanRow = `<tr class="compare-mean-row">
          <td class="run-col">⌀ Mittel <small style="font-weight:500;color:var(--muted);">(${meanDetCnt}/${meanEpsCnt})</small></td>
          <td class="num">${escHtml(fmtVal(meanDet, "", dec))}</td>
          ${fmtDeltaCell(baseDet, meanDet, "", dec)}
          <td class="num eps-sep">${escHtml(fmtVal(meanEps, epsColKey === "eps_prob" ? "%" : "", epsInfo.dec))}</td>
          ${fmtDeltaCell(baseEps, meanEps, epsColKey === "eps_prob" ? "%" : "", epsInfo.dec)}
        </tr>`;
        tableHtml = `
          <table class="compare-table reg-cmp-table">
            <thead>
              <tr>
                <th>Lauf (+${cmpData.hour}h)</th>
                <th class="num">Det${cmpData.unit ? ` (${escHtml(cmpData.unit)})` : ""}</th>
                <th class="num">Δ Det</th>
                <th class="num eps-sep">${escHtml(epsHeadLbl)}${epsInfo.unit ? ` (${escHtml(epsInfo.unit)})` : ""}</th>
                <th class="num">Δ EPS</th>
              </tr>
            </thead>
            <tbody>${rows}${meanRow}</tbody>
          </table>
        `;
      } else {
        const baseDet = actIdx >= 0 ? baseRun.det?.[actIdx] : null;
        const meanDetS = getMeanSeriesLocal(cmpData, "det");
        const meanDet = actIdx >= 0 ? meanDetS.vals[actIdx] : null;
        const meanDetCnt = actIdx >= 0 ? (meanDetS.counts[actIdx] ?? 0) : 0;
        const rows = cmpData.runs.map((r, i) => {
          const col = colors[i % colors.length];
          const dv = actIdx >= 0 ? r.det?.[actIdx] : null;
          const tag = r.is_base ? ` <strong>(Akt.)</strong>` : ` <small style="color:var(--muted);">(-${r.delta_h}h)</small>`;
          const dDetCell = r.is_base
            ? `<td class="num" style="color:var(--muted);">Basis</td>`
            : fmtDeltaCell(baseDet, dv, cmpData.unit, dec);
          return `<tr title="Im Cache: ${r.cached_det ?? 0} Std.">
            <td class="run-col"><span class="compare-run-swatch" style="background:${col};margin-right:4px;"></span>${escHtml(r.label)}${tag}</td>
            <td class="num"><strong>${escHtml(fmtVal(dv, cmpData.unit, dec))}</strong></td>
            ${dDetCell}
          </tr>`;
        }).join("");
        const meanRow = `<tr class="compare-mean-row">
          <td class="run-col">⌀ Mittel <small style="font-weight:500;color:var(--muted);">(${meanDetCnt}/${cmpData.runs.length})</small></td>
          <td class="num">${escHtml(fmtVal(meanDet, cmpData.unit, dec))}</td>
          ${fmtDeltaCell(baseDet, meanDet, cmpData.unit, dec)}
        </tr>`;
        tableHtml = `
          <table class="compare-table reg-cmp-table">
            <thead><tr><th>Lauf (+${cmpData.hour}h)</th><th class="num">Gebietsmittel</th><th class="num">Δ Akt − Lauf</th></tr></thead>
            <tbody>${rows}${meanRow}</tbody>
          </table>
        `;
      }

      return `
        <div class="chart-box" id="regCompareChartBox">
          <div class="chart-title">
            <span>Lauf-Vergleich Gebietsmittel (${escHtml(mInfo.label)})</span>
            <span class="chart-title-tools">
              <span class="compare-seg" role="group" aria-label="Darstellung Gebietsmittel-Laufvergleich">
                <button type="button" data-reg-rc-style="abs" class="${!isDiff ? "active" : ""}">Läufe</button>
                <button type="button" data-reg-rc-style="diff" class="${isDiff ? "active" : ""}">Δ Diff</button>
              </span>
              <button type="button" id="regBtnExpandCmp" class="chart-tool-btn" title="Gebietsmittel-Laufvergleich in Großansicht öffnen">⛶</button>
            </span>
          </div>
          ${buildCompareMetricButtonsHtml(cmpData, effMetric)}
          <div class="compare-legend-strip">${buildCompareLegendHtml(cmpData, rState.compareChartStyle)}</div>
          ${window.RunCompare.buildLineChartSvg(cmpData, effMetric, rState.compareChartStyle, { large: false })}
          ${tableHtml}
          ${buildCompareAlignNoteHtml(cmpData)}
        </div>
      `;
    }

    function openCompareModal(ctx) {
      const cmp = rState.lastCompareData;
      if (!cmp || !window.RunCompare || typeof opts.onOpenLargeChart !== "function") return;
      const effMetric = resolveCompareMetric(cmp, ctx.mode);
      const mInfo = window.RunCompare.metricInfo(cmp, effMetric);
      const isDiff = rState.compareChartStyle === "diff";
      const controlsHtml = `
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
          ${buildCompareMetricButtonsHtml(cmp, effMetric) || `<span></span>`}
          <span class="compare-seg" role="group" aria-label="Darstellung Großansicht">
            <button type="button" data-reg-rc-style="abs" class="${!isDiff ? "active" : ""}">Läufe</button>
            <button type="button" data-reg-rc-style="diff" class="${isDiff ? "active" : ""}">Δ Diff</button>
          </span>
        </div>
        <div class="compare-legend-strip" style="font-size:0.84rem;margin-bottom:8px;">${buildCompareLegendHtml(cmp, rState.compareChartStyle)}</div>
        ${window.RunCompare.buildLineChartSvg(cmp, effMetric, rState.compareChartStyle, { large: true })}
        ${buildCompareAlignNoteHtml(cmp)}
      `;
      opts.onOpenLargeChart(
        `Gebietsmittel Lauf-Vergleich (${isDiff ? "Differenz Δ" : "Absolut"}) – ${cmp.region?.name || ""}`,
        `${cmp.model_label} · ${cmp.label} · ${mInfo.label} · ${cmp.runs.map(r => r.label).join(" vs. ")}`,
        controlsHtml
      );
      const modalBody = document.getElementById("chartModalBody");
      if (modalBody) {
        bindCompareHandlers(modalBody, true);
      }
    }

    function bindCompareHandlers(rootEl, inModal) {
      rootEl.querySelectorAll("[data-reg-rc-style]").forEach(btn => {
        btn.addEventListener("click", () => {
          rState.compareChartStyle = btn.dataset.regRcStyle === "diff" ? "diff" : "abs";
          const ctx = opts.getQueryContext() || {};
          if (rState.lastData) renderData(rState.lastData);
          if (inModal) openCompareModal(ctx);
        });
      });
      rootEl.querySelectorAll("[data-reg-rc-metric]").forEach(btn => {
        btn.addEventListener("click", async () => {
          const nextM = btn.dataset.regRcMetric;
          if (!VALID_CMP_METRICS.includes(nextM)) return;
          rState.compareMetric = nextM;
          const ctx = opts.getQueryContext() || {};
          const needProb = needsProbForCompare(ctx, nextM);
          if (rState.lastCompareData && needProb && !rState.lastCompareData.exact_eps && ctx.compareActive && ctx.compareRuns?.length) {
            await fetchCompareOnly(ctx);
          } else if (rState.lastData) {
            renderData(rState.lastData);
          }
          if (inModal) openCompareModal(ctx);
        });
      });
    }

    async function fetchCompareOnly(ctx) {
      if (!ctx || !ctx.run || !ctx.compareActive || !ctx.compareRuns?.length) return;
      if (rState.cmpAbort) { try { rState.cmpAbort.abort(); } catch (_e) {} }
      rState.cmpAbort = new AbortController();
      const signal = rState.cmpAbort.signal;
      const cmpReqId = ++rState.cmpReqId;
      const needProb = needsProbForCompare(ctx);
      const cmpKey = buildCmpCacheKey(ctx, needProb);
      const cqs = buildCmpQueryParams(ctx, needProb);
      try {
        const resp = await fetch(`${opts.apiPrefix}/region-compare?${cqs.toString()}`, { cache: "no-store", signal });
        if (cmpReqId !== rState.cmpReqId || signal.aborted) return;
        const j = await resp.json();
        if (resp.ok && j.ok) {
          rState.lastCompareData = j;
          rState.lastCmpKey = cmpKey;
          if (rState.lastData) renderData(rState.lastData);
        }
      } catch (_e) {}
    }

    function renderData(d) {
      rState.lastData = d;
      const ctx = opts.getQueryContext() || {};
      const dec = Number.isFinite(Number(d.decimals)) ? Number(d.decimals) : 1;
      const a = d.active_stats || {};
      const isDiff = d.active_kind === "diff";
      const isMerge = d.active_kind === "merge";
      const isMean = d.active_kind === "mean";
      const fVal = isDiff ? fmtSigned : fmtVal;

      if (rState.activeTab === "region") {
        const nameEl = document.getElementById("detailName");
        const metaEl = document.getElementById("detailMeta");
        if (nameEl) nameEl.textContent = `${d.region?.name || "Gebiet"} · +${d.hour}h`;
        if (metaEl) {
          const fbNote = d.fallback_nearest ? " (Zentrum-Gitterpunkt)" : "";
          metaEl.textContent = `${d.model_label} ${d.run_short} · ${a.valid_cells ?? 0} Gitterpunkte${fbNote} · flächengewichtet (cos φ)`;
        }
      }

      if (typeof opts.onRegionHighlight === "function") {
        opts.onRegionHighlight(rState.activeTab === "region" ? (d.region?.rings || []) : []);
      }

      const hasCompareBox = Boolean(
        ctx.compareActive &&
        Array.isArray(ctx.compareRuns) && ctx.compareRuns.length &&
        window.RunCompare &&
        rState.lastCompareData &&
        Array.isArray(rState.lastCompareData.runs) && rState.lastCompareData.runs.length >= 2
      );
      const isMeanCmp = ctx.compareMapMode === "mean";
      const refRunId = ctx.comparePrimaryRef || ctx.refRun || (ctx.compareRuns && ctx.compareRuns[0]) || "";
      const badgeFor = mKey => {
        if (!hasCompareBox) return "";
        return isMeanCmp
          ? window.RunCompare.getActiveMeanBadgeHtml(rState.lastCompareData, mKey)
          : window.RunCompare.getActiveDeltaBadgeHtml(rState.lastCompareData, mKey, refRunId);
      };

      const modeLabels = {
        det: "Hauptlauf",
        eps_mean: "EPS Mittel",
        eps_p50: "EPS Median (P50)",
        eps_p10: "EPS P10",
        eps_p90: "EPS P90",
        eps_spread: "EPS Spread",
        eps_prob: "Wahrscheinlichkeit",
      };
      const mi = d.merged_info || {};
      const heroBadge = isMerge
        ? `<span class="reg-badge">⊕ Kombi-Lauf (${mi.det_count || (d.used_runs || []).length} Läufe${mi.eps_member_count > 0 ? ` · ${mi.eps_member_count} EPS` : ""})</span>`
        : (isMean
          ? `<span class="reg-badge">⌀ Lauf-Mittel (${(d.used_runs || []).length}×)</span>`
          : (isDiff ? `<span class="reg-badge">Δ Lauf-Diff</span>` : `<span class="reg-badge">${escHtml(modeLabels[d.mode] || d.mode)}</span>`));

      const heroHtml = `
        <div class="reg-hero">
          <div class="reg-hero-lbl">Gebietsmittel (${escHtml(d.label)}) ${heroBadge}</div>
          <div class="reg-hero-val">${escHtml(fVal(a.mean, d.active_unit, dec))}</div>
          <div class="reg-hero-sub">
            Spanne im Gebiet: <strong>${escHtml(fVal(a.min, d.active_unit, dec))}</strong> bis <strong>${escHtml(fVal(a.max, d.active_unit, dec))}</strong>
            · Gebiets-Median: <strong>${escHtml(fVal(a.p50, d.active_unit, dec))}</strong>
            ${a.std !== null && a.std !== undefined ? `· σ ${escHtml(fmtVal(a.std, d.active_unit, dec))}` : ""}
          </div>
        </div>
      `;

      // Vergleich Hauptlauf vs. EPS Gebietsmittel
      const detS = d.det_stats;
      const epsA = d.eps_area || {};
      const sym = d.op === "le" ? "≤" : "≥";
      const thrLabel = `${sym} ${String(d.threshold).replace(".", ",")} ${d.unit}`;
      let cardsHtml = `<div class="reg-stat-grid">`;
      cardsHtml += `
        <div class="reg-stat">
          <div class="lbl">Hauptlauf (+${d.hour}h)</div>
          <div class="val">${detS && detS.mean !== null ? escHtml(fmtVal(detS.mean, d.unit, dec)) : "–"}${badgeFor("det")}</div>
          <div class="sub">${detS && detS.min !== null ? `Min ${escHtml(fmtVal(detS.min, d.unit, dec))} · Max ${escHtml(fmtVal(detS.max, d.unit, dec))}` : "Nicht im Cache"}</div>
        </div>
      `;
      if (d.eps_supported) {
        if (epsA.available) {
          cardsHtml += `
            <div class="reg-stat">
              <div class="lbl">EPS-Mittel (${epsA.members_count} M.)</div>
              <div class="val">${escHtml(fmtVal(epsA.mean, d.unit, dec))}${badgeFor("eps_mean")}</div>
              <div class="sub">P10–P90 Gebietsmittel: ${escHtml(fmtVal(epsA.p10, "", dec))}–${escHtml(fmtVal(epsA.p90, d.unit, dec))} (Med. ${escHtml(fmtVal(epsA.p50, d.unit, dec))})</div>
            </div>
          `;
        } else {
          const canStep = d.eps_step <= 1 || (d.hour % d.eps_step === 0);
          const loadBtnHtml = canStep
            ? `<button type="button" id="regBtnLoadEps" class="reg-action-btn" style="margin-top:4px;">EPS für +${d.hour}h laden</button>`
            : `<div class="sub">EPS nur in ${d.eps_step}h-Schritten</div>`;
          cardsHtml += `
            <div class="reg-stat">
              <div class="lbl">EPS-Mittel (Gebiet)</div>
              <div class="val" style="font-size:0.8rem;color:var(--muted);">Noch nicht geladen</div>
              ${loadBtnHtml}
            </div>
          `;
        }
      }
      if (a.area_hit_pct !== null && a.area_hit_pct !== undefined) {
        cardsHtml += `
          <div class="reg-stat">
            <div class="lbl">Flächenanteil (${escHtml(thrLabel)})</div>
            <div class="val">${String(a.area_hit_pct).replace(".", ",")} %</div>
            <div class="sub">der Gebietsfläche im akt. Layer</div>
          </div>
        `;
      }
      if (epsA.available && epsA.prob !== null && epsA.prob !== undefined) {
        cardsHtml += `
          <div class="reg-stat">
            <div class="lbl">EPS P(Gebietsmittel ${escHtml(thrLabel)})</div>
            <div class="val">${String(epsA.prob).replace(".", ",")} %${badgeFor("eps_prob")}</div>
            <div class="sub">Min ${escHtml(fmtVal(epsA.min, d.unit, dec))} · Max ${escHtml(fmtVal(epsA.max, d.unit, dec))}</div>
          </div>
        `;
      }
      cardsHtml += `</div>`;

      // Gebietsmittel-Laufvergleich (Hauptläufe & Ensembles) oder kompakter Aktivierungs-Hinweis
      let compareHtml = "";
      if (hasCompareBox) {
        compareHtml = buildRegionCompareBoxHtml(rState.lastCompareData, ctx);
      } else if (!ctx.compareActive && ctx.hasOtherRuns && typeof opts.onToggleCompare === "function") {
        compareHtml = `
          <div class="reg-cmp-callout">
            <span>Lauf-Vergleich für Hauptlauf &amp; Ensemble im Gebietsmittel</span>
            <button type="button" id="regBtnEnableCompare" class="reg-action-btn">⇄ Lauf-Vergleich</button>
          </div>
        `;
      }

      // Lauf-Mittel Einzel-Lauf-Aufschlüsselung (nur wenn keine Vergleichskarte die Tabelle bereits zeigt)
      let perRunHtml = "";
      if (isMean && !hasCompareBox && Array.isArray(d.per_run_area) && d.per_run_area.length) {
        const rows = d.per_run_area.map(r => `
          <tr>
            <td>${escHtml(r.label)} <small style="color:var(--muted);">(+${r.lead_h}h)</small></td>
            <td class="num"><strong>${escHtml(fmtVal(r.mean, d.active_unit, dec))}</strong></td>
          </tr>
        `).join("");
        perRunHtml = `
          <div class="chart-box">
            <div class="chart-title"><span>Gebietsmittel pro Lauf (${escHtml(d.region?.name || "")})</span></div>
            <table class="compare-table">
              <thead><tr><th>Lauf (Zielzeit +${d.hour}h)</th><th class="num">Gebietsmittel</th></tr></thead>
              <tbody>
                ${rows}
                <tr class="compare-mean-row">
                  <td>⌀ Lauf-Mittel (${d.per_run_area.length} Läufe)</td>
                  <td class="num">${escHtml(fmtVal(a.mean, d.active_unit, dec))}</td>
                </tr>
              </tbody>
            </table>
          </div>
        `;
      }

      // Zeitverlauf SVG
      const hasAicon = Array.isArray(d.timeseries) && d.timeseries.some(p => p.aicon_mean !== null && p.aicon_mean !== undefined);
      const leg = `<span style="color:#0284c7;">―</span> Det` +
        (d.eps_supported ? ` · <span style="color:#7c3aed;">┅</span> EPS Mittel/P10–90` : "") +
        (hasAicon ? ` · <span style="color:#d97706;">―</span> AICON` : "");
      const tsHtml = `
        <div class="chart-box">
          <div class="chart-title">
            <span>Zeitverlauf Gebietsmittel (${escHtml(d.region?.name || "")})</span>
            <span class="chart-title-tools">
              <span style="font-weight:500;">${leg}</span>
              <button type="button" id="regBtnExpandTs" class="chart-tool-btn" title="Gebiets-Verlauf in Großansicht öffnen">⛶</button>
            </span>
          </div>
          ${buildRegionTimeseriesSvg(d.timeseries, d.unit, d.hour, dec, { large: false })}
        </div>
      `;

      const body = regionPane.querySelector("#regResultBody");
      if (body) {
        body.innerHTML = heroHtml + cardsHtml + compareHtml + perRunHtml + tsHtml;
        const loadEpsBtn = body.querySelector("#regBtnLoadEps");
        if (loadEpsBtn && typeof opts.onRequestLoadEps === "function") {
          loadEpsBtn.addEventListener("click", () => opts.onRequestLoadEps());
        }
        const cmpEnableBtn = body.querySelector("#regBtnEnableCompare");
        if (cmpEnableBtn && typeof opts.onToggleCompare === "function") {
          cmpEnableBtn.addEventListener("click", () => opts.onToggleCompare());
        }
        const expCmpBtn = body.querySelector("#regBtnExpandCmp");
        if (expCmpBtn) {
          expCmpBtn.addEventListener("click", () => openCompareModal(opts.getQueryContext() || {}));
        }
        bindCompareHandlers(body, false);
        const expBtn = body.querySelector("#regBtnExpandTs");
        if (expBtn && typeof opts.onOpenLargeChart === "function") {
          expBtn.addEventListener("click", () => {
            const largeSvg = buildRegionTimeseriesSvg(d.timeseries, d.unit, d.hour, dec, { large: true });
            opts.onOpenLargeChart(
              `Gebietsmittel – ${d.region?.name || ""}`,
              `${d.model_label} ${d.run_short} · ${d.label} (${d.unit})`,
              `<div style="margin-bottom:8px;font-size:0.82rem;color:var(--muted);">${leg}</div>${largeSvg}`
            );
          });
        }
      }
    }

    async function refresh(showSpinner = false) {
      if (rState.activeTab !== "region") return;
      ensureRegionScaffold();
      if (!rState.regions.length) {
        try {
          rState.regions = await loadRegionsCatalog();
          renderRegionOptions();
        } catch (err) {
          const b = regionPane.querySelector("#regResultBody");
          if (b) b.innerHTML = `<div class="placeholder">Fehler beim Laden der Gebiete: ${escHtml(err?.message || err)}</div>`;
          return;
        }
      }
      const ctx = opts.getQueryContext();
      if (!ctx || !ctx.run) return;
      if (ctx.mode !== rState.lastSeenMode) {
        rState.lastSeenMode = ctx.mode;
        rState.compareMetric = "auto";
      }

      if (rState.abort) { try { rState.abort.abort(); } catch (_e) {} }
      rState.abort = new AbortController();
      const signal = rState.abort.signal;
      const reqId = ++rState.reqId;

      const body = regionPane.querySelector("#regResultBody");
      if (showSpinner && body) {
        body.innerHTML = `<div class="placeholder">⏳ Berechne Gebietsmittel…</div>`;
      }

      const qs = new URLSearchParams({
        run: ctx.run,
        param: ctx.param,
        hour: String(ctx.hour),
        mode: ctx.mode,
        region: rState.selectedRegion || "DE-ST",
        threshold: String(ctx.threshold ?? 0),
        op: ctx.op || "ge",
      });
      if (ctx.gustFast) qs.set("gust_fast", "1");
      if (ctx.mergeRuns && ctx.mergeRuns.length) qs.set("merge_runs", ctx.mergeRuns.join(","));
      else if (ctx.meanRuns && ctx.meanRuns.length) qs.set("mean_runs", ctx.meanRuns.join(","));
      else if (ctx.refRun) qs.set("ref_run", ctx.refRun);
      if (rState.selectedRegion === "CUSTOM_BBOX" && rState.customBbox) {
        qs.set("lat_min", rState.customBbox.lat_min.toFixed(5));
        qs.set("lat_max", rState.customBbox.lat_max.toFixed(5));
        qs.set("lon_min", rState.customBbox.lon_min.toFixed(5));
        qs.set("lon_max", rState.customBbox.lon_max.toFixed(5));
      }

      const tsKey = [
        ctx.run, ctx.param, ctx.mode,
        ctx.mode === "aicon" ? "aicon" : "",
        (opts.apiPrefix === "/api/icon-eu" && ctx.hour > 120) ? "gt120" : "",
        rState.selectedRegion || "DE-ST",
        ctx.gustFast ? 1 : 0, (ctx.mergeRuns || []).join(","), (ctx.meanRuns || []).join(","),
        ctx.refRun || "", rState.customBbox ? JSON.stringify(rState.customBbox) : "",
        ctx.threshold ?? 0, ctx.op || "ge", rState.cacheVersion, ctx.cacheVersion ?? 0,
      ].join("|");
      const canSkipTs = Boolean(
        rState.lastData &&
        Array.isArray(rState.lastData.timeseries) &&
        rState.lastData.timeseries.length > 0 &&
        tsKey === rState.lastTsKey
      );
      if (canSkipTs) qs.set("skip_ts", "1");

      // Gebietsmittel-Laufvergleich parallel anfordern (oder bei Zeit-Scrub direkt wiederverwenden)
      let cmpPromise = null;
      if (ctx.compareActive && Array.isArray(ctx.compareRuns) && ctx.compareRuns.length) {
        const needProb = needsProbForCompare(ctx);
        const cmpKey = buildCmpCacheKey(ctx, needProb);
        if (rState.lastCompareData && cmpKey === rState.lastCmpKey) {
          rState.lastCompareData = { ...rState.lastCompareData, hour: ctx.hour };
        } else {
          if (rState.cmpAbort) { try { rState.cmpAbort.abort(); } catch (_e) {} }
          rState.cmpAbort = new AbortController();
          const cSignal = rState.cmpAbort.signal;
          const cmpReqId = ++rState.cmpReqId;
          const cqs = buildCmpQueryParams(ctx, needProb);
          cmpPromise = fetch(`${opts.apiPrefix}/region-compare?${cqs.toString()}`, { cache: "no-store", signal: cSignal })
            .then(async cResp => {
              const cj = await cResp.json();
              if (cmpReqId !== rState.cmpReqId || cSignal.aborted) return;
              if (cResp.ok && cj.ok) {
                rState.lastCompareData = cj;
                rState.lastCmpKey = cmpKey;
              } else {
                rState.lastCompareData = null;
                rState.lastCmpKey = "";
              }
            })
            .catch(err => {
              if (err && err.name === "AbortError") return;
              if (cmpReqId !== rState.cmpReqId) return;
              rState.lastCompareData = null;
              rState.lastCmpKey = "";
            });
        }
      } else {
        if (rState.cmpAbort) { try { rState.cmpAbort.abort(); } catch (_e) {} }
        rState.lastCompareData = null;
        rState.lastCmpKey = "";
      }

      try {
        const statsPromise = fetch(`${opts.apiPrefix}/region-stats?${qs.toString()}`, { cache: "no-store", signal })
          .then(async resp => ({ resp, j: await resp.json() }));
        const [{ resp, j }] = await Promise.all([statsPromise, cmpPromise || Promise.resolve()]);
        if (reqId !== rState.reqId || signal.aborted) return;
        if (!resp.ok || !j.ok) {
          throw new Error(j.error || `HTTP ${resp.status}`);
        }
        if (j.ts_skipped && canSkipTs && rState.lastData) {
          j.timeseries = rState.lastData.timeseries;
        }
        rState.lastTsKey = tsKey;
        renderData(j);
      } catch (err) {
        if (err && err.name === "AbortError") return;
        if (reqId !== rState.reqId) return;
        if (body) body.innerHTML = `<div class="placeholder" style="color:#b91c1c;">⚠️ ${escHtml(err?.message || "Fehler bei der Berechnung")}</div>`;
      }
    }

    function setTab(tab) {
      const next = tab === "region" ? "region" : "point";
      rState.activeTab = next;
      tabBar.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.dataset.dtab === next));
      detailBody.style.display = next === "point" ? "" : "none";
      regionPane.style.display = next === "region" ? "" : "none";
      if (typeof opts.onTabChange === "function") opts.onTabChange(next);
      if (next !== "region") {
        setDrawMode(false);
        if (typeof opts.onRegionHighlight === "function") opts.onRegionHighlight([]);
        if (typeof opts.onSwitchToPoint === "function") opts.onSwitchToPoint();
      } else {
        refresh(true);
      }
    }

    tabBar.querySelectorAll("button").forEach(btn => {
      btn.addEventListener("click", () => setTab(btn.dataset.dtab));
    });

    // Rechteck-Zeichen-Interaktion direkt auf der Karte (capture phase, damit Normal-Pan/Klick pausiert)
    if (mapStage && drawRectEl) {
      mapStage.addEventListener("pointerdown", ev => {
        if (!rState.drawMode || ev.button !== 0) return;
        if (ev.target.closest(".map-zoom-controls, .map-expand-btn, .expanded-point-pill")) return;
        ev.preventDefault();
        ev.stopPropagation();
        const r = mapStage.getBoundingClientRect();
        rState.drawing = true;
        rState.drawStartX = ev.clientX - r.left;
        rState.drawStartY = ev.clientY - r.top;
        drawRectEl.style.left = `${rState.drawStartX}px`;
        drawRectEl.style.top = `${rState.drawStartY}px`;
        drawRectEl.style.width = "0px";
        drawRectEl.style.height = "0px";
        drawRectEl.style.display = "block";
      }, true);

      window.addEventListener("pointermove", ev => {
        if (!rState.drawing) return;
        const r = mapStage.getBoundingClientRect();
        const x = Math.max(0, Math.min(r.width, ev.clientX - r.left));
        const y = Math.max(0, Math.min(r.height, ev.clientY - r.top));
        const x0 = Math.min(rState.drawStartX, x);
        const y0 = Math.min(rState.drawStartY, y);
        drawRectEl.style.left = `${x0}px`;
        drawRectEl.style.top = `${y0}px`;
        drawRectEl.style.width = `${Math.abs(x - rState.drawStartX)}px`;
        drawRectEl.style.height = `${Math.abs(y - rState.drawStartY)}px`;
      });

      window.addEventListener("pointerup", ev => {
        if (!rState.drawing) return;
        rState.drawing = false;
        const r = mapStage.getBoundingClientRect();
        const x = Math.max(0, Math.min(r.width, ev.clientX - r.left));
        const y = Math.max(0, Math.min(r.height, ev.clientY - r.top));
        drawRectEl.style.display = "none";
        if (Math.abs(x - rState.drawStartX) < 8 || Math.abs(y - rState.drawStartY) < 8) return;
        const ctx = opts.getQueryContext();
        const vb = ctx?.visibleBounds;
        if (!vb || r.width <= 0 || r.height <= 0) return;
        const fx0 = Math.min(rState.drawStartX, x) / r.width;
        const fx1 = Math.max(rState.drawStartX, x) / r.width;
        const fy0 = Math.min(rState.drawStartY, y) / r.height;
        const fy1 = Math.max(rState.drawStartY, y) / r.height;
        rState.customBbox = {
          lon_min: vb.lon_min + fx0 * (vb.lon_max - vb.lon_min),
          lon_max: vb.lon_min + fx1 * (vb.lon_max - vb.lon_min),
          lat_max: vb.lat_max - fy0 * (vb.lat_max - vb.lat_min),
          lat_min: vb.lat_max - fy1 * (vb.lat_max - vb.lat_min),
        };
        rState.selectedRegion = "CUSTOM_BBOX";
        setDrawMode(false);
        renderRegionOptions();
        refresh(true);
      });
    }

    return {
      isActive: () => rState.activeTab === "region",
      isDrawMode: () => rState.drawMode,
      setTab,
      openRegionTab: () => setTab("region"),
      refresh,
      getHighlightRings: () => (rState.activeTab === "region" ? (rState.lastData?.region?.rings || []) : []),
    };
  }

  window.RegionStats = { mount };
})();
