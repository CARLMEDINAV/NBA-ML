"""Evaluacion retrospectiva de predicciones guardadas sin reconstruirlas."""
from __future__ import annotations

import numpy as np
import pandas as pd


def evaluate_prediction_history(
    predictions: pd.DataFrame,
    results: pd.DataFrame,
    *,
    bins: int = 5,
) -> dict[str, object]:
    """Calcula MAE, hit rate, Brier/calibracion y accuracy de ganador.

    Ambas tablas deben compartir prediction_id; predictions puede usar id.
    """
    if bins < 1:
        raise ValueError("bins debe ser >= 1")
    pred = predictions.copy()
    actual = results.copy()
    if "prediction_id" not in pred.columns and "id" in pred.columns:
        pred = pred.rename(columns={"id": "prediction_id"})
    if "prediction_id" not in pred.columns or "prediction_id" not in actual.columns:
        raise ValueError("Ambas tablas deben incluir prediction_id")
    if "predicted_total" not in pred.columns or "actual_total" not in actual.columns:
        raise ValueError("Faltan predicted_total o actual_total")

    joined = pred.merge(actual, on="prediction_id", how="inner", suffixes=("", "_result"))
    joined["predicted_total"] = pd.to_numeric(joined["predicted_total"], errors="coerce")
    joined["actual_total"] = pd.to_numeric(joined["actual_total"], errors="coerce")
    valid = joined.dropna(subset=["predicted_total", "actual_total"]).copy()
    errors = valid["actual_total"] - valid["predicted_total"]
    summary: dict[str, object] = {
        "evaluated": int(len(valid)),
        "total_mae": float(errors.abs().mean()) if len(valid) else None,
        "total_bias": float(errors.mean()) if len(valid) else None,
    }

    if "hit" in valid.columns and valid["hit"].notna().any():
        hit = valid["hit"].astype("boolean").dropna().astype(bool)
        summary["total_hit_rate"] = float(hit.mean())
        summary["total_hit_count"] = int(hit.sum())
        summary["total_hit_sample"] = int(len(hit))
    else:
        summary["total_hit_rate"] = None

    if "probability_over" in valid.columns and "line" in valid.columns:
        probability = pd.to_numeric(valid["probability_over"], errors="coerce")
        line = pd.to_numeric(valid["line"], errors="coerce")
        settled = valid["actual_total"] != line
        settled &= probability.notna() & probability.between(0, 1) & line.notna()
        calibration = valid.loc[settled].copy()
        calibration["probability_over"] = probability.loc[settled]
        calibration["over_actual"] = (calibration["actual_total"] > line.loc[settled]).astype(float)
        p = calibration["probability_over"].to_numpy(dtype=float)
        y = calibration["over_actual"].to_numpy(dtype=float)
        summary["brier_score"] = float(np.mean((p - y) ** 2)) if len(p) else None
        rows = []
        if len(p):
            edges = np.linspace(0.0, 1.0, bins + 1)
            calibration["probability_bin"] = pd.cut(
                calibration["probability_over"], bins=edges, include_lowest=True
            )
            for interval, group in calibration.groupby("probability_bin", observed=False):
                if group.empty:
                    continue
                rows.append({
                    "bin": str(interval),
                    "count": int(len(group)),
                    "mean_probability": float(group["probability_over"].mean()),
                    "observed_over_rate": float(group["over_actual"].mean()),
                })
        summary["calibration"] = rows
        summary["calibration_sample"] = int(len(calibration))

    if "winner_hit" in valid.columns and valid["winner_hit"].notna().any():
        winner = valid["winner_hit"].astype("boolean").dropna().astype(bool)
        summary["winner_accuracy"] = float(winner.mean())
        summary["winner_correct"] = int(winner.sum())
        summary["winner_sample"] = int(len(winner))
    elif {"predicted_winner", "actual_winner"}.issubset(valid.columns):
        predicted = valid["predicted_winner"].astype("string").str.strip().str.casefold()
        actual_winner = valid["actual_winner"].astype("string").str.strip().str.casefold()
        known = predicted.notna() & actual_winner.notna() & predicted.ne("") & actual_winner.ne("")
        summary["winner_accuracy"] = float((predicted[known] == actual_winner[known]).mean()) if known.any() else None
        summary["winner_correct"] = int((predicted[known] == actual_winner[known]).sum())
        summary["winner_sample"] = int(known.sum())
    else:
        summary["winner_accuracy"] = None
    return summary
