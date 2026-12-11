from fastapi import FastAPI, HTTPException, Depends, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import Response
from pydantic import BaseModel
from typing import Optional, List
import requests
import os
import math
import json
import bisect
import psycopg2
import bcrypt
from jose import JWTError, jwt
from datetime import datetime, timedelta
import uuid
import cloudinary
import cloudinary.uploader
import secrets
from pydub import AudioSegment
import io
import re

try:
    from num2words import num2words
except ImportError:
    num2words = None

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

ELEVEN_API_KEY = os.getenv("ELEVEN_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
SECRET_KEY = os.getenv("SECRET_KEY", "supersecretkey")
MP_ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN")
MP_PUBLIC_KEY = os.getenv("MP_PUBLIC_KEY")
RESEND_API_KEY = os.getenv("RESEND_API_KEY")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "ednir-lima@hotmail.com")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://ai-ek-generator-pro-b35e6--preview.goskip.app")

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_DAYS = 30

# Editor em camadas: limites e custo
MAX_MUSIC_BYTES = 15 * 1024 * 1024
MAX_MIX_SECONDS = 300
MIX_COST = 2  # gerar a voz custa 1 + exportar com musica custa 2 = 3 no total
MANUAL_EXPORT_COST = 5  # editor manual: exportar custa 5 creditos, com ou sem voz gerada
MAX_CLIPS = 30
ANNOUNCEMENT_KINDS = ["novidade", "melhoria", "correcao", "aviso"]
MAX_ENVELOPE_POINTS = 200
ENVELOPE_STEP_MS = 10
MAX_EXTRA_FILES = 5
MAX_TOTAL_UPLOAD_BYTES = 30 * 1024 * 1024

security = HTTPBearer()

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET")
)

VOICES = {
    "promocional": "ZqE9vIHPcrC35dZv0Svu",
    "institucional": "Qrdut83w0Cr152Yb4Xn3",
    "calmo": "ORgG8rwdAiMYRug8RJwR",
    "entusiasta": "MZxV5lN3cv7hi1376O0m",
    "neutro": "czvzJwIVS2asEKnthV40"
}

PLAN_RULES = {
    "free": {"voices": ["calmo", "neutro"], "max_chars": 300},
    "avulso": {"voices": ["calmo", "neutro"], "max_chars": 300},
    "pro": {"voices": ["calmo", "neutro", "institucional"], "max_chars": 600},
    "premium": {"voices": ["promocional", "institucional", "calmo", "entusiasta", "neutro"], "max_chars": 99999}
}

PLANS = {
    "pro": {"name": "Plano Pro", "price": 29.90, "credits": 100, "type": "subscription"},
    "premium": {"name": "Plano Premium", "price": 99.90, "credits": 999999, "type": "subscription"},
    "avulso": {"name": "Pacote Avulso", "price": 19.90, "credits": 20, "type": "one_time"}
}


def get_connection():
    return psycopg2.connect(DATABASE_URL)


