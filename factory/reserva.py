"""Reserva de clips: conserva los clips aprobados que todavia no se subieron a YouTube
y arma la pagina reserva.html ("Por subir" / "Subidos"). Corre al empezar la fabrica.
Los videos viven en R2 (ver almacen.py): aqui se decide cuales se borran de ahi y se arma la pagina.
- aprobado y sin subir (📲, ⏳): se guarda hasta 14 dias (maximo 24 clips; se van los mas viejos)
- ya subido (✅) o ya en YouTube en privado (🔒): se borra a los 2 dias
- no aprobado: se borra a los 3 dias
Con el interruptor «Reserva maxima» de Studio (reserva_maxima: true) se guarda mucho mas: 30 / 14 / 14 dias y hasta 400 clips.
"""
import datetime
import html
import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import almacen  # noqa: E402

SITE = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "site")
REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")
KEEP = {"pendiente": 14, "subido": 2, "privado": 2, "no": 3}
MAX_FILES = 24
# 30-nov: Stephano elige en Studio (Ajustes → Reservas) cuántos días se guarda cada cosa. Studio lo escribe en el issue con la
# etiqueta "studio" (un bloque ```json). Siempre dentro de estos tramos (R2 cuesta ~US$0,015 por GB al mes: 2 GB al dia son centavos).
TRAMOS = {"pendiente": (3, 30), "subido": (1, 14), "privado": (1, 14), "no": (1, 14)}
MAXIMA = {"pendiente": 30, "subido": 14, "privado": 14, "no": 14}


def ajustes_de_studio():
    try:
        out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "studio", "--state", "open", "--limit", "1",
                              "--json", "body"], capture_output=True, text=True, check=True).stdout
        body = (json.loads(out) or [{}])[0].get("body") or ""
        m = re.search(r"```json\s*(\{.*?\})\s*```", body, re.S)
        return json.loads(m.group(1)) if m else {}
    except Exception as e:
        print("sin ajustes de Studio (se usan los de siempre):", e)
        return {}


def aplicar_ajustes(cfg):
    global MAX_FILES
    if (cfg or {}).get("reserva_maxima") is True:  # interruptor de Studio: guardar todo lo posible (los tokens de IA vencen y no se quiere perder trabajo)
        KEEP.update(MAXIMA)
        MAX_FILES = 400
        return
    dias = (cfg or {}).get("reserva") or {}
    for k, (lo, hi) in TRAMOS.items():
        v = dias.get("subido" if k == "privado" else k)
        if isinstance(v, int) and not isinstance(v, bool):
            KEEP[k] = max(lo, min(hi, v))
CH_NAME = {"daily": "Sidekick Daily", "diario": "Sidekick Diario"}
LINE = re.compile(r"^- \[(?P<x>[ xX])\] `(?P<day>\d{4}-\d\d-\d\d)/(?P<file>[^`|]+)\|(?P<ch>daily|diario)`(?P<rest>.*)$", re.M)


def estados():
    out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "aprobacion", "--state", "all",
                          "--limit", "150", "--json", "body"], capture_output=True, text=True, check=True).stdout
    st = {}
    for it in json.loads(out):
        for m in LINE.finditer(it["body"] or ""):
            rest = m.group("rest")
            if m.group("x") == " ":
                s = "no"
            elif "✅" in rest:
                s = "subido"
            elif "🔒" in rest:
                s = "privado"
            else:
                s = "pendiente"
            yt = re.search(r"https://youtube\.com/shorts/[\w-]+", rest)
            title = rest.split("Título:", 1)[-1].strip() if "Título:" in rest else m.group("file")
            st[(m.group("day"), m.group("file"))] = {"s": s, "ch": m.group("ch"), "title": title, "yt": yt.group(0) if yt else ""}
    return st


def main():
    today = datetime.datetime.utcnow().date()
    aplicar_ajustes(ajustes_de_studio())
    print("dias que se guarda cada cosa:", KEEP, "| maximo por subir:", MAX_FILES)
    try:
        guardados = almacen.listar()
    except Exception as e:  # sin R2 no se puede ordenar la reserva: no se frena la fabrica por esto
        print("::warning::no se pudo leer el almacen R2, se omite la reserva por esta vez:", str(e)[:200])
        return
    try:
        st = estados()
    except Exception as e:  # sin las listas no se sabe que esta subido: solo se borra lo muy viejo
        print("no se pudieron leer las listas:", e)
        st = None
    pend, done = [], []
    for (dia, nombre), size in sorted(guardados.items()):
        try:
            age = (today - datetime.date.fromisoformat(dia)).days
        except ValueError:
            continue
        if st is None:
            if age > KEEP["pendiente"]:
                almacen.borrar(dia, nombre)
            continue
        info = st.get((dia, nombre)) or {"s": "no", "ch": "", "title": nombre, "yt": ""}
        if age > KEEP[info["s"]]:
            almacen.borrar(dia, nombre)
            print("vencido, se borra de R2:", dia, nombre, info["s"])
            continue
        item = {**info, "day": dia, "file": nombre, "mb": round(size / 1e6, 1)}
        if info["s"] == "pendiente":
            pend.append(item)
        elif info["s"] in ("subido", "privado"):
            done.append(item)
    while len(pend) > MAX_FILES:  # tope de la reserva: se va lo mas viejo
        old = pend.pop(0)
        almacen.borrar(old["day"], old["file"])
        print("reserva llena: se quita", old["day"], old["file"])

    def card(it, subido):
        src = almacen.url(it["day"], it["file"])
        extra = (f'<a href="{it["yt"]}">Ver en YouTube</a>' if it["yt"] else "ya en YouTube") if subido else \
            f'<a href="{src}" download>⬇️ Descargar ({it["mb"]} MB)</a>'
        return (f'<figure><video controls preload="none" src="{src}"></video><figcaption>{it["day"]}<br>'
                f'{html.escape(it["title"])}<br>{extra}</figcaption></figure>')

    parts = ["<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
             "<title>Reserva Sidekick</title><style>body{font-family:system-ui;background:#0b0620;color:#eee;padding:16px}"
             "h2{color:#00e6ff}h3{color:#c04dff}.v{display:flex;gap:12px;flex-wrap:wrap}video{width:200px;border-radius:8px}"
             "figure{margin:0;width:200px;font-size:13px}a{color:#00e6ff}</style><h1>📦 Reserva de clips</h1>"
             f"<p>Actualizada el {today} (se actualiza cada vez que corre la fábrica). "
             "Los clips pasan solos de «Por subir» a «Subidos» cuando la lista de GitHub los marca con ✅.</p>"]
    for titulo, items, subido in (("Por subir", pend, False), ("Subidos (últimos 2 días)", done, True)):
        parts.append(f"<h2>{titulo} · {len(items)}</h2>")
        for ch, name in CH_NAME.items():
            mine = [i for i in items if i["ch"] == ch]
            if mine:
                parts.append(f"<h3>{name} · {len(mine)}</h3><div class=v>" + "".join(card(i, subido) for i in reversed(mine)) + "</div>")
    (SITE / "reserva.html").write_text("".join(parts), encoding="utf-8")
    print(f"reserva: {len(pend)} por subir, {len(done)} subidos recientes")


if __name__ == "__main__":
    main()
