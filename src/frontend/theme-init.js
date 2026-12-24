(function () {
  const root = document.documentElement;
  let theme = null;
  try {
    theme = localStorage.getItem("theme");
  } catch {
    // Storage can be unavailable in privacy-restricted browsing contexts.
  }
  if (theme === "light" || theme === "dark") {
    root.setAttribute("data-theme", theme);
  } else {
    theme = window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  root.setAttribute("data-effective-theme", theme);
})();
