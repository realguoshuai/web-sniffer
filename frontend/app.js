import {
  TsToMp4Remuxer,
  UnsupportedClientRemuxError,
  pickMasterVariantUrl,
  parseMediaPlaylistClient,
  importAes128Key,
  decryptAes128Cbc,
} from "./ts_to_mp4.js?v=20261204g";

const HISTORY_KEY = "saveflow_history_v1";
const THEME_KEY = "saveflow_theme_v1";
const COOKIE_KEY = "saveflow_cookie_v1";
const MIN_HD_DIMENSION = 150;
const PHOTO_SHARE_WARN_BYTES = 200 * 1024 * 1024;
const INLINE_FILE_PROGRESS_LIMIT_BYTES = 150 * 1024 * 1024;
const FILE_BANDWIDTH_WARN_BYTES = 200 * 1024 * 1024;
const MAX_BATCH_SHARE_IMAGES = 20;
const RANGE_CONCURRENCY = 6;
const RANGE_CHUNK_BYTES = 6 * 1024 * 1024;
const RANGE_MIN_PARALLEL_BYTES = 8 * 1024 * 1024;
const RANGE_CHUNK_RETRIES = 2;
const CLIENT_HLS_CONCURRENCY = 12;
const CLIENT_HLS_WINDOW = 24;
const CLIENT_SEG_STALL_TIMEOUT_MS = 10_000;
const MAX_SSE_RETRIES = 3;
const DEFAULT_DOC_TITLE = document.title;

const SVG = {
  check: `<svg class="svg-ico-xs" viewBox="0 0 24 24"><path d="M20 6L9 17l-5-5"/></svg>`,
  download: `<svg class="svg-ico-sm" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5"/><path d="M12 15V3"/></svg>`,
  video: `<svg class="svg-ico" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="3"/><path d="M10 9l5 3-5 3V9z"/></svg>`,
  audio: `<svg class="svg-ico" viewBox="0 0 24 24"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>`,
  magnet: `<svg class="svg-ico" viewBox="0 0 24 24"><path d="M6 15v-2a6 6 0 1 1 12 0v2"/><path d="M6 15h4v4H6zM14 15h4v4h-4z"/></svg>`,
};

const state = {
  pinRequired: false,
  result: null,
  activeTab: "videos",
  selectedImageIds: new Set(),
  readyShareFiles: new Map(),
  readyBatchFiles: null,
  completedJobs: new Map(),
  bgTasks: new Map(),
  bgQueue: [],
  bgActiveTaskId: null,
  bgCollapsed: false,
  wakeLockSentinel: null,
  novelSession: null,
};

const els = {
  themeMeta: document.getElementById("theme-color-meta"),
  themeToggleBtn: document.getElementById("theme-toggle-btn"),
  themeIconSun: document.getElementById("theme-icon-sun"),
  themeIconMoon: document.getElementById("theme-icon-moon"),
  authOverlay: document.getElementById("auth-overlay"),
  authForm: document.getElementById("auth-form"),
  pinInput: document.getElementById("pin-input"),
  authError: document.getElementById("auth-error"),
  logoutBtn: document.getElementById("logout-btn"),
  urlInput: document.getElementById("url-input"),
  clearBtn: document.getElementById("clear-btn"),
  pasteSniffBtn: document.getElementById("paste-sniff-btn"),
  sniffBtn: document.getElementById("sniff-btn"),
  novelBtn: document.getElementById("novel-btn"),
  screenshotBtn: document.getElementById("screenshot-btn"),
  cookieToggleBtn: document.getElementById("cookie-toggle-btn"),
  cookieDrawer: document.getElementById("cookie-drawer"),
  cookieSavedBadge: document.getElementById("cookie-saved-badge"),
  cookieBuiltinBadge: document.getElementById("cookie-builtin-badge"),
  cookieClearBtn: document.getElementById("cookie-clear-btn"),
  mobileModeToggle: document.getElementById("mobile-mode-toggle"),
  customCookieInput: document.getElementById("custom-cookie-input"),
  bgTasksPanel: document.getElementById("bg-tasks-panel"),
  bgTasksSummary: document.getElementById("bg-tasks-summary"),
  bgWakelockBadge: document.getElementById("bg-wakelock-badge"),
  bgTasksList: document.getElementById("bg-tasks-list"),
  bgTasksClearBtn: document.getElementById("bg-tasks-clear-btn"),
  bgTasksToggleBtn: document.getElementById("bg-tasks-toggle-btn"),
  loadingPanel: document.getElementById("loading-panel"),
  loadingTitle: document.getElementById("loading-title"),
  loadingSub: document.getElementById("loading-sub"),
  resultPanel: document.getElementById("result-panel"),
  resultPageTitle: document.getElementById("result-page-title"),
  deepSniffBtn: document.getElementById("deep-sniff-btn"),
  resultElapsed: document.getElementById("result-elapsed"),
  resultPageUrl: document.getElementById("result-page-url"),
  resultWarnings: document.getElementById("result-warnings"),
  novelHintBanner: document.getElementById("novel-hint-banner"),
  novelHintText: document.getElementById("novel-hint-text"),
  novelHintBtn: document.getElementById("novel-hint-btn"),
  videoCount: document.getElementById("video-count"),
  audioCount: document.getElementById("audio-count"),
  imageCount: document.getElementById("image-count"),
  fileCount: document.getElementById("file-count"),
  videosPane: document.getElementById("videos-pane"),
  audiosPane: document.getElementById("audios-pane"),
  imagesPane: document.getElementById("images-pane"),
  filesPane: document.getElementById("files-pane"),
  videosList: document.getElementById("videos-list"),
  videosEmpty: document.getElementById("videos-empty"),
  audiosList: document.getElementById("audios-list"),
  audiosEmpty: document.getElementById("audios-empty"),
  imagesGrid: document.getElementById("images-grid"),
  imagesEmpty: document.getElementById("images-empty"),
  filesList: document.getElementById("files-list"),
  filesEmpty: document.getElementById("files-empty"),
  filterSmallToggle: document.getElementById("filter-small-toggle"),
  selectAllBtn: document.getElementById("select-all-btn"),
  clearSelectBtn: document.getElementById("clear-select-btn"),
  batchBar: document.getElementById("batch-bar"),
  batchCount: document.getElementById("batch-count"),
  batchPhotosBtn: document.getElementById("batch-photos-btn"),
  batchZipBtn: document.getElementById("batch-zip-btn"),
  historyPanel: document.getElementById("history-panel"),
  historyList: document.getElementById("history-list"),
  clearHistoryBtn: document.getElementById("clear-history-btn"),
  previewModal: document.getElementById("preview-modal"),
  modalTitle: document.getElementById("modal-title"),
  modalBody: document.getElementById("modal-body"),
  modalFooter: document.getElementById("modal-footer"),
  modalClose: document.getElementById("modal-close"),
  novelModal: document.getElementById("novel-modal"),
  novelModalTitle: document.getElementById("novel-modal-title"),
  novelModalClose: document.getElementById("novel-modal-close"),
  novelSummary: document.getElementById("novel-summary"),
  novelRangeRow: document.getElementById("novel-range-row"),
  novelStartInput: document.getElementById("novel-start-input"),
  novelEndInput: document.getElementById("novel-end-input"),
  novelChapterPreview: document.getElementById("novel-chapter-preview"),
  novelProgressBox: document.getElementById("novel-progress-box"),
  novelExportTxtBtn: document.getElementById("novel-export-txt-btn"),
  novelExportEpubBtn: document.getElementById("novel-export-epub-btn"),
  toast: document.getElementById("toast"),
};

// Theme (Auto follow iOS system + manual override)
function applyTheme(theme) {
  const isDark = theme === "dark";
  document.documentElement.dataset.theme = isDark ? "dark" : "light";
  els.themeIconSun.classList.toggle("hidden", !isDark);
  els.themeIconMoon.classList.toggle("hidden", isDark);
  if (els.themeMeta) {
    els.themeMeta.setAttribute("content", isDark ? "#090B12" : "#F5F7FC");
  }
}

function initTheme() {
  const saved = localStorage.getItem(THEME_KEY);
  if (saved === "dark" || saved === "light") {
    applyTheme(saved);
  } else {
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(prefersDark ? "dark" : "light");
  }
}

els.themeToggleBtn.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem(THEME_KEY, next);
  applyTheme(next);
});

els.cookieToggleBtn.addEventListener("click", () => {
  const open = els.cookieDrawer.classList.toggle("hidden") === false;
  els.cookieToggleBtn.classList.toggle("active", open);
  els.cookieToggleBtn.setAttribute("aria-expanded", String(open));
  if (open) els.customCookieInput.focus();
});

function loadSavedCookie() {
  try {
    return localStorage.getItem(COOKIE_KEY) || "";
  } catch {
    return "";
  }
}

/**
 * Normalize a pasted cookie so the user can paste straight from devtools without cleanup:
 * strips a leading "Cookie:" header name, unwraps surrounding quotes, and flattens line breaks
 * into a single "a=1; b=2" header. Empty pairs are dropped.
 */
function normalizeCookie(raw) {
  let text = (raw || "").replace(/\r\n?/g, "\n").trim();
  if (!text) return "";
  text = text.replace(/^cookie\s*:\s*/i, "");
  text = text.replace(/\n[\s]*/g, "; ");
  if (
    (text.startsWith('"') && text.endsWith('"')) ||
    (text.startsWith("'") && text.endsWith("'"))
  ) {
    text = text.slice(1, -1);
  }
  return text
    .split(";")
    .map((part) => part.trim())
    .filter((part) => part && part.includes("="))
    .join("; ");
}

function persistCookie(raw) {
  const value = normalizeCookie(raw);
  try {
    if (value) {
      localStorage.setItem(COOKIE_KEY, value);
    } else {
      localStorage.removeItem(COOKIE_KEY);
    }
  } catch {
    // Storage may be unavailable (private mode / quota); cookie then lives only for this page load.
  }
  syncCookieUi(value);
}

/** Domains of the server-side built-in cookie; empty when the app ships without one. */
let builtinCookieDomains = [];

function syncCookieUi(value) {
  const hasValue = Boolean((value || "").trim());
  els.cookieSavedBadge.classList.toggle("hidden", !hasValue);
  // "清除已记住" only makes sense when a cookie was actually pasted on this device.
  els.cookieClearBtn.classList.toggle("hidden", !hasValue);
  // Mark the pill so the user can tell a cookie is remembered without opening the drawer.
  const builtin = builtinCookieDomains.length > 0;
  const marked = hasValue || builtin;
  els.cookieToggleBtn.classList.toggle("has-cookie", marked);
  els.cookieToggleBtn.title = marked ? "已记住 Cookie（点击查看或修改）" : "";
  // The built-in cookie only exists when the server was configured with one (DEFAULT_COOKIE / cookie.txt).
  // It sits outside the drawer so a first-time visitor learns no pasting is needed at all.
  els.cookieBuiltinBadge.classList.toggle("hidden", !builtin);
  if (builtin) {
    els.cookieBuiltinBadge.textContent = `✓ 内置 Cookie 已启用：${builtinCookieDomains.join("、")}，无需粘贴`;
  }
}

/**
 * Ask the backend whether it ships with a built-in cookie. Only the domains come back —
 * the value itself never leaves the server — which is enough to tell the user that no
 * pasting is needed on this device.
 */
async function initBuiltinCookie() {
  try {
    const res = await fetch("/api/cookie/status", { credentials: "same-origin" });
    if (!res.ok) return;
    const data = await res.json();
    builtinCookieDomains = Array.isArray(data.domains) ? data.domains : [];
  } catch {
    // Offline or blocked: fall back to the locally remembered cookie only.
    builtinCookieDomains = [];
  }
  syncCookieUi(loadSavedCookie());
}

function initSavedCookie() {
  const saved = loadSavedCookie();
  if (saved) {
    els.customCookieInput.value = saved;
  }
  syncCookieUi(saved);
}

/** Current cookie in header form (normalized), regardless of how it was pasted. */
function currentCookie() {
  return normalizeCookie(els.customCookieInput.value);
}

els.customCookieInput.addEventListener("input", () => {
  persistCookie(els.customCookieInput.value);
});

// Show the cleaned one-line form once the user leaves the field, so what runs is what they see.
els.customCookieInput.addEventListener("blur", () => {
  const normalized = currentCookie();
  if (normalized !== els.customCookieInput.value) {
    els.customCookieInput.value = normalized;
    persistCookie(normalized);
  }
});

els.cookieClearBtn.addEventListener("click", () => {
  els.customCookieInput.value = "";
  persistCookie("");
  showToast("已清除记住的 Cookie", 2200);
});

let toastTimer = null;
function showToast(message, durationMs = 2800) {
  els.toast.textContent = message;
  els.toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), durationMs);
}

function extractFirstUrl(text) {
  const match = text.match(/https?:\/\/[^\s"'<>]+/i);
  return match ? match[0].replace(/[),.;!?，。；！？]+$/, "") : text.trim();
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(val >= 100 || idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function formatDuration(sec) {
  if (!sec || sec <= 0) return "";
  const total = Math.round(sec);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return h > 0
    ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
    : `${m}:${String(s).padStart(2, "0")}`;
}

async function apiJson(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (res.status === 401) {
    showAuthLock();
    throw new Error("访问口令已失效，请重新验证");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `请求失败 (${res.status})`);
  }
  return data;
}

function showAuthLock() {
  els.authOverlay.classList.remove("hidden");
  els.pinInput.focus();
}

async function checkAuth() {
  const status = await apiJson("/api/auth/status");
  state.pinRequired = status.pin_required;
  els.logoutBtn.classList.toggle("hidden", !status.pin_required);
  if (status.pin_required && !status.authenticated) {
    showAuthLock();
  }
}

function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
  } catch {
    return [];
  }
}

function saveHistory(url, title) {
  const list = loadHistory().filter((item) => item.url !== url);
  list.unshift({ url, title: title || url, ts: Date.now() });
  localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, 20)));
  renderHistory();
}

function deleteHistoryItem(url) {
  const list = loadHistory().filter((item) => item.url !== url);
  localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
  renderHistory();
}

function renderHistory() {
  const list = loadHistory();
  if (!list.length) {
    els.historyPanel.classList.add("hidden");
    return;
  }
  els.historyPanel.classList.remove("hidden");
  els.historyList.innerHTML = "";
  for (const item of list) {
    const li = document.createElement("li");
    li.className = "history-item";
    li.innerHTML = `
      <div class="history-item-info">
        <div class="history-item-title"></div>
        <div class="history-item-url"></div>
      </div>
      <div class="history-item-actions">
        <span class="badge badge-accent">复嗅</span>
        <button class="history-del-btn" type="button" title="删除此条记录" aria-label="删除此条记录">×</button>
      </div>
    `;
    li.querySelector(".history-item-title").textContent = item.title;
    li.querySelector(".history-item-url").textContent = item.url;
    li.querySelector(".history-del-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      deleteHistoryItem(item.url);
    });
    li.addEventListener("click", () => {
      els.urlInput.value = item.url;
      syncClearButton();
      runSniff(item.url);
    });
    els.historyList.appendChild(li);
  }
}

