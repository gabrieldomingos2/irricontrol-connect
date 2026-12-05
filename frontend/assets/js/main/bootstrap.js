// Bundle único (gerado por npm run build:js) com core.state.js, core.modes.js,
// feature.diagnostic.js, elevation-profile.js, feature.elevation-profile.js,
// feature.pivots.js, feature.repeaters.js e feature.project-tree.js, nessa ordem -
// so carregado apos o login para nao pesar a tela inicial de quem nao logou.
const MAIN_MODULE_SCRIPTS = ["dist/main-modules.bundle.js?v=36"];

function loadMainScript(src) {
  return new Promise((resolve, reject) => {
    if (document.querySelector(`script[data-main-module="${src}"]`)) {
      resolve();
      return;
    }
    const script = document.createElement("script");
    script.src = src;
    script.async = false;
    script.defer = true;
    script.setAttribute("data-main-module", src);
    script.onload = () => resolve();
    script.onerror = () => {
      script.remove(); // sem isso, uma nova tentativa acharia a tag e "resolveria" sem o código
      reject(new Error(`Falha ao carregar ${src}`));
    };
    document.head.appendChild(script);
  });
}

// Se o carregamento falhar (rede caiu, deploy no meio), a promise é descartada
// para que o próximo login/recarga tente de novo, em vez de ficar rejeitada pra sempre.
let mainModulesPromise = null;

function onMainModulesReady() {
  return mainModulesPromise || (mainModulesPromise = (async () => {
    for (const src of MAIN_MODULE_SCRIPTS) await loadMainScript(src);
  })().catch((err) => {
    mainModulesPromise = null;
    throw err;
  }));
}

// Antes as falhas aqui eram silenciosas: a tela ficava parada sem nenhum aviso.
// As traduções podem ainda não ter carregado, então há um texto em pt-BR de reserva.
function reportAppStartFailure(err) {
  console.error("Falha ao iniciar o app:", err);
  const key = "messages.errors.app_start_fail";
  const translated = typeof t == "function" ? t(key) : key;
  const msg = translated && translated !== key
    ? translated
    : "Não foi possível carregar o aplicativo. Verifique a conexão e recarregue a página.";
  if (window.confirm(msg)) window.location.reload();
}

async function startAppIfReady({ requireToken }) {
  try {
    await onMainModulesReady();
    if (requireToken && !window.Auth?.getToken?.()) return;
    await initApp();
  } catch (err) {
    // Ainda na tela de login: o próximo login tenta carregar de novo.
    if (requireToken && !window.Auth?.getToken?.()) {
      console.warn("Módulos principais não carregaram; nova tentativa no login.", err);
      return;
    }
    reportAppStartFailure(err);
  }
}

document.addEventListener("DOMContentLoaded", () => startAppIfReady({ requireToken: true }));

window.addEventListener("auth:login", async () => {
  await startAppIfReady({ requireToken: false });
  await reconcileStudyAfterLogin();
});

// --- Estudo x usuário ---------------------------------------------------
// Antes, "Sair" deixava o estudo inteiro no mapa e quem entrasse em seguida
// (outro usuário no mesmo navegador) continuava no job do anterior.
// - Sair (explícito): o estudo é descartado na hora; o próximo login abre um job novo.
// - Sessão expirada: o estudo fica, mas só é mantido se entrar o MESMO usuário.
let studyOwnerSub = null;
let needsFreshStudy = false;

window.addEventListener("auth:logout", (event) => {
  if (!appInitPromise) return; // app ainda não montado: nada a limpar
  const { explicit, sub } = event.detail || {};
  studyOwnerSub = sub ?? studyOwnerSub;
  if (explicit) {
    needsFreshStudy = true;
    // Sem token: limpa só o lado do navegador (o job novo vem no próximo login).
    handleResetClick(false, { forUpload: true }).catch((err) => console.error("Falha ao limpar o estudo no logout:", err));
  }
});

