function handleReconfigMainStudy() {
  map.closePopup();
  const panel = document.getElementById("painel-repetidora");
  const alturaAntenaInput = document.getElementById("altura-antena-rep");
  const alturaReceiverInput = document.getElementById("altura-receiver-rep");

  if (AppState.antenaGlobal) {
    alturaAntenaInput.value = AppState.antenaGlobal.altura;
    alturaReceiverInput.value = AppState.antenaGlobal.altura_receiver;
    AppState.clickedCandidateData = AppState.antenaGlobal;
    AppState.ultimoCliqueFoiSobrePivo = false;
    AppState.coordenadaClicada = L.latLng(AppState.antenaGlobal.lat, AppState.antenaGlobal.lon);
    panel.classList.remove("hidden");
  }
}

async function handleDeleteMainStudy() {
  map.closePopup();
  if (!AppState.antenaGlobal) return;

  const originalCandidate = AppState.currentProcessedKmzData?.antenas.find((a) => a.lat === AppState.antenaGlobal.lat && a.lon === AppState.antenaGlobal.lon);

  AppState.marcadorAntena && map.removeLayer(AppState.marcadorAntena);
  AppState.antenaGlobal.overlay && map.removeLayer(AppState.antenaGlobal.overlay);
  AppState.antenaGlobal.label && map.removeLayer(AppState.antenaGlobal.label);
  document.getElementById("antena-item")?.remove();
  AppState.overlaysVisiveis = AppState.overlaysVisiveis.filter((o) => o !== AppState.antenaGlobal.overlay);
  AppState.marcadoresLegenda = AppState.marcadoresLegenda.filter((l) => l !== AppState.antenaGlobal.label);
  AppState.antenaGlobal = null;
  AppState.marcadorAntena = null;

  originalCandidate && drawAntenaCandidates([originalCandidate], { append: true });
  await reavaliarPivosViaAPI();
  atualizarPainelDados();
  updatePdfButtonState(hasActiveCoverageOverlays());
  updateKmzButtonState(hasActiveCoverageOverlays());
  updateDownloadActivePngsButtonState();
  mostrarMensagem(t("messages.success.main_study_removed"), "info");
}

// Coloca a antena principal no mapa (marcador, rótulo, cobertura e painel).
// Usado pela simulação e pela abertura de um KMZ com coberturas.
function _mountMainStudy(candidate, imagemUrl, bounds) {
  const imagemFilename = imagemUrl ? imagemUrl.split("/").pop() : null;
  AppState.antenaGlobal = {
    ...candidate,
    overlay: drawImageOverlay(imagemUrl, bounds),
    bounds: bounds,
    imagem_filename: imagemFilename,
    type: candidate.type || "default",
    // Ao reconfigurar, o candidato já é a antena atual (talvez renomeada):
    // preserva o nome original, senão "Restaurar nome original" devolvia o manual.
    original_name: candidate.original_name ?? candidate.nome,
    is_from_kmz: true,
    had_height_in_kmz: candidate.had_height_in_kmz || false
  };

  AppState.marcadorAntena = L.marker([AppState.antenaGlobal.lat, AppState.antenaGlobal.lon], { icon: antenaIcon }).addTo(map);

  AppState.marcadorAntena.on("click", (event) => {
    L.DomEvent.stopPropagation(event);
    if (AppState.modoPerfilElevacao) { typeof elevationProfileAddPoint == "function" && elevationProfileAddPoint(event.target.getLatLng()); return; }
    typeof handleSpecialMarkerSelection == "function" && handleSpecialMarkerSelection(event.target);
    handleReconfigMainStudy();
  });

  AppState.marcadorAntena.on("contextmenu", (event) => {
    L.DomEvent.stop(event);
    showRenameRepeaterMenu(AppState.marcadorAntena, AppState.antenaGlobal.nome, true, null);
  });

  const tooltipHtml = `<div style="text-align: center;">${AppState.antenaGlobal.altura !== null ? `<span>${t("ui.labels.antenna_height_tooltip", { height: AppState.antenaGlobal.altura })}</span>` : ""}<span>${t("ui.labels.receiver_height_tooltip", { height: AppState.antenaGlobal.altura_receiver })}</span></div>`;
  AppState.marcadorAntena.bindTooltip(tooltipHtml, {
    permanent: false,
    direction: "top",
    offset: [0, -40],
    className: "tooltip-sinal"
  });

  const label = getFormattedAntennaOrRepeaterName(AppState.antenaGlobal);
  const labelWidth = label.length * 7 + 10;
  const labelMarker = L.marker([AppState.antenaGlobal.lat, AppState.antenaGlobal.lon], {
    icon: L.divIcon({
      className: "label-pivo",
      html: escapeHtml(label),
      iconSize: [labelWidth, 20],
      iconAnchor: [labelWidth / 2, 45]
    }),
    labelType: "antena"
  }).addTo(map);

  AppState.marcadoresLegenda.push(labelMarker);
  typeof updateLegendsVisibility == "function" && updateLegendsVisibility(); // respeita legendas desligadas
  AppState.antenaGlobal.label = labelMarker;
  addAntenaAoPainel(AppState.antenaGlobal);
}

