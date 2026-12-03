"""
Hato Sano — API (FastAPI)
Backend: login por finca (con verificación de correo, recuperación de clave y
bloqueo por intentos) + suscripción (prueba gratis -> solo lectura al vencer) +
panel admin para activar por pago manual (Nequi) + endpoints del ganado.
Se conecta al esquema "hato" del Postgres-xgPP (el mismo de Vende Putumayo).
"""
import os
import ssl
import json
import smtplib
import secrets
import time
import threading
import urllib.request
import urllib.parse
from email.message import EmailMessage
from datetime import date, datetime, timedelta
from typing import Optional, List

from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from passlib.context import CryptContext
import jwt

# ---------------- configuración ----------------
DATABASE_URL = os.environ["DATABASE_URL"]
if DATABASE_URL.startswith("postgres://"):            # Railway/Render dan postgres://; SQLAlchemy quiere postgresql://
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

JWT_SECRET = os.environ.get("JWT_SECRET", "")
if not JWT_SECRET or JWT_SECRET == "cambia-esta-clave":
    # El repo es público: NUNCA arrancar con la clave por defecto. Pon una clave
    # larga y secreta en las variables de entorno de Render (JWT_SECRET).
    raise RuntimeError("Configura una JWT_SECRET propia y secreta en las variables de entorno.")
JWT_ALG = "HS256"
TOKEN_HORAS = 24 * 30                                   # sesión de 30 días

ADMIN_KEY = os.environ.get("ADMIN_KEY", "")             # clave del panel de activación manual
APP_URL = os.environ.get("APP_URL", "https://hatosano-app.vercel.app")
TRIAL_DIAS = int(os.environ.get("TRIAL_DIAS", "30"))    # días de prueba gratis al registrarse

# Envío de correos (verificación / recuperación). Soporta Resend o SMTP (Gmail).
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "").replace(" ", "")   # Gmail muestra la clave con espacios; se quitan
FROM_EMAIL = os.environ.get("FROM_EMAIL", SMTP_USER or "no-reply@hatosano.app")
FROM_NOMBRE = os.environ.get("FROM_NOMBRE", "Hato Sano")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")   # API HTTP: Render BLOQUEA el SMTP saliente

# ----- Notificaciones push (Web Push / VAPID) -----
VAPID_PUBLIC = os.environ.get("VAPID_PUBLIC", "BAzELkSzFFoGUq53WFyseFLSMdvS_7PJXGrtv8hLWEQYlLnbnkaLL113xEWthgxNEaUqamd8yshkhDXRQ9GRdjE")
VAPID_PRIVATE = os.environ.get("VAPID_PRIVATE", "")        # SECRETO: ponlo en Render. Sin esto no se ENVIAN pushes (suscribir sí).
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:integrarservices@gmail.com")
NOTIF_CRON_KEY = os.environ.get("NOTIF_CRON_KEY", "") or ADMIN_KEY   # para el disparador diario (/tareas/notificar)
PUSH_CONFIGURADO = bool(VAPID_PUBLIC and VAPID_PRIVATE)
try:
    from pywebpush import webpush, WebPushException
except Exception:
    webpush = None
    WebPushException = Exception

# ----- IA (Claude API) — se activa poniendo ANTHROPIC_API_KEY en Render -----
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
IA_MODELO_DESC = os.environ.get("IA_MODELO_DESC", "claude-haiku-4-5")      # descripciones (barato)
IA_MODELO_CONSULTA = os.environ.get("IA_MODELO_CONSULTA", "claude-sonnet-5")  # consultas de salud (mejor)
IA_CONFIGURADA = bool(ANTHROPIC_API_KEY)
_ia_cliente = None
def _ia_client():
    global _ia_cliente
    if not IA_CONFIGURADA:
        return None
    if _ia_cliente is None:
        import anthropic
        _ia_cliente = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _ia_cliente
