"""Tests de la API publica que se despliega en Vercel."""

from __future__ import annotations

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app

client = TestClient(app)


def test_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_meta_and_teams():
    response = client.get("/api/meta", params={"today": "2026-10-21"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["model_name"]
    assert payload["trained_through"] == "2025-26"
    assert len(payload["teams"]) == 30
    assert payload["current_season"] == "2026-27"
    assert payload["handicap_test_metrics"]["mae"] > 0
    assert 0 < payload["handicap_test_metrics"]["winner_accuracy"] <= 1


def test_upcoming_returns_predictions():
    response = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 3, "line": 225.5},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1
    game = payload["games"][0]
    assert 150 < game["predicted_total"] < 320
    assert 0 <= game["probability_over"] <= 1
    assert game["lean"] in {"OVER", "UNDER", "—"}
    assert game["model_handicap"]
    assert game["possible_winner"]
    assert game["predicted_margin"] is not None
    assert abs(
        game["projected_home_score"]
        + game["projected_away_score"]
        - game["predicted_total"]
    ) < 1e-6


def test_upcoming_includes_analysis_text():
    response = client.get(
        "/api/upcoming",
        params={
            "today": "2027-01-15",
            "days": 3,
            "line": 225.5,
            "analysis": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    game = payload["games"][0]
    assert game["analysis"]
    assert "Riesgo" in game["analysis"]
    assert game["total_label"]


def test_upcoming_merges_market_odds(monkeypatch):
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 3, "line": 225.5},
    ).json()
    game = base["games"][0]
    market = pd.DataFrame(
        [
            {
                "game_id": game["game_id"],
                "market_spread": -3.5,
                "market_total": 230.5,
                "market_details": "BOS -3.5",
                "market_provider": "TestBook",
                "over_odds": "-110",
                "under_odds": "-108",
            }
        ]
    )
    monkeypatch.setattr(
        app_module, "_fetch_espn_odds", lambda day, schedule: market.copy()
    )
    response = client.get(
        "/api/upcoming",
        params={
            "today": "2027-01-15",
            "days": 3,
            "line": 225.5,
            "odds": 1,
            "analysis": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    matched = next(
        item for item in payload["games"] if item["game_id"] == game["game_id"]
    )
    assert matched["market_spread"] == -3.5
    assert matched["market_total"] == 230.5
    assert matched["market_handicap"]
    assert matched["over_odds"] == "-110"
    assert matched["under_odds"] == "-108"
    assert matched["home_cover_probability"] is not None
    assert matched["market_total_side"] in {"OVER", "UNDER", "PUSH"}
    assert "Mercado" in matched["analysis"]



def test_parse_hoopsapi_totals_and_bookmakers():
    schedule = app_module._schedule()
    game = schedule.iloc[0]
    names = app_module._team_names(app_module._state())
    payload = {
        "games": [{
            "start_time": f"{pd.Timestamp(game['game_date']):%Y-%m-%d}T22:00:00Z",
            "home": names[str(game["home"])],
            "away": names[str(game["away"])],
            "periods": {"ft": {
                "pinnacle": {
                    "total": {"line": 225.5, "over": 1.91, "under": 1.91},
                    "spread": {"line": -3.5, "home": 1.90, "away": 1.90},
                },
                "fanduel": {
                    "total": {"line": 226.5, "over": 1.95, "under": 1.87},
                    "spread": {"line": -4.0, "home": 1.91, "away": 1.89},
                },
            }},
        }]
    }
    result = app_module._parse_hoopsapi_odds(payload, schedule)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["game_id"] == str(game["game_id"])
    assert row["market_total"] == pytest.approx(226.0)
    assert row["market_spread"] == pytest.approx(-3.75)
    assert row["market_provider"] == "HoopsAPI"
    assert len(row["market_bookmakers"]) == 2
    assert row["market_bookmakers"][0]["over_odds"] == pytest.approx(1.91)


def test_hoopsapi_requires_server_side_api_key(monkeypatch):
    monkeypatch.delenv("HOOPSAPI_API_KEY", raising=False)
    app_module.HOOPSAPI_CACHE = None
    result = app_module._fetch_hoopsapi_odds(app_module._schedule())
    assert result.empty


def test_predict_single_game():
    response = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["home"] == "BOS"
    assert payload["away"] == "LAL"
    assert len(payload["interval_80"]) == 2
    assert payload["lean"] in {"OVER", "UNDER", "—"}
    assert payload["predicted_margin"] is not None
    assert payload["model_handicap"]
    assert payload["analysis"]


def test_predict_with_handicap_cover_probability():
    response = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
            "handicap": -4.5,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    home_cover = payload["home_cover_probability"]
    away_cover = payload["away_cover_probability"]
    assert 0 <= home_cover <= 1
    assert abs(home_cover + away_cover - 1) < 1e-9
    assert abs(payload["model_home_spread"] + payload["predicted_margin"]) < 1e-9


def test_predict_rejects_invalid_team():
    response = client.get(
        "/api/predict",
        params={"home": "XXX", "away": "LAL", "date": "2026-10-22"},
    )
    assert response.status_code == 400


def test_predict_injury_adjustment(monkeypatch):
    base = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
        },
    ).json()
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (_injury_fixture(team="BOS", player="Jayson Tatum"), False, None),
    )
    response = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
            "injuries": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["availability"]["model_adjusted"] is True
    assert payload["availability"]["home"]["missing_share"] > 0
    assert payload["base_home_win_probability"] == pytest.approx(
        base["home_win_probability"]
    )
    assert payload["base_predicted_margin"] == pytest.approx(
        base["predicted_margin"]
    )
    assert payload["predicted_margin"] < base["predicted_margin"]
    assert payload["home_win_probability"] < base["home_win_probability"]
    assert payload["availability"]["total_adjusted"] is True
    assert payload["predicted_total"] < base["predicted_total"]
    assert payload["base_predicted_total"] == pytest.approx(base["predicted_total"])
    assert payload["probability_over"] != pytest.approx(base["probability_over"])
    assert "Ajuste por bajas" in payload["analysis"]