async function startMainSimulation(candidate) {
  if (!candidate || !AppState.jobId) {
    mostrarMensagem(t("messages.errors.invalid_data_or_session"), "erro");
    return;
  }

  mostrarLoader(true);
  map?.closePopup();

  // O estudo anterior só é removido DEPOIS que a nova simulação deu certo.
  // Antes ele era apagado primeiro: se a CloudRF falhasse ao reconfigurar a
  // torre, o usuário perdia o estudo que já estava pronto.
  let previousStudyReplaced = false;

  try {
    AppState.templateSelecionado = document.getElementById("template-modelo").value;

    const pivosAtuais = (AppState.lastPivosDataDrawn || []).map((p) => ({
      nome: p.nome,
      lat: p.lat,
      lon: p.lon,
      type: "pivo"
    }));
    const bombasAtuais = (AppState.lastBombasDataDrawn || []).map((b) => ({
      nome: b.nome,
      lat: b.lat,
      lon: b.lon,
      type: "bomba"
    }));
    // Só os campos que o backend usa. Não dá mais pra espalhar "...candidate":
    // ao reconfigurar, ele carrega o overlay/rótulo do estudo atual, que agora
    // continuam no mapa durante a chamada (e camada do Leaflet não vira JSON).
    const requestPayload = {
      job_id: AppState.jobId,
      nome: candidate.nome,
      lat: candidate.lat,
      lon: candidate.lon,
      altura: candidate.altura,
      altura_receiver: candidate.altura_receiver,
      pivos_atuais: pivosAtuais,
      bombas_atuais: bombasAtuais,
      template: AppState.templateSelecionado
    };

    const result = await simulateSignal(requestPayload);

    if (AppState.antenaGlobal) {
      AppState.antenaGlobal.overlay && map.removeLayer(AppState.antenaGlobal.overlay);
      AppState.antenaGlobal.label && map.removeLayer(AppState.antenaGlobal.label);
      AppState.overlaysVisiveis = AppState.overlaysVisiveis.filter((o) => o !== AppState.antenaGlobal.overlay);
      AppState.marcadoresLegenda = AppState.marcadoresLegenda.filter((l) => l !== AppState.antenaGlobal.label);
    }
    AppState.marcadorAntena && map.removeLayer(AppState.marcadorAntena);
    previousStudyReplaced = true;

    if (AppState.antenaCandidatesLayerGroup) {
      const candidateId = `candidate-${candidate.nome}-${candidate.lat}`;
      const layersToRemove = [];
      AppState.antenaCandidatesLayerGroup.eachLayer((layer) => {
        layer.options.customId === candidateId && layersToRemove.push(layer);
      });
      layersToRemove.forEach((layer) => AppState.antenaCandidatesLayerGroup.removeLayer(layer));
      AppState.marcadoresLegenda = AppState.marcadoresLegenda.filter((l) => l.options.customId !== candidateId);
    }

    _mountMainStudy(candidate, result.imagem_salva, result.bounds);

    // Este resultado é o mais novo: uma reavaliação pedida antes e que
    // responda depois não pode sobrescrevê-lo.
    typeof invalidatePendingReevaluations == "function" && invalidatePendingReevaluations();

    if (result.pivos) {
      AppState.lastPivosDataDrawn = mergeCoverageStatus(AppState.lastPivosDataDrawn, result.pivos);
      drawPivos(AppState.lastPivosDataDrawn, false);
    }

    if (result.bombas) {
      AppState.lastBombasDataDrawn = AppState.lastBombasDataDrawn.map((b) => {
        const updated = findMatchingBomba(result.bombas, b);
        return updated ? { ...b, fora: updated.fora } : b;
      });
      drawBombas(AppState.lastBombasDataDrawn);
    }

    atualizarPainelDados();
    mostrarMensagem(t("messages.success.simulation_complete"), "sucesso");
    updateDownloadActivePngsButtonState();
    updatePdfButtonState(hasActiveCoverageOverlays());
    updateKmzButtonState(hasActiveCoverageOverlays());
    fitMapToAllElements();
  } catch (err) {
    console.error("Erro ao simular sinal:", err);
    mostrarErroSeNaoAvisado(err, t("messages.errors.simulation_fail", { error: err.message }));
    // Falhou antes de trocar: o estudo anterior (se havia) continua valendo.
    previousStudyReplaced && (AppState.antenaGlobal = null);
  } finally {
    mostrarLoader(false);
  }
}

function countEntitiesWithBaseName(baseName, exclude = null) {
  let count = 0;
  const escaped = escapeRegExp(baseName.trim());
  const pattern = new RegExp(`^${escaped}( \\d+)?$`, "i");
  const entities = [AppState.antenaGlobal, ...AppState.repetidoras].filter(Boolean);

  for (const entity of entities) {
    if (exclude) {
      const sameId = entity.id && entity.id === exclude.id;
      const sameMainAntenna = entity === AppState.antenaGlobal && exclude === AppState.antenaGlobal;
      if (sameId || sameMainAntenna) continue;
    }
    entity.nome && pattern.test(entity.nome) && count++;
  }

  return count;
}

