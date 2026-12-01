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

  function initChart(root) {
    var canvas = qs("#pnl-chart", root) || qs("#pnl-chart");
    if (!canvas || typeof window.Chart === "undefined") return;
    var node = qs("[data-pnl-value]", root) || qs("[data-pnl-value]");
    var pnl = node ? parseFloat(node.getAttribute("data-pnl-value") || "0") : 0;
    if (isNaN(pnl)) pnl = 0;
    var samples = readPnlSamples();
    samples.push({ t: Date.now(), v: pnl });
    writePnlSamples(samples);
    samples = readPnlSamples();
    var labels = samples.map(function (_, i) { return String(i + 1); });
    var data = samples.map(function (s) { return s.v; });
    var color = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#2fbf8a";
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
          backgroundColor: "transparent",
          tension: 0.25,
          pointRadius: 0,
          borderWidth: 2,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { display: false } },
        scales: {
          x: { display: false },
          y: {
            ticks: { color: getComputedStyle(document.documentElement).getPropertyValue("--muted").trim() },
            grid: { color: getComputedStyle(document.documentElement).getPropertyValue("--line").trim() },
          },
        },
        animation: { duration: 250 },
      },
    });
  }

  function initSimpleDashboard(root) {
    var form = qs("[data-simple-tabs]", root);
    if (!form) return;
    var paper = qs("#run-mode-paper", form);
    var live = qs("#run-mode-live", form);
    var extra = qs("#live-extra", form);
    var toggle = qs("#paper-mode-toggle", root);
    var exchField = qs("#exchange-field", form);
    var startField = qs("#start-action-field", form);
    var tip = qs("#venue-tip", form);
    var kucoinSpot = form.getAttribute("data-kucoin-spot") || "";
    var kucoinSwap = form.getAttribute("data-kucoin-swap") || "";

    function syncMode() {
      var isLive = live && live.checked;
      if (extra) extra.hidden = !isLive;
      if (toggle) toggle.checked = !isLive;
    }
    if (paper) paper.addEventListener("change", syncMode);
    if (live) live.addEventListener("change", syncMode);

    if (toggle && paper && live) {
      toggle.addEventListener("change", function () {
        if (toggle.checked) {
          paper.checked = true;
          syncMode();
        } else {
          live.checked = true;
          syncMode();
          if (extra) {
            extra.hidden = false;
            extra.scrollIntoView({ behavior: "smooth", block: "nearest" });
          }
        }
      });
    }

    qsa(".sp-tabs [data-tab]", form).forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = btn.getAttribute("data-tab");
        qsa(".sp-tab-pane", form).forEach(function (pane) {
          pane.hidden = pane.id !== id;
        });
        qsa(".sp-tabs [data-tab]", form).forEach(function (b) {
          b.setAttribute("aria-selected", String(b === btn));
        });
      });
    });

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

    qsa(".preset-card input[type=radio]", form).forEach(function (el) {
      el.addEventListener("change", function () {
        qsa(".preset-card", form).forEach(function (c) { c.classList.remove("selected"); });
        var card = el.closest(".preset-card");
        if (card) card.classList.add("selected");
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

  function initWizard() {
    var wizard = qs("[data-wizard]");
    if (!wizard) return;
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
  }

  function enhance() {
    var root = document;
    initKillConfirm(root);
    initTableFilters(root);
    initSortable(root);
    initChart(document.getElementById("status-root") || root);
  }

  document.addEventListener("DOMContentLoaded", function () {
    initWizard();
    initSimpleDashboard(document);
    enhance();
  });

  document.body.addEventListener("htmx:afterSwap", function (ev) {
    initKillConfirm(ev.target);
    initTableFilters(ev.target);
    initSortable(ev.target);
    if (ev.target && (ev.target.id === "status-root" || qs("#pnl-chart", ev.target))) {
      initChart(ev.target);
    }
  });
})();