function syncClearButton() {
  els.clearBtn.classList.toggle("hidden", !els.urlInput.value.trim());
}

function setBusy(busy, title = "正在深度嗅探网页资源...", sub = "自动分流大站解析、小众网页抓包与文件识别") {
  els.pasteSniffBtn.disabled = busy;
  els.sniffBtn.disabled = busy;
  els.novelBtn.disabled = busy;
  els.screenshotBtn.disabled = busy;
  els.loadingTitle.textContent = title;
  els.loadingSub.textContent = sub;
  els.loadingPanel.classList.toggle("hidden", !busy);
}

function getRequestPayload(url, { forceBrowser = false } = {}) {
  const cookie = currentCookie();
  const payload = {
    url,
    mobile_mode: els.mobileModeToggle.checked,
    custom_cookie: cookie || null,
  };
  if (forceBrowser) {
    payload.force_browser = true;
  }
  return payload;
}

async function runSniff(rawInput, { forceBrowser = false } = {}) {
  const url = extractFirstUrl(rawInput || els.urlInput.value);
  if (!url || !/^https?:\/\//i.test(url)) {
    showToast("请输入有效的 http:// 或 https:// 网页链接");
    return;
  }
  els.urlInput.value = url;
  syncClearButton();
  state.selectedImageIds.clear();
  state.readyShareFiles.clear();
  if (state.completedJobs.size > 30) {
    state.completedJobs.clear();
  }
  state.readyBatchFiles = null;
  updateBatchBar();

  setBusy(
    true,
    forceBrowser ? "正在启动浏览器深度嗅探..." : "正在深度嗅探网页资源...",
    forceBrowser
      ? "跳过静态快路径，完整执行页面脚本并捕获动态视频流"
      : "自动分流大站解析、小众网页抓包与文件识别"
  );
  try {
    const result = await apiJson("/api/sniff", {
      method: "POST",
      body: JSON.stringify(getRequestPayload(url, { forceBrowser })),
    });
    state.result = result;
    saveHistory(result.page_url || url, result.page_title);
    renderResult();

    if (result.videos.length > 0) switchTab("videos");
    else if (result.audios.length > 0) switchTab("audios");
    else if (result.files.length > 0) switchTab("files");
    else if (result.images.length > 0) switchTab("images");
    else switchTab("videos");

    showToast(
      `嗅探完成：视频 ${result.videos.length} · 音频 ${result.audios.length} · 图片 ${result.images.length} · 文件 ${result.files.length}`
    );
  } catch (err) {
    showToast(err.message || "嗅探失败", 3600);
  } finally {
    setBusy(false);
  }
}

async function runScreenshot() {
  const url = extractFirstUrl(els.urlInput.value);
  if (!url || !/^https?:\/\//i.test(url)) {
    showToast("请先输入要截图的网页链接");
    return;
  }
  els.urlInput.value = url;
  syncClearButton();

  setBusy(true, "正在生成整页高清长截图...", "加载页面图片并自动拼接整页内容，约需 4–10 秒");
  try {
    const shotItem = await apiJson("/api/screenshot", {
      method: "POST",
      body: JSON.stringify(getRequestPayload(url)),
    });
    openImageModal(shotItem);
    showToast(`长截图已生成 (${shotItem.width}×${shotItem.height})`);
  } catch (err) {
    showToast(err.message || "长截图失败", 3600);
  } finally {
    setBusy(false);
  }
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  els.videosPane.classList.toggle("hidden", tab !== "videos");
  els.audiosPane.classList.toggle("hidden", tab !== "audios");
  els.imagesPane.classList.toggle("hidden", tab !== "images");
  els.filesPane.classList.toggle("hidden", tab !== "files");
  updateBatchBar();
}

function getVisibleImages() {
  if (!state.result) return [];
  const onlyLarge = els.filterSmallToggle.checked;
  return state.result.images.filter((img) => {
    if (!onlyLarge) return true;
    if (!img.width && !img.height) return true;
    return Math.max(img.width || 0, img.height || 0) >= MIN_HD_DIMENSION;
  });
}

function renderResult() {
  const res = state.result;
  if (!res) return;
  els.resultPanel.classList.remove("hidden");
  els.resultPageTitle.textContent = res.page_title || "网页嗅探结果";
  els.resultPageUrl.textContent = res.page_url;
  els.resultElapsed.textContent = `${(res.elapsed_ms / 1000).toFixed(1)}s`;
  if (els.deepSniffBtn) {
    const canDeepResniff =
      res.videos.length === 0 || res.videos.some((v) => v.source === "static");
    els.deepSniffBtn.classList.toggle("hidden", !canDeepResniff);
  }

  if (res.warnings && res.warnings.length) {
    els.resultWarnings.textContent = res.warnings.join("；");
    els.resultWarnings.classList.remove("hidden");
  } else {
    els.resultWarnings.classList.add("hidden");
  }

  if (res.novel_hint) {
    const h = res.novel_hint;
    els.novelHintText.textContent = h.has_more_pages
      ? `检测到连载小说《${h.title}》（支持完整分页目录）`
      : `检测到连载小说《${h.title}》（约 ${h.chapter_count} 章）`;
    els.novelHintBanner.classList.remove("hidden");
  } else {
    els.novelHintBanner.classList.add("hidden");
  }

  els.videoCount.textContent = String(res.videos.length);
  els.audioCount.textContent = String(res.audios.length);
  els.fileCount.textContent = String(res.files.length);

  renderVideos(res.videos);
  renderAudios(res.audios);
  renderImages();
  renderFiles(res.files);
}

function subscribeJobSse(
  job,
  progressHost,
  {
    initialMessage = "处理中...",
    fallbackFilename = "",
    fallbackMime = "application/octet-stream",
    cancelMessage = "已取消任务",
    errorMessage = "任务处理失败",
    hideOnDoneDelay = 900,
    initialWidth = null,
    onDone = null,
  } = {}
) {
  return new Promise((resolve, reject) => {
    if (job.status === "done") {
      onDone?.(job);
      resolve(job);
      return;
    }

    progressHost.classList.remove("hidden");
    const fillClass = initialWidth === null ? "job-progress-fill indeterminate js-job-fill" : "job-progress-fill js-job-fill";
    const fillStyle = initialWidth === null ? "" : ` style="width: ${initialWidth}%"`;
    progressHost.innerHTML = `
      <div class="job-progress-head">
        <span class="js-job-msg"></span>
        <button class="btn btn-danger-soft btn-xs js-job-cancel" type="button">取消</button>
      </div>
      <div class="job-progress-track">
        <div class="${fillClass}"${fillStyle}></div>
      </div>
    `;

    const msgEl = progressHost.querySelector(".js-job-msg");
    const fillEl = progressHost.querySelector(".js-job-fill");
    const cancelBtn = progressHost.querySelector(".js-job-cancel");
    msgEl.textContent = job.message || initialMessage;

    let es = null;
    let settled = false;
    let sseErrors = 0;
    let reconnectTimer = null;
    let lastSnap = null;

    const cleanup = (hideDelay = 0) => {
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (es) {
        es.close();
        es = null;
      }
      if (progressHost.dataset.persist === "1") return;
      if (hideDelay > 0) {
        setTimeout(() => progressHost.classList.add("hidden"), hideDelay);
      } else {
        progressHost.classList.add("hidden");
      }
    };

    cancelBtn.addEventListener("click", () => {
      cancelBtn.disabled = true;
      fetch(`/api/jobs/${job.id}`, { method: "DELETE", credentials: "same-origin" }).catch(() => {});
      if (!settled) {
        settled = true;
        cleanup(0);
        reject(new Error(cancelMessage));
      }
    });

    const probeJobCompleted = async () => {
      try {
        const res = await fetch(`/api/jobs/${job.id}/file`, {
          credentials: "same-origin",
          headers: { Range: "bytes=0-0" },
        });
        if (res.status === 200 || res.status === 206) {
          const totalSize =
            parseTotalFromContentRange(res.headers.get("content-range")) ||
            Number(res.headers.get("content-length") || 0) ||
            lastSnap?.size ||
            0;
          await res.arrayBuffer().catch(() => {});
          return {
            ...(lastSnap || {}),
            id: job.id,
            status: "done",
            progress: 100,
            message: "处理完成",
            download_url: `/api/jobs/${job.id}/file`,
            filename: lastSnap?.filename || job.filename || fallbackFilename,
            mime: lastSnap?.mime || job.mime || fallbackMime,
            size: totalSize,
          };
        }
      } catch {
        // Probe failed; fall through to error.
      }
      return null;
    };

    const connectSse = () => {
      if (settled) return;
      if (es) {
        es.close();
        es = null;
      }
      const stream = new EventSource(`/api/jobs/${job.id}/events`, { withCredentials: true });
      es = stream;

      stream.onmessage = (event) => {
        if (settled || es !== stream) return;
        let snap;
        try {
          snap = JSON.parse(event.data);
        } catch {
          return;
        }
        sseErrors = 0;
        lastSnap = snap;
        msgEl.textContent = snap.message || "处理中...";
        if (typeof snap.progress === "number") {
          fillEl.classList.remove("indeterminate");
          fillEl.style.width = `${snap.progress}%`;
        } else {
          fillEl.classList.add("indeterminate");
        }

        if (snap.status === "done" && !settled) {
          settled = true;
          onDone?.(snap);
          cleanup(hideOnDoneDelay);
          resolve(snap);
        } else if (snap.status === "cancelled" && !settled) {
          settled = true;
          cleanup(0);
          reject(new Error(cancelMessage));
        } else if (snap.status === "error" && !settled) {
          settled = true;
          cleanup(0);
          reject(new Error(snap.error || errorMessage));
        }
      };

      stream.onerror = async () => {
        if (settled || es !== stream) return;
        stream.close();
        es = null;
        sseErrors += 1;

        if (sseErrors <= MAX_SSE_RETRIES) {
          msgEl.textContent = `进度连接波动，正在重连 (${sseErrors}/${MAX_SSE_RETRIES})...`;
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            connectSse();
          }, 1000 * sseErrors);
          return;
        }

        msgEl.textContent = "正在确认云端任务状态...";
        const recovered = await probeJobCompleted();
        if (settled) return;
        if (recovered) {
          settled = true;
          onDone?.(recovered);
          fillEl.classList.remove("indeterminate");
          fillEl.style.width = "100%";
          msgEl.textContent = "云端已完成，准备拉取...";
          cleanup(hideOnDoneDelay);
          resolve(recovered);
          return;
        }

        settled = true;
        cleanup(0);
        reject(new Error("进度连接中断，请点击下方「重试」"));
      };
    };

    connectSse();
  });
}

async function runMediaJob(item, kind, progressHost, { force = false } = {}) {
  const cacheKey = `${item.id}:${kind}`;
  if (force) {
    state.completedJobs.delete(cacheKey);
  } else {
    const existing = state.completedJobs.get(cacheKey);
    if (existing && existing.download_url) {
      try {
        const res = await fetch(existing.download_url, {
          credentials: "same-origin",
          headers: { Range: "bytes=0-0" },
        });
        if (res.ok || res.status === 206) {
          res.body?.cancel?.().catch(() => {});
          return existing;
        }
      } catch {
        // Stale cache; fall through to recreate.
      }
      state.completedJobs.delete(cacheKey);
    }
  }

  const jobPayload = { media_id: item.id, kind };
  if (force) jobPayload.force = true;
  const job = await apiJson("/api/jobs", {
    method: "POST",
    body: JSON.stringify(jobPayload),
  });

  return subscribeJobSse(job, progressHost, {
    initialMessage: "处理中...",
    fallbackFilename: item.filename,
    fallbackMime: kind === "extract_mp3" ? "audio/mpeg" : "video/mp4",
    cancelMessage: "已取消任务",
    errorMessage: "媒体处理失败",
    hideOnDoneDelay: 900,
    onDone: (snap) => state.completedJobs.set(cacheKey, snap),
  });
}

function getJobKindForVideo(video) {
  if (video.source === "ytdlp" && video.requires_job) return "ytdlp_mp4";
  if (video.is_hls) return "hls_mp4";
  if (video.requires_job) return "dash_mux";
  return null;
}

function extractDisplayHost(rawUrl) {
  try {
    return new URL(rawUrl).hostname.replace(/^www\./i, "");
  } catch {
    return "";
  }
}

