import os
import time
import threading
import base64
import hmac
import hashlib
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel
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

# SEMOB portal mapping (comma-separated ids)
# Example:
#   SEMOB_EXIT_PORTALS=1,2
#   SEMOB_ENTRY_PORTALS=3,4
SEMOB_EXIT_PORTALS = [p.strip() for p in os.getenv("SEMOB_EXIT_PORTALS", "").split(",") if p.strip()]
SEMOB_ENTRY_PORTALS = [p.strip() for p in os.getenv("SEMOB_ENTRY_PORTALS", "").split(",") if p.strip()]

# ===== Auth (DB-backed) =====
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
COOKIE_NAME = os.getenv("SESSION_COOKIE", "hive_session")
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "43200"))  # 12h
AUTH_DEBUG = os.getenv("AUTH_DEBUG", "0") == "1"

AUTH_TABLE = os.getenv("AUTH_TABLE", "").strip()
AUTH_USER_COL = os.getenv("AUTH_USER_COL", "").strip()
AUTH_PASS_COL = os.getenv("AUTH_PASS_COL", "").strip()

USER_COL_CANDIDATES = [c.strip() for c in os.getenv("AUTH_USER_COL_CANDIDATES", "email,login,usuario,username,cpf").split(",") if c.strip()]
PASS_COL_CANDIDATES = [c.strip() for c in os.getenv("AUTH_PASS_COL_CANDIDATES", "senha,password,pass").split(",") if c.strip()]

# =========================
# PASSLIB (hash verify)
# =========================
try:
    from passlib.context import CryptContext
except Exception as e:
    raise RuntimeError(
        "Dependência ausente: passlib. Instale com: pip install passlib\n"
        f"Detalhe: {e!r}"
    )

PWD_CTX = CryptContext(
    schemes=["md5_crypt", "bcrypt", "sha256_crypt", "sha512_crypt"],
    deprecated="auto",
)

def make_engine() -> Engine:
    if not DB_NAME or not DB_USER:
        raise RuntimeError("Configure DB_NAME e DB_USER no .env (e DB_PASS/DB_HOST/DB_PORT se necessário).")
    uri = f"mysql+pymysql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}?charset=utf8mb4"
    return create_engine(uri, pool_pre_ping=True, pool_size=8, max_overflow=16, pool_recycle=1800)

engine = make_engine()

# =========================
# Session cookie helpers
# =========================
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")

def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("utf-8"))

def sign_session(username: str) -> str:
    secret = SESSION_SECRET if SESSION_SECRET else ("dev-" + str(os.getpid()))
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{username}|{exp}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return f"{_b64url(payload)}.{_b64url(sig)}"

def verify_session(token: str) -> Optional[str]:
    try:
        if "." not in token:
            return None
        p64, s64 = token.split(".", 1)
        payload = _b64url_decode(p64)
        sig = _b64url_decode(s64)

        secret = SESSION_SECRET if SESSION_SECRET else ("dev-" + str(os.getpid()))
        expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None

        raw = payload.decode("utf-8", errors="ignore")
        if "|" not in raw:
            return None
        username, exp_s = raw.split("|", 1)
        if int(exp_s) < int(time.time()):
            return None
        return username
    except Exception:
        return None

# =========================
# Auth: discovery utilities
# =========================
def _table_exists(table: str) -> bool:
    q = """
    SELECT 1
    FROM information_schema.tables
    WHERE table_schema = DATABASE() AND table_name = :t
    LIMIT 1
    """
    with engine.connect() as conn:
        return conn.execute(text(q), {"t": table}).first() is not None

def _table_columns(table: str) -> List[str]:
    q = """
    SELECT column_name
    FROM information_schema.columns
    WHERE table_schema = DATABASE() AND table_name = :t
    """
    with engine.connect() as conn:
        rows = conn.execute(text(q), {"t": table}).mappings().all()
    return [str(r["column_name"]) for r in rows]

