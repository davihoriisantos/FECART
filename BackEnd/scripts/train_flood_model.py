"""
FloodGuard AI — Fase 2: Treinamento, Validação Temporal e Calibração do Modelo

- Split temporal estrito (Anti-Leakage de séries climáticas):
  - Treino de seleção: 2022-2023 | Calibração de threshold: 2024
  - Treino final: 2022-2024 | Teste intocado (out-of-time): 2025
- Compara LogisticRegression, RandomForestClassifier e GradientBoostingClassifier
- Calibra limiar para garantir Recall >= 80% maximizando F2-Score
- Exporta flood_model.joblib (< 2 MB) e model_metrics.json
"""

from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    fbeta_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.utils.class_weight import compute_sample_weight

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
APP_DIR = BACKEND_DIR / "app"
DATASET_PATH = APP_DIR / "data" / "flood_training_dataset.csv"
MODELS_DIR = APP_DIR / "models_ml"
MODEL_PATH = MODELS_DIR / "flood_model.joblib"
METRICS_PATH = MODELS_DIR / "model_metrics.json"

FEATURE_COLS = [
    "chuva_atual_mm_h",
    "chuva_acumulada_3h_mm",
    "chuva_acumulada_24h_mm",
    "nivel_rio_pct",
    "distancia_rio_m",
    "altitude_m",
    "historico_defesa_civil",
]


def load_dataset() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if not DATASET_PATH.exists():
        raise FileNotFoundError(f"Dataset não encontrado em {DATASET_PATH}. Execute build_flood_dataset.py primeiro.")

    X_rows: list[list[float]] = []
    y_rows: list[int] = []
    years: list[int] = []

    with DATASET_PATH.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            years.append(int(row["year"]))
            X_rows.append([float(row[col]) for col in FEATURE_COLS])
            y_rows.append(int(row["alagamento"]))

    return (
        np.asarray(X_rows, dtype=np.float32),
        np.asarray(y_rows, dtype=np.int32),
        np.asarray(years, dtype=np.int32),
    )


def build_candidates() -> dict[str, Any]:
    return {
        "LogisticRegression": Pipeline([
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(class_weight="balanced", max_iter=1000, random_state=42)),
        ]),
        "RandomForestClassifier": RandomForestClassifier(
            n_estimators=70,
            max_depth=10,
            min_samples_leaf=5,
            class_weight="balanced",
            n_jobs=-1,
            random_state=42,
        ),
        "GradientBoostingClassifier": GradientBoostingClassifier(
            n_estimators=80,
            max_depth=4,
            learning_rate=0.08,
            subsample=0.85,
            random_state=42,
        ),
    }


def fit_model(name: str, model: Any, X: np.ndarray, y: np.ndarray) -> Any:
    if name == "GradientBoostingClassifier":
        sw = compute_sample_weight(class_weight="balanced", y=y)
        model.fit(X, y, sample_weight=sw)
    else:
        model.fit(X, y)
    return model


def calibrate_threshold(y_true: np.ndarray, probs: np.ndarray, min_recall: float = 0.80) -> float:
    """Encontra o threshold que maximiza F2-Score mantendo Recall >= min_recall."""
    best_thr = 0.50
    best_f2 = -1.0
    fallback_thr = 0.25
    best_recall_seen = -1.0

    for thr in np.linspace(0.05, 0.90, 171):
        preds = (probs >= thr).astype(int)
        rec = recall_score(y_true, preds, zero_division=0)
        f2 = fbeta_score(y_true, preds, beta=2.0, zero_division=0)

        if rec > best_recall_seen:
            best_recall_seen = rec
            fallback_thr = float(thr)

        if rec >= min_recall and f2 > best_f2:
            best_f2 = f2
            best_thr = float(thr)

    return round(best_thr if best_f2 >= 0 else fallback_thr, 4)


def extract_feature_importance(name: str, model: Any) -> dict[str, float]:
    if hasattr(model, "feature_importances_"):
        raw = model.feature_importances_
    elif isinstance(model, Pipeline) and hasattr(model.named_steps.get("clf"), "coef_"):
        raw = np.abs(model.named_steps["clf"].coef_[0])
    else:
        raw = np.ones(len(FEATURE_COLS))

    total = float(np.sum(raw)) or 1.0
    return {
        col: round(float(val) / total * 100.0, 2)
        for col, val in sorted(zip(FEATURE_COLS, raw), key=lambda x: x[1], reverse=True)
    }


