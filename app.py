"""API FastAPI y frontend publico para Vercel.

La app de Streamlit sigue siendo el dashboard completo para uso local. Esta
version es la que se despliega en Vercel: FastAPI sirve un frontend estatico y
lee una foto de los artefactos incluida en ``artifacts/`` (modelo, estado de
equipos, calendario, estadisticas de jugadores y predicciones de test).

Ejecutar en local:
    uvicorn app:app --reload --port 8000
"""

from __future__ import annotations

import math
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / "artifacts"
PUBLIC_DIR = ROOT / "public"

# Vercel no instala el paquete editable; con esto basta para importar src/.
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from nba_ml.betting import (
    american_to_decimal,
    combine_independent,
    expected_value,
    fair_decimal_odds,
    handicap_side_probability,
    potential_return,
    team_total_side_probability,
    total_side_probability,
    validate_decimal_odds,
    validate_probability,
    validate_stake,
    winner_side_probability,
)
from nba_ml.models.player_props import (
    load_player_props_artifact,
    load_player_state,
    predict_player_props,
)
from nba_ml.models.predict import load_artifact, load_team_state, predict_game
from nba_ml.models.results import add_over_under, summarize_results
from nba_ml.lab_live_api import router as lab_live_router
from nba_ml.live_player_api import router as live_player_router
from nba_ml.lineup_impact_api import router as lineup_impact_router

AVAILABLE_SEASONS = ("2025-26", "2026-27")
PLAYER_MODES = {"pergame": "pergame", "totals": "totals"}
SORT_COLUMNS = {"pra", "pts", "reb", "ast", "min", "gp"}
PLAYER_HISTORY_COLUMNS = [
    "season",
    "player_id",
    "player_name",
    "team",
    "game_id",
    "game_date",
    "matchup",
    "opponent",
    "is_home",
    "wl",
    "min",
    "pts",
    "reb",
    "ast",
    "stl",
    "blk",
    "fgm",
    "fga",
    "fg_pct",
    "fg3m",
    "fg3a",
    "fg3_pct",
    "ftm",
    "fta",
    "ft_pct",
    "efg_pct",
    "ts_pct",
    "usage",
    "tov",
    "pra",
]
PLAYER_DEFENDER_COLUMNS = [
    "season",
    "off_player_id",
    "def_player_id",
    "def_player_name",
    "def_team",
    "gp",
    "matchup_min",
    "player_pts",
    "matchup_ast",
    "matchup_tov",
    "matchup_blk",
    "matchup_fgm",
    "matchup_fga",
    "matchup_fg3m",
    "matchup_fg3a",
    "matchup_ftm",
    "matchup_fta",
]
LEAN_OVER = 0.55
LEAN_UNDER = 0.45
NBA_ET = ZoneInfo("America/New_York")
NBA_STATS_SCOREBOARD = "https://stats.nba.com/stats/scoreboardv3"
LIVE_TIMEOUT = 9.0
LIVE_CACHE_SECONDS = 25
LIVE_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
ODDS_CACHE_SECONDS = 300
ODDS_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
HOOPSAPI_CACHE_SECONDS = 21600
HOOPSAPI_CACHE: tuple[float, pd.DataFrame] | None = None
MAX_ODDS_DATES = 8
ESPN_INJURIES_URL = (
    "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
)
ESPN_INJURIES_PAGE = "https://www.espn.com/nba/injuries"
INJURY_CACHE_SECONDS = 300
INJURY_CACHE: dict[str, Any] = {}
INJURY_STATUS_LABELS = {
    "out": "Baja",
    "day-to-day": "Día a día",
    "day to day": "Día a día",
    "doubtful": "Duda alta",
    "questionable": "Duda",
    "probable": "Probable",
    "available": "Disponible",
}
AVAILABILITY_COEFFICIENT = 5.53
AVAILABILITY_MODEL = {
    "version": "availability-top5-v1",
    "fit_season": "2024-25",
    "holdout_season": "2025-26",
    "fit_team_games": 2384,
    "holdout_team_games": 2400,
    "coefficient_points_per_share": AVAILABILITY_COEFFICIENT,
    "fit_coefficient_standard_error": 1.39,
    "holdout_coefficient_points_per_share": 8.17,
    "holdout_coefficient_standard_error": 1.40,
    "pooled_coefficient_points_per_share": 7.53,
    "holdout_app_games": 1200,
    "holdout_app_mae_base": 11.34,
    "holdout_app_mae_adjusted": 11.22,
    "holdout_app_winner_accuracy_base": 0.69,
    "holdout_app_winner_accuracy_adjusted": 0.6858,
    "description": (
        "Regresión del margen local por la fracción de PRA del top-5 ausente, "
        "con efectos fijos de equipo, rival y temporada. Entrenada con 2024-25 "
        "y evaluada en 2025-26. El coeficiente aislado del holdout fue 8,17; "
        "se aplica 5,53, la estimación de 2024-25, como corrección conservadora."
    ),
}
TOTAL_INJURY_SCORING_FACTOR = 0.35
INJURY_MODEL_NOTE = (
    "Ajuste experimental de disponibilidad: el margen usa el coeficiente "
    "histórico top-5 PRA (5,53 puntos por fracción de PRA ausente). El total "
    "también se ajusta: por cada baja Out clave se descuenta el 35% de sus "
    "puntos por partido estimados, como reserva conservadora por reemplazo. "
    "P(over) e intervalo se recalculan con los residuos históricos del total. "
    "El coeficiente aislado del holdout fue 8,17; el factor de anotación no está calibrado/validado como modelo independiente; "
    "solo considera bajas Out con estadísticas 2026-27 y no es una probabilidad oficial."
)
INJURY_IMPACT_NOTE = (
    "Para cada equipo se calcula qué fracción del PRA de su top-5 está de baja. "
    "El margen se mueve 5,53 puntos por fracción completa (a favor si falta el "
    "rival) y la probabilidad de ganar se recalcula con los residuos históricos "
    "del margen. En la prueba 2025-26 el MAE de margen mejoró de 11,34 a 11,22, "
    "pero el acierto de ganador no mejoró (69,0% → 68,6%). Es una estimación "
    "histórica agregada, no una pérdida de puntos inventada ni una garantía para "
    "un partido concreto."
)
INJURY_LIMITATIONS = [
    "ESPN publica el estado y una nota periodística; no garantiza que la baja se "
    "mantenga hasta el partido ni sustituye un reporte oficial de la NBA.",
    "El ranking interno usa las medias por partido de 2026-27 y puede estar "
    "afectado por muestras cortas, traspasos o jugadores sin minutos.",
    "El ajuste solo aplica a bajas confirmadas (Out) de jugadores del top-5 con "
    "al menos 1 partido y PRA 2026-27. Día a día, dudas, jugadores sin muestra "
    "y cambios de última hora no se ajustan.",
    "El total y P(over) reciben un ajuste experimental por anotación ausente; los props no se ajustan. El margen, ganador y hándicap usan el ajuste PRA. No se modelan minutos ni la sustitución real del jugador.",
    "La calibración histórica define 'ausente' como cualquier jugador del top-5 "
    "de PRA de la temporada anterior que no jugó, no solo las bajas Out de ESPN; "
    "la app aplica solo Out, así que el coeficiente es aproximado.",
    "El coeficiente es una estimación histórica agregada, no un impacto específico "
    "por jugador. El holdout 2025-26 dio 8,17 frente a 5,53 y el acierto de "
    "ganador no mejoró; la incertidumbre de un partido individual sigue siendo alta.",
]
ESPN_TO_NBA = {
    "GS": "GSW",
    "NO": "NOP",
    "NY": "NYK",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
}


class BetBuilderSelectionIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=64)
    market: str = Field(..., min_length=1, max_length=32)
    side: str = Field(..., min_length=1, max_length=8)
    line: float | None = Field(None, ge=-100, le=400)
    event_date: str | None = Field(None, max_length=10)


class BetBuilderAnalyzeIn(BaseModel):
    selections: list[BetBuilderSelectionIn] = Field(default_factory=list, max_length=20)
    stake: float = Field(10.0, gt=0, le=1_000_000.0)
    decimal_odds: float | None = Field(None, gt=1.0, le=1000.0)
    injuries: bool = False


app = FastAPI(
    title="NBA ML API",
    description=(
        "Prediccion de totales, handicap y props de jugadores "
        "(PTS, REB, AST y PRA)."
    ),
    version="0.6.1",
    # Vercel's Python runtime currently exposes an OpenTelemetry logger
    # signature incompatible with FastAPI's native request-log telemetry.
    # Keep normal application/runtime logs, but disable this FastAPI bridge.
    telemetry={"logs": False},
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.include_router(lab_live_router)
app.include_router(live_player_router)
app.include_router(lineup_impact_router)


# ---------------------------------------------------------------------------
# Carga de artefactos
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _artifact_cached() -> dict:
    return load_artifact(ARTIFACTS / "model.joblib")


@lru_cache(maxsize=1)
def _state_cached() -> pd.DataFrame:
    return load_team_state(ARTIFACTS / "team_state.csv")


@lru_cache(maxsize=1)
def _schedule_cached() -> pd.DataFrame:
    return pd.read_csv(
        ARTIFACTS / "schedule_2026_27.csv",
        dtype={"game_id": str},
        parse_dates=["game_date"],
    )


@lru_cache(maxsize=1)
def _test_predictions_cached() -> pd.DataFrame:
    return pd.read_csv(
        ARTIFACTS / "test_predictions.csv",
        dtype={"game_id": str},
        parse_dates=["game_date"],
    )


@lru_cache(maxsize=8)
def _players_cached(season: str, mode: str) -> pd.DataFrame:
    suffix = PLAYER_MODES.get(mode)
    if suffix is None:
        raise ValueError("Modo de jugadores no valido")
    path = ARTIFACTS / f"player_stats_{season.replace('-', '_')}_{suffix}.csv"
    return pd.read_csv(path, dtype={"player_id": int})


@lru_cache(maxsize=1)
def _player_props_cached() -> dict:
    return load_player_props_artifact(ARTIFACTS / "player_props.joblib")


@lru_cache(maxsize=1)
def _player_state_cached() -> pd.DataFrame:
    return load_player_state(ARTIFACTS / "player_state.csv")


@lru_cache(maxsize=1)
def _player_history_cached() -> pd.DataFrame:
    path = ARTIFACTS / "player_game_logs_recent.csv"
    if not path.exists():
        return pd.DataFrame(columns=PLAYER_HISTORY_COLUMNS)
    return pd.read_csv(
        path,
        dtype={"player_id": int, "game_id": str},
        parse_dates=["game_date"],
    )


@lru_cache(maxsize=1)
def _player_defenders_cached() -> pd.DataFrame:
    path = ARTIFACTS / "player_defenders_recent.csv"
    if not path.exists():
        return pd.DataFrame(columns=PLAYER_DEFENDER_COLUMNS)
    return pd.read_csv(
        path,
        dtype={"off_player_id": int, "def_player_id": int},
    )


@lru_cache(maxsize=1)
def _player_bio_cached() -> dict[int, dict[str, Any]]:
    path = ARTIFACTS / "player_bio.csv"
    if not path.exists():
        return {}
    frame = pd.read_csv(path)
    return {
        int(row.player_id): {
            "player_name": str(row.player_name),
            "team": str(row.team).upper().strip(),
            "height_inches": _rounded(row.height_inches, 1),
            "weight": _rounded(row.weight, 1),
        }
        for row in frame.itertuples(index=False)
        if not pd.isna(row.player_id)
    }


def _artifact() -> dict:
    try:
        return _artifact_cached()
    except FileNotFoundError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _state() -> pd.DataFrame:
    try:
        return _state_cached()
    except FileNotFoundError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _schedule() -> pd.DataFrame:
    try:
        return _schedule_cached().copy()
    except FileNotFoundError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _test_predictions() -> pd.DataFrame:
    try:
        return _test_predictions_cached().copy()
    except FileNotFoundError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _players(season: str, mode: str) -> pd.DataFrame:
    try:
        return _players_cached(season, mode).copy()
    except FileNotFoundError as error:
        raise HTTPException(
            status_code=404,
            detail=f"No hay estadisticas de jugadores para {season} ({mode})",
        ) from error


def _player_props() -> dict:
    try:
        return _player_props_cached()
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _player_state() -> pd.DataFrame:
    try:
        return _player_state_cached().copy()
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _player_history() -> pd.DataFrame:
    return _player_history_cached().copy()


def _player_defenders() -> pd.DataFrame:
    return _player_defenders_cached().copy()


def _player_bio() -> dict[int, dict[str, Any]]:
    return _player_bio_cached()


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Supabase persistence (server-side only; optional until Vercel secrets exist)
# ---------------------------------------------------------------------------

SUPABASE_URL = os.getenv("SUPABASE_URL", "https://pdzzhrvftjmucrgeojrq.supabase.co").rstrip("/")
SUPABASE_SECRET = os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
SUPABASE_TIMEOUT = 4.0


def _supabase_request(method: str, table: str, *, params: dict[str, str] | None = None,
                      payload: Any = None, on_conflict: str | None = None) -> list[dict[str, Any]] | None:
    """Data API helper. Never sends the privileged key to the browser."""
    if not SUPABASE_SECRET:
        return None
    headers = {
        "apikey": SUPABASE_SECRET,
        "Authorization": f"Bearer {SUPABASE_SECRET}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if payload is not None:
        headers["Prefer"] = "resolution=merge-duplicates,return=representation" if on_conflict else "return=representation"
    query = dict(params or {})
    if on_conflict:
        query["on_conflict"] = on_conflict
    try:
        response = httpx.request(
            method, f"{SUPABASE_URL}/rest/v1/{table}", headers=headers,
            params=query, json=_clean(payload) if payload is not None else None, timeout=SUPABASE_TIMEOUT,
        )
        response.raise_for_status()
        if not response.content:
            return []
        data = response.json()
        return data if isinstance(data, list) else []
    except Exception as error:
        print(f"Supabase {method} {table} failed: {error}")
        return None


def _persist_upcoming_predictions(rows: list[dict[str, Any]], season: str,
                                  model_version: str, line: float) -> int:
    if not rows or not SUPABASE_SECRET:
        return 0
    games = [{
        "game_id": str(row["game_id"]), "season": season, "game_date": row["date"],
        "home_team": row["home"], "away_team": row["away"],
        "status": "scheduled", "source": "NBA TOTALS",
    } for row in rows]
    games_saved = _supabase_request("POST", "games", payload=games, on_conflict="game_id")
    if games_saved is None:
        return 0
    game_ids = list(dict.fromkeys(item["game_id"] for item in games))
    start = pd.Timestamp.now(tz="UTC").normalize().isoformat()
    existing = _supabase_request(
        "GET", "predictions",
        params={"select": "game_id,model_version,market,line",
                "game_id": f"in.({','.join(game_ids)})",
                "model_version": f"eq.{model_version}", "market": "eq.total",
                "generated_at": f"gte.{start}"},
    )
    if existing is None:
        return 0
    seen = {(str(x.get("game_id")), float(x.get("line"))) for x in existing if x.get("line") is not None}
    snapshots = []
    for row in rows:
        key = (str(row["game_id"]), float(line))
        if key in seen:
            continue
        snapshots.append({
            "game_id": str(row["game_id"]), "model_version": model_version,
            "predicted_total": row.get("predicted_total"), "line": line,
            "probability_over": row.get("probability_over"),
            "predicted_margin": row.get("predicted_margin"),
            "possible_winner": row.get("possible_winner"),
            "model_handicap": row.get("model_handicap"), "market": "total",
            "metadata": {
                "source": "pregame_upcoming", "date": row.get("date"),
                "injury_adjusted": bool((row.get("availability") or {}).get("model_adjusted")),
                "market_total": row.get("market_total"),
                "market_provider": row.get("market_provider"),
            },
        })
        seen.add(key)
    result = _supabase_request("POST", "predictions", payload=snapshots) if snapshots else []
    return len(result or []) if result is not None else 0


def _persist_player_predictions(games: list[dict[str, Any]], season: str,
                                model_version: str) -> int:
    if not games or not SUPABASE_SECRET:
        return 0
    game_rows = [{
        "game_id": str(game["game_id"]), "season": season, "game_date": game["date"],
        "home_team": game["home"], "away_team": game["away"],
        "status": "scheduled", "source": "NBA TOTALS",
    } for game in games]
    games_saved = _supabase_request("POST", "games", payload=game_rows, on_conflict="game_id")
    if games_saved is None:
        return 0
    game_ids = list(dict.fromkeys(item["game_id"] for item in game_rows))
    start = pd.Timestamp.now(tz="UTC").normalize().isoformat()
    existing = _supabase_request(
        "GET", "player_predictions",
        params={"select": "game_id,player_id,market",
                "game_id": f"in.({','.join(game_ids)})", "generated_at": f"gte.{start}"},
    )
    if existing is None:
        return 0
    seen = {(str(x.get("game_id")), str(x.get("player_id")), str(x.get("market"))) for x in existing}
    snapshots = []
    stat_map = {"PTS": "projected_pts", "REB": "projected_reb",
                "AST": "projected_ast", "3PM": "projected_3pm", "PRA": "projected_pra"}
    for game in games:
        for player in game.get("players", []):
            for market, field in stat_map.items():
                value = player.get(field)
                if value is None and market == "3PM":
                    value = player.get("projected_fg3m")
                if value is None:
                    continue
                player_id = player.get("player_id")
                key = (str(game["game_id"]), str(player_id), market)
                if key in seen:
                    continue
                snapshots.append({
                    "game_id": str(game["game_id"]), "player_id": player_id,
                    "player_name": str(player.get("player_name") or player.get("name") or "Unknown"),
                    "team": player.get("team"), "market": market,
                    "predicted_value": value, "line": None, "probability_over": None,
                    "metadata": {
                        "model_version": model_version,
                        "grade": player.get("grade"),
                        "confidence": player.get("confidence"),
                        "absence_adjustments": player.get("absence_adjustments", []),
                    },
                })
                seen.add(key)
    result = _supabase_request("POST", "player_predictions", payload=snapshots) if snapshots else []
    return len(result or []) if result is not None else 0


def _settle_persisted_predictions(frame: pd.DataFrame) -> int:
    """Settle only forecasts that were actually persisted before the final score."""
    if frame.empty or not SUPABASE_SECRET or "game_id" not in frame.columns:
        return 0
    game_ids = [str(x) for x in frame["game_id"].dropna().unique()]
    if not game_ids:
        return 0
    forecasts = _supabase_request(
        "GET", "predictions",
        params={"select": "id,game_id,predicted_total,line,probability_over",
                "game_id": f"in.({','.join(game_ids)})", "market": "eq.total"},
    ) or []
    if not forecasts:
        return 0
    actuals = {str(row.game_id): row for row in frame.itertuples(index=False)}
    for game_id, actual in actuals.items():
        _supabase_request(
            "PATCH", "games",
            params={"game_id": f"eq.{game_id}"},
            payload={
                "status": "final",
                "home_score": int(actual.home_score) if hasattr(actual, "home_score") and pd.notna(actual.home_score) else None,
                "away_score": int(actual.away_score) if hasattr(actual, "away_score") and pd.notna(actual.away_score) else None,
                "source": "NBA TOTALS / results",
            },
        )
    settlements = []
    for prediction in forecasts:
        actual = actuals.get(str(prediction["game_id"]))
        if actual is None or pd.isna(getattr(actual, "total_points", np.nan)):
            continue
        total = float(actual.total_points)
        line_value = prediction.get("line")
        predicted = prediction.get("predicted_total")
        if line_value is None:
            continue
        line_number = float(line_value)
        side = "OVER" if total > line_number else "UNDER" if total < line_number else "PUSH"
        probability = prediction.get("probability_over")
        probability_value = float(probability) if probability is not None else None
        lean = "OVER" if probability_value is not None and probability_value >= 0.55 else (
            "UNDER" if probability_value is not None and probability_value <= 0.45 else None
        )
        hit = None if side == "PUSH" or lean is None else side == lean
        settlements.append({
            "prediction_id": prediction["id"], "actual_total": total,
            "actual_margin": getattr(actual, "actual_margin", None),
            "actual_result": side,
            "total_error": (float(predicted) - total) if predicted is not None else None,
            "hit": hit,
        })
    result = _supabase_request(
        "POST", "prediction_results", payload=settlements,
        on_conflict="prediction_id",
    ) if settlements else []
    return len(result or []) if result is not None else 0


def _clean(value: Any) -> Any:
    """Convierte tipos de pandas/numpy a JSON estricto (sin NaN)."""
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, np.ndarray):
        return [_clean(item) for item in value.tolist()]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        value = float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _ok(payload: dict[str, Any]) -> JSONResponse:
    return JSONResponse(content=_clean(payload))


def _today(value: str | None = None) -> pd.Timestamp:
    if not value:
        return _et_today()
    try:
        return pd.Timestamp(value).normalize()
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=400, detail="Fecha no valida; usa YYYY-MM-DD"
        ) from error


def _season_for(day: pd.Timestamp) -> str:
    year = day.year if day.month >= 9 else day.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


def _et_today() -> pd.Timestamp:
    """Fecha NBA: usa hora del Este, no la del servidor (Vercel corre en UTC)."""
    return pd.Timestamp.now(tz=NBA_ET).normalize().tz_localize(None)


def _nba_abbreviation(value: str) -> str:
    text = str(value or "").upper().strip()
    return ESPN_TO_NBA.get(text, text)


def _fetch_espn_scoreboard(
    day: pd.Timestamp, schedule: pd.DataFrame
) -> pd.DataFrame:
    """Marcadores de ESPN; se usan solo para actualizar la tabla de resultados."""
    columns = [
        "game_id",
        "status",
        "status_text",
        "home_score",
        "away_score",
        "total_points",
    ]
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    try:
        response = httpx.get(
            url,
            params={"dates": day.strftime("%Y%m%d")},
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; nba-ml/0.2)",
                "Accept": "application/json",
            },
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        events = response.json().get("events", [])
    except Exception:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for event in events:
        competitions = event.get("competitions") or []
        if not competitions:
            continue
        competitors = competitions[0].get("competitors") or []
        home = next(
            (item for item in competitors if item.get("homeAway") == "home"), None
        )
        away = next(
            (item for item in competitors if item.get("homeAway") == "away"), None
        )
        if not home or not away:
            continue
        home_team = _nba_abbreviation(home.get("team", {}).get("abbreviation"))
        away_team = _nba_abbreviation(away.get("team", {}).get("abbreviation"))
        try:
            event_day = (
                pd.Timestamp(event["date"]).tz_convert(NBA_ET).normalize().tz_localize(None)
            )
        except Exception:
            continue
        candidates = schedule[
            schedule["game_date"].eq(event_day)
            & schedule["home"].eq(home_team)
            & schedule["away"].eq(away_team)
        ]
        if candidates.empty:
            continue

        status_info = event.get("status", {}).get("type", {})
        state = str(status_info.get("state") or "")
        completed = bool(status_info.get("completed"))
        status = 3 if completed or state == "post" else (2 if state == "in" else 1)
        home_score = pd.to_numeric(home.get("score"), errors="coerce")
        away_score = pd.to_numeric(away.get("score"), errors="coerce")
        total = None
        if status == 3 and pd.notna(home_score) and pd.notna(away_score):
            total = float(home_score) + float(away_score)
        rows.append(
            {
                "game_id": str(candidates.iloc[0]["game_id"]),
                "status": status,
                "status_text": str(
                    status_info.get("shortDetail") or status_info.get("description") or ""
                ).strip(),
                "home_score": home_score,
                "away_score": away_score,
                "total_points": total,
            }
        )

    return pd.DataFrame(rows, columns=columns)


