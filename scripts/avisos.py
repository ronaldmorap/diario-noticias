"""Notificaciones push al móvil (Web Push) para el Diario de Disciplina.

Uso:
  python3 scripts/avisos.py ultima      -> avisa de las noticias de última hora nuevas (lee nuevas.json)
  python3 scripts/avisos.py prueba      -> aviso de prueba a todos los dispositivos (workflow aviso-prueba.yml)
  python3 scripts/avisos.py domingo     -> resumen de las noticias importantes de la semana que viene
  python3 scripts/avisos.py lunes       -> recordatorio del lunes por la mañana
  python3 scripts/avisos.py bienvenida  -> confirma a los dispositivos recién activados
  python3 scripts/avisos.py retiros     -> tras el cierre de NY: avisa si una cuenta fondeada ya puede pedir el retiro

Necesita el secreto FIREBASE_SA (la clave de la cuenta de servicio de Firebase, en JSON).
Sin él, no hace nada y sale sin error (secreto añadido el 23 nov 2026; primer móvil activado).
Los dispositivos se guardan en Firestore (colección pushSubs) desde la app; las claves VAPID en push/config
(se crean solas la primera vez).
"""
import os, sys, json, re, base64, datetime as dt
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Madrid")
ET = ZoneInfo("America/New_York")
DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
APP = "https://diario-de-trading-5675a.web.app/"


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class Firestore:
    def __init__(self, info):
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/datastore"])
        self.s = AuthorizedSession(creds)
        self.base = f"https://firestore.googleapis.com/v1/projects/{info['project_id']}/databases/(default)/documents"

    @staticmethod
    def _val(v):
        if isinstance(v, bool): return {"booleanValue": v}
        if isinstance(v, int): return {"integerValue": str(v)}
        if isinstance(v, float): return {"doubleValue": v}
        if isinstance(v, dict): return {"mapValue": {"fields": {k: Firestore._val(x) for k, x in v.items()}}}
        if v is None: return {"nullValue": None}
        return {"stringValue": str(v)}

    @staticmethod
    def _py(v):
        if "stringValue" in v: return v["stringValue"]
        if "integerValue" in v: return int(v["integerValue"])
        if "doubleValue" in v: return v["doubleValue"]
        if "booleanValue" in v: return v["booleanValue"]
        if "mapValue" in v: return {k: Firestore._py(x) for k, x in v["mapValue"].get("fields", {}).items()}
        return None

    def get(self, path):
        r = self.s.get(f"{self.base}/{path}")
        if r.status_code == 404: return None
        r.raise_for_status()
        return {k: self._py(v) for k, v in r.json().get("fields", {}).items()}

    def list(self, col):
        out, token = [], None
        while True:
            r = self.s.get(f"{self.base}/{col}", params={"pageSize": 300, **({"pageToken": token} if token else {})})
            if r.status_code == 404: return out
            r.raise_for_status()
            d = r.json()
            for doc in d.get("documents", []):
                out.append((doc["name"].rsplit("/", 1)[1], {k: self._py(v) for k, v in doc.get("fields", {}).items()}))
            token = d.get("nextPageToken")
            if not token: return out

    def set(self, path, data, merge_fields=None):
        params = [("updateMask.fieldPaths", f) for f in merge_fields] if merge_fields else None
        r = self.s.patch(f"{self.base}/{path}", params=params, json={"fields": {k: self._val(v) for k, v in data.items()}})
        r.raise_for_status()

    def delete(self, path):
        self.s.delete(f"{self.base}/{path}")


