/* 枝江记账本 — 清爽公开站交互逻辑（结果置顶、成员主题色进度条、URL 同步、零后台入口） */

(function () {
  const CFG = window.LEDGER_CONFIG || { API_BASE: "", STATIC_SNAPSHOT_URL: "./data/ledger_snapshot.json" };

  function apiUrl(subPath) {
    const clean = subPath.replace(/^\/+/, "");
    const base = (CFG.API_BASE || "").trim().replace(/\/+$/, "");
    if (base && base !== "static") return `${base}/${clean}`;
    return `./${clean}`;
  }

  function resolveCorpusSiteUrl(metaSiteUrl) {
    const explicit = (CFG.CORPUS_SITE_URL || metaSiteUrl || "").trim();
    if (explicit) return explicit;
    if ((location.hostname === "127.0.0.1" || location.hostname === "localhost") && location.port === "8010") {
      return `${location.protocol}//${location.hostname}:8000/`;
    }
    return "/";
  }

  function buildCorpusSessionUrl(bvid) {
    const base = resolveCorpusSiteUrl(STATE.meta?.site?.corpus_site_url);
    if (!bvid) return base;
    const sep = base.includes("?") ? "&" : "?";
    return `${base}${sep}bvid=${encodeURIComponent(bvid)}`;
  }

  function buildBiliJump(bvid, page, startSec, fallbackUrl) {
    const bv = (bvid || "").trim();
    if (!bv) return { href: fallbackUrl || "", copyUrl: fallbackUrl || "" };
    const pg = Number(page || 1);
    const sec = Math.max(0, Math.floor(Number(startSec || 0)));
    const qsParts = [];
    if (pg > 1) qsParts.push(`p=${pg}`);
    if (sec > 0) qsParts.push(`t=${Math.max(0, sec - 2)}`);
    const qs = qsParts.length ? `?${qsParts.join("&")}` : "";
    const desktopUrl = `https://www.bilibili.com/video/${bv}/${qs}`;
    const isMobile = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || "");
    return { href: isMobile ? `https://m.bilibili.com/video/${bv}${qs}` : desktopUrl, copyUrl: desktopUrl };
  }

  function buildItemShareUrl(itemId) {
    const u = new URL(location.href);
    u.searchParams.set("item", String(itemId));
    return u.toString();
  }

  function smoothScrollToEl(el) {
    if (!el) return;
    const y = el.getBoundingClientRect().top + window.scrollY - 72;
    window.scrollTo({ top: Math.max(0, y), behavior: "smooth" });
  }

  const STATE = {
    mode: "api",
    staticData: null,
    meta: null,
    stats: null,
    announcements: [],
    announcementsExpanded: false,
    showMoreMembers: false,
    items: [],
    total: 0,
    openItemId: null,
    detailItem: null,
    feedback: {
      enabled: CFG.ENABLE_FEEDBACK === true,
      bilibiliUid: String(CFG.BILIBILI_UID || "").replace(/\D+/g, ""),
    },
    filters: {
      member: "",
      category: "",
      status: "",
      year: "",
      q: "",
      sort: "newest",
      page: 1,
      pageSize: 20,
    },
  };

  const KNOWN_MEMBERS = new Set(["嘉然", "贝拉", "乃琳", "向晚", "心宜", "思诺", "全员"]);
  const EXTRA_MEMBERS = new Set(["向晚"]);
  const STATUS_LABEL = { owed: "欠着", in_progress: "练习中", fulfilled: "已还债", partial: "部分还债", cancelled: "已鸽" };
  const FULFILL_TYPE_LABEL = { official_video: "正式投稿", live_replay: "直播现场", clip: "精选切片", post: "动态 / 其它" };
  const MENTION_TYPE_LABEL = { origin: "首次记账", remind: "催账 / 重提", progress: "进度更新" };
  const STRENGTH_LABEL = { firm: "郑重承诺", casual: "口头记账", tease: "弹幕记账" };
  const STRENGTH_TITLE = { firm: "郑重立 Flag", casual: "口头记账", tease: "弹幕记账" };
  const SHORT_CAT = { song: "歌曲", dance: "舞蹈", stream_plan: "企划", other: "其它" };

  let toastTimer = null;
  let toastHideTimer = null;
  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    clearTimeout(toastTimer);
    clearTimeout(toastHideTimer);
    el.textContent = msg;
    el.classList.remove("is-closing", "hidden");
    toastTimer = setTimeout(() => {
      if (prefersReducedMotion()) {
        el.classList.add("hidden");
        return;
      }
      el.classList.add("is-closing");
      toastHideTimer = setTimeout(() => {
        el.classList.remove("is-closing");
        el.classList.add("hidden");
      }, 150);
    }, 2200);
  }

  function openModalAnimated(modalEl) {
    if (!modalEl) return;
    clearTimeout(modalEl._closeTimer);
    modalEl.classList.remove("is-closing", "hidden");
    const sheet = modalEl.querySelector(".modal-sheet, .modal-card");
    if (sheet) {
      sheet.style.transform = "";
      sheet.style.transition = "";
      sheet.style.animation = "";
    }
    modalEl.style.opacity = "";
    modalEl.style.transition = "";
    syncModalBodyLock();
  }

  function closeModalAnimated(modalEl, immediate, onClosed) {
    if (!modalEl || modalEl.classList.contains("hidden")) {
      if (typeof onClosed === "function") onClosed();
      return;
    }
    if (modalEl.classList.contains("is-closing") && !immediate) return;
    clearTimeout(modalEl._closeTimer);
    if (immediate || prefersReducedMotion()) {
      modalEl.classList.remove("is-closing");
      modalEl.classList.add("hidden");
      syncModalBodyLock();
      if (typeof onClosed === "function") onClosed();
      return;
    }
    modalEl.classList.add("is-closing");
    syncModalBodyLock();
    const delay = isMobileViewport() ? 165 : 155;
    modalEl._closeTimer = setTimeout(() => {
      modalEl.classList.remove("is-closing");
      modalEl.classList.add("hidden");
      syncModalBodyLock();
      if (typeof onClosed === "function") onClosed();
    }, delay);
  }

  function attachSheetSwipeDismiss(backdropEl, cardSelector, scrollSelector, onClose) {
    if (!backdropEl) return;
    const card = backdropEl.querySelector(cardSelector);
    if (!card) return;
    let startY = 0;
    let startTime = 0;
    let currentDy = 0;
    let dragging = false;

    const resetStyles = () => {
      card.style.transform = "";
      card.style.transition = "";
      backdropEl.style.opacity = "";
      backdropEl.style.transition = "";
    };

    card.addEventListener("touchstart", (e) => {
      if (!isMobileViewport() || e.touches.length !== 1) return;
      if (e.target.closest("input, select, textarea")) return;
      const onHeader = Boolean(e.target.closest(".sheet-handle, .modal-head"));
      const scrollEl = scrollSelector ? card.querySelector(scrollSelector) : card;
      const atTop = !scrollEl || scrollEl.scrollTop <= 0;
      if (!onHeader && !atTop) return;
      startY = e.touches[0].clientY;
      startTime = Date.now();
      currentDy = 0;
      dragging = true;
    }, { passive: true });

    card.addEventListener("touchmove", (e) => {
      if (!dragging || e.touches.length !== 1) return;
      const dy = e.touches[0].clientY - startY;
      if (dy <= 0) {
        if (currentDy > 0) {
          currentDy = 0;
          card.style.transform = "";
          backdropEl.style.opacity = "";
        }
        return;
      }
      if (dy < 6 && currentDy === 0) return;
      const scrollEl = scrollSelector ? card.querySelector(scrollSelector) : card;
      if (scrollEl && scrollEl.scrollTop > 0 && currentDy === 0) {
        dragging = false;
        return;
      }
      if (e.cancelable) e.preventDefault();
      currentDy = dy;
      card.style.animation = "none";
      card.style.transition = "none";
      card.style.transform = `translateY(${dy}px)`;
      const fade = Math.max(0.25, 1 - dy / 340);
      backdropEl.style.transition = "none";
      backdropEl.style.opacity = String(fade);
    }, { passive: false });

    const finishDrag = () => {
      if (!dragging) return;
      dragging = false;
      if (currentDy <= 0) {
        card.style.animation = "";
        return;
      }
      const elapsed = Math.max(1, Date.now() - startTime);
      const velocity = currentDy / elapsed;
      if (currentDy > 78 || velocity > 0.55) {
        card.style.transition = "transform 0.16s ease-in";
        card.style.transform = "translateY(100%)";
        backdropEl.style.transition = "opacity 0.16s ease-in";
        backdropEl.style.opacity = "0";
        setTimeout(() => {
          card.style.animation = "";
          resetStyles();
          onClose(true);
        }, 160);
      } else {
        card.style.transition = "transform 0.2s cubic-bezier(0.22, 1, 0.36, 1)";
        card.style.transform = "translateY(0)";
        backdropEl.style.transition = "opacity 0.2s ease";
        backdropEl.style.opacity = "1";
        setTimeout(() => {
          card.style.animation = "";
          resetStyles();
        }, 210);
      }
      currentDy = 0;
    };

    card.addEventListener("touchend", finishDrag, { passive: true });
    card.addEventListener("touchcancel", finishDrag, { passive: true });
  }

  async function copyRawText(text) {
    const value = String(text ?? "");
    if (!value) return false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch {
      // 权限受限时回退到临时选区复制
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = value;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return Boolean(ok);
    } catch {
      return false;
    }
  }

  async function copyText(text, successMsg) {
    const ok = await copyRawText(text);
    showToast(ok ? (successMsg || "已复制") : "复制失败，请检查浏览器剪贴板权限");
  }

  function normalizeBilibiliUid(value) {
    return String(value ?? "").replace(/\D+/g, "");
  }

  function applyFeedbackConfig(payload) {
    if (!payload || typeof payload !== "object") return;
    if (typeof payload.enableFeedback === "boolean") {
      STATE.feedback.enabled = payload.enableFeedback;
    }
    if (payload.bilibiliUid != null) {
      STATE.feedback.bilibiliUid = normalizeBilibiliUid(payload.bilibiliUid);
    }
  }

  function feedbackEnabled() {
    return Boolean(STATE.feedback.enabled && /^\d{1,20}$/.test(STATE.feedback.bilibiliUid));
  }

  async function loadFeedbackConfig() {
    if (CFG.API_BASE === "static") {
      syncFeedbackEntryVisibility();
      return;
    }
    try {
      const res = await fetch(apiUrl("api/v1/config"), { cache: "no-store" });
      if (res.ok) applyFeedbackConfig(await res.json());
    } catch {
      // 静态兜底：保留 config.js 中的 ENABLE_FEEDBACK / BILIBILI_UID
    }
    syncFeedbackEntryVisibility();
  }

  function syncFeedbackEntryVisibility() {
    const enabled = feedbackEnabled();
    const supplementBtn = document.getElementById("supplementFeedbackBtn");
    if (supplementBtn) supplementBtn.classList.toggle("hidden", !enabled);
    const noticeWrap = document.getElementById("noticeFeedbackWrap");
    if (noticeWrap) noticeWrap.classList.toggle("hidden", !enabled);
  }

  function buildBilibiliFeedbackUrl() {
    const uid = STATE.feedback.bilibiliUid;
    const ua = navigator.userAgent || "";
    const mobileUa = /Android|iPhone|iPad|iPod|Mobile|Windows Phone/i.test(ua);
    const narrowScreen = window.innerWidth <= 768;
    if (mobileUa || narrowScreen) {
      return `https://space.bilibili.com/${uid}`;
    }
    return `https://message.bilibili.com/#/whisper/mid${uid}`;
  }

  let feedbackDraft = null;

  function updateFeedbackCopyUi(ok, copying) {
    if (!feedbackDraft || !feedbackDraft.copyText) return;
    feedbackDraft.copying = Boolean(copying);
    feedbackDraft.copied = Boolean(ok);
    const statusEl = document.getElementById("feedbackCopyStatus");
    const recopyBtn = document.getElementById("feedbackRecopyBtn");
    if (statusEl) {
      statusEl.classList.toggle("is-copied", ok);
      statusEl.classList.toggle("is-failed", !ok && !copying);
      statusEl.textContent = copying
        ? "正在自动复制该条账目信息…"
        : (ok ? "✓ 已自动复制该条账目信息" : "未能自动复制，请点击下方按钮重试");
    }
    if (recopyBtn) {
      recopyBtn.disabled = Boolean(copying);
      recopyBtn.textContent = copying ? "复制中…" : "重新复制";
    }
  }

  function renderFeedbackGuide() {
    const body = document.getElementById("feedbackGuideBody");
    const title = document.getElementById("feedbackModalTitle");
    if (!body || !feedbackDraft) return;
    const href = buildBilibiliFeedbackUrl();
    const isItem = Boolean(feedbackDraft.copyText);
    if (title) title.textContent = isItem ? "请前往B站私信发送，直达站长，感谢反馈~" : "直接私信我即可补充漏记账目！";

    const copyBlock = isItem ? `
      <div class="feedback-copy-card">
        <div class="feedback-copy-status" id="feedbackCopyStatus">正在自动复制该条账目信息…</div>
        <div class="feedback-copy-preview">${esc(feedbackDraft.copyText)}</div>
        <button type="button" class="feedback-recopy-btn" id="feedbackRecopyBtn">复制中…</button>
      </div>` : "";

    const guideText = isItem
      ? "发现记错了、已还债或已鸽？欢迎直接去 B 站私信告诉我！不用讲究格式，粘贴后用大白话直说就行，站长真人看~"
      : "发现有漏记的欠债/Flag？欢迎直接去 B 站私信告诉我！不用讲究格式，大白话直说就行（如果顺手带个大概日期或录播线索就更好啦），站长真人看~";

    body.innerHTML = `
      ${copyBlock}
      <p class="feedback-guide-text">${esc(guideText)}</p>
      <div class="feedback-guide-actions">
        <button type="button" class="feedback-cancel-btn" id="feedbackCancelBtn">稍后再说</button>
        <a class="feedback-go-btn" id="feedbackGoBtn" href="${esc(href)}" target="_blank" rel="noopener noreferrer">
          ${isItem ? "前往 B 站私信发送 ↗" : "前往 B 站私信反馈 ↗"}
        </a>
      </div>
      <p class="feedback-guide-note">点击后将在新标签页打开 B 站；手机端会进入站长主页，点击「私信」即可。</p>
    `;

    document.getElementById("feedbackCancelBtn")?.addEventListener("click", closeFeedbackModal);
    document.getElementById("feedbackGoBtn")?.addEventListener("click", () => closeFeedbackModal());
    document.getElementById("feedbackRecopyBtn")?.addEventListener("click", async () => {
      if (!feedbackDraft || !feedbackDraft.copyText) return;
      updateFeedbackCopyUi(false, true);
      const ok = await copyRawText(feedbackDraft.copyText);
      updateFeedbackCopyUi(ok, false);
    });
  }

  function openFeedbackModal(draft) {
    feedbackDraft = draft;
    renderFeedbackGuide();
    openModalAnimated(document.getElementById("feedbackModal"));
  }

  function openSupplementFeedbackModal() {
    if (!feedbackEnabled()) return;
    openFeedbackModal({ copyText: "", copying: false, copied: false });
  }

  function openItemFeedbackModal(item) {
    if (!feedbackEnabled() || !item) return;
    const date = item.first_promised_date || "日期待定";
    const text = `【记账本纠错】${date} - ${item.work_title || "未命名账目"}`;
    openFeedbackModal({ copyText: text, copying: true, copied: false });
    const copyPromise = copyRawText(text);
    copyPromise.then((ok) => {
      if (feedbackDraft && feedbackDraft.copyText === text) {
        updateFeedbackCopyUi(ok, false);
      }
    });
  }

  function closeFeedbackModal(immediate) {
    closeModalAnimated(document.getElementById("feedbackModal"), immediate === true, () => {
      feedbackDraft = null;
    });
  }

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function formatNumber(n) {
    const num = Number(n || 0);
    return Number.isFinite(num) ? num.toLocaleString("zh-CN") : "0";
  }

  function renderVisitorMetrics(v) {
    const el = document.getElementById("footerVisitorStats");
    if (!el) return;
    if (!v || (Number(v.total_uv || 0) <= 0 && Number(v.total_pv || 0) <= 0)) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");
    el.innerHTML =
      `<span class="footer-metrics-dot" aria-hidden="true"></span>` +
      `<span>累计访客 <strong>${formatNumber(v.total_uv)}</strong> 人（今日 <strong>${formatNumber(v.today_uv)}</strong>）· 累计访问 <strong>${formatNumber(v.total_pv)}</strong> 次</span>`;
  }

  function fmtSec(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  function catInfo(catId) {
    return (STATE.meta?.categories || []).find((c) => c.id === catId) || { id: catId, label: catId };
  }

  function memberVars(name) {
    const safe = KNOWN_MEMBERS.has(name) ? name : "全员";
    return `--m-color:var(--c-${safe});--m-bg:var(--c-${safe}-bg);--m-ink:var(--c-${safe}-ink);`;
  }

  function applyDynamicAccent() {
    const root = document.documentElement;
    const m = STATE.filters.member;
    if (m && KNOWN_MEMBERS.has(m)) {
      root.style.setProperty("--accent", `var(--c-${m})`);
      root.style.setProperty("--accent-bg", `var(--c-${m}-bg)`);
      root.style.setProperty("--accent-ink", `var(--c-${m}-ink)`);
    } else {
      root.style.removeProperty("--accent");
      root.style.removeProperty("--accent-bg");
      root.style.removeProperty("--accent-ink");
    }
  }

  function hydrateFiltersFromUrl() {
    const sp = new URLSearchParams(location.search);
    if (sp.get("member")) {
      STATE.filters.member = sp.get("member").split(",")[0];
      if (EXTRA_MEMBERS.has(STATE.filters.member)) {
        STATE.showMoreMembers = true;
      }
    }
    if (sp.get("category")) STATE.filters.category = sp.get("category").split(",")[0];
    if (sp.get("status")) STATE.filters.status = sp.get("status").split(",")[0];
    if (sp.get("year")) STATE.filters.year = sp.get("year");
    if (sp.get("q")) STATE.filters.q = sp.get("q");
    if (sp.get("sort")) STATE.filters.sort = sp.get("sort");
    if (sp.get("page")) STATE.filters.page = Math.max(1, Number(sp.get("page")) || 1);
    const ps = Number(sp.get("page_size") || 0);
    if ([20, 40, 60, 100].includes(ps)) STATE.filters.pageSize = ps;
    const item = Number(sp.get("item") || 0);
    if (item > 0) STATE.openItemId = item;
  }

  function syncUrlFromFilters() {
    const sp = new URLSearchParams();
    const f = STATE.filters;
    if (f.member) sp.set("member", f.member);
    if (f.category) sp.set("category", f.category);
    if (f.status) sp.set("status", f.status);
    if (f.year) sp.set("year", f.year);
    if (f.q.trim()) sp.set("q", f.q.trim());
    if (f.sort && f.sort !== "newest") sp.set("sort", f.sort);
    if (f.pageSize && f.pageSize !== 20) sp.set("page_size", String(f.pageSize));
    if (f.page > 1) sp.set("page", String(f.page));
    if (STATE.openItemId) sp.set("item", String(STATE.openItemId));
    const qs = sp.toString();
    const next = qs ? `${location.pathname}?${qs}` : location.pathname;
    history.replaceState(null, "", next);
  }

  function initTheme() {
    const mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    const labels = { auto: "跟随系统", light: "浅色", dark: "深色" };
    const icons = {
      auto: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"></rect><line x1="8" y1="21" x2="16" y2="21"></line><line x1="12" y1="17" x2="12" y2="21"></line></svg>`,
      light: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="5"></circle><line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line><line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line></svg>`,
      dark: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg>`,
    };
    function applyMode(mode) {
      const valid = ["auto", "light", "dark"].includes(mode) ? mode : "auto";
      const isDark = valid === "dark" || (valid === "auto" && mq && mq.matches);
      document.documentElement.dataset.themeMode = valid;
      document.documentElement.dataset.theme = isDark ? "dark" : "light";
      document.getElementById("themeLabel").textContent = labels[valid];
      document.getElementById("themeIcon").innerHTML = icons[valid];
    }
    let cur = localStorage.getItem("zj_theme") || "auto";
    applyMode(cur);
    if (mq && mq.addEventListener) {
      mq.addEventListener("change", () => {
        if ((localStorage.getItem("zj_theme") || "auto") === "auto") applyMode("auto");
      });
    }
    document.getElementById("themeToggleBtn").addEventListener("click", () => {
      const order = ["auto", "light", "dark"];
      cur = order[(order.indexOf(document.documentElement.dataset.themeMode || "auto") + 1) % 3];
      localStorage.setItem("zj_theme", cur);
      applyMode(cur);
    });
  }

  const PAGE_CACHE = new Map();
  let activeListController = null;

  function buildItemQueryParams() {
    const f = STATE.filters;
    const offset = (f.page - 1) * f.pageSize;
    const params = new URLSearchParams();
    if (f.member) params.set("member", f.member);
    if (f.category) params.set("category", f.category);
    if (f.status) params.set("status", f.status);
    if (f.year) params.set("year", f.year);
    if (f.q.trim()) params.set("q", f.q.trim());
    params.set("sort", f.sort);
    params.set("limit", String(f.pageSize));
    params.set("offset", String(offset));
    return params;
  }

  function renderLoadingSkeleton() {
    const grid = document.getElementById("ledgerGrid");
    if (!grid) return;
    grid.innerHTML = Array.from({ length: 6 })
      .map(
        () => `<div class="skeleton-card" aria-hidden="true">
          <div class="sk-line is-short"></div>
          <div class="sk-line is-title"></div>
          <div class="sk-line is-mid"></div>
          <div class="sk-line"></div>
        </div>`
      )
      .join("");
  }

  async function bootstrap() {
    initTheme();
    hydrateFiltersFromUrl();
    bindControls();
    renderLoadingSkeleton();
    await loadFeedbackConfig();

    let bootstrappedItems = false;
    if (CFG.API_BASE === "static") {
      await loadStaticMode();
    } else {
      try {
        const params = buildItemQueryParams();
        const qs = params.toString();
        const res = await fetch(apiUrl(`api/v1/bootstrap?${qs}&track=1`), { cache: "no-store" });
        if (res.ok) {
          const data = await res.json();
          STATE.mode = "api";
          STATE.meta = data.meta || {};
          STATE.stats = data.stats || {};
          STATE.announcements = Array.isArray(data.announcements)
            ? data.announcements
            : (Array.isArray(data.stats?.announcements) ? data.stats.announcements : []);
          STATE.items = data.items || [];
          STATE.total = data.total || 0;
          PAGE_CACHE.set(qs, { items: STATE.items, total: STATE.total });
          bootstrappedItems = true;
        } else {
          // 兼容旧后端：并行拉取 meta + stats
          const [metaRes, statsRes] = await Promise.all([
            fetch(apiUrl("api/v1/meta")),
            fetch(apiUrl("api/v1/stats?track=1"), { cache: "no-store" }),
          ]);
          if (!metaRes.ok || !statsRes.ok) throw new Error("API unavailable");
          STATE.mode = "api";
          STATE.meta = await metaRes.json();
          STATE.stats = await statsRes.json();
          if (Array.isArray(STATE.stats?.announcements)) {
            STATE.announcements = STATE.stats.announcements;
          } else {
            try {
              const annRes = await fetch(apiUrl("api/v1/announcements"), { cache: "no-store" });
              if (annRes.ok) {
                const annData = await annRes.json();
                STATE.announcements = Array.isArray(annData.items) ? annData.items : [];
              }
            } catch {
              STATE.announcements = [];
            }
          }
        }
      } catch {
        await loadStaticMode();
      }
    }

    const corpusUrl = resolveCorpusSiteUrl(STATE.meta?.site?.corpus_site_url);
    document.getElementById("corpusSiteLink").href = corpusUrl;
    document.getElementById("footerCorpusLink").href = corpusUrl;
    const modalCorpus = document.getElementById("modalCorpusLink");
    if (modalCorpus) modalCorpus.href = corpusUrl;
    if (STATE.meta?.site?.author_bilibili_url) {
      const authorUrl = STATE.meta.site.author_bilibili_url;
      const authorName = STATE.meta.site.author_name || "没品人类之一";
      const al = document.getElementById("footerAuthorLink");
      if (al) { al.href = authorUrl; al.textContent = `@${authorName}`; }
      const mal = document.getElementById("modalAuthorLink");
      if (mal) { mal.href = authorUrl; mal.textContent = `B站 @${authorName}`; }
    }
    if (STATE.meta?.site?.github_url) {
      const gh = STATE.meta.site.github_url;
      const fgh = document.getElementById("footerGithubLink");
      if (fgh) fgh.href = gh;
      const mgh = document.getElementById("modalGithubLink");
      if (mgh) { mgh.href = gh; mgh.textContent = gh.replace(/^https?:\/\//, ""); }
    }

    document.getElementById("searchInput").value = STATE.filters.q;
    updateSearchAffordance();
    document.getElementById("yearSelect").value = STATE.filters.year;
    document.getElementById("sortSelect").value = STATE.filters.sort;
    const psEl = document.getElementById("pageSizeSelect");
    if (psEl) psEl.value = String(STATE.filters.pageSize);

    renderToolbarFilters();
    renderAnnouncements(STATE.announcements);
    renderBoards();
    renderVisitorMetrics(STATE.stats?.visitors);
    syncFilterUI();
    if (bootstrappedItems) {
      syncUrlFromFilters();
      renderItems();
      renderPagination();
    } else {
      await fetchAndRenderItems();
    }

    if (STATE.openItemId) {
      openItemDetail(STATE.openItemId);
    }
  }

  async function loadStaticMode() {
    STATE.mode = "static";
    try {
      const res = await fetch(CFG.STATIC_SNAPSHOT_URL);
      if (!res.ok) throw new Error();
      const snap = await res.json();
      STATE.staticData = snap;
      STATE.meta = snap.meta || {};
      STATE.stats = snap.stats || {};
      STATE.announcements = Array.isArray(snap.announcements)
        ? snap.announcements
        : (Array.isArray(snap.stats?.announcements) ? snap.stats.announcements : []);
    } catch {
      STATE.meta = { members: ["嘉然", "贝拉", "乃琳", "向晚", "心宜", "思诺"].map((n) => ({ name: n })), categories: [] };
      STATE.stats = { total_items: 0, status_counts: {}, overall_fulfillment_rate: 0, member_board: [], oldest_owed: [] };
      STATE.staticData = { items: [] };
    }
  }

  function isMobileViewport() {
    return Boolean(window.matchMedia && window.matchMedia("(max-width: 640px)").matches);
  }

  function formatAnnouncementContent(text) {
    const escaped = esc(text || "");
    return escaped.replace(
      /(https?:\/\/[^\s<>"']+)/g,
      (url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`
    );
  }

  function renderAnnouncements(items) {
    const card = document.getElementById("announcementCard");
    const listEl = document.getElementById("announcementList");
    const metaEl = document.getElementById("announcementMeta");
    const toggleBtn = document.getElementById("announcementToggle");
    if (!card || !listEl) return;

    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
      card.classList.add("hidden");
      listEl.innerHTML = "";
      return;
    }

    card.classList.remove("hidden");
    const previewCount = isMobileViewport() ? 1 : 3;
    const expanded = STATE.announcementsExpanded;
    card.classList.toggle("is-expanded", expanded);
    const visible = expanded ? list : list.slice(0, previewCount);

    if (metaEl) {
      metaEl.textContent = list.length > 1 ? `共 ${list.length} 条动态` : (list[0].date || "");
    }

    listEl.innerHTML = visible
      .map((it) => {
        const level = ["info", "change", "warn", "danger", "purple", "pink", "teal", "gray"].includes(it.level) ? it.level : "info";
        const tag = esc(it.tag || "公告");
        const dateHtml = it.date ? `<span class="announcement-date">${esc(it.date)}</span>` : "";
        return `
          <li class="announcement-item">
            <span class="announcement-tag tag-${level}">${tag}</span>
            <span class="announcement-text">${formatAnnouncementContent(it.content)}</span>
            ${dateHtml}
          </li>
        `;
      })
      .join("");

    if (toggleBtn) {
      if (list.length > previewCount) {
        toggleBtn.classList.remove("hidden");
        toggleBtn.textContent = expanded ? "收起较早公告" : `展开全部 ${list.length} 条公告`;
      } else {
        toggleBtn.classList.add("hidden");
      }
    }
  }

  function setShowMoreMembers(checked) {
    const next = Boolean(checked);
    if (STATE.showMoreMembers === next) return;
    STATE.showMoreMembers = next;
    let needRefetch = false;
    if (!next && STATE.filters.member && EXTRA_MEMBERS.has(STATE.filters.member)) {
      STATE.filters.member = "";
      STATE.filters.page = 1;
      needRefetch = true;
    }
    renderMemberChips();
    renderBoards();
    syncFilterUI();
    if (needRefetch) {
      fetchAndRenderItems();
    }
  }

  function renderMemberChips() {
    const el = document.getElementById("memberChips");
    if (!el) return;
    const prevScroll = el.scrollLeft;
    const baseMembers = (STATE.meta?.members || []).map((m) => m.name);
    const members = (STATE.showMoreMembers
      ? baseMembers
      : baseMembers.filter((name) => !EXTRA_MEMBERS.has(name))
    ).concat(["全员"]);

    el.innerHTML =
      `<button type="button" class="member-pill" data-member="">全部成员</button>` +
      members
        .map(
          (name) => `<button type="button" class="member-pill" data-member="${esc(name)}" style="${memberVars(name)}">
            <span class="dot"></span><span>${esc(name)}</span>
          </button>`
        )
        .join("") +
      `<label class="more-members-check" title="勾选后显示向晚">
        <input type="checkbox" class="more-members-toggle" ${STATE.showMoreMembers ? "checked" : ""} />
        <span>显示更多人物</span>
      </label>`;

    el.scrollLeft = prevScroll;

    el.querySelectorAll("[data-member]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = btn.dataset.member;
        STATE.filters.member = STATE.filters.member === val ? "" : val;
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });

    const moreInput = el.querySelector(".more-members-toggle");
    if (moreInput) {
      moreInput.addEventListener("change", (e) => setShowMoreMembers(e.target.checked));
    }
  }

  function renderToolbarFilters() {
    const sc = STATE.stats?.status_counts || {};
    const total = STATE.stats?.total_items ?? 0;

    // 1. 状态主标签（带实时数字）
    const statusDefs = [
      { id: "", label: "全部", count: total },
      { id: "owed", label: "欠着", count: sc.owed || 0 },
      { id: "in_progress", label: "练习中", count: sc.in_progress || 0 },
      { id: "fulfilled", label: "已还债", count: sc.fulfilled || 0 },
      { id: "partial", label: "部分还债", count: sc.partial || 0 },
      { id: "cancelled", label: "已鸽", count: sc.cancelled || 0 },
    ];
    document.getElementById("statusTabs").innerHTML = statusDefs
      .map(
        (s) => `<button type="button" class="status-tab" role="tab" data-status="${s.id}">
          <span>${esc(s.label)}</span><span class="tab-count">${s.count}</span>
        </button>`
      )
      .join("");

    // 2. 成员快捷切换
    renderMemberChips();

    // 3. 4大精简品类（桌面端 + 移动端筛选抽屉同步渲染）
    const categories = STATE.meta?.categories || [];
    document.getElementById("categoryChips").innerHTML =
      `<button type="button" class="cat-pill" data-category="">全部</button>` +
      categories
        .map((c) => `<button type="button" class="cat-pill" data-category="${esc(c.id)}">${esc(SHORT_CAT[c.id] || c.label)}</button>`)
        .join("");

    const mfCatEl = document.getElementById("mfCategoryChips");
    if (mfCatEl) {
      mfCatEl.innerHTML =
        `<button type="button" class="mf-chip" data-mf-category="">全部品类</button>` +
        categories
          .map((c) => `<button type="button" class="mf-chip" data-mf-category="${esc(c.id)}">${esc(c.label || SHORT_CAT[c.id] || c.id)}</button>`)
          .join("");
      mfCatEl.querySelectorAll("[data-mf-category]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const val = btn.dataset.mfCategory;
          STATE.filters.category = STATE.filters.category === val ? "" : val;
          STATE.filters.page = 1;
          syncFilterUI();
          fetchAndRenderItems();
        });
      });
    }

    document.querySelectorAll("[data-status]").forEach((btn) => {
      btn.addEventListener("click", () => {
        STATE.filters.status = btn.dataset.status;
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });

    document.querySelectorAll("[data-category]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = btn.dataset.category;
        STATE.filters.category = STATE.filters.category === val ? "" : val;
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });
  }

  function renderBoards() {
    const st = STATE.stats || {};
    const sc = st.status_counts || {};
    const total = st.total_items ?? 0;
    const rate = Number(st.overall_fulfillment_rate || 0);

    document.getElementById("overallSummaryText").textContent =
      `共收录 ${total} 笔公开账目 · ${STATE.mode === "static" ? "静态档案" : "实时账本"}`;
    document.getElementById("overallRateText").textContent = `${rate.toFixed(1)}%`;
    document.getElementById("overallRateBar").style.width = `${Math.min(100, rate)}%`;
    document.getElementById("overallLegend").innerHTML = `
      <span>已还债 <b>${sc.fulfilled || 0}</b></span>
      <span>部分还债 <b>${sc.partial || 0}</b></span>
      <span>欠着 <b>${sc.owed || 0}</b></span>
      <span>练习中 <b>${sc.in_progress || 0}</b></span>
      <span>已鸽 <b>${sc.cancelled || 0}</b></span>
    `;

    // 成员还账进度卡：每个人的主题色代表已还债，纯白色代表未还
    const boardMore = document.getElementById("memberBoardMoreToggle");
    if (boardMore) boardMore.checked = STATE.showMoreMembers;
    const boardEl = document.getElementById("memberBoard");
    const boardList = (st.member_board || []).filter(
      (m) => STATE.showMoreMembers || !EXTRA_MEMBERS.has(m.name)
    );
    boardEl.innerHTML = boardList
      .map((m) => {
        const tot = Math.max(1, m.total || 0);
        const donePct = ((m.fulfilled || 0) / tot) * 100;
        const partPct = ((m.partial || 0) / tot) * 100;
        const active = STATE.filters.member === m.name ? "active" : "";

        const parts = [];
        parts.push(`已还 ${m.fulfilled || 0}`);
        if (m.partial) parts.push(`部分 ${m.partial}`);
        const stillOpen = (m.owed || 0) + (m.in_progress || 0);
        if (stillOpen) parts.push(`尚欠 ${stillOpen}`);
        if (m.cancelled) parts.push(`已鸽 ${m.cancelled}`);

        return `
          <button type="button" class="member-progress-card ${active}" data-board-member="${esc(m.name)}" style="${memberVars(m.name)}">
            <div class="mp-head">
              <span class="mp-identity">
                <span class="dot"></span>
                <span class="mp-name">${esc(m.name)}</span>
              </span>
              <span class="mp-pct">${Number(m.fulfillment_rate || 0).toFixed(0)}%</span>
            </div>
            <div class="progress-track" title="${esc(m.name)}：已还 ${m.fulfilled || 0} / 总计 ${m.total || 0}">
              <div class="progress-fill is-done" style="width:${donePct.toFixed(2)}%"></div>
              ${partPct > 0 ? `<div class="progress-fill is-partial" style="width:${partPct.toFixed(2)}%"></div>` : ""}
            </div>
            <div class="mp-foot">
              <span>${parts.join(" · ")}</span>
              <span>共 ${m.total || 0}</span>
            </div>
          </button>`;
      })
      .join("");

    boardEl.querySelectorAll("[data-board-member]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const m = btn.dataset.boardMember;
        STATE.filters.member = m;
        STATE.filters.page = 1;
        setMobileTab("items");
        syncFilterUI();
        fetchAndRenderItems();
        smoothScrollToEl(document.getElementById("filterBar"));
      });
    });

    // 陈年老账榜（展示全部仍在欠着的账目，可滚动浏览也可一键展开全部）
    const oldestEl = document.getElementById("oldestList");
    const oldestCountEl = document.getElementById("oldestCount");
    const toggleOldestBtn = document.getElementById("toggleOldestBtn");
    const oldest = st.oldest_owed || [];
    if (oldestCountEl) oldestCountEl.textContent = oldest.length ? `共 ${oldest.length} 笔` : "";
    if (!oldest.length) {
      oldestEl.innerHTML = `<li class="empty-mini">暂无未还的陈年老账</li>`;
      toggleOldestBtn?.classList.add("hidden");
    } else {
      toggleOldestBtn?.classList.remove("hidden");
      if (toggleOldestBtn) {
        toggleOldestBtn.textContent = oldestEl.classList.contains("is-expanded") ? "收起列表" : `展开全部 (${oldest.length})`;
      }
      oldestEl.innerHTML = oldest
        .map(
          (o, idx) => `
          <li class="oldest-item" data-id="${o.id}" style="${memberVars(o.members?.[0] || "全员")}">
            <div class="oldest-left">
              <span class="rank-num ${idx < 3 ? "is-top" : ""}">${idx + 1}</span>
              <span class="oldest-member">${esc((o.members || []).join("+"))}</span>
              <span class="oldest-title" title="${esc(o.work_title)}">${esc(o.work_title)}</span>
            </div>
            <span class="oldest-meta-right">
              <span class="oldest-date">${esc((o.first_promised_date || "").slice(0, 7))}</span>
              <span class="oldest-days">${o.days_owed} 天</span>
            </span>
          </li>`
        )
        .join("");
      oldestEl.querySelectorAll(".oldest-item").forEach((li) => {
        li.addEventListener("click", () => openItemDetail(Number(li.dataset.id)));
      });
    }
  }

  function setMobileTab(tabName) {
    const next = tabName === "boards" ? "boards" : "items";
    document.body.dataset.mobileTab = next;
    document.querySelectorAll(".mobile-tab-item[data-mobile-tab]").forEach((btn) => {
      const act = btn.dataset.mobileTab === next;
      btn.classList.toggle("active", act);
      if (act) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
  }

  function syncModalBodyLock() {
    const ids = ["detailModal", "qaModal", "changelogModal", "aboutModal", "feedbackModal", "mobileFilterModal"];
    const anyOpen = ids.some((id) => {
      const el = document.getElementById(id);
      return el && !el.classList.contains("hidden") && !el.classList.contains("is-closing");
    });
    document.body.classList.toggle("modal-open", anyOpen);
  }

  function syncFilterUI() {
    applyDynamicAccent();
    document.querySelectorAll("[data-status]").forEach((b) => {
      const isAct = b.dataset.status === STATE.filters.status;
      b.classList.toggle("active", isAct);
      b.setAttribute("aria-selected", String(isAct));
    });
    document.querySelectorAll("[data-member]").forEach((b) => {
      b.classList.toggle("active", b.dataset.member === STATE.filters.member);
    });
    document.querySelectorAll("[data-category]").forEach((b) => {
      b.classList.toggle("active", b.dataset.category === STATE.filters.category);
    });
    document.querySelectorAll("[data-board-member]").forEach((b) => {
      b.classList.toggle("active", b.dataset.boardMember === STATE.filters.member);
    });
    document.querySelectorAll("[data-mf-category]").forEach((b) => {
      b.classList.toggle("active", b.dataset.mfCategory === STATE.filters.category);
    });
    document.querySelectorAll("[data-mf-sort]").forEach((b) => {
      b.classList.toggle("active", b.dataset.mfSort === STATE.filters.sort);
    });
    document.querySelectorAll("[data-mf-year]").forEach((b) => {
      b.classList.toggle("active", b.dataset.mfYear === STATE.filters.year);
    });
    document.querySelectorAll("[data-mf-pagesize]").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.mfPagesize) === Number(STATE.filters.pageSize));
    });

    const drawerActiveCount =
      (STATE.filters.category ? 1 : 0) +
      (STATE.filters.year ? 1 : 0) +
      (STATE.filters.sort && STATE.filters.sort !== "newest" ? 1 : 0) +
      (STATE.filters.pageSize && STATE.filters.pageSize !== 20 ? 1 : 0);
    const mfBtn = document.getElementById("mobileFilterBtn");
    const mfBadge = document.getElementById("mobileFilterBadge");
    if (mfBtn) mfBtn.classList.toggle("has-active", drawerActiveCount > 0);
    if (mfBadge) {
      mfBadge.textContent = String(drawerActiveCount);
      mfBadge.classList.toggle("hidden", drawerActiveCount === 0);
    }

    const hasAny = Boolean(
      STATE.filters.member ||
      STATE.filters.category ||
      STATE.filters.status ||
      STATE.filters.year ||
      STATE.filters.q.trim() ||
      (STATE.filters.sort && STATE.filters.sort !== "newest")
    );
    document.getElementById("resetFiltersBtn").classList.toggle("hidden", !hasAny);
    document.getElementById("mobileResetInlineBtn")?.classList.toggle("hidden", !hasAny);
    syncTimeOrderButton();

    if (isMobileViewport()) {
      for (const selector of ["#memberChips .member-pill.active", "#statusTabs .status-tab.active"]) {
        const activeEl = document.querySelector(selector);
        const container = activeEl?.parentElement;
        if (activeEl && container && container.scrollWidth > container.clientWidth) {
          const targetLeft = activeEl.offsetLeft - (container.clientWidth - activeEl.offsetWidth) / 2;
          container.scrollTo({ left: Math.max(0, targetLeft), behavior: "smooth" });
        }
      }
    }
  }

  function syncTimeOrderButton() {
    const btn = document.getElementById("timeOrderToggle");
    if (!btn) return;
    const s = STATE.filters.sort;
    if (s === "oldest") btn.textContent = "按立账时间：从旧到新 ↑";
    else if (s === "recently_fulfilled") btn.textContent = "按还债时间：最近还清 ↓";
    else if (s === "most_mentioned") btn.textContent = "按催账次数排序（点切时间 ↓）";
    else btn.textContent = "按立账时间：从新到旧 ↓";
  }

  function updateSearchAffordance() {
    const val = document.getElementById("searchInput").value;
    document.getElementById("clearSearchBtn").classList.toggle("hidden", !val);
    document.getElementById("searchKbd").classList.toggle("hidden", Boolean(val));
  }

  function bindControls() {
    const searchForm = document.getElementById("searchForm");
    const searchEl = document.getElementById("searchInput");
    const clearBtn = document.getElementById("clearSearchBtn");

    let isComposing = false;
    searchEl.addEventListener("compositionstart", () => { isComposing = true; });
    searchEl.addEventListener("compositionend", () => { isComposing = false; });

    const submitSearch = () => {
      STATE.filters.q = searchEl.value.trim();
      STATE.filters.page = 1;
      updateSearchAffordance();
      syncFilterUI();
      fetchAndRenderItems();
    };

    if (searchForm) {
      searchForm.addEventListener("submit", (e) => {
        e.preventDefault();
        if (isComposing) return;
        submitSearch();
      });
    } else {
      searchEl.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !isComposing && !e.isComposing) {
          e.preventDefault();
          submitSearch();
        }
      });
    }

    searchEl.addEventListener("input", () => {
      updateSearchAffordance();
      // 仅当用户手动删空已生效的搜索词时自动恢复列表；输入过程中不发请求
      if (!searchEl.value && STATE.filters.q) {
        STATE.filters.q = "";
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      }
    });

    clearBtn.addEventListener("click", () => {
      searchEl.value = "";
      updateSearchAffordance();
      if (STATE.filters.q) {
        STATE.filters.q = "";
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      }
      searchEl.focus();
    });

    document.getElementById("memberBoardMoreToggle")?.addEventListener("change", (e) => {
      setShowMoreMembers(e.target.checked);
    });

    const resetAll = () => {
      STATE.filters.member = "";
      STATE.filters.category = "";
      STATE.filters.status = "";
      STATE.filters.year = "";
      STATE.filters.q = "";
      STATE.filters.sort = "newest";
      STATE.filters.page = 1;
      STATE.filters.pageSize = 20;
      STATE.showMoreMembers = false;
      searchEl.value = "";
      updateSearchAffordance();
      document.getElementById("yearSelect").value = "";
      document.getElementById("sortSelect").value = "newest";
      const psEl = document.getElementById("pageSizeSelect");
      if (psEl) psEl.value = "20";
      renderMemberChips();
      renderBoards();
      setMobileTab("items");
      syncFilterUI();
      fetchAndRenderItems();
      window.scrollTo({ top: 0, behavior: "smooth" });
    };
    document.getElementById("resetFiltersBtn").addEventListener("click", resetAll);
    document.getElementById("mobileResetInlineBtn")?.addEventListener("click", resetAll);
    document.getElementById("emptyResetBtn").addEventListener("click", resetAll);
    document.getElementById("brandHome").addEventListener("click", resetAll);
    document.getElementById("brandHome").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); resetAll(); }
    });

    // 移动端底部双视图切换
    setMobileTab("items");
    document.querySelectorAll(".mobile-tab-item[data-mobile-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setMobileTab(btn.dataset.mobileTab);
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
    });

    // 移动端筛选与排序抽屉
    const mfModal = document.getElementById("mobileFilterModal");
    const openMfModal = () => {
      syncFilterUI();
      openModalAnimated(mfModal);
    };
    const closeMfModal = (immediate) => {
      closeModalAnimated(mfModal, immediate === true);
    };
    document.getElementById("mobileFilterBtn")?.addEventListener("click", openMfModal);
    document.getElementById("closeMobileFilterBtn")?.addEventListener("click", () => closeMfModal());
    document.getElementById("mfDoneBtn")?.addEventListener("click", () => closeMfModal());
    mfModal?.addEventListener("click", (e) => { if (e.target === mfModal) closeMfModal(); });
    attachSheetSwipeDismiss(mfModal, ".modal-sheet", ".mobile-filter-body", closeMfModal);
    document.getElementById("mfResetBtn")?.addEventListener("click", () => {
      resetAll();
      closeMfModal();
    });
    document.querySelectorAll("[data-mf-sort]").forEach((btn) => {
      btn.addEventListener("click", () => {
        STATE.filters.sort = btn.dataset.mfSort;
        document.getElementById("sortSelect").value = STATE.filters.sort;
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });
    document.querySelectorAll("[data-mf-year]").forEach((btn) => {
      btn.addEventListener("click", () => {
        STATE.filters.year = btn.dataset.mfYear;
        document.getElementById("yearSelect").value = STATE.filters.year;
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });
    document.querySelectorAll("[data-mf-pagesize]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = Number(btn.dataset.mfPagesize || 20);
        STATE.filters.pageSize = [20, 40, 60, 100].includes(next) ? next : 20;
        const psEl = document.getElementById("pageSizeSelect");
        if (psEl) psEl.value = String(STATE.filters.pageSize);
        STATE.filters.page = 1;
        syncFilterUI();
        fetchAndRenderItems();
      });
    });

    document.getElementById("jumpBoardsBtn").addEventListener("click", () => {
      smoothScrollToEl(document.getElementById("boardsSection"));
    });
    document.getElementById("backTopBtn").addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });

    const floatTopBtn = document.getElementById("floatingBackTopBtn");
    if (floatTopBtn) {
      const syncFloatTop = () => {
        floatTopBtn.classList.toggle("is-visible", window.scrollY > 320);
      };
      window.addEventListener("scroll", syncFloatTop, { passive: true });
      syncFloatTop();
      floatTopBtn.addEventListener("click", () => {
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
    }

    document.getElementById("announcementToggle")?.addEventListener("click", () => {
      STATE.announcementsExpanded = !STATE.announcementsExpanded;
      renderAnnouncements(STATE.announcements);
    });

    document.getElementById("sortSelect").addEventListener("change", (e) => {
      STATE.filters.sort = e.target.value;
      STATE.filters.page = 1;
      syncTimeOrderButton();
      fetchAndRenderItems();
    });
    document.getElementById("timeOrderToggle").addEventListener("click", () => {
      STATE.filters.sort = STATE.filters.sort === "newest" ? "oldest" : "newest";
      document.getElementById("sortSelect").value = STATE.filters.sort;
      STATE.filters.page = 1;
      syncTimeOrderButton();
      fetchAndRenderItems();
    });
    document.getElementById("toggleOldestBtn").addEventListener("click", (e) => {
      const list = document.getElementById("oldestList");
      const expanded = list.classList.toggle("is-expanded");
      const total = (STATE.stats?.oldest_owed || []).length;
      e.target.textContent = expanded ? "收起列表" : `展开全部 (${total})`;
    });
    document.getElementById("yearSelect").addEventListener("change", (e) => {
      STATE.filters.year = e.target.value;
      STATE.filters.page = 1;
      syncFilterUI();
      fetchAndRenderItems();
    });
    document.getElementById("pageSizeSelect")?.addEventListener("change", (e) => {
      const next = Number(e.target.value || 20);
      STATE.filters.pageSize = [20, 40, 60, 100].includes(next) ? next : 20;
      STATE.filters.page = 1;
      fetchAndRenderItems();
    });

    const modal = document.getElementById("detailModal");
    const qaModal = document.getElementById("qaModal");
    const aboutModal = document.getElementById("aboutModal");
    const feedbackModal = document.getElementById("feedbackModal");
    const closeModal = (immediate) => {
      STATE.openItemId = null;
      STATE.detailItem = null;
      syncUrlFromFilters();
      closeModalAnimated(modal, immediate === true);
    };
    document.getElementById("closeModalBtn").addEventListener("click", () => closeModal());
    modal.addEventListener("click", (e) => { if (e.target === modal) closeModal(); });
    attachSheetSwipeDismiss(modal, ".modal-sheet", ".modal-body", closeModal);
    document.getElementById("modalShareBtn").addEventListener("click", () => {
      if (STATE.openItemId) copyText(buildItemShareUrl(STATE.openItemId), "已复制本条账目链接");
    });
    document.getElementById("modalFeedbackBtn")?.addEventListener("click", () => {
      const item = STATE.detailItem;
      if (!item || !feedbackEnabled()) return;
      closeModal(true);
      openItemFeedbackModal(item);
    });

    // Q&A、更新日志与关于作者弹窗（与《枝江字幕检索》同款交互）
    const changelogModal = document.getElementById("changelogModal");
    const openChangelog = (e) => {
      if (e) e.preventDefault();
      openModalAnimated(changelogModal);
    };
    const closeChangelog = (immediate) => {
      closeModalAnimated(changelogModal, immediate === true);
    };
    document.getElementById("changelogBtn")?.addEventListener("click", openChangelog);
    document.getElementById("announcementChangelogBtn")?.addEventListener("click", openChangelog);
    document.getElementById("footerChangelogBtn")?.addEventListener("click", openChangelog);
    document.getElementById("closeChangelogModalBtn")?.addEventListener("click", () => closeChangelog());
    changelogModal?.addEventListener("click", (e) => {
      if (e.target === changelogModal) closeChangelog();
    });
    attachSheetSwipeDismiss(changelogModal, ".modal-card", ".changelog-timeline", closeChangelog);

    const closeQaModal = (immediate) => closeModalAnimated(qaModal, immediate === true);
    document.getElementById("qaBtn")?.addEventListener("click", () => openModalAnimated(qaModal));
    document.getElementById("closeQaModalBtn")?.addEventListener("click", () => closeQaModal());
    qaModal?.addEventListener("click", (e) => {
      if (e.target === qaModal) closeQaModal();
    });
    attachSheetSwipeDismiss(qaModal, ".modal-card", ".qa-list", closeQaModal);

    const closeAboutModal = (immediate) => closeModalAnimated(aboutModal, immediate === true);
    const openAbout = (e) => {
      if (e) e.preventDefault();
      closeQaModal(true);
      openModalAnimated(aboutModal);
    };
    document.getElementById("aboutBtn")?.addEventListener("click", openAbout);
    document.getElementById("footerAboutBtn")?.addEventListener("click", openAbout);
    document.getElementById("qaToAboutBtn")?.addEventListener("click", openAbout);
    document.getElementById("noticeFeedbackBtn")?.addEventListener("click", openSupplementFeedbackModal);
    document.getElementById("supplementFeedbackBtn")?.addEventListener("click", openSupplementFeedbackModal);
    document.getElementById("closeFeedbackModalBtn")?.addEventListener("click", () => closeFeedbackModal());
    feedbackModal?.addEventListener("click", (e) => {
      if (e.target === feedbackModal) closeFeedbackModal();
    });
    attachSheetSwipeDismiss(feedbackModal, ".modal-sheet", ".modal-body", closeFeedbackModal);
    document.getElementById("closeAboutModalBtn")?.addEventListener("click", () => closeAboutModal());
    aboutModal?.addEventListener("click", (e) => {
      if (e.target === aboutModal) closeAboutModal();
    });
    attachSheetSwipeDismiss(aboutModal, ".modal-card", null, closeAboutModal);
    document.getElementById("copyEmailBtn")?.addEventListener("click", (e) => {
      const email = e.currentTarget.dataset.copy || "ricohejr@gmail.com";
      copyText(email, "已复制反馈邮箱");
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (feedbackModal && !feedbackModal.classList.contains("hidden")) closeFeedbackModal();
        else if (mfModal && !mfModal.classList.contains("hidden")) closeMfModal();
        else if (changelogModal && !changelogModal.classList.contains("hidden")) closeChangelog();
        else if (qaModal && !qaModal.classList.contains("hidden")) closeQaModal();
        else if (aboutModal && !aboutModal.classList.contains("hidden")) closeAboutModal();
        else if (!modal.classList.contains("hidden")) closeModal();
        else if (document.activeElement === searchEl) searchEl.blur();
      } else if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "")) {
        e.preventDefault();
        searchEl.focus();
      }
    });
  }

  async function fetchAndRenderItems() {
    syncUrlFromFilters();
    const f = STATE.filters;
    const offset = (f.page - 1) * f.pageSize;

    if (STATE.mode === "api") {
      const qs = buildItemQueryParams().toString();
      if (PAGE_CACHE.has(qs)) {
        const hit = PAGE_CACHE.get(qs);
        STATE.items = hit.items;
        STATE.total = hit.total;
        renderItems();
        renderPagination();
        return;
      }
      if (activeListController) activeListController.abort();
      activeListController = new AbortController();
      try {
        const res = await fetch(apiUrl(`api/v1/items?${qs}`), {
          cache: "no-store",
          signal: activeListController.signal,
        });
        const data = await res.json();
        STATE.items = data.items || [];
        STATE.total = data.total || 0;
        if (PAGE_CACHE.size > 40) PAGE_CACHE.clear();
        PAGE_CACHE.set(qs, { items: STATE.items, total: STATE.total });
      } catch (err) {
        if (err && err.name === "AbortError") return;
        throw err;
      }
    } else {
      let list = [...(STATE.staticData?.items || [])];
      if (f.member) list = list.filter((it) => (it.members || []).includes(f.member));
      if (f.category) list = list.filter((it) => it.category === f.category);
      if (f.status) list = list.filter((it) => it.status === f.status);
      if (f.year) list = list.filter((it) => (it.first_promised_date || "").startsWith(f.year));
      if (f.q.trim()) {
        const kw = f.q.trim().toLowerCase();
        list = list.filter((it) =>
          [it.work_title, it.summary, it.note, ...(it.tags || []), ...(it.mentions || []).map((m) => m.quote + " " + m.bvid)]
            .join(" ")
            .toLowerCase()
            .includes(kw)
        );
      }
      if (f.sort === "oldest") list.sort((a, b) => (a.first_promised_date || "9999").localeCompare(b.first_promised_date || "9999"));
      else if (f.sort === "most_mentioned") list.sort((a, b) => (b.mention_count || 0) - (a.mention_count || 0));
      else if (f.sort === "recently_fulfilled") list.sort((a, b) => (b.fulfilled_date || "").localeCompare(a.fulfilled_date || ""));
      else list.sort((a, b) => (b.first_promised_date || "").localeCompare(a.first_promised_date || ""));
      STATE.total = list.length;
      STATE.items = list.slice(offset, offset + f.pageSize);
    }

    renderItems();
    renderPagination();
  }

  function formatStatusChip(it) {
    const label = STATUS_LABEL[it.status] || it.status;
    if (it.status === "fulfilled" && it.days_to_fulfill != null) {
      return `${label} · ${it.days_to_fulfill} 天`;
    }
    if ((it.status === "owed" || it.status === "in_progress") && it.days_owed != null) {
      return `${label} · ${it.days_owed} 天`;
    }
    return label;
  }

  function renderItemCard(it, idx) {
    const primary = it.members?.[0] || "全员";
    const cat = catInfo(it.category);
    const m0 = it.mentions?.[0];
    const jump = m0 ? buildBiliJump(m0.bvid, m0.page, m0.start_sec, m0.bili_url) : null;
    const verifiedFul = (it.fulfillments || []).filter((f) => f.verified);
    const strengthLabel = STRENGTH_LABEL[it.promise_strength] || "";
    const strengthTitle = STRENGTH_TITLE[it.promise_strength] || "";
    const staggerIdx = Math.min(Number(idx) || 0, 6);

    const noteHtml =
      it.status === "in_progress" && it.note
        ? `<div class="note-strip is-progress"><b>进展：</b>${esc(it.note)}</div>`
        : it.status === "cancelled" && it.note
          ? `<div class="note-strip is-cancelled">${esc(it.note)}</div>`
          : "";

    const proofHtml = verifiedFul.length
      ? `<div class="proof-list">
           ${verifiedFul
             .map((f) => {
               const fj = buildBiliJump(f.bvid, f.page, f.start_sec, f.bili_url);
               return `<a class="proof-row" href="${esc(fj.href || "#")}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">
                 <span class="proof-main">
                   <span class="proof-check" aria-hidden="true">✓</span>
                   <span class="proof-title">${esc(f.title || f.bvid)}</span>
                   ${f.pub_date ? `<span class="proof-date">${esc(f.pub_date)}</span>` : ""}
                 </span>
                 <span class="proof-kind">${esc(FULFILL_TYPE_LABEL[f.fulfill_type] || "成果")} ↗</span>
               </a>`;
             })
             .join("")}
         </div>`
      : "";

    return `
      <article class="ledger-card ${it.status === "cancelled" ? "is-cancelled" : ""}" style="--card-accent:var(--c-${KNOWN_MEMBERS.has(primary) ? primary : "全员"});--i:${staggerIdx};">
        <div class="card-top">
          <div class="card-who">
            ${(it.members || []).map((m) => `<span class="member-tag" style="${memberVars(m)}"><span class="dot"></span>${esc(m)}</span>`).join(`<span class="meta-sep">+</span>`)}
            <span class="meta-sep">·</span>
            <span>${esc(cat.label)}</span>
            ${strengthLabel ? `<span class="meta-sep mobile-strength-sep">·</span><span class="mobile-strength-tag" title="${esc(strengthTitle)}">${esc(strengthLabel)}</span>` : ""}
            ${it.first_promised_date ? `<span class="meta-sep">·</span><span>${esc(it.first_promised_date)}</span>` : ""}
          </div>
          <span class="status-pill status-${esc(it.status)}">${esc(formatStatusChip(it))}</span>
        </div>

        <h3 class="card-title">${esc(it.work_title)}</h3>
        ${it.summary ? `<p class="card-reason">${esc(it.summary)}</p>` : ""}

        ${
          m0
            ? `<div class="quote-line">
                 <div class="quote-text">“${esc(m0.quote || "")}”</div>
                 <div class="quote-src">${esc(m0.pub_date)} · ${esc(m0.up_name || "")}直播间 · ${esc(m0.bvid)}${m0.page > 1 ? ` P${m0.page}` : ""} · ${fmtSec(m0.start_sec)}</div>
               </div>`
            : ""
        }
        ${noteHtml}
        ${proofHtml}

        <div class="card-foot">
          <div class="foot-links">
            <button type="button" class="text-act primary" data-open-id="${it.id}">详情与上下文</button>
            ${jump?.href ? `<a class="text-act foot-original-link" href="${esc(jump.href)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">B 站原片 ↗</a>` : ""}
            ${m0?.bvid ? `<a class="text-act is-secondary-mobile" href="${esc(buildCorpusSessionUrl(m0.bvid))}" target="_blank" rel="noopener noreferrer">查本场字幕</a>` : ""}
            <button type="button" class="text-act is-secondary-mobile" data-share-id="${it.id}">复制链接</button>
            ${feedbackEnabled() ? `<button type="button" class="text-act feedback-card-action" data-feedback-id="${it.id}">有错误？点这里纠正</button>` : ""}
          </div>
          <span class="strength-tag" title="${esc(strengthTitle)}">${esc(strengthLabel)}</span>
        </div>
      </article>`;
  }

  function renderItems() {
    const grid = document.getElementById("ledgerGrid");
    const empty = document.getElementById("emptyState");
    const startIdx = STATE.total ? (STATE.filters.page - 1) * STATE.filters.pageSize + 1 : 0;
    const endIdx = Math.min(STATE.total, STATE.filters.page * STATE.filters.pageSize);
    document.getElementById("resultSummary").textContent = STATE.total
      ? `第 ${startIdx}–${endIdx} 条 · 共 ${STATE.total} 笔账目`
      : `共 0 笔账目`;

    if (!STATE.items.length) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");

    const useTimeGroups = STATE.filters.sort === "newest" || STATE.filters.sort === "oldest" || STATE.filters.sort === "recently_fulfilled";
    let lastYm = "";
    const parts = [];
    for (let idx = 0; idx < STATE.items.length; idx++) {
      const it = STATE.items[idx];
      if (useTimeGroups) {
        const rawDate = STATE.filters.sort === "recently_fulfilled" ? (it.fulfilled_date || it.first_promised_date || "") : (it.first_promised_date || "");
        const ym = rawDate.length >= 7 ? `${rawDate.slice(0, 4)} 年 ${rawDate.slice(5, 7)} 月` : "时间待定";
        if (ym !== lastYm) {
          lastYm = ym;
          parts.push(`<div class="time-group-header">${esc(ym)}</div>`);
        }
      }
      parts.push(renderItemCard(it, idx));
    }
    grid.innerHTML = parts.join("");

    grid.querySelectorAll("[data-open-id]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openItemDetail(Number(btn.dataset.openId));
      });
    });
    grid.querySelectorAll("[data-share-id]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        copyText(buildItemShareUrl(Number(btn.dataset.shareId)), "已复制本条账目链接");
      });
    });
    grid.querySelectorAll("[data-feedback-id]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const itemId = Number(btn.dataset.feedbackId);
        const item = STATE.items.find((x) => x.id === itemId)
          || STATE.staticData?.items?.find((x) => x.id === itemId);
        if (item) openItemFeedbackModal(item);
      });
    });
    grid.querySelectorAll(".ledger-card").forEach((card) => {
      card.addEventListener("click", (e) => {
        if (e.target.closest("a, button")) return;
        const openBtn = card.querySelector("[data-open-id]");
        if (openBtn) openItemDetail(Number(openBtn.dataset.openId));
      });
    });
  }

  function renderPagination() {
    const containers = [document.getElementById("paginationTop"), document.getElementById("pagination")].filter(Boolean);
    const totalPages = Math.max(1, Math.ceil(STATE.total / STATE.filters.pageSize));
    if (totalPages <= 1) {
      containers.forEach((el) => { el.innerHTML = ""; });
      return;
    }
    const cur = STATE.filters.page;

    const span = isMobileViewport() ? 1 : 2;
    const pages = [];
    for (let p = 1; p <= totalPages; p++) {
      if (p === 1 || p === totalPages || Math.abs(p - cur) <= span) pages.push(p);
      else if (pages[pages.length - 1] !== "...") pages.push("...");
    }

    const html =
      `<button type="button" class="page-btn" ${cur <= 1 ? "disabled" : ""} data-go-page="${cur - 1}">上一页</button>` +
      pages
        .map((p) =>
          p === "..."
            ? `<span class="page-dots">…</span>`
            : `<button type="button" class="page-btn ${p === cur ? "active" : ""}" data-go-page="${p}">${p}</button>`
        )
        .join("") +
      `<button type="button" class="page-btn" ${cur >= totalPages ? "disabled" : ""} data-go-page="${cur + 1}">下一页</button>`;

    containers.forEach((el) => {
      el.innerHTML = html;
      el.querySelectorAll("[data-go-page]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const target = Number(btn.dataset.goPage);
          if (target >= 1 && target <= totalPages && target !== STATE.filters.page) {
            STATE.filters.page = target;
            fetchAndRenderItems();
            smoothScrollToEl(document.getElementById("resultsSection"));
          }
        });
      });
    });
  }

  function renderDetailModalContent(item, { loadingContext = false } = {}) {
    STATE.detailItem = item;
    const cat = catInfo(item.category);
    const modalFeedbackBtn = document.getElementById("modalFeedbackBtn");
    if (modalFeedbackBtn) modalFeedbackBtn.classList.toggle("hidden", !feedbackEnabled());
    document.getElementById("modalBadges").innerHTML = `
      ${(item.members || []).map((m) => `<span class="member-tag" style="${memberVars(m)}"><span class="dot"></span>${esc(m)}</span>`).join(`<span class="meta-sep">+</span>`)}
      <span class="meta-sep">·</span>
      <span>${esc(cat.label)}</span>
      ${item.promise_strength && STRENGTH_LABEL[item.promise_strength] ? `<span class="modal-strength-tag">${esc(STRENGTH_LABEL[item.promise_strength])}</span>` : ""}
      <span class="status-pill status-${esc(item.status)}">${esc(formatStatusChip(item))}</span>
      ${item.first_promised_date ? `<span>立账 ${esc(item.first_promised_date)}</span>` : ""}
    `;
    document.getElementById("modalTitle").textContent = item.work_title;

    const verifiedFul = (item.fulfillments || []).filter((f) => f.verified);
    const fulSection = verifiedFul.length
      ? `<div class="detail-section">
           <h3>还债成果档案（${verifiedFul.length}）</h3>
           <div class="proof-list">
             ${verifiedFul
               .map((f) => {
                 const fj = buildBiliJump(f.bvid, f.page, f.start_sec, f.bili_url);
                 return `<a class="proof-row" href="${esc(fj.href || "#")}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">
                   <span class="proof-main">
                     <span class="proof-check" aria-hidden="true">✓</span>
                     <span class="proof-title">${esc(f.title || f.bvid)}${f.note ? `（${esc(f.note)}）` : ""}</span>
                     ${f.pub_date ? `<span class="proof-date">${esc(f.pub_date)}</span>` : ""}
                   </span>
                   <span class="proof-kind">${esc(FULFILL_TYPE_LABEL[f.fulfill_type] || "成果")} ↗</span>
                 </a>`;
               })
               .join("")}
           </div>
         </div>`
      : "";

    const noteSection =
      item.note && !item.note.includes("留审原因")
        ? `<div class="detail-section">
             <h3>状态说明</h3>
             <div class="note-strip ${item.status === "cancelled" ? "is-cancelled" : "is-progress"}">${esc(item.note)}</div>
           </div>`
        : "";

    const mentionsHtml = (item.mentions || [])
      .map((m) => {
        const mj = buildBiliJump(m.bvid, m.page, m.start_sec, m.bili_url);
        const ctxLines = (m.context_snapshot || [])
          .map(
            (l) => `<div class="ctx-line ${l.is_hit ? "is-hit" : ""}">
              <span class="ctx-t">${fmtSec(l.t)}</span>
              <span class="ctx-spk">${esc(l.speaker || "")}</span>
              <span>${esc(l.text || "")}</span>
            </div>`
          )
          .join("");
        const ctxBlock = ctxLines
          ? `<div class="ctx-box">${ctxLines}</div>`
          : loadingContext
            ? `<div class="ctx-box"><div class="empty-mini">正在同步《枝江数据库》实时字幕上下文…</div></div>`
            : "";
        return `<div class="timeline-node">
          <div class="tl-head">
            <span><b>${esc(MENTION_TYPE_LABEL[m.mention_type] || "记账")}</b> · ${esc(m.pub_date)} · ${esc(m.up_name || "")}直播间${m.context_live ? `<span class="live-tag" title="直接读取自《枝江数据库》最新字幕">实时字幕</span>` : ""}</span>
            <div class="tl-links">
              ${mj.href ? `<a class="text-act primary" href="${esc(mj.href)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">空降原片 (${fmtSec(m.start_sec)}) ↗</a>` : ""}
              ${m.bvid ? `<a class="text-act" href="${esc(buildCorpusSessionUrl(m.bvid))}" target="_blank" rel="noopener noreferrer">查本场字幕</a>` : ""}
            </div>
          </div>
          <div>“${esc(m.quote)}”</div>
          ${ctxBlock}
        </div>`;
      })
      .join("");

    document.getElementById("modalBody").innerHTML = `
      ${item.summary ? `<div class="detail-section"><h3>记账原因</h3><p class="detail-reason">${esc(item.summary)}</p></div>` : ""}
      ${noteSection}
      ${fulSection}
      <div class="detail-section">
        <h3>立账与催账时间线（${(item.mentions || []).length}）</h3>
        <div class="timeline">${mentionsHtml || `<div class="empty-mini">暂无原话记录</div>`}</div>
      </div>
    `;
  }

  async function openItemDetail(itemId) {
    let item = STATE.items.find((x) => x.id === itemId);
    if (!item && STATE.mode === "static" && STATE.staticData?.items) {
      item = STATE.staticData.items.find((x) => x.id === itemId);
    }

    STATE.openItemId = itemId;
    syncUrlFromFilters();

    if (item) {
      renderDetailModalContent(item, { loadingContext: STATE.mode === "api" });
      openModalAnimated(document.getElementById("detailModal"));
    }

    if (STATE.mode === "api") {
      try {
        const res = await fetch(apiUrl(`api/v1/items/${itemId}`), { cache: "no-store" });
        if (res.ok) {
          const fresh = await res.json();
          if (STATE.openItemId === itemId) {
            renderDetailModalContent(fresh, { loadingContext: false });
            const detailModalEl = document.getElementById("detailModal");
            if (detailModalEl && detailModalEl.classList.contains("hidden")) {
              openModalAnimated(detailModalEl);
            }
          }
          return;
        }
      } catch {}
    }
    if (!item) return;
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