function findNextSequentialNumberForType(baseName, exclude = null) {
  const usedNumbers = [];
  const escaped = escapeRegExp(baseName.trim());
  const pattern = new RegExp(`^${escaped}\\s+(\\d+)$`, "i");

  [AppState.antenaGlobal, ...AppState.repetidoras].filter(Boolean).forEach((entity) => {
    if (exclude) {
      const sameId = entity.id && entity.id === exclude.id;
      const sameMainAntenna = entity === AppState.antenaGlobal && exclude === AppState.antenaGlobal;
      if (sameId || sameMainAntenna) return;
    }
    if (entity.nome) {
      const match = entity.nome.match(pattern);
      match && match[1] && usedNumbers.push(parseInt(match[1], 10));
    }
  });

  return usedNumbers.length === 0 ? 1 : Math.max(...usedNumbers) + 1;
}

function handleRenameRepeater(repeaterId, newType) {
  const repeater = AppState.repetidoras.find((r) => r.id === repeaterId);
  if (!repeater) return;

  // Escolher um tipo no menu = quer o nome automático ("Repetidora Solar Torre - 5m").
  repeater.nome_manual = false;
  repeater.type = newType;
  if (newType !== "default") {
    const baseName = t(`entity_names.${newType}`);
    if (countEntitiesWithBaseName(baseName, repeater) === 0) {
      repeater.nome = baseName;
    } else {
      const nextNumber = findNextSequentialNumberForType(baseName, repeater);
      repeater.nome = `${baseName} ${nextNumber}`;
    }
  } else {
    repeater.nome = repeater.original_name;
  }

  typeof updateAntenaOrRepeaterLabel == "function" && updateAntenaOrRepeaterLabel(repeater);
  const labelSpan = document.querySelector(`#rep-item-${repeater.id} span`);
  labelSpan && (labelSpan.textContent = getFormattedAntennaOrRepeaterName(repeater, false));
  atualizarPainelDados();
  mostrarMensagem(t("messages.success.repeater_renamed", { name: getFormattedAntennaOrRepeaterName(repeater) }), "sucesso");
}

function handleRenameMainAntenna(newType) {
  if (!AppState.antenaGlobal) return;

  AppState.antenaGlobal.nome_manual = false;
  AppState.antenaGlobal.type = newType;
  if (newType !== "default") {
    const baseName = t(`entity_names.${newType}`);
    if (countEntitiesWithBaseName(baseName, AppState.antenaGlobal) === 0) {
      AppState.antenaGlobal.nome = baseName;
    } else {
      const nextNumber = findNextSequentialNumberForType(baseName, AppState.antenaGlobal);
      AppState.antenaGlobal.nome = `${baseName} ${nextNumber}`;
    }
  } else {
    AppState.antenaGlobal.nome = AppState.antenaGlobal.original_name;
  }

  typeof updateAntenaOrRepeaterLabel == "function" && updateAntenaOrRepeaterLabel(AppState.antenaGlobal);
  const labelSpan = document.querySelector("#antena-item span");
  labelSpan && (labelSpan.textContent = getFormattedAntennaOrRepeaterName(AppState.antenaGlobal, false));
  atualizarPainelDados();
  mostrarMensagem(t("messages.success.main_antenna_renamed", { name: getFormattedAntennaOrRepeaterName(AppState.antenaGlobal) }), "sucesso");
  setTimeout(removeRenameMenu, 50);
}

async function handleMapClick(event) {
  if (event.originalEvent?.target?.closest?.(".leaflet-marker-icon")) return;

  deselectAllMarkers();
  if (AppState.modoDesenhoPivoSetorial || AppState.modoDesenhoPivo || AppState.modoDesenhoPivoPacman) return;

  if (AppState.modoDesenhoIrripump) {
    handleIrripumpDrawClick(event);
    return;
  }

  if (AppState.modoEdicaoPivos || AppState.modoPerfilElevacao) return;

  AppState.clickedCandidateData = null;
  AppState.ultimoCliqueFoiSobrePivo = false;
  AppState.coordenadaClicada = event.latlng;
  typeof removePositioningMarker == "function" && removePositioningMarker();

  AppState.marcadorPosicionamento = L.marker(AppState.coordenadaClicada, {
    icon: posicionamentoIcon,
    interactive: false,
    opacity: 0.7,
    zIndexOffset: 1000
  }).addTo(map);

  document.getElementById("painel-repetidora")?.classList.remove("hidden");

  const alturaAntenaInput = document.getElementById("altura-antena-rep");
  const alturaReceiverInput = document.getElementById("altura-receiver-rep");
  alturaAntenaInput && (alturaAntenaInput.value = 5);
  alturaReceiverInput && (alturaReceiverInput.value = 3);
}

// Altura válida para simular: número, maior que 0 e até 300 m (mesmo limite
// do backend). Campo vazio vira NaN e antes ia pro servidor como "null".
const MAX_SIM_HEIGHT_METERS = 300;

function isValidSimHeight(value) {
  return Number.isFinite(value) && value > 0 && value <= MAX_SIM_HEIGHT_METERS;
}

// Repetidora "em cima do pivô": clique no ponto do pivô ou a até 60 m do
// centro de algum pivô (o clique raramente cai exatamente no centro).
const PIVOT_CENTER_SNAP_METERS = 60;

