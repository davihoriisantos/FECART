import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["SECRET_KEY"] = "test-secret-key-that-is-not-used-in-production"
os.environ["ENVIRONMENT"] = "development"
os.environ["DATABASE_URL"] = (
    f"sqlite:///{(Path(tempfile.gettempdir()) / 'floodguard_test.db').as_posix()}"
)

repo_dir = str(Path(__file__).resolve().parent.parent.parent)
if repo_dir not in sys.path:
    sys.path.insert(0, repo_dir)

from fastapi.testclient import TestClient

from BackEnd.app.main import app
from BackEnd.app.services import prediction_service

client = TestClient(app)


def test_ml_model_artifact_loads_and_meets_size_limit():
    prediction_service.reset_ml_cache()
    bundle = prediction_service._get_ml_bundle()
    assert bundle is not None
    assert "model" in bundle
    assert "model_name" in bundle
    assert prediction_service._MODEL_PATH.stat().st_size < 2 * 1024 * 1024


def test_dry_day_gatekeeper_keeps_risk_below_20_percent():
    prediction_service.reset_ml_cache()
    result = prediction_service.calculate_predictive_risk(
        rain_factor=0.0,
        river_factor=80.0,
        terrain_factor=85.0,
        historical_factor=90.0,
        current_rain_mm_h=0.0,
        accumulated_24h_mm=0.0,
        chuva_3h_mm=0.0,
        nivel_rio_pct=80.0,
        distancia_rio_m=100.0,
        altitude_m=718.0,
    )
    assert result["motor"] == "ml_hibrido"
    assert result["probabilidade"] < 20.0
    assert result["nivel_risco"] == "baixo"


def test_severe_storm_in_floodplain_triggers_high_or_critical_risk():
    prediction_service.reset_ml_cache()
    result = prediction_service.calculate_predictive_risk(
        rain_factor=95.0,
        river_factor=92.0,
        terrain_factor=85.0,
        historical_factor=88.0,
        current_rain_mm_h=45.0,
        accumulated_24h_mm=90.0,
        chuva_3h_mm=65.0,
        nivel_rio_pct=92.0,
        distancia_rio_m=80.0,
        altitude_m=718.0,
    )
    assert result["motor"] == "ml_hibrido"
    assert result["nivel_risco"] in ("alto", "critico")
    assert result["probabilidade"] >= 75.0


def test_fallback_when_model_file_missing():
    prediction_service.reset_ml_cache()
    missing_path = Path(tempfile.gettempdir()) / "nonexistent_flood_model.joblib"
    missing_weights = Path(tempfile.gettempdir()) / "nonexistent_weights.json"
    with patch.object(prediction_service, "_MODEL_PATH", missing_path), patch.object(
        prediction_service, "_WEIGHTS_PATH", missing_weights
    ):
        result = prediction_service.calculate_predictive_risk(
            rain_factor=80.0,
            river_factor=70.0,
            terrain_factor=60.0,
            historical_factor=75.0,
            current_rain_mm_h=20.0,
            accumulated_24h_mm=45.0,
        )
    prediction_service.reset_ml_cache()
    assert result["motor"] == "deterministico_fallback"
    assert result["modelo_ml"] == "deterministico_50_30_20"
    assert result["probabilidade"] > 50.0


def test_model_metrics_endpoint_returns_200_and_recall_above_80():
    response = client.get("/api/dashboard/model-metrics")
    assert response.status_code == 200
    data = response.json()
    assert "modelo" in data
    assert data["metricas_teste_2025"]["recall"] >= 0.80
    assert "matriz_confusao" in data
    assert "importancia_variaveis_pct" in data


def test_predict_endpoint_returns_hybrid_ml_prediction():
    res_dry = client.post(
        "/api/dashboard/predict",
        json={"current_rain_mm_h": 0.0, "accumulated_24h_mm": 0.0, "historical_factor": 85.0},
    )
    assert res_dry.status_code == 200
    assert res_dry.json()["motor"] == "ml_hibrido"
    assert res_dry.json()["probabilidade"] < 20.0

    res_storm = client.post(
        "/api/dashboard/predict",
        json={
            "current_rain_mm_h": 40.0,
            "accumulated_24h_mm": 80.0,
            "chuva_3h_mm": 60.0,
            "nivel_rio_pct": 90.0,
            "distancia_rio_m": 80.0,
            "altitude_m": 718.0,
            "historical_factor": 88.0,
        },
    )
    assert res_storm.status_code == 200
    assert res_storm.json()["motor"] == "ml_hibrido"
    assert res_storm.json()["nivel_risco"] in ("alto", "critico")
