// Preserve old event and interval deep links. The legacy renderer remains
    // a fallback if navigation is unavailable; normal investigation is inline.
    if (typeof location.replace === "function" && /^https?:$/.test(location.protocol)) {
      const dashboard = new URL("./index.html", location.href);
      dashboard.search = location.search || "?view=current";
      dashboard.hash = location.hash;
      window.primeLegacyRedirect = true;
      location.replace(dashboard.href);
    }