function isNearPivotCenter(latlng) {
  if (!latlng) return false;
  const point = L.latLng(latlng);
  return (AppState.lastPivosDataDrawn || []).some((p) => point.distanceTo(L.latLng(p.lat, p.lon)) <= PIVOT_CENTER_SNAP_METERS);
}

async function handleConfirmRepetidoraClick() {
  if (!AppState.coordenadaClicada || !AppState.jobId) {
    mostrarMensagem(t("messages.errors.invalid_data_or_session"), "erro");
    return;
  }

  const alturaAntena = parseFloat(document.getElementById("altura-antena-rep").value);
  const alturaReceiver = parseFloat(document.getElementById("altura-receiver-rep").value);
  if (!isValidSimHeight(alturaAntena) || !isValidSimHeight(alturaReceiver)) {
    mostrarMensagem(t("messages.errors.invalid_height"), "erro");
    return;
  }
  AppState.templateSelecionado = document.getElementById("template-modelo").value;
  mostrarLoader(true);

  // Só a repetidora criada NESTA chamada pode ser desfeita no erro.
  let repeater = null;
  try {
    if (AppState.antenaGlobal && AppState.clickedCandidateData && AppState.clickedCandidateData.lat === AppState.antenaGlobal.lat && AppState.clickedCandidateData.lon === AppState.antenaGlobal.lon) {
      const updatedCandidate = { ...AppState.antenaGlobal, altura: alturaAntena, altura_receiver: alturaReceiver };
      await startMainSimulation(updatedCandidate);
      AppState.clickedCandidateData = null;
      return;
    }

    if (!AppState.antenaGlobal) {
      let candidate;
      if (AppState.clickedCandidateData) {
        candidate = { ...AppState.clickedCandidateData };
      } else if (AppState.coordenadaClicada) {
        const nextId = AppState.idsDisponiveis.length > 0 ? AppState.idsDisponiveis.shift() : ++AppState.contadorRepetidoras;
        const name = `${t("ui.labels.repeater")} ${nextId}`;
        candidate = {
          nome: name,
          original_name: name,
          lat: AppState.coordenadaClicada.lat,
          lon: AppState.coordenadaClicada.lng,
          type: "default",
          is_from_kmz: false,
          had_height_in_kmz: false
        };
      } else {
        mostrarMensagem(t("messages.errors.invalid_data_or_session"), "erro");
        mostrarLoader(false);
        return;
      }

      AppState.clickedCandidateData = null;
      typeof removePositioningMarker == "function" && removePositioningMarker();
      await startMainSimulation({
        ...candidate,
        altura: alturaAntena || candidate.altura,
        altura_receiver: alturaReceiver || candidate.altura_receiver
      });
      return;
    }

    typeof removePositioningMarker == "function" && removePositioningMarker();

    const nextId = AppState.idsDisponiveis.length > 0 ? AppState.idsDisponiveis.shift() : ++AppState.contadorRepetidoras;
    const name = `${t("ui.labels.repeater")} ${nextId}`;
    const marker = L.marker(AppState.coordenadaClicada, { icon: antenaIcon }).addTo(map);

    marker.on("click", (event) => {
      L.DomEvent.stopPropagation(event);
      if (AppState.modoPerfilElevacao) { typeof elevationProfileAddPoint == "function" && elevationProfileAddPoint(event.target.getLatLng()); return; }
      typeof handleSpecialMarkerSelection == "function" && handleSpecialMarkerSelection(event.target);
    });

    repeater = {
      id: nextId,
      marker,
      overlay: null,
      label: null,
      altura: alturaAntena,
      altura_receiver: alturaReceiver,
      lat: AppState.coordenadaClicada.lat,
      lon: AppState.coordenadaClicada.lng,
      imagem_filename: null,
      sobre_pivo: AppState.ultimoCliqueFoiSobrePivo || isNearPivotCenter(AppState.coordenadaClicada),
      nome: name,
      original_name: name,
      is_from_kmz: false,
      type: "default",
      had_height_in_kmz: false
    };

    const label = getFormattedAntennaOrRepeaterName(repeater);
    const labelWidth = label.length * 7 + 10;
    const labelMarker = L.marker(AppState.coordenadaClicada, {
      icon: L.divIcon({
        className: "label-pivo",
        html: escapeHtml(label),
        iconSize: [labelWidth, 20],
        iconAnchor: [labelWidth / 2, 45]
      }),
      labelType: "repetidora"
    }).addTo(map);

    AppState.marcadoresLegenda.push(labelMarker);
    typeof updateLegendsVisibility == "function" && updateLegendsVisibility(); // respeita legendas desligadas
    repeater.label = labelMarker;

    const tooltipHtml = `<div style="text-align: center;">${alturaAntena !== null ? `<span>${t("ui.labels.antenna_height_tooltip", { height: alturaAntena })}</span>` : ""}<span>${t("ui.labels.receiver_height_tooltip", { height: alturaReceiver })}</span></div>`;
    marker.bindTooltip(tooltipHtml, {
      permanent: false,
      direction: "top",
      offset: [0, -40],
      className: "tooltip-sinal"
    });

    AppState.repetidoras.push(repeater);

    const pivosAtuais = AppState.lastPivosDataDrawn.map((p) => ({
      nome: p.nome,
      lat: p.lat,
      lon: p.lon,
      type: "pivo"
    }));
    const bombasAtuais = (AppState.lastBombasDataDrawn || []).map((b) => ({
      nome: b.nome,
      lat: b.lat,
      lon: b.lon,
      type: "bomba"
    }));
    const requestPayload = {
      job_id: AppState.jobId,
      lat: repeater.lat,
      lon: repeater.lon,
      altura: repeater.altura,
      altura_receiver: repeater.altura_receiver,
      pivos_atuais: pivosAtuais,
      bombas_atuais: bombasAtuais,
      template: AppState.templateSelecionado
    };

    const result = await simulateManual(requestPayload);
    repeater.overlay = drawImageOverlay(result.imagem_salva, result.bounds);
    repeater.imagem_filename = result.imagem_filename.split("/").pop();
    addRepetidoraNoPainel(repeater);
    await reavaliarPivosViaAPI();
    mostrarMensagem(t("messages.success.repeater_added", { name: getFormattedAntennaOrRepeaterName(repeater) }), "sucesso");
    updateDownloadActivePngsButtonState();
    updatePdfButtonState(hasActiveCoverageOverlays());
    updateKmzButtonState(hasActiveCoverageOverlays());
    fitMapToAllElements();
  } catch (err) {
    mostrarErroSeNaoAvisado(err, t("messages.errors.simulation_fail", { error: err.message }));
    // Antes era AppState.repetidoras.pop(): se o erro vinha do ramo do estudo
    // principal, removia do mapa uma repetidora que já existia. E o número e o
    // overlay da que falhou ficavam presos.
    if (repeater && !repeater.imagem_filename) {
      const failed = repeater;
      failed.marker && map.removeLayer(failed.marker);
      failed.label && map.removeLayer(failed.label);
      failed.overlay && map.removeLayer(failed.overlay);
      document.getElementById(`rep-item-${failed.id}`)?.remove();
      AppState.repetidoras = AppState.repetidoras.filter((r) => r !== failed);
      AppState.marcadoresLegenda = AppState.marcadoresLegenda.filter((l) => l !== failed.label);
      failed.overlay && (AppState.overlaysVisiveis = AppState.overlaysVisiveis.filter((o) => o !== failed.overlay));
      AppState.idsDisponiveis.includes(failed.id) || (AppState.idsDisponiveis.push(failed.id), AppState.idsDisponiveis.sort((a, b) => a - b));
    }
  } finally {
    mostrarLoader(false);
    AppState.coordenadaClicada = null;
    // Sem ponto clicado o painel não tem o que simular: volta a travar
    // (desktop) / fechar (mobile) até o próximo clique no mapa.
    document.getElementById("painel-repetidora")?.classList.add("hidden");
    atualizarPainelDados();
    reposicionarPaineisLaterais();
  }
}

