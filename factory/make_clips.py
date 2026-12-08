"""Fabrica Sidekick v4.

1. Busca los clips mas vistos de GTA de cada streamer (Twitch).
2. Los pasa a vertical: camara del streamer arriba, juego abajo.
3. Separa las dos "voces": lo que dice el streamer (arriba) y lo que dicen los
   personajes del juego (abajo, leido de los subtitulos del propio juego).
4. Subtitulos con la palabra actual resaltada en morado, en ingles y/o espanol.
5. Publica la galeria y prepara la lista de aprobacion del dia.
v4: filtro de desnudos (NudeNet), juez con IA (Gemini mira el clip: que tan gracioso es,
    si se entiende, titulo que describe lo que pasa y recorte de la mejor parte),
    clips de 20 s o mas y mejor calidad de imagen.
"""
import datetime
import difflib
import html
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import sys
import time
import urllib.error
import urllib.request

import cv2
import numpy as np

ROOT = pathlib.Path(__file__).parent
SITE = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "site")
CFG = json.loads((ROOT / "streamers.json").read_text())
if os.environ.get("RESERVA_MAXIMA") == "si":  # interruptor de Studio: mas clips por corrida mientras hay tokens de IA (el tiempo tope sigue mandando)
    CFG["daily"] = {g: int(n) * 2 for g, n in CFG["daily"].items()}
    CFG["historias"] = int(CFG.get("historias", 3)) * 2
    CFG["experimentos"] = int(CFG.get("experimentos", 2)) * 2
    CFG["max_per_streamer"] = int(CFG.get("max_per_streamer", 3)) + 2
if os.environ.get("CLIPS_POR_DIA", "").isdigit():  # 8-dic · «Producir por día» del Plan de Studio (clips por canal)
    CFG["daily"] = {g: int(os.environ["CLIPS_POR_DIA"]) * (2 if os.environ.get("RESERVA_MAXIMA") == "si" else 1) for g in CFG["daily"]}
REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")
RAW = f"https://raw.githubusercontent.com/{REPO}/gh-pages"
PAGES = f"https://{REPO.split('/')[0]}.github.io/{REPO.split('/')[1]}"  # se ve en el navegador
VIDEOS = os.environ.get("R2_PUBLIC", "https://clips.kreskopartners.com").rstrip("/") + "/clips"  # los videos viven en R2 (almacen.py)
RANGE = os.environ.get("RANGE", "24hr") or "24hr"
PERIOD = {"24hr": "LAST_DAY", "7d": "LAST_WEEK", "30d": "LAST_MONTH"}.get(RANGE, "LAST_DAY")
KEEP_DAYS = 40  # dias que se listan en la galeria (solo fotos y listas: livianos). La reserva de videos esta en R2 (ver reserva.py)
# DIA_FORZADO: al seguir lo de una corrida que fallo, se trabaja en SU dia (aunque ya sea otro dia en UTC)
TODAY = os.environ.get("DIA_FORZADO") or datetime.datetime.utcnow().strftime("%Y-%m-%d")
DAY = SITE / "clips" / TODAY
WORK = pathlib.Path("work")
W, H, HALF = 1080, 1920, 960
MIN_SECONDS = int(os.environ.get("MIN_SECONDS", "20"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
JUDGE_MINUTES = float(os.environ.get("JUDGE_MINUTES", "40"))  # tiempo maximo del juez por grupo
FONT = "DejaVu Sans"
PURPLE = "&H00FF4DC0&"  # morado brillante (#C04DFF en BGR)
BLOCKED = ["steamy", "sneaky pic", "nsfw", "nude", "naked", "sex", "boob", "thirst", "18+", "gyatt",
           "drunk", "drugs", "weed", "high", "racist", "n word", "slur", "fight irl", "gg ban", "kill myself"]
CHANNELS = {"en": "daily", "es": "diario"}
GQL_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
START = time.time()
DEADLINE = float(os.environ.get("DEADLINE_MINUTES", "150")) * 60  # pasado este tiempo se deja de fabricar y se publica lo hecho
# "historias": se va a la grabacion del directo y se toma lo que paso antes y despues del clip
HIST_BEFORE, HIST_AFTER = 240, 60   # segundos antes y despues del momento recortado
HIST_MIN, HIST_MAX = 50, 172        # duracion de una historia (YouTube Shorts admite hasta 3 min)


def run(cmd, timeout=1800):
    print("+", " ".join(map(str, cmd))[:400], flush=True)
    subprocess.run(list(map(str, cmd)), check=True, timeout=timeout)  # con limite: una descarga colgada no frena toda la fabrica


def ytdlp_json(args):
    try:
        r = subprocess.run(["yt-dlp", *args], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        print("yt-dlp tardo demasiado:", " ".join(args)[-120:], flush=True)
        return None
    if r.returncode:
        print(r.stderr[-1500:])
        return None
    return json.loads(r.stdout)


# ---------------- 1. buscar clips de GTA ----------------
def gql_clips(login):
    base = "id slug title viewCount durationSeconds url game{name} language"
    for extra in (" videoOffsetSeconds video{id}", ""):  # con la posicion dentro del directo; si Twitch falla, sin ella
        q = ("query($l:String!){user(login:$l){clips(first:60,criteria:{period:%s,sort:VIEWS_DESC})"
             "{edges{node{%s}}}}}" % (PERIOD, base + extra))
        req = urllib.request.Request("https://gql.twitch.tv/gql", method="POST",
                                     data=json.dumps({"query": q, "variables": {"l": login}}).encode(),
                                     headers={"Client-Id": GQL_ID, "Content-Type": "application/json"})
        try:
            data = json.loads(urllib.request.urlopen(req, timeout=30).read())
            edges = data["data"]["user"]["clips"]["edges"]
            return [e["node"] for e in edges]
        except Exception as e:
            print("gql fallo", login, e)
    return None


# YouTube bloquea a veces las descargas desde servidores: se prueban varios "clientes" de YouTube
YT_ARGS = ["--extractor-args", "youtube:player_client=default,tv,web_safari,mweb", "--retries", "3", "--sleep-requests", "1"]


def yt_candidates(st):
    """Videos/directos recientes de GTA en YouTube: se toman los picos de 'lo mas repetido' (heatmap)."""
    out = []
    for tab in ("streams", "videos"):
        lst = ytdlp_json([*YT_ARGS, "--flat-playlist", "-J", "--playlist-end", "5",
                          f"https://www.youtube.com/{st['youtube']}/{tab}"]) or {}
        for e in lst.get("entries") or []:
            if not re.search(r"gta|grand theft", (e.get("title") or ""), re.I):
                continue
            info = ytdlp_json([*YT_ARGS, "-J", "--no-warnings", f"https://www.youtube.com/watch?v={e['id']}"]) or {}
            day = info.get("upload_date") or info.get("release_date") or ""
            if day and day < (datetime.date.today() - datetime.timedelta(days=3)).strftime("%Y%m%d"):
                continue
            heat = sorted(info.get("heatmap") or [], key=lambda h: -(h.get("value") or 0))
            dur, picks = info.get("duration") or 0, []
            for h in heat:
                mid = (h["start_time"] + h["end_time"]) / 2
                if mid < 90 or any(abs(mid - p) < 120 for p in picks):
                    continue  # se salta la intro y momentos pegados
                picks.append(mid)
                a, b = max(mid - 120, 0), min(mid + 45, dur or mid + 45)  # el pico suele ser el remate: se toman 2 min antes para que entre el planteamiento; la IA elige inicio y fin
                out.append({"id": f"yt{e['id']}{int(a)}", "title": info.get("title") or "",
                            "views": int((info.get("view_count") or 0) * (h.get("value") or 0.5)),
                            "seconds": b - a, "section": [a, b], "url": f"https://www.youtube.com/watch?v={e['id']}",
                            "game": "Grand Theft Auto VI", "yt": True, "tipo": "historia"})
                if len(picks) >= 2:
                    break
    print("youtube", st["name"], len(out), "momentos", flush=True)
    return out


def download(c, raw):
    if c.get("vod"):  # trozo de la grabacion del directo en Twitch
        a, b = c["section"]
        run(["yt-dlp", "-q", "--socket-timeout", "30", "--retries", "2", "-f", "best[height<=1080]/best",
             "--download-sections", f"*{a:.0f}-{b:.0f}", "-o", raw, c["url"]], timeout=480)
    elif c.get("section"):
        a, b = c["section"]
        run(["yt-dlp", *YT_ARGS, "-q", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
             "--download-sections", f"*{a:.0f}-{b:.0f}", "--force-keyframes-at-cuts", "-o", raw, c["url"]])
    else:
        run(["yt-dlp", "-q", "-f", "best[height<=1080]/best", "-o", raw, c["url"]])


def candidates(st):
    yt = []
    if st.get("youtube") and CFG.get("usar_youtube"):  # YouTube bloquea las descargas desde la nube: apagado salvo que se encienda en streamers.json
        try:
            yt = yt_candidates(st)
        except Exception as e:
            print("youtube fallo", st["name"], e, flush=True)
    if st.get("only_youtube"):
        return yt
    return yt + candidates_twitch(st)


def candidates_twitch(st):
    nodes = gql_clips(st["login"])
    out = []
    if nodes is None:  # respaldo sin filtro de juego
        data = ytdlp_json(["--flat-playlist", "-J",
                           f"https://www.twitch.tv/{st['login']}/clips?filter=clips&range={RANGE}"]) or {}
        for e in data.get("entries", []):
            out.append({"id": str(e.get("id")), "title": e.get("title") or "", "views": e.get("view_count") or 0,
                        "url": e.get("url"), "game": "?"})
        return out
    for n in nodes:
        game = ((n.get("game") or {}).get("name") or "")
        if "grand theft auto" not in game.lower():
            continue
        if (n.get("durationSeconds") or 0) < MIN_SECONDS:
            continue  # los clips muy cortos no tienen contexto
        base = {"id": n["id"], "title": n.get("title") or "", "views": n.get("viewCount") or 0,
                "seconds": n.get("durationSeconds") or 0,
                "url": n.get("url") or f"https://clips.twitch.tv/{n['slug']}", "game": game}
        out.append(base)
        vod, off = (n.get("video") or {}).get("id"), n.get("videoOffsetSeconds")
        if vod and off is not None:  # misma jugada, pero con su contexto: la "historia"
            a = max(off - HIST_BEFORE, 0)
            b = off + base["seconds"] + HIST_AFTER
            out.append({**base, "id": "h" + str(n["id"]), "base": n["id"], "vod": True, "tipo": "historia",
                        "url": f"https://www.twitch.tv/videos/{vod}", "section": [a, b], "seconds": b - a,
                        "peak": [off - a, off - a + base["seconds"]]})
    return out


# ---------------- 1b. filtros: desnudos y juez con IA ----------------
_NUDE = None
NUDE_HARD = {"FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED", "ANUS_EXPOSED"}
NUDE_SOFT = {"FEMALE_BREAST_EXPOSED", "BUTTOCKS_EXPOSED"}


def nudity(path, frames=16):
    """Revisa 16 fotos del clip. Descarta desnudos explicitos (no es ultra estricto:
    un poco de piel o ropa de playa pasa; pechos/trasero expuestos en varias fotos no)."""
    global _NUDE
    try:
        if _NUDE is None:
            from nudenet import NudeDetector
            _NUDE = NudeDetector()
    except Exception as e:
        print("nudenet no disponible", e)
        return False, "sin-revisar"
    cap = cv2.VideoCapture(str(path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    hard, soft = 0, 0
    for i in range(frames):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * (i + 0.5) / frames))
        ok, fr = cap.read()
        if not ok:
            continue
        WORK.mkdir(exist_ok=True)
        tmp = WORK / "nude.jpg"
        cv2.imwrite(str(tmp), fr)
        try:
            found = {d["class"] for d in _NUDE.detect(str(tmp)) if d["score"] >= (0.5 if d["class"] in NUDE_HARD else 0.6)}
        except Exception as e:
            print("nudenet error", e)
            continue
        hard += bool(found & NUDE_HARD)
        soft += bool(found & NUDE_SOFT)
    cap.release()
    bad = hard >= 1 or soft >= 3
    return bad, f"explicito={hard} piel={soft}"


JUDGE_PROMPT = """Eres editor de un canal de YouTube Shorts de momentos de streamers jugando GTA (modelo a imitar: canales como "Clips out of context", con millones de vistas).
LO QUE MAS FUNCIONA: el streamer HABLANDO y contando algo (una anecdota personal, una noticia, su opinion, una respuesta a un viewer, un enfado con el chat, un momento tierno o de pareja) con el juego de fondo, con principio y final claros. Un fail del juego sin reaccion hablada vale poco. Descarta lo que solo se entiende si viste el directo.
Te paso {n} fotos del clip de {name} (en orden, una cada {step:.1f} s), el titulo original del clip ("{title}")
y la transcripcion del audio con tiempos en segundos:
{transcript}
{extra}
Responde SOLO un JSON:
{{
 "que_pasa": "una frase concreta de lo que ocurre (quien hace que y por que es gracioso)",
 "gracioso": 1-10 (que tan entretenido es: divertido, sorprendente, tierno o polemico, para alguien que no conoce el stream; una buena historia contada por el streamer cuenta como alto),
 "historia_completa": true/false (tiene planteamiento y remate dentro del clip),
 "contexto": 1-10 (se entiende lo que pasa sin haber visto el directo),
 "desnudos": "ninguno" | "leve" | "explicito" (pechos, genitales o sexo visibles = explicito; ropa interior o escenas sugerentes = leve),
 "apto_monetizar": true/false (false SOLO si hay desnudos explicitos, sexo mostrado o descrito con detalle, o insultos de odio; la violencia, disparos y peleas DEL JUEGO GTA, groserias normales, gimnasio, ropa ajustada o bromas leves SI son aptos -> true; ante la duda, true),
 "inicio": segundo donde EMPIEZA LA SITUACION (el planteamiento: cuando se presenta que esta pasando o que le dicen), aunque sea 30-90 s antes del remate; nunca empieces en medio de una frase ni justo en el chiste,
 "fin": segundo donde termina (justo despues del remate y la reaccion); ideal 45-120 s en total,
 "cortes": null, o una lista de 2 a 5 tramos [[inicio, fin], [inicio, fin]] en orden, SOLO cuando el material es largo y tiene tiempos muertos: los tramos que, pegados, cuentan la historia completa (la pregunta o planteamiento, la preparacion, lo que pasa y la reaccion final) saltando lo que sobra; cada tramo de 5 s o mas y cortado en pausas; total entre 45 y 150 s,
 "experimento": true/false (true si el streamer prueba algo a proposito para ver que pasa en el juego: soltar un animal, provocar a la policia, llevar algo al limite; tambien si muestra un secreto, un misterio, el limite del mapa, un detalle curioso del juego o lo compara con otro GTA. Si es true, los titulos copian el molde del canal gta2025 (millones de vistas por Short): en minusculas, empiezan con 'si...', 'nunca...', 'sera posible...' o 'que pasa si...', cuentan la prueba SIN decir el resultado y terminan con 'en GTA 6', ej: 'si caemos sobre el cableado electrico en GTA 6', 'nunca subas a este faro a las 2 de la mañana en GTA 6', 'sera posible escapar del npc inmortal en GTA 6', 'que pasa si sueltas un tigre en la playa de GTA 6'; en ingles: 'what happens if you fall on the power lines in GTA 6', 'never climb this lighthouse at 2 AM in GTA 6'),
 "titulo_en": "titulo en ingles, max 70 caracteres, estilo misterio SIN revelar el final: [Streamer] + quien/que le dijo o le paso + 'this...', ej: 'Kai Cenat's chat asked him to do this...', 'Lacy got a call from Rockstar about this...'; 1-2 emojis de emocion al final, sin hashtags",
 "titulo_es": "lo mismo en espanol natural, molde '[Streamer] + le ha pedido/le ha pasado/le dijo + esto...', ej: 'Silvia le ha pedido a Vegetta que hiciera esto...😊💜', 'IlloJuan le responde de forma epica a un viewer que le dijo esto...'",
 "titulo2_en": "segundo titulo en ingles, estilo DIRECTO (max 55 caracteres, sin emojis ni puntos suspensivos): nombre del streamer + verbo + UNA palabra clave en MAYUSCULAS + 'in GTA 6', ej: 'CaseOh DESTROYS his clean car in GTA 6', 'Kai Cenat gives his HONEST opinion on GTA 6'",
 "titulo2_es": "lo mismo en espanol, ej: 'AURON compra GTA 6 para regalar', 'Vegetta va al TACON en GTA 6', 'Lo mas CRITICABLE de GTA 6 segun Vegetta'",
 "angulo": "opinion" | "algo_inesperado" | "reaccion" | "curiosidad_del_juego" | "fail" | "drama" | "otro" (opinion = el streamer opina, critica o compara el juego u otro tema; algo_inesperado = hace dentro del juego algo que nadie esperaba; curiosidad_del_juego = muestra algo sorprendente que se puede hacer en GTA 6),
 "gancho_en": "SIEMPRE: una frase de CONTEXTO (max 60 caracteres) que se muestra arriba los primeros 4 segundos y explica la situacion a alguien que no vio el directo, sin contar el final, ej: 'His chat dared him to rob a bank with a knife', 'His girlfriend is watching his stream right now'",
 "gancho_es": "lo mismo en espanol natural (max 60 caracteres), ej: 'Vegetta esta en un yate grabando con influencers', 'El chat le reto a robar un banco con un cuchillo'",
 "idea_tendencia": numero de la idea en tendencia que este clip cumple (o null si ninguna)
}}
Malo: "IlloJuan en GTA 6" o titulos que cuentan el final ("X muere", "X choca").
Si el clip muestra una mecanica curiosa del juego, usa el formato pregunta: "GTA 6: ¿qué pasa si le das tu arma al cajero?" (formato viral en otros canales).
{tendencias}{receta}"""

AI = {"calls": 0, "fails": 0, "off": False, "gemini_models": None}
AI_MAX_CALLS = int(os.environ.get("AI_MAX_CALLS", "70"))  # tope de consultas por corrida (cuida el cupo y los $)
AI_ORDER = [x for x in os.environ.get("AI_ORDER", "claude,gemini").split(",") if x]  # Claude primero (preciso), Gemini gratis de respaldo
RECETA_FILE = ROOT / "receta.json"
RECETA = json.loads(RECETA_FILE.read_text()) if RECETA_FILE.exists() else {}


def receta_text():
    """Lo que la fabrica ya aprendio de las vistas reales (lo actualiza factory/aprender.py)."""
    parts = []
    if RECETA.get("lecciones"):
        parts.append("Lo que mejor funciona en nuestros canales (datos reales de vistas):\n- " + "\n- ".join(RECETA["lecciones"][:12]))
    if RECETA.get("evitar"):
        parts.append("Evitar:\n- " + "\n- ".join(RECETA["evitar"][:8]))
    return ("\n" + "\n".join(parts)) if parts else ""


TEND_FILE = ROOT / "tendencias.json"
TEND = json.loads(TEND_FILE.read_text()) if TEND_FILE.exists() else {}


def tendencias_text():
    ideas = TEND.get("ideas") or []
    if not ideas:
        return ""
    lines = [f"{i}. {d.get('idea')} (titulo modelo: {d.get('titulo_modelo_es') or d.get('titulo_modelo_en')})"
             for i, d in enumerate(ideas[:8], 1)]
    return ("Ideas que se estan volviendo virales esta semana (si el clip cumple una, usa ese gancho en el titulo, "
            "con palabras propias):\n" + "\n".join(lines) + "\n")


def trend_hit(c, words):
    """Coincidencia rapida por palabras clave, para priorizar que clips revisa la IA."""
    text = ((c.get("title") or "") + " " + " ".join(w["word"] for w in (words or []))).lower()
    return any(k.lower() in text for d in (TEND.get("ideas") or []) for k in (d.get("buscar") or []) if len(k) > 3)


def streamer_weight(login):
    return float((RECETA.get("peso_streamer") or {}).get(login, 1.0))
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()  # opcion B: Claude (si algun dia se agrega la clave)
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")


def clip_frames(path, n=8, width=512):
    """Fotos chicas del clip para que la IA 'vea' sin gastar tanto como un video entero."""
    cap = cv2.VideoCapture(str(path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    out = []
    for i in range(n):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * (i + 0.5) / n))
        ok, fr = cap.read()
        if not ok:
            continue
        h, w = fr.shape[:2]
        fr = cv2.resize(fr, (width, int(h * width / w)))
        out.append(cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes())
    cap.release()
    return out, (total / fps) / max(n, 1)


def transcript_text(words, maxlen=2500):
    lines, cur, t0 = [], [], None
    for w in words:
        if t0 is None:
            t0 = w["start"]
        cur.append(w["word"])
        if len(cur) >= 12 or w["word"].endswith((".", "?", "!")):
            lines.append(f"[{t0:.1f}] " + " ".join(cur))
            cur, t0 = [], None
    if cur:
        lines.append(f"[{t0:.1f}] " + " ".join(cur))
    return "\n".join(lines)[:maxlen] or "(sin dialogo)"


def _parse(txt):
    txt = (txt or "").strip()
    if txt.startswith(chr(96) * 3):  # respuesta envuelta en bloque de codigo
        txt = txt.strip(chr(96)).split("\n", 1)[-1]
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j < i:
        raise ValueError(f"la respuesta no trae un JSON completo (¿se corto?): {txt[:200]!r}")
    out = json.loads(txt[i:j + 1])
    return out[0] if isinstance(out, list) else out


def _gemini_models(client):
    if AI["gemini_models"] is None:
        env = [m for m in os.environ.get("GEMINI_MODELS", "").split(",") if m]
        found = []
        try:
            for m in client.models.list():
                name = m.name.split("/")[-1]
                if "flash" in name and not any(k in name for k in ("image", "tts", "live", "audio", "embed", "preview-tts")):
                    found.append(name)
        except Exception as e:
            print("no se pudo listar modelos de gemini", e, flush=True)
        def ver(n):
            nums = re.findall(r"\d+(?:\.\d+)?", n)
            return float(nums[0]) if nums else 0
        found.sort(key=lambda n: (-ver(n), "lite" in n, "preview" in n, len(n)))
        AI["gemini_models"] = (env or found[:3] or ["gemini-3.8-flash"])
        print("modelos de gemini a usar:", AI["gemini_models"], flush=True)
    return AI["gemini_models"]


def _ask_gemini(frames, prompt):
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=GEMINI_KEY, http_options=types.HttpOptions(timeout=120000))
    parts = [types.Part.from_bytes(data=f, mime_type="image/jpeg") for f in frames] + [prompt]
    last = None
    for model in _gemini_models(client):
        for attempt in range(2):
            try:
                r = client.models.generate_content(
                    model=model, contents=parts,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.4))
                out = _parse(r.text)
                out["modelo"] = model
                return out
            except Exception as e:
                last, msg = e, str(e)
                print("gemini", model, "fallo:", msg[:160], flush=True)
                if "503" in msg or "UNAVAILABLE" in msg:
                    time.sleep(10)
                    continue
                break  # 404 (modelo no existe) o 429 (sin cupo): probar el siguiente modelo
    raise RuntimeError(str(last)[:300])


def _ask_claude(frames, prompt):
    import base64
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.b64encode(f).decode()}} for f in frames]
    content.append({"type": "text", "text": prompt})
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", method="POST",
        data=json.dumps({"model": CLAUDE_MODEL, "max_tokens": 8000,
                         "messages": [{"role": "user", "content": content}]}).encode(),
        headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    r = claude_request(req)
    out = _parse("".join(b.get("text", "") for b in r.get("content", [])))
    out["modelo"] = CLAUDE_MODEL
    return out


