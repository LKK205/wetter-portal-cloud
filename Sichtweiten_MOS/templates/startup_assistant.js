(() => {
  "use strict";

  const SEEN_KEY = "portal_startup_seen_id";
  const THEME_KEY = "portal_theme";
  const DEFAULT_CLOUD_MODEL_ORDER = ["icon_eu", "aicon", "icon_d2", "aifs", "ifs"];
  const CLOUD_MODEL_LABELS = {
    icon_eu: "ICON-EU",
    aicon: "AICON (ICON-AI)",
    icon_d2: "ICON-D2",
    aifs: "AIFS",
    ifs: "IFS",
  };
  let info = null;
  let pollTimer = null;
  let cloudPollTimer = null;
  let ghPollTimer = null;
  let _ghPollingWant = false;
  let _ghTrackedRunId = null;
  let modalEl = null;
  let navBtnEl = null;
  let navPillEl = null;
  let themeBtnEl = null;
  let isOpen = false;
  let modalOpenSeq = 0;
  const userEditedRuns = new Set();

  function isDark() {
    try { return localStorage.getItem(THEME_KEY) === "dark"; } catch (_e) { return false; }
  }

  const ICON_SUN = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>';
  const ICON_MOON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>';
  const ICON_DATA = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14a9 3 0 0 0 18 0V5"/><path d="M3 12a9 3 0 0 0 18 0"/></svg>';

  function applyTheme(dark) {
    document.documentElement.classList.toggle("dark-mode", dark);
    try { localStorage.setItem(THEME_KEY, dark ? "dark" : "light"); } catch (_e) {}
    if (themeBtnEl) {
      themeBtnEl.innerHTML = dark ? `${ICON_SUN}<span>Hell</span>` : `${ICON_MOON}<span>Dunkel</span>`;
      themeBtnEl.setAttribute("aria-pressed", dark ? "true" : "false");
      themeBtnEl.title = dark ? "Zum hellen Design wechseln" : "Zum dunklen Design wechseln";
    }
  }

  const fmtMb = (v) => `${Number(v || 0).toFixed(1).replace(".", ",")} MB`;
  const esc = (s) => String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  function injectStyles() {
    if (document.getElementById("portalStartupStyle")) return;
    const st = document.createElement("style");
    st.id = "portalStartupStyle";
    st.textContent = `
      .psa-nav-actions {
        margin-left: auto;
        display: inline-flex;
        align-items: center;
        gap: 8px;
      }
      .psa-theme-btn {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        background: rgba(255, 255, 255, 0.12);
        color: #f1f5f9;
        border: 1px solid rgba(255, 255, 255, 0.25);
        border-radius: 999px;
        padding: 4px 11px;
        font-size: 0.78rem;
        font-weight: 600;
        cursor: pointer;
        transition: background 0.15s, border-color 0.15s;
        white-space: nowrap;
      }
      .psa-theme-btn:hover { background: rgba(255, 255, 255, 0.22); border-color: rgba(255, 255, 255, 0.45); }
      .psa-nav-btn {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: rgba(59, 130, 246, 0.22);
        color: #eff6ff;
        border: 1px solid rgba(96, 165, 250, 0.45);
        border-radius: 999px;
        padding: 4px 12px;
        font-size: 0.78rem;
        font-weight: 600;
        cursor: pointer;
        transition: background 0.15s, border-color 0.15s;
        white-space: nowrap;
      }
      .psa-nav-btn:hover { background: rgba(59, 130, 246, 0.38); border-color: rgba(147, 197, 253, 0.8); }
      .psa-notes-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 28px;
        height: 26px;
        padding: 0 9px;
        background: rgba(255, 255, 255, 0.12);
        color: #f1f5f9;
        border: 1px solid rgba(255, 255, 255, 0.25);
        border-radius: 999px;
        font-size: 0.78rem;
        font-weight: 700;
        text-decoration: none;
        cursor: pointer;
        transition: background 0.15s, border-color 0.15s, color 0.15s;
        white-space: nowrap;
      }
      .psa-notes-btn:hover { background: rgba(255, 255, 255, 0.24); border-color: rgba(255, 255, 255, 0.48); color: #fff; }
      .psa-notes-btn.active { background: #2563eb; border-color: #60a5fa; color: #fff; }
      .psa-nav-pill {
        display: none;
        background: #22c55e;
        color: #052e16;
        border-radius: 999px;
        padding: 1px 6px;
        font-size: 0.7rem;
        font-weight: 700;
      }
      .psa-nav-pill.show { display: inline-block; }

      .psa-backdrop {
        position: fixed;
        inset: 0;
        z-index: 9999;
        background: rgba(15, 23, 42, 0.70);
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      .psa-backdrop.hidden { display: none; }
      .psa-modal {
        width: min(760px, 100%);
        max-height: 90vh;
        display: flex;
        flex-direction: column;
        background: #ffffff;
        color: #0f172a;
        border-radius: 14px;
        box-shadow: 0 24px 60px rgba(15, 23, 42, 0.35);
        overflow: hidden;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        font-size: 13.5px;
      }
      .psa-head {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 12px;
        padding: 16px 20px 12px;
        background: linear-gradient(135deg, #0b2540 0%, #133b63 100%);
        color: #fff;
      }
      .psa-head h2 { margin: 0; font-size: 1.12rem; font-weight: 700; }
      .psa-head p { margin: 4px 0 0; font-size: 0.8rem; color: #cbd5e1; }
      .psa-close {
        background: rgba(255,255,255,0.12);
        color: #fff;
        border: 0;
        border-radius: 8px;
        width: 30px;
        height: 30px;
        font-size: 1rem;
        cursor: pointer;
        flex-shrink: 0;
      }
      .psa-close:hover { background: rgba(255,255,255,0.24); }
      .psa-body {
        padding: 14px 20px;
        overflow-y: auto;
        display: flex;
        flex-direction: column;
        gap: 14px;
      }
      .psa-section {
        border: 1px solid #e2e8f0;
        border-radius: 10px;
        padding: 12px 14px;
        background: #f8fafc;
      }
      .psa-sec-head {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        margin-bottom: 10px;
      }
      .psa-sec-title { font-weight: 700; font-size: 0.94rem; color: #0f172a; }
      .psa-badge {
        font-size: 0.75rem;
        color: #334155;
        background: #e2e8f0;
        border-radius: 999px;
        padding: 2px 9px;
        font-weight: 600;
      }
      .psa-presets { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
      .psa-chip {
        border: 1px solid #cbd5e1;
        background: #fff;
        color: #1e293b;
        border-radius: 999px;
        padding: 3px 10px;
        font-size: 0.76rem;
        font-weight: 600;
        cursor: pointer;
      }
      .psa-chip:hover { background: #eff6ff; border-color: #60a5fa; color: #1d4ed8; }
      .psa-list { display: flex; flex-direction: column; gap: 7px; }
      .psa-row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        padding: 7px 10px;
        border-radius: 8px;
        background: #fff;
        border: 1px solid #e2e8f0;
      }
      .psa-row label { display: inline-flex; align-items: center; gap: 7px; cursor: pointer; font-weight: 500; }
      .psa-row small { color: #64748b; font-size: 0.75rem; }
      .psa-sub {
        margin: 4px 0 2px 24px;
        display: flex;
        flex-wrap: wrap;
        gap: 6px 14px;
        font-size: 0.78rem;
        color: #334155;
      }
      .psa-sub label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }
      .psa-select {
        border: 1px solid #cbd5e1;
        border-radius: 7px;
        padding: 4px 8px;
        font-size: 0.8rem;
        background: #fff;
        color: #0f172a;
        max-width: 100%;
      }
      .psa-model-card {
        display: flex;
        flex-direction: column;
        gap: 7px;
        padding: 9px 11px;
        border-radius: 8px;
        background: #fff;
        border: 1px solid #e2e8f0;
      }
      .psa-model-head {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        font-weight: 600;
      }
      .psa-res-grid {
        display: flex;
        flex-wrap: wrap;
        align-items: flex-end;
        gap: 8px 12px;
      }
      .psa-ctrl-field {
        display: inline-flex;
        flex-direction: column;
        gap: 2px;
        font-size: 0.72rem;
        font-weight: 600;
        color: #475569;
      }
      .psa-extra-opt {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        font-size: 0.76rem;
        color: #334155;
        cursor: pointer;
      }
      .psa-custom-box {
        margin-top: 6px;
        padding: 8px 10px;
        background: #f1f5f9;
        border: 1px solid #cbd5e1;
        border-radius: 8px;
        display: none;
      }
      .psa-custom-box.show { display: block; }
      .psa-custom-tools {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        margin-bottom: 6px;
        font-size: 0.75rem;
      }
      .psa-param-grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
        gap: 5px 10px;
      }
      .psa-param-item {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        background: #fff;
        border: 1px solid #e2e8f0;
        border-radius: 6px;
        padding: 4px 8px;
        font-size: 0.76rem;
      }
      .psa-param-checks { display: inline-flex; align-items: center; gap: 8px; flex-shrink: 0; }
      .psa-param-checks label { display: inline-flex; align-items: center; gap: 3px; cursor: pointer; font-weight: 600; color: #334155; }
      .psa-param-checks label.disabled { opacity: 0.4; cursor: not-allowed; }
      .psa-status {
        display: none;
        padding: 10px 12px;
        border-radius: 9px;
        border: 1px solid #bae6fd;
        background: #f0f9ff;
        color: #0c4a6e;
        font-size: 0.82rem;
      }
      .psa-status.show { display: block; }
      .psa-status a { color: inherit; font-weight: 700; text-decoration: underline; }
      .psa-status.ok { border-color: #bbf7d0; background: #f0fdf4; color: #166534; }
      .psa-status.err { border-color: #fecaca; background: #fef2f2; color: #991b1b; }
      .psa-cloud-box {
        border: 1px solid #bfdbfe;
        background: #eff6ff;
      }
      .psa-cloud-runs {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
        margin: 6px 0 8px;
      }
      .psa-cloud-tag {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        font-size: 0.74rem;
        padding: 2px 8px;
        border-radius: 999px;
        background: #fff;
        border: 1px solid #cbd5e1;
        color: #1e293b;
        font-weight: 600;
      }
      .psa-prio-wrap {
        margin: 8px 0 4px;
        padding: 8px 10px;
        border-radius: 8px;
        background: rgba(255, 255, 255, 0.7);
        border: 1px solid #bfdbfe;
      }
      .psa-prio-head {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        margin-bottom: 6px;
        font-size: 0.75rem;
        font-weight: 600;
        color: #334155;
      }
      .psa-prio-list {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .psa-prio-item {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 4px 6px 4px 7px;
        border-radius: 8px;
        background: #fff;
        border: 1px solid #cbd5e1;
        color: #0f172a;
        font-size: 0.75rem;
        font-weight: 600;
        cursor: grab;
        user-select: none;
        transition: opacity 0.15s, border-color 0.15s, background 0.15s;
      }
      .psa-prio-item:active { cursor: grabbing; }
      .psa-prio-item.dragging { opacity: 0.45; }
      .psa-prio-item.drag-over { border-color: #2563eb; background: #dbeafe; }
      .psa-prio-item.disabled { opacity: 0.55; }
      .psa-prio-item label {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        cursor: pointer;
        margin: 0;
      }
      .psa-prio-num {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 17px;
        height: 17px;
        padding: 0 4px;
        border-radius: 999px;
        background: #dbeafe;
        color: #1e40af;
        font-size: 0.68rem;
        font-weight: 700;
      }
      .psa-prio-arrows {
        display: inline-flex;
        align-items: center;
        gap: 2px;
        margin-left: 2px;
      }
      .psa-prio-arrow {
        border: 1px solid #cbd5e1;
        background: #f8fafc;
        color: #334155;
        border-radius: 5px;
        width: 20px;
        height: 20px;
        padding: 0;
        font-size: 0.65rem;
        line-height: 1;
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        justify-content: center;
      }
      .psa-prio-arrow:hover:not(:disabled) { background: #e0f2fe; border-color: #60a5fa; color: #1d4ed8; }
      .psa-prio-arrow:disabled { opacity: 0.35; cursor: not-allowed; }
      .psa-auto-prune-row {
        background: #eff6ff;
        border-color: #bfdbfe;
      }
      .psa-auto-prune-ctrl {
        display: inline-flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px;
        font-weight: 600;
        font-size: 0.8rem;
        cursor: pointer;
      }
      .psa-lan-bar {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        padding: 6px 10px;
        border-radius: 8px;
        background: #f1f5f9;
        border: 1px solid #e2e8f0;
        font-size: 0.76rem;
        color: #334155;
      }
      .psa-lan-bar code {
        background: #fff;
        border: 1px solid #cbd5e1;
        border-radius: 5px;
        padding: 1px 6px;
        font-size: 0.75rem;
        user-select: all;
      }
      .psa-prog-bar {
        height: 8px;
        background: #dbeafe;
        border-radius: 999px;
        overflow: hidden;
        margin: 7px 0 4px;
      }
      .psa-prog-fill {
        height: 100%;
        width: 0%;
        background: linear-gradient(90deg, #0284c7, #2563eb);
        transition: width 0.25s ease;
      }
      .psa-foot {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        padding: 12px 20px;
        border-top: 1px solid #e2e8f0;
        background: #f8fafc;
      }
      .psa-foot-right { display: flex; flex-wrap: wrap; gap: 8px; }
      .psa-btn {
        border: 1px solid #cbd5e1;
        background: #fff;
        color: #0f172a;
        border-radius: 8px;
        padding: 7px 14px;
        font-size: 0.83rem;
        font-weight: 600;
        cursor: pointer;
      }
      .psa-btn:hover { background: #f1f5f9; }
      .psa-btn-primary {
        background: #0284c7;
        border-color: #0284c7;
        color: #fff;
      }
      .psa-btn-primary:hover { background: #0369a1; border-color: #0369a1; }
      .psa-btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }
      .psa-btn-danger {
        background: #fff;
        border-color: #fca5a5;
        color: #b91c1c;
      }
      .psa-btn-danger:hover { background: #fef2f2; }

      /* -------- Portal-wide Dark Mode -------- */
      html.dark-mode {
        --bg: #0b1220;
        --panel: #111c2e;
        --card: #111c2e;
        --border: #24344d;
        --text: #e2e8f0;
        --muted: #94a3b8;
        --accent: #3b82f6;
        --accent-soft: #1e3a5f;
        --shadow: 0 4px 16px rgba(0, 0, 0, 0.42);
        color-scheme: dark;
      }
      html.dark-mode body { background: var(--bg); color: var(--text); }
      html.dark-mode .top-nav { background: #050b14; border-bottom-color: rgba(148, 163, 184, 0.16); }
      html.dark-mode header { background: linear-gradient(120deg, #091829 0%, #102a46 100%); }
      html.dark-mode .preload-select option { background: #0f172a; color: #e2e8f0; }
      html.dark-mode .hdr-btn,
      html.dark-mode .refresh-btn { background: #1e293b; color: #f1f5f9; border-color: #334155; }
      html.dark-mode .hdr-btn:hover:not(:disabled),
      html.dark-mode .refresh-btn:hover:not(:disabled) { background: #334155; }
      html.dark-mode .hdr-btn.secondary { background: rgba(255, 255, 255, 0.10); color: #e2e8f0; border-color: rgba(148, 163, 184, 0.35); }
      html.dark-mode .hdr-btn.secondary:hover:not(:disabled) { background: rgba(255, 255, 255, 0.18); }

      html.dark-mode .btn-group { background: #0f172a; border-color: var(--border); }
      html.dark-mode button { background: #162338; color: var(--text); border-color: var(--border); }
      html.dark-mode button:hover:not(:disabled) { background: #1e304c; }
      html.dark-mode button.active,
      html.dark-mode .preset-btn.active { background: #1d4ed8; color: #fff; border-color: #3b82f6; }
      html.dark-mode button.extrem-btn.active { background: #7c3aed; color: #fff; border-color: #8b5cf6; }
      html.dark-mode .prec-toggle-btn.active { background: #0284c7; color: #fff; border-color: #38bdf8; }
      html.dark-mode input[type="number"],
      html.dark-mode input[type="text"],
      html.dark-mode input[type="search"],
      html.dark-mode select { background: #0f172a; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .stop-btn { background: #3b1219; color: #fecaca; border-color: #7f1d1d; }
      html.dark-mode .stop-btn:hover { background: #521822; }

      /* Hierarchisches Parameter-Menü & Vorhersageschritt im Dark Mode */
      html.dark-mode .time-badge {
        background: #172b47;
        color: #eef5ff;
        border-color: #2d4d7a;
      }
      html.dark-mode .topic-tabs {
        background: #0c1524;
        border-color: var(--border);
      }
      html.dark-mode button.topic-tab {
        background: transparent;
        border-color: transparent;
        color: #94a3b8;
      }
      html.dark-mode button.topic-tab:hover:not(:disabled) {
        background: rgba(255, 255, 255, 0.06);
        color: #f1f5f9;
      }
      html.dark-mode button.topic-tab.open {
        background: #1b2c46;
        color: #f8fafc;
        border-color: #2f4668;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.35);
      }
      html.dark-mode button.topic-tab.has-active-param.open {
        color: #60a5fa;
      }
      html.dark-mode button.topic-tab.has-active-param:not(.open) {
        color: #e2e8f0;
        box-shadow: inset 0 -2px 0 #3b82f6;
      }
      html.dark-mode .param-sub-bar {
        background: #0d1727;
        border-color: #20314a;
      }
      html.dark-mode button.param-sub-btn {
        background: #152236;
        color: #e2e8f0;
        border-color: #263852;
      }
      html.dark-mode button.param-sub-btn:hover:not(:disabled) {
        background: #1c2e48;
        border-color: #385278;
      }
      html.dark-mode button.param-sub-btn.active {
        background: #1d4ed8;
        color: #ffffff;
        border-color: #3b82f6;
      }
      html.dark-mode button.param-sub-btn.active:hover:not(:disabled) {
        background: #2563eb;
      }
      html.dark-mode .param-det-tag {
        background: rgba(148, 163, 184, 0.16);
        color: #94a3b8;
      }
      html.dark-mode button.param-sub-btn.active .param-det-tag {
        background: rgba(255, 255, 255, 0.22);
        color: #ffffff;
      }
      html.dark-mode .c-dot.full { background: #22c55e; }
      html.dark-mode .c-dot.partial { background: #fbbf24; }
      html.dark-mode .c-dot.none { background: #f87171; opacity: 0.82; }
      html.dark-mode button.param-sub-btn.active .c-dot {
        opacity: 1;
        box-shadow: 0 0 0 1.5px rgba(255, 255, 255, 0.78);
      }
      html.dark-mode button.param-sub-btn.active .c-dot.full { background: #4ade80; }
      html.dark-mode button.param-sub-btn.active .c-dot.partial { background: #fde047; }
      html.dark-mode button.param-sub-btn.active .c-dot.none { background: #fca5a5; }
      html.dark-mode .cache-footer-row { border-top-color: var(--border); }
      html.dark-mode .layer-popover {
        background: #111c2e;
        border-color: #2c415e;
        box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
      }
      html.dark-mode .layer-count-pill {
        background: #172b47;
        color: #93c5fd;
      }
      html.dark-mode .layer-menu-wrap.open .layer-menu-btn {
        background: #1e304c;
        border-color: #3b82f6;
      }
      html.dark-mode .legend-bar { border-color: rgba(148, 163, 184, 0.35); }
      html.dark-mode .legend-tick::before { background: rgba(226, 232, 240, 0.45); }
      html.dark-mode .radar-chip { color: #e2e8f0; }
      html.dark-mode #radarSnowline { color: #cbd5e1 !important; }
      html.dark-mode .zoom-level { color: #cbd5e1; }
      html.dark-mode .map-stage { border-color: #334155; }

      html.dark-mode .prob-bar,
      html.dark-mode .scale-panel,
      html.dark-mode .legend-box,
      html.dark-mode .legend,
      html.dark-mode .detail-header,
      html.dark-mode .chart-box,
      html.dark-mode .eps-missing-box,
      html.dark-mode .radar-bar,
      html.dark-mode .radar-obs-box,
      html.dark-mode .table-header,
      html.dark-mode .cap-note { background: #132036; border-color: var(--border); color: var(--text); }
      html.dark-mode .kpi { background: #0f1a2c; border-color: var(--border); color: var(--text); }
      html.dark-mode .progress-bar-wrap,
      html.dark-mode .banner,
      html.dark-mode .refresh-banner { background: #12243d; border-color: #1e40af; color: #dbeafe; }
      html.dark-mode .progress-track { background: #1e293b; }
      html.dark-mode .banner.ok,
      html.dark-mode .refresh-banner.ok { background: #0d2b1f; border-color: #166534; color: #bbf7d0; }
      html.dark-mode .banner.warn,
      html.dark-mode .refresh-banner.warn { background: #33220a; border-color: #92400e; color: #fde68a; }
      html.dark-mode .banner.err,
      html.dark-mode .refresh-banner.err { background: #351318; border-color: #991b1b; color: #fecaca; }
      html.dark-mode .custom-badge { background: #1e3a5f; color: #93c5fd; border-color: #2563eb; }
      html.dark-mode .ground-chip { background: #1e293b; color: #e2e8f0; border-color: #475569; }
      html.dark-mode thead th { background: #0f1a2c; color: #cbd5e1; border-bottom-color: var(--border); }
      html.dark-mode thead th:hover { background: #162640; }
      html.dark-mode tbody td { border-bottom-color: #1e2d44; }
      html.dark-mode tbody tr:hover { background: #172740; }
      html.dark-mode tbody tr.selected { background: #1e3a5f; }

      html.dark-mode .map-stage-wrap { background: #0b1525; border-color: var(--border); }
      html.dark-mode .map-zoom-controls,
      html.dark-mode .map-expand-btn,
      html.dark-mode .expanded-point-pill,
      html.dark-mode .map-loading,
      html.dark-mode .map-zoom-hint { background: rgba(15, 23, 42, 0.90); color: #e2e8f0; border-color: #334155; }
      html.dark-mode .map-zoom-controls button { background: transparent; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .map-zoom-controls button:hover:not(:disabled),
      html.dark-mode .map-expand-btn:hover { background: #1e293b; }

      html.dark-mode .chart-box svg line[stroke="#e6ebf1"],
      html.dark-mode .chart-modal-body svg line[stroke="#e6ebf1"],
      html.dark-mode .chart-box svg line[stroke="#e2e8f0"],
      html.dark-mode .chart-modal-body svg line[stroke="#e2e8f0"] { stroke: #24344d; }
      html.dark-mode .chart-box svg line[stroke="#f1f5f9"],
      html.dark-mode .chart-modal-body svg line[stroke="#f1f5f9"] { stroke: #1b2940; }
      html.dark-mode .chart-box svg line[stroke="#475569"],
      html.dark-mode .chart-modal-body svg line[stroke="#475569"],
      html.dark-mode .chart-box svg line[stroke="#64748b"],
      html.dark-mode .chart-modal-body svg line[stroke="#64748b"] { stroke: #94a3b8; }
      html.dark-mode .chart-box svg rect[stroke="#cbd5e1"],
      html.dark-mode .chart-modal-body svg rect[stroke="#cbd5e1"] { stroke: #334155; }
      html.dark-mode .chart-box svg circle[stroke="#fff"],
      html.dark-mode .chart-modal-body svg circle[stroke="#fff"] { stroke: #111c2e; }
      html.dark-mode .chart-box svg polyline[stroke="#0f172a"],
      html.dark-mode .chart-modal-body svg polyline[stroke="#0f172a"] { stroke: #f8fafc; }
      html.dark-mode .chart-box svg circle[fill="#0f172a"],
      html.dark-mode .chart-modal-body svg circle[fill="#0f172a"] { fill: #f8fafc; }
      html.dark-mode .chart-box svg text[fill="#64748b"],
      html.dark-mode .chart-modal-body svg text[fill="#64748b"] { fill: #94a3b8; }
      html.dark-mode .chart-box svg text[fill="#334155"],
      html.dark-mode .chart-modal-body svg text[fill="#334155"] { fill: #cbd5e1; }
      html.dark-mode .chart-box svg line[stroke="#0f172a"],
      html.dark-mode .chart-modal-body svg line[stroke="#0f172a"] { stroke: #f8fafc; }
      html.dark-mode .chart-box svg text[fill="#0f172a"],
      html.dark-mode .chart-modal-body svg text[fill="#0f172a"] { fill: #f8fafc; }
      html.dark-mode .chart-box svg text[fill="#57534e"],
      html.dark-mode .chart-modal-body svg text[fill="#57534e"] { fill: #cbd5e1; }
      html.dark-mode .chart-box svg text[fill="#7c3aed"],
      html.dark-mode .chart-modal-body svg text[fill="#7c3aed"] { fill: #c4b5fd; }
      html.dark-mode .chart-box svg text[fill="#dc2626"],
      html.dark-mode .chart-modal-body svg text[fill="#dc2626"] { fill: #fca5a5; }
      html.dark-mode .chart-modal { background: #111c2e; border-color: #2c415e; }
      html.dark-mode .chart-modal-head { background: #132036; border-bottom-color: var(--border); }
      html.dark-mode button.chart-tool-btn.active { background: #7c3aed; border-color: #a78bfa; color: #fff; }
      html.dark-mode .eps-member-line { stroke: #a78bfa; }

      html.dark-mode #map { background: #0b1525; }
      html.dark-mode .leaflet-tile-pane { filter: invert(100%) hue-rotate(180deg) brightness(90%) contrast(92%); }
      html.dark-mode .leaflet-popup-content-wrapper,
      html.dark-mode .leaflet-popup-tip { background: #111c2e; color: #e2e8f0; }
      html.dark-mode .leaflet-control-zoom a { background: #111c2e; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .leaflet-control-attribution { background: rgba(15, 23, 42, 0.8); color: #94a3b8; }

      html.dark-mode .psa-modal { background: #111c2e; color: #e2e8f0; }
      html.dark-mode .psa-section { background: #0f172a; border-color: #24344d; }
      html.dark-mode .psa-sec-title { color: #f1f5f9; }
      html.dark-mode .psa-badge { background: #1e293b; color: #cbd5e1; }
      html.dark-mode .psa-chip { background: #162338; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .psa-chip:hover { background: #1e3a5f; border-color: #60a5fa; color: #bfdbfe; }
      html.dark-mode .psa-row,
      html.dark-mode .psa-model-card,
      html.dark-mode .psa-param-item { background: #162338; border-color: #24344d; color: #e2e8f0; }
      html.dark-mode .psa-ctrl-field,
      html.dark-mode .psa-extra-opt,
      html.dark-mode .psa-row small,
      html.dark-mode .psa-sub,
      html.dark-mode .psa-param-checks label { color: #94a3b8; }
      html.dark-mode .psa-select { background: #0f172a; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .psa-custom-box { background: #0d1726; border-color: #24344d; }
      html.dark-mode .psa-foot { background: #0f172a; border-top-color: #24344d; }
      html.dark-mode .psa-btn { background: #162338; color: #e2e8f0; border-color: #334155; }
      html.dark-mode .psa-btn:hover { background: #1e304c; }
      html.dark-mode .psa-btn-primary { background: #0284c7; border-color: #0284c7; color: #fff; }
      html.dark-mode .psa-btn-primary:hover { background: #0369a1; border-color: #0369a1; }
      html.dark-mode .psa-btn-danger { background: #3b1219; border-color: #7f1d1d; color: #fecaca; }
      html.dark-mode .psa-status { background: #12243d; border-color: #1e40af; color: #dbeafe; }
      html.dark-mode .psa-status.ok { background: #0d2b1f; border-color: #166534; color: #bbf7d0; }
      html.dark-mode .psa-status.err { background: #351318; border-color: #991b1b; color: #fecaca; }
      html.dark-mode .psa-prog-bar { background: #1e293b; }
      html.dark-mode .psa-cloud-box { background: #0f2137; border-color: #1e40af; }
      html.dark-mode .psa-cloud-tag { background: #162338; border-color: #334155; color: #e2e8f0; }
      html.dark-mode .psa-prio-wrap { background: rgba(15, 23, 42, 0.55); border-color: #1e40af; }
      html.dark-mode .psa-prio-head { color: #cbd5e1; }
      html.dark-mode .psa-prio-item { background: #162338; border-color: #334155; color: #e2e8f0; }
      html.dark-mode .psa-prio-item.drag-over { border-color: #60a5fa; background: #1e3a5f; }
      html.dark-mode .psa-prio-num { background: #1e3a5f; color: #93c5fd; }
      html.dark-mode .psa-prio-arrow { background: #0f172a; border-color: #334155; color: #cbd5e1; }
      html.dark-mode .psa-prio-arrow:hover:not(:disabled) { background: #1e3a5f; border-color: #60a5fa; color: #fff; }
      html.dark-mode .psa-auto-prune-row { background: #0f2137; border-color: #1e40af; }
      html.dark-mode .psa-lan-bar { background: #0f172a; border-color: #24344d; color: #cbd5e1; }
      html.dark-mode .psa-lan-bar code { background: #162338; border-color: #334155; color: #93c5fd; }
    `;
    document.head.appendChild(st);
  }

  function ensureNavButton() {
    if (navBtnEl) return;
    const navInner = document.querySelector(".top-nav-inner");
    const navLinks = document.querySelector(".top-nav .nav-links");
    if (!navInner && !navLinks) return;

    const actions = document.createElement("div");
    actions.className = "psa-nav-actions";

    themeBtnEl = document.createElement("button");
    themeBtnEl.type = "button";
    themeBtnEl.className = "psa-theme-btn";
    themeBtnEl.addEventListener("click", () => applyTheme(!document.documentElement.classList.contains("dark-mode")));

    navBtnEl = document.createElement("button");
    navBtnEl.type = "button";
    navBtnEl.className = "psa-nav-btn";
    navBtnEl.title = "Cache verwalten und Daten für das gesamte Portal vorladen";
    navBtnEl.innerHTML = `${ICON_DATA}<span>Daten &amp; Cache</span><span class="psa-nav-pill" id="psaNavPill"></span>`;
    navBtnEl.addEventListener("click", () => openModal(true));

    const notesLinkEl = document.createElement("a");
    notesLinkEl.href = "/notizen";
    notesLinkEl.className = "psa-notes-btn" + (window.location.pathname.startsWith("/notizen") ? " active" : "");
    notesLinkEl.textContent = "N";
    notesLinkEl.title = "Notizen & Einfälle öffnen";
    notesLinkEl.setAttribute("aria-label", "Notizen öffnen");

    actions.appendChild(themeBtnEl);
    actions.appendChild(navBtnEl);
    actions.appendChild(notesLinkEl);
    if (navInner) {
      navInner.appendChild(actions);
    } else {
      navLinks.appendChild(actions);
    }
    navPillEl = navBtnEl.querySelector("#psaNavPill");
  }

  function buildParamGrid(prefix, params) {
    return (params || []).map((p) => {
      const epsDisabled = !p.eps_supported;
      return `
        <div class="psa-param-item">
          <span title="${esc(p.label)}">${esc(p.label)}</span>
          <span class="psa-param-checks">
            <label><input type="checkbox" data-p-model="${prefix}" data-p-kind="det" value="${esc(p.id)}" />Det</label>
            <label class="${epsDisabled ? "disabled" : ""}"><input type="checkbox" data-p-model="${prefix}" data-p-kind="eps" value="${esc(p.id)}" ${epsDisabled ? "disabled" : ""} />EPS</label>
          </span>
        </div>
      `;
    }).join("");
  }

  function buildRunChecks(prefix, inv) {
    const runs = inv?.runs || [];
    if (!runs.length) return `<small>Keine gespeicherten Läufe vorhanden.</small>`;
    return runs.map((r) => `
      <label><input type="checkbox" data-run-model="${prefix}" value="${esc(r.slug)}" /> ${esc(r.slug)}${r.is_current ? " (aktuell)" : ""} · ${fmtMb(r.size_mb)}</label>
    `).join("");
  }

  function buildAvailableRunChecks(prefix, availRuns) {
    const runs = Array.isArray(availRuns) ? availRuns : [];
    if (!runs.length) return `<small>Keine Läufe gefunden.</small>`;
    return runs.map((r, i) => `
      <label style="display:inline-flex;align-items:center;gap:4px;font-size:0.77rem;cursor:pointer;">
        <input type="checkbox" data-pre-run="${prefix}" value="${esc(r.run_id)}" ${i === 0 ? "checked" : ""} />
        <span>${esc(r.label)}${r.cached_mb > 0 ? ` <small style="color:#64748b;">(${fmtMb(r.cached_mb)})</small>` : ""}</span>
      </label>
    `).join("");
  }

  function normalizeCloudModelOrder(rawOrder) {
    const out = [];
    if (Array.isArray(rawOrder)) {
      for (const m of rawOrder) {
        const ms = String(m);
        if (DEFAULT_CLOUD_MODEL_ORDER.includes(ms) && !out.includes(ms)) out.push(ms);
      }
    }
    for (const m of DEFAULT_CLOUD_MODEL_ORDER) {
      if (!out.includes(m)) out.push(m);
    }
    return out;
  }

  function buildCloudPriorityHtml(csCfg) {
    const order = normalizeCloudModelOrder(csCfg?.model_order || csCfg?.models);
    const enabledArr = Array.isArray(csCfg?.models) && csCfg.models.length
      ? csCfg.models.map(String)
      : order;
    const enabledSet = new Set(enabledArr);
    return order.map((mKey, idx) => {
      const checked = enabledSet.has(mKey);
      const label = CLOUD_MODEL_LABELS[mKey] || mKey.toUpperCase();
      return `
        <div class="psa-prio-item ${checked ? "" : "disabled"}" draggable="true" data-cloud-key="${esc(mKey)}">
          <span class="psa-prio-num">${idx + 1}.</span>
          <label title="Im Cloud-Sync laden">
            <input type="checkbox" data-cloud-model="${esc(mKey)}" ${checked ? "checked" : ""} />
            <span>${esc(label)}</span>
          </label>
          <span class="psa-prio-arrows">
            <button type="button" class="psa-prio-arrow" data-cloud-move="left" data-cloud-key="${esc(mKey)}" ${idx === 0 ? "disabled" : ""} title="Weiter nach vorne">◀</button>
            <button type="button" class="psa-prio-arrow" data-cloud-move="right" data-cloud-key="${esc(mKey)}" ${idx === order.length - 1 ? "disabled" : ""} title="Weiter nach hinten">▶</button>
          </span>
        </div>
      `;
    }).join("");
  }

  function buildDeleteListHtml(d2Inv, euInv, aifsInv, aiconInv, cacheCfg, rucInv, ifsInv = {}) {
    rucInv = rucInv || {};
    const autoEnabled = cacheCfg ? Boolean(cacheCfg.auto_prune_enabled) : true;
    const autoMaxRuns = Number(cacheCfg?.auto_prune_max_runs || 6);
    const maxRunOptions = [2, 3, 4, 5, 6, 8, 10];
    if (!maxRunOptions.includes(autoMaxRuns)) maxRunOptions.push(autoMaxRuns);
    maxRunOptions.sort((a, b) => a - b);
    const optHtml = maxRunOptions.map((n) =>
      `<option value="${n}" ${n === autoMaxRuns ? "selected" : ""}>${n}${n === 6 ? " (Standard)" : ""}</option>`
    ).join("");
    return `
      <div class="psa-row psa-auto-prune-row">
        <span class="psa-auto-prune-ctrl">
          <input type="checkbox" id="psaAutoPruneEnabled" ${autoEnabled ? "checked" : ""} />
          <span>Automatisch löschen ab mehr als</span>
          <select id="psaAutoPruneMaxRuns" class="psa-select">${optHtml}</select>
          <span>Läufen pro Modell</span>
        </span>
        <small>Ältere Läufe werden nach jedem Laden/Sync automatisch gelöscht</small>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaD2Old" ${d2Inv.old_runs_count > 0 ? "" : "disabled"} /> ICON-D2: Alte Modellläufe löschen</label>
        <small>${d2Inv.old_runs_count || 0} alte Läufe · ${fmtMb(d2Inv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaD2All" ${d2Inv.total_runs_mb > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(d2Inv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne ICON-D2-Läufe auswählen (${(d2Inv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("d2", d2Inv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaRucOld" ${rucInv.old_runs_count > 0 ? "" : "disabled"} /> ICON-D2-RUC: Alte Modellläufe löschen</label>
        <small>${rucInv.old_runs_count || 0} alte Läufe · ${fmtMb(rucInv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaRucAll" ${rucInv.total_runs_mb > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(rucInv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne ICON-D2-RUC-Läufe auswählen (${(rucInv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("ruc", rucInv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaEuOld" ${euInv.old_runs_count > 0 ? "" : "disabled"} /> ICON-EU: Alte Modellläufe löschen</label>
        <small>${euInv.old_runs_count || 0} alte Läufe · ${fmtMb(euInv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaEuAll" ${euInv.total_runs_mb > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(euInv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne ICON-EU-Läufe auswählen (${(euInv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("eu", euInv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaAifsOld" ${aifsInv.old_runs_count > 0 ? "" : "disabled"} /> ECMWF AIFS: Alte Modellläufe löschen</label>
        <small>${aifsInv.old_runs_count || 0} alte Läufe · ${fmtMb(aifsInv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaAifsAll" ${aifsInv.total_runs_mb > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(aifsInv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne AIFS-Läufe auswählen (${(aifsInv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("aifs", aifsInv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaIfsOld" ${(ifsInv.old_runs_count || 0) > 0 ? "" : "disabled"} /> ECMWF IFS: Alte Modellläufe löschen</label>
        <small>${ifsInv.old_runs_count || 0} alte Läufe · ${fmtMb(ifsInv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaIfsAll" ${(ifsInv.total_runs_mb || 0) > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(ifsInv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne IFS-Läufe auswählen (${(ifsInv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("ifs", ifsInv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaAiconOld" ${aiconInv.old_runs_count > 0 ? "" : "disabled"} /> DWD AICON: Alte Modellläufe löschen</label>
        <small>${aiconInv.old_runs_count || 0} alte Läufe · ${fmtMb(aiconInv.old_runs_mb)}</small>
      </div>
      <div class="psa-sub">
        <label><input type="checkbox" id="psaAiconAll" ${aiconInv.total_runs_mb > 0 ? "" : "disabled"} /> Auch aktuellen Lauf löschen (${fmtMb(aiconInv.current_run_mb)})</label>
        <details style="width:100%;">
          <summary style="cursor:pointer;color:#475569;">Einzelne AICON-Läufe auswählen (${(aiconInv.runs || []).length})</summary>
          <div style="display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;">${buildRunChecks("aicon", aiconInv)}</div>
        </details>
      </div>

      <div class="psa-row">
        <label><input type="checkbox" id="psaD2Radar" ${(d2Inv.radar_mb || 0) > 0 ? "" : "disabled"} /> DWD Live-Radar-Cache löschen</label>
        <small>${(d2Inv.radar_mb || 0) > 0 ? `${Math.round(d2Inv.radar_mb * 1024)} KB` : "kein Cache"}</small>
      </div>
    `;
  }

  function buildCloudManifestHtml(cs) {
    const manifest = cs?.manifest;
    if (!cs?.rclone_installed) {
      return `<div style="font-size:0.78rem;color:#475569;margin:4px 0 6px;">ℹ️ <code>rclone</code> ist auf diesem Mac noch nicht installiert. Kurze 5-Minuten-Anleitung liegt in <code>Sichtweiten_MOS/CLOUD_SETUP.md</code>.</div>`;
    }
    if (!cs?.configured) {
      return `<div style="font-size:0.78rem;color:#475569;margin:4px 0 6px;">ℹ️ Google-Drive-Remote <code>${esc(cs.config?.remote || "gdrive:ForecastCache")}</code> ist noch nicht eingerichtet (<code>rclone config</code>, siehe <code>CLOUD_SETUP.md</code>).</div>`;
    }
    if (!manifest || !manifest.models) {
      if (cs?.manifest_stale) {
        return `<div style="font-size:0.78rem;color:#475569;margin:4px 0 6px;">⏳ Prüfe verfügbare Läufe auf Google Drive…</div>`;
      }
      if (cs?.manifest_error) {
        return `<div style="font-size:0.78rem;color:#b91c1c;margin:4px 0 6px;">⚠️ Cloud-Status konnte gerade nicht geladen werden (${esc(cs.manifest_error)}). Klicke auf <strong>Neu prüfen</strong> oder starte den Sync direkt.</div>`;
      }
      return `<div style="font-size:0.78rem;color:#475569;margin:4px 0 6px;">ℹ️ Verbunden mit <code>${esc(cs.config?.remote)}</code>, aber es liegt noch kein Cloud-Lauf vor (Workflow auf GitHub einmal starten).</div>`;
    }
    const order = normalizeCloudModelOrder(cs?.config?.model_order || cs?.config?.models);
    const tags = [];
    for (const mKey of order) {
      const mLabel = CLOUD_MODEL_LABELS[mKey] || mKey.toUpperCase();
      const list = manifest.models[mKey] || [];
      if (list.length) {
        const latest = list[0];
        const hh = String(latest.run_id || "").slice(11, 13);
        const dtPart = String(latest.run_id || "").slice(5, 10);
        tags.push(`<span class="psa-cloud-tag">${esc(mLabel)}: ${esc(dtPart)} ${esc(hh)}Z (${list.length} Läufe · ${fmtMb(latest.size_mb)})</span>`);
      }
    }
    const upd = manifest.updated_utc ? ` · Stand Cloud: ${esc(manifest.updated_utc.replace("T", " ").replace("Z", " UTC"))}` : "";
    const staleNote = cs?.manifest_stale ? ` · <em>aktualisiere…</em>` : "";
    return (
      `<div style="font-size:0.76rem;color:#475569;">Fertige Läufe auf Google Drive${upd}${staleNote}:</div>` +
      `<div class="psa-cloud-runs">${tags.length ? tags.join("") : '<span class="psa-cloud-tag">Noch keine Läufe</span>'}</div>`
    );
  }

  function renderModalContent() {
    if (!modalEl || !info) return;
    userEditedRuns.clear();
    const d2Inv = info.icon_d2?.inventory || {};
    const rucInv = info.icon_ruc?.inventory || {};
    const euInv = info.icon_eu?.inventory || {};
    const aifsInv = info.aifs?.inventory || {};
    const ifsInv = info.ifs?.inventory || {};
    const aiconInv = info.aicon?.inventory || {};
    const mos = info.mosmix || {};
    const cs = info.cloud_sync || {};
    const csCfg = cs.config || {
      remote: "gdrive:ForecastCache",
      auto_sync_on_start: false,
      max_runs_per_model: 2,
      models: [...DEFAULT_CLOUD_MODEL_ORDER],
      model_order: [...DEFAULT_CLOUD_MODEL_ORDER],
    };
    const cacheCfg = info.cache_config || { auto_prune_enabled: true, auto_prune_max_runs: 5 };
    const csReady = Boolean(cs.configured);
    const lanUrl = info.lan_url || "";

    modalEl.innerHTML = `
      <div class="psa-modal" role="dialog" aria-modal="true" aria-labelledby="psaTitle">
        <div class="psa-head">
          <div>
            <h2 id="psaTitle">Start-Assistent – Cache &amp; Daten-Abruf</h2>
            <p>Fertige Läufe blitzschnell aus deinem Google-Drive-Cloud-Cache synchronisieren oder gezielt direkt vom DWD/ECMWF vorladen.</p>
          </div>
          <button type="button" class="psa-close" id="psaCloseTop" title="Schließen (Esc)">✕</button>
        </div>

        <div class="psa-body">
          <div id="psaStatus" class="psa-status"></div>

          <section class="psa-section psa-cloud-box">
            <div class="psa-sec-head">
              <span class="psa-sec-title">☁️ Cloud-Cache (Google Drive via rclone)</span>
              <span style="display:inline-flex;align-items:center;gap:6px;">
                <button type="button" class="psa-chip" id="psaCloudRefreshBtn" title="Verfügbare Läufe auf Google Drive neu abfragen">🔄 Neu prüfen</button>
                <span class="psa-badge" id="psaCloudBadge">${csReady ? "✅ Bereit" : (cs.rclone_installed ? "⚙️ Remote fehlt" : "⚙️ Setup nötig")}</span>
              </span>
            </div>
            <div id="psaCloudManifest">${buildCloudManifestHtml(cs)}</div>
            <div id="psaCloudStatus" class="psa-status" style="margin:6px 0;"></div>
            <div id="psaGithubStatus" class="psa-status" style="margin:6px 0;"></div>
            <div class="psa-prio-wrap">
              <div class="psa-prio-head">
                <span>Ladereihenfolge (zuerst in Cache):</span>
                <button type="button" class="psa-chip" id="psaCloudOrderReset" title="Auf Standard zurücksetzen (ICON-EU → AICON → ICON-D2 → AIFS → IFS)">Standard</button>
              </div>
              <div class="psa-prio-list" id="psaCloudPriority">${buildCloudPriorityHtml(csCfg)}</div>
            </div>
            <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-top:8px;">
              <button type="button" class="psa-btn psa-btn-primary" id="psaCloudSyncBtn" ${csReady ? "" : "disabled"}>☁️ Jetzt aus Cloud synchronisieren</button>
              <button type="button" class="psa-btn psa-btn-danger" id="psaCloudCancelBtn" style="display:none;">Sync stoppen</button>
              <button type="button" class="psa-btn" id="psaGithubTriggerBtn" ${cs.gh_installed === false ? "disabled" : ""} title="Startet den Cloud-Download-Workflow auf GitHub Actions (lädt neue DWD/ECMWF-Läufe auf Google Drive)">🚀 Auf GitHub starten</button>
              <label class="psa-ctrl-field" style="flex-direction:row;align-items:center;gap:5px;">
                <span>Läufe/Modell:</span>
                <select id="psaCloudMaxRuns" class="psa-select">
                  <option value="1" ${Number(csCfg.max_runs_per_model) === 1 ? "selected" : ""}>1 (neuester)</option>
                  <option value="2" ${Number(csCfg.max_runs_per_model) === 2 ? "selected" : ""}>2 (Standard)</option>
                  <option value="3" ${Number(csCfg.max_runs_per_model) === 3 ? "selected" : ""}>3</option>
                  <option value="4" ${Number(csCfg.max_runs_per_model) === 4 ? "selected" : ""}>4 (alle 24h)</option>
                  <option value="5" ${Number(csCfg.max_runs_per_model) === 5 ? "selected" : ""}>5</option>
                  <option value="6" ${Number(csCfg.max_runs_per_model) >= 6 ? "selected" : ""}>6 (max.)</option>
                </select>
              </label>
              <label class="psa-extra-opt">
                <input type="checkbox" id="psaCloudAutoStart" ${csCfg.auto_sync_on_start ? "checked" : ""} /> Auto-Sync beim Portal-Start
              </label>
            </div>
            <details style="margin-top:8px;font-size:0.76rem;">
              <summary style="cursor:pointer;color:#475569;font-weight:600;">Remote-Pfad &amp; Einstellungen</summary>
              <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:6px;">
                <label style="display:inline-flex;align-items:center;gap:6px;">
                  <span>rclone-Pfad:</span>
                  <input type="text" id="psaCloudRemoteInput" value="${esc(csCfg.remote || "gdrive:ForecastCache")}" style="padding:4px 8px;border-radius:6px;border:1px solid #cbd5e1;font-size:0.78rem;width:210px;" />
                </label>
                <button type="button" class="psa-chip" id="psaCloudSaveCfg">Speichern &amp; Prüfen</button>
              </div>
            </details>
          </section>

          ${lanUrl ? `<div class="psa-lan-bar"><span>📱 <strong>Tablet / Handy (im selben WLAN):</strong></span><code>${esc(lanUrl)}</code></div>` : ""}

          <section class="psa-section">
            <div class="psa-sec-head">
              <span class="psa-sec-title">1. Alte Cache-Dateien löschen</span>
              <span class="psa-badge" id="psaCacheBadge">Cache gesamt: ${fmtMb(info.cache_mb)} / ${esc(info.max_cache_mb)} MB</span>
            </div>
            <div class="psa-presets">
              <button type="button" class="psa-chip" id="psaDelNone">Nichts löschen</button>
              <button type="button" class="psa-chip" id="psaDelOld">Nur alte Läufe</button>
              <button type="button" class="psa-chip" id="psaDelAll">Alles löschen</button>
            </div>
            <div class="psa-list" id="psaDeleteList">
              ${buildDeleteListHtml(d2Inv, euInv, aifsInv, aiconInv, cacheCfg, rucInv, ifsInv)}
            </div>
          </section>

          <section class="psa-section">
            <div class="psa-sec-head">
              <span class="psa-sec-title">2. Daten vorladen (gesamte Website)</span>
              <span class="psa-badge">MOSMIX · Radar · ICON-D2 · ICON-RUC · ICON-EU · AIFS · IFS · AICON</span>
            </div>
            <div class="psa-presets">
              <button type="button" class="psa-chip" id="psaPreNone">Nichts abrufen</button>
              <button type="button" class="psa-chip" id="psaPreQuick">Schnellstart (MOSMIX + Det 3h)</button>
              <button type="button" class="psa-chip" id="psaPreAll">Vollständig (D2 1h/3h + EU 3h/6h)</button>
            </div>

            <div class="psa-list">
              <div class="psa-row">
                <label><input type="checkbox" id="psaPreMosmix" /> MOSMIX Sichtweiten aktualisieren</label>
                <small>${mos.exists ? `Stand: ${esc(mos.mtime_local)} · ${esc(mos.hours)}h` : "noch nicht erzeugt"}</small>
              </div>

              <div class="psa-row">
                <label><input type="checkbox" id="psaPreRadar" /> DWD Live-Radar (HymecNG) abrufen</label>
                <small>5-Minuten-Radarkomposit</small>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>ICON-D2 Deutschland (0–48h)</span>
                  <small style="font-weight:400;color:#64748b;">Auflösung für Hauptlauf &amp; 20 EPS-Member</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaD2AvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("d2", info.icon_d2?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="d2-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="d2-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det)
                    <select id="psaD2DetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="3">3h (17 Schritte)</option>
                      <option value="1">1h (49 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Ensemble (EPS)
                    <select id="psaD2EpsStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="6">6h (9 Schritte)</option>
                      <option value="3">3h (17 Schritte)</option>
                      <option value="1">1h (49 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaD2ParamMode" class="psa-select">
                      <option value="all">Alle Parameter</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <label class="psa-extra-opt" id="psaD2HeavyWrap" style="display:none;">
                  <input type="checkbox" id="psaD2IncludeHeavy" /> inkl. Böen-EPS &amp; Sonne-EPS (größerer Download)
                </label>
                <label class="psa-extra-opt" id="psaD2GustFastWrap" style="display:none;" title="Lädt für 6h-Windböen im Ensemble nur jede 2. Stunde (3 statt 6 Dateien/Member → 2× schneller). Bereits exakt geladene Schritte bleiben exakt.">
                  <input type="checkbox" id="psaD2GustFast" /> 6h-Böen-EPS im 2h-Schnellmodus (3 statt 6 Std. → 2× schneller)
                </label>
                <small style="color:#64748b;font-size:0.74rem;">ℹ️ Ausnahme zur Schonung: Windböen-EPS immer 6h (überlappungsfrei), Schneefall-EPS mind. 3h.</small>
                <div id="psaD2CustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>ICON-D2 Einzelauswahl:</strong>
                    <span style="display:flex;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="d2-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="d2-all-eps">Alle EPS</button>
                      <button type="button" class="psa-chip" data-sel="d2-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("d2", info.icon_d2?.params)}</div>
                </div>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>ICON-D2-RUC Deutschland (0–27h)</span>
                  <small style="font-weight:400;color:#64748b;">Stündliche Läufe · Hauptlauf &amp; 20 EPS-Member (nur lokal, kein Cloud-Sync)</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaRucAvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("ruc", info.icon_ruc?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="ruc-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="ruc-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det)
                    <select id="psaRucDetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="1">1h (28 Schritte)</option>
                      <option value="3">3h (10 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Ensemble (EPS)
                    <select id="psaRucEpsStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="3">3h (10 Schritte)</option>
                      <option value="6">6h (5 Schritte)</option>
                      <option value="1">1h (28 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaRucParamMode" class="psa-select">
                      <option value="all">Alle Parameter</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <label class="psa-extra-opt" id="psaRucHeavyWrap" style="display:none;">
                  <input type="checkbox" id="psaRucIncludeHeavy" /> inkl. 6h-Böen-EPS &amp; Sonne-EPS (größerer Download)
                </label>
                <label class="psa-extra-opt" id="psaRucGustFastWrap" style="display:none;" title="Lädt für 6h-Windböen im Ensemble nur jede 2. Stunde (3 statt 6 Dateien/Member → 2× schneller). Bereits exakt geladene Schritte bleiben exakt.">
                  <input type="checkbox" id="psaRucGustFast" /> 6h-Böen-EPS im 2h-Schnellmodus (3 statt 6 Std. → 2× schneller)
                </label>
                <div id="psaRucCustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>ICON-D2-RUC Einzelauswahl:</strong>
                    <span style="display:flex;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="ruc-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="ruc-all-eps">Alle EPS</button>
                      <button type="button" class="psa-chip" data-sel="ruc-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("ruc", info.icon_ruc?.params)}</div>
                </div>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>ICON-EU Europa (0–120h)</span>
                  <small style="font-weight:400;color:#64748b;">Auflösung für Hauptlauf &amp; 40 EPS-Member</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaEuAvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("eu", info.icon_eu?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="eu-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="eu-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det)
                    <select id="psaEuDetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="3">3h (41 Schritte)</option>
                      <option value="6">6h (21 Schritte)</option>
                      <option value="12">12h (11 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Ensemble (EPS)
                    <select id="psaEuEpsStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="12">12h (11 Schritte)</option>
                      <option value="6">6h (21 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">EPS-Horizont
                    <select id="psaEuHorizon" class="psa-select">
                      <option value="120h" selected>0–120h (komplett)</option>
                      <option value="96h">0–96h (4 Tage)</option>
                      <option value="72h">0–72h (schnell)</option>
                      <option value="48h">0–48h (sehr schnell)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaEuParamMode" class="psa-select">
                      <option value="all">Alle Parameter</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <label class="psa-extra-opt" id="psaEuHeavyWrap" style="display:none;">
                  <input type="checkbox" id="psaEuIncludeHeavy" /> inkl. Böen-EPS &amp; Sonne-24h-EPS (größerer Download)
                </label>
                <label class="psa-extra-opt" id="psaEuGustFastWrap" style="display:none;" title="Lädt für 6h-Windböen im Ensemble nur jede 2. Stunde (3 statt 6 Dateien/Member → 2× schneller). Bereits exakt geladene Schritte bleiben exakt.">
                  <input type="checkbox" id="psaEuGustFast" /> 6h-Böen-EPS im 2h-Schnellmodus (3 statt 6 Std. → 2× schneller)
                </label>
                <div id="psaEuCustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>ICON-EU Einzelauswahl:</strong>
                    <span style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="eu-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="eu-all-eps">Alle EPS</button>
                      <button type="button" class="psa-chip" data-sel="eu-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("eu", info.icon_eu?.params)}</div>
                </div>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>ECMWF AIFS Europa (0–180h)</span>
                  <small style="font-weight:400;color:#64748b;">Auflösung für Hauptlauf &amp; 50 EPS-Member (6h)</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaAifsAvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("aifs", info.aifs?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="aifs-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="aifs-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det)
                    <select id="psaAifsDetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="6">6h (31 Schritte)</option>
                      <option value="12">12h (16 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Ensemble (EPS 50)
                    <select id="psaAifsEpsStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="12">12h (16 Schritte)</option>
                      <option value="6">6h (31 Schritte)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">EPS-Horizont
                    <select id="psaAifsHorizon" class="psa-select">
                      <option value="180h" selected>0–180h (komplett)</option>
                      <option value="120h">0–120h (5 Tage)</option>
                      <option value="72h">0–72h (schnell)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaAifsParamMode" class="psa-select">
                      <option value="all">Alle Parameter</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <label class="psa-extra-opt" id="psaAifsHeavyWrap" style="display:none;">
                  <input type="checkbox" id="psaAifsIncludeHeavy" /> inkl. Böen-EPS &amp; Sonne-EPS (mehr Einzelfelder)
                </label>
                <div id="psaAifsCustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>ECMWF AIFS Einzelauswahl:</strong>
                    <span style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="aifs-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="aifs-all-eps">Alle EPS</button>
                      <button type="button" class="psa-chip" data-sel="aifs-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("aifs", info.aifs?.params)}</div>
                </div>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>ECMWF IFS Europa (00Z/12Z: 0–240h · 06Z/18Z: 0–144h)</span>
                  <small style="font-weight:400;color:#64748b;">Hybrid: Det 0,1° &amp; 50 EPS-Member 0,25° (Böen ≤180h)</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaIfsAvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("ifs", info.ifs?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="ifs-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="ifs-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det 0,1°)
                    <select id="psaIfsDetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="3">3h/6h (Standard)</option>
                      <option value="6">6h</option>
                      <option value="12">12h</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Ensemble (EPS 50, 0,25°)
                    <select id="psaIfsEpsStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="12">12h</option>
                      <option value="6">6h</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">EPS-Horizont
                    <select id="psaIfsHorizon" class="psa-select">
                      <option value="240h" selected>0–240h (komplett)</option>
                      <option value="180h">0–180h</option>
                      <option value="120h">0–120h (5 Tage)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaIfsParamMode" class="psa-select">
                      <option value="all">Alle Parameter</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <div id="psaIfsCustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>ECMWF IFS Einzelauswahl:</strong>
                    <span style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="ifs-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="ifs-all-eps">Alle EPS</button>
                      <button type="button" class="psa-chip" data-sel="ifs-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("ifs", info.ifs?.params)}</div>
                </div>
              </div>

              <div class="psa-model-card">
                <div class="psa-model-head">
                  <span>DWD AICON Europa (00Z/12Z: 0–180h · 06Z/18Z: 0–120h)</span>
                  <small style="font-weight:400;color:#64748b;">Deterministischer KI-Hauptlauf (3h, kein EPS)</small>
                </div>
                <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;padding:4px 0;">
                  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">
                    <span style="font-size:0.74rem;font-weight:600;color:#475569;">Läufe:</span>
                    <span id="psaAiconAvailRuns" style="display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 12px;">${buildAvailableRunChecks("aicon", info.aicon?.available_runs)}</span>
                  </div>
                  <span style="display:inline-flex;gap:5px;">
                    <button type="button" class="psa-chip" data-run-sel="aicon-latest">Nur aktuell</button>
                    <button type="button" class="psa-chip" data-run-sel="aicon-all">Alle</button>
                  </span>
                </div>
                <div class="psa-res-grid">
                  <label class="psa-ctrl-field">Hauptlauf (Det)
                    <select id="psaAiconDetStep" class="psa-select">
                      <option value="0">Aus</option>
                      <option value="3">3h (komplett)</option>
                      <option value="6">6h (schnell)</option>
                      <option value="12">12h (sehr schnell)</option>
                    </select>
                  </label>
                  <label class="psa-ctrl-field">Parameter
                    <select id="psaAiconParamMode" class="psa-select">
                      <option value="surface">Basis-Oberfläche (T2M, NS, Wind, Druck)</option>
                      <option value="all">Alle (inkl. Böen 6h &amp; Schneefall)</option>
                      <option value="custom">Einzelne auswählen…</option>
                    </select>
                  </label>
                </div>
                <div id="psaAiconCustomBox" class="psa-custom-box">
                  <div class="psa-custom-tools">
                    <strong>DWD AICON Einzelauswahl:</strong>
                    <span style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">
                      <button type="button" class="psa-chip" data-sel="aicon-all-det">Alle Det</button>
                      <button type="button" class="psa-chip" data-sel="aicon-none">Keine</button>
                    </span>
                  </div>
                  <div class="psa-param-grid">${buildParamGrid("aicon", info.aicon?.params)}</div>
                </div>
              </div>
            </div>
          </section>
        </div>

        <div class="psa-foot">
          <div style="display:flex;gap:8px;">
            <button type="button" class="psa-btn psa-btn-danger" id="psaCancelJob" style="display:none;">Abbrechen</button>
            <button type="button" class="psa-btn" id="psaReloadPage" style="display:none;">Seite neu laden</button>
          </div>
          <div class="psa-foot-right">
            <button type="button" class="psa-btn" id="psaSkipBtn">Später / Schließen</button>
            <button type="button" class="psa-btn psa-btn-primary" id="psaRunBtn">Auswahl ausführen</button>
          </div>
        </div>
      </div>
    `;

    bindModalEvents();
    if (info.preload?.running) {
      updateStatusUI(info.preload);
      startPolling();
    }
    if (info.cloud_sync?.status?.running) {
      updateCloudStatusUI(info.cloud_sync.status);
      startCloudPolling();
    }
  }

  function setCustomChecks(prefix, kind, checked) {
    modalEl.querySelectorAll(`input[data-p-model="${prefix}"][data-p-kind="${kind}"]`).forEach((cb) => {
      if (!cb.disabled) cb.checked = checked;
    });
  }

  function setDeletePreset(mode) {
    const d2Old = modalEl.querySelector("#psaD2Old");
    const d2All = modalEl.querySelector("#psaD2All");
    const rucOld = modalEl.querySelector("#psaRucOld");
    const rucAll = modalEl.querySelector("#psaRucAll");
    const euOld = modalEl.querySelector("#psaEuOld");
    const euAll = modalEl.querySelector("#psaEuAll");
    const aifsOld = modalEl.querySelector("#psaAifsOld");
    const aifsAll = modalEl.querySelector("#psaAifsAll");
    const ifsOld = modalEl.querySelector("#psaIfsOld");
    const ifsAll = modalEl.querySelector("#psaIfsAll");
    const aiconOld = modalEl.querySelector("#psaAiconOld");
    const aiconAll = modalEl.querySelector("#psaAiconAll");
    const rad = modalEl.querySelector("#psaD2Radar");
    modalEl.querySelectorAll("input[data-run-model]").forEach((cb) => { cb.checked = false; });
    if (mode === "none") {
      [d2Old, d2All, rucOld, rucAll, euOld, euAll, aifsOld, aifsAll, ifsOld, ifsAll, aiconOld, aiconAll, rad].forEach((c) => { if (c) c.checked = false; });
    } else if (mode === "old") {
      if (d2Old && !d2Old.disabled) d2Old.checked = true;
      if (rucOld && !rucOld.disabled) rucOld.checked = true;
      if (euOld && !euOld.disabled) euOld.checked = true;
      if (aifsOld && !aifsOld.disabled) aifsOld.checked = true;
      if (ifsOld && !ifsOld.disabled) ifsOld.checked = true;
      if (aiconOld && !aiconOld.disabled) aiconOld.checked = true;
      if (d2All) d2All.checked = false;
      if (rucAll) rucAll.checked = false;
      if (euAll) euAll.checked = false;
      if (aifsAll) aifsAll.checked = false;
      if (ifsAll) ifsAll.checked = false;
      if (aiconAll) aiconAll.checked = false;
      if (rad) rad.checked = false;
    } else if (mode === "all") {
      if (d2Old && !d2Old.disabled) d2Old.checked = true;
      if (d2All && !d2All.disabled) d2All.checked = true;
      if (rucOld && !rucOld.disabled) rucOld.checked = true;
      if (rucAll && !rucAll.disabled) rucAll.checked = true;
      if (euOld && !euOld.disabled) euOld.checked = true;
      if (euAll && !euAll.disabled) euAll.checked = true;
      if (aifsOld && !aifsOld.disabled) aifsOld.checked = true;
      if (aifsAll && !aifsAll.disabled) aifsAll.checked = true;
      if (ifsOld && !ifsOld.disabled) ifsOld.checked = true;
      if (ifsAll && !ifsAll.disabled) ifsAll.checked = true;
      if (aiconOld && !aiconOld.disabled) aiconOld.checked = true;
      if (aiconAll && !aiconAll.disabled) aiconAll.checked = true;
      if (rad && !rad.disabled) rad.checked = true;
    }
  }

  function setPreloadPreset(mode) {
    const mos = modalEl.querySelector("#psaPreMosmix");
    const rad = modalEl.querySelector("#psaPreRadar");
    const d2Det = modalEl.querySelector("#psaD2DetStep");
    const d2Eps = modalEl.querySelector("#psaD2EpsStep");
    const d2Mode = modalEl.querySelector("#psaD2ParamMode");
    const d2Heavy = modalEl.querySelector("#psaD2IncludeHeavy");
    const rucDet = modalEl.querySelector("#psaRucDetStep");
    const rucEps = modalEl.querySelector("#psaRucEpsStep");
    const rucMode = modalEl.querySelector("#psaRucParamMode");
    const rucHeavy = modalEl.querySelector("#psaRucIncludeHeavy");
    const euDet = modalEl.querySelector("#psaEuDetStep");
    const euEps = modalEl.querySelector("#psaEuEpsStep");
    const euHor = modalEl.querySelector("#psaEuHorizon");
    const euMode = modalEl.querySelector("#psaEuParamMode");
    const euHeavy = modalEl.querySelector("#psaEuIncludeHeavy");
    const aifsDet = modalEl.querySelector("#psaAifsDetStep");
    const aifsEps = modalEl.querySelector("#psaAifsEpsStep");
    const aifsHor = modalEl.querySelector("#psaAifsHorizon");
    const aifsMode = modalEl.querySelector("#psaAifsParamMode");
    const aifsHeavy = modalEl.querySelector("#psaAifsIncludeHeavy");
    const ifsDet = modalEl.querySelector("#psaIfsDetStep");
    const ifsEps = modalEl.querySelector("#psaIfsEpsStep");
    const ifsHor = modalEl.querySelector("#psaIfsHorizon");
    const ifsMode = modalEl.querySelector("#psaIfsParamMode");
    const aiconDet = modalEl.querySelector("#psaAiconDetStep");
    const aiconMode = modalEl.querySelector("#psaAiconParamMode");
    if (mode === "none") {
      mos.checked = false; rad.checked = false;
      d2Det.value = "0"; d2Eps.value = "0"; d2Mode.value = "all"; d2Heavy.checked = false;
      if (rucDet) { rucDet.value = "0"; rucEps.value = "0"; rucMode.value = "all"; rucHeavy.checked = false; }
      euDet.value = "0"; euEps.value = "0"; euMode.value = "all"; euHeavy.checked = false;
      if (aifsDet) { aifsDet.value = "0"; aifsEps.value = "0"; aifsMode.value = "all"; aifsHeavy.checked = false; }
      if (ifsDet) { ifsDet.value = "0"; ifsEps.value = "0"; ifsMode.value = "all"; }
      if (aiconDet) { aiconDet.value = "0"; aiconMode.value = "surface"; }
    } else if (mode === "quick") {
      mos.checked = true; rad.checked = true;
      d2Det.value = "3"; d2Eps.value = "0"; d2Mode.value = "all"; d2Heavy.checked = false;
      if (rucDet) { rucDet.value = "1"; rucEps.value = "0"; rucMode.value = "all"; rucHeavy.checked = false; }
      euDet.value = "3"; euEps.value = "0"; euMode.value = "all"; euHeavy.checked = false;
      if (aifsDet) { aifsDet.value = "6"; aifsEps.value = "0"; aifsMode.value = "all"; aifsHeavy.checked = false; }
      if (ifsDet) { ifsDet.value = "6"; ifsEps.value = "0"; ifsMode.value = "all"; }
      if (aiconDet) { aiconDet.value = "3"; aiconMode.value = "surface"; }
    } else if (mode === "all") {
      mos.checked = true; rad.checked = true;
      d2Det.value = "1"; d2Eps.value = "3"; d2Mode.value = "all"; d2Heavy.checked = true;
      if (rucDet) { rucDet.value = "1"; rucEps.value = "3"; rucMode.value = "all"; rucHeavy.checked = true; }
      euDet.value = "3"; euEps.value = "6"; euHor.value = "120h"; euMode.value = "all"; euHeavy.checked = true;
      if (aifsDet) { aifsDet.value = "6"; aifsEps.value = "6"; aifsHor.value = "180h"; aifsMode.value = "all"; aifsHeavy.checked = true; }
      if (ifsDet) { ifsDet.value = "3"; ifsEps.value = "6"; if (ifsHor) ifsHor.value = "240h"; ifsMode.value = "all"; }
      if (aiconDet) { aiconDet.value = "6"; aiconMode.value = "all"; }
    }
    syncCustomBoxes();
  }

  function syncCustomBoxes() {
    const d2Mode = modalEl.querySelector("#psaD2ParamMode").value;
    const d2Eps = Number(modalEl.querySelector("#psaD2EpsStep").value || 0);
    const rucMode = modalEl.querySelector("#psaRucParamMode")?.value || "all";
    const rucEps = Number(modalEl.querySelector("#psaRucEpsStep")?.value || 0);
    const euMode = modalEl.querySelector("#psaEuParamMode").value;
    const euEps = Number(modalEl.querySelector("#psaEuEpsStep").value || 0);
    const aifsMode = modalEl.querySelector("#psaAifsParamMode")?.value || "all";
    const aifsEps = Number(modalEl.querySelector("#psaAifsEpsStep")?.value || 0);
    const aiconMode = modalEl.querySelector("#psaAiconParamMode")?.value || "surface";
    modalEl.querySelector("#psaD2CustomBox").classList.toggle("show", d2Mode === "custom");
    const rucCustom = modalEl.querySelector("#psaRucCustomBox");
    if (rucCustom) rucCustom.classList.toggle("show", rucMode === "custom");
    modalEl.querySelector("#psaEuCustomBox").classList.toggle("show", euMode === "custom");
    const aifsCustom = modalEl.querySelector("#psaAifsCustomBox");
    if (aifsCustom) aifsCustom.classList.toggle("show", aifsMode === "custom");
    const ifsMode = modalEl.querySelector("#psaIfsParamMode")?.value || "all";
    const ifsCustom = modalEl.querySelector("#psaIfsCustomBox");
    if (ifsCustom) ifsCustom.classList.toggle("show", ifsMode === "custom");
    const aiconCustom = modalEl.querySelector("#psaAiconCustomBox");
    if (aiconCustom) aiconCustom.classList.toggle("show", aiconMode === "custom");
    modalEl.querySelector("#psaD2HeavyWrap").style.display = (d2Mode === "all" && d2Eps > 0) ? "inline-flex" : "none";
    const rucHeavyWrap = modalEl.querySelector("#psaRucHeavyWrap");
    if (rucHeavyWrap) rucHeavyWrap.style.display = (rucMode === "all" && rucEps > 0) ? "inline-flex" : "none";
    modalEl.querySelector("#psaEuHeavyWrap").style.display = (euMode === "all" && euEps > 0) ? "inline-flex" : "none";
    const aifsHeavyWrap = modalEl.querySelector("#psaAifsHeavyWrap");
    if (aifsHeavyWrap) aifsHeavyWrap.style.display = (aifsMode === "all" && aifsEps > 0) ? "inline-flex" : "none";
    const d2GustFastWrap = modalEl.querySelector("#psaD2GustFastWrap");
    const rucGustFastWrap = modalEl.querySelector("#psaRucGustFastWrap");
    const euGustFastWrap = modalEl.querySelector("#psaEuGustFastWrap");
    if (d2GustFastWrap) d2GustFastWrap.style.display = d2Eps > 0 ? "inline-flex" : "none";
    if (rucGustFastWrap) rucGustFastWrap.style.display = rucEps > 0 ? "inline-flex" : "none";
    if (euGustFastWrap) euGustFastWrap.style.display = euEps > 0 ? "inline-flex" : "none";
  }

  function getCloudPrioritySelection() {
    const container = modalEl?.querySelector("#psaCloudPriority");
    if (!container) {
      return {
        model_order: [...DEFAULT_CLOUD_MODEL_ORDER],
        models: [...DEFAULT_CLOUD_MODEL_ORDER],
      };
    }
    const items = [...container.querySelectorAll(".psa-prio-item[data-cloud-key]")];
    const order = normalizeCloudModelOrder(items.map((el) => el.dataset.cloudKey));
    const checked = items
      .filter((el) => el.querySelector("input[data-cloud-model]")?.checked)
      .map((el) => el.dataset.cloudKey);
    return {
      model_order: order,
      models: checked.length ? checked : [...order],
    };
  }

  function applyCloudPriorityAndSave(modelOrder, models) {
    const container = modalEl?.querySelector("#psaCloudPriority");
    if (!container) return;
    const normOrder = normalizeCloudModelOrder(modelOrder);
    const normModels = Array.isArray(models) && models.length
      ? normOrder.filter((m) => models.includes(m))
      : [...normOrder];
    if (info && info.cloud_sync) {
      info.cloud_sync.config = {
        ...(info.cloud_sync.config || {}),
        model_order: normOrder,
        models: normModels,
      };
    }
    container.innerHTML = buildCloudPriorityHtml({ model_order: normOrder, models: normModels });
    bindCloudPriorityEvents();
    const manEl = modalEl?.querySelector("#psaCloudManifest");
    if (manEl && info?.cloud_sync) manEl.innerHTML = buildCloudManifestHtml(info.cloud_sync);
    saveCloudConfig(false);
  }

  function bindCloudPriorityEvents() {
    const container = modalEl?.querySelector("#psaCloudPriority");
    if (!container) return;
    let draggedKey = null;

    container.querySelectorAll("input[data-cloud-model]").forEach((cb) => {
      cb.addEventListener("change", () => {
        const allCbs = [...container.querySelectorAll("input[data-cloud-model]")];
        if (!allCbs.some((el) => el.checked)) {
          cb.checked = true;
          showCloudStatusMessage("ℹ️ Mindestens ein Modell muss für den Cloud-Sync aktiv bleiben.", "");
          return;
        }
        const item = cb.closest(".psa-prio-item");
        if (item) item.classList.toggle("disabled", !cb.checked);
        saveCloudConfig(false);
      });
    });

    container.querySelectorAll("button[data-cloud-move]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        const key = btn.dataset.cloudKey;
        const dir = btn.dataset.cloudMove;
        const { model_order, models } = getCloudPrioritySelection();
        const idx = model_order.indexOf(key);
        if (idx < 0) return;
        const target = dir === "left" ? idx - 1 : idx + 1;
        if (target < 0 || target >= model_order.length) return;
        const next = [...model_order];
        [next[idx], next[target]] = [next[target], next[idx]];
        applyCloudPriorityAndSave(next, models);
      });
    });

    container.querySelectorAll(".psa-prio-item[data-cloud-key]").forEach((item) => {
      item.addEventListener("dragstart", (ev) => {
        draggedKey = item.dataset.cloudKey;
        item.classList.add("dragging");
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = "move";
          ev.dataTransfer.setData("text/plain", draggedKey);
        }
      });
      item.addEventListener("dragend", () => {
        item.classList.remove("dragging");
        container.querySelectorAll(".psa-prio-item").forEach((el) => el.classList.remove("drag-over"));
        draggedKey = null;
      });
      item.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
        if (draggedKey && draggedKey !== item.dataset.cloudKey) {
          item.classList.add("drag-over");
        }
      });
      item.addEventListener("dragleave", () => {
        item.classList.remove("drag-over");
      });
      item.addEventListener("drop", (ev) => {
        ev.preventDefault();
        item.classList.remove("drag-over");
        const srcKey = draggedKey || ev.dataTransfer?.getData("text/plain");
        const dstKey = item.dataset.cloudKey;
        if (!srcKey || !dstKey || srcKey === dstKey) return;
        const { model_order, models } = getCloudPrioritySelection();
        const fromIdx = model_order.indexOf(srcKey);
        const toIdx = model_order.indexOf(dstKey);
        if (fromIdx < 0 || toIdx < 0) return;
        const next = [...model_order];
        next.splice(fromIdx, 1);
        next.splice(toIdx, 0, srcKey);
        applyCloudPriorityAndSave(next, models);
      });
    });
  }

  function bindDeleteListEvents() {
    const autoEn = modalEl?.querySelector("#psaAutoPruneEnabled");
    const autoMax = modalEl?.querySelector("#psaAutoPruneMaxRuns");
    if (autoEn) autoEn.addEventListener("change", saveCacheAutoPruneConfig);
    if (autoMax) autoMax.addEventListener("change", saveCacheAutoPruneConfig);

    const d2All = modalEl?.querySelector("#psaD2All");
    const d2Old = modalEl?.querySelector("#psaD2Old");
    if (d2All) d2All.addEventListener("change", () => { if (d2All.checked && d2Old && !d2Old.disabled) d2Old.checked = true; });
    const euAll = modalEl?.querySelector("#psaEuAll");
    const euOld = modalEl?.querySelector("#psaEuOld");
    if (euAll) euAll.addEventListener("change", () => { if (euAll.checked && euOld && !euOld.disabled) euOld.checked = true; });
    const aifsAll = modalEl?.querySelector("#psaAifsAll");
    const aifsOld = modalEl?.querySelector("#psaAifsOld");
    if (aifsAll) aifsAll.addEventListener("change", () => { if (aifsAll.checked && aifsOld && !aifsOld.disabled) aifsOld.checked = true; });
    const ifsOld = modalEl.querySelector("#psaIfsOld");
    const ifsAll = modalEl.querySelector("#psaIfsAll");
    if (ifsAll) ifsAll.addEventListener("change", () => { if (ifsAll.checked && ifsOld && !ifsOld.disabled) ifsOld.checked = true; });
    const aiconAll = modalEl?.querySelector("#psaAiconAll");
    const aiconOld = modalEl?.querySelector("#psaAiconOld");
    if (aiconAll) aiconAll.addEventListener("change", () => { if (aiconAll.checked && aiconOld && !aiconOld.disabled) aiconOld.checked = true; });
    const rucAll = modalEl?.querySelector("#psaRucAll");
    const rucOld = modalEl?.querySelector("#psaRucOld");
    if (rucAll) rucAll.addEventListener("change", () => { if (rucAll.checked && rucOld && !rucOld.disabled) rucOld.checked = true; });
  }

  async function saveCacheAutoPruneConfig() {
    if (!modalEl) return;
    const autoEnabled = Boolean(modalEl.querySelector("#psaAutoPruneEnabled")?.checked);
    const autoMaxRuns = Number(modalEl.querySelector("#psaAutoPruneMaxRuns")?.value || 6);
    try {
      const resp = await fetch("/api/portal/cache/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          auto_prune_enabled: autoEnabled,
          auto_prune_max_runs: autoMaxRuns,
        }),
      });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      if (res.info) info = res.info;
      const listEl = modalEl.querySelector("#psaDeleteList");
      if (listEl && info) {
        listEl.innerHTML = buildDeleteListHtml(
          info.icon_d2?.inventory || {},
          info.icon_eu?.inventory || {},
          info.aifs?.inventory || {},
          info.aicon?.inventory || {},
          res.cache_config || info.cache_config,
          info.icon_ruc?.inventory || {},
          info.ifs?.inventory || {}
        );
        bindDeleteListEvents();
      }
      const badge = modalEl.querySelector("#psaCacheBadge");
      if (badge && info) {
        badge.textContent = `Cache gesamt: ${fmtMb(info.cache_mb)} / ${info.max_cache_mb ?? 12000} MB`;
      }
      const pruned = res.pruned || {};
      if (pruned.removed_count > 0) {
        showStatusMessage(
          `🧹 <strong>Automatische Bereinigung aktiv</strong> (max. ${autoMaxRuns} Läufe/Modell): ${pruned.removed_count} alte Läufe entfernt (${fmtMb(pruned.freed_mb)} freigegeben).`,
          "ok"
        );
        emitCacheUpdated({ running: false, cleared: true });
      } else if (autoEnabled) {
        showStatusMessage(
          `✅ Automatische Bereinigung gespeichert (ab mehr als ${autoMaxRuns} Läufen/Modell).`,
          "ok"
        );
      } else {
        showStatusMessage(`ℹ️ Automatische Bereinigung deaktiviert.`, "");
      }
    } catch (err) {
      showStatusMessage(`❌ ${esc(err.message || String(err))}`, "err");
    }
  }

  function bindModalEvents() {
    const savedGustFast = localStorage.getItem("icon_gust_fast_mode") === "1";
    const d2Gf = modalEl.querySelector("#psaD2GustFast");
    const rucGf = modalEl.querySelector("#psaRucGustFast");
    const euGf = modalEl.querySelector("#psaEuGustFast");
    if (d2Gf) d2Gf.checked = savedGustFast;
    if (rucGf) rucGf.checked = savedGustFast;
    if (euGf) euGf.checked = savedGustFast;
    const syncGustFastPref = (val) => {
      if (d2Gf) d2Gf.checked = val;
      if (rucGf) rucGf.checked = val;
      if (euGf) euGf.checked = val;
      try { localStorage.setItem("icon_gust_fast_mode", val ? "1" : "0"); } catch (_e) {}
      window.dispatchEvent(new CustomEvent("portal-gust-fast-changed", { detail: { gustFast: Boolean(val) } }));
    };
    if (d2Gf) d2Gf.addEventListener("change", () => syncGustFastPref(d2Gf.checked));
    if (rucGf) rucGf.addEventListener("change", () => syncGustFastPref(rucGf.checked));
    if (euGf) euGf.addEventListener("change", () => syncGustFastPref(euGf.checked));
    modalEl.querySelector("#psaCloseTop").addEventListener("click", closeModal);
    modalEl.querySelector("#psaSkipBtn").addEventListener("click", closeModal);
    modalEl.querySelector("#psaDelNone").addEventListener("click", () => setDeletePreset("none"));
    modalEl.querySelector("#psaDelOld").addEventListener("click", () => setDeletePreset("old"));
    modalEl.querySelector("#psaDelAll").addEventListener("click", () => setDeletePreset("all"));
    modalEl.querySelector("#psaPreNone").addEventListener("click", () => setPreloadPreset("none"));
    modalEl.querySelector("#psaPreQuick").addEventListener("click", () => setPreloadPreset("quick"));
    modalEl.querySelector("#psaPreAll").addEventListener("click", () => setPreloadPreset("all"));
    modalEl.querySelector("#psaD2ParamMode").addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaD2EpsStep").addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaRucParamMode")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaRucEpsStep")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaEuParamMode").addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaEuEpsStep").addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaAifsParamMode")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaAifsEpsStep")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaIfsParamMode")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaIfsEpsStep")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaAiconParamMode")?.addEventListener("change", syncCustomBoxes);
    modalEl.querySelector("#psaReloadPage").addEventListener("click", () => window.location.reload());
    modalEl.querySelector("#psaRunBtn").addEventListener("click", executeSelection);
    modalEl.querySelector("#psaCancelJob").addEventListener("click", cancelPreload);

    const cloudSyncBtn = modalEl.querySelector("#psaCloudSyncBtn");
    const cloudCancelBtn = modalEl.querySelector("#psaCloudCancelBtn");
    const githubTriggerBtn = modalEl.querySelector("#psaGithubTriggerBtn");
    const cloudRefreshBtn = modalEl.querySelector("#psaCloudRefreshBtn");
    const cloudSaveCfgBtn = modalEl.querySelector("#psaCloudSaveCfg");
    const cloudAutoStart = modalEl.querySelector("#psaCloudAutoStart");
    const cloudMaxRuns = modalEl.querySelector("#psaCloudMaxRuns");
    const cloudOrderReset = modalEl.querySelector("#psaCloudOrderReset");
    if (cloudSyncBtn) cloudSyncBtn.addEventListener("click", startCloudSync);
    if (cloudCancelBtn) cloudCancelBtn.addEventListener("click", cancelCloudSync);
    if (githubTriggerBtn) githubTriggerBtn.addEventListener("click", triggerGithubWorkflow);
    if (cloudRefreshBtn) cloudRefreshBtn.addEventListener("click", () => refreshCloudManifest(true));
    if (cloudSaveCfgBtn) cloudSaveCfgBtn.addEventListener("click", () => saveCloudConfig(true));
    if (cloudAutoStart) cloudAutoStart.addEventListener("change", () => saveCloudConfig(false));
    if (cloudMaxRuns) cloudMaxRuns.addEventListener("change", () => saveCloudConfig(false));
    if (cloudOrderReset) {
      cloudOrderReset.addEventListener("click", () => {
        applyCloudPriorityAndSave(DEFAULT_CLOUD_MODEL_ORDER, DEFAULT_CLOUD_MODEL_ORDER);
      });
    }
    bindCloudPriorityEvents();

    const innerModal = modalEl.querySelector(".psa-modal");
    if (innerModal) {
      innerModal.addEventListener("change", (ev) => {
        const target = ev.target;
        if (target && target.matches && target.matches("input[data-pre-run]")) {
          const pfx = target.getAttribute("data-pre-run");
          if (pfx) userEditedRuns.add(pfx);
        }
      });
    }

    syncCustomBoxes();

    modalEl.querySelectorAll("button[data-run-sel]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = btn.dataset.runSel;
        const prefix = s.startsWith("d2-") ? "d2" : (s.startsWith("ruc-") ? "ruc" : (s.startsWith("aifs-") ? "aifs" : (s.startsWith("ifs-") ? "ifs" : (s.startsWith("aicon-") ? "aicon" : "eu"))));
        userEditedRuns.add(prefix);
        const all = s.endsWith("-all");
        modalEl.querySelectorAll(`input[data-pre-run="${prefix}"]`).forEach((cb, i) => {
          cb.checked = all ? true : (i === 0);
        });
      });
    });

    modalEl.querySelectorAll("button[data-sel]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = btn.dataset.sel;
        if (s === "d2-all-det") setCustomChecks("d2", "det", true);
        else if (s === "d2-all-eps") setCustomChecks("d2", "eps", true);
        else if (s === "d2-none") { setCustomChecks("d2", "det", false); setCustomChecks("d2", "eps", false); }
        else if (s === "ruc-all-det") setCustomChecks("ruc", "det", true);
        else if (s === "ruc-all-eps") setCustomChecks("ruc", "eps", true);
        else if (s === "ruc-none") { setCustomChecks("ruc", "det", false); setCustomChecks("ruc", "eps", false); }
        else if (s === "eu-all-det") setCustomChecks("eu", "det", true);
        else if (s === "eu-all-eps") setCustomChecks("eu", "eps", true);
        else if (s === "eu-none") { setCustomChecks("eu", "det", false); setCustomChecks("eu", "eps", false); }
        else if (s === "aifs-all-det") setCustomChecks("aifs", "det", true);
        else if (s === "aifs-all-eps") setCustomChecks("aifs", "eps", true);
        else if (s === "aifs-none") { setCustomChecks("aifs", "det", false); setCustomChecks("aifs", "eps", false); }
        else if (s === "ifs-all-det") setCustomChecks("ifs", "det", true);
        else if (s === "ifs-all-eps") setCustomChecks("ifs", "eps", true);
        else if (s === "ifs-none") { setCustomChecks("ifs", "det", false); setCustomChecks("ifs", "eps", false); }
        else if (s === "aicon-all-det") setCustomChecks("aicon", "det", true);
        else if (s === "aicon-none") { setCustomChecks("aicon", "det", false); }
      });
    });

    bindDeleteListEvents();
  }

  function showStatusMessage(html, cls = "") {
    const el = modalEl?.querySelector("#psaStatus");
    if (!el) return;
    el.className = `psa-status show ${cls}`.trim();
    el.innerHTML = html;
  }

  function showCloudStatusMessage(html, cls = "") {
    const el = modalEl?.querySelector("#psaCloudStatus");
    if (!el) return;
    el.className = `psa-status show ${cls}`.trim();
    el.innerHTML = html;
  }

  function showGithubStatusMessage(html, cls = "") {
    const el = modalEl?.querySelector("#psaGithubStatus");
    if (!el) return;
    el.className = `psa-status show ${cls}`.trim();
    el.innerHTML = html;
  }

  function hideGithubStatusMessage() {
    const el = modalEl?.querySelector("#psaGithubStatus");
    if (!el) return;
    el.className = "psa-status";
    el.innerHTML = "";
  }

  function updateGithubStatusUI(gh, { fromTrigger = false } = {}) {
    if (!modalEl || !gh) return;
    const btn = modalEl.querySelector("#psaGithubTriggerBtn");
    if (btn) {
      btn.disabled = Boolean(gh.running) || (info?.cloud_sync?.gh_installed === false) || (gh.gh_installed === false);
    }
    const run = gh.latest_run || null;
    const linkHtml = (run && run.url)
      ? ` · <a href="${esc(run.url)}" target="_blank" rel="noopener">GitHub-Lauf öffnen</a>`
      : "";
    if (gh.running) {
      const statusLabel = run?.status === "in_progress"
        ? "lädt Daten nach Google Drive…"
        : "in Warteschlange…";
      showGithubStatusMessage(
        `⏳ <strong>GitHub Actions:</strong> ${esc(statusLabel)} <small>(ca. 8–10 Min · Cloud-Übersicht aktualisiert sich automatisch)</small>${linkHtml}`,
        ""
      );
      return;
    }
    if (gh.error) {
      if (fromTrigger) {
        showGithubStatusMessage(`❌ <strong>GitHub-Start fehlgeschlagen:</strong> ${esc(gh.error)}`, "err");
      }
      return;
    }
    if (run && (fromTrigger || (_ghTrackedRunId && run.id === _ghTrackedRunId))) {
      if (run.conclusion === "success") {
        showGithubStatusMessage(
          `✅ <strong>GitHub-Lauf fertig</strong> — Cloud-Übersicht wird aktualisiert…${linkHtml}`,
          "ok"
        );
        refreshCloudManifest(true);
      } else {
        showGithubStatusMessage(
          `⚠️ <strong>GitHub-Lauf beendet</strong> (${esc(run.conclusion || run.status || "unbekannt")})${linkHtml}`,
          "err"
        );
      }
    }
  }

  function _runGithubPollTick() {
    if (ghPollTimer || !_ghPollingWant || document.hidden) return;
    ghPollTimer = setInterval(async () => {
      if (document.hidden) {
        clearInterval(ghPollTimer);
        ghPollTimer = null;
        return;
      }
      try {
        const qs = _ghTrackedRunId
          ? `?refresh=1&run_id=${encodeURIComponent(_ghTrackedRunId)}`
          : "?refresh=1";
        const resp = await fetch(`/api/portal/cloud-sync/github-status${qs}`, { cache: "no-store" });
        if (!resp.ok) return;
        const res = await resp.json();
        const isTrackedMatch = !_ghTrackedRunId || !res.latest_run || res.latest_run.id === _ghTrackedRunId || res.latest_run.status === "completed";
        if (res.running) {
          updateGithubStatusUI(res, { fromTrigger: true });
        } else if (isTrackedMatch) {
          _ghPollingWant = false;
          clearInterval(ghPollTimer);
          ghPollTimer = null;
          updateGithubStatusUI(res, { fromTrigger: true });
          _ghTrackedRunId = null;
        }
      } catch (_e) {}
    }, 15000);
  }

  function startGithubPolling(runId = null) {
    if (runId) _ghTrackedRunId = String(runId);
    _ghPollingWant = true;
    _runGithubPollTick();
  }

  async function checkGithubStatusInBackground(seq) {
    if (!info || info.cloud_sync?.gh_installed === false) return;
    try {
      const resp = await fetch("/api/portal/cloud-sync/github-status", { cache: "no-store" });
      if (!resp.ok) return;
      const res = await resp.json();
      if (!isOpen || seq !== modalOpenSeq) return;
      if (res.running) {
        updateGithubStatusUI(res, { fromTrigger: false });
        startGithubPolling(res.latest_run?.id || null);
      } else if (res.gh_installed === false) {
        if (info.cloud_sync) info.cloud_sync.gh_installed = false;
        const btn = modalEl?.querySelector("#psaGithubTriggerBtn");
        if (btn) btn.disabled = true;
      }
    } catch (_e) {}
  }

  async function triggerGithubWorkflow() {
    if (!modalEl) return;
    const btn = modalEl.querySelector("#psaGithubTriggerBtn");
    if (btn) btn.disabled = true;
    showGithubStatusMessage("⏳ Starte Workflow auf GitHub Actions…", "");
    try {
      const resp = await fetch("/api/portal/cloud-sync/github-trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const res = await resp.json();
      if (res.already_running) {
        const run = res.gh_status?.latest_run || null;
        const linkHtml = (run && run.url)
          ? ` · <a href="${esc(run.url)}" target="_blank" rel="noopener">GitHub-Lauf öffnen</a>`
          : "";
        _ghTrackedRunId = run?.id || null;
        if (res.gh_status) {
          updateGithubStatusUI(res.gh_status, { fromTrigger: true });
        }
        showGithubStatusMessage(
          `ℹ️ <strong>Auf GitHub läuft bereits ein Download-Lauf…</strong>${linkHtml}`,
          ""
        );
        startGithubPolling(_ghTrackedRunId);
        return;
      }
      if (!resp.ok || !res.ok) {
        throw new Error(res.error || `HTTP ${resp.status}`);
      }
      const gh = res.gh_status || {
        gh_installed: true,
        available: true,
        running: true,
        latest_run: { id: res.triggered_run_id || "", status: "queued", conclusion: "", url: "" },
      };
      _ghTrackedRunId = res.triggered_run_id || gh.latest_run?.id || null;
      updateGithubStatusUI({ ...gh, running: true }, { fromTrigger: true });
      startGithubPolling(_ghTrackedRunId);
    } catch (err) {
      showGithubStatusMessage(`❌ <strong>GitHub-Start fehlgeschlagen:</strong> ${esc(err.message || String(err))}`, "err");
      if (btn && info?.cloud_sync?.gh_installed !== false) btn.disabled = false;
    }
  }

  function updateCloudStatusUI(st) {
    if (!st) return;
    if (navPillEl && !info?.preload?.running) {
      if (st.running) {
        navPillEl.textContent = `☁️ ${st.pct || 0}%`;
        navPillEl.classList.add("show");
      } else {
        navPillEl.classList.remove("show");
      }
    }
    if (!modalEl) return;
    const syncBtn = modalEl.querySelector("#psaCloudSyncBtn");
    const cancelBtn = modalEl.querySelector("#psaCloudCancelBtn");
    const reloadBtn = modalEl.querySelector("#psaReloadPage");
    const badge = modalEl.querySelector("#psaCacheBadge");
    if (badge && st.cache_mb !== undefined) {
      badge.textContent = `Cache gesamt: ${fmtMb(st.cache_mb)} / ${st.max_cache_mb ?? 12000} MB`;
    }
    if (st.running) {
      const pct = Math.max(0, Math.min(100, Number(st.pct || 0)));
      const spd = st.speed ? ` · ${esc(st.speed)}` : "";
      showCloudStatusMessage(
        `<div><strong>☁️ ${esc(st.stage || "Synchronisiere…")}</strong> (${pct}%${spd}) · ${String(st.elapsed_s || 0).replace(".", ",")} s</div>` +
        `<div class="psa-prog-bar"><div class="psa-prog-fill" style="width:${pct}%"></div></div>` +
        `<div style="font-size:0.75rem;">${esc(st.detail || "")}</div>`
      );
      if (syncBtn) syncBtn.disabled = true;
      if (cancelBtn) cancelBtn.style.display = "inline-block";
    } else {
      if (syncBtn && info?.cloud_sync?.configured) syncBtn.disabled = false;
      if (cancelBtn) cancelBtn.style.display = "none";
      if (st.error) {
        showCloudStatusMessage(`❌ <strong>Cloud-Sync Fehler:</strong> ${esc(st.error)}`, "err");
      } else if (st.cancelled) {
        showCloudStatusMessage(`ℹ️ <strong>Cloud-Sync abgebrochen.</strong>`, "");
      } else if (st.finished_ok) {
        showCloudStatusMessage(
          `✅ <strong>Cloud-Sync fertig in ${String(st.elapsed_s || 0).replace(".", ",")} s:</strong> ${esc(st.detail || "Aktuell")}`,
          "ok"
        );
        if (reloadBtn) reloadBtn.style.display = "inline-block";
      }
    }
  }

  let _cloudPollingWant = false;
  let _preloadPollingWant = false;
  let _lastEmitKey = "";
  let _lastEmitMs = 0;

  function _emitCacheUpdatedThrottled(detail, progKey) {
    const now = Date.now();
    if (!detail.running) {
      _lastEmitKey = "";
      _lastEmitMs = now;
      emitCacheUpdated(detail);
      return;
    }
    if (progKey !== _lastEmitKey && (now - _lastEmitMs) >= 4000) {
      _lastEmitKey = progKey;
      _lastEmitMs = now;
      emitCacheUpdated(detail);
    }
  }

  function _runCloudPollTick() {
    if (cloudPollTimer || !_cloudPollingWant || document.hidden) return;
    cloudPollTimer = setInterval(async () => {
      if (document.hidden) {
        clearInterval(cloudPollTimer);
        cloudPollTimer = null;
        return;
      }
      try {
        const resp = await fetch("/api/portal/cloud-sync/status", { cache: "no-store" });
        if (!resp.ok) return;
        const data = await resp.json();
        const st = data.status;
        if (info && info.cloud_sync) info.cloud_sync.status = st;
        updateCloudStatusUI(st);
        const pk = `${st.stage_idx || 0}|${st.files_done || 0}|${st.done || 0}|${st.cache_mb || 0}|${st.running ? 1 : 0}`;
        _emitCacheUpdatedThrottled({ running: Boolean(st.running), finished: !st.running, cloudSync: true, status: st }, `c:${pk}`);
        if (!st.running) {
          _cloudPollingWant = false;
          clearInterval(cloudPollTimer);
          cloudPollTimer = null;
        }
      } catch (_e) {}
    }, 2000);
  }

  function startCloudPolling() {
    _cloudPollingWant = true;
    _runCloudPollTick();
  }

  function updateAvailableRunsDOM(prefix, availRuns) {
    if (!modalEl) return;
    const idMap = {
      d2: "#psaD2AvailRuns",
      ruc: "#psaRucAvailRuns",
      eu: "#psaEuAvailRuns",
      aifs: "#psaAifsAvailRuns",
      ifs: "#psaIfsAvailRuns",
      aicon: "#psaAiconAvailRuns",
    };
    const sel = idMap[prefix];
    if (!sel) return;
    const container = modalEl.querySelector(sel);
    if (!container) return;

    const runs = Array.isArray(availRuns) ? availRuns : [];
    const existingInputs = Array.from(container.querySelectorAll(`input[data-pre-run="${prefix}"]`));
    const sameList =
      existingInputs.length === runs.length &&
      existingInputs.every((cb, i) => {
        const r = runs[i];
        const expectedText = `${r.label}${r.cached_mb > 0 ? ` (${fmtMb(r.cached_mb)})` : ""}`;
        const labelSpan = cb.nextElementSibling;
        return cb.value === String(r.run_id) && labelSpan && labelSpan.textContent.trim() === expectedText.trim();
      });
    if (sameList) return;

    const prevChecked = new Set(existingInputs.filter((cb) => cb.checked).map((cb) => cb.value));
    container.innerHTML = buildAvailableRunChecks(prefix, runs);

    if (userEditedRuns.has(prefix) && prevChecked.size > 0) {
      const newInputs = Array.from(container.querySelectorAll(`input[data-pre-run="${prefix}"]`));
      const matched = newInputs.filter((cb) => prevChecked.has(cb.value));
      if (matched.length > 0) {
        newInputs.forEach((cb) => { cb.checked = prevChecked.has(cb.value); });
      }
    }
  }

  async function refreshCloudManifest(force = true, seq = null) {
    if (!modalEl) return;
    const btn = modalEl.querySelector("#psaCloudRefreshBtn");
    if (btn && force) { btn.disabled = true; btn.textContent = "⏳ Prüfe…"; }
    try {
      const resp = await fetch(`/api/portal/cloud-sync/info${force ? "?refresh=1" : ""}`, { cache: "no-store" });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      if (info) {
        info.cloud_sync = res;
        info.cloud_stale = Boolean(res.manifest_stale);
      }
      if (seq !== null && (!isOpen || seq !== modalOpenSeq)) return;
      const manEl = modalEl.querySelector("#psaCloudManifest");
      if (manEl) manEl.innerHTML = buildCloudManifestHtml(res);
      const badgeEl = modalEl.querySelector("#psaCloudBadge");
      if (badgeEl) badgeEl.textContent = res.configured ? "✅ Bereit" : (res.rclone_installed ? "⚙️ Remote fehlt" : "⚙️ Setup nötig");
      const syncBtn = modalEl.querySelector("#psaCloudSyncBtn");
      if (syncBtn) syncBtn.disabled = !res.configured;
    } catch (err) {
      if (seq === null || (isOpen && seq === modalOpenSeq)) {
        showCloudStatusMessage(`❌ ${esc(err.message || String(err))}`, "err");
      }
    } finally {
      if (btn && force) { btn.disabled = false; btn.textContent = "🔄 Neu prüfen"; }
    }
  }

  async function refreshOnlineRunsInBackground(seq) {
    try {
      const resp = await fetch("/api/portal/startup-runs", { cache: "no-store" });
      if (!resp.ok) return;
      const res = await resp.json();
      if (!res || !res.ok) return;
      if (info) {
        if (info.icon_d2 && Array.isArray(res.icon_d2)) info.icon_d2.available_runs = res.icon_d2;
        if (info.icon_ruc && Array.isArray(res.icon_ruc)) info.icon_ruc.available_runs = res.icon_ruc;
        if (info.icon_eu && Array.isArray(res.icon_eu)) info.icon_eu.available_runs = res.icon_eu;
        if (info.aifs && Array.isArray(res.aifs)) info.aifs.available_runs = res.aifs;
        if (info.ifs && Array.isArray(res.ifs)) info.ifs.available_runs = res.ifs;
        if (info.aicon && Array.isArray(res.aicon)) info.aicon.available_runs = res.aicon;
        info.runs_stale = false;
      }
      if (!isOpen || seq !== modalOpenSeq) return;
      updateAvailableRunsDOM("d2", res.icon_d2);
      updateAvailableRunsDOM("ruc", res.icon_ruc);
      updateAvailableRunsDOM("eu", res.icon_eu);
      updateAvailableRunsDOM("aifs", res.aifs);
      updateAvailableRunsDOM("ifs", res.ifs);
      updateAvailableRunsDOM("aicon", res.aicon);
    } catch (_e) {}
  }

  async function saveCloudConfig(showFeedback = false) {
    if (!modalEl) return;
    const remote = (modalEl.querySelector("#psaCloudRemoteInput")?.value || "").trim();
    const autoStart = Boolean(modalEl.querySelector("#psaCloudAutoStart")?.checked);
    const maxRuns = Number(modalEl.querySelector("#psaCloudMaxRuns")?.value || 2);
    const { model_order, models } = getCloudPrioritySelection();
    try {
      const resp = await fetch("/api/portal/cloud-sync/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          remote,
          auto_sync_on_start: autoStart,
          max_runs_per_model: maxRuns,
          models,
          model_order,
          refresh_manifest: showFeedback,
        }),
      });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      if (info) info.cloud_sync = res;
      const manEl = modalEl.querySelector("#psaCloudManifest");
      if (manEl) manEl.innerHTML = buildCloudManifestHtml(res);
      const badgeEl = modalEl.querySelector("#psaCloudBadge");
      if (badgeEl) badgeEl.textContent = res.configured ? "✅ Bereit" : (res.rclone_installed ? "⚙️ Remote fehlt" : "⚙️ Setup nötig");
      const syncBtn = modalEl.querySelector("#psaCloudSyncBtn");
      if (syncBtn) syncBtn.disabled = !res.configured;
      if (showFeedback) {
        showCloudStatusMessage(
          res.configured ? `✅ Verbunden mit <code>${esc(res.config?.remote)}</code>.` : `⚠️ Remote noch nicht verbunden (siehe <code>CLOUD_SETUP.md</code>).`,
          res.configured ? "ok" : "err"
        );
      }
    } catch (err) {
      if (showFeedback) showCloudStatusMessage(`❌ ${esc(err.message || String(err))}`, "err");
    }
  }

  async function startCloudSync() {
    if (!modalEl) return;
    const remote = (modalEl.querySelector("#psaCloudRemoteInput")?.value || "").trim();
    const autoStart = Boolean(modalEl.querySelector("#psaCloudAutoStart")?.checked);
    const maxRuns = Number(modalEl.querySelector("#psaCloudMaxRuns")?.value || 2);
    const { model_order, models } = getCloudPrioritySelection();
    try {
      showCloudStatusMessage("☁️ Starte Google-Drive-Sync…");
      const resp = await fetch("/api/portal/cloud-sync/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          remote,
          auto_sync_on_start: autoStart,
          max_runs_per_model: maxRuns,
          models,
          model_order,
        }),
      });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || `HTTP ${resp.status}`);
      updateCloudStatusUI(res.status);
      startCloudPolling();
    } catch (err) {
      showCloudStatusMessage(`❌ ${esc(err.message || String(err))}`, "err");
    }
  }

  async function cancelCloudSync() {
    try {
      await fetch("/api/portal/cloud-sync/cancel", { method: "POST" });
    } catch (_e) {}
  }

  function updateStatusUI(st) {
    if (!st) return;
    if (navPillEl) {
      if (st.running) {
        navPillEl.textContent = `${st.stage_idx || 0}/${st.stage_total || 0}`;
        navPillEl.classList.add("show");
      } else {
        navPillEl.classList.remove("show");
      }
    }
    if (!modalEl) return;
    const cancelBtn = modalEl.querySelector("#psaCancelJob");
    const runBtn = modalEl.querySelector("#psaRunBtn");
    const reloadBtn = modalEl.querySelector("#psaReloadPage");
    const badge = modalEl.querySelector("#psaCacheBadge");
    if (badge && st.cache_mb !== undefined) {
      badge.textContent = `Cache gesamt: ${fmtMb(st.cache_mb)} / ${st.max_cache_mb ?? 12000} MB`;
    }
    if (st.running) {
      const pct = st.sub_total > 0 ? Math.min(100, Math.round((st.sub_done / st.sub_total) * 100)) : 0;
      showStatusMessage(
        `<div><strong>⏳ ${esc(st.stage)}</strong> (${st.stage_idx}/${st.stage_total}) · ${String(st.elapsed_s || 0).replace(".", ",")} s · Cache ${fmtMb(st.cache_mb)}</div>` +
        `<div class="psa-prog-bar"><div class="psa-prog-fill" style="width:${pct}%"></div></div>` +
        `<div style="font-size:0.77rem;">${esc(st.detail || "")}${st.sub_total > 0 ? ` (${st.sub_done}/${st.sub_total})` : ""}</div>`
      );
      if (cancelBtn) cancelBtn.style.display = "inline-block";
      if (runBtn) runBtn.disabled = true;
      const skip = modalEl.querySelector("#psaSkipBtn");
      if (skip) skip.textContent = "Im Hintergrund weiter";
    } else {
      if (cancelBtn) cancelBtn.style.display = "none";
      if (runBtn) runBtn.disabled = false;
      const skip = modalEl.querySelector("#psaSkipBtn");
      if (skip) skip.textContent = "Schließen";
      if (st.error) {
        showStatusMessage(`❌ <strong>Fehler:</strong> ${esc(st.error)}`, "err");
      } else if (st.cancelled) {
        showStatusMessage(`ℹ️ <strong>Abgebrochen.</strong> ${esc((st.results || []).join(" · "))}`, "");
      } else if (st.finished_ok) {
        showStatusMessage(`✅ <strong>Fertig in ${String(st.elapsed_s || 0).replace(".", ",")} s:</strong> ${esc((st.results || []).join(" · "))}`, "ok");
        if (reloadBtn) reloadBtn.style.display = "inline-block";
      }
    }
  }

  function emitCacheUpdated(detail = {}) {
    window.dispatchEvent(new CustomEvent("portal-cache-updated", { detail }));
  }

  function _runPreloadPollTick() {
    if (pollTimer || !_preloadPollingWant || document.hidden) return;
    pollTimer = setInterval(async () => {
      if (document.hidden) {
        clearInterval(pollTimer);
        pollTimer = null;
        return;
      }
      try {
        const resp = await fetch("/api/portal/preload-status", { cache: "no-store" });
        if (!resp.ok) return;
        const st = await resp.json();
        updateStatusUI(st);
        const pk = `${st.stage_idx || 0}|${st.sub_done || 0}|${st.cache_mb || 0}|${st.running ? 1 : 0}`;
        _emitCacheUpdatedThrottled({ running: Boolean(st.running), finished: !st.running, status: st }, `p:${pk}`);
        if (!st.running) {
          _preloadPollingWant = false;
          clearInterval(pollTimer);
          pollTimer = null;
        }
      } catch (_e) {}
    }, 2000);
  }

  function startPolling() {
    _preloadPollingWant = true;
    _runPreloadPollTick();
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      if (cloudPollTimer) { clearInterval(cloudPollTimer); cloudPollTimer = null; }
      if (ghPollTimer) { clearInterval(ghPollTimer); ghPollTimer = null; }
    } else {
      if (_preloadPollingWant && !pollTimer) _runPreloadPollTick();
      if (_cloudPollingWant && !cloudPollTimer) _runCloudPollTick();
      if (_ghPollingWant && !ghPollTimer) _runGithubPollTick();
    }
  });

  async function cancelPreload() {
    try {
      await fetch("/api/portal/preload-cancel", { method: "POST" });
    } catch (_e) {}
  }

  async function executeSelection() {
    const d2Runs = [...modalEl.querySelectorAll("input[data-run-model='d2']:checked")].map((c) => c.value);
    const rucRuns = [...modalEl.querySelectorAll("input[data-run-model='ruc']:checked")].map((c) => c.value);
    const euRuns = [...modalEl.querySelectorAll("input[data-run-model='eu']:checked")].map((c) => c.value);
    const aifsRuns = [...modalEl.querySelectorAll("input[data-run-model='aifs']:checked")].map((c) => c.value);
    const ifsRuns = [...modalEl.querySelectorAll("input[data-run-model='ifs']:checked")].map((c) => c.value);
    const aiconRuns = [...modalEl.querySelectorAll("input[data-run-model='aicon']:checked")].map((c) => c.value);
    const clearPayload = {
      d2_old: Boolean(modalEl.querySelector("#psaD2Old")?.checked),
      d2_all: Boolean(modalEl.querySelector("#psaD2All")?.checked),
      d2_runs: d2Runs,
      d2_radar: Boolean(modalEl.querySelector("#psaD2Radar")?.checked),
      ruc_old: Boolean(modalEl.querySelector("#psaRucOld")?.checked),
      ruc_all: Boolean(modalEl.querySelector("#psaRucAll")?.checked),
      ruc_runs: rucRuns,
      eu_old: Boolean(modalEl.querySelector("#psaEuOld")?.checked),
      eu_all: Boolean(modalEl.querySelector("#psaEuAll")?.checked),
      eu_runs: euRuns,
      aifs_old: Boolean(modalEl.querySelector("#psaAifsOld")?.checked),
      aifs_all: Boolean(modalEl.querySelector("#psaAifsAll")?.checked),
      aifs_runs: aifsRuns,
      ifs_old: Boolean(modalEl.querySelector("#psaIfsOld")?.checked),
      ifs_all: Boolean(modalEl.querySelector("#psaIfsAll")?.checked),
      ifs_runs: ifsRuns,
      aicon_old: Boolean(modalEl.querySelector("#psaAiconOld")?.checked),
      aicon_all: Boolean(modalEl.querySelector("#psaAiconAll")?.checked),
      aicon_runs: aiconRuns,
    };
    const wantsClear = clearPayload.d2_old || clearPayload.d2_all || clearPayload.d2_runs.length > 0 || clearPayload.d2_radar || clearPayload.ruc_old || clearPayload.ruc_all || clearPayload.ruc_runs.length > 0 || clearPayload.eu_old || clearPayload.eu_all || clearPayload.eu_runs.length > 0 || clearPayload.aifs_old || clearPayload.aifs_all || clearPayload.aifs_runs.length > 0 || clearPayload.aicon_old || clearPayload.aicon_all || clearPayload.aicon_runs.length > 0 || clearPayload.ifs_old || clearPayload.ifs_all || clearPayload.ifs_runs.length > 0;

    const d2DetStep = Number(modalEl.querySelector("#psaD2DetStep").value || 0);
    const d2EpsStep = Number(modalEl.querySelector("#psaD2EpsStep").value || 0);
    const d2ParamMode = modalEl.querySelector("#psaD2ParamMode").value;
    const d2IncludeHeavy = Boolean(modalEl.querySelector("#psaD2IncludeHeavy")?.checked);
    const d2AllParams = info.icon_d2?.params || [];
    const d2HeavyIds = new Set(["gust6h", "sun6h", "sun12h"]);
    const d2DetList = d2DetStep > 0
      ? (d2ParamMode === "all"
          ? d2AllParams.map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='d2'][data-p-kind='det']:checked")].map((c) => c.value))
      : [];
    const d2EpsList = d2EpsStep > 0
      ? (d2ParamMode === "all"
          ? d2AllParams.filter((p) => p.eps_supported && (d2IncludeHeavy || !d2HeavyIds.has(p.id))).map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='d2'][data-p-kind='eps']:checked")].map((c) => c.value))
      : [];

    const rucDetStep = Number(modalEl.querySelector("#psaRucDetStep")?.value || 0);
    const rucEpsStep = Number(modalEl.querySelector("#psaRucEpsStep")?.value || 0);
    const rucParamMode = modalEl.querySelector("#psaRucParamMode")?.value || "all";
    const rucIncludeHeavy = Boolean(modalEl.querySelector("#psaRucIncludeHeavy")?.checked);
    const rucAllParams = info.icon_ruc?.params || [];
    const rucHeavyIds = new Set(["gust6h", "sun1h", "sun6h", "sun12h"]);
    const rucDetList = rucDetStep > 0
      ? (rucParamMode === "all"
          ? rucAllParams.map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='ruc'][data-p-kind='det']:checked")].map((c) => c.value))
      : [];
    const rucEpsList = rucEpsStep > 0
      ? (rucParamMode === "all"
          ? rucAllParams.filter((p) => p.eps_supported && (rucIncludeHeavy || !rucHeavyIds.has(p.id))).map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='ruc'][data-p-kind='eps']:checked")].map((c) => c.value))
      : [];

    const euDetStep = Number(modalEl.querySelector("#psaEuDetStep").value || 0);
    const euEpsStep = Number(modalEl.querySelector("#psaEuEpsStep").value || 0);
    const euHorizon = modalEl.querySelector("#psaEuHorizon")?.value || "120h";
    const euParamMode = modalEl.querySelector("#psaEuParamMode").value;
    const euIncludeHeavy = Boolean(modalEl.querySelector("#psaEuIncludeHeavy")?.checked);
    const euAllParams = info.icon_eu?.params || [];
    const euHeavyIds = new Set(["gust6h", "sun24h"]);
    const euDetList = euDetStep > 0
      ? (euParamMode === "all"
          ? euAllParams.map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='eu'][data-p-kind='det']:checked")].map((c) => c.value))
      : [];
    const euEpsList = euEpsStep > 0
      ? (euParamMode === "all"
          ? euAllParams.filter((p) => p.eps_supported && (euIncludeHeavy || !euHeavyIds.has(p.id))).map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='eu'][data-p-kind='eps']:checked")].map((c) => c.value))
      : [];

    const aifsDetStep = Number(modalEl.querySelector("#psaAifsDetStep")?.value || 0);
    const aifsEpsStep = Number(modalEl.querySelector("#psaAifsEpsStep")?.value || 0);
    const aifsHorizon = modalEl.querySelector("#psaAifsHorizon")?.value || "180h";
    const aifsParamMode = modalEl.querySelector("#psaAifsParamMode")?.value || "all";
    const aifsIncludeHeavy = Boolean(modalEl.querySelector("#psaAifsIncludeHeavy")?.checked);
    const aifsAllParams = info.aifs?.params || [];
    const aifsHeavyIds = new Set(["wind10m", "sun24h"]);
    const aifsDetList = aifsDetStep > 0
      ? (aifsParamMode === "all"
          ? aifsAllParams.map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='aifs'][data-p-kind='det']:checked")].map((c) => c.value))
      : [];
    const aifsEpsList = aifsEpsStep > 0
      ? (aifsParamMode === "all"
          ? aifsAllParams.filter((p) => p.eps_supported && (aifsIncludeHeavy || !aifsHeavyIds.has(p.id))).map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='aifs'][data-p-kind='eps']:checked")].map((c) => c.value))
      : [];

    const aiconDetStep = Number(modalEl.querySelector("#psaAiconDetStep")?.value || 0);
    const aiconParamMode = modalEl.querySelector("#psaAiconParamMode")?.value || "surface";
    const aiconAllParams = info.aicon?.params || [];
    const aiconSurfaceIds = ["t2m", "tot_prec", "wind10m", "pmsl"];
    const aiconDetList = aiconDetStep > 0
      ? (aiconParamMode === "surface"
          ? aiconSurfaceIds
          : (aiconParamMode === "all"
              ? aiconAllParams.map((p) => p.id)
              : [...modalEl.querySelectorAll("input[data-p-model='aicon'][data-p-kind='det']:checked")].map((c) => c.value)))
      : [];

    const d2Wants = d2DetStep > 0 || d2EpsStep > 0;
    const rucWants = rucDetStep > 0 || rucEpsStep > 0;
    const euWants = euDetStep > 0 || euEpsStep > 0;
    const ifsDetStep = Number(modalEl.querySelector("#psaIfsDetStep")?.value || 0);
    const ifsEpsStep = Number(modalEl.querySelector("#psaIfsEpsStep")?.value || 0);
    const ifsHorizon = modalEl.querySelector("#psaIfsHorizon")?.value || "240h";
    const ifsParamMode = modalEl.querySelector("#psaIfsParamMode")?.value || "all";
    const ifsAllParams = info.ifs?.params || [];
    const ifsDetList = ifsDetStep > 0
      ? (ifsParamMode === "all"
          ? ifsAllParams.map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='ifs'][data-p-kind='det']:checked")].map((c) => c.value))
      : [];
    const ifsEpsList = ifsEpsStep > 0
      ? (ifsParamMode === "all"
          ? ifsAllParams.filter((p) => p.eps_supported).map((p) => p.id)
          : [...modalEl.querySelectorAll("input[data-p-model='ifs'][data-p-kind='eps']:checked")].map((c) => c.value))
      : [];
    const aifsWants = aifsDetStep > 0 || aifsEpsStep > 0;
    const ifsWants = ifsDetStep > 0 || ifsEpsStep > 0;
    const aiconWants = aiconDetStep > 0;
    const d2RunIds = [...modalEl.querySelectorAll("input[data-pre-run='d2']:checked")].map((c) => c.value);
    const rucRunIds = [...modalEl.querySelectorAll("input[data-pre-run='ruc']:checked")].map((c) => c.value);
    const euRunIds = [...modalEl.querySelectorAll("input[data-pre-run='eu']:checked")].map((c) => c.value);
    const aifsRunIds = [...modalEl.querySelectorAll("input[data-pre-run='aifs']:checked")].map((c) => c.value);
    const ifsRunIds = [...modalEl.querySelectorAll("input[data-pre-run='ifs']:checked")].map((c) => c.value);
    const aiconRunIds = [...modalEl.querySelectorAll("input[data-pre-run='aicon']:checked")].map((c) => c.value);

    const d2GustFast = Boolean(modalEl.querySelector("#psaD2GustFast")?.checked);
    const rucGustFast = Boolean(modalEl.querySelector("#psaRucGustFast")?.checked);
    const euGustFast = Boolean(modalEl.querySelector("#psaEuGustFast")?.checked);

    const preloadPayload = {
      mosmix: Boolean(modalEl.querySelector("#psaPreMosmix").checked),
      radar: Boolean(modalEl.querySelector("#psaPreRadar").checked),
      icon_d2: (d2Wants && (d2DetList.length > 0 || d2EpsList.length > 0)) ? {
        enabled: true,
        scope: "custom",
        run_ids: d2RunIds,
        det_step_h: d2DetStep || 3,
        eps_step_h: d2EpsStep || 6,
        gust_fast: d2GustFast,
        custom_det: d2DetList,
        custom_eps: d2EpsList,
      } : { enabled: false },
      icon_ruc: (rucWants && (rucDetList.length > 0 || rucEpsList.length > 0)) ? {
        enabled: true,
        scope: "custom",
        run_ids: rucRunIds,
        det_step_h: rucDetStep || 1,
        eps_step_h: rucEpsStep || 3,
        gust_fast: rucGustFast,
        custom_det: rucDetList,
        custom_eps: rucEpsList,
      } : { enabled: false },
      icon_eu: (euWants && (euDetList.length > 0 || euEpsList.length > 0)) ? {
        enabled: true,
        scope: "custom",
        run_ids: euRunIds,
        det_step_h: euDetStep || 3,
        eps_step_h: euEpsStep || 6,
        eps_horizon: euHorizon,
        gust_fast: euGustFast,
        custom_det: euDetList,
        custom_eps: euEpsList,
      } : { enabled: false },
      aifs: (aifsWants && (aifsDetList.length > 0 || aifsEpsList.length > 0)) ? {
        enabled: true,
        scope: "custom",
        run_ids: aifsRunIds,
        det_step_h: aifsDetStep || 6,
        eps_step_h: aifsEpsStep || 6,
        eps_horizon: aifsHorizon,
        custom_det: aifsDetList,
        custom_eps: aifsEpsList,
      } : { enabled: false },
      ifs: (ifsWants && (ifsDetList.length > 0 || ifsEpsList.length > 0)) ? {
        enabled: true,
        scope: "custom",
        run_ids: ifsRunIds,
        det_step_h: ifsDetStep || 3,
        eps_step_h: ifsEpsStep || 6,
        eps_horizon: ifsHorizon,
        gust_horizon: "180h",
        gust_fast: true,
        custom_det: ifsDetList,
        custom_eps: ifsEpsList,
      } : { enabled: false },
      aicon: (aiconWants && aiconDetList.length > 0) ? {
        enabled: true,
        scope: "custom",
        run_ids: aiconRunIds,
        det_step_h: aiconDetStep || 3,
        custom_det: aiconDetList,
      } : { enabled: false },
    };
    const wantsPreload = preloadPayload.mosmix || preloadPayload.radar || preloadPayload.icon_d2.enabled || preloadPayload.icon_ruc.enabled || preloadPayload.icon_eu.enabled || preloadPayload.aifs.enabled || preloadPayload.ifs.enabled || preloadPayload.aicon.enabled;

    if (d2Wants && !d2RunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-D2-Modelllauf auswählen.", "err");
      return;
    }
    if (rucWants && !rucRunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-D2-RUC-Modelllauf auswählen.", "err");
      return;
    }
    if (euWants && !euRunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-EU-Modelllauf auswählen.", "err");
      return;
    }
    if (ifsWants && !ifsRunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ECMWF-IFS-Modelllauf auswählen.", "err");
      return;
    }
    if (aifsWants && !aifsRunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ECMWF-AIFS-Modelllauf auswählen.", "err");
      return;
    }
    if (aiconWants && !aiconRunIds.length) {
      showStatusMessage("⚠️ Bitte mindestens einen DWD-AICON-Modelllauf auswählen.", "err");
      return;
    }
    if (d2Wants && d2ParamMode === "custom" && !d2DetList.length && !d2EpsList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-D2-Parameter auswählen.", "err");
      return;
    }
    if (rucWants && rucParamMode === "custom" && !rucDetList.length && !rucEpsList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-D2-RUC-Parameter auswählen.", "err");
      return;
    }
    if (euWants && euParamMode === "custom" && !euDetList.length && !euEpsList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ICON-EU-Parameter auswählen.", "err");
      return;
    }
    if (ifsWants && ifsParamMode === "custom" && !ifsDetList.length && !ifsEpsList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ECMWF-IFS-Parameter auswählen.", "err");
      return;
    }
    if (aifsWants && aifsParamMode === "custom" && !aifsDetList.length && !aifsEpsList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen ECMWF-AIFS-Parameter auswählen.", "err");
      return;
    }
    if (aiconWants && aiconParamMode === "custom" && !aiconDetList.length) {
      showStatusMessage("⚠️ Bitte mindestens einen DWD-AICON-Parameter auswählen.", "err");
      return;
    }

    if (!wantsClear && !wantsPreload) {
      closeModal();
      return;
    }

    const runBtn = modalEl.querySelector("#psaRunBtn");
    const reloadBtn = modalEl.querySelector("#psaReloadPage");
    runBtn.disabled = true;
    try {
      let freedMsg = "";
      if (wantsClear) {
        showStatusMessage("🧹 Lösche ausgewählte Cache-Dateien…");
        const resp = await fetch("/api/portal/cache/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(clearPayload),
        });
        const res = await resp.json();
        if (!resp.ok || !res.ok) throw new Error(res.error || `Cache HTTP ${resp.status}`);
        if (res.info) info = res.info;
        freedMsg = `🧹 ${fmtMb(res.freed_mb)} freigegeben (neu: ${fmtMb(res.after_mb)}).`;
        const badge = modalEl.querySelector("#psaCacheBadge");
        if (badge) badge.textContent = `Cache gesamt: ${fmtMb(res.after_mb)} / ${info.max_cache_mb ?? 12000} MB`;
        emitCacheUpdated({ running: false, cleared: true });
      }

      if (wantsPreload) {
        showStatusMessage(`${freedMsg ? esc(freedMsg) + " · " : ""}⏳ Starte Daten-Abruf…`);
        const resp = await fetch("/api/portal/preload", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(preloadPayload),
        });
        const res = await resp.json();
        if (!resp.ok || !res.ok) throw new Error(res.error || `Preload HTTP ${resp.status}`);
        updateStatusUI(res.status);
        startPolling();
      } else {
        showStatusMessage(`✅ ${esc(freedMsg || "Cache bereinigt.")}`, "ok");
        runBtn.disabled = false;
        if (reloadBtn) reloadBtn.style.display = "inline-block";
      }
    } catch (err) {
      showStatusMessage(`❌ ${esc(err.message || String(err))}`, "err");
      runBtn.disabled = false;
    }
  }

  function ensureModal() {
    if (modalEl) return;
    modalEl = document.createElement("div");
    modalEl.className = "psa-backdrop hidden";
    modalEl.addEventListener("click", (ev) => {
      if (ev.target === modalEl) closeModal();
    });
    document.body.appendChild(modalEl);
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && isOpen) closeModal();
    });
  }

  async function openModal(refreshInfo = false) {
    ensureModal();
    const seq = ++modalOpenSeq;
    if (refreshInfo || !info) {
      try {
        const resp = await fetch("/api/portal/startup-info?fast=1", { cache: "no-store" });
        if (resp.ok) info = await resp.json();
      } catch (_e) {}
    }
    if (!info) return;
    renderModalContent();
    modalEl.classList.remove("hidden");
    isOpen = true;
    if (info.cloud_sync?.configured && info.cloud_sync?.manifest_stale) {
      refreshCloudManifest(false, seq);
    }
    if (info.cloud_sync?.gh_installed !== false) {
      checkGithubStatusInBackground(seq);
    }
    if (info.runs_stale) {
      refreshOnlineRunsInBackground(seq);
    }
  }

  function closeModal() {
    if (!modalEl) return;
    modalEl.classList.add("hidden");
    isOpen = false;
    emitCacheUpdated({ running: false, modalClosed: true });
  }

  async function init() {
    injectStyles();
    ensureNavButton();
    applyTheme(isDark());
    try {
      const resp = await fetch("/api/portal/startup-info?fast=1", { cache: "no-store" });
      if (!resp.ok) return;
      info = await resp.json();
      const seenId = sessionStorage.getItem(SEEN_KEY);
      if (info.preload?.running) {
        updateStatusUI(info.preload);
        startPolling();
      }
      if (info.cloud_sync?.status?.running) {
        updateCloudStatusUI(info.cloud_sync.status);
        startCloudPolling();
      }
      if (seenId !== info.server_start_id) {
        sessionStorage.setItem(SEEN_KEY, info.server_start_id);
        openModal(false);
      }
    } catch (_e) {}
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
