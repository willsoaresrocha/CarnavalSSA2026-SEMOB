import os
import time
import threading
from typing import Dict, List

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text, create_engine
from sqlalchemy.engine import Engine

load_dotenv()

# =========================
# ENV / CONFIG
# =========================
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_NAME = os.getenv("DB_NAME", "")
DB_USER = os.getenv("DB_USER", "")
DB_PASS = os.getenv("DB_PASS", "")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "300"))  # 5 min

EVENT_START = os.getenv("EVENT_START", "2026-02-12")
EVENT_END = os.getenv("EVENT_END", "2026-02-17")

# SEMOB Lapa - 2 portais de saída, 2 portais de chegada (IDs do banco)
SEMOB_EXIT_PORTAL_IDS = [int(x) for x in os.getenv("SEMOB_EXIT_PORTAL_IDS", "1,2").split(",") if x.strip()]
SEMOB_ENTRY_PORTAL_IDS = [int(x) for x in os.getenv("SEMOB_ENTRY_PORTAL_IDS", "3,4").split(",") if x.strip()]

SEMOB_EXIT_LABELS = [x.strip() for x in os.getenv("SEMOB_EXIT_LABELS", "Saída 1,Saída 2").split(",")]
SEMOB_ENTRY_LABELS = [x.strip() for x in os.getenv("SEMOB_ENTRY_LABELS", "Chegada 1,Chegada 2").split(",")]

# =========================
# DB
# =========================
def make_engine() -> Engine:
    if not (DB_NAME and DB_USER):
        raise RuntimeError("DB_NAME e DB_USER precisam estar definidos no .env")
    uri = f"mysql+pymysql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}?charset=utf8mb4"
    return create_engine(uri, pool_pre_ping=True, pool_size=8, max_overflow=16, pool_recycle=1800)

engine = make_engine()

def _ids_sql(ids: List[int]) -> str:
    ids = [int(x) for x in ids]
    if not ids:
        return "(NULL)"
    return "(" + ",".join(str(x) for x in ids) + ")"

EXIT_IDS_SQL = _ids_sql(SEMOB_EXIT_PORTAL_IDS)
ENTRY_IDS_SQL = _ids_sql(SEMOB_ENTRY_PORTAL_IDS)
ALL_IDS_SQL = _ids_sql(SEMOB_EXIT_PORTAL_IDS + SEMOB_ENTRY_PORTAL_IDS)

SQL_PORTAL_NAMES = f'''
SELECT p.idPortal, p.nomePortal
FROM tbPortais p
WHERE p.idPortal IN {ALL_IDS_SQL};
'''

# Totais de hoje por sentido/portal
SQL_TODAY_BY_PORTAL = '''
SELECT
  p.idPortal,
  COALESCE(SUM(a.quantidade), 0) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido = :sentido
  AND a.dataEvento = CURDATE()
  AND p.idPortal IN __IDS__
GROUP BY p.idPortal;
'''

# Séries diárias por sentido/portal (carnaval inteiro)
SQL_DAILY_BY_PORTAL = '''
SELECT
  a.dataEvento AS dia,
  p.idPortal,
  COALESCE(SUM(a.quantidade), 0) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido = :sentido
  AND a.dataEvento >= :start_date
  AND a.dataEvento <= :end_date
  AND p.idPortal IN __IDS__
GROUP BY a.dataEvento, p.idPortal
ORDER BY a.dataEvento ASC, p.idPortal ASC;
'''

SQL_PASSANTES_TODAY = f'''
SELECT COALESCE(SUM(a.quantidade), 0) AS total
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.dataEvento = CURDATE()
  AND a.sentido IN ('IN','OUT')
  AND p.idPortal IN {ALL_IDS_SQL};
'''

SQL_PASSANTES_ALL = f'''
SELECT COALESCE(SUM(a.quantidade), 0) AS total
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.dataEvento >= :start_date
  AND a.dataEvento <= :end_date
  AND a.sentido IN ('IN','OUT')
  AND p.idPortal IN {ALL_IDS_SQL};
'''