def claude_request(req):
    """Llama a la API de Claude y deja en el registro el motivo exacto si algo sale mal."""
    try:
        resp = urllib.request.urlopen(req, timeout=240)
        raw = resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()[:400]
        raise RuntimeError(f"Claude HTTP {e.code}: {body!r}")
    try:
        r = json.loads(raw)
    except Exception:
        raise RuntimeError(f"Claude respondio algo que no es JSON (status {resp.status}): {raw[:300]!r}")
    if not any(b.get("text") for b in r.get("content", [])):
        raise RuntimeError(f"Claude respondio sin texto: {json.dumps(r)[:300]}")
    return r


def ai_judge(path, st, c, words):
    """La IA (Gemini gratis; Claude como opcion B) mira fotos del clip + lee lo que se dice
    y decide si vale la pena, la mejor parte y el titulo. Si no hay cupo, la fabrica sigue sin IA."""
    if AI["off"] or not (GEMINI_KEY or ANTHROPIC_KEY):
        return None
    if AI["calls"] >= AI_MAX_CALLS:
        if not AI.get("cap_msg"):
            print("tope de consultas a la IA alcanzado; el resto se elige por vistas", flush=True)
            AI["cap_msg"] = True
        return None
    hist = bool(c.get("vod"))
    frames, step = clip_frames(path, n=12 if hist else 8)
    extra = ""
    if hist:
        p0, p1 = c["peak"]
        extra = (f"\nOJO: ESTE MATERIAL ES UNA VENTANA LARGA DEL DIRECTO (unos {(c.get('seconds') or 300) / 60:.0f} minutos), no un clip. "
                 f"El momento que los espectadores recortaron esta entre los segundos {p0:.0f} y {p1:.0f}. "
                 "Tu trabajo es encontrar LA HISTORIA COMPLETA que lleva a ese momento: 'inicio' = cuando empieza el tema o la situacion "
                 "(puede ser 1-3 minutos antes del momento), 'fin' = despues de la reaccion final, cuando el tema se cierra. "
                 "DURACION OBLIGATORIA: entre 60 y 170 segundos. Debe entenderse sola de principio a fin, como un mini video, "
                 "sin empezar ni terminar a mitad de una idea. Si en la ventana no hay una historia que se entienda sola, pon historia_completa=false.\n")
    prompt = JUDGE_PROMPT.format(n=len(frames), step=step, name=st["name"], receta=receta_text(), tendencias=tendencias_text(),
                                 title=(c.get("title") or "").replace('"', "'"), extra=extra,
                                 transcript=transcript_text(words, 20000 if c.get("section") else 2500))
    AI["calls"] += 1
    providers = {"gemini": (_ask_gemini, GEMINI_KEY), "claude": (_ask_claude, ANTHROPIC_KEY)}
    for name in AI_ORDER:
        fn, ok = providers.get(name, (None, None))
        if not ok:
            continue
        try:
            out = fn(frames, prompt)
            AI["fails"] = 0
            return out
        except Exception as e:
            print("IA", name, "no respondio:", str(e)[:200], flush=True)
    AI["fails"] += 1
    if AI["fails"] >= 3:
        AI["off"] = True
        print("la IA fallo 3 veces seguidas (sin cupo o saturada): se apaga por hoy", flush=True)
    return None