def test_upcoming_injury_adjustment(monkeypatch):
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 3, "line": 225.5},
    ).json()
    base_game = base["games"][0]
    home = base_game["home"]
    players = client.get(
        "/api/players",
        params={
            "season": "2026-27",
            "team": home,
            "limit": 5,
            "sort": "pra",
            "min_gp": 2,
        },
    ).json()["players"]
    assert players
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (
            _injury_fixture(team=home, player=players[0]["player_name"]),
            False,
            None,
        ),
    )
    response = client.get(
        "/api/upcoming",
        params={
            "today": "2027-01-15",
            "days": 3,
            "line": 225.5,
            "team": home,
            "injuries": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["injury_adjusted_games"] >= 1
    adjusted_game = next(
        item for item in payload["games"] if item["game_id"] == base_game["game_id"]
    )
    assert adjusted_game["availability"]["model_adjusted"] is True
    assert adjusted_game["base_home_win_probability"] == pytest.approx(
        base_game["home_win_probability"]
    )
    assert adjusted_game["base_predicted_margin"] == pytest.approx(
        base_game["predicted_margin"]
    )
    assert adjusted_game["predicted_margin"] != pytest.approx(
        base_game["predicted_margin"]
    )
    assert adjusted_game["home_win_probability"] != pytest.approx(
        base_game["home_win_probability"]
    )
    assert adjusted_game["availability"]["total_adjusted"] is True
    assert adjusted_game["predicted_total"] < base_game["predicted_total"]
    assert adjusted_game["base_predicted_total"] == pytest.approx(
        base_game["predicted_total"]
    )


def test_players_pra():
    response = client.get(
        "/api/players",
        params={"season": "2025-26", "mode": "pergame", "limit": 5, "min_gp": 10},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] > 100
    assert len(payload["players"]) == 5
    player = payload["players"][0]
    assert player["pra"] == player["pts"] + player["reb"] + player["ast"]
    assert player["player_id"] > 0
    assert player["headshot_url"].startswith(
        "https://cdn.nba.com/headshots/nba/latest/260x190/"
    )


def test_players_current_season_uses_current_rosters():
    current = client.get(
        "/api/players",
        params={"season": "2026-27", "mode": "pergame", "limit": 1, "min_gp": 1},
    )
    assert current.status_code == 200
    assert current.json()["count"] > 250

    response = client.get(
        "/api/players",
        params={
            "season": "2026-27",
            "mode": "pergame",
            "limit": 5,
            "min_gp": 1,
            "q": "Giannis Antetokounmpo",
        },
    )
    assert response.status_code == 200
    players = response.json()["players"]
    giannis = next(
        player for player in players if player["player_name"] == "Giannis Antetokounmpo"
    )
    assert giannis["team"] == "MIA"


def test_player_props_projections():
    response = client.get(
        "/api/player-props",
        params={"today": "2027-01-15", "days": 3, "limit": 5},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1
    assert payload["player_count"] >= payload["count"]
    assert payload["model_name"] == "Ridge props"
    assert payload["trained_through"] == "2026-27"
    assert payload["pra_metrics"]["mae"] > 0
    assert "Nivel A-D" in payload["grade_note"]
    assert isinstance(payload["teams_without_games"], list)
    game = payload["games"][0]
    assert len(game["players"]) <= 5
    player = game["players"][0]
    assert player["player_id"] > 0
    assert player["gp"] >= 1
    assert player["projected_pts"] >= 0
    assert player["projected_reb"] >= 0
    assert player["projected_ast"] >= 0
    assert abs(
        player["projected_pra"]
        - (
            player["projected_pts"]
            + player["projected_reb"]
            + player["projected_ast"]
        )
    ) < 1e-9
    assert player["grade"] in {"A", "B", "C", "D"}
    assert 0 <= player["confidence"] <= 1
    assert player["headshot_url"].startswith(
        "https://cdn.nba.com/headshots/nba/latest/260x190/"
    )


def test_player_props_team_filter():
    response = client.get(
        "/api/player-props",
        params={"today": "2027-01-15", "days": 7, "team": "PHI", "limit": 3},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1
    for game in payload["games"]:
        assert "PHI" in {game["home"], game["away"]}
        for player in game["players"]:
            assert player["team"] in {game["home"], game["away"]}


def test_player_card_detail():
    response = client.get(
        "/api/player-card",
        params={"player_id": 203507, "today": "2027-01-15"},
    )
    assert response.status_code == 200
    payload = response.json()
    player = payload["player"]
    assert player["player_name"] == "Giannis Antetokounmpo"
    assert player["team"] == "MIA"
    assert player["gp"] >= 1
    assert player["headshot_url"].startswith(
        "https://cdn.nba.com/headshots/nba/latest/260x190/"
    )
    assert abs(
        player["averages"]["pra"]
        - (
            player["averages"]["pts"]
            + player["averages"]["reb"]
            + player["averages"]["ast"]
        )
    ) < 0.2
    assert payload["games"]
    game = payload["games"][0]
    assert game["opponent"]
    assert game["date"]
    assert game["pra"] is not None
    assert game["min"] is not None
    assert game["fgm"] is not None
    assert game["fga"] is not None
    assert game["usage"] is not None
    assert payload["upcoming"] is not None
    assert payload["upcoming"]["opponent"]
    assert payload["upcoming"]["projection"]["pra"] > 0
    assert payload["upcoming"]["projection"]["min"] > 0
    efficiency = payload["efficiency"]
    assert 0 <= efficiency["fg_pct"] <= 1
    assert 0 <= efficiency["fg3_pct"] <= 1
    assert 0 <= efficiency["ft_pct"] <= 1
    assert 0 <= efficiency["ts_pct"] <= 2
    assert 0 <= efficiency["usage"] <= 1
    assert efficiency["usage_gp"] >= 1
    h2h = payload["h2h"]
    assert h2h["opponent"] == payload["upcoming"]["opponent"]
    # El artefacto visual conserva una muestra reciente y puede no incluir
    # enfrentamientos contra cada rival. No se deben inventar datos H2H.
    assert h2h["games"] >= 0
    assert len(h2h["meetings"]) == min(h2h["games"], 5)
    if h2h["games"]:
        assert h2h["meetings"]
        assert h2h["averages"]["usage"] is not None
    else:
        assert h2h["meetings"] == []
        assert h2h["averages"]["usage"] is None
    assert payload["defenders"]
    defender = payload["defenders"][0]
    assert defender["player_name"]
    assert defender["matchup_min_pg"] is not None
    assert defender["player_pts_pg"] is not None
    likely = payload["likely_defender"]
    assert likely["team"] == payload["upcoming"]["opponent"]
    assert likely["player_name"]
    assert likely["role"] in {"big", "guard", "wing"}
    assert likely["basis"] in {"historial", "rol"}
    assert likely["confidence"] in {"media", "baja"}
    assert likely["headshot_url"].startswith(
        "https://cdn.nba.com/headshots/nba/latest/260x190/"
    )
    if likely["is_historical"]:
        assert likely["matchup_gp"] >= 1
        assert likely["matchup_min_pg"] is not None
    assert payload["teammates"]
    assert payload["note"]


def test_player_card_unknown_player():
    response = client.get("/api/player-card", params={"player_id": 999999})
    assert response.status_code == 404


def test_results_backtest_2025_26():
    response = client.get(
        "/api/results",
        params={"season": "2025-26", "line": 225.5, "limit": 5},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1225
    assert payload["summary"]["n"] == 1225
    assert payload["evaluation"]["window"] == 200
    assert len(payload["evaluation"]["calibration"]) == 7
    assert "error_extremes" in payload["evaluation"]
    assert len(payload["games"]) == 5
    game = payload["games"][0]
    assert game["actual_result"] in {"OVER", "UNDER", "PUSH"}
    assert game["predicted_margin"] is not None
    assert game["actual_margin"] is not None
    assert game["model_handicap"]
    assert game["possible_winner"]
    assert game["margin_error"] is not None


def test_results_current_season_finals():
    response = client.get(
        "/api/results",
        params={"season": "2026-27", "today": "2026-10-21", "line": 225.5},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 11
    assert payload["summary"]["n"] == payload["count"]
    game = payload["games"][0]
    assert game["actual_margin"] is not None
    assert game["predicted_margin"] is not None
    assert game["model_handicap"]
    assert game["possible_winner"]
    assert game["actual_winner"]


def test_static_frontend_is_served():
    response = client.get("/")
    assert response.status_code == 200
    assert "NBA Totals" in response.text
    assert "Próximos" in response.text
    assert "Análisis" in response.text
    assert "Handicap sugerido" in response.text
    assert "Jugadores" in response.text
    assert "Lesiones y bajas" in response.text
    assert 'id="injuriesList"' in response.text
    assert "/injuries.js" in response.text
    assert "Props" in response.text
    assert "Predicciones de jugadores" in response.text
    assert 'id="playerDetail"' in response.text
    assert 'id="pdEfficiency"' in response.text
    assert 'id="pdH2H"' in response.text
    assert 'id="pdLikelyDefender"' in response.text
    assert 'id="pdDefenders"' in response.text
    assert 'id="upcomingSummary"' not in response.text
    assert 'class="loading skeleton-row"' in response.text
    assert "ajuste histórico por bajas confirmadas" in response.text
    assert "VER ANÁLISIS DEL PARTIDO" in response.text


def test_static_javascript_includes_player_headshots():
    response = client.get("/app.js")
    assert response.status_code == 200
    assert "player-headshot" in response.text
    assert "cdn.nba.com/headshots" in response.text
    assert "/api/player-props" in response.text
    assert "/api/player-card" in response.text
    assert "loadProps" in response.text
    assert "openPlayerDetail" in response.text
    assert "renderDetailEfficiency" in response.text
    assert "renderDetailH2H" in response.text
    assert "renderDetailDefenders" in response.text
    assert "loadingRows" in response.text
    assert "skeleton-row" in response.text
    assert 'label: "MIN"' in response.text
    assert "Ajuste por bajas" in response.text
    assert "injuries: 1" in response.text


def test_static_styles_reserve_layout_space():
    response = client.get("/styles.css")
    assert response.status_code == 200
    assert "scrollbar-gutter: stable" in response.text
    assert ".skeleton-bar" in response.text
    assert ".control-note" in response.text
    assert "min-height: 1.55em" in response.text


def test_static_injuries_javascript_contract():
    response = client.get("/injuries.js")
    assert response.status_code == 200
    assert "/api/injuries" in response.text
    assert "model_note" in response.text
    assert "data-player-id" in response.text
    assert "injuries:activate" in response.text
    assert "injury-adjust" in response.text
    assert "Ajuste de margen" in response.text
    assert "Coeficiente aplicado" in response.text
    assert "holdout_coefficient_points_per_share" in response.text


def test_bet_builder_events_contract(monkeypatch):
    app_module.ODDS_CACHE.clear()
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 1, "line": 225.5},
    ).json()
    assert base["games"]
    game = base["games"][0]
    market = pd.DataFrame(
        [
            {
                "game_id": game["game_id"],
                "market_spread": -4.5,
                "market_total": 230.5,
                "market_details": "BOS -4.5",
                "market_provider": "TestBook",
                "over_odds": "-110",
                "under_odds": "-108",
            }
        ]
    )
    monkeypatch.setattr(
        app_module, "_fetch_espn_odds", lambda day, schedule: market.copy()
    )
    response = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1
    assert payload["limitations"]
    assert payload["player_markets"]["available"] is False
    event = next(item for item in payload["events"] if item["event_id"] == game["game_id"])
    markets = {item["id"]: item for item in event["markets"]}
    assert markets["total"]["line"] == 230.5
    assert markets["total"]["line_source"] == "market"
    assert markets["total"]["options"][0]["probability"] is not None
    assert markets["total"]["options"][0]["decimal_odds"] > 1
    assert markets["winner"]["available"] is True
    assert markets["handicap"]["line"] == -4.5
    assert markets["team_total_home"]["requires_line"] is True
    assert markets["team_total_home"]["projected"] is not None


def test_bet_builder_analyze_independent_and_same_game():
    events_payload = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 3},
    ).json()
    events = events_payload["events"]
    assert len(events) >= 2
    first, second = events[0], events[1]
    first_total = next(item for item in first["markets"] if item["id"] == "total")
    line = first_total["line"] if first_total["line"] is not None else 220.5
    selections = [
        {
            "event_id": first["event_id"],
            "event_date": first["date"],
            "market": "total",
            "side": "OVER",
            "line": line,
        },
        {
            "event_id": second["event_id"],
            "event_date": second["date"],
            "market": "winner",
            "side": "HOME",
            "line": None,
        },
    ]
    response = client.post(
        "/api/bet-builder/analyze",
        json={"selections": selections, "stake": 10},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["joint_status"] == "independence"
    expected = payload["selections"][0]["probability"] * payload["selections"][1]["probability"]
    assert payload["joint_probability"] == pytest.approx(expected, rel=1e-6)
    assert payload["fair_decimal_odds"] == pytest.approx(1 / expected, rel=1e-6)
    assert 0 <= payload["joint_probability"] <= 1

    same_game = [
        selections[0],
        {
            "event_id": first["event_id"],
            "event_date": first["date"],
            "market": "winner",
            "side": "HOME",
            "line": None,
        },
    ]
    response = client.post(
        "/api/bet-builder/analyze",
        json={"selections": same_game, "stake": 10},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["joint_status"] == "same_game_dependency"
    assert payload["joint_probability"] is None
    assert payload["fair_decimal_odds"] is None
    assert payload["same_game_groups"]


def test_bet_builder_analyze_market_odds_and_invalid_input(monkeypatch):
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 1, "line": 225.5},
    ).json()
    games = base["games"][:2]
    assert len(games) >= 2
    rows = []
    for index, game in enumerate(games):
        rows.append(
            {
                "game_id": game["game_id"],
                "market_spread": -3.5 - index,
                "market_total": 228.5 + index,
                "market_details": "Test",
                "market_provider": "TestBook",
                "over_odds": "-110",
                "under_odds": "-110",
            }
        )
    market = pd.DataFrame(rows)
    app_module.ODDS_CACHE.clear()
    monkeypatch.setattr(
        app_module, "_fetch_espn_odds", lambda day, schedule: market.copy()
    )
    events_payload = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    ).json()
    events = events_payload["events"][:2]
    assert len(events) == 2
    selections = []
    for event in events:
        total = next(item for item in event["markets"] if item["id"] == "total")
        assert total["line"] is not None
        selections.append(
            {
                "event_id": event["event_id"],
                "event_date": event["date"],
                "market": "total",
                "side": "OVER",
                "line": total["line"],
            }
        )
    response = client.post(
        "/api/bet-builder/analyze",
        json={"selections": selections, "stake": 10, "decimal_odds": 3.4},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["joint_status"] == "independence"
    assert payload["decimal_odds"] == 3.4
    assert payload["decimal_odds_source"] == "user"
    assert payload["market_combined_decimal_odds"] is not None
    assert payload["market_combined_decimal_odds"] == pytest.approx(
        (1 + 100 / 110) ** 2, rel=1e-6
    )
    assert payload["ev"] == pytest.approx(
        3.4 * payload["joint_probability"] - 1, rel=1e-6
    )
    assert payload["potential_return"] == pytest.approx(34.0, rel=1e-6)

    invalid = client.post(
        "/api/bet-builder/analyze",
        json={"selections": selections, "stake": 10, "decimal_odds": 1.0},
    )
    assert invalid.status_code == 422


def test_bet_builder_custom_line_and_invalid_line():
    import app as app_module

    # Sin cuotas: los totales deben usar linea personalizada.
    original = app_module._fetch_espn_odds
    app_module.ODDS_CACHE.clear()
    app_module._fetch_espn_odds = lambda day, schedule: pd.DataFrame()
    try:
        events_payload = client.get(
            "/api/bet-builder/events",
            params={"date": "2027-01-15", "days": 1},
        ).json()
    finally:
        app_module._fetch_espn_odds = original
    event = events_payload["events"][0]
    total = next(item for item in event["markets"] if item["id"] == "total")
    assert total["line"] is None
    assert total["requires_line"] is True

    custom = client.post(
        "/api/bet-builder/analyze",
        json={
            "selections": [
                {
                    "event_id": event["event_id"],
                    "event_date": event["date"],
                    "market": "total",
                    "side": "OVER",
                    "line": 220.5,
                }
            ],
            "stake": 10,
        },
    )
    assert custom.status_code == 200
    payload = custom.json()
    assert payload["selections"][0]["status"] == "ok"
    assert payload["selections"][0]["is_custom_line"] is True
    assert payload["selections"][0]["line_source"] == "custom"
    assert 0 <= payload["selections"][0]["probability"] <= 1

    invalid_line = client.post(
        "/api/bet-builder/analyze",
        json={
            "selections": [
                {
                    "event_id": event["event_id"],
                    "event_date": event["date"],
                    "market": "total",
                    "side": "OVER",
                    "line": 50,
                }
            ],
            "stake": 10,
        },
    )
    assert invalid_line.status_code == 200
    invalid_payload = invalid_line.json()
    assert invalid_payload["selections"][0]["status"] == "invalid"
    assert invalid_payload["joint_status"] == "invalid"
    assert invalid_payload["joint_probability"] is None


def test_bet_builder_duplicate_and_incompatible_selections():
    events_payload = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    ).json()
    event = events_payload["events"][0]
    total = next(item for item in event["markets"] if item["id"] == "total")
    line = total["line"] if total["line"] is not None else 220.5
    selection = {
        "event_id": event["event_id"],
        "event_date": event["date"],
        "market": "total",
        "side": "OVER",
        "line": line,
    }
    duplicate = client.post(
        "/api/bet-builder/analyze",
        json={"selections": [selection, selection], "stake": 10},
    )
    assert duplicate.status_code == 200
    duplicate_payload = duplicate.json()
    assert duplicate_payload["joint_status"] == "invalid"
    assert all(item["status"] == "invalid" for item in duplicate_payload["selections"])
    assert any("duplicada" in (item["stale_reason"] or "") for item in duplicate_payload["selections"])

    opposite = dict(selection)
    opposite["side"] = "UNDER"
    incompatible = client.post(
        "/api/bet-builder/analyze",
        json={"selections": [selection, opposite], "stake": 10},
    )
    assert incompatible.status_code == 200
    incompatible_payload = incompatible.json()
    assert incompatible_payload["joint_status"] == "invalid"
    assert all(item["status"] == "invalid" for item in incompatible_payload["selections"])


def test_bet_builder_handicap_negative_line(monkeypatch):
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 1, "line": 225.5},
    ).json()
    game = base["games"][0]
    market = pd.DataFrame(
        [
            {
                "game_id": game["game_id"],
                "market_spread": -4.5,
                "market_total": 230.5,
                "market_details": "BOS -4.5",
                "market_provider": "TestBook",
                "over_odds": "-110",
                "under_odds": "-110",
            }
        ]
    )
    app_module.ODDS_CACHE.clear()
    monkeypatch.setattr(
        app_module, "_fetch_espn_odds", lambda day, schedule: market.copy()
    )
    events_payload = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    ).json()
    event = next(item for item in events_payload["events"] if item["event_id"] == game["game_id"])
    handicap = next(item for item in event["markets"] if item["id"] == "handicap")
    response = client.post(
        "/api/bet-builder/analyze",
        json={
            "selections": [
                {
                    "event_id": event["event_id"],
                    "event_date": event["date"],
                    "market": "handicap",
                    "side": "HOME",
                    "line": handicap["line"],
                }
            ],
            "stake": 10,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["selections"][0]["status"] == "ok"
    assert payload["selections"][0]["line"] == -4.5
    assert 0 <= payload["selections"][0]["probability"] <= 1


def test_bet_builder_stale_market_line(monkeypatch):
    base = client.get(
        "/api/upcoming",
        params={"today": "2027-01-15", "days": 1, "line": 225.5},
    ).json()
    game = base["games"][0]
    market = pd.DataFrame(
        [
            {
                "game_id": game["game_id"],
                "market_spread": -4.5,
                "market_total": 230.5,
                "market_details": "BOS -4.5",
                "market_provider": "TestBook",
                "over_odds": "-110",
                "under_odds": "-110",
            }
        ]
    )
    app_module.ODDS_CACHE.clear()
    monkeypatch.setattr(
        app_module, "_fetch_espn_odds", lambda day, schedule: market.copy()
    )
    events_payload = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    ).json()
    event = next(item for item in events_payload["events"] if item["event_id"] == game["game_id"])
    response = client.post(
        "/api/bet-builder/analyze",
        json={
            "selections": [
                {
                    "event_id": event["event_id"],
                    "event_date": event["date"],
                    "market": "total",
                    "side": "OVER",
                    "line": 230.0,
                }
            ],
            "stake": 10,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["selections"][0]["status"] == "stale"
    assert "cambi" in payload["selections"][0]["stale_reason"]
    assert payload["joint_status"] == "invalid"
    assert payload["joint_probability"] is None


def _injury_fixture(team: str = "BOS", player: str = "Jayson Tatum") -> dict:
    return {
        "timestamp": "2026-10-28T18:00:00Z",
        "season": {"displayName": "2026-27"},
        "injuries": [
            {
                "id": "2",
                "displayName": "Boston Celtics",
                "injuries": [
                    {
                        "id": "-test-1",
                        "status": "Out",
                        "date": "2026-10-27T12:00:00Z",
                        "shortComment": "Test injury report from ESPN.",
                        "athlete": {
                            "displayName": player,
                            "position": {"abbreviation": "F"},
                            "team": {
                                "id": "2",
                                "abbreviation": team,
                                "displayName": "Boston Celtics",
                                "logos": [{"href": "https://example.com/logo.png"}],
                            },
                            "headshot": {"href": "https://example.com/player.png"},
                        },
                    },
                    {
                        "id": "-test-2",
                        "status": "Day-To-Day",
                        "date": "2026-10-28T09:00:00Z",
                        "shortComment": "Day-to-day test note.",
                        "athlete": {
                            "displayName": "Derrick White",
                            "position": {"abbreviation": "G"},
                            "team": {
                                "id": "2",
                                "abbreviation": team,
                                "displayName": "Boston Celtics",
                                "logos": [{"href": "https://example.com/logo.png"}],
                            },
                            "headshot": {"href": "https://example.com/player2.png"},
                        },
                    },
                ],
            }
        ],
    }


def test_injuries_contract_and_filter(monkeypatch):
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (_injury_fixture(), False, None),
    )
    response = client.get("/api/injuries")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "ESPN"
    assert payload["season"] == "2026-27"
    assert payload["count"] == 2
    assert payload["team_count"] == 1
    assert payload["model_adjusted"] is True
    assert payload["model_note"]
    assert payload["impact_note"]
    adjustment = payload["adjustment"]
    assert adjustment["coefficient_points_per_share"] > 0
    assert adjustment["holdout_coefficient_points_per_share"] == pytest.approx(8.17)
    assert adjustment["pooled_coefficient_points_per_share"] == pytest.approx(7.53)
    assert adjustment["holdout_app_winner_accuracy_adjusted"] < (
        adjustment["holdout_app_winner_accuracy_base"]
    )
    assert "8,17" in payload["model_note"]
    assert "evaluada en 2025-26" in adjustment["description"]
    assert payload["source_updated_at"]

    boston = next(item for item in payload["teams"] if item["team"] == "BOS")
    assert boston["injury_count"] == 2
    assert boston["out_count"] == 1
    assert boston["day_to_day_count"] == 1
    assert boston["model_adjusted"] is True
    assert boston["availability"]["missing_share"] > 0
    assert boston["availability"]["impact_points"] < 0
    assert boston["availability"]["players"][0]["player_name"] == "Jayson Tatum"
    assert "Tatum" in boston["impact_summary"]

    tatum = next(item for item in boston["injuries"] if item["player_name"] == "Jayson Tatum")
    assert tatum["status_label"] == "Baja"
    assert tatum["status_class"] == "out"
    assert tatum["player_id"]
    assert tatum["stats"]["pts"] is not None
    assert tatum["stats"]["pra"] is not None
    assert tatum["is_key_player"] is True

    filtered = client.get(
        "/api/injuries",
        params={"team": "BOS", "status": "Out", "q": "Tatum"},
    )
    assert filtered.status_code == 200
    filtered_payload = filtered.json()
    assert filtered_payload["count"] == 1
    assert len(filtered_payload["teams"]) == 1
    assert filtered_payload["teams"][0]["team"] == "BOS"
    assert filtered_payload["teams"][0]["injuries"][0]["player_name"] == "Jayson Tatum"

    day_to_day = client.get("/api/injuries", params={"q": "day to day"})
    assert day_to_day.status_code == 200
    assert day_to_day.json()["count"] == 1
    assert day_to_day.json()["teams"][0]["injuries"][0]["player_name"] == "Derrick White"


def test_injuries_source_failure_is_visible(monkeypatch):
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (None, False, "network error"),
    )
    response = client.get("/api/injuries")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 0
    assert payload["team_count"] == 0
    assert payload["warning"]
    assert payload["model_adjusted"] is False
    assert len(payload["teams"]) == 30


def test_day_to_day_injury_does_not_adjust(monkeypatch):
    base = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
        },
    ).json()
    fixture = _injury_fixture(team="BOS", player="Jayson Tatum")
    fixture["injuries"][0]["injuries"][0]["status"] = "Day-To-Day"
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (fixture, False, None),
    )
    response = client.get(
        "/api/predict",
        params={
            "home": "BOS",
            "away": "LAL",
            "date": "2027-01-15",
            "line": 225.5,
            "injuries": 1,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["availability"]["model_adjusted"] is False
    assert payload["predicted_margin"] == pytest.approx(base["predicted_margin"])
    assert payload["home_win_probability"] == pytest.approx(
        base["home_win_probability"]
    )
    assert payload["base_predicted_margin"] == pytest.approx(
        base["predicted_margin"]
    )


def test_bet_builder_events_can_include_injury_context(monkeypatch):
    base = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    )
    assert base.status_code == 200
    event = base.json()["events"][0]
    team = event["home"]
    players = client.get(
        "/api/players",
        params={"season": "2026-27", "team": team, "limit": 1, "sort": "pra"},
    ).json()["players"]
    assert players
    player = players[0]["player_name"]
    app_module.INJURY_CACHE.clear()
    fixture = _injury_fixture(team=team, player=player)
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (fixture, False, None),
    )
    response = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1, "injuries": 1},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["injuries_source"] == "ESPN"
    assert payload["injury_adjusted_events"] >= 1
    matched = next(item for item in payload["events"] if item["event_id"] == event["event_id"])
    assert matched["injuries"]["model_adjusted"] is True
    assert matched["injuries"]["home"]["team"] == team
    assert matched["injuries"]["home"]["count"] >= 1
    assert matched["injuries"]["note"]
    assert matched["availability"]["model_adjusted"] is True
    assert matched["availability"]["home"]["missing_share"] > 0
    assert matched["base_home_win_probability"] is not None
    assert matched["home_win_probability"] != matched["base_home_win_probability"]