function handleBuscarLocaisRepetidoraActivation() {
  const activating = !AppState.modoBuscaLocalRepetidora;
  activating && deactivateAllModes();
  AppState.modoBuscaLocalRepetidora = activating;

  const btn = document.getElementById("btn-buscar-locais-repetidora");
  btn && btn.classList.toggle("glass-button-active", activating);

  if (activating) {
    mostrarMensagem(t("messages.info.los_mode_on"), "sucesso");
    AppState.pivoAlvoParaLocalRepetidora = null;
    AppState.marcadorPosicionamento && typeof removePositioningMarker == "function" && removePositioningMarker();
    document.getElementById("painel-repetidora")?.classList.add("hidden");
    map && (map.getContainer().style.cursor = "crosshair");
  } else {
    AppState.xSelecionadoMarker && (map.removeLayer(AppState.xSelecionadoMarker), AppState.xSelecionadoMarker = null);
    mostrarMensagem(t("messages.info.los_mode_off_find_repeater"), "sucesso");
    mostrarMensagem(t("messages.info.find_repeater_long_process_warning"), "info");
    AppState.pivoAlvoParaLocalRepetidora = null;
    map && (map.getContainer().style.cursor = "");
    window.candidateRepeaterSitesLayerGroup && window.candidateRepeaterSitesLayerGroup.clearLayers();
  }
}

