"""Pasa los enlaces "ver video" de las listas de aprobacion ya creadas a la direccion nueva de los videos (R2).
Antes apuntaban a la galeria de GitHub (github.io o raw.githubusercontent), que ya no guarda videos.
Se puede repetir sin problema: solo toca lo que todavia apunta a la direccion vieja."""
import json
import os
import re
import subprocess
import tempfile

REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")
OWNER, NAME = REPO.split("/")
VIDEOS = os.environ.get("R2_PUBLIC", "https://clips.kreskopartners.com").rstrip("/") + "/clips"
VIEJO = re.compile(r"\((?:https://%s\.github\.io/%s|https://raw\.githubusercontent\.com/%s/gh-pages)/clips/(\d{4}-\d\d-\d\d/[^)\s]+\.mp4)\)"
                   % (re.escape(OWNER), re.escape(NAME), re.escape(REPO)))


def gh(*a):
    return subprocess.run(["gh", *a, "--repo", REPO], capture_output=True, text=True, check=True).stdout


def main():
    cambiadas = 0
    for it in json.loads(gh("issue", "list", "--label", "aprobacion", "--state", "all", "--limit", "60", "--json", "number,body")):
        nuevo = VIEJO.sub(lambda m: f"({VIDEOS}/{m.group(1)})", it["body"] or "")
        if nuevo != (it["body"] or ""):
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
                f.write(nuevo)
            gh("issue", "edit", str(it["number"]), "--body-file", f.name)
            cambiadas += 1
    print(f"enlaces: {cambiadas} listas actualizadas a la direccion nueva de los videos")


if __name__ == "__main__":
    main()