def _img_block(dataurl):
    if isinstance(dataurl, str) and dataurl.startswith("https://"):   # fotos que ya están en Cloudinary
        return {"type": "image", "source": {"type": "url", "url": dataurl}}
    try:
        head, b64 = dataurl.split(",", 1)
        mt = head.split(";")[0].split(":")[1] or "image/jpeg"
        if mt not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            mt = "image/jpeg"
        return {"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}}
    except Exception:
        return None
USAR_SMTP = os.environ.get("USAR_SMTP", "") == "1"    # SMTP no funciona en Render; opt-in para otros hosts
# La verificación de correo solo se EXIGE si hay un proveedor que realmente entregue.
# En Render el SMTP está bloqueado, así que SMTP solo cuenta con USAR_SMTP=1 (otro host).
EMAIL_CONFIGURADO = bool(BREVO_API_KEY or RESEND_API_KEY or (USAR_SMTP and SMTP_USER and SMTP_PASS))

engine = create_engine(DATABASE_URL, pool_pre_ping=True)

# migraciones idempotentes (aditivas: no tocan datos existentes)
_MIGRACIONES = [
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS foto_url2 text",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS fecha_nacimiento date",
    # potreros (Fase 1): registro + a qué potrero pertenece cada animal
    """CREATE TABLE IF NOT EXISTS hato.potreros (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        finca_id uuid NOT NULL REFERENCES hato.fincas(id) ON DELETE CASCADE,
        nombre text NOT NULL,
        area_ha numeric,
        pasto text,
        nota text,
        creado_en timestamptz NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_potrero_finca ON hato.potreros(finca_id)",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS potrero_id uuid REFERENCES hato.potreros(id) ON DELETE SET NULL",
    "ALTER TABLE hato.fincas ADD COLUMN IF NOT EXISTS caracterizacion text",
    "ALTER TABLE hato.fincas ADD COLUMN IF NOT EXISTS logo_url text",
    # suscripción
    "ALTER TABLE hato.fincas ADD COLUMN IF NOT EXISTS estado_suscripcion text NOT NULL DEFAULT 'trial'",
    "ALTER TABLE hato.fincas ADD COLUMN IF NOT EXISTS trial_fin date",
    "ALTER TABLE hato.fincas ADD COLUMN IF NOT EXISTS pago_hasta date",
    # las fincas que ya existían (antes de la suscripción) quedan sin límite práctico
    "UPDATE hato.fincas SET trial_fin = (CURRENT_DATE + 3650) WHERE trial_fin IS NULL",
    # verificación de correo / recuperación / anti fuerza-bruta
    # email_verificado por DEFECTO true -> los usuarios ya existentes quedan verificados;
    # los NUEVOS se crean en false (cuando hay correo configurado) desde /auth/registro.
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS email_verificado boolean NOT NULL DEFAULT true",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS verif_token text",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS verif_expira timestamptz",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS reset_token text",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS reset_expira timestamptz",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS intentos integer NOT NULL DEFAULT 0",
    "ALTER TABLE hato.usuarios ADD COLUMN IF NOT EXISTS bloqueado_hasta timestamptz",
    # vacunación oficial (ICA): registro con trazabilidad + firma del vacunador
    """CREATE TABLE IF NOT EXISTS hato.vacunaciones (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        finca_id uuid NOT NULL REFERENCES hato.fincas(id) ON DELETE CASCADE,
        fecha date NOT NULL,
        tipo text,
        lote text,
        ciclo text,
        todo_hato boolean NOT NULL DEFAULT true,
        num_animales integer,
        animal_ids jsonb,
        vacunador text,
        firma text,
        proxima date,
        notas text,
        creado_en timestamptz NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vac_finca ON hato.vacunaciones(finca_id)",
    "ALTER TABLE hato.vacunaciones ADD COLUMN IF NOT EXISTS certificado_url text",
    # salida del hato: por venta, muerte u otra causa (el animal sale del listado activo pero queda en el historial)
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS motivo_salida text",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS fecha_salida date",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS valor_venta numeric",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS peso_salida numeric",
    "ALTER TABLE hato.animales ADD COLUMN IF NOT EXISTS nota_salida text",
    # suscripciones de notificaciones push (Web Push), una por dispositivo
    """CREATE TABLE IF NOT EXISTS hato.push_subs (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        finca_id uuid NOT NULL REFERENCES hato.fincas(id) ON DELETE CASCADE,
        usuario_id uuid,
        endpoint text NOT NULL UNIQUE,
        p256dh text NOT NULL,
        auth text NOT NULL,
        creado_en timestamptz NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_push_finca ON hato.push_subs(finca_id)",
]
try:
    with engine.begin() as _con:
        for _sql in _MIGRACIONES:
            _con.execute(text(_sql))
except Exception as _e:
    print("migracion:", _e)

# ---------------- fotos livianas ----------------
# Antes las fotos de los animales y las firmas se guardaban como dataURL (texto de ~80 KB) DENTRO de la BD,
# y cada vez que se abría la app viajaban TODAS. Ahora se suben a Cloudinary y en la BD queda solo el enlace.
CLOUDINARY_CLOUD = os.environ.get("CLOUDINARY_CLOUD", "dfrxbfsdy")
CLOUDINARY_PRESET = os.environ.get("CLOUDINARY_PRESET", "tablon_putumayo")

def _subir_cloudinary(dataurl: str):
    """Sube una imagen en dataURL a Cloudinary (preset sin firma) y devuelve el enlace https, o None si falla."""
    try:
        cuerpo = urllib.parse.urlencode({"file": dataurl, "upload_preset": CLOUDINARY_PRESET}).encode()
        req = urllib.request.Request(f"https://api.cloudinary.com/v1_1/{CLOUDINARY_CLOUD}/image/upload", data=cuerpo, method="POST")
        with urllib.request.urlopen(req, timeout=40) as r:
            j = json.loads(r.read().decode())
        u = j.get("secure_url")
        return u if u and u.startswith("https://") else None
    except Exception as e:
        print("cloudinary:", e)
        return None

def _a_enlace(valor):
    """dataURL de imagen -> enlace de Cloudinary. Si la subida falla se deja como venía (no se pierde nada)."""
    if valor and isinstance(valor, str) and valor.startswith("data:image"):
        return _subir_cloudinary(valor) or valor
    return valor

_CAMPOS_FOTO = [("animales", "foto_url"), ("animales", "foto_url2"), ("vacunaciones", "firma")]

def _migrar_fotos():
    """Pasa a enlace las fotos/firmas viejas guardadas como dataURL. Antes de cambiar cada una guarda el
    original en hato.fotos_respaldo (se puede revertir). Corre en segundo plano al arrancar; es idempotente."""
    time.sleep(15)   # dejar que el servidor termine de arrancar
    try:
        with engine.begin() as con:
            con.execute(text("""CREATE TABLE IF NOT EXISTS hato.fotos_respaldo (
                id bigserial PRIMARY KEY, tabla text NOT NULL, fila uuid NOT NULL, campo text NOT NULL,
                dato text NOT NULL, enlace text NOT NULL, creado_en timestamptz NOT NULL DEFAULT now())"""))
        with engine.connect() as lk:
            if not lk.execute(text("SELECT pg_try_advisory_lock(7310424)")).scalar():
                return   # otro proceso ya lo está haciendo
            try:
                total = 0
                for tabla, campo in _CAMPOS_FOTO:
                    while total < 3000:
                        with engine.begin() as con:
                            filas = con.execute(text(f"SELECT id, {campo} AS v FROM hato.{tabla} WHERE {campo} LIKE 'data:image%' LIMIT 20")).mappings().all()
                        if not filas:
                            break
                        avanzo = False
                        for f in filas:
                            url = _subir_cloudinary(f["v"])
                            if not url:
                                continue
                            with engine.begin() as con:
                                con.execute(text("INSERT INTO hato.fotos_respaldo(tabla,fila,campo,dato,enlace) VALUES(:t,:f,:c,:d,:u)"),
                                            {"t": tabla, "f": f["id"], "c": campo, "d": f["v"], "u": url})
                                con.execute(text(f"UPDATE hato.{tabla} SET {campo}=:u WHERE id=:f AND {campo}=:d"),
                                            {"u": url, "f": f["id"], "d": f["v"]})
                            total += 1
                            avanzo = True
                        if not avanzo:
                            break   # Cloudinary no respondió: se reintenta en el próximo arranque
                print("fotos pasadas a enlace:", total)
            finally:
                lk.execute(text("SELECT pg_advisory_unlock(7310424)"))
    except Exception as e:
        print("migrar fotos:", e)

# El paso de las fotos VIEJAS a enlace cambia datos existentes de todas las fincas: solo corre si el dueño
# lo autoriza poniendo MIGRAR_FOTOS=1 en las variables de entorno de Render (deja respaldo en hato.fotos_respaldo).
if os.environ.get("MIGRAR_FOTOS") == "1":
    threading.Thread(target=_migrar_fotos, daemon=True).start()

pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer()   # el token se manda como  Authorization: Bearer <token>

app = FastAPI(title="Hato Sano API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # Bearer en header (no cookies): CORS abierto no filtra sesiones
    allow_methods=["*"], allow_headers=["*"],
)

# ---------------- correos ----------------
def _enviar_email(destino: str, asunto: str, html: str) -> bool:
    """Envía un correo por Resend (si hay API key) o por SMTP (Gmail). Devuelve
    True si se envió. Si no hay nada configurado, devuelve False (no rompe nada)."""
    remitente = f"{FROM_NOMBRE} <{FROM_EMAIL}>"
    if BREVO_API_KEY:
        try:
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps({"sender": {"email": FROM_EMAIL, "name": FROM_NOMBRE}, "to": [{"email": destino}], "subject": asunto, "htmlContent": html}).encode(),
                headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json", "accept": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=15).read()
            return True
        except Exception as e:
            print("brevo error:", e)
    if RESEND_API_KEY:
        try:
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=json.dumps({"from": remitente, "to": [destino], "subject": asunto, "html": html}).encode(),
                headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=15).read()
            return True
        except Exception as e:
            print("resend error:", e)
    if SMTP_USER and SMTP_PASS:
        try:
            msg = EmailMessage()
            msg["Subject"] = asunto
            msg["From"] = remitente
            msg["To"] = destino
            msg.set_content("Este correo se ve mejor en un lector con HTML.")
            msg.add_alternative(html, subtype="html")
            ctx = ssl.create_default_context()
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
                s.starttls(context=ctx)
                s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
            return True
        except Exception as e:
            print("smtp error:", e)
    return False


def _correo_html(titulo: str, saludo: str, cuerpo: str, boton_txt: str, boton_url: str) -> str:
    return f"""<div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;margin:0 auto;color:#1b241e">
<div style="background:#1E5B45;color:#fff;padding:18px 22px;border-radius:12px 12px 0 0">
<h2 style="margin:0;font-size:20px">🐄 Hato Sano</h2></div>
<div style="border:1px solid #DBE0D3;border-top:0;border-radius:0 0 12px 12px;padding:22px">
<h3 style="margin:0 0 8px">{titulo}</h3>
<p style="font-size:14px;line-height:1.5">{saludo}</p>
<p style="font-size:14px;line-height:1.5">{cuerpo}</p>
<p style="text-align:center;margin:22px 0">
<a href="{boton_url}" style="background:#1E5B45;color:#fff;text-decoration:none;padding:12px 22px;border-radius:8px;font-size:15px;display:inline-block">{boton_txt}</a></p>
<p style="font-size:12px;color:#8a8a8a">Si el botón no funciona, copia y pega este enlace:<br>{boton_url}</p>
<p style="font-size:12px;color:#8a8a8a">Si no fuiste tú, ignora este correo.</p>
</div></div>"""


# ---------------- auth helpers ----------------
def crear_token(usuario_id, finca_id) -> str:
    exp = datetime.utcnow() + timedelta(hours=TOKEN_HORAS)
    return jwt.encode({"sub": str(usuario_id), "finca": str(finca_id), "exp": exp}, JWT_SECRET, algorithm=JWT_ALG)

def usuario_actual(cred: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    try:
        data = jwt.decode(cred.credentials, JWT_SECRET, algorithms=[JWT_ALG])
    except Exception:
        raise HTTPException(401, "Sesión inválida o expirada")
    return {"usuario_id": data["sub"], "finca_id": data["finca"]}

def _estado_finca(con, finca_id) -> dict:
    row = con.execute(text("SELECT estado_suscripcion,trial_fin,pago_hasta FROM hato.fincas WHERE id=:f"),
                      {"f": finca_id}).mappings().first()
    hoy = date.today()
    if not row:
        return {"estado": "vencida", "dias": 0, "trial_fin": None, "pago_hasta": None}
    pago, trial = row["pago_hasta"], row["trial_fin"]
    if pago and pago >= hoy:
        return {"estado": "activa", "dias": (pago - hoy).days, "trial_fin": trial, "pago_hasta": pago}
    if trial and trial >= hoy:
        return {"estado": "trial", "dias": (trial - hoy).days, "trial_fin": trial, "pago_hasta": pago}
    return {"estado": "vencida", "dias": 0, "trial_fin": trial, "pago_hasta": pago}

def usuario_escritura(u=Depends(usuario_actual)) -> dict:
    """Como usuario_actual, pero bloquea si la prueba/suscripción venció.
    Se usa SOLO en endpoints que AGREGAN datos: leer siempre está permitido."""
    with engine.begin() as con:
        est = _estado_finca(con, u["finca_id"])
    if est["estado"] == "vencida":
        raise HTTPException(402, "Tu prueba/suscripción venció. Renueva para seguir agregando. Tus datos siguen guardados.")
    return u

def _animal_de_finca(con, animal_id, finca_id):
    row = con.execute(text("SELECT id FROM hato.animales WHERE id=:a AND finca_id=:f"),
                      {"a": animal_id, "f": finca_id}).first()
    if not row:
        raise HTTPException(404, "Animal no encontrado en tu finca")

def _admin(x_admin_key: str = Header(None)):
    if not ADMIN_KEY or x_admin_key != ADMIN_KEY:
        raise HTTPException(401, "No autorizado")

# ---------------- modelos ----------------
class Registro(BaseModel):
    finca: str
    nombre: str
    email: str
    password: str = Field(min_length=6)

class Login(BaseModel):
    email: str
    password: str

class EmailIn(BaseModel):
    email: str

class TokenIn(BaseModel):
    token: str

class ResetIn(BaseModel):
    token: str
    password: str = Field(min_length=6)

class ActivarIn(BaseModel):
    finca_id: Optional[str] = None
    email: Optional[str] = None
    meses: int = 1

class AdminVacIn(BaseModel):
    finca_id: str
    fecha: date
    tipo: Optional[str] = None
    lote: Optional[str] = None
    ciclo: Optional[str] = None
    todo_hato: bool = True
    num_animales: Optional[int] = None
    vacunador: Optional[str] = None
    proxima: Optional[date] = None
    notas: Optional[str] = None
    certificado_url: Optional[str] = None

class AnimalIn(BaseModel):
    arete: Optional[str] = None
    nombre: Optional[str] = None
    tipo: Optional[str] = None
    sexo: Optional[str] = None
    categoria: Optional[str] = None
    foto_url: Optional[str] = None
    foto_url2: Optional[str] = None
    descripcion: Optional[str] = None
    peso_kg: Optional[float] = None
    fecha_nacimiento: Optional[date] = None
    potrero_id: Optional[str] = None

class PotreroIn(BaseModel):
    nombre: str
    area_ha: Optional[float] = None
    pasto: Optional[str] = None
    nota: Optional[str] = None

class MoverIn(BaseModel):
    potrero_id: Optional[str] = None

class MoverLoteIn(BaseModel):
    ids: List[str] = []
    potrero_id: Optional[str] = None

class SalidaIn(BaseModel):
    motivo: str                              # venta | muerte | perdida | consumo | descarte | otra
    fecha: date
    valor_venta: Optional[float] = None      # solo cuando es venta
    peso_salida: Optional[float] = None
    nota: Optional[str] = None

class PushSubIn(BaseModel):
    endpoint: str
    p256dh: str
    auth: str

class PesajeIn(BaseModel):
    fecha: date
    peso_kg: float
    nota: Optional[str] = None

class TratamientoIn(BaseModel):
    animal_id: Optional[str] = None      # None = a todo el lote
    fecha: date
    plaga: Optional[str] = None
    familia: Optional[str] = None
    producto: Optional[str] = None
    activo: Optional[str] = None
    dosis: Optional[str] = None
    retiro_dias: int = 0

class FincaIn(BaseModel):
    nombre: Optional[str] = None
    municipio: Optional[str] = None
    area_ha: Optional[float] = None
    caracterizacion: Optional[str] = None   # JSON en texto
    logo_url: Optional[str] = None          # logo de la finca (para el membrete de informes)

class VacunacionIn(BaseModel):
    fecha: date
    tipo: Optional[str] = None            # aftosa | brucelosis | rabia | otra
    lote: Optional[str] = None            # lote/serial de la vacuna (trazabilidad)
    ciclo: Optional[str] = None           # ciclo ICA (ej. "Primer ciclo 2026")
    todo_hato: bool = True
    num_animales: Optional[int] = None
    animal_ids: Optional[list] = None
    vacunador: Optional[str] = None
    firma: Optional[str] = None           # firma digital (dataURL)
    proxima: Optional[date] = None
    notas: Optional[str] = None
    certificado_url: Optional[str] = None # PDF/foto del certificado ICA (Cloudinary)

class DescribirIn(BaseModel):
    foto: Optional[str] = None       # dataURL
    foto2: Optional[str] = None
    tipo: Optional[str] = None
    sexo: Optional[str] = None
    categoria: Optional[str] = None
    peso_kg: Optional[float] = None

class ConsultaIn(BaseModel):
    pregunta: str
    foto: Optional[str] = None        # dataURL (opcional)
    contexto: Optional[str] = None    # datos del animal (opcional)

# ---------------- salud ----------------
@app.get("/")
def salud():
    return {"ok": True, "app": "Hato Sano API", "email": EMAIL_CONFIGURADO, "ia": IA_CONFIGURADA}

# ---------------- hoja de vida pública (sin login) ----------------
@app.get("/publico/animal/{animal_id}")
def publico_animal(animal_id: str):
    with engine.begin() as con:
        # Sin "AND activo": la hoja pública sigue viva aunque el animal ya haya salido del hato
        # (ej. vendido) — así el comprador conserva la trazabilidad por el link.
        a = con.execute(text("SELECT id,finca_id,arete,nombre,tipo,sexo,categoria,foto_url,foto_url2,descripcion,peso_kg,fecha_nacimiento,motivo_salida,fecha_salida FROM hato.animales WHERE id=:a"),
                        {"a": animal_id}).mappings().first()
        if not a:
            raise HTTPException(404, "Hoja de vida no encontrada")
        fnr = con.execute(text("SELECT nombre,logo_url FROM hato.fincas WHERE id=:f"), {"f": a["finca_id"]}).mappings().first()
        fn = fnr["nombre"] if fnr else None
        finca_logo = fnr["logo_url"] if fnr else None
        pes = con.execute(text("SELECT fecha,peso_kg FROM hato.pesajes WHERE animal_id=:a ORDER BY fecha"),
                          {"a": animal_id}).mappings().all()
        trs = con.execute(text("SELECT fecha,plaga,familia,producto,animal_id,retiro_dias,apta_venta FROM hato.tratamientos WHERE (animal_id=:a OR (animal_id IS NULL AND finca_id=:f)) ORDER BY fecha DESC"),
                          {"a": animal_id, "f": a["finca_id"]}).mappings().all()
    d = dict(a); d.pop("finca_id", None)
    return {"animal": d, "finca": fn, "finca_logo": finca_logo, "pesajes": [dict(x) for x in pes], "tratamientos": [dict(x) for x in trs]}

# ---------------- notificaciones push (Web Push) ----------------
def _pendientes_finca(con, finca_id):
    """Avisos pendientes de una finca (hoy): lista de {titulo, cuerpo}, el más importante primero."""
    avisos = []
    hoy = date.today()
    vac = con.execute(text("SELECT fecha, proxima FROM hato.vacunaciones WHERE finca_id=:f AND tipo='aftosa' ORDER BY fecha DESC LIMIT 1"),
                      {"f": finca_id}).mappings().first()
    if vac:
        prox = vac["proxima"] or (vac["fecha"] + timedelta(days=180))
        dias = (prox - hoy).days
        if dias < 0:
            avisos.append({"titulo": "💉 Aftosa VENCIDA (ICA)", "cuerpo": "Debía aplicarse el %s. Vacuna y regístrala cuanto antes." % prox.strftime("%d/%m/%Y")})
        elif dias <= 15:
            det = "Es hoy." if dias == 0 else ("Faltan %d días (el %s)." % (dias, prox.strftime("%d/%m/%Y")))
            avisos.append({"titulo": "💉 Vacunación de aftosa (ICA)", "cuerpo": det + " Prepara el ciclo del ICA."})
    nret = con.execute(text("SELECT count(*) FROM hato.tratamientos WHERE finca_id=:f AND apta_venta IS NOT NULL AND apta_venta > :h AND retiro_dias > 0"),
                       {"f": finca_id, "h": hoy}).scalar()
    if nret:
        avisos.append({"titulo": "⛔ Animales en retiro", "cuerpo": "Tienes %d tratamiento(s) en periodo de retiro: no vender todavía." % nret})
    return avisos

def _enviar_push(sub, titulo, cuerpo, url=None):
    if not (webpush and PUSH_CONFIGURADO):
        return False
    payload = json.dumps({"title": titulo, "body": cuerpo, "url": url or APP_URL})
    try:
        webpush(subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                data=payload, vapid_private_key=VAPID_PRIVATE, vapid_claims={"sub": VAPID_SUBJECT})
        return True
    except WebPushException as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        if code in (404, 410):
            with engine.begin() as con:
                con.execute(text("DELETE FROM hato.push_subs WHERE endpoint=:e"), {"e": sub["endpoint"]})
        return False
    except Exception:
        return False

@app.get("/push/config")
def push_config():
    return {"public_key": VAPID_PUBLIC, "habilitado": PUSH_CONFIGURADO}

@app.post("/push/suscribir")
def push_suscribir(s: PushSubIn, u=Depends(usuario_actual)):
    with engine.begin() as con:
        con.execute(text("""INSERT INTO hato.push_subs(finca_id,usuario_id,endpoint,p256dh,auth)
              VALUES(:f,:u,:e,:p,:a)
              ON CONFLICT (endpoint) DO UPDATE SET finca_id=:f,usuario_id=:u,p256dh=:p,auth=:a"""),
              {"f": u["finca_id"], "u": u["usuario_id"], "e": s.endpoint, "p": s.p256dh, "a": s.auth})
    return {"ok": True}

@app.post("/push/baja")
def push_baja(s: PushSubIn, u=Depends(usuario_actual)):
    with engine.begin() as con:
        con.execute(text("DELETE FROM hato.push_subs WHERE endpoint=:e AND finca_id=:f"),
                    {"e": s.endpoint, "f": u["finca_id"]})
    return {"ok": True}

@app.post("/push/probar")
def push_probar(u=Depends(usuario_actual)):
    if not PUSH_CONFIGURADO:
        raise HTTPException(503, "Push aún no configurado en el servidor (falta VAPID_PRIVATE en Render).")
    with engine.begin() as con:
        subs = con.execute(text("SELECT endpoint,p256dh,auth FROM hato.push_subs WHERE finca_id=:f"),
                           {"f": u["finca_id"]}).mappings().all()
    n = sum(1 for s in subs if _enviar_push(dict(s), "🔔 Hato Sano", "¡Listo! Las notificaciones de tu finca están activas.", APP_URL))
    return {"ok": True, "enviadas": n, "dispositivos": len(subs)}

@app.post("/tareas/notificar")
def tareas_notificar(x_cron_key: str = Header(None)):
    """Lo dispara un cron externo (1 vez al día). Revisa pendientes y envía push a cada finca suscrita."""
    if not NOTIF_CRON_KEY or x_cron_key != NOTIF_CRON_KEY:
        raise HTTPException(401, "No autorizado")
    if not PUSH_CONFIGURADO:
        raise HTTPException(503, "Falta VAPID_PRIVATE en Render.")
    enviadas = 0; fincas = 0
    with engine.begin() as con:
        ids = [r[0] for r in con.execute(text("SELECT DISTINCT finca_id FROM hato.push_subs")).all()]
    for fid in ids:
        with engine.begin() as con:
            avisos = _pendientes_finca(con, fid)
            subs = con.execute(text("SELECT endpoint,p256dh,auth FROM hato.push_subs WHERE finca_id=:f"),
                               {"f": fid}).mappings().all() if avisos else []
        if not avisos:
            continue
        fincas += 1
        a = avisos[0]
        for s in subs:
            if _enviar_push(dict(s), a["titulo"], a["cuerpo"], APP_URL):
                enviadas += 1
    return {"ok": True, "fincas_notificadas": fincas, "pushes_enviados": enviadas}

# ---------------- finca (caracterización) ----------------
@app.get("/finca")
def get_finca(u=Depends(usuario_actual)):
    with engine.begin() as con:
        row = con.execute(text("SELECT id,nombre,municipio,vereda,area_ha,plan,caracterizacion,logo_url FROM hato.fincas WHERE id=:f"),
                          {"f": u["finca_id"]}).mappings().first()
        est = _estado_finca(con, u["finca_id"])
    d = dict(row) if row else {}
    d["suscripcion"] = est
    return d

@app.put("/finca")
def put_finca(d: FincaIn, u=Depends(usuario_escritura)):
    with engine.begin() as con:
        con.execute(text("""UPDATE hato.fincas SET
              nombre=COALESCE(NULLIF(:n,''),nombre), municipio=COALESCE(:m,municipio),
              area_ha=COALESCE(:a,area_ha), caracterizacion=COALESCE(:c,caracterizacion),
              logo_url=:logo
              WHERE id=:f"""),
              {"n": d.nombre, "m": d.municipio, "a": d.area_ha, "c": d.caracterizacion, "logo": d.logo_url, "f": u["finca_id"]})
    return {"ok": True}

# ---------------- autenticación ----------------
@app.post("/auth/registro")
def registro(d: Registro):
    email = d.email.strip().lower()
    with engine.begin() as con:
        if con.execute(text("SELECT 1 FROM hato.usuarios WHERE lower(email)=:e"), {"e": email}).first():
            raise HTTPException(400, "Ese correo ya está registrado")
        finca_id = con.execute(text("INSERT INTO hato.fincas(nombre,estado_suscripcion,trial_fin) VALUES(:n,'trial',:t) RETURNING id"),
                               {"n": d.finca, "t": date.today() + timedelta(days=TRIAL_DIAS)}).scalar()
        verificado = not EMAIL_CONFIGURADO   # sin correo configurado -> se crea verificado (no bloquea el uso)
        verif = None if verificado else secrets.token_urlsafe(32)
        vexp = None if verificado else datetime.utcnow() + timedelta(days=2)
        uid = con.execute(text("""INSERT INTO hato.usuarios(finca_id,nombre,email,password_hash,rol,email_verificado,verif_token,verif_expira)
                                  VALUES(:f,:n,:e,:p,'dueno',:ver,:vt,:vex) RETURNING id"""),
                          {"f": finca_id, "n": d.nombre, "e": email, "p": pwd.hash(d.password),
                           "ver": verificado, "vt": verif, "vex": vexp}).scalar()
    if not verificado:
        link = f"{APP_URL}/#verif={verif}"
        html = _correo_html("Confirma tu cuenta",
                            f"Hola {d.nombre},",
                            "Gracias por registrar tu finca en Hato Sano. Confirma tu correo para activar tu cuenta y empezar tu prueba gratis de 30 días.",
                            "Confirmar mi cuenta", link)
        _enviar_email(email, "Confirma tu cuenta — Hato Sano", html)
        return {"pendiente_verificacion": True, "email": email}
    return {"token": crear_token(uid, finca_id), "finca": d.finca, "nombre": d.nombre}

@app.post("/auth/login")
def login(d: Login):
    email = d.email.strip().lower()
    with engine.begin() as con:
        row = con.execute(text("SELECT id,finca_id,nombre,password_hash,email_verificado,intentos,bloqueado_hasta FROM hato.usuarios WHERE lower(email)=:e AND activo"),
                          {"e": email}).mappings().first()
    now = datetime.utcnow()
    if row and row["bloqueado_hasta"] and row["bloqueado_hasta"] > now:
        raise HTTPException(429, "Demasiados intentos fallidos. Espera unos minutos e intenta de nuevo.")
    ok = bool(row) and pwd.verify(d.password, row["password_hash"])
    if not ok:
        if row:
            intentos = (row["intentos"] or 0) + 1
            bloq = now + timedelta(minutes=15) if intentos >= 5 else None
            with engine.begin() as con:
                con.execute(text("UPDATE hato.usuarios SET intentos=:i,bloqueado_hasta=:b WHERE id=:id"),
                            {"i": intentos, "b": bloq, "id": row["id"]})
        raise HTTPException(401, "Correo o contraseña incorrectos")
    with engine.begin() as con:
        con.execute(text("UPDATE hato.usuarios SET intentos=0,bloqueado_hasta=NULL WHERE id=:id"), {"id": row["id"]})
    if EMAIL_CONFIGURADO and not row["email_verificado"]:
        raise HTTPException(403, "Verifica tu correo para entrar. Revisa tu bandeja de entrada (y la carpeta de spam).")
    return {"token": crear_token(row["id"], row["finca_id"]), "nombre": row["nombre"]}

@app.post("/auth/verificar")
def verificar(d: TokenIn):
    with engine.begin() as con:
        row = con.execute(text("SELECT id,finca_id,nombre,verif_expira FROM hato.usuarios WHERE verif_token=:t"),
                          {"t": d.token}).mappings().first()
        if not row or (row["verif_expira"] and row["verif_expira"] < datetime.utcnow()):
            raise HTTPException(400, "El enlace de verificación no es válido o expiró. Pide uno nuevo.")
        con.execute(text("UPDATE hato.usuarios SET email_verificado=true,verif_token=NULL,verif_expira=NULL WHERE id=:id"),
                    {"id": row["id"]})
    return {"token": crear_token(row["id"], row["finca_id"]), "nombre": row["nombre"]}

@app.post("/auth/reenviar-verificacion")
def reenviar_verificacion(d: EmailIn):
    email = d.email.strip().lower()
    if EMAIL_CONFIGURADO:
        with engine.begin() as con:
            row = con.execute(text("SELECT id,nombre,email_verificado FROM hato.usuarios WHERE lower(email)=:e AND activo"),
                              {"e": email}).mappings().first()
            if row and not row["email_verificado"]:
                v = secrets.token_urlsafe(32)
                con.execute(text("UPDATE hato.usuarios SET verif_token=:t,verif_expira=:x WHERE id=:id"),
                            {"t": v, "x": datetime.utcnow() + timedelta(days=2), "id": row["id"]})
                html = _correo_html("Confirma tu cuenta", f"Hola {row['nombre']},",
                                    "Aquí tienes de nuevo tu enlace para confirmar tu correo en Hato Sano.",
                                    "Confirmar mi cuenta", f"{APP_URL}/#verif={v}")
                _enviar_email(email, "Confirma tu cuenta — Hato Sano", html)
    return {"ok": True}   # respuesta genérica: no revela si el correo existe

@app.post("/auth/recuperar")
def recuperar(d: EmailIn):
    email = d.email.strip().lower()
    if EMAIL_CONFIGURADO:
        with engine.begin() as con:
            row = con.execute(text("SELECT id,nombre FROM hato.usuarios WHERE lower(email)=:e AND activo"),
                              {"e": email}).mappings().first()
            if row:
                r = secrets.token_urlsafe(32)
                con.execute(text("UPDATE hato.usuarios SET reset_token=:t,reset_expira=:x WHERE id=:id"),
                            {"t": r, "x": datetime.utcnow() + timedelta(hours=2), "id": row["id"]})
                html = _correo_html("Recupera tu contraseña", f"Hola {row['nombre']},",
                                    "Pediste restablecer tu contraseña. El enlace vence en 2 horas.",
                                    "Cambiar mi contraseña", f"{APP_URL}/#reset={r}")
                _enviar_email(email, "Recupera tu contraseña — Hato Sano", html)
    return {"ok": True}

@app.post("/auth/reset")
def reset(d: ResetIn):
    with engine.begin() as con:
        row = con.execute(text("SELECT id FROM hato.usuarios WHERE reset_token=:t AND reset_expira>:n"),
                          {"t": d.token, "n": datetime.utcnow()}).first()
        if not row:
            raise HTTPException(400, "El enlace no es válido o expiró. Pide uno nuevo.")
        con.execute(text("UPDATE hato.usuarios SET password_hash=:p,reset_token=NULL,reset_expira=NULL,intentos=0,bloqueado_hasta=NULL WHERE id=:id"),
                    {"p": pwd.hash(d.password), "id": row[0]})
    return {"ok": True}

# ---------------- animales ----------------
@app.get("/animales")
def listar_animales(u=Depends(usuario_actual)):
    with engine.begin() as con:
        rows = con.execute(text("""SELECT * FROM hato.animales
                                   WHERE finca_id=:f AND activo ORDER BY creado_en DESC"""),
                           {"f": u["finca_id"]}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/animales")
def crear_animal(a: AnimalIn, u=Depends(usuario_escritura)):
    with engine.begin() as con:
        aid = con.execute(text("""INSERT INTO hato.animales
              (finca_id,arete,nombre,tipo,sexo,categoria,foto_url,foto_url2,descripcion,peso_kg,fecha_nacimiento,potrero_id)
              VALUES(:f,:arete,:nombre,:tipo,:sexo,:cat,:foto,:foto2,:desc,:peso,:nac,:pot) RETURNING id"""),
              {"f": u["finca_id"], "arete": a.arete, "nombre": a.nombre, "tipo": a.tipo, "sexo": a.sexo,
               "cat": a.categoria, "foto": _a_enlace(a.foto_url), "foto2": _a_enlace(a.foto_url2), "desc": a.descripcion, "peso": a.peso_kg, "nac": a.fecha_nacimiento, "pot": a.potrero_id}).scalar()
    return {"id": str(aid)}

@app.put("/animales/{animal_id}")
def editar_animal(animal_id: str, a: AnimalIn, u=Depends(usuario_actual)):
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        con.execute(text("""UPDATE hato.animales SET
              arete=:arete,nombre=:nombre,tipo=:tipo,sexo=:sexo,categoria=:cat,
              foto_url=:foto,foto_url2=:foto2,descripcion=:desc,peso_kg=COALESCE(:peso,peso_kg),fecha_nacimiento=:nac,potrero_id=:pot,actualizado_en=now()
              WHERE id=:id AND finca_id=:f"""),
              {"id": animal_id, "f": u["finca_id"], "arete": a.arete, "nombre": a.nombre, "tipo": a.tipo,
               "sexo": a.sexo, "cat": a.categoria, "foto": _a_enlace(a.foto_url), "foto2": _a_enlace(a.foto_url2), "desc": a.descripcion, "peso": a.peso_kg, "nac": a.fecha_nacimiento, "pot": a.potrero_id})
    return {"ok": True}

@app.delete("/animales/{animal_id}")
def baja_animal(animal_id: str, u=Depends(usuario_actual)):
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        con.execute(text("UPDATE hato.animales SET activo=false,actualizado_en=now() WHERE id=:id"),
                    {"id": animal_id})
    return {"ok": True}

@app.post("/animales/{animal_id}/salida")
def salida_animal(animal_id: str, s: SalidaIn, u=Depends(usuario_actual)):
    """Saca un animal del hato por venta/muerte/otra causa. Queda en el historial (/salidas), no se borra."""
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        con.execute(text("""UPDATE hato.animales SET activo=false,
              motivo_salida=:m, fecha_salida=:fe, valor_venta=:val, peso_salida=:pe, nota_salida=:nt,
              actualizado_en=now() WHERE id=:id AND finca_id=:f"""),
              {"id": animal_id, "f": u["finca_id"], "m": s.motivo, "fe": s.fecha,
               "val": s.valor_venta, "pe": s.peso_salida, "nt": s.nota})
    return {"ok": True}

@app.post("/animales/{animal_id}/reactivar")
def reactivar_animal(animal_id: str, u=Depends(usuario_actual)):
    """Devuelve al hato activo un animal que había salido (por si fue un error)."""
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        con.execute(text("""UPDATE hato.animales SET activo=true,
              motivo_salida=NULL, fecha_salida=NULL, valor_venta=NULL, peso_salida=NULL, nota_salida=NULL,
              actualizado_en=now() WHERE id=:id AND finca_id=:f"""),
              {"id": animal_id, "f": u["finca_id"]})
    return {"ok": True}

@app.get("/salidas")
def listar_salidas(u=Depends(usuario_actual)):
    """Historial de animales que salieron del hato + totales (vendidos e ingresos)."""
    with engine.begin() as con:
        rows = con.execute(text("""SELECT id,arete,nombre,tipo,categoria,foto_url,
              motivo_salida,fecha_salida,valor_venta,peso_salida,nota_salida
              FROM hato.animales WHERE finca_id=:f AND NOT activo AND motivo_salida IS NOT NULL
              ORDER BY fecha_salida DESC NULLS LAST, actualizado_en DESC"""),
              {"f": u["finca_id"]}).mappings().all()
    items = [dict(r) for r in rows]
    vendidos = [x for x in items if x["motivo_salida"] == "venta"]
    ingresos = sum(float(x["valor_venta"] or 0) for x in vendidos)
    return {"items": items, "total": len(items), "vendidos": len(vendidos), "ingresos": ingresos}

# ---------------- potreros ----------------
@app.get("/potreros")
def listar_potreros(u=Depends(usuario_actual)):
    with engine.begin() as con:
        rows = con.execute(text("""SELECT p.*, (SELECT count(*) FROM hato.animales a WHERE a.potrero_id=p.id AND a.activo) AS animales
              FROM hato.potreros p WHERE p.finca_id=:f ORDER BY p.nombre"""),
              {"f": u["finca_id"]}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/potreros")
def crear_potrero(p: PotreroIn, u=Depends(usuario_escritura)):
    with engine.begin() as con:
        pid = con.execute(text("INSERT INTO hato.potreros(finca_id,nombre,area_ha,pasto,nota) VALUES(:f,:n,:a,:pa,:nt) RETURNING id"),
              {"f": u["finca_id"], "n": p.nombre, "a": p.area_ha, "pa": p.pasto, "nt": p.nota}).scalar()
    return {"id": str(pid)}

@app.put("/potreros/{potrero_id}")
def editar_potrero(potrero_id: str, p: PotreroIn, u=Depends(usuario_actual)):
    with engine.begin() as con:
        if not con.execute(text("SELECT id FROM hato.potreros WHERE id=:p AND finca_id=:f"), {"p": potrero_id, "f": u["finca_id"]}).first():
            raise HTTPException(404, "Potrero no encontrado")
        con.execute(text("UPDATE hato.potreros SET nombre=:n,area_ha=:a,pasto=:pa,nota=:nt WHERE id=:p"),
              {"p": potrero_id, "n": p.nombre, "a": p.area_ha, "pa": p.pasto, "nt": p.nota})
    return {"ok": True}

@app.delete("/potreros/{potrero_id}")
def borrar_potrero(potrero_id: str, u=Depends(usuario_actual)):
    with engine.begin() as con:
        if not con.execute(text("SELECT id FROM hato.potreros WHERE id=:p AND finca_id=:f"), {"p": potrero_id, "f": u["finca_id"]}).first():
            raise HTTPException(404, "Potrero no encontrado")
        con.execute(text("DELETE FROM hato.potreros WHERE id=:p"), {"p": potrero_id})   # animales.potrero_id -> NULL (FK)
    return {"ok": True}

@app.post("/animales/{animal_id}/mover")
def mover_animal(animal_id: str, m: MoverIn, u=Depends(usuario_actual)):
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        if m.potrero_id and not con.execute(text("SELECT id FROM hato.potreros WHERE id=:p AND finca_id=:f"), {"p": m.potrero_id, "f": u["finca_id"]}).first():
            raise HTTPException(404, "Potrero no encontrado")
        con.execute(text("UPDATE hato.animales SET potrero_id=:p,actualizado_en=now() WHERE id=:a AND finca_id=:f"),
              {"p": m.potrero_id, "a": animal_id, "f": u["finca_id"]})
    return {"ok": True}

@app.post("/animales/mover-lote")
def mover_lote(m: MoverLoteIn, u=Depends(usuario_actual)):
    """Mueve varios animales (o todos) a un potrero de una sola vez. Solo toca animales activos de la finca."""
    ids = [str(i) for i in (m.ids or []) if i][:5000]
    if not ids:
        raise HTTPException(400, "No elegiste animales")
    with engine.begin() as con:
        if m.potrero_id and not con.execute(text("SELECT id FROM hato.potreros WHERE id=:p AND finca_id=:f"), {"p": m.potrero_id, "f": u["finca_id"]}).first():
            raise HTTPException(404, "Potrero no encontrado")
        n = con.execute(text("""UPDATE hato.animales SET potrero_id=:p,actualizado_en=now()
              WHERE finca_id=:f AND activo AND id::text = ANY(:ids)"""),
              {"p": m.potrero_id, "f": u["finca_id"], "ids": ids}).rowcount
    return {"ok": True, "movidos": n}

# ---------------- pesajes / GDP ----------------
@app.get("/animales/{animal_id}/pesajes")
def listar_pesajes(animal_id: str, u=Depends(usuario_actual)):
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        rows = con.execute(text("SELECT * FROM hato.pesajes WHERE animal_id=:a ORDER BY fecha"),
                           {"a": animal_id}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/animales/{animal_id}/pesajes")
def agregar_pesaje(animal_id: str, p: PesajeIn, u=Depends(usuario_escritura)):
    with engine.begin() as con:
        _animal_de_finca(con, animal_id, u["finca_id"])
        con.execute(text("INSERT INTO hato.pesajes(animal_id,fecha,peso_kg,nota) VALUES(:a,:fe,:kg,:n)"),
                    {"a": animal_id, "fe": p.fecha, "kg": p.peso_kg, "n": p.nota})
        # el peso actual del animal = el pesaje más reciente
        ultimo = con.execute(text("SELECT peso_kg FROM hato.pesajes WHERE animal_id=:a ORDER BY fecha DESC LIMIT 1"),
                             {"a": animal_id}).scalar()
        con.execute(text("UPDATE hato.animales SET peso_kg=:kg,actualizado_en=now() WHERE id=:a"),
                    {"kg": ultimo, "a": animal_id})
    return {"ok": True}

# ---------------- tratamientos ----------------
@app.get("/tratamientos")
def listar_tratamientos(u=Depends(usuario_actual)):
    with engine.begin() as con:
        rows = con.execute(text("SELECT * FROM hato.tratamientos WHERE finca_id=:f ORDER BY fecha DESC"),
                           {"f": u["finca_id"]}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/tratamientos")
def crear_tratamiento(t: TratamientoIn, u=Depends(usuario_escritura)):
    apta_venta = t.fecha + timedelta(days=t.retiro_dias) if t.retiro_dias > 0 else None
    proxima = t.fecha + timedelta(days=365) if (t.plaga == "rabia") else None
    with engine.begin() as con:
        if t.animal_id:
            _animal_de_finca(con, t.animal_id, u["finca_id"])
        tid = con.execute(text("""INSERT INTO hato.tratamientos
              (finca_id,animal_id,fecha,plaga,familia,producto,activo,dosis,retiro_dias,apta_venta,proxima_dosis)
              VALUES(:f,:a,:fe,:plaga,:fam,:prod,:act,:dosis,:ret,:apta,:prox) RETURNING id"""),
              {"f": u["finca_id"], "a": t.animal_id, "fe": t.fecha, "plaga": t.plaga, "fam": t.familia,
               "prod": t.producto, "act": t.activo, "dosis": t.dosis, "ret": t.retiro_dias,
               "apta": apta_venta, "prox": proxima}).scalar()
    return {"id": str(tid), "apta_venta": apta_venta, "proxima_dosis": proxima}

@app.put("/tratamientos/{trat_id}")
def editar_tratamiento(trat_id: str, t: TratamientoIn, u=Depends(usuario_actual)):
    apta_venta = t.fecha + timedelta(days=t.retiro_dias) if t.retiro_dias > 0 else None
    proxima = t.fecha + timedelta(days=365) if (t.plaga == "rabia") else None
    with engine.begin() as con:
        row = con.execute(text("SELECT id FROM hato.tratamientos WHERE id=:id AND finca_id=:f"),
                          {"id": trat_id, "f": u["finca_id"]}).first()
        if not row:
            raise HTTPException(404, "Tratamiento no encontrado")
        if t.animal_id:
            _animal_de_finca(con, t.animal_id, u["finca_id"])
        con.execute(text("""UPDATE hato.tratamientos SET
              animal_id=:a,fecha=:fe,plaga=:plaga,familia=:fam,producto=:prod,activo=:act,
              dosis=:dosis,retiro_dias=:ret,apta_venta=:apta,proxima_dosis=:prox
              WHERE id=:id AND finca_id=:f"""),
              {"id": trat_id, "f": u["finca_id"], "a": t.animal_id, "fe": t.fecha, "plaga": t.plaga,
               "fam": t.familia, "prod": t.producto, "act": t.activo, "dosis": t.dosis,
               "ret": t.retiro_dias, "apta": apta_venta, "prox": proxima})
    return {"ok": True, "apta_venta": apta_venta, "proxima_dosis": proxima}

@app.delete("/tratamientos/{trat_id}")
def borrar_tratamiento(trat_id: str, u=Depends(usuario_actual)):
    with engine.begin() as con:
        con.execute(text("DELETE FROM hato.tratamientos WHERE id=:id AND finca_id=:f"),
                    {"id": trat_id, "f": u["finca_id"]})
    return {"ok": True}

# ---------------- vacunación oficial (ICA) ----------------
@app.get("/vacunaciones")
def listar_vacunaciones(u=Depends(usuario_actual)):
    with engine.begin() as con:
        rows = con.execute(text("SELECT * FROM hato.vacunaciones WHERE finca_id=:f ORDER BY fecha DESC"),
                           {"f": u["finca_id"]}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/vacunaciones")
def crear_vacunacion(v: VacunacionIn, u=Depends(usuario_escritura)):
    with engine.begin() as con:
        vid = con.execute(text("""INSERT INTO hato.vacunaciones
              (finca_id,fecha,tipo,lote,ciclo,todo_hato,num_animales,animal_ids,vacunador,firma,proxima,notas,certificado_url)
              VALUES(:f,:fe,:tipo,:lote,:ciclo,:todo,:num,CAST(:aids AS jsonb),:vac,:firma,:prox,:notas,:cert) RETURNING id"""),
              {"f": u["finca_id"], "fe": v.fecha, "tipo": v.tipo, "lote": v.lote, "ciclo": v.ciclo,
               "todo": v.todo_hato, "num": v.num_animales,
               "aids": json.dumps(v.animal_ids) if v.animal_ids else None,
               "vac": v.vacunador, "firma": _a_enlace(v.firma), "prox": v.proxima, "notas": v.notas, "cert": v.certificado_url}).scalar()
    return {"id": str(vid)}

class VacCertIn(BaseModel):
    certificado_url: Optional[str] = None   # nuevo certificado (Cloudinary); None = no cambia
    quitar_cert: bool = False
    lote: Optional[str] = None               # datos que trae el certificado del ICA
    ciclo: Optional[str] = None
    notas: Optional[str] = None

@app.put("/vacunaciones/{vac_id}/certificado")
def certificado_vacunacion(vac_id: str, d: VacCertIn, u=Depends(usuario_actual)):
    """Adjunta/cambia/quita el certificado del ICA de una vacunación ya registrada
    (el certificado suele llegar días después de vacunar) y completa lote/ciclo/notas."""
    if d.certificado_url and not d.certificado_url.startswith("https://"):
        raise HTTPException(400, "Enlace de certificado no válido")
    with engine.begin() as con:
        n = con.execute(text("""UPDATE hato.vacunaciones SET
              certificado_url = CASE WHEN :quitar THEN NULL ELSE COALESCE(:cert, certificado_url) END,
              lote=:lote, ciclo=:ciclo, notas=:notas
              WHERE id=:id AND finca_id=:f"""),
              {"quitar": d.quitar_cert, "cert": d.certificado_url, "lote": (d.lote or None), "ciclo": (d.ciclo or None),
               "notas": (d.notas or None), "id": vac_id, "f": u["finca_id"]}).rowcount
    if not n:
        raise HTTPException(404, "Vacunación no encontrada")
    return {"ok": True}

@app.delete("/vacunaciones/{vac_id}")
def borrar_vacunacion(vac_id: str, u=Depends(usuario_actual)):
    with engine.begin() as con:
        con.execute(text("DELETE FROM hato.vacunaciones WHERE id=:id AND finca_id=:f"),
                    {"id": vac_id, "f": u["finca_id"]})
    return {"ok": True}

# ---------------- IA (asesor + descripciones) ----------------
@app.post("/ia/describir")
def ia_describir(d: DescribirIn, u=Depends(usuario_actual)):
    cl = _ia_client()
    if not cl:
        raise HTTPException(400, "La IA aún no está activada. Configura ANTHROPIC_API_KEY en el servidor.")
    datos = ", ".join([x for x in [d.tipo, d.sexo, d.categoria, (str(d.peso_kg) + " kg" if d.peso_kg else None)] if x]) or "sin datos"
    content = []
    for f in [d.foto, d.foto2]:
        if f:
            b = _img_block(f)
            if b:
                content.append(b)
    content.append({"type": "text", "text": "Describe este animal para una publicación de venta ganadera. Datos: " + datos + ". Máximo 2 frases, español sencillo, resalta lo positivo; no inventes datos que no se vean en la foto."})
    try:
        m = cl.messages.create(
            model=IA_MODELO_DESC, max_tokens=250,
            system="Eres un experto ganadero colombiano que escribe descripciones breves y atractivas para vender animales. Español sencillo y honesto. No inventes.",
            messages=[{"role": "user", "content": content}],
        )
        txt = "".join([b.text for b in m.content if b.type == "text"]).strip()
        return {"descripcion": txt}
    except Exception as e:
        raise HTTPException(502, "No se pudo generar la descripción: " + str(e)[:180])

@app.post("/ia/consultar")
def ia_consultar(d: ConsultaIn, u=Depends(usuario_actual)):
    cl = _ia_client()
    if not cl:
        raise HTTPException(400, "La IA aún no está activada. Configura ANTHROPIC_API_KEY en el servidor.")
    content = []
    if d.foto:
        b = _img_block(d.foto)
        if b:
            content.append(b)
    pregunta = (d.pregunta or "").strip()
    if not pregunta:
        raise HTTPException(400, "Escribe tu pregunta.")
    if d.contexto:
        pregunta = "[Animal: " + d.contexto + "] " + pregunta
    content.append({"type": "text", "text": pregunta})
    sistema = ("Eres un asesor pecuario práctico para ganaderos de zonas rurales de Colombia (Putumayo, clima cálido) "
        "donde es difícil conseguir veterinario. Das ORIENTACIÓN y primeros auxilios en pasos claros y numerados, "
        "en español sencillo de campo. REGLAS OBLIGATORIAS: "
        "(1) Si es una urgencia o algo grave, dilo CLARO al inicio y recomienda llamar al veterinario/ICA cuanto antes. "
        "(2) Termina SIEMPRE recordando que es una orientación y NO reemplaza al veterinario ni al ICA. "
        "(3) No inventes; si no estás seguro con lo que ves, dilo. "
        "(4) Si mencionas medicamentos, recuerda respetar el periodo de retiro de carne/leche antes de vender. "
        "(5) Sé breve, concreto y accionable.")
    try:
        m = cl.messages.create(
            model=IA_MODELO_CONSULTA, max_tokens=900, system=sistema,
            messages=[{"role": "user", "content": content}],
        )
        txt = "".join([b.text for b in m.content if b.type == "text"]).strip()
        return {"respuesta": txt}
    except Exception as e:
        raise HTTPException(502, "No se pudo consultar: " + str(e)[:180])

# ---------------- panel admin (activación manual por pago Nequi) ----------------
@app.get("/admin/fincas")
def admin_fincas(_=Depends(_admin)):
    with engine.begin() as con:
        rows = con.execute(text("""SELECT f.id,f.nombre,f.trial_fin,f.pago_hasta,f.plan,
              (SELECT email FROM hato.usuarios WHERE finca_id=f.id ORDER BY creado_en LIMIT 1) AS email,
              (SELECT nombre FROM hato.usuarios WHERE finca_id=f.id ORDER BY creado_en LIMIT 1) AS dueno,
              (SELECT count(*) FROM hato.animales WHERE finca_id=f.id AND activo) AS animales,
              f.creada_en
              FROM hato.fincas f ORDER BY f.creada_en DESC""")).mappings().all()
    hoy = date.today()
    out = []
    for r in rows:
        d = dict(r)
        if r["pago_hasta"] and r["pago_hasta"] >= hoy:
            d["estado"] = "activa"
        elif r["trial_fin"] and r["trial_fin"] >= hoy:
            d["estado"] = "trial"
        else:
            d["estado"] = "vencida"
        d["id"] = str(r["id"])
        out.append(d)
    return out

@app.post("/admin/activar")
def admin_activar(d: ActivarIn, _=Depends(_admin)):
    with engine.begin() as con:
        fid = d.finca_id
        if not fid and d.email:
            fid = con.execute(text("SELECT finca_id FROM hato.usuarios WHERE lower(email)=:e"),
                              {"e": d.email.strip().lower()}).scalar()
        if not fid:
            raise HTTPException(404, "Finca no encontrada")
        row = con.execute(text("SELECT pago_hasta FROM hato.fincas WHERE id=:f"), {"f": fid}).mappings().first()
        if not row:
            raise HTTPException(404, "Finca no encontrada")
        base = row["pago_hasta"] if (row["pago_hasta"] and row["pago_hasta"] > date.today()) else date.today()
        nuevo = base + timedelta(days=30 * max(1, d.meses))
        con.execute(text("UPDATE hato.fincas SET pago_hasta=:p,estado_suscripcion='activa',plan='pro' WHERE id=:f"),
                    {"p": nuevo, "f": fid})
    return {"ok": True, "finca_id": str(fid), "pago_hasta": str(nuevo)}

@app.delete("/admin/finca/{finca_id}")
def admin_borrar_finca(finca_id: str, _=Depends(_admin)):
    """Borra una finca y TODO lo suyo (usuarios, animales, pesajes, tratamientos, vacunaciones) en cascada."""
    with engine.begin() as con:
        con.execute(text("DELETE FROM hato.fincas WHERE id=:f"), {"f": finca_id})
    return {"ok": True}

class RenombrarIn(BaseModel):
    finca_id: str
    nombre: str

@app.post("/admin/renombrar-finca")
def admin_renombrar(d: RenombrarIn, _=Depends(_admin)):
    with engine.begin() as con:
        con.execute(text("UPDATE hato.fincas SET nombre=:n WHERE id=:f"), {"n": d.nombre.strip(), "f": d.finca_id})
    return {"ok": True, "nombre": d.nombre.strip()}

@app.post("/admin/verificar-correo")
def admin_verificar_correo(d: EmailIn, _=Depends(_admin)):
    with engine.begin() as con:
        con.execute(text("UPDATE hato.usuarios SET email_verificado=true,verif_token=NULL,verif_expira=NULL WHERE lower(email)=:e"),
                    {"e": d.email.strip().lower()})
    return {"ok": True}

@app.post("/admin/vacunaciones")
def admin_crear_vacunacion(v: AdminVacIn, _=Depends(_admin)):
    """Carga administrativa de vacunaciones (p. ej. importar RUV del ICA a una finca)."""
    with engine.begin() as con:
        vid = con.execute(text("""INSERT INTO hato.vacunaciones
              (finca_id,fecha,tipo,lote,ciclo,todo_hato,num_animales,vacunador,proxima,notas,certificado_url)
              VALUES(:f,:fe,:tipo,:lote,:ciclo,:todo,:num,:vac,:prox,:notas,:cert) RETURNING id"""),
              {"f": v.finca_id, "fe": v.fecha, "tipo": v.tipo, "lote": v.lote, "ciclo": v.ciclo,
               "todo": v.todo_hato, "num": v.num_animales, "vac": v.vacunador,
               "prox": v.proxima, "notas": v.notas, "cert": v.certificado_url}).scalar()
    return {"id": str(vid)}

class CertIn(BaseModel):
    finca_id: str
    ruv: str
    certificado_url: str

@app.post("/admin/vacunacion-cert")
def admin_set_cert(d: CertIn, _=Depends(_admin)):
    """Adjunta el PDF del certificado a las vacunaciones de un RUV (por su nota)."""
    with engine.begin() as con:
        n = con.execute(text("UPDATE hato.vacunaciones SET certificado_url=:c WHERE finca_id=:f AND notas LIKE :pat"),
                        {"c": d.certificado_url, "f": d.finca_id, "pat": "%RUV " + d.ruv + " %"}).rowcount
    return {"ok": True, "actualizados": n}

@app.get("/admin/vacunaciones")
def admin_listar_vacunaciones(finca_id: str, _=Depends(_admin)):
    with engine.begin() as con:
        rows = con.execute(text("SELECT fecha,tipo,lote,ciclo,num_animales,vacunador FROM hato.vacunaciones WHERE finca_id=:f ORDER BY fecha DESC"),
                           {"f": finca_id}).mappings().all()
    return [dict(r) for r in rows]

@app.post("/admin/test-email")
def admin_test_email(d: EmailIn, _=Depends(_admin)):
    """Diagnóstico: intenta enviar un correo y devuelve el error exacto (si falla)."""
    destino = (d.email or SMTP_USER or "").strip()
    via = "brevo" if BREVO_API_KEY else ("resend" if RESEND_API_KEY else ("smtp" if (SMTP_USER and SMTP_PASS) else "ninguno"))
    info = {"via": via, "smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT, "from": FROM_EMAIL,
            "smtp_user_set": bool(SMTP_USER), "pass_len": len(SMTP_PASS), "destino": destino}
    html = _correo_html("Prueba de correo", "Hola,", "Si recibes esto, el envío de Hato Sano funciona.", "Todo bien", APP_URL)
    if not destino:
        info["ok"] = False; info["error"] = "sin destino"; return info
    if BREVO_API_KEY:
        try:
            req = urllib.request.Request("https://api.brevo.com/v3/smtp/email",
                data=json.dumps({"sender": {"email": FROM_EMAIL, "name": FROM_NOMBRE}, "to": [{"email": destino}], "subject": "Prueba — Hato Sano", "htmlContent": html}).encode(),
                headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json", "accept": "application/json"}, method="POST")
            r = urllib.request.urlopen(req, timeout=15).read().decode()
            info["ok"] = True; info["resp"] = r[:300]; return info
        except Exception as e:
            detalle = ""
            try:
                detalle = e.read().decode()[:300]
            except Exception:
                pass
            info["ok"] = False; info["error"] = f"brevo: {type(e).__name__}: {e} {detalle}"; return info
    if RESEND_API_KEY:
        try:
            req = urllib.request.Request("https://api.resend.com/emails",
                data=json.dumps({"from": f"{FROM_NOMBRE} <{FROM_EMAIL}>", "to": [destino], "subject": "Prueba — Hato Sano", "html": html}).encode(),
                headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"}, method="POST")
            r = urllib.request.urlopen(req, timeout=15).read().decode()
            info["ok"] = True; info["resp"] = r[:300]; return info
        except Exception as e:
            info["ok"] = False; info["error"] = f"resend: {type(e).__name__}: {e}"; return info
    if SMTP_USER and SMTP_PASS:
        try:
            msg = EmailMessage()
            msg["Subject"] = "Prueba — Hato Sano"; msg["From"] = f"{FROM_NOMBRE} <{FROM_EMAIL}>"; msg["To"] = destino
            msg.set_content("Prueba de correo Hato Sano."); msg.add_alternative(html, subtype="html")
            ctx = ssl.create_default_context()
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
                s.starttls(context=ctx); s.login(SMTP_USER, SMTP_PASS); s.send_message(msg)
            info["ok"] = True; return info
        except Exception as e:
            info["ok"] = False; info["error"] = f"smtp: {type(e).__name__}: {e}"; return info
    info["ok"] = False; info["error"] = "email no configurado"; return info
