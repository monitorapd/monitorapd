"""
main.py — Backend principal de APD Monitor
"""

import os
import json
import sqlite3
import hashlib
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from apscheduler.schedulers.background import BackgroundScheduler

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DB_PATH = Path(os.environ.get("DB_PATH", "apd.db"))
BREVO_USER = os.environ.get("BREVO_USER", "")        # tu email registrado en Brevo
BREVO_SMTP_KEY = os.environ.get("BREVO_SMTP_KEY", "") # SMTP key de Brevo (no la API key)
EMAIL_FROM = os.environ.get("EMAIL_FROM", "APD Monitor <tu@email.com>")
SCRAPE_INTERVAL_HOURS = int(os.environ.get("SCRAPE_INTERVAL_HOURS", "2"))
APD_URL = "http://servicios.abc.gov.ar/actos.publicos.digitales/"

# ---------------------------------------------------------------------------
# Base de datos
# ---------------------------------------------------------------------------
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS alertas (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            email   TEXT NOT NULL,
            nivel   TEXT,
            distrito TEXT,
            cargo   TEXT,
            creada  TEXT DEFAULT (datetime('now'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS ofertas_vistas (
            ige     TEXT PRIMARY KEY,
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
    """Extrae ofertas del APD usando Playwright."""
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        agregar_log("Playwright no instalado — usando datos de ejemplo")
        return datos_ejemplo()

    ofertas = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(APD_URL, timeout=30000)

            try:
                page.wait_for_selector(
                    "table tbody tr, [class*='oferta'], [class*='resultado']",
                    timeout=15000
                )
            except PWTimeout:
                pass

            ofertas = page.evaluate("""
                () => {
                    const res = [];
                    document.querySelectorAll('table tbody tr').forEach(fila => {
                        const celdas = fila.querySelectorAll('td');
                        if (celdas.length >= 3) {
                            const get = i => celdas[i]?.innerText.trim() || '';
                            res.push({
                                ige:      get(0),
                                distrito: get(1),
                                nivel:    get(2),
                                cargo:    get(3),
                                escuela:  get(4),
                                cierre:   get(5),
                                estado:   get(6),
                            });
                        }
                    });
                    return res;
                }
            """)
            browser.close()
    except Exception as e:
        agregar_log(f"Error en scraper: {e}")
        return datos_ejemplo()

    return [o for o in ofertas if o.get("ige")]


def datos_ejemplo() -> list[dict]:
    """Datos de muestra para desarrollo/demo."""
    return [
        {"ige": f"APD-DEMO-{i:05d}", "distrito": d, "nivel": n,
         "cargo": c, "escuela": f"EP N° {i} — {d}", "cierre": "2026-03-25 07:30", "estado": "PUBLICADA"}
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
# Email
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
        <p style="margin:0 0 16px">Hay <strong>{len(ofertas)} oferta(s) nueva(s)</strong> que coinciden con tu alerta.</p>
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
      <p style="font-size:11px;color:#aaa;text-align:center;padding:12px">
        APD Monitor · <a href="{{unsubscribe_url}}" style="color:#aaa">Cancelar alerta</a>
      </p>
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
# Ciclo principal del monitor
# ---------------------------------------------------------------------------
def ciclo_monitor():
    agregar_log("Iniciando ciclo de monitoreo...")
    ofertas = scrape_apd()
    agregar_log(f"Extraídas {len(ofertas)} ofertas del APD")

    nuevas = detectar_nuevas(ofertas)
    agregar_log(f"{len(nuevas)} oferta(s) nueva(s) detectadas")

    if not nuevas:
        return

    con = get_con()
    alertas = con.execute("SELECT * FROM alertas").fetchall()
    con.close()

    for alerta in alertas:
        alerta = dict(alerta)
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
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    con = get_con()
    logs = con.execute("SELECT * FROM log ORDER BY id DESC LIMIT 10").fetchall()
    total_alertas = con.execute("SELECT COUNT(*) FROM alertas").fetchone()[0]
    con.close()
    return templates.TemplateResponse("index.html", {
        "request": request,
        "logs": logs,
        "total_alertas": total_alertas,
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
    # Evitar duplicados exactos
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
        agregar_log(f"Nueva alerta registrada: {email} · {nivel or 'todos'} · {distrito or 'todos'} · {cargo or 'todos'}")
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
    """Endpoint para forzar una ejecución inmediata del scraper."""
    ciclo_monitor()
    return RedirectResponse("/?ejecutado=1", status_code=303)


@app.get("/filtros")
async def get_filtros():
    """Devuelve los distritos y cargos disponibles (desde el último scrape)."""
    filtros_file = Path("filtros.json")
    if filtros_file.exists():
        return json.loads(filtros_file.read_text())
    return {"distritos": [], "cargos": [], "niveles": ["PRIMARIA", "SECUNDARIA", "INICIAL", "ESPECIAL"]}
