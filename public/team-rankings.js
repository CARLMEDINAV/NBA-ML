(() => {
  const $ = (selector) => document.querySelector(selector);
  const logoCodes = {ATL:"atl",BOS:"bos",BKN:"bkn",CHA:"cha",CHI:"chi",CLE:"cle",DAL:"dal",DEN:"den",DET:"det",GSW:"gs",HOU:"hou",IND:"ind",LAC:"lac",LAL:"lal",MEM:"mem",MIA:"mia",MIL:"mil",MIN:"min",NOP:"no",NYK:"ny",OKC:"okc",ORL:"orl",PHI:"phi",PHX:"phx",POR:"por",SAC:"sac",SAS:"sa",TOR:"tor",UTA:"utah",WAS:"wsh"};
  const config = [
    ["defense","teamRankingDefense","DEF RTG",true],
    ["points","teamRankingPoints","PTS",false],
    ["threes","teamRankingThrees","3PM",false],
    ["rebounds","teamRankingRebounds","REB",false],
    ["assists","teamRankingAssists","AST",false],
    ["offense","teamRankingOffense","OFF RTG",false]
  ];
  const fmt = (value) => Number(value).toFixed(1);
  const safe = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const logo = (team) => "https://a.espncdn.com/i/teamlogos/nba/500/" + (logoCodes[team] || team.toLowerCase()) + ".png";

  function renderList(hostId, rows, metric, defensive) {
    const host = $("#" + hostId);
    if (!rows?.length) { host.innerHTML = '<p class="muted">No hay datos suficientes.</p>'; return; }
    host.innerHTML = rows.map(row => {
      const width = Math.max(5, (31 - Number(row.rank)) / 30 * 100);
      const tone = defensive ? (row.rank <= 10 ? "hard" : row.rank >= 21 ? "soft" : "middle") : (row.rank <= 10 ? "top" : "");
      const meaning = defensive ? (row.rank <= 10 ? "DIFÍCIL" : row.rank >= 21 ? "FAVORABLE" : "MEDIA") : "";
      return '<div class="team-ranking-row ' + tone + '">' +
        '<span class="team-ranking-position">#' + row.rank + '</span>' +
        '<img class="team-ranking-logo" src="' + logo(row.team) + '" alt="" loading="lazy" onerror="this.style.visibility=\'hidden\'">' +
        '<div class="team-ranking-main"><div class="team-ranking-name"><b>' + safe(row.team_name || row.team) + '</b>' +
        (meaning ? '<span>' + meaning + '</span>' : '') + '</div><div class="team-ranking-track"><i style="width:' + width.toFixed(1) + '%"></i></div>' +
        '<small>' + Number(row.games || 0) + ' partidos</small></div>' +
        '<strong class="team-ranking-value">' + fmt(row.value) + '<small>' + metric + '</small></strong></div>';
    }).join("");
  }

  function renderHighlights(rankings) {
    const items = [
      ["Mayor anotación","points","PTS"],
      ["Más triples","threes","3PM"],
      ["Más rebotes","rebounds","REB"],
      ["Más asistencias","assists","AST"],
      ["Defensa más fuerte","defense","DEF RTG"]
    ];
    $("#teamRankingsHighlights").innerHTML = items.map(([label,key,metric]) => {
      const row = rankings[key]?.[0];
      if (!row) return "";
      const isDefense = key === "defense";
      return '<article class="team-ranking-highlight"><span>' + label + '</span><img src="' + logo(row.team) + '" alt="" onerror="this.style.visibility=\'hidden\'"><b>' + safe(row.team) + '</b><strong>' + fmt(row.value) + '</strong><small>' + metric + (isDefense ? ' · menor = mejor' : ' por partido') + '</small></article>';
    }).join("");
  }

  async function load() {
    const button = $("#teamRankingsRefresh"), notice = $("#teamRankingsNotice");
    button.disabled = true;
    button.textContent = "Cargando…";
    notice.hidden = true;
    config.forEach(([,host]) => $("#" + host).innerHTML = '<p class="muted">Cargando ranking…</p>');
    try {
      const season = $("#teamRankingsSeason").value;
      const response = await fetch("/api/team-rankings?" + new URLSearchParams({season}));
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "No se pudieron cargar los rankings.");
      if (!data.available) throw new Error(data.reason || "No hay datos de equipos disponibles.");
      if (data.used_fallback) {
        notice.hidden = false;
        notice.textContent = "La temporada " + season + " todavía no está disponible en el histórico. Se muestran los datos de " + data.season + ".";
      }
      const rankings = data.rankings || {};
      config.forEach(([key,host,metric,defensive]) => renderList(host, rankings[key], metric, defensive));
      renderHighlights(rankings);
      $("#teamRankingsSeasonNote").textContent = "Temporada analizada: " + data.season + " · promedios por partido · " + (data.used_fallback ? "temporada alternativa disponible" : "temporada solicitada");
    } catch (error) {
      notice.hidden = false;
      notice.textContent = error.message;
      config.forEach(([,host]) => $("#" + host).innerHTML = '<p class="muted">No se pudo cargar este ranking.</p>');
      $("#teamRankingsHighlights").innerHTML = "";
    } finally {
      button.disabled = false;
      button.textContent = "Actualizar rankings";
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (!$("#tab-rankings")) return;
    $("#teamRankingsRefresh").addEventListener("click", load);
    $("#teamRankingsSeason").addEventListener("change", load);
    const tab = $("#tab-btn-rankings");
    tab?.addEventListener("click", () => {
      if (!tab.dataset.loaded) { tab.dataset.loaded = "1"; load(); }
    });
    load();
  });
})();
