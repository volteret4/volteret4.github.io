"""Lo que ya saben las bases de datos propias, a través de mb_proxy (/local/...): se mira aquí ANTES de salir a Internet.

No llama nunca a servicios externos. Si no hay datos, o mb_proxy no está, devuelve {} y quien pregunta sigue su camino.
Fichero común a varios proyectos (charts_*, sobrinos, rym_lastfm); qué bases se miran: index_sources.json de mb_proxy.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

BASE = re.sub(r'/ws/2/?$', '', os.environ.get('MB_BASE_URL') or 'http://127.0.0.1:8800/ws/2')


def _pide(que, **args):
    url = f'{BASE}/local/{que}?' + urllib.parse.urlencode({k: v for k, v in args.items() if v})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'base-propia'}), timeout=5) as r:
            return json.load(r)
    except (OSError, ValueError):   # 404 = no está; lo demás = mb_proxy no responde
        return {}


def disco(artista, titulo):
    """fecha, year, aproximada, tipo, generos, sello, release_group, releases, temas, enlaces..."""
    return _pide('disco', artist=artista, title=titulo) if artista and titulo else {}


def artista(nombre):
    """mbid, ambiguo (homónimos), enlaces (foto, foto_local, discogs, spotify, wikipedia...)."""
    return _pide('artista', artist=nombre) if nombre else {}


def sello(nombre):
    return _pide('sello', name=nombre) if nombre else {}


def cancion(artista, titulo):
    return _pide('cancion', artist=artista, title=titulo) if artista and titulo else {}


def enlaces(ficha, *tipos):
    """Los enlaces de esos tipos, el mejor primero; si es una ruta local, solo las que existen en este equipo."""
    e = ficha.get('enlaces') or {}
    return [v for t in tipos for v in e.get(t, []) if not t.endswith('_local') or os.path.exists(v)]


def enlace(ficha, *tipos):
    return next(iter(enlaces(ficha, *tipos)), None)
