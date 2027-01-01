/* Theme for pages without site.js (404.html): the visitor's saved choice, else the system setting. */
(function () {
  "use strict";
  let theme = "system";
  try { theme = window.localStorage.getItem("ai-council.site.theme") || "system"; } catch (e) { theme = "system"; }
  const dark = theme === "dark" || (theme !== "light" && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
})();
