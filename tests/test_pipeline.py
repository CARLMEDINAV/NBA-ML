"""Tests del pipeline de datos: emparejado, features causales y estado actual."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from nba_ml.config import META_COLUMNS
from nba_ml.data.build_dataset import (
    BASE_FEATURES,
    LEAGUE_WINDOWS,
    MODEL_FEATURES,
    add_team_features,
    add_league_context,
    build_feature_row,
    build_team_games,
    build_team_state,
    pair_games,
)
from nba_ml.models.predict import _state_as_of
from nba_ml.models.train import FEATURES as SELECTED_FEATURES
from nba_ml.models.train import split_by_season

# Ids reales: los datos sinteticos deben poder resolver la sede del partido
# para que travel_miles no quede en NaN por un equipo desconocido.
BOS_ID = 1610612738
LAL_ID = 1610612747


def make_raw(
    n_games: int = 8,
    spacing: int = 2,
    neutral_extra: bool = False,
) -> pd.DataFrame:
    """Dos equipos (BOS local, LAL visitante) con estadisticas sinteticas."""
    rows = []
    start = pd.Timestamp("2026-01-01")
    for index in range(n_games):
        date = start + pd.Timedelta(days=spacing * index)
        game_id = f"002250{index:04d}"
        home_pts = 100 + index
        away_pts = 105 - index
        common = {
            "game_date": date,
            "season": "2025-26",
            "min": 240,
            "fgm": 40,
            "fga": 85,
            "fg3m": 12,
            "fg3a": 35,
            "ftm": 20,
            "fta": 22,
            "oreb": 9,
            "dreb": 32,
            "reb": 41,
            "ast": 25,
            "stl": 7,
            "blk": 5,
            "tov": 13,
            "pf": 20,
            "plus_minus": 0,
            "video_available": 1,
        }
        rows.append(
            {
                **common,
                "game_id": game_id,
                "team_id": BOS_ID,
                "team_abbreviation": "BOS",
                "team_name": "Boston Celtics",
                "matchup": "BOS vs. LAL",
                "wl": "W" if home_pts > away_pts else "L",
                "pts": home_pts,
                "plus_minus": home_pts - away_pts,
            }
        )
        rows.append(
            {
                **common,
                "game_id": game_id,
                "team_id": LAL_ID,
                "team_abbreviation": "LAL",
                "team_name": "Los Angeles Lakers",
                "matchup": "LAL @ BOS",
                "wl": "W" if away_pts > home_pts else "L",
                "pts": away_pts,
                "plus_minus": away_pts - home_pts,
            }
        )

    if neutral_extra:
        neutral_id = "0022599999"
        rows.append(
            {
                "game_id": neutral_id,
                "team_id": BOS_ID,
                "team_abbreviation": "BOS",
                "team_name": "Boston Celtics",
                "game_date": start + pd.Timedelta(days=30),
                "season": "2025-26",
                "matchup": "BOS @ LAL",
                "wl": "W",
                "min": 240,
                "pts": 110,
                "fga": 85,
                "fg3a": 35,
                "fta": 22,
                "oreb": 9,
                "dreb": 32,
                "tov": 13,
            }
        )
        rows.append(
            {
                "game_id": neutral_id,
                "team_id": LAL_ID,
                "team_abbreviation": "LAL",
                "team_name": "Los Angeles Lakers",
                "game_date": start + pd.Timedelta(days=30),
                "season": "2025-26",
                "matchup": "LAL @ BOS",
                "wl": "L",
                "min": 240,
                "pts": 100,
                "fga": 85,
                "fg3a": 35,
                "fta": 22,
                "oreb": 9,
                "dreb": 32,
                "tov": 13,
            }
        )

    return pd.DataFrame(rows)


def test_pair_games_builds_one_row_per_game():
    games = pair_games(make_raw(n_games=2))
    assert len(games) == 2
    assert set(games["home_team"]) == {"BOS"}
    assert set(games["away_team"]) == {"LAL"}
    assert games["total_points"].tolist() == [205, 205]
    assert games["home_margin"].tolist() == [-5, -3]


def test_pair_games_drops_neutral_site_games():
    games = pair_games(make_raw(n_games=2, neutral_extra=True))
    assert len(games) == 2
    assert "0022599999" not in set(games["game_id"])


def test_rolling_features_use_only_previous_games():
    featured = add_team_features(build_team_games(make_raw(n_games=8)))
    bos = featured[featured["team_id"] == BOS_ID].sort_values("game_date").reset_index(drop=True)

    # El sexto partido (indice 5) solo puede ver los puntos 100..104.
    assert bos.loc[5, "pts_roll5"] == pytest.approx(102.0)
    assert bos.loc[5, "pts_roll10"] == pytest.approx(102.0)
    assert bos.loc[4, "pts_roll5"] == pytest.approx(101.5)

    # Los tres primeros partidos no tienen historial suficiente.
    assert bos.loc[:2, "pts_roll5"].isna().all()


def test_current_and_future_results_do_not_leak_into_features():
    base = add_team_features(build_team_games(make_raw(n_games=8)))
    reference = base[base["team_id"] == BOS_ID].sort_values("game_date").iloc[5]
    reference_value = reference["pts_roll5"]

    raw = make_raw(n_games=8)
    raw.loc[(raw["team_id"] == BOS_ID) & (raw["game_id"] == "0022500005"), "pts"] = 200
    raw.loc[(raw["team_id"] == BOS_ID) & (raw["game_id"] == "0022500007"), "pts"] = 150

    changed = add_team_features(build_team_games(raw))
    changed_row = changed[changed["team_id"] == BOS_ID].sort_values("game_date").iloc[5]

    assert changed_row["pts_roll5"] == pytest.approx(reference_value)
    assert changed_row["game_total_roll5"] == pytest.approx(reference["game_total_roll5"])


def test_rest_days_and_back_to_back():
    tight = add_team_features(build_team_games(make_raw(n_games=4, spacing=1)))
    bos = tight[tight["team_id"] == BOS_ID].sort_values("game_date")
    assert bos["days_rest"].iloc[1:].tolist() == [1.0, 1.0, 1.0]
    assert bos["is_b2b"].iloc[1:].tolist() == [1, 1, 1]

    relaxed = add_team_features(build_team_games(make_raw(n_games=4, spacing=3)))
    bos = relaxed[relaxed["team_id"] == BOS_ID].sort_values("game_date")
    assert bos["days_rest"].iloc[1:].tolist() == [3.0, 3.0, 3.0]
    assert bos["is_b2b"].iloc[1:].tolist() == [0, 0, 0]


def test_site_streak_and_travel_reset_at_season_boundary():
    raw = make_raw(n_games=8)
    # Los dos ultimos partidos pertenecen a la temporada siguiente.
    raw.loc[raw["game_id"].isin(["0022500006", "0022500007"]), "season"] = "2026-27"
    raw.loc[raw["game_id"] == "0022500006", "game_date"] = pd.Timestamp("2026-10-21")
    raw.loc[raw["game_id"] == "0022500007", "game_date"] = pd.Timestamp("2026-10-23")

    featured = add_team_features(build_team_games(raw))
    bos = featured[featured["team_id"] == BOS_ID].sort_values("game_date").reset_index(drop=True)

    # BOS juega siempre en casa: la racha se corta al cambiar de temporada.
    assert bos["site_streak"].tolist() == [1, 2, 3, 4, 5, 6, 1, 2]
    assert bos["prev_site_streak"].tolist() == [0, 0, 0, 0, 0, 0, 0, 0]
    # El viaje es NaN en el primer partido de cada temporada y 0 despues
    # (misma arena: BOS -> BOS).
    assert np.isnan(bos.loc[0, "travel_miles"])
    assert bos["travel_miles"].iloc[1:6].tolist() == [0.0] * 5
    assert np.isnan(bos.loc[6, "travel_miles"])
    assert bos.loc[7, "travel_miles"] == 0.0


def test_neutral_game_is_transparent_for_site_and_travel():
    games = build_team_games(make_raw(n_games=6))
    # Inserta un partido neutral a media temporada (ninguno de los dos es
    # local): replica los NBA Mexico/Paris Games de team_games_recent.csv.
    neutral_id = "0022599999"
    template = games[games["game_id"] == "0022500003"].copy()
    template["game_id"] = neutral_id
    template["game_date"] = pd.Timestamp("2026-01-06")  # entre el 5 (j3) y el 7 (j4)
    template["is_home"] = False
    featured = add_team_features(pd.concat([games, template], ignore_index=True))

    neutral_rows = featured[featured["game_id"] == neutral_id]
    assert len(neutral_rows) == 2
    assert neutral_rows["site_streak"].isna().all()
    assert neutral_rows["prev_site_streak"].isna().all()
    assert neutral_rows["travel_miles"].isna().all()

    # La racha no se interrumpe: 1..6 en los partidos contados, y la cadena
    # de viaje salta el neutral (0 millas: siempre en la arena de BOS).
    bos = featured[
        (featured["team_id"] == BOS_ID) & (featured["game_id"] != neutral_id)
    ].sort_values("game_date").reset_index(drop=True)
    assert bos["site_streak"].tolist() == [1, 2, 3, 4, 5, 6]
    assert np.isnan(bos.loc[0, "travel_miles"])
    assert bos["travel_miles"].iloc[1:].tolist() == [0.0] * 5


def test_travel_miles_values_on_venue_change():
    # Sede fija: NaN en el primer partido y 0 millas despues.
    featured = add_team_features(build_team_games(make_raw(n_games=4)))
    bos = featured[featured["team_id"] == BOS_ID].sort_values("game_date").reset_index(drop=True)
    assert np.isnan(bos.loc[0, "travel_miles"])
    assert bos["travel_miles"].iloc[1:].tolist() == [0.0, 0.0, 0.0]
    assert bos["site_streak"].tolist() == [1, 2, 3, 4]

    # Juego 2 en LA: BOS viaja BOS -> LA -> BOS con millas positivas.
    raw = make_raw(n_games=4)
    raw.loc[(raw["game_id"] == "0022500002") & (raw["team_abbreviation"] == "BOS"), "matchup"] = "BOS @ LAL"
    raw.loc[(raw["game_id"] == "0022500002") & (raw["team_abbreviation"] == "LAL"), "matchup"] = "LAL vs. BOS"
    featured = add_team_features(build_team_games(raw))
    bos = featured[featured["team_id"] == BOS_ID].sort_values("game_date").reset_index(drop=True)
    assert np.isnan(bos.loc[0, "travel_miles"])
    assert bos.loc[1, "travel_miles"] == 0.0
    assert bos.loc[2, "travel_miles"] > 0.0  # BOS -> LA
    assert bos.loc[3, "travel_miles"] > 0.0  # LA -> BOS
    # local, local, visitante, local: la racha que termina queda en prev.
    assert bos["site_streak"].tolist() == [1, 2, 1, 1]
    assert bos["prev_site_streak"].tolist() == [0, 0, 2, 1]


def test_site_features_do_not_leak_from_future_games():
    base = add_team_features(build_team_games(make_raw(n_games=6)))
    raw = make_raw(n_games=6)
    # Voltea la sede del ultimo partido: los primeros 5 no pueden cambiar.
    raw.loc[(raw["game_id"] == "0022500005") & (raw["team_abbreviation"] == "BOS"), "matchup"] = "BOS @ LAL"
    raw.loc[(raw["game_id"] == "0022500005") & (raw["team_abbreviation"] == "LAL"), "matchup"] = "LAL vs. BOS"
    changed = add_team_features(build_team_games(raw))

    for team in (BOS_ID, LAL_ID):
        before = (
            base[base["team_id"] == team].sort_values("game_date").reset_index(drop=True).iloc[:5]
        )
        after = (
            changed[changed["team_id"] == team].sort_values("game_date").reset_index(drop=True).iloc[:5]
        )
        for column in ("site_streak", "prev_site_streak", "travel_miles"):
            pd.testing.assert_series_equal(before[column], after[column])


def test_feature_row_site_and_travel_branches():
    state = build_team_state(build_team_games(make_raw(n_games=6)))
    state["elo"] = 1500.0
    for window in LEAGUE_WINDOWS:
        state[f"league_total_roll{window}"] = 222.0
    state["month"] = 1
    bos = state[state["team_abbreviation"] == "BOS"].iloc[0]
    lal = state[state["team_abbreviation"] == "LAL"].iloc[0]

    # Repite sede: BOS siempre local, LAL siempre visitante (racha 6 c/u).
    row = build_feature_row(bos, lal)
    assert row.loc[0, "site_streak_home"] == 7.0
    assert row.loc[0, "prev_site_streak_home"] == 0.0
    assert row.loc[0, "site_streak_away"] == 7.0
    assert row.loc[0, "prev_site_streak_away"] == 0.0
    # Ambos terminaron en la arena de BOS (BOS de local, LAL de visitante
    # alla): el partido es en BOS -> 0 millas para ambos.
    assert row.loc[0, "travel_miles_home"] == 0.0
    assert row.loc[0, "travel_miles_away"] == 0.0
    assert row.loc[0, "travel_sum"] == 0.0
    assert row.loc[0, "streak_diff"] == 0.0

    # Cambio de sede: LAL de local (su ultimo juego fue visitante) y BOS de
    # visitante (su ultimo juego fue local); el partido es en la arena de LAL.
    row2 = build_feature_row(lal, bos)
    assert row2.loc[0, "site_streak_home"] == 1.0
    assert row2.loc[0, "prev_site_streak_home"] == 6.0
    assert row2.loc[0, "site_streak_away"] == 1.0
    assert row2.loc[0, "prev_site_streak_away"] == 6.0
    assert row2.loc[0, "travel_miles_home"] > 0.0  # BOS -> LA
    assert row2.loc[0, "travel_miles_away"] > 0.0  # BOS -> LA
    assert row2.loc[0, "travel_sum"] > 0.0
    assert row2.loc[0, "streak_diff"] == 0.0  # 1 - 1


def test_team_state_describes_the_next_game():
    team_games = build_team_games(make_raw(n_games=8))
    state = build_team_state(team_games)
    bos = state[state["team_abbreviation"] == "BOS"].iloc[0]

    assert bos["pts_roll10"] == pytest.approx(np.mean([100, 101, 102, 103, 104, 105, 106, 107]))
    assert bos["days_rest"] == 3.0
    assert bos["season_game_no"] == 9

    next_day = _state_as_of(bos, pd.Timestamp(bos["last_game_date"]) + pd.Timedelta(days=1))
    assert next_day["days_rest"] == 1.0
    assert next_day["is_b2b"] == 1
    # Del 9 al 16 de enero: partidos el 9, 11, 13 y 15.
    assert next_day["games_last_7d"] == 4


def test_state_as_of_new_season_applies_carryover():
    state = build_team_state(build_team_games(make_raw(n_games=6)))
    bos = state[state["team_abbreviation"] == "BOS"].iloc[0].copy()
    bos["elo"] = 1600.0
    # BOS termino la temporada con racha 6 de local y sede conocida.
    assert bos["last_site_streak"] == 6.0
    assert bos["last_site_is_home"] == True  # noqa: E712 - comparacion explicita

    updated = _state_as_of(bos, pd.Timestamp("2026-10-22"))
    assert updated["elo"] == pytest.approx(1575.0)
    assert updated["season_game_no"] == 1
    assert updated["days_rest"] == 10.0
    # La sede/viaje se reinician como al empezar temporada: el proximo
    # partido queda en racha 1 (0 + 1) y el origen de viaje es desconocido.
    assert updated["last_site_streak"] == 0.0
    assert np.isnan(updated["last_game_site_venue"])


def test_feature_row_matches_model_contract():
    team_games = build_team_games(make_raw(n_games=10))
    state = build_team_state(team_games)
    state["elo"] = 1500.0
    for window in LEAGUE_WINDOWS:
        state[f"league_total_roll{window}"] = 222.0
    state["month"] = 1

    home = state[state["team_abbreviation"] == "BOS"].iloc[0]
    away = state[state["team_abbreviation"] == "LAL"].iloc[0]
    row = build_feature_row(home, away)

    assert list(row.columns) == list(MODEL_FEATURES)
    assert len(row) == 1
    assert not row.isna().any(axis=None)
    for column in BASE_FEATURES:
        assert f"{column}_home" in MODEL_FEATURES
        assert f"{column}_away" in MODEL_FEATURES


def test_meta_columns_are_never_features():
    assert set(META_COLUMNS).isdisjoint(set(MODEL_FEATURES))


def test_selected_features_exist_in_dataset():
    assert set(SELECTED_FEATURES).issubset(set(MODEL_FEATURES))
    assert len(SELECTED_FEATURES) == len(set(SELECTED_FEATURES))


def test_league_context_excludes_all_games_from_the_same_date():
    dates = list(pd.date_range("2026-01-01", periods=20, freq="D"))
    frame = pd.DataFrame(
        {
            "game_date": dates + [pd.Timestamp("2026-01-21")] * 2,
            "game_id": [f"{index:03d}" for index in range(22)],
            "total_points": list(range(200, 220)) + [300, 400],
        }
    )

    featured = add_league_context(frame)
    same_day = featured[featured["game_date"] == pd.Timestamp("2026-01-21")]

    expected = float(np.mean(range(200, 220)))
    assert len(same_day) == 2
    for window in LEAGUE_WINDOWS:
        assert same_day[f"league_total_roll{window}"].tolist() == pytest.approx(
            [expected, expected]
        )


def test_season_split_is_temporal():
    frame = pd.DataFrame(
        {
            "season": ["2023-24", "2024-25", "2025-26"],
            "game_date": pd.to_datetime(["2024-04-01", "2025-04-01", "2026-04-01"]),
            "game_id": ["a", "b", "c"],
        }
    )
    train, validation, test = split_by_season(frame)
    assert len(train) == 1 and len(validation) == 1 and len(test) == 1
    assert train["game_date"].max() < validation["game_date"].min()
    assert validation["game_date"].max() < test["game_date"].min()
