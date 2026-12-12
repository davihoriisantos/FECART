"""
FloodGuard AI — Fase 1: Construção do Dataset Histórico de Alagamentos (São Paulo)

Coleta séries horárias reais de chuva na Open-Meteo Archive API (com cache local),
cruza com a malha hidrográfica de alta resolução (sp_hydrography_highres.json) e
zonas críticas da Defesa Civil (floodguard.db / seed_data), e gera rótulos
baseados em critérios físicos não lineares (sem usar a fórmula linear 50/30/20).
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import requests
from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.ops import transform

SCRIPT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = SCRIPT_DIR.parent
APP_DIR = BACKEND_DIR / "app"
DATA_DIR = APP_DIR / "data"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import SessionLocal, Base, engine
from app.models.confirmation import Confirmation
from app.models.zone import RiskZone
from app.seed_data import seed_database

OPEN_METEO_CACHE_PATH = DATA_DIR / "open_meteo_cache.json"
HYDROGRAPHY_PATH = DATA_DIR / "sp_hydrography_highres.json"
OUTPUT_CSV_PATH = DATA_DIR / "flood_training_dataset.csv"

def _build_archive_url() -> str:
    end_date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    return (
        "https://archive-api.open-meteo.com/v1/archive"
        "?latitude=-23.5505&longitude=-46.6333"
        f"&start_date=2022-01-01&end_date={end_date}"
        "&hourly=precipitation,rain"
        "&timezone=America%2FSao_Paulo"
    )


def fetch_or_load_open_meteo_history(refresh: bool = False) -> dict[str, Any]:
    """Busca dados históricos da Open-Meteo Archive API ou carrega do cache local."""
    if OPEN_METEO_CACHE_PATH.exists() and not refresh:
        print(f"[cache] Carregando Open-Meteo Archive de {OPEN_METEO_CACHE_PATH}")
        with OPEN_METEO_CACHE_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)

    url = _build_archive_url()
    print(f"[http] Baixando histórico atualizado da Open-Meteo Archive API ({url})...")
    resp = requests.get(url, timeout=60, verify=False)
    resp.raise_for_status()
    payload = resp.json()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with OPEN_METEO_CACHE_PATH.open("w", encoding="utf-8") as f:
        json.dump(payload, f)
    print(f"[cache] Salvo em {OPEN_METEO_CACHE_PATH}")
    return payload


def load_river_metric_lines() -> list[Any]:
    """Carrega geometrias fluviais de sp_hydrography_highres.json em UTM 23S (metros)."""
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:31983", always_xy=True).transform
    with HYDROGRAPHY_PATH.open("r", encoding="utf-8") as f:
        geojson = json.load(f)

    metric_lines = []
    for feat in geojson.get("features", []):
        geom = feat.get("geometry") or {}
        if geom.get("type") == "LineString" and len(geom.get("coordinates", [])) >= 2:
            line = LineString(geom["coordinates"])
            metric_lines.append(transform(transformer, line))
    return metric_lines


def estimate_sp_altitude(lat: float, lon: float, dist_river_m: float) -> float:
    """Estima cota altimétrica realista para São Paulo com base na várzea vs espigão."""
    # Espigão central (Paulista/Perdizes/Liberdade alta) vs calhas Tietê/Pinheiros/Tamanduateí
    if dist_river_m < 180:
        base_alt = 718.0
    elif dist_river_m < 500:
        base_alt = 724.0
    elif dist_river_m < 1200:
        base_alt = 733.0
    else:
        base_alt = 752.0

    # Ajuste suave por latitude (Zona Norte/Serra e Espigão Paulista tendem a cotas maiores)
    if -23.568 <= lat <= -23.553 and -46.665 <= lon <= -46.635:
        base_alt += 18.0
    return round(base_alt, 1)


def load_zones_with_geo() -> list[dict[str, Any]]:
    """Carrega zonas reais da Defesa Civil/CGE do banco (fazendo seed se necessário)."""
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        if db.query(RiskZone).count() == 0:
            seed_database(db)
        zones = db.query(RiskZone).all()
        metric_lines = load_river_metric_lines()
        transformer = Transformer.from_crs("EPSG:4326", "EPSG:31983", always_xy=True).transform

        result = []
        for z in zones:
            pt_metric = transform(transformer, Point(z.longitude_centro, z.latitude_centro))
            dist_m = min((pt_metric.distance(line) for line in metric_lines), default=1500.0)
            alt_m = estimate_sp_altitude(z.latitude_centro, z.longitude_centro, dist_m)
            result.append({
                "id": z.id,
                "nome": z.nome,
                "lat": z.latitude_centro,
                "lon": z.longitude_centro,
                "distancia_rio_m": round(float(dist_m), 1),
                "altitude_m": alt_m,
                "historico_defesa_civil": float(z.probabilidade_enchente or 40.0),
            })
        return result
    finally:
        db.close()


def load_real_confirmations(zones: list[dict[str, Any]]) -> set[tuple[str, int]]:
    """Carrega confirmações reais de alagamento do banco como pares (hora_sp, zone_id)."""
    confirmed_events: set[tuple[str, int]] = set()
    if not zones:
        return confirmed_events

    sp_tz = timezone(timedelta(hours=-3))
    db = SessionLocal()
    try:
        rows = db.query(Confirmation).all()
        for row in rows:
            if not row.timestamp:
                continue
            ts = row.timestamp
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            hour_key = ts.astimezone(sp_tz).strftime("%Y-%m-%dT%H:00")

            # Mapeia point_id (ex: "12" ou "dc_002") para uma zona conhecida
            pid = str(row.point_id or "").strip()
            zone_id = None
            if pid.isdigit():
                candidate_id = int(pid)
                if any(z["id"] == candidate_id for z in zones):
                    zone_id = candidate_id
            elif pid.startswith("dc_") and pid[3:].isdigit():
                idx = int(pid[3:]) - 1
                if 0 <= idx < len(zones):
                    zone_id = zones[idx]["id"]

            if zone_id is not None:
                confirmed_events.add((hour_key, zone_id))
    except Exception as exc:
        print(f"[warn] Não foi possível ler confirmações reais do banco: {exc}")
    finally:
        db.close()
    return confirmed_events


def physical_flood_label(
    *,
    chuva_atual: float,
    chuva_3h: float,
    chuva_24h: float,
    nivel_rio_pct: float,
    dist_rio_m: float,
    altitude_m: float,
    historico_dc: float,
    rng: np.random.Generator,
) -> int:
    """
    Rotulagem física não linear de alagamento (0 ou 1) — SEM usar fórmula linear 50/30/20.
    Modela interação entre intensidade instantânea, saturação do solo (3h/24h),
    extravasamento/remanso de calha (distância + nível do rio), cota altimétrica
    e vulnerabilidade histórica da drenagem urbana.
    """
    # Sem chuva recente e sem transbordamento extremo do rio, não há alagamento
    if chuva_atual < 0.2 and chuva_3h < 2.0 and nivel_rio_pct < 88.0:
        return 0

    # Fatores físicos não lineares
    # 1) Proximidade da calha decai exponencialmente (efeito de várzea até ~450m)
    valley_proximity = math.exp(-dist_rio_m / 380.0)

    # 2) Vulnerabilidade topográfica (abaixo de 725m acumula água rapidamente)
    lowland_factor = 1.0 / (1.0 + math.exp((altitude_m - 728.0) / 5.5))

    # 3) Energia de enxurrada (pico horário + acumulado 3h saturando bocas de lobo)
    flash_runoff = (chuva_atual ** 1.25) * 0.45 + (chuva_3h ** 1.1) * 0.32

    # 4) Saturação do solo em 24h amplifica o escoamento superficial
    soil_saturation = min(1.8, 0.75 + (chuva_24h / 45.0) ** 1.3)

    # 5) Remanso fluvial (só atua forte quando rio está cheio E perto da calha)
    river_overflow_stress = 0.0
    if nivel_rio_pct >= 62.0:
        river_overflow_stress = ((nivel_rio_pct - 60.0) / 40.0) ** 1.6 * valley_proximity * 28.0

    # Índice de susceptibilidade histórica da microdrenagem (Defesa Civil)
    drainage_vulnerability = 0.65 + 0.70 * (historico_dc / 100.0)

    # Pressão física total de alagamento
    physical_pressure = (
        flash_runoff * soil_saturation * drainage_vulnerability * (0.75 + 0.55 * lowland_factor)
        + river_overflow_stress
    )

    # Pequena variabilidade estocástica de microdrenagem (entupimento/pico local)
    noise = float(rng.normal(0.0, 1.4))
    effective_pressure = physical_pressure + noise

    # Limiar físico de transbordamento/alagamento em via urbana
    # Ex.: chuva ~16mm/h ou 3h ~28mm em várzea com histórico alto já ultrapassa 16.5
    return 1 if effective_pressure >= 16.5 else 0


def build_dataset(refresh: bool = False) -> None:
    rng = np.random.default_rng(seed=42)
    weather = fetch_or_load_open_meteo_history(refresh=refresh)
    zones = load_zones_with_geo()
    confirmed_events = load_real_confirmations(zones)
    confirmed_hours = {h for h, _ in confirmed_events}
    print(f"[zones] {len(zones)} zonas carregadas | {len(confirmed_events)} confirmações reais mapeadas.")

    hourly = weather.get("hourly") or {}
    times: list[str] = hourly.get("time", [])
    precip: list[float] = [float(x or 0.0) for x in hourly.get("precipitation", [])]

    n_hours = len(times)
    if n_hours < 24:
        raise RuntimeError("Série histórica insuficiente retornada pela Open-Meteo.")

    # Pré-calcula acumulados de 3h e 24h de forma vetorizada
    precip_arr = np.array(precip, dtype=np.float64)
    csum = np.concatenate([[0.0], np.cumsum(precip_arr)])
    acc_3h = csum[3:] - csum[:-3]
    acc_24h = csum[24:] - csum[:-24]

    # Seleciona todas as horas com alguma chuva (>= 0.1 mm/h ou acc_24h >= 2.0 mm)
    # mais uma amostra estratificada de horas secas para equilibrar o histórico sem inflar o CSV
    wet_indices = [
        i for i in range(24, n_hours)
        if precip_arr[i] >= 0.2 or acc_3h[i - 2] >= 1.5 or acc_24h[i - 24] >= 10.0 or times[i] in confirmed_hours
    ]
    dry_indices = [i for i in range(24, n_hours) if i not in set(wet_indices)]
    sampled_dry = rng.choice(dry_indices, size=min(len(dry_indices), len(wet_indices) // 2), replace=False)

    selected_indices = sorted(set(wet_indices) | set(int(x) for x in sampled_dry))
    print(f"[hours] Total={n_hours}, chuvosas/úmidas={len(wet_indices)}, secas amostradas={len(sampled_dry)}")

    rows = []
    for idx in selected_indices:
        ts = times[idx]
        year = int(ts[:4])
        c_atual = round(float(precip_arr[idx]), 2)
        c_3h = round(float(acc_3h[idx - 2]), 2)
        c_24h = round(float(acc_24h[idx - 24]), 2)

        # Para cada hora selecionada, amostra um subconjunto de zonas (todas nas tempestades, 6 nas horas normais)
        if c_atual >= 5.0 or c_24h >= 25.0 or ts in confirmed_hours:
            chosen_zones = zones
        else:
            z_idx = rng.choice(len(zones), size=min(6, len(zones)), replace=False)
            chosen_zones = [zones[int(j)] for j in z_idx]

        for z in chosen_zones:
            # Nível do rio correlacionado com escoamento da bacia (24h + 3h) + variação hidrológica
            base_river = 24.0 + (12.0 if z["distancia_rio_m"] < 500 else 4.0)
            runoff_rise = min(65.0, c_24h * 0.72 + c_3h * 0.85)
            river_pct = float(np.clip(base_river + runoff_rise + rng.normal(0.0, 4.5), 10.0, 100.0))

            if (ts, z["id"]) in confirmed_events:
                label = 1
            else:
                label = physical_flood_label(
                    chuva_atual=c_atual,
                    chuva_3h=c_3h,
                    chuva_24h=c_24h,
                    nivel_rio_pct=river_pct,
                    dist_rio_m=z["distancia_rio_m"],
                    altitude_m=z["altitude_m"],
                    historico_dc=z["historico_defesa_civil"],
                    rng=rng,
                )

            rows.append([
                ts,
                year,
                c_atual,
                c_3h,
                c_24h,
                round(river_pct, 1),
                z["distancia_rio_m"],
                z["altitude_m"],
                z["historico_defesa_civil"],
                label,
            ])

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    header = [
        "timestamp",
        "year",
        "chuva_atual_mm_h",
        "chuva_acumulada_3h_mm",
        "chuva_acumulada_24h_mm",
        "nivel_rio_pct",
        "distancia_rio_m",
        "altitude_m",
        "historico_defesa_civil",
        "alagamento",
    ]
    with OUTPUT_CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)

    total = len(rows)
    pos = sum(r[-1] for r in rows)
    neg = total - pos
    pct_pos = (pos / total * 100.0) if total else 0.0
    print(f"[done] Dataset salvo em {OUTPUT_CSV_PATH}")
    print(f"[stats] Total de linhas: {total} | Alagamento=1: {pos} ({pct_pos:.2f}%) | Seguro=0: {neg} ({100 - pct_pos:.2f}%)")

    by_year: dict[int, list[int]] = {}
    for r in rows:
        by_year.setdefault(r[1], [0, 0])
        by_year[r[1]][r[-1]] += 1
    for y in sorted(by_year):
        n0, n1 = by_year[y]
        print(f"  - Ano {y}: Total={n0 + n1} | Seguro(0)={n0} | Alagamento(1)={n1} ({n1 / max(1, n0 + n1) * 100:.2f}%)")


if __name__ == "__main__":
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    parser = argparse.ArgumentParser(description="Gera dataset histórico de alagamentos de SP.")
    parser.add_argument("--refresh", action="store_true", help="Ignora o cache local e baixa dados até a data atual.")
    args = parser.parse_args()
    build_dataset(refresh=args.refresh)
