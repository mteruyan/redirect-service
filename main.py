import os
import hashlib
import base64
import time
from datetime import datetime
from flask import Flask, redirect, request, jsonify
from google.cloud.sql.connector import Connector
import sqlalchemy
from flask import send_from_directory
import time

IMG_VERSION = str(int(time.time()))  # genera un número al arrancar el servicio

app = Flask(__name__)

# ── Conexión Cloud SQL ──────────────────────────────────────────
connector = Connector()

def get_connection():
    return connector.connect(
        os.environ["DB_CONNECTION_NAME"],  # proyecto:region:instancia
        "pg8000",
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        db=os.environ["DB_NAME"],
    )

engine = sqlalchemy.create_engine(
    "postgresql+pg8000://",
    creator=get_connection,
)

# ── Utilidad: generar code único ────────────────────────────────
def generar_code(celular: str) -> str:
    raw = f"{celular}{time.time()}".encode()
    h = hashlib.md5(raw).digest()
    return base64.urlsafe_b64encode(h)[:7].decode()

# ── ENDPOINT 1: Generar link corto ──────────────────────────────
# POST /generar
# Body: { "celular": "987654321", "nombre": "Juan" }
@app.route("/generar", methods=["POST"])
def generar():
    api_key = request.headers.get("X-API-Key")
    if api_key != os.environ.get("API_KEY"):
        return jsonify({"error": "No autorizado"}), 401

    data = request.get_json(force=True)
    celular = data.get("celular")
    nombre = data.get("nombre", "")
    tipo = data.get("tipo", "general")
    campana = data.get("campana", "")
    whatsapp_destino = data.get("whatsapp_destino") or os.environ.get("WHATSAPP_DESTINO")

    if not celular:
        return jsonify({"error": "celular requerido"}), 400

    # Generar code único
    code = generar_code(celular)

    with engine.connect() as conn:
        # Verificar colisión (muy improbable pero seguro)
        while True:
            existe = conn.execute(
                sqlalchemy.text("SELECT 1 FROM sms_links WHERE code = :code"),
                {"code": code}
            ).fetchone()
            if not existe:
                break
            code = generar_code(celular + code)

        conn.execute(sqlalchemy.text("""
            INSERT INTO sms_links (code, celular, nombre, tipo, campana, whatsapp_destino)
            VALUES (:code, :celular, :nombre, :tipo, :campana, :whatsapp_destino)
            """), {
            "code": code,
            "celular": celular,
            "nombre": nombre,
            "tipo": tipo,
            "campana": campana,
            "whatsapp_destino": whatsapp_destino
        })

        conn.commit()

    base_url = os.environ.get("BASE_URL", "https://tudominio.com")
    return jsonify({
        "url_corta": f"{base_url}/r/{code}",
        "code": code,
        "celular": celular
    }), 201


# ── ENDPOINT 2: Redirect con tracking ──────────────────────────
OG_CONFIG = {
    "renovacion": {
        "title": "Renueva tu seguro con Sanitas Perú",
        "description": "Tu póliza está próxima a vencer. Contáctanos y renuévala fácilmente por WhatsApp.",
        "image": "sanitas-renovacion.jpg"
    },
    "bienvenida": {
        "title": "Bienvenido a Sanitas Perú",
        "description": "Estamos aquí para ayudarte. Comunícate con nosotros por WhatsApp.",
        "image": "sanitas-bienvenida.jpg"
    },
    "general": {
        "title": "Contáctanos por WhatsApp",
        "description": "Haz clic para comunicarte con un asesor de Sanitas Perú.",
        "image": "sanitas-familia.jpg"
    }
}

# GET /r/<code>
@app.route("/r/<code>")
def redirigir(code):
    base_url = os.environ.get("BASE_URL", "https://tudominio.com")

    with engine.connect() as conn:
        row = conn.execute(
            sqlalchemy.text("SELECT * FROM sms_links WHERE code = :code"),
            {"code": code}
        ).fetchone()

        if not row:
            return "Link no encontrado", 404

        conn.execute(sqlalchemy.text("""
            UPDATE sms_links SET
                clicked_at = COALESCE(clicked_at, NOW()),
                click_count = click_count + 1,
                ip_address  = :ip
            WHERE code = :code
        """), {"ip": request.remote_addr, "code": code})
        conn.commit()
        
        whatsapp_destino = row.whatsapp_destino or os.environ.get("WHATSAPP_DESTINO")
        tipo = row.tipo or "general"
    
    url_canonica = f"{base_url}/r/{code}"
    og = OG_CONFIG.get(tipo, OG_CONFIG["general"])
    url_destino = f"https://wa.me/{whatsapp_destino}"

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="refresh" content="0;url={url_destino}">

  <meta property="og:type"        content="website">
  <meta property="og:url"         content="{url_canonica}">
  <meta property="og:site_name"   content="Sanitas Perú">
  <meta property="og:title"       content="{og['title']}">
  <meta property="og:description" content="{og['description']}">
  <meta property="og:image"       content="{base_url}/static/{og['image']}?v={IMG_VERSION}">
  <meta property="og:image:width"  content="1200">
  <meta property="og:image:height" content="630">

  <meta name="twitter:card"        content="summary_large_image">
  <meta name="twitter:title"       content="{og['title']}">
  <meta name="twitter:description" content="{og['description']}">
  <meta name="twitter:image"       content="{base_url}/static/{og['image']}?v={IMG_VERSION}">

  <title>{og['title']}</title>
</head>
<body>
  <script>window.location.href = "{url_destino}";</script>
  <p>Redirigiendo... <a href="{url_destino}">Haz clic aquí si no eres redirigido.</a></p>
</body>
</html>"""

    return html, 200


# ── ENDPOINT 3: Ver estadísticas ────────────────────────────────
# GET /stats?api_key=xxx
@app.route("/stats")
def stats():
    api_key = request.args.get("api_key")
    if api_key != os.environ.get("API_KEY"):
        return jsonify({"error": "No autorizado"}), 401

    with engine.connect() as conn:
        rows = conn.execute(sqlalchemy.text("""
            SELECT celular, nombre, code, tipo, campana,
            whatsapp_destino, click_count,
            clicked_at, creado_at
            FROM sms_links
            ORDER BY creado_at DESC
            LIMIT 100
        """)).fetchall()

    return jsonify([dict(r._mapping) for r in rows])

@app.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory("static", filename)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)