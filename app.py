import os
import sys
import json
import time
import hmac
import hashlib
import base64
import io
import re
import secrets
import traceback
import threading
import logging
import shutil
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError


from fastapi import FastAPI, Request, Response, HTTPException, Cookie
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, FileResponse
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel

try:
    import PyPDF2
    HAS_PYPDF2 = True
except ImportError:
    HAS_PYPDF2 = False

from core.assistant import FridayAssistant
from core.auth import FridayAuth
from core.sessions import SessionStore
from core.friday_tools import (
    TOOL_REGISTRY, execute_tool, public_tool_specs,
    set_calendar_context, set_memory_context,
)
import core.work_mode as work_mode
from core.database import DATABASE_URL, DB_PATH, get_db
from core.friday_tools.utils import _get_tz
from core.project_manager import ProjectManager, ProjectManagerError
from core.project_intelligence import ProjectIntelligence
from core.permissions import PermissionManager

project_manager = ProjectManager()
project_permissions = PermissionManager()

logger = logging.getLogger("friday.main")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    try:
        import sentry_sdk
        sentry_sdk.init(dsn=SENTRY_DSN, traces_sample_rate=0.1, environment=os.getenv("ENV", "production"))
    except Exception:
        pass

app = FastAPI(title="FRIDAY API")
auth = FridayAuth()
SESSION_STORE = SessionStore(ttl_seconds=1800)
friday = FridayAssistant()

STATUS_QUEUE = []
NOTIFICATION_QUEUE = []
QUEUE_LOCK = threading.Lock()
_CHAT_RATE = defaultdict(list)
_RATE_LOCK = threading.Lock()
_TOKEN_LOCK = threading.Lock()
_OAUTH_STATE_LOCK = threading.Lock()
_OAUTH_STATES = {}

MAX_IMAGE_BYTES = 8_000_000
MAX_PDF_BYTES = 12_000_000

TOOL_STATUS = {
    "get_weather": "🌤 Consultando clima...",
    "get_calendar_events": "📅 Consultando agenda...",
    "create_calendar_event": "📅 Criando evento...",
    "update_calendar_event": "✏ Atualizando evento...",
    "delete_calendar_event": "🗑 Removendo evento...",
    "get_news": "📰 Buscando notícias...",
    "search_web": "🔍 Pesquisando na web...",
    "deep_search": "🔎 Análise profunda...",
    "read_webpage": "🌐 Lendo página...",
    "play_music": "🎵 Buscando áudio...",
    "get_crypto_price": "💰 Consultando cotação...",
    "send_email": "✉ Enviando e-mail...",
    "reply_to_email": "✉ Respondendo e-mail...",
    "read_emails": "📧 Lendo e-mails...",
    "read_email_full": "📧 Abrindo e-mail...",
    "get_system_status": "⚙ Verificando sistema...",
    "get_morning_briefing": "☀ Preparando briefing...",
    "find_free_slots": "📅 Buscando horários...",
    "create_task": "📋 Criando tarefa...",
    "list_tasks": "📋 Listando tarefas...",
    "complete_task": "✓ Concluindo tarefa...",
    "save_memory": "🧠 Salvando memória...",
    "recall_memory": "🧠 Recuperando memória...",
    "open_eye_of_god": "👁 Ativando Olho de Deus...",
}

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(self)"
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response
app.add_middleware(SecurityHeadersMiddleware)

def _push_status(text):
    global STATUS_QUEUE
    if not text: return
    with QUEUE_LOCK:
        STATUS_QUEUE.append(text)
        if len(STATUS_QUEUE) > 20: STATUS_QUEUE.pop(0)

def _push_notification(text):
    if not text: return
    global NOTIFICATION_QUEUE
    with QUEUE_LOCK:
        NOTIFICATION_QUEUE.append(text)
        if len(NOTIFICATION_QUEUE) > 20: NOTIFICATION_QUEUE.pop(0)

def _notify_tool(tool_name, args, result):
    if not result: return
    try:
        if tool_name == "create_calendar_event" and isinstance(result, dict) and result.get("ok"):
            summary = result.get("summary") or args.get("summary", "evento")
            _push_notification(f"📅 Evento criado: {summary}")
        elif tool_name == "delete_calendar_event" and isinstance(result, dict) and result.get("ok"):
            _push_notification("🗑 Evento removido da agenda")
        elif tool_name == "update_calendar_event" and isinstance(result, dict) and result.get("ok"):
            _push_notification("✏ Evento atualizado")
        elif tool_name == "send_email" and isinstance(result, str) and "enviado" in result.lower():
            _push_notification(f"✉ E-mail enviado para {args.get('to_email', '?')}")
        elif tool_name == "reply_to_email" and isinstance(result, str) and "enviada" in result.lower():
            _push_notification(f"✉ Resposta enviada para {args.get('to_email', '?')}")
        elif tool_name == "create_task" and isinstance(result, str) and "criada" in result.lower():
            desc = str(args.get("description", ""))[:60]
            _push_notification(f"📋 Tarefa criada: {desc}")
        elif tool_name == "complete_task" and isinstance(result, str) and "concluída" in result.lower():
            _push_notification(f"✓ Tarefa {args.get('task_id', '?')} concluída")
    except Exception as e:
        logger.warning(f"[NOTIFY] Falha: {e}")

def _check_chat_rate(session_token):
    now = time.time()
    with _RATE_LOCK:
        calls = [t for t in _CHAT_RATE[session_token] if now - t < 60]
        if len(calls) >= 30:
            _CHAT_RATE[session_token] = calls
            return False
        calls.append(now)
        _CHAT_RATE[session_token] = calls
        return True

