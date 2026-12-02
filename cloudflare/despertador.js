// Despertador de los robots del Diario de Disciplina (Cloudflare Worker).
// - Cada 15 minutos (Cron Trigger) despierta el robot de "última hora"; una vez por hora, también el del calendario.
// - El botón "Actualizar" de la app llama a /actualizar y despierta los dos al momento.
// - /leer-captura: lee una captura de trades con Claude (Haiku 5.5) y devuelve los trades en JSON.
//   Solo para quien tenga permiso en la base de datos del Diario (las mismas cuentas que firestore.rules):
//   el Worker pregunta a Firestore con la sesión de quien llama; si Firestore le deja pasar, puede leer capturas.
// Secretos del Worker (Settings → Variables and Secrets):
//   GH_TOKEN: clave de GitHub (fine-grained) solo para el repo diario-noticias, permiso "Actions: Read and write".
//   ANTHROPIC_API_KEY: clave de la API de Claude (platform.claude.com → API keys).
// Las claves nunca salen de aquí.
const REPO = "ronaldmorap/diario-noticias";
const ORIGENES = ["https://diario-de-trading-5675a.web.app", "https://diario-de-trading-5675a.firebaseapp.com"];
const FIREBASE_PROYECTO = "diario-de-trading-5675a";
const MODELO = "claude-haiku-5-5";

async function despertar(env, flujos) {
  const out = {};
  for (const f of flujos) {
    const r = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${f}/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "despertador-diario"
      },
      body: JSON.stringify({ ref: "main" })
    });
    out[f] = r.status; // 204 = despertado
  }
  return out;
}

function cors(req) {
  const o = req.headers.get("Origin") || "";
  return {
    "Access-Control-Allow-Origin": ORIGENES.includes(o) ? o : ORIGENES[0],
    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Content-Type": "application/json; charset=utf-8"
  };
}
const json = (obj, status, h) => new Response(JSON.stringify(obj), { status: status || 200, headers: h });

/* ---------- ¿tiene permiso quien llama? Se lo preguntamos a Firestore con su propia sesión ---------- */
async function autorizado(req) {
  const m = /^Bearer\s+([\w.-]+)$/.exec(req.headers.get("Authorization") || "");
  if (!m) return false;
  const r = await fetch(`https://firestore.googleapis.com/v1/projects/${FIREBASE_PROYECTO}/databases/(default)/documents/push/latest`,
    { headers: { Authorization: "Bearer " + m[1] } });
  return r.status === 200 || r.status === 404;          // 404 = puede leer, pero ese documento no existe aún
}

/* ---------- leer la captura con Claude ---------- */
const INSTRUCCIONES = `Eres el lector de capturas de un diario de trading de futuros (MNQ, NQ, MES, ES...).
En la imagen hay una lista de operaciones de una plataforma (TradeSea, TradingView, Tradovate, la vista del móvil...).
Devuelve SOLO un JSON, sin texto antes ni después, con esta forma:
{"dia":"AAAA-MM-DD o null","cuenta":"nombre de la cuenta si se ve o null","trades":[
 {"fecha":"AAAA-MM-DD o null","hora_entrada":"HH:MM o null","hora_salida":"HH:MM o null","lado":"long o short",
  "contratos":número,"simbolo":"MNQ","entrada":número,"salida":número,"resultado":número o null,"comision":número o null,"cuenta":"texto o null"}]}
Reglas:
- Una entrada en "trades" por cada operación cerrada (cada fila). No te saltes ninguna, aunque estén partidas en dos líneas.
- Copia los números exactamente como se ven, cifra a cifra (sin $, sin separador de miles, con punto decimal).
- "resultado" es el resultado NETO de la fila (Net P&L o similar) con su signo: NEGATIVO si es pérdida (en rojo, con "-" o entre paréntesis).
- "comision" es la columna de comisiones/charges si existe.
- Horas en formato 24 h, tal como se ven en la captura (no cambies de zona horaria). 7:31 PM → 19:31.
- "fecha" de cada fila si se ve; "dia" si la pantalla muestra un día general (p. ej. en el título).
- Si la captura muestra órdenes o ejecuciones sueltas (p. ej. el historial de órdenes de TradingView), júntalas en operaciones cerradas: entrada y salida del mismo tamaño; "resultado" null si no se ve.
- No inventes nada: si un dato no se ve, pon null. Si no hay operaciones, devuelve "trades":[].`;

async function leerCaptura(req, env, h) {
  if (!env.ANTHROPIC_API_KEY) return json({ ok: false, error: "falta ANTHROPIC_API_KEY" }, 500, h);
  if (!(await autorizado(req))) return json({ ok: false, error: "no autorizado" }, 401, h);
  let cuerpo;
  try { cuerpo = await req.json(); } catch (e) { return json({ ok: false, error: "petición rara" }, 400, h); }
  const img = String(cuerpo.imagen || ""), tipo = cuerpo.tipo === "image/jpeg" ? "image/jpeg" : "image/png";
  if (!img || img.length > 7000000) return json({ ok: false, error: "imagen vacía o demasiado grande" }, 400, h);
  const r = await fetch("https://api.anthropic.com/v1/messages", {
    method: "POST",
    headers: { "x-api-key": env.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json" },
    body: JSON.stringify({
      model: MODELO,
      max_tokens: 4000,
      messages: [{ role: "user", content: [
        { type: "image", source: { type: "base64", media_type: tipo, data: img } },
        { type: "text", text: INSTRUCCIONES }
      ] }]
    })
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) return json({ ok: false, error: "Claude: " + ((d.error && d.error.message) || r.status) }, 502, h);
  const texto = (d.content || []).filter(c => c.type === "text").map(c => c.text).join("");
  const a = texto.indexOf("{"), b = texto.lastIndexOf("}");
  let datos = null;
  try { datos = JSON.parse(texto.slice(a, b + 1)); } catch (e) {}
  if (!datos || !Array.isArray(datos.trades)) return json({ ok: false, error: "respuesta sin JSON", texto: texto.slice(0, 300) }, 502, h);
  return json({ ok: true, modelo: MODELO, uso: d.usage || null, ...datos }, 200, h);
}

export default {
  async scheduled(event, env, ctx) {
    const min = new Date(event.scheduledTime).getUTCMinutes();
    const flujos = ["ultima-hora.yml"];
    if (min < 15) flujos.push("noticias.yml");
    ctx.waitUntil(despertar(env, flujos));
  },

  async fetch(req, env) {
    const h = cors(req);
    if (req.method === "OPTIONS") return new Response(null, { headers: h });
    const url = new URL(req.url);
    if (url.pathname === "/leer-captura" && req.method === "POST") return leerCaptura(req, env, h);
    if (url.pathname !== "/actualizar") return json({ ok: true, info: "despertador del Diario" }, 200, h);
    if (!env.GH_TOKEN) return json({ ok: false, error: "falta GH_TOKEN" }, 500, h);
    // Freno: como mucho una vez cada 2 minutos (si no, cualquiera podría lanzar robots sin parar).
    const cache = caches.default;
    const llave = new Request("https://despertador.interno/ultimo");
    if (await cache.match(llave)) return json({ ok: true, reciente: true }, 200, h);
    await cache.put(llave, new Response("1", { headers: { "Cache-Control": "max-age=120" } }));
    const res = await despertar(env, ["ultima-hora.yml", "noticias.yml"]);
    const ok = Object.values(res).every(s => s === 204);
    return json({ ok, res }, ok ? 200 : 502, h);
  }
};