async function reconcileStudyAfterLogin() {
  if (!appInitPromise) return;
  try {
    await appInitPromise;
  } catch {
    return;
  }
  const sub = window.Auth?.getSubject?.() ?? null;
  const otherUser = studyOwnerSub !== null && sub !== studyOwnerSub;
  if (needsFreshStudy || otherUser) {
    needsFreshStudy = false;
    await handleResetClick(false); // reset completo + job novo vazio
  }
  studyOwnerSub = sub;
}

// O app só pode ser montado UMA vez. Sem essa trava, quem dava F5 (já logado)
// e depois saía/entrava de novo rodava o initApp pela 2ª vez: o mapa era
// recriado, o estudo em andamento era apagado e todos os botões passavam a
// disparar duas vezes (liga/desliga no mesmo clique = "botão morto").
let appInitPromise = null;

function initApp() {
  return appInitPromise || (appInitPromise = initAppOnce().catch((err) => {
    appInitPromise = null; // falhou no meio: deixa tentar de novo no próximo login
    throw err;
  }));
}

async function initAppOnce() {
  const lang = localStorage.getItem("preferredLanguage") || "pt-br";
  await setLanguage(lang);
  initMap();
  setupUIEventListeners();
  setupMainActionListeners();
  await loadAndPopulateTemplates();
  window.lucide?.createIcons?.();
  await handleResetClick(false);
  updateActionButtonsI18n();
  document.addEventListener("i18n:applied", () => {
    updateActionButtonsI18n();
  });
}

function updatePdfButtonState(enabled) {
  const btn = document.getElementById("exportar-pdf-btn");
  if (!btn) return;
  btn.disabled = !enabled;
  if (enabled) {
    btn.title = t("tooltips.export_pdf_report");
    btn.setAttribute("aria-label", t("ui.buttons.export_pdf_report"));
  } else {
    btn.title = t("tooltips.export_pdf_disabled");
    btn.setAttribute("aria-label", t("tooltips.export_pdf_disabled"));
  }
}

function updateKmzButtonState(enabled) {
  const btn = document.getElementById("exportar-btn");
  if (!btn) return;
  btn.disabled = !enabled;
  if (enabled) {
    btn.title = t("tooltips.export_kmz");
    btn.setAttribute("aria-label", t("ui.buttons.export_kmz"));
  } else {
    btn.title = t("tooltips.export_kmz_disabled");
    btn.setAttribute("aria-label", t("tooltips.export_kmz_disabled"));
  }
}

// Cada sessão/upload "pega uma senha". Se o servidor demorar (ex.: Render
// acordando) e a sessão vazia da abertura do app chegar DEPOIS do KMZ, ela
// trocava o job e apagava os dados do KMZ já carregado. Agora resposta
// atrasada é ignorada.
let sessionRequestSeq = 0;

async function startNewSession() {
  const mySeq = ++sessionRequestSeq;
  mostrarLoader(true);
  try {
    const result = await startEmptyJob();
    if (mySeq !== sessionRequestSeq) return; // chegou atrasada: já tem outro job valendo
    if (!result.job_id) throw new Error(t("messages.errors.missing_job_id"));
    AppState.setJobId(result.job_id);
    AppState.jobId && mostrarMensagem(t("messages.success.new_session_started"), "sucesso");
    AppState.currentProcessedKmzData = { antenas: [], pivos: [], ciclos: [], bombas: [] };
  } catch (err) {
    if (mySeq !== sessionRequestSeq) return;
    console.error("Falha crítica ao iniciar nova sessão:", err);
    mostrarMensagem(t("messages.errors.session_start_fail"), "erro");
    AppState.setJobId(null);
  } finally {
    mySeq === sessionRequestSeq && mostrarLoader(false);
  }
}

