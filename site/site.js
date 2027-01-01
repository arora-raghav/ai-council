/* AI Council project site (GitHub Pages).
   A read-only, static variant of the local web UI (src/ai_council/web/app.js): the same DOM helpers, icons,
   hemicycle and report sections, reading pre-built JSON from data/ instead of the local API.
   No HTML strings, no inline styles, no third-party requests. */
(function () {
  "use strict";

  const REPO = "https://github.com/arora-raghav/ai-council";
  const PYPI = "https://pypi.org/project/ai-council-cli/";
  const FEATURED = "refunds";

  // ================================================================ appearance (the only preference)
  const THEME_KEY = "ai-council.site.theme";
  const THEMES = ["system", "light", "dark"];
  let theme = "system";
  try { theme = THEMES.includes(window.localStorage.getItem(THEME_KEY)) ? window.localStorage.getItem(THEME_KEY) : "system"; } catch (e) { theme = "system"; }
  const systemDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function applyAppearance() {
    const dark = theme === "dark" || (theme === "system" && systemDark && systemDark.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    document.documentElement.dataset.density = "comfortable";
  }
  applyAppearance();  // Runs in <head>, before first paint.
  if (systemDark && systemDark.addEventListener) systemDark.addEventListener("change", applyAppearance);

  // ================================================================ state
  let meta = null;
  let runs = [];
  let currentRunId = null;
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
  const HOSTS = { openrouter: "OpenRouter", groq: "Groq", together: "Together AI", ollama: "Ollama", amp: "Amp" };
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
  function vendorDots(models) {
    const seen = new Map();
    models.forEach((m) => { const v = vendorOf(m); if (!seen.has(v.id)) seen.set(v.id, v); });
    return h("span", { class: "vendor-dots", title: Array.from(seen.values()).map((v) => v.label).join(", "), "aria-hidden": "true" },
      Array.from(seen.values()).map((v) => h("i", { class: v.cls })));
  }

  function paragraphs(text) { return String(text || "").split(/\n{2,}/).filter(Boolean).map((t) => h("p", { text: t })); }

  function answerSection(r, data, active) {
    const parts = [];
    if (r.status === "iteration_limit" && !active) {
      const cit = r.citations && r.citations.summary;
      const errors = (r.verification && r.verification.errors) || [];
      let detail = "The council used all its rounds before every check passed.";
      if (cit && cit.total && cit.exact < cit.total) detail += " " + (cit.total - cit.exact) + " of " + cit.total + " citations were not exact.";
      if (errors.length) detail += " " + plural(errors.length, "host check") + " did not pass.";
      parts.push(h("div", { class: "draft-note" }, icon("alert"), h("span", null, h("strong", { text: "Draft, not accepted. " }), detail)));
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

  // ================================================================ data: static JSON next to this page
  async function getJSON(path) {
    let resp;
    try {
      resp = await fetch(path, { credentials: "same-origin" });
    } catch (e) {
      throw new Error("The demo data could not be loaded. Check your connection and reload the page.");
    }
    if (!resp.ok) throw new Error(resp.status === 404 ? "This demo report does not exist." : "The demo data could not be loaded (HTTP " + resp.status + ").");
    return resp.json();
  }
  async function getDetail(id) {
    if (!detailCache[id]) detailCache[id] = await getJSON("data/runs/" + encodeURIComponent(id) + ".json");
    return detailCache[id];
  }
  function findRun(id) { return runs.find((x) => x.folder === id); }

  // ================================================================ shell + routing
  function parts() {
    return (location.hash || "#/").replace(/^#\/?/, "").split("?")[0].split("/").filter(Boolean).map((p) => { try { return decodeURIComponent(p); } catch (e) { return p; } });
  }
  function runHref(id) { return "#/runs/" + encodeURIComponent(id); }
  function route() {
    const p = parts();
    if (!p.length) return showHome();
    if ((p[0] === "runs" || p[0] === "run") && p[1]) return showRun(p[1]);
    if (p[0] === "runs") return showRuns();
    return showNotFound();
  }
  function setView(view, node, title) {
    document.body.dataset.view = view;
    document.title = title ? title + " | AI Council" : "AI Council: a council of AI models that shows its work";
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
  function runTone(run) { return { complete: "ok", iteration_limit: "warn", blocked: "bad", error: "bad" }[run.status] || ""; }
  function renderRecent() {
    const list = byId("recent-runs");
    list.replaceChildren(...runs.map((run) => h("li", null,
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
        h("p", { text: "The link may be out of date. The demo reports are listed on the Demo reports page." }),
        h("div", { class: "btn-row" }, h("a", { class: "btn btn-primary", href: "#/" }, "Go to home"), h("a", { class: "btn", href: "#/runs" }, "Demo reports")))), "Not found");
    focusTop();
  }
  function ext(href, attrs, ...children) {
    return h("a", Object.assign({ href: href, rel: "noopener" }, attrs || {}), ...children);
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

  function copyButton(text, label) {
    const btn = h("button", { type: "button", class: "btn btn-sm copy-btn", "aria-label": "Copy: " + label }, icon("file"), h("span", { text: "Copy" }));
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text);
        btn.lastChild.textContent = "Copied";
      } catch (e) {
        btn.lastChild.textContent = "Select and copy";
      }
      setTimeout(() => { btn.lastChild.textContent = "Copy"; }, 2000);
    });
    return btn;
  }
  function command(text, label) {
    return h("div", { class: "cmd" }, h("code", null, h("span", { class: "prompt-mark", "aria-hidden": "true", text: "$ " }), text), copyButton(text, label));
  }

  function showHome() {
    const seats = demoSeats();
    const hero = h("section", { class: "hero", "aria-labelledby": "hero-h" },
      h("div", { class: "hero-inner" },
        h("div", { class: "chamber" }, hemicycle(seats, { play: true, title: "The six-vendor demo council: five seats around the Coordinator" })),
        h("h1", { id: "hero-h" }, "One AI model will agree with you. ", h("span", { class: "second", text: "Six have to show their work." })),
        h("p", { class: "sub", text: "AI Council puts your decision, proposition or code in front of a council of models, each seat from any vendor. They answer independently, critique each other blind, face a Devil's Advocate, and cite the exact lines they rely on. You get one answer and the full record of how it was reached." }),
        h("div", { class: "cta" },
          h("a", { class: "btn btn-primary btn-lg", href: runHref(FEATURED) }, icon("file"), "See a live report"),
          ext(REPO, { class: "btn btn-ghost-light btn-lg" }, icon("external"), "View on GitHub")),
        h("div", { class: "facts" },
          h("span", null, icon("shield"), "Read-only by construction"),
          h("span", null, icon("badgeCheck"), "Citations checked by the host"),
          h("span", null, icon("lock"), "Runs and reports stay on your computer"))));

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
            h("p", { text: "Models from one family tend to share blind spots. Give each seat a different provider, or run them all on one key with OpenRouter or a local Ollama model. This is the council from the demo reports: " + plural(seats.length, "model") + " from " + plural(makers.size, "vendor") + "." })),
          h("ul", { class: "roster-list" }, rosterItems),
          h("div", { class: "btn-row", "data-gap": "top" },
            h("a", { class: "btn", href: "#/runs" }, icon("runs"), "Read their reports"))),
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
          h("p", { text: "Each report states exactly which host checks passed, so the label on the answer always matches the evidence behind it." }))));

    const fromRuns = h("section", { class: "home-section", "aria-labelledby": "demo-h" },
      h("div", { class: "page-head" },
        h("div", null, h("h2", { id: "demo-h", class: "section-title", text: "See it on real questions" }),
          h("p", { class: "lede", text: "Two complete council runs, published as they were saved: a code review and an everyday money decision." })),
        h("a", { class: "btn", href: "#/runs" }, "All demo reports", icon("chevronRight"))),
      h("div", { class: "featured" }, runs.map(runCard)));

    const gif = document.body.dataset.demoGif;
    const gifSize = (document.body.dataset.demoGifSize || "").split("x");
    const start = h("section", { class: "home-section get-started", id: "get-started", "aria-labelledby": "start-h" },
      h("div", { class: "section-head" },
        h("h2", { id: "start-h", text: "Get started" }),
        h("p", { text: "AI Council is a Python package (3.12 or newer) with a command line and a local web UI. Bring an API key from any supported provider, or a local Ollama model." })),
      h("div", { class: "start-grid" },
        h("ol", { class: "start-steps" },
          h("li", null, h("h3", { text: "Install" }),
            command("pip install ai-council-cli", "install command"),
            h("p", { class: "hint", text: "Or run it without installing:" }),
            command("uvx ai-council-cli --help", "uvx command")),
          h("li", null, h("h3", { text: "Open the web UI" }),
            command("ai-council ui --open", "web UI command"),
            h("p", { class: "hint", text: "It serves a page on the loopback address of your computer only. Add your provider keys in Settings, then start a run from New run." })),
          h("li", null, h("h3", { text: "Or ask from the terminal" }),
            command('ai-council --prompt "Should we split our monolith now or wait 12 months?" --view', "terminal example"),
            h("p", { class: "hint", text: "Add --repo . --context src/api.py to ground the review in your files." }))),
        gif ? h("figure", { class: "start-figure" },
          h("img", { src: gif, width: gifSize[0], height: gifSize[1], loading: "lazy", decoding: "async", alt: document.body.dataset.demoGifAlt || "" }),
          h("figcaption", { text: document.body.dataset.demoGifCaption || "" })) : null),
      h("div", { class: "btn-row", "data-gap": "top" },
        ext(REPO, { class: "btn btn-primary" }, icon("external"), "View on GitHub"),
        ext(REPO + "#readme", { class: "btn" }, icon("file"), "Read the README"),
        ext(PYPI, { class: "btn" }, icon("download"), "ai-council-cli on PyPI")));

    const page = h("div", { class: "home" }, hero, steps, roster, trust, fromRuns, start);
    setView("home", page, "");
    focusTop();
    fillCitations(citeBox);
  }
  function runCard(run) {
    const models = Object.values(run.models || {});
    return h("a", { class: "run-card", href: runHref(run.folder) },
      h("div", { class: "btn-row" }, statusBadge(run.status)),
      h("span", { class: "q", text: firstLine(run.prompt, 180) }),
      h("span", { class: "a", text: firstLine(run.plain_answer || run.summary, 420) }),
      h("span", { class: "foot" },
        vendorDots(models),
        h("span", { text: plural(new Set(models).size, "model") }),
        run.duration_ms ? h("span", { text: duration(run.duration_ms) }) : null,
        h("span", { class: "open" }, "Read report", icon("chevronRight", "ico-sm"))));
  }
  async function fillCitations(citeBox) {
    let rep;
    try { rep = (await getDetail(FEATURED)).report; } catch (e) { return; }
    if (!rep || !rep.citations || !rep.citations.summary || !rep.citations.summary.total) return;
    const lines = [];
    (rep.findings || []).forEach((f) => (f.evidence || []).forEach((ev) => { if (lines.length < 3 && ev.quote) lines.push(ev); }));
    citeBox.replaceChildren(
      ...lines.map((ev) => h("div", { class: "cite-line" },
        h("span", { class: "path", text: ev.path + ":" + ev.start_line + (ev.end_line && ev.end_line !== ev.start_line ? "-" + ev.end_line : "") }),
        h("span", { class: "q", text: ev.quote }),
        h("span", { class: "st " + (ev.verification_status === "exact" ? "exact" : "approx"), text: ev.verification_status || "unchecked" }))),
      citationMeter(rep.citations.summary, true),
      h("p", { class: "hint" }, "From the demo run: ", h("a", { href: runHref(FEATURED), text: firstLine(rep.task, 90) })));
  }

  // ================================================================ RUNS LIST
  function showRuns() {
    const page = h("div", { class: "page" },
      h("div", { class: "page-head" },
        h("div", null, h("h1", { text: "Demo reports" }),
          h("p", { class: "lede", text: "Council runs published read-only, exactly as the web UI shows them. Install AI Council to run your own questions; reports stay on your computer." })),
        h("a", { class: "btn btn-primary", href: "#/", "data-jump": "get-started" }, icon("download"), "Get started")),
      h("div", { class: "list-head", "aria-hidden": "true" }, h("span", { text: "Question" }), h("span", { text: "Status" }), h("span", { text: "Took" }), h("span", { text: "Council" }), h("span")),
      h("ul", { class: "run-rows" }, runs.map(runRow)));
    setView("runs", page, "Demo reports");
    focusTop();
  }
  function runRow(run) {
    const models = Object.values(run.models || {});
    const usage = run.usage || {};
    return h("li", { class: "run-row" },
      h("a", { href: runHref(run.folder) },
        h("span", null,
          h("span", { class: "title", text: firstLine(run.prompt || run.folder, 240) }),
          run.summary ? h("span", { class: "summary", text: firstLine(run.summary, 200) }) : null),
        h("span", { class: "col status" }, statusBadge(run.status),
          usage.total_tokens ? h("small", { text: numberFmt(usage.total_tokens) + " tokens" }) : null),
        h("span", { class: "col when" }, h("span", { text: run.duration_ms ? duration(run.duration_ms) : "" }), h("small", { text: plural(usage.calls_total || 0, "model call") })),
        h("span", { class: "col council" }, vendorDots(models), h("small", { text: plural(new Set(models).size, "model") })),
        h("span", { class: "chev" }, icon("chevronRight"))));
  }

  // ================================================================ RUN DETAIL (read-only)
  function crumbs(id) {
    return h("nav", { class: "crumbs", "aria-label": "Breadcrumb" },
      h("a", { href: "#/runs" }, icon("arrowLeft", "ico-sm"), "Demo reports"), h("span", { "aria-hidden": "true", text: "/" }), h("span", { class: "mono", text: id }));
  }
  async function showRun(runId) {
    currentRunId = runId;
    let data;
    try {
      data = await getDetail(runId);
    } catch (err) {
      if (currentRunId !== runId) return;
      setView("run", h("div", { class: "page narrow" },
        crumbs(runId),
        notice("bad", "Could not open this report.", err.message),
        h("div", { class: "btn-row", "data-gap": "top" }, h("a", { class: "btn", href: "#/runs" }, icon("arrowLeft"), "Back to demo reports"))), "Report not found");
      currentRunId = runId;
      focusTop();
      return;
    }
    if (currentRunId !== runId) return;
    setView("run", renderRun(data), firstLine((data.report && data.report.task) || runId, 60));
    currentRunId = runId;
    markRecent();
    focusTop();
  }
  const SECTION_ORDER = [
    ["answer", "Answer", answerSection], ["recommendations", "Recommendations", recommendationsSection],
    ["disagreements", "Disagreements", disagreementsSection], ["advocate", "Devil's Advocate", advocateSection],
    ["usage", "Council and usage", usageSection],
  ];
  function renderRun(data) {
    const r = data.report;
    const listed = findRun(data.run_id) || {};
    const usage = Object.assign({}, listed.usage || {}, (r.usage && r.usage.totals) || {});
    const task = r.task || data.run_id;
    const factsList = [];
    if (r.started_at) factsList.push(["Started", dateTime(r.started_at)]);
    if (usage.total_duration_ms) factsList.push(["Took", duration(usage.total_duration_ms)]);
    if (r.reasoning && r.reasoning.level) factsList.push(["Reasoning", capitalize(r.reasoning.level)]);
    if (usage.calls_total) factsList.push(["Model calls", String(usage.calls_total)]);
    if (usage.total_tokens) factsList.push(["Tokens", numberFmt(usage.total_tokens)]);
    const longTask = task.length > 220;
    const head = h("header", { class: "run-head" },
      crumbs(data.run_id),
      h("div", { class: "top" }, statusBadge(data.status, true), h("span", { class: "spacer" }),
        h("span", { class: "badge info" }, icon("eyeOff"), "Read-only demo")),
      h("h1", { text: longTask ? firstLine(task, 200) : task }),
      longTask ? h("details", { class: "hint" }, h("summary", { text: "Show the full question" }), h("p", { class: "prose-pre", text: task })) : null,
      factsList.length ? h("dl", { class: "facts-row" }, factsList.map(([k, v]) => h("div", null, h("dt", { text: k }), h("dd", { text: v })))) : null);

    const body = h("div", { class: "run-main" });
    SECTION_ORDER.forEach(([id, label, builder]) => {
      const built = builder(r, data, false);
      if (!built) return;
      body.append(h("details", { class: "rsec" + (id === "answer" ? " answer" : ""), "data-section": id, open: id !== "usage" },
        h("summary", null, h("h2", { text: label }), built.count !== undefined ? h("span", { class: "cnt", text: String(built.count) }) : null, icon("chevronDown", "chev")),
        h("div", { class: "rsec-body" }, built.content)));
    });
    body.append(h("div", { class: "closing-note" },
      h("p", null, "Want a council on your own question? ", h("a", { href: "#/", "data-jump": "get-started", text: "Install AI Council" }), " and run it on your computer with your own keys.")));
    return h("div", { class: "page" }, head, h("div", { class: "run-layout" }, body, runAside(r, usage, listed)));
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
    stats.push(["Estimated cost", usage.cost_availability === "subscription" ? "Billed to the sign-in" : usage.estimated_cost_usd ? money(usage.estimated_cost_usd) : "Not priced"]);
    cards.push(h("section", { class: "aside-card", "aria-labelledby": "aside-usage" },
      h("h2", { id: "aside-usage", text: "Usage" }),
      h("dl", { class: "stat-list" }, stats.map(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]))));
    return h("aside", { class: "run-aside", "aria-label": "Run details" }, cards);
  }

  // ================================================================ theme toggle
  const THEME_TEXT = { system: ["monitor", "System theme", "match system"], light: ["sun", "Light theme", "light"], dark: ["moon", "Dark theme", "dark"] };
  function renderThemeToggle() {
    const btn = byId("theme-toggle");
    if (!btn) return;
    const [ic, label, spoken] = THEME_TEXT[theme];
    btn.replaceChildren(icon(ic), h("span", { class: "theme-label", text: label }));
    btn.setAttribute("aria-label", "Theme: " + spoken + ". Switch theme");
  }

  // ================================================================ boot
  document.addEventListener("DOMContentLoaded", async () => {
    main = byId("main");
    hydrateIcons(document);
    renderThemeToggle();
    byId("theme-toggle").addEventListener("click", () => {
      theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
      try { window.localStorage.setItem(THEME_KEY, theme); } catch (e) { /* storage disabled */ }
      applyAppearance();
      renderThemeToggle();
    });
    // data-jump links: go home, then scroll to the section.
    document.addEventListener("click", (evt) => {
      const link = evt.target.closest && evt.target.closest("[data-jump]");
      if (!link) return;
      evt.preventDefault();
      const jump = () => { const el = byId(link.dataset.jump); if (el) { el.scrollIntoView(); el.setAttribute("tabindex", "-1"); el.focus({ preventScroll: true }); } };
      if (parts().length) { window.addEventListener("hashchange", () => setTimeout(jump, 0), { once: true }); location.hash = "#/"; } else jump();
    });
    try {
      const [m, list] = await Promise.all([getJSON("data/meta.json"), getJSON("data/runs.json")]);
      meta = m;
      runs = list.runs || [];
    } catch (err) {
      main.replaceChildren(h("div", { class: "page narrow" }, notice("bad", "The page could not load.", err.message)));
      main.setAttribute("aria-busy", "false");
      return;
    }
    renderRecent();
    window.addEventListener("hashchange", route);
    route();
  });
})();