async function handlePivotSelectionForRepeaterSite(pivotData, marker) {
  if (!AppState.modoBuscaLocalRepetidora) return;

  if (!AppState.jobId) {
    mostrarMensagem(t("messages.errors.run_study_first"), "erro");
    return;
  }

  const pivot = AppState.lastPivosDataDrawn.find((p) => p.nome === pivotData.nome);
  if (pivot && !pivot.fora) {
    mostrarMensagem(t("messages.errors.select_uncovered_pivot"), "erro");
    return;
  }

  AppState.xSelecionadoMarker && (map.removeLayer(AppState.xSelecionadoMarker), AppState.xSelecionadoMarker = null);
  AppState.pivoAlvoParaLocalRepetidora = {
    nome: pivotData.nome,
    lat: marker.getLatLng().lat,
    lon: marker.getLatLng().lng,
    altura_receiver: AppState.antenaGlobal && typeof AppState.antenaGlobal.altura_receiver == "number" ? AppState.antenaGlobal.altura_receiver : 3
  };
  mostrarMensagem(t("messages.info.target_pivot_selected", { name: AppState.pivoAlvoParaLocalRepetidora.nome }), "info");

  const loaderTips = [
    t("messages.info.find_repeater_long_process_warning"),
    t("loader_tips.inaccurate_search"),
    t("loader_tips.try_manual_repeater"),
    t("loader_tips.consider_nearby_locations"),
    t("loader_tips.blocked_los_compensation")
  ];
  mostrarLoader(true, loaderTips);
  map && (map.getContainer().style.cursor = "wait");

  const activeOverlays = [];
  const antennaVisibilityBtn = document.querySelector("#antena-item button[data-visible]");
  const antennaIsVisible = !antennaVisibilityBtn || antennaVisibilityBtn.getAttribute("data-visible") === "true";

  if (AppState.antenaGlobal?.overlay && map.hasLayer(AppState.antenaGlobal.overlay) && antennaIsVisible && AppState.antenaGlobal.imagem_filename) {
    const bounds = AppState.antenaGlobal.overlay.getBounds();
    activeOverlays.push({
      id: "antena_principal",
      imagem: AppState.antenaGlobal.imagem_filename,
      bounds: [bounds.getSouth(), bounds.getWest(), bounds.getNorth(), bounds.getEast()]
    });
  }

  AppState.repetidoras.forEach((rep) => {
    const visibilityBtn = document.querySelector(`#rep-item-${rep.id} button[data-visible]`);
    const isVisible = !visibilityBtn || visibilityBtn.getAttribute("data-visible") === "true";
    if (rep.overlay && map.hasLayer(rep.overlay) && isVisible && rep.imagem_filename) {
      const bounds = rep.overlay.getBounds();
      activeOverlays.push({
        id: `repetidora_${rep.id}`,
        imagem: rep.imagem_filename,
        bounds: [bounds.getSouth(), bounds.getWest(), bounds.getNorth(), bounds.getEast()]
      });
    }
  });

  if (activeOverlays.length === 0) {
    mostrarMensagem(t("messages.errors.no_coverage_to_search"), "erro");
    mostrarLoader(false);
    map && (map.getContainer().style.cursor = AppState.modoBuscaLocalRepetidora ? "crosshair" : "");
    return;
  }

  try {
    const requestPayload = {
      job_id: AppState.jobId,
      target_pivot_lat: AppState.pivoAlvoParaLocalRepetidora.lat,
      target_pivot_lon: AppState.pivoAlvoParaLocalRepetidora.lon,
      target_pivot_nome: AppState.pivoAlvoParaLocalRepetidora.nome,
      altura_antena_repetidora_proposta: parseFloat(document.getElementById("altura-antena-rep").value) || 5,
      altura_receiver_pivo: AppState.pivoAlvoParaLocalRepetidora.altura_receiver,
      active_overlays: activeOverlays,
      pivot_polygons_coords: AppState.ciclosGlobais ? AppState.ciclosGlobais.map((c) => c.coordenadas) : []
    };
    const result = await findHighPointsForRepeater(requestPayload);

    window.candidateRepeaterSitesLayerGroup && window.candidateRepeaterSitesLayerGroup.clearLayers();

    if (result?.candidate_sites?.length > 0) {
      drawCandidateRepeaterSites(result.candidate_sites, AppState.pivoAlvoParaLocalRepetidora);
      mostrarMensagem(t("messages.success.found_candidate_sites", { count: result.candidate_sites.length }), "sucesso");
    } else {
      mostrarMensagem(t("messages.info.no_promising_sites_found"), "info");
    }
  } catch (err) {
    console.error("Erro ao buscar locais para repetidora:", err);
    mostrarErroSeNaoAvisado(err, t("messages.errors.find_repeater_fail", { error: err.message || t("messages.errors.unknown_error") }));
  } finally {
    mostrarLoader(false);
    map && (map.getContainer().style.cursor = AppState.modoBuscaLocalRepetidora ? "crosshair" : "");
  }
}

