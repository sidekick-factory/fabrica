"""Sube a YouTube los clips que Stephano marco en la lista de aprobacion (issue de GitHub)."""
import json
import os
import re
import subprocess
import tempfile
import urllib.request

REPO = os.environ["GITHUB_REPOSITORY"]
NUM = os.environ["ISSUE_NUMBER"]
RAW = f"https://raw.githubusercontent.com/{REPO}/gh-pages/clips"          # listas (manifest): viven en la galeria, son livianas
VIDEOS = os.environ.get("R2_PUBLIC", "https://clips.kreskopartners.com").rstrip("/") + "/clips"  # los videos viven en R2
LINE = re.compile(r"^- \[[xX]\] `(?P<key>[^`|]+)\|(?P<ch>daily|diario)`(?P<rest>.*)$", re.M)
TODO = re.compile(r"^- \[[xX]\] `todo`", re.M)


def gh(*args, inp=None):
    return subprocess.run(["gh", *args, "--repo", REPO], input=inp, capture_output=True, text=True, check=True).stdout


def refresh_token(channel):
    env = os.environ.get(f"YT_REFRESH_{channel.upper()}")
    if env:
        return env
    import base64
    import hashlib
    from cryptography.fernet import Fernet
    k = base64.urlsafe_b64encode(hashlib.sha256((os.environ["YT_CLIENT_SECRET"] + "|sidekick").encode()).digest())
    with open(f"tokens/{channel}.enc", "rb") as f:
        return Fernet(k).decrypt(f.read()).decode()


def youtube(channel):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials(None, refresh_token=refresh_token(channel),
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=os.environ["YT_CLIENT_ID"].strip(), client_secret=os.environ["YT_CLIENT_SECRET"].strip(),
                        scopes=["https://www.googleapis.com/auth/youtube.upload"])
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def campaigns():
    """login de Twitch -> nombre de la campana de Content Rewards (factory/streamers.json)."""
    try:
        cfg = json.load(open(os.path.join(os.path.dirname(__file__), "streamers.json")))
        return {s["login"]: (s["campaign"], s.get("campaign_channels") or ["daily", "diario"])
                for s in cfg["streamers"] if s.get("campaign")}
    except Exception as e:
        print("no se pudo leer streamers.json", e)
        return {}


def upload(channel, path, title, desc, privacy="public"):
    from googleapiclient.http import MediaFileUpload
    tags = [t.lstrip("#") for t in re.findall(r"#\w+", title + " " + desc)][:15]
    body = {"snippet": {"title": title[:100], "description": desc[:4900], "tags": tags, "categoryId": "20"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    req = youtube(channel).videos().insert(part="snippet,status", body=body,
                                           media_body=MediaFileUpload(path, chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


RETRY = re.compile(r"^\s*(⏳[^·]*|❌ error:[^·]*(exceeded|quota|uploadLimit)[^·]*)·\s?")


def main():
    body = json.loads(gh("issue", "view", NUM, "--json", "body"))["body"]
    all_ok = bool(TODO.search(body))
    if all_ok:
        body = re.sub(r"^- \[ \] `(?!todo)", "- [x] `", body, flags=re.M)
    manifests, results = {}, []
    camp = campaigns()
    # 1) juntar lo marcado que falta subir
    todo = []
    for m in list(LINE.finditer(body)):
        orig_rest = rest = m.group("rest")
        if RETRY.match(rest):  # quedo pendiente por el tope diario de YouTube: se reintenta
            rest = " " + RETRY.sub("", rest, count=1)
        elif any(c in rest for c in ("✅", "❌", "🔒", "📲")):
            continue
        key, ch = m.group("key"), m.group("ch")
        day, fname = key.split("/", 1)
        if day not in manifests:
            manifests[day] = json.loads(urllib.request.urlopen(f"{RAW}/{day}/manifest.json").read())
        clip = next((it for it in manifests[day] if any(o["file"] == fname for o in it["outputs"])), None)
        out = next((o for o in (clip or {}).get("outputs", []) if o["file"] == fname), None)
        if not out:
            continue
        campaign, chans = camp.get(clip.get("login"), (None, []))
        if ch not in chans:  # p.ej. Lacy pide publico de habla inglesa: solo cuenta en Daily
            campaign = None
        g = re.search(r"gracia (\d+)/10", rest)
        todo.append((m, orig_rest, rest, key, ch, fname, out, campaign, int(g.group(1)) if g else 5))
    # 2) el cupo automatico de YouTube (~6 al dia) es SOLO para clips de campana, los mas graciosos primero.
    #    Los demas quedan "📲 para Studio": se suben por el navegador (no gastan este cupo).
    todo.sort(key=lambda t: (t[7] is None, -t[8]))
    import plan_studio  # 8-dic · «Hoy no publicar» en Studio: lo de campaña queda pendiente y sale mañana
    quota_out = not plan_studio.publica_hoy(plan_studio.leer())
    for m, orig_rest, rest, key, ch, fname, out, campaign, _g in todo:
        title = rest.split("Título:", 1)[1].strip() if "Título:" in rest else out["title"]
        if campaign is None:
            mark = "📲 para subir por Studio (no es de campaña)"
        elif quota_out:
            mark = "⏳ pendiente: tope diario de YouTube, se reintenta solo mañana"
        else:
            try:
                tmp = os.path.join(tempfile.gettempdir(), fname)
                urllib.request.urlretrieve(f"{VIDEOS}/{key}", tmp)
                # Content Rewards solo acepta clips enviados en los 30 min despues de publicarse:
                # los de campana se suben en privado y se publican + envian juntos a la hora fija.
                vid = upload(ch, tmp, title, out["desc"], privacy="private")
                mark = f"🔒 https://youtube.com/shorts/{vid} · privado, se publica y envia a la campana \"{campaign}\" a la hora fija"
            except Exception as e:
                err = str(e)
                if re.search(r"exceeded|quota|uploadLimit", err):
                    quota_out = True
                    mark = "⏳ pendiente: tope diario de YouTube, se reintenta solo mañana"
                else:
                    mark = f"❌ error: {err[:150]}"
        results.append(f"- {mark} · {fname}")
        body = body.replace(m.group(0), m.group(0).replace("`" + orig_rest, "`" + f" {mark} ·" + rest, 1), 1)
    if results:
        # Releer la lista justo antes de guardar: si mientras subia se marcaron otras casillas,
        # se respetan (antes se pisaban y "se desmarcaban"). Solo se cambian las lineas subidas.
        done = {mm.group("key") + "|" + mm.group("ch"): mm.group(0) for mm in LINE.finditer(body)}
        fresh = json.loads(gh("issue", "view", NUM, "--json", "body"))["body"]
        line_any = re.compile(r"^- \[[ xX]\] `(?P<key>[^`|]+)\|(?P<ch>daily|diario)`.*$", re.M)
        body = line_any.sub(lambda mm: done.get(mm.group("key") + "|" + mm.group("ch"), mm.group(0))
                            if any(c in done.get(mm.group("key") + "|" + mm.group("ch"), "") for c in "✅❌🔒⏳📲")
                            else mm.group(0), fresh)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
        gh("issue", "edit", NUM, "--body-file", f.name)
        gh("issue", "comment", NUM, "--body", "Subidos:\n" + "\n".join(results))
    print("\n".join(results) or "nada nuevo que subir")


if __name__ == "__main__":
    main()