function renderVideos(videos) {
  els.videosList.innerHTML = "";
  els.videosEmpty.classList.toggle("hidden", videos.length > 0);

  const sourceLabels = {
    network: "网络抓包",
    dom: "页面节点",
    script: "脚本提取",
    static: "极速静态",
    ytdlp: "平台解析",
    direct: "直链资源",
  };

  for (const video of videos) {
    const card = document.createElement("article");
    card.className = "media-card";

    const primaryBadge = video.label
      ? video.label
      : video.is_hls
      ? "HLS → MP4"
      : video.ext.toUpperCase();

    const tags = [
      `<span class="badge badge-accent">${primaryBadge}</span>`,
      `<span class="badge">${sourceLabels[video.source] || video.source}</span>`,
    ];
    if (video.width && video.height) tags.push(`<span class="badge">${video.width}×${video.height}</span>`);
    if (video.duration) tags.push(`<span class="badge">${formatDuration(video.duration)}</span>`);
    if (video.size) {
      tags.push(`<span class="badge">${video.size_estimated ? "约 " : ""}${formatBytes(video.size)}</span>`);
    }
    if (video.direct_ok && !video.requires_job) {
      tags.push(`<span class="badge badge-direct">可直连 · 0流量</span>`);
    }
    const cdnHost = extractDisplayHost(video.url);
    const isHugeForIOS = isIOSDevice() && Boolean(video.size && video.size > INLINE_FILE_PROGRESS_LIMIT_BYTES);
    if (isHugeForIOS) {
      tags.push(`<span class="badge badge-warn">超大文件 · 走 Safari 下载</span>`);
    }

    let videoActionsHtml = "";
    if (isHugeForIOS && !video.requires_job) {
      videoActionsHtml = `
        <a class="btn btn-primary btn-sm js-safari-direct" style="text-decoration:none;display:inline-flex;align-items:center;justify-content:center">在 Safari 打开并下载</a>
        <button class="btn btn-glass btn-sm js-safari-copy" type="button">复制下载直链</button>
        <button class="btn btn-soft btn-sm js-photos" type="button">强行存相册</button>
        <button class="btn btn-glass btn-sm js-preview" type="button">预览</button>
        <button class="btn btn-soft btn-sm js-mp3" type="button">提 MP3</button>
      `;
    } else if (isHugeForIOS && video.requires_job) {
      videoActionsHtml = `
        <button class="btn btn-primary btn-sm js-file" type="button">合成后 Safari 下载</button>
        <button class="btn btn-soft btn-sm js-photos" type="button">强行存相册</button>
        <button class="btn btn-glass btn-sm js-preview" type="button">预览</button>
        <button class="btn btn-soft btn-sm js-mp3" type="button">提 MP3</button>
      `;
    } else {
      videoActionsHtml = `
        <button class="btn btn-glass btn-sm js-preview" type="button">预览</button>
        <button class="btn btn-primary btn-sm js-photos" type="button">存到相册</button>
        <button class="btn btn-glass btn-sm js-file" type="button">${video.direct_ok && !video.requires_job ? "手机直下" : "存到文件"}</button>
        <button class="btn btn-soft btn-sm js-mp3" type="button">提 MP3</button>
      `;
    }

    card.innerHTML = `
      <div class="media-card-head">
        <div class="type-tile tile-video">${SVG.video}</div>
        <div class="media-info">
          <div class="media-name"></div>
          <p class="media-source-url muted url-truncate"></p>
        </div>
      </div>
      <div class="media-tags">${tags.join("")}</div>
      <div class="job-progress-box hidden"></div>
      <div class="video-player-wrap hidden"></div>
      <div class="video-actions">${videoActionsHtml}</div>
    `;
    card.querySelector(".media-name").textContent = video.filename;
    card.querySelector(".media-source-url").textContent = video.url;
    if (cdnHost) {
      const hostTag = document.createElement("span");
      hostTag.className = "badge badge-host";
      hostTag.title = `来源 CDN：${cdnHost}`;
      hostTag.textContent = cdnHost;
      card.querySelector(".media-tags").appendChild(hostTag);
    }

    const progressBox = card.querySelector(".job-progress-box");
    const previewWrap = card.querySelector(".video-player-wrap");
    const previewBtn = card.querySelector(".js-preview");
    const photosBtn = card.querySelector(".js-photos");
    const fileBtn = card.querySelector(".js-file");
    const mp3Btn = card.querySelector(".js-mp3");
    const safariDirectLink = card.querySelector(".js-safari-direct");
    const safariCopyBtn = card.querySelector(".js-safari-copy");

    previewBtn.addEventListener("click", () =>
      handleVideoPreview(video, previewWrap, previewBtn, progressBox)
    );
    if (photosBtn) {
      photosBtn.addEventListener("click", () =>
        handleSaveToPhotos(video, photosBtn, progressBox)
      );
    }
    if (fileBtn) {
      fileBtn.addEventListener("click", () => {
        if (video.direct_ok && !video.requires_job) {
          triggerDirectPhoneDownload(video.url, video.filename);
        } else {
          handleSaveToFile(video, fileBtn, progressBox);
        }
      });
    }
    if (safariDirectLink && safariCopyBtn) {
      wireDirectSafariButtons(safariDirectLink, safariCopyBtn, {
        rawProxyUrl: `/api/media/${video.id}?download=1`,
        directOk: Boolean(video.direct_ok),
        directUrl: video.url,
      });
    }
    mp3Btn.addEventListener("click", () =>
      handleExtractMp3(video, mp3Btn, progressBox)
    );

    els.videosList.appendChild(card);
  }
}

async function resolveVideoMediaUrl(video, progressBox, { force = false } = {}) {
  const jobKind = getJobKindForVideo(video);
  if (!jobKind) {
    return { url: `/api/media/${video.id}`, filename: video.filename, mime: video.mime };
  }
  const job = await runMediaJob(video, jobKind, progressBox, { force });
  video.size = job.size || video.size;
  return { url: job.download_url, filename: job.filename, mime: job.mime };
}

async function handleVideoPreview(video, wrap, btn, progressBox) {
  if (!wrap.classList.contains("hidden")) {
    wrap.innerHTML = "";
    wrap.classList.add("hidden");
    btn.textContent = "预览";
    return;
  }
  btn.disabled = true;
  try {
    const resolved = await resolveVideoMediaUrl(video, progressBox);
    wrap.innerHTML = "";
    const statusBanner = document.createElement("div");
    statusBanner.className = "preview-status";
    statusBanner.textContent = "正在加载视频预览...";

    const player = document.createElement("video");
    player.controls = true;
    player.playsInline = true;
    player.preload = "metadata";
    player.src = resolved.url;

    player.addEventListener("loadedmetadata", () => statusBanner.classList.add("hidden"));
    player.addEventListener("error", async () => {
      let reason = "视频编码暂不支持浏览器直接预览，可点「存到文件」下载观看";
      try {
        const probe = await fetch(resolved.url, {
          credentials: "same-origin",
          headers: { Range: "bytes=0-0" },
        });
        if (!probe.ok) {
          const body = await probe.json().catch(() => ({}));
          reason = body.detail || `预览失败 (HTTP ${probe.status})`;
        }
      } catch {
        reason = "网络异常，无法加载视频预览";
      }
      statusBanner.textContent = reason;
      statusBanner.classList.add("error");
      statusBanner.classList.remove("hidden");
    });

    wrap.append(player, statusBanner);
    wrap.classList.remove("hidden");
    btn.textContent = "收起";
  } catch (err) {
    showToast(err.message || "预览准备失败", 3500);
  } finally {
    btn.disabled = false;
  }
}

function flashBtnQueued(btn, origHtml) {
  if (!btn || btn.classList.contains("img-quick-save")) return;
  btn.textContent = "已加入后台 ✓";
  setTimeout(() => {
    if (btn.isConnected && btn.textContent === "已加入后台 ✓") {
      btn.innerHTML = origHtml;
    }
  }, 1400);
}

function hasActiveBgWork() {
  for (const t of state.bgTasks.values()) {
    if (t.status === "running" || t.status === "queued") return true;
  }
  return false;
}

async function acquireWakeLock() {
  if (!navigator.wakeLock || state.wakeLockSentinel || document.visibilityState !== "visible") {
    return;
  }
  try {
    const sentinel = await navigator.wakeLock.request("screen");
    if (!hasActiveBgWork()) {
      await sentinel.release().catch(() => {});
      return;
    }
    state.wakeLockSentinel = sentinel;
    els.bgWakelockBadge?.classList.remove("hidden");
    sentinel.addEventListener("release", () => {
      if (state.wakeLockSentinel === sentinel) {
        state.wakeLockSentinel = null;
        els.bgWakelockBadge?.classList.add("hidden");
      }
    });
  } catch {
    // Low-power mode or permission denied; silently skip wake lock.
  }
}

function releaseWakeLock() {
  const sentinel = state.wakeLockSentinel;
  state.wakeLockSentinel = null;
  els.bgWakelockBadge?.classList.add("hidden");
  if (sentinel) {
    sentinel.release().catch(() => {});
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && hasActiveBgWork()) {
    void acquireWakeLock();
  }
});

function syncBgTasksHeader() {
  if (!els.bgTasksPanel) return;
  const tasks = Array.from(state.bgTasks.values());
  if (tasks.length === 0) {
    els.bgTasksPanel.classList.add("hidden");
    els.bgTasksPanel.classList.remove("has-active");
    releaseWakeLock();
    document.title = DEFAULT_DOC_TITLE;
    return;
  }
  els.bgTasksPanel.classList.remove("hidden");
  let active = 0;
  let queued = 0;
  let done = 0;
  let unsavedDone = 0;
  for (const t of tasks) {
    if (t.status === "running") active++;
    else if (t.status === "queued") queued++;
    else if (t.status === "done") {
      done++;
      if (!t.saved) unsavedDone++;
    }
  }
  const busyCount = active + queued;
  els.bgTasksPanel.classList.toggle("has-active", busyCount > 0);
  if (busyCount > 0) {
    void acquireWakeLock();
    document.title = `[下载中 ${busyCount}] ${DEFAULT_DOC_TITLE}`;
  } else {
    releaseWakeLock();
    document.title = unsavedDone > 0 ? `[已就绪 ${unsavedDone}] ${DEFAULT_DOC_TITLE}` : DEFAULT_DOC_TITLE;
  }

  const parts = [];
  if (active > 0) parts.push(`下载中 ${active}`);
  if (queued > 0) parts.push(`排队 ${queued}`);
  if (done > 0) parts.push(`已就绪 ${done}`);
  els.bgTasksSummary.textContent = parts.length
    ? `后台下载 (${tasks.length}) · ${parts.join(" · ")}`
    : `后台下载 (${tasks.length})`;
  els.bgTasksClearBtn.classList.toggle("hidden", done === 0 && !tasks.some((t) => t.status === "error"));
  els.bgTasksList.classList.toggle("hidden", state.bgCollapsed);
  els.bgTasksToggleBtn.textContent = state.bgCollapsed ? "展开" : "收起";

  const seqEls = els.bgTasksList.querySelectorAll(".bg-task-seq");
  seqEls.forEach((el, idx) => {
    el.textContent = `#${idx + 1}`;
  });
}

function flashBgTaskCard(task) {
  if (!task?.el) return;
  task.el.classList.remove("flash-highlight");
  void task.el.offsetWidth;
  task.el.classList.add("flash-highlight");
  task.el.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
  setTimeout(() => task.el.classList.remove("flash-highlight"), 1200);
}

function markBgTaskSaved(task) {
  if (!task || !state.bgTasks.has(task.id)) return;
  task.saved = true;
  task.el.classList.add("done", "saved");
  task.badgeEl.classList.remove("badge-accent", "badge-warn");
  task.badgeEl.classList.add("badge-direct");
  task.badgeEl.textContent = `${task.modeLabel} · 已保存 ✓`;
  syncBgTasksHeader();
}

function releaseBgTaskMemory(task) {
  if (!task || !state.bgTasks.has(task.id)) return;
  removeBgTask(task.id);
  showToast("已释放该视频内存", 2200);
}

function renderBgQueuedBody(task) {
  task.bodyEl.classList.remove("hidden");
  task.bodyEl.innerHTML = `
    <div class="job-progress-head">
      <span class="js-job-msg">排队中 · 等待前一个任务完成...</span>
      <button class="btn btn-danger-soft btn-xs js-bg-cancel-q" type="button">取消</button>
    </div>
  `;
  task.bodyEl.querySelector(".js-bg-cancel-q").addEventListener("click", () => removeBgTask(task.id));
}

function restartBgTask(taskId) {
  const task = state.bgTasks.get(taskId);
  if (!task || (task.status !== "error" && task.status !== "done")) return;
  const cachePrefix = `${task.item.id}:`;
  for (const key of Array.from(state.completedJobs.keys())) {
    if (key.startsWith(cachePrefix)) {
      state.completedJobs.delete(key);
    }
  }
  task.status = "queued";
  task.cancelled = false;
  task.saved = false;
  task.forceFresh = true;
  task.readyFile = null;
  task.el.classList.remove("error", "done", "saved");
  task.badgeEl.classList.remove("badge-warn", "badge-direct");
  task.badgeEl.classList.add("badge-accent");
  task.badgeEl.textContent = task.modeLabel;
  renderBgQueuedBody(task);
  if (!state.bgQueue.includes(taskId)) {
    state.bgQueue.push(taskId);
  }
  state.bgCollapsed = false;
  syncBgTasksHeader();
  flashBgTaskCard(task);
  showToast("已重新加入后台下载队列", 2600);
  void pumpBgQueue();
}

function removeBgTask(taskId) {
  const task = state.bgTasks.get(taskId);
  if (!task) return;
  task.cancelled = true;
  if (task.status === "running") {
    const cancelBtn = task.bodyEl.querySelector(".js-job-cancel");
    if (cancelBtn) cancelBtn.click();
  }
  task.readyFile = null;
  task.el.remove();
  state.bgTasks.delete(taskId);
  const qIdx = state.bgQueue.indexOf(taskId);
  if (qIdx >= 0) state.bgQueue.splice(qIdx, 1);
  syncBgTasksHeader();
}

function clearDoneBgTasks() {
  for (const [id, task] of Array.from(state.bgTasks.entries())) {
    if (task.status === "done" || task.status === "error") {
      removeBgTask(id);
    }
  }
}