function setupMainActionListeners() {
  // Os eventos do MAPA são ligados sempre (initMap cria um mapa novo a cada
  // chamada); os dos BOTÕES só uma vez, senão cada clique dispararia em dobro.
  map?.on("click", handleMapClick);
  map?.on("contextmenu", handleCancelDraw);
  if (document.body.dataset.mainActionsBound === "1") return;
  document.body.dataset.mainActionsBound = "1";

  document.getElementById("arquivo")?.addEventListener("change", handleKmzFileSelect);
  document.getElementById("resetar-btn")?.addEventListener("click", () => handleResetClick(true));
  document.getElementById("exportar-btn")?.addEventListener("click", handleExportClick);
  document.getElementById("exportar-pdf-btn")?.addEventListener("click", handleExportPdfReportClick);
  document.getElementById("confirmar-repetidora")?.addEventListener("click", handleConfirmRepetidoraClick);
  document.getElementById("btn-download-active-pngs")?.addEventListener("click", handleDownloadActivePngsClick);
  document.getElementById("btn-buscar-locais-repetidora")?.addEventListener("click", handleBuscarLocaisRepetidoraActivation);
  document.getElementById("btn-perfil-elevacao")?.addEventListener("click", toggleModoPerfilElevacao);
  document.getElementById("coord-search-btn")?.addEventListener("click", handleCoordinateSearch);
  document.getElementById("lat-long-input-field")?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      handleCoordinateSearch();
    }
  });
  document.getElementById("btn-draw-pivot-pacman")?.addEventListener("click", toggleModoDesenhoPivoPacman);
  document.getElementById("btn-draw-irripump")?.addEventListener("click", toggleModoDesenhoIrripump);
  document.getElementById("btn-mover-pivo-sem-circulo")?.addEventListener("click", toggleModoMoverPivoSemCirculo);
  document.getElementById("btn-toggle-delete-pivo")?.addEventListener("click", toggleModoExcluirPivo);
  document.getElementById("btn-screenshot-mode")?.addEventListener("click", toggleScreenshotMode);
  document.addEventListener("keydown", handleGlobalKeys);
  document.getElementById("btn-draw-pivot")?.addEventListener("click", toggleModoDesenhoPivo);
  document.getElementById("btn-draw-pivot-setorial")?.addEventListener("click", toggleModoDesenhoPivoSetorial);

  const toggleDistanciasBtn = document.getElementById("toggle-distancias-pivos");
  toggleDistanciasBtn && toggleDistanciasBtn.addEventListener("click", handleToggleDistanciasPivos);
}