def _discover_user_table_and_cols() -> Optional[Tuple[str, str, str]]:
    q = """
    SELECT table_name, column_name
    FROM information_schema.columns
    WHERE table_schema = DATABASE()
      AND (column_name IN :user_cols OR column_name IN :pass_cols)
    """
    user_cols = tuple(USER_COL_CANDIDATES)
    pass_cols = tuple(PASS_COL_CANDIDATES)

    with engine.connect() as conn:
        rows = conn.execute(text(q), {"user_cols": user_cols, "pass_cols": pass_cols}).mappings().all()

    by_table: Dict[str, set] = {}
    for r in rows:
        t = str(r["table_name"])
        c = str(r["column_name"])
        by_table.setdefault(t, set()).add(c)

    preferred = sorted(
        by_table.keys(),
        key=lambda t: (0 if ("usu" in t.lower() or "user" in t.lower() or "adm" in t.lower()) else 1, t.lower()),
    )
    for t in preferred:
        cols = by_table[t]
        u = next((c for c in USER_COL_CANDIDATES if c in cols), None)
        p = next((c for c in PASS_COL_CANDIDATES if c in cols), None)
        if u and p:
            return (t, u, p)
    return None

def _decode_if_bytes(v):
    if isinstance(v, (bytes, bytearray)):
        for enc in ("utf-8", "latin-1"):
            try:
                return v.decode(enc)
            except Exception:
                pass
        return v.decode("utf-8", errors="ignore")
    return v

def verify_user_db(username: str, password: str) -> Tuple[bool, str]:
    global AUTH_TABLE, AUTH_USER_COL, AUTH_PASS_COL
    try:
        if AUTH_TABLE and AUTH_USER_COL and AUTH_PASS_COL:
            if not _table_exists(AUTH_TABLE):
                return False, f"Tabela '{AUTH_TABLE}' não existe."
            tname, pcol = AUTH_TABLE, AUTH_PASS_COL
            user_cols_to_try = [AUTH_USER_COL]
        else:
            found = _discover_user_table_and_cols()
            if not found:
                return False, "Não encontrei tabela de usuários (defina AUTH_TABLE/AUTH_USER_COL/AUTH_PASS_COL)."
            tname, discovered_user_col, pcol = found
            cols = _table_columns(tname)
            present_user_cols = [c for c in USER_COL_CANDIDATES if c in cols]
            user_cols_to_try: List[str] = []
            if "email" in present_user_cols:
                user_cols_to_try.append("email")
            if discovered_user_col in present_user_cols and discovered_user_col not in user_cols_to_try:
                user_cols_to_try.append(discovered_user_col)
            for c in present_user_cols:
                if c not in user_cols_to_try:
                    user_cols_to_try.append(c)
            AUTH_TABLE, AUTH_USER_COL, AUTH_PASS_COL = tname, (user_cols_to_try[0] if user_cols_to_try else discovered_user_col), pcol
            if AUTH_DEBUG:
                print(f"[AUTH_DEBUG] Auto-discovery: table={tname} user_cols_try={user_cols_to_try} pass_col={pcol}")

        u = username.strip()
        p = password

        for ucol in user_cols_to_try:
            q = f"SELECT `{pcol}` AS pass FROM `{tname}` WHERE `{ucol}` = :u LIMIT 1"
            with engine.connect() as conn:
                row = conn.execute(text(q), {"u": u}).mappings().first()
            if not row:
                continue

            stored = _decode_if_bytes(row.get("pass"))
            if stored is None:
                return False, "Senha não cadastrada."
            stored_s = str(stored)

            try:
                if stored_s.startswith("$"):
                    ok = False
                    try:
                        ok = PWD_CTX.verify(p, stored_s)
                    except Exception:
                        ok = False
                    if ok:
                        return True, "ok"
                    return False, "Senha incorreta."
            except Exception:
                pass

            if stored_s == p:
                return True, "ok"
            return False, "Senha incorreta."

        return False, "Usuário não encontrado."

    except Exception as e:
        if AUTH_DEBUG:
            print("[AUTH_DEBUG] Erro ao validar credenciais:", repr(e))
        return False, "Falha ao consultar usuário (AUTH_DEBUG)."

# =========================
# SEMOB Queries
# =========================
SQL_PORTAL_NAMES = """
SELECT p.idPortal, p.nomePortal
FROM tbPortais p
WHERE p.idPortal IN :ids
ORDER BY p.idPortal;
"""

