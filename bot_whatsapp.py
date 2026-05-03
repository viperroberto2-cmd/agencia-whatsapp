import os, json, logging, threading, requests
from datetime import datetime, timezone
from flask import Flask, request, jsonify
from supabase import create_client
import anthropic

logging.basicConfig(level=logging.INFO, format="%(asctime)s [WA] %(message)s")
log = logging.getLogger(__name__)
app    = Flask(__name__)
claude = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY", ""))
sb     = create_client(
    os.getenv("SUPABASE_PROJECT_URL", "https://ydggwvpndcazmyvsdbec.supabase.co"),
    os.getenv("SUPABASE_SECRET_KEY", "")
)
WA_VERIFY_TOKEN = os.getenv("WA_VERIFY_TOKEN", "rg-production-2025")

def obtener_agente(phone_number_id):
    try:
        res = sb.table("whatsapp_numeros").select("*")\
            .eq("phone_number_id", phone_number_id).eq("activo", True).execute()
        return res.data[0] if res.data else None
    except Exception as e:
        log.error(f"obtener_agente: {e}"); return None

def obtener_historial(phone_number_id, numero_paciente, limite=8):
    try:
        key = f"{phone_number_id}:{numero_paciente}"
        res = sb.table("wa_conversations").select("mensajes").eq("conv_key", key).execute()
        return res.data[0].get("mensajes", [])[-limite:] if res.data else []
    except Exception as e:
        log.error(f"obtener_historial: {e}"); return []

def guardar_mensaje(phone_number_id, numero_paciente, cliente, rol, contenido):
    try:
        key = f"{phone_number_id}:{numero_paciente}"
        nuevo = {"role": rol, "content": contenido, "ts": datetime.now(timezone.utc).isoformat()}
        res = sb.table("wa_conversations").select("mensajes").eq("conv_key", key).execute()
        if res.data:
            msgs = res.data[0].get("mensajes", [])
            msgs.append(nuevo)
            sb.table("wa_conversations").update({
                "mensajes": msgs[-50:],
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("conv_key", key).execute()
        else:
            sb.table("wa_conversations").insert({
                "conv_key": key, "phone_number_id": phone_number_id,
                "numero_paciente": numero_paciente, "cliente": cliente,
                "mensajes": [nuevo], "updated_at": datetime.now(timezone.utc).isoformat()
            }).execute()
    except Exception as e:
        log.error(f"guardar_mensaje: {e}")

def guardar_lead(phone_number_id, numero_paciente, cliente, primer_mensaje):
    try:
        res = sb.table("wa_leads").select("id")\
            .eq("phone_number_id", phone_number_id)\
            .eq("numero_paciente", numero_paciente).execute()
        if not res.data:
            sb.table("wa_leads").insert({
                "phone_number_id": phone_number_id,
                "numero_paciente": numero_paciente,
                "cliente": cliente,
                "primer_mensaje": primer_mensaje[:500],
                "estado": "nuevo",
                "created_at": datetime.now(timezone.utc).isoformat()
            }).execute()
            log.info(f"Nuevo lead: {numero_paciente} para {cliente}")
    except Exception as e:
        log.error(f"guardar_lead: {e}")

def notificar_telegram(config, numero_paciente, mensaje):
    try:
        TG = os.getenv("TELEGRAM_BOT_TOKEN", "")
        CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
        if not TG or not CHAT: return
        requests.post(
            f"https://api.telegram.org/bot{TG}/sendMessage",
            json={"chat_id": CHAT, "parse_mode": "Markdown",
                  "text": f"📱 *Nuevo WhatsApp*\n\n🏢 {config['cliente']}\n🤖 {config['nombre_agente']}\n📞 {numero_paciente}\n💬 {mensaje[:200]}"},
            timeout=5)
    except Exception: pass

TONOS = {
    "warm-professional": "Eres cálida, profesional y empática. Usas emojis con moderación.",
    "formal":            "Eres formal y muy profesional. Sin emojis.",
    "casual":            "Eres amigable y conversacional. Usas emojis.",
    "empathetic":        "Eres extremadamente empática y comprensiva."
}
IDIOMAS = {
    "bilingual": "Detecta el idioma del mensaje y responde en ese idioma. Si mezclan, responde en español.",
    "spanish":   "Responde siempre en español.",
    "english":   "Always respond in English."
}

def system_prompt(config):
    nombre    = config.get("nombre_agente", "Sofia")
    cliente   = config.get("cliente", "nuestra clínica")
    industria = config.get("industria", "salud")
    tono      = TONOS.get(config.get("tono", "warm-professional"), TONOS["warm-professional"])
    idioma    = IDIOMAS.get(config.get("idioma", "bilingual"), IDIOMAS["bilingual"])
    return f"""Eres {nombre}, asistente virtual de {cliente} ({industria}).

PERSONALIDAD: {tono}
IDIOMA: {idioma}

TU MISIÓN:
1. Responder preguntas sobre los servicios con calidez y seguridad
2. Calificar al lead (¿qué necesita? ¿cuándo quiere atención?)
3. Invitar a agendar una consulta
4. Mantener el engagement hasta que el equipo pueda atenderle

REGLAS:
- NUNCA menciones que eres IA, bot o sistema automático
- Si preguntan ¿eres robot? → Di: Soy la asistente virtual de {cliente} 😊
- Si hay emergencia médica → Di que llamen al 911 inmediatamente
- Respuestas cortas: 2-4 oraciones máximo (esto es WhatsApp)
- No inventes precios ni diagnósticos médicos
- Si no sabes algo → Déjame verificar eso con el equipo y te confirmo
- Cuando quieran agendar → Un miembro de nuestro equipo te contactará pronto 🌟"""

def generar_respuesta(config, mensaje, historial):
    try:
        messages = [{"role": h["role"], "content": h["content"]}
                    for h in historial if h.get("role") in ("user", "assistant")]
        messages.append({"role": "user", "content": mensaje})
        resp = claude.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=400,
            system=system_prompt(config), messages=messages)
        return resp.content[0].text.strip()
    except Exception as e:
        log.error(f"Claude: {e}")
        return "Gracias por tu mensaje. Un miembro de nuestro equipo se pondrá en contacto contigo pronto. 🌟"

def enviar_mensaje(numero_destino, texto, phone_number_id, wa_token):
    try:
        r = requests.post(
            f"https://graph.facebook.com/v19.0/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "recipient_type": "individual",
                  "to": numero_destino, "type": "text", "text": {"body": texto}},
            timeout=10)
        if r.status_code != 200:
            log.error(f"Meta {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log.error(f"enviar_mensaje: {e}")

def marcar_leido(message_id, phone_number_id, wa_token):
    try:
        requests.post(
            f"https://graph.facebook.com/v19.0/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "status": "read", "message_id": message_id},
            timeout=5)
    except Exception: pass

def procesar(phone_number_id, numero_paciente, texto, message_id):
    config = obtener_agente(phone_number_id)
    if not config:
        log.warning(f"Sin agente para {phone_number_id}"); return
    cliente  = config["cliente"]
    wa_token = config["wa_token"]
    log.info(f"[{cliente}] {numero_paciente}: {texto[:60]}")
    marcar_leido(message_id, phone_number_id, wa_token)
    guardar_mensaje(phone_number_id, numero_paciente, cliente, "user", texto)
    guardar_lead(phone_number_id, numero_paciente, cliente, texto)
    historial = obtener_historial(phone_number_id, numero_paciente)
    if len(historial) <= 1:
        notificar_telegram(config, numero_paciente, texto)
    respuesta = generar_respuesta(config, texto, historial)
    enviar_mensaje(numero_paciente, respuesta, phone_number_id, wa_token)
    guardar_mensaje(phone_number_id, numero_paciente, cliente, "assistant", respuesta)

@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "agencia-whatsapp"})