function enqueueBgDownloadTask({ item, mode, modeLabel, runner }) {
  const dedupeKey = `${item.id}:${mode}`;
  for (const existing of state.bgTasks.values()) {
    if (existing.dedupeKey !== dedupeKey) continue;
    state.bgCollapsed = false;
    syncBgTasksHeader();
    flashBgTaskCard(existing);

    if (existing.status === "done" && existing.readyFile) {
      shareFilesToPhotos([existing.readyFile])
        .then(() => {
          markBgTaskSaved(existing);
          showToast("已再次打开系统保存面板，可点「存储视频 / 存储到文件」");
        })
        .catch((err) => {
          if (err.name === "AbortError") {
            showToast("已取消本次保存面板，可随时再点保存或点后台卡片「重新下载」", 3200);
          } else if (err.name === "ShareBusyError") {
            showToast("系统保存面板正在打开中，请稍候...", 2000);
          } else if (err.message === "UNSUPPORTED_SHARE") {
            const blobUrl = URL.createObjectURL(existing.readyFile);
            triggerNativeDownload(blobUrl, existing.readyFile.name);
            setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
            markBgTaskSaved(existing);
            showToast("已再次保存本地文件到「下载」", 3000);
          } else {
            showToast("请点上方后台栏的绿色按钮保存，或点「重新下载」", 3400);
          }
        });
      return { task: existing, queued: false };
    }
    if (existing.status === "done") {
      restartBgTask(existing.id);
      return { task: existing, queued: true };
    }
    if (existing.status === "queued" || existing.status === "running") {
      showToast("该资源已在后台下载队列中，可继续贴新链接嗅探", 3000);
      return { task: existing, queued: false };
    }
    if (existing.status === "error") {
      restartBgTask(existing.id);
      return { task: existing, queued: true };
    }
  }

  const taskId = `bg_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
  const card = document.createElement("div");
  card.className = "bg-task-item";
  card.innerHTML = `
    <div class="bg-task-top">
      <div class="bg-task-name-wrap">
        <span class="bg-task-seq"></span>
        <span class="badge badge-accent js-bg-badge"></span>
        <span class="bg-task-name"></span>
      </div>
      <button class="bg-task-remove" type="button" title="取消/移除并释放内存" aria-label="移除">×</button>
    </div>
    <div class="job-progress-box bg-task-body" data-persist="1"></div>
  `;
  const badgeEl = card.querySelector(".js-bg-badge");
  const nameEl = card.querySelector(".bg-task-name");
  const bodyEl = card.querySelector(".bg-task-body");
  badgeEl.textContent = modeLabel;
  nameEl.textContent = item.filename || "媒体资源";

  const task = {
    id: taskId,
    dedupeKey,
    item: { ...item },
    mode,
    modeLabel,
    sourcePageUrl: state.result?.page_url || els.urlInput.value.trim() || "",
    cookieSnapshot: currentCookie(),
    status: "queued",
    saved: false,
    cancelled: false,
    readyFile: null,
    el: card,
    badgeEl,
    bodyEl,
    runner,
  };

  // Mark explicit user cancellation in capture phase before inner cancel listeners abort fetches.
  bodyEl.addEventListener(
    "click",
    (e) => {
      if (e.target.closest(".js-job-cancel")) {
        task.cancelled = true;
      }
    },
    true
  );

  renderBgQueuedBody(task);
  card.querySelector(".bg-task-remove").addEventListener("click", () => removeBgTask(taskId));

  state.bgTasks.set(taskId, task);
  state.bgQueue.push(taskId);
  els.bgTasksList.append(card);
  state.bgCollapsed = false;
  syncBgTasksHeader();

  if (state.bgActiveTaskId) {
    showToast("已加入后台排队，前一个完成后自动开始（现在可继续嗅探新链接）", 3500);
  } else {
    showToast("已转入后台下载，现在可以贴新链接继续嗅探", 3200);
  }

  void pumpBgQueue();
  return { task, queued: true };
}

async function pumpBgQueue() {
  if (state.bgActiveTaskId) return;
  while (state.bgQueue.length > 0) {
    const nextId = state.bgQueue.shift();
    const task = state.bgTasks.get(nextId);
    if (!task || task.cancelled) continue;

    state.bgActiveTaskId = nextId;
    task.status = "running";
    task.badgeEl.textContent = `${task.modeLabel} · 进行中`;
    syncBgTasksHeader();

    try {
      await task.runner(task);
      if (task.cancelled || !state.bgTasks.has(nextId)) {
        // Already removed by user.
      } else {
        task.status = "done";
        task.el.classList.add("done");
        task.badgeEl.classList.remove("badge-accent", "badge-warn");
        task.badgeEl.classList.add("badge-direct");
        task.badgeEl.textContent = task.saved
          ? `${task.modeLabel} · 已保存 ✓`
          : `${task.modeLabel} · 已就绪`;
      }
    } catch (err) {
      // Only delete the card on EXPLICIT user cancellation; unexpected browser/network AbortError
      // (e.g. iOS suspending a tab when switching apps) must keep the card with one-click retry!
      if (task.cancelled || !state.bgTasks.has(nextId)) {
        if (state.bgTasks.has(nextId)) {
          removeBgTask(nextId);
          showToast("已取消后台下载");
        }
      } else {
        task.status = "error";
        task.el.classList.add("error");
        task.badgeEl.textContent = `${task.modeLabel} · 失败`;
        task.badgeEl.classList.remove("badge-accent", "badge-direct");
        task.badgeEl.classList.add("badge-warn");
        task.bodyEl.classList.remove("hidden");
        task.bodyEl.innerHTML = `
          <div class="bg-task-err-row">
            <div class="bg-task-err"></div>
            <div class="bg-task-err-actions">
              <button class="btn btn-primary btn-xs js-bg-retry" type="button">重试</button>
              ${task.sourcePageUrl ? `<button class="btn btn-glass btn-xs js-bg-resniff" type="button">重嗅原页</button>` : ""}
            </div>
          </div>
        `;
        const errMsg =
          err?.name === "AbortError"
            ? "下载被系统或网络中断，请点击下方「重试」"
            : err?.message || "后台下载失败";
        task.bodyEl.querySelector(".bg-task-err").textContent = errMsg;
        task.bodyEl.querySelector(".js-bg-retry").addEventListener("click", () => restartBgTask(nextId));
        const resniffBtn = task.bodyEl.querySelector(".js-bg-resniff");
        if (resniffBtn && task.sourcePageUrl) {
          resniffBtn.addEventListener("click", () => {
            els.urlInput.value = task.sourcePageUrl;
            syncClearButton();
            runSniff(task.sourcePageUrl);
          });
        }
        showToast(errMsg, 3800);
      }
    } finally {
      state.bgActiveTaskId = null;
      syncBgTasksHeader();
    }
  }
}

async function runMp3ExtractInTask(task) {
  const item = task.item;
  const progressBox = task.bodyEl;
  const force = Boolean(task.forceFresh);
  task.forceFresh = false;
  const job = await runMediaJob(item, "extract_mp3", progressBox, { force });
  const dlUrl = `${job.download_url}?download=1`;
  const externalUrl = await buildExternalDownloadUrl(dlUrl);
  if (isIOSDevice()) {
    const mp3File = await fetchFileWithProgressBox(dlUrl, job.filename, job.mime || "audio/mpeg", progressBox);
    task.readyFile = mp3File;
    renderDownloadGuideBox(progressBox, {
      filename: job.filename,
      sizeBytes: mp3File.size,
      externalUrl,
      isVideo: false,
      readyFile: mp3File,
      onSaved: () => markBgTaskSaved(task),
      onRedownload: () => restartBgTask(task.id),
      onRelease: () => releaseBgTaskMemory(task),
    });
    showToast(`后台 MP3 已就绪：${job.filename}，点上方绿色按钮保存`, 4000);
  } else {
    triggerNativeDownload(dlUrl, job.filename);
    renderDownloadGuideBox(progressBox, {
      filename: job.filename,
      sizeBytes: job.size,
      externalUrl,
      isVideo: false,
      onRedownload: () => restartBgTask(task.id),
    });
    showToast(`MP3 提取完成 (${formatBytes(job.size)})，已开始下载到「文件」`);
  }
}

async function handleExtractMp3(item, btn, progressBox) {
  const origHtml = btn.innerHTML;
  const res = enqueueBgDownloadTask({
    item,
    mode: "mp3",
    modeLabel: "提 MP3",
    runner: runMp3ExtractInTask,
  });
  if (res.queued) flashBtnQueued(btn, origHtml);
}

function formatSpeed(bytesPerSec) {
  if (!bytesPerSec || bytesPerSec <= 0) return "";
  if (bytesPerSec >= 1024 * 1024) return `${(bytesPerSec / (1024 * 1024)).toFixed(1)} MB/s`;
  if (bytesPerSec >= 1024) return `${Math.round(bytesPerSec / 1024)} KB/s`;
  return `${Math.round(bytesPerSec)} B/s`;
}

function formatEta(remainingBytes, bytesPerSec) {
  if (!remainingBytes || remainingBytes <= 0 || !bytesPerSec || bytesPerSec < 1024) return "";
  const sec = Math.max(1, Math.round(remainingBytes / bytesPerSec));
  if (sec >= 3600) return "";
  if (sec < 60) return `剩余约 ${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return s > 0 ? `剩余约 ${m}分${s}秒` : `剩余约 ${m}分钟`;
}

function createSpeedMeter() {
  const start = performance.now();
  const samples = [{ t: start, b: 0 }];
  return {
    update(loaded) {
      const now = performance.now();
      samples.push({ t: now, b: loaded });
      const cutoff = now - 2500;
      while (samples.length > 2 && samples[1].t < cutoff) {
        samples.shift();
      }
      const oldest = samples[0];
      const dt = (now - oldest.t) / 1000;
      return dt >= 0.15 ? Math.max(0, (loaded - oldest.b) / dt) : 0;
    },
    average(loaded) {
      const dt = (performance.now() - start) / 1000;
      return dt >= 0.05 ? Math.max(0, loaded / dt) : 0;
    },
  };
}

function parseTotalFromContentRange(headerVal) {
  if (!headerVal) return 0;
  const m = headerVal.match(/bytes\s+\d+-\d+\/(\d+)/i);
  return m ? Number(m[1]) : 0;
}

async function readSingleStreamToFile(
  res,
  { filename, fallbackMime, maxBytes, onProgress, paintProgress, controller, speedMeter }
) {
  const total = Number(res.headers.get("content-length") || 0);
  if (maxBytes > 0 && total > maxBytes) {
    controller.abort();
    const err = new Error("TOO_LARGE_FOR_RAM");
    err.actualSize = total;
    throw err;
  }

  const contentType = res.headers.get("content-type")?.split(";")[0].trim() || fallbackMime;
  if (!res.body) {
    const blob = await res.blob();
    paintProgress(blob.size, blob.size || total, speedMeter.average(blob.size), true);
    return new File([blob], filename, { type: contentType });
  }

  const reader = res.body.getReader();
  const chunks = [];
  let loaded = 0;
  let lastPaint = 0;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    loaded += value.byteLength;
    if (maxBytes > 0 && loaded > maxBytes) {
      controller.abort();
      const err = new Error("TOO_LARGE_FOR_RAM");
      err.actualSize = loaded;
      throw err;
    }
    const now = performance.now();
    if (now - lastPaint >= 120) {
      lastPaint = now;
      const spd = speedMeter.update(loaded);
      if (total > 0 && onProgress) {
        onProgress(Math.min(99, Math.round((loaded / total) * 100)));
      }
      paintProgress(loaded, total, spd, false);
    }
  }

  paintProgress(loaded, total || loaded, speedMeter.average(loaded), true);
  // Construct File directly from chunks and clear array immediately to avoid extra Blob memory copy.
  const file = new File(chunks, filename, { type: contentType });
  chunks.length = 0;
  return file;
}

async function downloadFileWithConcurrency(
  url,
  {
    filename,
    fallbackMime,
    onProgress = null,
    progressBox = null,
    labelPrefix = "下载中",
    maxBytes = 0,
    knownSize = 0,
  }
) {
  const controller = new AbortController();
  let msgEl = null;
  let fillEl = null;

  if (progressBox) {
    progressBox.classList.remove("hidden");
    progressBox.innerHTML = `
      <div class="job-progress-head">
        <span class="js-job-msg">正在连接下载...</span>
        <button class="btn btn-danger-soft btn-xs js-job-cancel" type="button">取消</button>
      </div>
      <div class="job-progress-track">
        <div class="job-progress-fill indeterminate js-job-fill"></div>
      </div>
    `;
    msgEl = progressBox.querySelector(".js-job-msg");
    fillEl = progressBox.querySelector(".js-job-fill");
    progressBox.querySelector(".js-job-cancel").addEventListener("click", () => controller.abort());
  }

  const speedMeter = createSpeedMeter();
  let lastPaint = 0;

  const paintProgress = (loaded, total, bytesPerSec, done = false, threads = 1) => {
    if (!msgEl || !fillEl) return;
    const speedText = formatSpeed(bytesPerSec);
    const speedSuffix = speedText ? ` · ${speedText}` : "";
    if (done) {
      fillEl.classList.remove("indeterminate");
      fillEl.style.width = "100%";
      msgEl.textContent = `${labelPrefix}完成 (${formatBytes(loaded)})${speedSuffix}`;
      return;
    }
    const modeTag = threads > 1 ? ` · ${threads}线程` : "";
    if (total > 0) {
      const pct = Math.min(99, Math.round((loaded / total) * 100));
      const etaText = formatEta(total - loaded, bytesPerSec);
      const etaSuffix = etaText ? ` · ${etaText}` : "";
      fillEl.classList.remove("indeterminate");
      fillEl.style.width = `${pct}%`;
      msgEl.textContent = `${labelPrefix} ${pct}% · ${formatBytes(loaded)} / ${formatBytes(total)}${speedSuffix}${etaSuffix}${modeTag}`;
    } else {
      msgEl.textContent = `${labelPrefix} · 已接收 ${formatBytes(loaded)}${speedSuffix}`;
    }
  };

  const checkResStatus = async (res) => {
    if (res.status === 401) {
      showAuthLock();
      throw new Error("需要重新验证口令");
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `下载失败 (${res.status})`);
    }
  };

  const runSingleStream = async (existingRes = null) => {
    const res =
      existingRes || (await fetch(url, { credentials: "same-origin", signal: controller.signal }));
    if (!existingRes) await checkResStatus(res);
    return readSingleStreamToFile(res, {
      filename,
      fallbackMime,
      maxBytes,
      onProgress,
      paintProgress,
      controller,
      speedMeter,
    });
  };

  if (knownSize > 0 && knownSize < RANGE_MIN_PARALLEL_BYTES) {
    return runSingleStream();
  }

  const probeRes = await fetch(url, {
    credentials: "same-origin",
    headers: { Range: "bytes=0-0" },
    signal: controller.signal,
  });
  await checkResStatus(probeRes);

  if (probeRes.status !== 206) {
    return runSingleStream(probeRes);
  }

  const total = parseTotalFromContentRange(probeRes.headers.get("content-range"));
  const contentType = probeRes.headers.get("content-type")?.split(";")[0].trim() || fallbackMime;
  await probeRes.arrayBuffer().catch(() => {});

  if (maxBytes > 0 && total > maxBytes) {
    const err = new Error("TOO_LARGE_FOR_RAM");
    err.actualSize = total;
    throw err;
  }

  if (!total || total < RANGE_MIN_PARALLEL_BYTES) {
    return runSingleStream();
  }

  // 6-way concurrent 6 MB Range chunks: beats single-stream throttling while cutting round-trips by 3x.
  const chunkSpecs = [];
  for (let start = 0; start < total; start += RANGE_CHUNK_BYTES) {
    const end = Math.min(total - 1, start + RANGE_CHUNK_BYTES - 1);
    chunkSpecs.push({ start, end });
  }

  const parts = new Array(chunkSpecs.length);
  const workerCount = Math.min(RANGE_CONCURRENCY, chunkSpecs.length);
  const parallelCtrl = new AbortController();
  const onParentAbort = () => parallelCtrl.abort();
  controller.signal.addEventListener("abort", onParentAbort, { once: true });

  let nextIdx = 0;
  let loaded = 0;
  let fallbackSingle = false;

  const paintParallel = () => {
    const now = performance.now();
    if (now - lastPaint < 120) return;
    lastPaint = now;
    const spd = speedMeter.update(loaded);
    const pct = Math.min(99, Math.round((loaded / total) * 100));
    if (onProgress) onProgress(pct);
    paintProgress(loaded, total, spd, false, workerCount);
  };

  const fetchOneChunk = async (idx) => {
    const { start, end } = chunkSpecs[idx];
    const expectedLen = end - start + 1;
    for (let attempt = 0; attempt <= RANGE_CHUNK_RETRIES; attempt++) {
      let chunkLoaded = 0;
      try {
        const res = await fetch(url, {
          credentials: "same-origin",
          headers: { Range: `bytes=${start}-${end}` },
          signal: parallelCtrl.signal,
        });
        if (res.status === 401) {
          showAuthLock();
          throw new Error("需要重新验证口令");
        }
        if (res.status === 200) {
          fallbackSingle = true;
          parallelCtrl.abort();
          return;
        }
        if (res.status !== 206) {
          const err = await res.json().catch(() => ({}));
          throw new Error(err.detail || `分片下载失败 (${res.status})`);
        }
        if (!res.body) {
          const buf = new Uint8Array(await res.arrayBuffer());
          chunkLoaded = buf.byteLength;
          loaded += chunkLoaded;
          parts[idx] = buf;
          paintParallel();
          return;
        }
        const reader = res.body.getReader();
        const subChunks = [];
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          subChunks.push(value);
          chunkLoaded += value.byteLength;
          loaded += value.byteLength;
          paintParallel();
        }
        if (chunkLoaded !== expectedLen) {
          throw new Error(`分片长度不匹配 (${chunkLoaded}/${expectedLen})`);
        }
        if (subChunks.length === 1) {
          parts[idx] = subChunks[0];
        } else {
          const merged = new Uint8Array(chunkLoaded);
          let offset = 0;
          for (const sc of subChunks) {
            merged.set(sc, offset);
            offset += sc.byteLength;
          }
          parts[idx] = merged;
        }
        return;
      } catch (err) {
        loaded = Math.max(0, loaded - chunkLoaded);
        if (controller.signal.aborted || parallelCtrl.signal.aborted || attempt >= RANGE_CHUNK_RETRIES) {
          throw err;
        }
        await new Promise((r) => setTimeout(r, 300 * (attempt + 1)));
      }
    }
  };

  try {
    const workers = Array.from({ length: workerCount }, async () => {
      while (true) {
        if (parallelCtrl.signal.aborted) return;
        const idx = nextIdx++;
        if (idx >= chunkSpecs.length) return;
        await fetchOneChunk(idx);
      }
    });
    await Promise.all(workers);
  } catch (err) {
    parallelCtrl.abort();
    if (fallbackSingle && !controller.signal.aborted) {
      parts.length = 0;
      return runSingleStream();
    }
    throw err;
  } finally {
    controller.signal.removeEventListener("abort", onParentAbort);
  }

  if (fallbackSingle) {
    parts.length = 0;
    return runSingleStream();
  }

  paintProgress(loaded, total, speedMeter.average(loaded), true, workerCount);
  const file = new File(parts, filename, { type: contentType });
  parts.length = 0;
  return file;
}

