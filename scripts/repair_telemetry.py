#!/usr/bin/env python3
"""
Re-inserta telemetría faltante en Aiven sin tocar Supabase.
Saltea drivers que ya tienen datos para la sesión.

Uso:
  python scripts/repair_telemetry.py --year 2026 --event 'United States Grand Prix' --session-type Q
  python scripts/repair_telemetry.py --year 2026 --event 'United States Grand Prix' --session-type R --drivers 12 16 3
"""
import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import fastf1
import numpy as np
from dotenv import load_dotenv
from core.config import CACHE_DIR
from core.database_manager import F1Database, F1TelemetryDatabase
from core.r2_cache import download_session_cache
from core.logger import get_logger

load_dotenv()
logger = get_logger(__name__)

_FASTF1_SESSION_MAP = {"SS": "Sprint", "SQ": "Sprint Qualifying"}


def _check_storage_before_repair():
    """Chequea storage de Aiven antes de insertar. Advierte si supera el 75%."""
    import psycopg2
    tel_url = (os.environ.get("TELEMETRY_DB_URL") or os.environ["SUPABASE_DB_URL"]).replace("postgres://", "postgresql://", 1)
    conn = psycopg2.connect(tel_url, options="-c default_transaction_read_only=off")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_database_size(current_database()), "
                "pg_size_pretty(pg_database_size(current_database()))"
            )
            size_bytes, size_pretty = cur.fetchone()
            max_bytes = 1 * 1024 ** 3
            pct = size_bytes / max_bytes * 100
            print(f"repair | storage check: {pct:.1f}% ({size_pretty} / 1.0 GB)")
            if pct > 55:
                print(f"repair | ⚠️  storage al {pct:.1f}% — superó el 55%. Corré ingest_gp.py primero para activar el sliding window.")
                confirm = input("¿Continuar igualmente? (s/N): ").strip().lower()
                if confirm != "s":
                    print("repair | Abortado.")
                    sys.exit(1)
    finally:
        conn.close()


def repair(gp_name: str, year: int, session_type: str, driver_filter: list[str]):
    _check_storage_before_repair()

    # R2 → local cache antes de cargar FastF1
    _r2_hit = download_session_cache(year, gp_name, session_type, str(CACHE_DIR))
    logger.info("r2 | cache %s | %s %s %d", "HIT" if _r2_hit else "MISS", session_type, gp_name, year)

    fastf1.Cache.configure(cache_dir=str(CACHE_DIR))
    ff1_id  = _FASTF1_SESSION_MAP.get(session_type, session_type)
    session = fastf1.get_session(year, gp_name, ff1_id)
    logger.info("repair | loading session | %s %s %s", year, gp_name, session_type)
    session.load(laps=True, telemetry=True, weather=False, messages=False)
    logger.info("repair | session loaded | laps=%d", len(session.laps))

    db         = F1Database()
    session_id = db.get_session_id(year, gp_name, session_type)
    if session_id is None:
        logger.error("repair | session_id not found in Supabase | %s %s %s", year, gp_name, session_type)
        sys.exit(1)
    logger.info("repair | session_id=%d", session_id)

    tel_db   = F1TelemetryDatabase()
    drivers  = driver_filter if driver_filter else list(session.drivers)
    repaired = 0
    skipped  = 0
    errors   = 0

    for driver_number in drivers:
        driver_number = str(driver_number)
        driver_laps   = session.laps.pick_drivers(driver_number)
        if driver_laps.empty:
            logger.warning("repair | no laps | driver_number=%s", driver_number)
            continue

        _drv_code = driver_laps.iloc[0]["Driver"]

        if tel_db.has_driver_telemetry(session_id, _drv_code):
            logger.info("repair | SKIPPED (ya existe) | driver=%s session_id=%d", _drv_code, session_id)
            skipped += 1
            continue

        try:
            drv_car = session.car_data[driver_number].copy()
        except KeyError:
            logger.warning("repair | no car_data | driver_number=%s (%s)", driver_number, _drv_code)
            continue

        _valid_laps = driver_laps[driver_laps["LapTime"].notna()].sort_values("LapStartTime")
        if _valid_laps.empty:
            logger.warning("repair | no valid laps | driver=%s", _drv_code)
            continue

        _starts_s = _valid_laps["LapStartTime"].dt.total_seconds().values
        _ends_s   = _valid_laps["Time"].dt.total_seconds().values
        _laps_n   = _valid_laps["LapNumber"].astype(int).values
        _tel_s    = drv_car["SessionTime"].dt.total_seconds().values

        _idx        = np.searchsorted(_starts_s, _tel_s, side="right") - 1
        _valid_mask = (
            (_idx >= 0)
            & (_idx < len(_laps_n))
            & (_tel_s <= _ends_s[np.clip(_idx, 0, len(_ends_s) - 1)])
        )
        drv_car = drv_car[_valid_mask].copy()
        drv_car["lap_number"] = _laps_n[_idx[_valid_mask]]

        drv_car["_dt"] = drv_car["SessionTime"].diff().dt.total_seconds()
        _lap_change    = drv_car["lap_number"] != drv_car["lap_number"].shift(1)
        drv_car.loc[_lap_change, "_dt"] = 0.0
        drv_car["_dt"] = drv_car["_dt"].fillna(0.0).clip(lower=0.0)
        drv_car["distance"] = (
            (drv_car["Speed"] * drv_car["_dt"] * (1000.0 / 3600.0))
            .groupby(drv_car["lap_number"])
            .cumsum()
            .round(2)
        )

        drv_car["Brake"]      = drv_car["Brake"].astype(float)
        drv_car["session_id"] = session_id
        drv_car["driver"]     = _drv_code
        _result = drv_car[
            ["session_id", "driver", "lap_number", "distance",
             "Speed", "Throttle", "Brake", "nGear"]
        ].rename(columns={"Speed": "speed", "Throttle": "throttle",
                          "Brake": "brake", "nGear": "gear"})
        _result  = _result.where(_result.notna(), other=None)
        tel_rows = _result.to_dict("records")

        if not tel_rows:
            logger.warning("repair | no rows built | driver=%s", _drv_code)
            continue

        try:
            tel_db.insert_telemetry(tel_rows)
            logger.info("repair | OK | driver=%s rows=%d session_id=%d", _drv_code, len(tel_rows), session_id)
            repaired += 1
        except Exception:
            logger.exception("repair | insert failed | driver=%s", _drv_code)
            errors += 1

    logger.info(
        "repair | done | inserted=%d skipped=%d errors=%d | %s %s %s",
        repaired, skipped, errors, year, gp_name, session_type,
    )
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Re-inserta telemetría faltante en Aiven")
    parser.add_argument("--year",         type=int, required=True)
    parser.add_argument("--event",        type=str, required=True)
    parser.add_argument("--session-type", type=str, required=True, dest="session_type")
    parser.add_argument("--drivers",      type=str, nargs="*", default=[])
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s — %(message)s")
    repair(args.event, args.year, args.session_type, args.drivers)