def vapid(fs):
    """Claves VAPID: se crean una vez y se guardan en Firestore (push/config). La app lee la pública de ahí."""
    cfg = fs.get("push/config")
    if cfg and cfg.get("publicKey") and cfg.get("privateKey"):
        return cfg
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    k = ec.generate_private_key(ec.SECP256R1())
    priv = b64u(k.private_numbers().private_value.to_bytes(32, "big"))
    pub = b64u(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    cfg = {"publicKey": pub, "privateKey": priv, "createdAt": dt.datetime.now(dt.timezone.utc).isoformat()}
    fs.set("push/config", cfg)
    print("Claves de notificaciones creadas")
    return cfg


def enviar(fs, cfg, titulo, cuerpo, url=APP + "#noticias", tag=None, solo=None):
    from pywebpush import webpush, WebPushException
    subs = fs.list("pushSubs")
    if solo is not None:
        subs = [s for s in subs if s[0] in solo]
    datos = json.dumps({"title": titulo, "body": cuerpo, "url": url, "tag": tag or titulo[:40]}, ensure_ascii=False)
    ok = 0
    for sid, s in subs:
        if not s.get("endpoint") or not isinstance(s.get("keys"), dict):
            continue
        try:
            webpush(subscription_info={"endpoint": s["endpoint"], "keys": s["keys"]}, data=datos,
                    vapid_private_key=cfg["privateKey"], vapid_claims={"sub": APP.rstrip("/")}, ttl=6 * 3600,
                    headers={"Urgency": "high"})   # sin esto Apple las trata como "normales" y puede retrasarlas o no mostrarlas
            ok += 1
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            if code in (404, 410):   # el dispositivo ya no existe (desinstalada o permiso quitado)
                fs.delete(f"pushSubs/{sid}")
                print("Dispositivo caducado, borrado")
            else:
                print("No se pudo enviar a un dispositivo:", code)
        except Exception as e:
            print("Error al enviar:", type(e).__name__)
    print(f"Enviado a {ok} dispositivo(s): {titulo}")
    return ok


# ---------------- contenido ----------------

def ultima(fs, cfg):
    try:
        nuevas = json.load(open("nuevas.json", encoding="utf-8"))
    except Exception:
        return
    if nuevas:
        # Aviso a las apps abiertas (PC, móvil…): escuchan este documento y recargan las noticias al momento
        try:
            fs.set("push/latest", {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "count": len(nuevas)})
        except Exception as e:
            print("No se pudo avisar a las apps abiertas:", type(e).__name__)
    ahora = dt.datetime.now(dt.timezone.utc)
    avisar = []
    for x in nuevas:
        try:
            t = dt.datetime.fromisoformat(x["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if ahora - t > dt.timedelta(hours=3):   # tras un parón largo no se avisan noticias viejas
            continue
        avisar.append((t, x))
    if not avisar:
        return
    avisar.sort(key=lambda a: a[0])
    linea = lambda t, x: f"{x.get('title_es') or x['title']} ({t.astimezone(TZ).strftime('%H:%M')})"
    if len(avisar) == 1:
        t, x = avisar[0]
        enviar(fs, cfg, "⚡ Última hora", linea(t, x), tag=f"ff{x.get('ff_id', '')}")
    else:
        # Varias a la vez (p. ej. ISM y JOLTS a las 16:00): una sola notificación con todas.
        # Dos avisos seguidos en el mismo segundo el iPhone a veces no los muestra.
        enviar(fs, cfg, f"⚡ Última hora ({len(avisar)})", "\n".join("• " + linea(t, x) for t, x in avisar),
               tag="ff" + "-".join(str(x.get("ff_id", "")) for _, x in avisar)[:60])


EXTRA = [(r"\bGDP\b", "PIB (GDP)"), (r"Unemployment Claims", "Peticiones de paro semanales"),
         (r"FOMC Member|Fed .*Speaks", "Fed: habla un miembro del FOMC")]

def es_titulo(t):
    pre = " (preliminar)" if re.match(r"Prelim", t) else " (final)" if re.match(r"Final", t) else ""
    for rx, es in EXTRA:
        if re.search(rx, t, re.I) and not re.search(r"^CPI|Payrolls|PCE|PPI", t):
            if rx == r"\bGDP\b": return es + pre
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        from historico import KEY
        for rx, es, _ in KEY:
            if re.search(rx, t, re.I):
                return es
    except Exception:
        pass
    return t


def semana(lunes):
    """Eventos importantes de lunes a viernes: datos rojos de EEUU, resultados de las grandes y salidas a bolsa."""
    viernes = lunes + dt.timedelta(days=4)
    ev = []
    try:
        ff = json.load(open("ff-semana.json", encoding="utf-8"))
    except Exception:
        ff = []
    vistos = set()
    for e in ff:
        if e.get("country") != "USD" or e.get("impact") not in ("High", "Holiday"):
            continue
        try:
            t = dt.datetime.fromisoformat(e["date"]).astimezone(TZ)
        except Exception:
            continue
        if not (lunes <= t.date() <= viernes):
            continue
        if e.get("impact") == "Holiday":
            k = (t.date(), "festivo")
            if k not in vistos:
                vistos.add(k); ev.append((t.date(), "~", "🇺🇸 Festivo en EEUU: bolsa cerrada o media sesión"))
            continue
        tit = es_titulo(e.get("title", ""))
        k = (t.date(), tit)
        if k in vistos: continue
        vistos.add(k)
        ev.append((t.date(), t.strftime("%H:%M"), tit))
    try:
        for r in json.load(open("resultados.json", encoding="utf-8")):
            d = dt.date.fromisoformat(r["date"])
            if lunes <= d <= viernes:
                cuando = "tras el cierre" if r.get("time") == "amc" else "antes de la apertura" if r.get("time") == "bmo" else ""
                ev.append((d, "~", f"Resultados de {r.get('name') or r.get('sym')}" + (f" ({cuando})" if cuando else "")))
    except Exception:
        pass
    try:
        for s in json.load(open("salidas.json", encoding="utf-8")):
            d = dt.date.fromisoformat(s["date"])
            if lunes <= d <= viernes:
                ev.append((d, "~", f"Sale a bolsa {s.get('name', '').replace(', PBC', '').replace(', Inc.', '')}"))
    except Exception:
        pass
    ev.sort(key=lambda x: (x[0], "99" if x[1] == "~" else x[1]))
    return ev, len(ff)


def cambio_hora(lunes):
    """Días (lun-vie) en que la apertura de NY (9:30 NY) no cae a las 15:30 de España por el cambio de hora."""
    out = []
    for i in range(5):
        d = lunes + dt.timedelta(days=i)
        ny = dt.datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET).astimezone(TZ)
        if ny.strftime("%H:%M") != "15:30":
            out.append((d, ny.strftime("%H:%M")))
    return out


def lineas(ev, hoy=None):
    out = []
    for d, h, t in ev:
        dia = "Hoy" if hoy and d == hoy else DIAS[d.weekday()]
        out.append(f"{dia}{'' if h == '~' else ' ' + h} · {t}")
    return out


def resumen(fs, cfg, cual):
    hoy = dt.datetime.now(TZ).date()
    lunes = hoy + dt.timedelta(days=(7 - hoy.weekday()) % 7) if cual == "domingo" else hoy - dt.timedelta(days=hoy.weekday())
    ev, total = semana(lunes)
    if total == 0:
        print("No hay calendario de la semana todavía; no se envía nada"); return
    n = len([x for x in ev if "Festivo" not in x[2]])
    if cual == "domingo":
        titulo = f"📅 Tu semana: {n} noticia{'s' if n != 1 else ''} importante{'s' if n != 1 else ''}" if n else "📅 Semana tranquila"
    else:
        titulo = f"☀️ Buenos días · Esta semana: {n} noticia{'s' if n != 1 else ''} importante{'s' if n != 1 else ''}" if n else "☀️ Buenos días · Semana sin noticias rojas"
    cuerpo = "\n".join(lineas(ev, hoy if cual == "lunes" else None)) if ev else "No hay datos rojos de EEUU ni resultados grandes. Aun así, revisa la app."
    ch = cambio_hora(lunes)
    if ch:
        dias = DIAS[ch[0][0].weekday()] + (f"–{DIAS[ch[-1][0].weekday()]}" if len(ch) > 1 else "")
        cuerpo = f"⏰ Cambio de hora: apertura de NY a las {ch[0][1]} ({dias})\n" + cuerpo
    enviar(fs, cfg, titulo, cuerpo, tag=f"semana-{lunes.isoformat()}-{cual}")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def retiros(fs, cfg, forzar=False):
    """Una vez al día, después del cierre de Nueva York: si una cuenta fondeada ya cumple lo que pide la empresa
    (días válidos y/o beneficio desde el último retiro), avisa al móvil. Solo una vez por cada retiro."""
    ahora = dt.datetime.now(ET)
    if not forzar and not (ahora.hour == 17 and 15 <= ahora.minute < 30):
        return
    hoy = dt.datetime.now(TZ).date().isoformat()
    codes = {u.get("workspaceCode") for _, u in fs.list("users") if u.get("workspaceCode")}
    hechos = fs.get("push/retiros") or {}
    for code in codes:
        base = f"workspaces/{code}"
        cuentas = fs.list(f"{base}/accounts")
        if not any((a.get("status") or "") == "funded" for _, a in cuentas):
            continue
        entradas = [e for _, e in fs.list(f"{base}/entries")]
        movs = [m for _, m in fs.list(f"{base}/funding")]
        for aid, a in cuentas:
            if (a.get("status") or "") != "funded":
                continue
            p = a.get("funded") or {}
            min_dias, min_dia, objetivo = _num(p.get("minDays")), _num(p.get("minDayProfit")), _num(p.get("payoutTarget"))
            if not min_dias and not objetivo:
                continue
            inicio = p.get("startDate") or (dt.datetime.fromtimestamp(_num(a.get("createdAt")) / 1000, TZ).date().isoformat() if a.get("createdAt") else "0000-00-00")
            ult = max([m.get("date") or "" for m in movs if m.get("kind") == "payout" and m.get("accountId") == aid and (m.get("date") or "") >= inicio] or [""]) or None
            desde = (dt.date.fromisoformat(ult) + dt.timedelta(days=1)).isoformat() if ult else inicio
            por_dia = {}
            for e in entradas:
                if e.get("account") != aid or e.get("exitType") == "open" or e.get("pnl") in (None, ""):
                    continue
                d = e.get("date") or ""
                if d < desde or d > hoy:
                    continue
                por_dia[d] = por_dia.get(d, 0) + _num(e.get("pnl"))
            total = sum(por_dia.values())
            validos = sum(1 for v in por_dia.values() if v >= min_dia) if min_dia else len(por_dia)
            listo = total > 0 and (not min_dias or validos >= min_dias) and (not objetivo or total >= objetivo)
            clave = re.sub(r"[^A-Za-z0-9_]", "", f"{aid}_{ult or inicio}")
            if not listo or hechos.get(clave):
                continue
            nombre = a.get("name") or "Tu cuenta fondeada"
            detalle = []
            if min_dias: detalle.append(f"{validos} días válidos de {int(min_dias)}")
            detalle.append(f"+{total:,.0f} €".replace(",", "."))
            if enviar(fs, cfg, "💸 Ya puedes pedir el retiro", f"{nombre}: {' · '.join(detalle)}. Pídelo y apúntalo en Fondeo.",
                      url=APP + "#cuentas", tag="retiro-" + clave[:30]):
                fs.set("push/retiros", {clave: True}, merge_fields=[clave])
                hechos[clave] = True


def bienvenida(fs, cfg):
    nuevos = [sid for sid, s in fs.list("pushSubs") if not s.get("welcomed")]
    for sid in nuevos:
        if enviar(fs, cfg, "✅ Notificaciones activadas", "Te avisaré de las noticias de última hora, el domingo de la semana que viene y el lunes por la mañana.", solo={sid}):
            fs.set(f"pushSubs/{sid}", {"welcomed": True}, merge_fields=["welcomed"])


def prueba(fs, cfg):
    """Aviso de prueba a todos los dispositivos, con el mismo formato que una última hora doble."""
    hora = dt.datetime.now(TZ).strftime("%H:%M")
    enviar(fs, cfg, "⚡ Última hora (2) · PRUEBA",
           f"• Esto es una prueba: si lo ves en el PC y en el móvil, los avisos funcionan ({hora})\n• Así llegan juntas varias noticias a la vez ({hora})",
           tag="prueba-" + hora)


def main():
    que = sys.argv[1] if len(sys.argv) > 1 else ""
    raw = os.environ.get("FIREBASE_SA", "").strip()
    if not raw:
        print("Sin la clave FIREBASE_SA todavía: no se envían notificaciones"); return
    try:
        fs = Firestore(json.loads(raw))
        cfg = vapid(fs)
        if que == "ultima": ultima(fs, cfg)
        elif que in ("domingo", "lunes"): resumen(fs, cfg, que)
        elif que == "bienvenida": bienvenida(fs, cfg)
        elif que == "prueba": prueba(fs, cfg)
        elif que == "retiros": retiros(fs, cfg, forzar=os.environ.get("FORZAR") == "1")
        else: print("Uso: avisos.py ultima|domingo|lunes|bienvenida|retiros|prueba")
    except Exception as e:
        # No se imprime el detalle completo: el repo es público
        print("Error en las notificaciones:", type(e).__name__, str(e)[:200])
        sys.exit(1)


if __name__ == "__main__":
    main()