async function handleKmzFileSelect(event) {
  const input = event.target;
  if (!input.files || input.files.length === 0) return;

  const file = input.files[0];
  const fileNameLabel = document.getElementById("nome-arquivo-label");
  if (fileNameLabel) {
    const displayName = file.name || t("ui.labels.choose_kmz");
    fileNameLabel.textContent = displayName;
    fileNameLabel.hasAttribute("title") && fileNameLabel.removeAttribute("title");
    const labelEl = document.querySelector('label[for="arquivo"]');
    labelEl && labelEl.setAttribute("title", displayName);
  }

  mostrarLoader(true);
  const formData = new FormData();
  formData.append("file", file);
  const lang = localStorage.getItem("preferredLanguage") || "pt-br";
  formData.append("language", lang);

  // O upload começa JÁ, em paralelo com a limpeza da tela. Antes o fluxo era:
  // reset -> espera criar uma sessão vazia no backend (que era jogada fora,
  // porque o /kmz/processar cria outro job) -> volta o mapa pro Brasil
  // inteiro (baixando tiles à toa) -> só então enviava o arquivo.
  sessionRequestSeq++; // invalida qualquer sessão vazia ainda pendente
  const processing = processKmz(formData);
  processing.catch(() => {}); // o erro é tratado no await abaixo

  try {
    await handleResetClick(false, { forUpload: true });
    mostrarLoader(true);

    const result = await processing;
    if (!result.job_id) throw new Error(t("messages.errors.missing_job_id"));

    AppState.setJobId(result.job_id);
    AppState.currentProcessedKmzData = JSON.parse(JSON.stringify(result));

    // O handleResetClick acima volta o rótulo pro texto padrão; aqui, já
    // com o KMZ processado, mostra o nome do arquivo + "trocar".
    if (fileNameLabel) {
      fileNameLabel.textContent = file.name || t("ui.labels.choose_kmz");
      fileNameLabel.dataset.fileName = file.name || "";
      fileNameLabel.closest("label")?.classList.add("has-file");
    }

    result.pivos && result.ciclos && result.pivos.forEach((pivo) => {
      if (pivo.tipo === "custom" && Array.isArray(pivo.coordenadas) && pivo.coordenadas.length > 0) return;

      const cicloName = `Ciclo ${pivo.nome}`;
      const ciclo = result.ciclos.find((c) => c.nome_original_circulo === cicloName);
      if (ciclo && Array.isArray(ciclo.coordenadas) && ciclo.coordenadas.length > 0) {
        pivo.tipo = "custom";
        pivo.coordenadas = ciclo.coordenadas;
        const bounds = L.polygon(ciclo.coordenadas).getBounds();
        const center = bounds.getCenter();
        const northPoint = L.latLng(bounds.getNorth(), center.lng);
        pivo.raio = center.distanceTo(northPoint);
      }
    });

    AppState.antenaGlobal = null;

    const antenas = result.antenas || [];
    const bombas = result.bombas || [];
    const pivos = result.pivos || [];
    const pivosComFora = pivos.map((p) => ({
      ...p,
      fora: true,
      circle_center_lat: p.lat,
      circle_center_lon: p.lon
    }));

    AppState.lastPivosDataDrawn = JSON.parse(JSON.stringify(pivosComFora));
    AppState.lastBombasDataDrawn = JSON.parse(JSON.stringify(bombas));
    AppState.ciclosGlobais = result.ciclos || [];

    // KMZ exportado pelo app traz as coberturas (PNG). A torre de cada
    // cobertura não entra como candidata: ela volta já simulada.
    const coberturas = Array.isArray(result.coberturas) ? result.coberturas : [];
    const isCoverageSite = (a) => coberturas.some((c) => Math.abs(c.lat - a.lat) < 1e-5 && Math.abs(c.lon - a.lon) < 1e-5);
    drawAntenaCandidates(coberturas.length ? antenas.filter((a) => !isCoverageSite(a)) : antenas);
    drawBombas(AppState.lastBombasDataDrawn);
    drawPivos(AppState.lastPivosDataDrawn);
    drawCirculos();

    const restored = coberturas.length && typeof restoreCoveragesFromKmz == "function"
      ? await restoreCoveragesFromKmz(coberturas)
      : 0;

    if (restored > 0) {
      mostrarMensagem(t("messages.success.kmz_coverages_restored", { count: restored }), "sucesso");
    } else {
      antenas.length > 0
        ? mostrarMensagem(t("messages.success.kmz_loaded_select_tower"), "sucesso")
        : mostrarMensagem(t("messages.info.no_towers_found"), "info");
    }

    document.getElementById("simular-btn")?.classList.add("hidden");

    if (pivos.length > 0 || antenas.length > 0) {
      // Pula direto pra fazenda (sem animação): a animação longa disparava
      // carga de tiles nos níveis intermediários antes de chegar no destino.
      if (typeof fitMapToAllElements == "function") {
        fitMapToAllElements({ animate: false });
      } else {
        const points = [];
        pivos.forEach((p) => points.push([p.lat, p.lon]));
        antenas.forEach((a) => points.push([a.lat, a.lon]));
        points.length > 0 && map.fitBounds(points, { padding: [50, 50], animate: false });
      }
      updatePivotIcons(); // barato agora: só recria ícone se o tamanho mudou
    }

    atualizarPainelDados();
    document.getElementById("painel-dados")?.classList.remove("hidden");
    document.getElementById("painel-repetidoras")?.classList.remove("hidden");
    reposicionarPaineisLaterais();
    expandAllPanels();
  } catch (err) {
    console.error("Erro no upload do KMZ:", err);
    mostrarErroSeNaoAvisado(err, t("messages.errors.kmz_load_fail", { error: err.message }));
    updatePdfButtonState(false);
    updateKmzButtonState(false);
    await startNewSession();
  } finally {
    mostrarLoader(false);
    input.value = "";
  }
}

