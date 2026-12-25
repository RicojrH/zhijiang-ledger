(function () {
  "use strict";

  const STORAGE_KEY = "zj_ledger_tour_v1_done";
  const MOBILE_QUERY = "(max-width: 640px)";

  function isMobile() {
    return Boolean(window.matchMedia && window.matchMedia(MOBILE_QUERY).matches);
  }

  function hasSeenTour() {
    try {
      return localStorage.getItem(STORAGE_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function markTourSeen() {
    try {
      localStorage.setItem(STORAGE_KEY, "1");
    } catch (_) {}
  }

  function isElementVisible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }

  function resolveTargetElements(target) {
    if (!target) return [];
    const list = typeof target === "function" ? target() : target;
    const items = Array.isArray(list) ? list : [list];
    const resolved = [];
    for (const item of items) {
      if (!item) continue;
      const el = typeof item === "string" ? document.querySelector(item) : item;
      if (isElementVisible(el)) resolved.push(el);
    }
    return resolved;
  }

  function getUnionRect(elements) {
    if (!elements.length) return null;
    let left = Infinity;
    let top = Infinity;
    let right = -Infinity;
    let bottom = -Infinity;
    for (const el of elements) {
      const r = el.getBoundingClientRect();
      if (r.left < left) left = r.left;
      if (r.top < top) top = r.top;
      if (r.right > right) right = r.right;
      if (r.bottom > bottom) bottom = r.bottom;
    }
    if (!Number.isFinite(left) || right <= left || bottom <= top) return null;
    return {
      left,
      top,
      right,
      bottom,
      width: right - left,
      height: bottom - top,
    };
  }

  function isFixedOrSticky(el) {
    let cur = el;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const pos = window.getComputedStyle(cur).position;
      if (pos === "fixed" || pos === "sticky") return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function getHeaderHeight() {
    const header = document.querySelector(".site-header");
    if (!header) return 68;
    const rect = header.getBoundingClientRect();
    return Math.max(52, Math.ceil(rect.bottom));
  }

  function closeOpenOverlays() {
    const modalPairs = [
      ["qaModal", "closeQaModalBtn"],
      ["changelogModal", "closeChangelogModalBtn"],
      ["aboutModal", "closeAboutModalBtn"],
      ["feedbackModal", "closeFeedbackModalBtn"],
      ["mobileFilterModal", "closeMobileFilterBtn"],
      ["detailModal", "closeModalBtn"],
    ];
    for (const [modalId, closeId] of modalPairs) {
      const m = document.getElementById(modalId);
      if (m && !m.classList.contains("hidden")) {
        document.getElementById(closeId)?.click();
      }
    }
  }

  function hasAnyBlockingModalOpen() {
    const ids = ["detailModal", "qaModal", "changelogModal", "aboutModal", "feedbackModal", "mobileFilterModal"];
    return ids.some((id) => {
      const el = document.getElementById(id);
      return Boolean(el && !el.classList.contains("hidden"));
    });
  }

  function ensureMobileItemsTab() {
    if (!isMobile()) return;
    if (document.body.dataset.mobileTab === "boards") {
      document.querySelector('#mobileTabBar [data-mobile-tab="items"]')?.click();
    }
  }

  function buildSteps() {
    const mobile = isMobile();
    const steps = [];

    steps.push({
      id: "welcome",
      kicker: "欢迎使用 · 新手引导",
      title: "30 秒上手枝江记账本",
      desc: "收录嘉然、贝拉、乃琳、向晚、心宜、思诺直播中答应的歌曲、舞蹈、企划等各类「已记账」约定，追踪原话切片与还债成果。",
      chips: ["完全免费 · 无广告", "与字幕检索互通", "支持电脑与手机端"],
      target: null,
      showQaLink: true,
    });

    steps.push({
      id: "status-search",
      kicker: mobile ? "搜索与抽屉筛选" : "状态与检索",
      title: mobile ? "搜索账目与底部抽屉筛选" : "切换状态、关键词检索与排序",
      desc: mobile
        ? "上方搜索框支持按歌名、原因、原话或 BV 号检索；点击右侧「筛选」按钮可在底部抽屉选择品类、排序、年份与每页条数。"
        : "左侧标签按「欠着 / 练习中 / 已还债 / 部分还债 / 已鸽」切换；右侧支持按歌名、原因、原话或 BV 号搜索（按 / 键快速聚焦），并可按年份、排序与每页条数浏览。",
      chips: mobile ? ["搜歌名 / 原话 / BV", "底部抽屉筛选"] : ["按 / 快速聚焦搜索", "年份与排序组合"],
      target: mobile ? ".toolbar-controls" : ".toolbar-primary",
      placement: "bottom",
      beforeEnter: ensureMobileItemsTab,
    });

    steps.push({
      id: "members-cats",
      kicker: mobile ? "成员与状态" : "成员与品类",
      title: mobile ? "左右滑动切换成员与还债状态" : "按成员应援色与品类精准筛选",
      desc: mobile
        ? "成员条与状态条均支持左右滑动切换：选择成员自动匹配对应应援色（可勾选「显示更多人物」查看向晚），下方状态条可一键筛选「欠着 / 练习中 / 已还债 / 部分还债 / 已鸽」。"
        : "点击成员按钮可按对应应援色快速切换筛选，右侧可叠加按歌曲、舞蹈、企划等品类缩小范围；需要查看向晚时可勾选「显示更多人物」。",
      chips: mobile ? ["专属应援主题色", "5 种履约状态"] : ["专属应援主题色", "多品类组合筛选"],
      target: mobile ? ["#memberChips", "#statusTabs"] : ".toolbar-secondary",
      placement: "bottom",
      beforeEnter: ensureMobileItemsTab,
    });

    steps.push({
      id: "ledger-card",
      kicker: "账目明细与纠错",
      title: "点击卡片看时间线与实时字幕",
      desc: "每张卡片展示记账原因、主播原话与还债证据；点击卡片可展开立账与催账完整时间线、同步读取《枝江字幕检索》前后上下文，一键空降 B 站原片，发现错漏还可点「有错误？点这里纠正」或「+ 补充漏记」。",
      chips: ["立账/催账时间线", "实时字幕上下文", "一键纠错与补录"],
      target: () => document.querySelector("#ledgerGrid .ledger-card") || document.getElementById("resultsSection"),
      placement: "bottom",
      beforeEnter: ensureMobileItemsTab,
    });

    if (mobile) {
      steps.push({
        id: "mobile-boards-tab",
        kicker: "统计看板",
        title: "底部一键切换「进度与老账」",
        desc: "点击底部导航栏的「进度与老账」，即可查看全站综合履约率、每位成员的应援色还账进度条，以及按拖欠天数排行的「陈年老账榜」。",
        chips: ["成员应援色进度条", "陈年老账榜"],
        target: "#mobileTabBar",
        placement: "top",
      });
    } else {
      steps.push({
        id: "desktop-boards",
        kicker: "统计看板",
        title: "还账进度总览与陈年老账榜",
        desc: "页面下方实时展示全站综合履约率与每位成员的还账进度（应援色为已还债、白色为未还，点击卡片可直接筛选）；右侧「陈年老账榜」按立账至今的天数排行，支持展开全部。",
        chips: ["点击成员卡筛选", "陈年老账榜"],
        target: [".boards-head", ".overall-progress-card"],
        placement: "top",
      });
    }

    steps.push({
      id: "help-entry",
      kicker: "使用帮助与联动",
      title: "随时在「使用帮助」重看本引导",
      desc: "顶栏「使用帮助」合并了新手引导与常见 Q&A，随时点击即可在弹窗顶部重新查看引导或了解状态界定；点击顶栏「字幕检索」可一键前往《枝江字幕检索》搜全量回放台词。",
      chips: ["顶栏随时重看", "合并 Q&A 说明", "联动枝江字幕检索"],
      target: "#qaBtn",
      placement: "bottom",
      beforeEnter: () => {
        ensureMobileItemsTab();
        if (window.scrollY > 40) {
          window.scrollTo({ top: 0, behavior: "smooth" });
        }
      },
    });

    return steps;
  }

  let rootEl = null;
  let spotlightEl = null;
  let cardEl = null;
  let activeSteps = [];
  let currentIndex = -1;
  let isOpen = false;
  let rafId = 0;
  let closeTimer = 0;
  let autoStarted = false;

  function ensureDom() {
    if (rootEl) return;
    rootEl = document.createElement("div");
    rootEl.className = "zj-tour-root";
    rootEl.setAttribute("role", "dialog");
    rootEl.setAttribute("aria-modal", "true");
    rootEl.setAttribute("aria-labelledby", "zjTourTitle");
    rootEl.innerHTML = `
      <div class="zj-tour-blocker" data-tour-blocker></div>
      <div class="zj-tour-spotlight" aria-hidden="true"></div>
      <div class="zj-tour-card" tabindex="-1">
        <div class="zj-tour-spectrum" aria-hidden="true"></div>
        <div class="zj-tour-inner">
          <div class="zj-tour-head">
            <div class="zj-tour-badge-row">
              <span class="zj-tour-step-pill" data-tour-step-pill>1 / 6</span>
              <span class="zj-tour-kicker" data-tour-kicker></span>
            </div>
            <button type="button" class="zj-tour-close" data-tour-close aria-label="关闭功能引导" title="关闭（Esc）">×</button>
          </div>
          <h3 class="zj-tour-title" id="zjTourTitle" data-tour-title></h3>
          <p class="zj-tour-desc" data-tour-desc></p>
          <div class="zj-tour-chips" data-tour-chips></div>
          <button type="button" class="zj-tour-extra-link hidden" data-tour-open-qa>想了解状态界定与收录说明？查看 Q&amp;A ›</button>
          <div class="zj-tour-foot">
            <div class="zj-tour-dots" data-tour-dots role="tablist" aria-label="引导步骤"></div>
            <div class="zj-tour-actions">
              <button type="button" class="zj-tour-btn zj-tour-btn-skip" data-tour-skip>跳过</button>
              <button type="button" class="zj-tour-btn" data-tour-prev>上一步</button>
              <button type="button" class="zj-tour-btn zj-tour-btn-primary" data-tour-next>下一步</button>
            </div>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(rootEl);
    spotlightEl = rootEl.querySelector(".zj-tour-spotlight");
    cardEl = rootEl.querySelector(".zj-tour-card");

    rootEl.querySelector("[data-tour-close]").addEventListener("click", () => close(true));
    rootEl.querySelector("[data-tour-skip]").addEventListener("click", () => close(true));
    rootEl.querySelector("[data-tour-prev]").addEventListener("click", () => goTo(currentIndex - 1));
    rootEl.querySelector("[data-tour-next]").addEventListener("click", () => {
      if (currentIndex >= activeSteps.length - 1) close(true);
      else goTo(currentIndex + 1);
    });
    rootEl.querySelector("[data-tour-open-qa]").addEventListener("click", () => {
      close(true);
      setTimeout(() => document.getElementById("qaBtn")?.click(), 180);
    });
  }

  function scrollTargetIntoView(elements) {
    if (!elements.length) return;
    if (elements.some((el) => isFixedOrSticky(el))) return;
    const rect = getUnionRect(elements);
    if (!rect) return;
    const vh = window.innerHeight;
    const headerH = getHeaderHeight();
    const mobile = isMobile();
    const topSafe = headerH + 16;
    const bottomSafe = mobile ? Math.min(265, Math.round(vh * 0.44)) : 120;
    const visibleH = Math.max(120, vh - topSafe - bottomSafe);

    if (rect.top >= topSafe && rect.bottom <= vh - bottomSafe) return;

    let targetScrollY = window.scrollY + rect.top - topSafe;
    if (!mobile && rect.height < visibleH) {
      targetScrollY = window.scrollY + rect.top - Math.max(topSafe, (vh - rect.height) * 0.28);
    }
    targetScrollY = Math.max(0, targetScrollY);
    window.scrollTo({ top: targetScrollY, behavior: "smooth" });
  }

  function clampSpotRect(raw, pad) {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const left = Math.max(4, raw.left - pad);
    const top = Math.max(4, raw.top - pad);
    const right = Math.min(vw - 4, raw.right + pad);
    const bottom = Math.min(vh - 4, raw.bottom + pad);
    return {
      left,
      top,
      right,
      bottom,
      width: Math.max(24, right - left),
      height: Math.max(24, bottom - top),
    };
  }

  function positionOverlay() {
    if (!isOpen || !rootEl || !cardEl) return;
    const step = activeSteps[currentIndex];
    if (!step) return;

    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const mobile = isMobile();
    const elements = resolveTargetElements(step.target);
    const rawRect = getUnionRect(elements);

    cardEl.classList.remove("is-mobile-bottom", "is-mobile-top");

    if (!rawRect) {
      rootEl.classList.remove("has-target");
      rootEl.classList.add("is-centered");
      const cardRect = cardEl.getBoundingClientRect();
      const left = Math.max(16, Math.round((vw - cardRect.width) / 2));
      const top = Math.max(16, Math.round((vh - cardRect.height) / 2));
      cardEl.style.left = `${left}px`;
      cardEl.style.top = `${top}px`;
      cardEl.style.bottom = "";
      return;
    }

    rootEl.classList.remove("is-centered");
    rootEl.classList.add("has-target");

    const pad = mobile ? 5 : 7;
    const spot = clampSpotRect(rawRect, pad);
    spotlightEl.style.left = `${Math.round(spot.left)}px`;
    spotlightEl.style.top = `${Math.round(spot.top)}px`;
    spotlightEl.style.width = `${Math.round(spot.width)}px`;
    spotlightEl.style.height = `${Math.round(spot.height)}px`;

    if (mobile) {
      const dockTop = spot.bottom > vh - 140 && spot.top > vh * 0.45;
      cardEl.classList.add(dockTop ? "is-mobile-top" : "is-mobile-bottom");
      cardEl.style.left = "";
      cardEl.style.top = "";
      cardEl.style.bottom = "";
      return;
    }

    const cardRect = cardEl.getBoundingClientRect();
    const cw = cardRect.width || 376;
    const ch = cardRect.height || 210;
    const gap = 14;
    const margin = 16;

    const candidates = {
      bottom: {
        ok: spot.bottom + gap + ch <= vh - margin,
        top: spot.bottom + gap,
        left: spot.left + (spot.width - cw) / 2,
      },
      top: {
        ok: spot.top - gap - ch >= margin,
        top: spot.top - gap - ch,
        left: spot.left + (spot.width - cw) / 2,
      },
      right: {
        ok: spot.right + gap + cw <= vw - margin,
        top: spot.top + (spot.height - ch) / 2,
        left: spot.right + gap,
      },
      left: {
        ok: spot.left - gap - cw >= margin,
        top: spot.top + (spot.height - ch) / 2,
        left: spot.left - gap - cw,
      },
    };

    const pref = step.placement || "bottom";
    const order = [pref, "bottom", "top", "right", "left"];
    let chosen = null;
    for (const dir of order) {
      if (candidates[dir] && candidates[dir].ok) {
        chosen = candidates[dir];
        break;
      }
    }
    if (!chosen) {
      const spaceBelow = vh - spot.bottom;
      const spaceAbove = spot.top;
      chosen = spaceBelow >= spaceAbove
        ? { top: Math.min(vh - ch - margin, spot.bottom + gap), left: spot.left + (spot.width - cw) / 2 }
        : { top: Math.max(margin, spot.top - gap - ch), left: spot.left + (spot.width - cw) / 2 };
    }

    const finalLeft = Math.max(margin, Math.min(vw - cw - margin, Math.round(chosen.left)));
    const finalTop = Math.max(margin, Math.min(vh - ch - margin, Math.round(chosen.top)));
    cardEl.style.left = `${finalLeft}px`;
    cardEl.style.top = `${finalTop}px`;
    cardEl.style.bottom = "";
  }

  function schedulePosition() {
    if (!isOpen) return;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = requestAnimationFrame(() => {
      rafId = 0;
      positionOverlay();
    });
  }

  function renderStep(index) {
    const step = activeSteps[index];
    if (!step) return;
    currentIndex = index;

    if (typeof step.beforeEnter === "function") {
      try { step.beforeEnter(); } catch (_) {}
    }

    rootEl.querySelector("[data-tour-step-pill]").textContent = `${index + 1} / ${activeSteps.length}`;
    rootEl.querySelector("[data-tour-kicker]").textContent = step.kicker || "";
    rootEl.querySelector("[data-tour-title]").textContent = step.title || "";
    rootEl.querySelector("[data-tour-desc]").textContent = step.desc || "";

    const chipsEl = rootEl.querySelector("[data-tour-chips]");
    chipsEl.innerHTML = (step.chips || [])
      .map((c) => `<span class="zj-tour-chip">${c}</span>`)
      .join("");
    chipsEl.classList.toggle("hidden", !(step.chips && step.chips.length));

    const qaLink = rootEl.querySelector("[data-tour-open-qa]");
    qaLink.classList.toggle("hidden", !step.showQaLink);

    const dotsEl = rootEl.querySelector("[data-tour-dots]");
    dotsEl.innerHTML = activeSteps
      .map((s, i) => `<button type="button" class="zj-tour-dot ${i === index ? "is-active" : ""}" data-tour-dot="${i}" aria-label="第 ${i + 1} 步：${s.title}"></button>`)
      .join("");
    dotsEl.querySelectorAll("[data-tour-dot]").forEach((dot) => {
      dot.addEventListener("click", () => goTo(Number(dot.dataset.tourDot)));
    });

    const isFirst = index === 0;
    const isLast = index === activeSteps.length - 1;
    rootEl.querySelector("[data-tour-prev]").classList.toggle("hidden", isFirst);
    rootEl.querySelector("[data-tour-skip]").classList.toggle("hidden", isLast);
    rootEl.querySelector("[data-tour-next]").textContent = isFirst ? "开始引导" : (isLast ? "开始翻账本" : "下一步");

    const elements = resolveTargetElements(step.target);
    scrollTargetIntoView(elements);
    positionOverlay();
    setTimeout(schedulePosition, 120);
    setTimeout(schedulePosition, 340);
  }

  function goTo(index) {
    if (!isOpen) return;
    const nextIdx = Math.max(0, Math.min(activeSteps.length - 1, index));
    renderStep(nextIdx);
  }

  function onKeyDown(e) {
    if (!isOpen) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopImmediatePropagation();
      close(true);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      if (currentIndex >= activeSteps.length - 1) close(true);
      else goTo(currentIndex + 1);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      if (currentIndex > 0) goTo(currentIndex - 1);
    }
  }

  function start() {
    closeOpenOverlays();
    ensureDom();
    if (closeTimer) {
      clearTimeout(closeTimer);
      closeTimer = 0;
    }
    activeSteps = buildSteps();
    if (!activeSteps.length) return;
    isOpen = true;
    rootEl.classList.remove("hidden", "is-closing");
    renderStep(0);
    requestAnimationFrame(() => {
      if (isOpen && rootEl) rootEl.classList.add("is-open");
      cardEl?.focus?.({ preventScroll: true });
    });
    window.addEventListener("scroll", schedulePosition, { passive: true });
    window.addEventListener("resize", schedulePosition, { passive: true });
    document.addEventListener("keydown", onKeyDown, true);
  }

  function close(saveSeen) {
    if (!isOpen || !rootEl) return;
    if (saveSeen !== false) markTourSeen();
    isOpen = false;
    window.removeEventListener("scroll", schedulePosition);
    window.removeEventListener("resize", schedulePosition);
    document.removeEventListener("keydown", onKeyDown, true);
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    rootEl.classList.remove("is-open");
    rootEl.classList.add("is-closing");
    closeTimer = setTimeout(() => {
      if (!isOpen && rootEl) {
        rootEl.classList.add("hidden");
        rootEl.classList.remove("is-closing", "has-target", "is-centered");
      }
      closeTimer = 0;
    }, 210);
  }

  function bindEntryButtons() {
    const startFromHelp = (e) => {
      if (e) e.preventDefault();
      start();
    };
    document.getElementById("footerHelpTourBtn")?.addEventListener("click", startFromHelp);
    document.getElementById("qaReplayTourBtn")?.addEventListener("click", startFromHelp);
  }

  function maybeAutoStart() {
    if (autoStarted) return;
    autoStarted = true;
    let forceTour = false;
    let isDeepLink = false;
    try {
      const sp = new URLSearchParams(window.location.search);
      forceTour = sp.get("tour") === "1";
      isDeepLink = Boolean((sp.get("item") || "").trim());
    } catch (_) {}

    if (!forceTour && (hasSeenTour() || isDeepLink)) return;

    let attempts = 0;
    const waitAndLaunch = () => {
      if (isOpen || hasAnyBlockingModalOpen()) return;
      const hasCards = Boolean(document.querySelector("#ledgerGrid .ledger-card"));
      if (hasCards || attempts >= 8) {
        start();
        return;
      }
      attempts += 1;
      setTimeout(waitAndLaunch, 180);
    };
    setTimeout(waitAndLaunch, 420);
  }

  window.ZJTour = {
    start,
    close,
    isOpen: () => isOpen,
    reset: () => {
      try { localStorage.removeItem(STORAGE_KEY); } catch (_) {}
    },
  };

  document.addEventListener("DOMContentLoaded", () => {
    bindEntryButtons();
    maybeAutoStart();
  });
})();
