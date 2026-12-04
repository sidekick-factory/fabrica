"""Almacen de videos de la fabrica: Cloudflare R2 (bucket sidekick-clips, enlace publico clips.kreskopartners.com).

Por que existe: GitHub rechaza envios de mas de 2 GB y la galeria (gh-pages) los reenviaba enteros en cada corrida.
Ahora los VIDEOS viven aqui, en calidad original y sin tope practico, y la galeria solo guarda lo liviano
(fotos, listas, manifest). Cada video se sube suelto, con reintentos y verificando el peso.

Uso (desde la fabrica):
  python factory/almacen.py subir-todo site            sube a R2 todos los mp4 de site/clips y los quita de site (si salio bien)
  python factory/almacen.py subir-todo site --estricto igual, pero termina con error si alguno no se pudo subir
  python factory/almacen.py prueba                     sube, lee por el enlace publico y borra un archivo chico
  python factory/almacen.py listar                     cuenta los videos guardados por dia
Secretos: R2_ACCESS_KEY_ID y R2_SECRET_ACCESS_KEY (los pone Stephano una vez en GitHub).
"""
import os
import pathlib
import sys
import time
import urllib.request

ACCOUNT = os.environ.get("R2_ACCOUNT_ID", "139ae376e25f3f0bdba3a4e4b1dd51de")
BUCKET = os.environ.get("R2_BUCKET", "sidekick-clips")
BASE = os.environ.get("R2_PUBLIC", "https://clips.kreskopartners.com").rstrip("/")
PREFIJO = "clips/"            # el archivo DIA/NOMBRE.mp4 queda en clips/DIA/NOMBRE.mp4 (igual que en la galeria de antes)
VIDEOS = f"{BASE}/clips"      # enlace publico base: VIDEOS/DIA/NOMBRE.mp4

_s3 = None


def url(dia, nombre):
    return f"{VIDEOS}/{dia}/{nombre}"


def cliente():
    global _s3
    if _s3 is None:
        import boto3
        from botocore.config import Config
        _s3 = boto3.client(
            "s3", endpoint_url=f"https://{ACCOUNT}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
            region_name="auto", config=Config(signature_version="s3v4", retries={"max_attempts": 6, "mode": "standard"},
                                              connect_timeout=30, read_timeout=300))
    return _s3


def listar():
    """{(dia, archivo): bytes} de todos los videos guardados en R2."""
    out = {}
    for pag in cliente().get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIJO):
        for o in pag.get("Contents", []):
            partes = o["Key"][len(PREFIJO):].split("/", 1)
            if len(partes) == 2 and partes[1].endswith(".mp4"):
                out[(partes[0], partes[1])] = o["Size"]
    return out


def borrar(dia, nombre):
    cliente().delete_object(Bucket=BUCKET, Key=f"{PREFIJO}{dia}/{nombre}")


def subir(path, dia, intentos=4):
    """Sube un video y comprueba que quedo con el mismo peso. True si quedo bien."""
    path = pathlib.Path(path)
    clave = f"{PREFIJO}{dia}/{path.name}"
    tam = path.stat().st_size
    for i in range(intentos):
        try:
            from boto3.s3.transfer import TransferConfig
            cliente().upload_file(str(path), BUCKET, clave, ExtraArgs={"ContentType": "video/mp4"},
                                  Config=TransferConfig(multipart_threshold=64 * 1024 * 1024, multipart_chunksize=64 * 1024 * 1024,
                                                        max_concurrency=4))
            if cliente().head_object(Bucket=BUCKET, Key=clave)["ContentLength"] == tam:
                return True
            print("peso distinto tras subir", clave, flush=True)
        except Exception as e:
            print(f"intento {i + 1} fallo para {clave}: {str(e)[:200]}", flush=True)
        time.sleep(10 * (i + 1))
    return False


def subir_todo(site, estricto=False):
    """Sube cada mp4 de site/clips/DIA/ a R2 y lo quita de site. Si uno falla, queda en site (y se guarda para el reintento)."""
    fallos = 0
    nuevos = 0
    for f in sorted(pathlib.Path(site, "clips").glob("*/*.mp4")):
        dia = f.parent.name
        if subir(f, dia):
            f.unlink()
            nuevos += 1
        else:
            fallos += 1
            print(f"::warning::no se pudo subir {dia}/{f.name} a R2", flush=True)
    resumen = f"almacen: {nuevos} videos subidos a R2, {fallos} sin poder subir"
    print(resumen, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(resumen + "\n")
    if fallos and estricto:
        sys.exit(1)
    return fallos


def prueba():
    """10 segundos: sube un archivo chico, lo lee por el enlace publico y lo borra."""
    import tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    f = d / "prueba.mp4"
    f.write_bytes(b"prueba de la fabrica " * 100)
    assert subir(f, "prueba"), "no se pudo subir a R2"
    try:
        with urllib.request.urlopen(urllib.request.Request(url("prueba", "prueba.mp4"), headers={"User-Agent": "fabrica"}), timeout=30) as r:
            print("enlace publico:", r.status, r.headers.get("Content-Type"), r.headers.get("Content-Length"), "final:", r.geturl())
            assert r.status == 200 and r.geturl() == url("prueba", "prueba.mp4"), "el enlace publico no responde directo"
    finally:
        borrar("prueba", "prueba.mp4")
    print("R2 listo: subir, leer por enlace publico y borrar funcionan")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "subir-todo":
        subir_todo(sys.argv[2], "--estricto" in sys.argv)
    elif cmd == "prueba":
        prueba()
    elif cmd == "listar":
        por_dia = {}
        for (dia, _), tam in listar().items():
            n, mb = por_dia.get(dia, (0, 0))
            por_dia[dia] = (n + 1, mb + tam / 1e6)
        for dia in sorted(por_dia):
            print(f"{dia}: {por_dia[dia][0]} videos, {por_dia[dia][1]:.0f} MB")
        print(f"total: {sum(v[0] for v in por_dia.values())} videos, {sum(v[1] for v in por_dia.values()) / 1000:.1f} GB")
    else:
        print(__doc__)