async function handleExportPdfReportClick() {
  if (!AppState.jobId || !AppState.currentProcessedKmzData) {
    mostrarMensagem(t("messages.errors.load_kmz_first"), "erro");
    return;
  }
  if (!AppState.antenaGlobal && AppState.repetidoras.length === 0 && AppState.lastPivosDataDrawn.length === 0 && AppState.lastBombasDataDrawn.length === 0) {
    mostrarMensagem(t("messages.errors.nothing_to_export"), "erro");
    return;
  }

  let fileHandle = null;
  try {
    fileHandle = await pickSaveTarget("relatorio-irricontrol.zip");
  } catch (err) {
    if (err?.name === "AbortError") return;
  }

  mostrarLoader(true);
  mostrarMensagem(t("messages.success.pdf_export_preparing"), "info");

  try {
    const visibleReps = AppState.repetidoras.filter((rep) => {
      const visibilityBtn = document.querySelector(`#rep-item-${rep.id} button[data-visible]`);
      return !visibilityBtn || visibilityBtn.getAttribute("data-visible") === "true";
    });

    const repetidorasData = visibleReps.map((rep) => ({
      nome: rep.nome,
      lat: rep.lat,
      lon: rep.lon,
      altura: rep.altura,
      altura_receiver: rep.altura_receiver,
      is_from_kmz: rep.is_from_kmz || false,
      sobre_pivo: rep.sobre_pivo || false,
      nome_manual: !!rep.nome_manual,
      type: rep.type || "default"
    }));

    const repetidorasDataKmz = visibleReps.filter((rep) => rep.imagem_filename).map((rep) => ({
      imagem: rep.imagem_filename,
      lat: rep.lat,
      lon: rep.lon,
      altura: rep.altura,
      sobre_pivo: rep.sobre_pivo,
      nome: rep.is_from_kmz || rep.nome_manual ? rep.nome : null,
      nome_manual: !!rep.nome_manual,
      type: rep.type || "default"
    }));

    let antenaPrincipalData = null;
    let imagemFilename = null;
    let boundsFile = null;

    if (AppState.antenaGlobal) {
      antenaPrincipalData = {
        nome: AppState.antenaGlobal.nome,
        lat: AppState.antenaGlobal.lat,
        lon: AppState.antenaGlobal.lon,
        altura: AppState.antenaGlobal.altura,
        altura_receiver: AppState.antenaGlobal.altura_receiver,
        nome_manual: !!AppState.antenaGlobal.nome_manual,
        type: AppState.antenaGlobal.type || "default"
      };
      imagemFilename = AppState.antenaGlobal.imagem_filename;
      imagemFilename && (boundsFile = imagemFilename.replace(/\.png$/, ".json"));
    }

    const pivosData = AppState.lastPivosDataDrawn.map((p) => ({
      nome: p.nome,
      lat: p.lat,
      lon: p.lon,
      fora: p.fora
    }));
    const bombasData = AppState.lastBombasDataDrawn.map((b) => ({
      nome: b.nome,
      lat: b.lat,
      lon: b.lon,
      fora: b.fora
    }));

    fitMapToAllElements();
    await new Promise((resolve) => setTimeout(resolve, 100));

    const mapImageBase64 = await captureMapSnapshot();
    typeof syncCiclosComPivos == "function" && syncCiclosComPivos();
    const payload = {
      job_id: AppState.jobId,
      language: localStorage.getItem("preferredLanguage") || "pt-br",
      template_id: AppState.templateSelecionado || document.getElementById("template-modelo").value,
      antena_principal_data: antenaPrincipalData,
      imagem: imagemFilename,
      bounds_file: boundsFile,
      pivos_data: pivosData,
      ciclos_data: AppState.ciclosGlobais,
      bombas_data: bombasData,
      repetidoras_data: repetidorasData,
      repetidoras_data_kmz: repetidorasDataKmz,
      map_image_base64: mapImageBase64
    };

    await exportBundle(payload, fileHandle);
    mostrarMensagem(t("messages.success.pdf_export_complete"), "sucesso");
  } catch (err) {
    console.error("Erro no processo de exportação do relatório:", err);
    mostrarErroSeNaoAvisado(err, t("messages.errors.pdf_export_fail", { error: err.message }));
  } finally {
    mostrarLoader(false);
  }
}