def test_bet_builder_analyze_injury_adjustment(monkeypatch):
    base = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1},
    ).json()
    event = base["events"][0]
    home = event["home"]
    players = client.get(
        "/api/players",
        params={
            "season": "2026-27",
            "team": home,
            "limit": 5,
            "sort": "pra",
            "min_gp": 2,
        },
    ).json()["players"]
    assert players
    app_module.INJURY_CACHE.clear()
    monkeypatch.setattr(
        app_module,
        "_fetch_espn_injuries_raw",
        lambda: (
            _injury_fixture(team=home, player=players[0]["player_name"]),
            False,
            None,
        ),
    )
    adjusted = client.get(
        "/api/bet-builder/events",
        params={"date": "2027-01-15", "days": 1, "injuries": 1},
    ).json()
    adjusted_event = next(
        item for item in adjusted["events"] if item["event_id"] == event["event_id"]
    )
    winner = next(
        item for item in adjusted_event["markets"] if item["id"] == "winner"
    )
    home_option = next(
        option for option in winner["options"] if option["side"] == "HOME"
    )
    response = client.post(
        "/api/bet-builder/analyze",
        json={
            "selections": [
                {
                    "event_id": event["event_id"],
                    "event_date": event["date"],
                    "market": "winner",
                    "side": "HOME",
                    "line": None,
                }
            ],
            "stake": 10,
            "injuries": True,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    selection = payload["selections"][0]
    assert selection["status"] == "ok"
    assert selection["availability"]["model_adjusted"] is True
    assert selection["probability"] == pytest.approx(home_option["probability"])
    assert payload["data_quality"]["injury_adjusted_selections"] == 1


def test_odds_fallback_fills_missing_hoopsapi_prices(monkeypatch):
    schedule = app_module._schedule()
    game = schedule.iloc[0]
    game_id = str(game["game_id"])
    day = pd.Timestamp(game["game_date"]).normalize()
    hoops = pd.DataFrame([{
        "game_id": game_id,
        "market_spread": -3.5,
        "market_total": 228.5,
        "market_details": "HoopsAPI · 2 casas",
        "market_provider": "HoopsAPI",
        "over_odds": None,
        "under_odds": None,
        "market_bookmakers": [],
    }])
    espn = pd.DataFrame([{
        "game_id": game_id,
        "market_spread": -4.0,
        "market_total": 229.5,
        "market_details": "ESPN",
        "market_provider": "TestBook",
        "over_odds": "-110",
        "under_odds": "-108",
        "market_bookmakers": [],
    }])
    monkeypatch.setattr(app_module, "_fetch_hoopsapi_odds", lambda _schedule: hoops.copy())
    monkeypatch.setattr(app_module, "_fetch_espn_odds", lambda _day, _schedule: espn.copy())

    result = app_module._odds_for_dates([day], schedule)
    row = result.loc[result["game_id"].astype(str).eq(game_id)].iloc[0]

    assert row["market_total"] == pytest.approx(228.5)
    assert row["market_spread"] == pytest.approx(-3.5)
    assert row["over_odds"] == "-110"
    assert row["under_odds"] == "-108"
    assert row["market_provider"] == "HoopsAPI + ESPN"



def test_historical_absence_adjustment_uses_teammate_with_without_sample():
    game_ids = [f"{index:010d}" for index in range(1, 7)]
    team_games = pd.DataFrame({
        "game_id": game_ids,
        "season": ["2026-27"] * 6,
        "team_abbreviation": ["BOS"] * 6,
    })
    rows = []
    for index, game_id in enumerate(game_ids):
        # El jugador ausente (99) participa en los tres primeros partidos.
        if index < 3:
            rows.append({
                "player_id": 99, "game_id": game_id, "team": "BOS",
                "season": "2026-27", "pts": 20, "reb": 5, "ast": 5, "min": 34,
            })
        for teammate_id in range(1, 9):
            rows.append({
                "player_id": teammate_id, "game_id": game_id, "team": "BOS",
                "season": "2026-27",
                "pts": (10 if index < 3 else 15) if teammate_id == 1 else 6,
                "reb": 4, "ast": 3, "min": 30,
            })

    result = app_module._historical_absence_prop_adjustments(
        "BOS", 99, pd.DataFrame(rows), team_games, "2026-27"
    )

    assert 1 in result
    assert result[1]["games_with"] == 3
    assert result[1]["games_without"] == 3
    assert result[1]["deltas"]["pts"] == pytest.approx(0.9375)