def snap_cut(words, a, b, total):
    """Mueve el inicio y el final a pausas del habla, para no cortar a mitad de una frase."""
    starts = [w["start"] for i, w in enumerate(words) if i == 0 or w["start"] - words[i - 1]["end"] >= 0.45]
    ends = [w["end"] for i, w in enumerate(words) if i == len(words) - 1 or words[i + 1]["start"] - w["end"] >= 0.45]
    sa = [s for s in starts if a - 5 <= s <= a + 1.5]
    if sa:
        a = min(sa, key=lambda s: abs(s - a))
    eb = [e for e in ends if b - 1.5 <= e <= b + 6]
    if eb:
        b = min(eb)
    return max(a, 0.0), min(b, total)


def plan_cut(c, j, words):
    """Decide donde empieza y termina el clip. Devuelve [inicio, fin] o None."""
    total = float(c.get("seconds") or 60)
    try:
        a, b = float(j.get("inicio") or 0), float(j.get("fin") or 0)
    except Exception:
        return None
    if b <= a:
        return None
    hist = bool(c.get("vod"))
    if hist:  # la historia tiene que contener el momento que la gente recorto
        p0, p1 = c["peak"]
        a, b = min(a, max(p0 - 3, 0)), max(b, p1 + 2)
    if b - a < MIN_SECONDS * 0.8:
        return None
    a, b = snap_cut(words, a, b, total)
    if hist:
        a = max(a, b - HIST_MAX)
        if b - a < HIST_MIN:
            return None
    return [round(a, 2), round(b, 2)]


def plan_cuts(c, j, words):
    """Varios tramos que, unidos, cuentan la historia saltando los tiempos muertos. Devuelve [[a, b], ...] o None."""
    total = float(c.get("seconds") or 60)
    segs = []
    try:
        for a, b in (j.get("cortes") or []):
            a, b = snap_cut(words, float(a), float(b), total)
            if b - a >= 4:
                segs.append([round(a, 2), round(b, 2)])
    except Exception:
        return None
    segs.sort()
    out = []
    for a, b in segs:  # sin solaparse
        if out and a < out[-1][1] + 1.0:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    dur = sum(b - a for a, b in out)
    if not 2 <= len(out) <= 5 or dur < 40 or dur > HIST_MAX:
        return None
    if c.get("vod"):  # tiene que incluir el momento que la gente recorto
        p0, p1 = c["peak"]
        if not any(a < p1 and b > p0 for a, b in out):
            return None
    return out


def trim(src, start, end, dst):
    run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", src,
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-c:a", "aac", "-b:a", "192k", dst])  # archivo intermedio: rapido


def trim_multi(src, segs, dst):
    """Recorta varios tramos y los pega uno tras otro (historia con cortes)."""
    parts = []
    for i, (a, b) in enumerate(segs):
        p = pathlib.Path(f"{dst}.p{i}.mp4")
        trim(src, max(a - 0.2, 0), b + 0.3, p)
        parts.append(p)
    lst = pathlib.Path(f"{dst}.txt")
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", dst])


def clean_title(t, st, lang):
    t = re.sub(r"[#]\w+", "", t or "").strip(" -|\"'")
    if not t:
        return None
    tag = st["hashtags"][0]
    return (t[:90] + f" {tag} #gta #gta6").strip()


