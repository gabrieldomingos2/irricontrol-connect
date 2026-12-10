// feature.autosave.js
//
// Salvamento automático do estudo NO NAVEGADOR (IndexedDB).
//
// Por quê: o estudo vive na memória da página (AppState) e as imagens de
// cobertura vivem no disco do servidor. Quando o Render reinicia (dorme
// depois de um tempo parado, ou deploy), o disco volta vazio: a tela
// continua mostrando o projeto, mas as repetidoras dão erro e o export
// falha (404). Aqui guardamos uma cópia do estudo no navegador pra poder
// continuar depois.
//
// Como: o "arquivo de save" é o próprio KMZ que o app exporta. Ele já leva
// antenas, repetidoras (com altura), pivôs, bombas e as coberturas PNG, e o
// app já sabe reabrir esse KMZ e continuar editando (restoreCoveragesFromKmz).
// Então:
//   1. A cada poucos segundos comparamos um "retrato" do estudo. Se mudou
//      (pivô criado/movido, simulação rodada, repetidora removida...), pedimos
//      o KMZ pro servidor em segundo plano e guardamos no IndexedDB.
//   2. Ao abrir o app, se houver estudo salvo, perguntamos se quer restaurar.
//   3. Se o servidor perder a sessão (export dá 404 ou a imagem da cobertura
//      sumiu), oferecemos restaurar o último save. O save antigo NUNCA é
//      sobrescrito por uma tentativa que falhou.
const Autosave = (() => {
  const DB_NAME = "irricontrol-autosave";
  const DB_VERSION = 1;
  const STORE = "estudos";
  const MAX_ESTUDOS = 5;            // guarda os últimos N estudos (os mais antigos saem)
  const POLL_MS = 3000;             // de quanto em quanto tempo olha se mudou algo
  const DEBOUNCE_MS = 4000;         // espera o estudo "parar de mudar" antes de salvar
  const RETRY_MS = 30000;           // depois de uma falha de rede, espera antes de tentar de novo
  const HEALTH_CHECK_MS = 10 * 60 * 1000; // confere se o servidor ainda tem as imagens
  const PK_SIGNATURE = [0x50, 0x4b]; // "PK": começo de todo ZIP/KMZ

  let dbPromise = null;
  let currentId = null;      // id do estudo atual no IndexedDB
  let lastSavedFp = null;    // retrato do último save bem-sucedido
  let pendingFp = null;      // retrato que mudou e está esperando o debounce
  let pendingSince = 0;
  let saving = false;
  let suspended = false;     // pausa durante restauração
  let retryAfter = 0;
  let serverLostJob = null;  // job em que já avisamos que o servidor perdeu os arquivos
  let lastHealthCheck = Date.now();
  let hiddenSince = 0;
  let started = false;
  let statusEl = null;

  // ---------------------------------------------------------------- IndexedDB
  function openDb() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise((resolve, reject) => {
      if (!window.indexedDB) {
        reject(new Error("IndexedDB indisponível"));
        return;
      }
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        db.objectStoreNames.contains(STORE) || db.createObjectStore(STORE, { keyPath: "id" });
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
    dbPromise.catch(() => { dbPromise = null; });
    return dbPromise;
  }

  async function tx(mode, fn) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const transaction = db.transaction(STORE, mode);
      const store = transaction.objectStore(STORE);
      let result;
      Promise.resolve(fn(store)).then((r) => { result = r; });
      transaction.oncomplete = () => resolve(result);
      transaction.onerror = () => reject(transaction.error);
      transaction.onabort = () => reject(transaction.error);
    });
  }

  const reqToPromise = (req) => new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });

  async function listAll() {
    const all = await tx("readonly", (store) => reqToPromise(store.getAll()));
    return (all || []).sort((a, b) => b.savedAt - a.savedAt);
  }

  async function getRecord(id) {
    return id ? tx("readonly", (store) => reqToPromise(store.get(id))) : null;
  }

  async function putRecord(record) {
    await tx("readwrite", (store) => { store.put(record); });
    // Mantém só os últimos MAX_ESTUDOS
    const all = await listAll();
    const excess = all.slice(MAX_ESTUDOS);
    excess.length && await tx("readwrite", (store) => { excess.forEach((r) => store.delete(r.id)); });
  }

  async function deleteRecord(id) {
    return tx("readwrite", (store) => { store.delete(id); });
  }

  // ------------------------------------------------------------ estado atual
  function hasContent() {
    return !!AppState.antenaGlobal
      || (AppState.repetidoras || []).some((r) => r.imagem_filename)
      || (AppState.lastPivosDataDrawn || []).length > 0
      || (AppState.lastBombasDataDrawn || []).length > 0;
  }

  function projectName() {
    const label = document.getElementById("nome-arquivo-label");
    const raw = (label?.dataset.fileName || "").replace(/\.(kmz|kml)$/i, "").trim();
    return raw || t("autosave.untitled");
  }

  // Mesmo payload do botão "Exportar KMZ", mas com TODAS as repetidoras
  // simuladas (inclusive as escondidas), pra não perder nada no save.
  function buildPayload() {
    const repetidoras = (AppState.repetidoras || []).filter((rep) => rep.imagem_filename).map((rep) => ({
      imagem: rep.imagem_filename,
      lat: rep.lat,
      lon: rep.lon,
      altura: rep.altura,
      sobre_pivo: rep.sobre_pivo,
      nome: rep.is_from_kmz || rep.nome_manual ? rep.nome : null,
      nome_manual: !!rep.nome_manual,
      type: rep.type || "default"
    }));

    let antena = null;
    let imagem = null;
    let boundsFile = null;
    const g = AppState.antenaGlobal;
    if (g) {
      antena = {
        nome: g.nome,
        lat: g.lat,
        lon: g.lon,
        altura: g.altura,
        altura_receiver: g.altura_receiver,
        nome_manual: !!g.nome_manual,
        type: g.type || "default"
      };
      imagem = g.imagem_filename || null;
      boundsFile = imagem ? imagem.replace(/\.png$/, ".json") : null;
    }

    typeof syncCiclosComPivos == "function" && syncCiclosComPivos();
    return {
      job_id: AppState.jobId,
      template_id: AppState.templateSelecionado || document.getElementById("template-modelo")?.value || "",
      language: localStorage.getItem("preferredLanguage") || "pt-br",
      antena_principal_data: antena,
      imagem,
      bounds_file: boundsFile,
      pivos_data: AppState.lastPivosDataDrawn || [],
      ciclos_data: AppState.ciclosGlobais || [],
      bombas_data: AppState.lastBombasDataDrawn || [],
      repetidoras_data: repetidoras,
      document_name: projectName()
    };
  }

  // "Retrato" do estudo: muda sempre que algo que vai pro KMZ muda.
  function fingerprint(payload) {
    const { job_id, language, ...rest } = payload;
    try {
      return JSON.stringify(rest);
    } catch {
      return String(Date.now());
    }
  }

  // ------------------------------------------------------------------- save
  async function saveNow(payload, fp) {
    saving = true;
    setStatus("saving");
    try {
      const response = await apiRequest("/kmz/exportar", {
        method: "POST",
        body: JSON.stringify(payload),
        expects: "blob",
        timeoutMs: 90000
      });
      const blob = await response.blob();
      const head = new Uint8Array(await blob.slice(0, 2).arrayBuffer());
      if (blob.size < 100 || head[0] !== PK_SIGNATURE[0] || head[1] !== PK_SIGNATURE[1]) {
        throw new Error("KMZ inválido recebido do servidor");
      }

      const id = currentId || (currentId = `estudo-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`);
      const previous = await getRecord(id).catch(() => null);
      await putRecord({
        id,
        name: payload.document_name,
        createdAt: previous?.createdAt || Date.now(),
        savedAt: Date.now(),
        jobId: payload.job_id,
        counts: {
          antena: payload.antena_principal_data ? 1 : 0,
          repetidoras: payload.repetidoras_data.length,
          pivos: payload.pivos_data.length,
          bombas: payload.bombas_data.length
        },
        blob
      });
      lastSavedFp = fp;
      retryAfter = 0;
      setStatus("saved");
    } catch (err) {
      console.warn("[autosave] falhou:", err);
      if (err?.status === 404) {
        // O servidor não tem mais os arquivos desta sessão. Não tenta de novo
        // em loop: avisa e oferece o último save que deu certo.
        lastSavedFp = fp;
        setStatus("error");
        onServerLost();
      } else if (err?.status === 401) {
        // Sessão de login expirou: o próprio apiRequest já mostra o login.
        retryAfter = Date.now() + RETRY_MS;
        setStatus("error");
      } else {
        retryAfter = Date.now() + RETRY_MS;
        setStatus("error");
      }
    } finally {
      saving = false;
    }
  }

  async function tick() {
    if (suspended || saving || !AppState.jobId || !window.Auth?.getToken?.()) return;
    if (Date.now() < retryAfter) return;
    if (serverLostJob && serverLostJob === AppState.jobId) return;

    if (Date.now() - lastHealthCheck > HEALTH_CHECK_MS) {
      lastHealthCheck = Date.now();
      checkServerStillHasFiles();
    }

    if (!hasContent()) {
      pendingFp = null;
      return;
    }

    const payload = buildPayload();
    const fp = fingerprint(payload);
    if (fp === lastSavedFp) {
      pendingFp = null;
      return;
    }
    if (fp !== pendingFp) {
      pendingFp = fp;
      pendingSince = Date.now();
      setStatus("pending");
      return;
    }
    if (Date.now() - pendingSince < DEBOUNCE_MS) return;
    await saveNow(payload, fp);
  }

  // ------------------------------------------------- servidor perdeu a sessão
  // Pede só o cabeçalho de uma imagem de cobertura. 404 = o servidor reiniciou
  // e apagou os arquivos.
  async function checkServerStillHasFiles() {
    const overlay = AppState.antenaGlobal?.overlay || (AppState.repetidoras || []).find((r) => r.overlay)?.overlay;
    const url = overlay?._url;
    if (!url || !AppState.jobId || serverLostJob === AppState.jobId) return;
    try {
      const resp = await fetch(url, { method: "HEAD", cache: "no-store" });
      resp.status === 404 && onServerLost();
    } catch {
      // sem rede: nada a fazer agora
    }
  }

  async function onServerLost() {
    if (!AppState.jobId || serverLostJob === AppState.jobId) return;
    serverLostJob = AppState.jobId;
    const record = await getRecord(currentId).catch(() => null);
    if (!record) {
      mostrarMensagem(t("autosave.server_lost_no_save"), "erro");
      return;
    }
    const ok = await confirmWithLabels(
      t("autosave.server_lost_message", { time: formatTime(record.savedAt) }),
      t("autosave.server_lost_title"),
      t("autosave.restore"),
      t("autosave.not_now")
    );
    ok && await restore(record);
  }

  // ---------------------------------------------------------------- restore
  async function restore(record) {
    if (!record?.blob || typeof handleKmzFileSelect != "function") return false;
    suspended = true;
    try {
      const fileName = `${record.name || "estudo"}.kmz`;
      const file = new File([record.blob], fileName, { type: "application/vnd.google-earth.kmz" });
      // Reaproveita o mesmo fluxo de "Importar KMZ" (ele já restaura as coberturas).
      await handleKmzFileSelect({ target: { files: [file], value: "" } });
      // Continua salvando no MESMO registro (depois do reset que o import faz).
      currentId = record.id;
      lastSavedFp = null; // job novo no servidor: salva de novo assim que estabilizar
      serverLostJob = null;
      return true;
    } catch (err) {
      console.error("[autosave] falha ao restaurar:", err);
      mostrarMensagem(t("autosave.restore_fail", { error: err.message }), "erro");
      return false;
    } finally {
      suspended = false;
    }
  }

  // --------------------------------------------------------------------- UI
  function formatTime(ts) {
    try {
      const d = new Date(ts);
      const today = new Date();
      const sameDay = d.toDateString() === today.toDateString();
      const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      return sameDay ? time : `${d.toLocaleDateString([], { day: "2-digit", month: "2-digit" })} ${time}`;
    } catch {
      return "";
    }
  }

  // showCustomConfirm com textos próprios nos botões (volta ao normal depois).
  // messageHtml (opcional) já deve vir escapado.
  async function confirmWithLabels(message, title, okLabel, cancelLabel, messageHtml = null) {
    const okBtn = document.getElementById("custom-confirm-ok-btn");
    const cancelBtn = document.getElementById("custom-confirm-cancel-btn");
    const oldOk = okBtn?.textContent;
    const oldCancel = cancelBtn?.textContent;
    okBtn && (okBtn.textContent = okLabel);
    cancelBtn && (cancelBtn.textContent = cancelLabel);
    try {
      const answer = showCustomConfirm(message, title); // preenche a caixa na hora
      const msgEl = document.getElementById("custom-confirm-message");
      messageHtml && msgEl && (msgEl.innerHTML = messageHtml);
      return await answer;
    } finally {
      okBtn && (okBtn.textContent = oldOk);
      cancelBtn && (cancelBtn.textContent = oldCancel);
    }
  }

  // Indicador no cantinho: anel girando (mesmo estilo do loading do app)
  // enquanto salva -> ✓ "Salvo" -> some sozinho. Erro fica até o próximo save.
  // O visual fica no style.css (#autosave-status): a CSP do site (netlify.toml)
  // bloqueia <style> criado por JavaScript.
  const HIDE_AFTER_MS = 3000;      // "Salvo" e "Não salvou" ficam 3s e somem
  const MIN_SPINNER_MS = 900;      // o anel girando fica pelo menos isso (save rápido sumia antes de ver)
  let hideTimer = null;
  let swapTimer = null;
  let spinnerShownAt = 0;

  function ensureStatusEl() {
    if (statusEl) return statusEl;
    statusEl = document.createElement("div");
    statusEl.id = "autosave-status";
    statusEl.setAttribute("role", "status");
    statusEl.setAttribute("aria-live", "polite");
    statusEl.innerHTML = '<span class="as-icon" aria-hidden="true"></span><span class="as-text"></span>';
    document.body.appendChild(statusEl);
    return statusEl;
  }

  function applyStatus(state) {
    const el = ensureStatusEl();
    const text = { saving: t("autosave.status_saving"), saved: t("autosave.status_saved"), error: t("autosave.status_error") }[state];
    if (!text) return;
    hideTimer && (clearTimeout(hideTimer), hideTimer = null);
    el.classList.remove("is-saving", "is-saved", "is-error");
    el.classList.add(`is-${state}`, "is-on");
    el.querySelector(".as-text").textContent = text;
    el.title = text; // passando o mouse mostra "Salvando…", "Salvo" ou "Não salvou"
    state === "saving" && (spinnerShownAt = Date.now());
    // "Salvo" e "Não salvou" somem sozinhos; "Salvando…" fica até terminar.
    state !== "saving" && (hideTimer = setTimeout(() => el.classList.remove("is-on"), HIDE_AFTER_MS));
  }

  function setStatus(state) {
    // "pending" (mudou, esperando estabilizar) não mexe no indicador:
    // antes ele cancelava o timer e o "Salvo" ficava na tela pra sempre.
    if (state === "pending") return;
    swapTimer && (clearTimeout(swapTimer), swapTimer = null);
    if (state === "hidden") {
      hideTimer && (clearTimeout(hideTimer), hideTimer = null);
      statusEl && statusEl.classList.remove("is-on");
      return;
    }
    // Deixa o anel girando visível um mínimo de tempo antes de trocar.
    const wait = state !== "saving" && statusEl?.classList.contains("is-saving")
      ? Math.max(0, MIN_SPINNER_MS - (Date.now() - spinnerShownAt))
      : 0;
    wait ? (swapTimer = setTimeout(() => applyStatus(state), wait)) : applyStatus(state);
  }

  // ----------------------------------------------------------- ciclo de vida
  function onReset() {
    currentId = null;
    lastSavedFp = null;
    pendingFp = null;
    serverLostJob = null;
    retryAfter = 0;
    setStatus("hidden");
  }

  function escapeText(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // "salvo hoje às 11:22" / "salvo ontem às 18:05" / "salvo em 09/12 às 11:22"
  function savedWhen(ts) {
    const d = new Date(ts);
    const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const dayDiff = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(ts).setHours(0, 0, 0, 0)) / 86400000);
    if (dayDiff === 0) return t("autosave.saved_today", { time });
    if (dayDiff === 1) return t("autosave.saved_yesterday", { time });
    return t("autosave.saved_on", { date: d.toLocaleDateString([], { day: "2-digit", month: "2-digit" }), time });
  }

  // "8 pivôs · 1 antena · salvo hoje às 11:22" (some o que for zero)
  function summaryLine(record) {
    const c = record.counts || {};
    const pivos = c.pivos || 0;
    const antenas = (c.antena || 0) + (c.repetidoras || 0);
    const parts = [];
    pivos && parts.push(t(pivos === 1 ? "autosave.pivots_one" : "autosave.pivots_other", { count: pivos }));
    antenas && parts.push(t(antenas === 1 ? "autosave.antennas_one" : "autosave.antennas_other", { count: antenas }));
    parts.push(savedWhen(record.savedAt));
    return parts.join(" · ");
  }

  async function offerRestoreOnStartup() {
    let latest = null;
    try {
      latest = (await listAll()).find((r) => r.blob && r.blob.size > 0);
    } catch (err) {
      console.warn("[autosave] IndexedDB indisponível:", err);
      return;
    }
    if (!latest || hasContent()) return;

    const html =
      `<strong style="display:block;font-size:1.05em;color:#fff;margin-bottom:2px">${escapeText(latest.name || t("autosave.untitled"))}</strong>` +
      `<span style="font-size:.9em;opacity:.75">${escapeText(summaryLine(latest))}</span>`;
    const ok = await confirmWithLabels(
      "",
      t("autosave.restore_title"),
      t("autosave.continue"),
      t("autosave.start_new"),
      html
    );
    ok && await restore(latest);
  }

  async function init() {
    if (started) return;
    started = true;

    // Todo "começar do zero" (botão resetar, importar outro KMZ) vira um estudo novo.
    const originalReset = AppState.reset;
    AppState.reset = function (...args) {
      const r = originalReset.apply(this, args);
      onReset();
      return r;
    };

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        hiddenSince = Date.now();
      } else if (hiddenSince && Date.now() - hiddenSince > 5 * 60 * 1000) {
        // Voltou depois de um tempo: confere se o servidor ainda tem a sessão.
        lastHealthCheck = Date.now();
        checkServerStillHasFiles();
      }
    });

    setInterval(() => { tick().catch((e) => console.warn("[autosave] tick:", e)); }, POLL_MS);
    await offerRestoreOnStartup();
  }

  return {
    init,
    restore,
    listAll,
    deleteRecord,
    onServerLost,
    saveSoon: () => { pendingFp = null; lastSavedFp = null; }
  };
})();

window.Autosave = Autosave;
