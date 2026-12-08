"""Lee el interruptor «Reserva maxima» de Studio (issue con etiqueta "studio", bloque json) y lo deja para el resto del flujo.
Imprime RESERVA_MAXIMA=si o RESERVA_MAXIMA=no (el flujo lo agrega a GITHUB_ENV). Si no puede leerlo, deja "no": nunca frena la fabrica."""
import datetime as dt
import json
import os
import re
import subprocess

REPO = os.environ.get("GITHUB_REPOSITORY", "sidekick-factory/fabrica")


MOTORES = ("plan", "api", "monto", "fecha", "alternar")
MODELOS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")


def motor_ia(ajustes, ahora=None):
    """4-dic-2026 · Interruptor de IA de Studio (campo `ia` del mismo issue): «api» deja la clave de Claude a los pasos de esta
    fabrica; «plan» la quita (queda Gemini, gratis). Sin ajuste guardado = como hasta ahora (API). Cualquier duda = plan.
    Aqui no hay medidor de gasto: «monto» y los topes no se pueden vigilar, asi que «monto» cuenta como plan."""
    ahora = ahora or dt.datetime.now(dt.timezone.utc)
    ia = (ajustes or {}).get("ia")
    if not isinstance(ia, dict):
        return "api", "claude-haiku-5-5"
    m = ia.get("motor") if ia.get("motor") in MOTORES else "plan"
    mod = (ia.get("modelo") or {}).get("clips") if isinstance(ia.get("modelo"), dict) else None
    mod = mod if mod in MODELOS else "claude-sonnet-5-5"
    if m == "api":
        return "api", mod
    if m == "fecha":
        h = ia.get("hasta") if re.fullmatch(r"\d{4}-\d\d-\d\d", str(ia.get("hasta"))) else "2026-12-17"
        return ("api" if ahora < dt.datetime.fromisoformat(h + "T21:00:00-03:00") else "plan"), mod
    if m == "alternar":
        return ("api" if int((ahora.timestamp() - 3 * 3600) // 86400) % 2 == 0 else "plan"), mod
    return "plan", mod


def main():
    try:
        out = subprocess.run(["gh", "issue", "list", "--repo", REPO, "--label", "studio", "--state", "open", "--limit", "1",
                              "--json", "body"], capture_output=True, text=True, check=True).stdout
        body = (json.loads(out) or [{}])[0].get("body") or ""
        m = re.search(r"```json\s*(\{.*?\})\s*```", body, re.S)
        ajustes = json.loads(m.group(1)) if m else {}
        on = ajustes.get("reserva_maxima") is True
    except Exception as e:
        print("sin ajustes de Studio (reserva maxima apagada):", e, file=__import__("sys").stderr)
        ajustes = {}
        on = False
    print("RESERVA_MAXIMA=" + ("si" if on else "no"))
    try:
        motor, modelo = motor_ia(ajustes)
    except Exception:
        motor, modelo = "plan", "claude-sonnet-5-5"
    print("IA_MOTOR=" + motor)
    try:  # 8-dic · Plan del día de Studio: clips por canal
        import plan_studio
        if isinstance(ajustes.get("plan"), dict):
            print("CLIPS_POR_DIA=" + str(plan_studio.normal(ajustes["plan"])["producir"]))
    except Exception:
        pass
    print("CLAUDE_MODEL=" + modelo)


if __name__ == "__main__":
    main()