# ---------------- 2. camara del streamer ----------------
def save_frame(path, dst):
    cap = cv2.VideoCapture(str(path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    cap.set(cv2.CAP_PROP_POS_FRAMES, n // 2)
    ok, frame = cap.read()
    cap.release()
    if ok:
        cv2.imwrite(str(dst), cv2.resize(frame, (960, 540)), [cv2.IMWRITE_JPEG_QUALITY, 80])


def find_cam(path, fixed=None):
    """La camara del streamer es la cara que NO se mueve; los personajes del juego si."""
    cap = cv2.VideoCapture(str(path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    vw, vh = cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
    if fixed:
        cap.release()
        fx, fy, fw_, fh_ = fixed
        cx, cy, fw = (fx + fw_ / 2) * vw, (fy + fh_ / 2) * vh, fw_ * vw / 4.5
    else:
        casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        if casc.empty():
            return None, vw, vh
        dets, frames = [], 16
        for i in range(frames):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * (i + 0.5) / frames))
            ok, frame = cap.read()
            if not ok:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            for (x, y, w, h) in casc.detectMultiScale(gray, 1.1, 6, minSize=(int(vh * 0.05),) * 2):
                dets.append((i, x + w / 2, y + h / 2, w))
        cap.release()
        best, best_score = None, 0
        for d in dets:
            near = [e for e in dets if abs(e[1] - d[1]) < vw * 0.035 and abs(e[2] - d[2]) < vh * 0.05]
            score = len({e[0] for e in near})
            if score > best_score:
                best, best_score = near, score
        if not best or best_score < frames * 0.4:
            return None, vw, vh
        cx, cy, fw = np.median(np.array([(e[1], e[2], e[3]) for e in best]), axis=0)
        if fw > vw * 0.22:
            return None, vw, vh
    cw = min(vw, fw * 4.5)
    ch = cw * HALF / W
    if ch > vh:
        ch = vh
        cw = ch * W / HALF
    x = min(max(cx - cw / 2, 0), vw - cw)
    y = min(max(cy - ch / 2, 0), vh - ch)
    ev = lambda v: int(v) // 2 * 2
    return (ev(x), ev(y), ev(cw), ev(ch)), vw, vh


# ---------------- 3. leer los subtitulos del juego (voz de los personajes) ----------------
def _clean(t):
    t = re.sub(r"[^\w\s'¿?¡!.,áéíóúñÁÉÍÓÚÑ-]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def ocr_game_subs(path, band):
    """Lee la franja donde el juego pone sus subtitulos (letra chica y blanca)."""
    import pytesseract
    x0, y0, x1, y1 = band
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    vw, vh = cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
    step = max(1, int(fps * 0.4))
    reads = []
    for f in range(0, n, step):
        cap.set(cv2.CAP_PROP_POS_FRAMES, f)
        ok, frame = cap.read()
        if not ok:
            break
        crop = frame[int(vh * y0):int(vh * y1), int(vw * x0):int(vw * x1)]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        _, th = cv2.threshold(gray, 200, 255, cv2.THRESH_BINARY_INV)
        d = pytesseract.image_to_data(th, config="--psm 6", output_type=pytesseract.Output.DICT)
        words = []
        for txt, conf, h in zip(d["text"], d["conf"], d["height"]):
            # solo letra chica (subtitulo del juego), no los captions grandes del stream
            if txt.strip() and float(conf) > 50 and h / 2 < vh * 0.032:
                words.append(txt)
        reads.append((f / fps, _clean(" ".join(words))))
    cap.release()
    events = []
    for t, txt in reads:
        if len(txt.split()) < 2:
            continue
        if events and difflib.SequenceMatcher(None, events[-1]["text"].lower(), txt.lower()).ratio() > 0.7:
            events[-1]["end"] = t + 0.4
            if len(txt) > len(events[-1]["text"]):
                events[-1]["text"] = txt
        else:
            events.append({"start": t, "end": t + 0.4, "text": txt})
    return [e for e in events if e["end"] - e["start"] >= 0.7]


def guess_lang(text):
    w = set(re.findall(r"[a-záéíóúñ']+", text.lower()))
    es = len(w & {"el", "la", "que", "de", "no", "es", "y", "en", "un", "una", "por", "con", "lo", "me", "te", "qué", "pero"})
    en = len(w & {"the", "you", "i", "to", "a", "is", "it", "and", "that", "what", "my", "me", "on", "of", "your", "don't"})
    return "es" if es > en else "en"


# ---------------- 4. transcribir, separar voces, traducir ----------------
_model = None


def transcribe(path):
    global _model
    from faster_whisper import WhisperModel
    if _model is None:
        _model = WhisperModel("small", device="cpu", compute_type="int8")
    segs, info = _model.transcribe(str(path), word_timestamps=True, vad_filter=True)
    words = []
    for s in segs:
        for w in (s.words or []):
            words.append({"start": w.start, "end": w.end, "word": w.word.strip()})
    return words, info.language


def _norm(w):
    return re.sub(r"[^\wáéíóúñ']", "", w.lower())


def split_voices(words, game_events):
    """Separa las dos voces. Se decide por frase: si buena parte de una frase del audio
    coincide con el subtitulo que el juego muestra en ese momento, la frase es de un
    personaje; si no, es del streamer. Asi nunca se mezclan."""
    def matches(w):
        n = _norm(w["word"])
        if not n:
            return False
        for e in game_events:
            if e["start"] - 1.2 <= w["start"] <= e["end"] + 1.2:
                if any(difflib.SequenceMatcher(None, n, _norm(x)).ratio() >= 0.75 for x in e["text"].split()):
                    return True
        return False
    def in_window(w):
        return any(e["start"] - 0.6 <= w["start"] <= e["end"] + 0.6 for e in game_events)
    talk, game = [], []
    for p in phrases(words, gap=0.45, maxw=14):
        cand = [w for w in p["words"] if in_window(w)]
        hits = sum(matches(w) for w in cand)
        is_game = hits >= max(1, 0.3 * len(cand))
        for w in p["words"]:
            (game if is_game and w in cand else talk).append(w)
    talk.sort(key=lambda w: w["start"])
    game.sort(key=lambda w: w["start"])
    return talk, game


def phrases(words, gap=0.7, maxw=10):
    """Agrupa palabras en frases para traducir con sentido."""
    out, cur = [], []
    for w in words:
        if cur and (w["start"] - cur[-1]["end"] > gap or len(cur) >= maxw):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return [{"start": p[0]["start"], "end": p[-1]["end"], "text": " ".join(x["word"] for x in p), "words": p} for p in out]


_tr_cache = {}


def translate(text, src, dst):
    if src == dst or not text.strip():
        return text
    key = (text, src, dst)
    if key in _tr_cache:
        return _tr_cache[key]
    from deep_translator import GoogleTranslator, MyMemoryTranslator
    langs = {"en": "en-US", "es": "es-ES"}
    for make in (lambda: GoogleTranslator(source=src, target=dst),
                 lambda: MyMemoryTranslator(source=langs.get(src, src), target=langs.get(dst, dst))):
        try:
            out = make().translate(text)
            if out:
                _tr_cache[key] = out
                return out
        except Exception as e:
            print("traductor fallo:", type(e).__name__, e, flush=True)
    return None


def translate_batch(texts, src, dst):
    """Traduce todas las frases de un clip de una vez con Claude (natural, con jerga de streamer).
    Si no hay Claude o falla, usa el traductor gratis frase por frase."""
    if src == dst:
        return list(texts)
    todo = [x for x in texts if (x, src, dst) not in _tr_cache and x.strip()]
    if todo and ANTHROPIC_KEY:
        names = {"en": "ingles", "es": "espanol latino neutro"}
        prompt = (f"Traduce estas frases de un streamer jugando GTA del {names.get(src, src)} al {names.get(dst, dst)}. "
                  "Natural y con la misma energia (jerga y groserias suaves ok), cortas como subtitulos. "
                  "No traduzcas nombres propios. Responde SOLO un JSON: lista de strings, misma cantidad y orden.\n"
                  + json.dumps(todo, ensure_ascii=False))
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages", method="POST",
                data=json.dumps({"model": CLAUDE_MODEL, "max_tokens": 8000,
                                 "messages": [{"role": "user", "content": prompt}]}).encode(),
                headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            r = claude_request(req)
            txt = "".join(b.get("text", "") for b in r.get("content", []))
            out = json.loads(txt[txt.find("["):txt.rfind("]") + 1])
            if len(out) == len(todo):
                for a, b in zip(todo, out):
                    _tr_cache[(a, src, dst)] = str(b)
        except Exception as e:
            print("traduccion con Claude fallo, uso el traductor gratis:", str(e)[:150], flush=True)
    res = []
    for x in texts:
        if (x, src, dst) in _tr_cache:
            res.append(_tr_cache[(x, src, dst)])
        else:
            time.sleep(0.3)  # el traductor gratis permite pocas consultas por segundo
            res.append(translate(x, src, dst))
    return res


def timed_words(phrase_list, src, dst):
    """Devuelve palabras con tiempo en el idioma destino (reparte el tiempo si se tradujo)."""
    out = []
    need = [p["text"] for p in phrase_list if not (src == dst and p.get("words"))]
    tr = dict(zip(need, translate_batch(need, src, dst))) if need else {}
    for p in phrase_list:
        if src == dst and p.get("words"):
            out.extend({"start": w["start"], "end": w["end"], "word": w["word"]} for w in p["words"])
            continue
        t = tr.get(p["text"])
        if t is None:
            return None
        ws = t.split()
        step = (p["end"] - p["start"]) / max(len(ws), 1)
        out.extend({"start": p["start"] + i * step, "end": p["start"] + (i + 1) * step, "word": w} for i, w in enumerate(ws))
    return out


# ---------------- 5. subtitulos con palabra resaltada en morado ----------------
def ts(t):
    h, rem = divmod(max(t, 0), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


SLURS = re.compile(r"\b(nigg\w*|n[i1]gg?a\w*|f[a4]gg?o?t\w*|retard\w*|maric[oó]n\w*|sudaca\w*|negrat\w*)\b", re.I)


def censor(word):
    """Tapa insultos de odio en los subtitulos (YouTube desmonetiza por eso)."""
    return SLURS.sub(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), word)


def karaoke_events(words, style, y, size=3):
    lines = []
    for i in range(0, len(words), size):
        g = words[i:i + size]
        for k, cur in enumerate(g):
            nxt = words[i + size]["start"] if i + size < len(words) else cur["end"] + 0.4
            end = g[k + 1]["start"] if k + 1 < len(g) else min(cur["end"] + 0.4, nxt)
            parts = []
            for j, w in enumerate(g):
                txt = censor(w["word"]).upper().replace("{", "(").replace("}", ")")
                if j == k:
                    parts.append(f"{{\\1c{PURPLE}\\fscx108\\fscy108}}{txt}{{\\1c&H00FFFFFF&\\fscx100\\fscy100}}")
                else:
                    parts.append(txt)
            lines.append(f"Dialogue: 0,{ts(cur['start'])},{ts(max(end, cur['start'] + 0.08))},{style},,0,0,0,,"
                         f"{{\\pos({W // 2},{y})}}" + " ".join(parts))
    return lines


def write_ass(path, top_words, game_words, y_top, y_game, hook=None):
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Streamer,{FONT},74,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,5,50,50,0,1
Style: Gancho,{FONT},58,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,3,10,0,8,60,60,90,1
Style: Juego,{FONT},56,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,5,50,50,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = karaoke_events(top_words or [], "Streamer", y_top) + karaoke_events(game_words or [], "Juego", y_game, size=4)
    if hook:  # gancho arriba en los primeros segundos (fondo negro, letra blanca grande)
        h = hook.replace("{", "(").replace("}", ")").replace("\n", " ")[:70]
        lines.insert(0, f"Dialogue: 1,{ts(0)},{ts(4.5)},Gancho,,0,0,0,,{{\\fad(120,300)}}{h}")
    path.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")


# ---------------- 6. armar el video vertical ----------------
PESO_MAX = 95 * 1024 * 1024   # GitHub no acepta archivos de mas de 100 MB: cada video sale por debajo de 95 MB
PESO_OBJETIVO_MB = 88          # al fabricar se apunta a este peso como maximo (calidad alta, sin pasarse)


def duracion(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip() or 0)
    except Exception:
        return 0.0


def tope_kbps(segundos, objetivo_mb=PESO_OBJETIVO_MB, audio_kbps=192):
    """Bitrate de video maximo para que el archivo quede por debajo de objetivo_mb (con el tope de calidad de siempre: 6 Mbps)."""
    if segundos <= 0:
        return 6000
    return max(1500, min(6000, int(objetivo_mb * 8 * 1024 / segundos) - audio_kbps - 40))


def ajustar_peso(path):
    """Si un video igual paso de 95 MB, se rehace en dos pasadas apuntando a 90 MB (lo mas nitido que cabe).
    Devuelve False si no hubo forma: ese clip se descarta y los demas siguen (un clip no tira abajo la lista)."""
    path = pathlib.Path(path)
    if path.stat().st_size <= PESO_MAX:
        return True
    print(f"video pesado ({path.stat().st_size // 1048576} MB): se rehace en dos pasadas", path.name, flush=True)
    kbps = tope_kbps(duracion(path), objetivo_mb=90, audio_kbps=160)
    tmp, log = path.with_suffix(".tmp.mp4"), WORK / "pasada"
    try:
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k",
             "-pass", "1", "-passlogfile", log, "-an", "-f", "mp4", os.devnull])
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k",
             "-pass", "2", "-passlogfile", log, "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", tmp])
        tmp.replace(path)
    except Exception as e:
        print("no se pudo achicar", path.name, e, flush=True)
    finally:
        tmp.unlink(missing_ok=True)
    if path.stat().st_size <= PESO_MAX:
        return True
    print("::warning::Video demasiado pesado aun achicado; se descarta:", path.name, flush=True)
    path.unlink(missing_ok=True)
    return False


