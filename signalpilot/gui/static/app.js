/* SignalPilot dashboard client helpers (no build step). */
(function () {
  "use strict";

  function qs(sel, root) {
    return (root || document).querySelector(sel);
  }
  function qsa(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function initKillConfirm(root) {
    qsa("form.kill-form", root).forEach(function (form) {
      if (form.dataset.bound === "1") return;
      form.dataset.bound = "1";
      form.addEventListener("submit", function (ev) {
        var msg = form.getAttribute("data-confirm") || "Confirm?";
        if (!window.confirm(msg)) ev.preventDefault();
      });
    });
  }

  function initTableFilters(root) {
    qsa(".table-filter", root).forEach(function (input) {
      if (input.dataset.bound === "1") return;
      input.dataset.bound = "1";
      input.addEventListener("input", function () {
        var id = input.getAttribute("data-table");
        var table = id ? document.getElementById(id) : null;
        if (!table) return;
        var q = (input.value || "").toLowerCase();
        qsa("tbody tr", table).forEach(function (tr) {
          var text = (tr.textContent || "").toLowerCase();
          tr.hidden = q && text.indexOf(q) === -1;
        });
      });
    });
  }

  function initSortable(root) {
    qsa("table[data-sortable]", root).forEach(function (table) {
      qsa("th[data-sort]", table).forEach(function (th, idx) {
        if (th.dataset.bound === "1") return;
        th.dataset.bound = "1";
        th.setAttribute("role", "button");
        th.tabIndex = 0;
        function sort() {
          var tbody = qs("tbody", table);
          if (!tbody) return;
          var rows = qsa("tr", tbody);
          var numeric = th.getAttribute("data-type") === "num";
          var asc = th.getAttribute("aria-sort") !== "ascending";
          qsa("th[data-sort]", table).forEach(function (h) {
            h.removeAttribute("aria-sort");
          });
          th.setAttribute("aria-sort", asc ? "ascending" : "descending");
          rows.sort(function (a, b) {
            var av = (a.children[idx] && a.children[idx].textContent || "").trim();
            var bv = (b.children[idx] && b.children[idx].textContent || "").trim();
            if (numeric) {
              var an = parseFloat(av.replace(/[^0-9.\-]/g, ""));
              var bn = parseFloat(bv.replace(/[^0-9.\-]/g, ""));
              if (isNaN(an)) an = 0;
              if (isNaN(bn)) bn = 0;
              return asc ? an - bn : bn - an;
            }
            return asc ? av.localeCompare(bv) : bv.localeCompare(av);
          });
          rows.forEach(function (r) { tbody.appendChild(r); });
        }
        th.addEventListener("click", sort);
        th.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            sort();
          }
        });
      });
    });
  }

  var pnlChart = null;

  function readPnlSamples() {
    try {
      return JSON.parse(sessionStorage.getItem("sp_pnl_samples") || "[]");
    } catch (e) {
      return [];
    }
  }

  function writePnlSamples(samples) {
    try {
      sessionStorage.setItem("sp_pnl_samples", JSON.stringify(samples.slice(-60)));
    } catch (e) { /* ignore quota */ }
  }

  function cssVar(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function formatSampleTime(ms) {
    try {
      return new Intl.DateTimeFormat("en-GB", {
        timeZone: "Europe/Berlin",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false
      }).format(new Date(ms));
    } catch (e) {
      var iso = new Date(ms).toISOString();
      return iso.slice(11, 16);
    }
  }

  function readStoredPnl(root) {
    var node = (root && root.querySelector && (root.querySelector("#pnl-chart") || root.querySelector("[data-pnl-value]"))) ||
      qs("#pnl-chart", root) || qs("[data-pnl-value]", root) || qs("#pnl-chart") || qs("[data-pnl-value]");
    if (!node) return null;
    var hasHistory = node.getAttribute("data-has-history");
    if (hasHistory === "0" || hasHistory === "false") return null;
    var raw = node.getAttribute("data-pnl-value");
    if (raw === null || raw === "") return null;
    var pnl = parseFloat(raw);
    if (isNaN(pnl)) return null;
    if (hasHistory !== "1" && hasHistory !== "true") return null;
    return pnl;
  }

  function initChart(root) {
    var canvas = qs("#pnl-chart", root) || qs("#pnl-chart");
    if (!canvas || typeof window.Chart === "undefined") return;
    var pnl = readStoredPnl(canvas) ;
    if (pnl === null) pnl = readStoredPnl(root);
    if (pnl === null) {
      if (pnlChart) {
        try { pnlChart.destroy(); } catch (e) { /* ignore */ }
        pnlChart = null;
      }
      return;
    }
    var samples = readPnlSamples().filter(function (s) {
      return s && typeof s.v === "number" && !isNaN(s.v) && typeof s.t === "number";
    });
    var now = Date.now();
    var last = samples.length ? samples[samples.length - 1] : null;
    if (!last || last.v !== pnl || now - last.t >= 2000) {
      samples.push({ t: now, v: pnl });
      writePnlSamples(samples);
      samples = readPnlSamples();
    }
    if (!samples.length) return;
    var labels = samples.map(function (s) { return formatSampleTime(s.t); });
    var data = samples.map(function (s) { return s.v; });
    var color = cssVar("--sp-green", cssVar("--accent", "#0c8a6e"));
    var muted = cssVar("--muted", "#526174");
    var grid = cssVar("--line", cssVar("--sp-border", "#dce3eb"));
    var min = Math.min.apply(null, data);
    var max = Math.max.apply(null, data);
    var scales = {};
    if (min === max) {
      var pad = Math.max(0.01, Math.abs(min) * 0.08);
      scales.min = min - pad;
      scales.max = max + pad;
    }
    if (pnlChart) {
      try { pnlChart.destroy(); } catch (e) { /* ignore */ }
      pnlChart = null;
    }
    pnlChart = new window.Chart(canvas.getContext("2d"), {
      type: "line",
      data: {
        labels: labels,
        datasets: [{
          label: "PnL",
          data: data,
          borderColor: color,
          backgroundColor: color,
          fill: false,
          tension: 0.25,
          pointRadius: samples.length <= 12 ? 3.5 : 2,
          pointHoverRadius: 5,
          pointBackgroundColor: color,
          pointBorderColor: cssVar("--bg-card", cssVar("--surface", "#ffffff")),
          pointBorderWidth: 1,
          borderWidth: 2
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { display: false } },
        scales: {
          x: {
            display: true,
            ticks: { color: muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 },
            grid: { display: false },
            border: { color: grid }
          },
          y: {
            display: true,
            min: scales.min,
            max: scales.max,
            ticks: { color: muted },
            grid: { color: grid },
            border: { color: grid }
          }
        },
        animation: { duration: 250 }
      }
    });
  }

  function bindSimpleForm(form) {
    if (!form || form.dataset.simpleBound === "1") return;
    form.dataset.simpleBound = "1";
    var paper = qs("#run-mode-paper", form);
    var live = qs("#run-mode-live", form);
    var extra = qs("#live-extra", form);
    var exchField = qs("#exchange-field", form);
    var startField = qs("#start-action-field", form);
    var tip = qs("#venue-tip", form);
    var kucoinSpot = form.getAttribute("data-kucoin-spot") || "";
    var kucoinSwap = form.getAttribute("data-kucoin-swap") || "";

    function syncMode() {
      var isLive = live && live.checked;
      if (extra) extra.hidden = !isLive;
    }
    if (paper) paper.addEventListener("change", syncMode);
    if (live) live.addEventListener("change", syncMode);

    qsa("[data-venue]", form).forEach(function (btn) {
      btn.addEventListener("click", function () {
        var v = btn.getAttribute("data-venue");
        if (!v || !exchField) return;
        exchField.value = v;
        qsa("[data-venue]", form).forEach(function (b) {
          b.classList.toggle("selected", b === btn);
          b.setAttribute("aria-pressed", String(b === btn));
        });
        if (tip && v === "kucoin") {
          var market = form.getAttribute("data-market-type") || "spot";
          var text = market === "usdt_swap" ? kucoinSwap : kucoinSpot;
          tip.textContent = text;
          tip.hidden = !text;
        } else if (tip) {
          tip.hidden = true;
        }
      });
    });

    function markPreset(card) {
      if (!card) return;
      var radio = qs('input[type="radio"]', card);
      if (!radio) return;
      radio.checked = true;
      qsa(".preset-card", form).forEach(function (c) { c.classList.remove("selected"); });
      card.classList.add("selected");
    }

    qsa(".preset-card", form).forEach(function (card) {
      card.addEventListener("click", function (ev) {
        if (ev.target && ev.target.tagName === "A") return;
        markPreset(card);
      });
    });
    qsa(".preset-card input[type=radio]", form).forEach(function (el) {
      el.addEventListener("change", function () {
        markPreset(el.closest(".preset-card"));
      });
    });

    var paperBtn = qs("[data-start-paper]", form);
    if (paperBtn && startField) {
      paperBtn.addEventListener("click", function () {
        startField.value = "paper";
        if (paper) paper.checked = true;
        syncMode();
      });
    }
    var workBtn = qs("#btn-start-work", form);
    if (workBtn && startField) {
      workBtn.addEventListener("click", function () {
        startField.value = "selected";
      });
    }
    syncMode();
  }

  function initSimpleDashboard(root) {
    qsa("[data-simple-dashboard]", root || document).forEach(bindSimpleForm);
  }

  function initWizard(root) {
    var scope = root || document;
    qsa("[data-wizard]", scope).forEach(function (wizard) {
      if (wizard.dataset.wizardBound === "1") return;
      wizard.dataset.wizardBound = "1";
    var step = 1;
    var panes = qsa(".wizard-pane", wizard);
    var indicators = qsa("[data-step-indicator]", wizard);
    var requiredMsg = wizard.getAttribute("data-required") || "Required";

    function show(n) {
      step = n;
      panes.forEach(function (pane) {
        var s = parseInt(pane.getAttribute("data-step"), 10);
        var on = s === step;
        pane.hidden = !on;
        pane.classList.toggle("active", on);
      });
      indicators.forEach(function (li) {
        var s = parseInt(li.getAttribute("data-step-indicator"), 10);
        li.classList.toggle("active", s === step);
        li.classList.toggle("done", s < step);
      });
    }

    function validateCurrent() {
      var pane = qs('.wizard-pane[data-step="' + step + '"]', wizard);
      if (!pane) return true;
      var fields = qsa("input, select, textarea", pane).filter(function (el) {
        return el.hasAttribute("required");
      });
      for (var i = 0; i < fields.length; i++) {
        if (!fields[i].checkValidity()) {
          fields[i].reportValidity();
          return false;
        }
      }
      return true;
    }

    qsa("[data-wizard-next]", wizard).forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (!validateCurrent()) return;
        if (step < 3) show(step + 1);
      });
    });
    qsa("[data-wizard-back]", wizard).forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (step > 1) show(step - 1);
      });
    });
    show(1);
    void requiredMsg;
    });
  }

  function applyHashNavCurrent() {
    var hash = (window.location.hash || "").replace(/^#/, "");
    qsa(".sp-nav-link[data-nav-hash]").forEach(function (link) {
      var on = hash && link.getAttribute("data-nav-hash") === hash;
      link.classList.toggle("active", on);
      if (on) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
  }

  function initNavDrawer() {
    var toggle = document.getElementById("sp-nav-toggle");
    var sidebar = document.getElementById("sp-sidebar");
    var backdrop = document.getElementById("sp-nav-backdrop");
    if (!toggle || !sidebar || !backdrop) return;
    if (toggle.dataset.bound === "1") return;
    toggle.dataset.bound = "1";

    var mq = window.matchMedia("(max-width: 900px)");
    var closeBtn = qs(".sp-nav-drawer-close", sidebar);

    function isMobile() {
      return mq.matches;
    }

    function setSidebarAriaHidden(hidden) {
      if (!isMobile()) {
        sidebar.removeAttribute("aria-hidden");
        return;
      }
      if (hidden) {
        sidebar.setAttribute("aria-hidden", "true");
      } else {
        sidebar.removeAttribute("aria-hidden");
      }
    }

    function closeDrawer() {
      document.body.classList.remove("sp-nav-open");
      sidebar.classList.remove("is-open");
      toggle.setAttribute("aria-expanded", "false");
      backdrop.setAttribute("hidden", "");
      backdrop.setAttribute("aria-hidden", "true");
      setSidebarAriaHidden(true);
    }

    function openDrawer() {
      document.body.classList.add("sp-nav-open");
      sidebar.classList.add("is-open");
      toggle.setAttribute("aria-expanded", "true");
      backdrop.removeAttribute("hidden");
      backdrop.setAttribute("aria-hidden", "false");
      setSidebarAriaHidden(false);
      var focusTarget = closeBtn || qs(".sp-nav-link", sidebar);
      if (focusTarget && focusTarget.focus) {
        focusTarget.focus();
      }
    }

    if (isMobile()) {
      setSidebarAriaHidden(true);
    }

    toggle.addEventListener("click", function () {
      if (toggle.getAttribute("aria-expanded") === "true") {
        closeDrawer();
        toggle.focus();
      } else {
        openDrawer();
      }
    });

    if (closeBtn) {
      closeBtn.addEventListener("click", function () {
        closeDrawer();
        toggle.focus();
      });
    }

    backdrop.addEventListener("click", function () {
      closeDrawer();
      toggle.focus();
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && document.body.classList.contains("sp-nav-open")) {
        closeDrawer();
        toggle.focus();
      }
    });

    function onMqChange() {
      if (!mq.matches) {
        closeDrawer();
        sidebar.removeAttribute("aria-hidden");
      } else {
        setSidebarAriaHidden(toggle.getAttribute("aria-expanded") !== "true");
      }
    }
    if (mq.addEventListener) {
      mq.addEventListener("change", onMqChange);
    } else if (mq.addListener) {
      mq.addListener(onMqChange);
    }

    qsa(".sp-nav-link", sidebar).forEach(function (link) {
      link.addEventListener("click", function () {
        if (mq.matches) {
          closeDrawer();
        }
      });
    });
  }

  function initNavGroups(root) {
    var nav = qs(".sp-nav-accordion", root);
    if (!nav) return;
    var mode = nav.getAttribute("data-nav-mode") || "simple";
    var storageKey = "sp-nav-groups:" + mode;
    var saved = {};
    try {
      saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
    } catch (e) {
      saved = {};
    }

    function setExpanded(group, open) {
      var btn = qs(".sp-nav-group-btn", group);
      var panel = qs(".sp-nav-panel", group);
      if (!btn || !panel) return;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      panel.hidden = !open;
      group.classList.toggle("is-collapsed", !open);
    }

    applyHashNavCurrent();
    if (!nav.dataset.hashBound) {
      nav.dataset.hashBound = "1";
      window.addEventListener("hashchange", function () {
        applyHashNavCurrent();
      });
    }

    qsa(".sp-nav-group", nav).forEach(function (group) {
      var gid = group.getAttribute("data-nav-group");
      var hasActive = !!qs('.sp-nav-link[aria-current="page"]', group);
      var open = hasActive || (Object.prototype.hasOwnProperty.call(saved, gid) ? !!saved[gid] : false);
      setExpanded(group, open);
      var btn = qs(".sp-nav-group-btn", group);
      if (!btn || btn.dataset.bound === "1") return;
      btn.dataset.bound = "1";
      btn.addEventListener("click", function () {
        var expanded = btn.getAttribute("aria-expanded") === "true";
        var next = !expanded;
        setExpanded(group, next);
        saved[gid] = next;
        try {
          localStorage.setItem(storageKey, JSON.stringify(saved));
        } catch (err) { /* ignore */ }
      });
    });
  }

  function enhance() {
    var root = document;
    initKillConfirm(root);
    initTableFilters(root);
    initSortable(root);
    initChart(document.getElementById("status-root") || root);
    initNavGroups(root);
    initNavDrawer();
  }

  function bootPage() {
    initWizard();
    initSimpleDashboard(document);
    enhance();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootPage);
  } else {
    bootPage();
  }

  document.body.addEventListener("htmx:afterSwap", function (ev) {
    initKillConfirm(ev.target);
    initTableFilters(ev.target);
    initSortable(ev.target);
    initWizard(ev.target);
    initSimpleDashboard(ev.target);
    if (ev.target && (ev.target.id === "status-root" || ev.target.id === "session-pnl-chart" || qs("#pnl-chart", ev.target) || qs("#session-pnl-chart", ev.target))) {
      initChart(ev.target);
    }
  });
})();
