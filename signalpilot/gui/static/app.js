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
    qsa("form.kill-form, form[data-confirm]:not([onsubmit])", root).forEach(function (form) {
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

  // A05: Clear any legacy unscoped sessionStorage PnL samples so accounts/modes never mix.
  try { sessionStorage.removeItem("sp_pnl_samples"); } catch (_e) {}

  function cssVar(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function formatSampleTime(ms) {
    var d = new Date(ms);
    if (isNaN(d.getTime())) return "";
    try {
      var locale = (document.documentElement && document.documentElement.lang) || undefined;
      return new Intl.DateTimeFormat(locale, {
        month: "short",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false
      }).format(d);
    } catch (e) {
      return d.toISOString().slice(11, 16) + "Z";
    }
  }

  function localizeUtcTimestamps(root) {
    var scope = (root && root.querySelectorAll) ? root : document;
    var nodes = scope.querySelectorAll("time[data-utc-ts]");
    for (var i = 0; i < nodes.length; i++) {
      var raw = nodes[i].getAttribute("data-utc-ts");
      if (!raw) continue;
      var ms = Date.parse(raw);
      if (!isNaN(ms)) {
        nodes[i].textContent = formatSampleTime(ms);
        nodes[i].setAttribute("title", raw);
      }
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

  function readExchangeSeries(node) {
    if (!node || typeof node.getAttribute !== "function") return null;
    var raw = node.getAttribute("data-series");
    if (!raw) return null;
    try {
      var parsed = JSON.parse(raw);
      if (!Array.isArray(parsed) || !parsed.length) return null;
      var out = [];
      for (var i = 0; i < parsed.length; i++) {
        var pt = parsed[i];
        if (!pt || pt.cum_pnl === undefined || pt.cum_pnl === null) continue;
        var val = parseFloat(pt.cum_pnl);
        if (isNaN(val)) continue;
        var ms = pt.t_iso ? Date.parse(pt.t_iso) : NaN;
        if (isNaN(ms)) ms = i;
        out.push({ t: ms, v: val, label: pt.t_iso ? String(pt.t_iso).slice(0, 16) : "" });
      }
      return out.length ? out : null;
    } catch (e) {
      return null;
    }
  }

  function initChart(root) {
    var canvas = qs("#pnl-chart", root) || qs("#pnl-chart");
    if (!canvas || typeof window.Chart === "undefined") return;
    var exchangeSeries = readExchangeSeries(canvas) || readExchangeSeries(root);
  var samples;
    var labels;
    var data;
    if (exchangeSeries) {
      samples = exchangeSeries;
      labels = samples.map(function (s) {
        return formatSampleTime(s.t) || (s.label ? s.label.replace("T", " ") : "");
      });
      data = samples.map(function (s) { return s.v; });
    } else {
      var pnl = readStoredPnl(canvas);
      if (pnl === null) pnl = readStoredPnl(root);
      if (pnl === null) {
        if (pnlChart) {
          try { pnlChart.destroy(); } catch (e) { /* ignore */ }
          pnlChart = null;
        }
        return;
      }
      var asOfRaw = canvas.getAttribute("data-as-of") || "";
      var asOfMs = asOfRaw ? Date.parse(asOfRaw) : Date.now();
      if (isNaN(asOfMs)) asOfMs = Date.now();
      samples = [{ t: asOfMs, v: pnl }];
      labels = [formatSampleTime(asOfMs)];
      data = [pnl];
    }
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

  function approxIsolatedLiqPct(leverage) {
    var L = Number(leverage);
    if (!L || L < 1) return null;
    var MMR = 0.005;
    var raw = ((1 / L - MMR) / (1 - MMR)) * 100;
    return raw > 0 ? raw : 0;
  }

  function parseNum(el) {
    if (!el) return NaN;
    var v = parseFloat(String(el.value).replace(",", "."));
    return isNaN(v) ? NaN : v;
  }

  function initRiskForm(root) {
    var form = qs("[data-risk-form]", root);
    if (!form || form.dataset.bound === "1") return;
    form.dataset.bound = "1";

    var levInput = qs("[data-risk-leverage]", form);
    var marginSel = qs("[data-risk-margin]", form);
    var confirmWrap = qs("[data-risk-confirm-wrap]", form);
    var confirmBox = qs("[data-risk-confirm]", form);
    var liqEst = qs("[data-liq-estimate]", form);
    var liqWarn = qs("[data-liq-warn]", form);

    function initLev() {
      return parseFloat(form.getAttribute("data-initial-leverage") || "1");
    }
    function initMargin() {
      return form.getAttribute("data-initial-margin") || "isolated";
    }
    function initRiskPct() {
      return parseFloat(form.getAttribute("data-initial-risk-pct") || "0.5");
    }
    function initPortfolio() {
      return parseFloat(form.getAttribute("data-initial-portfolio") || "2");
    }
    function initDaily() {
      return parseFloat(form.getAttribute("data-initial-daily") || "3");
    }
    function initWeekly() {
      return parseFloat(form.getAttribute("data-initial-weekly") || "5");
    }
    function initDd() {
      return parseFloat(form.getAttribute("data-initial-dd") || "8");
    }

    function updateLiq() {
      if (!levInput || !liqEst) return;
      var margin = marginSel ? marginSel.value : "isolated";
      var lev = parseInt(levInput.value, 10);
      if (margin !== "isolated" || !lev || lev < 1) {
        liqEst.textContent = "";
        if (liqWarn) {
          liqWarn.hidden = true;
          liqWarn.textContent = "";
        }
        return;
      }
      var pct = approxIsolatedLiqPct(lev);
      var label = form.getAttribute("data-liq-label") || "Approx. liquidation move";
      if (pct != null) {
        liqEst.textContent = label.replace("{pct}", pct.toFixed(1));
      }
      if (liqWarn) {
        var msg = "";
        if (pct != null && pct < 12) {
          msg = form.getAttribute("data-liq-warn-high") || "";
        } else if (pct != null && pct < 20) {
          msg = form.getAttribute("data-liq-warn-mid") || "";
        }
        liqWarn.textContent = msg;
        liqWarn.hidden = !msg;
      }
    }

    function changeIsRisky() {
      var lev = parseInt(levInput && levInput.value, 10) || 1;
      var margin = marginSel ? marginSel.value : "isolated";
      var riskPct = parseNum(qs('[name="risk_pct"]', form));
      var port = parseNum(qs('[name="max_portfolio_risk_pct"]', form));
      var daily = parseNum(qs('[name="daily_loss_limit_pct"]', form));
      var weekly = parseNum(qs('[name="weekly_loss_limit_pct"]', form));
      var dd = parseNum(qs('[name="max_drawdown_pct"]', form));

      if (lev > initLev() || lev >= 5) return true;
      if (margin === "cross" && initMargin() === "isolated") return true;
      if (riskPct > 1.0 || riskPct > initRiskPct()) return true;
      if (port > initPortfolio()) return true;
      if (daily > initDaily()) return true;
      if (weekly > initWeekly()) return true;
      if (dd > initDd()) return true;
      return false;
    }

    function syncConfirmVisibility() {
      if (!confirmWrap) return;
      var risky = changeIsRisky();
      confirmWrap.hidden = !risky;
      if (!risky && confirmBox) confirmBox.checked = false;
    }

    function onFieldChange() {
      updateLiq();
      syncConfirmVisibility();
    }

    qsa("input, select", form).forEach(function (el) {
      el.addEventListener("input", onFieldChange);
      el.addEventListener("change", onFieldChange);
    });
    updateLiq();
    syncConfirmVisibility();

    var recBtn = qs("[data-risk-recommended]", form);
    if (recBtn) {
      recBtn.addEventListener("click", function () {
        qsa("[data-rec]", form).forEach(function (el) {
          var v = el.getAttribute("data-rec");
          if (v == null) return;
          if (el.tagName === "SELECT") {
            qsa("option", el).forEach(function (opt) {
              opt.selected = opt.value === v;
            });
          } else {
            el.value = v;
          }
        });
        onFieldChange();
      });
    }

    form.addEventListener("submit", function (ev) {
      if (changeIsRisky() && confirmBox && !confirmBox.checked) {
        ev.preventDefault();
        return;
      }
      var extra = form.getAttribute("data-confirm-msg");
      if (changeIsRisky() && extra && !window.confirm(extra)) {
        ev.preventDefault();
      }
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

  /* Phones: every data table becomes stacked cards. Copy header text into
   * data-label so CSS can show "label: value" per cell (presentation only). */
  function initResponsiveTables(root) {
    qsa("table.data-table", root).forEach(function (table) {
      var heads = qsa("thead th", table).map(function (th) {
        return (th.textContent || "").trim();
      });
      if (!heads.length) return;
      table.classList.add("sp-responsive-table");
      qsa("tbody tr", table).forEach(function (tr) {
        Array.prototype.forEach.call(tr.children, function (td, i) {
          if (!td.hasAttribute("data-label") && heads[i]) td.setAttribute("data-label", heads[i]);
        });
      });
    });
  }

  // Preserve presentation state only. Hidden action targets (signal_id, CSRF,
  // confirmation tokens) and passwords/secrets must always come from fresh HTML.
  function captureUiState(root) {
    var active = document.activeElement;
    var drawer = qs("#risk-breakdown-drawer", root);
    return {
      scrollX: window.scrollX,
      scrollY: window.scrollY,
      focusId: active && root.contains(active) && active.id ? active.id : null,
      focusTable: active && root.contains(active) && active.matches(".table-filter[data-table]") ? active.dataset.table : null,
      drawerOpen: !!drawer && !drawer.hidden,
      filters: qsa(".table-filter[data-table]", root).map(function (el) {
        return { table: el.dataset.table, value: el.value };
      }),
    };
  }

  function restoreUiState(root, state) {
    if (!state || !root.isConnected) return;
    var focusEl = null;
    qsa(".table-filter[data-table]", root).forEach(function (el) {
      (state.filters || []).forEach(function (item) {
        if (el.dataset.table !== item.table) return;
        el.value = item.value;
        el.dispatchEvent(new Event("input", { bubbles: true }));
      });
      if (state.focusTable === el.dataset.table) focusEl = el;
    });
    var drawer = qs("#risk-breakdown-drawer", root);
    var button = qs("[data-risk-drawer-toggle]", root);
    if (drawer && button) {
      drawer.hidden = !state.drawerOpen;
      button.setAttribute("aria-expanded", state.drawerOpen ? "true" : "false");
    }
    if (!focusEl && state.focusId) {
      var candidate = document.getElementById(state.focusId);
      if (candidate && root.contains(candidate)) focusEl = candidate;
    }
    if (focusEl) focusEl.focus({ preventScroll: true });
    window.scrollTo(state.scrollX, state.scrollY);
  }

  function initVisibleRefresh() {
    var nodes = qsa("[data-visible-refresh]");
    if (!nodes.length) return;
    nodes.forEach(function (node) {
      if (node.dataset.refreshBound === "1") return;
      node.dataset.refreshBound = "1";
      var base = parseInt(node.getAttribute("data-refresh-interval") || "15", 10) * 1000;
      var delay = base;
      var timer = null;
      var inFlight = false;
      function schedule() {
        if (!node.isConnected) return;
        if (timer) window.clearTimeout(timer);
        if (document.hidden || document.visibilityState !== "visible") {
          timer = null;
          return;
        }
        var jitter = Math.floor(Math.random() * 400);
        timer = window.setTimeout(tick, delay + jitter);
      }
      function tick() {
        if (!node.isConnected || inFlight) return;
        if (timer) window.clearTimeout(timer);
        if (document.hidden || document.visibilityState !== "visible") {
          timer = null;
          return;
        }
        var url = node.getAttribute("data-visible-refresh");
        if (!url || url === "1") url = node.getAttribute("hx-get");
        if (!url || !window.htmx) {
          schedule();
          return;
        }
        var state = node.getAttribute("data-preserve-ui") ? captureUiState(node) : null;
        inFlight = true;
        try {
          var req = window.htmx.ajax("GET", url, { target: node, swap: node.getAttribute("hx-swap") || "innerHTML" });
          var done = function () {
            delay = base;
            inFlight = false;
            node.setAttribute("data-poll-state", "connected");
            node.setAttribute("data-last-ok-at", new Date().toISOString());
            restoreUiState(node, state);
            schedule();
          };
          var fail = function () {
            inFlight = false;
            node.setAttribute("data-poll-state", "disconnected");
            delay = Math.min(delay * 2, 60000);
            schedule();
          };
          if (req && typeof req.then === "function") req.then(done).catch(fail);
          else {
            node.addEventListener("htmx:afterSwap", done, { once: true });
            node.addEventListener("htmx:responseError", fail, { once: true });
          }
        } catch (err) {
          inFlight = false;
          delay = Math.min(delay * 2, 60000);
          schedule();
        }
      }
      node._spRefreshNow = tick;
      schedule();
    });
    qsa("[data-manual-refresh]").forEach(function (btn) {
      if (btn.dataset.bound === "1") return;
      btn.dataset.bound = "1";
      btn.addEventListener("click", function () {
        qsa("[data-visible-refresh]").forEach(function (node) {
          if (typeof node._spRefreshNow === "function") node._spRefreshNow();
        });
      });
    });
    var drawerBtn = qs("[data-risk-drawer-toggle]");
    var drawer = qs("#risk-breakdown-drawer");
    if (drawerBtn && drawer && drawerBtn.dataset.bound !== "1") {
      drawerBtn.dataset.bound = "1";
      drawerBtn.addEventListener("click", function () {
        var open = drawer.hasAttribute("hidden");
        if (open) drawer.removeAttribute("hidden");
        else drawer.setAttribute("hidden", "");
        drawerBtn.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }
  }

  function enhance() {
    var root = document;
    initKillConfirm(root);
    initTableFilters(root);
    initSortable(root);
    initResponsiveTables(root);
    initChart(document.getElementById("status-root") || root);
    initNavGroups(root);
    initNavDrawer();
    initRiskForm(root);
    initVisibleRefresh();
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
    initResponsiveTables(ev.target);
    initWizard(ev.target);
    initSimpleDashboard(ev.target);
    initRiskForm(ev.target);
    initVisibleRefresh();
    if (ev.target && (ev.target.id === "status-root" || ev.target.id === "session-pnl-chart" || qs("#pnl-chart", ev.target) || qs("#session-pnl-chart", ev.target))) {
      initChart(ev.target);
    }
  });

  // A06 / A07: CSP-clean delegated language switch, confirm dialogs, and setup venue tips
  document.addEventListener("change", function (ev) {
    var sel = ev.target && ev.target.closest ? ev.target.closest("[data-lang-select]") : null;
    if (!sel) return;
    var code = encodeURIComponent(sel.value || "");
    if (!code) return;
    if (sel.getAttribute("data-lang-select") === "post") {
      var form = sel.closest("form[data-lang-form]");
      if (form) {
        form.setAttribute("action", "/lang/" + code);
        form.submit();
        return;
      }
    }
    window.location.assign("/lang/" + code);
  });

  document.addEventListener("submit", function (ev) {
    var form = ev.target && ev.target.matches && ev.target.matches("form[data-confirm]") ? ev.target : null;
    if (!form) return;
    var msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) {
      ev.preventDefault();
    }
  });

  function initSetupVenueTips() {
    var cfgEl = document.getElementById("setup-venue-config");
    var sel = document.getElementById("exchange");
    var market = document.getElementById("market_type");
    if (!cfgEl || !sel || !market || cfgEl.dataset.bound === "1") return;
    cfgEl.dataset.bound = "1";
    var notes = {};
    try { notes = JSON.parse(cfgEl.getAttribute("data-venue-tips") || "{}"); } catch (_e) { notes = {}; }
    var box = document.getElementById("venue-tip");
    var revEx = document.getElementById("review-exchange");
    var revMkt = document.getElementById("review-market");
    var kucoinSpot = cfgEl.getAttribute("data-kucoin-spot-tip") || "";
    var kucoinSwap = cfgEl.getAttribute("data-kucoin-swap-tip") || "";
    function syncReview() {
      if (revEx) revEx.textContent = sel.value;
      if (revMkt) revMkt.textContent = market.value;
    }
    function syncTip() {
      var text = notes[sel.value] || "";
      if (sel.value === "kucoin") {
        text = market.value === "usdt_swap" ? kucoinSwap : kucoinSpot;
      }
      if (box) { box.textContent = text; box.hidden = !text; }
    }
    sel.addEventListener("change", function () { syncTip(); syncReview(); });
    market.addEventListener("change", function () { syncTip(); syncReview(); });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initSetupVenueTips);
  } else {
    initSetupVenueTips();
  }


  document.addEventListener("DOMContentLoaded", function () { localizeUtcTimestamps(document); });
  document.addEventListener("htmx:afterSwap", function (ev) { localizeUtcTimestamps(ev.target || document); });


  if (!document.documentElement.dataset.spVisibilityBound) {
    document.documentElement.dataset.spVisibilityBound = "1";
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && document.visibilityState === "visible") {
        qsa("[data-visible-refresh]").forEach(function (node) {
          if (typeof node._spRefreshNow === "function") node._spRefreshNow();
        });
      }
    });
  }

  document.addEventListener("change", function (ev) {
    var flt = ev.target && ev.target.closest ? ev.target.closest("[data-ts-filter]") : null;
    if (!flt) return;
    var val = flt.value || "all";
    qsa("[data-ts-card]").forEach(function (card) {
      var sev = card.getAttribute("data-ts-severity") || "";
      var st = card.getAttribute("data-ts-status") || "";
      var show = val === "all" || (val === "detected" ? st === "detected" : sev === val);
      card.hidden = !show;
    });
  });

})();