def _query_today_by_portal(sentido: str, ids_sql: str) -> Dict[str, int]:
    q = SQL_TODAY_BY_PORTAL.replace("__IDS__", ids_sql)
    out: Dict[str, int] = {}
    with engine.connect() as conn:
        rows = conn.execute(text(q), {"sentido": sentido}).mappings().all()
    for r in rows:
        out[str(r["idPortal"])] = int(r["qtd"] or 0)

    # garantir que todos os IDs apareçam (mesmo se 0)
    ids = [x.strip() for x in ids_sql.strip("()").split(",") if x.strip() and x.strip().upper() != "NULL"]
    for pid in ids:
        out.setdefault(pid, 0)
    return out

def _query_daily_by_portal(sentido: str, ids_sql: str, start_date: str, end_date: str) -> List[Dict]:
    q = SQL_DAILY_BY_PORTAL.replace("__IDS__", ids_sql)
    with engine.connect() as conn:
        rows = conn.execute(
            text(q),
            {"sentido": sentido, "start_date": start_date, "end_date": end_date},
        ).mappings().all()
    return [{"dia": str(r["dia"]), "idPortal": str(r["idPortal"]), "qtd": int(r["qtd"] or 0)} for r in rows]

def _query_scalar(q: str, params: Dict) -> int:
    with engine.connect() as conn:
        row = conn.execute(text(q), params).mappings().first()
    if not row:
        return 0
    return int(list(row.values())[0] or 0)

cache_lock = threading.Lock()
cache: Dict = {
    "ts": int(time.time() * 1000),
    "meta": {
        "poll_seconds": POLL_SECONDS,
        "event_start": EVENT_START,
        "event_end": EVENT_END,
        "exit_portal_ids": SEMOB_EXIT_PORTAL_IDS,
        "entry_portal_ids": SEMOB_ENTRY_PORTAL_IDS,
        "exit_labels": SEMOB_EXIT_LABELS,
        "entry_labels": SEMOB_ENTRY_LABELS,
    },
    "portals": {},  # idPortal -> nomePortal
    "today": {
        "exit_by_portal": {},  # idPortal -> qtd
        "entry_by_portal": {},
        "passantes_total": 0,
    },
    "daily": {
        "exit": [],  # [{dia, idPortal, qtd}, ...]
        "entry": [],
        "passantes_total": 0,
    },
}

def refresh_once() -> None:
    ts = int(time.time() * 1000)

    with engine.connect() as conn:
        portal_rows = conn.execute(text(SQL_PORTAL_NAMES)).mappings().all()

    portals = {str(r["idPortal"]): (r.get("nomePortal") or f"Portal {r['idPortal']}") for r in portal_rows}

    exit_today = _query_today_by_portal("OUT", EXIT_IDS_SQL)
    entry_today = _query_today_by_portal("IN", ENTRY_IDS_SQL)

    pass_today = _query_scalar(SQL_PASSANTES_TODAY, {})
    pass_all = _query_scalar(SQL_PASSANTES_ALL, {"start_date": EVENT_START, "end_date": EVENT_END})

    exit_daily = _query_daily_by_portal("OUT", EXIT_IDS_SQL, EVENT_START, EVENT_END)
    entry_daily = _query_daily_by_portal("IN", ENTRY_IDS_SQL, EVENT_START, EVENT_END)

    snapshot = {
        "ts": ts,
        "meta": cache["meta"],
        "portals": portals,
        "today": {
            "exit_by_portal": exit_today,
            "entry_by_portal": entry_today,
            "passantes_total": pass_today,
        },
        "daily": {
            "exit": exit_daily,
            "entry": entry_daily,
            "passantes_total": pass_all,
        },
    }

    with cache_lock:
        cache.update(snapshot)

def polling_loop() -> None:
    try:
        refresh_once()
    except Exception as e:
        print("[SEMOB] Primeira carga falhou:", repr(e))
    while True:
        time.sleep(POLL_SECONDS)
        try:
            refresh_once()
        except Exception as e:
            print("[SEMOB] Atualização falhou:", repr(e))

# =========================
# FastAPI app (SEMOB - sem login)
# =========================
app = FastAPI(title="SEMOB Lapa Dashboard")
app.mount("/static", StaticFiles(directory="public"), name="static")

@app.get("/")
def home():
    return FileResponse("public/semob.html")

@app.get("/api/semob")
def api_semob():
    with cache_lock:
        data = dict(cache)
    return JSONResponse(data)

threading.Thread(target=polling_loop, daemon=True).start()
