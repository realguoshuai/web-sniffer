const HISTORY_KEY = "saveflow_history_v1";
const MIN_HD_DIMENSION = 150;
const PHOTO_SHARE_WARN_BYTES = 200 * 1024 * 1024;
const MAX_BATCH_SHARE_IMAGES = 20;

const state = {
  pinRequired: false,
  result: null,
  activeTab: "videos",
  selectedImageIds: new Set(),
  // Cache File objects when iOS Web Share user gesture expires after long fetch/remux.
  readyShareFiles: new Map(),
  readyBatchFiles: null,
};

const els = {
  authOverlay: document.getElementById("auth-overlay"),
  authForm: document.getElementById("auth-form"),
  pinInput: document.getElementById("pin-input"),
  authError: document.getElementById("auth-error"),
  logoutBtn: document.getElementById("logout-btn"),
  urlInput: document.getElementById("url-input"),
  clearBtn: document.getElementById("clear-btn"),
  pasteSniffBtn: document.getElementById("paste-sniff-btn"),
  sniffBtn: document.getElementById("sniff-btn"),
  mobileModeToggle: document.getElementById("mobile-mode-toggle"),
  loadingPanel: document.getElementById("loading-panel"),
  loadingTitle: document.getElementById("loading-title"),
  resultPanel: document.getElementById("result-panel"),
  resultPageTitle: document.getElementById("result-page-title"),
  resultElapsed: document.getElementById("result-elapsed"),
  resultPageUrl: document.getElementById("result-page-url"),
  resultWarnings: document.getElementById("result-warnings"),
  videoCount: document.getElementById("video-count"),
  imageCount: document.getElementById("image-count"),
  videosPane: document.getElementById("videos-pane"),
  imagesPane: document.getElementById("images-pane"),
  videosList: document.getElementById("videos-list"),
  videosEmpty: document.getElementById("videos-empty"),
  imagesGrid: document.getElementById("images-grid"),
  imagesEmpty: document.getElementById("images-empty"),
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
  toast: document.getElementById("toast"),
};

