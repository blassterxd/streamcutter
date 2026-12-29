/* StreamCutter — клиентская логика интерфейса */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const state = {
    settings: {},
    mode: "vod",
    jobId: null,
    logCount: 0,
    pollTimer: null,
    history: [],
    filter: "",
    sort: "newest",
    selected: new Set(),
    feedback: {},
    feedbackSummary: null,
    exportTemplates: {},
    localFileId: "",
    localFileName: "",
    localUploading: false,
    localUploadSeq: 0,
    drafts: [],
    candidates: [],
    selectedWindow: null,
    watch: [],
  };

  // ------------------------------------------------------------------
  // Утилиты
  // ------------------------------------------------------------------
  function toast(message, type = "info", ms = 4500) {
    const box = $("#toasts");
    if (!box) return;
    const el = document.createElement("div");
    el.className = "toast" + (type !== "info" ? " " + type : "");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(() => el.remove(), ms);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, options);
    let data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      throw new Error((data && data.error) || `Ошибка сервера (HTTP ${res.status})`);
    }
    return data;
  }

  function postJson(url, body) {
    return api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, "0")}`;
  }

  function fmtElapsed(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    if (s < 60) return `${s} с`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    if (m < 60) return `${m} мин ${String(r).padStart(2, "0")} с`;
    const h = Math.floor(m / 60);
    return `${h} ч ${String(m % 60).padStart(2, "0")} мин`;
  }

  function fmtDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace("T", " ");
    return d.toLocaleDateString("ru-RU", { day: "numeric", month: "short", year: "numeric" }) +
      " " + d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  }

  function truncate(text, n) {
    const s = String(text || "");
    return s.length > n ? s.slice(0, n - 1).trimEnd() + "…" : s;
  }

  function setSelectValue(sel, value, customLabel) {
    if (!sel) return;
    const str = String(value ?? "");
    if (!Array.from(sel.options).some((o) => o.value === str)) {
      const opt = document.createElement("option");
      opt.value = str;
      opt.textContent = customLabel || str;
      sel.appendChild(opt);
    }
    sel.value = str;
  }

  // ------------------------------------------------------------------
  // Вкладки
  // ------------------------------------------------------------------
  function switchTab(name) {
    const target = ["cut", "results", "settings", "help"].includes(name) ? name : "cut";
    $$(".tab-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === target));
    $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === "tab-" + target));
    if (target === "results") loadHistory().catch((e) => toast(e.message, "err"));
    if (target === "settings") loadSettings().catch((e) => toast(e.message, "err"));
    if (target === "cut") checkEnv().catch(() => {});
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function bindTabs() {
    $$(".tab-btn").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
    document.addEventListener("click", (e) => {
      const goto = e.target.closest("[data-goto]");
      if (goto) switchTab(goto.dataset.goto);
    });
  }

  // ------------------------------------------------------------------
  // Режим нарезки
  // ------------------------------------------------------------------
  function updateModeFields() {
    if (state.mode !== "vod") {
      state.selectedWindow = null;
      state.candidates = [];
      const panel = $("#run-candidates-panel");
      if (panel) { panel.classList.add("hidden"); panel.innerHTML = ""; }
    }
    $$(".mode-fields").forEach((el) => {
      const modes = (el.dataset.for || "").split(/\s+/);
      el.classList.toggle("hidden", !modes.includes(state.mode));
    });
    $$(".mode-card").forEach((card) => card.classList.toggle("selected", card.dataset.mode === state.mode));
    // При смене режима пересчитываем видимость полей формы:
    // для длинных видео общий счётчик клипов скрыт — есть свой «Количество роликов».
    applyModeSubtitlesDefault();
    updateRunVisibility();
  }

  function applyModeSubtitlesDefault() {
    const subsEl = $("#run-subtitles-enabled");
    if (!subsEl) return;
    // Для длинных роликов автосубтитры по умолчанию выключены;
    // пользователь может включить их вручную.
    if (state.mode === "long") {
      subsEl.checked = false;
      return;
    }
    subsEl.checked = state.settings ? !!state.settings.subtitles_enabled : true;
  }

  function bindModeCards() {
    $$(".mode-card").forEach((card) => {
      card.addEventListener("click", () => {
        const nextMode = card.dataset.mode;
        if (state.mode === nextMode) return;
        state.mode = nextMode;
        updateModeFields();
      });
    });
  }

  function updateRunVisibility() {
    const vertical = $("#run-format").value === "vertical";
    $("#run-vertical-wrap").classList.toggle("hidden", !vertical);
    const censor = $("#run-censor-enabled").checked;
    $("#run-censor-mode-wrap").classList.toggle("hidden", !censor);
    const keepWrap = $("#run-donation-keep-wrap");
    if (keepWrap) keepWrap.classList.toggle("hidden", $("#run-donation-mode").value !== "cut");
    // Для длинных видео и локального файла своё поле «Количество роликов».
    const countWrap = $("#run-count-wrap");
    if (countWrap) countWrap.classList.toggle("hidden", state.mode === "long" || state.mode === "local");
    const draftWrap = $("#run-draft-wrap");
    if (draftWrap) draftWrap.classList.remove("hidden");
  }

  function resetVodSelect() {
    const sel = $("#run-vod");
    if (!sel) return;
    sel.innerHTML = "";
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "Последний VOD (авто)";
    sel.appendChild(opt);
    const hint = $("#run-vod-hint");
    if (hint) hint.textContent = "Введите канал Twitch и нажмите «Показать стримы», чтобы выбрать конкретный стрим.";
  }

  async function loadVods() {
    const input = $("#run-channel");
    const channel = input ? input.value.trim() : "";
    const btn = $("#load-vods-btn");
    const sel = $("#run-vod");
    const hint = $("#run-vod-hint");
    if (btn && btn.disabled) return;
    if (!channel) {
      toast("Сначала введите канал Twitch", "warn");
      if (input) input.focus();
      return;
    }
    if (!sel) return;
    const keep = sel.value;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Загружаю…";
    }
    if (hint) hint.textContent = "Загружаю список стримов канала " + channel + "…";
    try {
      const data = await api("/api/vods?channel=" + encodeURIComponent(channel));
      const items = data.items || [];
      sel.innerHTML = "";
      const auto = document.createElement("option");
      auto.value = "";
      auto.textContent = items.length ? "Последний VOD (авто)" : "Сохранённых VOD не найдено";
      sel.appendChild(auto);
      items.forEach((v) => {
        const opt = document.createElement("option");
        opt.value = String(v.id);
        const date = v.created_at ? fmtDate(v.created_at) : "";
        const dur = v.length_seconds ? fmtDur(v.length_seconds) : "";
        opt.textContent = [date, v.title || ("VOD " + v.id), dur].filter(Boolean).join(" • ");
        opt.dataset.title = v.title || "";
        opt.dataset.date = date;
        sel.appendChild(opt);
      });
      if (items.some((v) => String(v.id) === keep)) sel.value = keep;
      else sel.value = "";
      if (hint) {
        hint.textContent = items.length
          ? `Найдено стримов: ${items.length}. Если не выбирать — берётся последний сохранённый.`
          : "У канала нет сохранённых стримов (VOD).";
      }
      if (!items.length) toast("У канала нет сохранённых VOD", "warn");
    } catch (e) {
      if (hint) hint.textContent = "Не удалось загрузить список: " + e.message;
      toast(e.message, "err");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Показать стримы";
      }
    }
  }

  function resetCandidates() {
    state.candidates = [];
    state.selectedWindow = null;
    const panel = $("#run-candidates-panel");
    if (panel) { panel.classList.add("hidden"); panel.innerHTML = ""; }
    const hint = $("#run-candidates-hint");
    if (hint) hint.textContent = "Сначала покажу кандидатов с оценкой и причинами — можно выбрать один момент вручную.";
  }

  function renderCandidates(data) {
    const panel = $("#run-candidates-panel");
    const hint = $("#run-candidates-hint");
    if (!panel) return;
    panel.innerHTML = "";
    const items = Array.isArray(data.candidates) ? data.candidates : [];
    if (!items.length) {
      panel.classList.remove("hidden");
      const empty = document.createElement("div");
      empty.className = "draft-hint muted";
      empty.textContent = "Подходящих моментов по чату не найдено — попробуйте другой VOD или глубину анализа.";
      panel.appendChild(empty);
      return;
    }
    panel.classList.remove("hidden");
    if (hint) hint.textContent = `Найдено кандидатов: ${items.length}. Нажмите «Выбрать», чтобы сделать только этот момент.`;
    items.forEach((cand) => {
      const card = document.createElement("div");
      card.className = "candidate-card";
      const main = document.createElement("div");
      main.className = "candidate-main";
      const time = document.createElement("div");
      time.className = "candidate-time";
      const score = cand.score !== null && cand.score !== undefined ? ` · счёт ${Math.round(Number(cand.score))}` : "";
      time.textContent = `${fmtTsInput(cand.start)}–${fmtTsInput(cand.end)} · ${fmtDur(cand.duration)}${score}`;
      const reasons = document.createElement("div");
      reasons.className = "candidate-reasons";
      reasons.textContent = (cand.reasons || []).join(" • ") || "Момент выбран по активности чата";
      if (cand.top_phrase) reasons.textContent += ` · «${cand.top_phrase}»`;
      main.append(time, reasons);
      const actions = document.createElement("div");
      actions.className = "candidate-actions";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm";
      btn.textContent = state.selectedWindow && state.selectedWindow.index === cand.index ? "Выбран" : "Выбрать";
      btn.addEventListener("click", () => {
        const same = state.selectedWindow && state.selectedWindow.index === cand.index;
        state.selectedWindow = same ? null : { start: cand.start, end: cand.end, index: cand.index };
        $$(".candidate-card", panel).forEach((el) => el.classList.remove("selected"));
        $$(".candidate-actions .btn", panel).forEach((b) => { b.textContent = "Выбрать"; });
        if (!same) {
          card.classList.add("selected");
          btn.textContent = "Выбран";
          if (hint) hint.textContent = `Выбран момент ${fmtTsInput(cand.start)}–${fmtTsInput(cand.end)}. Запуск сделает только его.`;
        } else if (hint) {
          hint.textContent = `Кандидатов: ${items.length}. Выбор снят — приложение подберёт моменты автоматически.`;
        }
      });
      actions.appendChild(btn);
      card.append(main, actions);
      panel.appendChild(card);
    });
  }

  function renderWatch() {
    const box = $("#watch-list");
    if (!box) return;
    box.innerHTML = "";
    (state.watch || []).forEach((item) => {
      const row = document.createElement("div");
      row.className = "watch-item";
      const info = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = item.channel || "";
      const meta = document.createElement("div");
      meta.className = "muted small";
      meta.textContent = item.last_checked ? `Проверен: ${item.last_checked}` : "Ещё не проверялся";
      info.append(title, meta);
      const news = (item.new_vods || []);
      if (news.length) {
        const newBox = document.createElement("div");
        newBox.className = "muted small";
        news.slice(0, 3).forEach((v) => {
          const link = document.createElement("a");
          link.href = v.url || "#";
          link.target = "_blank";
          link.rel = "noopener";
          link.textContent = v.title || ("VOD " + v.id);
          const badge = document.createElement("span");
          badge.className = "new-badge";
          badge.textContent = "новый";
          const line = document.createElement("div");
          line.append(badge, document.createTextNode(" "), link);
          newBox.appendChild(line);
        });
        info.appendChild(newBox);
      } else if (item.last_error) {
        const err = document.createElement("div");
        err.className = "muted small";
        err.textContent = "Ошибка: " + item.last_error;
        info.appendChild(err);
      }
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn btn-sm btn-ghost";
      del.textContent = "Убрать";
      del.addEventListener("click", async () => {
        try {
          const resp = await api(`/api/watch/${encodeURIComponent(item.channel)}`, { method: "DELETE" });
          state.watch = resp.channels || [];
          renderWatch();
        } catch (e) { toast(e.message, "err"); }
      });
      row.append(info, del);
      box.appendChild(row);
    });
  }

  async function loadWatch() {
    try {
      const data = await api("/api/watch");
      state.watch = data.channels || [];
      renderWatch();
    } catch (e) { /* не критично */ }
  }

  async function addWatchChannel() {
    const input = $("#watch-channel");
    const value = input ? input.value.trim() : "";
    if (!value) { toast("Введите логин канала Twitch", "warn"); return; }
    try {
      const resp = await postJson("/api/watch", { channel: value });
      state.watch = resp.channels || [];
      if (input) input.value = "";
      renderWatch();
      toast("Канал добавлен в отслеживание", "ok");
    } catch (e) { toast(e.message, "err"); }
  }

  async function checkWatchChannels() {
    const btn = $("#watch-check-btn");
    const status = $("#watch-status");
    if (btn) { btn.disabled = true; btn.textContent = "Проверяю…"; }
    if (status) status.textContent = "Проверяю последние VOD…";
    try {
      const resp = await postJson("/api/watch/check", {});
      state.watch = resp.channels || [];
      renderWatch();
      const fresh = state.watch.reduce((sum, x) => sum + ((x.new_vods || []).length), 0);
      if (status) status.textContent = `Проверено каналов: ${state.watch.length}, новых VOD: ${fresh}`;
      toast(fresh ? `Найдено новых VOD: ${fresh}` : "Новых VOD нет", fresh ? "ok" : "info", 2600);
    } catch (e) {
      if (status) status.textContent = e.message;
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Проверить новые VOD"; }
    }
  }

  async function loadCandidates() {
    const btn = $("#run-candidates-btn");
    const hint = $("#run-candidates-hint");
    const channel = $("#run-channel")?.value.trim() || "";
    const vodSel = $("#run-vod");
    if (!channel) {
      toast("Сначала введите канал Twitch", "warn");
      $("#run-channel")?.focus();
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = "Анализирую чат…"; }
    if (hint) hint.textContent = "Загружаю чат и ищу лучшие моменты…";
    try {
      const payload = { channel, video_id: vodSel?.value || "", count: 8 };
      const data = await postJson("/api/candidates", payload);
      state.candidates = data.candidates || [];
      state.selectedWindow = null;
      renderCandidates(data);
    } catch (e) {
      if (hint) hint.textContent = e.message;
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Показать лучшие моменты"; }
    }
  }

  function applyRunDefaults(s) {
    if (!s) return;
    const channel = $("#run-channel");
    if (channel && !channel.value) channel.value = s.twitch_channel || "";

    setSelectValue($("#run-count"), s.clip_count ?? 5, "Клипов: " + (s.clip_count ?? 5));

    const hours = Number(s.analysis_hours) || 0;
    const analysisLabel = hours > 0 ? `Последние ${hours} ч` : "Весь VOD";
    setSelectValue($("#run-analysis"), hours, analysisLabel);

    const longMin = s.long_minutes === null || s.long_minutes === undefined || s.long_minutes === ""
      ? 0 : Number(s.long_minutes);
    setSelectValue($("#run-long-minutes"), longMin, longMin === 0 ? "Авто — по активности чата" : longMin + " мин");

    const longCnt = s.long_count === null || s.long_count === undefined || s.long_count === ""
      ? 0 : Number(s.long_count);
    setSelectValue($("#run-long-count"), longCnt, longCnt === 0 ? "Авто — сколько найдётся подходящих тем" : longCnt + " роликов");

    setSelectValue($("#run-format"), s.format || "source");
    setSelectValue($("#run-vertical-mode"), s.vertical_mode || "blur");
    setSelectValue($("#run-donation-mode"), s.donation_mode || "cut");
    setSelectValue($("#run-censor-mode"), s.censor_mode || "mute");

    $("#run-censor-enabled").checked = !!s.censor_enabled;
    $("#run-cut-pauses").checked = !!s.cut_pauses;
    const subsEl = $("#run-subtitles-enabled");
    if (subsEl) subsEl.checked = state.mode === "long" ? false : !!s.subtitles_enabled;
    const keepInt = $("#run-donation-keep-interesting");
    if (keepInt) keepInt.checked = s.donation_keep_interesting !== false;
    const shortsEl = $("#run-shorts");
    if (shortsEl) shortsEl.checked = s.make_shorts !== false;
    updateRunVisibility();
  }

  function buildJobPayload() {
    const payload = {
      mode: state.mode,
      clip_count: Number($("#run-count").value),
      format: $("#run-format").value,
      vertical_mode: $("#run-vertical-mode").value,
      censor_enabled: $("#run-censor-enabled").checked,
      censor_mode: $("#run-censor-mode").value,
      cut_pauses: $("#run-cut-pauses").checked,
      subtitles_enabled: $("#run-subtitles-enabled").checked,
      donation_mode: $("#run-donation-mode").value,
      donation_keep_interesting: $("#run-donation-keep-interesting").checked,
      analysis_hours: Number($("#run-analysis").value),
    };
    if (state.mode === "clips" || state.mode === "vod" || state.mode === "long") {
      payload.channel = $("#run-channel").value.trim();
    }
    if (state.mode === "vod" || state.mode === "long") {
      const vodSel = $("#run-vod");
      if (vodSel && vodSel.value) payload.video_id = vodSel.value;
    }
    if (state.mode === "vod" && state.selectedWindow) {
      payload.selected_window = { start: state.selectedWindow.start, end: state.selectedWindow.end };
    }
    if (state.mode === "clips") payload.period = $("#run-period").value;
    if (state.mode === "long") {
      payload.long_minutes = Number($("#run-long-minutes").value);
      payload.long_count = Number($("#run-long-count").value);
      const draftEl = $("#run-draft");
      payload.draft = draftEl ? draftEl.checked : false;
      const shortsEl = $("#run-shorts");
      payload.make_shorts = shortsEl ? shortsEl.checked : true;
    }
    if (state.mode === "url") payload.url = $("#run-url").value.trim();
    if (state.mode === "local") {
      payload.file_id = state.localFileId || "";
      payload.name = state.localFileName || "";
      payload.long_minutes = Number($("#run-long-minutes").value);
      payload.long_count = Number($("#run-long-count").value);
      const draftEl = $("#run-draft");
      payload.draft = draftEl ? draftEl.checked : false;
      const shortsEl = $("#run-shorts");
      payload.make_shorts = shortsEl ? shortsEl.checked : true;
    }
    return payload;
  }

  async function uploadLocalFile(fileArg) {
    const input = $("#run-local-file");
    const hint = $("#run-local-hint");
    const file = fileArg || (input && input.files && input.files[0]);
    if (!file) {
      state.localFileId = "";
      state.localFileName = "";
      return;
    }
    const seq = (state.localUploadSeq = (state.localUploadSeq || 0) + 1);
    state.localUploading = true;
    state.localFileId = "";
    state.localFileName = "";
    const fingerprint = `${file.name}|${file.size}|${file.lastModified || 0}`;
    if (hint) hint.textContent = `Подготовка загрузки «${file.name}»…`;
    try {
      const init = await postJson("/api/local/upload/init", { name: file.name, size: file.size, fingerprint });
      if (state.localUploadSeq !== seq) return;
      const uploadId = init.upload_id;
      const chunkSize = Number(init.chunk_size || 8 * 1024 * 1024);
      let offset = Number(init.uploaded_bytes || 0);
      if (offset > 0 && hint) {
        hint.textContent = `Докачиваю «${file.name}» с ${fmtBytes(offset)} из ${fmtBytes(file.size)}…`;
      }
      while (offset < file.size) {
        if (state.localUploadSeq !== seq) return;
        const end = Math.min(file.size, offset + chunkSize);
        const fd = new FormData();
        fd.append("offset", String(offset));
        fd.append("chunk", file.slice(offset, end), file.name);
        const chunkResp = await api(`/api/local/upload/chunk/${encodeURIComponent(uploadId)}`, { method: "POST", body: fd });
        offset = Number(chunkResp.received ?? end);
        if (hint) {
          const pct = Math.min(100, Math.floor(offset * 100 / file.size));
          hint.textContent = `Загружаю «${file.name}»… ${pct}% (${fmtBytes(offset)} / ${fmtBytes(file.size)})`;
        }
      }
      if (state.localUploadSeq !== seq) return;
      const resp = await postJson(`/api/local/upload/complete/${encodeURIComponent(uploadId)}`, {});
      state.localFileId = resp.file_id;
      state.localFileName = resp.name || file.name;
      if (hint) {
        hint.textContent = `Загружено: ${state.localFileName} · ${fmtDur(resp.duration)} · ${fmtBytes(resp.size_bytes)}`;
      }
      toast("Видеофайл загружен", "ok", 2200);
    } catch (e) {
      if (state.localUploadSeq !== seq) return;
      state.localFileId = "";
      state.localFileName = "";
      if (hint) hint.textContent = "Ошибка загрузки: " + e.message + ". Выберите тот же файл снова, чтобы докачать.";
      toast(e.message, "err");
    } finally {
      if (state.localUploadSeq === seq) state.localUploading = false;
    }
  }

  async function startRun(ev) {
    ev.preventDefault();
    const payload = buildJobPayload();

    if ((payload.mode === "clips" || payload.mode === "vod" || payload.mode === "long") && !payload.channel) {
      toast("Укажите канал Twitch — например, stintik", "warn");
      $("#run-channel").focus();
      return;
    }
    if (payload.mode === "url" && !payload.url) {
      toast("Вставьте ссылку на клип, VOD или канал Twitch", "warn");
      $("#run-url").focus();
      return;
    }
    if (payload.mode === "local") {
      if (state.localUploading) {
        toast("Дождитесь окончания загрузки видеофайла", "warn");
        return;
      }
      if (!payload.file_id) {
        toast("Выберите локальный видеофайл", "warn");
        $("#run-local-file").focus();
        return;
      }
    }

    const btn = $("#run-btn");
    btn.disabled = true;
    try {
      hideDraftPanel();
      const resp = await postJson("/api/jobs", payload);
      state.jobId = resp.job_id;
      state.logCount = 0;
      localStorage.setItem("streamcutter.lastJob", resp.job_id);
      resetJobPanel();
      $("#job-panel").classList.remove("hidden");
      $("#job-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
      pollJob();
      refreshQueue();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  }

  function bindRunForm() {
    $("#run-form").addEventListener("submit", startRun);
    $("#run-format").addEventListener("change", updateRunVisibility);
    $("#run-censor-enabled").addEventListener("change", updateRunVisibility);
    $("#run-donation-mode").addEventListener("change", updateRunVisibility);
    const loadVodsBtn = $("#load-vods-btn");
    if (loadVodsBtn) loadVodsBtn.addEventListener("click", loadVods);
    const candidatesBtn = $("#run-candidates-btn");
    if (candidatesBtn) candidatesBtn.addEventListener("click", loadCandidates);
    const vodSel = $("#run-vod");
    if (vodSel) vodSel.addEventListener("change", resetCandidates);
    const localFile = $("#run-local-file");
    if (localFile) localFile.addEventListener("change", () => uploadLocalFile());
    const runForm = $("#run-form");
    if (runForm) {
      ["dragenter", "dragover"].forEach((evName) => {
        runForm.addEventListener(evName, (ev) => {
          if (!ev.dataTransfer || !Array.from(ev.dataTransfer.types || []).includes("Files")) return;
          ev.preventDefault();
          ev.dataTransfer.dropEffect = "copy";
          runForm.classList.add("drag-over");
        });
      });
      ["dragleave", "dragend"].forEach((evName) => {
        runForm.addEventListener(evName, (ev) => {
          if (ev.target === runForm || !runForm.contains(ev.relatedTarget)) runForm.classList.remove("drag-over");
        });
      });
      runForm.addEventListener("drop", (ev) => {
        if (!ev.dataTransfer || !ev.dataTransfer.files || !ev.dataTransfer.files.length) return;
        ev.preventDefault();
        runForm.classList.remove("drag-over");
        const file = ev.dataTransfer.files[0];
        state.mode = "local";
        updateModeFields();
        uploadLocalFile(file);
      });
    }
    const channelInput = $("#run-channel");
    if (channelInput) {
      let lastChannel = channelInput.value.trim();
      channelInput.addEventListener("input", () => {
        const value = channelInput.value.trim();
        if (value !== lastChannel) {
          lastChannel = value;
          resetVodSelect();
        }
      });
      channelInput.addEventListener("change", () => {
        const value = channelInput.value.trim();
        if (value && (state.mode === "vod" || state.mode === "long")) {
          loadVods().catch(() => {});
        }
      });
    }
    $("#job-cancel").addEventListener("click", async () => {
      if (!state.jobId) return;
      try {
        await postJson(`/api/jobs/${state.jobId}/cancel`, {});
        $("#job-cancel").disabled = true;
        toast("Отмена запрошена — задача остановится после текущего шага", "warn");
      } catch (e) {
        toast(e.message, "err");
      }
    });
  }

  // ------------------------------------------------------------------
  // Задача: панель, опрос, журнал
  // ------------------------------------------------------------------
  function resetJobPanel() {
    $("#job-stage").textContent = "Запуск…";
    $("#job-pct").textContent = "0%";
    $("#job-bar").style.width = "0%";
    $("#job-status-label").textContent = "В очереди";
    $("#job-elapsed").textContent = "";
    $("#job-log").innerHTML = "";
    const summary = $("#job-summary");
    summary.className = "job-summary hidden";
    summary.innerHTML = "";
    const cancel = $("#job-cancel");
    cancel.disabled = false;
    cancel.classList.remove("hidden");
  }

  function addLogLine(entry) {
    const logEl = $("#job-log");
    const line = document.createElement("span");
    line.className = "log-line log-" + (entry.level || "info");
    const time = document.createElement("span");
    time.className = "log-time";
    time.textContent = entry.time || "";
    line.appendChild(time);
    line.appendChild(document.createTextNode(entry.msg || ""));
    logEl.appendChild(line);
  }

  const STATUS_LABEL = {
    queued: "В очереди",
    running: "Выполняется",
    done: "Готово",
    error: "Ошибка",
    cancelled: "Отменено",
  };

  function renderJob(job) {
    const pct = Math.max(0, Math.min(100, Number(job.progress) || 0));
    $("#job-stage").textContent = job.stage || "…";
    $("#job-pct").textContent = pct + "%";
    $("#job-bar").style.width = pct + "%";
    $("#job-status-label").textContent = STATUS_LABEL[job.status] || job.status || "";

    if (job.started_at) {
      const end = job.finished_at || (Date.now() / 1000);
      $("#job-elapsed").textContent = "Прошло: " + fmtElapsed(end - job.started_at);
    }

    const logs = job.logs || [];
    if (logs.length) {
      const logEl = $("#job-log");
      const nearBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 70;
      logs.forEach(addLogLine);
      if (nearBottom) logEl.scrollTop = logEl.scrollHeight;
    }
    state.logCount = typeof job.log_count === "number" ? job.log_count : state.logCount + logs.length;
  }

  async function pollJob() {
    if (!state.jobId) return;
    const jobId = state.jobId;
    try {
      const job = await api(`/api/jobs/${jobId}?since=${state.logCount}`);
      if (jobId !== state.jobId) return;
      renderJob(job);
      if (["done", "error", "cancelled"].includes(job.status)) {
        finishJob(job);
        return;
      }
      state.pollTimer = setTimeout(pollJob, 850);
    } catch (e) {
      if (String(e.message).includes("не найдена")) {
        finishJob({ status: "error", error: "Задача не найдена — возможно, приложение перезапускалось", logs: [] });
        return;
      }
      state.pollTimer = setTimeout(pollJob, 2200);
    }
  }

  function finishJob(job) {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    state.jobId = null;
    localStorage.removeItem("streamcutter.lastJob");
    const cancel = $("#job-cancel");
    cancel.classList.add("hidden");
    $("#run-btn").disabled = false;

    const summary = $("#job-summary");
    summary.innerHTML = "";
    const results = job.results || [];
    const isDraftResult = job.status === "done" && results.length > 0 && results.every((r) => r && r.draft);
    if (isDraftResult) {
      summary.className = "job-summary";
      const span = document.createElement("span");
      span.textContent = `Черновик готов: ${results.length} ролик(ов). Проверьте название, границы и кадр обложки ниже.`;
      summary.appendChild(span);
      summary.classList.remove("hidden");
      showDraftPanel(results);
      refreshQueue();
      toast("Черновик готов — проверьте ролики", "ok");
      return;
    }
    let text = "";
    let cls = "job-summary";
    let showResultsBtn = false;

    if (job.status === "done") {
      if (job.kind === "shorts") {
        text = "Вертикальные Shorts готовы.";
        showResultsBtn = true;
      } else {
        text = results.length
          ? `Готово! Клипов создано: ${results.length}.`
          : "Задача завершена, но клипы не были созданы.";
        showResultsBtn = results.length > 0;
      }
      toast(text, "ok");
    } else if (job.status === "cancelled") {
      cls += " cancel";
      text = results.length
        ? `Задача отменена. Успело сохраниться клипов: ${results.length}.`
        : "Задача отменена.";
      showResultsBtn = results.length > 0;
      toast(text, "warn");
    } else {
      cls += " error";
      text = "Ошибка: " + (job.error || "неизвестная ошибка");
      toast("Задача завершилась с ошибкой", "err");
    }

    summary.className = cls;
    const span = document.createElement("span");
    span.textContent = text;
    summary.appendChild(span);
    if (showResultsBtn) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm btn-primary";
      btn.textContent = "Открыть результаты";
      btn.addEventListener("click", () => switchTab("results"));
      summary.appendChild(btn);
    }
    summary.classList.remove("hidden");
    loadHistory().catch(() => {});
    refreshQueue();
  }

  async function resumeLastJob() {
    const jobId = localStorage.getItem("streamcutter.lastJob");
    if (!jobId) return;
    try {
      const job = await api(`/api/jobs/${jobId}?since=0`);
      if (job.status === "running" || job.status === "queued") {
        state.jobId = jobId;
        state.logCount = 0;
        resetJobPanel();
        $("#job-panel").classList.remove("hidden");
        renderJob(job);
        pollJob();
      } else {
        localStorage.removeItem("streamcutter.lastJob");
      }
    } catch (e) {
      localStorage.removeItem("streamcutter.lastJob");
    }
  }

  // ------------------------------------------------------------------
  // Настройки
  // ------------------------------------------------------------------
  function settingField(key) {
    return $(`#settings-form [data-setting="${key}"]`);
  }

  function fillSettingsForm(s) {
    $$("#settings-form [data-setting]").forEach((el) => {
      const key = el.dataset.setting;
      if (el.type === "checkbox") {
        el.checked = !!s[key];
        return;
      }
      const value = s[key] ?? "";
      if (el.tagName === "SELECT") {
        setSelectValue(el, value);
      } else {
        el.value = value;
      }
    });
  }

  function collectSettingsForm() {
    const data = {};
    $$("#settings-form [data-setting]").forEach((el) => {
      const key = el.dataset.setting;
      if (el.type === "checkbox") data[key] = el.checked;
      else if (el.dataset.type === "number") data[key] = Number(el.value);
      else data[key] = el.value;
    });
    return data;
  }

  async function loadSettings() {
    const s = await api("/api/settings");
    state.settings = s;
    fillSettingsForm(s);
    applyRunDefaults(s);
    return s;
  }

  async function saveSettings() {
    const btn = $("#settings-save");
    const status = $("#settings-status");
    btn.disabled = true;
    status.textContent = "";
    try {
      const resp = await postJson("/api/settings", collectSettingsForm());
      state.settings = resp.settings;
      fillSettingsForm(resp.settings);
      applyRunDefaults(resp.settings);
      const now = new Date().toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      status.textContent = "Сохранено в " + now;
      toast("Настройки сохранены", "ok");
      checkEnv().catch(() => {});
      setTimeout(() => {
        if (status.textContent.startsWith("Сохранено")) status.textContent = "";
      }, 6000);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
    }
  }

  function llmFormPayload() {
    return {
      llm_enabled: settingField("llm_enabled").checked,
      llm_autodetect: settingField("llm_autodetect").checked,
      llm_base_url: settingField("llm_base_url").value.trim(),
      llm_api_key: settingField("llm_api_key").value.trim(),
      llm_model: settingField("llm_model").value.trim(),
    };
  }

  function showLlmResult(html, cls) {
    const box = $("#llm-check-result");
    box.innerHTML = "";
    html.forEach((line) => {
      const div = document.createElement("div");
      div.className = cls || "tr-source";
      div.textContent = line;
      box.append(div);
    });
    box.classList.remove("hidden");
  }

  async function discoverLocalLLM() {
    const btn = $("#llm-discover-btn");
    btn.disabled = true;
    btn.textContent = "Ищу…";
    try {
      const res = await api("/api/llm/discover");
      if (!res.found) {
        showLlmResult([
          "Локальная LLM не найдена.",
          "Запустите Ollama или LM Studio и повторите поиск. Проверялись 127.0.0.1:11434 и 127.0.0.1:1234.",
        ]);
        toast("Локальная LLM не найдена", "warn");
        return;
      }
      settingField("llm_base_url").value = res.base_url || "";
      settingField("llm_model").value = res.model || "";
      if (!settingField("llm_enabled").checked) settingField("llm_enabled").checked = true;
      const extra = (res.models || []).length > 1 ? " · модели: " + res.models.slice(0, 6).join(", ") : "";
      showLlmResult([
        `Найдено: ${res.provider} · ${res.base_url}`,
        `Модель: ${res.model}${extra}`,
        "Поля подставлены — нажмите «Сохранить настройки».",
      ], "tr-title");
      toast(`Найдено: ${res.provider} (${res.model})`, "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Найти локальную LLM";
    }
  }

  async function checkLLM() {
    const btn = $("#llm-check-btn");
    btn.disabled = true;
    btn.textContent = "Проверяю…";
    try {
      const resp = await postJson("/api/llm/check", llmFormPayload());
      showLlmResult([
        `Подключение работает: ${resp.provider}`,
        `${resp.base_url} · модель ${resp.model} · ${resp.latency_ms} мс`,
        `Ответ модели: ${resp.reply}`,
      ]);
      toast("LLM отвечает", "ok");
    } catch (e) {
      // postJson бросает Error с текстом ответа сервера; показываем и в блоке, и в тосте.
      showLlmResult(["Проверка не удалась", e.message], "tr-source");
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Проверить подключение";
    }
  }

  async function testTitle() {
    const btn = $("#test-title-btn");
    const box = $("#test-title-result");
    btn.disabled = true;
    btn.textContent = "Генерирую…";
    try {
      const payload = {
        llm_enabled: settingField("llm_enabled").checked,
        llm_base_url: settingField("llm_base_url").value.trim(),
        llm_api_key: settingField("llm_api_key").value.trim(),
        llm_model: settingField("llm_model").value.trim(),
        censor_extra_words: settingField("censor_extra_words").value,
      };
      const resp = await postJson("/api/test_title", payload);
      const b = resp.bundle || {};
      box.innerHTML = "";
      const title = document.createElement("div");
      title.className = "tr-title";
      title.textContent = b.title || "(пусто)";
      const desc = document.createElement("div");
      desc.className = "tr-desc";
      desc.textContent = b.description || "";
      const tags = document.createElement("div");
      tags.className = "tr-tags";
      tags.textContent = (b.hashtags || []).join(" ");
      const src = document.createElement("div");
      src.className = "tr-source";
      src.textContent = b.source === "llm"
        ? "Источник: LLM"
        : "Источник: офлайн-шаблон (LLM выключена или недоступна — подробности в журнале задачи)";
      box.append(title, desc, tags, src);
      box.classList.remove("hidden");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "Проверить заголовок";
    }
  }

  function bindSettings() {
    $("#settings-save").addEventListener("click", saveSettings);
    $("#test-title-btn").addEventListener("click", testTitle);
    $("#llm-discover-btn").addEventListener("click", discoverLocalLLM);
    $("#llm-check-btn").addEventListener("click", checkLLM);
  }

  // ------------------------------------------------------------------
  // Окружение (чипы в шапке)
  // ------------------------------------------------------------------
  function setChip(el, text, cls, title) {
    if (!el) return;
    el.textContent = text;
    el.classList.remove("ok", "warn", "err");
    if (cls === "ok" || cls === "warn" || cls === "err") el.classList.add(cls);
    el.title = title || "";
  }

  async function checkEnv() {
    const data = await api("/api/check");
    setChip($("#chip-ffmpeg"),
      data.ffmpeg.ok ? "ffmpeg: готов" : "ffmpeg: не найден",
      data.ffmpeg.ok ? "ok" : "err", data.ffmpeg.path || "Запустите install.bat");
    setChip($("#chip-stt"),
      data.stt.ok ? `речь: ${data.stt.model}` : `речь: ${data.stt.model} (скачается при запуске)`,
      data.stt.ok ? "ok" : "warn", data.stt.path || "");
    setChip($("#chip-twitch"),
      data.twitch.ok ? `Twitch: доступен (${data.twitch.latency_ms} мс)` : "Twitch: недоступен",
      data.twitch.ok ? "ok" : "err", data.twitch.error || "");
    if (!data.llm.enabled) {
      setChip($("#chip-llm"), "LLM: выключена", "", "Заголовки по офлайн-шаблонам");
    } else if (data.llm.configured) {
      setChip($("#chip-llm"), "LLM: настроена", "ok", "");
    } else {
      setChip($("#chip-llm"), "LLM: без ключа — шаблоны", "warn", "Укажите API-ключ в настройках");
    }
    const gpu = data.gpu || {};
    const sttDev = gpu.stt_device || "auto";
    const encSet = gpu.encoder_setting || "auto";
    const sttActive = sttDev !== "cpu" && gpu.stt_installed;
    const encActive = encSet !== "cpu" && gpu.encoder_ok;
    const gpuParts = [];
    if (sttActive) gpuParts.push(gpu.stt_model_ready ? "Whisper Vulkan" : "Whisper Vulkan (модель скачается)");
    if (encActive) gpuParts.push(String(gpu.encoder || "").replace("h264_", "").toUpperCase());
    if (gpuParts.length) {
      setChip($("#chip-gpu"), "GPU: " + gpuParts.join(" + "), "ok",
        "Ускорение включено. Изменить: Настройки → Ускорение на видеокарте");
    } else if (sttDev === "cpu" && encSet === "cpu") {
      setChip($("#chip-gpu"), "GPU: выключен (CPU)", "", "В настройках выбрано «Только CPU»");
    } else if (sttActive && !gpu.stt_model_ready) {
      setChip($("#chip-gpu"), "GPU: модель скачается при запуске", "warn", "");
    } else {
      setChip($("#chip-gpu"), "GPU: недоступен — CPU", "warn",
        "Не найден Vulkan-движок whisper.cpp или аппаратный энкодер");
    }
    const out = data.output_dir || "";
    if (out) {
      $("#output-path").textContent = out;
      $("#help-output-path").textContent = out;
      $("#footer-output").textContent = "Клипы: " + out;
    }
  }

  // ------------------------------------------------------------------
  // История и результаты
  // ------------------------------------------------------------------
  const KIND_LABEL = {
    chat: "Хайп", donation: "Донат", clip: "Клип",
    story: "История", reaction: "Реакция", topic: "Тема",
  };

  const FEEDBACK_REASONS = [
    ["", "Причина (необязательно)"],
    ["boring", "Скучно / много воды"],
    ["mid_sentence", "Начало с середины фразы"],
    ["low_chat", "Мало чата / реакции"],
    ["too_long", "Слишком растянуто"],
    ["bad_hook", "Слабый хук в начале"],
    ["good_hook", "Зацепило начало"],
    ["good_cut", "Удачные границы"],
  ];

  function buildRatingControls(recordId, initialRating, meta) {
    const wrap = document.createElement("div");
    wrap.className = "rating-controls";
    const select = document.createElement("select");
    select.className = "rating-reason";
    select.title = "Причина оценки помогает подстроить выбор моментов";
    FEEDBACK_REASONS.forEach(([value, label]) => {
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      select.appendChild(opt);
    });
    let rating = Number(initialRating) || 0;
    const up = document.createElement("button");
    up.type = "button";
    up.className = "btn btn-sm rating-btn rating-up";
    up.textContent = "Нравится";
    const down = document.createElement("button");
    down.type = "button";
    down.className = "btn btn-sm rating-btn rating-down";
    down.textContent = "Не нравится";
    function paint() {
      up.classList.toggle("active", rating > 0);
      down.classList.toggle("active", rating < 0);
      up.setAttribute("aria-pressed", rating > 0 ? "true" : "false");
      down.setAttribute("aria-pressed", rating < 0 ? "true" : "false");
    }
    async function submit(next) {
      const prev = rating;
      rating = rating === next ? 0 : next;
      const reasons = rating < 0 && select.value ? [select.value]
        : (rating > 0 && select.value ? [select.value] : (rating > 0 ? ["good"] : []));
      paint();
      try {
        const resp = await postJson("/api/feedback", {
          record_id: recordId,
          rating,
          reasons,
          title: meta && meta.title || "",
          channel: meta && meta.channel || "",
          mode: meta && meta.mode || "",
          features: (meta && meta.features) || undefined,
        });
        if (resp.feedback && resp.feedback.by_record) state.feedback = resp.feedback.by_record;
        if (resp.feedback) state.feedbackSummary = resp.feedback;
        const item = state.history.find((it) => it.id === recordId);
        if (item) item.rating = rating;
        toast(rating > 0 ? "Оценка: нравится — веса подстроены" : (rating < 0 ? "Оценка: не нравится — веса подстроены" : "Оценка снята"), "ok", 1800);
      } catch (e) {
        rating = prev;
        paint();
        toast(e.message, "err");
      }
    }
    up.addEventListener("click", () => submit(1));
    down.addEventListener("click", () => submit(-1));
    paint();
    wrap.append(up, down, select);
    return wrap;
  }

  function createResultCard(item) {
    const card = document.createElement("article");
    card.className = "result-card";

    const videoWrap = document.createElement("div");
    videoWrap.className = "result-video";
    if (item.exists && item.url) {
      const video = document.createElement("video");
      video.controls = true;
      video.preload = "metadata";
      video.playsInline = true;
      const poster = item.preview_url || item.thumbnail_url;
      if (poster) video.poster = poster;
      video.src = item.url;
      videoWrap.appendChild(video);
    } else {
      const ph = document.createElement("div");
      ph.className = "missing-ph";
      ph.textContent = "Файл не найден на диске";
      videoWrap.appendChild(ph);
    }

    const body = document.createElement("div");
    body.className = "result-body";

    const badges = document.createElement("div");
    badges.className = "badges";
    const kind = item.kind || "chat";
    const kindBadge = document.createElement("span");
    kindBadge.className = "badge kind-" + kind;
    kindBadge.textContent = KIND_LABEL[kind] || "Момент";
    badges.appendChild(kindBadge);
    const durBadge = document.createElement("span");
    durBadge.className = "badge";
    durBadge.textContent = fmtDur(item.duration);
    badges.appendChild(durBadge);
    if (item.mode === "long") {
      const longBadge = document.createElement("span");
      longBadge.className = "badge long";
      longBadge.textContent = "Длинное";
      badges.appendChild(longBadge);
    }
    if (item.format === "vertical") {
      const fmtBadge = document.createElement("span");
      fmtBadge.className = "badge";
      fmtBadge.textContent = "9:16";
      badges.appendChild(fmtBadge);
    }
    if (!item.exists) {
      const off = document.createElement("span");
      off.className = "badge off";
      off.textContent = "нет файла";
      badges.appendChild(off);
    }

    const title = document.createElement("h3");
    title.className = "result-title";
    title.textContent = item.title || "Без названия";

    body.append(badges, title);

    const titleVariants = Array.isArray(item.title_variants)
      ? item.title_variants.map((v) => String(v || "").trim()).filter(Boolean)
      : [];
    if (titleVariants.length > 1) {
      const variantsBox = document.createElement("div");
      variantsBox.className = "title-variants";
      const caption = document.createElement("span");
      caption.className = "title-variants-caption";
      caption.textContent = "Варианты названия:";
      variantsBox.appendChild(caption);
      titleVariants.slice(0, 3).forEach((variantText, idx) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "variant-chip" + (variantText === item.title ? " active" : "");
        chip.textContent = (idx + 1) + ". " + variantText;
        chip.title = "Скопировать этот вариант";
        chip.addEventListener("click", () => copyToClipboard(variantText, "Вариант названия скопирован"));
        variantsBox.appendChild(chip);
      });
      body.appendChild(variantsBox);
    }

    if (Array.isArray(item.shorts) && item.shorts.length) {
      const shortsBox = document.createElement("div");
      shortsBox.className = "shorts-list";
      const cap = document.createElement("span");
      cap.className = "shorts-caption";
      cap.textContent = "Вертикальные Shorts:";
      shortsBox.appendChild(cap);
      item.shorts.forEach((shortItem, idx) => {
        if (!shortItem || !shortItem.url) return;
        const row = document.createElement("div");
        row.className = "short-row";
        if (shortItem.preview_url) {
          const img = document.createElement("img");
          img.className = "short-thumb";
          img.src = shortItem.preview_url;
          img.alt = "Shorts " + (idx + 1);
          row.appendChild(img);
        }
        const info = document.createElement("div");
        info.className = "short-info";
        const t = document.createElement("strong");
        t.textContent = shortItem.title || ("Shorts " + (idx + 1));
        const meta = document.createElement("span");
        meta.textContent = fmtDur(shortItem.duration || 0) + " · 9:16";
        info.append(t, meta);
        const link = document.createElement("a");
        link.className = "btn btn-sm";
        link.href = shortItem.url;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = "Открыть";
        row.append(info, link);
        shortsBox.appendChild(row);
      });
      body.appendChild(shortsBox);
    }

    if (item.description) {
      const desc = document.createElement("p");
      desc.className = "result-desc";
      desc.textContent = item.description;
      body.appendChild(desc);
    }

    if (item.source_video && (item.source_video.url || item.source_video.title)) {
      const sv = item.source_video;
      const line = document.createElement("p");
      line.className = "result-desc";
      line.append(document.createTextNode("Оригинал на YouTube: "));
      if (sv.url) {
        const link = document.createElement("a");
        link.href = sv.url;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = sv.title || sv.url;
        line.appendChild(link);
      } else {
        line.append(document.createTextNode(sv.title));
      }
      if (sv.channel) line.append(document.createTextNode(" — " + sv.channel));
      body.appendChild(line);
    }

    if (Array.isArray(item.hashtags) && item.hashtags.length) {
      const tags = document.createElement("div");
      tags.className = "tags";
      item.hashtags.slice(0, 6).forEach((t) => {
        const tag = document.createElement("span");
        tag.className = "tag";
        tag.textContent = t;
        tags.appendChild(tag);
      });
      body.appendChild(tags);
    }

    const metaParts = [];
    if (item.channel_display) metaParts.push(item.channel_display);
    if (item.created_at) metaParts.push(fmtDate(item.created_at));
    if ((item.mode === "vod" || item.mode === "long") && item.source_title) {
      metaParts.push("VOD: «" + truncate(item.source_title, 48) + "»" + (item.vod_time ? ", " + item.vod_time : ""));
    } else if (item.mode === "clip") {
      metaParts.push("клип Twitch" + (item.source_title ? ": «" + truncate(item.source_title, 40) + "»" : ""));
    }
    if (item.title_source === "llm") metaParts.push("заголовок: LLM");
    else if (item.title_source === "fallback") metaParts.push("заголовок: шаблон");
    if (item.long && item.long.topic) metaParts.push("тема: " + truncate(item.long.topic, 46));
    if (item.long && item.long.wpm) metaParts.push("речь: ~" + Math.round(item.long.wpm) + " сл/мин");
    if (item.censor && item.censor.enabled) {
      const n = Number(item.censor.profane_words) || 0;
      metaParts.push(n > 0 ? `мат: обработано слов — ${n}` : "мат: не найден");
    }
    if (item.montage && item.montage.keep_ranges > 1) metaParts.push(`монтаж: ${item.montage.keep_ranges} фрагм.`);
    if (item.montage && item.montage.donations_cut) metaParts.push("донаты вырезаны");
    if (item.donations && item.donations.kept > 0) metaParts.push(`интересных донатов оставлено: ${item.donations.kept}`);
    if (item.subtitles && item.subtitles.burned) metaParts.push(`субтитры: ${item.subtitles.cues} репл.`);

    const meta = document.createElement("div");
    meta.className = "result-meta";
    meta.textContent = metaParts.join(" · ");
    body.appendChild(meta);

    const actions = document.createElement("div");
    actions.className = "result-actions";
    if (item.id) {
      const selWrap = document.createElement("label");
      selWrap.className = "result-select-wrap";
      const sel = document.createElement("input");
      sel.type = "checkbox";
      sel.className = "result-select";
      sel.dataset.id = item.id;
      sel.checked = state.selected.has(item.id);
      sel.addEventListener("change", () => {
        if (sel.checked) state.selected.add(item.id);
        else state.selected.delete(item.id);
      });
      selWrap.append(sel, document.createTextNode("Выбрать"));
      actions.appendChild(selWrap);
      actions.appendChild(buildRatingControls(
        item.id,
        item.rating || state.feedback[item.id] || 0,
        { title: item.title, channel: item.channel || item.channel_display, mode: item.mode, features: item.features },
      ));
    }

    if (item.exists) {
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn btn-sm";
      openBtn.textContent = "Открыть папку";
      openBtn.addEventListener("click", async () => {
        try {
          await postJson("/api/open", { path: item.file || "" });
        } catch (e) {
          toast(e.message, "err");
        }
      });
      actions.appendChild(openBtn);
    }

    if (item.exists && item.url) {
      const dl = document.createElement("a");
      dl.className = "btn btn-sm";
      dl.href = item.url;
      dl.download = (item.file || "clip.mp4").split("/").pop();
      dl.textContent = "Скачать";
      actions.appendChild(dl);
    }

    if (item.exists && item.preview_url) {
      const pv = document.createElement("a");
      pv.className = "btn btn-sm";
      pv.href = item.preview_url;
      pv.download = (item.preview || "preview.jpg").split("/").pop();
      pv.target = "_blank";
      pv.rel = "noopener";
      pv.textContent = "Превью 1280×720";
      actions.appendChild(pv);
    }

    if (item.exists && item.mode === "long" && item.preview_url) {
      const rebuildBtn = document.createElement("button");
      rebuildBtn.type = "button";
      rebuildBtn.className = "btn btn-sm btn-ghost";
      rebuildBtn.textContent = "Пересобрать превью";
      rebuildBtn.addEventListener("click", () => rebuildPreview(item, rebuildBtn));
      actions.appendChild(rebuildBtn);

      const variantsBtn = document.createElement("button");
      variantsBtn.type = "button";
      variantsBtn.className = "btn btn-sm btn-ghost";
      variantsBtn.textContent = "Варианты обложки";
      variantsBtn.addEventListener("click", () => showPreviewOptions(item, card, variantsBtn));
      actions.appendChild(variantsBtn);
    }

    if (item.exists && item.mode === "long") {
      const shortsBtn = document.createElement("button");
      shortsBtn.type = "button";
      shortsBtn.className = "btn btn-sm btn-ghost";
      shortsBtn.textContent = "Сделать Shorts";
      shortsBtn.addEventListener("click", () => startShorts(item));
      actions.appendChild(shortsBtn);
    }

    if (item.description_url) {
      const descLink = document.createElement("a");
      descLink.className = "btn btn-sm";
      descLink.href = item.description_url;
      descLink.download = (item.description_file || "description.txt").split("/").pop();
      descLink.target = "_blank";
      descLink.rel = "noopener";
      descLink.textContent = "Описание .txt";
      actions.appendChild(descLink);
    }

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-sm btn-ghost";
    copyBtn.textContent = "Копировать название";
    copyBtn.addEventListener("click", () => copyToClipboard(item.title || "", "Название скопировано"));
    actions.appendChild(copyBtn);

    if (item.id) {
      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-sm btn-ghost";
      editBtn.textContent = "Редактировать текст";
      editBtn.addEventListener("click", () => openEditForm(item, card));
      actions.appendChild(editBtn);
      const exportBtn = document.createElement("button");
      exportBtn.type = "button";
      exportBtn.className = "btn btn-sm";
      exportBtn.textContent = "Экспорт";
      exportBtn.title = "Скопировать видео, обложку, Shorts и метаданные в output/export";
      exportBtn.addEventListener("click", () => exportItem(item, exportBtn));
      actions.appendChild(exportBtn);
      const refBtn = document.createElement("button");
      refBtn.type = "button";
      refBtn.className = "btn btn-sm btn-ghost";
      refBtn.textContent = "В эталон";
      refBtn.title = "Отметить лучшие моменты этого ролика для проверки качества выбора";
      refBtn.addEventListener("click", async () => {
        const dur = Math.round(Number(item.duration) || 0);
        const raw = window.prompt(`Лучшие окна ролика в секундах (через запятую, например 60-100, 240-280). Длительность: ${dur} с`, "");
        if (!raw) return;
        const expected = [];
        raw.split(/[;,]/).forEach((part) => {
          const m = String(part).trim().match(/^(\d+(?:[.,]\d+)?)\s*[-–—]\s*(\d+(?:[.,]\d+)?)$/);
          if (m) expected.push([Number(m[1].replace(",", ".")), Number(m[2].replace(",", "."))]);
        });
        if (!expected.length) { toast("Формат: 60-100, 240-280", "warn"); return; }
        try {
          const res = await postJson(`/api/history/${encodeURIComponent(item.id)}/reference`, { expected });
          toast(`Добавлено в эталон: ${res.name} (наборов ${res.count})`, "ok", 3200);
          loadEvalReference();
        } catch (e) {
          toast(e.message, "err");
        }
      });
      actions.appendChild(refBtn);
    }

    if (item.description) {
      const copyDesc = document.createElement("button");
      copyDesc.type = "button";
      copyDesc.className = "btn btn-sm btn-ghost";
      copyDesc.textContent = "Копировать описание";
      copyDesc.addEventListener("click", () => copyToClipboard(item.description || "", "Описание скопировано"));
      actions.appendChild(copyDesc);
    }

    if (item.exists) {
      const renameBtn = document.createElement("button");
      renameBtn.type = "button";
      renameBtn.className = "btn btn-sm btn-ghost";
      renameBtn.textContent = "Переименовать файлы";
      renameBtn.title = "Переименовать видео, превью и описание под текущее название";
      renameBtn.addEventListener("click", () => renameItemFiles(item));
      actions.appendChild(renameBtn);
    }

    if (item.id) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-sm btn-ghost";
      delBtn.textContent = "Удалить из истории";
      delBtn.addEventListener("click", async () => {
        if (!window.confirm("Удалить запись из истории? Файл на диске не удаляется.")) return;
        try {
          await api("/api/history/" + encodeURIComponent(item.id), { method: "DELETE" });
          toast("Запись удалена из истории", "ok", 2200);
          await loadHistory();
        } catch (e) {
          toast(e.message, "err");
        }
      });
      actions.appendChild(delBtn);
      const delFilesBtn = document.createElement("button");
      delFilesBtn.type = "button";
      delFilesBtn.className = "btn btn-sm btn-ghost";
      delFilesBtn.textContent = "В корзину";
      delFilesBtn.title = "Переместить видео, обложки, описание и Shorts этого ролика в корзину (можно восстановить)";
      delFilesBtn.addEventListener("click", async () => {
        if (!window.confirm("Переместить ролик вместе с видео, обложками, описанием и Shorts в корзину? Его можно будет восстановить.")) return;
        try {
          const res = await api("/api/history/" + encodeURIComponent(item.id) + "/files", { method: "DELETE" });
          toast(`В корзину перемещено файлов: ${res.moved || 0}`, "ok", 2600);
          await loadHistory();
          await loadTrashInfo();
        } catch (e) {
          toast(e.message, "err");
        }
      });
      actions.appendChild(delFilesBtn);
    }

    body.appendChild(actions);
    card.append(videoWrap, body);
    return card;
  }

  // ------------------------------------------------------------------
  // Черновик перед рендером, обложки, Shorts, очередь
  // ------------------------------------------------------------------
  function fmtTsInput(sec) {
    const total = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
  }

  function parseTsInput(value) {
    const text = String(value || "").trim();
    if (!text) return NaN;
    if (/^\d+(?:\.\d+)?$/.test(text)) return Number(text);
    const parts = text.split(":").map((x) => Number(x));
    if (parts.some((x) => !Number.isFinite(x))) return NaN;
    if (parts.length === 2) return parts[0] * 60 + parts[1];
    if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
    return NaN;
  }

  function hideDraftPanel() {
    const panel = $("#draft-panel");
    if (panel) panel.classList.add("hidden");
    state.drafts = [];
  }

  function showDraftPanel(drafts, scroll = true) {
    state.drafts = Array.isArray(drafts) ? drafts : [];
    const panel = $("#draft-panel");
    const list = $("#draft-list");
    if (!panel || !list) return;
    list.innerHTML = "";
    state.drafts.forEach((d, idx) => list.appendChild(renderDraftCard(d, idx)));
    if (!state.drafts.length) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    if (scroll) panel.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function loadSavedDrafts(showIfAny = true) {
    try {
      const data = await api("/api/drafts");
      const items = data.items || [];
      const badge = $("#saved-drafts-count");
      if (badge) badge.textContent = items.length ? String(items.length) : "";
      const btn = $("#saved-drafts-btn");
      if (btn) btn.classList.toggle("hidden", !items.length);
      if (items.length && showIfAny) showDraftPanel(items, true);
      if (!items.length && showIfAny) toast("Сохранённых черновиков нет", "info", 2200);
      return items;
    } catch (e) {
      return [];
    }
  }

  function openSavedDrafts() {
    loadSavedDrafts(true);
  }

  function renderDraftCard(d, idx) {
    const card = document.createElement("div");
    card.className = "draft-card";
    card._draft = d;
    if (d.video_url) {
      const video = document.createElement("video");
      video.className = "draft-video";
      video.controls = true;
      video.preload = "metadata";
      video.src = d.video_url;
      card.appendChild(video);
    }
    const head = document.createElement("div");
    head.className = "draft-card-head";
    const h3 = document.createElement("h3");
    h3.textContent = `Ролик ${d.index || idx + 1} · ${d.vod_time || ""} · ${fmtDur(d.duration || 0)}`;
    const headActions = document.createElement("div");
    headActions.className = "section-actions";
    if (d.draft_id) {
      const verBtn = document.createElement("button");
      verBtn.type = "button";
      verBtn.className = "btn btn-sm btn-ghost";
      verBtn.textContent = "Вернуть версию";
      verBtn.title = "Вернуть предыдущую сохранённую версию этого черновика";
      verBtn.addEventListener("click", () => restoreLatestDraftVersion(d, verBtn));
      headActions.appendChild(verBtn);
    }
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn btn-sm btn-ghost";
    remove.textContent = "Убрать";
    remove.addEventListener("click", () => {
      card.remove();
      if (!$("#draft-list").children.length) hideDraftPanel();
    });
    headActions.appendChild(remove);
    head.append(h3, headActions);
    card.appendChild(head);

    const grid = document.createElement("div");
    grid.className = "draft-grid";

    const titleField = document.createElement("label");
    titleField.className = "field";
    const titleSpan = document.createElement("span");
    titleSpan.textContent = "Название";
    const titleInput = document.createElement("input");
    titleInput.className = "draft-title";
    titleInput.type = "text";
    titleInput.value = d.title || "";
    titleInput.maxLength = 100;
    titleField.append(titleSpan, titleInput);
    grid.appendChild(titleField);

    const variants = Array.isArray(d.title_variants) ? d.title_variants.filter(Boolean) : [];
    if (variants.length > 1) {
      const vbox = document.createElement("div");
      vbox.className = "title-variants";
      const cap = document.createElement("span");
      cap.className = "title-variants-caption";
      cap.textContent = "Варианты названия (клик — подставить):";
      vbox.appendChild(cap);
      variants.slice(0, 3).forEach((v, vi) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "variant-chip" + (vi === 0 ? " active" : "");
        chip.textContent = (vi + 1) + ". " + v;
        chip.addEventListener("click", () => {
          titleInput.value = v;
          $$(".variant-chip", vbox).forEach((x) => x.classList.remove("active"));
          chip.classList.add("active");
        });
        vbox.appendChild(chip);
      });
      grid.appendChild(vbox);
    }

    const times = document.createElement("div");
    times.className = "draft-times";
    const startField = document.createElement("label");
    startField.className = "field field-sm";
    startField.innerHTML = `<span>Начало (VOD)</span>`;
    const startInput = document.createElement("input");
    startInput.className = "draft-start";
    startInput.type = "text";
    startInput.value = fmtTsInput(d.vod_start);
    startInput.placeholder = "20:45";
    startField.appendChild(startInput);
    const endField = document.createElement("label");
    endField.className = "field field-sm";
    endField.innerHTML = `<span>Конец (VOD)</span>`;
    const endInput = document.createElement("input");
    endInput.className = "draft-end";
    endInput.type = "text";
    endInput.value = fmtTsInput(d.vod_end);
    endInput.placeholder = "28:45";
    endField.appendChild(endInput);
    times.append(startField, endField);
    grid.appendChild(times);

    const minVod = Number.isFinite(Number(d.vod_min)) ? Number(d.vod_min) : 0;
    const maxVod = Math.max(Number.isFinite(Number(d.vod_max)) ? Number(d.vod_max) : Number(d.vod_end) + 600, minVod + 60);
    const timeline = document.createElement("div");
    timeline.className = "draft-timeline";
    const startSlider = document.createElement("input");
    startSlider.type = "range"; startSlider.min = String(minVod); startSlider.max = String(maxVod); startSlider.step = "1";
    const endSlider = document.createElement("input");
    endSlider.type = "range"; endSlider.min = String(minVod); endSlider.max = String(maxVod); endSlider.step = "1";
    const s0 = parseTsInput(startInput.value);
    const e0 = parseTsInput(endInput.value);
    startSlider.value = String(Number.isFinite(s0) ? Math.max(minVod, Math.min(maxVod, s0)) : minVod);
    endSlider.value = String(Number.isFinite(e0) ? Math.max(minVod, Math.min(maxVod, e0)) : maxVod);
    const startLabel = document.createElement("label");
    startLabel.textContent = "Таймлайн: начало";
    startLabel.appendChild(startSlider);
    const endLabel = document.createElement("label");
    endLabel.textContent = "Таймлайн: конец";
    endLabel.appendChild(endSlider);
    startSlider.addEventListener("input", () => {
      const eVal = parseTsInput(endInput.value);
      let value = Number(startSlider.value);
      const limit = Number.isFinite(eVal) ? eVal - 60 : maxVod - 60;
      if (value > limit) value = Math.max(minVod, limit);
      startSlider.value = String(value);
      startInput.value = fmtTsInput(value);
    });
    endSlider.addEventListener("input", () => {
      const sVal = parseTsInput(startInput.value);
      let value = Number(endSlider.value);
      const limit = (Number.isFinite(sVal) ? sVal : minVod) + 60;
      if (value < limit) value = Math.min(maxVod, limit);
      endSlider.value = String(value);
      endInput.value = fmtTsInput(value);
    });
    const syncSlidersFromText = () => {
      const sVal = parseTsInput(startInput.value);
      const eVal = parseTsInput(endInput.value);
      if (Number.isFinite(sVal)) startSlider.value = String(Math.max(minVod, Math.min(maxVod, sVal)));
      if (Number.isFinite(eVal)) endSlider.value = String(Math.max(minVod, Math.min(maxVod, eVal)));
    };
    startInput.addEventListener("change", syncSlidersFromText);
    endInput.addEventListener("change", syncSlidersFromText);
    timeline.append(startLabel, endLabel);
    grid.appendChild(timeline);

    const descField = document.createElement("label");
    descField.className = "field";
    const descSpan = document.createElement("span");
    descSpan.textContent = "Описание";
    const descInput = document.createElement("textarea");
    descInput.className = "draft-desc";
    descInput.rows = 2;
    descInput.value = d.description || "";
    descField.append(descSpan, descInput);
    grid.appendChild(descField);

    const hint = document.createElement("p");
    hint.className = "draft-hint muted";
    hint.textContent = `Доступный диапазон VOD: ${fmtTsInput(d.vod_min)}–${fmtTsInput(d.vod_max)} · минимум 8 минут`;
    card.appendChild(grid);
    card.appendChild(hint);

    const frames = Array.isArray(d.frame_options) ? d.frame_options : [];
    const savedFrameTime = Number(d.frame_time);
    const initialFrameTime = Number.isFinite(savedFrameTime) && savedFrameTime > 0
      ? savedFrameTime
      : (frames.length ? Number(frames[0].time) : NaN);
    card._frameTime = Number.isFinite(initialFrameTime) ? initialFrameTime : undefined;
    let frameInput = null;
    if (frames.length || card._frameTime !== undefined) {
      const frameBox = document.createElement("div");
      frameBox.className = "draft-frames";
      const cap = document.createElement("div");
      cap.className = "draft-subtitle";
      cap.textContent = "Кадр для обложки:";
      frameBox.appendChild(cap);
      const row = document.createElement("div");
      row.className = "draft-frame-row";
      frames.forEach((f, fi) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "frame-option" + (Math.abs(Number(f.time) - card._frameTime) < 0.05 ? " selected" : "");
        b.dataset.time = String(f.time);
        const img = document.createElement("img");
        img.src = f.url;
        img.alt = `Кадр ${fi + 1}`;
        const label = document.createElement("span");
        label.textContent = `Кадр ${fi + 1}`;
        b.append(img, label);
        b.addEventListener("click", () => {
          $$(".frame-option", row).forEach((x) => x.classList.remove("selected"));
          b.classList.add("selected");
          card._frameTime = Number(b.dataset.time);
          if (frameInput) frameInput.value = fmtTsInput(card._frameTime);
        });
        row.appendChild(b);
      });
      if (frames.length) frameBox.appendChild(row);
      const custom = document.createElement("label");
      custom.className = "draft-frame-custom";
      const customCap = document.createElement("span");
      customCap.className = "muted small";
      customCap.textContent = "Свой кадр (время внутри фрагмента, сек или мм:сс):";
      frameInput = document.createElement("input");
      frameInput.type = "text";
      frameInput.className = "draft-frame-time";
      frameInput.placeholder = "12:34";
      frameInput.value = card._frameTime !== undefined ? fmtTsInput(card._frameTime) : "";
      frameInput.addEventListener("change", () => {
        const parsed = parseTsInput(frameInput.value);
        if (Number.isFinite(parsed) && parsed >= 0) {
          card._frameTime = parsed;
          $$(".frame-option", row).forEach((x) => x.classList.toggle("selected", Math.abs(Number(x.dataset.time) - parsed) < 0.05));
        }
      });
      custom.append(customCap, frameInput);
      frameBox.appendChild(custom);
      card.appendChild(frameBox);
    }

    if (d.greeting_warning) {
      const warn = document.createElement("p");
      warn.className = "draft-hint greeting-warning";
      warn.textContent = "Внимание: фрагмент похож на приветствие в начале стрима — проверьте, есть ли в нём содержание.";
      card.appendChild(warn);
    }
    if (d.transcript_excerpt) {
      const det = document.createElement("details");
      det.className = "draft-transcript";
      const sm = document.createElement("summary");
      sm.textContent = "Фрагмент расшифровки";
      const pre = document.createElement("pre");
      pre.textContent = d.transcript_excerpt;
      det.append(sm, pre);
      card.appendChild(det);
    }
    if (Array.isArray(d.reasons) && d.reasons.length) {
      const reasons = document.createElement("p");
      reasons.className = "draft-hint muted";
      reasons.textContent = "Почему выбран момент: " + d.reasons.join(" • ");
      card.appendChild(reasons);
    }
    if (d.draft_id) {
      const ratingWrap = document.createElement("div");
      ratingWrap.className = "draft-rating";
      const cap = document.createElement("span");
      cap.className = "muted small";
      cap.textContent = "Оценка момента (влияет на будущий выбор):";
      ratingWrap.append(cap, buildRatingControls(
        d.draft_id,
        state.feedback[d.draft_id] || 0,
        { title: d.title, channel: d.channel, mode: "long", features: d.features },
      ));
      card.appendChild(ratingWrap);
    }
    return card;
  }

  function collectDraftPayload() {
    const cards = $$("#draft-list .draft-card");
    const payload = [];
    for (let i = 0; i < cards.length; i += 1) {
      const card = cards[i];
      const d = card._draft || {};
      const title = $(".draft-title", card)?.value.trim() || "";
      if (!title) {
        toast(`Ролик ${i + 1}: введите название`, "warn");
        return null;
      }
      const start = parseTsInput($(".draft-start", card)?.value);
      const end = parseTsInput($(".draft-end", card)?.value);
      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
        toast(`Ролик ${i + 1}: проверьте таймкоды начала и конца`, "warn");
        return null;
      }
      if (end - start < 60) {
        toast(`Ролик ${i + 1}: слишком короткий фрагмент`, "warn");
        return null;
      }
      let frameTime = card._frameTime;
      const frameInput = $(".draft-frame-time", card);
      if (frameInput && frameInput.value.trim()) {
        const parsedFrame = parseTsInput(frameInput.value);
        if (Number.isFinite(parsedFrame) && parsedFrame >= 0) frameTime = parsedFrame;
      }
      payload.push({
        draft_id: d.draft_id,
        title,
        description: $(".draft-desc", card)?.value.trim() || "",
        start,
        end,
        title_variants: Array.isArray(d.title_variants) ? d.title_variants : [title],
        frame_time: frameTime,
      });
    }
    if (!payload.length) {
      toast("Нет черновиков для рендера", "warn");
      return null;
    }
    return payload;
  }

  function shiftDraftTimes() {
    const input = $("#draft-bulk-shift");
    const shift = Number(String(input?.value || "").replace(",", "."));
    if (!Number.isFinite(shift) || shift === 0) {
      toast("Укажите сдвиг в секундах, например +30 или -15", "warn");
      return;
    }
    const cards = $$("#draft-list .draft-card");
    if (!cards.length) { toast("Нет черновиков", "warn"); return; }
    let changed = 0;
    cards.forEach((card) => {
      const d = card._draft || {};
      const startEl = $(".draft-start", card);
      const endEl = $(".draft-end", card);
      if (!startEl || !endEl) return;
      let start = parseTsInput(startEl.value);
      let end = parseTsInput(endEl.value);
      if (!Number.isFinite(start) || !Number.isFinite(end)) return;
      let ns = start + shift;
      let ne = end + shift;
      const minVod = Number.isFinite(Number(d.vod_min)) ? Number(d.vod_min) : 0;
      const maxVod = Number.isFinite(Number(d.vod_max)) ? Number(d.vod_max) : Infinity;
      if (ns < minVod) { ne += minVod - ns; ns = minVod; }
      if (ne > maxVod) { ns -= ne - maxVod; ne = maxVod; }
      if (ns < minVod) ns = minVod;
      if (ne - ns < 60) { toast(`Ролик ${d.index || ""}: не хватает места для сдвига`, "warn"); return; }
      startEl.value = fmtTsInput(ns);
      endEl.value = fmtTsInput(ne);
      changed += 1;
    });
    toast(changed ? `Границы сдвинуты на ${shift > 0 ? "+" : ""}${shift} с (${changed} черновиков)` : "Не удалось сдвинуть черновики", changed ? "ok" : "warn", 2600);
  }

  async function restoreLatestDraftVersion(d, btn) {
    if (!d || !d.draft_id) return;
    if (btn) btn.disabled = true;
    try {
      const data = await api(`/api/drafts/${d.draft_id}/versions`);
      const versions = data.versions || [];
      if (!versions.length) {
        toast("Сохранённых версий пока нет — сначала нажмите «Сохранить черновики»", "info", 3000);
        return;
      }
      const latest = versions[0];
      if (!window.confirm(`Вернуть предыдущую версию черновика (${latest.name})? Текущие правки будут заменены.`)) return;
      await postJson(`/api/drafts/${d.draft_id}/versions/${encodeURIComponent(latest.name)}/restore`, {});
      toast("Версия черновика восстановлена", "ok");
      const items = await loadSavedDrafts(false);
      if (items.length) showDraftPanel(items, false);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function applyBulkDrafts() {
    const title = $("#draft-bulk-title")?.value.trim() || "";
    const desc = $("#draft-bulk-desc")?.value.trim() || "";
    if (!title && !desc) {
      toast("Введите название или описание для массового применения", "warn");
      return;
    }
    $$("#draft-list .draft-card").forEach((card) => {
      if (title) {
        const el = $(".draft-title", card);
        if (el) el.value = title;
      }
      if (desc) {
        const el = $(".draft-desc", card);
        if (el) el.value = desc;
      }
    });
    toast("Применено ко всем черновикам", "ok", 2200);
  }

  async function saveDrafts() {
    const payload = collectDraftPayload();
    if (!payload) return;
    const btn = $("#draft-save-btn");
    if (btn) btn.disabled = true;
    try {
      const resp = await postJson("/api/drafts/save", { drafts: payload });
      toast(`Черновики сохранены на диск: ${resp.saved}`, "ok", 2200);
      loadSavedDrafts(false);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function submitDrafts() {
    const payload = collectDraftPayload();
    if (!payload) return;
    const btn = $("#draft-render-btn");
    if (btn) btn.disabled = true;
    try {
      await postJson("/api/drafts/save", { drafts: payload });
      const resp = await postJson("/api/drafts/render", { drafts: payload });
      state.jobId = resp.job_id;
      state.logCount = 0;
      localStorage.setItem("streamcutter.lastJob", resp.job_id);
      hideDraftPanel();
      resetJobPanel();
      $("#job-panel").classList.remove("hidden");
      $("#job-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
      pollJob();
      refreshQueue();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function rebuildPreview(item, btn) {
    if (!item.id) return;
    if (btn) { btn.disabled = true; btn.textContent = "Пересобираю…"; }
    try {
      await postJson(`/api/history/${encodeURIComponent(item.id)}/preview`, {});
      toast("Обложка пересобрана", "ok");
      await loadHistory();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Пересобрать превью"; }
    }
  }

  async function showPreviewOptions(item, card, btn) {
    if (!item.id) return;
    const existing = $(".preview-options", card);
    if (existing) { existing.remove(); return; }
    if (btn) { btn.disabled = true; btn.textContent = "Готовлю варианты…"; }
    try {
      const data = await postJson(`/api/history/${encodeURIComponent(item.id)}/preview/options`, {});
      const box = document.createElement("div");
      box.className = "preview-options";
      const cap = document.createElement("div");
      cap.className = "draft-subtitle";
      cap.textContent = "Варианты обложки — выберите кадр:";
      box.appendChild(cap);
      const row = document.createElement("div");
      row.className = "preview-options-row";
      (data.options || []).forEach((opt) => {
        const option = document.createElement("button");
        option.type = "button";
        option.className = "frame-option";
        const img = document.createElement("img");
        img.src = opt.url;
        img.alt = "Вариант " + opt.index;
        const label = document.createElement("span");
        label.textContent = "Вариант " + opt.index;
        option.append(img, label);
        option.addEventListener("click", async () => {
          try {
            await postJson(`/api/history/${encodeURIComponent(item.id)}/preview/apply`, { index: opt.index });
            toast("Обложка выбрана", "ok");
            await loadHistory();
          } catch (e) {
            toast(e.message, "err");
          }
        });
        row.appendChild(option);
      });
      box.appendChild(row);
      const body = $(".result-body", card);
      if (body) body.insertBefore(box, $(".result-actions", body));
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Варианты обложки"; }
    }
  }

  async function startShorts(item) {
    if (!item.id) return;
    try {
      const resp = await postJson(`/api/history/${encodeURIComponent(item.id)}/shorts`, {});
      state.jobId = resp.job_id;
      state.logCount = 0;
      localStorage.setItem("streamcutter.lastJob", resp.job_id);
      resetJobPanel();
      switchTab("cut");
      $("#job-panel").classList.remove("hidden");
      $("#job-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
      pollJob();
      refreshQueue();
      toast("Создаю вертикальные Shorts…", "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function renameItemFiles(item) {
    if (!item.id) return;
    if (!window.confirm("Переименовать видеофайлы и превью под текущее название?")) return;
    try {
      await postJson(`/api/history/${encodeURIComponent(item.id)}/rename`, {});
      toast("Файлы переименованы", "ok");
      await loadHistory();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function refreshQueue() {
    const panel = $("#queue-panel");
    const list = $("#queue-list");
    if (!panel || !list) return;
    try {
      const data = await api("/api/jobs");
      const jobs = (data.jobs || []).slice(0, 8);
      panel.classList.toggle("hidden", !jobs.length);
      list.innerHTML = "";
      const kindLabels = {
        clips: "Клипы", vod: "Хайлайты VOD", url: "Ссылка", long: "Длинные",
        local: "Локальный файл", draft_render: "Рендер черновика", shorts: "Shorts",
      };
      jobs.forEach((job) => {
        const row = document.createElement("div");
        row.className = "queue-item status-" + (job.status || "queued") + (job.paused ? " paused" : "");
        const info = document.createElement("div");
        info.className = "queue-info";
        const title = document.createElement("strong");
        const statusText = job.paused ? "На паузе" : (STATUS_LABEL[job.status] || job.status || "");
        title.textContent = (kindLabels[job.kind] || job.kind || "Задача") + " · " + statusText
          + (job.priority ? ` · приоритет ${job.priority > 0 ? "+" : ""}${job.priority}` : "");
        const sub = document.createElement("span");
        sub.textContent = (job.stage || "") + (job.progress ? " · " + job.progress + "%" : "");
        info.append(title, sub);
        row.appendChild(info);
        const actions = document.createElement("div");
        actions.className = "queue-actions";
        const act = async (url, body, okMsg) => {
          try {
            await postJson(url, body || {});
            if (okMsg) toast(okMsg, "ok", 1800);
            refreshQueue();
          } catch (e) {
            toast(e.message, "err");
          }
        };
        if (job.status === "queued" || job.status === "running") {
          const pauseBtn = document.createElement("button");
          pauseBtn.type = "button";
          pauseBtn.className = "btn btn-sm btn-ghost";
          pauseBtn.textContent = job.paused ? "Продолжить" : "Пауза";
          pauseBtn.title = job.status === "running" ? "Мягкая пауза: задача остановится после текущего шага" : "Поставить ожидающую задачу на паузу";
          pauseBtn.addEventListener("click", () => act(
            `/api/jobs/${job.id}/${job.paused ? "resume" : "pause"}`,
            {},
            job.paused ? "Задача продолжает работу" : (job.status === "running" ? "Пауза после текущего шага" : "Задача на паузе"),
          ));
          actions.appendChild(pauseBtn);
        }
        if (job.status === "queued") {
          const upBtn = document.createElement("button");
          upBtn.type = "button";
          upBtn.className = "btn btn-sm btn-ghost";
          upBtn.textContent = "Выше";
          upBtn.title = "Повысить приоритет в очереди";
          upBtn.addEventListener("click", () => act(`/api/jobs/${job.id}/priority`, { delta: 1 }));
          actions.appendChild(upBtn);
          const downBtn = document.createElement("button");
          downBtn.type = "button";
          downBtn.className = "btn btn-sm btn-ghost";
          downBtn.textContent = "Ниже";
          downBtn.title = "Понизить приоритет в очереди";
          downBtn.addEventListener("click", () => act(`/api/jobs/${job.id}/priority`, { delta: -1 }));
          actions.appendChild(downBtn);
        }
        if (job.status === "queued" || job.status === "running") {
          const cancel = document.createElement("button");
          cancel.type = "button";
          cancel.className = "btn btn-sm btn-ghost";
          cancel.textContent = "Отменить";
          cancel.addEventListener("click", async () => {
            try {
              await postJson(`/api/jobs/${job.id}/cancel`, {});
              refreshQueue();
            } catch (e) {
              toast(e.message, "err");
            }
          });
          actions.appendChild(cancel);
        }
        if (actions.children.length) row.appendChild(actions);
        list.appendChild(row);
      });
    } catch (e) {
      /* очередь не критична */
    }
  }

  function openEditForm(item, card) {
    const existing = $(".edit-form", card);
    if (existing) { existing.remove(); return; }
    const form = document.createElement("div");
    form.className = "edit-form card";
    const mkField = (label, value, multiline) => {
      const wrap = document.createElement("label");
      wrap.className = "field";
      const span = document.createElement("span");
      span.textContent = label;
      const input = document.createElement(multiline ? "textarea" : "input");
      if (multiline) input.rows = 3; else input.type = "text";
      input.value = value || "";
      wrap.append(span, input);
      return { wrap, input };
    };
    const titleF = mkField("Название", item.title, false);
    const descF = mkField("Описание", item.description, true);
    const variantsF = mkField("Варианты названия (по одному в строке)", (item.title_variants || []).join("\n"), true);
    const row = document.createElement("div");
    row.className = "section-actions";
    const save = document.createElement("button");
    save.type = "button"; save.className = "btn btn-sm btn-primary"; save.textContent = "Сохранить";
    const regen = document.createElement("button");
    regen.type = "button"; regen.className = "btn btn-sm"; regen.textContent = "Сгенерировать варианты";
    const cancel = document.createElement("button");
    cancel.type = "button"; cancel.className = "btn btn-sm btn-ghost"; cancel.textContent = "Закрыть";
    cancel.addEventListener("click", () => form.remove());
    const submit = async (regenerate) => {
      save.disabled = true; regen.disabled = true;
      try {
        const payload = {
          title: titleF.input.value.trim(),
          description: descF.input.value.trim(),
          title_variants: variantsF.input.value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean),
        };
        if (regenerate) payload.regenerate_variants = true;
        await postJson(`/api/history/${encodeURIComponent(item.id)}/edit`, payload);
        toast(regenerate ? "Варианты обновлены" : "Запись обновлена", "ok");
        await loadHistory();
      } catch (e) { toast(e.message, "err"); }
      finally { save.disabled = false; regen.disabled = false; }
    };
    save.addEventListener("click", () => submit(false));
    regen.addEventListener("click", () => submit(true));
    row.append(save, regen, cancel);
    form.append(titleF.wrap, descF.wrap, variantsF.wrap, row);
    const body = $(".result-body", card);
    if (body) body.appendChild(form);
  }

  function showEvalResult(result, prefix = "") {
    const el = $("#eval-summary");
    if (!el) return;
    const s = result && result.summary ? result.summary : {};
    const parts = (result && result.results ? result.results : []).map((r) => {
      if (r.error) return `${r.name}: ошибка (${r.error})`;
      return `${r.name}: IoU ${Number(r.avg_iou || 0).toFixed(2)}, recall ${Number(r.recall || 0).toFixed(2)}, F1 ${Number(r.f1 || 0).toFixed(2)}`;
    });
    el.textContent = `${prefix}Наборов: ${result.count || 0} · средний IoU ${Number(s.avg_iou || 0).toFixed(2)} · recall ${Number(s.recall || 0).toFixed(2)} · precision ${Number(s.precision || 0).toFixed(2)} · F1 ${Number(s.f1 || 0).toFixed(2)}`
      + (parts.length ? " — " + parts.join("; ") : "");
  }

  async function loadEvalReference() {
    try {
      const data = await api("/api/eval/reference");
      const el = $("#eval-summary");
      if (!el) return;
      if (!data.count) {
        el.textContent = "Эталон качества ещё не собран. Нажмите «Собрать эталон из готовых роликов» или добавьте ручной эталон через /api/eval/reference.";
        return;
      }
      const sets = data.sets || [];
      el.textContent = `Эталон: ${sets.length} набор(ов) — ` + sets.map((s) => `${s.name} (${Number(s.duration || 0).toFixed(0)} с, окон ${ (s.expected || []).length })`).join("; ")
        + ". Нажмите «Проверить качество выбора».";
    } catch (e) {
      const el = $("#eval-summary");
      if (el) el.textContent = "Не удалось загрузить эталон качества";
    }
  }

  async function buildEvalStarter() {
    const btn = $("#eval-build-btn");
    if (btn) { btn.disabled = true; btn.textContent = "Собираю…"; }
    try {
      const res = await postJson("/api/eval/build_starter", {});
      showEvalResult(res.evaluation, `Собрано из готовых роликов: ${res.built}. `);
      toast(`Эталон собран: ${res.built} набор(ов)`, "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Собрать эталон из готовых роликов"; }
    }
  }

  async function runEvalQuality() {
    const btn = $("#eval-run-btn");
    if (btn) { btn.disabled = true; btn.textContent = "Считаю…"; }
    try {
      const res = await postJson("/api/eval/run", {});
      if (!res.count) { toast("Сначала соберите эталон", "warn"); }
      showEvalResult(res);
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Проверить качество выбора"; }
    }
  }

  async function loadExportTemplates(fillForm = false) {
    try {
      const data = await api("/api/export/templates");
      state.exportTemplates = data.templates || {};
      const sel = $("#export-template");
      if (sel) {
        const current = sel.value;
        sel.innerHTML = "";
        const auto = document.createElement("option");
        auto.value = "";
        auto.textContent = "Авто (по каналу / default)";
        sel.appendChild(auto);
        (data.names || []).forEach((name) => {
          const opt = document.createElement("option");
          opt.value = name;
          opt.textContent = name;
          sel.appendChild(opt);
        });
        if ((data.names || []).includes(current)) sel.value = current;
      }
      if (fillForm) {
        const tpl = state.exportTemplates.default || { title: "{title}", description: "{description}\n\n{chapters}", tags: "{hashtags}" };
        const nameEl = $("#export-tpl-name");
        if (nameEl && !nameEl.value) nameEl.value = "default";
        if ($("#export-tpl-title") && !$("#export-tpl-title").value) $("#export-tpl-title").value = tpl.title || "{title}";
        if ($("#export-tpl-description") && !$("#export-tpl-description").value) $("#export-tpl-description").value = tpl.description || "";
        if ($("#export-tpl-tags") && !$("#export-tpl-tags").value) $("#export-tpl-tags").value = tpl.tags || "{hashtags}";
      }
    } catch (e) {
      /* шаблоны не критичны для запуска */
    }
  }

  async function saveExportTemplate() {
    const name = $("#export-tpl-name")?.value.trim() || "";
    const status = $("#export-tpl-status");
    if (!name) { toast("Укажите имя шаблона (например, имя канала)", "warn"); return; }
    try {
      const res = await postJson("/api/export/templates", {
        name,
        title: $("#export-tpl-title")?.value || "",
        description: $("#export-tpl-description")?.value || "",
        tags: $("#export-tpl-tags")?.value || "",
      });
      state.exportTemplates = res.templates || {};
      await loadExportTemplates(false);
      if (status) {
        status.textContent = `Шаблон «${name}» сохранён. Он подхватится для канала с таким именем.`;
        status.classList.remove("hidden");
      }
      toast("Шаблон экспорта сохранён", "ok", 2200);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function exportItem(item, btn) {
    if (!item.id) return;
    const template = $("#export-template")?.value || "";
    if (btn) { btn.disabled = true; btn.textContent = "Экспортирую…"; }
    try {
      const res = await postJson(`/api/history/${encodeURIComponent(item.id)}/export`, { template });
      toast(`Экспортировано: ${res.export_rel} · файлов ${res.files.length} · материалов ${res.items}`, "ok", 5200);
      loadDiskInfo();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Экспорт"; }
    }
  }

  async function bulkExportSelected() {
    const ids = Array.from(state.selected);
    if (!ids.length) { toast("Выберите ролики чекбоксами", "warn"); return; }
    const btn = $("#bulk-export-btn");
    if (btn) { btn.disabled = true; btn.textContent = `Экспортирую 0/${ids.length}…`; }
    const template = $("#export-template")?.value || "";
    let done = 0;
    let failed = 0;
    try {
      for (let i = 0; i < ids.length; i += 1) {
        if (btn) btn.textContent = `Экспортирую ${i + 1}/${ids.length}…`;
        try {
          await postJson(`/api/history/${encodeURIComponent(ids[i])}/export`, { template });
          done += 1;
        } catch (e) {
          failed += 1;
        }
      }
      toast(`Экспортировано роликов: ${done}${failed ? `, ошибок: ${failed}` : ""}`, failed ? "warn" : "ok", 5200);
      loadDiskInfo();
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Экспортировать выбранные"; }
    }
  }

  async function copyToClipboard(text, okMessage) {
    try {
      await navigator.clipboard.writeText(text || "");
      toast(okMessage || "Скопировано", "ok", 2200);
    } catch (e) {
      toast("Не удалось скопировать — браузер запретил доступ к буферу", "warn");
    }
  }

  function historyFiltersMatch(item) {
    const mode = $("#filter-mode")?.value || "";
    const channel = $("#filter-channel")?.value || "";
    const shortsOnly = !!$("#filter-shorts")?.checked;
    if (mode && String(item.mode || "").toLowerCase() !== mode) return false;
    if (channel && (item.channel_display || item.channel || "") !== channel) return false;
    if (shortsOnly && !(item.shorts || []).some((s) => s.exists !== false)) return false;
    return true;
  }

  function filteredHistory() {
    const items = state.history.filter((item) => (!state.filter || historyMatches(item, state.filter)) && historyFiltersMatch(item));
    const sort = $("#results-sort")?.value || state.sort || "newest";
    const ts = (it) => { const t = Date.parse(it.created_at || ""); return Number.isFinite(t) ? t : 0; };
    const arr = items.slice();
    if (sort === "oldest") arr.sort((a, b) => ts(a) - ts(b));
    else if (sort === "largest") arr.sort((a, b) => Number(b.size_bytes || 0) - Number(a.size_bytes || 0));
    else if (sort === "channel") arr.sort((a, b) => String(a.channel_display || a.channel || "").localeCompare(String(b.channel_display || b.channel || ""), "ru"));
    else if (sort === "shorts") arr.sort((a, b) => ((b.shorts || []).length) - ((a.shorts || []).length) || ts(b) - ts(a));
    else arr.sort((a, b) => ts(b) - ts(a));
    return arr;
  }

  function syncSelectionControls() {
    const visible = filteredHistory();
    const all = $("#select-all-results");
    if (all) {
      const checked = visible.length > 0 && visible.every((it) => it.id && state.selected.has(it.id));
      all.checked = checked;
    }
  }

  function renderHistory(items) {
    const grid = $("#results-grid");
    const empty = $("#results-empty");
    grid.innerHTML = "";
    items.forEach((item) => {
      if (state.filter && !historyMatches(item, state.filter)) return;
      if (!historyFiltersMatch(item)) return;
      grid.appendChild(createResultCard(item));
    });
    syncSelectionControls();
    const has = grid.children.length > 0;
    grid.classList.toggle("hidden", !has);
    empty.classList.toggle("hidden", has);
    if (!has && state.history.length > 0 && state.filter) {
      empty.innerHTML = "<strong>Ничего не найдено</strong><span>Попробуйте изменить строку поиска.</span>";
    } else {
      empty.innerHTML = "<strong>Пока пусто</strong><span>Запустите первую нарезку на вкладке «Нарезка».</span>";
    }
    const countEl = $("#results-count");
    if (countEl) countEl.textContent = state.filter ? `${grid.children.length}/${state.history.length}` : String(state.history.length);
  }

  function historyMatches(item, query) {
    const q = String(query || "").trim().toLowerCase();
    if (!q) return true;
    const hay = [item.title, item.description, item.channel, item.channel_display, item.topic, item.source_title, item.kind, item.mode]
      .filter(Boolean).join(" ").toLowerCase();
    return hay.includes(q);
  }

  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v < 1024) return v + " Б";
    if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " КБ";
    if (v < 1024 * 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + " МБ";
    return (v / (1024 * 1024 * 1024)).toFixed(2) + " ГБ";
  }

  async function loadDiskInfo() {
    const el = $("#disk-summary");
    if (!el) return;
    try {
      const d = await api("/api/disk");
      el.textContent = `Готовые ролики: ${fmtBytes(d.output_bytes)} (${d.video_count}/${d.history_count}) · черновики: ${fmtBytes(d.drafts_bytes)} · импорт: ${fmtBytes(d.imports_bytes || 0)} · кэш VOD: ${fmtBytes(d.vod_cache_bytes || 0)} · временные: ${fmtBytes(d.temp_bytes)}`;
    } catch (e) {
      el.textContent = "Не удалось получить размер папок";
    }
  }

  async function cleanupTempFiles() {
    if (!window.confirm("Удалить временные файлы, битые черновики, старые импорты и старые экспорты? Готовые ролики останутся.")) return;
    try {
      const res = await postJson("/api/disk/cleanup", {});
      toast(`Очищено: ${fmtBytes(res.freed_bytes)} (${res.removed} объектов, экспортов ${res.export_removed || 0})`, "ok");
      await loadDiskInfo();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function loadTrashInfo() {
    const el = $("#trash-summary");
    if (!el) return;
    try {
      const d = await api("/api/trash");
      el.textContent = d.count ? `Корзина: ${d.count} (${fmtBytes(d.bytes)})` : "Корзина пуста";
    } catch (e) {
      el.textContent = "";
    }
  }

  async function restoreLastTrash() {
    try {
      const d = await api("/api/trash");
      if (!d.count || !d.items || !d.items.length) {
        toast("Корзина пуста", "info", 2000);
        return;
      }
      const top = d.items[0];
      const title = (top.record && top.record.title) || top.record_id || top.trash_id;
      if (!window.confirm(`Восстановить из корзины: «${title}»?`)) return;
      await postJson(`/api/trash/${encodeURIComponent(top.trash_id)}/restore`, {});
      toast("Ролик восстановлен из корзины", "ok");
      await loadHistory();
      await loadTrashInfo();
      await loadDiskInfo();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function purgeTrashAll() {
    if (!window.confirm("Очистить корзину безвозвратно? Файлы в корзине будут удалены с диска.")) return;
    try {
      const res = await postJson("/api/trash/purge", {});
      toast(`Корзина очищена: удалено ${res.removed || 0}, освобождено ${fmtBytes(res.freed_bytes || 0)}`, "ok");
      await loadTrashInfo();
      await loadDiskInfo();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  function fillChannelFilter(items) {
    const sel = $("#filter-channel");
    if (!sel) return;
    const current = sel.value;
    const channels = Array.from(new Set((items || []).map((it) => it.channel_display || it.channel || "").filter(Boolean))).sort();
    sel.innerHTML = "";
    const all = document.createElement("option");
    all.value = ""; all.textContent = "Все каналы";
    sel.appendChild(all);
    channels.forEach((ch) => {
      const opt = document.createElement("option");
      opt.value = ch; opt.textContent = ch;
      sel.appendChild(opt);
    });
    if (channels.includes(current)) sel.value = current;
  }

  async function bulkCopySelected() {
    const ids = Array.from(state.selected);
    const items = state.history.filter((it) => ids.includes(it.id));
    if (!items.length) { toast("Выберите ролики чекбоксами", "warn"); return; }
    const text = items.map((it) => `${it.title || ""}\n${it.description || ""}`.trim()).join("\n\n---\n\n");
    await copyToClipboard(text, `Скопировано описаний: ${items.length}`);
  }

  async function bulkDeleteSelected() {
    const ids = Array.from(state.selected);
    if (!ids.length) { toast("Выберите ролики чекбоксами", "warn"); return; }
    if (!window.confirm(`Переместить выбранные ролики (${ids.length}) вместе с видео, обложками и Shorts в корзину? Их можно будет восстановить.`)) return;
    try {
      const res = await postJson("/api/history/bulk-delete", { ids });
      res.deleted.forEach((id) => state.selected.delete(id));
      toast(`В корзину: ${res.deleted.length}${res.failed && res.failed.length ? `, не найдено: ${res.failed.length}` : ""}`, "ok");
      await loadHistory();
      await loadDiskInfo();
      await loadTrashInfo();
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function loadFeedbackSummary() {
    try {
      const summary = await api("/api/feedback");
      state.feedbackSummary = summary;
      state.feedback = summary.by_record || {};
    } catch (e) {
      /* оценки не критичны для загрузки */
    }
  }

  async function loadHistory() {
    const data = await api("/api/history");
    state.history = data.items || [];
    fillChannelFilter(state.history);
    $("#results-count").textContent = String(state.history.length);
    if (data.output_dir) {
      $("#output-path").textContent = data.output_dir;
      $("#help-output-path").textContent = data.output_dir;
      $("#footer-output").textContent = "Клипы: " + data.output_dir;
    }
    renderHistory(state.history);
    return state.history;
  }

  function bindMisc() {
    const search = $("#results-search");
    if (search) {
      search.addEventListener("input", () => {
        state.filter = search.value.trim();
        renderHistory(state.history);
      });
    }
    const draftClear = $("#draft-clear-btn");
    if (draftClear) draftClear.addEventListener("click", hideDraftPanel);
    const draftRender = $("#draft-render-btn");
    if (draftRender) draftRender.addEventListener("click", submitDrafts);
    const draftSave = $("#draft-save-btn");
    if (draftSave) draftSave.addEventListener("click", saveDrafts);
    const bulkApply = $("#draft-bulk-apply");
    if (bulkApply) bulkApply.addEventListener("click", applyBulkDrafts);
    const bulkShift = $("#draft-bulk-shift-apply");
    if (bulkShift) bulkShift.addEventListener("click", shiftDraftTimes);
    const savedBtn = $("#saved-drafts-btn");
    if (savedBtn) savedBtn.addEventListener("click", openSavedDrafts);
    const queueRefresh = $("#queue-refresh");
    if (queueRefresh) queueRefresh.addEventListener("click", () => refreshQueue());
    $("#results-refresh").addEventListener("click", () => {
      Promise.all([loadHistory(), loadDiskInfo(), loadTrashInfo()]).then(() => toast("Список обновлён", "ok", 1800)).catch((e) => toast(e.message, "err"));
    });
    const openOutput = async () => {
      try {
        await postJson("/api/open", { path: "" });
      } catch (e) {
        toast(e.message, "err");
      }
    };
    $("#open-output-btn").addEventListener("click", openOutput);
    $("#open-output-help").addEventListener("click", openOutput);
    const diskBtn = $("#disk-cleanup-btn");
    if (diskBtn) diskBtn.addEventListener("click", cleanupTempFiles);
    const trashRestore = $("#trash-restore-btn");
    if (trashRestore) trashRestore.addEventListener("click", restoreLastTrash);
    const trashPurge = $("#trash-purge-btn");
    if (trashPurge) trashPurge.addEventListener("click", purgeTrashAll);
    ["filter-mode", "filter-channel", "filter-shorts", "results-sort"].forEach((id) => {
      const el = $("#" + id);
      if (el) el.addEventListener("change", () => renderHistory(state.history));
    });
    const selectAll = $("#select-all-results");
    if (selectAll) {
      selectAll.addEventListener("change", () => {
        filteredHistory().forEach((it) => {
          if (!it.id) return;
          if (selectAll.checked) state.selected.add(it.id);
          else state.selected.delete(it.id);
        });
        renderHistory(state.history);
      });
    }
    const bulkCopy = $("#bulk-copy-btn");
    if (bulkCopy) bulkCopy.addEventListener("click", bulkCopySelected);
    const bulkDelete = $("#bulk-delete-btn");
    if (bulkDelete) bulkDelete.addEventListener("click", bulkDeleteSelected);
    const bulkExport = $("#bulk-export-btn");
    if (bulkExport) bulkExport.addEventListener("click", bulkExportSelected);
    const tplSave = $("#export-tpl-save");
    if (tplSave) tplSave.addEventListener("click", saveExportTemplate);
    const evalBuild = $("#eval-build-btn");
    if (evalBuild) evalBuild.addEventListener("click", buildEvalStarter);
    const evalRun = $("#eval-run-btn");
    if (evalRun) evalRun.addEventListener("click", runEvalQuality);
    const watchAdd = $("#watch-add-btn");
    if (watchAdd) watchAdd.addEventListener("click", addWatchChannel);
    const watchCheck = $("#watch-check-btn");
    if (watchCheck) watchCheck.addEventListener("click", checkWatchChannels);
  }

  // ------------------------------------------------------------------
  // Старт
  // ------------------------------------------------------------------
  async function init() {
    bindTabs();
    bindModeCards();
    bindRunForm();
    bindSettings();
    bindMisc();

    updateModeFields();
    updateRunVisibility();

    const results = await Promise.allSettled([
      loadSettings(),
      loadHistory(),
      loadFeedbackSummary(),
      loadExportTemplates(true),
      checkEnv(),
    ]);
    results.forEach((r) => {
      if (r.status === "rejected") {
        toast("Ошибка загрузки: " + (r.reason && r.reason.message ? r.reason.message : r.reason), "err", 6000);
      }
    });

    refreshQueue();
    loadSavedDrafts(false);
    loadDiskInfo();
    loadTrashInfo();
    loadEvalReference();
    loadWatch();
    resumeLastJob();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
