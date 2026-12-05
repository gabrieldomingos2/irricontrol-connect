async function runTargetedDiagnostic(source) {
  if (!source) {
    mostrarMensagem(t("messages.errors.run_study_first"), "erro");
    return;
  }

  // Passa pelo setVisadaVisible pra o botão de visada refletir o estado real
  // (antes só tirava uma classe que o botão nem usa e ele ficava "desligado").
  typeof setVisadaVisible == "function" ? setVisadaVisible(true) : (AppState.visadaVisivel = true);

  const sourceName = getFormattedAntennaOrRepeaterName(source.isMainAntenna ? AppState.antenaGlobal : source);
  const sourceLatLng = source.marker ? source.marker.getLatLng() : L.latLng(source.lat, source.lon);

  mostrarLoader(true);
  try {
    await runDiagnosticTargets(source, sourceName, sourceLatLng);
  } finally {
    // Antes um erro no meio deixava o loader travado na tela.
    mostrarLoader(false);
  }
}

async function runDiagnosticTargets(source, sourceName, sourceLatLng) {
  AppState.visadaLayerGroup && AppState.visadaLayerGroup.clearLayers();
  AppState.linhasDiagnostico = [];
  AppState.marcadoresBloqueio = [];

  const targets = [];
  const defaultReceiverHeight = AppState.antenaGlobal?.altura_receiver ?? 3;

  AppState.lastPivosDataDrawn.filter((p) => p.fora).forEach((p) => {
    const marker = AppState.pivotsMap[p.nome];
    marker && targets.push({
      nome: p.nome,
      latlng: marker.getLatLng(),
      altura_receiver: defaultReceiverHeight
    });
  });

  AppState.lastBombasDataDrawn.forEach((bomba, index) => {
    if (bomba.fora) {
      const marker = AppState.marcadoresBombas[index];
      marker && targets.push({
        nome: bomba.nome || `Irripump ${String(index + 1).padStart(2, "0")}`,
        latlng: marker.getLatLng(),
        altura_receiver: defaultReceiverHeight
      });
    }
  });

  const radiusKm = 4.5;
  const radiusMeters = radiusKm * 1000;
  const totalTargets = targets.length;
  const targetsInRange = targets.filter((target) => sourceLatLng.distanceTo(target.latlng) <= radiusMeters);

  if (targetsInRange.length === 0) {
    totalTargets > 0
      ? mostrarMensagem(t("messages.info.no_uncovered_targets_in_radius", { limit: `${radiusKm}km` }), "info")
      : mostrarMensagem(t("messages.info.no_uncovered_targets"), "sucesso");
    return;
  }

  const ignoredByDistance = totalTargets - targetsInRange.length;
  let statusMessage = t("messages.info.analyzing_targets_from_source", {
    count: targetsInRange.length,
    source: sourceName
  });
  ignoredByDistance > 0 && (statusMessage += ` ${t("messages.info.targets_ignored_by_distance", { count: ignoredByDistance, limit: `${radiusKm}km` })}`);
  mostrarMensagem(statusMessage, "sucesso");

  await Promise.allSettled(targetsInRange.map(async (target) => {
    const targetLatLng = target.latlng;
    const distanceMeters = sourceLatLng.distanceTo(targetLatLng);
    const distanceLabel = distanceMeters > 999 ? (distanceMeters / 1000).toFixed(1) + " km" : Math.round(distanceMeters) + " m";
    const profileRequest = {
      pontos: [
        [sourceLatLng.lat, sourceLatLng.lng],
        [targetLatLng.lat, targetLatLng.lng]
      ],
      altura_antena: source.altura || 15,
      altura_receiver: target.altura_receiver,
      return_highest_point: true
    };

    try {
      const profile = await getElevationProfile(profileRequest);
      const label = `${sourceName} → ${target.nome}`;
      const context = {
        pivos: AppState.lastPivosDataDrawn,
        ciclos: AppState.ciclosGlobais,
        antena: AppState.antenaGlobal,
        repetidoras: AppState.repetidoras
      };
      drawDiagnostico(profileRequest.pontos[0], profileRequest.pontos[1], profile.bloqueio, profile.ponto_mais_alto, label, distanceLabel, profile, profileRequest, context);
    } catch (err) {
      console.error(`Erro no diagnóstico do alvo ${target.nome}:`, err);
      mostrarMensagem(t("messages.errors.los_diagnostic_fail", { name: target.nome }), "erro");
    }
  }));

  window.lucide?.createIcons?.();
  // Linhas novas nascem visíveis; reaplica caso a visada tenha sido ocultada no meio.
  typeof applyVisadaVisibility == "function" && applyVisadaVisibility();
  mostrarMensagem(t("messages.success.los_diagnostic_complete"), "sucesso");
}