let toastTimer = null;
function showToast(message, durationMs = 2600) {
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
      <span class="badge">嗅探</span>
    `;
    li.querySelector(".history-item-title").textContent = item.title;
    li.querySelector(".history-item-url").textContent = item.url;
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

function setSniffBusy(busy) {
  els.pasteSniffBtn.disabled = busy;
  els.sniffBtn.disabled = busy;
  els.loadingPanel.classList.toggle("hidden", !busy);
}

async function runSniff(rawInput) {
  const url = extractFirstUrl(rawInput || els.urlInput.value);
  if (!url || !/^https?:\/\//i.test(url)) {
    showToast("请输入有效的 http:// 或 https:// 网页链接");
    return;
  }
  els.urlInput.value = url;
  syncClearButton();
  state.selectedImageIds.clear();
  state.readyShareFiles.clear();
  state.readyBatchFiles = null;
  updateBatchBar();

  setSniffBusy(true);
  els.loadingTitle.textContent = "正在深度嗅探网页资源...";
  try {
    const result = await apiJson("/api/sniff", {
      method: "POST",
      body: JSON.stringify({
        url,
        mobile_mode: els.mobileModeToggle.checked,
      }),
    });
    state.result = result;
    saveHistory(result.page_url || url, result.page_title);
    renderResult();
    if (result.videos.length > 0) {
      switchTab("videos");
    } else if (result.images.length > 0) {
      switchTab("images");
    } else {
      switchTab("videos");
    }
    showToast(`完成：找到 ${result.videos.length} 个视频、${result.images.length} 张图片`);
  } catch (err) {
    showToast(err.message || "嗅探失败", 3600);
  } finally {
    setSniffBusy(false);
  }
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  els.videosPane.classList.toggle("hidden", tab !== "videos");
  els.imagesPane.classList.toggle("hidden", tab !== "images");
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

  if (res.warnings && res.warnings.length) {
    els.resultWarnings.textContent = res.warnings.join("；");
    els.resultWarnings.classList.remove("hidden");
  } else {
    els.resultWarnings.classList.add("hidden");
  }

  els.videoCount.textContent = String(res.videos.length);
  renderVideos(res.videos);
  renderImages();
}

function renderVideos(videos) {
  els.videosList.innerHTML = "";
  els.videosEmpty.classList.toggle("hidden", videos.length > 0);

  const sourceLabels = { network: "网络抓包", dom: "页面节点", script: "脚本提取" };
  for (const video of videos) {
    const card = document.createElement("article");
    card.className = "video-card";

    const tags = [
      `<span class="badge badge-accent">${video.is_hls ? "HLS → MP4" : video.ext.toUpperCase()}</span>`,
      `<span class="badge">${sourceLabels[video.source] || video.source}</span>`,
    ];
    if (video.width && video.height) {
      tags.push(`<span class="badge">${video.width}×${video.height}</span>`);
    }
    if (video.duration) {
      tags.push(`<span class="badge">${formatDuration(video.duration)}</span>`);
    }
    if (video.size) {
      tags.push(`<span class="badge">${formatBytes(video.size)}</span>`);
    }

    card.innerHTML = `
      <div class="video-head">
        <div class="video-name"></div>
      </div>
      <p class="video-source-url muted url-truncate"></p>
      <div class="video-tags">${tags.join("")}</div>
      <div class="video-player-wrap hidden"></div>
      <div class="video-actions">
        <button class="btn btn-secondary btn-sm js-preview" type="button">预览</button>
        <button class="btn btn-primary btn-sm js-photos" type="button">存到相册</button>
        <button class="btn btn-secondary btn-sm js-file" type="button">存到文件</button>
      </div>
    `;
    card.querySelector(".video-name").textContent = video.filename;
    card.querySelector(".video-source-url").textContent = video.url;

    const previewWrap = card.querySelector(".video-player-wrap");
    const previewBtn = card.querySelector(".js-preview");
    const photosBtn = card.querySelector(".js-photos");
    const fileBtn = card.querySelector(".js-file");

    previewBtn.addEventListener("click", () => handleVideoPreview(video, previewWrap, previewBtn));
    photosBtn.addEventListener("click", () => handleSaveToPhotos(video, photosBtn));
    fileBtn.addEventListener("click", () => handleSaveToFile(video, fileBtn));

    els.videosList.appendChild(card);
  }
}

async function ensureHlsPrepared(item, statusBtn) {
  if (!item.is_hls) return;
  const orig = statusBtn.textContent;
  statusBtn.disabled = true;
  statusBtn.textContent = "封装 MP4...";
  try {
    const info = await apiJson(`/api/hls/${item.id}/prepare`, { method: "POST" });
    item.size = info.size || item.size;
  } finally {
    statusBtn.disabled = false;
    statusBtn.textContent = orig;
  }
}

async function handleVideoPreview(video, wrap, btn) {
  if (!wrap.classList.contains("hidden")) {
    wrap.innerHTML = "";
    wrap.classList.add("hidden");
    btn.textContent = "预览";
    return;
  }
  try {
    await ensureHlsPrepared(video, btn);
    wrap.innerHTML = "";
    const statusBanner = document.createElement("div");
    statusBanner.className = "preview-status";
    statusBanner.textContent = "正在加载视频预览...";

    const player = document.createElement("video");
    player.controls = true;
    player.playsInline = true;
    player.preload = "metadata";
    player.src = `/api/media/${video.id}`;

    player.addEventListener("loadedmetadata", () => {
      statusBanner.classList.add("hidden");
    });

    player.addEventListener("error", async () => {
      let reason = "视频编码暂不支持浏览器直接预览，可尝试点「存到文件」下载观看";
      try {
        const probe = await fetch(`/api/media/${video.id}`, {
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
  }
}

async function fetchMediaAsFile(item, onProgress) {
  const res = await fetch(`/api/media/${item.id}`, { credentials: "same-origin" });
  if (res.status === 401) {
    showAuthLock();
    throw new Error("需要重新验证口令");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `下载失败 (${res.status})`);
  }

  const total = Number(res.headers.get("content-length") || 0);
  const contentType =
    res.headers.get("content-type")?.split(";")[0].trim() ||
    (item.kind === "video" ? "video/mp4" : item.mime);

  if (!res.body || !total) {
    const blob = await res.blob();
    return new File([blob], item.filename, { type: contentType });
  }

  const reader = res.body.getReader();
  const chunks = [];
  let loaded = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    loaded += value.byteLength;
    if (onProgress) onProgress(Math.min(99, Math.round((loaded / total) * 100)));
  }
  const blob = new Blob(chunks, { type: contentType });
  return new File([blob], item.filename, { type: contentType });
}

async function shareFilesToPhotos(files) {
  if (!navigator.canShare || !navigator.canShare({ files })) {
    throw new Error("UNSUPPORTED_SHARE");
  }
  await navigator.share({ files });
}

async function handleSaveToPhotos(item, btn) {
  // If file was already fetched and cached after iOS gesture expiry, share immediately on fresh tap.
  const cachedFile = state.readyShareFiles.get(item.id);
  if (cachedFile) {
    try {
      await shareFilesToPhotos([cachedFile]);
      state.readyShareFiles.delete(item.id);
      btn.classList.remove("btn-success", "ready");
      btn.textContent = "存到相册";
      showToast("已调起系统分享，选择「存储视频/存储图像」即可");
      return;
    } catch (err) {
      if (err.name === "AbortError") return;
      showToast("当前浏览器不支持直接分享存相册，请点「存到文件」", 3500);
      return;
    }
  }

  if (item.size && item.size > PHOTO_SHARE_WARN_BYTES) {
    showToast("视频超过 200MB，建议使用「存到文件」以免超出 iOS 网页内存限制", 4000);
  }

  const origText = btn.textContent;
  btn.disabled = true;
  try {
    if (item.is_hls) {
      btn.textContent = "封装 MP4...";
      await apiJson(`/api/hls/${item.id}/prepare`, { method: "POST" });
    }
    btn.textContent = "拉取中...";
    const file = await fetchMediaAsFile(item, (pct) => {
      btn.textContent = `拉取 ${pct}%`;
    });

    try {
      await shareFilesToPhotos([file]);
      showToast("请在系统面板点击「存储视频 / 存储图像」");
      btn.textContent = origText;
    } catch (err) {
      if (err.name === "AbortError") {
        btn.textContent = origText;
        return;
      }
      if (err.name === "NotAllowedError") {
        // iOS gesture expired during network download: cache ready File for one instant tap.
        state.readyShareFiles.set(item.id, file);
        btn.classList.add("btn-success", "ready");
        btn.textContent = "已就绪·点此存相册";
        showToast("文件已就绪，请再轻点一次按钮保存到相册", 3500);
        return;
      }
      if (err.message === "UNSUPPORTED_SHARE") {
        if (item.kind === "image") {
          openImageModal(item);
          showToast("请长按大图选择「存储到照片」", 3500);
        } else {
          triggerNativeDownload(`/api/media/${item.id}?download=1`, item.filename);
          showToast("当前环境不支持直接存相册，已自动下载到「文件」", 3500);
        }
        btn.textContent = origText;
        return;
      }
      throw err;
    }
  } catch (err) {
    showToast(err.message || "保存失败", 3500);
    btn.textContent = origText;
  } finally {
    btn.disabled = false;
  }
}

function triggerNativeDownload(url, filename) {
  const a = document.createElement("a");
  a.href = url;
  a.download = filename || "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function handleSaveToFile(item, btn) {
  try {
    await ensureHlsPrepared(item, btn);
    triggerNativeDownload(`/api/media/${item.id}?download=1`, item.filename);
    showToast("已开始下载，请在浏览器下载项 /「文件」App 查看");
  } catch (err) {
    showToast(err.message || "下载准备失败", 3500);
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
      <div class="img-thumb-wrap">
        <img loading="lazy" alt="" />
        <button class="img-select-btn" type="button" aria-label="选择">${selected ? "✓" : ""}</button>
        <span class="img-dim-badge">${dimText}</span>
      </div>
      <div class="img-actions">
        <button class="img-mini-btn primary js-img-photos" type="button">存相册</button>
        <button class="img-mini-btn js-img-file" type="button">存文件</button>
      </div>
    `;

    const thumb = card.querySelector("img");
    thumb.src = `/api/media/${img.id}`;
    thumb.addEventListener("click", () => openImageModal(img));

    const selectBtn = card.querySelector(".img-select-btn");
    selectBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleImageSelection(img.id);
    });

    card.querySelector(".js-img-photos").addEventListener("click", (e) => {
      handleSaveToPhotos(img, e.currentTarget);
    });
    card.querySelector(".js-img-file").addEventListener("click", (e) => {
      handleSaveToFile(img, e.currentTarget);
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
        files.push(await fetchMediaAsFile(selected[i]));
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
  imageEl.src = `/api/media/${img.id}`;
  imageEl.alt = img.filename;
  els.modalBody.appendChild(imageEl);

  els.modalFooter.innerHTML = "";
  const photosBtn = document.createElement("button");
  photosBtn.className = "btn btn-primary btn-sm";
  photosBtn.textContent = "存到相册";
  photosBtn.addEventListener("click", () => handleSaveToPhotos(img, photosBtn));

  const fileBtn = document.createElement("button");
  fileBtn.className = "btn btn-secondary btn-sm";
  fileBtn.textContent = "存到文件";
  fileBtn.addEventListener("click", () => handleSaveToFile(img, fileBtn));

  els.modalFooter.append(photosBtn, fileBtn);
  els.previewModal.classList.remove("hidden");
}

function closeModal() {
  els.previewModal.classList.add("hidden");
  els.modalBody.innerHTML = "";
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

els.clearHistoryBtn.addEventListener("click", () => {
  localStorage.removeItem(HISTORY_KEY);
  renderHistory();
});

els.modalClose.addEventListener("click", closeModal);
els.previewModal.addEventListener("click", (e) => {
  if (e.target === els.previewModal) closeModal();
});

// Boot
renderHistory();
checkAuth().catch((err) => showToast(err.message || "初始化失败", 3500));