def render(src, cam, vw, vh, band, ass, dst):
    bx0, by0, bx1, by1 = band
    if cam:
        x, y, cw, ch = cam
        gw = int(min(vw, vh * W / HALF)) // 2 * 2
        gx = int((vw - gw) / 2) // 2 * 2
        # franja de subtitulos originales (juego + captions del stream) dentro del recorte del juego
        fy0 = int(vh * (by0 - 0.02)) // 2 * 2
        fh = int(vh * (min(by1 + 0.08, 1) - by0 + 0.02)) // 2 * 2
        fh = min(fh, int(vh) - fy0) // 2 * 2
        graph = (f"[0:v]crop={cw}:{ch}:{x}:{y},scale={W}:{HALF},setsar=1[top];"
                 f"[0:v]crop={gw}:{int(vh)//2*2}:{gx}:0[g];"
                 f"[g]split[g1][g2];[g2]crop={gw}:{fh}:0:{fy0},boxblur=22:3[bl];"
                 f"[g1][bl]overlay=0:{fy0},scale={W}:{HALF},setsar=1[bot];"
                 f"[top][bot]vstack=inputs=2[v]")
    else:
        fy0 = int(vh * (by0 - 0.02)) // 2 * 2
        fh = min(int(vh * (min(by1 + 0.08, 1) - by0 + 0.02)), int(vh) - fy0) // 2 * 2
        graph = (f"[0:v]split[a][b];[b]crop={int(vw)//2*2}:{fh}:0:{fy0},boxblur=22:3[bl];[a][bl]overlay=0:{fy0}[c];"
                 f"[c]split[c1][c2];[c1]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=25:2[bg];"
                 f"[c2]scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2[v]")
    graph = graph.replace(f"scale={W}:{HALF}", f"scale={W}:{HALF}:flags=lanczos")
    graph += f";[v]unsharp=5:5:0.6:5:5:0.0,subtitles={ass.as_posix()}[out]"
    # Calidad alta (crf 20) con un techo de bitrate que depende de la duracion: asi el video nunca pasa de ~88 MB
    kbps = tope_kbps(min(duracion(src) or 150, 150))
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex", graph,
         "-map", "[out]", "-map", "0:a?", "-c:v", "libx264", "-preset", "fast", "-crf", "20",
         "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-t", "150", dst])
    return ajustar_peso(dst)


# ---------------- 7. titulos y descripciones ----------------
def make_title(st, clip_title, lang):
    t = re.sub(r"[#@]\w+", "", clip_title or "").strip(" -|")
    weak = len(re.findall(r"[a-zA-Z]{3,}", t)) < 3
    tag = st["hashtags"][0]
    if lang == "es":
        base = f"{st['name']} en GTA 6 😂" if weak else f"{st['name']}: {translate(t, guess_lang(t), 'es') or t} 😂"
    else:
        base = f"{st['name']} in GTA 6 😂" if weak else f"{st['name']}: {t} 😂"
    return (base[:72] + f" {tag} #GTA6 #Shorts").strip()


def make_desc(st, lang, channel_name, src=None):
    tags = " ".join(st["hashtags"] + ["#GTA6", "#GTAVI", "#Shorts"])
    src = src or f"twitch.tv/{st['login']}"
    if lang == "es":
        return (f"Momento de {st['name']} jugando GTA 6. Clip de su directo; todo el crédito para {st['name']}: {src}\n"
                f"Sigue a {channel_name} para los mejores momentos de GTA cada día.\n"
                f"¿Eres el creador y quieres que lo retiremos? Escríbenos y lo quitamos.\n\n{tags}")
    return (f"{st['name']} playing GTA 6. Clip from the live stream; all credit to {st['name']}: {src}\n"
            f"Follow {channel_name} for the best GTA moments every day.\n"
            f"Are you the creator and want it removed? Message us and we'll take it down.\n\n{tags}")


CH_NAME = {"daily": "Sidekick Daily", "diario": "Sidekick Diario"}


