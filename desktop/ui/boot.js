// Apply theme and sidebar state before first paint. CSP-safe: external local script.
(function () {
  try {
    var theme = localStorage.getItem("js-theme") || localStorage.getItem("theme");
    document.documentElement.setAttribute("data-theme", theme === "dark" ? "dark" : "light");
    if (localStorage.getItem("js-sidebar") === "1") {
      document.documentElement.classList.add("sidebar-collapsed");
    }
    var width = parseInt(localStorage.getItem("js-sidebar-width") || "", 10);
    if (width >= 180 && width <= 360) {
      document.documentElement.style.setProperty("--sidebar-width", width + "px");
    }
  } catch (error) {
    document.documentElement.setAttribute("data-theme", "light");
  }
})();