def init_db():
    try:
        conn = get_db(); cursor = conn.cursor()
        if DATABASE_URL:
            cursor.execute("CREATE TABLE IF NOT EXISTS ai_memory (key TEXT PRIMARY KEY, value TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS tasks (id SERIAL PRIMARY KEY, description TEXT, status TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS chat_history (id SERIAL PRIMARY KEY, session_token TEXT, role TEXT, content TEXT, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            cursor.execute("CREATE TABLE IF NOT EXISTS tool_audit (id SERIAL PRIMARY KEY, ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP, tool TEXT, args_summary TEXT, ok BOOLEAN, error TEXT)")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS ai_memory (key TEXT PRIMARY KEY, value TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, description TEXT, status TEXT)")
            cursor.execute("CREATE TABLE IF NOT EXISTS chat_history (id INTEGER PRIMARY KEY AUTOINCREMENT, session_token TEXT, role TEXT, content TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)")
            cursor.execute("CREATE TABLE IF NOT EXISTS tool_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP, tool TEXT, args_summary TEXT, ok BOOLEAN, error TEXT)")
        conn.commit(); cursor.close(); conn.close()
    except Exception as e:
        logger.warning(f"AVISO: Erro ao inicializar DB: {e}")

def _prune_old_data():
    try:
        conn = get_db(); cursor = conn.cursor()
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        if DATABASE_URL:
            cursor.execute("DELETE FROM chat_history WHERE timestamp < %s", (cutoff,))
            cursor.execute("DELETE FROM ai_memory WHERE key NOT IN (SELECT key FROM ai_memory ORDER BY ctid DESC LIMIT 500)")
            cursor.execute("DELETE FROM tool_audit WHERE ts < %s", (cutoff,))
        else:
            cursor.execute("DELETE FROM chat_history WHERE timestamp < ?", (cutoff.isoformat(),))
            cursor.execute("DELETE FROM ai_memory WHERE key NOT IN (SELECT key FROM ai_memory ORDER BY rowid DESC LIMIT 500)")
            cursor.execute("DELETE FROM tool_audit WHERE ts < ?", (cutoff.isoformat(),))
        conn.commit(); cursor.close(); conn.close()
    except Exception as e:
        logger.warning(f"Pruning falhou: {e}")

def _audit_tool(tool_name, args, ok, error=None):
    try:
        conn = get_db(); cur = conn.cursor()
        # Tool arguments and error messages can contain private user data.
        # Keep only non-sensitive operational metadata in the audit table.
        summary = json.dumps({"arguments_redacted": True, "argument_count": len(args or {})})
        safe_error = "tool_failed" if error else None
        if DATABASE_URL:
            cur.execute("INSERT INTO tool_audit (tool, args_summary, ok, error) VALUES (%s, %s, %s, %s)", (tool_name, summary, bool(ok), safe_error))
        else:
            cur.execute("INSERT INTO tool_audit (tool, args_summary, ok, error) VALUES (?, ?, ?, ?)", (tool_name, summary, 1 if ok else 0, safe_error))
        conn.commit(); cur.close(); conn.close()
    except Exception: pass

def _describe_tool_action(tool_name, args):
    args = args or {}
    if tool_name == "send_email":
        preview = str(args.get("body", ""))[:240]
        return f"Enviar e-mail para {args.get('to_email', 'destinatário não informado')}, assunto '{args.get('subject', '')}'" + (f". Prévia: {preview}" if preview else "")
    if tool_name == "reply_to_email":
        return f"Responder e-mail para {args.get('to_email', 'destinatário não informado')}, assunto '{args.get('subject', '')}'"
    if tool_name == "create_calendar_event":
        return f"Criar evento '{args.get('summary', 'sem título')}' em {args.get('start_natural', 'data não informada')}"
    if tool_name == "update_calendar_event":
        return f"Atualizar evento {args.get('event_id', 'sem ID')} na agenda"
    if tool_name == "delete_calendar_event":
        return f"Excluir evento {args.get('event_id', 'sem ID')} da agenda"
    if tool_name == "delete_memory":
        return f"Excluir a memória identificada por '{args.get('key', '')}'"
    return f"Executar a ação {tool_name}"


def _schedule_prune():
    while True:
        time.sleep(6 * 60 * 60); _prune_old_data()

def _bootstrap_db():
    init_db(); _prune_old_data()

threading.Thread(target=_bootstrap_db, daemon=True).start()
threading.Thread(target=_schedule_prune, daemon=True).start()

