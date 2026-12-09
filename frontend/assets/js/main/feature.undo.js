// Desfazer exclusões (Ctrl+Z / Cmd+Z).
//
// Guarda numa pilha tudo que foi excluído: pivô, Irripump/SPOTi, repetidora
// e antena principal (estudo). Ctrl+Z restaura o último, Ctrl+Z de novo o
// anterior, e assim por diante (até UNDO_LIMIT itens).
//
// No modo de edição de pivôs continua valendo o desfazer próprio da edição
// (mover / raio / excluir — AppState.historyStack); quando ele esvazia, o
// Ctrl+Z passa pra esta pilha. Ao sair da edição, as exclusões feitas lá
// vêm pra cá, pra não se perderem.
//
// A pilha zera no "Resetar" e ao abrir outro KMZ (AppState.reset()).

const UNDO_LIMIT = 30;

function registrarExclusao(entry) {
  if (!entry) return;
  AppState.pilhaExclusoes = AppState.pilhaExclusoes || [];
  AppState.pilhaExclusoes.push(entry);
  AppState.pilhaExclusoes.length > UNDO_LIMIT && AppState.pilhaExclusoes.shift();
}

// Copia o que o pivô precisa pra voltar igual: dados, ciclo e a cópia no KMZ.
function snapshotPivo(nome) {
  const pivos = AppState.lastPivosDataDrawn || [];
  const index = pivos.findIndex((p) => p.nome === nome);
  if (index === -1) return null;
  const cicloName = `Ciclo ${nome}`;
  const clone = (o) => (o ? JSON.parse(JSON.stringify(o)) : null);
  const kmz = AppState.currentProcessedKmzData;
  return {
    tipo: "pivo",
    nome,
    index,
    pivo: clone(pivos[index]),
    ciclo: clone((AppState.ciclosGlobais || []).find((c) => c.nome_original_circulo === cicloName)),
    kmzPivo: clone(kmz?.pivos?.find((p) => p.nome === nome)),
    kmzCiclo: clone(kmz?.ciclos?.find((c) => c.nome_original_circulo === cicloName))
  };
}

function snapshotBomba(bomba) {
  const bombas = AppState.lastBombasDataDrawn || [];
  const index = bombas.findIndex((b) => b.lat === bomba.lat && b.lon === bomba.lon);
  if (index === -1) return null;
  return { tipo: "bomba", nome: bombas[index].nome, index, bomba: JSON.parse(JSON.stringify(bombas[index])) };
}

// Repetidora e antena principal: guarda os próprios objetos (marcador,
// cobertura PNG e rótulo do Leaflet). Na exclusão eles só saem do mapa,
// então dá pra recolocar os mesmos, sem simular de novo na CloudRF.
function snapshotRepetidora(repeater) {
  return {
    tipo: "repetidora",
    nome: getFormattedAntennaOrRepeaterName?.(repeater) || repeater.nome,
    repeater,
    overlayEraVisivel: (AppState.overlaysVisiveis || []).includes(repeater.overlay)
  };
}

function snapshotPrincipal() {
  const antena = AppState.antenaGlobal;
  if (!antena) return null;
  return {
    tipo: "principal",
    nome: getFormattedAntennaOrRepeaterName?.({ ...antena, isMainAntenna: true }) || antena.nome,
    antena,
    marcador: AppState.marcadorAntena,
    overlayEraVisivel: (AppState.overlaysVisiveis || []).includes(antena.overlay)
  };
}

// Pivôs excluídos no modo de edição (historyStack) vêm pra pilha geral
// quando a edição fecha — senão o Ctrl+Z não os acharia mais.
function transferirExclusoesDaEdicao() {
  (AppState.historyStack || []).forEach((action) => {
    if (action.type !== "delete" || !action.deletedPivot) return;
    registrarExclusao({
      tipo: "pivo",
      nome: action.deletedPivot.nome,
      index: (AppState.lastPivosDataDrawn || []).length,
      pivo: action.deletedPivot,
      ciclo: action.deletedCiclo || null,
      kmzPivo: null,
      kmzCiclo: null
    });
  });
}

