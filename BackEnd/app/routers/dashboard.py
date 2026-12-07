from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import func, case
from datetime import datetime, timezone
from typing import Optional
from ..database import get_db
from ..models.sensor import Sensor
from ..models.alert import Alert
from ..models.zone import RiskZone
from ..services.prediction_service import (
    fetch_open_meteo_forecast,
    fetch_nowcast_weather,
    get_ml_model_metrics,
    calculate_predictive_risk,
)

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

@router.get("/stats")
def get_stats(db: Session = Depends(get_db)):
    total_sensores, sensores_ativos = db.query(
        func.count(Sensor.id),
        func.coalesce(func.sum(case((Sensor.status == 'ativo', 1), else_=0)), 0),
    ).one()
    total_alertas_ativos = db.query(func.count(Alert.id)).filter(Alert.ativo == True).scalar() or 0
    zonas_criticas, zonas_alerta = db.query(
        func.coalesce(func.sum(case((RiskZone.nivel_risco == 'critico', 1), else_=0)), 0),
        func.coalesce(func.sum(case((RiskZone.nivel_risco == 'alto', 1), else_=0)), 0),
    ).one()
    
    return {
        "total_sensores": int(total_sensores or 0),
        "sensores_ativos": int(sensores_ativos or 0),
        "total_alertas_ativos": int(total_alertas_ativos),
        "zonas_criticas": int(zonas_criticas or 0),
        "zonas_alerta": int(zonas_alerta or 0),
        "ultima_atualizacao": datetime.now(timezone.utc).isoformat()
    }

@router.get("/precipitation")
def get_precipitation(
    hours: int = 24,
    lat: float = -23.5505,
    lon: float = -46.6333,
):
    """Retorna precipitação horária real da Open-Meteo, sem consultar mocks."""
    weather = fetch_open_meteo_forecast(lat, lon)
    if weather.get("source") != "open-meteo":
        return weather

    hourly = weather.get("hourly", {})
    timestamps = hourly.get("time", [])
    values = hourly.get("precipitation", hourly.get("rain", []))
    limit = max(1, min(int(hours), 48))
    current_time = (weather.get("current") or {}).get("time", "")
    current_index = next(
        (index for index, value in enumerate(timestamps) if value.startswith(current_time[:13])),
        0,
    )
    end_index = min(len(timestamps), current_index + limit)
    return {
        "source": "open-meteo",
        "lat": lat,
        "lon": lon,
        "precipitation": [
            {"timestamp": timestamps[index], "valor": float(values[index] or 0.0)}
            for index in range(current_index, end_index)
            if index < len(values)
        ],
    }

@router.get("/risk-summary")
def get_risk_summary(db: Session = Depends(get_db)):
    zones = db.query(RiskZone).all()
    return [{"zone_name": z.nome, "nivel_risco": z.nivel_risco, "probabilidade": z.probabilidade_enchente} for z in zones]

@router.get("/weather")
def get_live_weather(lat: float = -23.5505, lon: float = -46.6333):
    """Retorna clima real processado pelo serviço preditivo compartilhado."""
    return fetch_open_meteo_forecast(lat, lon)

@router.get("/nowcast")
def get_nowcast_weather(lat: float = -23.5505, lon: float = -46.6333):
    """Retorna clima em tempo real (Nowcasting) para cards de temperatura, condição, umidade, vento e chuva agora."""
    return fetch_nowcast_weather(lat, lon)


class PredictRiskRequest(BaseModel):
    current_rain_mm_h: float = 0.0
    accumulated_24h_mm: float = 0.0
    chuva_3h_mm: Optional[float] = None
    nivel_rio_pct: Optional[float] = None
    distancia_rio_m: float = 500.0
    altitude_m: float = 730.0
    historical_factor: float = 40.0
    rain_factor: Optional[float] = None
    river_factor: Optional[float] = None
    terrain_factor: float = 50.0


@router.post("/predict")
def predict_point_risk(payload: PredictRiskRequest):
    """Executa inferência híbrida (ML scikit-learn + trava física) para um ponto do mapa."""
    rain_f = payload.rain_factor if payload.rain_factor is not None else min(
        100.0, (payload.current_rain_mm_h / 25.0) * 60.0 + (payload.accumulated_24h_mm / 60.0) * 40.0
    )
    river_f = payload.river_factor if payload.river_factor is not None else (
        payload.nivel_rio_pct if payload.nivel_rio_pct is not None else 35.0
    )
    return calculate_predictive_risk(
        rain_factor=rain_f,
        river_factor=river_f,
        terrain_factor=payload.terrain_factor,
        historical_factor=payload.historical_factor,
        current_rain_mm_h=payload.current_rain_mm_h,
        accumulated_24h_mm=payload.accumulated_24h_mm,
        chuva_3h_mm=payload.chuva_3h_mm,
        nivel_rio_pct=payload.nivel_rio_pct,
        distancia_rio_m=payload.distancia_rio_m,
        altitude_m=payload.altitude_m,
    )


@router.get("/model-metrics")
def get_model_metrics():
    """Retorna métricas reais de validação do modelo de Machine Learning treinado."""
    metrics = get_ml_model_metrics()
    if metrics is None:
        raise HTTPException(
            status_code=404,
            detail="Métricas do modelo ML não encontradas. Execute train_flood_model.py.",
        )
    return metrics
