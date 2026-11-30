/* Instance drawer helpers: closing drops the ?instance= parameter so a
   reload does not reopen the drawer; the recovery next action copies. */
function closeDrawer() {
  var holder = document.getElementById("drawer-holder");
  if (holder) { holder.innerHTML = ""; }
  var url = new URL(window.location.href);
  url.searchParams.delete("instance");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
  syncRailSelection();
}

/* The inspected rail item stays highlighted across `fleet` SSE swaps: the
   server marks it on the initial `?instance=` render and this reapplies it
   from the URL after every swap. Rail buttons carry their instance name in
   `data-instance`, so the sync never parses URLs. */
function syncRailSelection() {
  var params;
  try {
    params = new URLSearchParams(window.location.search);
  } catch (e) { return; }
  var name = params.get("instance") || "";
  var items = document.querySelectorAll(".vc-rail-item");
  for (var i = 0; i < items.length; i++) {
    var el = items[i];
    var itemName = el.getAttribute("data-instance") || "";
    if (!itemName) {
      var href = el.getAttribute("hx-get") || "";
      var prefix = "/instances/";
      if (href.indexOf(prefix) === 0) {
        try {
          itemName = decodeURIComponent(href.slice(prefix.length));
        } catch (err) {
          itemName = href.slice(prefix.length);
        }
      }
    }
    var on = !!name && itemName === name;
    if (on) {
      el.classList.add("is-selected");
      el.setAttribute("aria-current", "true");
    } else {
      el.classList.remove("is-selected");
      el.removeAttribute("aria-current");
    }
  }
  /* The selected unit stays listed even when the rail filters exclude it. */
  if (window.applyVcFilters) { window.applyVcFilters(document); }
}

/* Closing the cockpit is explicit: the drawer's back/close buttons call
   closeDrawer(), Escape closes, and Back/Forward (popstate) keeps the
   workspace in step with ?instance=. Clicking blank space never closes. */
document.addEventListener("keydown", function (e) {
  if (e.key !== "Escape" && e.key !== "Esc") { return; }
  if (!document.getElementById("drawer")) { return; }
  closeDrawer();
});

window.addEventListener("popstate", function () {
  var holder = document.getElementById("drawer-holder");
  if (!holder) { return; }
  var params = new URLSearchParams(window.location.search);
  var name = params.get("instance") || "";
  if (!name) {
    holder.innerHTML = "";
    syncRailSelection();
    return;
  }
  if (window.htmx && window.htmx.ajax) {
    window.htmx.ajax("GET", "/instances/" + encodeURIComponent(name), {
      target: "#drawer-holder",
      swap: "innerHTML",
    });
  } else {
    fetch("/instances/" + encodeURIComponent(name))
      .then(function (r) { return r.text(); })
      .then(function (html) { holder.innerHTML = html; syncRailSelection(); })
      .catch(function () { /* keep the current workspace on fetch failure */ });
  }
});

(function () {
  document.addEventListener("htmx:afterSwap", syncRailSelection);
  document.addEventListener("htmx:afterSettle", syncRailSelection);
  document.addEventListener("htmx:sseMessage", syncRailSelection);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", syncRailSelection);
  } else {
    syncRailSelection();
  }
})();

/* Scroll position across the drawer's live refresh is kept by the shared
   keeper (`scroll-keep.js`): the drawer's `<aside id="drawer">` opts in
   with `data-scroll-key="drawer"`. */

/* Attempt statistics strip: click a day or drag across days to select a range.
   The strip carries data-base (the stats URL prefix), data-target (the card
   slot selector) and data-days (comma-separated ISO days); the range change
   swaps only the card, and the server remembers it in a cookie. */
(function () {
  var drag = null;
  function stripIndex(strip, e) {
    var rect = strip.querySelector("svg").getBoundingClientRect();
    var n = strip.dataset.days.split(",").length;
    var i = Math.floor((e.clientX - rect.left) / rect.width * n);
    return Math.max(0, Math.min(n - 1, i));
  }
  function markDrag() {
    var lo = Math.min(drag.a, drag.b), hi = Math.max(drag.a, drag.b);
    drag.strip.classList.add("is-dragging");
    drag.strip.querySelectorAll(".strip-day").forEach(function (r) {
      var i = parseInt(r.getAttribute("data-i"), 10);
      r.classList.toggle("is-drag", i >= lo && i <= hi);
    });
  }
  document.addEventListener("pointerdown", function (e) {
    var strip = e.target.closest && e.target.closest(".stats-strip");
    if (!strip || e.button !== 0) { return; }
    e.preventDefault();
    drag = { strip: strip, a: stripIndex(strip, e), b: stripIndex(strip, e) };
    markDrag();
  });
  document.addEventListener("pointermove", function (e) {
    if (!drag) { return; }
    var i = stripIndex(drag.strip, e);
    if (i !== drag.b) { drag.b = i; markDrag(); }
  });
  document.addEventListener("pointerup", function () {
    if (!drag) { return; }
    var days = drag.strip.dataset.days.split(",");
    var lo = Math.min(drag.a, drag.b), hi = Math.max(drag.a, drag.b);
    var url = drag.strip.dataset.base + "from=" + days[lo] + "&to=" + days[hi];
    var target = drag.strip.dataset.target;
    drag = null;
    htmx.ajax("GET", url, { target: target, swap: "innerHTML" });
  });
})();