async function fetchUrlAsFile(url, filename, fallbackMime, onProgress, progressBox = null, knownSize = 0) {
  return downloadFileWithConcurrency(url, {
    filename,
    fallbackMime,
    onProgress,
    progressBox,
    labelPrefix: "拉取到相册",
    maxBytes: 0,
    knownSize,
  });
}

async function fetchCorsBytes(
  url,
  signal,
  retries = 2,
  { stallTimeoutMs = CLIENT_SEG_STALL_TIMEOUT_MS, onDelta = null } = {}
) {
  for (let attempt = 0; attempt <= retries; attempt++) {
    const attemptCtrl = new AbortController();
    let timedOut = false;
    let timerId = null;
    let attemptBytes = 0;

    const resetStallTimer = () => {
      if (timerId !== null) clearTimeout(timerId);
      if (stallTimeoutMs > 0) {
        timerId = setTimeout(() => {
          timedOut = true;
          attemptCtrl.abort();
        }, stallTimeoutMs);
      }
    };
    const onParentAbort = () => attemptCtrl.abort();
    if (signal) {
      if (signal.aborted) {
        const ab = new Error("Aborted");
        ab.name = "AbortError";
        throw ab;
      }
      signal.addEventListener("abort", onParentAbort, { once: true });
    }

    try {
      resetStallTimer();
      const res = await fetch(url, {
        mode: "cors",
        credentials: "omit",
        signal: attemptCtrl.signal,
      });
      if (!res.ok) {
        if ((res.status === 429 || res.status >= 500) && attempt < retries) {
          throw new Error(`HTTP ${res.status}`);
        }
        throw new UnsupportedClientRemuxError(`CORS_HTTP_${res.status}`);
      }

      if (!onDelta || !res.body) {
        const buf = new Uint8Array(await res.arrayBuffer());
        if (onDelta && buf.byteLength) onDelta(buf.byteLength);
        return buf;
      }

      const reader = res.body.getReader();
      const subChunks = [];
      while (true) {
        resetStallTimer();
        const { done, value } = await reader.read();
        if (done) break;
        subChunks.push(value);
        attemptBytes += value.byteLength;
        onDelta(value.byteLength);
      }
      if (subChunks.length === 1) return subChunks[0];
      const merged = new Uint8Array(attemptBytes);
      let off = 0;
      for (const sc of subChunks) {
        merged.set(sc, off);
        off += sc.byteLength;
      }
      return merged;
    } catch (err) {
      if (onDelta && attemptBytes > 0) {
        onDelta(-attemptBytes);
      }
      if (signal && signal.aborted) {
        const ab = new Error("Aborted");
        ab.name = "AbortError";
        throw ab;
      }
      if (err instanceof UnsupportedClientRemuxError) {
        throw err;
      }
      if (attempt >= retries) {
        throw new UnsupportedClientRemuxError(
          timedOut ? "CORS_STALL_TIMEOUT" : `CORS_FETCH_FAILED: ${err.message || err}`
        );
      }
      await new Promise((r) => setTimeout(r, 300 * (attempt + 1)));
    } finally {
      if (timerId !== null) clearTimeout(timerId);
      if (signal) signal.removeEventListener("abort", onParentAbort);
    }
  }
  throw new UnsupportedClientRemuxError("CORS_FETCH_EXHAUSTED");
}

/**
 * Direct-from-CDN HLS downloader + WebCrypto AES-128 decrypter + pure-JS standard (+faststart) MP4 remuxer.
 * Completely bypasses the Railway server (0 server egress!) whenever the origin CDN allows CORS.
 * Throws UnsupportedClientRemuxError for non-CORS / non-H.264 / non-AAC streams so caller seamlessly falls back.
 */
async function downloadHlsDirectInBrowser(
  item,
  { progressBox = null, onProgress = null, maxBytes = 0 } = {}
) {
  const controller = new AbortController();
  let msgEl = null;
  let fillEl = null;

  if (progressBox) {
    progressBox.classList.remove("hidden");
    progressBox.innerHTML = `
      <div class="job-progress-head">
        <span class="js-job-msg">尝试手机直连源站 CDN（0云端流量）...</span>
        <button class="btn btn-danger-soft btn-xs js-job-cancel" type="button">取消</button>
      </div>
      <div class="job-progress-track">
        <div class="job-progress-fill indeterminate js-job-fill"></div>
      </div>
    `;
    msgEl = progressBox.querySelector(".js-job-msg");
    fillEl = progressBox.querySelector(".js-job-fill");
    progressBox.querySelector(".js-job-cancel").addEventListener("click", () => controller.abort());
  }

  // 1. Probe & parse playlist directly from origin CDN via CORS.
  const firstBytes = await fetchCorsBytes(item.url, controller.signal, 0);
  let mediaUrl = item.url;
  let m3u8Text = new TextDecoder("utf-8").decode(firstBytes);
  const { variantUrl, hasSeparateAudio } = pickMasterVariantUrl(m3u8Text, mediaUrl);
  if (hasSeparateAudio) {
    throw new UnsupportedClientRemuxError("SEPARATE_AUDIO_UNSUPPORTED");
  }
  if (variantUrl) {
    mediaUrl = variantUrl;
    const varBytes = await fetchCorsBytes(variantUrl, controller.signal, 1);
    m3u8Text = new TextDecoder("utf-8").decode(varBytes);
  }

  const segments = parseMediaPlaylistClient(m3u8Text, mediaUrl);

  // 2. Pre-fetch & import deduplicated AES-128 keys via hardware WebCrypto.
  const keyMap = new Map();
  const uniqueKeyUrls = [...new Set(segments.map((s) => s.keyUrl).filter(Boolean))];
  for (const kUrl of uniqueKeyUrls) {
    const rawKey = await fetchCorsBytes(kUrl, controller.signal, 1);
    if (rawKey.byteLength !== 16) {
      throw new UnsupportedClientRemuxError("INVALID_AES_KEY_LEN");
    }
    keyMap.set(kUrl, await importAes128Key(rawKey));
  }

  // 3. 12-way concurrent sliding-window pull directly from CDN + incremental demux into 8 MB Blobs.
  const remuxer = new TsToMp4Remuxer({ useBlobChunks: true });
  const total = segments.length;
  const speedMeter = createSpeedMeter();
  let nextFetchIdx = 0;
  let nextCommitIdx = 0;
  let doneCount = 0;
  let loadedBytes = 0;
  let lastPaint = 0;
  const readyBufs = new Map();
  let commitRunning = false;
  let fatalErr = null;
  let windowWaiters = [];

  const wakeWindowWaiters = () => {
    const list = windowWaiters;
    windowWaiters = [];
    for (const fn of list) fn();
  };
  controller.signal.addEventListener("abort", wakeWindowWaiters, { once: true });

  const paintStatus = (finalDone = false) => {
    const spd = finalDone ? speedMeter.average(loadedBytes) : speedMeter.update(loadedBytes);
    const spdStr = formatSpeed(spd);
    const spdSuffix = spdStr ? ` · ${spdStr}` : "";
    if (finalDone) {
      if (msgEl && fillEl) {
        fillEl.classList.remove("indeterminate");
        fillEl.style.width = "100%";
        msgEl.textContent = `直连封装完成 (${formatBytes(loadedBytes)})${spdSuffix} · 0云端流量`;
      }
      return;
    }
    const pct = Math.min(98, Math.max(1, Math.round((doneCount / total) * 98)));
    if (onProgress) onProgress(pct);
    if (msgEl && fillEl) {
      let etaSuffix = "";
      if (doneCount >= 2 && doneCount < total && spd >= 1024) {
        const estRemainingBytes = (loadedBytes / doneCount) * (total - doneCount);
        const etaText = formatEta(estRemainingBytes, spd);
        if (etaText) etaSuffix = ` · ${etaText}`;
      }
      fillEl.classList.remove("indeterminate");
      fillEl.style.width = `${pct}%`;
      msgEl.textContent = `直连拉片 ${pct}% (${doneCount}/${total}) · ${formatBytes(loadedBytes)}${spdSuffix}${etaSuffix} · 0云端流量`;
    }
  };

  const drainReadyInOrder = async () => {
    if (commitRunning) return;
    commitRunning = true;
    try {
      while (!fatalErr && readyBufs.has(nextCommitIdx)) {
        const idx = nextCommitIdx;
        let segBytes = readyBufs.get(idx);
        readyBufs.delete(idx);
        const seg = segments[idx];
        if (seg.keyUrl) {
          segBytes = await decryptAes128Cbc(segBytes, keyMap.get(seg.keyUrl), seg.iv);
        }
        remuxer.pushSegment(segBytes);
        segBytes = null;
        nextCommitIdx++;
        wakeWindowWaiters();
      }
    } catch (err) {
      fatalErr = err;
      controller.abort();
      wakeWindowWaiters();
    } finally {
      commitRunning = false;
    }
  };

  const workerCount = Math.min(CLIENT_HLS_CONCURRENCY, total);
  const workers = Array.from({ length: workerCount }, async () => {
    while (true) {
      if (fatalErr || controller.signal.aborted) return;
      while (
        !fatalErr &&
        !controller.signal.aborted &&
        nextFetchIdx - nextCommitIdx >= CLIENT_HLS_WINDOW
      ) {
        await new Promise((r) => windowWaiters.push(r));
      }
      if (fatalErr || controller.signal.aborted) return;
      const idx = nextFetchIdx++;
      if (idx >= total) return;

      let bytes;
      try {
        bytes = await fetchCorsBytes(segments[idx].url, controller.signal, 2, {
          stallTimeoutMs: CLIENT_SEG_STALL_TIMEOUT_MS,
          onDelta: (delta) => {
            loadedBytes = Math.max(0, loadedBytes + delta);
            const now = performance.now();
            if (now - lastPaint >= 150) {
              lastPaint = now;
              paintStatus(false);
            }
          },
        });
      } catch (err) {
        if (!fatalErr) fatalErr = err;
        controller.abort();
        wakeWindowWaiters();
        throw err;
      }
      doneCount++;

      // Early size guard after 3 segments (~4 MB) so >150 MB videos don't waste 150 MB before bailing out.
      if (maxBytes > 0) {
        let tooLargeEst = 0;
        if (loadedBytes > maxBytes) {
          tooLargeEst = Math.round((loadedBytes / doneCount) * total);
        } else if (doneCount === 3 && total >= 6) {
          const projected = Math.round((loadedBytes / 3) * total);
          if (projected > maxBytes * 1.1) {
            tooLargeEst = projected;
          }
        }
        if (tooLargeEst > 0) {
          const err = new Error("TOO_LARGE_FOR_RAM");
          err.actualSize = tooLargeEst;
          if (!fatalErr) fatalErr = err;
          controller.abort();
          wakeWindowWaiters();
          throw err;
        }
      }

      readyBufs.set(idx, bytes);
      const now = performance.now();
      if (doneCount === total || now - lastPaint >= 150) {
        lastPaint = now;
        paintStatus(false);
      }
      // Decouple demux from worker loop so worker immediately starts the next CDN fetch.
      void drainReadyInOrder();
    }
  });

  try {
    await Promise.all(workers);
    // Wait for any in-flight demux pass to finish and drain remaining ordered segments.
    while (commitRunning) {
      await new Promise((r) => setTimeout(r, 15));
    }
    await drainReadyInOrder();
  } catch (err) {
    readyBufs.clear();
    if (fatalErr) throw fatalErr;
    throw err;
  }

  if (fatalErr) {
    readyBufs.clear();
    throw fatalErr;
  }
  if (controller.signal.aborted) {
    readyBufs.clear();
    const err = new Error("Aborted");
    err.name = "AbortError";
    throw err;
  }

  if (msgEl) {
    msgEl.textContent = "直连拉片完成，正在本地封装标准 MP4...";
  }
  const parts = remuxer.buildMp4Parts();
  const baseStem = (item.filename || "video").replace(/\.[^.]+$/, "");
  const outName = `${baseStem}.mp4`;
  const file = new File(parts, outName, { type: "video/mp4" });
  parts.length = 0;
  paintStatus(true);
  return file;
}

let shareInFlight = false;

async function shareFilesToPhotos(files) {
  if (!navigator.canShare || !navigator.canShare({ files })) {
    throw new Error("UNSUPPORTED_SHARE");
  }
  if (shareInFlight) {
    const err = new Error("SHARE_BUSY");
    err.name = "ShareBusyError";
    throw err;
  }
  // Wrap each File freshly per invocation to avoid iOS WebKit silently failing on repeated shares of the same File instance.
  const freshFiles = files.map(
    (f) => new File([f], f.name, { type: f.type, lastModified: f.lastModified || Date.now() })
  );
  shareInFlight = true;
  try {
    await navigator.share({ files: freshFiles });
  } finally {
    shareInFlight = false;
  }
}

