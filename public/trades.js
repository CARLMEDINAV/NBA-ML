(() => {
  const $ = (selector) => document.querySelector(selector);
  const state = { items: [], filter: "all", loaded: false, loading: false };
  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]);
  }
  function dateLabel(value) {
    if (!value) return "Fecha no informada";
    const date = new Date(value.length === 10 ? value + "T12:00:00" : value);
    return Number.isNaN(date.getTime()) ? esc(value) : new Intl.DateTimeFormat("es-CL", {day:"2-digit",month:"short",year:"numeric"}).format(date);
  }
  function render() {
    const list = $("#tradesList");
    if (!list) return;
    const rows = state.filter === "trade" ? state.items.filter((item) => item.is_trade) : state.items;
    $("#tradesMeta").textContent = rows.length + " movimientos · ESPN";
    if (!rows.length) {
      list.innerHTML = '<div class="trades-empty">No hay movimientos para este filtro en la respuesta actual de ESPN.</div>';
      return;
    }
    list.innerHTML = rows.map((item) => {
      const title = item.player || item.description || "Movimiento de plantilla";
      const teams = [item.from_team, item.to_team].filter(Boolean).join(" → ");
      return '<article class="trades-card"><div class="trades-card-top"><span class="trades-type ' + (item.is_trade ? "is-trade" : "") + '">' + (item.is_trade ? "TRASPASO" : esc(item.type || "MOVIMIENTO")) + '</span><time>' + dateLabel(item.date) + '</time></div><h3>' + esc(title) + '</h3>' + (teams ? '<p class="trades-route">' + esc(teams) + '</p>' : '') + (item.description && item.description !== title ? '<p class="trades-description">' + esc(item.description) + '</p>' : '') + (item.team ? '<span class="trades-team">' + esc(item.team) + '</span>' : '') + '</article>';
    }).join("");
  }
  async function load(force = false) {
    if (state.loading || (state.loaded && !force)) return;
    state.loading = true;
    const button = $("#tradesRefresh");
    if (button) button.disabled = true;
    $("#tradesNotice").hidden = true;
    $("#tradesList").innerHTML = '<div class="trades-empty"><span class="spinner"></span> Consultando transacciones de ESPN…</div>';
    try {
      const response = await fetch("/api/transactions?limit=250", {cache:"no-store"});
      if (!response.ok) throw new Error("Error HTTP " + response.status);
      const payload = await response.json();
      state.items = Array.isArray(payload.transactions) ? payload.transactions : [];
      state.loaded = true;
      if (payload.warning) {
        $("#tradesNotice").textContent = payload.warning;
        $("#tradesNotice").hidden = false;
      }
      render();
      if (payload.updated_at) $("#tradesMeta").textContent = state.items.length + " movimientos · Actualizado " + new Intl.DateTimeFormat("es-CL", {hour:"2-digit",minute:"2-digit"}).format(new Date(payload.updated_at));
    } catch (error) {
      $("#tradesNotice").textContent = "No se pudieron cargar los movimientos: " + error.message;
      $("#tradesNotice").hidden = false;
      $("#tradesList").innerHTML = '<div class="trades-empty">No hay datos disponibles. Intenta actualizar más tarde.</div>';
    } finally {
      state.loading = false;
      if (button) button.disabled = false;
    }
  }
  document.addEventListener("DOMContentLoaded", () => {
    $("#tradesRefresh")?.addEventListener("click", () => load(true));
    document.querySelectorAll("[data-trades-filter]").forEach((button) => button.addEventListener("click", () => {
      state.filter = button.dataset.tradesFilter;
      document.querySelectorAll("[data-trades-filter]").forEach((item) => {
        const active = item === button;
        item.classList.toggle("is-active", active);
        item.setAttribute("aria-pressed", String(active));
      });
      render();
    }));
    window.addEventListener("trades:activate", () => load());
  });
})();