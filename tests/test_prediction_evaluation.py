import pandas as pd
import pytest

from nba_ml.models.evaluation import evaluate_prediction_history


def test_evaluate_prediction_history_metrics():
    predictions = pd.DataFrame([
        {"id": 1, "predicted_total": 220.0, "line": 215.5, "probability_over": 0.8,
         "predicted_winner": "Team A"},
        {"id": 2, "predicted_total": 230.0, "line": 225.5, "probability_over": 0.2,
         "predicted_winner": "Team B"},
    ])
    results = pd.DataFrame([
        {"prediction_id": 1, "actual_total": 230.0, "hit": True,
         "actual_winner": "team a"},
        {"prediction_id": 2, "actual_total": 220.0, "hit": False,
         "actual_winner": "team c"},
    ])

    result = evaluate_prediction_history(predictions, results)

    assert result["evaluated"] == 2
    assert result["total_mae"] == pytest.approx(10.0)
    assert result["total_hit_rate"] == pytest.approx(0.5)
    assert result["brier_score"] == pytest.approx(0.04)
    assert result["winner_accuracy"] == pytest.approx(0.5)
    assert result["winner_sample"] == 2
    assert result["calibration_sample"] == 2


def test_evaluator_excludes_push_from_probability_metrics():
    predictions = pd.DataFrame([
        {"id": 9, "predicted_total": 225.0, "line": 225.5, "probability_over": 0.6}
    ])
    results = pd.DataFrame([
        {"prediction_id": 9, "actual_total": 225.5, "hit": None}
    ])

    result = evaluate_prediction_history(predictions, results)

    assert result["evaluated"] == 1
    assert result["calibration_sample"] == 0
    assert result["brier_score"] is None


def test_evaluator_requires_prediction_id():
    with pytest.raises(ValueError, match="prediction_id"):
        evaluate_prediction_history(
            pd.DataFrame([{"predicted_total": 1}]),
            pd.DataFrame([{"actual_total": 1}]),
        )