def create_tables():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        plan TEXT DEFAULT 'free',
        credits INTEGER DEFAULT 10,
        role TEXT DEFAULT 'user',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS payments (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        mp_payment_id TEXT,
        plan TEXT,
        amount NUMERIC,
        status TEXT DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS audio_history (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        project_name TEXT,
        texto TEXT,
        tom TEXT,
        audio_url TEXT,
        cloudinary_public_id TEXT,
        has_music BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS support_tickets (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        nome TEXT,
        email TEXT,
        assunto TEXT,
        mensagem TEXT,
        status TEXT DEFAULT 'aberto',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS password_resets (
        id SERIAL PRIMARY KEY,
        user_id INTEGER REFERENCES users(id),
        token TEXT UNIQUE NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        used BOOLEAN DEFAULT FALSE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS announcements (
        id SERIAL PRIMARY KEY,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        kind TEXT DEFAULT 'novidade',
        created_by INTEGER REFERENCES users(id),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS announcement_reads (
        user_id INTEGER REFERENCES users(id),
        announcement_id INTEGER REFERENCES announcements(id) ON DELETE CASCADE,
        read_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, announcement_id)
    );
    """)
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS notifications_seen_at TIMESTAMP;")
    conn.commit()
    cur.close()
    conn.close()


@app.on_event("startup")
def startup():
    if DATABASE_URL:
        create_tables()


class UserCreate(BaseModel):
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class AudioRequest(BaseModel):
    texto: str
    tom: Optional[str] = "calmo"
    project_name: Optional[str] = "Sem titulo"


class PaymentRequest(BaseModel):
    plan: str
    token: Optional[str] = None
    payment_method: str = "pix"
    installments: Optional[int] = 1
    issuer_id: Optional[str] = None


class UpdateUserRequest(BaseModel):
    plan: Optional[str] = None
    credits: Optional[int] = None
    role: Optional[str] = None


class SupportRequest(BaseModel):
    nome: str
    email: str
    assunto: str
    mensagem: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


class AnnouncementCreate(BaseModel):
    title: str
    message: str
    kind: Optional[str] = "novidade"


def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("user_id")
    except JWTError:
        raise HTTPException(status_code=401, detail="Token invalido")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id,email,plan,credits,role FROM users WHERE id=%s", (user_id,))
    user = cur.fetchone()
    cur.close()
    conn.close()

    if not user:
        raise HTTPException(status_code=401)

    return {
        "id": user[0],
        "email": user[1],
        "plan": user[2],
        "credits": user[3],
        "role": user[4]
    }


def require_admin(current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Acesso negado")
    return current_user


def deduct_credits(user_id: int, amount: int = 1):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET credits = credits - %s WHERE id = %s", (amount, user_id))
    conn.commit()
    cur.close()
    conn.close()


def apply_plan(user_id: int, plan: str):
    plan_data = PLANS[plan]
    conn = get_connection()
    cur = conn.cursor()
    if plan_data["type"] == "one_time":
        cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (plan_data["credits"], user_id))
    else:
        cur.execute("UPDATE users SET plan = %s, credits = %s WHERE id = %s", (plan, plan_data["credits"], user_id))
    conn.commit()
    cur.close()
    conn.close()


def save_audio_history(user_id, project_name, texto, tom, audio_url, cloudinary_public_id, has_music=False):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO audio_history (user_id, project_name, texto, tom, audio_url, cloudinary_public_id, has_music)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (user_id, project_name, texto, tom, audio_url, cloudinary_public_id, has_music))
    new_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return new_id


def send_email(to: str, subject: str, html: str):
    if not RESEND_API_KEY:
        return
    requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json"
        },
        json={
            "from": "AI E&K Generator PRO <onboarding@resend.dev>",
            "to": [to],
            "subject": subject,
            "html": html
        }
    )


# =========================
# TEXTO PARA VOZ: numeros por extenso
# =========================
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")
_PHONE_RE = re.compile(r"(?<!\d)(?:\(?\d{2}\)?[\s.]?)?\d{4,5}-\d{4}(?!\d)")
_CURRENCY_RE = re.compile(r"R\$\s?(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{1,2}))?")
_HOURS_RE = re.compile(r"\b(\d{1,2})\s?[hH](?:(\d{2}))?\b")
_PERCENT_RE = re.compile(r"(\d+(?:,\d+)?)\s?%")
_NUMBER_RE = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:,\d+)?")


def _words(n: int) -> str:
    if num2words is None:
        return str(n)
    try:
        return num2words(n, lang="pt_BR").replace(",", "")
    except Exception:
        return str(n)


def _spell(digits: str) -> str:
    return " ".join(_words(int(c)) for c in digits if c.isdigit())


def _number_to_words(s: str) -> str:
    try:
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
            s = s.replace(".", "")
        if "," in s:
            inteiro, dec = s.split(",", 1)
            if len(dec) <= 2 and not dec.startswith("0"):
                dec_txt = _words(int(dec))
            else:
                dec_txt = _spell(dec)
            return f"{_words(int(inteiro))} vírgula {dec_txt}"
        if len(s) >= 8:
            return _spell(s)
        return _words(int(s))
    except Exception:
        return s


def _currency_to_words(match) -> str:
    try:
        inteiro = int(match.group(1).replace(".", ""))
        cent_txt = match.group(2)
        centavos = int(cent_txt.ljust(2, "0")) if cent_txt else 0
        partes = []
        if inteiro > 0:
            partes.append(f"{_words(inteiro)} {'real' if inteiro == 1 else 'reais'}")
        if centavos > 0:
            partes.append(f"{_words(centavos)} {'centavo' if centavos == 1 else 'centavos'}")
        if not partes:
            return "zero reais"
        return " e ".join(partes)
    except Exception:
        return match.group(0)


def _hours_to_words(match) -> str:
    try:
        h = int(match.group(1))
        m = match.group(2)
        h_txt = "uma" if h == 1 else "duas" if h == 2 else _words(h)
        txt = f"{h_txt} {'hora' if h == 1 else 'horas'}"
        if m and int(m) > 0:
            txt += f" e {_words(int(m))}"
        return txt
    except Exception:
        return match.group(0)


def _phone_to_words(match) -> str:
    partes = [p for p in re.split(r"[\s\-\(\)\.]+", match.group(0).strip()) if p]
    return ", ".join(_spell(p) for p in partes)


_NUMERO_RE = re.compile(r"\b(?:[nN][º°]\.?|[nN][úu]mero)\s*\(?(\d{1,6})\)?")


def _numero_to_words(match) -> str:
    # Depois de "nº" / "número": 4 digitos sao lidos em pares (3229 -> trinta e dois vinte e nove)
    digits = match.group(1)
    try:
        if len(digits) == 4 and digits[0] != "0" and digits[2:] != "00":
            primeiro = _words(int(digits[:2]))
            if digits[2] == "0":
                segundo = "zero " + _words(int(digits[3]))
            else:
                segundo = _words(int(digits[2:]))
            return f"número {primeiro} {segundo}"
        return f"número {_number_to_words(digits)}"
    except Exception:
        return match.group(0)


def prepare_text_for_tts(text: str) -> str:
    text = _EMOJI_RE.sub("", text)
    text = _NUMERO_RE.sub(_numero_to_words, text)
    text = _PHONE_RE.sub(_phone_to_words, text)
    text = _CURRENCY_RE.sub(_currency_to_words, text)
    text = _HOURS_RE.sub(_hours_to_words, text)
    text = _PERCENT_RE.sub(lambda m: f"{_number_to_words(m.group(1))} por cento", text)
    text = _NUMBER_RE.sub(lambda m: _number_to_words(m.group(0)), text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


# =========================
# MIXAGEM
# =========================
def mix_audio(voice_bytes: bytes, music_bytes: bytes, music_start_seconds: float = 0, music_offset_seconds: float = 3, music_volume: float = 70, mode: str = "auto") -> bytes:
    voice = AudioSegment.from_mp3(io.BytesIO(voice_bytes))
    music = AudioSegment.from_file(io.BytesIO(music_bytes))

    # Corta a musica a partir do ponto escolhido pelo usuario
    music_start_ms = int(music_start_seconds * 1000)
    music = music[music_start_ms:]

    # Ajusta volume da musica (0-100 para dB)
    volume_db = (music_volume / 100) * 20 - 20
    music = music + volume_db

    # Total necessario
    offset_ms = int(music_offset_seconds * 1000)
    total_duration = offset_ms + len(voice) + 30000

    if len(music) < total_duration:
        loops = total_duration // len(music) + 1
        music = music * loops

    if mode == "manual":
        # Modo manual: musica entra no offset definido pelo usuario
        music_intro = music[:offset_ms].fade_in(500)
        music_under_voice = music[offset_ms:offset_ms + len(voice)] - 12
        music_outro = music[offset_ms + len(voice):offset_ms + len(voice) + 30000]
        music_outro = music_outro.fade_out(5000)

        background = music_intro + music_under_voice + music_outro

        silence = AudioSegment.silent(duration=offset_ms)
        voice_with_delay = silence + voice

    else:
        # Modo automatico: intro 3s fixo
        music_intro = music[:3000].fade_in(500)
        music_under_voice = music[3000:3000 + len(voice)] - 15
        music_outro = music[3000 + len(voice):3000 + len(voice) + 30000]
        music_outro = music_outro + 8
        music_outro = music_outro.fade_out(5000)

        background = music_intro + music_under_voice + music_outro

        silence = AudioSegment.silent(duration=3000)
        voice_with_delay = silence + voice

    final = background.overlay(voice_with_delay)

    output = io.BytesIO()
    final.export(output, format="mp3")
    return output.getvalue()


def _volume_to_db(percent: float) -> float:
    percent = max(0.0, min(float(percent), 100.0))
    if percent <= 0:
        return -80.0
    return 20 * math.log10(percent / 100)


def compose_layers(
    voice: AudioSegment,
    music: AudioSegment,
    voice_start_seconds: float = 0,
    voice_volume: float = 100,
    music_timeline_start_seconds: float = 0,
    music_trim_start_seconds: float = 0,
    music_trim_end_seconds: float = 0,
    music_volume: float = 35,
    music_fade_in_seconds: float = 0,
    music_fade_out_seconds: float = 0,
) -> AudioSegment:
    # Trecho da musica que o usuario escolheu (ex.: so o refrao)
    trim_start_ms = max(0, int(music_trim_start_seconds * 1000))
    if music_trim_end_seconds and music_trim_end_seconds * 1000 > trim_start_ms:
        trim_end_ms = min(int(music_trim_end_seconds * 1000), len(music))
    else:
        trim_end_ms = len(music)
    clip = music[trim_start_ms:trim_end_ms]
    if len(clip) <= 0:
        raise ValueError("O trecho escolhido da musica esta vazio")

    clip = clip.apply_gain(_volume_to_db(music_volume))
    fade_in_ms = min(max(0, int(music_fade_in_seconds * 1000)), len(clip))
    fade_out_ms = min(max(0, int(music_fade_out_seconds * 1000)), len(clip))
    if fade_in_ms > 0:
        clip = clip.fade_in(fade_in_ms)
    if fade_out_ms > 0:
        clip = clip.fade_out(fade_out_ms)

    voice = voice.apply_gain(_volume_to_db(voice_volume))

    voice_start_ms = max(0, int(voice_start_seconds * 1000))
    music_start_ms = max(0, int(music_timeline_start_seconds * 1000))

    total_ms = max(voice_start_ms + len(voice), music_start_ms + len(clip))
    if total_ms > MAX_MIX_SECONDS * 1000:
        raise ValueError(f"A duracao total passa do limite de {MAX_MIX_SECONDS} segundos")

    base = AudioSegment.silent(duration=total_ms, frame_rate=44100).set_channels(2)
    base = base.overlay(clip, position=music_start_ms)
    base = base.overlay(voice, position=voice_start_ms)
    return base


def _clip_number(value, name: str, default: float = 0.0) -> float:
    try:
        number = float(default if value is None else value)
    except (TypeError, ValueError):
        raise ValueError(f"Valor invalido em '{name}'")
    if math.isnan(number) or math.isinf(number):
        raise ValueError(f"Valor invalido em '{name}'")
    return number


def _parse_envelope(envelope) -> list:
    # Curva de volume dentro do clipe: [{"t": segundos desde o inicio do pedaco visivel, "db": ganho em dB}]
    if envelope is None:
        return []
    if not isinstance(envelope, list):
        raise ValueError("Curva de volume invalida")
    if len(envelope) > MAX_ENVELOPE_POINTS:
        raise ValueError(f"Maximo de {MAX_ENVELOPE_POINTS} pontos de volume por clipe")
    points = []
    for point in envelope:
        if not isinstance(point, dict) or "t" not in point or "db" not in point:
            raise ValueError("Cada ponto da curva de volume precisa de 't' e 'db'")
        t_ms = max(0.0, _clip_number(point.get("t"), "t")) * 1000.0
        db = max(-60.0, min(_clip_number(point.get("db"), "db"), 12.0))
        points.append((t_ms, db))
    points.sort(key=lambda item: item[0])
    return points


def _envelope_db_at(points: list, times: list, t_ms: float) -> float:
    if t_ms <= times[0]:
        return points[0][1]
    if t_ms >= times[-1]:
        return points[-1][1]
    i = bisect.bisect_left(times, t_ms)
    t0, d0 = points[i - 1]
    t1, d1 = points[i]
    if t1 == t0:
        return d1
    return d0 + (d1 - d0) * (t_ms - t0) / (t1 - t0)


def _apply_envelope(piece: AudioSegment, points: list) -> AudioSegment:
    # Aplica a curva em passos de 10 ms (interpolacao linear em dB entre os pontos)
    times = [p[0] for p in points]
    total = len(piece)
    parts = []
    for start in range(0, total, ENVELOPE_STEP_MS):
        end = min(start + ENVELOPE_STEP_MS, total)
        gain = _envelope_db_at(points, times, (start + end) / 2.0)
        parts.append(piece[start:end].apply_gain(gain).raw_data)
    return piece._spawn(b"".join(parts))


def compose_clips(sources: dict, clips: list, normalize: bool = False) -> AudioSegment:
    # Junta varios clipes (da voz e de arquivos enviados) numa unica linha do tempo
    if not clips:
        raise ValueError("Nenhum clipe para exportar")

    # Com normalizacao, cada clipe entra 12 dB mais baixo para a soma nao estourar; depois o pico vai a -1 dB
    headroom_db = -12.0 if normalize else 0.0

    prepared = []
    total_ms = 0
    for i, clip in enumerate(clips, start=1):
        if not isinstance(clip, dict):
            raise ValueError(f"Clipe {i} invalido")

        origem = clip.get("source")
        if origem == "voice":
            source = sources.get("voice")
        elif origem == "file":
            try:
                source = sources.get(f"file:{int(clip.get('file_index'))}")
            except (TypeError, ValueError):
                source = None
        else:
            source = None
        if source is None:
            raise ValueError(f"Clipe {i}: audio de origem nao encontrado")

        start_ms = max(0, int(_clip_number(clip.get("start"), "start") * 1000))
        trim_start_ms = max(0, int(_clip_number(clip.get("trim_start"), "trim_start") * 1000))
        trim_end_ms = int(_clip_number(clip.get("trim_end"), "trim_end") * 1000)
        if trim_end_ms <= trim_start_ms:
            trim_end_ms = len(source)
        trim_end_ms = min(trim_end_ms, len(source))

        piece = source[trim_start_ms:trim_end_ms]
        if len(piece) <= 0:
            raise ValueError(f"Clipe {i}: o trecho escolhido esta vazio")

        # Ganho do clipe: gain_db (de -60 a +12 dB) tem prioridade; senao usa volume (0 a 100%)
        if clip.get("gain_db") is not None:
            gain_db = max(-60.0, min(_clip_number(clip.get("gain_db"), "gain_db"), 12.0))
        else:
            gain_db = _volume_to_db(_clip_number(clip.get("volume"), "volume", 100))
        piece = piece.apply_gain(gain_db + headroom_db)

        points = _parse_envelope(clip.get("envelope"))
        if points:
            piece = _apply_envelope(piece, points)

        fade_in_ms = min(max(0, int(_clip_number(clip.get("fade_in"), "fade_in") * 1000)), len(piece))
        fade_out_ms = min(max(0, int(_clip_number(clip.get("fade_out"), "fade_out") * 1000)), len(piece))
        if fade_in_ms > 0:
            piece = piece.fade_in(fade_in_ms)
        if fade_out_ms > 0:
            piece = piece.fade_out(fade_out_ms)

        total_ms = max(total_ms, start_ms + len(piece))
        if total_ms > MAX_MIX_SECONDS * 1000:
            raise ValueError(f"A duracao total passa do limite de {MAX_MIX_SECONDS} segundos")
        prepared.append((start_ms, piece))

    base = AudioSegment.silent(duration=total_ms, frame_rate=44100).set_channels(2)
    for start_ms, piece in prepared:
        base = base.overlay(piece, position=start_ms)

    if normalize and base.max_dBFS > -90:
        base = base.apply_gain(min(-1.0 - base.max_dBFS, 40.0))
    return base


@app.get("/")
def root():
    return {"status": "AI E&K Generator PRO ONLINE"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    return current_user


@app.get("/plans")
def get_plans():
    return [
        {"id": "avulso", "name": "Pacote Avulso", "price": 19.90, "credits": 20, "type": "one_time"},
        {"id": "pro", "name": "Plano Pro", "price": 29.90, "credits": 100, "type": "subscription"},
        {"id": "premium", "name": "Plano Premium", "price": 99.90, "credits": "ilimitado", "type": "subscription"}
    ]


@app.get("/mp/public-key")
def get_public_key():
    return {"public_key": MP_PUBLIC_KEY}


@app.get("/voices")
def voices(current_user: dict = Depends(get_current_user)):
    plan = current_user["plan"]
    if current_user["role"] == "admin":
        plan = "premium"
    rules = PLAN_RULES.get(plan, PLAN_RULES["free"])
    allowed = rules["voices"]
    all_voices = [
        {"id": "promocional", "name": "Promocional"},
        {"id": "institucional", "name": "Institucional"},
        {"id": "calmo", "name": "Calmo"},
        {"id": "entusiasta", "name": "Entusiasta"},
        {"id": "neutro", "name": "Neutro"}
    ]
    return [{**v, "locked": v["id"] not in allowed} for v in all_voices]


@app.post("/auth/forgot-password")
def forgot_password(data: ForgotPasswordRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, email FROM users WHERE email = %s", (data.email,))
    user = cur.fetchone()
    if not user:
        cur.close()
        conn.close()
        return {"message": "Se o email existir, voce recebera o link em breve"}
    user_id, email = user
    token = secrets.token_urlsafe(32)
    expires_at = datetime.utcnow() + timedelta(hours=1)
    cur.execute("INSERT INTO password_resets (user_id, token, expires_at) VALUES (%s, %s, %s)", (user_id, token, expires_at))
    conn.commit()
    cur.close()
    conn.close()
    reset_link = f"{FRONTEND_URL}/redefinir-senha?token={token}"
    send_email(
        to=email,
        subject="Redefinicao de senha - AI E&K Generator PRO",
        html=f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
            <h2 style="color: #1a1a2e;">Redefinicao de senha</h2>
            <p>Voce solicitou a redefinicao da sua senha no AI E&K Generator PRO.</p>
            <a href="{reset_link}" style="display:inline-block;background:#0066ff;color:white;padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:bold;margin:16px 0;">
                Redefinir minha senha
            </a>
            <p style="color:#666;font-size:13px;">Este link expira em 1 hora.</p>
        </div>
        """
    )
    return {"message": "Se o email existir, voce recebera o link em breve"}


@app.post("/auth/reset-password")
def reset_password(data: ResetPasswordRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, user_id, expires_at, used FROM password_resets WHERE token = %s", (data.token,))
    reset = cur.fetchone()
    if not reset:
        raise HTTPException(status_code=400, detail="Token invalido")
    reset_id, user_id, expires_at, used = reset
    if used:
        raise HTTPException(status_code=400, detail="Token ja utilizado")
    if datetime.utcnow() > expires_at:
        raise HTTPException(status_code=400, detail="Token expirado. Solicite um novo link.")
    hashed = bcrypt.hashpw(data.new_password.encode(), bcrypt.gensalt()).decode()
    cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (hashed, user_id))
    cur.execute("UPDATE password_resets SET used = TRUE WHERE id = %s", (reset_id,))
    conn.commit()
    cur.close()
    conn.close()
    return {"message": "Senha redefinida com sucesso"}


@app.post("/support")
def create_support(data: SupportRequest, current_user: dict = Depends(get_current_user)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO support_tickets (user_id, nome, email, assunto, mensagem) VALUES (%s, %s, %s, %s, %s)",
        (current_user["id"], data.nome, data.email, data.assunto, data.mensagem))
    conn.commit()
    cur.close()
    conn.close()
    send_email(
        to=ADMIN_EMAIL,
        subject=f"[Suporte] {data.assunto} - {data.nome}",
        html=f"""
        <h2>Nova mensagem de suporte</h2>
        <p><b>Nome:</b> {data.nome}</p>
        <p><b>Email:</b> {data.email}</p>
        <p><b>Assunto:</b> {data.assunto}</p>
        <p><b>Mensagem:</b></p>
        <p>{data.mensagem}</p>
        <hr>
        <p>Responda para: <a href="mailto:{data.email}">{data.email}</a></p>
        """
    )
    return {"message": "Mensagem enviada com sucesso"}


@app.get("/admin/support")
def admin_support(admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, nome, email, assunto, mensagem, status, created_at FROM support_tickets ORDER BY created_at DESC")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"id": row[0], "nome": row[1], "email": row[2], "assunto": row[3], "mensagem": row[4], "status": row[5], "created_at": row[6].strftime("%d/%m/%Y %H:%M")} for row in rows]


@app.put("/admin/support/{ticket_id}")
def update_support_status(ticket_id: int, admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE support_tickets SET status = 'resolvido' WHERE id = %s", (ticket_id,))
    conn.commit()
    cur.close()
    conn.close()
    return {"message": "Ticket resolvido"}


@app.get("/admin/stats")
def admin_stats(admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users WHERE role != 'admin'")
    total_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM audio_history")
    total_audios = cur.fetchone()[0]
    cur.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status = 'approved'")
    total_revenue = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM payments WHERE status = 'approved'")
    total_payments = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM support_tickets WHERE status = 'aberto'")
    open_tickets = cur.fetchone()[0]
    cur.execute("""
        SELECT DATE(created_at), COALESCE(SUM(amount), 0)
        FROM payments WHERE status = 'approved'
        AND created_at >= NOW() - INTERVAL '30 days'
        GROUP BY DATE(created_at)
        ORDER BY DATE(created_at)
    """)
    revenue_chart = [{"date": str(row[0]), "value": float(row[1])} for row in cur.fetchall()]
    cur.close()
    conn.close()
    return {"total_users": total_users, "total_audios": total_audios, "total_revenue": float(total_revenue), "total_payments": total_payments, "open_tickets": open_tickets, "revenue_chart": revenue_chart}


@app.get("/admin/users")
def admin_users(admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, email, plan, credits, role, created_at FROM users ORDER BY created_at DESC")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"id": row[0], "email": row[1], "plan": row[2], "credits": row[3], "role": row[4], "created_at": row[5].strftime("%d/%m/%Y")} for row in rows]


@app.put("/admin/users/{user_id}")
def admin_update_user(user_id: int, data: UpdateUserRequest, admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    if data.plan:
        cur.execute("UPDATE users SET plan = %s WHERE id = %s", (data.plan, user_id))
    if data.credits is not None:
        cur.execute("UPDATE users SET credits = %s WHERE id = %s", (data.credits, user_id))
    if data.role:
        cur.execute("UPDATE users SET role = %s WHERE id = %s", (data.role, user_id))
    conn.commit()
    cur.close()
    conn.close()
    return {"message": "Usuario atualizado"}


@app.get("/admin/payments")
def admin_payments(admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT p.id, u.email, p.plan, p.amount, p.status, p.created_at
        FROM payments p JOIN users u ON p.user_id = u.id
        ORDER BY p.created_at DESC LIMIT 100
    """)
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"id": row[0], "email": row[1], "plan": row[2], "amount": float(row[3]), "status": row[4], "created_at": row[5].strftime("%d/%m/%Y %H:%M")} for row in rows]


@app.get("/audio/history")
def get_audio_history(current_user: dict = Depends(get_current_user)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, project_name, texto, tom, audio_url, has_music, created_at
        FROM audio_history WHERE user_id = %s
        ORDER BY created_at DESC LIMIT 50
    """, (current_user["id"],))
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"id": row[0], "project_name": row[1], "texto": row[2], "tom": row[3], "audio_url": row[4], "has_music": row[5], "created_at": row[6].strftime("%d/%m/%Y %H:%M")} for row in rows]


@app.delete("/audio/history/{audio_id}")
def delete_audio(audio_id: int, current_user: dict = Depends(get_current_user)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT cloudinary_public_id, user_id FROM audio_history WHERE id = %s", (audio_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Audio nao encontrado")
    cloudinary_public_id, owner_id = row
    if owner_id != current_user["id"] and current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Sem permissao")
    if cloudinary_public_id:
        try:
            cloudinary.uploader.destroy(cloudinary_public_id, resource_type="video")
        except Exception:
            pass
    cur.execute("DELETE FROM audio_history WHERE id = %s", (audio_id,))
    conn.commit()
    cur.close()
    conn.close()
    return {"message": "Audio excluido com sucesso"}


@app.post("/payment/create")
def create_payment(data: PaymentRequest, current_user: dict = Depends(get_current_user)):
    if data.plan not in PLANS:
        raise HTTPException(status_code=400, detail="Plano invalido")
    plan_data = PLANS[data.plan]
    idempotency_key = str(uuid.uuid4())
    headers = {"Authorization": f"Bearer {MP_ACCESS_TOKEN}", "Content-Type": "application/json", "X-Idempotency-Key": idempotency_key}
    payload = {
        "transaction_amount": float(plan_data["price"]),
        "description": plan_data["name"],
        "payment_method_id": data.payment_method,
        "payer": {"email": current_user["email"]},
        "metadata": {"user_id": str(current_user["id"]), "plan": data.plan}
    }
    if data.payment_method == "credit_card":
        if not data.token:
            raise HTTPException(status_code=400, detail="Token do cartao obrigatorio")
        payload["token"] = data.token
        payload["installments"] = data.installments or 1
        if data.issuer_id:
            payload["issuer_id"] = data.issuer_id
    response = requests.post("https://api.mercadopago.com/v1/payments", json=payload, headers=headers)
    result = response.json()
    if response.status_code not in [200, 201]:
        raise HTTPException(status_code=400, detail=result.get("message", "Erro ao criar pagamento"))
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO payments (user_id, mp_payment_id, plan, amount, status) VALUES (%s, %s, %s, %s, %s)",
        (current_user["id"], str(result["id"]), data.plan, plan_data["price"], result["status"]))
    conn.commit()
    cur.close()
    conn.close()
    if result["status"] == "approved":
        apply_plan(current_user["id"], data.plan)
    response_data = {"payment_id": result["id"], "status": result["status"], "plan": data.plan}
    if data.payment_method == "pix":
        pix_data = result.get("point_of_interaction", {}).get("transaction_data", {})
        response_data["pix_qr_code"] = pix_data.get("qr_code")
        response_data["pix_qr_code_base64"] = pix_data.get("qr_code_base64")
    return response_data


@app.post("/webhook/mp")
async def webhook_mp(request: Request):
    body = await request.json()
    if body.get("type") != "payment":
        return {"status": "ignored"}
    payment_id = body.get("data", {}).get("id")
    if not payment_id:
        return {"status": "no payment id"}
    headers = {"Authorization": f"Bearer {MP_ACCESS_TOKEN}"}
    response = requests.get(f"https://api.mercadopago.com/v1/payments/{payment_id}", headers=headers)
    payment = response.json()
    if payment.get("status") != "approved":
        return {"status": "not approved"}
    metadata = payment.get("metadata", {})
    user_id = metadata.get("user_id")
    plan = metadata.get("plan")
    if not user_id or not plan:
        return {"status": "missing metadata"}
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE payments SET status = 'approved' WHERE mp_payment_id = %s", (str(payment_id),))
    conn.commit()
    cur.close()
    conn.close()
    apply_plan(int(user_id), plan)
    return {"status": "ok"}


@app.get("/payment/status/{payment_id}")
def payment_status(payment_id: str, current_user: dict = Depends(get_current_user)):
    headers = {"Authorization": f"Bearer {MP_ACCESS_TOKEN}"}
    response = requests.get(f"https://api.mercadopago.com/v1/payments/{payment_id}", headers=headers)
    result = response.json()
    return {"payment_id": payment_id, "status": result.get("status"), "status_detail": result.get("status_detail")}


@app.post("/register")
def register(user: UserCreate):
    hashed = bcrypt.hashpw(user.password.encode(), bcrypt.gensalt()).decode()
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO users (email,password_hash,plan,credits,role) VALUES (%s,%s,'free',10,'user')", (user.email, hashed))
        conn.commit()
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        cur.close()
        conn.close()
    return {"message": "Usuario criado"}


@app.post("/login")
def login(data: LoginRequest):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id,password_hash,role FROM users WHERE email=%s", (data.email,))
    user = cur.fetchone()
    cur.close()
    conn.close()
    if not user:
        raise HTTPException(status_code=400, detail="Usuario nao encontrado")
    user_id, password_hash, role = user
    if not bcrypt.checkpw(data.password.encode(), password_hash.encode()):
        raise HTTPException(status_code=400, detail="Senha invalida")
    token = create_access_token({"user_id": user_id, "role": role})
    return {"access_token": token, "token_type": "bearer"}


@app.get("/audio/test")
def test_audio():
    voice_id = VOICES["calmo"]
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": ELEVEN_API_KEY, "Content-Type": "application/json", "Accept": "audio/mpeg"}
    payload = {"text": "Teste direto de voz funcionando", "model_id": "eleven_multilingual_v2", "language_code": "pt"}
    response = requests.post(url, json=payload, headers=headers)
    if response.status_code != 200:
        raise HTTPException(status_code=500, detail=response.text)
    return Response(content=response.content, media_type="audio/mpeg")


@app.post("/audio/generate")
def generate_audio(data: AudioRequest, current_user: dict = Depends(get_current_user)):
    plan = current_user["plan"]
    is_admin = current_user["role"] == "admin"

    if not is_admin:
        if current_user["credits"] <= 0:
            raise HTTPException(status_code=402, detail="Creditos esgotados. Faca upgrade do seu plano para continuar.")
        rules = PLAN_RULES.get(plan, PLAN_RULES["free"])
        if data.tom not in rules["voices"]:
            raise HTTPException(status_code=403, detail="Voz nao disponivel no seu plano.")
        if len(data.texto) > rules["max_chars"]:
            raise HTTPException(status_code=403, detail="Texto excede o limite de caracteres do seu plano.")

    voice_id = VOICES.get(data.tom, VOICES["calmo"])
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": ELEVEN_API_KEY, "Content-Type": "application/json", "Accept": "audio/mpeg"}
    texto_preparado = prepare_text_for_tts(data.texto)
    payload = {"text": texto_preparado, "model_id": "eleven_multilingual_v2", "language_code": "pt"}

    response = requests.post(url, json=payload, headers=headers)
    if response.status_code != 200:
        raise HTTPException(status_code=500, detail=response.text)

    public_id = f"audio_{current_user['id']}_{uuid.uuid4().hex[:8]}"
    upload_result = cloudinary.uploader.upload(
        response.content, resource_type="video", public_id=public_id, folder="ek_generator", format="mp3"
    )
    audio_url = upload_result.get("secure_url")

    if not is_admin:
        deduct_credits(current_user["id"], 1)

    audio_id = save_audio_history(current_user["id"], data.project_name, data.texto, data.tom, audio_url, upload_result.get("public_id"), False)

    return {"audio_url": audio_url, "audio_id": audio_id, "message": "Audio gerado com sucesso"}


@app.post("/audio/generate-with-music")
async def generate_audio_with_music(
    texto: str = Form(...),
    tom: str = Form("calmo"),
    project_name: str = Form("Sem titulo"),
    music_file: UploadFile = File(...),
    music_start_seconds: float = Form(0),
    music_offset_seconds: float = Form(3),
    music_volume: float = Form(70),
    mode: str = Form("auto"),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("user_id")
    except JWTError:
        raise HTTPException(status_code=401, detail="Token invalido")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id,email,plan,credits,role FROM users WHERE id=%s", (user_id,))
    user = cur.fetchone()
    cur.close()
    conn.close()

    if not user:
        raise HTTPException(status_code=401)

    current_user = {"id": user[0], "email": user[1], "plan": user[2], "credits": user[3], "role": user[4]}
    is_admin = current_user["role"] == "admin"
    plan = current_user["plan"]

    if not is_admin:
        if current_user["credits"] < 3:
            raise HTTPException(status_code=402, detail="Creditos insuficientes. A mixagem com musica custa 3 creditos.")
        rules = PLAN_RULES.get(plan, PLAN_RULES["free"])
        if tom not in rules["voices"]:
            raise HTTPException(status_code=403, detail="Voz nao disponivel no seu plano.")
        if len(texto) > rules["max_chars"]:
            raise HTTPException(status_code=403, detail="Texto excede o limite de caracteres do seu plano.")

    voice_id = VOICES.get(tom, VOICES["calmo"])
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": ELEVEN_API_KEY, "Content-Type": "application/json", "Accept": "audio/mpeg"}
    texto_preparado = prepare_text_for_tts(texto)
    voice_payload = {"text": texto_preparado, "model_id": "eleven_multilingual_v2", "language_code": "pt"}

    voice_response = requests.post(url, json=voice_payload, headers=headers)
    if voice_response.status_code != 200:
        raise HTTPException(status_code=500, detail=voice_response.text)

    music_bytes = await music_file.read()
    final_audio = mix_audio(
        voice_response.content,
        music_bytes,
        music_start_seconds=music_start_seconds,
        music_offset_seconds=music_offset_seconds,
        music_volume=music_volume,
        mode=mode
    )

    public_id = f"audio_music_{current_user['id']}_{uuid.uuid4().hex[:8]}"
    upload_result = cloudinary.uploader.upload(
        final_audio, resource_type="video", public_id=public_id, folder="ek_generator", format="mp3"
    )
    audio_url = upload_result.get("secure_url")

    if not is_admin:
        deduct_credits(current_user["id"], 3)

    audio_id = save_audio_history(current_user["id"], project_name, texto, tom, audio_url, upload_result.get("public_id"), True)

    return {"audio_url": audio_url, "audio_id": audio_id, "message": "Audio com musica gerado com sucesso"}


# =========================
# EDITOR EM CAMADAS: exporta a voz ja gerada + musica
# =========================
@app.post("/audio/mix")
def mix_layers_endpoint(
    audio_id: int = Form(...),
    music_file: UploadFile = File(...),
    project_name: str = Form("Sem titulo"),
    voice_start_seconds: float = Form(0),
    voice_volume: float = Form(100),
    music_timeline_start_seconds: float = Form(0),
    music_trim_start_seconds: float = Form(0),
    music_trim_end_seconds: float = Form(0),
    music_volume: float = Form(35),
    music_fade_in_seconds: float = Form(0),
    music_fade_out_seconds: float = Form(0),
    current_user: dict = Depends(get_current_user)
):
    is_admin = current_user["role"] == "admin"

    if not is_admin and current_user["credits"] < MIX_COST:
        raise HTTPException(status_code=402, detail=f"Creditos insuficientes. Exportar com musica custa {MIX_COST} creditos.")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT user_id, audio_url, texto, tom, has_music FROM audio_history WHERE id = %s", (audio_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Audio nao encontrado")
    owner_id, voice_url, texto, tom, already_music = row
    if owner_id != current_user["id"] and not is_admin:
        raise HTTPException(status_code=403, detail="Sem permissao")
    if already_music:
        raise HTTPException(status_code=400, detail="Escolha um audio de voz sem musica")
    if not voice_url:
        raise HTTPException(status_code=400, detail="Este audio nao tem arquivo disponivel")

    music_bytes = music_file.file.read()
    if not music_bytes:
        raise HTTPException(status_code=400, detail="Arquivo de musica vazio")
    if len(music_bytes) > MAX_MUSIC_BYTES:
        raise HTTPException(status_code=413, detail="Arquivo de musica muito grande. O limite e 15 MB.")

    try:
        voice_resp = requests.get(voice_url, timeout=30)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Nao foi possivel carregar o audio da voz")
    if voice_resp.status_code != 200:
        raise HTTPException(status_code=502, detail="Nao foi possivel carregar o audio da voz")

    try:
        voice = AudioSegment.from_file(io.BytesIO(voice_resp.content), format="mp3")
        music = AudioSegment.from_file(io.BytesIO(music_bytes))
    except Exception:
        raise HTTPException(status_code=400, detail="Nao foi possivel ler o arquivo de audio. Use mp3, wav ou ogg.")

    try:
        final = compose_layers(
            voice,
            music,
            voice_start_seconds=voice_start_seconds,
            voice_volume=voice_volume,
            music_timeline_start_seconds=music_timeline_start_seconds,
            music_trim_start_seconds=music_trim_start_seconds,
            music_trim_end_seconds=music_trim_end_seconds,
            music_volume=music_volume,
            music_fade_in_seconds=music_fade_in_seconds,
            music_fade_out_seconds=music_fade_out_seconds,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    buffer = io.BytesIO()
    final.export(buffer, format="mp3", bitrate="192k")

    public_id = f"audio_mix_{current_user['id']}_{uuid.uuid4().hex[:8]}"
    try:
        upload_result = cloudinary.uploader.upload(
            buffer.getvalue(), resource_type="video", public_id=public_id, folder="ek_generator", format="mp3"
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Falha ao salvar o audio final. Tente novamente.")
    audio_url = upload_result.get("secure_url")

    if not is_admin:
        deduct_credits(current_user["id"], MIX_COST)

    new_id = save_audio_history(current_user["id"], project_name, texto, tom, audio_url, upload_result.get("public_id"), True)

    return {
        "audio_url": audio_url,
        "audio_id": new_id,
        "credits_charged": 0 if is_admin else MIX_COST,
        "message": "Audio com musica exportado com sucesso"
    }


# =========================
# EDITOR EM CAMADAS v2: varios clipes, cortes e camadas extras
# Funciona com a voz gerada (audio_id) e/ou com arquivos enviados pelo usuario
# =========================
@app.post("/audio/mix-layers")
def mix_layers_v2(
    layers: str = Form(...),
    audio_id: Optional[int] = Form(None),
    project_name: str = Form("Sem titulo"),
    files: Optional[List[UploadFile]] = File(None),
    current_user: dict = Depends(get_current_user)
):
    is_admin = current_user["role"] == "admin"
    files = files or []

    if not is_admin and current_user["credits"] < MANUAL_EXPORT_COST:
        raise HTTPException(status_code=402, detail=f"Creditos insuficientes. O editor manual custa {MANUAL_EXPORT_COST} creditos.")

    try:
        parsed = json.loads(layers)
        clips = parsed.get("clips") if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        parsed, clips = {}, None
    if not isinstance(clips, list) or not clips:
        raise HTTPException(status_code=400, detail="Descricao das camadas invalida")
    if len(clips) > MAX_CLIPS:
        raise HTTPException(status_code=400, detail=f"Maximo de {MAX_CLIPS} clipes por exportacao")
    if not files:
        raise HTTPException(status_code=400, detail="Adicione pelo menos um arquivo de audio")
    if len(files) > MAX_EXTRA_FILES:
        raise HTTPException(status_code=400, detail=f"Maximo de {MAX_EXTRA_FILES} arquivos de audio")

    uses_voice = any(isinstance(c, dict) and c.get("source") == "voice" for c in clips)
    if uses_voice and audio_id is None:
        raise HTTPException(status_code=400, detail="Para usar a voz gerada, envie o audio_id. Sem ele, use apenas arquivos enviados.")

    texto = "Montagem manual (arquivos enviados)"
    tom = "manual"
    voice_url = None
    if audio_id is not None:
        conn = get_connection()
        cur = conn.cursor()
        cur.execute("SELECT user_id, audio_url, texto, tom, has_music FROM audio_history WHERE id = %s", (audio_id,))
        row = cur.fetchone()
        cur.close()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail="Audio nao encontrado")
        owner_id, voice_url, texto, tom, already_music = row
        if owner_id != current_user["id"] and not is_admin:
            raise HTTPException(status_code=403, detail="Sem permissao")
        if uses_voice and already_music:
            raise HTTPException(status_code=400, detail="Escolha um audio de voz sem musica")
        if uses_voice and not voice_url:
            raise HTTPException(status_code=400, detail="Este audio nao tem arquivo disponivel")

    file_bytes = []
    total_bytes = 0
    for f in files:
        content = f.file.read()
        if not content:
            raise HTTPException(status_code=400, detail="Um dos arquivos de audio esta vazio")
        if len(content) > MAX_MUSIC_BYTES:
            raise HTTPException(status_code=413, detail="Arquivo de audio muito grande. O limite e 15 MB por arquivo.")
        total_bytes += len(content)
        if total_bytes > MAX_TOTAL_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Os arquivos juntos passam de 30 MB.")
        file_bytes.append(content)

    voice_content = None
    if uses_voice:
        try:
            voice_resp = requests.get(voice_url, timeout=30)
        except requests.RequestException:
            raise HTTPException(status_code=502, detail="Nao foi possivel carregar o audio da voz")
        if voice_resp.status_code != 200:
            raise HTTPException(status_code=502, detail="Nao foi possivel carregar o audio da voz")
        voice_content = voice_resp.content

    try:
        sources = {}
        if voice_content is not None:
            sources["voice"] = AudioSegment.from_file(io.BytesIO(voice_content), format="mp3")
        for index, content in enumerate(file_bytes):
            sources[f"file:{index}"] = AudioSegment.from_file(io.BytesIO(content))
    except Exception:
        raise HTTPException(status_code=400, detail="Nao foi possivel ler um dos arquivos de audio. Use mp3, wav ou ogg.")

    try:
        final = compose_clips(sources, clips, normalize=bool(parsed.get("normalize", False)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    buffer = io.BytesIO()
    final.export(buffer, format="mp3", bitrate="192k")

    public_id = f"audio_mix_{current_user['id']}_{uuid.uuid4().hex[:8]}"
    try:
        upload_result = cloudinary.uploader.upload(
            buffer.getvalue(), resource_type="video", public_id=public_id, folder="ek_generator", format="mp3"
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Falha ao salvar o audio final. Tente novamente.")
    audio_url = upload_result.get("secure_url")

    if not is_admin:
        deduct_credits(current_user["id"], MANUAL_EXPORT_COST)

    new_id = save_audio_history(current_user["id"], project_name, texto, tom, audio_url, upload_result.get("public_id"), True)

    peak = final.max_dBFS
    return {
        "audio_url": audio_url,
        "audio_id": new_id,
        "credits_charged": 0 if is_admin else MANUAL_EXPORT_COST,
        "duration_seconds": round(len(final) / 1000, 1),
        "peak_dbfs": (round(peak, 1) + 0.0) if peak > -120 else None,
        "message": "Audio com musica exportado com sucesso"
    }


# =========================
# SINO: novidades e avisos para os clientes
# =========================
def _time_ago(seconds) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "agora"
    if s < 3600:
        return f"há {s // 60} min"
    if s < 86400:
        h = s // 3600
        return f"há {h} hora" if h == 1 else f"há {h} horas"
    d = s // 86400
    if d < 30:
        return f"há {d} dia" if d == 1 else f"há {d} dias"
    if d < 365:
        m = d // 30
        return f"há {m} mês" if m == 1 else f"há {m} meses"
    y = d // 365
    return f"há {y} ano" if y == 1 else f"há {y} anos"


# Um aviso e "nao lido" quando foi publicado depois da referencia do usuario (cadastro ou "marcar todas")
# e ele ainda nao o abriu individualmente.
_UNREAD_SQL = (
    "(a.created_at > %s AND NOT EXISTS "
    "(SELECT 1 FROM announcement_reads r WHERE r.announcement_id = a.id AND r.user_id = %s))"
)


def _count_unread(cur, user_id: int) -> int:
    cur.execute("SELECT COALESCE(notifications_seen_at, created_at) FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not row or row[0] is None:
        return 0
    cur.execute(f"SELECT COUNT(*) FROM announcements a WHERE {_UNREAD_SQL}", (row[0], user_id))
    return cur.fetchone()[0]


@app.get("/announcements")
def list_announcements(limit: int = 20, only_unread: bool = False, current_user: dict = Depends(get_current_user)):
    limit = max(1, min(int(limit), 100))
    user_id = current_user["id"]
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(notifications_seen_at, created_at) FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    baseline = row[0] if row else None
    if baseline is None:
        cur.close()
        conn.close()
        return {"unread": 0, "items": []}

    query = (
        "SELECT a.id, a.title, a.message, a.kind, "
        "EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - a.created_at))::bigint, "
        f"{_UNREAD_SQL} FROM announcements a "
    )
    params = [baseline, user_id]
    if only_unread:
        query += f"WHERE {_UNREAD_SQL} "
        params += [baseline, user_id]
    query += "ORDER BY a.created_at DESC, a.id DESC LIMIT %s"
    params.append(limit)
    cur.execute(query, params)
    rows = cur.fetchall()
    unread = _count_unread(cur, user_id)
    cur.close()
    conn.close()

    now_brt = datetime.utcnow() - timedelta(hours=3)
    items = []
    for r in rows:
        age = max(0, int(r[4]))
        items.append({
            "id": r[0],
            "title": r[1],
            "message": r[2],
            "kind": r[3],
            "created_at": (now_brt - timedelta(seconds=age)).strftime("%d/%m/%Y"),
            "time_ago": _time_ago(age),
            "is_new": bool(r[5]),
        })
    return {"unread": unread, "items": items}


@app.post("/announcements/read")
def mark_announcements_read(current_user: dict = Depends(get_current_user)):
    # Marca TODAS como lidas
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE users SET notifications_seen_at = CURRENT_TIMESTAMP WHERE id = %s", (current_user["id"],))
    conn.commit()
    cur.close()
    conn.close()
    return {"message": "ok", "unread": 0}


@app.post("/announcements/{announcement_id}/read")
def mark_announcement_read(announcement_id: int, current_user: dict = Depends(get_current_user)):
    # Marca UM aviso como lido
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM announcements WHERE id = %s", (announcement_id,))
    if not cur.fetchone():
        cur.close()
        conn.close()
        raise HTTPException(status_code=404, detail="Aviso nao encontrado")
    cur.execute(
        "INSERT INTO announcement_reads (user_id, announcement_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (current_user["id"], announcement_id)
    )
    conn.commit()
    unread = _count_unread(cur, current_user["id"])
    cur.close()
    conn.close()
    return {"message": "ok", "unread": unread}


@app.post("/admin/announcements")
def create_announcement(data: AnnouncementCreate, admin: dict = Depends(require_admin)):
    title = (data.title or "").strip()
    message = (data.message or "").strip()
    kind = (data.kind or "novidade").strip().lower()
    if not title or len(title) > 80:
        raise HTTPException(status_code=400, detail="O titulo precisa ter de 1 a 80 caracteres")
    if not message or len(message) > 500:
        raise HTTPException(status_code=400, detail="A mensagem precisa ter de 1 a 500 caracteres")
    if kind not in ANNOUNCEMENT_KINDS:
        raise HTTPException(status_code=400, detail="Tipo invalido. Use: " + ", ".join(ANNOUNCEMENT_KINDS))

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO announcements (title, message, kind, created_by) VALUES (%s, %s, %s, %s) RETURNING id",
        (title, message, kind, admin["id"])
    )
    new_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return {"id": new_id, "message": "Aviso publicado"}


@app.delete("/admin/announcements/{announcement_id}")
def delete_announcement(announcement_id: int, admin: dict = Depends(require_admin)):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM announcements WHERE id = %s", (announcement_id,))
    deleted = cur.rowcount
    conn.commit()
    cur.close()
    conn.close()
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Aviso nao encontrado")
    return {"message": "Aviso excluido"}
