(function () {
  "use strict";

  // ================================================================ preferences
  // Preferences live only in this browser. They hold display choices and model IDs, never keys.
  const PREFS_KEY = "ai-council.ui.v1";
  const SECTIONS = [
    { id: "answer", label: "Answer" },
    { id: "recommendations", label: "Recommendations" },
    { id: "disagreements", label: "Disagreements" },
    { id: "advocate", label: "Devil's Advocate" },
    { id: "followups", label: "Follow-up questions" },
    { id: "usage", label: "Council and usage" },
  ];
  const DEFAULT_PREFS = {
    theme: "system",
    density: "comfortable",
    sectionOrder: SECTIONS.map((s) => s.id),
    sectionOpen: { answer: true, recommendations: true, disagreements: true, advocate: true, followups: true, usage: false },
    councilModels: {},
    defaultReasoning: "medium",
    defaultPreset: "",
    defaultSkipIntake: false,
  };

  function loadPrefs() {
    let saved = {};
    try { saved = JSON.parse(window.localStorage.getItem(PREFS_KEY) || "{}") || {}; } catch (e) { saved = {}; }
    const prefs = Object.assign({}, DEFAULT_PREFS, saved);
    prefs.sectionOpen = Object.assign({}, DEFAULT_PREFS.sectionOpen, saved.sectionOpen || {});
    const known = SECTIONS.map((s) => s.id);
    const order = Array.isArray(saved.sectionOrder) ? saved.sectionOrder.filter((id) => known.includes(id)) : [];
    prefs.sectionOrder = order.concat(known.filter((id) => !order.includes(id)));
    if (!prefs.councilModels || typeof prefs.councilModels !== "object") prefs.councilModels = {};
    return prefs;
  }
  function savePrefs() {
    try { window.localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch (e) { /* storage disabled */ }
  }
  const systemDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function applyAppearance() {
    const root = document.documentElement;
    const dark = prefs.theme === "dark" || (prefs.theme === "system" && systemDark && systemDark.matches);
    root.dataset.theme = dark ? "dark" : "light";
    root.dataset.density = prefs.density === "compact" ? "compact" : "comfortable";
  }
  const prefs = loadPrefs();
  applyAppearance();  // Runs in <head>, before first paint.
  if (systemDark && systemDark.addEventListener) systemDark.addEventListener("change", applyAppearance);

  // ================================================================ state
  let csrf = "";
  let meta = null;
  let runs = [];
  let runsLoaded = false;
  let currentRunId = null;
  let pollTimer = null;
  let previewTimer = null;
  let previewSeq = 0;
  let pendingPrompt = "";
  let main = null;
  const detailCache = {};

  // ================================================================ DOM helpers: nodes and text only, never HTML strings
  const SVG_NS = "http://www.w3.org/2000/svg";
  function setAttrs(node, attrs) {
    if (!attrs) return;
    Object.entries(attrs).forEach(([k, v]) => {
      if (v === null || v === undefined || v === false) return;
      if (k === "class") node.setAttribute("class", v);
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (k === "style") throw new Error("Inline styles are not allowed by the page's security policy.");
      else node.setAttribute(k, v === true ? "" : String(v));
    });
  }
  function append(node, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) { child.forEach((c) => append(node, c)); return; }
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  function h(tag, attrs) {
    const node = document.createElement(tag);
    setAttrs(node, attrs);
    for (let i = 2; i < arguments.length; i++) append(node, arguments[i]);
    return node;
  }
  function s(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    setAttrs(node, attrs);
    for (let i = 2; i < arguments.length; i++) append(node, arguments[i]);
    return node;
  }
  function byId(id) { return document.getElementById(id); }

  // ================================================================ icons (authored, one stroke weight)
  const ICONS = {
    home: "M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-4.5v-6h-5v6H5a1 1 0 0 1-1-1z",
    runs: "M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01",
    plus: "M12 5v14M5 12h14",
    settings: "M4 7h9M17 7h3M4 17h3M11 17h9M15 4.5v5M9 14.5v5",
    lock: "M7.5 11V8a4.5 4.5 0 0 1 9 0v3M6 11h12v9.5H6z",
    key: "M10.5 14.5a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0zM9.5 11.5 19 2M15 6l3 3M12.5 8.5l2.5 2.5",
    search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14zM20 20l-4-4",
    check: "M5 12.5l4.5 4.5L19 7.5",
    checkCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM8.5 12.5l2.5 2.5 4.5-5.5",
    alert: "M12 4 2.8 19.5h18.4zM12 10v4.5M12 17.3v.01",
    info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 11v5.5M12 7.8v.01",
    x: "M6 6l12 12M18 6 6 18",
    pencil: "M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4",
    server: "M4 4.5h16v6H4zM4 13.5h16v6H4zM7.5 7.5h.01M7.5 16.5h.01",
    xCircle: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM9 9l6 6M15 9l-6 6",
    circle: "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16z",
    chevronRight: "M9.5 6l6 6-6 6",
    chevronDown: "M6 9.5l6 6 6-6",
    arrowLeft: "M19 12H5M11 6l-6 6 6 6",
    download: "M12 4v11M7.5 10.5 12 15l4.5-4.5M5 20h14",
    play: "M8 5.5v13l10.5-6.5z",
    refresh: "M19.5 10A8 8 0 0 0 5 7.2M4.5 3.5v4h4M4.5 14a8 8 0 0 0 14.5 2.8M19.5 20.5v-4h-4",
    shield: "M12 3 5 6v5.5c0 4.3 2.9 7.7 7 9.5 4.1-1.8 7-5.2 7-9.5V6zM9 12l2.2 2.2L15.5 10",
    file: "M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7zM14 3v4h4M9 13h6M9 17h4",
    eyeOff: "M3 3l18 18M10.6 6.1c.5-.1.9-.1 1.4-.1 5 0 8.5 4 9.5 6-.5 1-1.5 2.4-2.9 3.6M6.6 7.6C4.6 8.9 3.2 10.7 2.5 12c1 2 4.5 6 9.5 6 1.5 0 2.9-.4 4.1-1M9.9 10a3 3 0 0 0 4.1 4.1",
    scale: "M12 4v16M8 20h8M5 7.5h14M5.5 7.5 3 13.5a2.8 2.8 0 0 0 5 0zM18.5 7.5 16 13.5a2.8 2.8 0 0 0 5 0z",
    ledger: "M6 3.5h11a1 1 0 0 1 1 1v15a1 1 0 0 1-1 1H6zM6 3.5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2M9.5 8h5M9.5 12h5",
    badgeCheck: "M12 3l2.3 1.7 2.8-.2.9 2.7 2.3 1.6-.9 2.7.9 2.7-2.3 1.6-.9 2.7-2.8-.2L12 21l-2.3-1.7-2.8.2-.9-2.7-2.3-1.6.9-2.7-.9-2.7 2.3-1.6.9-2.7 2.8.2zM8.8 12.2l2.2 2.2 4.2-4.6",
    sun: "M12 16.5a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9zM12 2.5v2M12 19.5v2M4.6 4.6 6 6M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4 6 18M18 6l1.4-1.4",
    moon: "M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z",
    monitor: "M3.5 4.5h17v11.5h-17zM8.5 20.5h7M12 16v4.5",
    trash: "M4.5 7h15M10 11v6M14 11v6M6.5 7l1 13h9l1-13M9.5 7V4h5v3",
    plug: "M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0zM12 17v4",
    clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7.5V12l3 2",
    external: "M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5",
    message: "M4.5 5h15v11h-11l-4 3.5z",
    layers: "M12 3 3 8l9 5 9-5zM3 13l9 5 9-5",
    sliders: "M4 7h9M17 7h3M4 17h3M11 17h9M15 4.5v5M9 14.5v5",
    folder: "M3.5 6.5a1 1 0 0 1 1-1h5l2 2.5h8a1 1 0 0 1 1 1v9.5a1 1 0 0 1-1 1h-15a1 1 0 0 1-1-1z",
    arrowUp: "M12 19V5M6 11l6-6 6 6",
    arrowDown: "M12 5v14M6 13l6 6 6-6",
    users: "M9 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM2.5 20a6.5 6.5 0 0 1 13 0M16 4.3a3.5 3.5 0 0 1 0 6.4M18.5 14a6.5 6.5 0 0 1 3 6",
    sparkle: "M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M6 18l2.5-2.5M15.5 8.5 18 6",
  };
  function icon(name, cls) {
    return s("svg", { class: "ico" + (cls ? " " + cls : ""), viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" },
      s("path", { d: ICONS[name] || ICONS.circle }));
  }
  function brandMark() {
    const dots = [[4.5, 15.2], [7.8, 10.6], [12, 9], [16.2, 10.6], [19.5, 15.2]];
    return s("svg", { viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" },
      dots.map(([x, y]) => s("circle", { cx: x, cy: y, r: "1.9", fill: "currentColor" })),
      s("circle", { cx: "12", cy: "18.2", r: "2.3", fill: "#d9a94a" }));
  }
  function hydrateIcons(root) {
    root.querySelectorAll("[data-icon]").forEach((slot) => {
      const name = slot.dataset.icon;
      slot.replaceWith(name === "mark" ? h("span", { class: "brand-mark", "aria-hidden": "true" }, brandMark()) : icon(name));
    });
  }

  // ================================================================ API
  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.method && opts.method !== "GET") {
      opts.headers["X-CSRF-Token"] = csrf;
      opts.headers["Content-Type"] = "application/json";
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      throw new Error("Cannot reach the local AI Council server. Check that ai-council ui is still running.");
    }
    const type = resp.headers.get("content-type") || "";
    const data = type.includes("application/json") ? await resp.json() : await resp.text();
    if (resp.status === 403 && data && String(data.error || "").includes("CSRF")) {
      throw new Error("This page is out of date because the AI Council server restarted. Reload the page and try again.");
    }
    if (!resp.ok) throw new Error((data && data.error) ? data.error : ("Request failed (HTTP " + resp.status + ")."));
    return data;
  }
  function post(path, body) { return api(path, { method: "POST", body: JSON.stringify(body || {}) }); }

  function toast(message, iconName) {
    const box = byId("toasts");
    const node = h("div", { class: "toast" }, icon(iconName || "checkCircle"), h("span", { text: message }));
    box.appendChild(node);
    setTimeout(() => node.remove(), 3600);
  }

  // ================================================================ formatting
  function humanize(value) { return String(value || "").replace(/_/g, " "); }
  function capitalize(value) { const t = String(value || ""); return t.charAt(0).toUpperCase() + t.slice(1); }
  function duration(ms) {
    if (ms === null || ms === undefined) return "";
    const sec = Math.round(ms / 1000);
    if (sec < 60) return sec + "s";
    const m = Math.floor(sec / 60);
    return m + "m " + (sec % 60) + "s";
  }
  function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return "";
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "Just now";
    if (diff < 3600) return Math.floor(diff / 60) + " min ago";
    if (diff < 86400) return Math.floor(diff / 3600) + " h ago";
    if (diff < 86400 * 6) return Math.floor(diff / 86400) + (diff < 86400 * 2 ? " day ago" : " days ago");
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }
  function dateTime(iso) {
    const d = new Date(iso);
    return isNaN(d) ? "" : d.toLocaleString(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
  }
  function money(v) { return typeof v === "number" ? (v < 0.01 ? "under $0.01" : "$" + v.toFixed(2)) : ""; }
  function numberFmt(v) { return typeof v === "number" ? v.toLocaleString() : ""; }
  function plural(n, one, many) { return n + " " + (n === 1 ? one : (many || one + "s")); }
  function firstLine(text, max) {
    const flat = String(text || "").replace(/\s+/g, " ").trim();
    return flat.length > max ? flat.slice(0, max - 1).trimEnd() + "…" : flat;
  }
  function seatLabel(id) {
    const seat = meta && meta.seats.find((x) => x.id === id);
    return seat ? seat.label : capitalize(humanize(id));
  }

  // ================================================================ vendors
  const MAKERS = {
    openai: ["OpenAI", 1], anthropic: ["Anthropic", 2], qwen: ["Qwen", 3], deepseek: ["DeepSeek", 4],
    nvidia: ["NVIDIA", 5], "meta-llama": ["Meta", 6], meta: ["Meta", 6], google: ["Google", 7],
    "google-vertex": ["Google", 7], mistral: ["Mistral", 8], mistralai: ["Mistral", 8],
  };
  const HOSTS = { openrouter: "OpenRouter", infron: "Infron", groq: "Groq", together: "Together AI", ollama: "Ollama", amp: "Amp" };
  function vendorOf(model) {
    const parts = String(model || "").split("/");
    const provider = (parts[0] || "").toLowerCase();
    let maker = provider;
    if (HOSTS[provider]) {
      if (parts.length > 2) maker = parts[1].toLowerCase();
      else {
        const name = (parts[1] || "").toLowerCase();
        maker = ["qwen", "llama", "gemma", "mistral", "deepseek", "gpt"].find((p) => name.startsWith(p)) || provider;
        maker = { llama: "meta", gemma: "google", gpt: "openai" }[maker] || maker;
      }
    }
    const known = MAKERS[maker];
    let cls = known ? known[1] : 0;
    if (!cls) { let hash = 0; for (const c of maker) hash = (hash * 31 + c.charCodeAt(0)) >>> 0; cls = (hash % 8) + 1; }
    const label = known ? known[0] : capitalize(maker);
    const via = HOSTS[provider] && known ? " via " + HOSTS[provider] : "";
    return { id: maker, label: label, via: via, cls: "v-" + cls };
  }

  // ================================================================ hemicycle: the council's seating chart
  const ARC_ORDER = ["intake", "analyst", "critic", "practical", "advocate", "explainer"];
  function hemicycle(seats, opts) {
    const o = Object.assign({ labels: "full", play: false, title: "Council seating chart" }, opts || {});
    const chair = seats.find((x) => x.id === "coordinator");
    const arc = seats.filter((x) => x.id !== "coordinator")
      .sort((a, b) => (ARC_ORDER.indexOf(a.id) + 99 * (ARC_ORDER.indexOf(a.id) < 0)) - (ARC_ORDER.indexOf(b.id) + 99 * (ARC_ORDER.indexOf(b.id) < 0)));
    const compact = o.labels !== "full";
    const W = 720, cx = 360, R = compact ? 250 : 205, cy = compact ? 285 : 275;
    const seatR = compact ? 19 : 13, coreR = compact ? 9 : 6;
    const n = arc.length;
    const start = 168, end = 12;
    const pos = arc.map((seat, i) => {
      const a = (n === 1 ? 90 : start - i * (start - end) / (n - 1)) * Math.PI / 180;
      return { seat: seat, a: a, x: cx + R * Math.cos(a), y: cy - R * Math.sin(a) };
    });
    const viewBox = compact ? [cx - R - 30, cy - R - 30, 2 * R + 60, R + 80] : [0, 0, W, cy + 62];
    const svg = s("svg", { class: "hemi" + (o.play ? " play" : ""), viewBox: viewBox.join(" "), role: "img", "aria-label": o.title });
    svg.appendChild(s("title", { text: o.title }));
    [R + 34, R, R - 48].forEach((r) => svg.appendChild(s("path", { class: "bench", d: "M" + (cx - r) + " " + cy + "A" + r + " " + r + " 0 0 1 " + (cx + r) + " " + cy })));
    const chairY = cy - 2;
    pos.forEach((p, i) => {
      const line = s("line", { class: "spoke", x1: p.x, y1: p.y, x2: cx, y2: chairY });
      line.style.setProperty("--i", String(i));
      svg.appendChild(line);
    });
    pos.forEach((p, i) => {
      const state = p.seat.state || "ok";
      const g = s("g", { class: "seat " + state + " " + (p.seat.cls || "") });
      g.style.setProperty("--i", String(i));
      if (o.play) {
        const halo = s("circle", { class: "seat-halo", cx: p.x, cy: p.y, r: seatR });
        halo.style.setProperty("--i", String(i));
        svg.appendChild(s("g", { class: p.seat.cls || "" }, halo));
      }
      g.appendChild(s("circle", { class: "seat-ring", cx: p.x, cy: p.y, r: seatR }));
      g.appendChild(s("circle", { class: "seat-core", cx: p.x, cy: p.y, r: coreR }));
      if (!compact) {
        const cos = Math.cos(p.a), sin = Math.sin(p.a);
        const lx = cx + (R + 26) * cos, ly = cy - (R + 26) * sin;
        const anchor = cos < -0.25 ? "end" : cos > 0.25 ? "start" : "middle";
        const top = sin > 0.8;
        const roleY = top ? ly - 14 : ly + 2, modelY = top ? ly : ly + 16;
        g.appendChild(s("text", { class: "role", x: lx, y: roleY, "text-anchor": anchor, text: p.seat.label }));
        if (p.seat.model) g.appendChild(s("text", { class: "model", x: lx, y: modelY, "text-anchor": anchor, text: shortModel(p.seat.model) }));
      }
      svg.appendChild(g);
    });
    if (chair) {
      const g = s("g", { class: "chair-group" });
      g.appendChild(s("circle", { class: "chair-ring", cx: cx, cy: chairY, r: compact ? 26 : 18 }));
      g.appendChild(s("circle", { class: "chair", cx: cx, cy: chairY, r: compact ? 12 : 8 }));
      if (!compact) {
        g.appendChild(s("text", { class: "role", x: cx, y: chairY + 38, "text-anchor": "middle", text: chair.label }));
        if (chair.model) g.appendChild(s("text", { class: "model", x: cx, y: chairY + 53, "text-anchor": "middle", text: shortModel(chair.model) }));
      }
      svg.appendChild(g);
    }
    return svg;
  }
  function shortModel(model) { const t = String(model || ""); return t.slice(t.lastIndexOf("/") + 1); }
  function seatsFromModels(models) {
    return Object.entries(models || {}).filter(([, m]) => m).map(([id, model]) => {
      const v = vendorOf(model);
      return { id: id, label: seatLabel(id), model: model, cls: v.cls };
    });
  }

  // ================================================================ status vocabulary
  const STATUS = {
    complete: ["Complete", "ok", "checkCircle"],
    iteration_limit: ["Draft, not accepted", "warn", "alert"],
    running: ["Running", "info", "refresh"],
    prepared: ["Prepared", "", "file"],
    blocked: ["Blocked", "bad", "xCircle"],
    error: ["Failed", "bad", "xCircle"],
  };
  function statusOf(status) { return STATUS[status] || [capitalize(humanize(status || "unknown")), "", "circle"]; }
  function statusBadge(status, large) {
    const [label, tone, ic] = statusOf(status);
    return h("span", { class: "badge " + tone + (large ? " lg" : "") }, icon(ic), label);
  }
  const FINDING_STATUS = {
    accepted: ["Accepted", "ok"], needs_confirmation: ["Needs confirmation", "caution"],
    rejected: ["Rejected", "bad"], unresolved: ["Unresolved", ""],
  };
  const DECISIONS = { propose: "Proposed", verify_first: "Verify first", measure_first: "Measure first", reject: "Reject" };
  const STAGES = {
    running: "The council is deliberating", resuming: "Resuming the run", follow_up: "Answering your follow-up",
    writing_reports: "Writing the reports", complete: "Complete", error: "Stopped with an error",
  };

  // ================================================================ shell + routing
  function parts() {
    return (location.hash || "#/").replace(/^#\/?/, "").split("?")[0].split("/").filter(Boolean).map((p) => { try { return decodeURIComponent(p); } catch (e) { return p; } });
  }
  function runHref(id) { return "#/runs/" + encodeURIComponent(id); }
  function stopPolling() { if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; } }

  function route() {
    stopPolling();
    clearTimeout(previewTimer);
    const p = parts();
    if (!p.length) return showHome();
    if ((p[0] === "runs" || p[0] === "run") && p[1]) return showRun(p[1]);
    if (p[0] === "runs") return showRuns();
    if (p[0] === "new") return showNew();
    if (p[0] === "settings") return showSettings(p[1]);
    return showNotFound();
  }
  function setView(view, node, title) {
    document.body.dataset.view = view;
    document.title = (title ? title + " | " : "") + "AI Council";
    const navKey = view === "run" ? "runs" : view;
    document.querySelectorAll("[data-nav]").forEach((a) => {
      if (a.dataset.nav === navKey) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    if (view !== "run") currentRunId = null;
    markRecent();
    node.classList.add("view-enter");
    main.replaceChildren(node);
    main.setAttribute("aria-busy", "false");
  }
  function focusTop() { window.scrollTo(0, 0); main.focus({ preventScroll: true }); }

  async function loadRuns(params) {
    const q = new URLSearchParams(params || {});
    const data = await api("/api/runs" + (q.toString() ? "?" + q.toString() : ""));
    return data.runs || [];
  }
  async function refreshRuns() {
    try { runs = await loadRuns(); runsLoaded = true; } catch (e) { runsLoaded = true; }
    renderRecent();
  }
  function runTone(run) {
    if (run.live && run.live.active) return "live";
    return { complete: "ok", iteration_limit: "warn", blocked: "bad", error: "bad", running: "info" }[run.status] || "";
  }
  function renderRecent() {
    const list = byId("recent-runs");
    if (!list) return;
    if (!runs.length) {
      list.replaceChildren(h("li", { class: "recent-empty", text: runsLoaded ? "No runs yet." : "Loading…" }));
      return;
    }
    list.replaceChildren(...runs.slice(0, 7).map((run) => h("li", null,
      h("a", { href: runHref(run.folder), "data-run": run.folder, title: firstLine(run.prompt, 200) },
        h("span", { class: "dot " + runTone(run), "aria-hidden": "true" }),
        h("span", { class: "txt", text: firstLine(run.prompt || run.folder, 80) })))));
    markRecent();
  }
  function markRecent() {
    document.querySelectorAll("#recent-runs a").forEach((a) => {
      if (a.dataset.run === currentRunId) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
  }

  function notice(tone, title, body, iconName) {
    const ic = iconName || { bad: "xCircle", warn: "alert", ok: "checkCircle", info: "info" }[tone] || "info";
    return h("div", { class: "notice " + tone, role: tone === "bad" ? "alert" : null },
      icon(ic), h("strong", { text: title }), body ? h("div", { class: "body" }, body) : null);
  }
  function showNotFound() {
    setView("missing", h("div", { class: "page narrow" },
      h("div", { class: "empty" }, h("h2", { text: "This page does not exist" }),
        h("p", { text: "The link may be from an older version of AI Council." }),
        h("div", { class: "btn-row" }, h("a", { class: "btn btn-primary", href: "#/" }, "Go to home")))), "Not found");
    focusTop();
  }

  // ================================================================ HOME
  function demoSeats() {
    const demo = meta.demo_council || {};
    return ["analyst", "critic", "practical", "coordinator", "advocate", "explainer"].filter((id) => demo[id]).map((id) => {
      const v = vendorOf(demo[id]);
      return { id: id, label: seatLabel(id), model: demo[id], cls: v.cls, vendor: v };
    });
  }
  const PIPELINE = [
    { t: "Snapshot", d: "Only the files you list are copied into numbered, SHA-256 fingerprinted packs. The rest of your repository is never read.", art: () => [h("span", { text: "src/api.py" }), h("span", { text: "sha256" })] },
    { t: "Independent round", d: "Analyst, Critic and Practical answer on their own, each in a separate conversation." },
    { t: "Coordinator draft", d: "The Coordinator combines their findings into one draft with recommendations and evidence." },
    { t: "Devil's Advocate", d: "A separate model argues against the draft. The council accepts or rejects each objection, with reasons." },
    { t: "Blind, rotated critique", d: "Specialists review each other with names replaced by F1, F2, F3 and the order rotated. Every review names a weakness.", art: () => [h("span", null, h("s", { text: "Critic" })), h("span", { text: "F2" })] },
    { t: "Verified answer", d: "Every citation is checked against the snapshot: path, line range and the exact quoted text.", art: () => [h("span", { text: "L8" }), h("span", { class: "ok", text: "exact" })] },
    { t: "Plain language", d: "The Explainer restates the answer for someone outside the field, with an example and a next step.", final: true },
  ];

  function showHome() {
    const seats = demoSeats();
    const hero = h("section", { class: "hero", "aria-labelledby": "hero-h" },
      h("div", { class: "hero-inner" },
        h("div", { class: "chamber" }, hemicycle(seats, { play: true, title: "The six-vendor demo council: five seats around the Coordinator" })),
        h("h1", { id: "hero-h" }, "One AI model will agree with you. ", h("span", { class: "second", text: "Six have to show their work." })),
        h("p", { class: "sub", text: "AI Council puts your decision, proposition or code in front of a council of models, each seat from any vendor. They answer independently, critique each other blind, face a Devil's Advocate, and cite the exact lines they rely on. You get one answer and the full record of how it was reached." }),
        h("div", { class: "cta" },
          h("a", { class: "btn btn-primary btn-lg", href: "#/new" }, icon("plus"), "Start a council run"),
          h("a", { class: "btn btn-ghost-light btn-lg", href: "#/runs" }, icon("runs"), "Browse runs")),
        h("div", { class: "facts" },
          h("span", null, icon("shield"), "Read-only by construction"),
          h("span", null, icon("badgeCheck"), "Citations checked by the host"),
          h("span", null, icon("lock"), "Reports saved on this computer"))));

    const steps = h("section", { class: "home-section", "aria-labelledby": "how-h" },
      h("div", { class: "section-head" },
        h("h2", { id: "how-h", text: "How a council run works" }),
        h("p", { text: "A bounded, text-only process with a fixed order of business. Each step leaves a record you can read in the report." })),
      h("ol", { class: "steps" }, PIPELINE.map((step, i) => h("li", { class: "step" + (step.final ? " final" : "") },
        h("span", { class: "n", "aria-hidden": "true", text: String(i + 1) }),
        h("h3", { text: step.t }),
        h("p", { text: step.d }),
        step.art ? h("div", { class: "art", "aria-hidden": "true" }, step.art()) : null))));

    const rosterItems = seats.map((seat) => {
      const info = meta.seats.find((x) => x.id === seat.id) || {};
      return h("li", { class: seat.cls },
        h("span", { class: "sw", "aria-hidden": "true" }),
        h("span", { class: "r", text: seat.label }),
        h("span", { class: "d", text: info.description || "" }),
        h("span", { class: "m", text: seat.model + "  (" + seat.vendor.label + seat.vendor.via + ")" }));
    });
    const makers = new Set(seats.map((x) => x.vendor.label));
    const roster = h("section", { class: "home-section", "aria-labelledby": "seats-h" },
      h("div", { class: "roster" },
        h("div", null,
          h("div", { class: "section-head" },
            h("h2", { id: "seats-h", text: "Six seats. Any vendor in any seat." }),
            h("p", { text: "Models from one family tend to share blind spots. Give each seat a different provider, or run them all on one key with OpenRouter or a local Ollama model. This is the council from the live demo: " + plural(seats.length, "model") + " from " + plural(makers.size, "vendor") + "." })),
          h("ul", { class: "roster-list" }, rosterItems),
          h("div", { class: "btn-row", "data-gap": "top" },
            h("a", { class: "btn", href: "#/new?demo" }, icon("users"), "Use this council"))),
        h("figure", { class: "roster-figure" },
          hemicycle(seats, { labels: "role", title: "Demo council seating chart, coloured by vendor" }),
          h("figcaption", { text: "Seats coloured by vendor. The Coordinator sits in the centre and writes the answer." }))));

    const citeBox = h("div", { class: "citation-demo" });
    const trust = h("section", { class: "home-section", "aria-labelledby": "trust-h" },
      h("div", { class: "section-head" },
        h("h2", { id: "trust-h", text: "Built to be checked, not trusted blindly" }),
        h("p", { text: "The council's output is evidence you can audit. The host program, not a model, decides whether that evidence holds." })),
      h("div", { class: "trust" },
        h("article", { class: "trust-item lead" },
          h("h3", null, icon("badgeCheck"), "Citations checked by the host"),
          h("p", { text: "Every piece of evidence names a file, a line range and a quote. AI Council compares the quote with the snapshot byte for byte before the Coordinator may mark the answer complete. Each citation is labelled exact, approximate or missing in the report." }),
          citeBox),
        h("article", { class: "trust-item" },
          h("h3", null, icon("shield"), "Read-only by construction"),
          h("p", { text: "Reviewers receive text and return text. They never edit files, run commands or browse the web, and a repository path alone never scans your code: only the files you list are sent." })),
        h("article", { class: "trust-item" },
          h("h3", null, icon("ledger"), "A ledger that never pays twice"),
          h("p", { text: "Each call is recorded in an atomic run ledger under an exclusive lock. Saved replies are never paid for again, and a call with an unknown outcome waits for your decision before it is retried." })),
        h("article", { class: "trust-item" },
          h("h3", null, icon("scale"), "Status you can take at its word"),
          h("p", { text: "When the council uses every round before all checks pass, the report is labelled draft, not accepted, and lists exactly what fell short. You see the gap instead of a confident guess." }))));

    const featured = h("div", { class: "featured" }, [0, 1].map(() => h("div", { class: "run-card", "aria-hidden": "true" },
      h("span", { class: "sk h-md w-80" }), h("span", { class: "sk w-90" }), h("span", { class: "sk w-70" }), h("span", { class: "sk w-40" }))));
    const fromRuns = h("section", { class: "home-section", "aria-labelledby": "yours-h" },
      h("div", { class: "page-head" },
        h("div", null, h("h2", { id: "yours-h", class: "section-title", text: "From your runs" }),
          h("p", { class: "lede", text: "The latest answers on this computer." })),
        h("a", { class: "btn", href: "#/runs" }, "All runs", icon("chevronRight"))),
      featured);

    const promptBox = h("textarea", { class: "textarea prompt", id: "home-prompt", rows: "3", placeholder: "Should we split our modular monolith into microservices now or wait 12 months?" });
    const closing = h("section", { class: "home-section closing", "aria-labelledby": "ask-h" },
      h("form", { class: "closing-inner", onsubmit: (evt) => { evt.preventDefault(); pendingPrompt = promptBox.value.trim(); location.hash = "#/new"; } },
        h("div", { class: "stack-sm" },
          h("h2", { id: "ask-h", text: "Put a question to the council" }),
          h("label", { class: "hint", for: "home-prompt", text: "Write the decision or review you need. You will choose the seats and see the plan before any model is called." }),
          promptBox),
        h("div", { class: "btn-row" }, h("button", { class: "btn btn-primary btn-lg", type: "submit" }, "Continue to council setup", icon("chevronRight")))));

    const page = h("div", { class: "home" }, hero, steps, roster, trust, fromRuns, closing);
    setView("home", page, "Home");
    focusTop();
    fillHomeRuns(featured, citeBox);
  }
  async function getDetail(id) {
    if (detailCache[id]) return detailCache[id];
    const data = await api("/api/runs/" + encodeURIComponent(id));
    if (data && data.report && !(data.live && data.live.active)) detailCache[id] = data;
    return data;
  }
  function citationMeter(summary, chamber) {
    const total = summary.total || 0;
    if (!total) return null;
    const exact = summary.exact || 0, approx = summary.approximate || 0;
    const bad = (summary.missing || 0) + (summary.stale || 0) + (summary.invalid || 0);
    const bar = h("div", { class: "meter", role: "img", "aria-label": exact + " of " + total + " citations exact, " + approx + " approximate, " + bad + " missing or invalid" });
    [["exact", exact], ["approx", approx], ["bad", bad]].forEach(([cls, v]) => {
      if (!v) return;
      const seg = h("i", { class: cls });
      seg.style.setProperty("width", (100 * v / total) + "%");
      bar.appendChild(seg);
    });
    return h("div", { class: "meter-row" + (chamber ? " chamber-meter" : "") }, bar,
      h("div", { class: "meter-legend" },
        h("span", null, h("i", { class: "meter-exact-key" }), exact + " exact"),
        approx ? h("span", null, approx + " approximate") : null,
        bad ? h("span", null, bad + " missing or invalid") : null,
        h("span", null, "of " + total + " citations")));
  }
  async function fillHomeRuns(box, citeBox) {
    if (!runsLoaded) await refreshRuns();
    const picks = runs.filter((r) => ["complete", "iteration_limit"].includes(r.status)).slice(0, 2);
    if (!picks.length) {
      box.replaceChildren(h("div", { class: "empty" },
        h("h2", { text: runs.length ? "No finished runs yet" : "Your runs will appear here" }),
        h("p", { text: "Each finished run shows its plain-language answer here, with the full report one click away." }),
        h("div", { class: "btn-row" }, h("a", { class: "btn btn-primary", href: "#/new" }, icon("plus"), "Start a council run"))));
      box.classList.remove("featured");
      citeBox.replaceChildren();
      return;
    }
    const details = await Promise.all(picks.map((r) => getDetail(r.folder).catch(() => null)));
    box.replaceChildren(...picks.map((run, i) => {
      const rep = details[i] && details[i].report;
      const answer = (rep && rep.explainer && rep.explainer.plain_answer) || run.summary || "";
      const models = Object.values(run.models || {});
      return h("a", { class: "run-card", href: runHref(run.folder) },
        h("div", { class: "btn-row" }, statusBadge(run.status)),
        h("span", { class: "q", text: firstLine(run.prompt, 180) }),
        h("span", { class: "a", text: firstLine(answer, 420) }),
        h("span", { class: "foot" },
          vendorDots(models),
          h("span", { text: plural(new Set(models).size, "model") }),
          run.duration_ms ? h("span", { text: duration(run.duration_ms) }) : null,
          h("span", { text: when(run.started_at) }),
          h("span", { class: "open" }, "Read report", icon("chevronRight", "ico-sm"))));
    }));
    // Real evidence for the trust section: the first run whose citations were checked.
    const withCites = details.find((d) => d && d.report && d.report.citations && d.report.citations.summary && d.report.citations.summary.total);
    if (!withCites) { citeBox.replaceChildren(); return; }
    const rep = withCites.report;
    const lines = [];
    (rep.findings || []).forEach((f) => (f.evidence || []).forEach((ev) => { if (lines.length < 3 && ev.quote) lines.push(ev); }));
    citeBox.replaceChildren(
      ...lines.map((ev) => h("div", { class: "cite-line" },
        h("span", { class: "path", text: ev.path + ":" + ev.start_line + (ev.end_line && ev.end_line !== ev.start_line ? "-" + ev.end_line : "") }),
        h("span", { class: "q", text: ev.quote }),
        h("span", { class: "st " + (ev.verification_status === "exact" ? "exact" : "approx"), text: ev.verification_status || "unchecked" }))),
      citationMeter(rep.citations.summary, true),
      h("p", { class: "hint", text: "From your run: " + firstLine(rep.task, 90) }));
  }
  function vendorDots(models) {
    const seen = new Map();
    models.forEach((m) => { const v = vendorOf(m); if (!seen.has(v.id)) seen.set(v.id, v); });
    return h("span", { class: "vendor-dots", title: Array.from(seen.values()).map((v) => v.label).join(", "), "aria-hidden": "true" },
      Array.from(seen.values()).map((v) => h("i", { class: v.cls })));
  }

  // ================================================================ RUNS LIST
  function showRuns() {
    const search = h("input", { class: "input", type: "search", id: "run-search", placeholder: "Search questions and answers", autocomplete: "off", "aria-label": "Search runs" });
    const statusSel = h("select", { class: "select", id: "run-status", "aria-label": "Filter by status" },
      h("option", { value: "", text: "All statuses" }),
      h("option", { value: "complete", text: "Complete" }),
      h("option", { value: "iteration_limit", text: "Draft, not accepted" }),
      h("option", { value: "running", text: "Running" }),
      h("option", { value: "blocked", text: "Blocked" }));
    const count = h("span", { class: "count-note", "aria-live": "polite" });
    const listBox = h("div", { "aria-busy": "true" }, skeletonRows());
    const page = h("div", { class: "page" },
      h("div", { class: "page-head" },
        h("div", null, h("h1", { text: "Runs" }), h("p", { class: "lede", text: "Every council run on this computer, newest first. Runs started with the ai-council command appear here too." })),
        h("a", { class: "btn btn-primary", href: "#/new" }, icon("plus"), "New run")),
      h("div", { class: "toolbar" },
        h("div", { class: "search" }, icon("search"), search),
        h("div", { class: "field" }, statusSel),
        count),
      listBox);
    setView("runs", page, "Runs");
    focusTop();
    let timer = null;
    const load = async () => {
      const params = {};
      if (search.value.trim()) params.query = search.value.trim();
      if (statusSel.value) params.status = statusSel.value;
      let list;
      try {
        list = await loadRuns(params);
      } catch (err) {
        listBox.replaceChildren(notice("bad", "Could not load runs.", err.message));
        return;
      }
      if (!params.query && !params.status) { runs = list; runsLoaded = true; renderRecent(); }
      listBox.setAttribute("aria-busy", "false");
      count.textContent = plural(list.length, "run");
      if (!list.length) {
        const filtered = params.query || params.status;
        listBox.replaceChildren(h("div", { class: "empty" },
          h("h2", { text: filtered ? "No runs match" : "No runs yet" }),
          h("p", { text: filtered ? "Try other words, or clear the status filter." : "Start a run here, or run ai-council in a terminal. Either way, the report appears in this list." }),
          filtered ? h("div", { class: "btn-row" }, h("button", { class: "btn", type: "button", onclick: () => { search.value = ""; statusSel.value = ""; load(); } }, "Clear filters"))
            : h("div", { class: "btn-row" }, h("a", { class: "btn btn-primary", href: "#/new" }, icon("plus"), "Start a council run"))));
        return;
      }
      listBox.replaceChildren(
        h("div", { class: "list-head", "aria-hidden": "true" }, h("span", { text: "Question" }), h("span", { text: "Status" }), h("span", { text: "Started" }), h("span", { text: "Council" }), h("span")),
        h("ul", { class: "run-rows" }, list.map(runRow)));
    };
    search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 200); });
    statusSel.addEventListener("change", load);
    load();
  }
  function skeletonRows() {
    return h("ul", { class: "run-rows", "aria-hidden": "true" }, [0, 1, 2].map(() => h("li", { class: "run-row" },
      h("a", { tabindex: "-1" }, h("span", { class: "stack-sm" }, h("span", { class: "sk h-md w-70" }), h("span", { class: "sk w-50" })),
        h("span", { class: "sk w-60" }), h("span", { class: "sk w-50" }), h("span", { class: "sk w-40" }), h("span")))));
  }
  function runRow(run) {
    const live = run.live && run.live.active;
    const models = Object.values(run.models || {});
    const usage = run.usage || {};
    return h("li", { class: "run-row" },
      h("a", { href: runHref(run.folder) },
        h("span", null,
          h("span", { class: "title", text: firstLine(run.prompt || run.folder, 240) }),
          run.summary ? h("span", { class: "summary", text: firstLine(run.summary, 200) }) : null),
        h("span", { class: "col status" }, statusBadge(live ? "running" : run.status),
          usage.total_tokens ? h("small", { text: numberFmt(usage.total_tokens) + " tokens" }) : null),
        h("span", { class: "col when" }, h("span", { text: when(run.started_at) }), run.duration_ms ? h("small", { text: "took " + duration(run.duration_ms) }) : null),
        h("span", { class: "col council" }, vendorDots(models), h("small", { text: plural(new Set(models).size, "model") })),
        h("span", { class: "chev" }, icon("chevronRight"))));
  }

  // ================================================================ RUN DETAIL
  async function showRun(runId, quiet) {
    currentRunId = runId;
    if (!quiet) {
      setView("run", h("div", { class: "page", "aria-busy": "true" },
        h("div", { class: "run-head" }, h("span", { class: "sk w-20" }), h("span", { class: "sk h-lg w-70" }), h("span", { class: "sk w-50" })),
        h("div", { class: "run-layout" }, h("div", { class: "stack" }, h("span", { class: "sk block" }), h("span", { class: "sk block" })),
          h("div", { class: "stack" }, h("span", { class: "sk block" })))), "Run");
      currentRunId = runId;
      markRecent();
      focusTop();
    }
    let data;
    try {
      data = await api("/api/runs/" + encodeURIComponent(runId));
    } catch (err) {
      if (currentRunId !== runId) return;
      setView("run", h("div", { class: "page narrow" },
        crumbs(runId),
        notice("bad", "Could not open this run.", err.message),
        h("div", { class: "btn-row", "data-gap": "top" }, h("a", { class: "btn", href: "#/runs" }, icon("arrowLeft"), "Back to runs"))), "Run not found");
      currentRunId = runId;
      return;
    }
    if (currentRunId !== runId) return;
    const wasActive = main.dataset.active === "true";
    const openState = quiet ? captureOpen() : null;
    const y = window.scrollY;
    setView("run", renderRun(data), firstLine((data.report && data.report.task) || runId, 60));
    currentRunId = runId;
    markRecent();
    if (openState) restoreOpen(openState);
    if (quiet) window.scrollTo(0, y);
    const active = Boolean(data.live && data.live.active);
    main.dataset.active = String(active);
    if (active) pollTimer = setTimeout(() => showRun(runId, true), 1500);
    else if (wasActive && quiet) { delete detailCache[runId]; refreshRuns(); }
  }
  function captureOpen() {
    const st = {};
    main.querySelectorAll("details[data-section]").forEach((d) => { st[d.dataset.section] = d.open; });
    return st;
  }
  function restoreOpen(st) {
    main.querySelectorAll("details[data-section]").forEach((d) => { if (d.dataset.section in st) d.open = st[d.dataset.section]; });
  }
  function crumbs(id) {
    return h("nav", { class: "crumbs", "aria-label": "Breadcrumb" },
      h("a", { href: "#/runs" }, icon("arrowLeft", "ico-sm"), "Runs"), h("span", { "aria-hidden": "true", text: "/" }), h("span", { class: "mono", text: id }));
  }

  function renderRun(data) {
    const r = data.report;
    const live = data.live;
    const active = Boolean(live && live.active);
    const runPath = "/api/runs/" + encodeURIComponent(data.run_id);
    const listed = runs.find((x) => x.folder === data.run_id) || {};
    const usage = Object.assign({}, listed.usage || {}, (r && r.usage) || {});
    const status = active ? "running" : (live && live.error ? "error" : data.status);
    const task = (r && r.task) || listed.prompt || data.run_id;

    const actions = h("div", { class: "btn-row" });
    const actionErr = h("div", { class: "slot", role: "alert" });
    if (!active && ["running", "prepared", "blocked"].includes(data.status)) {
      const resume = h("button", { type: "button", class: "btn btn-primary btn-sm" }, icon("play"), data.status === "prepared" ? "Start run" : "Resume run");
      resume.addEventListener("click", async () => {
        resume.disabled = true;
        actionErr.replaceChildren();
        try {
          await post(runPath + "/resume", {});
          toast(data.status === "prepared" ? "Run started" : "Run resumed", "play");
          showRun(data.run_id, true);
          refreshRuns();
        } catch (err) {
          resume.disabled = false;
          actionErr.replaceChildren(notice("bad", "Could not resume this run.", err.message));
        }
      });
      actions.append(resume);
    }
    if (r && !active) {
      [["report.md", "Markdown"], ["report.json", "JSON"], ["report.sarif", "SARIF"]].forEach(([file, label]) => {
        actions.append(h("a", { class: "btn btn-sm", href: runPath + "/" + file, target: "_blank", rel: "noopener", title: "Open " + label + " report in a new tab" }, icon("download"), label));
      });
    }

    const factsList = [];
    const started = (r && r.started_at) || listed.started_at;
    if (started) factsList.push(["Started", dateTime(started)]);
    if (active) factsList.push(["Running for", duration(live.elapsed_ms)]);
    else if (listed.duration_ms) factsList.push(["Took", duration(listed.duration_ms)]);
    if (r && r.reasoning && r.reasoning.level) factsList.push(["Reasoning", capitalize(r.reasoning.level)]);
    if (usage.calls_total) factsList.push(["Model calls", String(usage.calls_total)]);
    if (usage.total_tokens) factsList.push(["Tokens", numberFmt(usage.total_tokens)]);
    if (usage.estimated_cost_usd) factsList.push(["Estimated cost", money(usage.estimated_cost_usd)]);

    const longTask = task.length > 220;
    const head = h("header", { class: "run-head" },
      crumbs(data.run_id),
      h("div", { class: "top" }, statusBadge(status, true), h("span", { class: "spacer" }), actions),
      h("h1", { text: longTask ? firstLine(task, 200) : task }),
      longTask ? h("details", { class: "hint" }, h("summary", { text: "Show the full question" }), h("p", { class: "prose-pre", text: task })) : null,
      factsList.length ? h("dl", { class: "facts-row" }, factsList.map(([k, v]) => h("div", null, h("dt", { text: k }), h("dd", { text: v })))) : null,
      actionErr);

    const body = h("div", { class: "run-main" });
    if (active) body.append(progressCard(live, data.operations || {}));
    if (live && live.error) body.append(notice("bad", "The run stopped with an error.", live.error));
    if (r && r.blocked_reason) {
      body.append(notice("bad", "Blocked: some model calls did not finish.", [h("span", { text: r.blocked_reason }),
        h("span", null, "Resume retries calls that were refused. For calls with an unknown outcome, run ", h("code", { text: "ai-council recover --run-dir <run folder>" }), " first.")]));
    }
    if (!r) {
      if (!active) {
        body.append(h("div", { class: "empty" },
          h("h2", { text: data.status === "prepared" ? "Snapshot prepared" : "No report yet" }),
          h("p", { text: data.status === "prepared"
            ? "The context snapshot is saved and no model has been called. Start the run when you are ready."
            : "This run has not written its results yet." })));
      }
      return h("div", { class: "page" }, head, body);
    }

    const builders = { answer: answerSection, recommendations: recommendationsSection, disagreements: disagreementsSection,
      advocate: advocateSection, followups: followUpSection, usage: usageSection };
    prefs.sectionOrder.forEach((id) => {
      const built = builders[id](r, data, active);
      if (!built) return;
      if (active && (built.count === 0 || built.empty)) return;  // Don't show "nothing found" mid-run.
      const label = SECTIONS.find((x) => x.id === id).label;
      body.append(h("details", { class: "rsec" + (id === "answer" ? " answer" : ""), "data-section": id, open: prefs.sectionOpen[id] !== false },
        h("summary", null, h("h2", { text: label }), built.count !== undefined ? h("span", { class: "cnt", text: String(built.count) }) : null, icon("chevronDown", "chev")),
        h("div", { class: "rsec-body" }, built.content)));
    });

    return h("div", { class: "page" }, head, h("div", { class: "run-layout" }, body, runAside(r, usage, listed)));
  }

  function progressCard(live, operations) {
    const ops = Object.entries(operations);
    const done = ops.filter(([, op]) => op && op.status === "done").length;
    return h("section", { class: "progress-card", role: "status" },
      h("div", { class: "top" }, h("span", { class: "dot live", "aria-hidden": "true" }),
        h("h2", { text: STAGES[live.stage] || capitalize(humanize(live.stage)) }),
        h("span", { class: "badge info" }, icon("clock"), duration(live.elapsed_ms))),
      h("div", { class: "bar", "aria-hidden": "true" }),
      h("p", { class: "hint", text: ops.length ? plural(done, "call") + " finished so far. This page updates by itself; you can leave it and the run continues in the background." : "Starting the first calls. This page updates by itself; you can leave it and the run continues in the background." }),
      ops.length ? h("ul", { class: "stagelist" }, ops.map(([name, op]) => {
        const st = (op && op.status) || "pending";
        const cls = st === "done" ? "done" : (st === "rejected" || st === "unknown") ? "bad" : "pending";
        return h("li", { class: cls, title: (op && op.model) || "" }, icon(cls === "done" ? "checkCircle" : cls === "bad" ? "xCircle" : "circle"),
          h("span", { text: callName(name) }));
      })) : null);
  }

  function callName(name) {
    const m = /^iteration-(\d+)-(.+)$/.exec(name);
    if (m) return "Round " + m[1] + ", " + seatLabel(m[2]);
    if (name === "brief") return "Preflight check";
    const f = /^follow-up-(\d+)$/.exec(name);
    if (f) return "Follow-up " + f[1];
    return seatLabel(name);
  }
  function runAside(r, usage, listed) {
    const cfg = r.configuration || {};
    const models = Object.assign({}, r.models || cfg.models || {});
    Object.entries(cfg.helpers || {}).forEach(([id, helper]) => { if (helper && helper.model) models[id] = helper.model; });
    const seats = seatsFromModels(models);
    const cards = [h("section", { class: "aside-card", "aria-labelledby": "aside-council" },
      h("h2", { id: "aside-council", text: "Council" }),
      hemicycle(seats, { labels: "none", title: "Seating chart for this run" }),
      h("ul", { class: "aside-seats" }, seats.map((seat) => h("li", { class: seat.cls },
        h("span", { class: "sw", "aria-hidden": "true" }), h("span", { class: "r", text: seat.label }), h("span", { class: "m", text: seat.model })))))];
    const cit = r.citations && r.citations.summary;
    if (cit && cit.total) {
      cards.push(h("section", { class: "aside-card", "aria-labelledby": "aside-evidence" },
        h("h2", { id: "aside-evidence", text: "Evidence check" }),
        citationMeter(cit, false),
        h("p", { class: "hint", text: "Each quote was compared with the snapshot" + (r.snapshot_sha256 ? " (sha256 " + r.snapshot_sha256.slice(0, 12) + ")" : "") + "." })));
    }
    const stats = [];
    if (usage.calls_total) stats.push(["Model calls", usage.calls_done + " of " + usage.calls_total]);
    if (usage.input_tokens) stats.push(["Input tokens", numberFmt(usage.input_tokens)]);
    if (usage.output_tokens) stats.push(["Output tokens", numberFmt(usage.output_tokens)]);
    if (usage.total_duration_ms || listed.duration_ms) stats.push(["Time", duration(usage.total_duration_ms || listed.duration_ms)]);
    stats.push(["Estimated cost", usage.cost_availability === "subscription" ? "Billed to your sign-in" : usage.estimated_cost_usd ? money(usage.estimated_cost_usd) : "Not priced"]);
    if (usage.subscription_calls && usage.cost_availability !== "subscription") stats.push(["Sign-in calls", usage.subscription_calls + " not priced"]);
    cards.push(h("section", { class: "aside-card", "aria-labelledby": "aside-usage" },
      h("h2", { id: "aside-usage", text: "Usage" }),
      h("dl", { class: "stat-list" }, stats.map(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]))));
    return h("aside", { class: "run-aside", "aria-label": "Run details" }, cards);
  }

  function paragraphs(text) { return String(text || "").split(/\n{2,}/).filter(Boolean).map((t) => h("p", { text: t })); }

  function answerSection(r, data, active) {
    const parts = [];
    if (r.status === "iteration_limit" && !active) {
      const cit = r.citations && r.citations.summary;
      const errors = (r.verification && r.verification.errors) || [];
      let detail = "The council used all its rounds before every check passed.";
      if (cit && cit.total && cit.exact < cit.total) detail += " " + (cit.total - cit.exact) + " of " + cit.total + " citations were not exact.";
      if (errors.length) detail += " " + plural(errors.length, "host check") + " did not pass; see the Markdown report for the list.";
      parts.push(h("div", { class: "draft-note" }, icon("alert"), h("span", null, h("strong", { text: "Draft, not accepted. " }), detail + " Ask a follow-up to close the open points.")));
    }
    const ex = r.explainer || {};
    if (ex.plain_answer) {
      parts.push(h("div", { class: "verdict-block" },
        h("h3", { class: "block-label" }, icon("message", "ico-sm"), "In plain language"),
        h("div", { class: "plain" }, paragraphs(ex.plain_answer)),
        (ex.example || ex.next_step) ? h("dl", { class: "kv-list answer-kv" },
          ex.example ? [h("dt", { text: "Example" }), h("dd", { text: ex.example })] : null,
          ex.next_step ? [h("dt", { text: "Next step" }), h("dd", { text: ex.next_step })] : null) : null));
    }
    const c = r.consensus || {};
    if (c.summary || c.answer) {
      parts.push(h("div", { class: "verdict-block" },
        h("h3", { class: "block-label" }, icon("users", "ico-sm"), "The council's answer"),
        c.summary ? h("p", { class: "summary-strong", text: c.summary }) : null,
        h("div", { class: "prose" }, paragraphs(c.answer))));
    }
    if (c.unresolved && c.unresolved.length) {
      parts.push(h("div", { class: "verdict-block" }, h("h3", { class: "block-label" }, icon("info", "ico-sm"), "Still open"),
        h("ul", { class: "plain-list" }, c.unresolved.map((u) => h("li", { text: u })))));
    }
    if (!parts.length) return { empty: true, content: h("p", { class: "hint", text: "No answer was recorded." }) };
    return { content: parts };
  }

  function verification(status) {
    if (status === "exact") return h("span", { class: "vstat exact" }, icon("badgeCheck"), "Exact");
    if (["missing", "stale", "invalid"].includes(status)) return h("span", { class: "vstat bad" }, icon("xCircle"), capitalize(status));
    return h("span", { class: "vstat approximate" }, icon("circle"), capitalize(humanize(status || "unchecked")));
  }
  function recommendationsSection(r) {
    const items = r.findings || [];
    if (!items.length) return { count: 0, content: h("p", { class: "hint", text: "No recommendations were recorded." }) };
    return {
      count: items.length,
      content: items.map((f) => {
        const [sLabel, sTone] = FINDING_STATUS[f.status] || [capitalize(humanize(f.status)), ""];
        const sev = f.severity && f.severity !== "unspecified" ? f.severity : null;
        const lists = [];
        if (f.risks && f.risks.length) lists.push(h("dt", { text: "Risks" }), h("dd", null, h("ul", null, f.risks.map((x) => h("li", { text: x })))));
        if (f.validation && f.validation.length) lists.push(h("dt", { text: "Validate by" }), h("dd", null, h("ul", null, f.validation.map((x) => h("li", { text: x })))));
        const evidence = (f.evidence || []).map((ev) => h("div", { class: "cite" },
          h("div", { class: "cite-head" },
            h("span", { text: ev.path + (ev.start_line ? ":" + ev.start_line + (ev.end_line && ev.end_line !== ev.start_line ? "-" + ev.end_line : "") : "") }),
            ev.verification_status ? verification(ev.verification_status) : null),
          ev.quote ? h("pre", { text: ev.quote }) : null));
        return h("article", { class: "item" },
          h("div", { class: "item-head" }, h("h3", { text: f.title || f.finding_id }),
            sev ? h("span", { class: "sev " + sev }, h("i", { "aria-hidden": "true" }), sev) : null),
          h("div", { class: "item-meta" },
            h("span", { class: "badge " + sTone, text: sLabel }),
            f.decision && DECISIONS[f.decision] ? h("span", { text: DECISIONS[f.decision] }) : null,
            f.role ? h("span", { text: "From " + seatLabel(f.role) }) : null,
            f.confidence && f.confidence !== "unspecified" ? h("span", { text: capitalize(f.confidence) + " confidence" }) : null,
            f.category ? h("span", { text: capitalize(humanize(f.category)) }) : null,
            h("span", { class: "mono", text: f.finding_id })),
          f.rationale ? h("p", { class: "body", text: f.rationale }) : null,
          lists.length ? h("dl", { class: "kv-list" }, lists) : null,
          evidence.length ? h("div", { class: "evidence" }, evidence) : null);
      }),
    };
  }

  function disagreementsSection(r) {
    const items = r.disagreements || [];
    if (!items.length) return { count: 0, content: h("p", { class: "hint", text: "The specialists did not record any disagreement." }) };
    return {
      count: items.length,
      content: items.map((d) => h("article", { class: "item" }, h("div", { class: "item-head" }, h("h3", { text: d.topic })),
        h("dl", { class: "kv-list" },
          d.positions ? [h("dt", { text: "Positions" }), h("dd", { text: d.positions })] : null,
          d.chosen ? [h("dt", { text: "Chosen" }), h("dd", { text: d.chosen })] : null,
          d.settle ? [h("dt", { text: "How to settle" }), h("dd", { text: d.settle })] : null))),
    };
  }

  function advocateSection(r) {
    const adv = r.advocate || {};
    const items = adv.objections || [];
    const errors = adv.errors || [];
    if (!items.length && !errors.length) {
      const used = r.configuration && r.configuration.helpers && r.configuration.helpers.advocate;
      return { count: 0, content: h("p", { class: "hint", text: used ? "The Devil's Advocate raised no objections." : "The Devil's Advocate was not part of this run." }) };
    }
    const verdictTone = { accepted: "ok", rejected: "bad", partially_accepted: "caution" };
    return {
      count: items.length,
      content: [].concat(items.map((o) => h("article", { class: "item objection" },
        h("div", { class: "item-meta" }, h("span", { class: "badge " + (verdictTone[o.verdict] || ""), text: o.verdict ? "Council " + humanize(o.verdict) : "Not answered" })),
        h("blockquote", { text: o.objection }),
        o.if_right ? h("dl", { class: "kv-list" }, h("dt", { text: "If right" }), h("dd", { text: o.if_right })) : null,
        o.response ? h("div", { class: "response" }, icon("users", "ico-sm"), h("div", null, h("strong", { text: "Council response. " }), o.response)) : null)),
      errors.map((e) => h("p", { class: "hint", text: "The Devil's Advocate's reply could not be used: " + e }))),
    };
  }

  function followUpSection(r, data, active) {
    const items = r.follow_ups || [];
    const content = items.map((f) => h("article", { class: "item" },
      h("div", { class: "item-head" }, h("h3", { text: f.question })),
      f.error ? notice("bad", "No answer.", f.error) : h("div", { class: "prose" }, paragraphs(f.answer)),
      f.needs_new_run ? h("p", { class: "hint", text: "The coordinator suggests a new run for this question." }) : null));
    if (r.status === "complete" || r.status === "iteration_limit") {
      const err = h("div", { class: "slot", role: "alert" });
      const input = h("textarea", { class: "textarea", id: "follow-up-q", rows: "3", placeholder: "Ask the coordinator about this answer" });
      const btn = h("button", { type: "submit", class: "btn btn-primary", disabled: active }, icon("message"), "Ask the coordinator");
      const form = h("form", { class: "followup-form" },
        h("label", { class: "label", for: "follow-up-q", text: "Ask a follow-up" }), input,
        h("div", { class: "row" }, btn, h("span", { class: "hint", text: "Answered from this run's saved context with one coordinator call." })), err);
      form.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        err.replaceChildren();
        if (!input.value.trim()) { input.focus(); return; }
        btn.disabled = true;
        try {
          await post("/api/runs/" + encodeURIComponent(data.run_id) + "/follow-up", { question: input.value.trim() });
          toast("Question sent to the coordinator", "message");
          showRun(data.run_id, true);
        } catch (e) {
          btn.disabled = false;
          err.replaceChildren(notice("bad", "The question was not sent.", e.message));
        }
      });
      input.addEventListener("keydown", (evt) => { if (evt.key === "Enter" && (evt.metaKey || evt.ctrlKey)) { evt.preventDefault(); form.requestSubmit(); } });
      content.push(form);
    } else if (!items.length) {
      content.push(h("p", { class: "hint", text: "Follow-up questions are available once the run finishes." }));
    }
    return { count: items.length, content: content };
  }

  function usageSection(r, data, active) {
    if (active) return { empty: true, content: [] };
    const cfg = r.configuration || {};
    const seats = Object.entries(r.models || cfg.models || {});
    Object.entries(cfg.helpers || {}).forEach(([id, helper]) => { if (helper && helper.model) seats.push([id, helper.model]); });
    const u = r.usage || {};
    const ops = u.operations || [];
    const content = [h("div", { class: "table-wrap" }, h("table", { class: "table" },
      h("caption", { class: "visually-hidden", text: "Model per seat" }),
      h("thead", null, h("tr", null, h("th", { text: "Seat" }), h("th", { text: "Model" }), h("th", { text: "Vendor" }))),
      h("tbody", null, seats.map(([id, model]) => { const v = vendorOf(model); return h("tr", null, h("td", { text: seatLabel(id) }), h("td", { class: "mono", text: model }), h("td", null, h("span", { class: "vendor-chip " + v.cls, text: v.label + v.via }))); }))))];
    if (ops.length) {
      content.push(h("div", { class: "table-wrap" }, h("table", { class: "table" },
        h("caption", { class: "visually-hidden", text: "Model calls" }),
        h("thead", null, h("tr", null, h("th", { text: "Call" }), h("th", { text: "Model" }), h("th", { text: "Status" }),
          h("th", { class: "num", text: "Tokens" }), h("th", { class: "num", text: "Time" }))),
        h("tbody", null, ops.map((op) => h("tr", null, h("td", { class: "mono", text: op.name }), h("td", { class: "mono", text: op.model }),
          h("td", null, h("span", { class: "badge " + (op.status === "done" ? "ok" : op.status === "rejected" || op.status === "unknown" ? "bad" : ""), text: capitalize(humanize(op.status)) })),
          h("td", { class: "num", text: numberFmt(op.total_tokens) }), h("td", { class: "num", text: duration(op.duration_ms) })))))));
    }
    const signInCalls = ops.filter((op) => op.cost_status === "subscription").length;
    content.push(h("p", { class: "hint", text: (u.estimated_cost_usd !== undefined && u.estimated_cost_usd !== null
      ? "Estimated cost " + money(u.estimated_cost_usd) + (u.pricing_source ? " (" + u.pricing_source + ")." : ".")
      : signInCalls && signInCalls === ops.length ? "Every call ran on a sign-in and is billed to that account, so no cost estimate is shown."
      : "No price is known for these models, so no cost estimate is shown.")
      + (signInCalls && signInCalls < ops.length ? " " + plural(signInCalls, "call") + " ran on a sign-in and " + (signInCalls === 1 ? "is" : "are") + " billed to that account, not included here." : "") }));
    return { content: content };
  }

  // ================================================================ NEW RUN
  const LEVEL_TEXT = {
    auto: "Intake picks the depth",
    low: "Quick comparison, no debate",
    medium: "Blind critique and Devil's Advocate",
    high: "For high-stakes decisions",
  };
  function seatInputs() { return Array.from(document.querySelectorAll("[data-seat]")); }
  function collectModels() {
    const models = {};
    seatInputs().forEach((input) => { const v = input.value.trim(); if (v && !input.disabled) models[input.dataset.seat] = v; });
    return models;
  }
  function checkedValue(name) { const el = document.querySelector('input[name="' + name + '"]:checked'); return el ? el.value : ""; }
  function collectForm() {
    return {
      prompt: byId("prompt").value,
      preset: byId("preset").value || null,
      reasoning: checkedValue("reasoning"),
      transport: byId("transport").value,
      models: collectModels(),
      repo: byId("repo").value.trim() || null,
      context_files: byId("context-files").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean),
      skip_intake: byId("skip-intake").checked,
      prepare_only: byId("prepare-only").checked,
    };
  }

  function showNew() {
    const wantDemo = /\?demo\b/.test(location.hash);
    const levels = h("div", { class: "levels", role: "radiogroup", "aria-labelledby": "level-label" },
      meta.reasoning_levels.map((level) => {
        const rounds = meta.reasoning_rounds[level];
        return h("label", { class: "level" },
          h("input", { type: "radio", name: "reasoning", value: level, checked: level === (prefs.defaultReasoning || "medium") }),
          h("span", { class: "box" }, h("strong", { text: capitalize(level) + (rounds ? ", " + plural(rounds, "round") : "") }), h("span", { text: LEVEL_TEXT[level] || "" })));
      }));
    const presetSel = h("select", { class: "select", id: "preset" },
      h("option", { value: "", text: "General council" }),
      meta.presets.map((p) => h("option", { value: p.name, selected: p.name === prefs.defaultPreset, text: capitalize(humanize(p.name).replace(/-/g, " ")) + (p.builtin ? "" : " (yours)") })));

    const seatRows = meta.seats.map((seat) => {
      const inputId = "model-" + seat.id;
      return h("div", { class: "seat-row" + (seat.id === "all" ? " all" : ""), id: "row-" + seat.id },
        h("div", { class: "seat-name" },
          h("span", { class: "sw" + (seat.id === "all" ? " hollow" : ""), id: inputId + "-sw", "aria-hidden": "true" }),
          h("label", { for: inputId, text: seat.label }),
          h("span", { class: "d", id: inputId + "-desc", text: seat.description })),
        h("input", {
          id: inputId, class: "input mono", type: "text", "data-seat": seat.id, list: "model-suggestions", spellcheck: "false",
          autocomplete: "off", autocapitalize: "off", "aria-describedby": inputId + "-desc " + inputId + "-key",
          placeholder: seat.id === "all" ? "provider/model for every blank seat" : (seat.default_model || ""),
          value: wantDemo ? (meta.demo_council[seat.id] || "") : (prefs.councilModels[seat.id] || ""),
        }),
        h("div", { class: "seat-key", id: inputId + "-key" }, seat.id === "all" ? h("span", { class: "hint", text: "Fills blank seats" }) : h("span", { class: "sk w-60" })));
    });

    const prompt = h("textarea", { class: "textarea prompt", id: "prompt", required: true, rows: "5", placeholder: "Should we bound the worker queue or autoscale consumers? Or: review the attached handler for safety." });
    prompt.value = pendingPrompt;
    pendingPrompt = "";

    const form = h("form", { id: "new-run-form", class: "stack", novalidate: true },
      h("section", { class: "panel", "aria-labelledby": "q-h" },
        h("div", { class: "panel-head" }, h("div", null, h("h2", { id: "q-h", text: "Question" }), h("p", { class: "hint", text: "A decision, a proposition to test, or code to review. Plain language works best." }))),
        h("div", { class: "panel-body stack" },
          h("div", { class: "field" }, h("label", { class: "label", for: "prompt", text: "What should the council decide or review?" }), prompt),
          h("div", { class: "field" }, h("span", { class: "label", id: "level-label", text: "Depth" }), levels,
            h("span", { class: "hint", text: "More rounds mean more debate and more model calls." })),
          h("div", { class: "field" }, h("label", { class: "label", for: "preset", text: "Preset" }), presetSel, h("span", { class: "hint", id: "preset-desc" })))),
      h("section", { class: "panel", "aria-labelledby": "council-h" },
        h("div", { class: "panel-head" },
          h("div", null, h("h2", { id: "council-h", text: "Council" }),
            h("p", { class: "hint" }, "Pick a model for each seat, or leave a seat blank for its default. Any provider/model ID works. To run a seat in your Amp workspace, prefix it with ", h("code", { text: "amp/" }), ", for example ", h("code", { text: "amp/anthropic/claude-sonnet-4-6" }), ".")),
          h("div", { class: "btn-row" },
            h("button", { type: "button", class: "btn btn-sm", id: "use-demo" }, icon("users"), "Use the six-vendor demo"),
            h("button", { type: "button", class: "btn btn-sm btn-ghost", id: "clear-models" }, "Clear"))),
        h("div", { class: "seats", role: "group", "aria-label": "Model per seat" }, seatRows),
        h("details", { class: "disclosure" },
          h("summary", null, icon("file"), "Attach code or documents", h("span", { class: "hint", text: "optional" }), icon("chevronDown", "chev")),
          h("div", { class: "inner" },
            h("div", { class: "field" }, h("label", { class: "label", for: "repo", text: "Repository folder" }),
              h("input", { id: "repo", class: "input mono", type: "text", placeholder: "/path/to/repo", spellcheck: "false", autocomplete: "off" })),
            h("div", { class: "field" }, h("label", { class: "label", for: "context-files" }, "Files to include ", h("span", { class: "opt", text: "one path per line, relative to the folder" })),
              h("textarea", { id: "context-files", class: "textarea mono", rows: "3", placeholder: "src/app.py", spellcheck: "false" })),
            h("p", { class: "hint", text: "Only these files are snapshotted and sent. Symlinks and secret-named paths are refused." }))),
        h("details", { class: "disclosure" },
          h("summary", null, icon("sliders"), "Advanced", icon("chevronDown", "chev")),
          h("div", { class: "inner" },
            h("div", { class: "field" }, h("label", { class: "label", for: "transport", text: "Transport" }),
              h("select", { class: "select", id: "transport" }, h("option", { value: "api", text: "Provider APIs (your keys)" }), h("option", { value: "amp", text: "Amp workspace" }))),
            h("label", { class: "check" }, h("input", { id: "skip-intake", type: "checkbox", checked: Boolean(prefs.defaultSkipIntake) }),
              h("span", { class: "t" }, h("strong", { text: "Skip intake questions" }), h("span", { class: "hint", text: "In the web UI the intake's questions are answered with stated assumptions." }))),
            h("label", { class: "check" }, h("input", { id: "prepare-only", type: "checkbox" }),
              h("span", { class: "t" }, h("strong", { text: "Prepare the snapshot only" }), h("span", { class: "hint", text: "No model calls. Start the run later from its page." })))))));

    const aside = h("aside", { class: "new-aside", "aria-label": "Run preview" },
      h("section", { class: "summary-card", "aria-labelledby": "sum-h" },
        h("h2", { id: "sum-h", text: "Before you start" }),
        h("div", { class: "hemi-wrap", id: "preview-chart" }, h("span", { class: "sk block" })),
        h("div", { id: "preview-notice", "aria-live": "polite" }, h("span", { class: "sk w-70" })),
        h("div", { id: "form-error", class: "slot", role: "alert" }),
        h("button", { type: "submit", form: "new-run-form", class: "btn btn-primary btn-lg", id: "submit-run" }, icon("play"), "Start council run"),
        h("p", { class: "kbd-hint" }, h("kbd", { text: navigator.platform.indexOf("Mac") >= 0 ? "⌘" : "Ctrl" }), " ", h("kbd", { text: "Enter" }), " starts the run")));

    const page = h("div", { class: "page" },
      h("div", { class: "page-head" }, h("div", null, h("h1", { text: "New council run" }),
        h("p", { class: "lede", text: "Describe the question, choose who sits on the council, and check the plan. Nothing is sent to a model until you start." }))),
      h("div", { class: "new-layout" }, form, aside));
    setView("new", page, "New run");
    focusTop();

    const describePreset = () => {
      const p = meta.presets.find((x) => x.name === presetSel.value);
      byId("preset-desc").textContent = p ? (p.description || "") : "Analyst, Critic and Practical specialists with a Coordinator.";
    };
    describePreset();
    presetSel.addEventListener("change", () => { describePreset(); schedulePreview(); });
    byId("skip-intake").addEventListener("change", () => { syncIntakeSeat(); schedulePreview(); });
    document.querySelectorAll('input[name="reasoning"]').forEach((el) => el.addEventListener("change", schedulePreview));
    byId("transport").addEventListener("change", schedulePreview);
    seatInputs().forEach((input) => input.addEventListener("input", () => { prefs.councilModels = collectModels(); savePrefs(); schedulePreview(); }));
    byId("prepare-only").addEventListener("change", () => {
      const btn = byId("submit-run");
      btn.replaceChildren(icon(byId("prepare-only").checked ? "file" : "play"), byId("prepare-only").checked ? "Prepare snapshot" : "Start council run");
    });
    byId("use-demo").addEventListener("click", () => {
      seatInputs().forEach((input) => { input.value = meta.demo_council[input.dataset.seat] || ""; });
      prefs.councilModels = collectModels(); savePrefs(); schedulePreview(0);
      toast("Six-vendor demo council loaded", "users");
    });
    byId("clear-models").addEventListener("click", () => {
      seatInputs().forEach((input) => { input.value = ""; });
      prefs.councilModels = {}; savePrefs(); schedulePreview(0);
    });
    form.addEventListener("submit", submitRun);
    page.addEventListener("keydown", (evt) => {
      if (evt.key === "Enter" && (evt.metaKey || evt.ctrlKey)) { evt.preventDefault(); form.requestSubmit(); }
    });
    if (wantDemo) { prefs.councilModels = collectModels(); savePrefs(); }
    syncIntakeSeat();
    schedulePreview(0);
    prompt.focus({ preventScroll: true });
  }
  function syncIntakeSeat() {
    const intake = byId("model-intake");
    if (!intake) return;
    const off = byId("skip-intake").checked;
    intake.disabled = off;
    byId("model-intake-desc").textContent = off ? "Off: intake questions are skipped" : "Asks clarifying questions first";
  }
  function schedulePreview(delay) {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(runPreview, delay === undefined ? 300 : delay);
  }
  function keyStatus(key) {
    if (!key) return null;
    if (key.status === "set") return h("span", { class: "badge ok" }, icon("check"), "Key set");
    if (key.status === "not_needed") return h("span", { class: "badge" }, "No key needed");
    if (key.status === "amp") return h("span", { class: "badge" }, "Through Amp");
    if (key.status === "backend_ready") return h("span", { class: "badge ok", title: "Runs on your " + key.label + " sign-in" }, icon("check"), key.label + " sign-in");
    if (key.status === "backend_missing") {
      return [h("span", { class: "badge bad", title: key.problem || "" }, icon("alert"), key.label + " not ready"),
        h("a", { href: "#/settings/sign-ins", title: key.problem || "", text: "Fix in Settings" })];
    }
    if (key.status === "unsupported") return h("span", { class: "badge caution" }, icon("alert"), "Unknown provider");
    const vars = key.env_vars || [];
    return [h("span", { class: "badge bad" }, icon("key"), "Key missing"),
      h("a", { href: "#/settings/keys", title: "Add " + (vars[0] || "a key") + " in Settings", text: "Add " + (vars[0] || "key") })];
  }
  async function runPreview() {
    const seq = ++previewSeq;
    const noticeBox = byId("preview-notice");
    if (!noticeBox) return;
    let data;
    try {
      data = await post("/api/preview", collectForm());
    } catch (err) {
      if (seq !== previewSeq || !byId("preview-notice")) return;
      noticeBox.replaceChildren(notice("bad", "This council can't start yet.", err.message));
      return;
    }
    if (seq !== previewSeq || !byId("preview-notice")) return;
    const bySeat = {};
    data.seats.forEach((x) => { bySeat[x.id] = x; });
    meta.seats.forEach((seat) => {
      if (seat.id === "all") return;
      const input = byId("model-" + seat.id);
      const cell = byId("model-" + seat.id + "-key");
      const sw = byId("model-" + seat.id + "-sw");
      const resolved = bySeat[seat.id];
      if (!input || !cell) return;
      if (!resolved) {
        input.placeholder = "Not used in this run";
        cell.replaceChildren(h("span", { class: "hint", text: "Off for this run" }));
        sw.setAttribute("class", "sw hollow");
        return;
      }
      input.placeholder = resolved.model;
      cell.replaceChildren(...[].concat(keyStatus(resolved.key)));
      sw.setAttribute("class", "sw " + vendorOf(resolved.model).cls);
    });
    const blocked = (x) => x.key.status === "missing" || x.key.status === "backend_missing";
    const seats = data.seats.map((x) => ({ id: x.id, label: x.label, model: x.model, cls: vendorOf(x.model).cls, state: blocked(x) ? "missing" : "ok" }));
    byId("preview-chart").replaceChildren(hemicycle(seats, { labels: "none", title: "Preview of this council: " + seats.map((x) => x.label + " " + x.model).join(", ") }));
    const missing = data.seats.filter((x) => x.key.status === "missing");
    const notReady = data.seats.filter((x) => x.key.status === "backend_missing");
    const signIns = new Set(data.seats.filter((x) => x.key.backend).map((x) => x.key.label));
    const vendors = new Set(data.seats.map((x) => vendorOf(x.model).label));
    const facts = h("dl", { class: "stat-list" },
      h("dt", { text: "Seats" }), h("dd", { text: String(data.seats.length) }),
      h("dt", { text: "Vendors" }), h("dd", { text: String(vendors.size) }),
      h("dt", { text: "Depth" }), h("dd", { text: capitalize(data.reasoning || "default") }),
      h("dt", { text: "Through" }), h("dd", { text: data.transport === "amp" ? "Amp workspace" : signIns.size ? ["Provider APIs"].concat(Array.from(signIns)).join(" + ") : "Provider APIs" }));
    const backendWarning = notReady.length ? h("div", { class: "stack-sm" },
      h("p", { class: "status-line bad" }, icon("alert"), notReady.length === 1 ? "1 seat's sign-in is not ready" : notReady.length + " seats' sign-ins are not ready"),
      h("p", { class: "hint", text: notReady.map((x) => x.label).join(", ") + " would fail. " + (notReady[0].key.problem || "") }),
      h("a", { class: "btn btn-sm", href: "#/settings/sign-ins" }, icon("plug"), "Check sign-ins")) : null;
    if (!missing.length && !notReady.length) {
      noticeBox.replaceChildren(h("div", { class: "stack-sm" }, h("p", { class: "status-line ok" }, icon("checkCircle"), "Every seat has what it needs"), facts));
      return;
    }
    if (!missing.length) { noticeBox.replaceChildren(h("div", { class: "stack-sm" }, backendWarning, facts)); return; }
    noticeBox.replaceChildren(h("div", { class: "stack-sm" }, backendWarning,
      h("p", { class: "status-line bad" }, icon("key"), missing.length === 1 ? "1 seat has no API key" : missing.length + " seats have no API key"),
      h("p", { class: "hint" }, missing.map((x) => x.label).join(", ") + " would fail. Add ",
        data.missing_keys.map((k, i) => [i ? ", " : "", h("code", { text: k })]),
        " in Settings, or pick other models.",
        missing.some((x) => x.id === "intake") ? " To run without the Intake, tick Skip intake questions under Advanced." : ""),
      h("a", { class: "btn btn-sm", href: "#/settings/keys" }, icon("key"), "Add keys in Settings"),
      facts));
  }
  async function submitRun(evt) {
    evt.preventDefault();
    const errBox = byId("form-error");
    errBox.replaceChildren();
    const prompt = byId("prompt");
    if (!prompt.value.trim()) {
      prompt.setAttribute("aria-invalid", "true");
      errBox.replaceChildren(notice("bad", "Describe the question first.", "The council needs a decision to make or something to review."));
      prompt.focus();
      return;
    }
    prompt.removeAttribute("aria-invalid");
    const btn = byId("submit-run");
    const label = Array.from(btn.childNodes);
    btn.disabled = true;
    btn.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "Starting");
    try {
      const created = await post("/api/runs", collectForm());
      await refreshRuns();
      toast(created.prepared_only ? "Snapshot prepared" : "Council run started", created.prepared_only ? "file" : "play");
      location.hash = runHref(created.run_id);
    } catch (err) {
      errBox.replaceChildren(notice("bad", "The run did not start.", err.message));
      btn.disabled = false;
      btn.replaceChildren(...label);
    }
  }

  // ================================================================ SETTINGS
  const SETTINGS_SECTIONS = [
    { id: "keys", label: "API keys", icon: "key" },
    { id: "sign-ins", label: "Sign-ins", icon: "plug" },
    { id: "appearance", label: "Appearance", icon: "sun" },
    { id: "defaults", label: "Run defaults", icon: "sliders" },
    { id: "storage", label: "Storage", icon: "folder" },
  ];
  function showSettings(section) {
    const subnav = h("nav", { class: "subnav", "aria-label": "Settings sections" },
      SETTINGS_SECTIONS.map((x) => h("a", { href: "#/settings/" + x.id, "data-sub": x.id, "aria-current": (section || "keys") === x.id ? "true" : null }, icon(x.icon), x.label)));
    const keysBox = h("ul", { class: "key-rows", "aria-busy": "true" }, [0, 1, 2, 3].map(() => h("li", { class: "key-row" }, h("span", { class: "stack-sm" }, h("span", { class: "sk h-md w-40" }), h("span", { class: "sk w-60" })))));
    const pathBox = h("div", { class: "path-box" }, icon("lock", "ico-sm"), h("span", { class: "sk w-80" }));

    const keys = h("section", { id: "keys", class: "panel", "aria-labelledby": "keys-h" },
      h("div", { class: "panel-head" },
        h("div", null, h("h2", { id: "keys-h", text: "API keys" }),
          h("p", { class: "hint", text: "Add a key for each provider you want on the council. Saved keys stay on this computer and are used by this UI and by the ai-council command." })),
        h("div", { class: "head-actions" },
          h("button", { type: "button", class: "btn btn-sm btn-ghost", onclick: () => loadKeys(keysBox, pathBox) }, icon("refresh"), "Check again"),
          h("button", { type: "button", class: "btn btn-sm btn-primary", id: "add-provider", onclick: (evt) => openProviderDialog(null, () => loadKeys(keysBox, pathBox), evt.currentTarget) }, icon("plus"), "Add provider"))),
      keysBox,
      h("div", { class: "panel-body precedence" },
        h("h3", { class: "label", text: "Which key is used" }),
        h("ol", null,
          h("li", null, "The provider's environment variable, such as ", h("code", { text: "GROQ_API_KEY" }), "."),
          h("li", null, h("code", { text: "AI_COUNCIL_API_KEY" }), " in the environment, for any built-in provider. Custom endpoints use only their own variable."),
          h("li", null, "A key saved here.")),
        h("p", { class: "hint", text: "Saved keys are written to this file, readable only by your user account. They are never shown again, sent to the browser, or written to logs and reports. Added providers are listed in providers.json in the same folder, which holds no keys." }),
        pathBox));

    const signInBox = h("ul", { class: "key-rows", "aria-busy": "true" }, h("li", { class: "key-row" }, h("span", { class: "stack-sm" }, h("span", { class: "sk h-md w-40" }), h("span", { class: "sk w-60" }))));
    const notOfferedBox = h("div", { class: "panel-body precedence" });
    const signIns = h("section", { id: "sign-ins", class: "panel", "aria-labelledby": "signin-h" },
      h("div", { class: "panel-head" },
        h("div", null, h("h2", { id: "signin-h", text: "Sign-ins" }),
          h("p", { class: "hint" }, "Run a seat on an account you are already signed in to instead of an API key. Set that seat's model with the backend's prefix, such as ", h("code", { text: "amp/anthropic/claude-sonnet-4-6" }), ". AI Council never reads or stores the sign-in: it asks the provider's own command-line tool whether you are signed in.")),
        h("div", { class: "head-actions" },
          h("button", { type: "button", class: "btn btn-sm btn-ghost", onclick: () => loadSignIns(signInBox, notOfferedBox, true) }, icon("refresh"), "Check again"))),
      signInBox, notOfferedBox);

    const themeSeg = segmented("theme", [["system", "System", "monitor"], ["light", "Light", "sun"], ["dark", "Dark", "moon"]], prefs.theme, (v) => { prefs.theme = v; savePrefs(); applyAppearance(); });
    const densitySeg = segmented("density", [["comfortable", "Comfortable"], ["compact", "Compact"]], prefs.density, (v) => { prefs.density = v; savePrefs(); applyAppearance(); });
    const orderList = h("ul", { class: "order-list" });
    const renderOrder = () => {
      orderList.replaceChildren(...prefs.sectionOrder.map((id, index) => {
        const label = SECTIONS.find((x) => x.id === id).label;
        const move = (delta) => {
          const order = prefs.sectionOrder.slice();
          const [item] = order.splice(index, 1);
          order.splice(index + delta, 0, item);
          prefs.sectionOrder = order; savePrefs(); renderOrder();
          const again = orderList.querySelector('[data-move="' + id + (delta < 0 ? '-up"]' : '-down"]'));
          if (again && !again.disabled) again.focus();
        };
        return h("li", null,
          h("span", { class: "idx", text: String(index + 1) }),
          h("span", { class: "nm", text: label }),
          h("label", { class: "switch" },
            h("input", { type: "checkbox", checked: prefs.sectionOpen[id] !== false, onchange: (e) => { prefs.sectionOpen[id] = e.target.checked; savePrefs(); } }),
            h("span", { class: "track", "aria-hidden": "true" }), "Expanded"),
          h("span", { class: "moves" },
            h("button", { type: "button", class: "icon-btn", "data-move": id + "-up", disabled: index === 0, "aria-label": "Move " + label + " up", onclick: () => move(-1) }, icon("arrowUp", "ico-sm")),
            h("button", { type: "button", class: "icon-btn", "data-move": id + "-down", disabled: index === prefs.sectionOrder.length - 1, "aria-label": "Move " + label + " down", onclick: () => move(1) }, icon("arrowDown", "ico-sm"))));
      }));
    };
    renderOrder();
    const appearance = h("section", { id: "appearance", class: "panel", "aria-labelledby": "app-h" },
      h("div", { class: "panel-head" }, h("div", null, h("h2", { id: "app-h", text: "Appearance" }), h("p", { class: "hint", text: "Saved in this browser only." }))),
      h("div", { class: "pref-row" }, h("div", { class: "t" }, h("strong", { id: "theme-label", text: "Theme" }), h("span", { text: "System follows your computer's light or dark setting." })), themeSeg),
      h("div", { class: "pref-row" }, h("div", { class: "t" }, h("strong", { id: "density-label", text: "Density" }), h("span", { text: "Compact fits more on screen." })), densitySeg),
      h("div", { class: "panel-head" },
        h("div", null, h("h2", { text: "Report layout" }), h("p", { class: "hint", text: "The order of sections in a run report, and which start expanded." })),
        h("button", { type: "button", class: "btn btn-sm btn-ghost", onclick: () => {
          prefs.sectionOrder = DEFAULT_PREFS.sectionOrder.slice();
          prefs.sectionOpen = Object.assign({}, DEFAULT_PREFS.sectionOpen);
          savePrefs(); renderOrder(); toast("Report layout reset", "refresh");
        } }, "Reset layout")),
      orderList);

    const levelSel = h("select", { class: "select", id: "default-level" }, meta.reasoning_levels.map((l) => h("option", { value: l, selected: l === prefs.defaultReasoning, text: capitalize(l) })));
    levelSel.addEventListener("change", () => { prefs.defaultReasoning = levelSel.value; savePrefs(); toast("Default depth saved"); });
    const presetSel = h("select", { class: "select", id: "default-preset" }, h("option", { value: "", text: "General council" }),
      meta.presets.map((p) => h("option", { value: p.name, selected: p.name === prefs.defaultPreset, text: capitalize(humanize(p.name).replace(/-/g, " ")) })));
    presetSel.addEventListener("change", () => { prefs.defaultPreset = presetSel.value; savePrefs(); toast("Default preset saved"); });
    const skip = h("input", { type: "checkbox", checked: Boolean(prefs.defaultSkipIntake) });
    skip.addEventListener("change", () => { prefs.defaultSkipIntake = skip.checked; savePrefs(); });
    const defaults = h("section", { id: "defaults", class: "panel", "aria-labelledby": "def-h" },
      h("div", { class: "panel-head" }, h("div", null, h("h2", { id: "def-h", text: "Run defaults" }), h("p", { class: "hint", text: "What a new run starts with. You can change each run before starting it." }))),
      h("div", { class: "pref-row" }, h("div", { class: "t" }, h("label", { for: "default-level" }, h("strong", { text: "Depth" })), h("span", { text: "Rounds of debate for new runs." })), levelSel),
      h("div", { class: "pref-row" }, h("div", { class: "t" }, h("label", { for: "default-preset" }, h("strong", { text: "Preset" })), h("span", { text: "The council composition new runs start from." })), presetSel),
      h("div", { class: "pref-row" }, h("div", { class: "t" }, h("strong", { text: "Skip intake questions" }), h("span", { text: "Start new runs without the clarifying Intake seat." })),
        h("label", { class: "switch" }, skip, h("span", { class: "track", "aria-hidden": "true" }), h("span", { class: "visually-hidden", text: "Skip intake questions" }))));

    const storage = h("section", { id: "storage", class: "panel", "aria-labelledby": "st-h" },
      h("div", { class: "panel-head" }, h("div", null, h("h2", { id: "st-h", text: "Storage" }), h("p", { class: "hint", text: "Where this UI reads and writes runs." }))),
      h("div", { class: "panel-body stack-sm" },
        h("div", { class: "path-box" }, icon("folder", "ico-sm"), h("span", { text: meta.runs_root })),
        h("p", { class: "hint" }, "Change it with ", h("code", { text: "ai-council ui --runs-root <folder>" }), ".")));

    const page = h("div", { class: "page" },
      h("div", { class: "page-head" }, h("div", null, h("h1", { text: "Settings" }), h("p", { class: "lede", text: "Provider keys, sign-ins, appearance and defaults for new runs." }))),
      h("div", { class: "settings-layout" }, subnav, h("div", { class: "settings-sections" }, keys, signIns, appearance, defaults, storage)));
    setView("settings", page, "Settings");
    loadKeys(keysBox, pathBox);
    loadSignIns(signInBox, notOfferedBox, false);
    const target = section && byId(section);
    if (target && section !== "keys") { target.scrollIntoView({ block: "start" }); main.focus({ preventScroll: true }); } else focusTop();
  }
  function segmented(name, options, current, onChange) {
    return h("div", { class: "seg", role: "radiogroup", "aria-labelledby": name + "-label" },
      options.map(([value, label, ic]) => h("label", null,
        h("input", { type: "radio", name: name, value: value, checked: current === value, onchange: () => onChange(value) }),
        h("span", null, ic ? icon(ic, "ico-sm") : null, label))));
  }

  const PROVIDER_INITIALS = { openai: "OA", anthropic: "An", google: "G", openrouter: "OR", groq: "Gq", deepseek: "DS", mistral: "Mi", together: "To", ollama: "Ol", xai: "xA", fireworks: "Fw", cerebras: "Cb", perplexity: "Px" };
  let lastCreds = null;
  async function loadKeys(box, pathBox, focusId) {
    let creds, providers;
    try {
      [creds, providers] = await Promise.all([api("/api/credentials"), api("/api/providers")]);
    } catch (err) {
      box.replaceChildren(h("li", { class: "key-row" }, notice("bad", "Could not check provider keys.", err.message)));
      return;
    }
    box.setAttribute("aria-busy", "false");
    pathBox.replaceChildren(icon("lock", "ico-sm"), h("span", { text: creds.path }));
    const statusById = {};
    providers.providers.forEach((p) => { statusById[p.id] = p; });
    lastCreds = creds;
    box.replaceChildren(...creds.providers.map((p) => keyRow(p, statusById[p.id] || {}, (next) => loadKeys(box, pathBox, next))));
    if (focusId) {
      const row = byId("key-" + focusId);
      if (row) { row.classList.add("flash"); row.scrollIntoView({ block: "nearest" }); const b = row.querySelector(".key-actions button"); if (b) b.focus(); }
    }
  }
  async function loadSignIns(box, notOfferedBox, refresh) {
    let data;
    try {
      data = await api("/api/backends" + (refresh ? "?refresh=1" : ""), { headers: { "X-CSRF-Token": csrf } });
    } catch (err) {
      box.setAttribute("aria-busy", "false");
      box.replaceChildren(h("li", { class: "key-row" }, notice("bad", "Could not check sign-ins.", err.message)));
      return;
    }
    box.setAttribute("aria-busy", "false");
    box.replaceChildren(...data.backends.map(signInRow));
    notOfferedBox.replaceChildren(
      h("h3", { class: "label", text: "Not offered" }),
      h("ul", { class: "not-offered" }, data.not_offered.map((x) => h("li", null,
        h("strong", { text: x.label }), " ", h("span", { text: x.reason }), " ",
        h("a", { href: x.doc_url, target: "_blank", rel: "noopener noreferrer", text: "Source" })))),
      h("p", { class: "hint", text: "Each sign-in is your own account. Follow that provider's terms, and expect its usage to count against your plan or credits." }));
    if (refresh) toast("Sign-ins checked", "refresh");
  }
  function signInRow(b) {
    let badge;
    if (b.ready) badge = h("span", { class: "badge ok" }, icon("check"), "Ready");
    else if (!b.installed) badge = h("span", { class: "badge caution" }, icon("alert"), "Not installed");
    else if (b.signed_in === false) badge = h("span", { class: "badge bad" }, icon("key"), "Not signed in");
    else badge = h("span", { class: "badge bad" }, icon("alert"), "Not ready");
    const step = (ok, label, fix) => h("li", { class: ok ? "ok" : "todo" }, icon(ok ? "check" : "x", "ico-sm"), h("span", { text: label }),
      !ok && fix ? h("code", { text: fix }) : null);
    const checks = h("ul", { class: "signin-steps" },
      step(b.installed, "Python SDK installed", b.install_command),
      step(b.cli_found, "Command-line tool on PATH", b.sign_in_command),
      step(Boolean(b.workspace), b.workspace ? "Workspace " + b.workspace : "Workspace selected", b.workspace_command),
      step(b.signed_in === true, b.signed_in === null ? "Sign-in could not be confirmed" : "Signed in", b.sign_in_command));
    return h("li", { class: "key-row", id: "signin-" + b.id },
      h("div", { class: "key-id" },
        h("span", { class: "logo", "aria-hidden": "true" }, b.label.slice(0, 2)),
        h("span", { class: "name" }, h("span", { text: b.label }), badge),
        h("span", { class: "meta" }, h("span", null, "Seats use ", h("span", { class: "mono", text: b.example_model })), h("span", { text: b.billing }))),
      h("div", { class: "key-result" }, checks));
  }
  function keyRow(p, st, reload) {
    const row = h("li", { class: "key-row", id: "key-" + p.id });
    const result = h("div", { class: "key-result slot", "aria-live": "polite" });
    let badge, detail;
    if (st.status === "not_needed" && !p.in_environment && !p.saved) {
      badge = h("span", { class: "badge" }, "No key needed");
      detail = [h("span", { text: "Runs against a local Ollama server" }), h("span", { class: "mono", text: "OLLAMA_HOST optional" })];
    } else if (p.in_environment) {
      badge = h("span", { class: "badge ok" }, icon("check"), "From environment");
      detail = [h("span", null, "Set by ", h("span", { class: "mono", text: p.in_environment })),
        p.saved ? h("span", { text: "A saved key exists but the environment variable takes precedence" }) : null];
    } else if (p.saved) {
      badge = h("span", { class: "badge ok" }, icon("lock"), "Saved in AI Council");
      detail = [h("span", { class: "mono", text: p.env_var }), p.saved_at ? h("span", { text: "Saved " + dateTime(p.saved_at) }) : null];
    } else {
      badge = h("span", { class: "badge bad" }, icon("key"), "Missing");
      detail = [h("span", { class: "mono", text: p.env_var || (p.env_vars || [])[0] || "" }), st.example_model ? h("span", null, "e.g. ", h("span", { class: "mono", text: st.example_model })) : null];
    }
    if (p.kind === "custom" && p.custom) {
      const cx = p.custom;
      detail = [h("span", { class: "mono", text: cx.base_url }), h("span", { text: cx.api_style === "anthropic" ? "Anthropic API" : "OpenAI API" })];
      if (p.in_environment) detail.push(h("span", null, "Key from ", h("span", { class: "mono", text: p.in_environment })));
      else if (p.saved) detail.push(h("span", { text: p.saved_at ? "Key saved " + dateTime(p.saved_at) : "Key saved" }));
      else detail.push(h("span", { class: "mono", text: cx.env_var }));
      if (st.status === "not_needed" && !p.in_environment && !p.saved) badge = h("span", { class: "badge" }, "Local, no key needed");
      detail.push(h("span", null, "Seats use ", h("span", { class: "mono", text: cx.example_model || cx.slug + "/<model>" })));
    }
    const kindTag = p.kind === "custom" ? h("span", { class: "tag" }, "Custom") : p.kind === "known" ? h("span", { class: "tag" }, "Added") : null;
    const actions = h("div", { class: "key-actions" });
    const hasKey = Boolean(p.in_environment || p.saved);
    if (p.testable && hasKey) {
      const test = h("button", { type: "button", class: "btn btn-sm", title: "Lists the provider's models to confirm the key. No tokens are used." }, icon("plug"), "Test");
      test.addEventListener("click", async () => {
        test.disabled = true;
        const original = Array.from(test.childNodes);
        test.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "Testing");
        try {
          const res = await post("/api/credentials/test", { provider: p.id });
          result.replaceChildren(notice(res.ok ? "ok" : "bad", res.ok ? p.label + " accepted the key." : p.label + ": " + res.message, res.ok ? "Checked with a free model-list request. No tokens were used." : null));
        } catch (err) {
          result.replaceChildren(notice("bad", "Could not test the key.", err.message));
        }
        test.disabled = false;
        test.replaceChildren(...original);
      });
      actions.append(test);
    }
    if (p.savable) {
      const open = h("button", { type: "button", class: "btn btn-sm" }, icon(hasKey ? "refresh" : "plus"), p.saved ? "Replace" : hasKey ? "Save a key" : "Add key");
      open.addEventListener("click", () => openKeyForm(row, p, reload, open));
      actions.append(open);
    }
    if (p.saved) {
      const remove = h("button", { type: "button", class: "btn btn-sm btn-danger" }, icon("trash"), "Remove");
      remove.addEventListener("click", () => {
        const confirmBtn = h("button", { type: "button", class: "btn btn-sm btn-danger" }, icon("trash"), "Remove key");
        const keep = h("button", { type: "button", class: "btn btn-sm btn-ghost" }, "Keep");
        const restore = () => { actions.replaceChildren(...original); remove.focus(); };
        const original = Array.from(actions.childNodes);
        actions.replaceChildren(h("span", { class: "hint", text: "Remove the saved key from this computer?" }), confirmBtn, keep);
        keep.addEventListener("click", restore);
        confirmBtn.addEventListener("click", async () => {
          confirmBtn.disabled = true;
          try {
            await post("/api/credentials/remove", { provider: p.id });
            toast(p.label + " key removed", "trash");
            reload();
          } catch (err) {
            restore();
            result.replaceChildren(notice("bad", "The key was not removed.", err.message));
          }
        });
        confirmBtn.focus();
      });
      actions.append(remove);
    }
    if (p.kind === "custom" || p.kind === "known") {
      const more = h("span", { class: "key-more" });
      if (p.kind === "custom") {
        more.append(h("button", { type: "button", class: "icon-btn", "aria-label": "Edit " + p.label, title: "Edit", onclick: (evt) => openProviderDialog(p, reload, evt.currentTarget) }, icon("pencil", "ico-sm")));
      }
      const drop = h("button", { type: "button", class: "icon-btn danger", "aria-label": "Remove provider " + p.label, title: "Remove provider" }, icon("x", "ico-sm"));
      drop.addEventListener("click", () => {
        const original = Array.from(actions.childNodes);
        const yes = h("button", { type: "button", class: "btn btn-sm btn-danger" }, icon("trash"), "Remove provider");
        const keep = h("button", { type: "button", class: "btn btn-sm btn-ghost" }, "Keep");
        const restore = () => { actions.replaceChildren(...original); drop.focus(); };
        actions.replaceChildren(h("span", { class: "hint", text: p.saved ? "Remove " + p.label + " and its saved key?" : "Remove " + p.label + " from this list?" }), yes, keep);
        keep.addEventListener("click", restore);
        yes.addEventListener("keydown", (evt) => { if (evt.key === "Escape") restore(); });
        yes.addEventListener("click", async () => {
          yes.disabled = true;
          try {
            await post("/api/providers/remove", { provider: p.id });
            toast(p.label + " removed", "trash");
            reload();
            setTimeout(() => { const add = byId("add-provider"); if (add) add.focus(); }, 60);
          } catch (err) {
            restore();
            result.replaceChildren(notice("bad", "The provider was not removed.", err.message));
          }
        });
        yes.focus();
      });
      more.append(drop);
      actions.append(more);
    }
    row.append(
      h("div", { class: "key-id" },
        h("span", { class: "logo" + (p.kind === "custom" ? " custom" : ""), "aria-hidden": "true" }, p.kind === "custom" ? icon("server") : (PROVIDER_INITIALS[p.id] || p.label.slice(0, 2))),
        h("span", { class: "name" }, h("span", { text: p.label }), kindTag, badge),
        h("span", { class: "meta" }, detail)),
      actions, result);
    return row;
  }

  // ---------------------------------------------------------------- add / edit provider dialog
  function openProviderDialog(editing, reload, opener) {
    const available = (lastCreds && lastCreds.available) || [];
    const isEdit = Boolean(editing);
    const c = isEdit ? editing.custom : null;
    let mode = isEdit || !available.length ? "custom" : "known";
    const err = h("div", { class: "slot", role: "alert" });
    const fieldErr = {};
    const field = (id, labelText, control, hintText, optional) => {
      fieldErr[id] = h("p", { class: "field-error", id: id + "-err" });
      control.setAttribute("aria-describedby", id + "-hint " + id + "-err");
      return h("div", { class: "field" },
        h("label", { class: "label", for: id }, labelText, optional ? h("span", { class: "opt", text: " optional" }) : null),
        control,
        hintText ? h("p", { class: "hint", id: id + "-hint", text: hintText }) : null,
        fieldErr[id]);
    };
    const setErr = (id, msg) => {
      const el = byId(id);
      if (el) el.setAttribute("aria-invalid", msg ? "true" : "false");
      fieldErr[id].textContent = msg || "";
    };

    // Known providers
    const knownList = h("div", { class: "pick-list", role: "radiogroup", "aria-label": "Known providers" },
      available.map((k, i) => h("label", { class: "pick" },
        h("input", { type: "radio", name: "known-provider", value: k.id, checked: i === 0 }),
        h("span", { class: "box" },
          h("span", { class: "logo", "aria-hidden": "true", text: PROVIDER_INITIALS[k.id] || k.label.slice(0, 2) }),
          h("span", { class: "txt" }, h("strong", { text: k.label }), h("span", { class: "mono", text: k.example_model }), h("span", { class: "mono dim", text: k.env_var }))))));
    const knownPane = h("div", { class: "stack" },
      available.length ? knownList : h("p", { class: "hint", text: "Every known provider is already in your list. Add a custom endpoint instead." }),
      h("p", { class: "hint", text: "These providers speak the OpenAI API. Use them in a seat as provider/model, for example xai/grok-4." }));

    // Custom endpoint
    const name = h("input", { id: "pv-name", class: "input", autocomplete: "off", maxlength: "60", placeholder: "My gateway", value: c ? c.label : "" });
    const slug = h("input", { id: "pv-slug", class: "input mono", autocomplete: "off", spellcheck: "false", autocapitalize: "off", maxlength: "32", placeholder: "mygw", value: c ? c.slug : "", readonly: isEdit });
    const url = h("input", { id: "pv-url", class: "input mono", type: "url", inputmode: "url", autocomplete: "off", spellcheck: "false", placeholder: "https://gateway.example.com/v1", value: c ? c.base_url : "" });
    const example = h("input", { id: "pv-example", class: "input mono", autocomplete: "off", spellcheck: "false", placeholder: "some-model", value: c && c.example_model ? c.example_model.slice(c.slug.length + 1) : "" });
    const key = h("input", { id: "pv-key", class: "input mono", type: "password", autocomplete: "off", spellcheck: "false", autocapitalize: "off", "data-1p-ignore": "true", "data-lpignore": "true", placeholder: "Paste the API key" });
    let style = c ? c.api_style : "openai";
    const styleSeg = h("div", { class: "seg", role: "radiogroup", "aria-labelledby": "pv-style-label" },
      [["openai", "OpenAI API"], ["anthropic", "Anthropic API"]].map(([v, l]) => h("label", null,
        h("input", { type: "radio", name: "pv-style", value: v, checked: style === v, onchange: () => { style = v; updatePreview(); } }), h("span", { text: l }))));
    let slugTouched = isEdit;
    const slugify = (v) => v.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^[^a-z]+/, "").replace(/-+$/, "").slice(0, 32);
    const preview = h("p", { class: "hint preview-line" });
    const updatePreview = () => {
      const sl = slug.value.trim() || "id";
      const ex = example.value.trim() || "model-name";
      const envName = sl.toUpperCase().replace(/-/g, "_") + "_API_KEY";
      preview.replaceChildren("Seats use ", h("code", { text: sl + "/" + ex }), ". Key variable ", h("code", { text: envName }), ".");
    };
    name.addEventListener("input", () => { if (!slugTouched) slug.value = slugify(name.value); updatePreview(); });
    slug.addEventListener("input", () => { slugTouched = true; updatePreview(); });
    example.addEventListener("input", updatePreview);
    updatePreview();
    const customPane = h("div", { class: "stack" },
      h("div", { class: "grid-2" },
        field("pv-name", "Name", name, null, false),
        field("pv-slug", "ID", slug, isEdit ? "The ID cannot change." : "Lowercase letters, digits and hyphens.", false)),
      field("pv-url", "Base URL", url, "The URL before /chat/completions (or /messages). https:// is required, except for localhost.", false),
      h("div", { class: "field" }, h("span", { class: "label", id: "pv-style-label", text: "Compatible with" }), styleSeg),
      field("pv-example", "Example model", example, "Shown as a suggestion when picking seat models.", true),
      isEdit ? null : field("pv-key", "API key", key, "Stored on this computer only and never shown again. Leave blank for a local server that needs no key.", true),
      preview);

    const keyKnown = h("input", { id: "pk-key", class: "input mono", type: "password", autocomplete: "off", spellcheck: "false", autocapitalize: "off", "data-1p-ignore": "true", "data-lpignore": "true", placeholder: "Paste the API key" });
    if (available.length) knownPane.append(field("pk-key", "API key", keyKnown, "You can also add it later, or set the environment variable instead.", true));

    const body = h("div", { class: "dialog-body" });
    const show = () => {
      body.replaceChildren(mode === "known" ? knownPane : customPane);
      submit.replaceChildren(icon(isEdit ? "check" : "plus"), isEdit ? "Save changes" : "Add provider");
      submit.disabled = mode === "known" && !available.length;
    };
    const tabs = isEdit ? null : h("div", { class: "seg dialog-tabs", role: "radiogroup", "aria-label": "Provider type" },
      [["known", "Known provider", "plug"], ["custom", "Custom endpoint", "server"]].map(([v, l, ic]) => h("label", null,
        h("input", { type: "radio", name: "pv-mode", value: v, checked: mode === v, onchange: () => { mode = v; err.replaceChildren(); show(); } }), h("span", null, icon(ic, "ico-sm"), l))));
    const submit = h("button", { type: "submit", class: "btn btn-primary" });
    const cancel = h("button", { type: "button", class: "btn btn-ghost" }, "Cancel");
    const closeX = h("button", { type: "button", class: "icon-btn", "aria-label": "Close" }, icon("x", "ico-sm"));
    const form = h("form", { class: "dialog-form", method: "dialog", autocomplete: "off", novalidate: true },
      h("header", { class: "dialog-head" },
        h("div", null, h("h2", { id: "pv-title", text: isEdit ? "Edit " + editing.label : "Add a provider" }),
          h("p", { class: "hint", text: isEdit ? "Change where requests for " + c.slug + "/ models are sent." : "Pick a known API, or connect any OpenAI- or Anthropic-compatible endpoint." })),
        closeX),
      tabs, body, err,
      h("footer", { class: "dialog-foot" }, cancel, submit));
    const dlg = h("dialog", { class: "dialog", "aria-labelledby": "pv-title" }, form);
    const wipe = () => { key.value = ""; keyKnown.value = ""; };
    const close = () => { wipe(); dlg.close(); };
    dlg.addEventListener("close", () => { wipe(); dlg.remove(); if (opener && opener.isConnected) opener.focus(); });
    dlg.addEventListener("click", (evt) => { if (evt.target === dlg) close(); });
    cancel.addEventListener("click", close);
    closeX.addEventListener("click", close);

    form.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      err.replaceChildren();
      let payload;
      if (mode === "known") {
        const picked = knownList.querySelector("input:checked");
        if (!picked) { err.replaceChildren(notice("bad", "Pick a provider.", null)); return; }
        payload = { kind: "known", id: picked.value, key: keyKnown.value.trim() || undefined };
        if (/\s/.test(keyKnown.value.trim())) { setErr("pk-key", "Keys do not contain spaces."); keyKnown.focus(); return; }
      } else {
        ["pv-name", "pv-slug", "pv-url", "pv-example", "pv-key"].forEach((id) => { if (fieldErr[id]) setErr(id, ""); });
        const problems = [];
        if (!/^[a-z]([a-z0-9-]{0,30}[a-z0-9])?$/.test(slug.value.trim())) problems.push(["pv-slug", "Use 1 to 32 lowercase letters, digits or hyphens, starting with a letter."]);
        let parsed = null;
        try { parsed = new URL(url.value.trim()); } catch (e) { parsed = null; }
        if (!parsed) problems.push(["pv-url", "Enter a full URL, such as https://gateway.example.com/v1."]);
        else if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname))) problems.push(["pv-url", "Use https://. Plain http:// is allowed only for localhost."]);
        else if (parsed.username || parsed.password) problems.push(["pv-url", "Do not put a user name or key in the URL."]);
        else if (parsed.search || parsed.hash) problems.push(["pv-url", "Remove the query string or fragment."]);
        if (/\s/.test(example.value.trim())) problems.push(["pv-example", "Model names have no spaces."]);
        if (!isEdit && /\s/.test(key.value.trim())) problems.push(["pv-key", "Keys do not contain spaces."]);
        if (problems.length) {
          problems.forEach(([id, msg]) => setErr(id, msg));
          byId(problems[0][0]).focus();
          return;
        }
        payload = { slug: slug.value.trim(), label: name.value.trim() || slug.value.trim(), base_url: url.value.trim(), api_style: style, example_model: example.value.trim() || null };
        if (!isEdit) { payload.kind = "custom"; payload.key = key.value.trim() || undefined; }
      }
      submit.disabled = true;
      try {
        const res = await post(isEdit ? "/api/providers/update" : "/api/providers/add", payload);
        const label = isEdit ? editing.label : ((res.providers || []).find((x) => x.id === res.added) || {}).label || "Provider";
        close();
        toast(isEdit ? label + " updated" : label + " added", "check");
        reload(isEdit ? editing.id : res.added);
        refreshModelSuggestions();
      } catch (e) {
        submit.disabled = false;
        err.replaceChildren(notice("bad", isEdit ? "The changes were not saved." : "The provider was not added.", e.message));
      }
    });

    show();
    document.body.append(dlg);
    dlg.showModal();
    const first = mode === "known" ? knownList.querySelector("input:checked") : (isEdit ? url : name);
    if (first) first.focus();
  }
  async function refreshModelSuggestions() {
    try {
      const fresh = await api("/api/meta");
      const list = byId("model-suggestions");
      if (list && fresh.model_suggestions) list.replaceChildren(...fresh.model_suggestions.map((m) => h("option", { value: m })));
      if (meta) meta.model_suggestions = fresh.model_suggestions;
    } catch (e) { /* suggestions are a convenience */ }
  }
  function openKeyForm(row, p, reload, opener) {
    const existing = row.querySelector(".key-form");
    if (existing) { existing.querySelector("input").focus(); return; }
    const inputId = "key-input-" + p.id;
    const input = h("input", { id: inputId, class: "input mono", type: "password", autocomplete: "off", spellcheck: "false", autocapitalize: "off", "data-1p-ignore": "true", "data-lpignore": "true", placeholder: "Paste the " + p.label + " API key" });
    const err = h("div", { class: "slot", role: "alert" });
    const save = h("button", { type: "submit", class: "btn btn-primary" }, icon("lock"), "Save key");
    const close = () => { input.value = ""; form.remove(); opener.focus(); };
    const form = h("form", { class: "key-form", autocomplete: "off" },
      h("label", { class: "label", for: inputId }, p.saved ? "New key for " : "Key for ", p.label, " ", h("span", { class: "opt mono", text: p.env_var })),
      h("div", { class: "row" }, input, save, h("button", { type: "button", class: "btn btn-ghost", onclick: close }, "Cancel")),
      h("p", { class: "hint", text: p.in_environment ? "The environment variable " + p.in_environment + " is set, so it stays in use until you unset it." : "Stored on this computer only. It is never shown again." }),
      err);
    form.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      err.replaceChildren();
      const value = input.value.trim();
      if (!value) { input.setAttribute("aria-invalid", "true"); err.replaceChildren(notice("bad", "Paste a key first.", null)); input.focus(); return; }
      save.disabled = true;
      try {
        await post("/api/credentials", { provider: p.id, key: value });
        input.value = "";
        toast(p.label + " key saved", "lock");
        reload();
      } catch (e) {
        save.disabled = false;
        err.replaceChildren(notice("bad", "The key was not saved.", e.message));
      }
    });
    input.addEventListener("keydown", (evt) => { if (evt.key === "Escape") close(); });
    row.append(form);
    input.focus();
  }

  // ================================================================ boot
  document.addEventListener("DOMContentLoaded", async () => {
    csrf = document.body.dataset.csrf || "";
    main = byId("main");
    hydrateIcons(document);
    document.addEventListener("keydown", (evt) => {
      const t = evt.target;
      const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
      if (evt.key === "/" && !typing && !evt.metaKey && !evt.ctrlKey) {
        evt.preventDefault();
        if (document.body.dataset.view !== "runs") location.hash = "#/runs";
        setTimeout(() => { const el = byId("run-search"); if (el) el.focus(); }, 0);
      }
    });
    try {
      meta = await api("/api/meta");
    } catch (err) {
      main.replaceChildren(h("div", { class: "page narrow" }, notice("bad", "The UI could not load.", err.message)));
      return;
    }
    byId("model-suggestions").replaceChildren(...meta.model_suggestions.map((m) => h("option", { value: m })));
    renderRecent();
    refreshRuns();
    window.addEventListener("hashchange", route);
    route();
  });
})();
