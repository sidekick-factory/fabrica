"""Lee el interruptor «Reserva maxima» de Studio (issue con etiqueta "studio", bloque json) y lo deja para el resto del flujo.
Imprime RESERVA_MAXIMA=si o RESERVA_MAXIMA=no (el flujo lo agrega a GITHUB_ENV). Si no puede leerlo, deja "no": nunca frena la fabrica."""
import json
import os
import re
import subprocess

REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")


def main():
    try:
        out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "studio", "--state", "open", "--limit", "1",
                              "--json", "body"], capture_output=True, text=True, check=True).stdout
        body = (json.loads(out) or [{}])[0].get("body") or ""
        m = re.search(r"```json\s*(\{.*?\})\s*```", body, re.S)
        on = bool(m and json.loads(m.group(1)).get("reserva_maxima") is True)
    except Exception as e:
        print("sin ajustes de Studio (reserva maxima apagada):", e, file=__import__("sys").stderr)
        on = False
    print("RESERVA_MAXIMA=" + ("si" if on else "no"))


if __name__ == "__main__":
    main()