async function runPhotosDownloadInTask(task) {
  const item = task.item;
  const progressBox = task.bodyEl;
  let mediaUrl = `/api/media/${item.id}`;
  let filename = item.filename;
  let mime = item.kind === "video" ? "video/mp4" : item.mime;
  let file = null;

  if (item.size && item.size > INLINE_FILE_PROGRESS_LIMIT_BYTES) {
    showToast("视频较大，正在后台强行拉取存入相册（若超 iOS 内存可改用 Safari 下载）", 4500);
  }

  // Zero-server-traffic fast-path: for CORS-friendly HLS streams, pull directly from origin CDN
  // on the phone and remux to standard (+faststart) MP4 locally in <0.5s!
  if (item.kind === "video" && item.is_hls && !task.cookieSnapshot) {
    try {
      file = await downloadHlsDirectInBrowser(item, {
        progressBox,
        maxBytes: 0,
      });
      filename = file.name;
      mime = "video/mp4";
    } catch (err) {
      if (err.name === "AbortError") throw err;
      file = null;
    }
  }

  if (!file) {
    const force = Boolean(task.forceFresh);
    task.forceFresh = false;
    if (item.kind === "video") {
      const resolved = await resolveVideoMediaUrl(item, progressBox, { force });
      mediaUrl = resolved.url;
      filename = resolved.filename;
      mime = resolved.mime;
    }

    const knownExactSize = item.size_estimated ? 0 : (item.size || 0);
    file = await fetchUrlAsFile(
      mediaUrl,
      filename,
      mime,
      null,
      progressBox,
      knownExactSize
    );
  }

  task.readyFile = file;
  renderDownloadGuideBox(progressBox, {
    filename,
    sizeBytes: file.size,
    externalUrl: `${mediaUrl}?download=1`,
    isVideo: item.kind === "video",
    readyFile: file,
    lazySign: true,
    onSaved: () => markBgTaskSaved(task),
    onRedownload: () => restartBgTask(task.id),
    onRelease: () => releaseBgTaskMemory(task),
  });

  try {
    await shareFilesToPhotos([file]);
    markBgTaskSaved(task);
    showToast("请在系统面板点击「存储视频 / 存储图像」");
  } catch (err) {
    if (err.name === "AbortError") return;
    if (err.name === "NotAllowedError" || err.name === "ShareBusyError") {
      showToast(`后台已就绪：${filename}，轻点上方绿色按钮即可存相册`, 4500);
      return;
    }
    if (err.message === "UNSUPPORTED_SHARE") {
      const blobUrl = URL.createObjectURL(file);
      triggerNativeDownload(blobUrl, filename);
      setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
      markBgTaskSaved(task);
      showToast("当前环境不支持直接存相册，已直接保存本地标准 MP4 到「下载」", 3500);
      return;
    }
    throw err;
  }
}

async function handleSaveToPhotos(item, btn, progressBox = null) {
  const isIconBtn = btn.classList.contains("img-quick-save");

  // Non-image resources with a progress slot run in the persistent global background download bar
  // so the user can immediately sniff new links without losing progress or ready files.
  if (item.kind !== "image" && progressBox) {
    const origHtml = btn.innerHTML;
    const res = enqueueBgDownloadTask({
      item,
      mode: "photos",
      modeLabel: "存相册",
      runner: runPhotosDownloadInTask,
    });
    if (res.queued) flashBtnQueued(btn, origHtml);
    return;
  }

  const cachedFile = state.readyShareFiles.get(item.id);
  if (cachedFile) {
    try {
      await shareFilesToPhotos([cachedFile]);
      state.readyShareFiles.delete(item.id);
      btn.classList.remove("btn-success", "ready");
      if (!isIconBtn) btn.textContent = "存到相册";
      showToast("已调起系统分享，选择「存储视频/存储图像」即可");
      return;
    } catch (err) {
      if (err.name === "AbortError") return;
      showToast("当前浏览器不支持直接分享存相册，请改用 Safari 下载", 3500);
      return;
    }
  }

  const origHtml = btn.innerHTML;
  btn.disabled = true;
  try {
    const mediaUrl = `/api/media/${item.id}`;
    const filename = item.filename;
    const mime = item.mime;

    if (!isIconBtn) btn.textContent = "拉取中...";
    const knownExactSize = item.size_estimated ? 0 : (item.size || 0);
    const file = await fetchUrlAsFile(
      mediaUrl,
      filename,
      mime,
      (pct) => {
        if (!isIconBtn) btn.textContent = `拉取 ${pct}%`;
      },
      progressBox,
      knownExactSize
    );

    try {
      await shareFilesToPhotos([file]);
      showToast("请在系统面板点击「存储视频 / 存储图像」");
      btn.innerHTML = origHtml;
    } catch (err) {
      if (err.name === "AbortError") {
        btn.innerHTML = origHtml;
        return;
      }
      if (err.name === "NotAllowedError") {
        state.readyShareFiles.set(item.id, file);
        btn.classList.add("btn-success", "ready");
        if (!isIconBtn) btn.textContent = "已就绪 · 点此存相册";
        showToast("文件已就绪，再轻点一次绿色按钮即可存入相册", 4000);
        return;
      }
      if (err.message === "UNSUPPORTED_SHARE") {
        openImageModal(item);
        showToast("请长按大图选择「存储到照片」", 3500);
        btn.innerHTML = origHtml;
        return;
      }
      throw err;
    }
  } catch (err) {
    if (err.name === "AbortError") {
      if (progressBox) progressBox.classList.add("hidden");
      showToast("已取消拉取");
    } else {
      showToast(err.message || "保存失败", 4000);
    }
    btn.innerHTML = origHtml;
  } finally {
    btn.disabled = false;
  }
}

function isIOSDevice() {
  return (
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)
  );
}

function isIOSStandalonePWA() {
  return (
    isIOSDevice() &&
    (window.navigator.standalone === true ||
      window.matchMedia?.("(display-mode: standalone)")?.matches === true)
  );
}

function toSafariExternalHref(rawUrl) {
  const absUrl = new URL(rawUrl, location.origin).href;
  if (isIOSStandalonePWA() && /^https?:\/\//i.test(absUrl)) {
    return absUrl.replace(/^https?:/i, (m) => `x-safari-${m.toLowerCase()}`);
  }
  return absUrl;
}

function wireDirectSafariButtons(linkEl, copyBtn, { rawProxyUrl, directOk, directUrl }) {
  let resolvedAbsUrl = directOk
    ? directUrl
    : new URL(rawProxyUrl, location.origin).href;
  linkEl.href = toSafariExternalHref(resolvedAbsUrl);

  if (!directOk) {
    buildExternalDownloadUrl(rawProxyUrl).then((signedUrl) => {
      resolvedAbsUrl = new URL(signedUrl, location.origin).href;
      linkEl.href = toSafariExternalHref(resolvedAbsUrl);
    });
  }

  copyBtn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(resolvedAbsUrl);
      showToast("已复制直链！去 Safari 地址栏粘贴打开即可看到 ↓ 进度条下载", 4000);
    } catch {
      window.prompt("请全选复制下方链接到 Safari 地址栏打开：", resolvedAbsUrl);
    }
  });
}

