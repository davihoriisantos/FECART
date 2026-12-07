"""Motor híbrido de risco de enchente do FloodGuard AI (ML scikit-learn + trava física)."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, Optional
import time

try:
    import joblib
except ImportError:
    joblib = None

try:
    import numpy as np
except ImportError:
    np = None

import requests

from sqlalchemy.orm import Session

from ..config import settings
from ..models.zone import RiskZone

_MODELS_ML_DIR = Path(__file__).resolve().parent.parent / "models_ml"
_MODEL_PATH = _MODELS_ML_DIR / "flood_model.joblib"
_WEIGHTS_PATH = _MODELS_ML_DIR / "model_weights.json"
_METRICS_PATH = _MODELS_ML_DIR / "model_metrics.json"
_ml_bundle: Optional[dict[str, Any]] = None
_ml_weights: Optional[dict[str, Any]] = None
_ml_load_attempted: bool = False


def _get_ml_bundle() -> Optional[dict[str, Any]]:
    """Carrega o modelo ML treinado (.joblib) em padrão singleton/lazy-loading."""
    global _ml_bundle, _ml_load_attempted
    if _ml_bundle is not None:
        return _ml_bundle
    if _ml_load_attempted or joblib is None:
        return None
    _ml_load_attempted = True
    try:
        if _MODEL_PATH.exists():
            loaded = joblib.load(_MODEL_PATH)
            if isinstance(loaded, dict) and "model" in loaded:
                _ml_bundle = loaded
    except Exception:
        _ml_bundle = None
    return _ml_bundle


def _get_ml_weights() -> Optional[dict[str, Any]]:
    """Carrega pesos leves em JSON puro (fallback serverless sem numpy/scikit-learn)."""
    global _ml_weights
    if _ml_weights is not None:
        return _ml_weights
    try:
        if _WEIGHTS_PATH.exists():
            with _WEIGHTS_PATH.open("r", encoding="utf-8") as f:
                _ml_weights = json.load(f)
    except Exception:
        _ml_weights = None
    return _ml_weights


def reset_ml_cache() -> None:
    """Reinicia o cache singleton do modelo (útil para testes)."""
    global _ml_bundle, _ml_weights, _ml_load_attempted
    _ml_bundle = None
    _ml_weights = None
    _ml_load_attempted = False


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _predict_pure_python_weights(vec: list[float]) -> Optional[tuple[float, str]]:
    weights = _get_ml_weights()
    if not weights or not weights.get("folds"):
        return None
    probs = []
    for fold in weights["folds"]:
        z = fold["intercept"]
        for x, m, s, c in zip(vec, fold["mean"], fold["scale"], fold["coef"]):
            z += ((x - m) / (s or 1.0)) * c
        # CalibratedClassifierCV (Platt sigmoid): P(y=1|f) = 1 / (1 + exp(a*f + b))
        df = z
        p = 1.0 / (1.0 + math.exp(max(-60.0, min(60.0, fold["platt_a"] * df + fold["platt_b"]))))
        probs.append(p)
    avg_prob = sum(probs) / len(probs) * 100.0
    return avg_prob, str(weights.get("model_name", "LogisticRegression"))


def get_ml_model_metrics() -> Optional[dict[str, Any]]:
    """Retorna as métricas reais do modelo treinado a partir de model_metrics.json."""
    if not _METRICS_PATH.exists():
        return None
    with _METRICS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def predict_ml_flood_probability(
    *,
    chuva_atual_mm_h: float,
    chuva_acumulada_3h_mm: float,
    chuva_acumulada_24h_mm: float,
    nivel_rio_pct: float,
    distancia_rio_m: float,
    altitude_m: float,
    historico_defesa_civil: float,
) -> Optional[tuple[float, str]]:
    """Executa inferência ML (0-100%) via .joblib ou pesos JSON leves (serverless)."""
    vec = [
        float(chuva_atual_mm_h),
        float(chuva_acumulada_3h_mm),
        float(chuva_acumulada_24h_mm),
        float(nivel_rio_pct),
        float(distancia_rio_m),
        float(altitude_m),
        float(historico_defesa_civil),
    ]
    bundle = _get_ml_bundle()
    if bundle and np is not None:
        features = np.array([vec], dtype=np.float32)
        prob = float(bundle["model"].predict_proba(features)[0][1]) * 100.0
        return prob, str(bundle.get("model_name", "scikit-learn"))
    return _predict_pure_python_weights(vec)


_weather_cache: dict[str, dict] = {}


def fetch_open_meteo_forecast(lat: float, lon: float) -> dict:
    """Obtém clima real da Open-Meteo com cache curto e TLS por ambiente."""
    coord_key = f"{round(lat, 3)}_{round(lon, 3)}"
    now = time.time()
    cached = _weather_cache.get(coord_key)
    if cached and now < cached["expires_at"]:
        return cached["data"]

    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=precipitation,rain,showers,temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m"
        "&hourly=precipitation,rain,showers,precipitation_probability,soil_moisture_0_to_1cm"
        "&daily=precipitation_sum,precipitation_probability_max"
        "&past_days=1&forecast_days=1&timezone=America%2FSao_Paulo"
    )
    errors = []
    data = None
    for trust_environment in (True, False):
        try:
            session = requests.Session()
            session.trust_env = trust_environment
            response = session.get(url, timeout=8, verify=settings.VERIFY_SSL)
            response.raise_for_status()
            candidate = response.json()
            if candidate.get("hourly") and candidate.get("current"):
                data = candidate
                break
            errors.append("Resposta sem dados horários ou atuais")
        except (requests.RequestException, ValueError) as exc:
            errors.append(str(exc))

    if not data and cached:
        return cached["data"]
    if not data:
        return {
            "error": "Serviço meteorológico temporariamente indisponível",
            "lat": lat,
            "lon": lon,
            "source": "unavailable",
            "details": errors[-1] if errors else "sem resposta",
        }

    current = data.get("current", {})
    hourly = data.get("hourly", {})
    current_rain = float(current.get("precipitation") or current.get("rain") or 0.0)
    hourly_precip = hourly.get("precipitation", [])
    hourly_times = hourly.get("time", [])
    current_time = current.get("time", "")
    current_idx = next(
        (index for index, value in enumerate(hourly_times) if value.startswith(current_time[:13])),
        len(hourly_times) - 8 if hourly_times else -1,
    )

    def accumulated(hours: int) -> float:
        if current_idx < 0:
            return 0.0
        return sum(
            float(hourly_precip[index] or 0.0)
            for index in range(max(0, current_idx - hours + 1), current_idx + 1)
            if index < len(hourly_precip)
        )

    today = current_time[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = data.get("daily", {})
    daily_times = daily.get("time", [])
    daily_sums = daily.get("precipitation_sum", [])
    today_sum = 0.0
    if today in daily_times:
        index = daily_times.index(today)
        if index < len(daily_sums):
            today_sum = float(daily_sums[index] or 0.0)

    payload = {
        "lat": lat,
        "lon": lon,
        "current_rain_mm_h": round(current_rain, 1),
        "accumulated_24h_mm": round(accumulated(24), 1),
        "accumulated_recent_3h_mm": round(accumulated(3), 1),
        "today_rain_sum_mm": round(today_sum, 1),
        "is_raining_now": current_rain > 0.0,
        "current": current,
        "hourly": hourly,
        "daily": daily,
        "source": "open-meteo",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    _weather_cache[coord_key] = {"data": payload, "expires_at": now + 180}
    return payload


_nowcast_cache: dict[str, dict] = {}

WMO_INFO = {
    0: ("Céu Limpo", "☀️"),
    1: ("Principalmente Limpo", "🌤️"),
    2: ("Parcialmente Nublado", "⛅"),
    3: ("Nublado", "☁️"),
    45: ("Nevoeiro", "🌫️"),
    48: ("Nevoeiro com Geada", "🌫️"),
    51: ("Garoa Leve", "🌦️"),
    53: ("Garoa Moderada", "🌦️"),
    55: ("Garoa Densa", "🌧️"),
    61: ("Chuva Fraca", "🌦️"),
    63: ("Chuva Moderada", "🌧️"),
    65: ("Chuva Forte", "🌧️"),
    80: ("Pancadas de Chuva Leves", "🌦️"),
    81: ("Pancadas de Chuva", "🌧️"),
    82: ("Pancadas Violentas", "⛈️"),
    95: ("Tempestade com Raios", "⛈️"),
    96: ("Tempestade com Granizo", "⛈️"),
    99: ("Tempestade Severa", "⛈️"),
}


def fetch_nowcast_weather(lat: float, lon: float) -> dict:
    """
    Busca clima em tempo real (Nowcasting / O 'Agora').
    Prioriza WeatherAPI / OpenWeatherMap se configuradas, com fallback
    robusto para Open-Meteo Current.
    """
    coord_key = f"{round(lat, 3)}_{round(lon, 3)}"
    now = time.time()
    cached = _nowcast_cache.get(coord_key)
    if cached and now < cached["expires_at"]:
        return cached["data"]

    # 1. Tentar WeatherAPI se chave configurada
    if settings.WEATHERAPI_KEY:
        try:
            url = f"https://api.weatherapi.com/v1/current.json?key={settings.WEATHERAPI_KEY}&q={lat},{lon}&lang=pt"
            res = requests.get(url, timeout=5, verify=settings.VERIFY_SSL)
            if res.status_code == 200:
                data = res.json()
                curr = data.get("current", {})
                cond = curr.get("condition", {})
                code = int(cond.get("code") or 0)
                text = cond.get("text", "Estável")
                is_storm = code in (1087, 1273, 1276, 1279, 1282) or any(
                    w in text.lower() for w in ("tempestade", "trovoada", "raio", "thunder")
                )
                payload = {
                    "source": "weatherapi",
                    "lat": lat,
                    "lon": lon,
                    "temperature": round(float(curr.get("temp_c") or 20.0), 1),
                    "feels_like": round(float(curr.get("feelslike_c") or curr.get("temp_c") or 20.0), 1),
                    "condition": text,
                    "condition_icon": "⛈️" if is_storm else ("🌧️" if float(curr.get("precip_mm") or 0) > 0 else "⛅"),
                    "humidity": int(curr.get("humidity") or 65),
                    "wind_kph": round(float(curr.get("wind_kph") or 10.0), 1),
                    "rain_mm_h": round(float(curr.get("precip_mm") or 0.0), 1),
                    "is_thunderstorm": is_storm,
                    "weather_code": code,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                _nowcast_cache[coord_key] = {"data": payload, "expires_at": now + 60}
                return payload
        except Exception:
            pass

    # 2. Tentar OpenWeatherMap se chave configurada
    if settings.OPENWEATHER_API_KEY:
        try:
            url = f"https://api.openweathermap.org/data/2.5/weather?lat={lat}&lon={lon}&appid={settings.OPENWEATHER_API_KEY}&units=metric&lang=pt_br"
            res = requests.get(url, timeout=5, verify=settings.VERIFY_SSL)
            if res.status_code == 200:
                data = res.json()
                main = data.get("main", {})
                wind = data.get("wind", {})
                w_list = data.get("weather", [{}])
                w0 = w_list[0] if w_list else {}
                code = int(w0.get("id") or 800)
                is_storm = w0.get("main") == "Thunderstorm" or (200 <= code <= 232)
                rain_dict = data.get("rain", {})
                rain_val = float(rain_dict.get("1h") or rain_dict.get("3h") or 0.0)
                payload = {
                    "source": "openweathermap",
                    "lat": lat,
                    "lon": lon,
                    "temperature": round(float(main.get("temp") or 20.0), 1),
                    "feels_like": round(float(main.get("feels_like") or main.get("temp") or 20.0), 1),
                    "condition": w0.get("description", "Estável").capitalize(),
                    "condition_icon": "⛈️" if is_storm else ("🌧️" if rain_val > 0 else "⛅"),
                    "humidity": int(main.get("humidity") or 65),
                    "wind_kph": round(float(wind.get("speed") or 3.0) * 3.6, 1),
                    "rain_mm_h": round(rain_val, 1),
                    "is_thunderstorm": is_storm,
                    "weather_code": code,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                _nowcast_cache[coord_key] = {"data": payload, "expires_at": now + 60}
                return payload
        except Exception:
            pass

    # 3. Fallback: Open-Meteo Current de alta resolução
    forecast_data = fetch_open_meteo_forecast(lat, lon)
    curr = forecast_data.get("current", {})
    rain_val = float(curr.get("precipitation") or curr.get("rain") or 0.0)
    w_code = int(curr.get("weather_code") or 1)
    cond_text, cond_icon = WMO_INFO.get(w_code, ("Estável", "🌤️"))
    is_storm = w_code in (82, 95, 96, 99)

    payload = {
        "source": "open-meteo-nowcast",
        "lat": lat,
        "lon": lon,
        "temperature": round(float(curr.get("temperature_2m") or 20.0), 1),
        "feels_like": round(float(curr.get("apparent_temperature") or curr.get("temperature_2m") or 20.0), 1),
        "condition": cond_text,
        "condition_icon": cond_icon,
        "humidity": int(curr.get("relative_humidity_2m") or 65),
        "wind_kph": round(float(curr.get("wind_speed_10m") or 10.0), 1),
        "rain_mm_h": round(rain_val, 1),
        "is_thunderstorm": is_storm,
        "weather_code": w_code,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _nowcast_cache[coord_key] = {"data": payload, "expires_at": now + 60}
    return payload


def _clamp(value: float, minimum: float = 0.0, maximum: float = 100.0) -> float:
    return max(minimum, min(maximum, float(value)))


def rain_risk_cap(current_rain_mm_h: float, accumulated_24h_mm: float) -> float:
    """
    Teto eliminatório (Gatekeeper Absoluto):
    Se a Chuva Atual for 0.0 mm/h e o acumulado < 1.0 mm, o risco NÃO PODE
    ultrapassar 20% (Status VERDE - Condição Segura / Risco Baixo).
    Sem chuva no momento (0.0 mm/h), o teto é estritamente < 20%.
    """
    rain = max(0.0, float(current_rain_mm_h or 0.0))
    accumulated = max(0.0, float(accumulated_24h_mm or 0.0))
    if rain == 0.0 and accumulated < 1.0:
        return 15.0  # Risco Baixo garantido (<20%)
    if rain == 0.0 and accumulated <= 10.0:
        return 18.0  # Risco Baixo garantido (<20%)
    if rain == 0.0:
        return 19.5  # Teto absoluto sem chuva atual (<20%)
    if rain > 15.0 or accumulated > 40.0:
        return 100.0
    if 0.1 <= rain <= 5.0:
        return 45.0
    return 75.0


def calculate_predictive_risk(
    *, rain_factor: float, river_factor: float, terrain_factor: float,
    historical_factor: float, current_rain_mm_h: float,
    accumulated_24h_mm: float,
    chuva_3h_mm: Optional[float] = None,
    nivel_rio_pct: Optional[float] = None,
    distancia_rio_m: float = 500.0,
    altitude_m: float = 730.0,
) -> dict:
    """Inferência híbrida: modelo ML treinado + trava física rain_risk_cap (com fallback 50/30/20)."""
    rain_score = _clamp(rain_factor)
    river_score = _clamp(river_factor)
    historical_score = _clamp(historical_factor)
    terrain_score = _clamp(terrain_factor)
    # Defesa Civil tem prioridade dentro da faixa conjunta de 20%.
    terrain_history_score = historical_score * 0.70 + terrain_score * 0.30

    est_3h = float(chuva_3h_mm) if chuva_3h_mm is not None else max(
        float(current_rain_mm_h or 0.0), float(accumulated_24h_mm or 0.0) * 0.35
    )
    est_river_pct = float(nivel_rio_pct) if nivel_rio_pct is not None else river_score

    ml_pred = predict_ml_flood_probability(
        chuva_atual_mm_h=max(0.0, float(current_rain_mm_h or 0.0)),
        chuva_acumulada_3h_mm=max(0.0, est_3h),
        chuva_acumulada_24h_mm=max(0.0, float(accumulated_24h_mm or 0.0)),
        nivel_rio_pct=_clamp(est_river_pct),
        distancia_rio_m=max(0.0, float(distancia_rio_m)),
        altitude_m=float(altitude_m),
        historico_defesa_civil=historical_score,
    )

    hydro_score = (
        rain_score * 0.50
        + river_score * 0.30
        + terrain_history_score * 0.20
    )

    if ml_pred is not None:
        ml_prob, model_name = ml_pred
        # Combina 70% inferência ML calibrada + 30% severidade contínua para suavizar faixas intermediárias
        raw_risk = ml_prob * 0.70 + hydro_score * 0.30
        motor = "ml_hibrido"
    else:
        raw_risk = hydro_score
        model_name = "deterministico_50_30_20"
        motor = "deterministico_fallback"

    cap = rain_risk_cap(current_rain_mm_h, accumulated_24h_mm)
    final_risk = round(min(raw_risk, cap), 1)

    # Gatekeeper Absoluto: sem chuva no momento, obrigatoriamente Risco Baixo (<20%)
    if current_rain_mm_h == 0.0 and accumulated_24h_mm < 1.0:
        final_risk = min(final_risk, 15.0)
    elif current_rain_mm_h == 0.0:
        final_risk = min(final_risk, 18.0)

    if final_risk >= 80:
        level = "critico"
    elif final_risk >= 51:
        level = "alto"
    elif final_risk >= 31:
        level = "moderado"
    else:
        level = "baixo"

    return {
        "nivel_risco": level,
        "probabilidade": final_risk,
        "motor": motor,
        "modelo_ml": model_name,
        "fatores": {
            "chuva": rain_score,
            "historico_defesa_civil": historical_score,
            "nivel_rio": river_score,
            "relevo_historico": round(terrain_history_score, 1),
            "teto_chuva": cap,
        },
    }


def calculate_forecast_risk(
    *, forecast_rain_mm_h: float, forecast_accumulated_mm: float,
    rain_factor: float, river_factor: float, terrain_factor: float,
    historical_factor: float,
) -> dict:
    """Risco de +1h a +3h usando somente a chuva prevista para o período.

    O céu limpo no instante atual não participa desta função. A trava de chuva
    continua existindo, mas é aplicada ao volume futuro informado pela previsão.
    """
    result = calculate_predictive_risk(
        rain_factor=rain_factor,
        river_factor=river_factor,
        terrain_factor=terrain_factor,
        historical_factor=historical_factor,
        current_rain_mm_h=max(0.0, float(forecast_rain_mm_h or 0.0)),
        accumulated_24h_mm=max(0.0, float(forecast_accumulated_mm or 0.0)),
    )
    result["modo"] = "projecao_futura"
    return result


def calculate_flood_risk(
    zone: RiskZone, db: Session, *, current_rain_mm_h: float = 0.0,
    accumulated_24h_mm: float = 0.0, rain_factor: float = 0.0,
    river_factor: float = 0.0, terrain_factor: float = 50.0,
    historical_factor: Optional[float] = None,
) -> dict:
    """Atualiza zonas sem gerar fatores aleatórios ou falsos alertas."""
    history = historical_factor
    if history is None:
        history = float(zone.probabilidade_enchente or 40.0)
    return calculate_predictive_risk(
        rain_factor=rain_factor,
        river_factor=river_factor,
        terrain_factor=terrain_factor,
        historical_factor=history,
        current_rain_mm_h=current_rain_mm_h,
        accumulated_24h_mm=accumulated_24h_mm,
    )


def update_all_zones_risk(db: Session) -> None:
    """Atualiza risco de todas as zonas usando o clima atual da Open-Meteo + modelo ML."""
    current_rain = 0.0
    acc_24h = 0.0
    try:
        weather = fetch_open_meteo_forecast(-23.5505, -46.6333)
        if weather.get("source") == "open-meteo":
            current_rain = float(weather.get("current_rain_mm_h") or 0.0)
            acc_24h = float(weather.get("daily_precipitation_sum") or 0.0)
    except Exception:
        pass

    rain_factor = _clamp((current_rain / 25.0) * 60.0 + (acc_24h / 60.0) * 40.0)
    zones = db.query(RiskZone).all()
    for zone in zones:
        risk_data = calculate_flood_risk(
            zone,
            db,
            current_rain_mm_h=current_rain,
            accumulated_24h_mm=acc_24h,
            rain_factor=rain_factor,
        )
        zone.nivel_risco = risk_data["nivel_risco"]
        zone.probabilidade_enchente = risk_data["probabilidade"]
        zone.ultima_atualizacao = datetime.now(timezone.utc)
    db.commit()
