#!/usr/bin/env python3
"""
Script para pre-ingestar datos de un GP desde local a Supabase.
Uso: python scripts/ingest_gp.py 'Hungarian Grand Prix'
     python scripts/ingest_gp.py 'Hungarian Grand Prix' 2026
"""
import os
import sys
import time
from pathlib import Path

# Agregar el directorio raíz al path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.weekend_detector import ensure_sessions_loaded
from core.database_manager import F1Database, F1TelemetryDatabase
from core.config import TELEMETRY_DB_URL, SUPABASE_DB_URL, CACHE_DIR
from core.r2_cache import upload_session_cache

_TELEMETRY_MAX_GB = float(os.getenv("TELEMETRY_MAX_GB", "1"))

_FF1_SESSION_MAP = {
    "SS": "Sprint",
    "SQ": "Sprint Qualifying",
}


def _warm_fastf1_cache(year: int, gp_name: str, db: F1Database, cache_dir: str):
    """Carga cada sesión disponible con FastF1 para poblar el cache local antes de subir a R2."""
    import fastf1
    fastf1.Cache.configure(cache_dir=cache_dir)
    for stype in ("Q", "SQ", "R", "SS", "FP1", "FP2", "FP3"):
        if not db.session_exists(year, gp_name, stype):
            continue
        ff1_id = _FF1_SESSION_MAP.get(stype, stype)
        try:
            session = fastf1.get_session(year, gp_name, ff1_id)
            session.load(laps=True, telemetry=True, weather=False, messages=False)
            print(f"fastf1 | cache warmed | {stype}")
        except Exception as e:
            print(f"fastf1 | cache warm failed | {stype}: {e}")


def _telemetry_sliding_window():
    """Verifica storage antes de ingestar. Borra el GP más antiguo completo si supera el 65%."""
    import psycopg2
    tel_url = (TELEMETRY_DB_URL or SUPABASE_DB_URL).replace("postgres://", "postgresql://", 1)
    conn = psycopg2.connect(tel_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_database_size(current_database()), "
                "pg_size_pretty(pg_database_size(current_database()))"
            )
            size_bytes, size_pretty = cur.fetchone()
            max_bytes = _TELEMETRY_MAX_GB * 1024 ** 3
            pct       = size_bytes / max_bytes * 100
            print(f"telemetry | storage check: {pct:.1f}% ({size_pretty} / {_TELEMETRY_MAX_GB:.1f} GB)")

            if pct <= 65:
                return

            cur.execute("SELECT MIN(session_id) FROM telemetry")
            oldest_id = cur.fetchone()[0]
            if oldest_id is None:
                print("telemetry | storage check | table empty, nothing to delete")
                return

            gp_label       = f"session_id={oldest_id}"
            gp_session_ids = [oldest_id]
            try:
                main_url  = SUPABASE_DB_URL.replace("postgres://", "postgresql://", 1)
                main_conn = psycopg2.connect(main_url)
                try:
                    with main_conn.cursor() as mcur:
                        mcur.execute(
                            "SELECT year, event_name FROM sessions WHERE id = %s",
                            (oldest_id,),
                        )
                        srow = mcur.fetchone()
                        if srow:
                            yr, evt = srow
                            gp_label = f"{yr} {evt}"
                            mcur.execute(
                                "SELECT id FROM sessions WHERE year = %s AND event_name = %s",
                                (yr, evt),
                            )
                            gp_session_ids = [r[0] for r in mcur.fetchall()]
                finally:
                    main_conn.close()
            except Exception as _e:
                print(f"telemetry | storage check | could not lookup GP name: {_e}")

            print(f"telemetry | storage check: {pct:.1f}% | borrando GP más viejo: {gp_label} "
                  f"(session_ids={gp_session_ids})")
            cur.execute("DELETE FROM telemetry WHERE session_id = ANY(%s)", (gp_session_ids,))
            print("telemetry | storage check | vacuuming...")
            cur.execute("VACUUM telemetry")
            print("telemetry | storage check | done")
    finally:
        conn.close()


def main():
    if len(sys.argv) < 2:
        print("Uso: python scripts/ingest_gp.py 'Nombre del GP' [año]")
        print("Ejemplo: python scripts/ingest_gp.py 'Hungarian Grand Prix' 2026")
        sys.exit(1)

    gp_name = sys.argv[1]
    year = int(sys.argv[2]) if len(sys.argv) > 2 else 2026

    print(f"Ingestando {gp_name} {year}...")
    start = time.time()

    _telemetry_sliding_window()

    db = F1Database()
    ensure_sessions_loaded(gp_name, db, year)

    _warm_fastf1_cache(year, gp_name, db, str(CACHE_DIR))

    for _stype in ("Q", "SQ", "R", "SS", "FP1", "FP2", "FP3"):
        if db.session_exists(year, gp_name, _stype):
            _n = upload_session_cache(year, gp_name, _stype, str(CACHE_DIR))
            print(f"r2 | uploaded {_n} files for {_stype}")

    elapsed = time.time() - start
    print(f"Ingesta completa en {elapsed:.1f}s")

if __name__ == '__main__':
    main()