SQL_TODAY_BY_PORTAL = """
SELECT
  p.idPortal,
  SUM(a.quantidade) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido = :sentido
  AND p.idPortal IN :ids
  AND a.dataEvento = CURDATE()
GROUP BY p.idPortal
ORDER BY p.idPortal;
"""

SQL_RANGE_BY_DAY = """
SELECT
  a.dataEvento AS dia,
  SUM(a.quantidade) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido = :sentido
  AND p.idPortal IN :ids
  AND a.dataEvento BETWEEN :d0 AND :d1
GROUP BY a.dataEvento
ORDER BY a.dataEvento;
"""

SQL_RANGE_TOTAL = """
SELECT
  SUM(a.quantidade) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido IN ('IN','OUT')
  AND p.idPortal IN :ids
  AND a.dataEvento BETWEEN :d0 AND :d1;
"""

SQL_TODAY_TOTAL = """
SELECT
  SUM(a.quantidade) AS qtd
FROM tbPassantesAgregado a
JOIN tbCameras cam ON cam.idCamera = a.idCamera
JOIN tbPortais p   ON p.idPortal   = cam.idPortal
WHERE a.sentido IN ('IN','OUT')
  AND p.idPortal IN :ids
  AND a.dataEvento = CURDATE();
"""

def parse_iso_date(s: str) -> date:
    y, m, d = s.split("-")
    return date(int(y), int(m), int(d))

def daterange(d0: date, d1: date):
    cur = d0
    while cur <= d1:
        yield cur
        cur += timedelta(days=1)

def refresh_semob_once() -> Dict:
    if not SEMOB_EXIT_PORTALS or not SEMOB_ENTRY_PORTALS:
        raise RuntimeError("Defina SEMOB_EXIT_PORTALS e SEMOB_ENTRY_PORTALS no .env (2 ids para cada).")

    all_ids = list(dict.fromkeys(SEMOB_EXIT_PORTALS + SEMOB_ENTRY_PORTALS))  # unique, stable order
    d0 = parse_iso_date(EVENT_START)
    d1 = parse_iso_date(EVENT_END)

    with engine.connect() as conn:
        # Portal names (best effort)
        names_rows = conn.execute(text(SQL_PORTAL_NAMES), {"ids": tuple(all_ids)}).mappings().all()
        name_by_id = {str(r["idPortal"]): (r.get("nomePortal") or f"Portal {r['idPortal']}") for r in names_rows}

        # Today by portal
        out_today_rows = conn.execute(text(SQL_TODAY_BY_PORTAL), {"sentido": "OUT", "ids": tuple(SEMOB_EXIT_PORTALS)}).mappings().all()
        in_today_rows  = conn.execute(text(SQL_TODAY_BY_PORTAL), {"sentido": "IN",  "ids": tuple(SEMOB_ENTRY_PORTALS)}).mappings().all()

        # Range by day
        out_day_rows = conn.execute(text(SQL_RANGE_BY_DAY), {"sentido":"OUT", "ids": tuple(SEMOB_EXIT_PORTALS), "d0": d0, "d1": d1}).mappings().all()
        in_day_rows  = conn.execute(text(SQL_RANGE_BY_DAY), {"sentido":"IN",  "ids": tuple(SEMOB_ENTRY_PORTALS), "d0": d0, "d1": d1}).mappings().all()

        # KPIs
        today_total_row = conn.execute(text(SQL_TODAY_TOTAL), {"ids": tuple(all_ids)}).mappings().first()
        range_total_row = conn.execute(text(SQL_RANGE_TOTAL), {"ids": tuple(all_ids), "d0": d0, "d1": d1}).mappings().first()

    # Normalize today portal arrays (keep order)
    def build_today(ids: List[str], rows) -> Tuple[List[str], List[int]]:
        m = {str(r["idPortal"]): int(r["qtd"] or 0) for r in rows}
        labels = [name_by_id.get(str(pid), f"Portal {pid}") for pid in ids]
        values = [int(m.get(str(pid), 0)) for pid in ids]
        return labels, values

    saidas_labels, saidas_values = build_today(SEMOB_EXIT_PORTALS, out_today_rows)
    cheg_labels, cheg_values = build_today(SEMOB_ENTRY_PORTALS, in_today_rows)

    # Normalize by-day arrays (cover full range)
    out_by_day = {str(r["dia"]): int(r["qtd"] or 0) for r in out_day_rows}
    in_by_day  = {str(r["dia"]): int(r["qtd"] or 0) for r in in_day_rows}

    labels = [d.isoformat()[8:] + "/" + d.isoformat()[5:7] for d in daterange(d0, d1)]
    day_keys = [d.isoformat() for d in daterange(d0, d1)]
    saidas_day = [int(out_by_day.get(k, 0)) for k in day_keys]
    cheg_day   = [int(in_by_day.get(k, 0)) for k in day_keys]

    passantes_hoje = int((today_total_row or {}).get("qtd") or 0)
    passantes_total = int((range_total_row or {}).get("qtd") or 0)

    return {
        "ts": int(time.time() * 1000),
        "meta": {"poll_seconds": POLL_SECONDS, "event_start": EVENT_START, "event_end": EVENT_END},
        "today": {
            "saidas": {"labels": saidas_labels, "values": saidas_values},
            "chegadas": {"labels": cheg_labels, "values": cheg_values},
        },
        "by_day": {"labels": labels, "saidas": saidas_day, "chegadas": cheg_day},
        "kpis": {"passantes_hoje": passantes_hoje, "passantes_total": passantes_total},
    }