async function handleDownloadActivePngsClick() {
  if (!AppState.jobId) {
    mostrarMensagem(t("messages.errors.session_not_started"), "erro");
    return;
  }

  const repetidorasData = [];
  const antennaVisibilityBtn = document.querySelector("#antena-item button[data-visible]");
  const antennaIsVisible = !antennaVisibilityBtn || antennaVisibilityBtn.getAttribute("data-visible") === "true";

  let antenaPrincipalData = null;
  let imagemFilename = null;
  let boundsFile = null;

  if (AppState.antenaGlobal && AppState.antenaGlobal.imagem_filename && antennaIsVisible) {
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
    boundsFile = imagemFilename.replace(/\.png$/, ".json");
  }

  AppState.repetidoras.forEach((rep) => {
    const visibilityBtn = document.querySelector(`#rep-item-${rep.id} button[data-visible]`);
    const isVisible = !visibilityBtn || visibilityBtn.getAttribute("data-visible") === "true";
    isVisible && rep.imagem_filename && repetidorasData.push({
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

  if (!antenaPrincipalData && repetidorasData.length === 0) {
    mostrarMensagem(t("messages.info.no_active_png_overlays"), "info");
    return;
  }

  try {
    mostrarLoader(true);
    const payload = {
      job_id: AppState.jobId,
      template_id: AppState.templateSelecionado || document.getElementById("template-modelo").value,
      language: localStorage.getItem("preferredLanguage") || "pt-br",
      antena_principal_data: antenaPrincipalData,
      imagem: imagemFilename,
      bounds_file: boundsFile,
      pivos_data: [],
      ciclos_data: [],
      bombas_data: [],
      repetidoras_data: repetidorasData
    };
    await exportKmz(payload);
  } catch (err) {
    mostrarErroSeNaoAvisado(err, t("messages.errors.generic_error", { error: err.message }));
  } finally {
    mostrarLoader(false);
  }
}

// ---------------------------------------------------------------------------
// KMZ exportado pelo app: abre de volta as coberturas (PNG verdes)
// ---------------------------------------------------------------------------
const _KMZ_HEIGHT_SUFFIX = /(?:\s*-?\s*\d+(?:[.,]\d+)?\s*m(?:etros)?)+$/i;

// Se o nome é um nome automático (ex.: "Repetidora Solar Poste - 20m"),
// devolve o tipo que gera esse nome. Assim a repetidora volta com o tipo certo.
function _inferRepeaterTypeFromName(nome, altura, isMain) {
  const name = String(nome || "").trim().toLowerCase();
  if (!name) return null;
  const types = ["central", "central_repeater_combined", "tower", "pole", "water_tank", "irrimesh"];
  const tries = types.map((type) => ({ type, sobre_pivo: false }));
  !isMain && tries.push({ type: "default", sobre_pivo: true }, { type: "default", sobre_pivo: false });
  return tries.find((c) => getAutoRepeaterName({ ...c, altura }).trim().toLowerCase() === name) || null;
}

// O nome da subpasta do KMZ termina com o id do template (kmz_exporter).
function _selectTemplateFromKmz(coberturas) {
  const select = document.getElementById("template-modelo");
  if (!select) return;
  const values = Array.from(select.options).map((o) => o.value).filter(Boolean);
  for (const cob of coberturas) {
    const folder = String(cob.folder_name || "");
    const match = values.filter((v) => folder.endsWith(`_${v}`)).sort((a, b) => b.length - a.length)[0];
    if (match) {
      if (select.value !== match) {
        select.value = match;
        select.dispatchEvent(new Event("change"));
      }
      AppState.templateSelecionado = match;
      return;
    }
  }
}

function _mountRestoredRepeater(cob, rxDefault) {
  const latlng = L.latLng(cob.lat, cob.lon);
  const altura = Number.isFinite(cob.altura) ? cob.altura : null;
  const nextId = AppState.idsDisponiveis.length > 0 ? AppState.idsDisponiveis.shift() : ++AppState.contadorRepetidoras;
  const inferred = _inferRepeaterTypeFromName(cob.nome, altura, false);

  const marker = L.marker(latlng, { icon: antenaIcon }).addTo(map);
  marker.on("click", (event) => {
    L.DomEvent.stopPropagation(event);
    if (AppState.modoPerfilElevacao) { typeof elevationProfileAddPoint == "function" && elevationProfileAddPoint(event.target.getLatLng()); return; }
    typeof handleSpecialMarkerSelection == "function" && handleSpecialMarkerSelection(event.target);
  });

  const repeater = {
    id: nextId,
    marker,
    overlay: drawImageOverlay(cob.imagem_salva, cob.bounds),
    label: null,
    altura,
    altura_receiver: Number.isFinite(cob.altura_receiver) ? cob.altura_receiver : rxDefault,
    lat: latlng.lat,
    lon: latlng.lng,
    imagem_filename: cob.imagem_filename,
    sobre_pivo: inferred ? inferred.sobre_pivo : isNearPivotCenter(latlng),
    // Nome automático reconhecido: volta com o tipo. Senão, mantém o nome do KMZ.
    nome: inferred ? `${t("ui.labels.repeater")} ${nextId}` : (cob.nome || `${t("ui.labels.repeater")} ${nextId}`),
    original_name: cob.nome || "",
    nome_manual: !inferred && !!cob.nome,
    is_from_kmz: false,
    type: inferred ? inferred.type : "default",
    had_height_in_kmz: false
  };

  const label = getFormattedAntennaOrRepeaterName(repeater);
  const labelWidth = label.length * 7 + 10;
  const labelMarker = L.marker(latlng, {
    icon: L.divIcon({
      className: "label-pivo",
      html: escapeHtml(label),
      iconSize: [labelWidth, 20],
      iconAnchor: [labelWidth / 2, 45]
    }),
    labelType: "repetidora"
  }).addTo(map);
  AppState.marcadoresLegenda.push(labelMarker);
  typeof updateLegendsVisibility == "function" && updateLegendsVisibility(); // respeita legendas desligadas
  repeater.label = labelMarker;

  const tooltipHtml = `<div style="text-align: center;">${altura !== null ? `<span>${t("ui.labels.antenna_height_tooltip", { height: altura })}</span>` : ""}<span>${t("ui.labels.receiver_height_tooltip", { height: repeater.altura_receiver })}</span></div>`;
  marker.bindTooltip(tooltipHtml, { permanent: false, direction: "top", offset: [0, -40], className: "tooltip-sinal" });

  AppState.repetidoras.push(repeater);
  addRepetidoraNoPainel(repeater);
  return repeater;
}

// A 1ª cobertura vira a antena principal e as outras viram repetidoras.
// Não chama a CloudRF: usa os PNGs do próprio KMZ.
async function restoreCoveragesFromKmz(coberturas) {
  const list = (coberturas || []).filter((c) => c && c.imagem_salva && Array.isArray(c.bounds) && c.bounds.length === 4);
  if (list.length === 0) return 0;

  _selectTemplateFromKmz(list);
  const rxDefault = parseFloat(document.getElementById("altura-receiver-rep")?.value) || 3;
  const [principal, ...repetidoras] = list;

  const alturaPrincipal = Number.isFinite(principal.altura) ? principal.altura : null;
  const nomePrincipal = principal.nome || t("ui.labels.main_antenna_default");
  const inferredMain = _inferRepeaterTypeFromName(nomePrincipal, alturaPrincipal, true);
  _mountMainStudy({
    nome: nomePrincipal,
    original_name: nomePrincipal,
    lat: principal.lat,
    lon: principal.lon,
    altura: alturaPrincipal,
    altura_receiver: Number.isFinite(principal.altura_receiver) ? principal.altura_receiver : rxDefault,
    type: inferredMain ? inferredMain.type : "default",
    had_height_in_kmz: !inferredMain && _KMZ_HEIGHT_SUFFIX.test(nomePrincipal)
  }, principal.imagem_salva, principal.bounds);

  repetidoras.forEach((cob) => _mountRestoredRepeater(cob, rxDefault));

  await reavaliarPivosViaAPI();
  atualizarPainelDados();
  updateDownloadActivePngsButtonState();
  updatePdfButtonState(hasActiveCoverageOverlays());
  updateKmzButtonState(hasActiveCoverageOverlays());
  typeof renderProjectTree == "function" && renderProjectTree();
  return list.length;
}

function hasActiveCoverageOverlays() {
  if (!AppState.jobId) return false;
  if (AppState.antenaGlobal && AppState.antenaGlobal.imagem_filename) return true;
  for (const rep of AppState.repetidoras) {
    if (rep.imagem_filename) return true;
  }
  return false;
}

function updateDownloadActivePngsButtonState() {
  const btn = document.getElementById("btn-download-active-pngs");
  btn && (btn.disabled = !hasActiveCoverageOverlays());
}

function removePositioningMarker() {
  AppState.marcadorPosicionamento && map.hasLayer(AppState.marcadorPosicionamento) && (map.removeLayer(AppState.marcadorPosicionamento), AppState.marcadorPosicionamento = null);
}

function parseCoordinates(rawInput) {
  const input = rawInput.trim();

  const dmsToDecimal = (deg, min, sec, hemisphere) => {
    let decimal = parseFloat(deg) + parseFloat(min) / 60 + parseFloat(sec) / 3600;
    (hemisphere === "S" || hemisphere === "W") && (decimal = decimal * -1);
    return decimal;
  };

  const dmsPattern = /^(\d{1,3})[°\s]+(\d{1,2})['\s]+(\d{1,2}(?:\.\d+)?)["\s]*([NS])\s*,?\s*(\d{1,3})[°\s]+(\d{1,2})['\s]+(\d{1,2}(?:\.\d+)?)["\s]*([WE])$/i;
  const dmsMatch = input.match(dmsPattern);

  if (dmsMatch) {
    try {
      const lat = dmsToDecimal(dmsMatch[1], dmsMatch[2], dmsMatch[3], dmsMatch[4].toUpperCase());
      const lon = dmsToDecimal(dmsMatch[5], dmsMatch[6], dmsMatch[7], dmsMatch[8].toUpperCase());
      if (!isNaN(lat) && !isNaN(lon)) return { lat, lon };
    } catch (err) {
      console.error("Erro ao converter DMS:", err);
      return null;
    }
  }

  const parts = input.replace(/,/g, " ").replace(/\s+/g, " ").trim().split(" ");
  if (parts.length === 2) {
    const lat = parseFloat(parts[0]);
    const lon = parseFloat(parts[1]);
    if (!isNaN(lat) && !isNaN(lon) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180) return { lat, lon };
  }

  return null;
}

function handleCoordinateSearch() {
  const input = document.getElementById("lat-long-input-field");
  const rawValue = input.value;

  if (!rawValue) {
    mostrarMensagem(t("messages.errors.coordinate_input_empty"), "erro");
    return;
  }

  const coords = parseCoordinates(rawValue);
  if (coords) {
    const latLng = L.latLng(coords.lat, coords.lon);
    removePositioningMarker();
    AppState.marcadorPosicionamento = L.marker(latLng, { icon: antenaIcon, interactive: true }).addTo(map);
    map.setView(latLng, 15);
    mostrarMensagem(t("messages.success.location_found"), "sucesso");
    // A coordenada digitada é o alvo: nada de um clique anterior em torre,
    // antena ou pivô pode continuar valendo.
    AppState.clickedCandidateData = null;
    AppState.ultimoCliqueFoiSobrePivo = false;
    AppState.coordenadaClicada = latLng;
    document.getElementById("painel-repetidora")?.classList.remove("hidden");
    input.value = "";
  } else {
    mostrarMensagem(t("messages.errors.invalid_coordinate_format"), "erro");
  }
}
