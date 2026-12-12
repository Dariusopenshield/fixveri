/*
 * FIXVERI landing page enhancements. Progressive: without this file every section is fully readable,
 * both detail levels show, the demo shows the whole transcript and the ROI calculator shows the worked example.
 * CSP-safe: no eval, no inline styles (classes and the hidden attribute only), no network requests.
 */
(function () {
  "use strict";

  var root = document.documentElement;
  root.classList.add("js");

  var LEVEL_KEY = "fixveri-level";
  var LEVELS = ["simple", "technical"];

  function ready(fn) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", fn);
    } else {
      fn();
    }
  }

  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function toArray(list) {
    return Array.prototype.slice.call(list);
  }

  /* ------------------------------------------------------------------ site-wide detail level */
  function readStoredLevel() {
    try {
      var stored = window.sessionStorage.getItem(LEVEL_KEY);
      return LEVELS.indexOf(stored) >= 0 ? stored : null;
    } catch (e) {
      return null;
    }
  }

  function storeLevel(level) {
    try {
      window.sessionStorage.setItem(LEVEL_KEY, level);
    } catch (e) {
      /* storage can be unavailable (private mode, blocked); the toggle still works for this page view */
    }
  }

  function initLevel() {
    var buttons = toArray(document.querySelectorAll("[data-level-btn]"));

    function setLevel(level, remember) {
      root.setAttribute("data-level", level);
      buttons.forEach(function (btn) {
        btn.setAttribute("aria-pressed", btn.getAttribute("data-level-btn") === level ? "true" : "false");
      });
      if (remember) {
        storeLevel(level);
      }
    }

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        setLevel(btn.getAttribute("data-level-btn"), true);
      });
    });

    toArray(document.querySelectorAll("[data-level-bar]")).forEach(function (bar) {
      bar.hidden = false;
    });

    setLevel(readStoredLevel() || "simple", false);
  }

  /* ------------------------------------------------------------------ header nav scroller */
  /*
   * On narrow screens the section nav scrolls sideways, and browsers do not always scroll a partly visible
   * link into view when it gets keyboard focus. This scrolls only the nav (never the page) so the focused link,
   * its focus ring (scroll-margin) and the clear area before the fade (scroll-padding) are in view.
   * Pointer focus is left alone, so a click never moves the link out from under the pointer.
   */
  function initNavScroller() {
    var nav = document.querySelector(".site-nav");
    if (!nav) {
      return;
    }

    function px(value) {
      var n = parseFloat(value);
      return isFinite(n) ? n : 0;
    }

    function isKeyboardFocus(el) {
      try {
        return el.matches(":focus-visible");
      } catch (e) {
        return true; /* no :focus-visible support: reveal on every focus */
      }
    }

    nav.addEventListener("focusin", function (event) {
      var link = event.target;
      if (!link || link.tagName !== "A" || !isKeyboardFocus(link) || nav.scrollWidth <= nav.clientWidth) {
        return;
      }
      var navStyle = window.getComputedStyle(nav);
      var linkStyle = window.getComputedStyle(link);
      var box = nav.getBoundingClientRect();
      var rect = link.getBoundingClientRect();
      /* Fractional edges from the box (clientWidth is rounded); the nav has no visible scrollbar. */
      var viewLeft = box.left + px(navStyle.borderLeftWidth) + px(navStyle.scrollPaddingLeft);
      var viewRight = box.right - px(navStyle.borderRightWidth) - px(navStyle.scrollPaddingRight);
      var left = rect.left - px(linkStyle.scrollMarginLeft);
      var right = rect.right + px(linkStyle.scrollMarginRight);
      var delta = 0;
      if (left < viewLeft || right - left > viewRight - viewLeft) {
        delta = left - viewLeft;
      } else if (right > viewRight) {
        delta = right - viewRight;
      }
      if (Math.abs(delta) < 0.01) {
        return;
      }
      /* Browsers round the scroll position to whole pixels; round toward the side being revealed. */
      var target = delta > 0 ? Math.ceil(nav.scrollLeft + delta) : Math.floor(nav.scrollLeft + delta);
      if (typeof nav.scrollTo === "function") {
        nav.scrollTo({ left: target, behavior: prefersReducedMotion() ? "auto" : "smooth" });
      } else {
        nav.scrollLeft = target;
      }
    });
  }

  /* ------------------------------------------------------------------ copy buttons */
  function initCopy() {
    toArray(document.querySelectorAll("[data-copy-group]")).forEach(function (group) {
      var btn = group.querySelector("[data-copy-target]");
      var status = group.querySelector("[data-copy-status]");
      var target = btn ? document.getElementById(btn.getAttribute("data-copy-target")) : null;
      if (!btn || !status || !target) {
        return;
      }
      var text = target.textContent.trim();
      /* Preview builds show "registration pending" instead of a real value: nothing worth copying. */
      if (text === "" || /registration pending/i.test(text)) {
        return;
      }
      group.hidden = false;
      btn.addEventListener("click", function () {
        function selectFallback() {
          var range = document.createRange();
          range.selectNodeContents(target);
          var sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          status.textContent = "Selected. Use your device's copy command.";
        }
        if (navigator.clipboard && window.isSecureContext) {
          navigator.clipboard.writeText(target.textContent).then(function () {
            status.textContent = "Copied to the clipboard.";
          }, selectFallback);
        } else {
          selectFallback();
        }
      });
    });
  }

  /* ------------------------------------------------------------------ demo stepper */
  function initDemo() {
    var demo = document.querySelector("[data-demo]");
    if (!demo) {
      return;
    }
    var turns = toArray(demo.querySelectorAll(".turn[data-step]"));
    var total = turns.length;
    var toolbar = demo.querySelector("[data-demo-toolbar]");
    var controls = demo.querySelector("[data-demo-controls]");
    var nextBtn = demo.querySelector("[data-demo-next]");
    var restartBtn = demo.querySelector("[data-demo-restart]");
    var done = demo.querySelector("[data-demo-done]");
    var progress = demo.querySelector("[data-demo-progress]");
    var announcer = demo.querySelector("[data-demo-announce]");
    var labels = ["demo", "confirm", "prompt C5", "fix demo", "retest", "confirm (retest)"];
    var current = 1;

    function bringIntoView(turn) {
      var rect = turn.getBoundingClientRect();
      var controlsTop = controls.getBoundingClientRect().top;
      var viewBottom = Math.min(window.innerHeight, controlsTop);
      /* Only scroll when part of the new turn is off screen or hidden behind the controls bar. */
      if (rect.top < 0 || rect.bottom > viewBottom) {
        turn.scrollIntoView({ block: "start", behavior: prefersReducedMotion() ? "auto" : "smooth" });
      }
    }

    function render(isNew) {
      turns.forEach(function (turn, i) {
        turn.hidden = i >= current;
        turn.classList.toggle("is-new", Boolean(isNew) && i === current - 1);
      });
      var finished = current >= total;
      nextBtn.hidden = finished;
      done.hidden = !finished;
      progress.textContent = "Step " + current + " of " + total + ": " + (labels[current - 1] || "");
      if (isNew) {
        var turn = turns[current - 1];
        announcer.textContent =
          "Step " + current + " of " + total + ". " + (turn.getAttribute("data-announce") || "");
        bringIntoView(turn);
      } else {
        announcer.textContent = "";
      }
    }

    nextBtn.addEventListener("click", function () {
      if (current < total) {
        current += 1;
        render(true);
        if (current >= total) {
          restartBtn.focus();
        }
      }
    });

    restartBtn.addEventListener("click", function () {
      current = 1;
      render(false);
      var first = turns[0];
      if (first) {
        bringIntoView(first);
      }
      nextBtn.focus();
    });

    toolbar.hidden = false;
    controls.hidden = false;
    render(false);
  }

  /* ------------------------------------------------------------------ ROI calculator */
  function initRoi() {
    var form = document.querySelector("[data-roi]");
    if (!form) {
      return;
    }
    var fields = {
      h: form.querySelector("#roi-h"),
      r: form.querySelector("#roi-r"),
      s: form.querySelector("#roi-s"),
      c: form.querySelector("#roi-c"),
      a: form.querySelector("#roi-a")
    };
    var plan = form.querySelector("#roi-plan");
    var out = {};
    toArray(document.querySelectorAll("[data-out]")).forEach(function (el) {
      out[el.getAttribute("data-out")] = el;
    });
    var state = document.querySelector("[data-roi-state]");
    var announcer = document.querySelector("[data-roi-announce]");
    var announceTimer = null;
    var DEFAULTS = { h: "8", r: "40", s: "50", c: "29", a: "0" };

    function setError(input, message) {
      var err = form.querySelector('[data-error-for="' + input.id + '"]');
      if (message) {
        input.setAttribute("aria-invalid", "true");
        err.textContent = message;
        err.hidden = false;
      } else {
        input.removeAttribute("aria-invalid");
        err.textContent = "";
        err.hidden = true;
      }
    }

    function read(key) {
      var input = fields[key];
      var raw = String(input.value).trim();
      if (raw === "") {
        setError(input, "Enter a number.");
        return null;
      }
      var value = Number(raw);
      if (!isFinite(value)) {
        setError(input, "Enter a number.");
        return null;
      }
      if (value < 0) {
        setError(input, "Use zero or more; negative values are not allowed.");
        return null;
      }
      if (key === "s" && value > 100) {
        setError(input, "Use a share between 0 and 100.");
        return null;
      }
      setError(input, "");
      return value;
    }

    /* Round half away from zero at d decimals, working on a scaled value to avoid 0.725 -> 0.72. */
    function round(value, d) {
      var f = Math.pow(10, d);
      var scaled = value * f;
      var r = Math.round(Math.abs(scaled) + 1e-9) / f;
      return value < 0 ? -r : r;
    }

    function trimNumber(value, d) {
      var r = round(value, d);
      return r.toLocaleString("en-GB", { minimumFractionDigits: 0, maximumFractionDigits: d });
    }

    function money(value) {
      var r = round(value, 2);
      var whole = Math.abs(r - Math.round(r)) < 1e-9;
      var text = Math.abs(r).toLocaleString("en-GB", {
        minimumFractionDigits: whole ? 0 : 2,
        maximumFractionDigits: whole ? 0 : 2
      });
      return (r < 0 ? "−£" : "£") + text;
    }

    function hours(value) {
      var t = trimNumber(value, 2);
      return t + (round(value, 2) === 1 ? " hour" : " hours");
    }

    /* One short live sentence after typing pauses, instead of re-reading every value on each keystroke. */
    function announce(message) {
      if (!announcer) {
        return;
      }
      window.clearTimeout(announceTimer);
      announceTimer = window.setTimeout(function () {
        announcer.textContent = message;
      }, 500);
    }

    function blank() {
      Object.keys(out).forEach(function (k) {
        out[k].textContent = "—";
      });
      state.textContent = "fix the highlighted inputs to see a result";
    }

    function isDefault() {
      return Object.keys(DEFAULTS).every(function (k) {
        return String(fields[k].value).trim() === DEFAULTS[k];
      });
    }

    function compute(userChange) {
      var H = read("h");
      var r = read("r");
      var sPct = read("s");
      var C = read("c");
      var A = read("a");
      if (H === null || r === null || sPct === null || C === null || A === null) {
        blank();
        if (userChange) {
          announce("Illustrative result unavailable: fix the highlighted inputs.");
        }
        return;
      }
      var s = sPct / 100;
      var recovered = H * s;
      var value = recovered * r;
      var cost = C + A;
      var net = value - cost;

      out.hours.textContent = hours(recovered);
      out.value.textContent = money(value);
      out.net.textContent = money(net);
      if (cost === 0) {
        out.roi.textContent = "N/A";
      } else {
        var roi = Math.round((100 * net) / cost);
        out.roi.textContent = roi.toLocaleString("en-GB") + "%";
      }
      if (r === 0) {
        out.breakeven.textContent = "N/A";
      } else {
        /* scale before dividing so (29 * 100) / 40 = 72.5 rounds to 73 */
        var be = Math.round((cost * 100) / r + 1e-9) / 100;
        out.breakeven.textContent = hours(be);
      }
      state.textContent = isDefault()
        ? "worked example with the default assumptions"
        : "your edited assumptions";
      if (userChange) {
        announce(
          "Illustrative ROI " + out.roi.textContent + ", break-even " + out.breakeven.textContent +
            ". Not a measured saving."
        );
      }
    }

    function onUserChange() {
      compute(true);
    }

    plan.addEventListener("change", function () {
      if (plan.value !== "custom") {
        fields.c.value = plan.value;
      } else {
        fields.c.focus();
      }
      compute(true);
    });

    fields.c.addEventListener("input", function () {
      var match = toArray(plan.options).some(function (opt) {
        if (opt.value !== "custom" && opt.value === String(fields.c.value).trim()) {
          plan.value = opt.value;
          return true;
        }
        return false;
      });
      if (!match) {
        plan.value = "custom";
      }
    });

    Object.keys(fields).forEach(function (k) {
      fields[k].addEventListener("input", onUserChange);
    });

    /* form-action is 'none' in the CSP: never submit, and keep Enter harmless */
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      compute(true);
    });
    form.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && event.target && event.target.tagName === "INPUT") {
        event.preventDefault();
        compute(true);
      }
    });

    compute(false);
  }

  ready(function () {
    if (prefersReducedMotion()) {
      root.classList.add("reduced-motion");
    }
    initLevel();
    initNavScroller();
    initCopy();
    initDemo();
    initRoi();
  });
})();