async function handleResetClick(notify = true, { forUpload = false } = {}) {
  typeof closeElevationProfile == "function" && closeElevationProfile();
  // Antes de zerar o estado: os modos de desenho/edição deixam listeners e
  // camadas no mapa que AppState.reset() não conhece.
  typeof teardownPivotDrawingModes == "function" && teardownPivotDrawingModes();
  typeof invalidatePendingReevaluations == "function" && invalidatePendingReevaluations();
  clearMapLayers();
  AppState.reset();
  // Carregando KMZ: o /kmz/processar já cria o job; não precisa de sessão vazia.
  forUpload || await startNewSession();

  ["btn-buscar-locais-repetidora", "btn-visada", "toggle-legenda", "toggle-antenas-legendas", "toggle-distancias-pivos", "btn-draw-pivot", "btn-draw-pivot-setorial", "btn-draw-pivot-pacman", "btn-draw-irripump", "editar-pivos", "btn-mover-pivo-sem-circulo", "btn-toggle-delete-pivo", "desfazer-edicao"].forEach((id) => {
    const el = document.getElementById(id);
    el && el.classList.remove("glass-button-active");
  });

  const editarPivosBtn = document.getElementById("editar-pivos");
  editarPivosBtn && (editarPivosBtn.innerHTML = '<i data-lucide="pencil" class="w-5 h-5"></i>');

  const desfazerBtn = document.getElementById("desfazer-edicao");
  desfazerBtn && desfazerBtn.classList.add("hidden");

  const moverPivoBtn = document.getElementById("btn-mover-pivo-sem-circulo");
  moverPivoBtn && moverPivoBtn.classList.add("hidden");

  const legendaBtn = document.getElementById("toggle-legenda");
  if (legendaBtn) {
    const icon = legendaBtn.querySelector(".sidebar-icon");
    const iconPath = "assets/images/captions.svg";
    icon && (icon.style.webkitMaskImage = `url(${iconPath})`, icon.style.maskImage = `url(${iconPath})`);
  }

  const antenaLegendaBtn = document.getElementById("toggle-antenas-legendas");
  if (antenaLegendaBtn) {
    const icon = antenaLegendaBtn.querySelector(".sidebar-icon");
    icon && (icon.style.webkitMaskImage = "url('assets/images/radio.svg')", icon.style.maskImage = "url('assets/images/radio.svg')");
  }

  updatePdfButtonState(false);
  updateKmzButtonState(false);

  if (map) {
    map.getContainer().style.cursor = "";
    window.candidateRepeaterSitesLayerGroup && window.candidateRepeaterSitesLayerGroup.clearLayers();
    // Os handlers de desenho já foram desligados em teardownPivotDrawingModes.
    // No upload o mapa vai direto pra fazenda depois; voltar pro Brasil
    // inteiro aqui só baixava tiles que nunca seriam vistos.
    forUpload || map.setView([-15, -55], 5);
  }

  document.getElementById("simular-btn")?.classList.add("hidden");

  const listaRepetidoras = document.getElementById("lista-repetidoras");
  listaRepetidoras && (listaRepetidoras.innerHTML = "");

  ["painel-repetidora", "desfazer-edicao"].forEach((id) => {
    const el = document.getElementById(id);
    el && el.classList.add("hidden");
  });

  updateDownloadActivePngsButtonState();

  const fileNameLabel = document.getElementById("nome-arquivo-label");
  if (fileNameLabel) {
    fileNameLabel.textContent = t("ui.labels.choose_kmz");
    fileNameLabel.hasAttribute("title") && fileNameLabel.removeAttribute("title");
    fileNameLabel.closest("label")?.classList.remove("has-file");
    delete fileNameLabel.dataset.fileName;
  }

  const fileInput = document.getElementById("arquivo");
  fileInput && (fileInput.value = "");

  const opacityRange = document.getElementById("range-opacidade");
  opacityRange && (opacityRange.value = 1);

  atualizarPainelDados();
  reposicionarPaineisLaterais();
  updateLegendsVisibility();
  notify && mostrarMensagem(t("messages.success.app_reset"), "sucesso");
  window.lucide?.createIcons?.();
}