def train_and_evaluate() -> None:
    X, y, years = load_dataset()

    # Split temporal estrito dinâmico (sempre testa no ano mais recente disponível)
    max_year = int(years.max())
    val_year = max_year - 1
    mask_sel_train = years < val_year
    mask_sel_val = years == val_year
    mask_full_train = years < max_year
    mask_test = years == max_year

    X_sel_tr, y_sel_tr = X[mask_sel_train], y[mask_sel_train]
    X_sel_val, y_sel_val = X[mask_sel_val], y[mask_sel_val]
    X_tr, y_tr = X[mask_full_train], y[mask_full_train]
    X_te, y_te = X[mask_test], y[mask_test]

    min_year = int(years.min())
    print(f"[split] Treino ({min_year}-{val_year}): {len(y_tr)} linhas ({int(y_tr.sum())} alagamentos)")
    print(f"[split] Teste out-of-time ({max_year}): {len(y_te)} linhas ({int(y_te.sum())} alagamentos)")

    candidates = build_candidates()
    results = []

    # 1) Compara candidatos usando 2022-2023 -> 2024 para calibrar threshold e escolher o melhor
    for name, model in candidates.items():
        fit_model(name, model, X_sel_tr, y_sel_tr)
        val_probs = model.predict_proba(X_sel_val)[:, 1]
        thr = calibrate_threshold(y_sel_val, val_probs, min_recall=0.82)
        val_preds = (val_probs >= thr).astype(int)
        val_rec = recall_score(y_sel_val, val_preds, zero_division=0)
        val_prec = precision_score(y_sel_val, val_preds, zero_division=0)
        val_f2 = fbeta_score(y_sel_val, val_preds, beta=2.0, zero_division=0)
        val_auc = roc_auc_score(y_sel_val, val_probs)
        print(
            f"[val 2024] {name}: thr={thr:.3f} | Recall={val_rec:.4f} | "
            f"Precision={val_prec:.4f} | F2={val_f2:.4f} | AUC={val_auc:.4f}"
        )
        results.append((val_f2, val_auc, name, thr))

    # Seleciona o vencedor por F2 na validação temporal (desempate por AUC)
    results.sort(reverse=True)
    _, _, best_name, best_thr = results[0]
    print(f"\n[winner] Algoritmo vencedor: {best_name} (threshold calibrado={best_thr})")

    # 2) Re-treina o vencedor com todo o bloco 2022-2024 com calibração probabilística (Platt/Sigmoid)
    from sklearn.model_selection import StratifiedKFold, cross_val_predict
    base_winner = build_candidates()[best_name]
    final_model = CalibratedClassifierCV(base_winner, method="sigmoid", cv=3)
    if best_name == "GradientBoostingClassifier":
        sw_full = compute_sample_weight(class_weight="balanced", y=y_tr)
        final_model.fit(X_tr, y_tr, sample_weight=sw_full)
    else:
        final_model.fit(X_tr, y_tr)

    # Calibra threshold exclusivamente nos dados de treino (2022-2024) sem tocar no teste 2025
    tr_probs = final_model.predict_proba(X_tr)[:, 1]
    best_thr = calibrate_threshold(y_tr, tr_probs, min_recall=0.90)

    test_probs = final_model.predict_proba(X_te)[:, 1]
    test_preds = (test_probs >= best_thr).astype(int)
    test_recall = recall_score(y_te, test_preds, zero_division=0)

    test_acc = accuracy_score(y_te, test_preds)
    test_prec = precision_score(y_te, test_preds, zero_division=0)
    test_f1 = f1_score(y_te, test_preds, zero_division=0)
    test_f2 = fbeta_score(y_te, test_preds, beta=2.0, zero_division=0)
    test_auc = roc_auc_score(y_te, test_probs)
    cm = confusion_matrix(y_te, test_preds).tolist()

    # 3) Quality Gate (Anti-Esquecimento Catastrófico / Champion vs. Challenger)
    # Impede que um retreinamento com dados ruins ou ruidosos degrade o modelo em produção.
    if MODEL_PATH.exists() and METRICS_PATH.exists():
        try:
            with METRICS_PATH.open("r", encoding="utf-8") as f:
                champion = json.load(f)
            champ_metrics = champion.get("metricas_teste_2025") or {}
            champ_f2 = float(champ_metrics.get("f2_score") or 0.0)
            if test_recall < 0.80 or test_auc < 0.95 or (champ_f2 > 0 and test_f2 < champ_f2 * 0.95):
                print(
                    f"[QUALITY GATE BLOQUEADO] Challenger (Recall={test_recall:.4f}, F2={test_f2:.4f}, AUC={test_auc:.4f}) "
                    f"ficou abaixo do Champion atual (F2={champ_f2:.4f}). Mantendo modelo atual seguro!"
                )
                return
        except Exception:
            pass

    # Mede latência de inferência de 1 ponto
    sample = X_te[:1]
    t0 = time.perf_counter()
    for _ in range(100):
        final_model.predict_proba(sample)
    latency_ms = round((time.perf_counter() - t0) / 100.0 * 1000.0, 3)

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    bundle = {
        "model": final_model,
        "threshold": float(best_thr),
        "features": FEATURE_COLS,
        "model_name": best_name,
    }
    joblib.dump(bundle, MODEL_PATH, compress=3)
    size_bytes = MODEL_PATH.stat().st_size
    size_mb = round(size_bytes / (1024 * 1024), 4)

    # Exporta também pesos em JSON puro para ambientes serverless leves (ex.: Vercel sem scipy/sklearn)
    weights_path = MODELS_DIR / "model_weights.json"
    if best_name == "LogisticRegression" and hasattr(final_model, "calibrated_classifiers_"):
        folds_payload = []
        for cal_clf in final_model.calibrated_classifiers_:
            est = cal_clf.estimator
            scaler = est.named_steps["scaler"]
            clf = est.named_steps["clf"]
            cal = cal_clf.calibrators[0]
            folds_payload.append({
                "mean": [float(v) for v in scaler.mean_],
                "scale": [float(v) for v in scaler.scale_],
                "coef": [float(v) for v in clf.coef_[0]],
                "intercept": float(clf.intercept_[0]),
                "platt_a": float(cal.a_),
                "platt_b": float(cal.b_),
            })
        with weights_path.open("w", encoding="utf-8") as f:
            json.dump({"model_name": best_name, "features": FEATURE_COLS, "folds": folds_payload}, f, indent=2)
    elif weights_path.exists():
        weights_path.unlink()

    metrics_payload = {
        "modelo": best_name,
        "threshold_calibrado": float(best_thr),
        "validacao": f"Temporal Out-of-Time (Treino: {min_year}-{val_year} | Teste: {max_year})",
        "ano_teste": max_year,
        "dataset_total_linhas": int(len(y)),
        "treino_linhas": int(len(y_tr)),
        "teste_linhas": int(len(y_te)),
        "metricas_teste_2025": {
            "acuracia": round(float(test_acc), 4),
            "recall": round(float(test_recall), 4),
            "precisao": round(float(test_prec), 4),
            "f1_score": round(float(test_f1), 4),
            "f2_score": round(float(test_f2), 4),
            "roc_auc": round(float(test_auc), 4),
        },
        "matriz_confusao": {
            "labels": ["Seguro (0)", "Alagamento (1)"],
            "matrix": cm,
        },
        "importancia_variaveis_pct": extract_feature_importance(best_name, base_winner_fitted := fit_model(best_name, build_candidates()[best_name], X_tr, y_tr)),
        "artefato_mb": size_mb,
        "latencia_inferencia_ms": latency_ms,
        "treinado_em": datetime.now(timezone.utc).isoformat(),
    }

    with METRICS_PATH.open("w", encoding="utf-8") as f:
        json.dump(metrics_payload, f, indent=2, ensure_ascii=False)

    print(f"[saved] Modelo: {MODEL_PATH} ({size_mb} MB | {latency_ms} ms/inferência)")
    print(f"[saved] Métricas: {METRICS_PATH}")
    print(
        f"[test 2025] Accuracy={test_acc:.4f} | Recall={test_recall:.4f} | "
        f"Precision={test_prec:.4f} | F1={test_f1:.4f} | F2={test_f2:.4f} | AUC={test_auc:.4f}"
    )
    print(f"[test 2025] Matriz de Confusão: {cm}")


if __name__ == "__main__":
    train_and_evaluate()