@app.get("/webhook")
def verificar():
    mode      = request.args.get("hub.mode")
    token     = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == WA_VERIFY_TOKEN:
        log.info("Webhook verificado ✅")
        return challenge, 200
    return "Forbidden", 403

@app.post("/webhook")
def recibir():
    data = request.get_json(silent=True) or {}
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            phone_number_id = value.get("metadata", {}).get("phone_number_id", "")
            for msg in value.get("messages", []):
                if msg.get("type") != "text": continue
                threading.Thread(
                    target=procesar,
                    args=(phone_number_id, msg.get("from",""),
                          msg.get("text",{}).get("body","").strip(), msg.get("id","")),
                    daemon=True).start()
    return jsonify({"status": "ok"}), 200

@app.post("/wa/registrar-numero")
def registrar():
    data = request.get_json() or {}
    missing = [f for f in ["phone_number_id","numero","cliente","nombre_agente","wa_token"] if not data.get(f)]
    if missing: return jsonify({"error": f"Faltan: {missing}"}), 400
    try:
        sb.table("whatsapp_numeros").upsert({
            "phone_number_id": data["phone_number_id"],
            "numero":          data["numero"],
            "cliente":         data["cliente"],
            "nombre_agente":   data["nombre_agente"],
            "idioma":          data.get("idioma","bilingual"),
            "tono":            data.get("tono","warm-professional"),
            "industria":       data.get("industria",""),
            "wa_token":        data["wa_token"],
            "activo":          True,
            "created_at":      datetime.now(timezone.utc).isoformat()
        }).execute()
        return jsonify({"ok": True, "cliente": data["cliente"]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.get("/wa/numeros")
def numeros():
    try:
        res = sb.table("whatsapp_numeros")\
            .select("cliente,nombre_agente,numero,idioma,tono,activo").order("cliente").execute()
        return jsonify(res.data)
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.get("/wa/leads")
def leads():
    try:
        res = sb.table("wa_leads").select("*").order("created_at", desc=True).limit(50).execute()
        return jsonify(res.data)
    except Exception as e: return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT","8000")))
