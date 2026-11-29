(() => {
  "use strict";
  const $ = (selector) => document.querySelector(selector);
  const num = (value) => Number.isFinite(Number(value)) ? Number(value) : null;
  const format = (value, digits = 2) => value === null ? "—" : value.toFixed(digits);
  async function loadHistoricalInjuryEvaluation() {
    const body = $("#resultsInjuryBody");
    const summary = $("#resultsInjurySummary");
    const note = $("#resultsInjuryNote");
    const button = $("#resultsInjuryRefresh");
    if (!body || !summary || !note) return;
    if (button) button.disabled = true;
    body.innerHTML = '<tr><td colspan="4">Evaluando snapshots históricos…</td></tr>';
    try {
      const season = $("#resultsSeason")?.value || "2026-27";
      const team = $("#resultsTeam")?.value || "";
      const limit = Math.max(1, Number($("#resultsLimit")?.value || 25));
      const response = await fetch("/api/results?" + new URLSearchParams({
        season, team, limit: String(Math.max(limit, 200)), live: season === "2026-27" ? "1" : "0"
      }));
      if (!response.ok) throw new Error("No se pudo consultar el backtest.");
      const data = await response.json();
      const games = Array.isArray(data.games) ? data.games : [];
      // Only consume explicit, persisted pre-tip injury snapshots. Never infer
      // availability from today's injury feed or retroactively adjust old games.
      const eligible = games.filter((game) =>
        game.injury_snapshot_available === true &&
        game.injury_snapshot_as_of &&
        game.injury_snapshot_as_of <= game.tipoff_at &&
        num(game.base_predicted_total) !== null &&
        num(game.injury_adjusted_predicted_total) !== null &&
        num(game.total_points) !== null
      );
      const mae = (items, key) => items.length
        ? items.reduce((sum, game) => sum + Math.abs(num(game[key]) - num(game.total_points)), 0) / items.length
        : null;
      const baseMae = mae(eligible, "base_predicted_total");
      const adjustedMae = mae(eligible, "injury_adjusted_predicted_total");
      const delta = baseMae !== null && adjustedMae !== null ? adjustedMae - baseMae : null;
      const cards = [
        ["Snapshots válidos", String(eligible.length), "de " + games.length + " partidos consultados"],
        ["MAE base", format(baseMae), "puntos"],
        ["MAE con bajas", format(adjustedMae), "puntos"],
        ["Cambio de MAE", delta === null ? "—" : (delta > 0 ? "+" : "") + format(delta), delta === null ? "muestra insuficiente" : delta < 0 ? "mejora" : delta > 0 ? "empeora" : "sin cambio"]
      ];
      summary.innerHTML = cards.map(([title, value, caption]) =>
        '<article class="summary-card"><span>' + title + '</span><strong>' + value + '</strong><small>' + caption + '</small></article>'
      ).join("");
      if (!eligible.length) {
        body.innerHTML = '<tr><td colspan="4">Todavía no hay snapshots de bajas prepartido almacenados para calcular una comparación fiable.</td></tr>';
        note.textContent = "El backtest actual recalcula resultados con el modelo y calendario; no conserva una fotografía histórica de disponibilidad ni predicciones base/ajustada por partido. Por seguridad metodológica, no se fabrican métricas. La integración de captura y persistencia de snapshots es necesaria para habilitar esta evaluación.";
        return;
      }
      body.innerHTML = [
        ["MAE (puntos)", baseMae, adjustedMae, delta],
        ["Partidos evaluados", eligible.length, eligible.length, 0]
      ].map(([label, base, adjusted, change]) =>
        '<tr><td>' + label + '</td><td class="num">' + format(base) + '</td><td class="num">' + format(adjusted) + '</td><td class="num">' + (change === null ? "—" : (change > 0 ? "+" : "") + format(change)) + '</td></tr>'
      ).join("");
      note.textContent = "Muestra limitada a snapshots registrados antes del tip-off. Un cambio negativo en MAE representa mejora.";
    } catch (error) {
      body.innerHTML = '<tr><td colspan="4">Error al cargar evaluación: ' + String(error.message || error) + '</td></tr>';
    } finally {
      if (button) button.disabled = false;
    }
  }
  document.addEventListener("DOMContentLoaded", () => {
    $("#resultsInjuryRefresh")?.addEventListener("click", loadHistoricalInjuryEvaluation);
    document.querySelectorAll('[data-results-view="injuries"]').forEach((button) =>
      button.addEventListener("click", loadHistoricalInjuryEvaluation)
    );
    ["resultsSeason", "resultsTeam", "resultsLimit"].forEach((id) =>
      $("#" + id)?.addEventListener("change", () => {
        if (!$("#results-view-injuries")?.hidden) loadHistoricalInjuryEvaluation();
      })
    );
  });
})();