function extractResourceId(apiUrl) {
  const mMedia = apiUrl.match(/\/api\/media\/([^/?#]+)/);
  if (mMedia) return decodeURIComponent(mMedia[1]);
  const mJob = apiUrl.match(/\/api\/jobs\/([^/?#]+)\/file/);
  if (mJob) return decodeURIComponent(mJob[1]);
  return "";
}

async function buildExternalDownloadUrl(rawDownloadUrl) {
  const resourceId = extractResourceId(rawDownloadUrl);
  if (!resourceId) return rawDownloadUrl;
  try {
    const data = await apiJson(`/api/download-token?resource_id=${encodeURIComponent(resourceId)}`);
    if (data?.token) {
      const sep = rawDownloadUrl.includes("?") ? "&" : "?";
      return `${rawDownloadUrl}${sep}dl_token=${encodeURIComponent(data.token)}`;
    }
  } catch {
    // Fall back to base URL if token fetch fails.
  }
  return rawDownloadUrl;
}

function renderDownloadGuideBox(
  box,
  {
    filename,
    sizeBytes,
    externalUrl,
    isVideo,
    readyFile = null,
    lazySign = false,
    onSaved = null,
    onRedownload = null,
    onRelease = null,
  }
) {
  if (!box) return;
  box.classList.remove("hidden");
  const sizeText = sizeBytes ? ` (${formatBytes(sizeBytes)})` : "";
  const locationHint = isIOSDevice()
    ? `保存位置：iPhone「文件」App →「浏览」→「下载项」${isVideo ? "（打开视频后点左下角分享 →「存储视频」即可存入相册）" : ""}`
    : "文件已交由浏览器下载，可在浏览器「下载记录 / 下载文件夹」查看";

  box.innerHTML = `
    <div class="dl-guide-title"></div>
    <p class="dl-guide-hint"></p>
    <div class="dl-guide-actions"></div>
  `;
  box.querySelector(".dl-guide-title").textContent = readyFile
    ? `下载完成：${filename}${sizeText}`
    : `准备就绪：${filename}${sizeText}`;
  box.querySelector(".dl-guide-hint").textContent = readyFile
    ? "点击下方按钮可选择「存储到“文件”」（自选文件夹）或「存储视频 / 图像」进相册。"
    : `${isVideo && sizeBytes > INLINE_FILE_PROGRESS_LIMIT_BYTES ? "视频较大（>150MB），为防 iOS 浏览器内存溢出，请点下方按钮用 Safari 原生下载（可见 ↓ 进度圈）。" : ""}${locationHint}`;

  const actions = box.querySelector(".dl-guide-actions");
  if (readyFile) {
    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "btn btn-success btn-sm";
    saveBtn.textContent = isVideo ? "保存到「文件」/ 相册" : "保存到「文件」";
    saveBtn.addEventListener("click", async () => {
      const origText = saveBtn.textContent;
      saveBtn.disabled = true;
      saveBtn.textContent = "调起中...";
      try {
        await shareFilesToPhotos([readyFile]);
        onSaved?.();
        showToast("已打开系统保存面板，可点「存储到“文件”」或「存储视频」");
      } catch (err) {
        if (err.name === "AbortError") {
          showToast("已取消本次保存面板，可随时再次点击保存或点「重新下载」", 3000);
        } else if (err.name === "ShareBusyError") {
          showToast("系统保存面板正在打开中，请稍候...", 2000);
        } else if (err.message === "UNSUPPORTED_SHARE") {
          const blobUrl = URL.createObjectURL(readyFile);
          triggerNativeDownload(blobUrl, filename || readyFile.name);
          setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
          onSaved?.();
          showToast("当前环境不支持系统分享，已直接保存到浏览器「下载」", 3200);
        } else {
          showToast("系统保存面板暂不可用，请点「在 Safari 打开并下载」或「重新下载」", 3500);
        }
      } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = origText;
      }
    });
    actions.appendChild(saveBtn);

    if (onRelease) {
      const releaseBtn = document.createElement("button");
      releaseBtn.type = "button";
      releaseBtn.className = "btn btn-glass btn-sm";
      releaseBtn.textContent = "释放内存";
      releaseBtn.addEventListener("click", () => onRelease());
      actions.appendChild(releaseBtn);
    }
  }

  if (onRedownload) {
    const redlBtn = document.createElement("button");
    redlBtn.type = "button";
    redlBtn.className = "btn btn-glass btn-sm js-bg-redownload";
    redlBtn.textContent = "重新下载";
    redlBtn.addEventListener("click", () => onRedownload());
    actions.appendChild(redlBtn);
  }

  let absUrl = new URL(externalUrl, location.origin).href;
  const link = document.createElement("a");
  link.href = toSafariExternalHref(absUrl);
  if (!isIOSDevice()) {
    link.target = "_blank";
    link.rel = "noopener";
    link.download = filename || "";
  }
  link.className = readyFile ? "btn btn-glass btn-sm" : "btn btn-primary btn-sm";
  link.textContent = isIOSDevice() ? "在 Safari 打开并下载" : "重新下载文件";
  actions.appendChild(link);

  if (lazySign && !externalUrl.includes("dl_token=")) {
    buildExternalDownloadUrl(externalUrl).then((signed) => {
      absUrl = new URL(signed, location.origin).href;
      link.href = toSafariExternalHref(absUrl);
    });
  }

  if (isIOSDevice()) {
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-glass btn-sm";
    copyBtn.textContent = "复制下载直链";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(absUrl);
        showToast("已复制直链！去 Safari 地址栏粘贴打开即可看到 ↓ 进度条下载", 4000);
      } catch {
        window.prompt("请全选复制下方链接到 Safari 地址栏打开：", absUrl);
      }
    });
    actions.appendChild(copyBtn);
  }
}

async function fetchFileWithProgressBox(url, filename, fallbackMime, progressBox, knownSize = 0) {
  return downloadFileWithConcurrency(url, {
    filename,
    fallbackMime,
    progressBox,
    labelPrefix: "下载中",
    maxBytes: INLINE_FILE_PROGRESS_LIMIT_BYTES,
    knownSize,
  });
}

function triggerNativeDownload(url, filename) {
  const a = document.createElement("a");
  a.href = url;
  a.download = filename || "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function triggerDirectPhoneDownload(url, filename) {
  const a = document.createElement("a");
  a.href = url;
  a.target = "_blank";
  a.rel = "noreferrer noopener";
  if (filename) a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  showToast("已发起手机直连下载（可在 Safari ↓ 下载项 /「文件」App 查看）", 3500);
}

async function runFileDownloadInTask(task) {
  const item = task.item;
  const progressBox = task.bodyEl;
  let dlUrl = `/api/media/${item.id}?download=1`;
  let filename = item.filename;
  let mime = item.mime || "application/octet-stream";
  let sizeBytes = item.size || 0;
  const isVideo = item.kind === "video";

  // Zero-server-traffic fast-path for HLS <= 150MB: pull directly from origin CDN & remux locally!
  if (
    isVideo &&
    item.is_hls &&
    !task.cookieSnapshot &&
    !(sizeBytes > INLINE_FILE_PROGRESS_LIMIT_BYTES)
  ) {
    try {
      const directFile = await downloadHlsDirectInBrowser(item, {
        progressBox,
        maxBytes: INLINE_FILE_PROGRESS_LIMIT_BYTES,
      });
      task.readyFile = directFile;
      if (isIOSDevice() && navigator.canShare && navigator.canShare({ files: [directFile] })) {
        renderDownloadGuideBox(progressBox, {
          filename: directFile.name,
          sizeBytes: directFile.size,
          externalUrl: dlUrl,
          isVideo: true,
          readyFile: directFile,
          lazySign: true,
          onSaved: () => markBgTaskSaved(task),
          onRedownload: () => restartBgTask(task.id),
          onRelease: () => releaseBgTaskMemory(task),
        });
        try {
          await shareFilesToPhotos([directFile]);
          markBgTaskSaved(task);
          showToast("请在系统面板选「存储到“文件”」或「存储视频」", 3500);
        } catch (err) {
          if (err.name === "NotAllowedError" || err.name === "ShareBusyError") {
            showToast(`后台直连已就绪：${directFile.name}，点上方绿色按钮保存`, 4500);
          } else if (err.name !== "AbortError") {
            showToast("请点上方绿色按钮完成保存", 3200);
          }
        }
      } else {
        const blobUrl = URL.createObjectURL(directFile);
        triggerNativeDownload(blobUrl, directFile.name);
        setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
        task.readyFile = null;
        markBgTaskSaved(task);
        renderDownloadGuideBox(progressBox, {
          filename: directFile.name,
          sizeBytes: directFile.size,
          externalUrl: dlUrl,
          isVideo: true,
          lazySign: true,
          onRedownload: () => restartBgTask(task.id),
        });
        showToast(`直连封装完成（0云端流量）：${directFile.name}`, 3500);
      }
      return;
    } catch (err) {
      if (err.name === "AbortError") throw err;
      if (err.message === "TOO_LARGE_FOR_RAM" && err.actualSize) {
        sizeBytes = err.actualSize;
      }
    }
  }

  if (item.kind === "video") {
    const force = Boolean(task.forceFresh);
    task.forceFresh = false;
    const resolved = await resolveVideoMediaUrl(item, progressBox, { force });
    dlUrl = `${resolved.url}?download=1`;
    filename = resolved.filename;
    mime = resolved.mime || "video/mp4";
    sizeBytes = item.size || sizeBytes;
  }

  const externalUrl = await buildExternalDownloadUrl(dlUrl);

  // On iOS, skip redundant JS RAM buffering for server-side "存到文件" and hand off directly to Safari download.
  if (isIOSDevice()) {
    renderDownloadGuideBox(progressBox, {
      filename,
      sizeBytes,
      externalUrl,
      isVideo,
      onRedownload: () => restartBgTask(task.id),
    });
    if (!isIOSStandalonePWA()) {
      triggerNativeDownload(externalUrl, filename);
      showToast(`已拉起 Safari 原生下载 ${filename}（可在 ↓ 下载项查看）`, 4000);
    } else {
      showToast(`后台封装就绪：${filename}，点上方「在 Safari 打开并下载」`, 4500);
    }
    return;
  }

  if (sizeBytes > INLINE_FILE_PROGRESS_LIMIT_BYTES) {
    renderDownloadGuideBox(progressBox, {
      filename,
      sizeBytes,
      externalUrl,
      isVideo,
      onRedownload: () => restartBgTask(task.id),
    });
    triggerNativeDownload(dlUrl, filename);
    showToast(`已开始下载 ${filename}，请在浏览器下载项查看`, 3500);
    return;
  }

  try {
    const knownExactSize = item.size_estimated ? 0 : sizeBytes;
    const file = await fetchFileWithProgressBox(dlUrl, filename, mime, progressBox, knownExactSize);
    const blobUrl = URL.createObjectURL(file);
    triggerNativeDownload(blobUrl, filename);
    setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
    markBgTaskSaved(task);
    renderDownloadGuideBox(progressBox, {
      filename,
      sizeBytes: file.size,
      externalUrl,
      isVideo,
      onRedownload: () => restartBgTask(task.id),
    });
    showToast(`下载完成：${filename}`, 3500);
  } catch (err) {
    if (err.name === "AbortError") throw err;
    if (err.message === "TOO_LARGE_FOR_RAM") {
      renderDownloadGuideBox(progressBox, {
        filename,
        sizeBytes: err.actualSize || sizeBytes,
        externalUrl,
        isVideo,
        onRedownload: () => restartBgTask(task.id),
      });
      triggerNativeDownload(dlUrl, filename);
      return;
    }
    throw err;
  }
}

async function handleSaveToFile(item, btn, progressBox = null) {
  const origHtml = btn.innerHTML;
  const res = enqueueBgDownloadTask({
    item,
    mode: "file",
    modeLabel: "存文件",
    runner: runFileDownloadInTask,
  });
  if (res.queued) flashBtnQueued(btn, origHtml);
}

function renderAudios(audios) {
  els.audiosList.innerHTML = "";
  els.audiosEmpty.classList.toggle("hidden", audios.length > 0);

  for (const audio of audios) {
    const card = document.createElement("article");
    card.className = "media-card";

    const tags = [
      `<span class="badge badge-accent">${audio.label || audio.ext.toUpperCase()}</span>`,
    ];
    if (audio.duration) tags.push(`<span class="badge">${formatDuration(audio.duration)}</span>`);
    if (audio.size) tags.push(`<span class="badge">${formatBytes(audio.size)}</span>`);
    if (audio.direct_ok && !audio.requires_job) tags.push(`<span class="badge badge-direct">可直连 · 0流量</span>`);

    card.innerHTML = `
      <div class="media-card-head">
        <div class="type-tile tile-audio">${SVG.audio}</div>
        <div class="media-info">
          <div class="media-name"></div>
          <p class="media-source-url muted url-truncate"></p>
        </div>
      </div>
      <div class="media-tags">${tags.join("")}</div>
      <div class="job-progress-box hidden"></div>
      ${audio.requires_job ? "" : `<audio class="audio-player" controls preload="metadata" src="/api/media/${audio.id}"></audio>`}
      <div class="pair-actions">
        <button class="btn btn-primary btn-sm js-audio-file" type="button">
          ${audio.requires_job ? "提取并存 MP3" : audio.direct_ok ? "手机直下" : "存到文件"}
        </button>
        <button class="btn btn-glass btn-sm js-audio-share" type="button">系统分享</button>
      </div>
    `;
    card.querySelector(".media-name").textContent = audio.filename;
    card.querySelector(".media-source-url").textContent = audio.url;

    const progressBox = card.querySelector(".job-progress-box");
    const fileBtn = card.querySelector(".js-audio-file");
    const shareBtn = card.querySelector(".js-audio-share");

    fileBtn.addEventListener("click", async () => {
      if (audio.requires_job) {
        await handleExtractMp3(audio, fileBtn, progressBox);
      } else if (audio.direct_ok) {
        triggerDirectPhoneDownload(audio.url, audio.filename);
      } else {
        handleSaveToFile(audio, fileBtn, progressBox);
      }
    });

    shareBtn.addEventListener("click", async () => {
      const orig = shareBtn.textContent;
      shareBtn.disabled = true;
      try {
        let url = `/api/media/${audio.id}`;
        let fname = audio.filename;
        let mime = audio.mime || "audio/mpeg";
        if (audio.requires_job) {
          const job = await runMediaJob(audio, "extract_mp3", progressBox);
          url = job.download_url;
          fname = job.filename;
          mime = job.mime;
        }
        shareBtn.textContent = "拉取中...";
        const file = await fetchUrlAsFile(url, fname, mime);
        await shareFilesToPhotos([file]);
      } catch (err) {
        if (err.name !== "AbortError") {
          showToast(
            err.message === "UNSUPPORTED_SHARE" ? "当前浏览器不支持分享文件，请点「存到文件」" : err.message,
            3200
          );
        }
      } finally {
        shareBtn.disabled = false;
        shareBtn.textContent = orig;
      }
    });

    els.audiosList.appendChild(card);
  }
}

function getFileTileMeta(extLower, isMagnet) {
  if (isMagnet || extLower === "torrent") return { cls: "tile-magnet", content: isMagnet ? SVG.magnet : "BT" };
  if (extLower === "pdf") return { cls: "tile-pdf", content: "PDF" };
  if (["zip", "rar", "7z", "gz", "tgz", "tar", "bz2", "xz"].includes(extLower)) {
    return { cls: "tile-archive", content: extLower.toUpperCase() };
  }
  if (["epub", "txt", "mobi", "azw3", "azw", "fb2", "md"].includes(extLower)) {
    return { cls: "tile-ebook", content: extLower.toUpperCase() };
  }
  return { cls: "tile-file", content: (extLower || "FILE").toUpperCase().slice(0, 4) };
}

function renderFiles(files) {
  els.filesList.innerHTML = "";
  els.filesEmpty.classList.toggle("hidden", files.length > 0);

  for (const file of files) {
    const card = document.createElement("article");
    card.className = "media-card";
    const extLower = (file.ext || "").toLowerCase();
    const isMagnet = extLower === "magnet" || file.source === "magnet";
    const isTxt = extLower === "txt";
    const isPreviewable = ["pdf", "txt", "csv", "md"].includes(extLower);
    const isHuge = file.size && file.size > FILE_BANDWIDTH_WARN_BYTES;
    const isHugeForIOS = !isMagnet && isIOSDevice() && Boolean(file.size && file.size > INLINE_FILE_PROGRESS_LIMIT_BYTES);
    const tile = getFileTileMeta(extLower, isMagnet);

    const tags = [
      `<span class="badge badge-accent">${(file.label || file.ext || "FILE").toUpperCase()}</span>`,
    ];
    if (file.size) tags.push(`<span class="badge">${formatBytes(file.size)}</span>`);
    if (file.direct_ok && !isMagnet) tags.push(`<span class="badge badge-direct">可直连 · 0流量</span>`);
    if (isHugeForIOS) {
      tags.push(`<span class="badge badge-warn">超大文件 · 走 Safari 下载</span>`);
    } else if (isHuge && !file.direct_ok) {
      tags.push(`<span class="badge badge-warn">大文件 · 注意云端流量</span>`);
    }

    let actionsHtml = "";
    if (isMagnet) {
      actionsHtml = `
        <button class="btn btn-primary btn-sm js-file-copy" type="button">复制磁力链接</button>
        <a class="btn btn-glass btn-sm js-file-magnet" style="text-decoration:none">唤起下载器</a>
      `;
    } else if (isHugeForIOS) {
      actionsHtml = `
        <a class="btn btn-primary btn-sm js-file-safari" style="text-decoration:none;display:inline-flex;align-items:center;justify-content:center">在 Safari 打开并下载</a>
        <button class="btn btn-glass btn-sm js-file-safari-copy" type="button">复制下载直链</button>
      `;
    } else if (isTxt) {
      actionsHtml = `
        <button class="btn btn-primary btn-sm js-file-utf8" type="button">转 UTF-8 存文件</button>
        <button class="btn btn-glass btn-sm js-file-direct-or-preview" type="button">${file.direct_ok ? "手机直下" : "在线阅读"}</button>
      `;
    } else if (file.direct_ok) {
      actionsHtml = `
        <button class="btn btn-primary btn-sm js-file-direct" type="button">手机直下 (0流量)</button>
        <button class="btn btn-glass btn-sm js-file-dl" type="button">${isPreviewable ? "在线阅读" : "代理存文件"}</button>
      `;
    } else {
      actionsHtml = `
        ${isPreviewable ? '<button class="btn btn-glass btn-sm js-file-preview" type="button">在线阅读</button>' : '<button class="btn btn-glass btn-sm js-file-copy" type="button">复制原链</button>'}
        <button class="btn btn-primary btn-sm js-file-dl" type="button">存到文件</button>
      `;
    }

    card.innerHTML = `
      <div class="media-card-head">
        <div class="type-tile ${tile.cls}">${tile.content}</div>
        <div class="media-info">
          <div class="media-name"></div>
          <p class="media-source-url muted url-truncate"></p>
        </div>
      </div>
      <div class="media-tags">${tags.join("")}</div>
      <div class="job-progress-box hidden"></div>
      <div class="pair-actions">${actionsHtml}</div>
    `;
    card.querySelector(".media-name").textContent = file.filename;
    card.querySelector(".media-source-url").textContent = file.url;
    const magnetLink = card.querySelector(".js-file-magnet");
    if (magnetLink && /^magnet:/i.test(file.url || "")) {
      magnetLink.href = file.url;
    }
    const progressBox = card.querySelector(".job-progress-box");

    const copyBtn = card.querySelector(".js-file-copy");
    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(file.url);
          showToast(isMagnet ? "已复制磁力链接，可粘到网盘或离线工具" : "已复制文件直链");
        } catch {
          showToast("复制失败，请手动长按上方链接");
        }
      });
    }

    const utf8Btn = card.querySelector(".js-file-utf8");
    if (utf8Btn) {
      utf8Btn.addEventListener("click", () => {
        triggerNativeDownload(`/api/media/${file.id}?download=1&utf8=1`, file.filename);
        showToast("已自动转 UTF-8 编码下载，iPhone 打开不乱码");
      });
    }

    const txtSecondBtn = card.querySelector(".js-file-direct-or-preview");
    if (txtSecondBtn) {
      txtSecondBtn.addEventListener("click", () => {
        if (file.direct_ok) {
          triggerDirectPhoneDownload(file.url, file.filename);
        } else {
          window.open(`/api/media/${file.id}?utf8=1`, "_blank", "noopener");
        }
      });
    }

    const directBtn = card.querySelector(".js-file-direct");
    if (directBtn) {
      directBtn.addEventListener("click", () => triggerDirectPhoneDownload(file.url, file.filename));
    }

    const previewBtn = card.querySelector(".js-file-preview");
    if (previewBtn) {
      previewBtn.addEventListener("click", () => {
        window.open(`/api/media/${file.id}`, "_blank", "noopener");
      });
    }

    const dlBtn = card.querySelector(".js-file-dl");
    if (dlBtn) {
      dlBtn.addEventListener("click", (e) => {
        if (file.direct_ok && isPreviewable) {
          window.open(`/api/media/${file.id}`, "_blank", "noopener");
        } else {
          handleSaveToFile(file, e.currentTarget, progressBox);
        }
      });
    }

    const fileSafariLink = card.querySelector(".js-file-safari");
    const fileSafariCopy = card.querySelector(".js-file-safari-copy");
    if (fileSafariLink && fileSafariCopy) {
      wireDirectSafariButtons(fileSafariLink, fileSafariCopy, {
        rawProxyUrl: `/api/media/${file.id}?download=1`,
        directOk: Boolean(file.direct_ok),
        directUrl: file.url,
      });
    }

    els.filesList.appendChild(card);
  }
}

function renderImages() {
  const visible = getVisibleImages();
  els.imageCount.textContent = String(visible.length);
  els.imagesGrid.innerHTML = "";
  els.imagesEmpty.classList.toggle("hidden", visible.length > 0);

  for (const img of visible) {
    const selected = state.selectedImageIds.has(img.id);
    const card = document.createElement("div");
    card.className = `img-card${selected ? " selected" : ""}`;

    const dimText = img.width && img.height ? `${img.width}×${img.height}` : img.ext.toUpperCase();
    card.innerHTML = `
      <img loading="lazy" referrerpolicy="no-referrer" alt="" />
      <button class="img-select-btn" type="button" aria-label="选择">${selected ? SVG.check : ""}</button>
      <span class="img-dim-badge">${dimText}</span>
      <button class="img-quick-save" type="button" title="存到相册" aria-label="存到相册">${SVG.download}</button>
    `;

    const thumb = card.querySelector("img");
    const proxyUrl = `/api/media/${img.id}`;
    if (img.source !== "screenshot" && /^https:\/\//i.test(img.url)) {
      thumb.addEventListener(
        "error",
        () => {
          if (thumb.src !== new URL(proxyUrl, location.origin).href) {
            thumb.src = proxyUrl;
          }
        },
        { once: true }
      );
      thumb.src = img.url;
    } else {
      thumb.src = proxyUrl;
    }
    thumb.addEventListener("click", () => openImageModal(img));

    card.querySelector(".img-select-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      toggleImageSelection(img.id);
    });

    card.querySelector(".img-quick-save").addEventListener("click", (e) => {
      e.stopPropagation();
      handleSaveToPhotos(img, e.currentTarget);
    });

    els.imagesGrid.appendChild(card);
  }
  updateBatchBar();
}

