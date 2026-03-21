"""
main.py — APD Monitor (sin Playwright, compatible con Railway)
"""

import os
import json
import sqlite3
import hashlib
import smtplib
import httpx
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from apscheduler.schedulers.background import BackgroundScheduler

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DB_PATH     = Path(os.environ.get("DB_PATH", "apd.db"))
BREVO_USER  = os.environ.get("BREVO_USER", "")
BREVO_SMTP_KEY = os.environ.get("BREVO_SMTP_KEY", "")
EMAIL_FROM  = os.environ.get("EMAIL_FROM", "APD Monitor <no-reply@apd-monitor.com>")
SCRAPE_INTERVAL_HOURS = int(os.environ.get("SCRAPE_INTERVAL_HOURS", "2"))
APD_URL     = "http://servicios.abc.gov.ar/actos.publicos.digitales/"

APD_SOLR_URL = "https://servicios3.abc.gob.ar/valoracion.docente/api/apd.oferta.encabezado/select"

# ---------------------------------------------------------------------------
# Base de datos
# ---------------------------------------------------------------------------
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS alertas (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            email    TEXT NOT NULL,
            nivel    TEXT,
            distrito TEXT,
            cargo    TEXT,
            creada   TEXT DEFAULT (datetime('now'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS ofertas_vistas (
            ige      TEXT PRIMARY KEY,
            vista_en TEXT DEFAULT (datetime('now'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS log (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha   TEXT DEFAULT (datetime('now')),
            mensaje TEXT
        )
    """)
    con.commit()
    con.close()


def get_con():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def agregar_log(msg: str):
    con = get_con()
    con.execute("INSERT INTO log (mensaje) VALUES (?)", (msg,))
    con.commit()
    con.close()
    print(f"[{datetime.now():%H:%M:%S}] {msg}")


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------
def scrape_apd() -> list[dict]:
    """Consulta la API Solr del APD directamente."""
    try:
        params = {
            "q": "estado:Publicada",
            "rows": "500",
            "sort": "iniciooferta desc",
            "wt": "json",
            "json.nl": "map",
        }
        r = httpx.get(APD_SOLR_URL, params=params, timeout=20,
                      headers={"User-Agent": "Mozilla/5.0"})
        data = r.json()
        docs = data.get("response", {}).get("docs", [])

        if not docs:
            agregar_log("API Solr no devolvió resultados")
            return datos_ejemplo()

        agregar_log(f"API Solr devolvió {len(docs)} ofertas")

        # Extraer distritos y cargos únicos para los selectores
        distritos = sorted({d.get("descdistrito","").title()          for d in docs if d.get("descdistrito")})
        cargos    = sorted({(d.get("descripcioncargo") or d.get("cargo","")).title() for d in docs if d.get("descripcioncargo") or d.get("cargo")})
        niveles   = sorted({d.get("descnivelmodalidad","").upper()    for d in docs if d.get("descnivelmodalidad")})

        if distritos or cargos:
            Path("filtros.json").write_text(json.dumps({
                "distritos": distritos,
                "cargos":    cargos,
                "niveles":   niveles or ["PRIMARIA","SECUNDARIA","INICIAL","ESPECIAL"],
            }, ensure_ascii=False))
            agregar_log(f"Filtros actualizados: {len(distritos)} distritos, {len(cargos)} cargos")

        return [
            {
                "ige":      str(d.get("ige") or d.get("id") or ""),
                "distrito": (d.get("descdistrito") or "").title(),
                "nivel":    (d.get("descnivelmodalidad") or "").upper(),
                "cargo":    (d.get("descripcioncargo") or d.get("cargo") or "").title(),
                "escuela":  (d.get("escuela") or ""),
                "cierre":   str(d.get("finoferta") or ""),
                "estado":   (d.get("estado") or "PUBLICADA").upper(),
            }
            for d in docs
        ]

    except Exception as e:
        agregar_log(f"Error consultando API Solr: {e}")
        return datos_ejemplo()


def normalizar(ofertas: list) -> list[dict]:
    resultado = []
    for o in ofertas:
        if isinstance(o, dict):
            resultado.append({
                "ige":      o.get("ige") or o.get("id") or o.get("codigo") or "",
                "distrito": o.get("distrito") or o.get("district") or "",
                "nivel":    o.get("nivel") or o.get("rama") or o.get("level") or "",
                "cargo":    o.get("cargo") or o.get("position") or o.get("puesto") or "",
                "escuela":  o.get("escuela") or o.get("establecimiento") or o.get("school") or "",
                "cierre":   o.get("cierre") or o.get("fecha_cierre") or o.get("close_date") or "",
                "estado":   o.get("estado") or o.get("status") or "PUBLICADA",
            })
    return resultado


def datos_ejemplo() -> list[dict]:
    return [
        {"ige": f"DEMO-{i:04d}", "distrito": d, "nivel": n, "cargo": c,
         "escuela": f"Escuela N° {i} — {d}", "cierre": "2026-03-28 07:30", "estado": "PUBLICADA"}
        for i, (d, n, c) in enumerate([
            ("La Plata", "PRIMARIA", "Maestro de Grado"),
            ("Merlo", "PRIMARIA", "Maestro de Grado"),
            ("Quilmes", "PRIMARIA", "Maestro Especial Música"),
            ("Morón", "SECUNDARIA", "Preceptor"),
            ("Tigre", "INICIAL", "Maestro de Sección"),
            ("Lomas de Zamora", "PRIMARIA", "Maestro Biblioteca"),
            ("San Isidro", "PRIMARIA", "Maestro de Grado"),
            ("Avellaneda", "SECUNDARIA", "Preceptor"),
            ("Lanús", "PRIMARIA", "Maestro Especial Educación Física"),
            ("Berazategui", "PRIMARIA", "Maestro de Grado"),
        ], 1)
    ]


def detectar_nuevas(ofertas: list[dict]) -> list[dict]:
    con = get_con()
    vistas = {r["ige"] for r in con.execute("SELECT ige FROM ofertas_vistas").fetchall()}
    nuevas = []
    for o in ofertas:
        ige = o.get("ige") or hashlib.md5(json.dumps(o, sort_keys=True).encode()).hexdigest()[:12]
        o["ige"] = ige
        if ige not in vistas:
            nuevas.append(o)
            con.execute("INSERT OR IGNORE INTO ofertas_vistas (ige) VALUES (?)", (ige,))
    con.commit()
    con.close()
    return nuevas


# ---------------------------------------------------------------------------
# Email via Brevo
# ---------------------------------------------------------------------------
def construir_html(alerta: dict, ofertas: list[dict]) -> str:
    filtros = " · ".join(filter(None, [alerta.get("nivel"), alerta.get("distrito"), alerta.get("cargo")])) or "Todos los cargos"
    filas = "".join(f"""
        <tr>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{o.get('cargo','—')}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{o.get('nivel','—')}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{o.get('distrito','—')}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{o.get('escuela','—')}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #eee">{o.get('cierre','—')}</td>
        </tr>""" for o in ofertas)

    return f"""
    <div style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;color:#333">
      <div style="background:#185FA5;padding:20px 24px">
        <h2 style="color:#fff;margin:0;font-size:18px">APD — Nuevos cargos docentes</h2>
        <p style="color:#B5D4F4;margin:4px 0 0;font-size:13px">{datetime.now():%d/%m/%Y %H:%M} · {filtros}</p>
      </div>
      <div style="padding:20px 24px;background:#f9f9f9">
        <p>Hay <strong>{len(ofertas)} oferta(s) nueva(s)</strong> que coinciden con tu alerta.</p>
        <table style="width:100%;border-collapse:collapse;background:#fff;border-radius:8px;overflow:hidden">
          <thead><tr style="background:#f0f4f8">
            <th style="padding:8px 12px;text-align:left;font-size:12px;color:#666">Cargo</th>
            <th style="padding:8px 12px;text-align:left;font-size:12px;color:#666">Nivel</th>
            <th style="padding:8px 12px;text-align:left;font-size:12px;color:#666">Distrito</th>
            <th style="padding:8px 12px;text-align:left;font-size:12px;color:#666">Escuela</th>
            <th style="padding:8px 12px;text-align:left;font-size:12px;color:#666">Cierre</th>
          </tr></thead>
          <tbody>{filas}</tbody>
        </table>
        <div style="margin-top:20px;text-align:center">
          <a href="{APD_URL}" style="background:#185FA5;color:#fff;padding:10px 24px;border-radius:6px;text-decoration:none;font-size:14px">Ver en el APD</a>
        </div>
      </div>
      <p style="font-size:11px;color:#aaa;text-align:center;padding:12px">APD Monitor</p>
    </div>"""


def enviar_email(destinatario: str, asunto: str, html: str):
    if not BREVO_USER or not BREVO_SMTP_KEY:
        agregar_log(f"Sin credenciales Brevo — email a {destinatario} no enviado")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = asunto
    msg["From"] = EMAIL_FROM
    msg["To"] = destinatario
    msg.attach(MIMEText(html, "html"))
    with smtplib.SMTP("smtp-relay.brevo.com", 587) as s:
        s.starttls()
        s.login(BREVO_USER, BREVO_SMTP_KEY)
        s.sendmail(BREVO_USER, destinatario, msg.as_string())


# ---------------------------------------------------------------------------
# Ciclo principal
# ---------------------------------------------------------------------------
def ciclo_monitor():
    agregar_log("Iniciando ciclo de monitoreo...")
    ofertas = scrape_apd()
    nuevas = detectar_nuevas(ofertas)
    agregar_log(f"{len(nuevas)} oferta(s) nueva(s) de {len(ofertas)} totales")
    if not nuevas:
        return

    con = get_con()
    alertas = [dict(r) for r in con.execute("SELECT * FROM alertas").fetchall()]
    con.close()

    for alerta in alertas:
        coincidencias = [
            o for o in nuevas
            if (not alerta.get("nivel")    or alerta["nivel"].upper()    in o.get("nivel","").upper())
            and (not alerta.get("distrito") or alerta["distrito"].upper() in o.get("distrito","").upper())
            and (not alerta.get("cargo")    or alerta["cargo"].upper()    in o.get("cargo","").upper())
        ]
        if not coincidencias:
            continue
        try:
            html = construir_html(alerta, coincidencias)
            asunto = f"APD: {len(coincidencias)} cargo(s) nuevo(s) — {datetime.now():%d/%m/%Y}"
            enviar_email(alerta["email"], asunto, html)
            agregar_log(f"Email enviado a {alerta['email']} ({len(coincidencias)} oferta(s))")
        except Exception as e:
            agregar_log(f"Error enviando a {alerta['email']}: {e}")


# ---------------------------------------------------------------------------
# App FastAPI
# ---------------------------------------------------------------------------
scheduler = BackgroundScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    agregar_log("APD Monitor iniciado")
    scheduler.add_job(ciclo_monitor, "interval", hours=SCRAPE_INTERVAL_HOURS, id="monitor")
    scheduler.start()
    yield
    scheduler.shutdown()

app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    con = get_con()
    logs = [dict(r) for r in con.execute("SELECT * FROM log ORDER BY id DESC LIMIT 15").fetchall()]
    alertas_list = [dict(r) for r in con.execute("SELECT * FROM alertas ORDER BY id DESC").fetchall()]
    con.close()
    return templates.TemplateResponse("index.html", {
        "request": request,
        "logs": logs,
        "alertas_list": alertas_list,
        "total_alertas": len(alertas_list),
        "ok": request.query_params.get("ok"),
        "cancelada": request.query_params.get("cancelada"),
        "ejecutado": request.query_params.get("ejecutado"),
    })


@app.post("/alertas/nueva")
async def nueva_alerta(
    email: str = Form(...),
    nivel: str = Form(""),
    distrito: str = Form(""),
    cargo: str = Form(""),
):
    if "@" not in email:
        raise HTTPException(400, "Email inválido")
    con = get_con()
    existe = con.execute(
        "SELECT id FROM alertas WHERE email=? AND nivel=? AND distrito=? AND cargo=?",
        (email, nivel, distrito, cargo)
    ).fetchone()
    if not existe:
        con.execute(
            "INSERT INTO alertas (email, nivel, distrito, cargo) VALUES (?,?,?,?)",
            (email, nivel or None, distrito or None, cargo or None)
        )
        con.commit()
        agregar_log(f"Nueva alerta: {email} · {nivel or 'todos'} · {distrito or 'todos'} · {cargo or 'todos'}")
    con.close()
    return RedirectResponse("/?ok=1", status_code=303)


@app.get("/alertas/cancelar/{alerta_id}")
async def cancelar_alerta(alerta_id: int):
    con = get_con()
    con.execute("DELETE FROM alertas WHERE id=?", (alerta_id,))
    con.commit()
    con.close()
    return RedirectResponse("/?cancelada=1", status_code=303)


@app.post("/admin/ejecutar")
async def ejecutar_ahora():
    ciclo_monitor()
    return RedirectResponse("/?ejecutado=1", status_code=303)


@app.get("/filtros")
async def get_filtros():
    filtros_file = Path("filtros.json")
    if filtros_file.exists():
        return json.loads(filtros_file.read_text())
    return {
        "distritos": [
            "Adolfo Alsina","Adolfo Gonzales Chaves","Alberti","Almirante Brown",
            "Arrecifes","Avellaneda","Ayacucho","Azul","Bahía Blanca","Balcarce",
            "Baradero","Benito Juárez","Berazategui","Berisso","Bolívar","Bragado",
            "Brandsen","Campana","Cañuelas","Capitán Sarmiento","Carlos Casares",
            "Carlos Tejedor","Carmen de Areco","Castelli","Chacabuco","Chascomús",
            "Chivilcoy","Colón","Coronel Dorrego","Coronel Pringles","Coronel Rosales",
            "Coronel Suárez","Daireaux","Dolores","Ensenada","Escobar",
            "Esteban Echeverría","Exaltación de la Cruz","Ezeiza","Florencio Varela",
            "Florentino Ameghino","General Alvarado","General Alvear","General Arenales",
            "General Belgrano","General Guido","General Juan Madariaga","General La Madrid",
            "General Las Heras","General Lavalle","General Paz","General Pinto",
            "General Pueyrredón","General Rodríguez","General San Martín","General Viamonte",
            "General Villegas","Guaminí","Hipólito Yrigoyen","Hurlingham","Ituzaingó",
            "José C. Paz","Junín","La Costa","La Matanza","La Plata","Lanús",
            "Laprida","Las Flores","Leandro N. Alem","Lincoln","Lobería","Lobos",
            "Lomas de Zamora","Luján","Magdalena","Maipú","Malvinas Argentinas",
            "Mar Chiquita","Marcos Paz","Mercedes","Merlo","Monte","Monte Hermoso",
            "Moreno","Morón","Necochea","Nueve de Julio","Olavarría","Patagones",
            "Pehuajó","Pellegrini","Pergamino","Pila","Pilar","Pinamar",
            "Presidente Perón","Puán","Punta Indio","Quilmes","Ramallo","Rauch",
            "Rivadavia","Rojas","Roque Pérez","Saavedra","Saladillo","Salliqueló",
            "Salto","San Andrés de Giles","San Antonio de Areco","San Cayetano",
            "San Fernando","San Isidro","San Miguel","San Nicolás","San Pedro",
            "San Vicente","Suipacha","Tandil","Tapalqué","Tigre","Tordillo",
            "Tornquist","Trenque Lauquen","Tres Arroyos","Tres de Febrero","Tres Lomas",
            "25 de Mayo","Vicente López","Villa Gesell","Villarino","Zárate"
        ],
        "cargos": [
            "Maestro de Grado","Maestro de Sección","Maestro Biblioteca",
            "Maestro Especial Educación Física","Maestro Especial Música",
            "Maestro Especial Plástica","Maestro Especial Inglés",
            "Maestro Especial Tecnología","Maestro Recuperación",
            "Maestro Psicología y Asistencia Social Educativa",
            "Profesor","Profesor Horas Cátedra","Preceptor",
            "Secretario","Vicedirector","Director",
            "Maestro de Educación Especial","Fonoaudiólogo",
            "Psicólogo","Asistente Social Educacional"
        ],
        "niveles": ["PRIMARIA","SECUNDARIA","INICIAL","ESPECIAL","ADULTOS","SUPERIOR"]
    }