cache_lock = threading.Lock()
cache: Dict[str, object] = {
    "ts": int(time.time() * 1000),
    "meta": {"poll_seconds": POLL_SECONDS, "event_start": EVENT_START, "event_end": EVENT_END},
    "today": {"saidas": {"labels": [], "values": []}, "chegadas": {"labels": [], "values": []}},
    "by_day": {"labels": [], "saidas": [], "chegadas": []},
    "kpis": {"passantes_hoje": 0, "passantes_total": 0},
}

def polling_loop() -> None:
    try:
        snap = refresh_semob_once()
        with cache_lock:
            cache.update(snap)
    except Exception as e:
        print("[SEMOB] Primeira carga falhou:", repr(e))
    while True:
        time.sleep(POLL_SECONDS)
        try:
            snap = refresh_semob_once()
            with cache_lock:
                cache.update(snap)
        except Exception as e:
            print("[SEMOB] Atualização falhou:", repr(e))

# =========================
# FastAPI app + Auth gate
# =========================
app = FastAPI(title="SEMOB Lapa Dashboard")
app.mount("/static", StaticFiles(directory="public"), name="static")

ALLOW_PATH_PREFIXES = ("/login", "/api/login", "/logout", "/static/login.html", "/static/logos", "/static/favicon")

def _is_public_path(path: str) -> bool:
    return any(path.startswith(p) for p in ALLOW_PATH_PREFIXES)

@app.middleware("http")
async def auth_gate(request: Request, call_next):
    path = request.url.path
    if _is_public_path(path):
        return await call_next(request)
    token = request.cookies.get(COOKIE_NAME, "")
    username = verify_session(token) if token else None
    if not username:
        if path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        return RedirectResponse(url="/login", status_code=302)
    return await call_next(request)

@app.get("/login")
def login_page():
    return FileResponse("public/login.html")

@app.get("/logout")
def logout():
    resp = RedirectResponse(url="/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME)
    return resp

@app.get("/")
def index():
    return FileResponse("public/semob.html")

class LoginPayload(BaseModel):
    username: str
    password: str

@app.post("/api/login")
def api_login(payload: LoginPayload, response: Response):
    username = (payload.username or "").strip()
    password = (payload.password or "")
    if not username or not password:
        raise HTTPException(status_code=400, detail="Informe usuário e senha.")
    ok, reason = verify_user_db(username, password)
    if not ok:
        raise HTTPException(status_code=401, detail=reason)
    token = sign_session(username)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=False,
        max_age=SESSION_TTL_SECONDS
    )
    return {"ok": True}

@app.get("/api/semob/snapshot")
def semob_snapshot():
    with cache_lock:
        return cache

t = threading.Thread(target=polling_loop, daemon=True)
t.start()
