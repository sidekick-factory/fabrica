"""Reserva de clips: conserva los clips aprobados que todavia no se subieron a YouTube
y arma la pagina reserva.html ("Por subir" / "Subidos"). Corre al empezar la fabrica.
- aprobado y sin subir (📲, ⏳): se guarda hasta 14 dias (maximo 24 clips; se van los mas viejos)
- ya subido (✅) o ya en YouTube en privado (🔒): se borra de la galeria a los 2 dias
- no aprobado: se borra a los 3 dias
"""
import datetime
import html
import json
import os
import pathlib
import re
import subprocess
import sys

SITE = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "site")
REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")
KEEP = {"pendiente": 14, "subido": 2, "privado": 2, "no": 3}
MAX_FILES = 24
# 30-nov: Stephano elige en Studio (Ajustes → Reservas) cuántos días se guarda cada cosa. Studio lo escribe en el issue con la
# etiqueta "studio" (un bloque ```json). Siempre dentro de estos tramos: la galería de GitHub tiene espacio limitado.
TRAMOS = {"pendiente": (3, 14), "subido": (1, 7), "privado": (1, 7), "no": (1, 7)}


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
    dias = (cfg or {}).get("reserva") or {}
    for k, (lo, hi) in TRAMOS.items():
        v = dias.get("subido" if k == "privado" else k)
        if isinstance(v, int) and not isinstance(v, bool):
            KEEP[k] = max(lo, min(hi, v))
CH_NAME = {"daily": "Sidekick Daily", "diario": "Sidekick Diario"}
LINE = re.compile(r"^- \[(?P<x>[ xX])\] `(?P<day>\d{4}-\d\d-\d\d)/(?P<file>[^`|]+)\|(?P<ch>daily|diario)`(?P<rest>.*)$", re.M)


def estados():
    out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "aprobacion", "--state", "all",
                          "--limit", "40", "--json", "body"], capture_output=True, text=True, check=True).stdout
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
    clips = SITE / "clips"
    if not clips.exists():
        return
    today = datetime.datetime.utcnow().date()
    aplicar_ajustes(ajustes_de_studio())
    print("dias que se guarda cada cosa:", KEEP)
    try:
        st = estados()
    except Exception as e:  # sin las listas no se sabe que esta subido: solo se borra lo muy viejo
        print("no se pudieron leer las listas:", e)
        st = None
    pend, done = [], []
    for d in sorted(p for p in clips.glob("*") if p.is_dir()):
        try:
            age = (today - datetime.date.fromisoformat(d.name)).days
        except ValueError:
            continue
        for f in sorted(d.glob("*.mp4")):
            if st is None:
                if age > KEEP["pendiente"]:
                    f.unlink()
                continue
            info = st.get((d.name, f.name)) or {"s": "no", "ch": "", "title": f.name, "yt": ""}
            if age > KEEP[info["s"]]:
                f.unlink()
                continue
            item = {**info, "day": d.name, "file": f.name, "mb": round(f.stat().st_size / 1e6, 1), "path": f}
            if info["s"] == "pendiente":
                pend.append(item)
            elif info["s"] in ("subido", "privado"):
                done.append(item)
    while len(pend) > MAX_FILES:  # el espacio de la galeria es limitado: se va lo mas viejo
        old = pend.pop(0)
        old["path"].unlink()
        print("reserva llena: se quita", old["day"], old["file"])

    def card(it, subido):
        src = f'clips/{it["day"]}/{it["file"]}'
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
