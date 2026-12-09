/* 长幅图纸残件补扫前端逻辑（无第三方依赖）。 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const els = {
    residualInput: $("residual-input"),
    residualName: $("residual-name"),
    btnUploadResidual: $("btn-upload-residual"),
    btnReset: $("btn-reset"),
    residualStatus: $("residual-status"),

    rescanCard: $("rescan-card"),
    residualMeta: $("residual-meta"),
    startRow: $("start-row"),
    startRowHint: $("start-row-hint"),
    rescanInput: $("rescan-input"),
    rescanName: $("rescan-name"),
    btnUploadRescan: $("btn-upload-rescan"),
    rescanStatus: $("rescan-status"),

    resultCard: $("result-card"),
    resultLink: $("result-link"),
    btnPreviewResult: $("btn-preview-result"),
    resultPreviewWrap: $("result-preview-wrap"),
    resultPreview: $("result-preview"),
  };

  let residualFile = null;
  let rescanFile = null;

  // ------------------------------------------------------------------ //
  // 通用请求
  // ------------------------------------------------------------------ //
  async function postForm(url, form) {
    const resp = await fetch(url, { method: "POST", body: form });
    let payload = null;
    try {
      payload = await resp.json();
    } catch (e) {
      payload = { ok: false, category: "bad_request", message: `服务返回无法解析（HTTP ${resp.status}）` };
    }
    return { ok: resp.ok && payload.ok !== false, payload };
  }

  function setStatus(node, kind, text) {
    node.className = "status " + kind;
    node.textContent = text;
  }

  // ------------------------------------------------------------------ //
  // 状态渲染
  // ------------------------------------------------------------------ //
  function renderState(state) {
    if (!state) return;

    if (state.stage === "awaiting_rescan") {
      els.rescanCard.classList.remove("hidden");
      els.resultCard.classList.add("hidden");
      const nextRow = state.next_row;
      els.residualMeta.innerHTML = "";
      const items = [
        ["原图尺寸（IHDR）", `${state.width} × ${state.height} 像素`],
        ["残件保留行数", `${state.kept_rows} 行（第 1 ～ ${state.kept_rows} 行）`],
        ["尚缺行数", `${state.missing_rows} 行`],
        ["第一条要补扫的行", `第 ${nextRow} 行`],
        ["通过 CRC 的 IDAT 块", `${state.idat_verified} 个`],
      ];
      for (const [k, v] of items) {
        const div = document.createElement("div");
        div.className = "meta-item";
        div.innerHTML = `<span class="meta-key"></span><span class="meta-val"></span>`;
        div.querySelector(".meta-key").textContent = k;
        div.querySelector(".meta-val").textContent = v;
        els.residualMeta.appendChild(div);
      }
      els.startRow.value = nextRow;
      els.startRowHint.textContent = `应填 ${nextRow}（残件保留 ${state.kept_rows} 行后的第一行）`;
      setStatus(els.residualStatus, "ok",
        `残件可用：已保留前 ${state.kept_rows} 行，第一条要补扫的是第 ${nextRow} 行。`);
      if (state.last_rescan_error) {
        setStatus(els.rescanStatus, "error",
          `第 ${state.rescan_attempts} 次补扫失败：${state.last_rescan_error} 可换图重试。`);
      } else {
        setStatus(els.rescanStatus, "idle", "等待补扫。");
      }
    } else if (state.stage === "complete") {
      els.rescanCard.classList.remove("hidden");
      els.resultCard.classList.remove("hidden");
      setStatus(els.rescanStatus, "ok",
        `补扫核验通过：第 ${state.rescan_start} 行起共 ${state.rescan_rows} 行，` +
        `与残件保留的 ${state.kept_rows} 行拼接完成。`);
      setStatus(els.residualStatus, "ok", "残件处理完成。");
    } else if (state.stage === "terminal_error") {
      els.rescanCard.classList.add("hidden");
      els.resultCard.classList.add("hidden");
      setStatus(els.residualStatus, "error", state.message || "残件不可用。");
    } else {
      els.rescanCard.classList.add("hidden");
      els.resultCard.classList.add("hidden");
      setStatus(els.residualStatus, "idle", "尚未上传残件。");
    }
  }

  // ------------------------------------------------------------------ //
  // 第一步：残件
  // ------------------------------------------------------------------ //
  els.residualInput.addEventListener("change", () => {
    residualFile = els.residualInput.files[0] || null;
    els.residualName.textContent = residualFile ? residualFile.name : "未选择文件";
    els.btnUploadResidual.disabled = !residualFile;
  });

  els.btnUploadResidual.addEventListener("click", async () => {
    if (!residualFile) return;
    els.btnUploadResidual.disabled = true;
    setStatus(els.residualStatus, "idle", "正在上传并解析残件……");
    const form = new FormData();
    form.append("residual", residualFile, residualFile.name);
    try {
      const { payload } = await postForm("/api/residual", form);
      if (payload.state) renderState(payload.state);
      if (payload.ok) {
        setStatus(els.residualStatus, "ok", payload.message);
      } else {
        setStatus(els.residualStatus, "error", payload.message);
      }
    } catch (err) {
      setStatus(els.residualStatus, "error", `上传失败：${err.message || err}`);
    } finally {
      els.btnUploadResidual.disabled = !residualFile;
    }
  });

  els.btnReset.addEventListener("click", async () => {
    try {
      const resp = await fetch("/api/reset", { method: "POST" });
      const payload = await resp.json();
      renderState(payload);
    } catch (err) {
      setStatus(els.residualStatus, "error", `重置失败：${err.message || err}`);
    }
    els.residualInput.value = "";
    els.rescanInput.value = "";
    residualFile = rescanFile = null;
    els.residualName.textContent = "未选择文件";
    els.rescanName.textContent = "未选择文件";
    els.btnUploadResidual.disabled = true;
    els.btnUploadRescan.disabled = true;
    els.resultPreviewWrap.classList.add("hidden");
  });

  // ------------------------------------------------------------------ //
  // 第二步：补扫
  // ------------------------------------------------------------------ //
  els.rescanInput.addEventListener("change", () => {
    rescanFile = els.rescanInput.files[0] || null;
    els.rescanName.textContent = rescanFile ? rescanFile.name : "未选择文件";
    els.btnUploadRescan.disabled = !rescanFile;
  });

  els.btnUploadRescan.addEventListener("click", async () => {
    if (!rescanFile) return;
    const startRow = els.startRow.value;
    els.btnUploadRescan.disabled = true;
    setStatus(els.rescanStatus, "idle", "正在整图核验补扫 PNG……");
    const form = new FormData();
    form.append("rescan", rescanFile, rescanFile.name);
    form.append("start_row", startRow);
    try {
      const { payload } = await postForm("/api/rescan", form);
      if (payload.state) renderState(payload.state);
      if (payload.ok) {
        setStatus(els.rescanStatus, "ok", payload.message);
      } else {
        setStatus(els.rescanStatus, "error",
          `补扫失败：${payload.message} 可更换补扫图后重试，残件无需重传。`);
      }
    } catch (err) {
      setStatus(els.rescanStatus, "error", `补扫请求失败：${err.message || err}`);
    } finally {
      els.btnUploadRescan.disabled = !rescanFile;
    }
  });

  // ------------------------------------------------------------------ //
  // 第三步：预览
  // ------------------------------------------------------------------ //
  els.btnPreviewResult.addEventListener("click", () => {
    const url = "/api/result?t=" + Date.now();
    els.resultPreview.src = url;
    els.resultPreviewWrap.classList.remove("hidden");
  });

  // 页面加载时恢复当前会话状态（刷新页面不丢任务）
  async function refreshState() {
    try {
      const resp = await fetch("/api/state");
      const state = await resp.json();
      renderState(state);
    } catch (err) {
      console.warn("状态查询失败", err);
    }
  }
  refreshState();
})();
