(() => {
  const key = "prime-observer-theme";
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  const normalizePreference = value => value === "light" || value === "dark" ? value : "auto";
  let storage;
  let preference = "auto";

  try {
    storage = window.localStorage;
    preference = normalizePreference(storage.getItem(key));
  } catch {
    // The theme still works for this page when storage is unavailable.
  }

  function applyTheme() {
    root.dataset.theme = preference === "auto" ? (systemTheme.matches ? "dark" : "light") : preference;
  }

  applyTheme();
  systemTheme.addEventListener("change", applyTheme);

  document.addEventListener("DOMContentLoaded", () => {
    const control = document.getElementById("themePreference");
    const label = control.closest("label");
    control.value = preference;
    label.hidden = false;

    control.addEventListener("change", () => {
      preference = normalizePreference(control.value);
      applyTheme();
      try {
        storage?.setItem(key, preference);
      } catch {
        // Keep the current page's choice if storage is unavailable.
      }
    });

    window.addEventListener("storage", event => {
      if (event.storageArea !== storage || (event.key !== key && event.key !== null)) return;
      preference = normalizePreference(event.newValue);
      control.value = preference;
      applyTheme();
    });
  });
})();