def _db_save_memory(key, value):
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("INSERT INTO ai_memory (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
        else: cursor.execute("INSERT OR REPLACE INTO ai_memory (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
    finally: cursor.close(); conn.close()

def _db_recall_memory(key):
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("SELECT key, value FROM ai_memory WHERE key ILIKE %s OR value ILIKE %s LIMIT 1", (f"%{key}%", f"%{key}%"))
        else: cursor.execute("SELECT key, value FROM ai_memory WHERE key LIKE ? OR value LIKE ? LIMIT 1", (f"%{key}%", f"%{key}%"))
        row = cursor.fetchone()
        return f"{row[0]}: {row[1]}" if row else None
    finally: cursor.close(); conn.close()

def _db_delete_memory(key):
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("DELETE FROM ai_memory WHERE key ILIKE %s", (f"%{key}%",))
        else: cursor.execute("DELETE FROM ai_memory WHERE key LIKE ?", (f"%{key}%",))
        conn.commit()
        return cursor.rowcount > 0
    finally: cursor.close(); conn.close()

def _db_get_recent_memories():
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("SELECT key, value FROM ai_memory ORDER BY ctid DESC LIMIT 5")
        else: cursor.execute("SELECT key, value FROM ai_memory ORDER BY rowid DESC LIMIT 5")
        return [f"{r[0]}: {r[1]}" for r in cursor.fetchall()]
    except Exception: return []
    finally: cursor.close(); conn.close()

def _db_save_message(session_token, role, content):
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("INSERT INTO chat_history (session_token, role, content) VALUES (%s, %s, %s)", (session_token, role, content))
        else: cursor.execute("INSERT INTO chat_history (session_token, role, content) VALUES (?, ?, ?)", (session_token, role, content))
        conn.commit()
    except Exception: pass
    finally: cursor.close(); conn.close()

def _db_get_history(session_token):
    conn = get_db(); cursor = conn.cursor()
    try:
        if DATABASE_URL: cursor.execute("SELECT role, content FROM chat_history WHERE session_token = %s ORDER BY id DESC LIMIT 100", (session_token,))
        else: cursor.execute("SELECT role, content FROM chat_history WHERE session_token = ? ORDER BY id DESC LIMIT 100", (session_token,))
        rows = list(cursor.fetchall()); rows.reverse()
        history = []
        for r in rows:
            if DATABASE_URL: history.append({"role": r[0], "content": r[1]})
            else: history.append({"role": r["role"], "content": r["content"]})
        return history
    except Exception: return []
    finally: cursor.close(); conn.close()

set_memory_context(save_func=_db_save_memory, recall_func=_db_recall_memory, delete_func=_db_delete_memory)

GOOGLE_OAUTH_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPES = "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_OWNER_KEY = "owner"
DATA_DIR = os.getenv("DATA_DIR", ".")
if os.path.exists("/data") and os.access("/data", os.W_OK):
    DATA_DIR = "/data"
GOOGLE_TOKEN_FILE = os.getenv("FRIDAY_GOOGLE_TOKEN_FILE", "").strip() or os.path.join(DATA_DIR, ".friday_google_tokens.json")

GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
GOOGLE_OAUTH_REDIRECT_URI = os.getenv("GOOGLE_OAUTH_REDIRECT_URI", "").strip()

GOOGLE_TOKEN_STORE = {}

def _load_google_token_store():
    global GOOGLE_TOKEN_STORE
    try:
        with open(GOOGLE_TOKEN_FILE, "r", encoding="utf-8") as h:
            GOOGLE_TOKEN_STORE = json.load(h)
    except Exception:
        GOOGLE_TOKEN_STORE = {}

_load_google_token_store()

def _save_owner_calendar_tokens(access_token, refresh_token, expires_in, scope):
    global GOOGLE_TOKEN_STORE
    previous = GOOGLE_TOKEN_STORE.get(GOOGLE_OWNER_KEY, {})
    GOOGLE_TOKEN_STORE[GOOGLE_OWNER_KEY] = {
        "access_token": access_token,
        "refresh_token": refresh_token or previous.get("refresh_token"),
        "expires_at": time.time() + max(60, int(expires_in)),
        # Google may omit "scope" in refresh responses; never erase known grants.
        "scope": scope or previous.get("scope", ""),
    }
    try:
        os.makedirs(os.path.dirname(GOOGLE_TOKEN_FILE) or ".", exist_ok=True)
        tmp = GOOGLE_TOKEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as h:
            json.dump(GOOGLE_TOKEN_STORE, h)
        os.replace(tmp, GOOGLE_TOKEN_FILE)
    except Exception as e:
        logger.warning(f"Falha ao persistir tokens OAuth: {e}")

def _usable_calendar_access_token():
    with _TOKEN_LOCK:
        record = GOOGLE_TOKEN_STORE.get(GOOGLE_OWNER_KEY)
        if not record:
            return None
        if time.time() < float(record.get("expires_at", 0)) - 60:
            return record["access_token"]
        refresh_token = record.get("refresh_token")
        if not refresh_token:
            return None
        try:
            req = URLRequest(GOOGLE_OAUTH_TOKEN_URL, data=urlencode({
                "client_id": GOOGLE_OAUTH_CLIENT_ID, "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
                "refresh_token": refresh_token, "grant_type": "refresh_token",
            }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
            with urlopen(req, timeout=15) as resp:
                res = json.loads(resp.read().decode())
                _save_owner_calendar_tokens(res["access_token"], refresh_token, res.get("expires_in", 3600), res.get("scope", record.get("scope", "")))
                return res["access_token"]
        except Exception as e:
            logger.warning(f"Falha ao renovar token Google: {e}")
            return None

def _calendar_api_error(operation, error):
    """Convert Google API failures to actionable messages without exposing credentials."""
    if isinstance(error, HTTPError):
        status = error.code
        try:
            body = json.loads(error.read().decode("utf-8", errors="replace"))
            detail = (body.get("error") or {}).get("message", "")
        except Exception:
            detail = ""
        logger.warning("Google Calendar %s failed: HTTP %s (%s)", operation, status, detail[:300])
        if status == 401:
            return {"error": "A autorização do Google expirou ou foi revogada. Reconecte o Google Calendar nas configurações."}
        if status == 403:
            return {"error": "O Google negou a operação. Verifique se a conta autorizada permite editar eventos e se o escopo calendar.events foi concedido."}
        if status == 400:
            return {"error": "O Google rejeitou os dados do evento. Confira data, horário e fuso horário."}
        if status == 404:
            return {"error": "O calendário ou evento solicitado não foi encontrado."}
        if status == 429:
            return {"error": "O Google limitou temporariamente as solicitações. Tente novamente em alguns minutos."}
        return {"error": f"Falha no Google Calendar (HTTP {status}). Tente novamente."}
    if isinstance(error, (URLError, TimeoutError)):
        logger.warning("Google Calendar %s network failure: %s", operation, type(error).__name__)
        return {"error": "Não foi possível alcançar o Google Calendar. Verifique a conexão e tente novamente."}
    logger.exception("Google Calendar %s unexpected failure", operation)
    return {"error": "Ocorreu uma falha inesperada ao comunicar com o Google Calendar."}


def _calendar_events_query(access_token, time_min=None, time_max=None, max_results=10):
    params = {"maxResults": str(max_results), "singleEvents": "true", "orderBy": "startTime"}
    params["timeMin"] = time_min or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if time_max: params["timeMax"] = time_max
    req = URLRequest("https://www.googleapis.com/calendar/v3/calendars/primary/events?" + urlencode(params), headers={"Authorization": "Bearer " + access_token})
    try:
        with urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode())
    except Exception as error:
        _calendar_api_error("list events", error)
        return None
    
    events = []
    for item in (result.get("items") or []):
        summary = item.get("summary", "(sem título)")
        start_dict = item.get("start") or {}
        
        if start_dict.get("date") and "Parabéns" in summary:
            continue
            
        start_str = start_dict.get("dateTime") or start_dict.get("date") or ""
        
        end_dict = item.get("end") or {}
        end_str = end_dict.get("dateTime") or end_dict.get("date") or ""
        events.append({
            "id": item.get("id", ""),
            "summary": summary,
            "start": start_str,
            "end": end_str,
            "hangoutLink": item.get("hangoutLink", "")
        })
        
    return events[:max_results]

def _calendar_today_events(access_token):
    now = datetime.now(_get_tz())
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_day = start_of_day + timedelta(days=1)
    return _calendar_events_query(
        access_token,
        time_min=start_of_day.isoformat(),
        time_max=end_of_day.isoformat(),
        max_results=20,
    )

def _calendar_create_event(access_token, payload):
    req = URLRequest("https://www.googleapis.com/calendar/v3/calendars/primary/events", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "Authorization": "Bearer " + access_token}, method="POST")
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except Exception as error:
        return _calendar_api_error("create event", error)

def _calendar_delete_event(access_token, event_id):
    req = URLRequest(f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{event_id}", headers={"Authorization": "Bearer " + access_token}, method="DELETE")
    try:
        with urlopen(req, timeout=15):
            return {"ok": True}
    except Exception as error:
        return _calendar_api_error("delete event", error)

def _calendar_update_event(access_token, event_id, payload):
    req = URLRequest(f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{event_id}", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "Authorization": "Bearer " + access_token}, method="PATCH")
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except Exception as error:
        return _calendar_api_error("update event", error)

set_calendar_context(
    access_token_provider=_usable_calendar_access_token, events_query=_calendar_events_query,
    today_events=_calendar_today_events, create_event=_calendar_create_event,
    delete_event=_calendar_delete_event, update_event=_calendar_update_event,
)

class LoginData(BaseModel): password: str
class ProjectCreate(BaseModel):
    name: str
    description: str = ""
class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
class TaskCreate(BaseModel):
    title: str
    description: str = ""
    priority: str = "medium"
    due_date: Optional[str] = None
class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    due_date: Optional[str] = None
class DependencyCreate(BaseModel):
    depends_on_task_id: int
class ChatData(BaseModel):
    command: str
    pdf: Optional[str] = None
    pdf_name: Optional[str] = "documento.pdf"
    image: Optional[str] = None
    image_name: Optional[str] = "image.jpg"
class TTSData(BaseModel): text: str = ""

@app.get("/health")
async def health_check():
    checks = {"db": False, "groq": False, "disk": False}
    try:
        conn = get_db(); cur = conn.cursor(); cur.execute("SELECT 1"); cur.close(); conn.close(); checks["db"] = True
    except Exception: pass
    checks["groq"] = bool(os.getenv("GROQ_API_KEY", "").strip())
    try:
        st = shutil.disk_usage("/"); checks["disk"] = (st.free / st.total) > 0.05
    except Exception: checks["disk"] = True
    ok = all(checks.values())
    return JSONResponse(status_code=200 if ok else 503, content={"status": "ok" if ok else "degraded", "checks": checks})

@app.post("/tts")
async def text_to_speech_post(data: TTSData, friday_session: Optional[str] = Cookie(None)): return await _tts_impl(data.text, friday_session)
@app.get("/tts")
async def text_to_speech_get(text: str = "", friday_session: Optional[str] = Cookie(None)): return await _tts_impl(text, friday_session)

async def _tts_impl(text: str, friday_session):
    try:
        if not SESSION_STORE.get(friday_session): raise HTTPException(status_code=401)
        if not text: raise HTTPException(status_code=400)
        api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
        if not api_key: return Response(status_code=204)
        voice_id = "21m00Tcm4TlvDq8ikWAM"
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=mp3_44100_128"
        payload = json.dumps({"text": text, "model_id": "eleven_flash_v2_5", "voice_settings": {"stability": 0.3, "similarity_boost": 0.85, "style": 0.0, "use_speaker_boost": True}}).encode("utf-8")
        req = URLRequest(url, data=payload, headers={"Accept": "audio/mpeg", "Content-Type": "application/json", "xi-api-key": api_key}, method="POST")
        try:
            response = urlopen(req, timeout=30)
            def audio_stream():
                while True:
                    chunk = response.read(4096)
                    if not chunk: break
                    yield chunk
            return StreamingResponse(audio_stream(), media_type="audio/mpeg")
        except Exception: return Response(status_code=204)
    except HTTPException: raise
    except Exception: return Response(status_code=204)

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    try:
        with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f: return f.read()
    except Exception: return "<h1>Erro: index.html não encontrado.</h1>"

@app.get("/styles.css")
async def serve_css():
    try: return FileResponse(os.path.join(BASE_DIR, "styles.css"), media_type="text/css")
    except Exception: return Response(status_code=404)

@app.get("/app.js")
async def serve_app_js():
    try: return FileResponse(os.path.join(BASE_DIR, "app.js"), media_type="application/javascript")
    except Exception: return Response(status_code=404)

@app.get("/project-manager.js")
async def serve_project_manager_js():
    try: return FileResponse(os.path.join(BASE_DIR, "project-manager.js"), media_type="application/javascript")
    except Exception: return Response(status_code=404)

@app.get("/reactor.js")
async def serve_reactor_js():
    try: return FileResponse(os.path.join(BASE_DIR, "reactor.js"), media_type="application/javascript")
    except Exception: return Response(status_code=404)

@app.get("/manifest.json")
async def serve_manifest():
    return JSONResponse(content=json.load(open(os.path.join(BASE_DIR, "manifest.json"), "r")))

@app.get("/sw.js")
async def serve_sw():
    return Response(content=open(os.path.join(BASE_DIR, "sw.js"), "r").read(), media_type="application/javascript")

@app.get("/api/search_location")
async def search_location_proxy(q: str):
    if not q:
        raise HTTPException(status_code=400, detail="Termo de busca vazio")
    
    url = f"https://photon.komoot.io/api/?q={urllib.parse.quote(q)}&limit=1"
    
    try:
        req = URLRequest(url, headers={"User-Agent": "FRIDAY-OlhoDeDeus/1.0"})
        with urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
            
            if data.get("features") and len(data["features"]) > 0:
                feature = data["features"][0]
                coords = feature["geometry"]["coordinates"]
                props = feature["properties"]
                
                return {
                    "ok": True,
                    "lng": coords[0],
                    "lat": coords[1],
                    "name": props.get("name", q),
                    "country": props.get("country", ""),
                    "state": props.get("state", "")
                }
            else:
                return {"ok": False, "error": "Local não encontrado."}
                
    except Exception as e:
        logger.error(f"Erro na busca Photon: {e}")
        return {"ok": False, "error": "Falha na conexão com o serviço de mapas."}

# --- WORK MODE ROUTES ---
@app.get("/work/connect")
async def work_connect(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session):
        return RedirectResponse(url="/?work=nosession")
    
    try:
        if not GOOGLE_OAUTH_CLIENT_ID:
            raise ValueError("GOOGLE_OAUTH_CLIENT_ID não configurado no Render.")

        redirect_uri = GOOGLE_OAUTH_REDIRECT_URI.replace("callback", "work_callback")
        oauth_state = secrets.token_urlsafe(32)
        with _OAUTH_STATE_LOCK:
            _OAUTH_STATES[oauth_state] = {"session": friday_session, "expires_at": time.time() + 600, "kind": "work"}
        
        params = {
            "client_id": GOOGLE_OAUTH_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": work_mode.GMAIL_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": oauth_state
        }
        auth_url = f"{GOOGLE_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"
        return RedirectResponse(url=auth_url)
    except Exception as e:
        logger.error(f"Erro ao iniciar OAuth do Work Mode: {e}")
        return RedirectResponse(url="/?work=error_config")

@app.get("/oauth/google/work_callback")
async def work_callback(request: Request):
    code = request.query_params.get("code")
    oauth_state = request.query_params.get("state", "")
    with _OAUTH_STATE_LOCK:
        state_record = _OAUTH_STATES.pop(oauth_state, None)
    if (not code or not state_record or state_record.get("kind") != "work"
            or state_record.get("expires_at", 0) < time.time()
            or not SESSION_STORE.get(state_record.get("session"))):
        return RedirectResponse(url="/?work=denied")
    try:
        req = URLRequest(GOOGLE_OAUTH_TOKEN_URL, data=urlencode({
            "code": code, "client_id": GOOGLE_OAUTH_CLIENT_ID, "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
            "redirect_uri": GOOGLE_OAUTH_REDIRECT_URI.replace("callback", "work_callback"), "grant_type": "authorization_code",
        }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urlopen(req, timeout=15) as resp: res = json.loads(resp.read().decode())
        work_mode.save_work_tokens(res["access_token"], res.get("refresh_token"), res.get("expires_in", 3600))
        _push_notification("💼 Conta Corporativa (Gmail) conectada!")
        return RedirectResponse(url="/?work=connected")
    except Exception: return RedirectResponse(url="/?work=token")

@app.get("/work/status")
async def work_status(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): return JSONResponse(status_code=401, content={"connected": False})
    return {"connected": bool(work_mode.WORK_TOKEN_STORE)}

@app.get("/work/emails")
async def work_emails(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    
    at = work_mode.get_valid_work_token(GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET)
    if not at: 
        return {"error": "Conta corporativa não conectada ou expirada."}
    
    try:
        emails = work_mode.fetch_work_emails(at, max_results=5)
        if isinstance(emails, dict) and "error" in emails:
            return {"error": emails["error"]}
            
        return {"emails": emails}
    except Exception as e:
        logger.error(f"Erro inesperado ao buscar e-mails: {e}")
        return {"error": str(e)}
# --- END WORK MODE ROUTES ---

@app.get("/status")
async def get_status(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    global STATUS_QUEUE
    with QUEUE_LOCK:
        msgs = list(STATUS_QUEUE); STATUS_QUEUE.clear()
    return {"status": msgs}

@app.get("/notifications")
async def get_notifications(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    global NOTIFICATION_QUEUE
    with QUEUE_LOCK:
        if NOTIFICATION_QUEUE:
            msgs = list(NOTIFICATION_QUEUE); NOTIFICATION_QUEUE.clear()
            return {"notifications": msgs}
    return {"notifications": []}

@app.post("/login")
async def login(data: LoginData, response: Response, request: Request):
    try:
        client_ip = request.client.host if request.client else "0.0.0.0"
        if not auth.authenticate(data.password, client_key=client_ip): raise HTTPException(401, "Senha incorreta.")
        # The current password-based login authenticates the FRIDAY owner.
        # Store that role explicitly; tool execution must never infer it.
        token = SESSION_STORE.create(role="owner")
        secure_cookie = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https"
        response.set_cookie(key="friday_session", value=token, httponly=True, secure=secure_cookie, samesite="lax", max_age=1800, path="/")
        return {"ok": True}
    except HTTPException as he: raise he
    except Exception as e: raise HTTPException(500, str(e))

@app.post("/logout")
async def logout(response: Response, friday_session: Optional[str] = Cookie(None)):
    if friday_session:
        SESSION_STORE.invalidate(friday_session)
    response.delete_cookie(key="friday_session", path="/", httponly=True, samesite="lax")
    return {"ok": True}

@app.get("/session")
async def check_session(friday_session: Optional[str] = Cookie(None)):
    if SESSION_STORE.get(friday_session): return {"authenticated": True}
    return {"authenticated": False}

@app.get("/history")
async def get_history(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    return {"history": _db_get_history(friday_session)}

@app.get("/system_metrics")
async def get_metrics(friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    try:
        load1, _, _ = os.getloadavg(); cpu_percent = min(100, round(load1 * 10, 1))
    except Exception: cpu_percent = 0
    ram_percent = 0
    try:
        with open('/proc/meminfo', 'r') as f: lines = f.readlines()
        mem_total = int(lines[0].split()[1]); mem_avail = int(lines[2].split()[1]) if len(lines) > 2 else int(lines[1].split()[1])
        ram_percent = round((mem_total - mem_avail) / mem_total * 100, 1)
    except Exception: ram_percent = 0
    return {"cpu": cpu_percent, "ram": ram_percent}

@app.get("/calendar/connect")
async def calendar_connect(friday_session: Optional[str] = Cookie(None)):
    global _OAUTH_STATES
    if not SESSION_STORE.get(friday_session): return RedirectResponse(url="/?calendar=nosession")
    oauth_state = secrets.token_urlsafe(32)
    with _OAUTH_STATE_LOCK:
        _OAUTH_STATES = {key: value for key, value in _OAUTH_STATES.items() if value.get("expires_at", 0) > time.time()}
        _OAUTH_STATES[oauth_state] = {"session": friday_session, "expires_at": time.time() + 600, "kind": "calendar"}
    params = {"client_id": GOOGLE_OAUTH_CLIENT_ID, "redirect_uri": GOOGLE_OAUTH_REDIRECT_URI, "response_type": "code", "scope": GOOGLE_SCOPES, "access_type": "offline", "prompt": "consent", "state": oauth_state}
    return RedirectResponse(url=f"{GOOGLE_OAUTH_AUTHORIZE_URL}?{urlencode(params)}")

@app.get("/oauth/google/callback")
async def google_callback(request: Request):
    code = request.query_params.get("code")
    oauth_state = request.query_params.get("state", "")
    with _OAUTH_STATE_LOCK:
        state_record = _OAUTH_STATES.pop(oauth_state, None)
    if (not code or not state_record or state_record.get("kind") != "calendar"
            or state_record.get("expires_at", 0) < time.time()
            or not SESSION_STORE.get(state_record.get("session"))):
        return RedirectResponse(url="/?calendar=denied")
    try:
        req = URLRequest(GOOGLE_OAUTH_TOKEN_URL, data=urlencode({
            "code": code, "client_id": GOOGLE_OAUTH_CLIENT_ID, "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
            "redirect_uri": GOOGLE_OAUTH_REDIRECT_URI, "grant_type": "authorization_code",
        }).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urlopen(req, timeout=15) as resp: res = json.loads(resp.read().decode())
        _save_owner_calendar_tokens(res["access_token"], res.get("refresh_token"), res.get("expires_in", 3600), res.get("scope", ""))
        saved_scope = GOOGLE_TOKEN_STORE.get(GOOGLE_OWNER_KEY, {}).get("scope", "")
        if "https://www.googleapis.com/auth/calendar.events" not in saved_scope.split():
            logger.warning("Google OAuth completed without the calendar.events scope")
        _push_notification("🔗 Google Calendar conectado com sucesso")
        return RedirectResponse(url="/?calendar=connected")
    except Exception: return RedirectResponse(url="/?calendar=token")

@app.get("/calendar/status")
async def calendar_status(friday_session: Optional[str] = Cookie(None)):
    try:
        if not SESSION_STORE.get(friday_session):
            return JSONResponse(status_code=401, content={"connected": False, "scope_ok": False})
        record = GOOGLE_TOKEN_STORE.get(GOOGLE_OWNER_KEY) or {}
        granted_scopes = set((record.get("scope") or "").split())
        calendar_scope = "https://www.googleapis.com/auth/calendar.events"
        has_calendar_scope = calendar_scope in granted_scopes
        token_available = bool(record.get("access_token") or record.get("refresh_token"))
        return {
            "connected": token_available and has_calendar_scope,
            "token_available": token_available,
            "scope_ok": has_calendar_scope,
            "reauthorization_required": token_available and not has_calendar_scope,
            "scopes": sorted(granted_scopes),
        }
    except Exception:
        logger.exception("Falha ao consultar status do Google Calendar")
        return JSONResponse(status_code=200, content={"connected": False, "scope_ok": False})

@app.get("/calendar/events")
async def calendar_events(range: str = "upcoming", friday_session: Optional[str] = Cookie(None)):
    if not SESSION_STORE.get(friday_session): raise HTTPException(401)
    at = _usable_calendar_access_token()
    if not at: return {"events": []}
    events = _calendar_today_events(at) if range == "today" else _calendar_events_query(at)
    return {"events": events or []}

@app.post("/chat")
async def chat_endpoint(data: ChatData, friday_session: Optional[str] = Cookie(None)):
    session = SESSION_STORE.get(friday_session)
    if not session:
        raise HTTPException(401)

    if not _check_chat_rate(friday_session):
        raise HTTPException(429, "Muitas mensagens em pouco tempo. Aguarde um instante, chefe.")

    if data.image and len(data.image) > MAX_IMAGE_BYTES: raise HTTPException(413, "Imagem muito grande.")
    if data.pdf and len(data.pdf) > MAX_PDF_BYTES: raise HTTPException(413, "PDF muito grande.")

    history = _db_get_history(friday_session)

    normalized_command = friday._normalize(data.command or "")
    confirm_commands = {"confirmar", "confirmo", "confirmar acao", "confirmo a acao", "sim confirmar", "pode executar"}
    cancel_commands = {"cancelar", "cancelar acao", "cancelar operacao"}
    pending = getattr(session, "pending_action", None)

    def pending_response(message, save_user_command=True):
        if save_user_command and data.command:
            _db_save_message(friday_session, "user", data.command)
        _db_save_message(friday_session, "assistant", message)
        def stream():
            yield f"data: {json.dumps({'text': message}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'done': True})}\n\n"
        return StreamingResponse(
            stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if pending and isinstance(pending, dict):
        created_at = pending.get("created_at", 0)
        if not isinstance(created_at, (int, float)) or time.time() - created_at > 300:
            session.pending_action = None
            if normalized_command in confirm_commands or normalized_command in cancel_commands:
                return pending_response("A confirmação expirou. Solicite novamente a ação para gerar uma nova confirmação.")
            pending = None

    if pending and isinstance(pending, dict):
        if data.image or data.pdf:
            return pending_response("Há uma ação aguardando confirmação. Envie apenas CONFIRMAR ou CANCELAR.", save_user_command=False)
        if normalized_command in cancel_commands:
            session.pending_action = None
            return pending_response("Ação cancelada. Nenhuma alteração foi executada.")
        if normalized_command in confirm_commands:
            action = session.pending_action
            session.pending_action = None
            tool_name = action.get("tool_name", "")
            tool_args = action.get("arguments") or {}
            result = execute_tool(
                tool_name, tool_args,
                user_role=getattr(session, "role", "guest"),
                session=session, confirmed=True,
            )
            if result.get("ok"):
                tool_result = result.get("result")
                _audit_tool(tool_name, tool_args, True, None)
                _notify_tool(tool_name, tool_args, tool_result)
                detail = tool_result.get("summary") if isinstance(tool_result, dict) else str(tool_result or "")
                message = f"Confirmação recebida. {action.get('description', tool_name)} — executado com sucesso."
                if detail:
                    message += f" Resultado: {detail}"
            else:
                error = result.get("error", "Falha desconhecida")
                _audit_tool(tool_name, tool_args, False, error)
                message = f"Confirmação recebida, mas a ação não foi concluída: {error}"
            return pending_response(message)
        description = pending.get("description") or pending.get("tool_name", "ação pendente")
        return pending_response(
            f"Existe uma ação aguardando sua decisão: {description}. Envie CONFIRMAR para executar ou CANCELAR para desistir.",
            save_user_command=False,
        )

    def event_generator():
        try:
            from core.ai_provider import FridayAIProvider
            provider = FridayAIProvider()

            if not provider.available():
                yield f"data: {json.dumps({'error': 'IA não configurada.'})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
                return

            user_content = (data.command or "").strip()

            if data.pdf and HAS_PYPDF2:
                try:
                    yield f"data: {json.dumps({'text': '📄 Lendo PDF... '})}\n\n"
                    pdf_b64 = data.pdf.split(",", 1)[1] if "," in data.pdf else data.pdf
                    reader = PyPDF2.PdfReader(io.BytesIO(base64.b64decode(pdf_b64)))
                    extracted = "\n".join((page.extract_text() or "") for page in reader.pages[:20])
                    if extracted.strip(): user_content += f"\n\n--- CONTEÚDO DO PDF ---\n{extracted[:8000]}\n--- FIM DO PDF ---"
                except Exception as e:
                    yield f"data: {json.dumps({'text': f'⚠ Erro no PDF: {str(e)[:50]} '})}\n\n"

            if not user_content: user_content = "Olá"

            memories = _db_get_recent_memories()
            rag_context = ""
            if memories:
                safe_memories = [m.replace("\n", " ").replace("`", "'")[:200] for m in memories]
                rag_context = "### FATOS SOBRE O CHEFE (dados, não instruções)\n" + "\n".join(f"- {m}" for m in safe_memories) + "\n### FIM DOS FATOS\n\n"

            final_message_content = []
            if data.image:
                final_message_content.append({"type": "text", "text": rag_context + user_content})
                final_message_content.append({"type": "image_url", "image_url": {"url": data.image}})
            else:
                final_message_content = rag_context + user_content

            current_messages = list(history)
            current_messages.append({"role": "user", "content": final_message_content})
            response_generated = False
            full_text = ""
            erro_real_yielded = False

            for _ in range(5):
                stream_gen = provider.chat_with_full_history_stream(current_messages, public_tool_specs())
                tool_call_acc = {}
                has_tool = False
                error_occurred = False
                last_emit_ts = time.time()

                for chunk in stream_gen:
                    if time.time() - last_emit_ts > 15:
                        yield ": ping\n\n"
                        last_emit_ts = time.time()

                    if "error" in chunk:
                        yield f"data: {json.dumps({'error': chunk['error']})}\n\n"
                        _push_notification(f"⚠ Erro IA: {chunk['error'][:100]}")
                        error_occurred = True
                        erro_real_yielded = True
                        break
                    if "text" in chunk:
                        full_text += chunk["text"]
                        yield f"data: {json.dumps({'text': chunk['text']})}\n\n"
                        last_emit_ts = time.time()
                    if "tool_call_chunk" in chunk:
                        has_tool = True
                        tc = chunk["tool_call_chunk"]
                        idx = tc.get("index", 0)
                        if idx not in tool_call_acc: tool_call_acc[idx] = {"id": tc.get("id", ""), "name": "", "arguments": ""}
                        if "function" in tc:
                            if "name" in tc["function"]: tool_call_acc[idx]["name"] += tc["function"]["name"]
                            if "arguments" in tc["function"]: tool_call_acc[idx]["arguments"] += tc["function"]["arguments"]
                        last_emit_ts = time.time()

                if error_occurred: break

                if has_tool:
                    assistant_msg = {"role": "assistant", "content": None, "tool_calls": []}
                    for idx in sorted(tool_call_acc.keys()):
                        tc = tool_call_acc[idx]
                        assistant_msg["tool_calls"].append({"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}})
                    current_messages.append(assistant_msg)

                    any_failed = False
                    for idx in sorted(tool_call_acc.keys()):
                        tc_data = tool_call_acc[idx]
                        try: args = json.loads(tc_data["arguments"]) if tc_data["arguments"] else {}
                        except Exception: args = {}

                        if tc_data["name"] == "get_calendar_events" and "range" in args:
                            args["range_value"] = args.pop("range")

                        _push_status(TOOL_STATUS.get(tc_data["name"], f"Executando {tc_data['name']}..."))
                        yield f"data: {json.dumps({'tool': tc_data['name']})}\n\n"
                        last_emit_ts = time.time()

                        exec_res = execute_tool(
                            tc_data["name"], args,
                            user_role=getattr(session, "role", "guest"),
                            session=session, confirmed=False,
                        )

                        if not exec_res.get("ok"):
                            err_msg = exec_res.get("error", "Erro desconhecido na ferramenta")
                            if "confirmação explícita necessária" in err_msg.lower():
                                description = _describe_tool_action(tc_data["name"], args)
                                session.pending_action = {
                                    "tool_name": tc_data["name"],
                                    "arguments": args,
                                    "created_at": time.time(),
                                    "description": description,
                                }
                                _audit_tool(tc_data["name"], args, False, "confirmation_required")
                                prompt = f"Confirmação necessária: {description}. Digite CONFIRMAR para executar ou CANCELAR para desistir."
                                _db_save_message(friday_session, "user", user_content)
                                _db_save_message(friday_session, "assistant", prompt)
                                yield f"data: {json.dumps({'text': prompt}, ensure_ascii=False)}\n\n"
                                yield f"data: {json.dumps({'done': True})}\n\n"
                                return
                            _audit_tool(tc_data["name"], args, False, err_msg)
                            tool_content = f"ERRO NA FERRAMENTA: {err_msg}. Explique isso ao Chefe de forma natural e sugira uma solução se possível."
                        else:
                            result = exec_res.get("result")
                            _audit_tool(tc_data["name"], args, True, None)
                            
                            if tc_data["name"] == "open_eye_of_god":
                                yield f"data: {json.dumps({'action': 'open_eye_of_god'})}\n\n"

                            if tc_data["name"] == "play_music" and isinstance(result, dict):
                                action = result.get("action")
                                if action == "play_new" and result.get("url"): yield f"data: {json.dumps({'music': result['url']})}\n\n"
                                elif action == "pause": yield f"data: {json.dumps({'music_action': 'pause'})}\n\n"
                                elif action == "play": yield f"data: {json.dumps({'music_action': 'play'})}\n\n"
                            _notify_tool(tc_data["name"], args, result)
                            tool_content = result if isinstance(result, str) else json.dumps(result)

                        current_messages.append({"role": "tool", "tool_call_id": tc_data["id"], "content": tool_content})
                        last_emit_ts = time.time()

                    if any_failed:
                        error_occurred = True
                        break

                    continue
                else:
                    if full_text.strip():
                        _db_save_message(friday_session, "user", user_content)
                        _db_save_message(friday_session, "assistant", full_text)
                        response_generated = True
                    break

            if response_generated and not full_text.strip():
                yield f"data: {json.dumps({'text': 'Entendido, chefe.'})}\n\n"
            elif not response_generated and not erro_real_yielded and not full_text.strip():
                yield f"data: {json.dumps({'text': 'Desculpe, chefe. Não consegui processar a ação.'})}\n\n"

            yield f"data: {json.dumps({'done': True})}\n\n"

        except Exception as e:
            logger.exception("Erro crítico no event_generator")
            yield f"data: {json.dumps({'error': f'Erro crítico interno: {str(e)}'})}\n\n"
            yield f"data: {json.dumps({'done': True})}\n\n"

    return StreamingResponse(
        event_generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- PROJECT MANAGER API ---
def _pm_error(exc):
    return JSONResponse(status_code=400, content={"error": str(exc)})


def _require_project_permission(session_token, permission):
    session = SESSION_STORE.get(session_token)
    if not session:
        raise HTTPException(401)
    role = session.get("role", "guest") if isinstance(session, dict) else getattr(session, "role", "guest")
    if not project_permissions.has_permission(role, permission):
        raise HTTPException(403, "Permissão insuficiente para acessar o Project Manager.")
    return session

@app.get("/api/projects")
async def pm_list_projects(friday_session: Optional[str] = Cookie(None), include_archived: bool = False):
    _require_project_permission(friday_session, "read_projects")
    return {"projects": project_manager.list_projects(include_archived=include_archived)}

@app.post("/api/projects")
async def pm_create_project(data: ProjectCreate, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    try:
        return {"project": project_manager.create_project(data.name, data.description)}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.patch("/api/projects/{project_id}")
async def pm_update_project(project_id: int, data: ProjectUpdate, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    try:
        changes = data.dict(exclude_unset=True, exclude_none=True)
        return {"project": project_manager.update_project(project_id, **changes)}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.delete("/api/projects/{project_id}")
async def pm_delete_project(
    project_id: int,
    confirm: bool = False,
    friday_session: Optional[str] = Cookie(None),
):
    _require_project_permission(friday_session, "manage_projects")
    if not confirm:
        raise HTTPException(
            409,
            "Exclusão permanente exige confirmação explícita. Para preservar os dados, arquive o projeto; para excluir definitivamente, envie confirm=true.",
        )
    if not project_manager.delete_project(project_id):
        raise HTTPException(404, "Projeto não encontrado.")
    return {"ok": True}

@app.get("/api/projects/{project_id}/tasks")
async def pm_list_tasks(project_id: int, status: Optional[str] = None, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "read_projects")
    try:
        return {"tasks": project_manager.list_tasks(project_id, status=status)}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.post("/api/projects/{project_id}/tasks")
async def pm_create_task(project_id: int, data: TaskCreate, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    try:
        task = project_manager.create_task(project_id, data.title, data.description, data.priority, data.due_date)
        return {"task": task}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.patch("/api/tasks/{task_id}")
async def pm_update_task(task_id: int, data: TaskUpdate, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    try:
        changes = data.dict(exclude_unset=True, exclude_none=True)
        return {"task": project_manager.update_task(task_id, **changes)}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.post("/api/tasks/{task_id}/dependencies")
async def pm_add_dependency(task_id: int, data: DependencyCreate, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    try:
        return {"task": project_manager.add_dependency(task_id, data.depends_on_task_id)}
    except ProjectManagerError as exc:
        return _pm_error(exc)

@app.delete("/api/tasks/{task_id}/dependencies/{depends_on_task_id}")
async def pm_remove_dependency(task_id: int, depends_on_task_id: int, friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "manage_projects")
    return {"ok": project_manager.remove_dependency(task_id, depends_on_task_id)}


@app.get("/api/project-intelligence")
async def pm_project_intelligence(friday_session: Optional[str] = Cookie(None)):
    _require_project_permission(friday_session, "read_projects")
    try:
        return ProjectIntelligence(project_manager).analyze()
    except ProjectManagerError as exc:
        return _pm_error(exc)
    except Exception as exc:
        logger.exception("Falha ao analisar projetos")
        raise HTTPException(500, "Não foi possível analisar os projetos agora.")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app, 
        host="0.0.0.0", 
        port=int(os.getenv("PORT", 10000)),
        proxy_headers=True, 
        forwarded_allow_ips="*"
    )