function toggleImageSelection(id) {
  state.readyBatchFiles = null;
  if (state.selectedImageIds.has(id)) {
    state.selectedImageIds.delete(id);
  } else {
    state.selectedImageIds.add(id);
  }
  renderImages();
}

function updateBatchBar() {
  const count = state.selectedImageIds.size;
  const show = state.activeTab === "images" && count > 0;
  els.batchBar.classList.toggle("hidden", !show);
  els.clearSelectBtn.classList.toggle("hidden", count === 0);
  els.batchCount.textContent = `已选 ${count} 张`;
  if (!state.readyBatchFiles) {
    els.batchPhotosBtn.classList.remove("btn-success");
    els.batchPhotosBtn.textContent = "存到相册";
  }
}

async function handleBatchSavePhotos() {
  if (state.readyBatchFiles) {
    const files = state.readyBatchFiles;
    try {
      await shareFilesToPhotos(files);
      state.readyBatchFiles = null;
      els.batchPhotosBtn.classList.remove("btn-success");
      els.batchPhotosBtn.textContent = "存到相册";
      showToast(`已调起分享，选择「存储 ${files.length} 张图像」即可`);
    } catch (err) {
      if (err.name !== "AbortError") {
        showToast("当前浏览器不支持批量存相册，请使用「打包 ZIP」", 3500);
      }
    }
    return;
  }

  const visibleMap = new Map(getVisibleImages().map((i) => [i.id, i]));
  const selected = Array.from(state.selectedImageIds)
    .map((id) => visibleMap.get(id))
    .filter(Boolean);
  if (!selected.length) return;
  if (selected.length > MAX_BATCH_SHARE_IMAGES) {
    showToast(`单次批量存相册最多 ${MAX_BATCH_SHARE_IMAGES} 张，更多请用「打包 ZIP」`, 3600);
    return;
  }

  els.batchPhotosBtn.disabled = true;
  try {
    const files = [];
    for (let i = 0; i < selected.length; i++) {
      els.batchPhotosBtn.textContent = `拉取 ${i + 1}/${selected.length}`;
      try {
        files.push(
          await fetchUrlAsFile(`/api/media/${selected[i].id}`, selected[i].filename, selected[i].mime)
        );
      } catch {
        // Skip individual failed images cleanly.
      }
    }
    if (!files.length) {
      showToast("所选图片拉取失败", 3000);
      return;
    }

    try {
      await shareFilesToPhotos(files);
      els.batchPhotosBtn.textContent = "存到相册";
      showToast(`请在系统面板选择「存储 ${files.length} 张图像」`);
    } catch (err) {
      if (err.name === "AbortError") {
        els.batchPhotosBtn.textContent = "存到相册";
        return;
      }
      if (err.name === "NotAllowedError") {
        state.readyBatchFiles = files;
        els.batchPhotosBtn.classList.add("btn-success");
        els.batchPhotosBtn.textContent = `点此存 ${files.length} 张`;
        showToast("图片已准备完成，再轻点一次即可批量存入相册", 3500);
        return;
      }
      showToast("当前浏览器不支持批量存相册，请点「打包 ZIP」", 3500);
      els.batchPhotosBtn.textContent = "存到相册";
    }
  } finally {
    els.batchPhotosBtn.disabled = false;
  }
}

async function handleBatchZip() {
  const ids = Array.from(state.selectedImageIds);
  if (!ids.length) return;
  els.batchZipBtn.disabled = true;
  els.batchZipBtn.textContent = "打包中...";
  try {
    const res = await fetch("/api/zip", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        media_ids: ids,
        archive_name: (state.result?.page_title || "images").slice(0, 24),
      }),
    });
    if (res.status === 401) {
      showAuthLock();
      return;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "打包失败");
    }
    const blob = await res.blob();
    const blobUrl = URL.createObjectURL(blob);
    triggerNativeDownload(blobUrl, "images.zip");
    setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
    showToast("ZIP 已开始下载到「文件」");
  } catch (err) {
    showToast(err.message || "打包失败", 3500);
  } finally {
    els.batchZipBtn.disabled = false;
    els.batchZipBtn.textContent = "打包 ZIP";
  }
}

function openImageModal(img) {
  els.modalTitle.textContent = img.filename;
  els.modalBody.innerHTML = "";
  const imageEl = document.createElement("img");
  imageEl.alt = img.filename;
  imageEl.referrerPolicy = "no-referrer";
  const proxyUrl = `/api/media/${img.id}`;
  if (img.source !== "screenshot" && /^https:\/\//i.test(img.url)) {
    imageEl.addEventListener(
      "error",
      () => {
        if (imageEl.src !== new URL(proxyUrl, location.origin).href) {
          imageEl.src = proxyUrl;
        }
      },
      { once: true }
    );
    imageEl.src = img.url;
  } else {
    imageEl.src = proxyUrl;
  }
  els.modalBody.appendChild(imageEl);

  els.modalFooter.innerHTML = "";
  const photosBtn = document.createElement("button");
  photosBtn.className = "btn btn-primary btn-sm";
  photosBtn.textContent = "存到相册";
  photosBtn.addEventListener("click", () => handleSaveToPhotos(img, photosBtn));

  const fileBtn = document.createElement("button");
  fileBtn.className = "btn btn-glass btn-sm";
  fileBtn.textContent = "存到文件";
  fileBtn.addEventListener("click", () => handleSaveToFile(img, fileBtn));

  els.modalFooter.append(photosBtn, fileBtn);
  els.previewModal.classList.remove("hidden");
}

function closeModal() {
  els.previewModal.classList.add("hidden");
  els.modalBody.innerHTML = "";
}

async function runNovelInspect() {
  const url = extractFirstUrl(els.urlInput.value);
  if (!url || !/^https?:\/\//i.test(url)) {
    showToast("请先输入小说目录页或单章网页链接");
    return;
  }
  els.urlInput.value = url;
  syncClearButton();
  setBusy(true, "正在解析小说完整目录...", "自动识别 GBK / UTF-8 编码并合并分页目录");
  try {
    const cookie = currentCookie();
    const info = await apiJson("/api/novel/inspect", {
      method: "POST",
      body: JSON.stringify({ url, custom_cookie: cookie || null }),
    });
    state.novelSession = info;
    openNovelModal(info);
  } catch (err) {
    showToast(err.message || "小说目录解析失败", 3600);
  } finally {
    setBusy(false);
  }
}

function openNovelModal(info) {
  els.novelModalTitle.textContent = info.title || "小说抓取打包";
  els.novelProgressBox.classList.add("hidden");
  els.novelProgressBox.innerHTML = "";

  const total = info.chapter_count || 1;
  const maxBatch = info.max_chapters || 500;
  els.novelStartInput.min = "1";
  els.novelStartInput.max = String(total);
  els.novelStartInput.value = "1";
  els.novelEndInput.min = "1";
  els.novelEndInput.max = String(total);
  els.novelEndInput.value = String(Math.min(total, maxBatch));

  if (info.mode === "book" && total > 1) {
    els.novelSummary.textContent = `已识别完整目录 · 共 ${total} 章（单次最多打包 ${maxBatch} 章）`;
    els.novelRangeRow.classList.remove("hidden");
    const first = info.chapters.slice(0, 3).map((c) => `${c.index}. ${c.title}`);
    const tail = total > 4 ? ["...", `${total}. ${info.chapters[total - 1].title}`] : [];
    els.novelChapterPreview.textContent = [...first, ...tail].join("\n");
  } else {
    els.novelSummary.textContent = "已识别为单章 / 文章模式（将提取纯净正文）";
    els.novelRangeRow.classList.add("hidden");
    els.novelChapterPreview.textContent = info.preview_text || "点击下方按钮导出纯净 UTF-8 TXT 或 EPUB 图书";
  }

  els.novelModal.classList.remove("hidden");
}

function closeNovelModal() {
  els.novelModal.classList.add("hidden");
}

async function runNovelExport(format) {
  const session = state.novelSession;
  if (!session) return;
  const start = Math.max(1, Number(els.novelStartInput.value || 1));
  const end = Math.max(start, Number(els.novelEndInput.value || start));

  els.novelExportTxtBtn.disabled = true;
  els.novelExportEpubBtn.disabled = true;

  try {
    const job = await apiJson("/api/novel/jobs", {
      method: "POST",
      body: JSON.stringify({
        novel_id: session.novel_id,
        start_index: start,
        end_index: end,
        format,
      }),
    });

    const finished = await subscribeJobSse(job, els.novelProgressBox, {
      initialMessage: "正在抓取章节...",
      fallbackFilename: job.filename || `novel.${format}`,
      fallbackMime: format === "epub" ? "application/epub+zip" : "text/plain; charset=utf-8",
      cancelMessage: "已取消小说抓取",
      errorMessage: "小说打包失败",
      hideOnDoneDelay: 0,
      initialWidth: 2,
    });

    const novelDlUrl = `${finished.download_url}?download=1`;
    const novelExternalUrl = await buildExternalDownloadUrl(novelDlUrl);
    if (isIOSDevice()) {
      const bookFile = await fetchFileWithProgressBox(
        novelDlUrl,
        finished.filename,
        finished.mime || "application/octet-stream",
        els.novelProgressBox
      );
      renderDownloadGuideBox(els.novelProgressBox, {
        filename: finished.filename,
        sizeBytes: bookFile.size,
        externalUrl: novelExternalUrl,
        isVideo: false,
        readyFile: bookFile,
      });
      showToast("打包完成！轻点绿色按钮可存入「文件」或「图书」", 4000);
    } else {
      triggerNativeDownload(novelDlUrl, finished.filename);
      renderDownloadGuideBox(els.novelProgressBox, {
        filename: finished.filename,
        sizeBytes: finished.size,
        externalUrl: novelExternalUrl,
        isVideo: false,
      });
      showToast(`${finished.filename} 已开始下载（EPUB 可在「文件」中导入 iPhone 图书）`, 4000);
    }
  } catch (err) {
    showToast(err.message || "小说打包失败", 3600);
  } finally {
    els.novelExportTxtBtn.disabled = false;
    els.novelExportEpubBtn.disabled = false;
  }
}

// Wire Events
els.authForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  els.authError.classList.add("hidden");
  try {
    await apiJson("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ pin: els.pinInput.value }),
    });
    els.pinInput.value = "";
    els.authOverlay.classList.add("hidden");
    showToast("解锁成功");
  } catch (err) {
    els.authError.textContent = err.message;
    els.authError.classList.remove("hidden");
  }
});

els.logoutBtn.addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
  showAuthLock();
});

els.urlInput.addEventListener("input", syncClearButton);
els.urlInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    runSniff();
  }
});

els.clearBtn.addEventListener("click", () => {
  els.urlInput.value = "";
  syncClearButton();
  els.urlInput.focus();
});

els.pasteSniffBtn.addEventListener("click", async () => {
  if (!navigator.clipboard?.readText) {
    showToast("当前环境无法自动读取剪贴板，请直接粘贴到输入框", 3200);
    els.urlInput.focus();
    return;
  }
  try {
    const clip = await navigator.clipboard.readText();
    if (!clip.trim()) {
      showToast("剪贴板为空");
      return;
    }
    const extracted = extractFirstUrl(clip);
    els.urlInput.value = extracted;
    syncClearButton();
    runSniff(extracted);
  } catch {
    showToast("请允许剪贴板读取权限，或手动粘贴到输入框", 3200);
    els.urlInput.focus();
  }
});

els.sniffBtn.addEventListener("click", () => runSniff());
els.deepSniffBtn?.addEventListener("click", () =>
  runSniff(state.result?.page_url || els.urlInput.value, { forceBrowser: true })
);
els.novelBtn.addEventListener("click", () => runNovelInspect());
els.novelHintBtn.addEventListener("click", () => runNovelInspect());
els.screenshotBtn.addEventListener("click", () => runScreenshot());

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

els.filterSmallToggle.addEventListener("change", () => {
  state.selectedImageIds.clear();
  state.readyBatchFiles = null;
  renderImages();
});

els.selectAllBtn.addEventListener("click", () => {
  state.readyBatchFiles = null;
  for (const img of getVisibleImages()) {
    state.selectedImageIds.add(img.id);
  }
  renderImages();
});

els.clearSelectBtn.addEventListener("click", () => {
  state.selectedImageIds.clear();
  state.readyBatchFiles = null;
  renderImages();
});

els.batchPhotosBtn.addEventListener("click", handleBatchSavePhotos);
els.batchZipBtn.addEventListener("click", handleBatchZip);

els.modalClose.addEventListener("click", closeModal);
els.previewModal.addEventListener("click", (e) => {
  if (e.target === els.previewModal) closeModal();
});

els.novelModalClose.addEventListener("click", closeNovelModal);
els.novelModal.addEventListener("click", (e) => {
  if (e.target === els.novelModal) closeNovelModal();
});
els.novelExportTxtBtn.addEventListener("click", () => runNovelExport("txt"));
els.novelExportEpubBtn.addEventListener("click", () => runNovelExport("epub"));

els.clearHistoryBtn.addEventListener("click", () => {
  localStorage.removeItem(HISTORY_KEY);
  renderHistory();
});

els.bgTasksClearBtn.addEventListener("click", clearDoneBgTasks);
els.bgTasksToggleBtn.addEventListener("click", () => {
  state.bgCollapsed = !state.bgCollapsed;
  syncBgTasksHeader();
});

function initDesktopHeartbeat() {
  const params = new URLSearchParams(window.location.search);
  if (params.get("desktop") !== "1" || typeof EventSource === "undefined") return;
  const es = new EventSource("/api/desktop/heartbeat");
  const closeStream = () => {
    try {
      es.close();
    } catch {
      // Ignore close errors during unload.
    }
  };
  window.addEventListener("pagehide", closeStream);
  window.addEventListener("beforeunload", closeStream);
}

// Boot
initDesktopHeartbeat();
initTheme();
initSavedCookie();
initBuiltinCookie();
renderHistory();
checkAuth().catch((err) => showToast(err.message || "初始化失败", 3500));
