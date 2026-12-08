"""Plan del día de Kresko Studio para la fábrica de clips (issue «studio», campo `plan`). Mismo molde que la de historias:
producir (clips por canal y día), activa (produce sola), publicar (TikTok por canal y día), sinProducir / sinPublicar (solo ese día).
Sin plan guardado = como siempre (produce sola, 5 por canal, 8 TikTok). Si no se puede leer = como siempre: nunca frena por un error.
Uso: python factory/plan_studio.py produce  -> sale con código 0 si hoy toca producir, 1 si no."""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")
COMO_SIEMPRE = {"producir": 5, "activa": True, "publicar": 8, "sinProducir": "", "sinPublicar": ""}


def hoy():
    return (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d")


def normal(x):
    if not isinstance(x, dict):
        return dict(COMO_SIEMPRE)
    def num(v, ops, d):
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            return d
        return n if n in ops else d
    dia = lambda v: v if isinstance(v, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", v) else ""
    return {"producir": num(x.get("producir"), range(1, 7), 5), "activa": x.get("activa") is not False,
            "publicar": num(x.get("publicar"), (1, 2, 3, 4, 5, 6, 8), 8), "sinProducir": dia(x.get("sinProducir")), "sinPublicar": dia(x.get("sinPublicar"))}


def leer():
    try:
        out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "studio", "--state", "open", "--limit", "1", "--json", "body"],
                             capture_output=True, text=True, timeout=60).stdout
        body = (json.loads(out or "[]") or [{}])[0].get("body") or ""
        m = re.search(r"```json\s*(\{.*?\})\s*```", body, re.S)
        return normal((json.loads(m.group(1)) if m else {}).get("plan"))
    except Exception:
        return dict(COMO_SIEMPRE)


def produce_hoy(p, dia=None):
    return bool(p["activa"] and p["sinProducir"] != (dia or hoy()))


def publica_hoy(p, dia=None):
    return p["sinPublicar"] != (dia or hoy())


if __name__ == "__main__":
    if sys.argv[1:] == ["probar"]:
        assert normal(None) == COMO_SIEMPRE and normal({"activa": False})["activa"] is False and normal({"producir": 9})["producir"] == 5
        p = normal({"sinProducir": "2026-12-08", "sinPublicar": "2026-12-09"})
        assert not produce_hoy(p, "2026-12-08") and produce_hoy(p, "2026-12-09") and not publica_hoy(p, "2026-12-09")
        print("plan_studio (clips): pruebas ok")
    elif sys.argv[1:] == ["produce"]:
        p = leer()
        print("plan de Studio:", json.dumps(p))
        sys.exit(0 if produce_hoy(p) else 1)
    else:
        print(json.dumps(leer()))