function _visibleOpacity() {
  const v = parseFloat(document.getElementById("range-opacidade")?.value);
  return Number.isFinite(v) ? v : 1;
}

function _recolocarCobertura(overlay, eraVisivel) {
  if (!overlay) return;
  map.hasLayer(overlay) || overlay.addTo(map);
  // Volta sempre visível (o olho da lista é recriado ligado).
  overlay.setOpacity(_visibleOpacity());
  eraVisivel !== false && !AppState.overlaysVisiveis.includes(overlay) && AppState.overlaysVisiveis.push(overlay);
}

function _depoisDeRestaurar({ reavaliar = false } = {}) {
  typeof atualizarPainelDados == "function" && atualizarPainelDados();
  typeof renderProjectTree == "function" && renderProjectTree();
  typeof applyBombaVisibility == "function" && applyBombaVisibility();
  typeof updateLegendsVisibility == "function" && updateLegendsVisibility();
  if (reavaliar) {
    typeof reavaliarPivosViaAPI == "function" && reavaliarPivosViaAPI();
    const ativo = typeof hasActiveCoverageOverlays == "function" && hasActiveCoverageOverlays();
    typeof updatePdfButtonState == "function" && updatePdfButtonState(ativo);
    typeof updateKmzButtonState == "function" && updateKmzButtonState(ativo);
    typeof updateDownloadActivePngsButtonState == "function" && updateDownloadActivePngsButtonState();
  }
}

function _restaurarPivo(e) {
  const pivos = AppState.lastPivosDataDrawn || (AppState.lastPivosDataDrawn = []);
  if (pivos.some((p) => p.nome === e.nome)) {
    mostrarMensagem(t("messages.info.undo_name_in_use", { name: e.nome }), "info");
    return false;
  }
  pivos.splice(Math.min(e.index, pivos.length), 0, e.pivo);
  e.ciclo && (AppState.ciclosGlobais = AppState.ciclosGlobais || []).push(e.ciclo);
  const kmz = AppState.currentProcessedKmzData;
  e.kmzPivo && kmz?.pivos && !kmz.pivos.some((p) => p.nome === e.nome) && kmz.pivos.push(e.kmzPivo);
  e.kmzCiclo && kmz?.ciclos && kmz.ciclos.push(e.kmzCiclo);

  if (AppState.modoEdicaoPivos && typeof createEditablePivotMarker == "function") {
    createEditablePivotMarker(e.pivo);
    typeof createResizeHandle == "function" && createResizeHandle(e.pivo);
  } else {
    drawPivos(pivos, false);
  }
  typeof drawCirculos == "function" && drawCirculos();
  _depoisDeRestaurar();
  return true;
}

function _restaurarBomba(e) {
  const bombas = AppState.lastBombasDataDrawn || (AppState.lastBombasDataDrawn = []);
  bombas.splice(Math.min(e.index, bombas.length), 0, e.bomba);
  drawBombas(bombas);
  _depoisDeRestaurar();
  return true;
}

function _restaurarRepetidora(e) {
  const r = e.repeater;
  r.marker && !map.hasLayer(r.marker) && r.marker.addTo(map);
  r.label && !map.hasLayer(r.label) && r.label.addTo(map);
  r.label && !AppState.marcadoresLegenda.includes(r.label) && AppState.marcadoresLegenda.push(r.label);
  _recolocarCobertura(r.overlay, e.overlayEraVisivel);

  // O id volta a ser dele (ou ganha outro, se alguém já pegou esse número).
  const idx = AppState.idsDisponiveis.indexOf(r.id);
  if (idx !== -1) {
    AppState.idsDisponiveis.splice(idx, 1);
  } else if (AppState.repetidoras.some((x) => x.id === r.id)) {
    r.id = AppState.idsDisponiveis.length > 0 ? AppState.idsDisponiveis.shift() : ++AppState.contadorRepetidoras;
  }
  AppState.repetidoras.push(r);
  AppState.repetidoras.sort((a, b) => a.id - b.id);

  // addRepetidoraNoPainel liga o menu do botão direito de novo: tira o antigo
  // antes pra não abrir dois menus.
  r.marker?.off("contextmenu");
  addRepetidoraNoPainel(r);
  _depoisDeRestaurar({ reavaliar: true });
  return true;
}

