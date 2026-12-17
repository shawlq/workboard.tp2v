(() => {
  const DEFAULT_LONG_PROMPT = "生成15s手机视频。自由发挥。";

  const state = {
    batchImages: [], // {id, name, url}
    longImages: [], // {id, name, url, index}
    selectedJobId: null,
    expanded: new Set(),
    checked: new Set(), // job ids selected for batch delete
    lastJobs: [],
    allJobs: [],
    activeBucket: "queue",
    showFavorites: localStorage.getItem("tp2v_show_favorites") === "1",
    pollTimer: null,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => [...document.querySelectorAll(sel)];

  async function api(path, options = {}) {
    const res = await fetch(path, options);
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { raw: text };
    }
    if (!res.ok) {
      const detail = data?.detail || data?.error || text || res.statusText;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return data;
  }

  function formatElapsed(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m > 0 ? `${m}:${String(s).padStart(2, "0")}` : `${s}s`;
  }

  // ---- tabs ----
  $$(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      $("#panelBatch").classList.toggle("active", tab === "batch");
      $("#panelLong").classList.toggle("active", tab === "long");
    });
  });

  // ---- thumbs / lightbox ----
  function renderThumbs(container, items, { multi, onRemove }) {
    container.innerHTML = "";
    items.forEach((item, idx) => {
      const el = document.createElement("div");
      el.className = "thumb";
      el.title = item.name;
      el.innerHTML = `<img src="${item.url}" alt="" /><button type="button" class="rm" title="移除">×</button>`;
      el.querySelector("img").addEventListener("click", () => openLightbox(item.url));
      el.querySelector(".rm").addEventListener("click", (e) => {
        e.stopPropagation();
        onRemove(idx);
      });
      container.appendChild(el);
    });
  }

  function openLightbox(url) {
    $("#lightboxImg").src = url;
    $("#lightbox").classList.remove("hidden");
  }
  $("#lightboxClose").addEventListener("click", () => $("#lightbox").classList.add("hidden"));
  $("#lightbox").addEventListener("click", (e) => {
    if (e.target.id === "lightbox") $("#lightbox").classList.add("hidden");
  });

  async function uploadFiles(fileList) {
    const fd = new FormData();
    [...fileList].forEach((f) => fd.append("files", f));
    const data = await api("/api/upload", { method: "POST", body: fd });
    return data.files || [];
  }

  $("#batchFiles").addEventListener("change", async (e) => {
    const files = e.target.files;
    if (!files?.length) return;
    try {
      const uploaded = await uploadFiles(files);
      state.batchImages.push(...uploaded);
      refreshBatchThumbs();
    } catch (err) {
      alert("上传失败: " + err.message);
    }
    e.target.value = "";
  });

  function refreshBatchThumbs() {
    renderThumbs($("#batchThumbs"), state.batchImages, {
      multi: true,
      onRemove: (i) => {
        state.batchImages.splice(i, 1);
        refreshBatchThumbs();
      },
    });
  }

  function nextLongFrameIndex() {
    if (!state.longImages.length) return 0;
    return Math.max(...state.longImages.map((x) => Number(x.index) || 0)) + 1;
  }

  function sortLongImages() {
    state.longImages.sort((a, b) => (Number(a.index) || 0) - (Number(b.index) || 0));
  }

  $("#longFile").addEventListener("change", async (e) => {
    const files = e.target.files;
    if (!files?.length) return;
    try {
      const uploaded = await uploadFiles(files);
      let nextIdx = nextLongFrameIndex();
      uploaded.forEach((f) => {
        state.longImages.push({ ...f, index: nextIdx++ });
      });
      sortLongImages();
      refreshLongThumbs();
    } catch (err) {
      alert("上传失败: " + err.message);
    }
    e.target.value = "";
  });

  function refreshLongThumbs() {
    const container = $("#longThumbs");
    container.innerHTML = "";
    state.longImages.forEach((item, idx) => {
      const el = document.createElement("div");
      el.className = "thumb thumb-frame";
      el.title = item.name;
      el.innerHTML = `
        <div class="thumb-img-wrap">
          <img src="${item.url}" alt="" />
          <button type="button" class="rm" title="移除">×</button>
        </div>
        <input type="number" class="frame-index" min="0" step="1" value="${item.index}" title="帧序号" />
      `;
      el.querySelector("img").addEventListener("click", () => openLightbox(item.url));
      el.querySelector(".rm").addEventListener("click", (e) => {
        e.stopPropagation();
        state.longImages.splice(idx, 1);
        refreshLongThumbs();
      });
      const idxInput = el.querySelector(".frame-index");
      idxInput.addEventListener("change", () => {
        const v = Number(idxInput.value);
        item.index = Number.isFinite(v) ? Math.max(0, Math.floor(v)) : 0;
        idxInput.value = String(item.index);
        sortLongImages();
        refreshLongThumbs();
      });
      container.appendChild(el);
    });
  }

  function collectLongPrompts() {
    return $$("#longPrompts textarea").map((ta) => ta.value);
  }

  function renderLongPrompts(count) {
    const box = $("#longPrompts");
    const prev = collectLongPrompts();
    const n = Math.max(1, Math.min(64, Number(count) || 1));
    box.innerHTML = "";
    for (let i = 0; i < n; i++) {
      const item = document.createElement("div");
      item.className = "long-prompt-item";
      const label = document.createElement("label");
      label.className = "field-label";
      label.textContent = `视频 ${i + 1}`;
      label.setAttribute("for", `longPrompt${i}`);
      const ta = document.createElement("textarea");
      ta.id = `longPrompt${i}`;
      ta.placeholder = "描述连续镜头；可写 15s、864x480 等；无图时纯文生视频";
      ta.value = prev[i] != null ? prev[i] : DEFAULT_LONG_PROMPT;
      item.appendChild(label);
      item.appendChild(ta);
      box.appendChild(item);
    }
  }

  $("#segmentCount").addEventListener("change", () => {
    renderLongPrompts($("#segmentCount").value);
  });

  // ---- start jobs ----
  $("#batchStart").addEventListener("click", async () => {
    if (!state.batchImages.length) {
      alert("请先上传图片");
      return;
    }
    const prompt = $("#batchPrompt").value.trim();
    const btn = $("#batchStart");
    btn.disabled = true;
    try {
      await api("/api/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          image_ids: state.batchImages.map((x) => x.id),
          prompt,
        }),
      });
      await refreshJobs();
    } catch (err) {
      alert("提交失败: " + err.message);
    } finally {
      btn.disabled = false;
    }
  });

  $("#longStart").addEventListener("click", async () => {
    const segment_count = Math.max(1, Math.min(64, Number($("#segmentCount").value) || 1));
    const prompts = collectLongPrompts();
    while (prompts.length < segment_count) prompts.push(DEFAULT_LONG_PROMPT);
    const promptsTrimmed = prompts.slice(0, segment_count);
    const hasPrompt = promptsTrimmed.some((p) => (p || "").trim());
    if (!state.longImages.length && !hasPrompt) {
      alert("请填写提示词，或上传帧图片");
      return;
    }

    const frames = state.longImages.map((x) => ({
      image_id: x.id,
      index: Number(x.index),
    }));
    const seen = new Set();
    for (const f of frames) {
      if (!Number.isInteger(f.index) || f.index < 0 || f.index > segment_count) {
        alert(`帧序号须为 0～${segment_count} 的整数`);
        return;
      }
      if (seen.has(f.index)) {
        alert(`帧序号 ${f.index} 重复`);
        return;
      }
      seen.add(f.index);
    }

    const btn = $("#longStart");
    btn.disabled = true;
    try {
      await api("/api/long", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          segment_count,
          prompts: promptsTrimmed,
          frames,
        }),
      });
      await refreshJobs();
    } catch (err) {
      alert("提交失败: " + err.message);
    } finally {
      btn.disabled = false;
    }
  });

  // ---- jobs / player ----
  let hlsPlayer = null;

  function destroyHls() {
    if (hlsPlayer) {
      try {
        hlsPlayer.destroy();
      } catch {
        /* ignore */
      }
      hlsPlayer = null;
    }
  }

  function playUrl(url, hlsUrl) {
    if (!url && !hlsUrl) return;
    const player = $("#player");
    destroyHls();
    player.removeAttribute("src");
    player.load();
    player.style.display = "block";
    $("#playerEmpty").style.display = "none";

    if (hlsUrl) {
      if (window.Hls && Hls.isSupported()) {
        hlsPlayer = new Hls();
        hlsPlayer.loadSource(hlsUrl);
        hlsPlayer.attachMedia(player);
        hlsPlayer.on(Hls.Events.MANIFEST_PARSED, () => {
          player.play().catch(() => {});
        });
        return;
      }
      if (player.canPlayType("application/vnd.apple.mpegurl")) {
        player.src = hlsUrl;
        player.play().catch(() => {});
        return;
      }
    }

    if (!url) return;
    player.src = url;
    player.play().catch(() => {});
  }

  function downloadMp4(url, title) {
    if (!url) return;
    const sep = url.includes("?") ? "&" : "?";
    const stem = String(title || "video")
      .replace(/[^\w.\-\u4e00-\u9fff]+/g, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 80) || "video";
    const a = document.createElement("a");
    a.href = `${url}${sep}download=1`;
    a.download = `${stem}.mp4`;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function syncCheckedWithJobs(jobs) {
    const ids = new Set(jobs.map((j) => j.id));
    [...state.checked].forEach((id) => {
      if (!ids.has(id)) state.checked.delete(id);
    });
    jobs.forEach((j) => {
      if (j.status === "running") state.checked.delete(j.id);
    });
  }

  function updateDeleteButton() {
    const btn = $("#btnDeleteJobs");
    const n = state.checked.size;
    btn.disabled = n === 0;
    btn.textContent = n ? `删除选中 (${n})` : "删除选中";
    const deletable = state.lastJobs.filter((j) => j.can_delete !== false && j.status !== "running");
    const all = $("#selectAllJobs");
    all.checked = deletable.length > 0 && deletable.every((j) => state.checked.has(j.id));
    all.indeterminate = !all.checked && deletable.some((j) => state.checked.has(j.id));
  }

  function jobsForActiveBucket() {
    return (state.allJobs || []).filter((j) => (j.bucket || "queue") === state.activeBucket);
  }

  function applyBucketTabs() {
    const favTab = $("#tabFavorites");
    if (favTab) favTab.hidden = !state.showFavorites;
    if (!state.showFavorites && state.activeBucket === "favorites") {
      state.activeBucket = "queue";
    }
    $$(".job-bucket-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.bucket === state.activeBucket);
    });
  }

  function renderJobs(jobs) {
    state.lastJobs = jobs;
    syncCheckedWithJobs(jobs);
    const list = $("#jobList");
    list.innerHTML = "";
    if (!jobs.length) {
      const emptyHint =
        state.activeBucket === "archive"
          ? "归档为空"
          : state.activeBucket === "favorites"
            ? "收藏夹为空"
            : "暂无任务";
      list.innerHTML = `<div class="empty-hint" style="min-height:80px">${emptyHint}</div>`;
      updateDeleteButton();
      return;
    }
    jobs.forEach((job) => {
      const el = document.createElement("div");
      el.className = "job" + (state.selectedJobId === job.id ? " selected" : "");
      const typeBadge = job.type === "long" ? "long" : "video";
      const canDelete = job.can_delete !== false && job.status !== "running";
      const canStop =
        state.activeBucket === "queue" && (job.can_stop === true || job.status === "running");
      const canFavorite = state.activeBucket === "archive" && job.can_favorite !== false;
      const canArchive = state.activeBucket === "favorites" && job.can_archive !== false;
      const expandBtn =
        job.type === "long"
          ? `<button type="button" class="expand" data-expand="${job.id}">${
              state.expanded.has(job.id) ? "▼" : "▶"
            }</button>`
          : `<span style="width:1.2rem"></span>`;
      const checkHtml = canDelete
        ? `<input type="checkbox" class="job-check" data-check="${job.id}" ${
            state.checked.has(job.id) ? "checked" : ""
          } />`
        : `<input type="checkbox" class="job-check" disabled title="运行中不可删除，请先停止" />`;
      const stopHtml = canStop
        ? `<button type="button" class="btn-stop" data-stop="${job.id}">停止</button>`
        : "";
      const favoriteHtml = canFavorite
        ? `<button type="button" class="btn-ghost btn-favorite" data-favorite="${job.id}">收藏</button>`
        : "";
      const archiveHtml = canArchive
        ? `<button type="button" class="btn-ghost" data-archive="${job.id}">归档</button>`
        : "";
      const detailHtml = `<button type="button" class="btn-ghost" data-detail="${job.id}">详情</button>`;
      const downloadHtml = job.output_url
        ? `<button type="button" class="btn-ghost" data-download="${job.id}" title="下载 MP4">下载</button>`
        : "";

      el.innerHTML = `
        <div class="job-head" data-select="${job.id}">
          ${checkHtml}
          ${expandBtn}
          <span class="badge ${typeBadge}">${job.type === "long" ? "长视频" : "视频"}</span>
          <span class="job-title">${escapeHtml(job.title)}</span>
          <span class="badge ${job.status}${
            job.status === "cancelled" || job.status === "error" ? " clickable" : ""
          }" data-status="${job.id}" title="${
            job.cancel_reason ? escapeHtml(job.cancel_reason) : job.status
          }">${job.status}</span>
          <span class="job-meta">${formatElapsed(job.elapsed)} · ${Math.round(job.progress || 0)}%</span>
          ${detailHtml}
          ${downloadHtml}
          ${favoriteHtml}
          ${archiveHtml}
          ${stopHtml}
        </div>
        <div class="bar"><span style="width:${Math.max(0, Math.min(100, job.progress || 0))}%"></span></div>
        ${job.error ? `<div class="err">${escapeHtml(job.error)}</div>` : ""}
        <div class="children" id="children-${job.id}" style="display:${
          job.type === "long" && state.expanded.has(job.id) ? "flex" : "none"
        }"></div>
      `;

      el.querySelector("[data-check]")?.addEventListener("click", (e) => e.stopPropagation());
      el.querySelector("[data-check]")?.addEventListener("change", (e) => {
        const id = e.target.dataset.check;
        if (e.target.checked) state.checked.add(id);
        else state.checked.delete(id);
        updateDeleteButton();
      });
      el.querySelector("[data-stop]")?.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          await api("/api/jobs/stop", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ job_ids: [job.id] }),
          });
          await refreshJobs();
        } catch (err) {
          alert("停止失败: " + err.message);
        }
      });

      el.querySelector("[data-favorite]")?.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          await api(`/api/jobs/${job.id}/favorite`, { method: "POST" });
          await refreshJobs();
        } catch (err) {
          alert("收藏失败: " + err.message);
        }
      });

      el.querySelector("[data-archive]")?.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          await api(`/api/jobs/${job.id}/archive`, { method: "POST" });
          await refreshJobs();
        } catch (err) {
          alert("归档失败: " + err.message);
        }
      });

      el.querySelector("[data-detail]")?.addEventListener("click", (e) => {
        e.stopPropagation();
        openJobDetail(job);
      });
      el.querySelector("[data-download]")?.addEventListener("click", (e) => {
        e.stopPropagation();
        downloadMp4(job.output_url, job.title);
      });
      el.querySelector("[data-status]")?.addEventListener("click", (e) => {
        e.stopPropagation();
        openJobDetail(job, { focusReason: true });
      });

      el.querySelector("[data-select]")?.addEventListener("click", (e) => {
        if (
          e.target.closest(
            "[data-expand],[data-check],[data-stop],[data-detail],[data-download],[data-status],[data-favorite],[data-archive]"
          )
        )
          return;
        state.selectedJobId = job.id;
        if (job.output_url || job.hls_url) playUrl(job.output_url, job.hls_url);
        renderJobs(jobsForActiveBucket());
      });
      el.querySelector("[data-expand]")?.addEventListener("click", (e) => {
        e.stopPropagation();
        if (state.expanded.has(job.id)) state.expanded.delete(job.id);
        else state.expanded.add(job.id);
        renderJobs(jobsForActiveBucket());
      });

      list.appendChild(el);

      if (job.type === "long" && state.expanded.has(job.id)) {
        const box = el.querySelector(`#children-${job.id}`);
        (job.children || []).forEach((ch) => {
          const c = document.createElement("div");
          c.className = "child";
          const childDownload = ch.output_url
            ? `<button type="button" class="btn-ghost" data-child-download title="下载 MP4">下载</button>`
            : "";
          c.innerHTML = `
            <div class="job-head">
              <span class="badge ${ch.kind}">${ch.kind === "merge" ? "合并" : "子段"}</span>
              <span class="job-title">${escapeHtml(ch.name)}</span>
              <span class="badge ${ch.status}">${ch.status}</span>
              <span class="job-meta">${formatElapsed(ch.elapsed)} · ${Math.round(ch.progress || 0)}%</span>
              ${childDownload}
            </div>
            <div class="bar"><span style="width:${Math.max(0, Math.min(100, ch.progress || 0))}%"></span></div>
            ${ch.error ? `<div class="err">${escapeHtml(ch.error)}</div>` : ""}
          `;
          c.querySelector("[data-child-download]")?.addEventListener("click", (e) => {
            e.stopPropagation();
            downloadMp4(ch.output_url, ch.name || job.title);
          });
          c.addEventListener("click", (e) => {
            if (e.target.closest("[data-child-download]")) return;
            if (ch.output_url || ch.hls_url) playUrl(ch.output_url, ch.hls_url);
          });
          box.appendChild(c);
        });
      }
    });
    updateDeleteButton();
  }

  $("#jobBucketTabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".job-bucket-tab");
    if (!btn || btn.hidden) return;
    const bucket = btn.dataset.bucket;
    if (!bucket || bucket === state.activeBucket) return;
    state.activeBucket = bucket;
    state.checked.clear();
    applyBucketTabs();
    renderJobs(jobsForActiveBucket());
  });

  $("#selectAllJobs").addEventListener("change", (e) => {
    const deletable = state.lastJobs.filter((j) => j.can_delete !== false && j.status !== "running");
    if (e.target.checked) deletable.forEach((j) => state.checked.add(j.id));
    else deletable.forEach((j) => state.checked.delete(j.id));
    renderJobs(jobsForActiveBucket());
  });

  $("#btnDeleteJobs").addEventListener("click", async () => {
    const ids = [...state.checked];
    if (!ids.length) return;
    if (!confirm(`确定删除选中的 ${ids.length} 个任务？`)) return;
    try {
      const res = await api("/api/jobs/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_ids: ids }),
      });
      (res.deleted || []).forEach((id) => state.checked.delete(id));
      if (res.skipped?.length) {
        const running = res.skipped.filter((s) => s.reason === "running").length;
        if (running) alert(`${running} 个运行中任务未删除（请先停止）`);
      }
      await refreshJobs();
    } catch (err) {
      alert("删除失败: " + err.message);
    }
  });

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function refreshJobs() {
    try {
      const data = await api("/api/jobs");
      state.allJobs = data.jobs || [];
      applyBucketTabs();
      renderJobs(jobsForActiveBucket());
    } catch (err) {
      console.warn(err);
    }
  }

  // ---- settings ----
  function initSettings() {
    const chk = $("#chkShowFavorites");
    const pop = $("#settingsPopover");
    const gear = $("#btnSettings");
    if (chk) chk.checked = state.showFavorites;
    applyBucketTabs();

    gear?.addEventListener("click", (e) => {
      e.stopPropagation();
      pop?.classList.toggle("hidden");
    });
    chk?.addEventListener("change", () => {
      state.showFavorites = !!chk.checked;
      localStorage.setItem("tp2v_show_favorites", state.showFavorites ? "1" : "0");
      applyBucketTabs();
      renderJobs(jobsForActiveBucket());
    });
    document.addEventListener("click", (e) => {
      if (!pop || pop.classList.contains("hidden")) return;
      if (e.target.closest("#settingsPopover, #btnSettings")) return;
      pop.classList.add("hidden");
    });
  }

  function renderComfyQueue(q) {
    const info = $("#comfyQueueInfo");
    const list = $("#comfyQueueList");
    if (!q) {
      info.textContent = "Comfy 离线或不可达";
      list.innerHTML = "";
      return;
    }
    const rc = q.running_count || 0;
    const pc = q.pending_count || 0;
    info.textContent = `执行中 ${rc} · 等待 ${pc}`;
    list.innerHTML = "";
    const items = [
      ...(q.running || []).map((x) => ({ ...x, _state: "running" })),
      ...(q.pending || []).map((x) => ({ ...x, _state: "pending" })),
    ];
    if (!items.length) {
      list.innerHTML = `<div class="empty-hint" style="min-height:36px;font-size:0.8rem">引擎队列空闲</div>`;
      return;
    }
    items.forEach((it) => {
      const el = document.createElement("div");
      el.className = "comfy-q-item";
      const label = it._state === "running" ? "执行中" : "等待";
      const title = escapeHtml(it.prompt || it.filename_prefix || it.prompt_id || "");
      const meta = [it.size, it.length ? `${it.length}f` : "", it.filename_prefix]
        .filter(Boolean)
        .join(" · ");
      el.innerHTML = `
        <span class="badge ${it._state === "running" ? "running" : "queued"}">${label}</span>
        <span class="q-title" title="${title}">${title || "(无提示词)"}</span>
        <span class="job-meta">${escapeHtml(meta)}</span>
        ${
          it._state === "pending"
            ? `<button type="button" class="btn-ghost btn-danger-text" data-del-prompt="${it.prompt_id}">移除</button>`
            : ""
        }
      `;
      el.querySelector("[data-del-prompt]")?.addEventListener("click", async () => {
        try {
          const next = await api("/api/comfy/queue/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ prompt_ids: [it.prompt_id] }),
          });
          renderComfyQueue(next);
          refreshComfy();
        } catch (err) {
          alert("移除失败: " + err.message);
        }
      });
      list.appendChild(el);
    });
  }

  async function refreshComfyQueue() {
    try {
      const q = await api("/api/comfy/queue");
      renderComfyQueue(q);
    } catch {
      renderComfyQueue(null);
    }
  }

  $("#btnComfyInterrupt").addEventListener("click", async () => {
    if (!confirm("中断 Comfy 当前正在执行的任务？")) return;
    try {
      const q = await api("/api/comfy/interrupt", { method: "POST" });
      renderComfyQueue(q);
      await refreshComfy();
    } catch (err) {
      alert("中断失败: " + err.message);
    }
  });
  $("#btnComfyClear").addEventListener("click", async () => {
    if (!confirm("清空 Comfy 所有等待中的任务？（不影响当前正在执行的一条）")) return;
    try {
      const q = await api("/api/comfy/queue/clear", { method: "POST" });
      renderComfyQueue(q);
      await refreshComfy();
    } catch (err) {
      alert("清空失败: " + err.message);
    }
  });
  $("#btnComfyFlush").addEventListener("click", async () => {
    if (!confirm("中断当前并清空全部等待？这会丢掉 Comfy 引擎队列里的任务。")) return;
    try {
      const q = await api("/api/comfy/interrupt_and_clear", { method: "POST" });
      renderComfyQueue(q);
      await refreshComfy();
    } catch (err) {
      alert("操作失败: " + err.message);
    }
  });

  let detailJobId = null;
  let detailFrames = [];
  let detailFramePos = 0;

  function detailFrameList(job) {
    if (Array.isArray(job.frame_images) && job.frame_images.length) {
      return job.frame_images.map((f) => ({
        index: f.index,
        url: f.url,
      }));
    }
    if (job.image_url) {
      return [{ index: 0, url: job.image_url }];
    }
    return [];
  }

  function renderDetailFrame() {
    const img = $("#jobDetailImage");
    const empty = $("#jobDetailImageEmpty");
    const meta = $("#jobDetailImageMeta");
    const prev = $("#jobDetailPrev");
    const next = $("#jobDetailNext");
    const total = detailFrames.length;
    if (!total) {
      img.removeAttribute("src");
      img.style.display = "none";
      empty.style.display = "flex";
      img.onclick = null;
      meta.classList.add("hidden");
      meta.textContent = "";
      prev.classList.add("hidden");
      next.classList.add("hidden");
      return;
    }
    detailFramePos = Math.max(0, Math.min(total - 1, detailFramePos));
    const cur = detailFrames[detailFramePos];
    img.src = cur.url;
    img.style.display = "block";
    empty.style.display = "none";
    img.onclick = () => openLightbox(cur.url);
    meta.textContent = `${detailFramePos + 1}/${total}`;
    meta.classList.remove("hidden");
    const multi = total > 1;
    prev.classList.toggle("hidden", !multi);
    next.classList.toggle("hidden", !multi);
    prev.disabled = detailFramePos <= 0;
    next.disabled = detailFramePos >= total - 1;
  }

  function openJobDetail(job, opts = {}) {
    detailJobId = job.id;
    $("#jobDetailTitle").textContent = job.title || "任务详情";
    const reasonBox = $("#jobDetailReasonBox");
    const reasonEl = $("#jobDetailReason");
    if (job.status === "cancelled" || job.status === "error") {
      reasonBox.classList.remove("hidden");
      reasonEl.textContent =
        job.cancel_reason || job.error || job.detail || "（无详细原因）";
    } else {
      reasonBox.classList.add("hidden");
      reasonEl.textContent = "";
    }
    detailFrames = detailFrameList(job);
    detailFramePos = 0;
    renderDetailFrame();
    if (Array.isArray(job.prompts) && job.prompts.length > 1) {
      $("#jobDetailPrompt").textContent = job.prompts
        .map((p, i) => `【视频 ${i + 1}】\n${p || "（空）"}`)
        .join("\n\n");
    } else {
      $("#jobDetailPrompt").textContent = job.prompt || "（空）";
    }
    const retryBtn = $("#jobDetailRetry");
    if (job.can_retry) {
      retryBtn.classList.remove("hidden");
    } else {
      retryBtn.classList.add("hidden");
    }
    $("#jobDetail").classList.remove("hidden");
    if (opts.focusReason && !reasonBox.classList.contains("hidden")) {
      reasonBox.scrollIntoView({ block: "nearest" });
    }
  }

  function closeJobDetail() {
    $("#jobDetail").classList.add("hidden");
    detailJobId = null;
    detailFrames = [];
    detailFramePos = 0;
  }

  $("#jobDetailPrev").addEventListener("click", (e) => {
    e.stopPropagation();
    if (detailFramePos <= 0) return;
    detailFramePos -= 1;
    renderDetailFrame();
  });
  $("#jobDetailNext").addEventListener("click", (e) => {
    e.stopPropagation();
    if (detailFramePos >= detailFrames.length - 1) return;
    detailFramePos += 1;
    renderDetailFrame();
  });
  $("#jobDetailClose").addEventListener("click", closeJobDetail);
  $("#jobDetail").addEventListener("click", (e) => {
    if (e.target.id === "jobDetail") closeJobDetail();
  });
  $("#jobDetailRetry").addEventListener("click", async () => {
    if (!detailJobId) return;
    const btn = $("#jobDetailRetry");
    btn.disabled = true;
    try {
      await api(`/api/jobs/${detailJobId}/retry`, { method: "POST" });
      closeJobDetail();
      await refreshJobs();
    } catch (err) {
      alert("重新执行失败: " + err.message);
    } finally {
      btn.disabled = false;
    }
  });

  async function refreshComfy() {
    const el = $("#comfyStatus");
    try {
      const data = await api("/api/health/comfy");
      const q = data.queue || {};
      const qText =
        data.ok && (q.running || q.pending)
          ? ` · 队列 ${q.running || 0}/${q.pending || 0}`
          : "";
      if (data.ok) {
        el.textContent = `Sulphur 在线${qText}`;
        el.className = "comfy-status ok";
        el.title = data.message || data.comfy_url || "";
      } else {
        el.textContent = "Sulphur 离线";
        el.className = "comfy-status bad";
        el.title = data.message || "";
      }
    } catch {
      el.textContent = "Sulphur 未知";
      el.className = "comfy-status bad";
    }
  }

  // ---- splitters ----
  function initSplitters() {
    const lr = $("#splitLR");
    const tb = $("#splitTB");
    const savedL = localStorage.getItem("tp2v_left");
    const savedT = localStorage.getItem("tp2v_top");
    if (savedL) lr.style.setProperty("--left", savedL);
    if (savedT) tb.style.setProperty("--top", savedT);

    drag($("#vSplitter"), (dx, _dy, start) => {
      const total = lr.getBoundingClientRect().width;
      const next = Math.min(80, Math.max(30, ((start.left + dx) / total) * 100));
      const val = `${next}%`;
      lr.style.setProperty("--left", val);
      localStorage.setItem("tp2v_left", val);
    }, () => ({ left: $("#leftPane").getBoundingClientRect().width }));

    drag($("#hSplitter"), (_dx, dy, start) => {
      const total = tb.getBoundingClientRect().height;
      const next = Math.min(75, Math.max(20, ((start.top + dy) / total) * 100));
      const val = `${next}%`;
      tb.style.setProperty("--top", val);
      localStorage.setItem("tp2v_top", val);
    }, () => ({ top: $("#playerPane").getBoundingClientRect().height }));
  }

  function drag(handle, onMove, getStart) {
    handle.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      handle.setPointerCapture(e.pointerId);
      const origin = { x: e.clientX, y: e.clientY, ...getStart() };
      const move = (ev) => onMove(ev.clientX - origin.x, ev.clientY - origin.y, origin);
      const up = () => {
        handle.releasePointerCapture(e.pointerId);
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
    });
  }

  // boot
  initSplitters();
  initSettings();
  renderLongPrompts($("#segmentCount").value);
  refreshComfy();
  refreshComfyQueue();
  refreshJobs();
  state.pollTimer = setInterval(() => {
    refreshJobs();
    refreshComfy();
    refreshComfyQueue();
  }, 2000);
})();