async function handleExportClick() {
  if (!AppState.jobId) {
    mostrarMensagem(t("messages.errors.session_not_started"), "erro");
    return;
  }
  if (!AppState.antenaGlobal && AppState.repetidoras.length === 0) {
    mostrarMensagem(t("messages.errors.nothing_to_export"), "erro");
    return;
  }

  let fileHandle = null;
  try {
    fileHandle = await pickSaveTarget("estudo-irricontrol.kmz");
  } catch (err) {
    if (err?.name === "AbortError") return;
  }

  mostrarLoader(true);
  mostrarMensagem(t("messages.success.kmz_export_preparing"), "info");

  try {
    const repetidorasDataKmz = [];
    AppState.repetidoras.forEach((rep) => {
      const visibilityBtn = document.querySelector(`#rep-item-${rep.id} button[data-visible]`);
      (!visibilityBtn || visibilityBtn.getAttribute("data-visible") === "true") && rep.imagem_filename && repetidorasDataKmz.push({
        imagem: rep.imagem_filename,
        lat: rep.lat,
        lon: rep.lon,
        altura: rep.altura,
        sobre_pivo: rep.sobre_pivo,
        nome: rep.is_from_kmz || rep.nome_manual ? rep.nome : null,
        nome_manual: !!rep.nome_manual,
        type: rep.type || "default"
      });
    });

    let antenaPrincipalData = null;
    let imagemFilename = null;
    let boundsFile = null;

    if (AppState.antenaGlobal) {
      antenaPrincipalData = {
        nome: AppState.antenaGlobal.nome,
        lat: AppState.antenaGlobal.lat,
        lon: AppState.antenaGlobal.lon,
        altura: AppState.antenaGlobal.altura,
        altura_receiver: AppState.antenaGlobal.altura_receiver,
        nome_manual: !!AppState.antenaGlobal.nome_manual,
        type: AppState.antenaGlobal.type || "default"
      };
      imagemFilename = AppState.antenaGlobal.imagem_filename;
      imagemFilename && (boundsFile = imagemFilename.replace(/\.png$/, ".json"));
    }

    typeof syncCiclosComPivos == "function" && syncCiclosComPivos();
    const payload = {
      job_id: AppState.jobId,
      template_id: AppState.templateSelecionado || document.getElementById("template-modelo").value,
      language: localStorage.getItem("preferredLanguage") || "pt-br",
      antena_principal_data: antenaPrincipalData,
      imagem: imagemFilename,
      bounds_file: boundsFile,
      pivos_data: AppState.lastPivosDataDrawn,
      ciclos_data: AppState.ciclosGlobais,
      bombas_data: AppState.lastBombasDataDrawn,
      repetidoras_data: repetidorasDataKmz,
      document_name: fileHandle?.name ? fileHandle.name.replace(/\.(kmz|kml)$/i, "") : null
    };

    await exportKmz(payload, fileHandle);
    mostrarMensagem(t("messages.success.kmz_export_complete"), "sucesso");
  } catch (err) {
    console.error("Erro no processo de exportação KMZ:", err);
    mostrarErroSeNaoAvisado(err, t("messages.errors.generic_error", { error: err.message }));
  } finally {
    mostrarLoader(false);
  }
}

function updateActionButtonsI18n() {
  try {
    // Trocar o idioma reaplica o data-i18n do rótulo do KMZ ("Importar
    // Arquivo KMZ"); com arquivo carregado, volta a mostrar o nome dele.
    const fileNameLabel = document.getElementById("nome-arquivo-label");
    fileNameLabel?.dataset.fileName && (fileNameLabel.textContent = fileNameLabel.dataset.fileName);
    typeof atualizarPainelDados == "function" && atualizarPainelDados();

    const labelEl = document.querySelector('label[for="arquivo"]');
    if (labelEl) {
      const fileInput = document.getElementById("arquivo");
      let title = t("tooltips.load_kmz");
      fileInput?.files?.length > 0 && (title = fileInput.files[0].name || title);
      labelEl.setAttribute("title", title);
      labelEl.setAttribute("aria-label", t("ui.labels.choose_kmz"));
    }

    updateKmzButtonState(hasActiveCoverageOverlays());

    const resetBtn = document.getElementById("resetar-btn");
    resetBtn && (resetBtn.setAttribute("title", t("tooltips.reset")), resetBtn.setAttribute("aria-label", t("ui.buttons.reset")));
  } catch {}
}
