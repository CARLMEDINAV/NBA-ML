(() => {
  "use strict";
  const $ = (selector) => document.querySelector(selector);
  const state = { games: [], comparison: null, loaded: false, loading: false };
  const number = (value, digits = 2) => Number.isFinite(Number(value)) ? Number(value).toFixed(digits) : "—";
  const percent = (value, digits = 1) => Number.isFinite(Number(value)) ? (Number(value) * 100).toFixed(digits) + "%" : "—";
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const average = (values) => values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
  const mae = (values) => average(values.map(Math.abs));
  const rmse = (values) => values.length ? Math.sqrt(average(values.map((value) => value * value))) : null;
  const bias = average;
  const card = (label, value, note) => `<div class="summary-card"><span class="k">${esc(label)}</span><span class="v">${esc(value)}</span><span class="s">${esc(note || "")}</span></div>`;
  const kpi = (label, value, note = "") => `<div class="metrics-lab-kpi"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(note)}</small></div>`;
  async function getJson(path) {
    const response = await fetch(path, { headers: { Accept: "application/json" }, cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `API ${response.status}`);
    return payload;
  }
  function showNotice(message, isError = false) {
    const el = $("#metricsLabNotice");
    if (!el) return;
    el.hidden = !message;
    el.textContent = message || "";
    el.classList.toggle("is-error", Boolean(isError));
  }
  async function load() {
    if (state.loading) return;
    state.loading = true;
    const button = $("#metricsLabRefresh");
    if (button) { button.disabled = true; button.textContent = "Calculando…"; }
    showNotice("");
    try {
      const [results, comparison] = await Promise.all([
        getJson("/api/results?season=2025-26&line=225.5&limit=200&evaluation_window=0"),
        getJson("/api/model-comparison?limit=500")
      ]);
      state.games = Array.isArray(results.games) ? results.games : [];
      state.comparison = comparison || {};
      state.loaded = true;
      $("#metricsLabSource").textContent = `${results.source || "Test fuera de muestra"} · ${state.games.length} partidos cargados`;
      render();
      if (!state.games.length) showNotice("No hay predicciones históricas disponibles en el artefacto desplegado.", true);
    } catch (error) {
      showNotice(`No se pudo cargar el laboratorio: ${error.message}. Comprueba que el artefacto y la API estén disponibles.`, true);
      $("#metricsLabSummary").innerHTML = card("Estado", "Sin datos", "API no disponible");
    } finally {
      state.loading = false;
      if (button) { button.disabled = false; button.textContent = "Actualizar métricas"; }
    }
  }
  function selectedGames() {
    const term = ($("#metricsLabTeam")?.value || "").trim().toLowerCase();
    const windowValue = $("#metricsLabWindow")?.value || "100";
    let games = [...state.games].sort((a, b) => String(b.game_date).localeCompare(String(a.game_date)));
    if (term) games = games.filter((game) =>
      [game.home_team, game.away_team, game.home_name, game.away_name].some((value) => String(value || "").toLowerCase().includes(term))
    );
    if (windowValue !== "all") games = games.slice(0, Number(windowValue));
    return games;
  }
  function render() {
    if (!state.loaded) return;
    const games = selectedGames();
    const totalErrors = games.map((game) => Number(game.predicted_total) - Number(game.total_points)).filter(Number.isFinite);
    const marginErrors = games.filter((game) => game.margin_error !== null && game.margin_error !== undefined && game.margin_error !== "").map((game) => Number(game.margin_error)).filter(Number.isFinite);
    const absolute = totalErrors.map(Math.abs);
    const totalHits = games.filter((game) => game.hit === 0 || game.hit === 1);
    const winnerRows = games.filter((game) => game.possible_winner && game.actual_winner);
    const winnerHits = winnerRows.filter((game) => String(game.possible_winner).toLowerCase() === String(game.actual_winner).toLowerCase());
    const probabilityRows = games.filter((game) => game.probability_over !== null && game.probability_over !== undefined && game.probability_over !== "" && Number.isFinite(Number(game.probability_over)) && ["OVER", "UNDER"].includes(game.actual_result));
    const brierValues = probabilityRows.map((game) => {
      const p = Number(game.probability_over);
      const y = game.actual_result === "OVER" ? 1 : 0;
      return (p - y) ** 2;
    });
    const metrics = {
      n: games.length, mae: mae(totalErrors), rmse: rmse(totalErrors), bias: bias(totalErrors),
      medianAbs: absolute.length ? [...absolute].sort((a,b)=>a-b)[Math.floor(absolute.length/2)] : null,
      within5: absolute.length ? absolute.filter((value)=>value<=5).length/absolute.length : null,
      within10: absolute.length ? absolute.filter((value)=>value<=10).length/absolute.length : null,
      within15: absolute.length ? absolute.filter((value)=>value<=15).length/absolute.length : null,
      winner: winnerRows.length ? winnerHits.length/winnerRows.length : null,
      marginMae: mae(marginErrors), marginRmse: rmse(marginErrors),
      totalHit: totalHits.length ? totalHits.filter((game)=>game.hit===1).length/totalHits.length : null,
      brier: average(brierValues)
    };
    $("#metricsLabSummary").innerHTML = [
      card("Partidos evaluados", String(metrics.n), "Predicciones OOS cargadas"),
      card("MAE de total", number(metrics.mae), "Puntos de error medio"),
      card("Acierto ganador", percent(metrics.winner), `${winnerRows.length} partidos con ganador`),
      card("Brier Over/Under", number(metrics.brier, 3), `${probabilityRows.length} probabilidades liquidadas`)
    ].join("");
    $("#metricsLabAccuracy").innerHTML = [
      kpi("MAE", number(metrics.mae), "Menor es mejor"),
      kpi("RMSE", number(metrics.rmse), "Penaliza errores grandes"),
      kpi("Sesgo", number(metrics.bias), "Positivo = sobreestima"),
      kpi("Error mediano", number(metrics.medianAbs), "Error absoluto"),
      kpi("Dentro de ±5", percent(metrics.within5), "Puntos"),
      kpi("Dentro de ±10", percent(metrics.within10), "Puntos"),
      kpi("Dentro de ±15", percent(metrics.within15), "Puntos")
    ].join("");
    const under = totalErrors.filter((error)=>error<0).length;
    const over = totalErrors.filter((error)=>error>0).length;
    const maxError = absolute.length ? Math.max(...absolute) : null;
    $("#metricsLabErrorBars").innerHTML = `
      <div class="metrics-lab-bar-row"><span>Subestima</span><div class="metrics-lab-bar"><i style="width:${totalErrors.length?under/totalErrors.length*100:0}%"></i></div><b>${under}</b></div>
      <div class="metrics-lab-bar-row"><span>Sobreestima</span><div class="metrics-lab-bar is-alt"><i style="width:${totalErrors.length?over/totalErrors.length*100:0}%"></i></div><b>${over}</b></div>
      <p class="table-note">Mayor error absoluto: ${number(maxError)} puntos · ${totalErrors.length} proyecciones válidas.</p>`;
    $("#metricsLabMarkets").innerHTML = [
      kpi("Over / Under", percent(metrics.totalHit), `${totalHits.length} señales con resultado`),
      kpi("Brier", number(metrics.brier,3), "Probabilidades Over/Under"),
      kpi("Ganador", percent(metrics.winner), `${winnerHits.length}/${winnerRows.length} aciertos`),
      kpi("MAE margen", number(metrics.marginMae), "Diferencia de puntos"),
      kpi("RMSE margen", number(metrics.marginRmse), "Diferencia de puntos")
    ].join("");
    renderCalibration(probabilityRows);
    renderModels();
    renderWorst(games);
    renderBuckets(games);
    $("#metricsLabFootnote").textContent = `Ventana: ${games.length} partidos filtrados de un máximo de ${state.games.length} predicciones recientes disponibles. La evaluación principal usa la temporada 2025-26 fuera de muestra. Sin líneas históricas de casas no se calcula ATS ni ROI real.`;
  }
  function renderCalibration(rows) {
    const bins = [
      ["0–50%",0,0.5],["50–55%",0.5,0.55],["55–60%",0.55,0.6],
      ["60–65%",0.6,0.65],["65–70%",0.65,0.7],["70–80%",0.7,0.8],["80–100%",0.8,1.000001]
    ];
    const body = bins.map(([label, low, high]) => {
      const group = rows.filter((game)=>Number(game.probability_over)>=low && Number(game.probability_over)<high);
      const predicted = average(group.map((game)=>Number(game.probability_over)));
      const observed = average(group.map((game)=>game.actual_result==="OVER"?1:0));
      const gap = predicted===null||observed===null?null:observed-predicted;
      return `<div class="metrics-lab-cal-row"><span>${label}</span><div class="metrics-lab-cal-track"><i style="width:${observed===null?0:observed*100}%"></i></div><strong>${percent(observed)}</strong><small>${group.length} · gap ${gap===null?"—":(gap*100).toFixed(1)+" pp"}</small></div>`;
    }).join("");
    $("#metricsLabCalibration").innerHTML = body || '<p class="muted">No hay probabilidades para calibrar.</p>';
  }
  function renderModels() {
    const models = state.comparison?.diagnostics?.models || [];
    const names = {ridge:"Ridge",random_forest:"Random Forest",hist_gradient_boosting:"Hist. Gradient Boosting"};
    $("#metricsLabModels").innerHTML = models.length ? models.map((model)=>`
      <tr><td>${esc(names[model.model] || model.model)}</td><td class="num">${number(model.mae)}</td><td class="num">${number(model.bias)}</td><td class="num">${percent(model.within_10)}</td></tr>`).join("") : '<tr><td colspan="4">Comparación de modelos no disponible en el artefacto.</td></tr>';
  }
  function renderWorst(games) {
    const worst = [...games].filter((game)=>game.error !== null && game.error !== undefined && Number.isFinite(Number(game.error))).sort((a,b)=>Math.abs(Number(b.error))-Math.abs(Number(a.error))).slice(0,10);
    $("#metricsLabWorst").innerHTML = worst.length ? worst.map((game)=>`
      <tr><td>${esc(game.game_date)}</td><td>${esc((game.away_team||"")+" @ "+(game.home_team||""))}</td><td class="num">${number(game.predicted_total,1)}</td><td class="num">${number(game.total_points,1)}</td><td class="num ${Number(game.error)>0?"is-negative":"is-positive"}">${number(game.error,1)}</td><td class="num">${number(game.margin_error,1)}</td></tr>`).join("") : '<tr><td colspan="6">Sin datos suficientes.</td></tr>';
  }
  function renderBuckets(games) {
    const ranges = [["<200", (v)=>v<200],["200–219",(v)=>v>=200&&v<220],["220–239",(v)=>v>=220&&v<240],["240–259",(v)=>v>=240&&v<260],["260+",(v)=>v>=260]];
    $("#metricsLabBuckets").innerHTML = ranges.map(([label, test]) => {
      const group = games.filter((game)=>test(Number(game.total_points)));
      const errors = group.map((game)=>Number(game.predicted_total)-Number(game.total_points)).filter(Number.isFinite);
      return `<tr><td>${label}</td><td class="num">${group.length}</td><td class="num">${number(mae(errors))}</td><td class="num">${number(bias(errors))}</td></tr>`;
    }).join("");
  }
  document.addEventListener("click", (event) => {
    if (event.target.closest("#tab-btn-metrics-lab")) load();
    if (event.target.closest("#metricsLabRefresh")) load();
  });
  $("#metricsLabWindow")?.addEventListener("change", render);
  $("#metricsLabTeam")?.addEventListener("input", render);
  window.addEventListener("metrics-lab:refresh", load);
})();