/* Cockpit modules collapse: every numbered module is a
   <details class="vc-module" data-persist="cockpit-NN"> whose bar is a
   <summary class="vc-module-bar">. The collapsed state survives the drawer's
   live refresh — it is re-applied to the fresh markup synchronously in the
   swap handler below, in the same task as the swap, so a collapsed module
   never flashes open — and it survives reloads and unit switches via one
   stored boolean per module key in localStorage (plus an in-page memory
   copy, so toggles still hold for the page session when storage is
   unavailable). With nothing stored every module renders open, as the
   server sends it. The command timeline nested inside module 01 is its own
   <details> with its own key and never touches module state: `toggle` does
   not bubble, so the listener runs in the capture phase and only answers
   for the toggled element itself (`e.target`). The Activity summary line
   itself refreshes out-of-band on every poll cycle, so the header stays
   live while collapsed. */
(function () {
  var LEGACY_ACTIVITY_KEY = "drawer-activity-open";
  var ACTIVITY_PERSIST = "cockpit-03";
  var TIMELINE_PERSIST = "control-timeline";
  var mem = {};
  var keyFor = function (persist) { return "drawer-" + persist + "-open"; };
  var load = function (persist) {
    if (Object.prototype.hasOwnProperty.call(mem, persist)) { return mem[persist]; }
    try {
      var raw = localStorage.getItem(keyFor(persist));
      if (raw === null && persist === ACTIVITY_PERSIST) {
        var legacy = localStorage.getItem(LEGACY_ACTIVITY_KEY);
        if (legacy !== null) {
          var open = legacy !== "0";
          try { localStorage.setItem(keyFor(persist), open ? "1" : "0"); } catch (e) {}
          try { localStorage.removeItem(LEGACY_ACTIVITY_KEY); } catch (e) {}
          mem[persist] = open;
          return open;
        }
      }
      if (raw === null) { return true; }
      return raw !== "0";
    } catch (e) { return true; }
  };
  var save = function (persist, open) {
    mem[persist] = open;
    try { localStorage.setItem(keyFor(persist), open ? "1" : "0"); } catch (e) { /* ignore */ }
  };
  var persistOf = function (el) {
    if (!el || el.tagName !== "DETAILS" || !el.getAttribute) { return null; }
    var persist = el.getAttribute("data-persist");
    if (persist === null) { return null; }
    if (el.classList && el.classList.contains("vc-module") &&
        persist.indexOf("cockpit-") === 0) {
      return persist;
    }
    if (el.classList && el.classList.contains("ctl-timeline") &&
        persist === TIMELINE_PERSIST) {
      return persist;
    }
    return null;
  };
  var apply = function () {
    document.querySelectorAll(
      'details.vc-module[data-persist^="cockpit-"], details.ctl-timeline[data-persist="control-timeline"]'
    ).forEach(function (el) {
      var persist = persistOf(el);
      if (persist === null) { return; }
      var open = load(persist);
      if (el.open !== open) { el.open = open; }
    });
  };
  document.addEventListener("toggle", function (e) {
    var persist = persistOf(e.target);
    if (persist !== null) {
      save(persist, e.target.open);
    }
  }, true);
  document.addEventListener("htmx:afterSwap", apply);
  document.addEventListener("htmx:afterSettle", apply);
  document.addEventListener("htmx:sseMessage", apply);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", apply);
  } else {
    apply();
  }
})();

/* Drawer Activity widget: no export work while nobody watches (issue
   #231). The `hx-trigger` filter above already skips the SSE refresh while
   the tab is hidden or the section is collapsed; this guard covers the
   remaining paths (the initial `load` trigger, a manual `htmx.trigger`,
   history navigation) by cancelling any `/activity` request issued while
   the tab is hidden or its <details> is closed. */
(function () {
  document.addEventListener("htmx:configRequest", function (e) {
    var path = (e.detail && e.detail.path) || "";
    if (path.indexOf("/activity") === -1) { return; }
    if (document.visibilityState && document.visibilityState !== "visible") {
      e.preventDefault();
      return;
    }
    var elt = e.detail && e.detail.elt;
    var host = elt && elt.closest ? elt.closest("details") : null;
    if (host && !host.open) { e.preventDefault(); }
  });
})();

function copyNextAction() {
  var node = document.getElementById("recovery-next-action");
  if (!node) { return; }
  var text = node.textContent || "";
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text);
  } else {
    var area = document.createElement("textarea");
    area.value = text;
    document.body.appendChild(area);
    area.select();
    document.execCommand("copy");
    document.body.removeChild(area);
  }
}
