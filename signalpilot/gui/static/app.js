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