# ---------------- 8. galeria y lista de aprobacion ----------------
def build_index():
    days = sorted([d for d in (SITE / "clips").glob("*") if d.is_dir()], reverse=True)
    for old in days[KEEP_DAYS:]:
        shutil.rmtree(old)
    blocks = []
    for d in days[:KEEP_DAYS]:
        mf = d / "manifest.json"
        if not mf.exists():
            continue
        cards = []
        for it in json.loads(mf.read_text()):
            vids = "".join(f'<figure><video controls preload="none" src="{VIDEOS}/{d.name}/{o["file"]}"></video>'
                           f'<figcaption>{CH_NAME[o["channel"]]}<br>{html.escape(o["title"])}</figcaption></figure>'
                           for o in it["outputs"])
            cards.append(f'<article><h3>{html.escape(it["streamer"])} · {it.get("views")} vistas</h3>'
                         f'<div class="v">{vids}<figure><img src="clips/{d.name}/{it["id"]}-frame.jpg">'
                         f'<figcaption>ORIGINAL</figcaption></figure></div></article>')
        blocks.append(f"<h2>{d.name}</h2>" + "".join(cards))
    (SITE / "index.html").write_text(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>Fábrica Sidekick</title><style>body{font-family:system-ui;background:#0b0620;color:#eee;padding:16px}"
        "h2{color:#00e6ff}article{background:#1a1238;border-radius:12px;padding:12px;margin:12px 0}"
        ".v{display:flex;gap:10px;flex-wrap:wrap}video,img{width:220px;border-radius:8px}figure{margin:0;width:220px}"
        "</style><h1>Fábrica Sidekick</h1><p><a style='color:#00e6ff' href='reserva.html'>📦 Reserva de clips por subir</a></p>"
        + "".join(blocks), encoding="utf-8")


def build_issue(manifest):
    lines = [f"## Clips del {TODAY}",
             "Marca la casilla de cada video que quieras publicar y se sube solo en 1-2 minutos.",
             "Puedes cambiar el título antes de marcar (edita el texto después de `Título:`).", "",
             "- [ ] `todo` **Aprobar TODOS los de esta lista** (cuidado: publica todo)", ""]
    for i, it in enumerate(manifest, 1):
        tag = " · 🔥 versión propia de una idea viral" if it.get("tendencia") else ""
        tipo = "📖 historia" if it.get("tipo") == "historia" else "⚡ momento corto"
        tipo += " · 🧪 experimento" if it.get("experimento") else ""
        tipo += f" · ✂️ {it.get('tramos')} tramos" if (it.get("tramos") or 1) > 1 else ""
        lines.append(f"### {i}. {it['streamer']} · {tipo} · {it.get('segundos') or '?'} s · {it.get('views')} vistas{tag}")
        lines.append(f"![]({RAW}/clips/{TODAY}/{it['id']}-frame.jpg)")
        for o in it["outputs"]:
            url = f"{VIDEOS}/{TODAY}/{o['file']}"
            lines.append(f"- [ ] `{TODAY}/{o['file']}|{o['channel']}` **{CH_NAME[o['channel']]}** "
                         f"([ver video]({url})) · Título: {o['title']}")
        lines.append("")
    return "\n".join(lines)


# ---------------- main ----------------
EXP_RE = re.compile(r"what if|what happens|qu[eé] pasa si|experiment|tigre|tiger|animal|glitch|bug|secret|easter egg|truco|prueba|misterio|mystery|l[ií]mite|mapa|ovni|ufo|fantasma|ghost|gta ?[345v]", re.I)
FUNNY = re.compile(r"\b(ja(ja)+|je(je)+|lol|lmao|wtf|bro|nah|what|que|no+o+|dios|madre)\b", re.I)


def judge(st, c):
    """Descarga y evalua el clip. Devuelve un puntaje (o None si se descarta)."""
    import math
    cid, url = c["id"], c["url"]
    raw = WORK / f"{cid}.mp4"
    if not raw.exists():
        download(c, raw)
    bad, why = nudity(raw)
    if bad:
        print("descartado por desnudos:", cid, why, flush=True)
        return None
    words, _ = transcribe(raw)
    if len(words) < 6:
        print("descartado: casi no hay dialogo", cid, flush=True)
        return None
    j = ai_judge(raw, st, c, words)
    c["ia"] = j
    base = math.log10(max(c["views"], 10)) * 0.4 + (streamer_weight(st["login"]) - 1.0) * 2
    if j:
        print("IA:", cid, json.dumps(j, ensure_ascii=False)[:400], flush=True)
        if j.get("desnudos") == "explicito" or j.get("apto_monetizar") is False:
            print("descartado por la IA (no monetizable)", cid, flush=True)
            return None
        if j.get("historia_completa") is False:
            print("descartado por la IA (sin principio o sin remate)", cid, flush=True)
            return None
        if (j.get("gracioso") or 0) < 5 or (j.get("contexto") or 0) < 6:
            print("descartado por la IA (poco gracioso o sin contexto)", cid, flush=True)
            return None
        c["cut"] = plan_cut(c, j, words)
        c["cuts"] = plan_cuts(c, j, words) if c.get("section") else None
        c["experimento"] = bool(j.get("experimento"))
        if c.get("vod") and not (c["cut"] or c["cuts"]):
            print("descartado: la IA no encontro una historia completa en el directo", cid, flush=True)
            return None
        c["tendencia"] = bool(j.get("idea_tendencia"))
        bonus = 1.5 if c["tendencia"] else 0.0  # version propia de una idea viral
        if j.get("angulo") in ("opinion", "algo_inesperado", "curiosidad_del_juego") or j.get("experimento"):
            bonus += 0.8  # lo que mas rinde en los canales modelo (ver claude/radar-canales-modelo.md)
        return (j.get("gracioso") or 0) * 0.5 + (j.get("contexto") or 0) * 0.5 + base + 1.0 + bonus
    if c.get("vod"):
        print("descartado: sin IA no se puede armar una historia", cid, flush=True)
        return None
    # sin IA: mas vistas, mas dialogo y mas reacciones ("jaja", "wtf", "no no no") = mejor
    secs = max(c.get("seconds") or 30, 1)
    density = min(len(words) / secs, 3.5)
    laughs = min(len(FUNNY.findall(" ".join(w["word"] for w in words))), 6)
    c["tendencia"] = trend_hit(c, words)
    return 4.0 + density * 0.4 + laughs * 0.15 + base + (1.0 if c["tendencia"] else 0.0)


def process(st, c, manifest):
    cid, url = c["id"], c["url"]
    raw = WORK / f"{cid}.mp4"
    if not raw.exists():
        download(c, raw)
    j = c.get("ia") or {}
    secs = float(c.get("seconds") or 0)
    if c.get("cuts"):
        try:
            cut = WORK / f"{cid}-cut.mp4"
            trim_multi(raw, c["cuts"], cut)
            raw = cut
            secs = sum(b - a for a, b in c["cuts"])
        except Exception as e:
            print("recorte por tramos fallo; se usa un solo tramo:", e)
    try:
        if str(raw).endswith("-cut.mp4"):
            a, b = 0.0, 0.0  # ya se recorto por tramos
        elif c.get("cut"):
            a, b = c["cut"]
        else:
            a, b = float(j.get("inicio") or 0), float(j.get("fin") or 0)
        if b - a >= MIN_SECONDS * 0.8 and b - a < (c.get("seconds") or 60) - 2:
            cut = WORK / f"{cid}-cut.mp4"
            trim(raw, max(a - 0.3, 0), b + 0.5, cut)
            raw = cut
            secs = b - a
    except Exception as e:
        print("recorte fallo", e)
    if c.get("vod") and not str(raw).endswith("-cut.mp4"):
        print("descartado: historia sin recorte valido", cid)
        return False
    save_frame(raw, DAY / f"{cid}-frame.jpg")
    cam, vw, vh = find_cam(raw, st.get("cam"))
    band = st.get("sub_band", [0.12, 0.855, 0.88, 0.935])
    game_ev = ocr_game_subs(raw, band)
    words, spoken = transcribe(raw)
    talk, game_w = split_voices(words, game_ev)
    if len(words) < 6:
        print("descartado: casi no hay dialogo", cid)
        return False
    game_lang = spoken  # el audio del juego se transcribe junto con el del streamer
    talk_phr, game_phr = phrases(talk), phrases(game_w, gap=0.5, maxw=12)
    y_top, y_game = (HALF - 110, HALF + 600) if cam else (560, 1330)
    outputs = []
    for lang in st["outputs"]:
        top = timed_words(talk_phr, spoken, lang)
        game = timed_words(game_phr, game_lang, lang)
        if top is None or game is None:
            continue
        ass = WORK / f"{cid}-{lang}.ass"
        write_ass(ass, top, game, y_top, y_game, hook=(j.get(f"gancho_{lang}") or "").strip() or None)
        name = f"{st['login']}-{cid}-{lang}.mp4"
        try:
            if not render(raw, cam, vw, vh, band, ass, DAY / name):
                continue  # ese idioma no se pudo dejar liviano: los demas siguen
        except Exception as e:
            print("render fallo", name, e, flush=True)
            continue
        ch = CHANNELS[lang]
        # prueba A/B de titulos: la mitad de los clips sale con el estilo "directo" y la otra mitad con "misterio"
        estilo = "directo" if (sum(map(ord, str(cid))) % 2 and j.get(f"titulo2_{lang}")) else "misterio"
        if j.get("experimento"):
            estilo = "pregunta"  # los experimentos llevan titulo en forma de pregunta
        title = clean_title(j.get(f"titulo2_{lang}" if estilo == "directo" else f"titulo_{lang}"), st, lang) or make_title(st, c["title"], lang)
        outputs.append({"file": name, "lang": lang, "channel": ch, "estilo_titulo": estilo,
                        "title": title, "desc": make_desc(st, lang, CH_NAME[ch], (f"youtube.com/{st['youtube']}" if c.get("yt") else None))})
    if not outputs:
        return False
    manifest.append({"id": cid, "streamer": st["name"], "login": st["login"], "title": c["title"],
                     "views": c["views"], "source": url, "game": c.get("game"),
                     "layout": "cam-arriba" if cam else "completo", "spoken_language": spoken,
                     "ia": j or None, "tendencia": bool(c.get("tendencia")),
                     "tipo": c.get("tipo") or "blooper", "segundos": round(secs),
                     "experimento": bool(c.get("experimento")), "tramos": len(c.get("cuts") or []) or 1,
                     "game_text": " ".join(w["word"] for w in game_w)[:1500], "streamer_text": " ".join(w["word"] for w in talk)[:1500],
                     "outputs": outputs})
    return True


FOCUS_BONUS = 1.5  # ventaja para los streamers en los que se enfoca el canal


def main():
    WORK.mkdir(exist_ok=True)
    if os.environ.get("FRESH") == "si" and DAY.exists():
        shutil.rmtree(DAY)
    DAY.mkdir(parents=True, exist_ok=True)
    (SITE / ".nojekyll").touch()
    mf = DAY / "manifest.json"
    manifest = json.loads(mf.read_text()) if mf.exists() else []
    done = {m["id"] for m in manifest}
    before = set(done)  # clips de corridas anteriores del mismo dia (ya estan en otra lista)
    if os.environ.get("RECUPERADO") == "si":
        before = set()  # lo recuperado de una corrida que fallo no llego a ninguna lista: va en la de hoy
        print("se sigue desde lo que dejo la corrida anterior:", len(done), "clips", flush=True)
    cerrado = threading.Lock()

    def cerrar():
        """Guarda lo hecho y arma la lista del dia. Una sola vez, la llame el final normal o el vigilante."""
        if not cerrado.acquire(blocking=False):
            return
        mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
        build_index()
        new = [m for m in manifest if m["id"] not in before]
        pathlib.Path("issue.md").write_text(build_issue(new), encoding="utf-8")
        pathlib.Path("new_count").write_text(str(len(new)))
        print(f"listo: {len(manifest)} clips en {DAY}", flush=True)

    def vigilante():
        # Si algo se cuelga (una descarga, la IA, la transcripcion), a la hora tope + 15 min se publica lo hecho y se termina.
        # Asi la corrida nunca llega al limite de GitHub y siempre hay lista del dia.
        time.sleep(max(0, DEADLINE + 900 - (time.time() - START)))
        print("::warning::La fabrica paso la hora tope: se publica lo hecho y se corta aqui", flush=True)
        try:
            cerrar()
        finally:
            os._exit(0)
    threading.Thread(target=vigilante, daemon=True).start()
    for group, quota in CFG["daily"].items():
        pool = []
        for st in [s for s in CFG["streamers"] if s["group"] == group]:
            cs = candidates(st)
            for c in [x for x in cs if not x.get("vod")][:12] + [x for x in cs if x.get("vod")][:5]:
                pool.append((st, c))
        # los streamers "focus" (estilo que funciona) se revisan primero
        pool.sort(key=lambda p: (not p[0].get("focus"), -p[1]["views"]))
        # 1) el juez revisa ~3 veces mas clips de los que se necesitan
        judged, per_j = [], {}
        hq = min(int(CFG.get("historias", 3)), quota)  # cuantas "historias" largas por grupo; el resto son momentos cortos
        cap = {"historia": hq * 2, "blooper": max(quota - hq, 1) * 3}
        cnt = {"historia": 0, "blooper": 0}
        xq, cnt_x = int(CFG.get("experimentos", 2)), 0  # "experimentos" extra (que pasa si...)
        tries = {}
        t0 = time.time()
        for st, c in pool:
            tipo = "historia" if c.get("tipo") == "historia" else "blooper"
            if time.time() - t0 > JUDGE_MINUTES * 60 or time.time() - START > DEADLINE - 1500 or (all(cnt[k] >= cap[k] for k in cnt) and cnt_x >= xq * 2):
                break
            lleno = cnt[tipo] >= cap[tipo]
            if lleno and not (cnt_x < xq * 2 and EXP_RE.search(c.get("title") or "")):
                continue  # con el cupo lleno solo se miran clips que por el titulo parecen un experimento
            if c["id"] in done or per_j.get(st["login"], 0) >= CFG.get("max_per_streamer", 3) * 2:
                continue
            if tries.get(st["login"], 0) >= 6:
                continue  # no gastar todas las consultas de IA en un solo streamer
            tries[st["login"]] = tries.get(st["login"], 0) + 1
            if any(k in (c["title"] or "").lower() for k in BLOCKED):
                print("descartado por tema sensible:", c["title"])
                continue
            try:
                sc = judge(st, c)
            except Exception as ex:
                print("juez fallo", c["id"], ex, flush=True)
                continue
            if sc is not None:
                judged.append((sc, st, c))
                if lleno:
                    cnt_x += 1
                else:
                    cnt[tipo] += 1
                per_j[st["login"]] = per_j.get(st["login"], 0) + 1
        judged.sort(key=lambda x: -(x[0] + (FOCUS_BONUS if x[1].get("focus") else 0)))
        # al menos 1 "version propia" de una idea viral por grupo, si hay alguna
        trend = [x for x in judged if x[2].get("tendencia")]
        if trend and trend[0] not in judged[:quota]:
            judged.remove(trend[0])
            judged.insert(0, trend[0])
        # primero las mejores historias, despues los mejores momentos cortos, y si falta, mas historias
        hs = [x for x in judged if x[2].get("tipo") == "historia"]
        bl = [x for x in judged if x[2].get("tipo") != "historia"]
        judged = hs[:hq] + bl + hs[hq:]
        if trend and trend[0] in judged:
            judged.remove(trend[0])
            judged.insert(0, trend[0])
        # 2) se fabrican solo los mejores
        made, per, used = 0, {}, set()
        for sc, st, c in judged:
            if made >= quota or time.time() - START > DEADLINE:
                break
            if per.get(st["login"], 0) >= CFG.get("max_per_streamer", 3) or c.get("base", c["id"]) in used:
                continue  # no repetir la misma jugada en corto y en largo
            try:
                if process(st, c, manifest):
                    made += 1
                    used.add(c.get("base", c["id"]))
                    per[st["login"]] = per.get(st["login"], 0) + 1
                    done.add(c["id"])
                    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
            except Exception as ex:
                print("clip fallo", c["id"], ex, flush=True)
        # extra: hasta N "experimentos" ademas del cupo normal
        extras = 0
        for sc, st, c in judged:
            if extras >= xq or time.time() - START > DEADLINE:
                break
            if not c.get("experimento") or c.get("base", c["id"]) in used or c["id"] in done:
                continue
            try:
                if process(st, c, manifest):
                    extras += 1
                    used.add(c.get("base", c["id"]))
                    done.add(c["id"])
                    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
            except Exception as ex:
                print("clip fallo", c["id"], ex, flush=True)
    cerrar()


if __name__ == "__main__":
    main()