def _fetch_nba_scoreboard(day: pd.Timestamp) -> pd.DataFrame:
    """Resultados en vivo de stats.nba.com para una fecha NBA (sin nba_api)."""
    columns = [
        "game_id",
        "status",
        "status_text",
        "home_score",
        "away_score",
        "total_points",
    ]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nba.com/",
        "Origin": "https://www.nba.com",
    }
    params = {"GameDate": day.strftime("%m/%d/%Y"), "LeagueID": "00"}

    try:
        response = httpx.get(
            NBA_STATS_SCOREBOARD,
            params=params,
            headers=headers,
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        games = response.json()["scoreboard"]["games"]
    except Exception:
        # La web debe seguir funcionando con el calendario cacheado si la NBA falla.
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for game in games:
        status = int(game.get("gameStatus") or 1)
        home_score = pd.to_numeric(game.get("homeTeam", {}).get("score"), errors="coerce")
        away_score = pd.to_numeric(game.get("awayTeam", {}).get("score"), errors="coerce")
        total = None
        if status == 3 and pd.notna(home_score) and pd.notna(away_score):
            total = float(home_score) + float(away_score)
        rows.append(
            {
                "game_id": str(game.get("gameId")),
                "status": status,
                "status_text": str(game.get("gameStatusText") or "").strip(),
                "home_score": home_score,
                "away_score": away_score,
                "total_points": total,
            }
        )

    return pd.DataFrame(rows, columns=columns)


def _fetch_scoreboard(day: pd.Timestamp, schedule: pd.DataFrame) -> pd.DataFrame:
    """ESPN primero (Vercel lo alcanza de forma fiable) y stats.nba.com después."""
    key = day.strftime("%Y-%m-%d")
    cached = LIVE_CACHE.get(key)
    if cached and time.time() - cached[0] < LIVE_CACHE_SECONDS:
        return cached[1].copy()

    frame = _fetch_espn_scoreboard(day, schedule)
    if frame.empty:
        frame = _fetch_nba_scoreboard(day)
    LIVE_CACHE[key] = (time.time(), frame.copy())
    return frame


def _live_dates(date: str | None = None) -> list[pd.Timestamp]:
    if date:
        return [_today(date)]
    today = _et_today()
    # Incluye el dia anterior: los partidos del Oeste pueden acabar tras medianoche ET.
    return [today - pd.Timedelta(days=1), today]


def _merge_live(
    schedule: pd.DataFrame, dates: list[pd.Timestamp]
) -> tuple[pd.DataFrame, str | None]:
    frames = [_fetch_scoreboard(day, schedule) for day in dates]
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return schedule, None

    live = pd.concat(frames, ignore_index=True)
    live = live.drop_duplicates(subset=["game_id"], keep="last").set_index("game_id")
    merged = schedule.copy()
    for column in ["status", "status_text", "home_score", "away_score", "total_points"]:
        if column not in live.columns:
            continue
        mapped = merged["game_id"].map(live[column])
        merged[column] = mapped.where(mapped.notna(), merged[column])
    updated = pd.Timestamp.now(tz=NBA_ET).strftime("%Y-%m-%d %H:%M ET")
    return merged, updated


def _team_names(state: pd.DataFrame) -> dict[str, str]:
    return {
        str(row.team_abbreviation): str(row.team_name)
        for row in state.itertuples(index=False)
    }


def _team_ids(state: pd.DataFrame) -> dict[str, int]:
    return {
        str(row.team_abbreviation): int(row.team_id)
        for row in state.itertuples(index=False)
        if not pd.isna(row.team_id)
    }


def _team_logo_url(team_id: Any) -> str | None:
    if team_id is None or pd.isna(team_id):
        return None
    return f"https://cdn.nba.com/logos/nba/{int(team_id)}/global/L/logo.svg"


def _rounded(value: Any, digits: int = 1) -> float | None:
    if value is None or pd.isna(value):
        return None
    return round(float(value), digits)


def _mean_value(frame: pd.DataFrame, column: str, digits: int = 3) -> float | None:
    if frame is None or frame.empty or column not in frame.columns:
        return None
    values = pd.to_numeric(frame[column], errors="coerce").dropna()
    if values.empty:
        return None
    return _rounded(values.mean(), digits)


def _sum_value(frame: pd.DataFrame, column: str) -> float:
    if frame is None or frame.empty or column not in frame.columns:
        return 0.0
    return float(pd.to_numeric(frame[column], errors="coerce").fillna(0).sum())


def _shooting_from_box(frame: pd.DataFrame) -> dict[str, Any]:
    """Efectividad agregada a partir de tiros convertidos/intentados."""
    fgm = _sum_value(frame, "fgm")
    fga = _sum_value(frame, "fga")
    fg3m = _sum_value(frame, "fg3m")
    fg3a = _sum_value(frame, "fg3a")
    ftm = _sum_value(frame, "ftm")
    fta = _sum_value(frame, "fta")
    pts = _sum_value(frame, "pts")
    return {
        "fgm": _rounded(fgm),
        "fga": _rounded(fga),
        "fg_pct": _rounded(fgm / fga, 3) if fga else None,
        "fg3m": _rounded(fg3m),
        "fg3a": _rounded(fg3a),
        "fg3_pct": _rounded(fg3m / fg3a, 3) if fg3a else None,
        "ftm": _rounded(ftm),
        "fta": _rounded(fta),
        "ft_pct": _rounded(ftm / fta, 3) if fta else None,
        "efg_pct": _rounded((fgm + 0.5 * fg3m) / fga, 3) if fga else None,
        "ts_pct": _rounded(
            pts / (2 * (fga + 0.44 * fta)),
            3,
        )
        if fga or fta
        else None,
    }


def _history_game_payload(row: Any, team_ids: dict[str, int]) -> dict[str, Any]:
    opponent = str(row.opponent).upper().strip()
    row_team = str(row.team).upper().strip()
    return {
        "game_id": str(row.game_id),
        "season": str(row.season),
        "date": pd.Timestamp(row.game_date).strftime("%Y-%m-%d"),
        "team": row_team,
        "team_logo_url": _team_logo_url(team_ids.get(row_team)),
        "opponent": opponent,
        "opponent_logo_url": _team_logo_url(team_ids.get(opponent)),
        "is_home": bool(row.is_home),
        "wl": None if pd.isna(row.wl) else str(row.wl),
        "min": _rounded(row.min),
        "pts": _rounded(row.pts),
        "reb": _rounded(row.reb),
        "ast": _rounded(row.ast),
        "stl": _rounded(row.stl),
        "blk": _rounded(row.blk),
        "fgm": _rounded(getattr(row, "fgm", None)),
        "fga": _rounded(getattr(row, "fga", None)),
        "fg_pct": _rounded(getattr(row, "fg_pct", None), 3),
        "fg3m": _rounded(getattr(row, "fg3m", None)),
        "fg3a": _rounded(getattr(row, "fg3a", None)),
        "fg3_pct": _rounded(getattr(row, "fg3_pct", None), 3),
        "ftm": _rounded(getattr(row, "ftm", None)),
        "fta": _rounded(getattr(row, "fta", None)),
        "ft_pct": _rounded(getattr(row, "ft_pct", None), 3),
        "efg_pct": _rounded(getattr(row, "efg_pct", None), 3),
        "ts_pct": _rounded(getattr(row, "ts_pct", None), 3),
        "usage": _rounded(getattr(row, "usage", None), 3),
        "tov": _rounded(row.tov),
        "pra": _rounded(row.pra),
    }


def _row_value(row: Any, key: str) -> Any:
    if row is None:
        return None
    if isinstance(row, pd.Series):
        return row.get(key)
    return getattr(row, key, None)


def _role_group(
    reb: Any,
    ast: Any,
    fg3a: Any,
    height_inches: Any = None,
) -> str | None:
    """Agrupa por altura; si falta, usa el perfil estadistico."""
    height = _rounded(height_inches, 1)
    if height is not None and height > 0:
        if height >= 82:
            return "big"
        if height <= 77:
            return "guard"
        return "wing"
    rebounds = _rounded(reb, 3)
    assists = _rounded(ast, 3)
    threes = _rounded(fg3a, 3)
    if rebounds is None:
        return None
    if rebounds >= 7.0 and (threes is None or threes <= 3.5):
        return "big"
    if (assists is not None and assists >= 5.0) or (
        threes is not None and threes >= 5.0 and rebounds < 5.5
    ):
        return "guard"
    return "wing"


def _season_profile(
    row: Any | None,
    bio: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    gp = _row_value(row, "gp")
    player_id = _row_value(row, "player_id")
    height = None
    if bio is not None and player_id is not None and not pd.isna(player_id):
        height = bio.get(int(player_id), {}).get("height_inches")
    return {
        "gp": int(gp) if gp is not None and not pd.isna(gp) else None,
        "min": _rounded(_row_value(row, "min")),
        "pts": _rounded(_row_value(row, "pts")),
        "reb": _rounded(_row_value(row, "reb")),
        "ast": _rounded(_row_value(row, "ast")),
        "stl": _rounded(_row_value(row, "stl")),
        "blk": _rounded(_row_value(row, "blk")),
        "role": _role_group(
            _row_value(row, "reb"),
            _row_value(row, "ast"),
            _row_value(row, "fg3a"),
            height,
        ),
    }


def _likely_defender_payload(
    player_id: int,
    opponent: str,
    defender_groups: pd.DataFrame,
    pergame: pd.DataFrame,
    target_row: Any | None,
    team_names: dict[str, str],
    team_ids: dict[str, int],
    bio: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    """Posible defensor del proximo rival, sin presentarlo como asignacion oficial."""
    opponent = opponent.upper().strip()
    season_rows = {
        int(row.player_id): row
        for row in pergame.itertuples(index=False)
        if not pd.isna(row.player_id)
    }

    if not defender_groups.empty and "team" in defender_groups.columns:
        candidates = defender_groups[
            defender_groups["team"]
            .astype(str)
            .str.upper()
            .str.strip()
            .eq(opponent)
        ].copy()
        if not candidates.empty:
            candidate = candidates.sort_values(
                "matchup_min", ascending=False
            ).iloc[0]
            defender_id = int(candidate["def_player_id"])
            profile = _season_profile(season_rows.get(defender_id), bio)
            matched_games = max(1.0, float(candidate["gp"]))
            fga = float(candidate["matchup_fga"])
            matchup_min = float(candidate["matchup_min"])
            confidence = (
                "media"
                if matchup_min >= 10
                and (profile["min"] is None or profile["min"] >= 12)
                else "baja"
            )
            return {
                "player_id": defender_id,
                "player_name": str(candidate["def_player_name"]),
                "team": opponent,
                "team_name": team_names.get(opponent, opponent),
                "team_logo_url": _team_logo_url(team_ids.get(opponent)),
                "headshot_url": (
                    "https://cdn.nba.com/headshots/nba/latest/260x190/"
                    f"{defender_id}.png"
                ),
                "basis": "historial",
                "confidence": confidence,
                "is_historical": True,
                "matchup_gp": int(candidate["gp"]),
                "matchup_min": _rounded(matchup_min, 1),
                "matchup_min_pg": _rounded(
                    matchup_min / matched_games, 1
                ),
                "player_pts_pg": _rounded(
                    float(candidate["player_pts"]) / matched_games, 1
                ),
                "fg_pct": _rounded(
                    float(candidate["matchup_fgm"]) / fga, 3
                )
                if fga
                else None,
                **profile,
            }

    if pergame.empty:
        return None
    roster = pergame[
        pergame["team"].astype(str).str.upper().str.strip().eq(opponent)
    ].copy()
    if roster.empty:
        return None
    roster["_gp"] = pd.to_numeric(roster["gp"], errors="coerce").fillna(0)
    roster["_min"] = pd.to_numeric(roster["min"], errors="coerce").fillna(0)
    roster = roster[(roster["_gp"] >= 1) & (roster["_min"] >= 10)].copy()
    if roster.empty:
        return None
    target_role = _role_group(
        _row_value(target_row, "reb"),
        _row_value(target_row, "ast"),
        _row_value(target_row, "fg3a"),
        bio.get(player_id, {}).get("height_inches"),
    )
    roster["_role"] = [
        _role_group(
            row.reb,
            row.ast,
            row.fg3a,
            bio.get(int(row.player_id), {}).get("height_inches"),
        )
        for row in roster.itertuples(index=False)
    ]
    if target_role is not None:
        same_role = roster[roster["_role"].eq(target_role)]
        if not same_role.empty:
            roster = same_role
    row = roster.sort_values("_min", ascending=False).iloc[0]
    profile = _season_profile(row, bio)
    return {
        "player_id": int(row.player_id),
        "player_name": str(row.player_name),
        "team": opponent,
        "team_name": team_names.get(opponent, opponent),
        "team_logo_url": _team_logo_url(team_ids.get(opponent)),
        "headshot_url": (
            "https://cdn.nba.com/headshots/nba/latest/260x190/"
            f"{int(row.player_id)}.png"
        ),
        "basis": "rol",
        "confidence": "baja",
        "is_historical": False,
        "matchup_gp": None,
        "matchup_min": None,
        "matchup_min_pg": None,
        "player_pts_pg": None,
        "fg_pct": None,
        **profile,
    }


def _espn_price(block: dict[str, Any] | None) -> Any:
    """Precio americano de un bloque de cuota de ESPN (cierre, actual o apertura)."""
    if not isinstance(block, dict) or not block:
        return None
    for key in ("close", "current", "open"):
        nested = block.get(key) or {}
        if isinstance(nested, dict) and nested.get("odds") is not None:
            return nested.get("odds")
    return block.get("odds")


def _fetch_espn_odds(day: pd.Timestamp, schedule: pd.DataFrame) -> pd.DataFrame:
    """Hándicap y cuotas de total de ESPN para una fecha concreta."""
    columns = [
        "game_id",
        "market_spread",
        "market_total",
        "market_details",
        "market_provider",
        "over_odds",
        "under_odds",
        "market_bookmakers",
    ]
    key = f"odds:{day:%Y-%m-%d}"
    cached = ODDS_CACHE.get(key)
    if cached and time.time() - cached[0] < ODDS_CACHE_SECONDS:
        return cached[1].copy()

    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    try:
        response = httpx.get(
            url,
            params={"dates": day.strftime("%Y%m%d")},
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; nba-ml/0.3)",
                "Accept": "application/json",
            },
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        events = response.json().get("events", [])
    except Exception:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for event in events:
        competitions = event.get("competitions") or []
        if not competitions:
            continue
        competition = competitions[0]
        competitors = competition.get("competitors") or []
        home = next(
            (item for item in competitors if item.get("homeAway") == "home"), None
        )
        away = next(
            (item for item in competitors if item.get("homeAway") == "away"), None
        )
        if not home or not away:
            continue
        home_team = _nba_abbreviation(home.get("team", {}).get("abbreviation"))
        away_team = _nba_abbreviation(away.get("team", {}).get("abbreviation"))
        try:
            event_day = (
                pd.Timestamp(event["date"]).tz_convert(NBA_ET).normalize().tz_localize(None)
            )
        except Exception:
            continue
        candidates = schedule[
            schedule["game_date"].eq(event_day)
            & schedule["home"].eq(home_team)
            & schedule["away"].eq(away_team)
        ]
        if candidates.empty:
            continue

        odds_list = competition.get("odds") or []
        selected = next(
            (
                item
                for item in odds_list
                if item.get("spread") is not None or item.get("overUnder") is not None
            ),
            None,
        )
        if selected is None:
            continue
        total_block = selected.get("total") or {}
        over_block = total_block.get("over") or {}
        under_block = total_block.get("under") or {}
        rows.append(
            {
                "game_id": str(candidates.iloc[0]["game_id"]),
                "market_spread": pd.to_numeric(
                    selected.get("spread"), errors="coerce"
                ),
                "market_total": pd.to_numeric(
                    selected.get("overUnder"), errors="coerce"
                ),
                "market_details": selected.get("details"),
                "market_provider": (selected.get("provider") or {}).get("displayName"),
                "over_odds": _espn_price(over_block),
                "under_odds": _espn_price(under_block),
                "market_bookmakers": [],
            }
        )

    frame = pd.DataFrame(rows, columns=columns)
    ODDS_CACHE[key] = (time.time(), frame.copy())
    return frame


def _normalise_team_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _parse_hoopsapi_odds(payload: dict[str, Any], schedule: pd.DataFrame) -> pd.DataFrame:
    """Normaliza cuotas HoopsAPI y las enlaza con el calendario local."""
    columns = [
        "game_id", "market_spread", "market_total", "market_details",
        "market_provider", "over_odds", "under_odds", "market_bookmakers",
    ]
    names = _team_names(_state())
    abbreviations = {
        _normalise_team_name(full_name): abbreviation
        for abbreviation, full_name in names.items()
    }
    schedule_frame = schedule.copy()
    schedule_frame["game_date"] = pd.to_datetime(schedule_frame["game_date"]).dt.normalize()
    rows: list[dict[str, Any]] = []
    for event in payload.get("games", []) if isinstance(payload, dict) else []:
        try:
            start = pd.Timestamp(event.get("start_time"))
            if start.tzinfo is None:
                start = start.tz_localize("UTC")
            event_day = start.tz_convert(NBA_ET).normalize().tz_localize(None)
        except Exception:
            continue
        home = abbreviations.get(_normalise_team_name(event.get("home")))
        away = abbreviations.get(_normalise_team_name(event.get("away")))
        if not home or not away:
            continue
        candidates = schedule_frame[
            schedule_frame["game_date"].eq(event_day)
            & schedule_frame["home"].eq(home)
            & schedule_frame["away"].eq(away)
        ]
        if candidates.empty:
            continue

        full_game = (event.get("periods") or {}).get("ft") or {}
        books: list[dict[str, Any]] = []
        spreads: list[float] = []
        for bookmaker, markets in full_game.items():
            if not isinstance(markets, dict):
                continue
            total = markets.get("total")
            if isinstance(total, list):
                total = total[0] if total else None
            if not isinstance(total, dict):
                continue
            try:
                total_line = float(total.get("line"))
            except (TypeError, ValueError):
                continue
            over = pd.to_numeric(total.get("over"), errors="coerce")
            under = pd.to_numeric(total.get("under"), errors="coerce")
            books.append({
                "bookmaker": str(bookmaker),
                "line": total_line,
                "over_odds": float(over) if pd.notna(over) else None,
                "under_odds": float(under) if pd.notna(under) else None,
            })
            spread = markets.get("spread") or {}
            if isinstance(spread, dict):
                spread_line = pd.to_numeric(spread.get("line"), errors="coerce")
                if pd.notna(spread_line):
                    spreads.append(float(spread_line))

        if not books:
            continue
        median_line = float(np.median([item["line"] for item in books]))
        representative = min(books, key=lambda item: abs(item["line"] - median_line))
        rows.append({
            "game_id": str(candidates.iloc[0]["game_id"]),
            "market_spread": float(np.median(spreads)) if spreads else np.nan,
            "market_total": median_line,
            "market_details": f"HoopsAPI · {len(books)} casas",
            "market_provider": "HoopsAPI",
            "over_odds": representative["over_odds"],
            "under_odds": representative["under_odds"],
            "market_bookmakers": books,
        })
    return pd.DataFrame(rows, columns=columns)


def _fetch_hoopsapi_odds(schedule: pd.DataFrame) -> pd.DataFrame:
    """Consulta HoopsAPI con caché de seis horas para limitar el consumo gratuito."""
    global HOOPSAPI_CACHE
    api_key = os.getenv("HOOPSAPI_API_KEY", "").strip()
    if not api_key:
        return pd.DataFrame()
    if HOOPSAPI_CACHE and time.time() - HOOPSAPI_CACHE[0] < HOOPSAPI_CACHE_SECONDS:
        return HOOPSAPI_CACHE[1].copy()
    try:
        response = httpx.get(
            "https://hoopsapi.com/api/v1/games",
            params={"competition": "NBA"},
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        frame = _parse_hoopsapi_odds(response.json(), schedule)
    except Exception:
        return pd.DataFrame()
    HOOPSAPI_CACHE = (time.time(), frame.copy())
    return frame


def _odds_for_dates(
    dates: list[pd.Timestamp], schedule: pd.DataFrame
) -> pd.DataFrame:
    """Prioriza HoopsAPI y completa mercados/cuotas incompletos con ESPN."""
    unique: list[pd.Timestamp] = []
    for value in dates:
        day = pd.Timestamp(value).normalize()
        if day not in unique:
            unique.append(day)
    unique = sorted(unique)[:MAX_ODDS_DATES]
    if not unique:
        return pd.DataFrame()

    selected_schedule = schedule[
        pd.to_datetime(schedule["game_date"]).dt.normalize().isin(unique)
    ].copy()
    if selected_schedule.empty:
        return pd.DataFrame()

    hoops = _fetch_hoopsapi_odds(schedule)
    if not hoops.empty:
        selected_ids = set(selected_schedule["game_id"].astype(str))
        hoops = hoops[hoops["game_id"].astype(str).isin(selected_ids)].copy()

    # Una fila de HoopsAPI no basta: a veces trae la línea pero no los precios.
    # En esos casos también consultamos ESPN para completar Over/Under.
    hoops_by_id = (
        hoops.set_index(hoops["game_id"].astype(str), drop=False)
        if not hoops.empty else pd.DataFrame()
    )
    fallback_ids: set[str] = set()
    for row in selected_schedule.itertuples(index=False):
        game_id = str(row.game_id)
        if hoops.empty or game_id not in hoops_by_id.index:
            fallback_ids.add(game_id)
            continue
        market = hoops_by_id.loc[game_id]
        if isinstance(market, pd.DataFrame):
            market = market.iloc[0]
        if (
            pd.isna(market.get("market_total"))
            or pd.isna(market.get("over_odds"))
            or pd.isna(market.get("under_odds"))
        ):
            fallback_ids.add(game_id)

    fallback_schedule = selected_schedule[
        selected_schedule["game_id"].astype(str).isin(fallback_ids)
    ]
    fallback_dates = sorted(
        pd.to_datetime(fallback_schedule["game_date"]).dt.normalize().unique()
    )
    espn_frames: list[pd.DataFrame] = []
    if fallback_dates:
        workers = min(6, len(fallback_dates))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            espn_frames = list(pool.map(
                lambda day: _fetch_espn_odds(pd.Timestamp(day), schedule),
                fallback_dates,
            ))

    espn_frames = [frame for frame in espn_frames if not frame.empty]
    if hoops.empty:
        return (
            pd.concat(espn_frames, ignore_index=True, sort=False)
            .drop_duplicates(subset=["game_id"], keep="first")
            .reset_index(drop=True)
            if espn_frames else pd.DataFrame()
        )

    combined = hoops.copy()
    if espn_frames:
        espn = pd.concat(espn_frames, ignore_index=True, sort=False)
        espn = espn.drop_duplicates(subset=["game_id"], keep="first")
        combined = combined.set_index(combined["game_id"].astype(str), drop=False)
        espn = espn.set_index(espn["game_id"].astype(str), drop=False)
        for game_id, fallback in espn.iterrows():
            if game_id not in fallback_ids:
                continue
            if game_id not in combined.index:
                combined.loc[game_id] = fallback
                continue
            for column in (
                "market_spread", "market_total", "market_details",
                "market_provider", "over_odds", "under_odds",
            ):
                current = combined.at[game_id, column]
                if current is None or pd.isna(current):
                    combined.at[game_id, column] = fallback.get(column)
            current_books = combined.at[game_id, "market_bookmakers"]
            if not isinstance(current_books, list) or not current_books:
                combined.at[game_id, "market_bookmakers"] = fallback.get(
                    "market_bookmakers", []
                )
            if combined.at[game_id, "market_provider"] == "HoopsAPI":
                combined.at[game_id, "market_provider"] = "HoopsAPI + ESPN"
        return combined.reset_index(drop=True)

    return combined.reset_index(drop=True)


def _total_label(lean: str, line: float) -> str:
    if lean == "OVER":
        return f"▲ Más de {line:.1f} (Alta)"
    if lean == "UNDER":
        return f"▼ Menos de {line:.1f} (Baja)"
    return f"Sin señal · línea {line:.1f}"


def _directional_side(probability: float | None) -> str:
    if probability is None:
        return "—"
    if probability > 0.5:
        return "OVER"
    if probability < 0.5:
        return "UNDER"
    return "PUSH"


def _directional_label(probability: float | None, line: float) -> str:
    """Etiqueta direccional para la línea de mercado.

    Alta/Baja = señal fuerte (≥55% / ≤45%); Leve = 50-55%. Así la tabla
    muestra una dirección cuando el mercado está prácticamente equilibrado,
    sin ocultar que la ventaja estimada es pequeña.
    """
    if probability is None:
        return f"Sin cuota · línea {line:.1f}"
    if probability == 0.5:
        return f"Pick'em · {line:.1f}"
    if probability > 0.5:
        strength = "Alta" if probability >= LEAN_OVER else "Leve"
        return f"▲ Más de {line:.1f} ({strength})"
    strength = "Baja" if probability <= LEAN_UNDER else "Leve"
    return f"▼ Menos de {line:.1f} ({strength})"


def _handicap_fields(
    result: dict[str, Any],
    home_name: str,
    away_name: str,
    market: dict[str, Any] | pd.Series | None,
) -> dict[str, Any]:
    margin = result.get("predicted_margin")
    if margin is None or pd.isna(margin):
        return {
            "possible_winner": None,
            "model_handicap": None,
            "model_handicap_line": None,
            "model_handicap_favorite": None,
            "market_spread": None,
            "market_handicap": None,
            "handicap_edge": None,
            "handicap_pick": None,
            "home_cover_probability": None,
            "away_cover_probability": None,
        }

    margin = float(margin)
    favorite = home_name if margin >= 0 else away_name
    line = round(abs(margin) * 2) / 2
    if line < 0.5:
        line = 0.0
    suggested = f"{favorite} -{line:.1f}" if line > 0 else "Pick'em"

    market_spread = market.get("market_spread") if market is not None else None
    if market_spread is not None and pd.isna(market_spread):
        market_spread = None
    if market_spread is not None:
        market_spread = float(market_spread)
    market_details = market.get("market_details") if market is not None else None
    market_handicap = None
    if market_spread is not None:
        if market_spread < 0:
            market_handicap = f"{home_name} -{abs(market_spread):.1f}"
        elif market_spread > 0:
            market_handicap = f"{away_name} -{abs(market_spread):.1f}"
        else:
            market_handicap = "Pick'em"
    if not market_handicap:
        market_handicap = market_details

    model_home_spread = result.get("model_home_spread")
    edge = None
    if market_spread is not None and model_home_spread is not None:
        edge = float(model_home_spread) - market_spread

    home_cover = result.get("home_cover_probability")
    away_cover = result.get("away_cover_probability")
    pick = None
    if home_cover is not None:
        home_cover = float(home_cover)
        away_cover = float(away_cover) if away_cover is not None else 1.0 - home_cover
        if home_cover >= LEAN_OVER:
            pick = home_name
        elif home_cover <= LEAN_UNDER:
            pick = away_name
        else:
            pick = "Sin señal"

    return {
        "possible_winner": favorite,
        "model_handicap": suggested,
        "model_handicap_line": line,
        "model_handicap_favorite": favorite,
        "market_spread": market_spread,
        "market_handicap": market_handicap,
        "handicap_edge": edge,
        "handicap_pick": pick,
        "home_cover_probability": home_cover,
        "away_cover_probability": away_cover,
    }


def _analysis_text(
    result: dict[str, Any],
    home_name: str,
    away_name: str,
    line: float,
    market: dict[str, Any] | pd.Series | None = None,
    market_probability: float | None = None,
) -> str:
    predicted = float(result["predicted_total"])
    probability = (
        float(result["probability_over"])
        if result.get("probability_over") is not None
        else 0.5
    )
    lean = _lean(probability)
    difference = predicted - line
    if lean == "OVER":
        total_text = (
            f"El modelo proyecta {predicted:.1f} puntos, {difference:+.1f} frente "
            f"a la línea {line:.1f}; P(over) {probability:.0%} y señal OVER."
        )
    elif lean == "UNDER":
        total_text = (
            f"El modelo proyecta {predicted:.1f} puntos, {difference:+.1f} frente "
            f"a la línea {line:.1f}; P(over) {probability:.0%} y señal UNDER."
        )
    else:
        total_text = (
            f"El modelo proyecta {predicted:.1f} puntos, {difference:+.1f} frente "
            f"a la línea {line:.1f}; P(over) {probability:.0%}, sin señal clara."
        )

    parts = [total_text]
    margin = result.get("predicted_margin")
    if margin is not None and not pd.isna(margin):
        margin = float(margin)
        favorite = home_name if margin >= 0 else away_name
        handicap_line = round(abs(margin) * 2) / 2
        suggested = (
            f"{favorite} -{handicap_line:.1f}"
            if handicap_line >= 0.5
            else "Pick'em"
        )
        parts.append(
            f"Margen previsto {home_name} {margin:+.1f}; hándicap sugerido "
            f"{suggested}."
        )

    if market is not None:
        market_spread = market.get("market_spread")
        market_total = market.get("market_total")
        details = market.get("market_details")
        market_bits: list[str] = []
        if market_spread is not None and not pd.isna(market_spread):
            market_spread = float(market_spread)
            market_bits.append(f"hándicap {details or f'{market_spread:+.1f}'}")
            model_spread = result.get("model_home_spread")
            if model_spread is not None:
                edge = float(model_spread) - market_spread
                side = home_name if edge < 0 else away_name
                market_bits.append(
                    f"el modelo está {abs(edge):.1f} puntos más alto en {side}"
                )
        if market_total is not None and not pd.isna(market_total):
            total_bit = f"total {float(market_total):.1f}"
            if market_probability is not None:
                total_bit += f" (P(over) {market_probability:.0%})"
            market_bits.append(total_bit)
        if market_bits:
            parts.append("Mercado: " + " · ".join(market_bits) + ".")

    features = result.get("features") or {}
    context: list[str] = []
    if "pace_sum" in features:
        context.append(f"ritmo combinado {float(features['pace_sum']):.1f}")
    if "off_rtg_sum" in features:
        context.append(f"rating ofensivo {float(features['off_rtg_sum']):.1f}")
    if "def_rtg_sum" in features:
        context.append(f"rating defensivo {float(features['def_rtg_sum']):.1f}")
    if context:
        parts.append("Contexto: " + ", ".join(context) + ".")
    if result.get("home_elo") is not None:
        parts.append(
            f"Elo: {home_name} {float(result['home_elo']):.0f} vs "
            f"{away_name} {float(result['away_elo']):.0f}."
        )
    if result.get("home_rest") is not None:
        rest = (
            f"Descanso: {home_name} {float(result['home_rest']):.0f}d, "
            f"{away_name} {float(result['away_rest']):.0f}d."
        )
        if (result.get("features") or {}).get("b2b_sum", 0) >= 1:
            rest += " Hay al menos un equipo en back-to-back."
        parts.append(rest)

    availability_text = _availability_summary_text(result.get("availability"))
    if availability_text:
        parts.append(availability_text + ".")
    parts.append(
        "Riesgo: el total no incluye lesiones, alineaciones ni cambios de última "
        "hora; el ajuste de ganador/margen es histórico y no modela minutos. El "
        "total tiene un componente aleatorio alto."
    )
    return " ".join(parts)


def _market_probability_over(
    artifact: dict, predicted_total: float, market_total: float | None
) -> float | None:
    if market_total is None or pd.isna(market_total):
        return None
    residuals = np.asarray(artifact["residuals"], dtype=float)
    return float(np.mean(residuals > (float(market_total) - predicted_total)))


def _lean(probability: float | None) -> str:
    if probability is None:
        return "—"
    if probability >= LEAN_OVER:
        return "OVER"
    if probability <= LEAN_UNDER:
        return "UNDER"
    return "—"


def _team_payload(state: pd.DataFrame) -> list[dict[str, str]]:
    return [
        {
            "abbreviation": str(row.team_abbreviation),
            "name": str(row.team_name),
        }
        for row in state.sort_values("team_abbreviation").itertuples(index=False)
    ]


# ---------------------------------------------------------------------------
# Lesiones y disponibilidad (ESPN)
# ---------------------------------------------------------------------------


def _name_key(value: Any) -> str:
    """Normaliza nombres para cruzar ESPN con las estadísticas NBA."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _search_key(value: Any) -> str:
    return re.sub(r"\s+", " ", _name_key(value))


def _injury_number(value: Any, digits: int = 1) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        number = float(value)
        return round(number, digits) if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _injury_status_key(status: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(status or "").strip().casefold()).strip("-")


def _injury_status_label(status: Any) -> str:
    key = _injury_status_key(status)
    label = INJURY_STATUS_LABELS.get(key.replace("-", " "))
    return label or INJURY_STATUS_LABELS.get(key) or str(status or "Sin estado")


def _injury_status_class(status: Any) -> str:
    key = _injury_status_key(status)
    if key == "out":
        return "out"
    if key == "day-to-day":
        return "day"
    if key in {"doubtful", "questionable"}:
        return "doubtful"
    if key == "probable":
        return "probable"
    return "other"


def _injury_status_priority(status: Any) -> int:
    return {
        "out": 0,
        "doubtful": 1,
        "questionable": 2,
        "day": 3,
        "probable": 4,
    }.get(_injury_status_class(status), 5)


def _fetch_espn_injuries_raw() -> tuple[dict[str, Any] | None, bool, str | None]:
    """Descarga el parte global de ESPN con caché y tolerancia a fallos."""
    now = time.time()
    cached = INJURY_CACHE.get("raw")
    cached_at = float(INJURY_CACHE.get("at") or 0)
    if cached is not None and now - cached_at < INJURY_CACHE_SECONDS:
        return cached, False, None

    try:
        response = httpx.get(
            ESPN_INJURIES_URL,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; nba-ml/0.6)",
                "Accept": "application/json",
            },
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("injuries"), list):
            raise ValueError("ESPN no devolvió un parte de lesiones válido")
    except Exception as error:
        if cached is not None:
            return cached, True, str(error)
        return None, False, str(error)

    INJURY_CACHE["raw"] = data
    INJURY_CACHE["at"] = now
    return data, False, None


@lru_cache(maxsize=1)
def _injury_player_lookup() -> tuple[
    dict[tuple[str, str], dict[str, Any]], dict[str, list[dict[str, Any]]]
]:
    """Cruza los nombres de ESPN con las medias por partido de 2026-27.

    Se cachea porque la foto de estadísticas no cambia durante la vida del
    proceso (``_players_cached`` también lo está) y el cruce recorre todas las
    filas; recalcularlo en cada request es caro.
    """
    try:
        players = _players("2026-27", "pergame")
    except HTTPException:
        return {}, {}
    if players is None or players.empty:
        return {}, {}

    frame = players.copy()
    for column in ["gp", "min", "pts", "reb", "ast", "pra"]:
        if column not in frame.columns:
            frame[column] = np.nan
        frame[column] = pd.to_numeric(frame[column], errors="coerce")

    lookup: dict[tuple[str, str], dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for raw_team, group in frame.groupby("team", dropna=False):
        team = _nba_abbreviation(raw_team)
        group = group[pd.to_numeric(group["gp"], errors="coerce").fillna(0) > 0].copy()
        if group.empty:
            continue
        group = group.sort_values(
            ["pra", "pts", "player_name"], ascending=[False, False, True], na_position="last"
        )
        points_order = group.sort_values(
            ["pts", "pra", "player_name"], ascending=[False, False, True], na_position="last"
        ).reset_index(drop=True)
        points_rank = {
            int(row["player_id"]): index + 1
            for index, row in points_order.iterrows()
            if not pd.isna(row.get("player_id"))
        }
        team_players = len(group)
        team_top5_pra = float(
            pd.to_numeric(group["pra"], errors="coerce").head(5).sum()
        )
        for index, row in enumerate(group.to_dict("records"), start=1):
            player_id = row.get("player_id")
            player_name = str(row.get("player_name") or "").strip()
            if not player_name or pd.isna(player_id):
                continue
            games_played = pd.to_numeric(row.get("gp"), errors="coerce")
            item = {
                "player_id": int(player_id),
                "player_name": player_name,
                "team": team,
                "gp": 0 if pd.isna(games_played) else int(games_played),
                "min": _injury_number(row.get("min")),
                "pts": _injury_number(row.get("pts")),
                "reb": _injury_number(row.get("reb")),
                "ast": _injury_number(row.get("ast")),
                "pra": _injury_number(row.get("pra")),
                "pra_rank": index,
                "pts_rank": points_rank.get(int(player_id)),
                "team_players": team_players,
                "team_top5_pra": _injury_number(team_top5_pra),
            }
            lookup[(team, _name_key(player_name))] = item
            by_name.setdefault(_name_key(player_name), []).append(item)
    return lookup, by_name


def _injury_counts(injuries: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "injury_count": len(injuries),
        "out_count": 0,
        "day_to_day_count": 0,
        "questionable_count": 0,
        "doubtful_count": 0,
        "probable_count": 0,
    }
    for injury in injuries:
        status_class = injury.get("status_class")
        if status_class == "out":
            counts["out_count"] += 1
        elif status_class == "day":
            counts["day_to_day_count"] += 1
        elif status_class == "doubtful":
            if _injury_status_key(injury.get("status")) == "questionable":
                counts["questionable_count"] += 1
            else:
                counts["doubtful_count"] += 1
        elif status_class == "probable":
            counts["probable_count"] += 1
    return counts


def _injury_impact_summary(injuries: list[dict[str, Any]]) -> str:
    if not injuries:
        return "Sin bajas reportadas por ESPN."
    counts = _injury_counts(injuries)
    parts: list[str] = []
    if counts["out_count"]:
        parts.append(f"{counts['out_count']} baja{'s' if counts['out_count'] != 1 else ''}")
    if counts["day_to_day_count"]:
        parts.append(f"{counts['day_to_day_count']} día a día")
    if counts["questionable_count"]:
        parts.append(f"{counts['questionable_count']} en duda")
    if counts["doubtful_count"]:
        parts.append(
            f"{counts['doubtful_count']} duda{'s' if counts['doubtful_count'] != 1 else ''} alta"
        )
    principal = injuries[0]
    stats = principal.get("stats") or {}
    detail = principal.get("player_name") or "jugador sin nombre"
    if stats.get("pra") is not None:
        detail += f" ({stats['pra']:.1f} PRA)"
    parts.append(f"Principal: {detail}")
    return " · ".join(parts)


def _empty_availability(team: str | None = None) -> dict[str, Any]:
    return {
        "team": team,
        "missing_share": 0.0,
        "missing_pra": 0.0,
        "missing_pts": 0.0,
        "total_impact_points": 0.0,
        "top5_pra": None,
        "impact_points": 0.0,
        "players": [],
    }


def _team_availability(team: dict[str, Any] | None) -> dict[str, Any]:
    """Impacto estimado de las bajas confirmadas del top-5 de PRA."""
    if not team:
        return _empty_availability()
    top5 = team.get("top5_pra")
    try:
        top5_value = float(top5) if top5 is not None else 0.0
    except (TypeError, ValueError):
        top5_value = 0.0

    players: list[dict[str, Any]] = []
    missing_pra = 0.0
    missing_pts = 0.0
    for injury in team.get("injuries", []):
        if injury.get("status_class") != "out" or not injury.get("is_key_player"):
            continue
        pra = (injury.get("stats") or {}).get("pra")
        if pra is None:
            continue
        try:
            pra_value = float(pra)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pra_value) or pra_value <= 0:
            continue
        missing_pra += pra_value
        pts_value = (injury.get("stats") or {}).get("pts")
        try:
            pts_value = float(pts_value) if pts_value is not None else 0.0
        except (TypeError, ValueError):
            pts_value = 0.0
        if math.isfinite(pts_value) and pts_value > 0:
            missing_pts += pts_value
        else:
            pts_value = 0.0
        players.append(
            {
                "player_name": injury.get("player_name"),
                "player_id": injury.get("player_id"),
                "status": injury.get("status"),
                "status_label": injury.get("status_label"),
                "pra": round(pra_value, 1),
                "pts": round(pts_value, 1),
                "total_impact_points": round(-TOTAL_INJURY_SCORING_FACTOR * pts_value, 2),
                "impact_points": (
                    round(-AVAILABILITY_COEFFICIENT * pra_value / top5_value, 2)
                    if top5_value > 0
                    else 0.0
                ),
            }
        )

    share = min(1.0, missing_pra / top5_value) if top5_value > 0 else 0.0
    return {
        "team": team.get("team"),
        "missing_share": round(share, 4),
        "missing_pra": round(missing_pra, 1),
        "missing_pts": round(missing_pts, 1),
        "total_impact_points": round(-TOTAL_INJURY_SCORING_FACTOR * missing_pts, 2),
        "top5_pra": round(top5_value, 1) if top5_value > 0 else None,
        "impact_points": round(-AVAILABILITY_COEFFICIENT * share, 2),
        "players": players,
    }


def _availability_summary_text(availability: dict[str, Any] | None) -> str:
    if not availability or not availability.get("model_adjusted"):
        return ""
    parts: list[str] = []
    for key in ("home", "away"):
        side = availability.get(key) or {}
        share = float(side.get("missing_share") or 0)
        if share > 0:
            team = side.get("team") or key
            impact = abs(float(side.get("impact_points") or 0))
            names = ", ".join(
                str(player.get("player_name") or "")
                for player in side.get("players", [])[:2]
                if player.get("player_name")
            )
            detail = f"{team} -{impact:.1f} pts de margen"
            if names:
                detail += f" ({names})"
            parts.append(detail)
    if availability.get("total_adjusted"):
        total_shift = float(availability.get("total_shift") or 0)
        parts.append(f"total {total_shift:+.1f} pts; P(over) e intervalo recalculados")
    return "Ajuste por bajas: " + " · ".join(parts) if parts else ""


def _apply_availability_adjustment(
    result: dict[str, Any],
    home_team: dict[str, Any] | None,
    away_team: dict[str, Any] | None,
    artifact: dict[str, Any],
) -> dict[str, Any]:
    """Ajusta margen y total; recalcula probabilidades con residuos históricos."""
    home = _team_availability(home_team)
    away = _team_availability(away_team)
    base_margin = result.get("predicted_margin")
    base_probability = result.get("home_win_probability")
    base_spread = result.get("model_home_spread")
    base_home_score = result.get("projected_home_score")
    base_away_score = result.get("projected_away_score")
    base_cover = result.get("home_cover_probability")
    base_total = result.get("predicted_total")
    base_over_probability = result.get("probability_over")
    base_interval = result.get("interval_80")
    total_shift = float(home.get("total_impact_points") or 0) + float(
        away.get("total_impact_points") or 0
    )

    availability: dict[str, Any] = {
        "model_adjusted": False,
        "home": home,
        "away": away,
        "margin_shift": 0.0,
        "coefficient_points_per_share": AVAILABILITY_COEFFICIENT,
        "model": AVAILABILITY_MODEL,
        "base": {
            "predicted_margin": base_margin,
            "home_win_probability": base_probability,
            "model_home_spread": base_spread,
            "projected_home_score": base_home_score,
            "projected_away_score": base_away_score,
            "home_cover_probability": base_cover,
        },
        "total_adjusted": False,
        "base_predicted_total": base_total,
        "base_probability_over": base_over_probability,
        "total_shift": 0.0,
        "note": INJURY_MODEL_NOTE,
    }

    result["base_predicted_margin"] = base_margin
    result["base_home_win_probability"] = base_probability
    result["base_model_home_spread"] = base_spread
    result["base_projected_home_score"] = base_home_score
    result["base_projected_away_score"] = base_away_score
    result["base_home_cover_probability"] = base_cover
    result["base_predicted_total"] = base_total
    result["base_probability_over"] = base_over_probability
    result["base_interval_80"] = base_interval

    adjusted_total = float(base_total) + total_shift if base_total is not None and not pd.isna(base_total) else base_total
    if total_shift < -1e-9 and adjusted_total is not None:
        total_residuals = np.asarray(artifact.get("residuals", []), dtype=float)
        result["predicted_total"] = adjusted_total
        if base_interval is not None:
            result["interval_80"] = (
                float(base_interval[0]) + total_shift,
                float(base_interval[1]) + total_shift,
            )
        if result.get("line") is not None and total_residuals.size:
            result["probability_over"] = float(
                np.mean(total_residuals > (float(result["line"]) - adjusted_total))
            )
        availability["total_adjusted"] = True
        availability["total_shift"] = round(total_shift, 2)
        availability["adjusted_predicted_total"] = round(adjusted_total, 2)

    if base_margin is None or pd.isna(base_margin):
        if availability["total_adjusted"]:
            availability["model_adjusted"] = True
            availability["adjusted"] = {
                "predicted_total": result.get("predicted_total"),
                "probability_over": result.get("probability_over"),
                "interval_80": result.get("interval_80"),
            }
        result["availability"] = availability
        return result

    shift = AVAILABILITY_COEFFICIENT * (
        float(away.get("missing_share") or 0)
        - float(home.get("missing_share") or 0)
    )
    if abs(shift) < 1e-9:
        if availability["total_adjusted"]:
            availability["model_adjusted"] = True
            availability["adjusted"] = {
                "predicted_total": result.get("predicted_total"),
                "probability_over": result.get("probability_over"),
                "interval_80": result.get("interval_80"),
            }
            if base_margin is not None and not pd.isna(base_margin):
                total_now = result.get("predicted_total")
                result["projected_home_score"] = (float(total_now) + float(base_margin)) / 2
                result["projected_away_score"] = (float(total_now) - float(base_margin)) / 2
        result["availability"] = availability
        return result

    adjusted_margin = float(base_margin) + shift
    residuals = np.asarray(artifact.get("margin_residuals", []), dtype=float)
    adjusted_probability = None
    if residuals.size:
        adjusted_probability = float(np.mean(residuals > -adjusted_margin))
    elif base_probability is not None:
        adjusted_probability = float(base_probability)

    adjusted_home_score = None
    adjusted_away_score = None
    predicted_total = result.get("predicted_total")
    if predicted_total is not None and not pd.isna(predicted_total):
        adjusted_home_score = (float(predicted_total) + adjusted_margin) / 2.0
        adjusted_away_score = (float(predicted_total) - adjusted_margin) / 2.0

    adjusted_cover = None
    handicap = result.get("handicap")
    if handicap is not None and residuals.size:
        adjusted_cover = float(
            np.mean(residuals > ((-float(handicap)) - adjusted_margin))
        )

    result["predicted_margin"] = adjusted_margin
    result["home_win_probability"] = adjusted_probability
    result["model_home_spread"] = -adjusted_margin if base_spread is not None else None
    result["projected_home_score"] = adjusted_home_score
    result["projected_away_score"] = adjusted_away_score
    if adjusted_cover is not None:
        result["home_cover_probability"] = adjusted_cover
        result["away_cover_probability"] = 1.0 - adjusted_cover

    availability.update(
        {
            "model_adjusted": True,
            "total_adjusted": availability["total_adjusted"],
            "total_shift": round(total_shift, 2),
            "adjusted_predicted_total": result.get("predicted_total"),
            "adjusted_probability_over": result.get("probability_over"),
            "margin_shift": round(shift, 4),
            "adjusted": {
                "predicted_margin": adjusted_margin,
                "home_win_probability": adjusted_probability,
                "model_home_spread": result["model_home_spread"],
                "projected_home_score": adjusted_home_score,
                "projected_away_score": adjusted_away_score,
                "home_cover_probability": adjusted_cover,
                "predicted_total": result.get("predicted_total"),
                "probability_over": result.get("probability_over"),
                "interval_80": result.get("interval_80"),
            },
            "summary": _availability_summary_text(
                {"model_adjusted": True, "home": home, "away": away}
            ),
        }
    )
    result["availability"] = availability
    return result


def _predict_for_game(
    artifact: dict,
    state: pd.DataFrame,
    game: Any,
    line: float,
    handicap: float | None,
    injury_index: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Predice un partido y aplica el ajuste de lesiones si corresponde.

    Devuelve ``None`` cuando el modelo no puede predecir el partido (equipos
    desconocidos o fecha fuera de rango); así los endpoints solo incrementan
    el contador de omitidos en un único sitio.
    """
    try:
        result = predict_game(
            artifact,
            state,
            home=str(game.home),
            away=str(game.away),
            as_of=pd.Timestamp(game.game_date),
            line=line,
            handicap=handicap,
            warn_stale=False,
        )
    except ValueError:
        return None
    if injury_index is not None:
        _apply_availability_adjustment(
            result,
            injury_index.get(str(game.home)),
            injury_index.get(str(game.away)),
            artifact,
        )
    return result


@lru_cache(maxsize=512)
def _translate_espn_note_to_spanish(note: str) -> str:
    """Traduce notas de ESPN al español; conserva el original si falla el servicio."""
    original = str(note or "").strip()
    if not original:
        return original
    english_markers = (" is expected to ", " is questionable", " is out", " will miss ", " is doubtful", " is probable", " underwent ", " has been ruled ", " is listed as ")
    if not any(marker in f" {original.lower()} " for marker in english_markers):
        return original
    try:
        response = httpx.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "es", "dt": "t", "q": original},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=2.5,
        )
        response.raise_for_status()
        payload = response.json()
        translated = "".join(part[0] for part in payload[0] if part and part[0])
        return translated.strip() or original
    except Exception:
        return original


def _injury_report(
    state: pd.DataFrame,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Construye el parte por equipo y metadatos; nunca inventa lesiones."""
    raw, stale, _error = _fetch_espn_injuries_raw()
    lookup, by_name = _injury_player_lookup()

    teams: dict[str, dict[str, Any]] = {}
    team_names = {_name_key(row.team_name): str(row.team_abbreviation) for row in state.itertuples(index=False)}
    for row in state.itertuples(index=False):
        abbreviation = str(row.team_abbreviation)
        teams[abbreviation] = {
            "team": abbreviation,
            "team_name": str(row.team_name),
            "team_logo_url": _team_logo_url(getattr(row, "team_id", None)),
            "injuries": [],
        }

    espn_teams = raw.get("injuries", []) if raw else []
    for espn_team in espn_teams:
        if not isinstance(espn_team, dict):
            continue
        team_items = espn_team.get("injuries") or []
        if not isinstance(team_items, list):
            continue
        for item in team_items:
            if not isinstance(item, dict):
                continue
            athlete = item.get("athlete") or {}
            athlete_team = athlete.get("team") or {}
            abbreviation = _nba_abbreviation(athlete_team.get("abbreviation"))
            if not abbreviation:
                abbreviation = team_names.get(
                    _name_key(espn_team.get("displayName") or athlete_team.get("displayName")),
                    "",
                )
            if not abbreviation:
                continue
            name = str(athlete.get("displayName") or "").strip()
            if not name:
                continue
            if abbreviation not in teams:
                logos = athlete_team.get("logos") or []
                logo = next(
                    (
                        logo.get("href")
                        for logo in logos
                        if isinstance(logo, dict) and logo.get("href")
                    ),
                    None,
                )
                teams[abbreviation] = {
                    "team": abbreviation,
                    "team_name": str(
                        athlete_team.get("displayName")
                        or espn_team.get("displayName")
                        or abbreviation
                    ),
                    "team_logo_url": logo,
                    "injuries": [],
                }

            match = lookup.get((abbreviation, _name_key(name)))
            if match is None:
                candidates = [
                    candidate
                    for candidate in by_name.get(_name_key(name), [])
                    if candidate.get("team") == abbreviation
                ]
                if len(candidates) == 1:
                    match = candidates[0]
            stats = (
                {
                    key: match.get(key)
                    for key in [
                        "gp",
                        "min",
                        "pts",
                        "reb",
                        "ast",
                        "pra",
                        "pra_rank",
                        "pts_rank",
                        "team_players",
                        "team_top5_pra",
                    ]
                }
                if match
                else {
                    "gp": None,
                    "min": None,
                    "pts": None,
                    "reb": None,
                    "ast": None,
                    "pra": None,
                    "pra_rank": None,
                    "pts_rank": None,
                    "team_players": None,
                    "team_top5_pra": None,
                }
            )
            if match and teams[abbreviation].get("top5_pra") is None:
                teams[abbreviation]["top5_pra"] = match.get("team_top5_pra")
            gp = stats.get("gp")
            pra_rank = stats.get("pra_rank")
            is_key_player = bool(gp and gp >= 1 and pra_rank is not None and pra_rank <= 5)
            if not match:
                role_note = "Sin estadísticas 2026-27"
            elif not gp:
                role_note = "Sin minutos registrados"
            elif gp < 1:
                role_note = f"Muestra corta ({gp} PJ)"
            elif is_key_player:
                role_note = f"Top {pra_rank} del equipo en PRA"
            else:
                role_note = "Rotación"

            status = str(item.get("status") or "Sin estado").strip()
            updated = item.get("date")
            date_value = None
            try:
                parsed = pd.to_datetime(updated, utc=True, errors="coerce")
                if pd.notna(parsed):
                    date_value = parsed.tz_convert(NBA_ET).strftime("%Y-%m-%d")
            except Exception:
                date_value = None
            position = athlete.get("position") or {}
            headshot = athlete.get("headshot") or {}
            injury = {
                "player_name": name,
                "player_id": match.get("player_id") if match else None,
                "position": str(position.get("abbreviation") or position.get("displayName") or ""),
                "status": status,
                "status_label": _injury_status_label(status),
                "status_class": _injury_status_class(status),
                "date": date_value,
                "updated_at": updated if isinstance(updated, str) else None,
                "short_comment": str(
                    item.get("shortComment") or item.get("longComment") or ""
                ).strip(),
                "headshot_url": headshot.get("href") if isinstance(headshot, dict) else None,
                "stats": stats,
                "is_key_player": is_key_player,
                "role_note": role_note,
            }
            teams[abbreviation]["injuries"].append(injury)

    # Traducir las notas en paralelo para no ralentizar el reporte completo.
    all_injuries = [injury for team in teams.values() for injury in team["injuries"]]
    with ThreadPoolExecutor(max_workers=8) as executor:
        translated_notes = list(executor.map(
            _translate_espn_note_to_spanish,
            [str(injury.get("short_comment") or "") for injury in all_injuries],
        ))
    for injury, translated in zip(all_injuries, translated_notes):
        injury["short_comment_original"] = injury.get("short_comment") or ""
        injury["short_comment"] = translated

    report_teams: list[dict[str, Any]] = []
    for team in teams.values():
        injuries = team["injuries"]
        injuries.sort(
            key=lambda injury: (
                _injury_status_priority(injury.get("status")),
                -(injury.get("stats", {}).get("pra") or -1),
                injury.get("player_name") or "",
            )
        )
        team.update(_injury_counts(injuries))
        team["key_absentees"] = [
            {
                "player_name": injury["player_name"],
                "status": injury["status"],
                "status_label": injury["status_label"],
                "pra": injury.get("stats", {}).get("pra"),
                "is_key_player": injury.get("is_key_player"),
            }
            for injury in injuries
            if injury.get("status_class") == "out"
        ][:3]
        team["impact_summary"] = _injury_impact_summary(injuries)
        team["availability"] = _team_availability(team)
        team["model_adjusted"] = bool(
            team["availability"]["missing_share"] > 0
        )
        report_teams.append(team)
    report_teams.sort(key=lambda item: (-item["injury_count"], item["team_name"]))

    source_updated_at = None
    season = None
    if raw:
        season = (raw.get("season") or {}).get("displayName")
        try:
            timestamp = pd.to_datetime(raw.get("timestamp"), utc=True, errors="coerce")
            if pd.notna(timestamp):
                source_updated_at = timestamp.tz_convert(NBA_ET).strftime("%Y-%m-%d %H:%M ET")
        except Exception:
            source_updated_at = None

    warning = None
    if raw is None:
        warning = (
            "No se pudo consultar el parte de lesiones de ESPN. "
            "La app sigue funcionando, pero no hay datos de disponibilidad."
        )
    elif stale:
        warning = (
            "No se pudo actualizar el parte de lesiones de ESPN; se muestra la "
            f"última copia disponible ({source_updated_at or 'sin fecha'})."
        )
    meta = {
        "generated_at": pd.Timestamp.now(tz=NBA_ET).strftime("%Y-%m-%d %H:%M ET"),
        "source": "ESPN",
        "source_url": ESPN_INJURIES_PAGE,
        "season": season,
        "source_updated_at": source_updated_at,
        "stale": stale,
        "warning": warning,
        "model_adjusted": any(
            team.get("model_adjusted") for team in report_teams
        ),
        "model_note": INJURY_MODEL_NOTE,
        "impact_note": INJURY_IMPACT_NOTE,
        "adjustment": AVAILABILITY_MODEL,
        "limitations": INJURY_LIMITATIONS,
    }
    return report_teams, meta


def _injuries_response(
    team: str | None = None,
    status: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    state = _state()
    teams, meta = _injury_report(state)
    selected = {
        item.strip().upper()
        for item in (team or "").split(",")
        if item.strip()
    }
    status_key = _injury_status_key(status)
    query = _search_key(q)

    filtered_teams: list[dict[str, Any]] = []
    for team_row in teams:
        if selected and team_row["team"].upper() not in selected:
            continue
        injuries = list(team_row["injuries"])
        if status_key:
            injuries = [
                injury
                for injury in injuries
                if status_key
                in {
                    _injury_status_key(injury.get("status")),
                    _injury_status_key(injury.get("status_label")),
                }
            ]
        if query:
            injuries = [
                injury
                for injury in injuries
                if query
                in _search_key(
                    " ".join(
                        [
                            str(team_row.get("team") or ""),
                            str(team_row.get("team_name") or ""),
                            str(injury.get("player_name") or ""),
                            str(injury.get("status") or ""),
                            str(injury.get("status_label") or ""),
                            str(injury.get("short_comment") or ""),
                        ]
                    )
                )
            ]

        team_matches_query = bool(
            query and query in _search_key(f"{team_row.get('team', '')} {team_row.get('team_name', '')}")
        )
        if (status_key or query) and not injuries and not team_matches_query:
            continue
        summary = dict(team_row)
        summary.update(_injury_counts(injuries))
        summary["injuries"] = injuries
        summary["key_absentees"] = [
            {
                "player_name": injury["player_name"],
                "status": injury["status"],
                "status_label": injury["status_label"],
                "pra": injury.get("stats", {}).get("pra"),
                "is_key_player": injury.get("is_key_player"),
            }
            for injury in injuries
            if injury.get("status_class") == "out"
        ][:3]
        summary["impact_summary"] = _injury_impact_summary(injuries)
        summary["availability"] = _team_availability(summary)
        summary["model_adjusted"] = bool(
            summary["availability"]["missing_share"] > 0
        )
        filtered_teams.append(summary)

    flat = [injury for item in filtered_teams for injury in item["injuries"]]
    status_counts: dict[str, int] = {}
    for injury in flat:
        raw_status = injury.get("status") or "Sin estado"
        status_counts[raw_status] = status_counts.get(raw_status, 0) + 1
    return {
        **meta,
        "model_adjusted": any(
            item.get("model_adjusted") for item in filtered_teams
        ),
        "count": len(flat),
        "team_count": sum(1 for item in filtered_teams if item["injury_count"]),
        "status_counts": status_counts,
        "teams": filtered_teams,
    }


def _injury_team_summary(team: dict[str, Any] | None) -> dict[str, Any]:
    if not team:
        return {
            "team": None,
            "team_name": None,
            "count": 0,
            "out_count": 0,
            "day_to_day_count": 0,
            "players": [],
            "impact_summary": "Sin datos de ESPN para este equipo.",
        }
    return {
        "team": team.get("team"),
        "team_name": team.get("team_name"),
        "count": team.get("injury_count", 0),
        "out_count": team.get("out_count", 0),
        "day_to_day_count": team.get("day_to_day_count", 0),
        "players": [
            {
                "player_name": injury.get("player_name"),
                "status": injury.get("status"),
                "status_label": injury.get("status_label"),
                "status_class": injury.get("status_class"),
                "is_key_player": injury.get("is_key_player"),
                "pra": injury.get("stats", {}).get("pra"),
            }
            for injury in team.get("injuries", [])
        ],
        "impact_summary": team.get("impact_summary"),
        "availability": team.get("availability"),
        "model_adjusted": team.get("model_adjusted", False),
    }


def _bb_injury_context(
    event: dict[str, Any],
    index: dict[str, dict[str, Any]],
    meta: dict[str, Any],
) -> dict[str, Any]:
    adjustment = event.get("availability") or {}
    return {
        "home": _injury_team_summary(index.get(str(event.get("home") or ""))),
        "away": _injury_team_summary(index.get(str(event.get("away") or ""))),
        "model_adjusted": bool(adjustment.get("model_adjusted")),
        "adjustment": adjustment,
        "source": "ESPN",
        "source_updated_at": meta.get("source_updated_at"),
        "source_url": meta.get("source_url"),
        "warning": meta.get("warning"),
        "note": INJURY_MODEL_NOTE,
    }



def _prediction_warning(result: dict[str, Any], as_of: pd.Timestamp) -> str | None:
    oldest = min(
        pd.Timestamp(result["home_last_game"]),
        pd.Timestamp(result["away_last_game"]),
    )
    gap = (as_of - oldest).days
    if gap > 14:
        return (
            f"El último partido de uno de los equipos fue hace {gap} días. "
            "El estado de los equipos está desactualizado; la predicción "
            "asume descanso maximo."
        )
    return None


# ---------------------------------------------------------------------------
# Bet Builder: mercados y probabilidades
# ---------------------------------------------------------------------------

BET_BUILDER_LIMITATIONS = [
    (
        "Las probabilidades se derivan de los residuos históricos del modelo "
        "Ridge existente. Son estimaciones del modelo, no probabilidades "
        "calibradas como cuotas de una casa de apuestas."
    ),
    (
        "La probabilidad conjunta solo se calcula cuando todas las selecciones "
        "pertenecen a partidos distintos. En ese caso se aplica el supuesto "
        "explícito de independencia; no se modela la correlación entre lesiones "
        "de un mismo partido, noticias, alineaciones o contexto."
    ),
    (
        "Las selecciones del mismo partido se muestran con su probabilidad "
        "individual, pero la probabilidad conjunta queda no disponible porque "
        "no existe un modelo de dependencia validado."
    ),
    (
        "Las líneas personalizadas las introduce el usuario. No son líneas de "
        "mercado y se identifican como tales en el ticket y en el análisis. "
        "Con líneas enteras, el empate (push) no se modela; se recomienda usar "
        "líneas terminadas en .5."
    ),
    (
        "Los mercados de jugador están deshabilitados: el modelo de props tiene "
        "proyecciones y confianza, pero no líneas de mercado ni una "
        "distribución calibrada por línea."
    ),
    (
        "El resumen de lesiones de ESPN se usa para ajustar el ganador y el "
        "hándicap con un coeficiente histórico de disponibilidad. El total del "
        "partido y los props no se ajustan; el ajuste no modela minutos ni la "
        "sustitución del jugador."
    ),
]

BET_BUILDER_PLAYER_MARKETS = {
    "available": False,
    "label": "Mercados de jugador",
    "stats": ["Puntos", "Rebotes", "Asistencias", "PRA", "Triples"],
    "reason": (
        "El modelo de props entrega proyecciones por jugador, pero el proyecto "
        "no dispone de líneas de mercado de props ni de probabilidades "
        "calibradas para una línea concreta. Para no inventar líneas ni "
        "probabilidades, estos mercados no se pueden añadir al ticket."
    ),
    "next_step": (
        "Integrar una fuente de líneas de props y calibrar la probabilidad de "
        "cada mercado contra su línea."
    ),
}


def _bb_market_number(
    market: dict[str, Any] | pd.Series | None, key: str
) -> float | None:
    if market is None:
        return None
    try:
        value = market.get(key)
    except AttributeError:
        return None
    if value is None or pd.isna(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bb_source(provider: Any) -> str:
    if provider is None or pd.isna(provider):
        return "ESPN"
    return f"ESPN / {provider}"


def _bb_option(
    label: str,
    side: str,
    probability: float | None = None,
    american_odds: Any = None,
) -> dict[str, Any]:
    decimal = None
    if american_odds is not None and not pd.isna(american_odds):
        try:
            decimal = american_to_decimal(float(american_odds))
        except ValueError:
            decimal = None
    return {
        "side": side,
        "label": label,
        "probability": _rounded(probability, 6),
        "american_odds": None if american_odds is None else american_odds,
        "decimal_odds": _rounded(decimal, 6),
    }


def _bb_total_market(
    artifact: dict,
    result: dict[str, Any],
    market: dict[str, Any] | pd.Series | None,
    provider: Any,
) -> dict[str, Any]:
    projected = float(result["predicted_total"])
    market_line = _bb_market_number(market, "market_total")
    if market_line is not None:
        over = total_side_probability(artifact, projected, market_line, "OVER")
        under = total_side_probability(artifact, projected, market_line, "UNDER")
        over_odds = _bb_market_number(market, "over_odds")
        under_odds = _bb_market_number(market, "under_odds")
        options = [
            _bb_option("Over", "OVER", over, over_odds),
            _bb_option("Under", "UNDER", under, under_odds),
        ]
        available = over is not None and under is not None
        return {
            "id": "total",
            "type": "game_total",
            "label": "Total del partido",
            "line": _rounded(market_line, 2),
            "line_source": "market",
            "requires_line": False,
            "available": available,
            "projected": _rounded(projected, 1),
            "method": "empirical_residuals",
            "provider": None if provider is None else str(provider),
            "source": _bb_source(provider),
            "note": (
                f"Línea de mercado {market_line:.1f}. Las cuotas son "
                "informativas y pueden cambiar."
            ),
            "reason": None if available else "No hay residuos suficientes para calcular la probabilidad.",
            "options": options,
        }

    return {
        "id": "total",
        "type": "game_total",
        "label": "Total del partido",
        "line": None,
        "line_source": "custom",
        "requires_line": True,
        "available": True,
        "projected": _rounded(projected, 1),
        "method": "empirical_residuals",
        "provider": None,
        "source": "Modelo Ridge + línea personalizada",
        "note": (
            "No hay línea de mercado para este partido. Introduce una línea "
            "personalizada; la probabilidad se calcula con los residuos del "
            "modelo y no se presenta como cuota de mercado."
        ),
        "reason": None,
        "options": [
            _bb_option("Over", "OVER"),
            _bb_option("Under", "UNDER"),
        ],
    }


def _bb_winner_market(result: dict[str, Any], home_name: str, away_name: str) -> dict[str, Any]:
    home_probability = result.get("home_win_probability")
    if home_probability is None or pd.isna(home_probability):
        home_probability = None
    home = winner_side_probability(home_probability, "HOME")
    away = winner_side_probability(home_probability, "AWAY")
    available = home is not None and away is not None
    return {
        "id": "winner",
        "type": "winner",
        "label": "Ganador del partido",
        "line": None,
        "line_source": "model",
        "requires_line": False,
        "available": available,
        "projected": None,
        "method": "margin_residuals",
        "provider": None,
        "source": "Modelo Ridge / residuos de margen",
        "note": "Probabilidad estimada por el modelo; sin cuota de mercado.",
        "reason": None if available else "El modelo no dispone de probabilidad de ganador.",
        "options": [
            _bb_option(home_name, "HOME", home),
            _bb_option(away_name, "AWAY", away),
        ],
    }


def _bb_handicap_market(
    result: dict[str, Any],
    market: dict[str, Any] | pd.Series | None,
    handicap_info: dict[str, Any],
    home_name: str,
    away_name: str,
    provider: Any,
) -> dict[str, Any]:
    spread = _bb_market_number(market, "market_spread")
    home_cover = result.get("home_cover_probability")
    if home_cover is None or pd.isna(home_cover):
        home_cover = None
    home = handicap_side_probability(home_cover, "HOME")
    away = handicap_side_probability(home_cover, "AWAY")
    available = spread is not None and home is not None and away is not None
    label = handicap_info.get("market_handicap")
    if not label and spread is not None:
        if spread < 0:
            label = f"{home_name} -{abs(spread):.1f}"
        elif spread > 0:
            label = f"{away_name} -{abs(spread):.1f}"
        else:
            label = "Pick'em"
    return {
        "id": "handicap",
        "type": "handicap",
        "label": "Hándicap",
        "line": _rounded(spread, 2) if spread is not None else None,
        "line_source": "market",
        "requires_line": False,
        "available": available,
        "projected": _rounded(result.get("model_home_spread"), 1),
        "method": "margin_residuals",
        "provider": None if provider is None else str(provider),
        "source": _bb_source(provider) if spread is not None else "Modelo Ridge",
        "note": (
            f"Hándicap de mercado: {label}. No se incluye cuota de hándicap."
            if label
            else "Sin línea de hándicap de mercado."
        ),
        "reason": (
            None
            if available
            else "Sin línea de hándicap de mercado; el modelo no inventa una línea."
        ),
        "options": [
            _bb_option(f"{home_name} cubre", "HOME", home),
            _bb_option(f"{away_name} cubre", "AWAY", away),
        ],
    }


def _bb_team_total_market(
    market_id: str,
    label: str,
    venue: str,
    team_name: str,
    projected: Any,
) -> dict[str, Any]:
    projection = None
    if projected is not None and not pd.isna(projected):
        projection = float(projected)
    return {
        "id": market_id,
        "type": "team_total",
        "label": label,
        "line": None,
        "line_source": "custom",
        "requires_line": True,
        "available": projection is not None,
        "projected": _rounded(projection, 1),
        "method": "paired_residuals",
        "provider": None,
        "source": "Modelo Ridge / residuos emparejados + línea personalizada",
        "note": (
            f"Introduce una línea para {team_name}. No es una línea de mercado; "
            "la probabilidad se calcula con los residuos históricos del modelo."
        ),
        "reason": (
            None
            if projection is not None
            else "El modelo no dispone de proyección para este equipo."
        ),
        "venue": venue,
        "team": team_name,
        "options": [
            _bb_option("Over", "OVER"),
            _bb_option("Under", "UNDER"),
        ],
    }


def _bb_event_payload(
    game: Any,
    result: dict[str, Any],
    market: dict[str, Any] | pd.Series | None,
    names: dict[str, str],
    state_date: pd.Timestamp | None,
    odds_as_of: str | None,
    artifact: dict,
) -> dict[str, Any]:
    home_name = names.get(str(game.home), str(game.home))
    away_name = names.get(str(game.away), str(game.away))
    provider = market.get("market_provider") if market is not None else None
    handicap_info = _handicap_fields(result, home_name, away_name, market)
    markets = [
        _bb_total_market(artifact, result, market, provider),
        _bb_winner_market(result, home_name, away_name),
        _bb_handicap_market(
            result, market, handicap_info, home_name, away_name, provider
        ),
        _bb_team_total_market(
            "team_total_home",
            f"Total local · {home_name}",
            "home",
            home_name,
            result.get("projected_home_score"),
        ),
        _bb_team_total_market(
            "team_total_away",
            f"Total visitante · {away_name}",
            "away",
            away_name,
            result.get("projected_away_score"),
        ),
    ]
    low, high = result["interval_80"]
    event_date = pd.Timestamp(game.game_date)
    has_market_odds = any(
        option.get("decimal_odds") is not None
        for item in markets
        for option in item.get("options", [])
    )
    return {
        "event_id": str(game.game_id),
        "event_label": f"{away_name} @ {home_name}",
        "date": event_date.strftime("%Y-%m-%d"),
        "time_et": None if pd.isna(game.game_time_et) else str(game.game_time_et),
        "status": "Programado",
        "away": str(game.away),
        "home": str(game.home),
        "away_name": away_name,
        "home_name": home_name,
        "arena": getattr(game, "arena", None),
        "predicted_total": _rounded(result["predicted_total"], 1),
        "interval_low": _rounded(low, 1),
        "interval_high": _rounded(high, 1),
        "projected_home_score": _rounded(result.get("projected_home_score"), 1),
        "projected_away_score": _rounded(result.get("projected_away_score"), 1),
        "predicted_margin": _rounded(result.get("predicted_margin"), 1),
        "home_win_probability": _rounded(result.get("home_win_probability"), 6),
        "base_predicted_margin": _rounded(result.get("base_predicted_margin"), 1),
        "base_home_win_probability": _rounded(
            result.get("base_home_win_probability"), 6
        ),
        "base_projected_home_score": _rounded(
            result.get("base_projected_home_score"), 1
        ),
        "base_projected_away_score": _rounded(
            result.get("base_projected_away_score"), 1
        ),
        "availability": result.get("availability"),
        "home_rest": result.get("home_rest"),
        "away_rest": result.get("away_rest"),
        "data_state_date": None if state_date is None else state_date.strftime("%Y-%m-%d"),
        "odds_as_of": odds_as_of if has_market_odds else None,
        "data_warning": _prediction_warning(result, event_date),
        "market_source": _bb_source(provider),
        "selectable_markets": sum(
            1
            for item in markets
            if item.get("available") and not item.get("requires_line")
        ),
        "custom_markets": sum(
            1
            for item in markets
            if item.get("available") and item.get("requires_line")
        ),
        "markets": markets,
    }


def _bb_state_date(state: pd.DataFrame) -> pd.Timestamp | None:
    dates = pd.to_datetime(state["last_game_date"], errors="coerce").dropna()
    if dates.empty:
        return None
    return dates.max().normalize()


def _bb_events(
    start: pd.Timestamp,
    days: int,
    schedule: pd.DataFrame,
    artifact: dict,
    state: pd.DataFrame,
    injury_index: dict[str, dict[str, Any]] | None = None,
    injury_meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int, pd.Timestamp | None, str | None]:
    end = start + pd.Timedelta(days=days - 1)
    dates = pd.to_datetime(schedule["game_date"]).dt.normalize()
    mask = dates.between(start, end) & schedule["status"].eq(1)
    games = schedule.loc[mask].sort_values(["game_date", "game_time_et", "game_id"])
    market_frame = pd.DataFrame()
    if not games.empty:
        market_frame = _odds_for_dates(list(games["game_date"]), schedule)
        if not market_frame.empty:
            market_frame = market_frame.set_index("game_id")
    names = _team_names(state)
    state_date = _bb_state_date(state)
    odds_as_of = pd.Timestamp.now(tz=NBA_ET).strftime("%Y-%m-%d %H:%M ET")
    events: list[dict[str, Any]] = []
    skipped = 0
    player_state = None
    player_artifact = None
    player_state_date = None
    player_warning = None
    try:
        player_state = _player_state()
        player_artifact = _player_props()
        player_state_date = pd.to_datetime(player_state["last_game_date"], errors="coerce").max()
        if pd.notna(player_state_date):
            player_state_date = player_state_date.normalize()
            if (start - player_state_date).days > 7:
                player_warning = f"Datos de jugadores desactualizados: {player_state_date.date()}."
    except Exception as error:
        player_warning = f"Proyecciones de jugadores no disponibles: {str(error)[:180]}"
    for game in games.itertuples(index=False):
        market = None
        if not market_frame.empty and game.game_id in market_frame.index:
            market = market_frame.loc[game.game_id]
        market_total = _bb_market_number(market, "market_total")
        spread = _bb_market_number(market, "market_spread")
        reference_line = market_total if market_total is not None else 225.5
        result = _predict_for_game(
            artifact,
            state,
            game,
            reference_line,
            spread,
            injury_index=injury_index,
        )
        if result is None:
            skipped += 1
            continue
        event_payload = _bb_event_payload(
            game, result, market, names, state_date, odds_as_of, artifact
        )
        home_probability = result.get("home_win_probability")
        if home_probability is not None:
            home_probability = float(home_probability)
            favorite_home = home_probability >= 0.5
            favorite_team = str(game.home if favorite_home else game.away)
            event_payload["favorite"] = {
                "team": favorite_team,
                "team_name": names.get(favorite_team, favorite_team),
                "win_probability": _rounded(home_probability if favorite_home else 1.0 - home_probability, 4),
                "side": "HOME" if favorite_home else "AWAY",
                "note": "Probabilidad estimada por el modelo de margen; no es garantía."
            }
        else:
            event_payload["favorite"] = None

        recommendations = []
        excluded_injured = []
        injury_feed_verified = bool(
            injury_index is not None
            and injury_meta is not None
            and not injury_meta.get("stale")
            and not injury_meta.get("warning")
        )
        # Sin un parte vigente y verificable, no publicar recomendaciones de jugadores.
        if player_state is not None and player_artifact is not None and injury_feed_verified:
            try:
                candidates = predict_player_props(
                    player_artifact, player_state, state,
                    home=str(game.home), away=str(game.away),
                    game_date=pd.Timestamp(game.game_date), limit=30,
                )
                unavailable = {}
                for team_code in [str(game.home).upper(), str(game.away).upper()]:
                    team_report = injury_index.get(team_code) or {}
                    for injured in team_report.get("injuries", []):
                        if injured.get("status_class") in {"out", "doubtful", "day"}:
                            key = _name_key(injured.get("player_name"))
                            if key:
                                unavailable[(team_code, key)] = {
                                    "player_name": injured.get("player_name"),
                                    "status": injured.get("status_label") or injured.get("status"),
                                    "team": team_code,
                                }
                available_candidates = []
                for player in candidates:
                    key = (str(player.get("team") or "").upper(), _name_key(player.get("player_name")))
                    unavailable_player = unavailable.get(key)
                    if unavailable_player:
                        excluded_injured.append(unavailable_player)
                    else:
                        available_candidates.append(player)
                available_candidates.sort(
                    key=lambda player: (
                        float(player.get("confidence") or 0.0),
                        float(player.get("projected_pra") or 0.0),
                    ),
                    reverse=True,
                )
                for player in available_candidates[:3]:
                    recommendations.append({
                        "player_id": player.get("player_id"),
                        "player_name": player.get("player_name"),
                        "team": player.get("team"),
                        "projected_min": player.get("projected_min"),
                        "projected_pts": player.get("projected_pts"),
                        "projected_reb": player.get("projected_reb"),
                        "projected_ast": player.get("projected_ast"),
                        "projected_pra": player.get("projected_pra"),
                        "confidence": player.get("confidence"),
                        "grade": player.get("grade"),
                        "confidence_note": "Grado de confianza de la proyección PRA, no probabilidad de superar una línea."
                    })
            except Exception:
                recommendations = []
        event_payload["player_recommendations"] = recommendations
        event_payload["excluded_injured_players"] = excluded_injured
        event_payload["injury_verification"] = {
            "verified": injury_feed_verified,
            "source": "ESPN",
            "updated_at": (injury_meta or {}).get("source_updated_at"),
            "note": "Se excluyen Out, Doubtful y Day-to-day. Si ESPN no entrega un parte vigente, se ocultan las recomendaciones individuales."
        }
        event_payload["player_props_state_date"] = (
            None if player_state_date is None or pd.isna(player_state_date)
            else player_state_date.strftime("%Y-%m-%d")
        )
        event_payload["player_props_warning"] = player_warning
        events.append(event_payload)
    return events, skipped, state_date, odds_as_of


def _bb_line_limits(market_id: str) -> tuple[float, float]:
    if market_id == "total":
        return 100.0, 350.0
    if market_id in {"team_total_home", "team_total_away"}:
        return 40.0, 220.0
    return -80.0, 80.0


def _bb_valid_line(
    line: float | None, market_id: str
) -> tuple[float | None, str | None]:
    if line is None:
        return None, "Falta la línea del mercado o una línea personalizada."
    try:
        value = float(line)
    except (TypeError, ValueError):
        return None, "La línea no es numérica."
    if not math.isfinite(value):
        return None, "La línea no es finita."
    low, high = _bb_line_limits(market_id)
    if value < low or value > high:
        return None, f"La línea debe estar entre {low:g} y {high:g}."
    return value, None


def _bb_selection_payload(
    event: dict[str, Any],
    selection: BetBuilderSelectionIn,
    artifact: dict,
    schedule_row: pd.Series | None,
) -> dict[str, Any]:
    market_id = str(selection.market).strip().lower()
    side = str(selection.side).strip().upper()
    selection_line = selection.line
    event_id = str(selection.event_id)
    base = {
        "event_id": event_id,
        "event_date": event.get("date"),
        "event_label": event.get("event_label"),
        "market": market_id,
        "market_label": None,
        "side": side,
        "side_label": None,
        "line": None,
        "line_source": None,
        "probability": None,
        "probability_source": None,
        "decimal_odds": None,
        "american_odds": None,
        "data_source": None,
        "data_as_of": event.get("data_state_date"),
        "odds_as_of": None,
        "status": "ok",
        "stale_reason": None,
        "warning": None,
        "is_custom_line": False,
        "selection_id": None,
        "availability": event.get("availability"),
    }

    if schedule_row is None:
        base["status"] = "stale"
        base["stale_reason"] = "El partido ya no existe en el calendario."
        return base
    if int(schedule_row.get("status", 0)) != 1:
        base["status"] = "stale"
        base["stale_reason"] = "El partido ya no está próximo o está finalizado."
        return base

    market = next(
        (item for item in event.get("markets", []) if item.get("id") == market_id),
        None,
    )
    if market is None:
        base["status"] = "invalid"
        base["stale_reason"] = "Mercado desconocido."
        return base
    if not market.get("available"):
        base["status"] = "invalid"
        base["market_label"] = market.get("label")
        base["stale_reason"] = market.get("reason") or "Mercado no disponible."
        return base
    base["market_label"] = market.get("label")
    base["data_source"] = market.get("source")
    market_line = market.get("line")
    line = selection_line
    line_error = None

    if market_id == "total":
        if market_line is not None:
            if line is None:
                line = float(market_line)
            else:
                line, line_error = _bb_valid_line(line, market_id)
                if line is None:
                    base["status"] = "invalid"
                    base["stale_reason"] = line_error
                    return base
                if abs(line - float(market_line)) > 1e-9:
                    base["status"] = "stale"
                    base["stale_reason"] = (
                        f"La línea de mercado cambió de {line:.1f} a "
                        f"{float(market_line):.1f}. Elimina y vuelve a añadir la selección."
                    )
                    base["line"] = _rounded(line, 2)
                    base["line_source"] = "market"
                    return base
            base["line_source"] = "market"
            option = next(
                (item for item in market.get("options", []) if item.get("side") == side),
                None,
            )
            if option is None:
                base["status"] = "invalid"
                base["stale_reason"] = "El lado debe ser OVER o UNDER."
                return base
            base["probability"] = option.get("probability")
            base["probability_source"] = "empirical_residuals"
            base["decimal_odds"] = option.get("decimal_odds")
            base["american_odds"] = option.get("american_odds")
            base["odds_as_of"] = event.get("odds_as_of")
            base["side_label"] = option.get("label")
        else:
            if side not in {"OVER", "UNDER"}:
                base["status"] = "invalid"
                base["stale_reason"] = "El lado debe ser OVER o UNDER."
                return base
            line, line_error = _bb_valid_line(line, market_id)
            if line is None:
                base["status"] = "invalid"
                base["stale_reason"] = line_error
                return base
            base["is_custom_line"] = True
            base["line_source"] = "custom"
            tail = _rounded(line, 2)
            probability = total_side_probability(
                artifact, float(event["predicted_total"]), float(line), side
            )
            base["probability"] = _rounded(probability, 6)
            base["probability_source"] = "empirical_residuals"
            base["data_source"] = "Modelo Ridge + línea personalizada"
            base["side_label"] = "Over" if side == "OVER" else "Under"
            base["note"] = f"Línea personalizada {tail:.1f}; no es una línea de mercado."
    elif market_id in {"team_total_home", "team_total_away"}:
        if side not in {"OVER", "UNDER"}:
            base["status"] = "invalid"
            base["stale_reason"] = "El lado debe ser OVER o UNDER."
            return base
        line, line_error = _bb_valid_line(line, market_id)
        if line is None:
            base["status"] = "invalid"
            base["stale_reason"] = line_error
            return base
        base["is_custom_line"] = True
        base["line_source"] = "custom"
        venue = "home" if market_id == "team_total_home" else "away"
        probability = team_total_side_probability(
            artifact,
            float(event["projected_home_score"]),
            float(event["projected_away_score"]),
            float(line),
            side,
            venue,
        )
        base["probability"] = _rounded(probability, 6)
        base["probability_source"] = "paired_residuals"
        base["data_source"] = "Modelo Ridge / residuos emparejados + línea personalizada"
        base["side_label"] = "Over" if side == "OVER" else "Under"
        base["note"] = f"Línea personalizada {line:.1f}; no es una línea de mercado."
    elif market_id == "winner":
        option = next(
            (item for item in market.get("options", []) if item.get("side") == side),
            None,
        )
        if option is None:
            base["status"] = "invalid"
            base["stale_reason"] = "El lado debe ser HOME o AWAY."
            return base
        if line is not None:
            base["status"] = "invalid"
            base["stale_reason"] = "El mercado de ganador no usa línea."
            return base
        base["side_label"] = option.get("label")
        base["probability"] = option.get("probability")
        base["probability_source"] = "margin_residuals"
        base["line_source"] = "model"
    elif market_id == "handicap":
        if market_line is None:
            base["status"] = "invalid"
            base["stale_reason"] = "No hay línea de hándicap de mercado."
            return base
        if line is None:
            line = float(market_line)
        else:
            line, line_error = _bb_valid_line(line, market_id)
            if line is None:
                base["status"] = "invalid"
                base["stale_reason"] = line_error
                return base
            if abs(line - float(market_line)) > 1e-9:
                base["status"] = "stale"
                base["stale_reason"] = (
                    f"El hándicap cambió de {line:.1f} a {float(market_line):.1f}. "
                    "Elimina y vuelve a añadir la selección."
                )
                base["line"] = _rounded(line, 2)
                base["line_source"] = "market"
                return base
        option = next(
            (item for item in market.get("options", []) if item.get("side") == side),
            None,
        )
        if option is None:
            base["status"] = "invalid"
            base["stale_reason"] = "El lado debe ser HOME o AWAY."
            return base
        base["line"] = _rounded(line, 2)
        base["line_source"] = "market"
        base["side_label"] = option.get("label")
        base["probability"] = option.get("probability")
        base["probability_source"] = "margin_residuals"
        base["data_source"] = market.get("source")
    else:
        base["status"] = "invalid"
        base["stale_reason"] = "Mercado no soportado."
        return base

    if base["line"] is None and line is not None:
        base["line"] = _rounded(line, 2)
    line_key = "" if base["line"] is None else f"{float(base['line']):.2f}"
    base["selection_id"] = f"{event_id}:{market_id}:{side}:{line_key}"
    if base["probability"] is None:
        base["status"] = "invalid"
        base["stale_reason"] = "No se pudo calcular una probabilidad válida para esta línea."
        return base
    try:
        base["probability"] = validate_probability(base["probability"])
    except ValueError as error:
        base["status"] = "invalid"
        base["stale_reason"] = str(error)
        return base
    if base["probability"] is None:
        base["status"] = "invalid"
        base["stale_reason"] = "Probabilidad no disponible."
        return base
    return base


def _bb_same_game_groups(selections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for selection in selections:
        groups.setdefault(str(selection["event_id"]), []).append(selection)
    return [
        {
            "event_id": event_id,
            "event_label": items[0].get("event_label"),
            "count": len(items),
            "markets": [
                {
                    "market": item.get("market_label"),
                    "side": item.get("side_label"),
                    "line": item.get("line"),
                }
                for item in items
            ],
        }
        for event_id, items in groups.items()
        if len(items) > 1
    ]


def _bb_mark_problems(selections: list[dict[str, Any]]) -> None:
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for selection in selections:
        key = (
            selection.get("event_id"),
            selection.get("market"),
            selection.get("line"),
            selection.get("side"),
        )
        if key in seen:
            selection["status"] = "invalid"
            selection["stale_reason"] = "Selección duplicada."
            seen[key]["status"] = "invalid"
            seen[key]["stale_reason"] = "Selección duplicada."
        else:
            seen[key] = selection

    by_market: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for selection in selections:
        key = (
            selection.get("event_id"),
            selection.get("market"),
            selection.get("line"),
        )
        by_market.setdefault(key, []).append(selection)
    for items in by_market.values():
        sides = {item.get("side") for item in items}
        if len(sides) > 1:
            for item in items:
                item["status"] = "invalid"
                item["stale_reason"] = (
                    "Selecciones incompatibles: mismo mercado y línea con lados opuestos."
                )


def _bb_odds_product(selections: list[dict[str, Any]]) -> float | None:
    if not selections:
        return None
    product = 1.0
    for selection in selections:
        odds = selection.get("decimal_odds")
        if odds is None:
            return None
        try:
            product *= validate_decimal_odds(odds)
        except ValueError:
            return None
    return product


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health() -> JSONResponse:
    return _ok({
        "status": "ok",
        "service": "nba-ml",
        "version": app.version,
        "supabase_persistence": "enabled" if SUPABASE_SECRET else "disabled_missing_server_secret",
    })



@app.get("/api/model-comparison")
def model_comparison(
    limit: int = Query(100, ge=1, le=500),
) -> JSONResponse:
    """Métricas y predicciones alineadas de los tres modelos sobre el mismo test."""
    artifact = _artifact()
    comparison = artifact.get("model_comparison") or {}
    prediction_map = comparison.get("predictions") or {}
    model_keys = ("ridge", "random_forest", "hist_gradient_boosting")

    # Cada candidato contiene una lista con los mismos game_id. Se alinean por
    # identificador, nunca por posición, para evitar comparar partidos distintos.
    indexed: dict[str, dict[str, dict[str, Any]]] = {}
    for model_key in model_keys:
        indexed[model_key] = {
            str(row.get("game_id")): row
            for row in (prediction_map.get(model_key) or [])
            if row.get("game_id") is not None
        }

    common_ids = set(indexed[model_keys[0]])
    for model_key in model_keys[1:]:
        common_ids.intersection_update(indexed[model_key])

    predictions: list[dict[str, Any]] = []
    for game_id in common_ids:
        ridge_row = indexed["ridge"][game_id]
        actual = ridge_row.get("actual_total")
        if actual is None:
            continue
        models: dict[str, dict[str, Any]] = {}
        for model_key in model_keys:
            row = indexed[model_key][game_id]
            predicted = row.get("predicted_total")
            error = row.get("error")
            models[model_key] = {
                "predicted": _clean(predicted),
                "error": _clean(error if error is not None else float(actual) - float(predicted)),
            }
        predictions.append(
            {
                "game_id": game_id,
                "date": str(ridge_row.get("game_date") or ""),
                "matchup": f"{ridge_row.get('away_team', '')} @ {ridge_row.get('home_team', '')}",
                "actual": _clean(actual),
                "models": models,
            }
        )

    predictions.sort(key=lambda row: row["date"], reverse=True)

    # Diagnóstico calculado sobre toda la muestra alineada, no solo las filas
    # que se muestran en la tabla. Error = real - predicción.
    error_diagnostics: dict[str, Any] = {"models": [], "actual_buckets": []}
    for model_key in model_keys:
        errors = [
            float(row["actual"]) - float(row["models"][model_key]["predicted"])
            for row in predictions
            if row["models"][model_key]["predicted"] is not None
        ]
        if errors:
            absolute = [abs(value) for value in errors]
            error_diagnostics["models"].append({
                "model": model_key,
                "n": len(errors),
                "mae": float(np.mean(absolute)),
                "bias": float(np.mean(errors)),
                "underestimated": sum(value > 0 for value in errors),
                "overestimated": sum(value < 0 for value in errors),
                "within_10": float(np.mean(np.asarray(absolute) <= 10)),
            })

    actual_ranges = [
        ("<200", None, 200),
        ("200–219", 200, 220),
        ("220–239", 220, 240),
        ("240–259", 240, 260),
        ("260+", 260, None),
    ]
    for label, lower, upper in actual_ranges:
        bucket = [
            row for row in predictions
            if (lower is None or float(row["actual"]) >= lower)
            and (upper is None or float(row["actual"]) < upper)
        ]
        if not bucket:
            continue
        bucket_models = []
        for model_key in model_keys:
            errors = [
                float(row["actual"]) - float(row["models"][model_key]["predicted"])
                for row in bucket
                if row["models"][model_key]["predicted"] is not None
            ]
            if errors:
                bucket_models.append({
                    "model": model_key,
                    "mae": float(np.mean(np.abs(errors))),
                    "bias": float(np.mean(errors)),
                })
        error_diagnostics["actual_buckets"].append({
            "range": label, "n": len(bucket), "models": bucket_models,
        })

    best_key = str(comparison.get("best_model") or "ridge")
    worst_errors = sorted(
        [
            {
                "date": row["date"],
                "matchup": row["matchup"],
                "actual": row["actual"],
                "predicted": row["models"][best_key]["predicted"],
                "error": row["models"][best_key]["error"],
                "absolute_error": abs(float(row["models"][best_key]["error"])),
            }
            for row in predictions
            if row["models"].get(best_key, {}).get("error") is not None
        ],
        key=lambda row: row["absolute_error"],
        reverse=True,
    )[:10]
    error_diagnostics["worst_games"] = worst_errors

    validation = comparison.get("validation") or []
    test = comparison.get("test") or []
    return _ok(
        {
            "available": bool(validation and test),
            "generated_at": comparison.get("generated_at"),
            "best_model": comparison.get("best_model"),
            "validation_season": comparison.get("validation_season"),
            "test_season": comparison.get("test_season"),
            "selection_note": comparison.get("selection_note"),
            "validation": validation,
            "test": test,
            "predictions_available": bool(predictions),
            "prediction_count": len(predictions),
            "predictions": predictions[:limit],
            "diagnostics": error_diagnostics,
        }
    )


@app.get("/api/meta")
def meta(today: str | None = None) -> JSONResponse:
    artifact = _artifact()
    state = _state()
    day = _today(today)
    last_state = pd.to_datetime(state["last_game_date"]).max().normalize()
    return _ok(
        {
            "model_name": artifact["model_name"],
            "trained_through": artifact["trained_through"],
            "n_features": len(artifact["features"]),
            "residual_sigma": artifact["residual_sigma"],
            "today": day.strftime("%Y-%m-%d"),
            "current_season": _season_for(day),
            "min_date": (last_state + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
            "last_state_date": last_state.strftime("%Y-%m-%d"),
            "default_line": 225.5,
            "seasons": list(AVAILABLE_SEASONS),
            "players_seasons": ["2025-26", "2026-27"],
            "teams": _team_payload(state),
            "handicap_test_metrics": artifact.get("margin_test_metrics"),
            "caveat": (
                "El total no incorpora lesiones ni alineaciones. El ganador y "
                "el hándicap aplican un ajuste experimental por bajas "
                "confirmadas de ESPN, calibrado con 2024-25 y validado en "
                "2025-26; no modela minutos ni sustitución. La línea de total "
                "es una referencia introducida por el usuario. Las cuotas de "
                "mercado, cuando aparecen, son informativas y no una "
                "recomendación de apuestas."
            ),
            "availability_model": AVAILABILITY_MODEL,
        }
    )


@app.get("/api/teams")
def teams() -> JSONResponse:
    return _ok({"teams": _team_payload(_state())})




@app.get("/api/team-impact-players")
def team_impact_players(team: str = Query(..., min_length=2, max_length=3), season: str = "2026-27") -> JSONResponse:
    team_key = _nba_abbreviation(team)
    path = ARTIFACTS / f"player_stats_{season.replace('-', '_')}_pergame.csv"
    if not path.exists():
        return _ok({"players": []})
    frame = pd.read_csv(path)
    frame = frame[frame["team"].astype(str).str.upper().eq(team_key)].copy()
    frame = frame.sort_values("pra", ascending=False)
    return _ok({"players": [{"player_id": int(row.player_id), "name": str(row.player_name), "gp": int(row.gp), "pra": _rounded(row.pra)} for row in frame.itertuples(index=False)]})

@app.get("/api/team-absence-impact")
def team_absence_impact(
    team: str = Query(..., min_length=2, max_length=3),
    player_id: int = Query(..., ge=1),
    season: str = "2026-27",
    window: int = Query(20, ge=5, le=82),
) -> JSONResponse:
    """Compara participación completa, parcial y ausencia; no infiere lesión automáticamente."""
    team_key = _nba_abbreviation(team)
    team_path = ARTIFACTS / "team_games_recent.csv"
    player_path = ARTIFACTS / "player_game_logs_recent.csv"
    if not team_path.exists() or not player_path.exists():
        return _ok({"available": False, "reason": "Faltan historiales de partidos de equipos o jugadores."})
    teams = pd.read_csv(team_path, dtype={"game_id": str})
    try:
        players = pd.read_csv(player_path, dtype={"game_id": str})
    except pd.errors.EmptyDataError:
        players = pd.DataFrame()
    if teams.empty or players.empty:
        return _ok({"available": False, "reason": "El historial de participaciones de jugadores aún no está disponible. Ejecuta la actualización de jugadores y props."})
    teams = teams[
        teams["team_abbreviation"].astype(str).str.upper().eq(team_key)
        & teams["season"].astype(str).eq(season)
    ].copy()
    players = players[
        pd.to_numeric(players["player_id"], errors="coerce").eq(player_id)
        & players["season"].astype(str).eq(season)
        & players["team"].astype(str).str.upper().eq(team_key)
    ].copy()
    if teams.empty or players.empty:
        return _ok({"available": False, "reason": "No hay una muestra suficiente del equipo y jugador en esta temporada."})

    teams["game_id"] = teams["game_id"].astype(str)
    players["game_id"] = players["game_id"].astype(str)
    teams["game_date"] = pd.to_datetime(teams["game_date"], errors="coerce")
    players["game_date"] = pd.to_datetime(players["game_date"], errors="coerce")
    players["min"] = pd.to_numeric(players.get("min"), errors="coerce")
    first_seen = players["game_date"].min()
    teams = teams[teams["game_date"].ge(first_seen)].sort_values("game_date").tail(window).copy()

    typical_minutes = float(players["min"].dropna().median()) if players["min"].notna().any() else None
    partial_cutoff = typical_minutes * 0.5 if typical_minutes and typical_minutes > 0 else 0
    player_rows = players.sort_values("game_date").drop_duplicates("game_id", keep="last")
    minute_by_game = player_rows.set_index("game_id")["min"].to_dict()
    appeared = set(player_rows["game_id"])
    teams["player_minutes"] = teams["game_id"].map(minute_by_game)
    teams["participated"] = teams["game_id"].isin(appeared)
    teams["partial"] = teams["participated"] & teams["player_minutes"].notna() & teams["player_minutes"].lt(partial_cutoff)

    # Anotación confirmada por el usuario: Curry salió lesionado en el primer cuarto ante Houston.
    confirmed_events = {("GSW", 201939, "2026-11-11"): "Lesión en el primer cuarto"}
    teams["event_note"] = teams.apply(
        lambda row: confirmed_events.get((team_key, player_id, pd.Timestamp(row.game_date).strftime("%Y-%m-%d"))),
        axis=1,
    )
    teams["partial"] = teams["partial"] | teams["event_note"].notna()
    full_games = teams[teams["participated"] & ~teams["partial"]]
    partial_games = teams[teams["partial"]]
    absent_games = teams[~teams["participated"]]

    def metrics(frame: pd.DataFrame) -> dict[str, Any]:
        diff = pd.to_numeric(frame["pts"], errors="coerce") - pd.to_numeric(frame["opp_pts"], errors="coerce")
        return {
            "games": int(len(frame)),
            "wins": int(pd.to_numeric(frame.get("win"), errors="coerce").fillna(0).sum()),
            "win_rate": _rounded(pd.to_numeric(frame.get("win"), errors="coerce").mean(), 3),
            "points_for": _mean_value(frame, "pts", 1),
            "points_against": _mean_value(frame, "opp_pts", 1),
            "point_diff": _rounded(diff.mean(), 1) if not frame.empty else None,
            "game_total": _mean_value(frame, "game_total", 1),
            "pace": _mean_value(frame, "pace", 1),
            "off_rtg": _mean_value(frame, "off_rtg", 1),
            "def_rtg": _mean_value(frame, "def_rtg", 1),
            "minutes": _mean_value(frame, "player_minutes", 1),
        }

    player_name = str(player_rows.iloc[-1]["player_name"])
    games = []
    for row in teams.sort_values("game_date", ascending=False).itertuples(index=False):
        label = "Participación parcial" if row.partial else ("Participación completa" if row.participated else "Sin participación")
        games.append({
            "date": pd.Timestamp(row.game_date).strftime("%Y-%m-%d"),
            "opponent": str(row.matchup),
            "result": str(row.wl),
            "points_for": _rounded(row.pts),
            "points_against": _rounded(row.opp_pts),
            "game_total": _rounded(row.game_total),
            "participated": bool(row.participated),
            "partial": bool(row.partial),
            "participation_label": label,
            "minutes": _rounded(row.player_minutes, 1),
            "status_detail": row.event_note,
        })
    return _ok({
        "available": True, "team": team_key, "player_id": player_id,
        "player_name": player_name, "season": season, "window": int(len(teams)),
        "coverage_start": first_seen.strftime("%Y-%m-%d"),
        "with_player": metrics(full_games),
        "partial_participation": metrics(partial_games),
        "without_player": metrics(absent_games),
        "typical_minutes": _rounded(typical_minutes, 1),
        "partial_minutes_cutoff": _rounded(partial_cutoff, 1),
        "note": "La participación parcial se separa por minutos muy inferiores a la carga habitual o por una anotación confirmada. Pocos minutos por sí solos no demuestran una lesión.",
        "sample_warning": "Muestra pequeña: interpreta con cautela." if len(absent_games) < 3 or len(full_games) < 5 else None,
        "games": games,
    })


@app.get("/api/teammate-absence-impact")
def teammate_absence_impact(
    team: str = Query(..., min_length=2, max_length=3),
    player_id: int = Query(..., ge=1),
    season: str = "2026-27",
    window: int = Query(20, ge=5, le=82),
) -> JSONResponse:
    """Mide cómo cambian las estadísticas de los compañeros con/sin un jugador."""
    team_key = _nba_abbreviation(team)
    team_path = ARTIFACTS / "team_games_recent.csv"
    player_path = ARTIFACTS / "player_game_logs_recent.csv"
    if not team_path.exists() or not player_path.exists():
        return _ok({"available": False, "reason": "Faltan historiales de partidos para este análisis."})
    teams = pd.read_csv(team_path, dtype={"game_id": str})
    logs = pd.read_csv(player_path, dtype={"game_id": str})
    teams = teams[
        teams["team_abbreviation"].astype(str).str.upper().eq(team_key)
        & teams["season"].astype(str).eq(season)
    ].copy()
    logs = logs[
        logs["team"].astype(str).str.upper().eq(team_key)
        & logs["season"].astype(str).eq(season)
    ].copy()
    if teams.empty or logs.empty:
        return _ok({"available": False, "reason": "No hay historiales suficientes para este equipo y temporada."})
    teams["game_id"] = teams["game_id"].astype(str)
    logs["game_id"] = logs["game_id"].astype(str)
    teams["game_date"] = pd.to_datetime(teams["game_date"], errors="coerce")
    logs["game_date"] = pd.to_datetime(logs["game_date"], errors="coerce")
    teams = teams.dropna(subset=["game_date"]).sort_values("game_date").tail(window)
    logs = logs[logs["game_id"].isin(set(teams["game_id"]))].copy()
    target = logs[pd.to_numeric(logs["player_id"], errors="coerce").eq(player_id)].copy()
    if target.empty:
        return _ok({"available": False, "reason": "El jugador seleccionado no tiene partidos registrados en esta muestra."})
    target["min"] = pd.to_numeric(target["min"], errors="coerce")
    typical_minutes = float(target["min"].dropna().median()) if target["min"].notna().any() else None
    partial_cutoff = typical_minutes * 0.5 if typical_minutes and typical_minutes > 0 else 0
    target = target.sort_values("game_date").drop_duplicates("game_id", keep="last")
    target_minutes = target.set_index("game_id")["min"].to_dict()
    target_games = set(target["game_id"])
    teams["target_minutes"] = teams["game_id"].map(target_minutes)
    teams["target_status"] = teams["game_id"].map(
        lambda game_id: "partial" if game_id in target_games and pd.notna(target_minutes.get(game_id)) and target_minutes.get(game_id) < partial_cutoff else ("played" if game_id in target_games else "absent")
    )
    logs = logs[pd.to_numeric(logs["player_id"], errors="coerce").ne(player_id)].copy()
    for col in ["min", "pts", "reb", "ast", "fga", "usage"]:
        logs[col] = pd.to_numeric(logs.get(col), errors="coerce")
    game_status = teams.set_index("game_id")["target_status"].to_dict()
    logs["target_status"] = logs["game_id"].map(game_status)
    numeric = ["min", "pts", "reb", "ast", "fga", "usage"]
    teammates = []
    for pid, group in logs.groupby("player_id"):
        def averages(frame: pd.DataFrame) -> dict[str, Any]:
            return {
                "games": int(frame["game_id"].nunique()),
                **{col: _rounded(frame[col].mean(), 1) if not frame.empty else None for col in numeric},
            }
        full = group[group["target_status"].eq("played")]
        partial = group[group["target_status"].eq("partial")]
        absent = group[group["target_status"].eq("absent")]
        # Exige al menos dos apariciones en ambos grupos para evitar rankings engañosos.
        if full["game_id"].nunique() < 2 or absent["game_id"].nunique() < 2:
            continue
        with_stats, without_stats, partial_stats = averages(full), averages(absent), averages(partial)
        teammates.append({
            "player_id": int(pid),
            "name": str(group.sort_values("game_date").iloc[-1]["player_name"]),
            "with_star": with_stats,
            "partial_star": partial_stats,
            "without_star": without_stats,
            "delta_pts": _rounded(without_stats["pts"] - with_stats["pts"], 1),
            "delta_min": _rounded(without_stats["min"] - with_stats["min"], 1),
            "delta_usage": _rounded(without_stats["usage"] - with_stats["usage"], 3),
        })
    teammates.sort(key=lambda row: (row["delta_pts"] is not None, row["delta_pts"] or -999), reverse=True)
    return _ok({
        "available": bool(teammates),
        "team": team_key,
        "player_id": player_id,
        "player_name": str(target.iloc[-1]["player_name"]),
        "games_with": int(teams["target_status"].eq("played").sum()),
        "games_partial": int(teams["target_status"].eq("partial").sum()),
        "games_without": int(teams["target_status"].eq("absent").sum()),
        "window": int(len(teams)),
        "teammates": teammates,
        "reason": None if teammates else "No hay compañeros con al menos 2 partidos en cada grupo. Amplía la muestra o espera más partidos.",
        "note": "Comparación descriptiva de promedios por partido. La ausencia puede deberse a lesión, descanso o decisión técnica; no demuestra causalidad. Los partidos parciales se muestran aparte y no se mezclan con los grupos principales.",
    })


@app.get("/api/injuries")
def injuries(
    team: str | None = None,
    status: str | None = None,
    q: str | None = None,
) -> JSONResponse:
    """Parte de lesiones de ESPN y su impacto estimado en margen/ganador."""
    return _ok(_injuries_response(team=team, status=status, q=q))




# ---------------------------------------------------------------------------
# Contexto externo: viaje real entre recintos, splits local/visita y escenarios
# descriptivos de disponibilidad. Estos datos no modifican el pronóstico base.
# ---------------------------------------------------------------------------

NBA_ARENA_COORDINATES = {
    "ATL": (33.7573, -84.3963), "BOS": (42.3662, -71.0621),
    "BKN": (40.6826, -73.9754), "CHA": (35.2251, -80.8392),
    "CHI": (41.8807, -87.6742), "CLE": (41.4964, -81.6881),
    "DAL": (32.7906, -96.8103), "DEN": (39.7486, -105.0075),
    "DET": (42.3411, -83.0550), "GSW": (37.7681, -122.3877),
    "HOU": (29.7508, -95.3622), "IND": (39.7639, -86.1556),
    "LAC": (33.9451, -118.3431), "LAL": (34.0431, -118.2672),
    "MEM": (35.1383, -90.0506), "MIA": (25.7814, -80.1870),
    "MIL": (43.0436, -87.9169), "MIN": (44.9794, -93.2761),
    "NOP": (29.9489, -90.0819), "NYK": (40.7506, -73.9936),
    "OKC": (35.4633, -97.5150), "ORL": (28.5392, -81.3839),
    "PHI": (39.9011, -75.1719), "PHX": (33.4458, -112.0714),
    "POR": (45.5317, -122.6667), "SAC": (38.6492, -121.5181),
    "SAS": (29.4269, -98.4375), "TOR": (43.6433, -79.3792),
    "UTA": (40.7683, -111.9011), "WAS": (38.8981, -77.0208),
}


def _great_circle_km(origin: tuple[float, float], destination: tuple[float, float]) -> float:
    """Distancia geodésica aproximada entre dos recintos, no ruta aérea real."""
    lat1, lon1 = map(math.radians, origin)
    lat2, lon2 = map(math.radians, destination)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, value)))


def _external_team_travel(
    schedule: pd.DataFrame, team: str, destination_team: str, game_date: pd.Timestamp,
    neutral: bool,
) -> dict[str, Any]:
    if neutral:
        return {"distance_km": None, "from_arena": None, "to_arena": None,
                "previous_game_date": None, "reason": "Sede neutral sin coordenadas verificadas"}
    completed = schedule[
        schedule["status"].eq(3)
        & pd.to_datetime(schedule["game_date"]).lt(game_date)
        & (schedule["home"].eq(team) | schedule["away"].eq(team))
    ].copy()
    if "is_neutral" in completed.columns and not completed.empty:
        previous_row = completed.sort_values(["game_date", "game_time_et", "game_id"]).iloc[-1]
        if bool(previous_row.get("is_neutral", False)):
            return {"distance_km": None, "from_arena": None, "to_arena": destination_team,
                    "previous_game_date": pd.Timestamp(previous_row["game_date"]).strftime("%Y-%m-%d"),
                    "reason": "El partido anterior fue en sede neutral; recinto exacto no disponible"}
    if completed.empty:
        return {"distance_km": None, "from_arena": None, "to_arena": destination_team,
                "previous_game_date": None, "reason": "No hay partido previo en el calendario disponible"}
    completed = completed.sort_values(["game_date", "game_time_et", "game_id"])
    previous = completed.iloc[-1]
    previous_venue = team if str(previous["home"]) == team else str(previous["home"])
    origin = NBA_ARENA_COORDINATES.get(previous_venue)
    destination = NBA_ARENA_COORDINATES.get(destination_team)
    if origin is None or destination is None:
        return {"distance_km": None, "from_arena": previous_venue, "to_arena": destination_team,
                "previous_game_date": pd.Timestamp(previous["game_date"]).strftime("%Y-%m-%d"),
                "reason": "Coordenadas del recinto no disponibles"}
    return {
        "distance_km": round(_great_circle_km(origin, destination)),
        "from_arena": previous_venue,
        "to_arena": destination_team,
        "previous_game_date": pd.Timestamp(previous["game_date"]).strftime("%Y-%m-%d"),
        "reason": None,
    }


def _external_team_split(
    schedule: pd.DataFrame, team: str, venue: str, game_date: pd.Timestamp
) -> dict[str, Any]:
    completed = schedule[
        schedule["status"].eq(3)
        & pd.to_datetime(schedule["game_date"]).lt(game_date)
        & (schedule["home"].eq(team) if venue == "home" else schedule["away"].eq(team))
        & ~schedule.get("is_neutral", pd.Series(False, index=schedule.index)).fillna(False).astype(bool)
    ].copy()
    if completed.empty:
        return {"games": 0, "points_for": None, "points_against": None,
                "game_total": None, "margin": None}
    if venue == "home":
        scored = pd.to_numeric(completed["home_score"], errors="coerce")
        conceded = pd.to_numeric(completed["away_score"], errors="coerce")
    else:
        scored = pd.to_numeric(completed["away_score"], errors="coerce")
        conceded = pd.to_numeric(completed["home_score"], errors="coerce")
    valid = pd.DataFrame({"scored": scored, "conceded": conceded}).dropna()
    if valid.empty:
        return {"games": 0, "points_for": None, "points_against": None,
                "game_total": None, "margin": None}
    return {
        "games": int(len(valid)),
        "points_for": round(float(valid["scored"].mean()), 1),
        "points_against": round(float(valid["conceded"].mean()), 1),
        "game_total": round(float((valid["scored"] + valid["conceded"]).mean()), 1),
        "margin": round(float((valid["scored"] - valid["conceded"]).mean()), 1),
    }




def _external_league_home_advantage(
    schedule: pd.DataFrame, game_date: pd.Timestamp
) -> dict[str, Any]:
    completed = schedule[
        schedule["status"].eq(3)
        & pd.to_datetime(schedule["game_date"]).lt(game_date)
        & ~schedule.get("is_neutral", pd.Series(False, index=schedule.index)).fillna(False).astype(bool)
    ]
    valid = completed[["home_score", "away_score"]].apply(
        pd.to_numeric, errors="coerce"
    ).dropna()
    if valid.empty:
        return {"games": 0, "home_margin": None}
    return {
        "games": int(len(valid)),
        "home_margin": round(float((valid["home_score"] - valid["away_score"]).mean()), 1),
    }

def _external_absence_scenarios(
    schedule: pd.DataFrame, team: str, game_date: pd.Timestamp,
    injury_team: dict[str, Any] | None, player_history: pd.DataFrame | None,
) -> list[dict[str, Any]]:
    if not injury_team or player_history is None or player_history.empty:
        return []
    required = {"team", "player_name", "game_id", "game_date"}
    if not required.issubset(player_history.columns):
        return []
    team_games = schedule[
        schedule["status"].eq(3)
        & pd.to_datetime(schedule["game_date"]).lt(game_date)
        & (schedule["home"].eq(team) | schedule["away"].eq(team))
    ].copy().sort_values(["game_date", "game_time_et", "game_id"]).tail(40)
    if team_games.empty:
        return []
    team_games["game_id"] = team_games["game_id"].astype(str)
    team_games["team_points"] = team_games.apply(
        lambda row: row["home_score"] if row["home"] == team else row["away_score"], axis=1
    )
    team_games["opponent_points"] = team_games.apply(
        lambda row: row["away_score"] if row["home"] == team else row["home_score"], axis=1
    )
    team_games["game_total"] = team_games["team_points"] + team_games["opponent_points"]
    team_games = team_games.dropna(subset=["team_points", "opponent_points"])
    history = player_history.copy()
    history["team"] = history["team"].astype(str).str.upper()
    history["game_id"] = history["game_id"].astype(str)
    scenarios: list[dict[str, Any]] = []
    for injury in (injury_team.get("injuries") or [])[:8]:
        player_name = str(injury.get("player_name") or "").strip()
        if not player_name:
            continue
        normalize = lambda value: "".join(ch.lower() for ch in str(value) if ch.isalnum())
        player_rows = history[
            history["team"].eq(team)
            & history["player_name"].map(normalize).eq(normalize(player_name))
        ]
        if player_rows.empty:
            continue
        first_date = pd.to_datetime(player_rows["game_date"], errors="coerce").min()
        eligible = team_games[pd.to_datetime(team_games["game_date"]).ge(first_date)]
        if eligible.empty:
            continue
        played_ids = set(player_rows["game_id"].astype(str))
        with_player = eligible[eligible["game_id"].isin(played_ids)]
        without_player = eligible[~eligible["game_id"].isin(played_ids)]
        if len(with_player) < 3 or len(without_player) < 3:
            continue
        overall_total = float(eligible["game_total"].mean())
        with_total = float(with_player["game_total"].mean())
        without_total = float(without_player["game_total"].mean())
        scenarios.append({
            "player_name": player_name,
            "status": injury.get("status_label") or injury.get("status") or "Sin confirmar",
            "games_with": int(len(with_player)),
            "games_without": int(len(without_player)),
            "team_points_with": round(float(with_player["team_points"].mean()), 1),
            "team_points_without": round(float(without_player["team_points"].mean()), 1),
            "delta_team_points": round(float(without_player["team_points"].mean() - with_player["team_points"].mean()), 1),
            "total_with": round(with_total, 1),
            "total_without": round(without_total, 1),
            "delta_game_total": round(without_total - with_total, 1),
            "total_shift_if_plays": round(with_total - overall_total, 1),
            "total_shift_if_out": round(without_total - overall_total, 1),
            "note": "Comparación histórica descriptiva; no implica causalidad ni se suma a otros jugadores.",
        })
    return scenarios


@app.get("/api/external-context")
def external_context(
    days: int = Query(7, ge=1, le=30),
    team: str | None = None,
    today: str | None = None,
) -> JSONResponse:
    schedule = _schedule()
    state = _state()
    start = _today(today)
    end = start + pd.Timedelta(days=days - 1)
    dates = pd.to_datetime(schedule["game_date"]).dt.normalize()
    mask = dates.between(start, end) & schedule["status"].eq(1)
    selected = [item.strip().upper() for item in (team or "").split(",") if item.strip()]
    if selected:
        mask &= schedule["home"].isin(selected) | schedule["away"].isin(selected)
    games = schedule.loc[mask].sort_values(["game_date", "game_time_et", "game_id"])
    injury_teams, injury_meta = _injury_report(state)
    injury_index = {item["team"]: item for item in injury_teams}
    try:
        player_history = _player_history()
    except Exception:
        player_history = None
    rows = []
    for game in games.itertuples(index=False):
        game_date = pd.Timestamp(game.game_date).normalize()
        neutral = bool(getattr(game, "is_neutral", False))
        destination = str(game.home)
        away_injury = injury_index.get(str(game.away).upper())
        home_injury = injury_index.get(str(game.home).upper())
        rows.append({
            "game_id": str(game.game_id),
            "neutral_site": neutral,
            "travel": {
                "away": _external_team_travel(schedule, str(game.away), destination, game_date, neutral),
                "home": _external_team_travel(schedule, str(game.home), destination, game_date, neutral),
            },
            "splits": {
                "away": _external_team_split(schedule, str(game.away), "away", game_date),
                "home": _external_team_split(schedule, str(game.home), "home", game_date),
            },
            "home_advantage": _external_league_home_advantage(schedule, game_date),
            "absence_scenarios": {
                "away": _external_absence_scenarios(schedule, str(game.away), game_date, away_injury, player_history),
                "home": _external_absence_scenarios(schedule, str(game.home), game_date, home_injury, player_history),
            },
        })
    return _ok({
        "games": rows,
        "source": "Calendario NBA, coordenadas públicas de recintos y registros históricos del jugador",
        "travel_method": "Distancia de gran círculo entre el recinto del partido anterior y el recinto del partido actual; no representa ruta aérea real.",
        "injuries_warning": injury_meta.get("warning"),
    })


@app.get("/api/upcoming")
def upcoming(
    days: int = Query(7, ge=1, le=30),
    line: float = Query(225.5, ge=100, le=350),
    team: str | None = None,
    today: str | None = None,
    live: bool = False,
    odds: bool = False,
    analysis: bool = False,
    injuries: bool = False,
) -> JSONResponse:
    artifact = _artifact()
    state = _state()
    schedule = _schedule()
    start = _today(today)
    end = start + pd.Timedelta(days=days - 1)
    injury_meta: dict[str, Any] = {}
    injury_index: dict[str, dict[str, Any]] | None = None
    if injuries:
        injury_teams, injury_meta = _injury_report(state)
        injury_index = {item["team"]: item for item in injury_teams}
    live_updated = None
    if live:
        schedule, live_updated = _merge_live(schedule, _live_dates(today))

    dates = pd.to_datetime(schedule["game_date"]).dt.normalize()
    mask = dates.between(start, end) & schedule["status"].eq(1)
    selected = [item.strip().upper() for item in (team or "").split(",") if item.strip()]
    if selected:
        mask &= schedule["home"].isin(selected) | schedule["away"].isin(selected)

    games = schedule.loc[mask].sort_values(["game_date", "game_time_et", "game_id"])
    names = _team_names(state)
    market_frame = pd.DataFrame()
    if odds and not games.empty:
        market_frame = _odds_for_dates(list(games["game_date"]), schedule)
        if not market_frame.empty:
            market_frame = market_frame.set_index("game_id")

    rows: list[dict[str, Any]] = []
    skipped = 0
    for game in games.itertuples(index=False):
        market = None
        if not market_frame.empty and game.game_id in market_frame.index:
            market = market_frame.loc[game.game_id]

        handicap = None
        if market is not None:
            spread = market.get("market_spread")
            if spread is not None and not pd.isna(spread):
                handicap = float(spread)

        result = _predict_for_game(
            artifact, state, game, line, handicap, injury_index=injury_index
        )
        if result is None:
            skipped += 1
            continue

        low, high = result["interval_80"]
        probability = float(result["probability_over"])
        home_name = names.get(str(game.home), str(game.home))
        away_name = names.get(str(game.away), str(game.away))
        market_total = market.get("market_total") if market is not None else None
        if market_total is not None and pd.isna(market_total):
            market_total = None
        market_probability = _market_probability_over(
            artifact, float(result["predicted_total"]), market_total
        )
        market_side = _directional_side(market_probability)
        market_total_label = (
            _directional_label(market_probability, float(market_total))
            if market_total is not None
            else None
        )
        handicap_info = _handicap_fields(result, home_name, away_name, market)
        lean = _lean(probability)
        row = {
            "game_id": game.game_id,
            "date": pd.Timestamp(game.game_date).strftime("%Y-%m-%d"),
            "time_et": None if pd.isna(game.game_time_et) else str(game.game_time_et),
            "away": game.away,
            "home": game.home,
            "away_name": away_name,
            "home_name": home_name,
            "arena": getattr(game, "arena", None),
            "predicted_total": result["predicted_total"],
            "interval_low": low,
            "interval_high": high,
            "probability_over": probability,
            "base_predicted_total": result.get("base_predicted_total"),
            "base_probability_over": result.get("base_probability_over"),
            "base_interval_low": (
                result["base_interval_80"][0]
                if result.get("base_interval_80") is not None else None
            ),
            "base_interval_high": (
                result["base_interval_80"][1]
                if result.get("base_interval_80") is not None else None
            ),
            "lean": lean,
            "total_side": lean,
            "total_label": _total_label(lean, line),
            "home_rest": result["home_rest"],
            "away_rest": result["away_rest"],
            "predicted_margin": result.get("predicted_margin"),
            "model_home_spread": result.get("model_home_spread"),
            "projected_home_score": result.get("projected_home_score"),
            "projected_away_score": result.get("projected_away_score"),
            "home_win_probability": result.get("home_win_probability"),
            "base_predicted_margin": result.get("base_predicted_margin"),
            "base_home_win_probability": result.get(
                "base_home_win_probability"
            ),
            "base_projected_home_score": result.get(
                "base_projected_home_score"
            ),
            "base_projected_away_score": result.get(
                "base_projected_away_score"
            ),
            "availability": result.get("availability"),
            "market_total": market_total,
            "market_probability_over": market_probability,
            "market_total_side": market_side,
            "market_total_label": market_total_label,
            "market_spread": handicap_info["market_spread"],
            "market_handicap": handicap_info["market_handicap"],
            "market_details": market.get("market_details") if market is not None else None,
            "market_provider": market.get("market_provider") if market is not None else None,
            "over_odds": market.get("over_odds") if market is not None else None,
            "under_odds": market.get("under_odds") if market is not None else None,
            "market_bookmakers": market.get("market_bookmakers", []) if market is not None else [],
            "possible_winner": handicap_info["possible_winner"],
            "model_handicap": handicap_info["model_handicap"],
            "model_handicap_line": handicap_info["model_handicap_line"],
            "model_handicap_favorite": handicap_info["model_handicap_favorite"],
            "handicap_edge": handicap_info["handicap_edge"],
            "handicap_pick": handicap_info["handicap_pick"],
            "home_cover_probability": handicap_info["home_cover_probability"],
            "away_cover_probability": handicap_info["away_cover_probability"],
            "analysis": (
                _analysis_text(
                    result,
                    home_name,
                    away_name,
                    line,
                    market,
                    market_probability,
                )
                if analysis
                else None
            ),
        }
        rows.append(row)

    persisted_count = _persist_upcoming_predictions(
        rows, _season_for(start),
        str(artifact.get("model_name") or artifact.get("model_version") or "ridge-current"), line
    )
    last_state = pd.to_datetime(state["last_game_date"]).max().normalize()
    stale_days = max(0, (start - last_state).days)
    warning = None
    if stale_days > 7:
        warning = (
            f"El estado de los equipos es del {last_state.date()} "
            f"({stale_days} días). Las predicciones no incorporan partidos "
            "posteriores; el ajuste por bajas depende del parte de ESPN."
        )
    return _ok(
        {
            "season": _season_for(start),
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "line": line,
            "count": len(rows),
            "skipped": skipped,
            "warning": warning,
            "live_updated": live_updated,
            "supabase_saved_predictions": persisted_count,
            "injuries_source": "ESPN" if injuries else None,
            "injuries_warning": injury_meta.get("warning") if injuries else None,
            "availability_model": AVAILABILITY_MODEL if injuries else None,
            "injury_adjusted_games": (
                sum(
                    1
                    for row in rows
                    if (row.get("availability") or {}).get("model_adjusted")
                )
                if injuries
                else 0
            ),
            "injury_adjustment_note": INJURY_MODEL_NOTE if injuries else None,
            "market_source": (
                "HoopsAPI · casas múltiples"
                if odds and not market_frame.empty and market_frame.get("market_provider", pd.Series(dtype=str)).astype(str).eq("HoopsAPI").all()
                else "HoopsAPI + ESPN"
                if odds and not market_frame.empty and market_frame.get("market_provider", pd.Series(dtype=str)).astype(str).eq("HoopsAPI").any()
                else "ESPN / DraftKings" if odds and not market_frame.empty else None
            ),
            "handicap_note": (
                "El hándicap sugerido y el ganador probable son estimaciones del "
                "modelo; incluyen el ajuste por bajas confirmadas cuando "
                "`injuries=1`. El total del partido no se ajusta. El hándicap y las cuotas de "
                "mercado, cuando aparecen, son informativos y pueden cambiar."
            ),
            "games": rows,
        }
    )


def _bb_event_lookup(
    event_ids: list[str],
    schedule: pd.DataFrame,
    artifact: dict,
    state: pd.DataFrame,
    injury_index: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], pd.DataFrame]:
    index = schedule.drop_duplicates(subset=["game_id"], keep="last").set_index("game_id")
    events: dict[str, dict[str, Any]] = {}
    day_cache: dict[pd.Timestamp, dict[str, dict[str, Any]]] = {}
    for event_id in dict.fromkeys(event_ids):
        if event_id not in index.index:
            continue
        row = index.loc[event_id]
        try:
            status = int(row.get("status", 0))
        except (TypeError, ValueError):
            status = 0
        if status != 1:
            continue
        day = pd.Timestamp(row.get("game_date")).normalize()
        if day not in day_cache:
            day_events, _, _, _ = _bb_events(
                day, 1, schedule, artifact, state, injury_index=injury_index
            )
            day_cache[day] = {item["event_id"]: item for item in day_events}
        if event_id in day_cache[day]:
            events[event_id] = day_cache[day][event_id]
    return events, index


@app.get("/api/bet-builder/events")
def bet_builder_events(
    date: str | None = None,
    days: int = Query(7, ge=1, le=14),
    q: str | None = None,
    market: str | None = None,
    injuries: bool = False,
) -> JSONResponse:
    artifact = _artifact()
    state = _state()
    schedule = _schedule()
    start = _today(date)
    end = start + pd.Timedelta(days=days - 1)
    injury_teams: list[dict[str, Any]] = []
    injury_meta: dict[str, Any] = {}
    injury_index: dict[str, dict[str, Any]] | None = None
    if injuries:
        injury_teams, injury_meta = _injury_report(state)
        injury_index = {item["team"]: item for item in injury_teams}
    events, skipped, state_date, odds_as_of = _bb_events(
        start,
        days,
        schedule,
        artifact,
        state,
        injury_index=injury_index,
        injury_meta=injury_meta,
    )
    injury_warning = injury_meta.get("warning") if injuries else None
    if injuries:
        for event in events:
            event["injuries"] = _bb_injury_context(event, injury_index, injury_meta)
    query = (q or "").strip().casefold()
    if query:
        events = [
            event
            for event in events
            if query
            in " ".join(
                [
                    str(event.get("event_label") or ""),
                    str(event.get("home") or ""),
                    str(event.get("home_name") or ""),
                    str(event.get("away") or ""),
                    str(event.get("away_name") or ""),
                ]
            ).casefold()
        ]
    market_key = (market or "").strip().lower()
    if market_key in {"game_total", "total"}:
        for event in events:
            event["markets"] = [
                item for item in event["markets"] if item["type"] == "game_total"
            ]
        events = [event for event in events if event["markets"]]
    elif market_key == "winner":
        for event in events:
            event["markets"] = [
                item for item in event["markets"] if item["type"] == "winner"
            ]
        events = [event for event in events if event["markets"]]
    elif market_key == "handicap":
        for event in events:
            event["markets"] = [
                item for item in event["markets"] if item["type"] == "handicap"
            ]
        events = [event for event in events if event["markets"]]
    elif market_key in {"team_total", "team"}:
        for event in events:
            event["markets"] = [
                item for item in event["markets"] if item["type"] == "team_total"
            ]
        events = [event for event in events if event["markets"]]
    elif market_key == "players":
        events = []

    state_age_days = None
    state_warning = None
    if state_date is not None:
        state_age_days = max(0, (_today() - state_date).days)
        if state_age_days > 7:
            state_warning = (
                f"El estado de los equipos es del {state_date.date()} "
                f"({state_age_days} días). Las predicciones no incorporan "
                "partidos posteriores ni lesiones."
            )
    market_total_events = sum(
        1
        for event in events
        if any(
            item["id"] == "total" and item.get("line_source") == "market"
            for item in event.get("markets", [])
        )
    )
    has_odds = any(
        any(
            option.get("decimal_odds") is not None
            for option in item.get("options", [])
        )
        for event in events
        for item in event.get("markets", [])
    )
    return _ok(
        {
            "season": _season_for(start),
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "count": len(events),
            "skipped": skipped,
            "state_date": None if state_date is None else state_date.strftime("%Y-%m-%d"),
            "state_age_days": state_age_days,
            "warning": state_warning,
            "odds_source": "ESPN / DraftKings" if has_odds else None,
            "odds_as_of": odds_as_of if has_odds else None,
            "injuries_source": "ESPN" if injuries else None,
            "injuries_warning": injury_warning,
            "availability_model": AVAILABILITY_MODEL if injuries else None,
            "injury_adjusted_events": (
                sum(
                    1
                    for event in events
                    if (event.get("availability") or {}).get("model_adjusted")
                )
                if injuries
                else 0
            ),
            "market_total_events": market_total_events,
            "limitations": BET_BUILDER_LIMITATIONS,
            "player_markets": BET_BUILDER_PLAYER_MARKETS,
            "events": events,
        }
    )


@app.post("/api/bet-builder/analyze")
def bet_builder_analyze(payload: BetBuilderAnalyzeIn) -> JSONResponse:
    artifact = _artifact()
    state = _state()
    schedule = _schedule()
    state_date = _bb_state_date(state)
    injury_index = None
    injury_meta: dict[str, Any] = {}
    if payload.injuries:
        injury_teams, injury_meta = _injury_report(state)
        injury_index = {item["team"]: item for item in injury_teams}
    event_map, schedule_index = _bb_event_lookup(
        [selection.event_id for selection in payload.selections],
        schedule,
        artifact,
        state,
        injury_index=injury_index,
    )
    selections: list[dict[str, Any]] = []
    for selection in payload.selections:
        row = (
            schedule_index.loc[selection.event_id]
            if selection.event_id in schedule_index.index
            else None
        )
        event = event_map.get(selection.event_id)
        if event is None:
            event = {
                "event_id": selection.event_id,
                "date": selection.event_date,
                "event_label": selection.event_id,
                "data_state_date": (
                    None if state_date is None else state_date.strftime("%Y-%m-%d")
                ),
                "markets": [],
            }
        selections.append(
            _bb_selection_payload(event, selection, artifact, row)
        )

    _bb_mark_problems(selections)
    valid = [selection for selection in selections if selection["status"] == "ok"]
    same_game_groups = _bb_same_game_groups(valid)
    if not selections:
        joint_status = "empty"
        joint_probability = None
        joint_reason = "El ticket está vacío."
    elif len(valid) != len(selections):
        joint_status = "invalid"
        joint_probability = None
        joint_reason = (
            "No se calcula la probabilidad conjunta porque hay selecciones "
            "desactualizadas, inválidas o incompatibles."
        )
    elif same_game_groups:
        joint_status = "same_game_dependency"
        joint_probability = None
        joint_reason = (
            "Hay selecciones del mismo partido. No se multiplican como si "
            "fueran independientes porque no existe un modelo de dependencia "
            "validado para combinarlas."
        )
    else:
        joint_status = "independence"
        joint_probability = combine_independent(
            [selection["probability"] for selection in valid]
        )
        joint_reason = (
            "Se aplica un supuesto explícito de independencia entre partidos "
            "distintos. No modela correlación por noticias, lesiones o contexto."
        )

    fair_odds = None
    if joint_probability is not None and joint_probability > 0:
        fair_odds = fair_decimal_odds(joint_probability)
    market_combined_odds = (
        _bb_odds_product(valid) if joint_status == "independence" else None
    )

    requested_odds = None
    warnings: list[str] = []
    if payload.decimal_odds is not None:
        try:
            requested_odds = validate_decimal_odds(payload.decimal_odds)
        except ValueError as error:
            warnings.append(str(error))
    odds_used = requested_odds if requested_odds is not None else market_combined_odds
    odds_source = (
        "user"
        if requested_odds is not None
        else ("market" if market_combined_odds is not None else None)
    )
    stake = validate_stake(payload.stake)
    potential = (
        potential_return(stake, odds_used) if odds_used is not None else None
    )
    ev = (
        expected_value(joint_probability, odds_used)
        if joint_probability is not None and odds_used is not None
        else None
    )

    if state_date is not None:
        state_age_days = max(0, (_today() - state_date).days)
        if state_age_days > 7:
            warnings.append(
                f"El estado de los equipos es del {state_date.date()} "
                f"({state_age_days} días); la predicción puede estar desactualizada."
            )
    else:
        state_age_days = None
    for selection in selections:
        if selection["status"] != "ok":
            warnings.append(
                f"{selection.get('event_label') or selection['event_id']}: "
                f"{selection.get('stale_reason') or 'selección no válida'}"
            )
    if same_game_groups:
        warnings.append(
            "Probabilidad conjunta no disponible: hay selecciones del mismo "
            "partido y no se modela su dependencia."
        )
    if market_combined_odds is None and valid:
        warnings.append(
            "No todas las selecciones tienen cuota de mercado. La cuota "
            "combinada de mercado y el EV solo se calculan si introduces una "
            "cuota decimal o si todas las selecciones tienen cuota verificada."
        )
    if requested_odds is not None and fair_odds is not None:
        if requested_odds > fair_odds:
            warnings.append(
                "La cuota introducida es mayor que la cuota justa teórica del "
                "modelo. Esto no garantiza valor positivo: revisa la "
                "incertidumbre y el margen de la casa."
            )
    if (
        requested_odds is None
        and market_combined_odds is not None
        and fair_odds is not None
        and market_combined_odds > fair_odds
    ):
        warnings.append(
            "La cuota combinada de mercado es mayor que la cuota justa teórica "
            "del modelo. El EV positivo depende de que las probabilidades del "
            "modelo sean correctas; no es una garantía de beneficio."
        )

    odds_as_of = next(
        (
            selection.get("odds_as_of")
            for selection in selections
            if selection.get("odds_as_of")
        ),
        None,
    )
    data_quality = {
        "state_date": None if state_date is None else state_date.strftime("%Y-%m-%d"),
        "state_age_days": state_age_days,
        "odds_source": "ESPN / DraftKings" if odds_as_of else None,
        "odds_as_of": odds_as_of,
        "selections_with_market_odds": sum(
            1 for selection in selections if selection.get("decimal_odds") is not None
        ),
        "custom_lines": sum(
            1 for selection in selections if selection.get("is_custom_line")
        ),
        "same_game_groups": len(same_game_groups),
        "injuries_source": "ESPN" if payload.injuries else None,
        "injuries_warning": injury_meta.get("warning") if payload.injuries else None,
        "availability_model": AVAILABILITY_MODEL if payload.injuries else None,
        "injury_adjusted_selections": (
            sum(
                1
                for selection in selections
                if (selection.get("availability") or {}).get("model_adjusted")
            )
            if payload.injuries
            else 0
        ),
    }
    assumptions = [
        "Las probabilidades individuales son frecuencias empíricas de los "
        "residuos walk-forward del modelo Ridge existente.",
        (
            "La combinación usa el supuesto de independencia entre partidos."
            if joint_status == "independence"
            else (
                "No se aplica independencia a selecciones del mismo partido."
                if joint_status == "same_game_dependency"
                else "No se calcula una probabilidad conjunta; no se aplica el supuesto de independencia."
            )
        ),
        (
            "El ganador y el hándicap incluyen el ajuste histórico por bajas "
            "confirmadas de ESPN; el total y las líneas no se ajustan. No se "
            "modelan minutos, alineaciones, noticias de última hora ni cambios "
            "de cuota posteriores a la consulta."
            if payload.injuries
            else "No se incluyen lesiones, alineaciones, noticias de última hora "
            "ni cambios de cuota posteriores a la consulta."
        ),
    ]
    return _ok(
        {
            "generated_at": pd.Timestamp.now(tz=NBA_ET).strftime("%Y-%m-%d %H:%M ET"),
            "count": len(selections),
            "selections": selections,
            "joint_status": joint_status,
            "joint_probability": _rounded(joint_probability, 8),
            "joint_reason": joint_reason,
            "same_game_groups": same_game_groups,
            "fair_decimal_odds": _rounded(fair_odds, 6),
            "market_combined_decimal_odds": _rounded(market_combined_odds, 6),
            "market_combined_available": market_combined_odds is not None,
            "decimal_odds": (
                None if odds_used is None else _rounded(odds_used, 6)
            ),
            "decimal_odds_source": odds_source,
            "stake": _rounded(stake, 2),
            "potential_return": _rounded(potential, 4),
            "ev": _rounded(ev, 8),
            "warnings": warnings,
            "assumptions": assumptions,
            "limitations": BET_BUILDER_LIMITATIONS,
            "data_quality": data_quality,
        }
    )


@app.get("/api/predict")
def predict(
    home: str,
    away: str,
    date: str | None = None,
    line: float = Query(225.5, ge=100, le=350),
    handicap: float | None = Query(None, ge=-60, le=60),
    injuries: bool = False,
) -> JSONResponse:
    artifact = _artifact()
    state = _state()
    as_of = _today(date)
    try:
        result = predict_game(
            artifact,
            state,
            home=home,
            away=away,
            as_of=as_of,
            line=line,
            handicap=handicap,
            warn_stale=False,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    injury_meta: dict[str, Any] = {}
    if injuries:
        injury_teams, injury_meta = _injury_report(state)
        injury_index = {item["team"]: item for item in injury_teams}
        _apply_availability_adjustment(
            result,
            injury_index.get(str(result["home"])),
            injury_index.get(str(result["away"])),
            artifact,
        )

    names = _team_names(state)
    home_name = names.get(str(result["home"]), str(result["home"]))
    away_name = names.get(str(result["away"]), str(result["away"]))
    result["home_name"] = home_name
    result["away_name"] = away_name
    result["lean"] = _lean(result.get("probability_over"))
    result["total_label"] = _total_label(result["lean"], line)
    result.update(_handicap_fields(result, home_name, away_name, None))
    result["analysis"] = _analysis_text(result, home_name, away_name, line)
    result["warning"] = _prediction_warning(result, as_of)
    result["injuries_source"] = "ESPN" if injuries else None
    result["injuries_warning"] = (
        injury_meta.get("warning") if injuries else None
    )
    result["availability_model"] = AVAILABILITY_MODEL if injuries else None
    return _ok(result)


@app.get("/api/players")
def players(
    season: str = "2025-26",
    mode: str = "pergame",
    sort: str = "pra",
    limit: int = Query(25, ge=1, le=100),
    team: str | None = None,
    min_gp: int = Query(1, ge=1, le=82),
    q: str | None = None,
    achievement: str = "all",
) -> JSONResponse:
    if season not in AVAILABLE_SEASONS:
        raise HTTPException(
            status_code=404, detail=f"Temporada no disponible: {season}"
        )
    mode_key = mode.strip().lower()
    if mode_key not in PLAYER_MODES:
        raise HTTPException(status_code=400, detail="mode debe ser pergame o totals")
    sort_key = sort.strip().lower()
    if sort_key not in SORT_COLUMNS:
        raise HTTPException(
            status_code=400, detail=f"sort debe ser uno de {sorted(SORT_COLUMNS)}"
        )

    achievement_key = achievement.strip().lower()
    if achievement_key not in {"all", "double", "triple"}:
        raise HTTPException(status_code=400, detail="achievement debe ser all, double o triple")

    frame = _players(season, mode_key)
    history = _player_history()
    if not history.empty and "season" in history.columns:
        logs = history[history["season"].astype(str).eq(season)].copy()
        stat_columns = [column for column in ["pts", "reb", "ast", "stl", "blk"] if column in logs.columns]
        if stat_columns and "player_id" in logs.columns:
            for column in stat_columns:
                logs[column] = pd.to_numeric(logs[column], errors="coerce").fillna(0)
            tens = logs[stat_columns].ge(10).sum(axis=1)
            logs["_double"] = tens.ge(2)
            logs["_triple"] = tens.ge(3)
            counts = logs.groupby("player_id").agg(
                dd_count=("_double", "sum"),
                td_count=("_triple", "sum"),
            ).reset_index()
            frame = frame.merge(counts, on="player_id", how="left")
        else:
            frame["dd_count"] = 0
            frame["td_count"] = 0
    else:
        frame["dd_count"] = 0
        frame["td_count"] = 0
    frame[["dd_count", "td_count"]] = frame[["dd_count", "td_count"]].fillna(0).astype(int)
    if achievement_key == "double":
        frame = frame[frame["dd_count"] > 0]
    elif achievement_key == "triple":
        frame = frame[frame["td_count"] > 0]
    if team:
        selected = [item.strip().upper() for item in team.split(",") if item.strip()]
        if selected:
            frame = frame[frame["team"].isin(selected)]
    if q and q.strip():
        frame = frame[
            frame["player_name"].str.contains(q.strip(), case=False, regex=False)
        ]
    frame = frame[frame["gp"] >= min_gp]
    total = len(frame)
    frame = frame.sort_values([sort_key, "pra"], ascending=False)

    fields = [
        "player_id",
        "player_name",
        "team",
        "gp",
        "min",
        "pts",
        "reb",
        "ast",
        "pra",
        "dd_count",
        "td_count",
    ]
    if "position" in frame.columns:
        fields.insert(3, "position")
    rows = []
    for record in frame.head(limit)[fields].to_dict(orient="records"):
        player_id = record.get("player_id")
        if player_id is not None and not pd.isna(player_id):
            record["headshot_url"] = (
                "https://cdn.nba.com/headshots/nba/latest/260x190/"
                f"{int(player_id)}.png"
            )
        else:
            record["headshot_url"] = None
        rows.append(record)
    return _ok(
        {
            "season": season,
            "mode": mode_key,
            "sort": sort_key,
            "count": total,
            "players": rows,
        }
    )


def _historical_absence_prop_adjustments(team: str, absent_player_id: int, logs: pd.DataFrame, team_games: pd.DataFrame, season: str) -> dict[int, dict[str, Any]]:
    """Calcula deltas históricos de compañeros con/sin una baja confirmada."""
    if logs.empty or team_games.empty:
        return {}
    frame = logs.copy()
    required = {"player_id", "game_id", "team", "season", "pts", "reb", "ast", "min"}
    if not required.issubset(frame.columns):
        return {}
    frame["game_id"] = frame["game_id"].astype(str).str.zfill(10)
    frame["team"] = frame["team"].astype(str).str.upper().str.strip()
    frame = frame[frame["season"].astype(str).eq(str(season)) & frame["team"].eq(team)].copy()
    games = team_games.copy()
    games["game_id"] = games["game_id"].astype(str).str.zfill(10)
    games = games[games["season"].astype(str).eq(str(season)) & games["team_abbreviation"].astype(str).str.upper().eq(team)].copy()
    if frame.empty or games.empty:
        return {}
    coverage = frame.groupby("game_id")["player_id"].nunique()
    valid_ids = set(coverage[coverage >= 8].index)
    games = games[games["game_id"].isin(valid_ids)].drop_duplicates("game_id")
    star_ids = set(frame.loc[pd.to_numeric(frame["player_id"], errors="coerce").eq(absent_player_id), "game_id"].astype(str))
    with_ids = set(games["game_id"]) & star_ids
    without_ids = set(games["game_id"]) - star_ids
    if len(with_ids) < 3 or len(without_ids) < 3:
        return {}
    for column in ["pts", "reb", "ast", "min"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame[pd.to_numeric(frame["player_id"], errors="coerce").ne(absent_player_id)]
    output = {}
    for pid, group in frame.groupby("player_id"):
        present, absent = group[group["game_id"].isin(with_ids)], group[group["game_id"].isin(without_ids)]
        n_present, n_absent = int(present["game_id"].nunique()), int(absent["game_id"].nunique())
        if n_present < 3 or n_absent < 3:
            continue
        deltas = {}
        for stat in ["pts", "reb", "ast"]:
            base, without = present[stat].mean(), absent[stat].mean()
            if pd.isna(base) or pd.isna(without):
                deltas[stat] = 0.0
                continue
            raw_delta = float(without - base)
            adjusted = raw_delta * (n_absent / (n_absent + 5.0)) * 0.5
            deltas[stat] = float(np.clip(adjusted, -max(1.0, abs(float(base)) * 0.15), max(1.0, abs(float(base)) * 0.15)))
        output[int(pid)] = {"deltas": deltas, "games_with": n_present, "games_without": n_absent}
    return output


@app.get("/api/player-props")
def player_props(
    days: int = Query(7, ge=1, le=14),
    team: str | None = None,
    today: str | None = None,
    limit: int = Query(10, ge=1, le=20),
) -> JSONResponse:
    artifact = _player_props()
    player_state = _player_state()
    state = _state()
    schedule = _schedule()
    start = _today(today)
    end = start + pd.Timedelta(days=days - 1)

    dates = pd.to_datetime(schedule["game_date"]).dt.normalize()
    mask = dates.between(start, end) & schedule["status"].eq(1)
    selected = [item.strip().upper() for item in (team or "").split(",") if item.strip()]
    if selected:
        mask &= schedule["home"].isin(selected) | schedule["away"].isin(selected)
    games = schedule.loc[mask].sort_values(["game_date", "game_time_et", "game_id"])

    available_teams = set(player_state["team"].astype(str).str.upper())
    scheduled_teams = set(games["home"]) | set(games["away"])
    teams_without_games = sorted(scheduled_teams - available_teams)

    names = _team_names(state)
    payload_games: list[dict[str, Any]] = []
    player_count = 0
    injury_teams, injury_meta = _injury_report(state)
    confirmed_out: dict[str, list[dict[str, Any]]] = {}
    if not injury_meta.get("stale") and not injury_meta.get("warning"):
        for team_row in injury_teams:
            outs = [item for item in team_row.get("injuries", []) if item.get("status_class") == "out" and item.get("player_id")]
            if outs:
                confirmed_out[str(team_row.get("team") or "").upper()] = outs
    history = _player_history()
    team_games_path = ARTIFACTS / "team_games_recent.csv"
    try:
        team_games_history = pd.read_csv(team_games_path, dtype={"game_id": str}) if team_games_path.exists() else pd.DataFrame()
    except Exception:
        team_games_history = pd.DataFrame()
    adjustment_count = 0
    adjustment_summary: list[dict[str, Any]] = []
    for game in games.itertuples(index=False):
        players = predict_player_props(
            artifact, player_state, state, home=str(game.home), away=str(game.away),
            game_date=pd.Timestamp(game.game_date), limit=limit,
        )
        if not players:
            continue
        for team_key in [str(game.home).upper(), str(game.away).upper()]:
            for absent in confirmed_out.get(team_key, []):
                try:
                    deltas = _historical_absence_prop_adjustments(team_key, int(absent["player_id"]), history, team_games_history, _season_for(start))
                except Exception:
                    deltas = {}
                if not deltas:
                    continue
                for player in players:
                    if str(player.get("team", "")).upper() != team_key:
                        continue
                    historical = deltas.get(int(player["player_id"]))
                    if not historical:
                        continue
                    before = {stat: float(player[f"projected_{stat}"]) for stat in ["pts", "reb", "ast"]}
                    player.setdefault("base_projection", {
                        "pts": before["pts"], "reb": before["reb"], "ast": before["ast"],
                        "pra": float(player.get("projected_pra", sum(before.values()))),
                    })
                    for stat in ["pts", "reb", "ast"]:
                        cap = max(1.0, before[stat] * 0.15)
                        player[f"projected_{stat}"] = round(max(0.0, before[stat] + float(np.clip(historical["deltas"][stat], -cap, cap))), 1)
                    player["projected_pra"] = round(player["projected_pts"] + player["projected_reb"] + player["projected_ast"], 1)
                    player.setdefault("absence_adjustments", []).append({
                        "player_name": absent["player_name"], "status": "Out",
                        "deltas": historical["deltas"], "games_with": historical["games_with"],
                        "games_without": historical["games_without"],
                        "base_projection": player.get("base_projection", {}),
                        "adjusted_projection": {
                            "pts": player.get("projected_pts"), "reb": player.get("projected_reb"),
                            "ast": player.get("projected_ast"), "pra": player.get("projected_pra"),
                        },
                    })
                    adjustment_count += 1
                    adjustment_summary.append({
                        "game_id": str(game.game_id), "team": team_key,
                        "absent_player": absent["player_name"], "teammate": player["player_name"],
                        "deltas": historical["deltas"], "games_with": historical["games_with"],
                        "games_without": historical["games_without"],
                        "base_projection": player.get("base_projection", {}),
                        "adjusted_projection": {
                            "pts": player.get("projected_pts"), "reb": player.get("projected_reb"),
                            "ast": player.get("projected_ast"), "pra": player.get("projected_pra"),
                        },
                    })
        players.sort(key=lambda item: (item.get("projected_pra", 0), item.get("projected_pts", 0)), reverse=True)
        player_count += len(players)
        payload_games.append(
            {
                "game_id": game.game_id,
                "date": pd.Timestamp(game.game_date).strftime("%Y-%m-%d"),
                "time_et": None if pd.isna(game.game_time_et) else str(game.game_time_et),
                "home": game.home,
                "away": game.away,
                "home_name": names.get(str(game.home), str(game.home)),
                "away_name": names.get(str(game.away), str(game.away)),
                "players": players,
            }
        )

    saved_player_predictions = _persist_player_predictions(
        payload_games, _season_for(start), str(artifact.get("model_name") or artifact.get("model_version") or "ridge-player-current")
    )
    last_state = pd.to_datetime(player_state["last_game_date"]).max().normalize()
    team_state_date = pd.to_datetime(state["last_game_date"]).max().normalize()
    stale_days = max(0, (start - last_state).days)
    warning = None
    if stale_days > 7:
        warning = (
            f"La foto de jugadores es del {last_state.date()} ({stale_days} días). "
            "Las proyecciones no incorporan partidos posteriores ni lesiones."
        )
    metrics = artifact.get("metrics", {})
    return _ok(
        {
            "season": _season_for(start),
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "count": len(payload_games),
            "player_count": player_count,
            "supabase_saved_player_predictions": saved_player_predictions,
            "limit": limit,
            "player_state_date": last_state.strftime("%Y-%m-%d"),
            "team_state_date": team_state_date.strftime("%Y-%m-%d"),
            "teams_without_games": teams_without_games,
            "absence_adjustment": {
                "enabled": bool(confirmed_out) and not injury_meta.get("stale") and not injury_meta.get("warning"),
                "source": "ESPN", "source_updated_at": injury_meta.get("source_updated_at"),
                "stale": bool(injury_meta.get("stale")),
                "confirmed_out_count": sum(len(items) for items in confirmed_out.values()),
                "adjustment_count": adjustment_count, "adjustments": adjustment_summary,
                "note": "Ajuste conservador con al menos 3 partidos con y 3 sin el jugador ausente. Solo se aplica a estados Out confirmados por ESPN. El delta se reduce por tamaño de muestra y se limita al 15% de la proyección base."
            },
            "model_name": artifact.get("model_name"),
            "trained_through": artifact.get("trained_through"),
            "metrics": metrics.get("targets"),
            "pra_metrics": metrics.get("pra"),
            "validation": metrics.get("validation"),
            "warning": warning,
            "grade_note": (
                "Nivel A-D: confianza del modelo sobre PRA (1 - sigma/PRA). "
                "A 80-100%, B 65-80%, C 50-65%, D menos de 50%; no es una "
                "probabilidad de apuesta."
            ),
            "note": (
                "Proyecciones por partido con un modelo Ridge entrenado con "
                "game logs 2023-24 a 2026-27 y validado fuera de muestra en "
                "2025-26. Usan medias móviles, descanso, localía y contexto "
                "del rival; el contexto de equipo es la última foto disponible. "
                "Las bajas Out de ESPN pueden activar un ajuste histórico conservador "
                "cuando hay muestra suficiente; no sustituye una confirmación de alineación. "
                "No incorpora cuotas de props ni es consejo de apuestas."
            ),
            "games": payload_games,
        }
    )




def _espn_quarter_history(days: int = 14) -> dict[str, list[dict[str, Any]]]:
    """Recoge parciales por cuarto de partidos finalizados desde ESPN."""
    today = _et_today()
    dates = [today - pd.Timedelta(days=offset) for offset in range(1, days + 1)]

    def fetch_day(day: pd.Timestamp) -> list[dict[str, Any]]:
        url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
        try:
            response = httpx.get(
                url, params={"dates": day.strftime("%Y%m%d")},
                headers={"User-Agent": "Mozilla/5.0 (compatible; nba-ml/0.6)"},
                timeout=5.0, follow_redirects=True,
            )
            response.raise_for_status()
            events = response.json().get("events", [])
        except Exception:
            return []
        rows = []
        for event in events:
            competitions = event.get("competitions") or []
            if not competitions:
                continue
            competition = competitions[0]
            if not competition.get("status", {}).get("type", {}).get("completed"):
                continue
            competitors = competition.get("competitors") or []
            if len(competitors) != 2:
                continue
            parsed = []
            for item in competitors:
                team = _nba_abbreviation(item.get("team", {}).get("abbreviation"))
                splits = item.get("linescores") or []
                if len(splits) < 4:
                    continue
                try:
                    quarters = [float(part.get("value")) for part in splits[:4]]
                except (TypeError, ValueError):
                    continue
                if any(not math.isfinite(value) or value < 0 for value in quarters):
                    continue
                parsed.append({"team": team, "quarters": quarters})
            if len(parsed) == 2:
                for idx, item in enumerate(parsed):
                    rows.append({
                        "team": item["team"], "game_id": str(event.get("id")),
                        "quarters": item["quarters"], "against": parsed[1-idx]["quarters"]
                    })
        return rows

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=7) as pool:
        for batch in pool.map(fetch_day, dates):
            rows.extend(batch)
    output: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        output.setdefault(row["team"], []).append(row)
    return output


@app.get("/api/player-prop-distribution")
def player_prop_distribution(
    player_id: int = Query(..., ge=1),
    line: float = Query(20.5, ge=0, le=100),
    window: int = Query(20, ge=5, le=40),
) -> JSONResponse:
    """Probabilidades empíricas de puntos a partir de partidos reales recientes."""
    history = _player_history()
    if history.empty or "pts" not in history.columns:
        return _ok({"available": False, "reason": "No hay historial de puntos disponible."})
    rows = history[pd.to_numeric(history["player_id"], errors="coerce").eq(player_id)].copy()
    if "min" in rows.columns:
        rows = rows[pd.to_numeric(rows["min"], errors="coerce").fillna(0).gt(0)]
    rows = rows.sort_values(["game_date", "game_id"], ascending=False).head(window)
    values = pd.to_numeric(rows["pts"], errors="coerce").dropna().astype(float)
    if len(values) < 5:
        return _ok({"available": False, "sample": int(len(values)), "reason": "Se necesitan al menos 5 partidos con minutos y puntos registrados."})
    sample = int(len(values))
    hits = int((values >= line + 0.5).sum())
    p = hits / sample
    z = 1.281551565545
    denom = 1 + z*z/sample
    center = (p + z*z/(2*sample))/denom
    margin = z * math.sqrt((p*(1-p)/sample) + z*z/(4*sample*sample))/denom
    levels = sorted(set([max(0.5, round((float(values.mean())-5.5)*2)/2), max(0.5, round((float(values.mean())-2.5)*2)/2), round((float(values.mean())+0.5)*2)/2, round((float(values.mean())+3.5)*2)/2, round((float(values.mean())+6.5)*2)/2]))
    distributions = []
    for level in levels:
        count = int((values >= level + 0.5).sum())
        distributions.append({"line": level, "over": count/sample, "under": 1-count/sample, "hits": count, "sample": sample})
    return _ok({
        "available": True, "player_id": player_id, "line": line, "window": window,
        "sample": sample, "mean": round(float(values.mean()), 1),
        "median": round(float(values.median()), 1), "std": round(float(values.std(ddof=1)), 1),
        "over": p, "under": 1-p, "over_interval_80": [max(0, center-margin), min(1, center+margin)],
        "distribution": distributions,
        "note": "Frecuencias empíricas de la muestra reciente, no probabilidades calibradas ni garantía del próximo partido. Over cuenta puntos >= línea + 0,5."
    })




POSITION_CACHE: dict[str, Any] = {"at": 0.0, "players": {}}


def _espn_position_lookup() -> dict[str, str]:
    """Obtiene posiciones oficiales de los rosters ESPN y las cachea seis horas."""
    now = time.time()
    cached = POSITION_CACHE.get("players") or {}
    if cached and now - float(POSITION_CACHE.get("at") or 0) < 21600:
        return cached
    headers = {"User-Agent": "Mozilla/5.0 (compatible; nba-ml/0.3)", "Accept": "application/json"}
    try:
        response = httpx.get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams",
            params={"limit": 40}, headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True,
        )
        response.raise_for_status()
        data = response.json()
        teams = []
        for sport in data.get("sports", []):
            for league in sport.get("leagues", []):
                for item in league.get("teams", []):
                    team = item.get("team") or item
                    if team.get("id"):
                        teams.append(str(team["id"]))
        if not teams:
            raise ValueError("ESPN no devolvió equipos NBA")
        def fetch_roster(team_id: str) -> dict[str, str]:
            try:
                roster_response = httpx.get(
                    f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster",
                    headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True,
                )
                roster_response.raise_for_status()
                found: dict[str, str] = {}
                for athlete in roster_response.json().get("athletes", []):
                    entries = athlete.get("items", []) if isinstance(athlete, dict) and isinstance(athlete.get("items"), list) else [athlete]
                    for player in entries:
                        if not isinstance(player, dict) or not player.get("id"):
                            continue
                        raw_position = player.get("position") or {}
                        position = (
                            raw_position.get("abbreviation")
                            if isinstance(raw_position, dict)
                            else str(raw_position)
                        )
                        position = str(position or "").strip().upper()
                        if position not in {"G", "F", "C"} and isinstance(raw_position, dict):
                            position = str(raw_position.get("name") or "").strip().upper()
                        if position in {"GUARD", "GUARDS"}:
                            position = "G"
                        elif position in {"FORWARD", "FORWARDS"}:
                            position = "F"
                        elif position in {"CENTER", "CENTRE", "CENTERS", "CENTRES"}:
                            position = "C"
                        player_name = _name_key(
                            player.get("fullName") or player.get("displayName") or player.get("name")
                        )
                        if position and player_name:
                            found[player_name] = str(position).upper()
                return found
            except Exception:
                return {}
        positions: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=10) as pool:
            for found in pool.map(fetch_roster, teams):
                positions.update(found)
        if positions:
            POSITION_CACHE["players"] = positions
            POSITION_CACHE["at"] = now
            return positions
    except Exception:
        pass
    return cached


@app.get("/api/position-vs-opponent")
def position_vs_opponent(
    opponent: str = Query(..., min_length=2, max_length=3),
    position: str = Query(..., min_length=1, max_length=1),
    window: int = Query(10, ge=5, le=20),
) -> JSONResponse:
    """Puntos anotados por jugadores de una posición contra un rival en sus últimos N partidos."""
    position = position.upper()
    if position not in {"G", "F", "C"}:
        raise HTTPException(status_code=400, detail="Posición no válida. Usa G, F o C.")
    opponent_key = _nba_abbreviation(opponent)
    history = _player_history()
    if history.empty:
        return _ok({"available": False, "reason": "No hay historial reciente de partidos de jugadores."})
    rows = history.copy()
    current_season = _season_for(_et_today())
    if "season" in rows.columns:
        rows = rows[rows["season"].astype(str).eq(current_season)].copy()
    rows["opponent"] = rows["opponent"].map(_nba_abbreviation)
    rows = rows[rows["opponent"].eq(opponent_key)].copy()
    if rows.empty:
        return _ok({"available": False, "opponent": opponent_key, "reason": "No hay enfrentamientos registrados contra ese equipo."})
    rows["game_date"] = pd.to_datetime(rows["game_date"], errors="coerce")
    recent_games = rows[["game_id", "game_date"]].drop_duplicates("game_id").sort_values(
        ["game_date", "game_id"], ascending=False
    ).head(window)
    rows = rows[rows["game_id"].astype(str).isin(recent_games["game_id"].astype(str))].copy()
    positions = _espn_position_lookup()
    rows["player_id_num"] = pd.to_numeric(rows["player_id"], errors="coerce")
    rows["position"] = rows["player_name"].map(lambda value: positions.get(_name_key(value)))
    rows = rows[rows["position"].eq(position)].copy()
    if rows.empty:
        return _ok({
            "available": False, "opponent": opponent_key, "position": position,
            "games_checked": int(len(recent_games)),
            "reason": "No se encontraron jugadores de esa posición en la ventana seleccionada. Puede faltar información de roster.",
        })
    rows["pts"] = pd.to_numeric(rows["pts"], errors="coerce")
    rows["min"] = pd.to_numeric(rows["min"], errors="coerce")
    # Excluir actuaciones con menos de 10 minutos para evitar muestras marginales.
    rows = rows[rows["min"].ge(10) & rows["pts"].notna()].sort_values(
        ["game_date", "player_name"], ascending=[False, True]
    )
    if rows.empty:
        return _ok({
            "available": False, "opponent": opponent_key, "position": position,
            "games_checked": int(len(recent_games)), "minimum_minutes": 10,
            "reason": "No hay actuaciones de esa posición con al menos 10 minutos jugados en la ventana seleccionada.",
        })
    values = rows["pts"].astype(float)
    games = [{
        "player_id": int(row["player_id_num"]), "player_name": str(row["player_name"]),
        "team": str(row["team"]), "date": row["game_date"].strftime("%Y-%m-%d") if pd.notna(row["game_date"]) else None,
        "game_id": str(row["game_id"]), "matchup": str(row["matchup"]),
        "pts": int(row["pts"]), "min": round(float(row["min"]), 1),
    } for row in rows.to_dict(orient="records")]
    return _ok({
        "available": bool(games), "opponent": opponent_key, "position": position,
        "window": window, "season": current_season, "games_checked": int(len(recent_games)), "minimum_minutes": 10, "sample": len(games),
        "average": round(float(values.mean()), 1) if len(values) else None,
        "median": round(float(values.median()), 1) if len(values) else None,
        "max": int(values.max()) if len(values) else None, "players": games,
        "position_source": "ESPN roster",
        "note": "Solo se incluyen actuaciones con al menos 10 minutos jugados. Puntos reales de cada jugador en los últimos partidos del rival. ESPN publica actualmente las posiciones agrupadas como G (guards), F (forwards) y C (centers); no se infieren posiciones específicas como PG/SG/SF/PF.",
    })


@app.get("/api/player-matchup")
def player_matchup(
    player_id: int = Query(..., ge=1),
    opponent: str | None = None,
) -> JSONResponse:
    """Cruza historial H2H y datos de defensores directos del jugador."""
    history = _player_history()
    state = _player_state()
    selected = state[pd.to_numeric(state["player_id"], errors="coerce").eq(player_id)]
    if selected.empty:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en el estado actual.")
    team = str(selected.iloc[0]["team"]).upper()
    schedule = _schedule()
    today = _et_today()
    upcoming = schedule[
        schedule["status"].eq(1)
        & pd.to_datetime(schedule["game_date"]).dt.normalize().ge(today)
        & (schedule["home"].eq(team) | schedule["away"].eq(team))
    ].sort_values(["game_date", "game_time_et"])
    opp = _nba_abbreviation(opponent or (str(upcoming.iloc[0]["away"] if str(upcoming.iloc[0]["home"]) == team else upcoming.iloc[0]["home"]) if not upcoming.empty else ""))
    if not opp:
        return _ok({"available": False, "reason": "No se encontró próximo rival; selecciona uno manualmente."})
    rows = history[pd.to_numeric(history["player_id"], errors="coerce").eq(player_id)].copy()
    if "opponent" in rows.columns:
        rows = rows[rows["opponent"].map(_nba_abbreviation).eq(opp)]
    rows = rows.sort_values(["game_date", "game_id"], ascending=False)
    h2h = {"games": int(len(rows)), "pts": _mean_value(rows, "pts"), "reb": _mean_value(rows, "reb"), "ast": _mean_value(rows, "ast"), "min": _mean_value(rows, "min")}
    defenders = _player_defenders()
    direct = []
    if not defenders.empty and {"off_player_id", "def_team"}.issubset(defenders.columns):
        match = defenders[
            pd.to_numeric(defenders["off_player_id"], errors="coerce").eq(player_id)
            & defenders["def_team"].astype(str).str.upper().eq(opp)
        ].copy()
        for col in ["gp", "matchup_min", "player_pts", "matchup_ast", "matchup_blk", "matchup_fga", "matchup_fgm"]:
            if col in match.columns:
                match[col] = pd.to_numeric(match[col], errors="coerce").fillna(0)
        if not match.empty:
            grouped = match.groupby(["def_player_id", "def_player_name"], as_index=False).agg(
                gp=("gp", "sum"), minutes=("matchup_min", "sum"), pts=("player_pts", "sum"),
                ast=("matchup_ast", "sum"), blk=("matchup_blk", "sum"),
                fga=("matchup_fga", "sum"), fgm=("matchup_fgm", "sum")
            ).sort_values("minutes", ascending=False).head(5)
            direct = [{
                "defender_id": int(row.def_player_id), "defender": str(row.def_player_name),
                "games": int(row.gp), "minutes": round(float(row.minutes),1),
                "player_pts_per_game": round(float(row.pts)/max(1,float(row.gp)),1),
                "assists_per_game": round(float(row.ast)/max(1,float(row.gp)),1),
                "blocks_per_game": round(float(row.blk)/max(1,float(row.gp)),1),
                "fg_pct": round(float(row.fgm)/float(row.fga),3) if row.fga else None
            } for row in grouped.itertuples(index=False)]
    return _ok({
        "available": bool(h2h["games"] or direct), "player_id": player_id,
        "team": team, "opponent": opp, "h2h": h2h, "direct_defenders": direct,
        "sample_warning": "El H2H puede tener pocos partidos y el matchup directo solo incluye defensores registrados en el archivo de tracking.",
        "note": "Comparación descriptiva: no implica que un defensor vaya a marcar al jugador durante todo el partido."
    })


@app.get("/api/quarter-projection")
def quarter_projection(
    home: str = Query(..., min_length=2, max_length=4),
    away: str = Query(..., min_length=2, max_length=4),
    days: int = Query(14, ge=7, le=30),
) -> JSONResponse:
    """Proyecta parciales usando puntos por cuarto recientes de ESPN."""
    home_key, away_key = _nba_abbreviation(home), _nba_abbreviation(away)
    if home_key == away_key:
        raise HTTPException(status_code=400, detail="Los equipos deben ser distintos.")
    history = _espn_quarter_history(days)
    home_rows, away_rows = history.get(home_key, []), history.get(away_key, [])
    if len(home_rows) < 2 or len(away_rows) < 2:
        return _ok({
            "available": False, "home": home_key, "away": away_key,
            "home_games": len(home_rows), "away_games": len(away_rows),
            "reason": "ESPN no entregó al menos 2 partidos recientes con parciales completos por equipo."
        })
    def avg(rows: list[dict[str, Any]], field: str) -> list[float]:
        return [sum(row[field][idx] for row in rows)/len(rows) for idx in range(4)]
    home_for, away_for = avg(home_rows, "quarters"), avg(away_rows, "quarters")
    # Combina el ataque de cada equipo con los puntos que permite el rival.
    home_against, away_against = avg(home_rows, "against"), avg(away_rows, "against")
    home_q = [(home_for[i] + away_against[i])/2 for i in range(4)]
    away_q = [(away_for[i] + home_against[i])/2 for i in range(4)]
    quarters = [{
        "quarter": f"Q{i+1}", "home": round(home_q[i],1), "away": round(away_q[i],1),
        "total": round(home_q[i]+away_q[i],1)
    } for i in range(4)]
    return _ok({
        "available": True, "home": home_key, "away": away_key,
        "home_games": len(home_rows), "away_games": len(away_rows),
        "quarters": quarters,
        "home_total": round(sum(home_q),1), "away_total": round(sum(away_q),1),
        "game_total": round(sum(home_q)+sum(away_q),1),
        "source": "ESPN scoreboard · últimos partidos finalizados",
        "note": "Estimación experimental con promedios recientes de anotación y puntos permitidos por cuarto. No es un modelo entrenado por periodo; prórrogas y cambios de rotación pueden alterar el resultado."
    })


@app.get("/api/player-card")
def player_card(
    player_id: int = Query(..., ge=1),
    today: str | None = None,
) -> JSONResponse:
    """Ficha visual de un jugador: proyección, ultimos partidos y companeros."""
    artifact = _player_props()
    player_state = _player_state()
    team_state = _state()
    schedule = _schedule()
    history = _player_history()
    pergame = _players("2026-27", "pergame")
    bio = _player_bio()
    day = _today(today)

    state_rows = player_state[player_state["player_id"].astype(int).eq(player_id)]
    if state_rows.empty:
        raise HTTPException(
            status_code=404,
            detail=f"No hay estado de props para el jugador {player_id}",
        )
    state_row = state_rows.iloc[0]
    team = str(state_row["team"]).upper().strip()

    names = _team_names(team_state)
    team_ids = _team_ids(team_state)
    team_name = names.get(team, team)

    pg_rows = pergame[pergame["player_id"].astype(int).eq(player_id)]
    pg_row = pg_rows.iloc[0] if not pg_rows.empty else None
    player_history = history[
        history["player_id"].astype(int).eq(player_id)
    ].sort_values(["game_date", "game_id"], ascending=False)
    current_history = player_history[
        player_history["season"].astype(str).eq("2026-27")
    ]
    usage_sample = current_history if not current_history.empty else player_history
    usage = _mean_value(usage_sample, "usage")
    usage_gp = int(len(usage_sample))
    if pg_row is not None:
        gp = int(pg_row["gp"])
        season_fgm = _rounded(pg_row.get("fgm"), 3) or 0.0
        season_fga = _rounded(pg_row.get("fga"), 3) or 0.0
        season_fg3m = _rounded(pg_row.get("fg3m"), 3) or 0.0
        season_fta = _rounded(pg_row.get("fta"), 3) or 0.0
        season_pts = _rounded(pg_row.get("pts"), 3) or 0.0
        season_ts = (
            season_pts / (2 * (season_fga + 0.44 * season_fta))
            if season_fga or season_fta
            else None
        )
        season_efg = (
            (season_fgm + 0.5 * season_fg3m) / season_fga
            if season_fga
            else None
        )
        averages = {
            "min": _rounded(pg_row.get("min")),
            "pts": _rounded(pg_row.get("pts")),
            "reb": _rounded(pg_row.get("reb")),
            "ast": _rounded(pg_row.get("ast")),
            "pra": _rounded(pg_row.get("pra")),
            "stl": _rounded(pg_row.get("stl")),
            "blk": _rounded(pg_row.get("blk")),
            "fg3m": _rounded(pg_row.get("fg3m")),
            "fga": _rounded(pg_row.get("fga")),
            "fta": _rounded(pg_row.get("fta")),
            "tov": _rounded(pg_row.get("tov")),
            "fg_pct": _rounded(pg_row.get("fg_pct"), 3),
            "fg3_pct": _rounded(pg_row.get("fg3_pct"), 3),
            "ft_pct": _rounded(pg_row.get("ft_pct"), 3),
            "ts_pct": _rounded(season_ts, 3),
            "efg_pct": _rounded(season_efg, 3),
            "usage": usage,
        }
    else:
        gp = int(state_row["gp_season"])
        pts = _rounded(state_row.get("pts_roll10")) or 0.0
        reb = _rounded(state_row.get("reb_roll10")) or 0.0
        ast = _rounded(state_row.get("ast_roll10")) or 0.0
        averages = {
            "min": _rounded(state_row.get("min_roll10")),
            "pts": pts,
            "reb": reb,
            "ast": ast,
            "pra": round(pts + reb + ast, 1),
            "stl": None,
            "blk": None,
            "fg3m": None,
            "fga": None,
            "fta": None,
            "tov": None,
            "fg_pct": None,
            "fg3_pct": None,
            "ft_pct": None,
            "ts_pct": None,
            "efg_pct": None,
            "usage": usage,
        }

    efficiency = {
        "fg_pct": averages.get("fg_pct"),
        "fg3_pct": averages.get("fg3_pct"),
        "ft_pct": averages.get("ft_pct"),
        "ts_pct": averages.get("ts_pct"),
        "efg_pct": averages.get("efg_pct"),
        "usage": usage,
        "usage_gp": usage_gp,
        "fgm": _rounded(pg_row.get("fgm"), 3) if pg_row is not None else None,
        "fga": _rounded(pg_row.get("fga"), 3) if pg_row is not None else None,
        "fg3m": _rounded(pg_row.get("fg3m"), 3) if pg_row is not None else None,
        "fg3a": _rounded(pg_row.get("fg3a"), 3) if pg_row is not None else None,
        "ftm": _rounded(pg_row.get("ftm"), 3) if pg_row is not None else None,
        "fta": _rounded(pg_row.get("fta"), 3) if pg_row is not None else None,
    }

    dates = pd.to_datetime(schedule["game_date"]).dt.normalize()
    mask = (
        schedule["status"].eq(1)
        & dates.ge(day)
        & (schedule["home"].eq(team) | schedule["away"].eq(team))
    )
    team_games = schedule.loc[mask].sort_values(
        ["game_date", "game_time_et", "game_id"]
    )

    upcoming = None
    teammates: list[dict[str, Any]] = []
    if not team_games.empty:
        game = team_games.iloc[0]
        home = str(game["home"]).upper()
        away = str(game["away"]).upper()
        game_date = pd.Timestamp(game["game_date"])
        predictions = predict_player_props(
            artifact,
            player_state,
            team_state,
            home=home,
            away=away,
            game_date=game_date,
            limit=80,
        )
        projection = None
        found = next(
            (item for item in predictions if int(item["player_id"]) == player_id),
            None,
        )
        if found:
            projection = {
                "min": found.get("projected_min"),
                "pts": found.get("projected_pts"),
                "reb": found.get("projected_reb"),
                "ast": found.get("projected_ast"),
                "pra": found.get("projected_pra"),
            }
        teammates = [
            {
                **item,
                "team_logo_url": _team_logo_url(team_ids.get(str(item["team"]).upper())),
                "recent_pra": None,
            }
            for item in predictions
            if str(item["team"]).upper() == team
            and int(item["player_id"]) != player_id
        ][:5]
        upcoming = {
            "game_id": str(game["game_id"]),
            "date": game_date.strftime("%Y-%m-%d"),
            "time_et": None
            if pd.isna(game["game_time_et"])
            else str(game["game_time_et"]),
            "home": home,
            "away": away,
            "home_name": names.get(home, home),
            "away_name": names.get(away, away),
            "opponent": away if home == team else home,
            "opponent_logo_url": _team_logo_url(
                team_ids.get(away if home == team else home)
            ),
            "is_home": home == team,
            "projection": projection,
        }

    if not teammates:
        peers = player_state[
            player_state["team"].astype(str).str.upper().eq(team)
            & player_state["player_id"].astype(int).ne(player_id)
        ].sort_values("pra_roll5", ascending=False).head(5)
        teammates = [
            {
                "player_id": int(row.player_id),
                "player_name": str(row.player_name),
                "team": str(row.team).upper(),
                "projected_pra": None,
                "projected_pts": None,
                "recent_pra": _rounded(row.pra_roll5),
                "headshot_url": (
                    "https://cdn.nba.com/headshots/nba/latest/260x190/"
                    f"{int(row.player_id)}.png"
                ),
                "team_logo_url": _team_logo_url(team_ids.get(team)),
            }
            for row in peers.itertuples(index=False)
        ]

    games = [
        _history_game_payload(row, team_ids)
        for row in player_history.head(15).itertuples(index=False)
    ]

    h2h = None
    likely_defender = None
    defenders: list[dict[str, Any]] = []
    if upcoming:
        opponent = str(upcoming["opponent"]).upper().strip()
        # El campo opponent de algunos game logs puede venir vacío o con
        # el nombre completo del equipo. Normalizamos códigos y usamos matchup
        # como respaldo para no perder enfrentamientos históricos válidos.
        opponent_names = {
            str(code).upper(): str(name).upper()
            for code, name in names.items()
        }
        name_to_code = {name: code for code, name in opponent_names.items()}

        def normalize_h2h_team(value: Any) -> str:
            raw = str(value or "").upper().strip()
            # Los game logs de ESPN usan abreviaturas distintas para NYK,
            # GSW, NOP, SAS y WAS. La agenda de la app usa códigos NBA.
            named = name_to_code.get(raw, raw)
            return _nba_abbreviation(named)

        history_opponents = player_history["opponent"].map(normalize_h2h_team)
        h2h_mask = history_opponents.eq(opponent)
        if "matchup" in player_history.columns:
            matchup = player_history["matchup"].astype(str).str.upper().str.strip()
            # Extraemos códigos aunque ESPN cambie el separador o agregue texto.
            matchup_mask = matchup.apply(
                lambda value: opponent
                in [
                    normalize_h2h_team(token)
                    for token in re.findall(r"[A-Z]{2,4}", value)
                ]
            )
            h2h_mask |= matchup_mask
        h2h_rows = player_history.loc[h2h_mask].sort_values(
            ["game_date", "game_id"], ascending=False
        )
        h2h_shooting = _shooting_from_box(h2h_rows)
        h2h_games = int(len(h2h_rows))
        wins = int(
            h2h_rows["wl"].astype(str).str.upper().eq("W").sum()
        ) if h2h_games else 0
        losses = int(
            h2h_rows["wl"].astype(str).str.upper().eq("L").sum()
        ) if h2h_games else 0
        h2h = {
            "opponent": opponent,
            "opponent_name": names.get(opponent, opponent),
            "opponent_logo_url": upcoming.get("opponent_logo_url"),
            "is_home": upcoming.get("is_home"),
            "games": h2h_games,
            "wins": wins,
            "losses": losses,
            "sample_size": int(len(player_history)),
            "averages": {
                "min": _mean_value(h2h_rows, "min"),
                "pts": _mean_value(h2h_rows, "pts"),
                "reb": _mean_value(h2h_rows, "reb"),
                "ast": _mean_value(h2h_rows, "ast"),
                "pra": _mean_value(h2h_rows, "pra"),
                "usage": _mean_value(h2h_rows, "usage"),
                "fg_pct": h2h_shooting["fg_pct"],
                "fg3_pct": h2h_shooting["fg3_pct"],
                "ft_pct": h2h_shooting["ft_pct"],
                "ts_pct": h2h_shooting["ts_pct"],
            },
            "meetings": [
                _history_game_payload(row, team_ids)
                for row in h2h_rows.head(5).itertuples(index=False)
            ],
        }

        defender_groups = pd.DataFrame()
        defender_frame = _player_defenders()
        if not defender_frame.empty:
            defender_rows = defender_frame[
                defender_frame["off_player_id"].astype(int).eq(player_id)
            ].copy()
            if not defender_rows.empty:
                for column in [
                    "gp",
                    "matchup_min",
                    "player_pts",
                    "matchup_ast",
                    "matchup_tov",
                    "matchup_blk",
                    "matchup_fgm",
                    "matchup_fga",
                    "matchup_fg3m",
                    "matchup_fg3a",
                    "matchup_ftm",
                    "matchup_fta",
                ]:
                    defender_rows[column] = pd.to_numeric(
                        defender_rows[column], errors="coerce"
                    ).fillna(0)
                defender_groups = (
                    defender_rows.groupby(
                        ["def_player_id", "def_player_name"], as_index=False
                    )
                    .agg(
                        team=("def_team", "first"),
                        gp=("gp", "sum"),
                        matchup_min=("matchup_min", "sum"),
                        player_pts=("player_pts", "sum"),
                        matchup_ast=("matchup_ast", "sum"),
                        matchup_tov=("matchup_tov", "sum"),
                        matchup_blk=("matchup_blk", "sum"),
                        matchup_fgm=("matchup_fgm", "sum"),
                        matchup_fga=("matchup_fga", "sum"),
                        matchup_fg3m=("matchup_fg3m", "sum"),
                        matchup_fg3a=("matchup_fg3a", "sum"),
                        matchup_ftm=("matchup_ftm", "sum"),
                        matchup_fta=("matchup_fta", "sum"),
                    )
                    .sort_values("matchup_min", ascending=False)
                )
                grouped = defender_groups.head(5)
                for row in grouped.itertuples(index=False):
                    def_team = None if pd.isna(row.team) else str(row.team).upper()
                    fga = float(row.matchup_fga)
                    fg3a = float(row.matchup_fg3a)
                    fta = float(row.matchup_fta)
                    gp_value = max(1.0, float(row.gp))
                    defenders.append(
                        {
                            "player_id": int(row.def_player_id),
                            "player_name": str(row.def_player_name),
                            "team": def_team,
                            "team_name": names.get(def_team, def_team)
                            if def_team
                            else None,
                            "team_logo_url": _team_logo_url(
                                team_ids.get(def_team)
                            )
                            if def_team
                            else None,
                            "headshot_url": (
                                "https://cdn.nba.com/headshots/nba/latest/260x190/"
                                f"{int(row.def_player_id)}.png"
                            ),
                            "gp": int(row.gp),
                            "matchup_min": _rounded(row.matchup_min, 1),
                            "matchup_min_pg": _rounded(
                                row.matchup_min / gp_value, 1
                            ),
                            "player_pts": _rounded(row.player_pts, 1),
                            "player_pts_pg": _rounded(
                                row.player_pts / gp_value, 1
                            ),
                            "fg_pct": _rounded(
                                row.matchup_fgm / fga, 3
                            )
                            if fga
                            else None,
                            "fg3_pct": _rounded(
                                row.matchup_fg3m / fg3a, 3
                            )
                            if fg3a
                            else None,
                            "ft_pct": _rounded(
                                row.matchup_ftm / fta, 3
                            )
                            if fta
                            else None,
                            "is_next_opponent": def_team == opponent,
                        }
                    )

        likely_defender = _likely_defender_payload(
            player_id,
            opponent,
            defender_groups,
            pergame,
            pg_row,
            names,
            team_ids,
            bio,
        )

    last_state = pd.to_datetime(player_state["last_game_date"]).max().normalize()
    position_lookup = _espn_position_lookup()
    player_position = position_lookup.get(_name_key(str(state_row["player_name"])))
    player = {
        "player_id": player_id,
        "player_name": str(state_row["player_name"]),
        "team": team,
        "team_name": team_name,
        "position": player_position,
        "team_logo_url": _team_logo_url(team_ids.get(team)),
        "headshot_url": (
            "https://cdn.nba.com/headshots/nba/latest/260x190/"
            f"{player_id}.png"
        ),
        "season": "2026-27",
        "gp": gp,
        "averages": averages,
    }
    return _ok(
        {
            "season": "2026-27",
            "player": player,
            "efficiency": efficiency,
            "upcoming": upcoming,
            "h2h": h2h,
            "likely_defender": likely_defender,
            "defenders": defenders,
            "games": games,
            "teammates": teammates,
            "model_name": artifact.get("model_name"),
            "player_state_date": last_state.strftime("%Y-%m-%d"),
            "note": (
                "Las barras verdes superan la línea y las rojas no. La fila "
                "PROX. es una proyección del modelo; el resto son partidos "
                "reales. El H2H y los defensores usan la muestra reciente; no "
                "son una asignacion defensiva para el proximo partido. No "
                "incluye lesiones, alineaciones ni cuotas de props; no es "
                "consejo de apuestas."
            ),
        }
    )


@app.get("/api/results")
def results(
    season: str = "2025-26",
    line: float = Query(225.5, ge=100, le=350),
    limit: int = Query(25, ge=1, le=200),
    team: str | None = None,
    today: str | None = None,
    live: bool = False,
    date_from: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    date_to: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    evaluation_window: int = Query(200, ge=0, le=200),
) -> JSONResponse:
    artifact = _artifact()
    day = _today(today)
    live_updated = None
    names = _team_names(_state())

    if season == "2025-26":
        frame = _test_predictions()
        source = "Predicciones fuera de muestra de 2025-26"
    elif season == _season_for(day):
        schedule = _schedule()
        if live:
            schedule, live_updated = _merge_live(schedule, _live_dates(today))
        finals = schedule[
            schedule["status"].eq(3) & schedule["total_points"].notna()
        ].copy()
        state = _state()
        rows: list[dict[str, Any]] = []
        for game in finals.itertuples(index=False):
            try:
                result = predict_game(
                    artifact,
                    state,
                    home=game.home,
                    away=game.away,
                    as_of=pd.Timestamp(game.game_date),
                    line=line,
                    warn_stale=False,
                )
            except ValueError:
                continue
            home_name = names.get(str(game.home), str(game.home))
            away_name = names.get(str(game.away), str(game.away))
            actual_margin = float(game.home_score) - float(game.away_score)
            predicted_margin = result.get("predicted_margin")
            handicap_info = _handicap_fields(result, home_name, away_name, None)
            rows.append(
                {
                    "game_id": str(game.game_id),
                    "game_date": pd.Timestamp(game.game_date),
                    "home_team": game.home,
                    "away_team": game.away,
                    "home_name": home_name,
                    "away_name": away_name,
                    "home_score": float(game.home_score),
                    "away_score": float(game.away_score),
                    "total_points": float(game.total_points),
                    "predicted_total": float(result["predicted_total"]),
                    "predicted_margin": predicted_margin,
                    "actual_margin": actual_margin,
                    "margin_error": (
                        float(predicted_margin) - actual_margin
                        if predicted_margin is not None
                        else None
                    ),
                    "possible_winner": handicap_info["possible_winner"],
                    "model_handicap": handicap_info["model_handicap"],
                    "actual_winner": home_name if actual_margin >= 0 else away_name,
                }
            )
        frame = pd.DataFrame(rows)
        source = f"Partidos finalizados de {season}"
        if live_updated:
            source += " · resultados en vivo"
    else:
        raise HTTPException(
            status_code=404, detail=f"Temporada no disponible: {season}"
        )

    if frame.empty:
        return _ok(
            {
                "season": season,
                "source": source,
                "line": line,
                "count": 0,
                "summary": summarize_results(
                    pd.DataFrame(columns=["total_points", "predicted_total", "hit"])
                ),
                "games": [],
                "live_updated": live_updated,
            }
        )

    frame = add_over_under(frame, line, artifact["residuals"])
    if team:
        selected = [item.strip().upper() for item in team.split(",") if item.strip()]
        if selected:
            frame = frame[
                frame["home_team"].isin(selected) | frame["away_team"].isin(selected)
            ]

    if date_from:
        start_date = pd.Timestamp(date_from)
        frame = frame[pd.to_datetime(frame["game_date"]).dt.date >= start_date.date()]
    if date_to:
        end_date = pd.Timestamp(date_to)
        frame = frame[pd.to_datetime(frame["game_date"]).dt.date <= end_date.date()]
    if date_from and date_to and pd.Timestamp(date_from) > pd.Timestamp(date_to):
        raise HTTPException(status_code=422, detail="La fecha inicial no puede ser posterior a la fecha final.")

    settled_predictions = _settle_persisted_predictions(frame)
    summary = summarize_results(frame)
    ordered = frame.sort_values("game_date", ascending=False)
    evaluation_frame = ordered if evaluation_window == 0 else ordered.head(evaluation_window)
    evaluation_summary = summarize_results(evaluation_frame)
    probability_bins = [
        ("0–50 %", 0.0, 0.50),
        ("50–55 %", 0.50, 0.55),
        ("55–60 %", 0.55, 0.60),
        ("60–65 %", 0.60, 0.65),
        ("65–70 %", 0.65, 0.70),
        ("70–80 %", 0.70, 0.80),
        ("80–100 %", 0.80, 1.0000001),
    ]
    calibration = []
    probability_frame = evaluation_frame.dropna(
        subset=["probability_over", "actual_result"]
    )
    for label, lower, upper in probability_bins:
        bucket = probability_frame[
            probability_frame["probability_over"].ge(lower)
            & probability_frame["probability_over"].lt(upper)
        ]
        if bucket.empty:
            calibration.append({
                "range": label, "n": 0, "mean_probability": None,
                "observed_over_rate": None, "calibration_gap": None, "brier": None,
            })
            continue
        outcomes = bucket["actual_result"].eq("OVER").astype(float)
        mean_probability = float(bucket["probability_over"].mean())
        observed_rate = float(outcomes.mean())
        calibration.append({
            "range": label,
            "n": int(len(bucket)),
            "mean_probability": mean_probability,
            "observed_over_rate": observed_rate,
            "calibration_gap": observed_rate - mean_probability,
            "brier": float(np.mean((bucket["probability_over"] - outcomes) ** 2)),
        })
    extreme_rows = evaluation_frame.assign(
        absolute_error=(evaluation_frame["predicted_total"] - evaluation_frame["total_points"]).abs()
    ).nlargest(5, "absolute_error")
    error_extremes = [
        {
            "game_date": pd.Timestamp(row.game_date).strftime("%Y-%m-%d"),
            "matchup": f"{row.away_team} @ {row.home_team}",
            "predicted_total": float(row.predicted_total),
            "actual_total": float(row.total_points),
            "error": float(row.predicted_total - row.total_points),
            "absolute_error": float(row.absolute_error),
        }
        for row in extreme_rows.itertuples(index=False)
    ]
    evaluation = {
        "window": int(len(evaluation_frame)),
        "requested_window": evaluation_window,
        "summary": evaluation_summary,
        "calibration": calibration,
        "error_extremes": error_extremes,
    }
    view = ordered.head(limit)
    games: list[dict[str, Any]] = []
    for row in view.itertuples(index=False):
        hit = None if pd.isna(row.hit) else int(float(row.hit) == 1.0)
        raw_home_name = getattr(row, "home_name", None)
        raw_away_name = getattr(row, "away_name", None)
        home_name = (
            str(raw_home_name)
            if raw_home_name is not None and not pd.isna(raw_home_name)
            else names.get(str(row.home_team), str(row.home_team))
        )
        away_name = (
            str(raw_away_name)
            if raw_away_name is not None and not pd.isna(raw_away_name)
            else names.get(str(row.away_team), str(row.away_team))
        )

        predicted_margin = getattr(row, "predicted_margin", None)
        if predicted_margin is not None and not pd.isna(predicted_margin):
            predicted_margin = float(predicted_margin)
            favorite = home_name if predicted_margin >= 0 else away_name
            handicap_line = round(abs(predicted_margin) * 2) / 2
            model_handicap = (
                f"{favorite} -{handicap_line:.1f}"
                if handicap_line >= 0.5
                else "Pick'em"
            )
            possible_winner = favorite
        else:
            predicted_margin = None
            model_handicap = getattr(row, "model_handicap", None)
            possible_winner = getattr(row, "possible_winner", None)

        actual_margin = getattr(row, "actual_margin", None)
        if actual_margin is not None and not pd.isna(actual_margin):
            actual_margin = float(actual_margin)
        else:
            actual_margin = None

        margin_error = getattr(row, "margin_error", None)
        if (
            margin_error is None
            and predicted_margin is not None
            and actual_margin is not None
        ):
            margin_error = predicted_margin - actual_margin
        if margin_error is not None and not pd.isna(margin_error):
            margin_error = float(margin_error)
        else:
            margin_error = None

        actual_winner = getattr(row, "actual_winner", None)
        if not actual_winner and actual_margin is not None:
            actual_winner = home_name if actual_margin >= 0 else away_name

        games.append(
            {
                "game_date": pd.Timestamp(row.game_date).strftime("%Y-%m-%d"),
                "home_team": row.home_team,
                "away_team": row.away_team,
                "home_score": getattr(row, "home_score", getattr(row, "home_pts", None)),
                "away_score": getattr(row, "away_score", getattr(row, "away_pts", None)),
                "total_points": row.total_points,
                "predicted_total": row.predicted_total,
                "error": float(row.predicted_total) - float(row.total_points),
                "line": line,
                "probability_over": row.probability_over,
                "actual_result": row.actual_result,
                "model_lean": row.model_lean,
                "hit": hit,
                "home_name": home_name,
                "away_name": away_name,
                "predicted_margin": predicted_margin,
                "actual_margin": actual_margin,
                "margin_error": margin_error,
                "possible_winner": possible_winner,
                "model_handicap": model_handicap,
                "actual_winner": actual_winner,
            }
        )

    return _ok(
        {
            "season": season,
            "source": source,
            "line": line,
            "count": int(len(frame)),
            "summary": summary,
            "evaluation": evaluation,
            "games": games,
            "live_updated": live_updated,
            "supabase_settled_predictions": settled_predictions,
            "caveat": (
                "La línea es la referencia introducida por el usuario. nba_api no "
                "proporciona líneas históricas de casas de apuestas, asi que esto "
                "no evalua el cierre real ni una rentabilidad de apuestas."
            ),
        }
    )




# ---------------------------------------------------------------------------
# Live player scoring feed (ESPN). Independent from the prediction pipeline.
# ---------------------------------------------------------------------------

@app.get("/api/live/games")
def live_scoring_games() -> JSONResponse:
    """Returns ESPN event IDs for games currently in progress."""
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    try:
        response = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; nba-totals/1.0)", "Accept": "application/json"},
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        events = response.json().get("events", [])
    except Exception as error:
        return _ok({"games": [], "warning": f"No se pudo consultar el marcador en vivo: {error}"})

    games = []
    for event in events:
        competitions = event.get("competitions") or []
        if not competitions:
            continue
        competition = competitions[0]
        status = (event.get("status") or {}).get("type") or {}
        if status.get("state") != "in":
            continue
        competitors = competition.get("competitors") or []
        home = next((item for item in competitors if item.get("homeAway") == "home"), {})
        away = next((item for item in competitors if item.get("homeAway") == "away"), {})
        games.append({
            "event_id": str(event.get("id") or ""),
            "name": event.get("name") or event.get("shortName") or "Partido NBA",
            "status": status.get("shortDetail") or status.get("detail") or "En vivo",
            "home_team": (home.get("team") or {}).get("abbreviation", ""),
            "away_team": (away.get("team") or {}).get("abbreviation", ""),
            "home_score": home.get("score"),
            "away_score": away.get("score"),
        })
    return _ok({"games": games})


@app.get("/api/live/plays")
def live_scoring_plays(event_id: str = Query(..., min_length=5, max_length=20)) -> JSONResponse:
    """Proxies ESPN's play-by-play feed for a single live game."""
    url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
    try:
        response = httpx.get(
            url,
            params={"event": event_id},
            headers={"User-Agent": "Mozilla/5.0 (compatible; nba-totals/1.0)", "Accept": "application/json"},
            timeout=LIVE_TIMEOUT,
            follow_redirects=True,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as error:
        return _ok({"event_id": event_id, "plays": [], "warning": f"No se pudo consultar el relato del partido: {error}"})

    plays = payload.get("plays") or (payload.get("gameInfo") or {}).get("plays") or []
    output = []
    for play in plays:
        if not isinstance(play, dict) or not play.get("scoringPlay"):
            continue
        participants = []
        for participant in play.get("participants") or []:
            athlete = participant.get("athlete") or {}
            athlete_id = athlete.get("id") or participant.get("athleteId")
            if not athlete_id:
                continue
            role = participant.get("type")
            if isinstance(role, dict):
                role = role.get("text") or role.get("name") or role.get("abbreviation")
            participants.append({
                "player_id": str(athlete_id),
                "player_name": athlete.get("displayName") or athlete.get("fullName") or "",
                "role": str(role or ""),
            })
        output.append({
            "id": str(play.get("id") or ""),
            "text": play.get("text") or "",
            "score_value": play.get("scoreValue"),
            "home_score": play.get("homeScore"),
            "away_score": play.get("awayScore"),
            "clock": (play.get("clock") or {}).get("displayValue") if isinstance(play.get("clock"), dict) else play.get("clock"),
            "period": (play.get("period") or {}).get("number") if isinstance(play.get("period"), dict) else play.get("period"),
            "team": (play.get("team") or {}).get("abbreviation") if isinstance(play.get("team"), dict) else play.get("team"),
            "participants": participants,
        })
    return _ok({"event_id": event_id, "plays": output})


@app.get("/api/live/player-stats")
def live_player_stats(player_id: int = Query(..., ge=1)) -> JSONResponse:
    """Estadísticas ESPN en vivo y escenarios de producción restantes del jugador."""
    player_state = _player_state()
    player_rows = player_state[
        pd.to_numeric(player_state["player_id"], errors="coerce").eq(player_id)
    ]
    if player_rows.empty:
        raise HTTPException(status_code=404, detail="Jugador no disponible en el estado actual.")
    player_row = player_rows.iloc[0]
    team = str(player_row.get("team") or "").upper().strip()
    player_name = str(player_row.get("player_name") or "")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; nba-totals/1.0)",
        "Accept": "application/json",
    }
    scoreboard_url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    try:
        response = httpx.get(scoreboard_url, headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True)
        response.raise_for_status()
        events = response.json().get("events") or []
    except Exception as error:
        return _ok({"available": False, "player_id": player_id, "warning": f"No se pudo consultar ESPN: {error}"})

    def _live_team_key(value: Any) -> str:
        code = str(value or "").upper().strip()
        return {"GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA", "WSH": "WAS"}.get(code, code)

    event = None
    for candidate in events:
        status = candidate.get("status") or {}
        status_type = status.get("type") or {}
        if status_type.get("state") != "in":
            continue
        competition = (candidate.get("competitions") or [{}])[0]
        competitors = competition.get("competitors") or []
        if any(
            _live_team_key((item.get("team") or {}).get("abbreviation")) == team
            for item in competitors
        ):
            event = candidate
            break
    if event is None:
        return _ok({"available": False, "player_id": player_id, "player_name": player_name, "message": "El jugador no tiene un partido en vivo en este momento."})

    event_id = str(event.get("id") or "")
    summary_url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
    try:
        response = httpx.get(summary_url, params={"event": event_id}, headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True)
        response.raise_for_status()
        summary = response.json()
    except Exception as error:
        return _ok({"available": False, "player_id": player_id, "warning": f"No se pudo consultar el boxscore: {error}"})

    def _live_name_key(value: Any) -> str:
        normalized = unicodedata.normalize("NFKD", str(value or ""))
        return re.sub(r"[^a-z0-9]", "", normalized.encode("ascii", "ignore").decode("ascii").lower())

    found = None
    for team_block in (summary.get("boxscore") or {}).get("players") or []:
        block_team = _live_team_key((team_block.get("team") or {}).get("abbreviation"))
        if block_team != team:
            continue
        statistics = (team_block.get("statistics") or [{}])[0]
        keys = statistics.get("keys") or []
        for athlete in statistics.get("athletes") or []:
            athlete_info = athlete.get("athlete") or {}
            athlete_name = athlete_info.get("displayName") or athlete_info.get("fullName") or ""
            if _live_name_key(athlete_name) != _live_name_key(player_name):
                continue
            found = {
                "name": athlete_name,
                "did_not_play": bool(athlete.get("didNotPlay")),
                "reason": athlete.get("reason") or "",
                "stats": dict(zip(keys, athlete.get("stats") or [])),
            }
            break
        if found:
            break
    if not found:
        return _ok({"available": False, "player_id": player_id, "player_name": player_name, "game": event.get("shortName"), "message": "ESPN aún no publica estadísticas individuales para este jugador."})

    raw = found["stats"]
    def _stat_number(key: str) -> float:
        value = raw.get(key)
        try:
            return float(str(value or "0").replace(",", "").strip())
        except (TypeError, ValueError):
            return 0.0

    raw_minutes = str(raw.get("minutes") or "0").strip()
    if ":" in raw_minutes:
        minute_parts = raw_minutes.split(":", 1)
        played_minutes = float(minute_parts[0] or 0) + float(minute_parts[1] or 0) / 60
    else:
        played_minutes = _stat_number("minutes")
    three_point_pair = str(raw.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted") or "0-0").split("-", 1)
    current = {
        "min": round(played_minutes, 1),
        "pts": _stat_number("points"),
        "reb": _stat_number("rebounds"),
        "ast": _stat_number("assists"),
        "stl": _stat_number("steals"),
        "blk": _stat_number("blocks"),
        "tov": _stat_number("turnovers"),
        "fg3m": float(three_point_pair[0]) if three_point_pair else 0.0,
    }
    current["pra"] = current["pts"] + current["reb"] + current["ast"]

    status = event.get("status") or {}
    period = int(status.get("period") or 1)
    clock = str(status.get("displayClock") or "")
    clock_match = re.search(r"(\d{1,2}):(\d{2})", clock)
    clock_minutes = (int(clock_match.group(1)) + int(clock_match.group(2)) / 60) if clock_match else 0.0
    period_length = 12.0
    periods_remaining = max(0, 4 - period)
    if period > 4:
        period_length = 5.0
        periods_remaining = 0
    game_minutes_remaining = max(0.0, periods_remaining * 12.0 + clock_minutes)
    if period > 4:
        game_minutes_remaining = max(0.0, clock_minutes)

    def _positive(row: pd.Series, key: str) -> float | None:
        try:
            value = float(row.get(key))
            return value if np.isfinite(value) and value > 0 else None
        except (TypeError, ValueError):
            return None

    season = _players("2026-27", "pergame")
    season_rows = season[pd.to_numeric(season["player_id"], errors="coerce").eq(player_id)]
    season_row = season_rows.iloc[0] if not season_rows.empty else pd.Series(dtype=float)
    season_min = _positive(season_row, "min") or _positive(player_row, "min_roll10") or 30.0
    roll5_min = _positive(player_row, "min_roll5") or season_min
    roll10_min = _positive(player_row, "min_roll10") or season_min
    target_minutes = float(np.clip(0.50 * roll5_min + 0.30 * roll10_min + 0.20 * season_min, 8, 48))
    expected_remaining = min(max(0.0, target_minutes - played_minutes), game_minutes_remaining)
    low_remaining = min(game_minutes_remaining, expected_remaining * 0.60)
    high_remaining = min(game_minutes_remaining, max(expected_remaining * 1.40, expected_remaining + 2.0))

    rates = {}
    for key, rate_key, season_key in (
        ("pts", "pts_per_min_roll5", "pts"),
        ("reb", "reb_per_min_roll5", "reb"),
        ("ast", "ast_per_min_roll5", "ast"),
    ):
        rate = _positive(player_row, rate_key)
        if rate is None:
            avg = _positive(season_row, season_key) or 0.0
            rate = avg / max(season_min, 1.0)
        rates[key] = max(0.0, float(rate))
    rates["pra"] = rates["pts"] + rates["reb"] + rates["ast"]

    def _scenario(remaining: float) -> dict[str, float]:
        result = {"min": round(played_minutes + remaining, 1)}
        for key in ("pts", "reb", "ast", "pra"):
            result[key] = round(current[key] + remaining * rates[key], 1)
        return result

    competition = (event.get("competitions") or [{}])[0]
    competitors = competition.get("competitors") or []
    home = next((item for item in competitors if item.get("homeAway") == "home"), {})
    away = next((item for item in competitors if item.get("homeAway") == "away"), {})
    return _ok({
        "available": True,
        "source": "ESPN boxscore",
        "updated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "player": {"player_id": player_id, "player_name": player_name, "team": team},
        "game": {
            "event_id": event_id,
            "name": event.get("shortName") or event.get("name") or "",
            "home": (home.get("team") or {}).get("abbreviation", ""),
            "away": (away.get("team") or {}).get("abbreviation", ""),
            "home_score": int(float(home.get("score") or 0)),
            "away_score": int(float(away.get("score") or 0)),
            "period": period,
            "clock": clock,
            "status": (status.get("type") or {}).get("shortDetail") or "",
        },
        "current": current,
        "minutes": {
            "target": round(target_minutes, 1),
            "remaining_low": round(low_remaining, 1),
            "remaining_expected": round(expected_remaining, 1),
            "remaining_high": round(high_remaining, 1),
            "game_remaining": round(game_minutes_remaining, 1),
            "court_status": "No informado por el boxscore de ESPN",
            "rotation_note": (
                "La proyección central estima poca participación adicional según sus minutos habituales."
                if expected_remaining < 1.0
                else "Participación restante estimada según minutos recientes y de temporada."
            ),
        },
        "scenarios": {
            "conservative": _scenario(low_remaining),
            "expected": _scenario(expected_remaining),
            "optimistic": _scenario(high_remaining),
        },
        "rates_per_minute": {key: round(value, 4) for key, value in rates.items()},
        "pregame_baseline": {
            "min": round(season_min, 1),
            "pts": round(_positive(season_row, "pts") or 0.0, 1),
            "reb": round(_positive(season_row, "reb") or 0.0, 1),
            "ast": round(_positive(season_row, "ast") or 0.0, 1),
        },
        "warning": "Los escenarios son estimaciones, no estadísticas oficiales ni probabilidades calibradas. ESPN no expone de forma fiable si el jugador está actualmente en cancha.",
    })




# ESPN NBA box scores for completed games. Cached only in process memory.
# ---------------------------------------------------------------------------

RESULT_SCORERS_CACHE_SECONDS = 300
RESULT_SCORERS_CACHE: dict[str, Any] = {}


@app.get("/api/results/scorers")
def results_scorers(
    date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    away: str = Query(..., min_length=2, max_length=4),
    home: str = Query(..., min_length=2, max_length=4),
) -> JSONResponse:
    """Return both teams' player box scores for a final game, without DB persistence."""
    cache_key = f"{date}:{away.upper()}:{home.upper()}"
    now = time.time()
    cached = RESULT_SCORERS_CACHE.get(cache_key)
    if cached and now - cached.get("_cached_at", 0) < RESULT_SCORERS_CACHE_SECONDS:
        return _ok({k: v for k, v in cached.items() if k != "_cached_at"})

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; nba-totals/1.0)",
        "Accept": "application/json",
    }
    aliases = {"GSW": "GS", "NOP": "NO", "NYK": "NY", "SAS": "SA", "UTA": "UTAH", "WAS": "WSH"}
    def team_key(value: Any) -> str:
        code = str(value or "").upper().strip()
        return {"GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA", "WSH": "WAS"}.get(code, code)

    try:
        scoreboard = httpx.get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
            params={"dates": pd.Timestamp(date).strftime("%Y%m%d")},
            headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True,
        )
        scoreboard.raise_for_status()
        events = scoreboard.json().get("events") or []
        event = None
        for candidate in events:
            competition = (candidate.get("competitions") or [{}])[0]
            competitors = competition.get("competitors") or []
            codes = {team_key((item.get("team") or {}).get("abbreviation")) for item in competitors}
            status = (candidate.get("status") or {}).get("type") or {}
            if team_key(away) in codes and team_key(home) in codes and status.get("state") == "post":
                event = candidate
                break
        if event is None:
            return _ok({"available": False, "teams": [], "message": "ESPN no encontró el box score final de este partido."})

        response = httpx.get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            params={"event": str(event.get("id") or "")},
            headers=headers, timeout=LIVE_TIMEOUT, follow_redirects=True,
        )
        response.raise_for_status()
        summary = response.json()
        team_blocks = (summary.get("boxscore") or {}).get("players") or []
        result_teams = []
        for block in team_blocks:
            team = block.get("team") or {}
            statistics = (block.get("statistics") or [{}])[0]
            keys = statistics.get("keys") or []
            players = []
            for athlete in statistics.get("athletes") or []:
                info = athlete.get("athlete") or {}
                raw = dict(zip(keys, athlete.get("stats") or []))
                def stat(*names: str, default: Any = "0") -> Any:
                    return next((raw[name] for name in names if name in raw), default)
                players.append({
                    "name": info.get("displayName") or info.get("fullName") or "Jugador",
                    "min": stat("minutes", "min", default="—"),
                    "pts": stat("points", "pts"),
                    "reb": stat("rebounds", "reb"),
                    "ast": stat("assists", "ast"),
                    "stl": stat("steals", "stl"),
                    "blk": stat("blocks", "blk"),
                    "did_not_play": bool(athlete.get("didNotPlay")),
                    "reason": athlete.get("reason") or "",
                })
            competitor = next((item for item in ((event.get("competitions") or [{}])[0]).get("competitors") or []
                               if team_key((item.get("team") or {}).get("abbreviation")) == team_key(team.get("abbreviation"))), {})
            result_teams.append({
                "abbreviation": team.get("abbreviation") or "",
                "name": team.get("displayName") or team.get("name") or team.get("abbreviation") or "",
                "score": int(float(competitor.get("score") or 0)),
                "players": players,
            })
        payload = {
            "available": bool(result_teams),
            "source": "ESPN box score",
            "updated_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "teams": result_teams,
            "message": "Estadísticas individuales del partido finalizado.",
        }
        RESULT_SCORERS_CACHE[cache_key] = {**payload, "_cached_at": now}
        return _ok(payload)
    except Exception as error:
        return _ok({"available": False, "teams": [], "source": "ESPN", "message": f"No se pudo consultar el box score: {error}"})


# ---------------------------------------------------------------------------


if PUBLIC_DIR.exists():
    # Debe ir al final: las rutas /api tienen prioridad sobre el mount estatico.
    app.mount("/", StaticFiles(directory=str(PUBLIC_DIR), html=True), name="static")