function _restaurarPrincipal(e) {
  if (AppState.antenaGlobal) {
    mostrarMensagem(t("messages.info.undo_main_exists", { name: e.nome }), "info");
    return false;
  }
  const a = e.antena;
  AppState.antenaGlobal = a;
  AppState.marcadorAntena = e.marcador;
  e.marcador && !map.hasLayer(e.marcador) && e.marcador.addTo(map);
  a.label && !map.hasLayer(a.label) && a.label.addTo(map);
  a.label && !AppState.marcadoresLegenda.includes(a.label) && AppState.marcadoresLegenda.push(a.label);
  _recolocarCobertura(a.overlay, e.overlayEraVisivel);

  // Ao excluir, a torre do KMZ pode ter voltado como candidata: tira de novo.
  const mesmaPosicao = (x) => Math.abs(x.lat - a.lat) < 1e-5 && Math.abs(x.lon - a.lon) < 1e-5;
  if (AppState.antenaCandidatesLayerGroup) {
    const sobra = [];
    AppState.antenaCandidatesLayerGroup.eachLayer((layer) => {
      const ll = layer.getLatLng?.();
      ll && mesmaPosicao({ lat: ll.lat, lon: ll.lng }) && sobra.push(layer);
    });
    sobra.forEach((layer) => AppState.antenaCandidatesLayerGroup.removeLayer(layer));
    AppState.marcadoresLegenda = AppState.marcadoresLegenda.filter((l) => !sobra.includes(l));
  }

  addAntenaAoPainel(a);
  _depoisDeRestaurar({ reavaliar: true });
  return true;
}

function desfazerExclusao() {
  const pilha = AppState.pilhaExclusoes || [];
  if (pilha.length === 0) {
    mostrarMensagem(t("messages.info.nothing_to_undo"), "info");
    return;
  }
  const e = pilha.pop();
  let ok = false;
  try {
    if (e.tipo === "pivo") ok = _restaurarPivo(e);
    else if (e.tipo === "bomba") ok = _restaurarBomba(e);
    else if (e.tipo === "repetidora") ok = _restaurarRepetidora(e);
    else if (e.tipo === "principal") ok = _restaurarPrincipal(e);
  } catch (err) {
    console.error("Falha ao desfazer exclusão:", err);
    mostrarMensagem(t("messages.errors.undo_failed"), "erro");
    return;
  }
  // Não deu pra restaurar agora (nome em uso / já tem antena principal):
  // devolve pra pilha, pra tentar de novo depois de resolver.
  if (!ok) {
    pilha.push(e);
    return;
  }
  mostrarMensagem(t("messages.success.undo_restored", { name: e.nome }), "sucesso");
}

// Ctrl+Z / Cmd+Z. Ignora quando o foco está num campo de texto (lá o
// Ctrl+Z é o do próprio campo).
function handleUndoShortcut(event) {
  if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
  if (String(event.key).toLowerCase() !== "z") return;
  const el = event.target;
  if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.isContentEditable)) return;
  if (!AppState.jobId) return;

  event.preventDefault();
  if (AppState.modoEdicaoPivos && (AppState.historyStack || []).length > 0) {
    desfazerUltimaAcao();
    return;
  }
  desfazerExclusao();
}

window.__undoShortcutBound || (window.__undoShortcutBound = true, document.addEventListener("keydown", handleUndoShortcut));
