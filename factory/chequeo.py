"""Chequeo rapido (1-2 min) antes de fabricar.

Mira que respondan las piezas sin las que la fabrica no puede trabajar, para enterarse AL PRINCIPIO
y no despues de 2 horas y media:
  - Twitch (de donde salen los clips)
  - la IA que juzga los clips (Claude; si no, Gemini de respaldo)
  - el espacio en disco de la maquina

Si algo esencial falla, termina con error y un motivo en simple: el turno siguiente (3:07 o 5:07) vuelve a probar,
y Studio muestra el motivo. Si solo falla una de las dos IA, sigue (la otra cubre) y lo deja anotado.
"""
import json
import os
import shutil
import time
import sys
import urllib.error
import urllib.request

GQL_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
ROOT = os.path.dirname(os.path.abspath(__file__))
problemas, notas = [], []


def resumen(linea):
    print(linea, flush=True)
    ruta = os.environ.get("GITHUB_STEP_SUMMARY")
    if ruta:
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(linea + "\n")


def intentos(fn, n=3):
    """Un tropiezo pasajero (corte de red, IA saturada) no frena la fabrica: hasta 3 intentos con pausa."""
    for i in range(n):
        if fn():
            return True
        if i < n - 1:
            time.sleep((5, 20)[i])
    return False


def twitch():
    try:
        cfg = json.load(open(os.path.join(ROOT, "streamers.json")))
        logins = [s["login"] for s in cfg.get("streamers", []) if s.get("login")][:3]
    except Exception as e:
        notas.append(f"no se pudo leer streamers.json: {str(e)[:120]}")
        logins = []
    for login in logins or ["kaicenat"]:
        q = 'query($l:String!){user(login:$l){id}}'
        req = urllib.request.Request("https://gql.twitch.tv/gql", method="POST",
                                     data=json.dumps({"query": q, "variables": {"l": login}}).encode(),
                                     headers={"Client-Id": GQL_ID, "Content-Type": "application/json"})
        try:
            data = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "data" in data:  # Twitch contesto (aunque ese usuario no exista): la conexion anda
                return True
            notas.append(f"Twitch contesto raro para {login}: {str(data)[:120]}")
        except Exception as e:
            notas.append(f"Twitch no respondio para {login}: {str(e)[:120]}")
    return False


def claude():
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        notas.append("Claude: no hay clave")
        return False
    modelo = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", method="POST",
        data=json.dumps({"model": modelo, "max_tokens": 1024,
                         "messages": [{"role": "user", "content": "Responde solo: ok"}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        r = json.loads(urllib.request.urlopen(req, timeout=90).read())
        if any(b.get("text") for b in r.get("content", [])):
            return True
        notas.append("Claude respondio sin texto")
    except urllib.error.HTTPError as e:
        if e.code in (429, 529):
            notas.append(f"Claude respondio pero esta saturado ({e.code}): la fabrica reintenta sola")
            return True  # responde: esta saturada, no caida
        notas.append(f"Claude HTTP {e.code}: {e.read()[:160]!r}")
    except Exception as e:
        notas.append(f"Claude no respondio: {str(e)[:160]}")
    return False


def gemini():
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        notas.append("Gemini: no hay clave")
        return False
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=60000))
        for m in client.models.list():
            if "flash" in m.name:
                return True
        notas.append("Gemini: no aparece ningun modelo flash")
    except Exception as e:
        if any(k in str(e) for k in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")):
            notas.append("Gemini respondio pero esta saturado")
            return True
        notas.append(f"Gemini no respondio: {str(e)[:160]}")
    return False


def main():
    libre_gb = shutil.disk_usage(".").free / 1024 ** 3
    if libre_gb < 8:
        notas.append(f"poco disco libre ({libre_gb:.0f} GB); la galeria se aligera en el paso siguiente")
    if not intentos(twitch):
        problemas.append("Twitch no responde (de ahi salen los clips)")
    c = intentos(claude)
    g = intentos(gemini) if not c else gemini()
    if not c and not g:
        problemas.append("ninguna de las dos IA (Claude y Gemini) responde")
    elif not c:
        notas.append("Claude no responde: hoy juzga Gemini (mas lento)")
    elif not g:
        notas.append("Gemini no responde: si Claude falla no habra respaldo")
    for n in notas:
        resumen(f"- nota: {n}")
    if problemas:
        for p in problemas:
            print(f"::error title=Chequeo inicial::{p}", flush=True)
        resumen("**Chequeo inicial: NO se fabrica.** " + "; ".join(problemas) + ". El siguiente turno vuelve a probar.")
        sys.exit(1)
    resumen(f"Chequeo inicial bien: Twitch y la IA responden; {libre_gb:.0f} GB libres.")


if __name__ == "__main__":
    main()
