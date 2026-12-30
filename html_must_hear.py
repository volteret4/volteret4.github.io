#!/usr/bin/env python3
"""
1001 Albums Must Hear — HTML Generator
Scrapes MusicBrainz series, crosses with last.fm scrobbles DB,
generates per-user HTML grids + index.html
"""

import subprocess, os, json, re, time, argparse, sqlite3, urllib.parse, urllib.request, urllib.error
import threading, copy
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from pathlib import Path
from datetime import datetime

from db import base_propia  # lo que ya saben las bases propias (mb_proxy), antes de salir a Internet

MB_WS = os.environ.get("MB_BASE_URL", "http://127.0.0.1:8800/ws/2")  # mb_proxy (~/gits/pollo/mb_proxy)

# Reentrant lock for concurrent index writes (update_root_index / update_collection_group_index)
# RLock needed because update_collection_group_index calls update_root_index
_INDEX_LOCK = threading.RLock()

# Optional clients — imported lazily so the script works without them
def _try_import(mod):
    try:
        import importlib
        return importlib.import_module(mod)
    except ImportError:
        return None

# Last.fm cerró su API gratuita (dic 2026: error 33 «Pro Required»). Las llamadas van al
# proxy lastfm_compat (misma API 2.0 sobre MusicBrainz/ListenBrainz/Wikipedia) en pepecono.
LASTFM_API_URL = os.environ.get("LASTFM_API_URL", "http://192.168.1.133:8770/2.0/")


class _LfmCompatNetwork:
    """Lo poco de pylast que se usa aquí (wiki de disco y bio de artista), sobre
    LASTFM_API_URL. pylast no sirve: fuerza https://ws.audioscrobbler.com."""

    def __init__(self, api_key="", api_secret=""):
        self.api_key = api_key

    def _get(self, **params):
        params.update(api_key=self.api_key or "x", format="json", lang="en")
        url = LASTFM_API_URL + "?" + urllib.parse.urlencode(params)
        with urllib.request.urlopen(url, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))

    def get_album(self, artist, title):
        net = self
        class _A:
            def get_wiki_summary(self):
                d = net._get(method="album.getinfo", artist=artist, album=title)
                return ((d.get("album") or {}).get("wiki") or {}).get("summary", "")
        return _A()

    def get_artist(self, artist):
        net = self
        class _R:
            def get_bio_summary(self):
                d = net._get(method="artist.getinfo", artist=artist)
                return ((d.get("artist") or {}).get("bio") or {}).get("summary", "")
        return _R()


# ── CONFIG ────────────────────────────────────────────────────────────────────
DEFAULT_SERIES = "https://musicbrainz.org/series/4bc2a338-e1d8-4546-8a61-640da8aaf888"
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
CAA = "https://coverartarchive.org/release-group"

# ── SCRAPER ───────────────────────────────────────────────────────────────────

GEN_INDEX = "https://1001albumsgenerator.com/albums"

def _resolve_lastfm_credentials(args) -> tuple[str, str]:
    """Devuelve (api_key, api_secret) resolviendo en este orden:
      1. --lastfm-api-key / --lastfm-api-secret (CLI)
      2. Variables de entorno LASTFM_API_KEY / LASTFM_API_SECRET
      3. SOPS: sops -d --extract '["LASTFM_API_KEY"]' .encrypted.env
    Devuelve ("", "") sin lanzar excepción si no hay credenciales."""
    key    = getattr(args, "lastfm_api_key",    None) or ""
    secret = getattr(args, "lastfm_api_secret", None) or ""

    if not key:
        key    = os.environ.get("LASTFM_API_KEY",    "")
        secret = os.environ.get("LASTFM_API_SECRET", "") or secret

    if not key:
        encrypted = Path(".encrypted.env")
        if encrypted.exists():
            try:
                key = subprocess.check_output(
                    ["sops", "-d", "--extract", '["LASTFM_API_KEY"]', str(encrypted)],
                    stderr=subprocess.DEVNULL,
                ).decode().strip()
                secret = subprocess.check_output(
                    ["sops", "-d", "--extract", '["LASTFM_API_SECRET"]', str(encrypted)],
                    stderr=subprocess.DEVNULL,
                ).decode().strip()
            except Exception:
                pass

    return key, secret

def curl_get(url: str) -> str:
    r = subprocess.run(
        ["curl", "-s", "-L", "-A", UA, "--max-time", "30", url],
        capture_output=True, text=True
    )
    return r.stdout if r.returncode == 0 else ""

def extract_series_id(url: str) -> str:
    m = re.search(r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})", url)
    if not m: raise ValueError(f"No MBID in: {url}")
    return m.group(1)

def get_total_pages(html: str) -> int:
    pages = re.findall(r'[?&]page=(\d+)', html)
    return max((int(p) for p in pages), default=1)

def parse_page(html: str) -> list[dict]:
    """Parsea una página de serie MusicBrainz.
    La columna 'number-column' es opcional: algunas series MB no tienen
    numeración explícita (p.ej. listas por año). En ese caso se asigna
    el orden de aparición en la página como número provisional.
    Soporta series de release-groups Y series de releases (entity_type='release').
    """
    items = []
    _counter = [0]  # contador de fila para series sin número
    for row in re.findall(r'<tr class="(?:odd|even)">(.*?)</tr>', html, re.DOTALL):
        # Try release-group first, then release
        title_m = re.search(r'href="/release-group/([a-f0-9-]{36})"[^>]*><bdi>(.*?)</bdi>', row)
        entity_type = "release-group"
        if not title_m:
            title_m = re.search(r'href="/release/([a-f0-9-]{36})"[^>]*><bdi>(.*?)</bdi>', row)
            entity_type = "release"
        if not title_m:
            continue  # fila sin álbum (cabecera de letra, etc.)
        num_m   = re.search(r'<td class="number-column">(\d+)</td>', row)
        # Buscar todos los años en la fila; en series sin número la primera
        # columna <td class="c"> suele ser el año de la lista (ej. "2024") y
        # la segunda el año de lanzamiento. Tomamos el último año encontrado
        # como año del álbum, que suele ser el más preciso.
        year_matches = re.findall(r'<td class="c">(\d{4})</td>', row)
        year = int(year_matches[-1]) if year_matches else None
        artist_m = re.search(r'<td><bdi>(.*?)</bdi></td>', row, re.DOTALL)
        artist = ""
        if artist_m:
            artist = unescape(re.sub(r'<[^>]+>', '', artist_m.group(1))).strip()
            artist = re.sub(r'\s+', ' ', artist)
        _counter[0] += 1
        items.append({
            "number":      int(num_m.group(1)) if num_m else _counter[0],
            "year":        year,
            "title":       unescape(re.sub(r'<[^>]+>', '', title_m.group(2))).strip(),
            "artist":      artist,
            "mbid":        title_m.group(1),
            "entity_type": entity_type,
        })
    return items


def _resolve_release_to_rg(release_mbid: str) -> str:
    """Fetch a release's release-group MBID from the MB API. Returns '' on failure."""
    try:
        url = (f"{MB_WS}/release/{release_mbid}"
               f"?inc=release-groups&fmt=json")
        req = urllib.request.Request(url, headers={
            "User-Agent": "MustHearAlbums/1.0 (https://github.com/musthear)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.loads(r.read())
        return data.get("release-group", {}).get("id", "")
    except Exception:
        return ""

def fetch_page_with_retry(url: str, retries: int = 3, delay: float = 3.0) -> str:
    for attempt in range(retries):
        html = curl_get(url)
        rows = re.findall(r'<tr class="(?:odd|even)">', html)
        if rows:
            return html
        if attempt < retries - 1:
            wait = delay * (attempt + 1)
            print(f"    ⚠ Vacío, reintentando en {wait:.0f}s...")
            time.sleep(wait)
    return html  # devolver aunque esté vacío

def fetch_series(series_url: str, cache_file: Path, force: bool = False) -> list[dict]:
    if not force and cache_file.exists():
        data = json.loads(cache_file.read_text())
        if data:
            print(f"📦 Caché: {len(data)} álbumes en {cache_file}")
            return data
        print("📦 Caché vacío — re-scrapeando...")

    sid  = extract_series_id(series_url)
    base = f"https://musicbrainz.org/series/{sid}"

    # Primera página para obtener total
    print("📡 Página 1...")
    html = fetch_page_with_retry(f"{base}?page=1")
    if not html: raise RuntimeError("No se pudo obtener la primera página")
    total = get_total_pages(html)
    print(f"📚 {total} páginas detectadas")

    all_items = parse_page(html)
    print(f"  → {len(all_items)} álbumes")

    for page in range(2, total + 1):
        print(f"📡 Página {page}/{total}...")
        time.sleep(2)  # delay conservador para evitar rate limit
        html = fetch_page_with_retry(f"{base}?page={page}")
        items = parse_page(html)
        print(f"  → {len(items)} álbumes")
        all_items.extend(items)

    # ── Resolver releases → release-groups ────────────────────────────────────
    releases = [a for a in all_items if a.get("entity_type") == "release"]
    if releases:
        print(f"🔗 {len(releases)} releases → buscando release-groups en MB API...")
        for i, item in enumerate(releases, 1):
            rg_mbid = _resolve_release_to_rg(item["mbid"])
            if rg_mbid:
                item["mbid"] = rg_mbid
                item["entity_type"] = "release-group"
            else:
                print(f"  ⚠  No se encontró release-group para {item['title']!r} ({item['mbid']})")
            if i < len(releases):
                time.sleep(1)  # MB rate limit

    # Detectar si la serie tiene numeración explícita (number-column en MB)
    # Si todos los números son consecutivos desde 1 con la cuenta total,
    # asumimos numeración real; si no, renumeramos por orden de aparición.
    nums = sorted(a["number"] for a in all_items)
    has_explicit_numbering = (
        nums == list(range(1, len(nums) + 1))
    ) if nums else False

    if not has_explicit_numbering:
        # Renumerar por orden de aparición (ya vienen ordenados por página)
        for i, item in enumerate(all_items, 1):
            item["number"] = i
        print(f"ℹ️  Serie sin numeración explícita — asignados números 1-{len(all_items)}")
    else:
        all_items.sort(key=lambda x: x["number"])
        # Verificar huecos solo en series con numeración real
        nums_set = {a["number"] for a in all_items}
        expected = set(range(1, max(nums_set) + 1)) if nums_set else set()
        missing  = sorted(expected - nums_set)
        if missing:
            print(f"⚠ Huecos en numeración: {missing[:10]}{'...' if len(missing)>10 else ''}")
        else:
            print(f"✅ Lista completa ({len(all_items)} álbumes)")

    cache_file.write_text(json.dumps(all_items, ensure_ascii=False, indent=2))
    print(f"✅ {len(all_items)} álbumes scrapeados → {cache_file}")
    return all_items

def fetch_descriptions_1001(cache_file: Path) -> dict:
    """Scrape 1001albumsgenerator.com for Spotify IDs + descriptions.
    Returns dict keyed by _norm(artist)+'|||'+_norm(title)."""
    desc_cache = cache_file.parent / "descriptions_1001_cache.json"
    if desc_cache.exists():
        print(f"  📦 1001gen caché: {desc_cache}")
        return json.loads(desc_cache.read_text())

    print("  🌐 Scrapeando 1001albumsgenerator.com/albums...")
    html = curl_get("https://1001albumsgenerator.com/albums")
    if not html:
        print("  ⚠ No se pudo obtener la página")
        return {}

    rows = re.findall(
        r'href="/albums/([A-Za-z0-9]{22})"[^>]*>\s*([^<]+)</a>.*?'
        r'href="/artists/[^"]*"[^>]*>\s*([^<]+)</a>',
        html, re.DOTALL
    )
    data = {}
    for spotify_id, title, artist in rows:
        key = _norm(artist.strip()) + "|||" + _norm(title.strip())
        data[key] = {"spotify_id": spotify_id, "title": title.strip(),
                     "artist": artist.strip(), "desc": ""}

    print(f"  ✅ {len(data)} álbumes con Spotify ID")

    items = list(data.items())
    for i, (key, info) in enumerate(items):
        if i % 50 == 0:
            print(f"  📄 Desc {i}/{len(items)}...")
        dhtml = curl_get(f"https://1001albumsgenerator.com/albums/{info['spotify_id']}")
        m = re.search(r'<(?:p|div)[^>]*class="[^"]*(?:description|about)[^"]*"[^>]*>(.*?)</(?:p|div)>',
                      dhtml, re.DOTALL | re.IGNORECASE)
        if m:
            info["desc"] = re.sub(r'<[^>]+>', '', m.group(1)).strip()[:800]
        else:
            for p in re.findall(r'<p[^>]*>((?:[^<]|<(?!/?p))*)</p>', dhtml, re.DOTALL):
                clean = re.sub(r'<[^>]+>', '', p).strip()
                if len(clean) > 120:
                    info["desc"] = clean[:800]
                    break
        time.sleep(0.3)

    desc_cache.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    print(f"  💾 {desc_cache}")
    return data



def _migrate_desc_entry(entry: dict) -> dict:
    """Migrate old single 'desc' field → 'desc_lfm_album'. Non-destructive."""
    if "desc" in entry and "desc_lfm_album" not in entry:
        entry["desc_lfm_album"] = entry.pop("desc")
    for k in ("desc_lfm_album", "desc_lfm_artist", "desc_mb_album", "desc_mb_artist"):
        entry.setdefault(k, "")
    return entry


def _clean_lfm_text(text: str) -> str:
    text = re.sub(r'<a href="[^"]*last\.fm[^"]*"[^>]*>[^<]*</a>', '', text)
    return re.sub(r'<[^>]+>', '', text).strip()


def _fetch_mb_annotation(mbid: str, entity: str = "release-group") -> str:
    """Fetch MusicBrainz annotation for a release-group or artist MBID."""
    if not mbid:
        return ""
    try:
        url = f"{MB_WS}/{entity}/{mbid}?inc=annotation&fmt=json"
        req = urllib.request.Request(url, headers={
            "User-Agent": "MustHearAlbums/1.0 (https://github.com/musthear)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.loads(r.read())
        ann = data.get("annotation") or {}
        text = ann.get("text", "") if isinstance(ann, dict) else str(ann)
        return text.strip()[:800] if text and len(text.strip()) > 20 else ""
    except Exception:
        pass
    return ""


def _fetch_mb_artist_mbid(artist_name: str) -> str:
    """Search MusicBrainz for an artist MBID by name."""
    try:
        q = urllib.parse.quote(f'artist:"{artist_name}"')
        url = f"{MB_WS}/artist?query={q}&limit=1&fmt=json"
        req = urllib.request.Request(url, headers={
            "User-Agent": "MustHearAlbums/1.0 (https://github.com/musthear)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.loads(r.read())
        artists = data.get("artists", [])
        return artists[0].get("id", "") if artists else ""
    except Exception:
        pass
    return ""


def fetch_album_info_lastfm(albums: list, cache_file: Path,
                             api_key: str, api_secret: str,
                             fetch_mb: bool = True) -> dict:
    """Fetch album/artist info from Last.fm and MusicBrainz annotations.
    Cache fields: desc_lfm_album, desc_lfm_artist, desc_mb_album, desc_mb_artist.
    Migrates legacy 'desc' → 'desc_lfm_album' automatically."""
    lfm_cache = cache_file.parent / "descriptions_lastfm_cache.json"
    if lfm_cache.exists():
        raw = json.loads(lfm_cache.read_text())
        cached = {k: _migrate_desc_entry(v) for k, v in raw.items()}
        missing = [a for a in albums
                   if (_norm(a["artist"]) + "|||" + _norm(a["title"])) not in cached]
        # Also re-enrich entries missing MB fields if fetch_mb enabled
        if fetch_mb:
            missing += [a for a in albums
                        if (_norm(a["artist"]) + "|||" + _norm(a["title"])) in cached
                        and not cached[_norm(a["artist"]) + "|||" + _norm(a["title"])].get("desc_mb_album")
                        and not cached[_norm(a["artist"]) + "|||" + _norm(a["title"])].get("desc_mb_artist")]
            missing = list({id(a): a for a in missing}.values())  # deduplicate
        if not missing:
            print(f"  📦 Last.fm caché completo: {lfm_cache}")
            return cached
        print(f"  📦 Last.fm caché parcial/incompleto: {len(cached)} entradas, {len(missing)} a enriquecer")
    else:
        cached = {}
        missing = albums


    network = _LfmCompatNetwork(api_key=api_key, api_secret=api_secret)
    print(f"  🎙 Obteniendo info Last.fm + MusicBrainz de {len(missing)} álbumes...")

    for i, album in enumerate(missing):
        if i % 25 == 0:
            print(f"    {i}/{len(missing)}...")
        key = _norm(album["artist"]) + "|||" + _norm(album["title"])
        entry = _migrate_desc_entry(cached.get(key, {
            "spotify_id": "", "title": album["title"], "artist": album["artist"],
        }))

        # ── Last.fm album wiki ──
        if not entry["desc_lfm_album"]:
            try:
                lfm_album = network.get_album(album["artist"], album["title"])
                wiki = _clean_lfm_text(lfm_album.get_wiki_summary() or "")
                entry["desc_lfm_album"] = wiki[:800] if len(wiki) > 40 else ""
            except Exception:
                pass
            time.sleep(0.25)

        # ── Last.fm artist bio ──
        if not entry["desc_lfm_artist"]:
            try:
                lfm_artist = network.get_artist(album["artist"])
                bio = _clean_lfm_text(lfm_artist.get_bio_summary() or "")
                entry["desc_lfm_artist"] = bio[:800] if len(bio) > 40 else ""
            except Exception:
                pass
            time.sleep(0.25)

        # ── MusicBrainz annotations ──
        if fetch_mb:
            album_mbid = album.get("mbid", "")

            if album_mbid and not entry["desc_mb_album"]:
                entry["desc_mb_album"] = _fetch_mb_annotation(album_mbid, "release-group")
                time.sleep(1.1)

            if not entry["desc_mb_artist"]:
                artist_mbid = _fetch_mb_artist_mbid(album["artist"])
                if artist_mbid:
                    entry["desc_mb_artist"] = _fetch_mb_annotation(artist_mbid, "artist")
                time.sleep(1.1)

        cached[key] = entry

    lfm_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
    print(f"  💾 {lfm_cache}")
    return cached

def fetch_album_info(albums: list, cache_file: Path, args) -> dict:
    """Dispatcher: choose info source based on CLI args.
    Priority: --1001-albums > --lastfm-*
    Multiple sources are merged (1001gen wins for desc_lfm_album if available)."""
    desc_db = {}

    lfm_key, lfm_secret = _resolve_lastfm_credentials(args)
    use_1001 = getattr(args, "gen_1001", False)
    fetch_mb = True  # always fetch MB annotations if available

    if not any([use_1001, lfm_key]):
        print("ℹ️  Sin fuente de descripciones (usa --1001-albums o --lastfm-api-key/secret)")
        return {}

    # Layer sources from lowest to highest priority
    if lfm_key and lfm_secret:
        print("\n📡 Fuente: Last.fm + MusicBrainz")
        lfm_data = fetch_album_info_lastfm(albums, cache_file, lfm_key, lfm_secret, fetch_mb=fetch_mb)
        desc_db.update(lfm_data)

    if use_1001:
        print("\n📡 Fuente: 1001albumsgenerator.com")
        data_1001 = fetch_descriptions_1001(cache_file)
        # 1001gen wins: overwrite desc_lfm_album + spotify_id
        for k, v in data_1001.items():
            entry = _migrate_desc_entry(desc_db.get(k, {}))
            entry["spotify_id"] = v.get("spotify_id", entry.get("spotify_id", ""))
            # 1001gen legacy field "desc" maps to desc_lfm_album
            gen_desc = v.get("desc", "") or v.get("desc_lfm_album", "")
            if gen_desc:
                entry["desc_lfm_album"] = gen_desc
            desc_db[k] = entry

    total_with_any = sum(
        1 for v in desc_db.values()
        if any(v.get(f) for f in ("desc_lfm_album","desc_lfm_artist","desc_mb_album","desc_mb_artist"))
    )
    print(f"\n  📖 {total_with_any}/{len(desc_db)} álbumes con alguna descripción")
    return desc_db


# ── DATABASE ──────────────────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"[^\w]", "", (s or "").lower())


# ── Schema detection helpers ───────────────────────────────────────────────────

def _user_table_name(username: str) -> str:
    """Nombre de la tabla scrobbles per-user (schema normalizado nuevo)."""
    safe = re.sub(r'[^a-z0-9]', '_', username.lower()).strip('_')
    return f"scrobbles_{safe}"


def _scrobbles_schema(conn: sqlite3.Connection) -> str:
    """Detecta el esquema del DB de scrobbles.
    'new': tablas scrobbles_<user> + artists/albums (lastfm_cache_rym_new_normalized.db)
    'old': tabla scrobbles con columnas user/artist/album TEXT (rym_lastfm.db)
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    return "new" if "scrobbles" not in tables and "artists" in tables else "old"


def _scrobbles_get_users(conn: sqlite3.Connection) -> list[str]:
    """Lee lista de usuarios, compatible con schema old y new."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    if "users" in tables:
        return [r[0] for r in conn.execute(
            "SELECT username FROM users ORDER BY username"
        ).fetchall()]
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT user FROM scrobbles ORDER BY user"
    ).fetchall()]


def get_users(db_path: str) -> list[str]:
    """
    Lee usuarios desde must_hear.db (tabla users) o desde rym_lastfm.db (tabla scrobbles).
    Detecta automáticamente el esquema disponible.
    """
    with sqlite3.connect(db_path) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "users" in tables:
            rows = c.execute("SELECT username FROM users ORDER BY username").fetchall()
        else:
            rows = c.execute("SELECT DISTINCT user FROM scrobbles ORDER BY user").fetchall()
    return [r[0] for r in rows]


def get_user_albums_from_scrobbles(scrobbles_db: str, user: str) -> set[tuple]:
    """Lee scrobbles de la DB. Devuelve set de (norm_artist, norm_album).
    Compatible con schema old (rym_lastfm.db) y new (lastfm_cache_rym_new_normalized.db)."""
    with sqlite3.connect(scrobbles_db) as c:
        if _scrobbles_schema(c) == "new":
            tbl = _user_table_name(user)
            exists = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            if not exists:
                return set()
            rows = c.execute(f"""
                SELECT ar.name, al.name
                FROM {tbl} sc
                JOIN artists ar ON ar.id = sc.artist_id
                JOIN albums  al ON al.id = sc.album_id
                WHERE sc.album_id IS NOT NULL
            """).fetchall()
        else:
            rows = c.execute(
                "SELECT artist, album FROM scrobbles WHERE user=? AND album IS NOT NULL AND album != ''",
                (user,)
            ).fetchall()
    return {(_norm(r[0]), _norm(r[1])) for r in rows}


def get_user_albums_from_must_hear(mh_conn: sqlite3.Connection,
                                    user: str) -> set[tuple]:
    """
    Lee user_heard de must_hear.db.
    Devuelve set de (norm_artist, norm_album) para los álbumes marcados como escuchados.
    """
    rows = mh_conn.execute("""
        SELECT ar.name, al.name
        FROM user_heard uh
        JOIN users u  ON u.id  = uh.user_id
        JOIN albums al ON al.id = uh.album_id
        JOIN artists ar ON ar.id = al.artist_id
        WHERE u.username = ?
    """, (user,)).fetchall()
    return {(_norm(r[0]), _norm(r[1])) for r in rows}


def populate_user_heard(mh_conn: sqlite3.Connection,
                         user: str,
                         collection_slug: str,
                         scrobbles_db: str):
    """
    Cruza los scrobbles del usuario contra los álbumes de la colección
    y puebla user_heard en must_hear.db.
    Solo inserta filas nuevas (INSERT OR IGNORE).
    """
    user_row = mh_conn.execute(
        "SELECT id FROM users WHERE username=?", (user,)
    ).fetchone()
    if not user_row:
        return 0
    user_id = user_row[0]

    # Álbumes de la colección
    coll_albums = mh_conn.execute("""
        SELECT al.id, ar.name, al.name
        FROM collection_albums ca
        JOIN collections c  ON c.id  = ca.collection_id
        JOIN albums al      ON al.id = ca.album_id
        JOIN artists ar     ON ar.id = al.artist_id
        WHERE c.slug = ?
    """, (collection_slug,)).fetchall()

    if not coll_albums:
        return 0

    # Scrobbles del usuario
    user_nk_set = get_user_albums_from_scrobbles(scrobbles_db, user)

    inserted = 0
    for album_id, artist_name, album_name in coll_albums:
        # check_heard logic inline (substring match)
        a_n = _norm(artist_name)
        t_n = _norm(album_name)
        heard = False
        for ua, ut in user_nk_set:
            if not ut:
                continue
            title_match = (t_n == ut or t_n in ut or
                           (ut in t_n and len(ut) >= len(t_n) * 0.8))
            if not title_match:
                continue
            if not a_n or a_n in ua or ua in a_n:
                heard = True
                break
        if heard:
            mh_conn.execute(
                "INSERT OR IGNORE INTO user_heard (user_id, album_id) VALUES (?,?)",
                (user_id, album_id)
            )
            inserted += 1
    mh_conn.commit()
    return inserted


def get_user_albums(db_path: str, user: str) -> set[tuple]:
    """Backwards-compat wrapper: lee de rym_lastfm.db (scrobbles)."""
    return get_user_albums_from_scrobbles(db_path, user)

_HEARD_INDEX: dict[int, tuple] = {}   # id(user_albums) -> (user_albums, big, starts, by_title)
_HEARD_INDEX_LOCK = threading.Lock()


def _heard_index(user_albums: set) -> tuple:
    """Índice de títulos de un set de (artista, título) normalizados.
    Guarda referencia al set para que su id() no se reutilice."""
    key = id(user_albums)
    hit = _HEARD_INDEX.get(key)
    if hit is not None and hit[0] is user_albums:
        return hit
    by_title: dict[str, list[str]] = {}
    for ua, ut in user_albums:
        if ut:
            by_title.setdefault(ut, []).append(ua)
    titles = list(by_title)
    # _norm deja solo \w, así que \x00 no aparece en ningún título
    big = "\x00".join(titles)
    starts, pos = [], 0
    for t in titles:
        starts.append(pos)
        pos += len(t) + 1
    entry = (user_albums, big, starts, titles, by_title, {})
    with _HEARD_INDEX_LOCK:
        _HEARD_INDEX[key] = entry
    return entry


def check_heard(user_albums: set, album: dict) -> bool:
    """Igual que _check_heard_slow pero con índice de títulos (mismas reglas)
    y resultados memorizados por (artista, título) para cada set de usuario."""
    a_n = _norm(album["artist"])
    t_n = _norm(album["title"])
    if not t_n:
        return False
    entry = _heard_index(user_albums)
    memo = entry[5]
    hit = memo.get((a_n, t_n))
    if hit is None:
        hit = memo[(a_n, t_n)] = _check_heard_indexed(entry, a_n, t_n)
    return hit


def _check_heard_indexed(entry: tuple, a_n: str, t_n: str) -> bool:
    import bisect
    _, big, starts, titles, by_title, _memo = entry
    cands: set[str] = set()
    # t_n == ut o t_n in ut: buscar t_n en el texto con todos los títulos
    i = big.find(t_n)
    while i != -1:
        cands.add(titles[bisect.bisect_right(starts, i) - 1])
        i = big.find(t_n, i + 1)
    # ut in t_n con len(ut) >= 0.8·len(t_n): subcadenas largas de t_n
    L = len(t_n)
    for k in range((4 * L + 4) // 5, L):
        for j in range(L - k + 1):
            sub = t_n[j:j + k]
            if sub in by_title:
                cands.add(sub)
    for ut in cands:
        for ua in by_title[ut]:
            if not a_n or a_n in ua or ua in a_n:
                return True
    return False


def _check_heard_slow(user_albums: set, album: dict) -> bool:
    """Match by normalized (title, artist).
    Title: canonical title must be contained in the scrobble title OR vice-versa
           (handles remasters, editions, bonus discs, e.g.
            'boston' matches 'boston2000remaster', 'bostondeluxeedition', etc.)
    Artist: fuzzy substring match in either direction.
    """
    a_n = _norm(album["artist"])
    t_n = _norm(album["title"])
    if not t_n:
        return False
    for ua, ut in user_albums:
        if not ut:
            continue
        # Title match: exact, canonical-in-scrobble, or scrobble-in-canonical (min 80% length)
        title_match = (
            t_n == ut or
            t_n in ut or
            (ut in t_n and len(ut) >= len(t_n) * 0.8)
        )
        if not title_match:
            continue
        # Artist match: substring in either direction
        if not a_n or a_n in ua or ua in a_n:
            return True
    return False

# ── YOUTUBE PRE-FETCH ────────────────────────────────────────────────────────

def _yt_search(query: str, proxy: str = "", cookies_browser: str = "") -> str | None:
    """Return first non-live YouTube video ID for query using yt-dlp.

    Returns:
        str (11 chars) — video found
        ""             — YouTube responded but no usable result (skip this album)
        None           — connection/proxy/timeout error; caller should NOT cache
    """
    cmd = [
        "yt-dlp", "--no-playlist", "--get-id", "--quiet",
        "--socket-timeout", "8",
        "--retries", "0",           # no internal yt-dlp retry loops
        "--extractor-retries", "0", # no extractor retries either
        # skip live streams and upcoming premieres (they cause hangs with --get-id)
        "--match-filter", "!is_live & live_status != is_upcoming",
        f"ytsearch3:{query}",       # fetch 3 candidates so filter has fallbacks
    ]
    if proxy:
        cmd += ["--proxy", proxy]
    if cookies_browser:
        cmd += ["--cookies-from-browser", cookies_browser]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return None  # network stall → do not cache, let next run retry
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        # YouTube-side blocks: age gate, unavailable, private — not a proxy fault
        _YT_SKIP = ("Sign in to confirm your age", "Video unavailable",
                    "This video is private", "has been removed", "not available")
        if any(s in err for s in _YT_SKIP):
            return ""   # skip permanently
        # Rate limit from YouTube (not proxy fault): back off but don't kill proxy
        if "HTTP Error 429" in err or "Too Many Requests" in err:
            print(f"  [yt-dlp 429] rate-limit — {query[:60]}")
            return None  # do not cache
        hint = err.splitlines()[-1] if err else "sin stderr"
        print(f"  [yt-dlp rc={r.returncode}] {hint[:120]}")
        return None  # proxy/connection error → do not cache
    # ytsearch3: may return up to 3 IDs, one per line; take the first valid one
    for line in r.stdout.splitlines():
        vid = line.strip()
        if len(vid) == 11:
            return vid
    return ""


def fetch_youtube_ids(albums: list, cache_file: Path, force: bool = False) -> dict:
    """Pre-fetch YouTube video IDs for all albums.
    Returns dict keyed by mbid → video_id (str, may be "").
    Uses YouTube search page HTML scrape — no API key needed.
    Albums that already have yt_id set are never re-queried."""
    yt_cache = cache_file.parent / "youtube_cache.json"
    if yt_cache.exists() and not force:
        cached = json.loads(yt_cache.read_text())
    else:
        cached = {}

    # Pre-populate from albums that already have yt_id (e.g. from DB)
    for a in albums:
        if a.get("yt_id") and a.get("mbid"):
            cached[a["mbid"]] = a["yt_id"]

    # Only search for albums without yt_id that are missing/empty in cache.
    # Also treat cached None (from old runs before this fix) as retryable.
    missing = [
        a for a in albums
        if a.get("mbid")
        and not a.get("yt_id")
        and (force or a["mbid"] not in cached or cached[a["mbid"]] in ("", None))
    ]
    if not missing:
        print(f"  📦 YouTube caché completo: {yt_cache}")
        return cached
    print(f"  📦 YouTube caché: {sum(1 for v in cached.values() if v)}/{len(cached)} con vídeo, "
          f"{len(missing)} a buscar")

    print(f"  🎬 Buscando {len(missing)} vídeos en YouTube (yt-dlp)...")
    for i, album in enumerate(missing):
        if i % 25 == 0:
            print(f"    {i}/{len(missing)}...")
        q   = f"{album['artist']} {album['title']} full album"
        own = base_propia.enlace(base_propia.disco(album["artist"], album["title"]), "youtube")
        if own:
            cached[album["mbid"]] = own
            continue
        vid = _yt_search(q)
        if vid is None:
            # Transient error (timeout/network) — store "" so next run retries,
            # rather than None which would be serialised as JSON null and never retried.
            cached[album["mbid"]] = ""
        else:
            cached[album["mbid"]] = vid
        # Periodic save so a crash or ^C doesn't lose all progress
        if (i + 1) % 25 == 0 or (i + 1) == len(missing):
            yt_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
        time.sleep(0.5)

    yt_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
    found = sum(1 for v in cached.values() if v)
    print(f"  💾 {yt_cache} ({found}/{len(cached)} encontrados)")
    return cached



# ── RATEYOURMUSIC FETCH ──────────────────────────────────────────────────────

RYM_URL_RE = re.compile(r'https://rateyourmusic\.com/release/[a-z]+/[^/]+/[^/]+/?')

def fetch_rym_urls(albums: list, cache_file: Path,
                   searxng: str = "http://localhost:8485",
                   key_field: str = "mbid") -> dict:
    """Search RateYourMusic URLs via local SearXNG instance.
    key_field: 'mbid' for 1001/RS collections, 'normkey' for Scaruffi.
    Returns dict keyed by key_field value → rym URL string ('' if not found)."""
    rym_cache_path = cache_file.parent / "rym_cache.json"
    if rym_cache_path.exists():
        cached = json.loads(rym_cache_path.read_text())
        missing = []
        for a in albums:
            k = a[key_field] if key_field == "mbid" else (_norm(a["artist"]) + "|||" + _norm(a["title"]))
            if k and k not in cached:
                missing.append(a)
        if not missing:
            found = sum(1 for v in cached.values() if v)
            print(f"  📦 RYM caché completo: {found}/{len(cached)} con URL")
            return cached
        print(f"  📦 RYM caché parcial: {len(cached)} OK, {len(missing)} pendientes")
    else:
        cached = {}
        missing = albums

    print(f"  🔍 Buscando {len(missing)} álbumes en RateYourMusic via SearXNG ({searxng})...")
    errors = 0
    for i, album in enumerate(missing):
        if i % 25 == 0:
            print(f"    {i}/{len(missing)}...")
        k = album[key_field] if key_field == "mbid" else (_norm(album["artist"]) + "|||" + _norm(album["title"]))
        if not k:
            continue

        q   = urllib.parse.quote_plus(f"{album['artist']} - {album['title']} site:rateyourmusic.com")
        url = f"{searxng}/search?q={q}&format=json&categories=general"
        try:
            req  = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
            results = data.get("results", [])
            rym_url = ""
            for result in results:
                href = result.get("url", "")
                if RYM_URL_RE.match(href):
                    rym_url = href.rstrip("/")
                    break
            cached[k] = rym_url
        except Exception as e:
            errors += 1
            cached[k] = ""
            if errors <= 3:
                print(f"    ⚠ Error SearXNG ({album['artist']} — {album['title']}): {e}")

        time.sleep(0.4)

    rym_cache_path.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
    found = sum(1 for v in cached.values() if v)
    print(f"  💾 {rym_cache_path} ({found}/{len(cached)} encontrados, {errors} errores)")
    if errors > 3:
        print(f"  ⚠ {errors} errores totales — ¿está SearXNG corriendo en {searxng}?")
    return cached


# ── MUSICBRAINZ GENRE FETCH ──────────────────────────────────────────────────

# Genres too generic / meta to be useful for filtering
GENRE_BLACKLIST = {
    "seen live", "electronic", "pop", "rock", "music", "indie",
    "alternative", "experimental", "ambient", "noise", "progressive",
    "contemporary", "modern", "classic", "traditional", "americana",
    "lo-fi", "lo fi", "chillout", "chill", "downtempo", "adult contemporary",
    "easy listening", "background music", "world", "world music",
    "singer-songwriter", "singer songwriter", "acoustic", "instrumental",
    "australian", "british", "american", "canadian", "french", "german",
    "spanish", "japanese", "swedish", "norwegian", "irish",
}

def fetch_genres_musicbrainz(albums: list, cache_file: Path) -> dict:
    """Fetch genres for each release-group from MusicBrainz API.
    Returns dict keyed by mbid → list[str] of genres (filtered by blacklist)."""
    genre_cache_path = cache_file.parent / "genres_mb_cache.json"
    if genre_cache_path.exists():
        cached = json.loads(genre_cache_path.read_text())
        missing = [a for a in albums if a["mbid"] not in cached]
        if not missing:
            print(f"  📦 Géneros MB caché completo: {genre_cache_path}")
            return cached
        print(f"  📦 Géneros MB caché parcial: {len(cached)} OK, {len(missing)} pendientes")
    else:
        cached = {}
        missing = albums

    print(f"  🎸 Obteniendo géneros de MusicBrainz para {len(missing)} álbumes...")
    for i, album in enumerate(missing):
        if i % 50 == 0:
            print(f"    {i}/{len(missing)}...")
        url = f"{MB_WS}/release-group/{album['mbid']}?inc=genres&fmt=json"
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "MustHearAlbums/1.0 (https://github.com/musthear)",
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=600) as r:
                data = json.loads(r.read())
            genres = [
                g["name"].lower() for g in data.get("genres", [])
                if g.get("count", 1) >= 1
                and g["name"].lower() not in GENRE_BLACKLIST
                and len(g["name"]) > 2
            ]
            # Sort by vote count descending, keep top 6
            genres_with_count = [
                (g["name"].lower(), g.get("count", 1))
                for g in data.get("genres", [])
                if g["name"].lower() not in GENRE_BLACKLIST and len(g["name"]) > 2
            ]
            genres_with_count.sort(key=lambda x: x[1], reverse=True)
            cached[album["mbid"]] = [g for g, _ in genres_with_count[:6]]
        except Exception as e:
            cached[album["mbid"]] = []
        time.sleep(1.1)  # MB rate limit: 1 req/sec

    genre_cache_path.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
    total_with = sum(1 for v in cached.values() if v)
    print(f"  💾 {genre_cache_path} ({total_with}/{len(cached)} álbumes con géneros)")
    return cached

# ── HTML GENERATION ───────────────────────────────────────────────────────────

COVER_PLACEHOLDER = "data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20width=%22250%22%20height=%22250%22%20viewBox=%220%200%20250%20250%22%3E%3Crect%20width=%22250%22%20height=%22250%22%20fill=%22%23111%22/%3E%3Ccircle%20cx=%22125%22%20cy=%22125%22%20r=%2260%22%20fill=%22none%22%20stroke=%22%23333%22%20stroke-width=%222%22/%3E%3Ccircle%20cx=%22125%22%20cy=%22125%22%20r=%228%22%20fill=%22%23333%22/%3E%3C/svg%3E"

def album_to_json(album: dict, heard: bool, desc_db: dict = None,
                   yt_cache: dict = None, genre_cache: dict = None,
                   rym_cache: dict = None) -> dict:
    key  = _norm(album.get("artist","")) + "|||" + _norm(album.get("title",""))
    raw  = (desc_db or {}).get(key, {})
    info = _migrate_desc_entry(dict(raw))  # ensure new fields present
    return {
        "n":              album["number"],
        "title":          album["title"],
        "artist":         album["artist"],
        "year":           album["year"],
        "mbid":           album["mbid"],
        "heard":          heard,
        "cover":          f"{CAA}/{album['mbid']}/front-250",
        "spotify_id":     info.get("spotify_id", ""),
        "spotify_url":    info.get("spotify_url", ""),
        "desc_lfm_album": info.get("desc_lfm_album", ""),
        "desc_lfm_artist":info.get("desc_lfm_artist", ""),
        "desc_mb_album":  info.get("desc_mb_album", ""),
        "desc_mb_artist": info.get("desc_mb_artist", ""),
        "yt_id":          (yt_cache or {}).get(album["mbid"], ""),
        "genres":         (genre_cache or {}).get(album["mbid"], []),
        "rym":            (rym_cache or {}).get(album["mbid"], ""),
    }

def render_user_html(user: str, albums_data: list[dict], series_name: str,
                     data_file: str = "data/albums.json",
                     source_url: str = "",
                     users_list: list | None = None) -> str:
    heard_count   = sum(1 for a in albums_data if a["heard"])
    pending_count = len(albums_data) - heard_count
    pct           = round(heard_count / len(albums_data) * 100, 1) if albums_data else 0
    users_js      = json.dumps(
        [{"user": u["user"], "file": u["file"]} for u in (users_list or [])],
        ensure_ascii=False
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{user} — {series_name}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<!-- Umami Analytics -->
<script
    defer
    src="https://cloud.umami.is/script.js"
    data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"
></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg:       #0a0a0a;
    --surface:  #111111;
    --border:   #1e1e1e;
    --accent:   #e8ff47;
    --heard:    #e8ff47;
    --pending:  #ff4747;
    --text:     #e0e0e0;
    --muted:    #555;
    --gap:      6px;
    --panel:    390px;
    --header-h: 80px;
  }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html {{ scroll-behavior: smooth; }}
  body {{
    background: var(--bg);
    color: var(--text);
    font-family: 'DM Sans', sans-serif;
    min-height: 100vh;
    overflow-x: hidden;
  }}

  /* ── LAYOUT: header top strip, grid left, panel fixed right ── */
  header {{
    position: fixed; top: 0; left: 0; right: var(--panel);
    height: var(--header-h);
    z-index: 100;
    background: rgba(10,10,10,.97);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
    border-right: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
  }}
  /* ── MH unified nav row ── */
  .mh-r1 {{ display:flex; align-items:center; gap:10px; padding:0 16px; height:40px; flex-shrink:0; }}
  .mh-title {{ font-family:'Bebas Neue',sans-serif; font-size:1rem; letter-spacing:.1em; color:var(--text); white-space:nowrap; flex-shrink:0; }}
  .mh-nav {{ display:flex; gap:2px; flex-shrink:0; }}
  .mh-na {{ font-family:'DM Mono',monospace; font-size:.58rem; letter-spacing:.07em; text-transform:uppercase; color:var(--muted); text-decoration:none; padding:2px 7px; border-radius:3px; transition:all .12s; }}
  .mh-na:hover {{ color:var(--text); background:rgba(255,255,255,.06); }}
  .mh-na.on {{ color:var(--accent); background:rgba(255,255,255,.04); }}
  .mh-usr {{ position:relative; margin-left:auto; flex-shrink:0; }}
  .mh-usr-b {{ display:flex; align-items:center; gap:4px; background:none; border:1px solid var(--border); border-radius:4px; color:var(--muted); font-family:'DM Mono',monospace; font-size:.6rem; padding:3px 8px; cursor:pointer; white-space:nowrap; line-height:1.2; }}
  .mh-usr-b:hover {{ color:var(--text); border-color:var(--accent); }}
  .mh-usr-d {{ display:none; position:absolute; right:0; top:calc(100% + 4px); background:#0f0f0f; border:1px solid var(--border); border-radius:6px; padding:4px; min-width:130px; z-index:300; box-shadow:0 4px 16px rgba(0,0,0,.5); }}
  .mh-usr-d.open {{ display:block; }}
  .mh-usr-o {{ display:block; padding:4px 10px; border-radius:3px; font-family:'DM Mono',monospace; font-size:.6rem; color:var(--muted); text-decoration:none; cursor:pointer; white-space:nowrap; }}
  .mh-usr-o:hover {{ background:var(--border); color:var(--text); }}
  .mh-usr-o.cur {{ color:var(--accent); }}
  /* ── Controls row ── */
  .hdr-r2 {{ display:flex; align-items:center; gap:8px; padding:0 16px; height:40px; flex-shrink:0; border-top:1px solid var(--border); overflow:hidden; }}
  .header-sub {{
    font-family: 'DM Mono', monospace; font-size: .62rem;
    color: var(--muted); line-height: 1.5; flex-shrink: 0; white-space:nowrap;
  }}

  /* ── PROGRESS BAR ── */
  .progress-wrap {{ width: 110px; flex-shrink: 0; }}
  .progress-bar {{
    height: 3px; background: var(--border); border-radius: 2px; overflow: hidden;
  }}
  .progress-fill {{
    height: 100%; background: var(--accent); border-radius: 2px;
    width: {pct}%;
  }}
  .progress-label {{
    font-family: 'DM Mono', monospace; font-size: .6rem; color: var(--muted); margin-top: 3px;
  }}
  .progress-label span {{ color: var(--accent); }}

  /* ── CONTROLS ── */
  .controls {{ display: flex; align-items: center; gap: 8px; margin-left: auto; flex-shrink: 0; }}
  .filter-btn {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 5px 11px; border-radius: 3px;
    border: 1px solid var(--border); background: transparent;
    color: var(--muted); cursor: pointer; transition: all .15s;
  }}
  .filter-btn:hover {{ border-color: var(--muted); color: var(--text); }}
  .filter-btn.active {{ border-color: var(--accent); color: var(--accent); background: rgba(232,255,71,.06); }}
  .search-box {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    padding: 5px 10px; background: var(--surface);
    border: 1px solid var(--border); border-radius: 3px;
    color: var(--text); width: 160px; outline: none; transition: border-color .15s;
  }}
  .search-box:focus {{ border-color: var(--accent); }}
  .search-box::placeholder {{ color: var(--muted); }}

  /* ── GENRE DROPDOWN ── */
  .genre-wrap {{ position: relative; }}
  .genre-btn {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 5px 11px; border-radius: 3px;
    border: 1px solid var(--border); background: transparent;
    color: var(--muted); cursor: pointer; transition: all .15s;
    display: flex; align-items: center; gap: 5px; white-space: nowrap;
  }}
  .genre-btn:hover {{ border-color: var(--muted); color: var(--text); }}
  .genre-btn.active {{ border-color: var(--accent); color: var(--accent); background: rgba(232,255,71,.06); }}
  .genre-btn .badge {{
    background: var(--accent); color: #000; border-radius: 10px;
    padding: 1px 6px; font-size: .58rem; font-weight: 700;
  }}
  .genre-dropdown {{
    display: none; position: fixed;
    background: #161616; border: 1px solid var(--border); border-radius: 4px;
    z-index: 9999; min-width: 220px; max-height: 360px;
    overflow-y: auto; padding: 6px 0;
    scrollbar-width: thin; scrollbar-color: var(--border) transparent;
    box-shadow: 0 8px 32px rgba(0,0,0,.6);
  }}
  .genre-dropdown.open {{ display: block; }}
  .genre-dropdown-header {{
    padding: 6px 12px 4px;
    font-family: 'DM Mono', monospace; font-size: .6rem;
    letter-spacing: .15em; text-transform: uppercase; color: var(--muted);
    border-bottom: 1px solid var(--border); margin-bottom: 4px;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .genre-clear {{ color: var(--pending); cursor: pointer; font-size: .58rem; }}
  .genre-clear:hover {{ color: #ff7070; }}
  .genre-item {{
    display: flex; align-items: center; gap: 8px;
    padding: 5px 12px; cursor: pointer; transition: background .1s;
  }}
  .genre-item:hover {{ background: var(--surface); }}
  .genre-item input {{ accent-color: var(--accent); cursor: pointer; flex-shrink: 0; }}
  .genre-item label {{
    font-family: 'DM Mono', monospace; font-size: .7rem; color: var(--text);
    cursor: pointer; flex: 1;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .genre-item label .genre-count {{
    color: var(--muted); font-size: .6rem;
  }}

  /* ── GRID SLIDER ── */
  .grid-sizer {{ display: flex; align-items: center; gap: 6px; }}
  .grid-sizer span {{
    font-family: 'DM Mono', monospace; font-size: .6rem;
    color: var(--muted); min-width: 26px; text-align: right;
  }}
  #grid-slider {{
    -webkit-appearance: none; appearance: none;
    width: 80px; height: 3px; background: var(--border); border-radius: 2px; outline: none; cursor: pointer;
  }}
  #grid-slider::-webkit-slider-thumb {{
    -webkit-appearance: none; width: 11px; height: 11px; border-radius: 50%;
    background: var(--accent); cursor: pointer;
  }}
  #grid-slider::-moz-range-thumb {{
    width: 11px; height: 11px; border-radius: 50%;
    background: var(--accent); border: none; cursor: pointer;
  }}

  /* ── GRID AREA ── */
  #main {{
    margin-top: var(--header-h);
    margin-right: var(--panel);
    padding: 16px 20px 60px;
    position: relative;
    z-index: 0;
  }}
  .count-bar {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    color: var(--muted); margin-bottom: 12px; display: flex; gap: 16px; flex-wrap: wrap;
  }}
  .count-bar b {{ color: var(--text); }}
  #grid {{
    display: grid;
    grid-template-columns: repeat(10, 1fr);
    gap: var(--gap);
  }}

  /* ── CARD ── */
  .card {{
    position: relative; aspect-ratio: 1; border-radius: 3px;
    overflow: hidden; cursor: pointer;
    transition: transform .15s;
  }}
  .card:hover {{ transform: scale(1.05); z-index: 10; }}
  .card.hidden {{ display: none; }}
  .card.active-card {{ outline: 2px solid var(--accent); outline-offset: 2px; z-index: 11; }}
  .card img {{
    width: 100%; height: 100%; object-fit: cover; display: block; background: var(--surface);
  }}
  .card::before {{
    content: ''; position: absolute; top: 5px; right: 5px;
    width: 7px; height: 7px; border-radius: 50%; z-index: 3;
  }}
  .card.heard::before  {{ background: var(--heard); box-shadow: 0 0 5px var(--heard); }}
  .card.pending::before {{ background: var(--pending); box-shadow: 0 0 5px var(--pending); }}
  .card-overlay {{
    position: absolute; inset: 0;
    background: linear-gradient(0deg, rgba(0,0,0,.9) 0%, rgba(0,0,0,0) 55%);
    opacity: 0; transition: opacity .18s;
    display: flex; flex-direction: column; justify-content: flex-end;
    padding: 7px; z-index: 2;
  }}
  .card:hover .card-overlay {{ opacity: 1; }}
  .card-num   {{ font-family: 'Bebas Neue', sans-serif; font-size: .85rem; color: var(--accent); line-height: 1; }}
  .card-title {{ font-size: .6rem; font-weight: 500; color: #fff; line-height: 1.3;
                 overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }}
  .card-artist {{ font-size: .55rem; color: var(--muted); margin-top: 2px;
                  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}

  /* ── PANEL (sidebar on desktop, hidden overlay on mobile) ── */
  #panel {{
    position: fixed; top: 0; right: 0; bottom: 0; width: var(--panel);
    background: #0c0c0c;
    border-left: 1px solid var(--border);
    z-index: 200;
    display: flex; flex-direction: column;
    overflow: hidden;
  }}
  /* Panel top strip (mirrors header height) */
  .panel-topbar {{
    height: var(--header-h);
    border-bottom: 1px solid var(--border);
    display: flex; align-items: center;
    padding: 0 16px;
    flex-shrink: 0;
  }}
  .panel-topbar-label {{
    font-family: 'DM Mono', monospace; font-size: .6rem;
    letter-spacing: .18em; text-transform: uppercase; color: var(--muted);
  }}

  .panel-cover {{
    width: 100%; aspect-ratio: 1; flex-shrink: 0;
    position: relative; background: var(--surface);
    max-height: 190px; overflow: hidden;
  }}
  .panel-cover img {{
    width: 100%; height: 100%; object-fit: cover; display: block;
  }}
  .panel-cover-status {{
    position: absolute; bottom: 8px; left: 8px;
    font-family: 'DM Mono', monospace; font-size: .6rem;
    letter-spacing: .12em; text-transform: uppercase;
    padding: 2px 7px; border-radius: 2px;
  }}
  .panel-cover-status.heard   {{ background: var(--heard); color: #000; }}
  .panel-cover-status.pending {{ background: var(--pending); color: #fff; }}

  .panel-body {{
    flex: 1; overflow-y: auto; padding: 16px;
    scrollbar-width: thin; scrollbar-color: var(--border) transparent;
  }}
  .panel-body::-webkit-scrollbar {{ width: 3px; }}
  .panel-body::-webkit-scrollbar-thumb {{ background: var(--border); border-radius: 2px; }}

  .panel-empty {{
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    height: 100%; gap: 8px;
    font-family: 'DM Mono', monospace; font-size: .75rem; color: var(--muted); text-align: center;
  }}
  .panel-empty-icon {{ font-size: 2rem; opacity: .3; }}

  .panel-num    {{ font-family: 'DM Mono', monospace; font-size: .62rem; color: var(--accent); letter-spacing: .15em; margin-bottom: 4px; }}
  .panel-title  {{ font-family: 'Bebas Neue', sans-serif; font-size: 1.5rem; letter-spacing: .04em; color: var(--text); line-height: 1.05; margin-bottom: 3px; }}
  .panel-artist {{ font-size: .82rem; color: var(--muted); margin-bottom: 2px; }}
  .panel-year   {{ font-family: 'DM Mono', monospace; font-size: .68rem; color: var(--muted); margin-bottom: 12px; }}
  .panel-genres {{
    display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 14px;
  }}
  .panel-genre-tag {{
    font-family: 'DM Mono', monospace; font-size: .6rem;
    padding: 2px 8px; border-radius: 2px;
    background: rgba(232,255,71,.08); border: 1px solid rgba(232,255,71,.2);
    color: rgba(232,255,71,.7); letter-spacing: .05em;
  }}
  .panel-divider {{ height: 1px; background: var(--border); margin: 12px 0; }}
  .panel-section-label {{
    font-family: 'DM Mono', monospace; font-size: .58rem;
    letter-spacing: .18em; text-transform: uppercase; color: var(--muted); margin-bottom: 6px;
  }}
  .panel-bio {{
    font-size: .76rem; color: #aaa; line-height: 1.65;
    max-height: 140px; overflow-y: auto;
    scrollbar-width: thin; scrollbar-color: var(--border) transparent;
  }}
  .panel-bio::-webkit-scrollbar {{ width: 3px; }}
  .panel-bio::-webkit-scrollbar-thumb {{ background: var(--border); }}
  .panel-bio-loading {{ font-family: 'DM Mono', monospace; font-size: .7rem; color: var(--muted); font-style: italic; }}
  .desc-block {{ margin-bottom: 10px; }}
  .desc-source-label {{
    font-family: 'DM Mono', monospace; font-size: .52rem;
    letter-spacing: .14em; text-transform: uppercase;
    color: var(--muted); margin-bottom: 3px;
    display: flex; align-items: center; gap: 5px;
  }}
  .desc-source-label::before {{
    content: ''; display: inline-block; width: 6px; height: 6px;
    border-radius: 50%; background: currentColor; flex-shrink: 0;
  }}
  .desc-source-label.lfm {{ color: #d51007; }}
  .desc-source-label.mb  {{ color: #ba478f; }}
  .desc-source-label.artist {{ color: #6a9fb5; }}
  .desc-source-text {{ font-size: .75rem; color: #aaa; line-height: 1.6; }}

  .panel-links {{ display: flex; gap: 7px; flex-wrap: wrap; margin-top: 12px; }}
  .panel-link {{
    font-family: 'DM Mono', monospace; font-size: .62rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 4px 10px; border-radius: 3px;
    border: 1px solid var(--border); color: var(--muted);
    text-decoration: none; transition: all .15s;
  }}
  .panel-link.rym{{border-color:#5baadb;color:#5baadb}}
  .panel-link.rym:hover{{background:rgba(48,81,159,.08)}}

  .panel-yt-wrap {{
    margin-top: 14px; border-radius: 4px; overflow: hidden;
    background: var(--surface); border: 1px solid var(--border);
  }}
  .panel-yt-wrap iframe {{ display: block; width: 100%; height: 150px; border: none; }}
  .panel-yt-placeholder {{
    height: 70px; display: flex; align-items: center; justify-content: center;
    font-family: 'DM Mono', monospace; font-size: .68rem; color: var(--muted);
  }}

  /* ── MISC ── */
  .back-link {{ font-family: 'DM Mono', monospace; font-size: .68rem; color: var(--muted); text-decoration: none; }}
  .back-link:hover {{ color: var(--text); }}
  #empty {{ display: none; text-align: center; padding: 60px 0; font-family: 'DM Mono', monospace; color: var(--muted); font-size: .75rem; }}
  .page-footer {{
    position: fixed; bottom: 0; left: 0; right: var(--panel);
    height: 28px; background: rgba(10,10,10,.95);
    border-top: 1px solid var(--border);
    display: flex; align-items: center; padding: 0 16px;
    font-family: 'DM Mono', monospace; font-size: .58rem; color: var(--muted);
    z-index: 50;
  }}
  .page-footer a {{ color: var(--muted); text-decoration: underline; }}
  .page-footer a:hover {{ color: var(--text); }}

  /* ── CLOSE BUTTON (visible only on mobile) ── */
  .panel-close-btn {{
    display: none;
    position: absolute; top: 13px; right: 13px;
    width: 34px; height: 34px; border-radius: 50%;
    background: rgba(255,255,255,.07); border: 1px solid var(--border);
    color: var(--text); font-size: 1rem; line-height: 1; cursor: pointer;
    align-items: center; justify-content: center; z-index: 10;
    transition: background .15s; flex-shrink: 0;
  }}
  .panel-close-btn:hover {{ background: rgba(255,255,255,.18); }}

  @media (max-width: 600px) {{
    /* ── Header: full width, wraps to two rows ── */
    header {{
      right: 0;
      height: auto; min-height: var(--header-h);
      flex-wrap: wrap; align-items: center;
      padding: 8px 12px; gap: 6px 10px;
      overflow: visible;
    }}
    .header-title {{ font-size: 1.3rem; }}
    .header-sub   {{ font-size: .6rem; }}

    /* Controls: own row, scroll horizontally so nothing wraps */
    .controls {{
      flex: 0 0 100%; margin-left: 0;
      overflow-x: auto; flex-wrap: nowrap;
      gap: 6px; padding: 6px 0 2px;
      border-top: 1px solid var(--border);
      scrollbar-width: none;
    }}
    .controls::-webkit-scrollbar {{ display: none; }}
    .search-box  {{ width: 120px; flex-shrink: 0; }}
    .genre-wrap, .grid-sizer, .filter-btn {{ flex-shrink: 0; }}

    /* Grid area */
    #main {{ padding: 12px 10px 60px; margin-right: 0; }}

    /* Panel: full-screen overlay, hidden by default */
    #panel {{
      inset: 0; width: 100%; border-left: none;
      transform: translateY(105%);
      transition: transform .28s cubic-bezier(.4,0,.2,1);
    }}
    #panel.panel-open {{ transform: translateY(0); }}
    .panel-close-btn {{ display: flex; }}
    .panel-cover {{ max-height: 50vw; }}
    .panel-yt-wrap iframe {{ height: 200px; }}
  }}
</style>
</head>
<body>

<header>
  <div class="mh-r1">
    <div class="mh-title">{series_name}</div>
    <nav class="mh-nav">
      <a class="mh-na on" href="index.html">Colección</a>
      <a class="mh-na" href="../index_alternativo.html">Explorador</a>
      <a class="mh-na" href="../rym_genre_tree.html">Géneros RYM</a>
      <a class="mh-na" href="../estadisticas.html">Estadísticas</a>
    </nav>
    <div class="mh-usr">
      <button class="mh-usr-b" id="mhUBtn">👤 <span id="mhULbl">{user}</span></button>
      <div class="mh-usr-d" id="mhUDd"></div>
    </div>
  </div>
  <div class="hdr-r2">
    <div class="header-sub">{heard_count} heard &middot; {pending_count} pending</div>
    <div class="progress-wrap">
      <div class="progress-bar"><div class="progress-fill"></div></div>
      <div class="progress-label"><span id="prog-pct">{pct}%</span></div>
    </div>
    <div class="controls">
      <button class="filter-btn active" id="btn-all"     onclick="setFilter('all')">All</button>
      <button class="filter-btn"        id="btn-heard"   onclick="setFilter('heard')">Heard</button>
      <button class="filter-btn"        id="btn-pending" onclick="setFilter('pending')">Pending</button>
      <input class="search-box" id="search" placeholder="Search…" oninput="applyFilters()">
      <!-- Genre multi-select -->
      <div class="genre-wrap">
        <button class="genre-btn" id="genre-btn" onclick="toggleGenreDropdown()">
          Genre <span class="badge" id="genre-badge" style="display:none">0</span> ▾
        </button>
      </div>
      <div class="grid-sizer">
        <span id="grid-label">10×</span>
        <input type="range" id="grid-slider" min="3" max="20" value="5" step="1" oninput="setGridSize(this.value)">
      </div>
    </div>
  </div>
</header>
<!-- Genre dropdown at body level so backdrop-filter on header doesn't trap it -->
<div class="genre-dropdown" id="genre-dropdown">
  <div class="genre-dropdown-header">
    Filter by genre
    <span class="genre-clear" onclick="clearGenres()">clear</span>
  </div>
  <div id="genre-list"></div>
</div>

<main id="main">
  <div class="count-bar">
    <span>Showing <b id="vis-count">{len(albums_data)}</b> of {len(albums_data)}</span>
    <span><b id="vis-heard">0</b> heard · <b id="vis-pending">0</b> pending</span>
  </div>
  <div id="grid"></div>
  <div id="empty">No albums match your filters.</div>
</main>

<!-- Side panel: always visible on desktop, full-screen overlay on mobile -->
<aside id="panel">
  <button class="panel-close-btn" onclick="closePanel()" aria-label="Close">✕</button>
  <div class="panel-topbar">
    <span class="panel-topbar-label">Album detail</span>
  </div>
  <div id="panel-cover-wrap" class="panel-cover" style="display:none">
    <img id="p-cover" src="" alt="">
    <span class="panel-cover-status" id="p-status"></span>
  </div>
  <div class="panel-body" id="panel-body">
    <div class="panel-empty">
      <div class="panel-empty-icon">◉</div>
      Click an album to see details
    </div>
  </div>
</aside>

<script>
let ALBUMS = [];
let filter = 'all';
let gridCols = 10;
let currentAlbum = null;
let selectedGenres = new Set();

// ── COVER HELPERS ──
function thumbUrl(url) {{
  if (!url) return url;
  return url
    .replace(/\/front-500\b/, '/front-250')
    .replace(/e\.snmc\.io\/i\/\d+\//, 'e.snmc.io/i/150/');
}}

// ── INTERSECTION OBSERVER (lazy image loading) ──
const _imgObserver = new IntersectionObserver(entries => {{
  entries.forEach(e => {{
    if (e.isIntersecting) {{
      const img = e.target;
      if (img.dataset.src) {{
        img.src = img.dataset.src;
        delete img.dataset.src;
      }}
      _imgObserver.unobserve(img);
    }}
  }});
}}, {{ rootMargin: '300px' }});

// ── GRID SIZE ──
function setGridSize(val) {{
  gridCols = parseInt(val);
  document.getElementById('grid-label').textContent = val + '\xd7';
  document.getElementById('grid').style.gridTemplateColumns = `repeat(${{gridCols}}, 1fr)`;
  try {{ localStorage.setItem('grid-cols', val); }} catch(e) {{}}
}}

// ── GENRE DROPDOWN ──
function buildGenreList() {{
  const counts = {{}};
  ALBUMS.forEach(a => (a.genres || []).forEach(g => counts[g] = (counts[g] || 0) + 1));
  const sorted = Object.entries(counts).sort((a,b) => b[1]-a[1]);
  const list = document.getElementById('genre-list');
  list.innerHTML = '';
  sorted.forEach(([genre, count]) => {{
    const div = document.createElement('div');
    div.className = 'genre-item';
    const id = 'g-' + genre.replace(/[^a-z0-9]/g,'_');
    div.innerHTML = `
      <input type="checkbox" id="${{id}}" value="${{genre}}" onchange="toggleGenre('${{genre}}', this.checked)">
      <label for="${{id}}">${{genre}} <span class="genre-count">${{count}}</span></label>`;
    list.appendChild(div);
  }});
}}

function toggleGenreDropdown() {{
  const dd  = document.getElementById('genre-dropdown');
  const btn = document.getElementById('genre-btn');
  const open = !dd.classList.contains('open');
  dd.classList.toggle('open', open);
  btn.classList.toggle('active', open || selectedGenres.size > 0);
  if (open) {{
    const r = btn.getBoundingClientRect();
    dd.style.top  = (r.bottom + 4) + 'px';
    dd.style.left = Math.max(4, r.right - 220) + 'px';
  }}
}}

function toggleGenre(genre, checked) {{
  if (checked) selectedGenres.add(genre); else selectedGenres.delete(genre);
  updateGenreBadge();
  applyFilters();
}}

function clearGenres() {{
  selectedGenres.clear();
  document.querySelectorAll('#genre-list input').forEach(i => i.checked = false);
  updateGenreBadge();
  applyFilters();
}}

function updateGenreBadge() {{
  const badge = document.getElementById('genre-badge');
  const btn   = document.getElementById('genre-btn');
  if (selectedGenres.size > 0) {{
    badge.textContent = selectedGenres.size;
    badge.style.display = '';
    btn.classList.add('active');
  }} else {{
    badge.style.display = 'none';
    btn.classList.remove('active');
  }}
}}

// Close dropdown when clicking outside
document.addEventListener('click', e => {{
  if (!e.target.closest('.genre-wrap')) {{
    document.getElementById('genre-dropdown').classList.remove('open');
  }}
}});

// ── GRID BUILD ──
function buildGrid() {{
  const grid = document.getElementById('grid');
  // Build all cards as one HTML string — faster than individual DOM insertions
  grid.innerHTML = ALBUMS.map((a, idx) => `
    <div class="card ${{a.heard ? 'heard' : 'pending'}}"
         data-title="${{a.title.toLowerCase().replace(/"/g,'&quot;')}}"
         data-artist="${{a.artist.toLowerCase().replace(/"/g,'&quot;')}}"
         data-heard="${{a.heard ? '1' : '0'}}"
         data-num="${{a.n}}"
         data-genres="${{(a.genres||[]).join(',')}}"
         data-idx="${{idx}}"
         onclick="openPanel(ALBUMS[${{idx}}],this)">
      <img data-src="${{thumbUrl(a.cover)}}" src="{COVER_PLACEHOLDER}" alt="${{a.n}}"
           onerror="this.src='{COVER_PLACEHOLDER}'">
      <div class="card-overlay">
        <div class="card-num">#${{a.n}}</div>
        <div class="card-title">${{a.title}}</div>
        <div class="card-artist">${{a.artist}} · ${{a.year ?? ''}}</div>
      </div>
    </div>`).join('');
  // Register all images with the IntersectionObserver
  grid.querySelectorAll('img[data-src]').forEach(img => _imgObserver.observe(img));
  applyFilters();
}}

// ── PANEL ──
function closePanel() {{
  document.getElementById('panel').classList.remove('panel-open');
  document.querySelectorAll('.card.active-card').forEach(c => c.classList.remove('active-card'));
  currentAlbum = null;
}}

function openPanel(a, cardEl) {{
  document.querySelectorAll('.card.active-card').forEach(c => c.classList.remove('active-card'));
  cardEl.classList.add('active-card');
  currentAlbum = a;
  if (_isMobile()) document.getElementById('panel').classList.add('panel-open');

  // Cover
  const coverWrap = document.getElementById('panel-cover-wrap');
  coverWrap.style.display = '';
  const img = document.getElementById('p-cover');
  img.src = `https://coverartarchive.org/release-group/${{a.mbid}}/front-500`;
  img.onerror = function() {{ this.src = '{COVER_PLACEHOLDER}'; }};
  const statusEl = document.getElementById('p-status');
  statusEl.textContent = a.heard ? 'Heard' : 'Pending';
  statusEl.className   = 'panel-cover-status ' + (a.heard ? 'heard' : 'pending');

  // Body
  const body = document.getElementById('panel-body');

  const genreTags = (a.genres || []).map(g =>
    `<span class="panel-genre-tag">${{g}}</span>`).join('');

  const mbUrl      = `https://musicbrainz.org/release-group/${{a.mbid}}`;
  const gen1001Url = a.spotify_id
    ? `https://1001albumsgenerator.com/albums/${{a.spotify_id}}` : '';

  const ytSearchUrl = `https://www.youtube.com/results?search_query=${{encodeURIComponent(a.artist + ' ' + a.title + ' full album')}}`;
  const ytBlock = a.yt_id
    ? `<iframe src="https://www.youtube.com/embed/${{a.yt_id}}"
         allow="autoplay; encrypted-media" allowfullscreen></iframe>
       <div style="padding:5px 10px;font-family:'DM Mono',monospace;font-size:.58rem;color:var(--muted)">
         <a href="${{ytSearchUrl}}" target="_blank" style="color:var(--muted);text-decoration:none">↗ open in YouTube</a>
       </div>`
    : `<div class="panel-yt-placeholder">
         No video cached — <a href="${{ytSearchUrl}}" target="_blank" style="color:var(--accent);text-decoration:none">Search YouTube ↗</a>
       </div>`;

  // ── Build "About" section with all available desc sources ──
  const descSources = [
    {{ key: 'desc_lfm_album',  cls: 'lfm',    label: '💿 Album · Last.fm'    }},
    {{ key: 'desc_lfm_artist', cls: 'artist',  label: '🎙 Artist · Last.fm'   }},
    {{ key: 'desc_mb_album',   cls: 'mb',      label: '💿 Album · MusicBrainz'}},
    {{ key: 'desc_mb_artist',  cls: 'mb artist',label: '🎙 Artist · MusicBrainz'}},
  ];
  const descBlocks = descSources
    .filter(s => a[s.key] && a[s.key].length > 40)
    .map(s => `<div class="desc-block">
      <div class="desc-source-label ${{s.cls}}">${{s.label}}</div>
      <div class="desc-source-text">${{a[s.key]}}</div>
    </div>`).join('');
  const aboutHtml = descBlocks || '<span style="color:var(--muted);font-size:.8rem">No info available.</span>';

  body.innerHTML = `
    <div class="panel-num">#${{a.n}}</div>
    <div class="panel-title">${{a.title}}</div>
    <div class="panel-artist">${{a.artist}}</div>
    <div class="panel-year">${{a.year ?? ''}}</div>
    ${{genreTags ? `<div class="panel-genres">${{genreTags}}</div>` : ''}}
    <div class="panel-links">
      <a class="panel-link" href="${{mbUrl}}" target="_blank">MusicBrainz</a>
      ${{gen1001Url ? `<a class="panel-link" href="${{gen1001Url}}" target="_blank" style="border-color:#7b61ff;color:#7b61ff">1001gen</a>` : ''}}
      ${{a.rym ? `<a class="panel-link rym" href="${{a.rym}}" target="_blank">RYM</a>` : ''}}
    </div>
    <div class="panel-divider"></div>
    <div class="panel-section-label">About</div>
    <div class="panel-bio" id="p-bio">${{aboutHtml}}</div>
    <div class="panel-divider"></div>
    <div class="panel-section-label">Listen on YouTube</div>
    <div class="panel-yt-wrap">${{ytBlock}}</div>
  `;
}}

// ── FILTERS ──
function setFilter(f) {{
  filter = f;
  ['all','heard','pending'].forEach(x => {{
    const btn = document.getElementById('btn-' + x);
    btn.classList.toggle('active', x === f);
    if (x === 'pending') {{
      btn.style.borderColor = f === 'pending' ? 'var(--pending)' : '';
      btn.style.color       = f === 'pending' ? 'var(--pending)' : '';
      btn.style.background  = f === 'pending' ? 'rgba(255,71,71,.06)' : '';
    }}
  }});
  applyFilters();
}}

function applyFilters() {{
  const q = document.getElementById('search').value.toLowerCase().trim();
  let vis = 0, visH = 0, visP = 0;
  document.querySelectorAll('.card').forEach(c => {{
    const matchFilter = filter === 'all'
      || (filter === 'heard'   && c.dataset.heard === '1')
      || (filter === 'pending' && c.dataset.heard === '0');
    const matchSearch = !q || c.dataset.title.includes(q) || c.dataset.artist.includes(q);
    const cardGenres = c.dataset.genres ? c.dataset.genres.split(',') : [];
    const matchGenre = selectedGenres.size === 0
      || [...selectedGenres].some(g => cardGenres.includes(g));
    const show = matchFilter && matchSearch && matchGenre;
    c.classList.toggle('hidden', !show);
    if (show) {{ vis++; if (c.dataset.heard === '1') visH++; else visP++; }}
  }});
  document.getElementById('vis-count').textContent   = vis;
  document.getElementById('vis-heard').textContent   = visH;
  document.getElementById('vis-pending').textContent = visP;
  document.getElementById('empty').style.display     = vis === 0 ? 'block' : 'none';
  const pct = vis > 0 ? Math.round(visH / vis * 100) : 0;
  document.getElementById('prog-pct').textContent = (filter !== 'all' || q || selectedGenres.size > 0)
    ? pct + '%' : '{pct}%';
}}

// ── INIT ──
const _isMobile = () => window.matchMedia('(max-width: 600px)').matches;

// Adjust #main top margin to match actual header height (handles wrapping on mobile)
function adjustMainTop() {{
  document.getElementById('main').style.marginTop = document.querySelector('header').offsetHeight + 'px';
}}
window.addEventListener('resize', adjustMainTop);

try {{
  const saved = localStorage.getItem('grid-cols');
  const defaultCols = _isMobile() ? 3 : 10;
  const v = saved ? Math.min(20, Math.max(3, parseInt(saved))) : defaultCols;
  document.getElementById('grid-slider').value = v;
  setGridSize(v);
}} catch(e) {{ setGridSize(_isMobile() ? 3 : 10); }}

fetch('{data_file}')
  .then(r => {{ if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); }})
  .then(data => {{
    ALBUMS = data;
    buildGrid();
    buildGenreList();
    adjustMainTop();
    // Open first card by default (desktop only — on mobile the panel would cover the grid)
    if (!_isMobile()) {{
      setTimeout(() => {{
        const firstCard = document.querySelector('.card:not(.hidden)');
        if (firstCard) {{
          const album = ALBUMS.find(a => a.n === parseInt(firstCard.dataset.num));
          if (album) openPanel(album, firstCard);
        }}
      }}, 100);
    }}
  }})
  .catch(err => {{
    document.getElementById('grid').innerHTML =
      '<div style="color:var(--muted);font-family:monospace;padding:40px">⚠ Could not load data: ' + err.message + '</div>';
  }});

// ── MH user switcher ──────────────────────────────────────────────────────
const MH_USERS = {users_js};
const MH_CURRENT = {json.dumps(user)};
(function() {{
  const KEY = 'mh_user';
  const stored = localStorage.getItem(KEY);
  if (MH_CURRENT) localStorage.setItem(KEY, MH_CURRENT);
  const btn = document.getElementById('mhUBtn');
  const dd  = document.getElementById('mhUDd');
  if (!btn || !dd) return;
  btn.addEventListener('click', e => {{ e.stopPropagation(); dd.classList.toggle('open'); }});
  document.addEventListener('click', () => dd.classList.remove('open'));
  if (MH_USERS && MH_USERS.length) {{
    dd.innerHTML = MH_USERS.map(u =>
      `<a class="mh-usr-o${{u.user === MH_CURRENT ? ' cur' : ''}}" href="${{u.file}}"
          onclick="localStorage.setItem('mh_user','${{u.user}}')">${{u.user}}</a>`
    ).join('');
  }} else {{
    const act = MH_CURRENT || stored;
    if (act) dd.innerHTML = `<span class="mh-usr-o cur">${{act}}</span>`;
  }}
}})();
</script>
<div class="page-footer">
  Fuente: {'<a href="' + source_url + '" target="_blank">' + series_name + '</a>' if source_url else series_name}
</div>
</body>
</html>
"""



# ── SCARUFFI DECADES ──────────────────────────────────────────────────────────

SCARUFFI_DECADES = ["60", "70", "80", "90", "00", "10", "20"]
SCARUFFI_BASE    = "https://scaruffiplaylists.netlify.app"
SCARUFFI_DECADE_LABELS = {
    "60": "1960s", "70": "1970s", "80": "1980s",
    "90": "1990s", "00": "2000s", "10": "2010s", "20": "2020s",
}


def scaruffi_fetch_decade(decade: str, cache_dir: Path, debug: bool = False) -> list:
    """Scrape one decade page from scaruffiplaylists.netlify.app.
    Handles both HTML and Markdown responses automatically."""
    cache_file = cache_dir / f"scaruffi_{decade}s_cache.json"
    if cache_file.exists():
        data = json.loads(cache_file.read_text())
        if data:
            print(f"  📦 Scaruffi {decade}s cache: {cache_file} ({len(data)} albums)")
            return data
        print(f"  ⚠ Cache empty for {decade}s, re-fetching...")

    url = f"{SCARUFFI_BASE}/{decade}/"
    print(f"  🌐 Scaruffi {decade}s: {url}")

    # Try urllib with text/plain Accept first — Netlify SSG sometimes serves
    # the pre-rendered content directly when JS is not requested
    raw = ""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "curl/7.88.1",
            "Accept": "text/plain, text/html;q=0.5",
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except Exception:
        pass

    # Fallback to subprocess curl
    if not raw:
        raw = curl_get(url)

    if not raw:
        print(f"  ❌ Could not fetch {url}")
        return []

    if debug:
        debug_file = cache_dir / f"scaruffi_{decade}s_raw.txt"
        debug_file.write_text(raw[:8000], encoding="utf-8")
        print(f"  🔍 Raw saved to {debug_file} ({len(raw)} chars)")

    is_html = raw.strip().startswith("<!") or "<html" in raw[:200] or "<body" in raw[:500]

    if is_html:
        albums = _parse_scaruffi_html(raw)
    else:
        albums = _parse_scaruffi_markdown(raw)
        if not albums:
            albums = _parse_scaruffi_html(raw)

    if not albums:
        print(f"  ⚠ Parsed 0 albums from {len(raw)} chars ({'HTML' if is_html else 'Markdown'})")
        print(f"     First 300 chars: {repr(raw[:300])}")

    cache_file.write_text(json.dumps(albums, ensure_ascii=False, indent=2))
    print(f"  ✅ {len(albums)} albums -> {cache_file}")
    return albums


def _get_link_from_html(html_frag: str, domains: list) -> str:
    """Extract first href matching any of the given domain substrings."""
    hrefs = re.findall(r'href=["\']([^"\']+)["\']', html_frag)
    for href in hrefs:
        for domain in domains:
            if domain in href:
                return href
    return ""


def _get_cover_from_html(html_frag: str) -> str:
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', html_frag, re.IGNORECASE)
    if m:
        src = m.group(1)
        return src if src.startswith("http") else SCARUFFI_BASE + src
    return ""


def _parse_scaruffi_html(html: str) -> list:
    """Parse rendered HTML from scaruffiplaylists.netlify.app using stdlib HTMLParser.
    Structure: <h2 id="hN">rating/10</h2><ol class="playlist"><li id="N">...</li></ol>
    Each <li> has: <span class="title">Artist<br><cite>Title</cite><br>(year)</span>
                   <span class="stream"><a class="youtube-link" href="...">
    """
    from html.parser import HTMLParser as _HTMLParser

    class _Parser(_HTMLParser):
        def __init__(self):
            super().__init__()
            self.albums       = []
            self.rank         = 0
            self.cur_rating   = None
            self._h2_buf      = None   # None = not in h2
            self._in_li       = False
            self._in_title    = False
            self._in_cite     = False
            self._li          = {}
            self._title_parts = []

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "h2":
                self._h2_buf = ""
            if tag == "li" and a.get("id", "").isdigit():
                self._in_li       = True
                self._in_title    = False
                self._in_cite     = False
                self._li          = {"cover": "", "yt": "", "sp": "", "bc": "", "sc": ""}
                self._title_parts = []
            if not self._in_li:
                return
            cls  = a.get("class", "")
            href = a.get("href",  "")
            if tag == "span" and "title" in cls:
                self._in_title = True
            if tag == "cite" and self._in_title:
                self._in_cite = True
            if tag == "br" and self._in_title:
                self._title_parts.append("\n")
            if tag == "img":
                src = a.get("src", "")
                if src and "icons" not in src and not self._li["cover"]:
                    self._li["cover"] = src if src.startswith("http") else SCARUFFI_BASE + src
            if tag == "a" and href:
                if   "youtube"     in cls: self._li["yt"] = href
                elif "spotify"     in cls: self._li["sp"] = href
                elif "bandcamp"    in cls: self._li["bc"] = href
                elif "soundcloud"  in cls: self._li["sc"] = href

        def handle_endtag(self, tag):
            if tag == "h2" and self._h2_buf is not None:
                m = re.search(r"([\d.]+)/10", self._h2_buf)
                if m:
                    self.cur_rating = float(m.group(1))
                self._h2_buf = None
            if tag == "cite":
                self._in_cite = False
            if tag == "span" and self._in_title:
                self._in_title = False
            if tag == "li" and self._in_li:
                self._in_li = False
                parts = [p.strip() for p in "".join(self._title_parts).split("\n") if p.strip()]
                artist = parts[0] if len(parts) >= 1 else ""
                title  = parts[1] if len(parts) >= 2 else ""
                year   = None
                if len(parts) >= 3:
                    my = re.search(r"\((\d{4})\)", parts[2])
                    if my:
                        year = int(my.group(1))
                if artist and title:
                    self.rank += 1
                    self.albums.append({
                        "rank": self.rank, "artist": artist, "title": title,
                        "year": year, "cover": self._li["cover"],
                        "rating": self.cur_rating,
                        "youtube": self._li["yt"], "spotify": self._li["sp"],
                        "bandcamp": self._li["bc"], "soundcloud": self._li["sc"],
                        "note": "", "mbid": "", "genres": [], "desc": "", "yt_id": "",
                    })

        def handle_data(self, data):
            if self._h2_buf is not None:
                self._h2_buf += data
            if self._in_title:
                self._title_parts.append(data)

    p = _Parser()
    p.feed(html)

    if p.albums:
        return p.albums

    # Fallback: strip tags, parse visible text as Markdown
    clean = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<style[^>]*>.*?</style>",   "", clean, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<br\s*/?>",                "\n", clean, flags=re.IGNORECASE)
    clean = re.sub(r"</(p|li|div|tr|cite)>",     "\n", clean, flags=re.IGNORECASE)
    clean = re.sub(r"<[^>]+>",                   " ",   clean)
    clean = unescape(clean)
    clean = re.sub(r"[ \t]+",  " ",   clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    return _parse_scaruffi_markdown(clean)


def _parse_scaruffi_markdown(md: str) -> list:
    """Parse raw Markdown: ## rating, numbered list items."""
    albums = []
    current_rating = None

    lines = md.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()

        # Rating header — Markdown "## 9.5/10" OR plain stripped text "9.5/10"
        m_rating = re.match(r"^#{1,3}\s*([\d.]+)/10", line) or re.match(r"^([\d.]+)/10\s*$", line)
        if m_rating:
            current_rating = float(m_rating.group(1))
            i += 1
            continue

        m_num = re.match(r"^(\d+)\.\s*(.*)", line)
        if m_num and current_rating is not None:
            rank      = int(m_num.group(1))
            remainder = m_num.group(2).strip()

            cover = ""
            m_img = re.search(r"!\[art\]\((/img/[^)]+)\)", remainder)
            if m_img:
                cover     = SCARUFFI_BASE + m_img.group(1)
                remainder = re.sub(r"!\[art\]\([^)]+\)", "", remainder).strip()

            block_lines = [remainder] if remainder else []
            j = i + 1
            while j < len(lines):
                nl = lines[j].strip()
                if re.match(r"^\d+\.\s", nl) or re.match(r"^##\s+[\d.]+/10", nl) or nl.startswith("[Home]"):
                    break
                block_lines.append(nl)
                j += 1

            raw_block = "\n".join(block_lines)

            def extract_md_link(s, platform):
                m = re.search(r"\[!\[" + platform + r"\]\([^)]*\)\]\(([^)]+)\)", s, re.IGNORECASE)
                return m.group(1) if m else ""

            yt = extract_md_link(raw_block, "youtube")
            sp = extract_md_link(raw_block, "spotify")
            bc = extract_md_link(raw_block, "bandcamp")
            sc = extract_md_link(raw_block, "soundcloud")

            def strip_md_icons(s):
                s = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", "", s)
                s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
                return s.strip()

            text_lines = [strip_md_icons(bl) for bl in block_lines if strip_md_icons(bl)]

            artist = text_lines[0].strip() if len(text_lines) >= 1 else ""
            title  = text_lines[1].strip() if len(text_lines) >= 2 else ""
            year   = None
            note   = ""

            if len(text_lines) >= 3:
                m_year = re.search(r"\((\d{4})\)", text_lines[2])
                if m_year:
                    year = int(m_year.group(1))
            if len(text_lines) >= 4:
                note = re.sub(r"\s+", " ", " ".join(text_lines[3:])).strip()

            if artist and title:
                albums.append({
                    "rank":       rank,
                    "artist":     artist,
                    "title":      title,
                    "year":       year,
                    "cover":      cover,
                    "rating":     current_rating,
                    "youtube":    yt,
                    "spotify":    sp,
                    "bandcamp":   bc,
                    "soundcloud": sc,
                    "note":       note,
                    "mbid":       "",
                    "genres":     [],
                    "desc":       "",
                    "yt_id":      "",
                })
            i = j
            continue

        i += 1

    return albums

def scaruffi_enrich_albums(albums: list, cache_dir: Path,
                            lfm_key: str = "", lfm_secret: str = "",
                            fetch_genres: bool = False) -> list:
    """Enrich Scaruffi albums with Last.fm desc + MusicBrainz genres and annotations.
    Cache fields: desc_lfm_album, desc_lfm_artist, desc_mb_album, desc_mb_artist, mbid, genres.
    Migrates legacy 'desc' → 'desc_lfm_album' automatically."""
    enrich_cache = cache_dir / "scaruffi_enrich_cache.json"
    raw_cached   = json.loads(enrich_cache.read_text()) if enrich_cache.exists() else {}
    # Migrate legacy entries
    cached = {k: _migrate_desc_entry(v) for k, v in raw_cached.items()}

    network = _LfmCompatNetwork(api_key=lfm_key, api_secret=lfm_secret)

    changed = False
    for album in albums:
        key   = _norm(album["artist"]) + "|||" + _norm(album["title"])
        entry = _migrate_desc_entry(cached.get(key, {}))

        # ── Last.fm album wiki ──
        if network and not entry["desc_lfm_album"]:
            try:
                lfm_al = network.get_album(album["artist"], album["title"])
                wiki   = _clean_lfm_text(lfm_al.get_wiki_summary() or "")
                if wiki and len(wiki) > 40:
                    entry["desc_lfm_album"] = wiki[:800]
                    changed = True
            except Exception:
                pass
            time.sleep(0.25)

        # ── Last.fm artist bio ──
        if network and not entry["desc_lfm_artist"]:
            try:
                lfm_ar = network.get_artist(album["artist"])
                bio    = _clean_lfm_text(lfm_ar.get_bio_summary() or "")
                if bio and len(bio) > 40:
                    entry["desc_lfm_artist"] = bio[:800]
                    changed = True
            except Exception:
                pass
            time.sleep(0.25)

        # ── MusicBrainz: find MBID for release-group ──
        if fetch_genres and not entry.get("mbid") and not entry.get("mbid_tried"):
            q = urllib.parse.quote(f'releasegroup:"{album["title"]}" AND artist:"{album["artist"]}"'  )
            try:
                req = urllib.request.Request(
                    f"{MB_WS}/release-group?query={q}&limit=1&fmt=json",
                    headers={"User-Agent": "ScaruffiTracker/1.0", "Accept": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = json.loads(r.read())
                rgs = data.get("release-groups", [])
                if rgs:
                    entry["mbid"] = rgs[0]["id"]
                    changed = True
            except Exception:
                pass
            entry["mbid_tried"] = True
            time.sleep(1.1)

        # ── MusicBrainz genres ──
        if fetch_genres and entry.get("mbid") and not entry.get("genres"):
            try:
                req = urllib.request.Request(
                    f"{MB_WS}/release-group/{entry['mbid']}?inc=genres&fmt=json",
                    headers={"User-Agent": "ScaruffiTracker/1.0", "Accept": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = json.loads(r.read())
                glist = [
                    (g["name"].lower(), g.get("count", 1))
                    for g in data.get("genres", [])
                    if g["name"].lower() not in GENRE_BLACKLIST and len(g["name"]) > 2
                ]
                glist.sort(key=lambda x: x[1], reverse=True)
                entry["genres"] = [g for g, _ in glist[:6]]
                changed = True
            except Exception:
                pass
            time.sleep(1.1)

        # ── MusicBrainz album annotation ──
        if entry.get("mbid") and not entry["desc_mb_album"]:
            ann = _fetch_mb_annotation(entry["mbid"], "release-group")
            if ann:
                entry["desc_mb_album"] = ann
                changed = True
            time.sleep(1.1)

        # ── MusicBrainz artist annotation ──
        if not entry["desc_mb_artist"]:
            artist_mbid = _fetch_mb_artist_mbid(album["artist"])
            if artist_mbid:
                ann = _fetch_mb_annotation(artist_mbid, "artist")
                if ann:
                    entry["desc_mb_artist"] = ann
                    changed = True
            time.sleep(1.1)

        if entry:
            cached[key]             = entry
            album["desc_lfm_album"] = entry.get("desc_lfm_album", "")
            album["desc_lfm_artist"]= entry.get("desc_lfm_artist", "")
            album["desc_mb_album"]  = entry.get("desc_mb_album", "")
            album["desc_mb_artist"] = entry.get("desc_mb_artist", "")
            album["mbid"]           = entry.get("mbid", "")
            album["genres"]         = entry.get("genres", [])

    if changed:
        enrich_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
        print(f"  💾 enrich cache -> {enrich_cache}")

    return albums

def scaruffi_check_heard(user_albums: set, album: dict) -> bool:
    return check_heard(user_albums, album)   # mismas reglas


def render_scaruffi_decade_html(decade: str, albums: list, users_heard: dict,
                                 series_name: str, all_decades: list) -> str:
    label     = SCARUFFI_DECADE_LABELS.get(decade, decade + "s")
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    total     = len(albums)
    users     = list(users_heard.keys())

    decade_nav = ""
    for d in SCARUFFI_DECADES:
        lbl    = SCARUFFI_DECADE_LABELS.get(d, d + "s")
        active = "active" if d == decade else ""
        decade_nav += f'<a class="dec-item {active}" href="decade_{d}s.html">{lbl}</a>'

    all_genres: dict = {}
    for a in albums:
        for g in (a.get("genres") or []):
            all_genres[g] = all_genres.get(g, 0) + 1
    genre_opts_js = json.dumps(sorted(all_genres.items(), key=lambda x: -x[1]))

    albums_js = []
    for a in albums:
        heard_by = [u for u in users if scaruffi_check_heard(users_heard[u], a)]
        albums_js.append({
            "rank":           a["rank"],
            "artist":         a["artist"],
            "title":          a["title"],
            "year":           a.get("year"),
            "cover":          a.get("cover", ""),
            "rating":         a.get("rating", 0),
            "youtube":        a.get("youtube", ""),
            "spotify":        a.get("spotify", ""),
            "bandcamp":       a.get("bandcamp", ""),
            "soundcloud":     a.get("soundcloud", ""),
            "note":           a.get("note", ""),
            "mbid":           a.get("mbid", ""),
            "genres":         a.get("genres", []),
            "desc_lfm_album": a.get("desc_lfm_album", "") or a.get("desc", ""),  # migrate
            "desc_lfm_artist":a.get("desc_lfm_artist", ""),
            "desc_mb_album":  a.get("desc_mb_album", ""),
            "desc_mb_artist": a.get("desc_mb_artist", ""),
            "yt_id":          a.get("yt_id", ""),
            "heard_by":       heard_by,
            "rym":            a.get("rym", ""),
        })

    albums_json   = json.dumps(albums_js, ensure_ascii=False)
    users_json    = json.dumps(users, ensure_ascii=False)
    genre_json    = genre_opts_js
    cover_ph      = COVER_PLACEHOLDER

    # ── HTML ─────────────────────────────────────────────────────────────────
    css = """
:root{
  --bg:#0a0a0a;--surface:#111;--border:#1e1e1e;
  --accent:#e8ff47;--heard:#e8ff47;--pending:#ff4747;
  --text:#e0e0e0;--muted:#555;--gap:6px;
  --panel:390px;--header-h:58px;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:'DM Sans',sans-serif;min-height:100vh}
header{
  position:fixed;top:0;left:0;right:var(--panel);height:var(--header-h);z-index:100;
  background:rgba(10,10,10,.97);backdrop-filter:blur(12px);
  border-bottom:1px solid var(--border);border-right:1px solid var(--border);
  padding:0 18px;display:flex;align-items:center;gap:12px;
}
.back-link{font-family:'DM Mono',monospace;font-size:.68rem;color:var(--muted);text-decoration:none}
.back-link:hover{color:var(--text)}
.header-title{font-family:'Bebas Neue',sans-serif;font-size:1.5rem;letter-spacing:.08em;color:var(--accent);white-space:nowrap}
.dec-wrap{position:relative}
.dec-btn{
  font-family:'DM Mono',monospace;font-size:.62rem;letter-spacing:.07em;text-transform:uppercase;
  padding:4px 9px;border-radius:3px;border:1px solid var(--accent);background:rgba(232,255,71,.06);
  color:var(--accent);cursor:pointer;transition:all .15s;display:flex;align-items:center;gap:4px;white-space:nowrap;
}
.dec-btn:hover{background:rgba(232,255,71,.12)}
.dec-dropdown{
  display:none;position:fixed;background:#161616;border:1px solid var(--border);border-radius:4px;
  z-index:9999;min-width:160px;padding:4px 0;box-shadow:0 8px 32px rgba(0,0,0,.6);
}
.dec-dropdown.open{display:block}
.dec-dh{padding:5px 10px 4px;font-family:'DM Mono',monospace;font-size:.56rem;letter-spacing:.15em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--border);margin-bottom:3px}
.dec-item{display:block;padding:6px 14px;font-family:'DM Mono',monospace;font-size:.68rem;color:var(--text);text-decoration:none;transition:background .1s}
.dec-item:hover{background:var(--surface)}
.dec-item.active{color:var(--accent)}
.controls{display:flex;align-items:center;gap:7px;margin-left:auto;flex-shrink:0}
.filter-btn{
  font-family:'DM Mono',monospace;font-size:.62rem;letter-spacing:.07em;text-transform:uppercase;
  padding:4px 9px;border-radius:3px;border:1px solid var(--border);
  background:transparent;color:var(--muted);cursor:pointer;transition:all .15s;
}
.filter-btn:hover{border-color:var(--muted);color:var(--text)}
.filter-btn.active{border-color:var(--accent);color:var(--accent);background:rgba(232,255,71,.06)}
.search-box{
  font-family:'DM Mono',monospace;font-size:.62rem;padding:4px 9px;
  background:var(--surface);border:1px solid var(--border);border-radius:3px;
  color:var(--text);width:130px;outline:none;transition:border-color .15s;
}
.search-box:focus{border-color:var(--accent)}
.search-box::placeholder{color:var(--muted)}
.genre-wrap{position:relative}
.genre-btn{
  font-family:'DM Mono',monospace;font-size:.62rem;letter-spacing:.07em;text-transform:uppercase;
  padding:4px 9px;border-radius:3px;border:1px solid var(--border);background:transparent;
  color:var(--muted);cursor:pointer;transition:all .15s;display:flex;align-items:center;gap:4px;
}
.genre-btn:hover,.genre-btn.active{border-color:var(--accent);color:var(--accent);background:rgba(232,255,71,.06)}
.genre-btn .badge{background:var(--accent);color:#000;border-radius:10px;padding:1px 5px;font-size:.52rem;font-weight:700}
.genre-dropdown{
  display:none;position:fixed;top:calc(100% + 6px);right:0;
  background:#161616;border:1px solid var(--border);border-radius:4px;
  z-index:9999;min-width:200px;max-height:320px;overflow-y:auto;padding:4px 0;
  box-shadow:0 8px 32px rgba(0,0,0,.6);
}
.genre-dropdown.open{display:block}
.genre-dh{
  padding:5px 10px 4px;font-family:'DM Mono',monospace;font-size:.56rem;
  letter-spacing:.15em;text-transform:uppercase;color:var(--muted);
  border-bottom:1px solid var(--border);margin-bottom:3px;
  display:flex;justify-content:space-between;
}
.genre-clear{color:var(--pending);cursor:pointer}
.genre-item{display:flex;align-items:center;gap:7px;padding:4px 10px;cursor:pointer;transition:background .1s}
.genre-item:hover{background:var(--surface)}
.genre-item input{accent-color:var(--accent);cursor:pointer;flex-shrink:0}
.genre-item label{font-family:'DM Mono',monospace;font-size:.65rem;color:var(--text);cursor:pointer;flex:1;display:flex;justify-content:space-between}
.genre-item label span{color:var(--muted);font-size:.56rem}
.rating-wrap{display:flex;gap:3px}
.rating-btn{
  font-family:'DM Mono',monospace;font-size:.58rem;padding:3px 6px;border-radius:3px;
  border:1px solid var(--border);background:transparent;color:var(--muted);cursor:pointer;transition:all .15s;
}
.rating-btn:hover{border-color:var(--muted);color:var(--text)}
.rating-btn.active{border-color:var(--accent);color:var(--accent);background:rgba(232,255,71,.06)}
#main{margin-top:var(--header-h);margin-right:var(--panel);padding:14px 18px 60px;position:relative;z-index:0}
.count-bar{font-family:'DM Mono',monospace;font-size:.62rem;color:var(--muted);margin-bottom:10px;display:flex;gap:14px}
.count-bar b{color:var(--text)}
#grid{display:grid;grid-template-columns:repeat(10,1fr);gap:var(--gap)}
.card{position:relative;aspect-ratio:1;border-radius:3px;overflow:hidden;cursor:pointer;transition:transform .15s}
.card:hover{transform:scale(1.05);z-index:10}
.card.hidden{display:none}
.card.active-card{outline:2px solid var(--accent);outline-offset:2px;z-index:11}
.card img{width:100%;height:100%;object-fit:cover;display:block;background:var(--surface)}
.heard-dot{position:absolute;top:4px;right:4px;width:7px;height:7px;border-radius:50%;z-index:3;background:var(--heard);box-shadow:0 0 5px var(--heard)}
.card-overlay{
  position:absolute;inset:0;
  background:linear-gradient(0deg,rgba(0,0,0,.9) 0%,rgba(0,0,0,0) 55%);
  opacity:0;transition:opacity .18s;display:flex;flex-direction:column;justify-content:flex-end;
  padding:6px;z-index:2;
}
.card:hover .card-overlay{opacity:1}
.card-rating{font-family:'Bebas Neue',sans-serif;font-size:.78rem;color:var(--accent);line-height:1}
.card-title{font-size:.56rem;font-weight:500;color:#fff;line-height:1.25;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.card-artist{font-size:.52rem;color:var(--muted);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#panel{
  position:fixed;top:0;right:0;bottom:0;width:var(--panel);
  background:#0c0c0c;border-left:1px solid var(--border);
  z-index:50;display:flex;flex-direction:column;overflow:hidden;
}
.panel-topbar{height:var(--header-h);border-bottom:1px solid var(--border);display:flex;align-items:center;padding:0 15px;flex-shrink:0}
.panel-topbar-label{font-family:'DM Mono',monospace;font-size:.56rem;letter-spacing:.18em;text-transform:uppercase;color:var(--muted)}
.panel-cover{width:100%;aspect-ratio:1;flex-shrink:0;position:relative;background:var(--surface);max-height:180px;overflow:hidden}
.panel-cover img{width:100%;height:100%;object-fit:cover;display:block}
.panel-cover-rating{position:absolute;bottom:8px;left:8px;font-family:'Bebas Neue',sans-serif;font-size:1rem;color:var(--accent);background:rgba(0,0,0,.7);padding:2px 7px;border-radius:2px}
.panel-body{flex:1;overflow-y:auto;padding:14px;scrollbar-width:thin;scrollbar-color:var(--border) transparent}
.panel-body::-webkit-scrollbar{width:3px}
.panel-body::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px}
.panel-empty{display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;gap:8px;font-family:'DM Mono',monospace;font-size:.7rem;color:var(--muted);text-align:center}
.panel-empty-icon{font-size:2rem;opacity:.3}
.panel-title{font-family:'Bebas Neue',sans-serif;font-size:1.4rem;letter-spacing:.04em;color:var(--text);line-height:1.05;margin-bottom:2px}
.panel-artist{font-size:.78rem;color:var(--muted);margin-bottom:1px}
.panel-year{font-family:'DM Mono',monospace;font-size:.62rem;color:var(--muted);margin-bottom:10px}
.panel-genres{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:10px}
.panel-genre-tag{font-family:'DM Mono',monospace;font-size:.56rem;padding:2px 6px;border-radius:2px;background:rgba(232,255,71,.07);border:1px solid rgba(232,255,71,.18);color:rgba(232,255,71,.65)}
.panel-heard-by{font-family:'DM Mono',monospace;font-size:.6rem;color:var(--muted);margin-bottom:9px}
.panel-heard-by b{color:var(--heard)}
.panel-divider{height:1px;background:var(--border);margin:9px 0}
.panel-section-label{font-family:'DM Mono',monospace;font-size:.54rem;letter-spacing:.18em;text-transform:uppercase;color:var(--muted);margin-bottom:5px}
.panel-bio{font-size:.72rem;color:#aaa;line-height:1.6;max-height:120px;overflow-y:auto;scrollbar-width:thin;scrollbar-color:var(--border) transparent}
.panel-bio::-webkit-scrollbar{width:3px}
.panel-bio::-webkit-scrollbar-thumb{background:var(--border)}
.desc-block{margin-bottom:9px}
.desc-source-label{font-family:'DM Mono',monospace;font-size:.5rem;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);margin-bottom:2px;display:flex;align-items:center;gap:4px}
.desc-source-label::before{content:'';display:inline-block;width:5px;height:5px;border-radius:50%;background:currentColor;flex-shrink:0}
.desc-source-label.lfm{color:#d51007}.desc-source-label.mb{color:#ba478f}.desc-source-label.artist{color:#6a9fb5}
.desc-source-text{font-size:.7rem;color:#aaa;line-height:1.55}
.panel-note{font-family:'DM Mono',monospace;font-size:.62rem;color:#666;font-style:italic;line-height:1.5;margin-top:6px}
.panel-links{display:flex;gap:5px;flex-wrap:wrap;margin-top:9px}
.panel-link{font-family:'DM Mono',monospace;font-size:.58rem;letter-spacing:.07em;text-transform:uppercase;padding:3px 8px;border-radius:3px;border:1px solid var(--border);color:var(--muted);text-decoration:none;transition:all .15s}
.panel-link:hover{border-color:var(--accent);color:var(--accent)}
.panel-link.yt{border-color:#f00;color:#f00}
.panel-link.yt:hover{background:rgba(255,0,0,.08)}
.panel-link.sp{border-color:#1db954;color:#1db954}
.panel-link.sp:hover{background:rgba(29,185,84,.08)}
.panel-link.bc{border-color:#1da0c3;color:#1da0c3}
.panel-link.sc{border-color:#f50;color:#f50}
.panel-link.rym{border-color:#5baadb;color:#5baadb}
.panel-link.rym:hover{background:rgba(48,81,159,.08)}
.panel-yt-wrap{margin-top:11px;border-radius:4px;overflow:hidden;background:var(--surface);border:1px solid var(--border)}
.panel-yt-wrap iframe{display:block;width:100%;height:145px;border:none}
.panel-yt-placeholder{height:60px;display:flex;align-items:center;justify-content:center;font-family:'DM Mono',monospace;font-size:.62rem;color:var(--muted)}
.panel-close-btn{display:none;position:absolute;top:13px;right:13px;width:34px;height:34px;border-radius:50%;background:rgba(255,255,255,.07);border:1px solid var(--border);color:var(--text);font-size:1rem;cursor:pointer;align-items:center;justify-content:center;z-index:10;transition:background .15s}
.panel-close-btn:hover{background:rgba(255,255,255,.18)}
.grid-sizer{display:flex;align-items:center;gap:5px}
.grid-sizer span{font-family:'DM Mono',monospace;font-size:.6rem;color:var(--muted);min-width:24px;text-align:right}
#grid-slider{-webkit-appearance:none;appearance:none;width:70px;height:3px;background:var(--border);border-radius:2px;outline:none;cursor:pointer}
#grid-slider::-webkit-slider-thumb{-webkit-appearance:none;width:11px;height:11px;border-radius:50%;background:var(--accent);cursor:pointer}
#grid-slider::-moz-range-thumb{width:11px;height:11px;border-radius:50%;background:var(--accent);border:none;cursor:pointer}
#empty{display:none;text-align:center;padding:50px 0;font-family:'DM Mono',monospace;color:var(--muted);font-size:.7rem}
@media(max-width:600px){
  :root{--header-h:50px}
  header{right:0;height:auto;min-height:var(--header-h);flex-wrap:wrap;padding:8px 12px;gap:6px 10px;overflow:visible}
  #main{margin-right:0;padding:10px 10px 60px}
  #panel{inset:0;width:100%;border-left:none;transform:translateY(105%);transition:transform .28s cubic-bezier(.4,0,.2,1)}
  #panel.panel-open{transform:translateY(0)}
  .panel-close-btn{display:flex}
  .controls{flex:0 0 100%;margin-left:0;overflow-x:auto;flex-wrap:nowrap;gap:5px;padding:5px 0 2px;border-top:1px solid var(--border);scrollbar-width:none}
  .controls::-webkit-scrollbar{display:none}
  .dec-wrap{display:none}
}
.user-wrap{position:relative}
.user-btn{font-family:'DM Mono',monospace;font-size:.62rem;letter-spacing:.07em;text-transform:uppercase;padding:4px 9px;border-radius:3px;border:1px solid var(--accent);background:rgba(232,255,71,.06);color:var(--accent);cursor:pointer;transition:all .15s;display:flex;align-items:center;gap:5px;white-space:nowrap}
.user-btn:hover{background:rgba(232,255,71,.12)}
.user-btn .u-name{max-width:90px;overflow:hidden;text-overflow:ellipsis}
.user-dropdown{display:none;position:fixed;background:#161616;border:1px solid var(--border);border-radius:4px;z-index:9999;min-width:164px;padding:4px 0;box-shadow:0 8px 32px rgba(0,0,0,.6)}
.user-dropdown.open{display:block}
.user-dh{padding:5px 10px 4px;font-family:'DM Mono',monospace;font-size:.56rem;letter-spacing:.15em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--border);margin-bottom:3px}
.user-item{display:flex;align-items:center;gap:7px;padding:5px 10px;cursor:pointer;transition:background .1s;font-family:'DM Mono',monospace;font-size:.68rem;color:var(--text)}
.user-item:hover{background:var(--surface)}
.user-item.active{color:var(--accent)}
.user-item .u-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0;background:var(--border)}
.user-item.active .u-dot{background:var(--accent)}
.card::before{content:'';position:absolute;top:4px;right:4px;width:7px;height:7px;border-radius:50%;z-index:3}
.card.heard-user::before{background:var(--heard);box-shadow:0 0 5px var(--heard)}
.card.unheard-user::before{background:var(--pending);box-shadow:0 0 5px var(--pending)}"""

    js = f"""
const ALBUMS = {albums_json};
const USERS  = {users_json};
const GENRE_OPTS = {genre_json};
let filter = 'all';
let selectedGenres = new Set();
let selectedRating = null;
let selectedUser   = null;
const COVER_PH = '{cover_ph}';

function isHeard(a) {{
  if (selectedUser) return a.heard_by.includes(selectedUser);
  return a.heard_by.length > 0;
}}

function thumbUrl(url) {{
  if (!url) return url;
  return url
    .replace(/\/front-500\b/, '/front-250')
    .replace(/e\.snmc\.io\/i\/\d+\//, 'e.snmc.io/i/150/');
}}

const PRELOAD_CONCURRENCY = 8;
let _preloadQueue = [];
let _preloadActive = 0;

function _preloadTick() {{
  while (_preloadActive < PRELOAD_CONCURRENCY && _preloadQueue.length) {{
    _preloadActive++;
    const img = _preloadQueue.shift();
    const url = img.dataset.src;
    if (!url) {{ _preloadActive--; _preloadTick(); return; }}
    const tmp = new Image();
    tmp.onload = () => {{ img.src = url; img.removeAttribute('data-src'); _preloadActive--; _preloadTick(); }};
    tmp.onerror = () => {{ _preloadActive--; _preloadTick(); }};
    tmp.src = url;
  }}
}}

function startPreload() {{
  _preloadQueue = Array.from(document.querySelectorAll('img[data-src]'));
  _preloadActive = 0;
  _preloadTick();
}}

function buildGenreList() {{
  const list = document.getElementById('genre-list');
  list.innerHTML = '';
  GENRE_OPTS.forEach(([genre, count]) => {{
    const div = document.createElement('div');
    div.className = 'genre-item';
    const id = 'g-'+genre.replace(/[^a-z0-9]/g,'_');
    div.innerHTML = '<input type="checkbox" id="'+id+'" value="'+genre+'" onchange="toggleGenre(\\''+genre+'\\',this.checked)"><label for="'+id+'">'+genre+'<span>'+count+'</span></label>';
    list.appendChild(div);
  }});
}}

function toggleGenreDD() {{
  const dd  = document.getElementById('genre-dd');
  const btn = document.getElementById('genre-btn');
  const open = !dd.classList.contains('open');
  dd.classList.toggle('open', open);
  btn.classList.toggle('active', open || selectedGenres.size > 0);
  if (open) {{
    const r = btn.getBoundingClientRect();
    dd.style.top  = (r.bottom + 4) + 'px';
    dd.style.left = Math.max(4, r.right - 200) + 'px';
  }}
}}

function toggleGenre(g, checked) {{
  if (checked) selectedGenres.add(g); else selectedGenres.delete(g);
  const badge = document.getElementById('genre-badge');
  const btn   = document.getElementById('genre-btn');
  if (selectedGenres.size>0) {{ badge.textContent=selectedGenres.size; badge.style.display=''; btn.classList.add('active'); }}
  else {{ badge.style.display='none'; btn.classList.remove('active'); }}
  applyFilters();
}}

function clearGenres() {{
  selectedGenres.clear();
  document.querySelectorAll('#genre-list input').forEach(i=>i.checked=false);
  document.getElementById('genre-badge').style.display='none';
  document.getElementById('genre-btn').classList.remove('active');
  applyFilters();
}}

document.addEventListener('click', e => {{
  if (!e.target.closest('.genre-wrap')) document.getElementById('genre-dd').classList.remove('open');
  if (!e.target.closest('.user-wrap'))  document.getElementById('user-dd').classList.remove('open');
  if (!e.target.closest('.dec-wrap'))   document.getElementById('dec-dd').classList.remove('open');
}});

function toggleDecDD() {{
  const dd  = document.getElementById('dec-dd');
  const btn = document.getElementById('dec-btn');
  const open = !dd.classList.contains('open');
  dd.classList.toggle('open', open);
  if (open) {{
    const r = btn.getBoundingClientRect();
    dd.style.top  = (r.bottom + 4) + 'px';
    dd.style.left = r.left + 'px';
  }}
}}

function buildRatingBtns() {{
  const ratings = [...new Set(ALBUMS.map(a=>a.rating))].sort((a,b)=>b-a);
  const wrap = document.getElementById('rating-btns');
  ratings.forEach(r => {{
    const btn = document.createElement('button');
    btn.className='rating-btn'; btn.textContent=r; btn.dataset.rating=r;
    btn.onclick = () => {{
      if (selectedRating===r) {{ selectedRating=null; btn.classList.remove('active'); }}
      else {{ selectedRating=r; document.querySelectorAll('.rating-btn').forEach(b=>b.classList.remove('active')); btn.classList.add('active'); }}
      applyFilters();
    }};
    wrap.appendChild(btn);
  }});
}}

function buildUserList() {{
  const list = document.getElementById('user-list');
  list.innerHTML = '';
  const allDiv = document.createElement('div');
  allDiv.className = 'user-item' + (!selectedUser ? ' active' : '');
  allDiv.innerHTML = '<span class="u-dot"></span>All users';
  allDiv.onclick = () => setUser(null);
  list.appendChild(allDiv);
  USERS.forEach(u => {{
    const div = document.createElement('div');
    div.className = 'user-item' + (selectedUser===u ? ' active' : '');
    const n = ALBUMS.filter(a=>a.heard_by.includes(u)).length;
    div.innerHTML = '<span class="u-dot"></span>'+u+'<span style="color:var(--muted);font-size:.58rem;margin-left:auto">'+n+'</span>';
    div.onclick = () => setUser(u);
    list.appendChild(div);
  }});
}}

function toggleUserDD() {{
  const dd  = document.getElementById('user-dd');
  const btn = document.getElementById('user-btn');
  const open = !dd.classList.contains('open');
  dd.classList.toggle('open', open);
  if (open) {{
    const r = btn.getBoundingClientRect();
    dd.style.top  = (r.bottom + 4) + 'px';
    dd.style.left = Math.max(4, r.right - 164) + 'px';
  }}
}}

function setUser(u) {{
  selectedUser = u;
  document.getElementById('user-btn-label').textContent = u || 'All users';
  document.getElementById('user-dd').classList.remove('open');
  buildUserList();
  document.querySelectorAll('.card').forEach(card => {{
    const rank = parseInt(card.dataset.num);
    const a    = ALBUMS.find(x=>x.rank===rank);
    if (!a) return;
    const heard = isHeard(a);
    card.dataset.heard = heard ? '1' : '0';
    card.classList.remove('heard-user','unheard-user');
    card.classList.add(heard ? 'heard-user' : 'unheard-user');
    let dot = card.querySelector('.heard-dot');
    if (heard && !dot) {{ dot = document.createElement('div'); dot.className='heard-dot'; card.appendChild(dot); }}
    else if (!heard && dot) {{ dot.remove(); }}
  }});
  applyFilters();
}}

function buildGrid() {{
  const grid = document.getElementById('grid');
  grid.innerHTML='';
  ALBUMS.forEach(a => {{
    const card = document.createElement('div');
    const heard = isHeard(a);
    card.className = 'card ' + (heard ? 'heard-user' : 'unheard-user');
    card.dataset.artist = a.artist.toLowerCase();
    card.dataset.title  = a.title.toLowerCase();
    card.dataset.rating = a.rating;
    card.dataset.genres = (a.genres||[]).join(',');
    card.dataset.heard  = heard ? '1' : '0';
    card.dataset.num    = a.rank;
    const coverSrc = a.cover || COVER_PH;
    const img = document.createElement('img');
    img.dataset.src = thumbUrl(coverSrc); img.src = COVER_PH; img.alt = a.rank;
    img.onerror = function(){{ this.onerror=null; this.src=COVER_PH; }};
    card.appendChild(img);
    if (heard) {{ const dot=document.createElement('div'); dot.className='heard-dot'; card.appendChild(dot); }}
    card.insertAdjacentHTML('beforeend',
      '<div class="card-overlay">'+
      '<div class="card-rating">'+a.rating+'</div>'+
      '<div class="card-title">'+a.title+'</div>'+
      '<div class=\"card-artist\">'+a.artist+(a.year?' \xb7 '+a.year:'')+'</div>'+
      '</div>');
    card.addEventListener('click', () => openPanel(a, card));
    grid.appendChild(card);
  }});
  startPreload();
  applyFilters();
}}

const _isMobile = () => window.matchMedia('(max-width:600px)').matches;

function closePanel() {{
  document.getElementById('panel').classList.remove('panel-open');
  document.querySelectorAll('.card.active-card').forEach(c=>c.classList.remove('active-card'));
}}

function setGridSize(val) {{
  document.getElementById('grid-label').textContent = val + '\xd7';
  document.getElementById('grid').style.gridTemplateColumns = 'repeat('+val+',1fr)';
  try {{ localStorage.setItem('grid-cols-scaruffi', val); }} catch(e) {{}}
}}

function openPanel(a, cardEl) {{
  document.querySelectorAll('.card.active-card').forEach(c=>c.classList.remove('active-card'));
  cardEl.classList.add('active-card');
  if (_isMobile()) document.getElementById('panel').classList.add('panel-open');

  const coverWrap = document.getElementById('panel-cover-wrap');
  coverWrap.style.display='';
  const img = document.getElementById('p-cover');
  img.src = a.cover || COVER_PH;
  img.onerror = function(){{ this.src=COVER_PH; }};
  document.getElementById('p-rating').textContent = a.rating+'/10';

  const links = [];
  if (a.youtube)    links.push('<a class="panel-link yt" href="'+a.youtube+'" target="_blank">YouTube</a>');
  if (a.spotify)    links.push('<a class="panel-link sp" href="'+a.spotify+'" target="_blank">Spotify</a>');
  if (a.bandcamp)   links.push('<a class="panel-link bc" href="'+a.bandcamp+'" target="_blank">Bandcamp</a>');
  if (a.soundcloud) links.push('<a class="panel-link sc" href="'+a.soundcloud+'" target="_blank">SoundCloud</a>');
  if (a.rym)        links.push('<a class="panel-link rym" href="'+a.rym+'" target="_blank">RYM</a>');
  if (a.mbid)       links.push('<a class="panel-link" href="https://musicbrainz.org/release-group/'+a.mbid+'" target="_blank">MusicBrainz</a>');

  let ytBlock = '';
  if (a.yt_id) {{
    ytBlock = '<iframe src="https://www.youtube.com/embed/'+a.yt_id+'" allow="autoplay;encrypted-media" allowfullscreen></iframe>';
  }} else if (a.youtube && a.youtube.includes('youtube')) {{
    const ytUrl = a.youtube.replace('music.youtube.com','www.youtube.com').replace('/playlist?','/embed/videoseries?');
    ytBlock = '<iframe src="'+ytUrl+'" allow="autoplay;encrypted-media" allowfullscreen></iframe>';
  }} else {{
    const q = encodeURIComponent(a.artist+' '+a.title+' full album');
    ytBlock = '<div class="panel-yt-placeholder"><a href="https://www.youtube.com/results?search_query='+q+'" target="_blank" style="color:var(--accent);text-decoration:none">Search YouTube \u2197</a></div>';
  }}

  const genreTags = (a.genres||[]).map(g=>'<span class="panel-genre-tag">'+g+'</span>').join('');
  const heardLine = a.heard_by.length>0 ? '<div class="panel-heard-by">Heard by <b>'+a.heard_by.join(', ')+'</b></div>' : '';
  const noteHtml  = a.note ? '<div class="panel-note">'+a.note+'</div>' : '';
  const descSrcs  = [
    {{key:'desc_lfm_album',  cls:'lfm',    lbl:'💿 Album \u00b7 Last.fm'}},
    {{key:'desc_lfm_artist', cls:'artist',  lbl:'🎙 Artist \u00b7 Last.fm'}},
    {{key:'desc_mb_album',   cls:'mb',      lbl:'💿 Album \u00b7 MusicBrainz'}},
    {{key:'desc_mb_artist',  cls:'mb artist',lbl:'🎙 Artist \u00b7 MusicBrainz'}},
  ];
  const descBlocks = descSrcs.filter(s=>a[s.key]&&a[s.key].length>40)
    .map(s=>'<div class="desc-block"><div class="desc-source-label '+s.cls+'">'+s.lbl+'</div><div class="desc-source-text">'+a[s.key]+'</div></div>').join('');
  const bioHtml = descBlocks || '<span style="color:var(--muted);font-style:italic">Loading\u2026</span>';
  const needsFetch = !descBlocks;

  document.getElementById('panel-body').innerHTML =
    '<div class="panel-title">'+a.title+'</div>'
    +'<div class="panel-artist">'+a.artist+'</div>'
    +'<div class="panel-year">'+(a.year||'')+'</div>'
    +(genreTags?'<div class="panel-genres">'+genreTags+'</div>':'')
    +heardLine
    +'<div class="panel-links">'+links.join('')+'</div>'
    +'<div class="panel-divider"></div>'
    +'<div class="panel-section-label">Listen on YouTube</div>'
    +'<div class="panel-yt-wrap">'+ytBlock+'</div>'
    +'<div class="panel-divider"></div>'
    +'<div class="panel-section-label">About</div>'
    +'<div class="panel-bio" id="p-bio">'+bioHtml+'</div>'
    +noteHtml;

  if (needsFetch) fetchBio(a.artist, a.title, a.mbid);
}}

async function fetchBio(artist, title, mbid) {{
  const bioEl = document.getElementById('p-bio');
  if (!bioEl) return;
  // Last.fm cerró su API gratuita (dic 2026): textos de Wikipedia vía MusicBrainz + Wikidata
  const MB = 'https://musicbrainz.org/ws/2/';
  const esc = s => s.replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
  const getJ = u => fetch(u).then(r => r.ok ? r.json() : null).catch(() => null);
  const qid = rels => {{ const r = (rels||[]).find(r => r.type === 'wikidata'); return r ? r.url.resource.split('/').pop() : ''; }};
  const wiki = async q => {{
    if (!q) return '';
    const wd = await getJ('https://www.wikidata.org/w/api.php?action=wbgetentities&props=sitelinks&sitefilter=enwiki&format=json&origin=*&ids='+q);
    const t = wd?.entities?.[q]?.sitelinks?.enwiki?.title;
    if (!t) return '';
    const s = await getJ('https://en.wikipedia.org/api/rest_v1/page/summary/'+encodeURIComponent(t.replace(/ /g,'_')));
    return (s?.extract||'').trim().slice(0,800);
  }};
  const block = (cls, label, text) => '<div class="desc-block"><div class="desc-source-label '+cls+'">'+label+'</div><div class="desc-source-text">'+esc(text)+'</div></div>';
  const blocks = [];
  try {{
    const inc = '?inc=annotation+url-rels+artist-credits&fmt=json';
    let rg = mbid ? await getJ(MB+'release-group/'+mbid+inc) : null;
    if (!rg) {{
      const q = 'releasegroup:"'+title.replace(/"/g,'')+'" AND artist:"'+artist.replace(/"/g,'')+'"';
      const hit = ((await getJ(MB+'release-group/?limit=1&fmt=json&query='+encodeURIComponent(q)))||{{}})['release-groups']?.[0];
      if (hit && hit.score >= 90) rg = await getJ(MB+'release-group/'+hit.id+inc);
    }}
    if (rg) {{
      const albumTxt = await wiki(qid(rg.relations));
      if (albumTxt.length>40) blocks.push(block('lfm', '💿 Album · Wikipedia', albumTxt));
      const aid = rg['artist-credit']?.[0]?.artist?.id;
      if (aid) {{
        const ar = await getJ(MB+'artist/'+aid+'?inc=url-rels&fmt=json');
        const bio = await wiki(qid(ar?.relations));
        if (bio.length>40) blocks.push(block('artist', '🎙 Artist · Wikipedia', bio));
      }}
      const ann = (rg.annotation||'').trim();
      if (ann.length>20) blocks.push(block('mb', '💿 Album · MusicBrainz', ann.slice(0,800)));
    }}
  }} catch(e) {{}}
  if (bioEl) bioEl.innerHTML = blocks.length ? blocks.join('') : 'No info available.';
}}

function setFilter(f) {{
  filter=f;
  ['all','heard','unheard'].forEach(x => {{
    const btn=document.getElementById('btn-'+x); if(!btn) return;
    btn.classList.toggle('active',x===f);
    if(x==='unheard') {{
      btn.style.borderColor=f==='unheard'?'var(--pending)':'';
      btn.style.color=f==='unheard'?'var(--pending)':'';
      btn.style.background=f==='unheard'?'rgba(255,71,71,.06)':'';
    }}
  }});
  applyFilters();
}}

function applyFilters() {{
  const q=document.getElementById('search').value.toLowerCase().trim();
  let vis=0,visH=0;
  document.querySelectorAll('.card').forEach(c => {{
    const mf=filter==='all'||(filter==='heard'&&c.dataset.heard==='1')||(filter==='unheard'&&c.dataset.heard==='0');
    const ms=!q||c.dataset.title.includes(q)||c.dataset.artist.includes(q);
    const cg=c.dataset.genres?c.dataset.genres.split(','):[];
    const mg=selectedGenres.size===0||[...selectedGenres].some(g=>cg.includes(g));
    const mr=!selectedRating||parseFloat(c.dataset.rating)===selectedRating;
    const show=mf&&ms&&mg&&mr;
    c.classList.toggle('hidden',!show);
    if(show){{vis++;if(c.dataset.heard==='1')visH++;}}
  }});
  document.getElementById('vis-count').textContent=vis;
  const uLabel = selectedUser ? ' ('+selectedUser+')' : '';
  document.getElementById('vis-heard').textContent=visH+' heard'+uLabel;
  document.getElementById('empty').style.display=vis===0?'block':'none';
}}

buildGenreList(); buildRatingBtns(); buildUserList(); buildGrid();
try{{const sv=localStorage.getItem('grid-cols-scaruffi');const dv=_isMobile()?3:10;const v=sv?Math.min(20,Math.max(3,parseInt(sv))):dv;document.getElementById('grid-slider').value=v;setGridSize(v);}}catch(e){{setGridSize(_isMobile()?3:10);}}
setTimeout(()=>{{
  if(!_isMobile()){{const first=document.querySelector('.card:not(.hidden)');if(first){{const a=ALBUMS.find(x=>x.rank===parseInt(first.dataset.num));if(a)openPanel(a,first);}}}}
}},100);"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Scaruffi {label}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<!-- Umami Analytics -->
<script
    defer
    src="https://cloud.umami.is/script.js"
    data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"
></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>{css}</style>
</head>
<body>
<header>
  <a href="index.html" class="back-link">←</a>
  <span class="header-title">Scaruffi {label}</span>
  <div class="dec-wrap">
    <button class="dec-btn" id="dec-btn" onclick="toggleDecDD()">
      Decade: {label} &#x25BE;
    </button>
  </div>
  <div class="controls">
    <button class="filter-btn active" id="btn-all"     onclick="setFilter('all')">All</button>
    <button class="filter-btn"        id="btn-heard"   onclick="setFilter('heard')">Heard</button>
    <button class="filter-btn"        id="btn-unheard" onclick="setFilter('unheard')">Unheard</button>
    <input class="search-box" id="search" placeholder="Search..." oninput="applyFilters()">
    <div class="genre-wrap">
      <button class="genre-btn" id="genre-btn" onclick="toggleGenreDD()">
        Genre <span class="badge" id="genre-badge" style="display:none">0</span> v
      </button>
    </div>
    <div class="user-wrap">
      <button class="user-btn" id="user-btn" onclick="toggleUserDD()">
        <span class="u-name" id="user-btn-label">All users</span> &#x25BE;
      </button>
    </div>
    <div class="rating-wrap" id="rating-btns"></div>
    <div class="grid-sizer">
      <span id="grid-label">10×</span>
      <input type="range" id="grid-slider" min="3" max="20" value="10" step="1" oninput="setGridSize(this.value)">
    </div>
  </div>
</header>
<main id="main">
  <div class="count-bar">
    <span>Showing <b id="vis-count">{total}</b> of {total}</span>
    <span><b id="vis-heard">0</b> heard</span>
  </div>
  <div id="grid"></div>
  <div id="empty">No albums match your filters.</div>
</main>
<aside id="panel">
  <button class="panel-close-btn" onclick="closePanel()" aria-label="Close">&#x2715;</button>
  <div class="panel-topbar">
    <span class="panel-topbar-label">Album detail</span>
  </div>
  <div id="panel-cover-wrap" class="panel-cover" style="display:none">
    <img id="p-cover" src="" alt="">
    <span class="panel-cover-rating" id="p-rating"></span>
  </div>
  <div class="panel-body" id="panel-body">
    <div class="panel-empty"><div class="panel-empty-icon">◉</div>Click an album</div>
  </div>
</aside>
<!-- Dropdowns rendered at body level so position:fixed is never clipped by header overflow -->
<div class="dec-dropdown" id="dec-dd">
  <div class="dec-dh">Jump to decade</div>
  {decade_nav}
</div>
<div class="genre-dropdown" id="genre-dd">
  <div class="genre-dh">Filter by genre <span class="genre-clear" onclick="clearGenres()">clear</span></div>
  <div id="genre-list"></div>
</div>
<div class="user-dropdown" id="user-dd">
  <div class="user-dh">View as user</div>
  <div id="user-list"></div>
</div>
<script>{js}</script>
</body>
</html>"""


def render_scaruffi_index_html(decades_data: dict, users: list, generated: str) -> str:
    rows = ""
    for decade in SCARUFFI_DECADES:
        if decade not in decades_data:
            continue
        albums = decades_data[decade]
        label  = SCARUFFI_DECADE_LABELS.get(decade, decade + "s")
        total  = len(albums)
        user_cells = ""
        for u in users:
            heard = sum(1 for a in albums if u in (a.get("heard_by") or []))
            pct   = round(heard / total * 100) if total else 0
            user_cells += f'<td class="uc"><span class="uc-heard">{heard}</span><span class="uc-pct">{pct}%</span></td>'
        rows += f'<tr><td class="dc"><a href="decade_{decade}s.html" class="dec-a">{label}</a></td><td class="tc">{total}</td>{user_cells}</tr>'

    user_headers = "".join(f'<th>{u}</th>' for u in users)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Scaruffi Decades</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<!-- Umami Analytics -->
<script
    defer
    src="https://cloud.umami.is/script.js"
    data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"
></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
:root{{--bg:#0a0a0a;--surface:#111;--border:#1e1e1e;--accent:#e8ff47;--text:#e0e0e0;--muted:#555}}
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--text);font-family:'DM Sans',sans-serif;min-height:100vh}}
header{{padding:48px 60px 32px;border-bottom:1px solid var(--border)}}
.site-label{{font-family:'DM Mono',monospace;font-size:.65rem;letter-spacing:.2em;text-transform:uppercase;color:var(--muted);margin-bottom:8px}}
h1{{font-family:'Bebas Neue',sans-serif;font-size:3.5rem;letter-spacing:.06em;color:var(--accent);line-height:1}}
.header-meta{{font-family:'DM Mono',monospace;font-size:.65rem;color:var(--muted);margin-top:8px}}
main{{padding:40px 60px 80px}}
.back-link{{font-family:'DM Mono',monospace;font-size:.7rem;color:var(--muted);text-decoration:none;display:inline-block;margin-bottom:24px}}
.back-link:hover{{color:var(--text)}}
table{{width:100%;border-collapse:collapse;font-family:'DM Mono',monospace;font-size:.72rem}}
thead th{{color:var(--muted);font-size:.62rem;letter-spacing:.15em;text-transform:uppercase;padding:8px 12px;border-bottom:1px solid var(--border);text-align:left}}
tbody tr{{border-bottom:1px solid #161616;transition:background .1s}}
tbody tr:hover{{background:var(--surface)}}
td{{padding:10px 12px;vertical-align:middle}}
.dc{{width:110px}}
.dec-a{{font-family:'Bebas Neue',sans-serif;font-size:1.3rem;letter-spacing:.04em;color:var(--text);text-decoration:none;transition:color .15s}}
.dec-a:hover{{color:var(--accent)}}
.tc{{color:var(--muted);text-align:center}}
.uc{{text-align:center}}
.uc-heard{{color:var(--accent);font-weight:500;display:block}}
.uc-pct{{color:var(--muted);font-size:.6rem}}
footer{{padding:24px 60px;border-top:1px solid var(--border);font-family:'DM Mono',monospace;font-size:.62rem;color:var(--muted)}}
@media(max-width:700px){{header,main,footer{{padding-left:20px;padding-right:20px}}}}
</style>
</head>
<body>
<header>
  <div class="site-label">Scaruffi's Best Rock Albums</div>
  <h1>By Decade</h1>
  <div class="header-meta">Generated {generated}</div>
</header>
<main>
  <a href="../index.html" class="back-link">All collections</a>
  <table>
    <thead><tr><th>Decade</th><th>Albums</th>{user_headers}</tr></thead>
    <tbody>{rows}</tbody>
  </table>
</main>
<footer>Generated {generated} · Fuente: <a href="https://scaruffiplaylists.netlify.app" target="_blank" style="color:var(--muted);text-decoration:underline">Scaruffi's Playlists</a></footer>
</body>
</html>"""


def scaruffi_fetch_covers(albums_all: list, cache_dir: Path,
                          lfm_key: str = "", discogs_token: str = "") -> int:
    """Fetch HD covers for Scaruffi albums.
    Priority: MusicBrainz CAA (needs mbid) → Last.fm → Discogs.
    Updates the cover field in-place and persists cache.
    Returns number of covers updated."""
    cover_cache_file = cache_dir / "scaruffi_covers_cache.json"
    cache = json.loads(cover_cache_file.read_text()) if cover_cache_file.exists() else {}

    updated = 0
    for album in albums_all:
        key = _norm(album["artist"]) + "|||" + _norm(album["title"])
        if cache.get(key):
            album["cover"] = cache[key]
            continue  # already have HD cover

        artist = album["artist"]
        title  = album["title"]
        mbid   = album.get("mbid", "")
        new_cover = ""

        # ── Strategy 0: bases propias ──
        new_cover = base_propia.enlace(base_propia.disco(artist, title), "portada") or ""

        # ── Strategy 1: Cover Art Archive (free, high-res) ──
        if mbid and not new_cover:
            try:
                url = f"https://coverartarchive.org/release-group/{mbid}/front"
                req = urllib.request.Request(url, headers={"User-Agent": "ScaruffiTracker/1.0"})
                # CAA redirects to actual image — follow redirect
                with urllib.request.urlopen(req, timeout=10) as r:
                    new_cover = r.url  # final URL after redirect
            except Exception:
                pass
            time.sleep(0.3)

        # ── Strategy 2: Last.fm album.getInfo image (extralarge ~300px) ──
        if not new_cover:
            try:
                api_key = lfm_key or "c9b21e5a749e4f279b6cdce9d5b3a7b3"
                params  = urllib.parse.urlencode({
                    "method": "album.getinfo",
                    "artist": artist, "album": title,
                    "api_key": api_key, "format": "json"
                })
                req = urllib.request.Request(
                    f"{LASTFM_API_URL}?{params}",
                    headers={"User-Agent": "ScaruffiTracker/1.0"}
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read())
                images = data.get("album", {}).get("image", [])
                # Pick largest available: extralarge (index 3), then mega (4)
                for img in reversed(images):
                    src = img.get("#text", "")
                    if src and "2a96cbd8b46e442fc41c2b86b821562f" not in src:
                        new_cover = src
                        break
            except Exception:
                pass
            time.sleep(0.25)

        # ── Strategy 3: Discogs search ──
        if not new_cover and discogs_token:
            try:
                q = urllib.parse.urlencode({"q": f"{artist} {title}", "type": "release", "per_page": "1"})
                req = urllib.request.Request(
                    f"https://api.discogs.com/database/search?{q}",
                    headers={
                        "User-Agent":    "ScaruffiTracker/1.0",
                        "Authorization": f"Discogs token={discogs_token}",
                    }
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read())
                results = data.get("results", [])
                if results:
                    thumb = results[0].get("cover_image") or results[0].get("thumb", "")
                    if thumb:
                        new_cover = thumb
            except Exception:
                pass
            time.sleep(0.5)

        if new_cover:
            album["cover"] = new_cover
            cache[key] = new_cover
            updated += 1
            print(f"    🖼  {artist} — {title}")

    cover_cache_file.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
    return updated


def run_scaruffi(args, root_dir: Path) -> None:
    out_dir = root_dir / "scaruffi"
    out_dir.mkdir(parents=True, exist_ok=True)

    lfm_key    = getattr(args, "lastfm_api_key",    None) or ""
    lfm_secret = getattr(args, "lastfm_api_secret", None) or ""
    do_genres  = getattr(args, "genres",             False)
    index_only = getattr(args, "index_only",         False)

    # Usuarios: desde must_hear.db si disponible, sino desde scrobbles
    _mh_c  = getattr(args, "_sca_mh_conn", None)
    _scr_path = args.scrobbles_db or args.db
    if _mh_c:
        users = args.users or mh_get_users(_mh_c)
    elif _scr_path:
        import sqlite3 as _sq
        with _sq.connect(_scr_path) as _c:
            users = args.users or _scrobbles_get_users(_c)
    else:
        users = args.users or []
    print(f"Scaruffi: {len(users)} users: {', '.join(users)}")

    if _scr_path:
        import sqlite3 as _sq
        _scr_conn = _sq.connect(_scr_path)
        users_heard = {u: mh_get_user_albums(_scr_conn, u) for u in users}
        _scr_conn.close()
    else:
        users_heard = {u: set() for u in users}
    generated   = datetime.now().strftime("%Y-%m-%d %H:%M")
    decades_data: dict = {}

    # Decide which decades to process
    decade_arg = getattr(args, "scaruffi_decade", None)
    if decade_arg:
        def _norm_decade(d):
            d = d.strip()
            if len(d) == 4: d = d[2:]    # "1960" → "60"
            if d == "0":    d = "00"      # edge case
            return d.zfill(2)
        decades_to_run = [_norm_decade(d) for d in decade_arg]
    else:
        decades_to_run = list(SCARUFFI_DECADES) if not index_only else []

    # Always load all existing caches for the index, but only scrape selected decades
    for decade in SCARUFFI_DECADES:
        cache_file = out_dir / f"scaruffi_{decade}s_cache.json"

        # Decades NOT selected: just load from cache for the combined index
        if decade not in decades_to_run and not index_only:
            if cache_file.exists():
                cached = json.loads(cache_file.read_text())
                if cached:
                    enrich_path = out_dir / "scaruffi_enrich_cache.json"
                    if enrich_path.exists() and not index_only:
                        ec = json.loads(enrich_path.read_text())
                        for a in cached:
                            key = _norm(a["artist"]) + "|||" + _norm(a["title"])
                            e   = ec.get(key, {})
                            a.setdefault("desc_lfm_album",  e.get("desc_lfm_album","") or e.get("desc",""))
                            a.setdefault("desc_lfm_artist", e.get("desc_lfm_artist",""))
                            a.setdefault("desc_mb_album",   e.get("desc_mb_album",  ""))
                            a.setdefault("desc_mb_artist",  e.get("desc_mb_artist", ""))
                            a.setdefault("mbid",   e.get("mbid",   ""))
                            a.setdefault("genres", e.get("genres", []))
                    for a in cached:
                        a["heard_by"] = [u for u in users if scaruffi_check_heard(users_heard[u], a)]
                    decades_data[decade] = cached
            continue

        print(f"\n-- Scaruffi {SCARUFFI_DECADE_LABELS.get(decade, decade+'s')} --")
        cache_file = out_dir / f"scaruffi_{decade}s_cache.json"

        if index_only:
            if not cache_file.exists():
                print(f"  No cache for {decade}s, skipping")
                continue
            albums = json.loads(cache_file.read_text())
        else:
            # Force re-fetch if --decade was explicitly specified
            if decade_arg and cache_file.exists():
                cache_file.unlink()
                print(f"  🗑 Deleted cache for {decade}s (--decade flag, re-fetching)")
            albums = scaruffi_fetch_decade(decade, out_dir, debug=getattr(args,'scaruffi_debug',False))

        if not albums:
            continue

        if (lfm_key or do_genres) and not index_only:
            print(f"  Enriching {len(albums)} albums...")
            albums = scaruffi_enrich_albums(albums, out_dir, lfm_key, lfm_secret, do_genres)
        elif index_only:
            # Cargar enrich desde must_hear.db (si disponible) o JSON
            _mh_c = getattr(args, "_sca_mh_conn", None)
            if _mh_c:
                # Cargar desde must_hear.db usando la colección scaruffi
                sca_desc = mh_load_collection(_mh_c, f"scaruffi_{decade}s")
                sca_by_nk = {_norm(a["artist"]) + "|||" + _norm(a["title"]): a
                             for a in sca_desc}
                for a in albums:
                    key = _norm(a["artist"]) + "|||" + _norm(a["title"])
                    e   = sca_by_nk.get(key, {})
                    a["desc_lfm_album"]  = e.get("desc_lfm_album",  "")
                    a["desc_lfm_artist"] = e.get("desc_lfm_artist", "")
                    a["desc_mb_album"]   = e.get("desc_mb_album",   "")
                    a["desc_mb_artist"]  = e.get("desc_mb_artist",  "")
                    a["mbid"]   = e.get("mbid",   a.get("mbid",""))
                    a["genres"] = e.get("genres", [])
            else:
                enrich_path = out_dir / "scaruffi_enrich_cache.json"
                if enrich_path.exists():
                    ec = json.loads(enrich_path.read_text())
                    for a in albums:
                        key = _norm(a["artist"]) + "|||" + _norm(a["title"])
                        e   = ec.get(key, {})
                        a["desc_lfm_album"]  = e.get("desc_lfm_album","") or e.get("desc","")
                        a["desc_lfm_artist"] = e.get("desc_lfm_artist","")
                        a["desc_mb_album"]   = e.get("desc_mb_album",  "")
                        a["desc_mb_artist"]  = e.get("desc_mb_artist", "")
                        a["mbid"]   = e.get("mbid",   "")
                        a["genres"] = e.get("genres", [])

        for a in albums:
            a["heard_by"] = [u for u in users if scaruffi_check_heard(users_heard[u], a)]

        decades_data[decade] = albums

        html = render_scaruffi_decade_html(
            decade, albums, users_heard, "Scaruffi",
            list(SCARUFFI_DECADES)
        )
        out_path = out_dir / f"decade_{decade}s.html"
        out_path.write_text(html, encoding="utf-8")
        print(f"  -> {out_path}")

    # ── Carátulas HD (--caratulas) ──
    do_caratulas = getattr(args, "caratulas", False)
    if do_caratulas and not index_only and decades_data:
        discogs_token = getattr(args, "discogs_token", "") or ""
        all_albums = [a for v in decades_data.values() for a in v]
        print(f"\n🖼  Buscando carátulas HD para {len(all_albums)} álbumes...")
        n = scaruffi_fetch_covers(all_albums, out_dir, lfm_key, discogs_token)
        print(f"  ✅ {n} carátulas actualizadas")
        # Re-render HTMLs with updated covers
        if n > 0:
            print("  Re-rendering HTMLs con carátulas HD...")
            # Persist updated covers back to decade caches
            for decade, albums in decades_data.items():
                cf = out_dir / f"scaruffi_{decade}s_cache.json"
                if cf.exists():
                    cached = json.loads(cf.read_text())
                    cover_map = {(a["artist"], a["title"]): a["cover"] for a in albums}
                    for ca in cached:
                        new_c = cover_map.get((ca["artist"], ca["title"]))
                        if new_c:
                            ca["cover"] = new_c
                    cf.write_text(json.dumps(cached, ensure_ascii=False, indent=2))
            # Re-render
            for decade, albums in decades_data.items():
                html = render_scaruffi_decade_html(
                    decade, albums, users_heard, "Scaruffi", list(SCARUFFI_DECADES)
                )
                (out_dir / f"decade_{decade}s.html").write_text(html, encoding="utf-8")
            print("  ✅ HTMLs re-renderizados")

    if not decades_data:
        print("No decade data to index")
        return

    # ── RateYourMusic URLs (--rateyourmusic) ──
    do_rym    = getattr(args, "rateyourmusic", False)
    searxng   = getattr(args, "searxng", "http://localhost:8485")
    _mh_c_sca = getattr(args, "_sca_mh_conn", None)
    rym_cache_path = out_dir / "rym_cache.json"
    if _mh_c_sca:
        # Cargar rym_urls de must_hear.db keyed por normkey para Scaruffi
        _rym_rows = _mh_c_sca.execute("""
            SELECT ar.name, al.name, al.rateyourmusic_url
            FROM albums al JOIN artists ar ON ar.id=al.artist_id
            JOIN collection_albums ca ON ca.album_id=al.id
            JOIN collections c ON c.id=ca.collection_id
            WHERE c.slug LIKE 'scaruffi_%' AND al.rateyourmusic_url IS NOT NULL AND al.rateyourmusic_url != ''
        """).fetchall()
        rym_cache = {_norm(r[0])+"|||"+_norm(r[1]): r[2] for r in _rym_rows}
        print(f"  📦 RYM desde must_hear.db: {len(rym_cache)} entradas")
    elif rym_cache_path.exists():
        rym_cache = json.loads(rym_cache_path.read_text())
        print(f"  📦 RYM caché cargado: {sum(1 for v in rym_cache.values() if v)}/{len(rym_cache)} con URL")
    else:
        rym_cache = {}
    if do_rym and not index_only:
        all_for_rym = [a for v in decades_data.values() for a in v]
        # Use a dummy cache_file path so fetch_rym_urls writes to out_dir/rym_cache.json
        class _FakePath:
            parent = out_dir
        rym_cache = fetch_rym_urls(all_for_rym, _FakePath(), searxng=searxng, key_field="normkey")
    # Inject rym URLs into album dicts
    if rym_cache:
        for decade, albums in decades_data.items():
            for a in albums:
                k = _norm(a["artist"]) + "|||" + _norm(a["title"])
                a["rym"] = rym_cache.get(k, "")
    # Re-render all decade HTMLs with rym data
    if do_rym or rym_cache:
        for decade, albums in decades_data.items():
            html = render_scaruffi_decade_html(
                decade, albums, users_heard, "Scaruffi", list(SCARUFFI_DECADES)
            )
            (out_dir / f"decade_{decade}s.html").write_text(html, encoding="utf-8")
        print("  ✅ HTMLs re-renderizados con RYM")

    (out_dir / "index.html").write_text(
        render_scaruffi_index_html(decades_data, users, generated), encoding="utf-8"
    )
    print(f"\nScaruffi index -> {out_dir / 'index.html'}")

    # Update root index
    meta_file = root_dir / ".collections_meta.json"
    collections = json.loads(meta_file.read_text()) if meta_file.exists() else []
    all_albums   = [a for v in decades_data.values() for a in v]
    total_albums = len(all_albums)
    if users and total_albums:
        user_pcts = []
        for u in users:
            heard = sum(1 for a in all_albums if u in (a.get("heard_by") or []))
            user_pcts.append(heard / total_albums * 100)
        avg_pct_scaruffi = round(sum(user_pcts) / len(user_pcts), 1)
    else:
        avg_pct_scaruffi = 0
    entry = {
        "slug":    "scaruffi",
        "name":    "Scaruffi's Best Rock (by Decade)",
        "users":   len(users),
        "total":   total_albums,
        "avg_pct": avg_pct_scaruffi,
        "updated": generated,
        "url":     "scaruffi/index.html",
    }
    # Remove combined entry AND any stale per-decade entries (scaruffi_60s etc.)
    existing = [c for c in collections
                if c["slug"] != "scaruffi" and not c["slug"].startswith("scaruffi_")]
    existing.append(entry)
    existing.sort(key=lambda c: c["name"])
    meta_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2))
    (root_dir / "index.html").write_text(render_root_index_html(existing, generated, users=users), encoding="utf-8")
    print(f"Root index updated -> {root_dir / 'index.html'}")
    print(f"\nDone! Open: {out_dir / 'index.html'}")

def render_collection_index_html(users_data: list[dict], series_name: str, generated: str,
                                  source_url: str = "") -> str:
    cards_html = ""
    for u in users_data:
        pct  = u["pct"]
        bar_w = pct
        cards_html += f"""
        <a class="user-card" href="{u['file']}">
          <div class="uc-name">{u['user']}</div>
          <div class="uc-stats">
            <span class="uc-heard">{u['heard']}</span>
            <span class="uc-sep">/</span>
            <span class="uc-total">{u['total']}</span>
            <span class="uc-label">albums heard</span>
          </div>
          <div class="uc-bar-wrap">
            <div class="uc-bar" style="width:{bar_w}%"></div>
          </div>
          <div class="uc-pct">{pct}%</div>
        </a>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{series_name} — Must Hear</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<!-- Umami Analytics -->
<script
    defer
    src="https://cloud.umami.is/script.js"
    data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"
></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg:#0a0a0a; --surface:#111; --border:#1e1e1e;
    --accent:#c9a227; --muted:#555; --text:#e0e0e0;
    --header-h:52px;
  }}
  *, *::before, *::after {{ box-sizing:border-box; margin:0; padding:0; }}
  body {{ background:var(--bg); color:var(--text); font-family:'DM Sans',sans-serif; min-height:100vh; }}

  header {{
    position:fixed; top:0; left:0; right:0; z-index:100;
    height:var(--header-h);
    background:rgba(10,10,10,.97);
    backdrop-filter:blur(12px);
    border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:14px; padding:0 24px;
  }}
  /* ── MH unified nav ── */
  .mh-title {{ font-family:'Bebas Neue',sans-serif; font-size:1.1rem; letter-spacing:.1em; color:var(--text); white-space:nowrap; flex-shrink:0; }}
  .mh-nav {{ display:flex; gap:2px; }}
  .mh-na {{ font-family:'DM Mono',monospace; font-size:.6rem; letter-spacing:.07em; text-transform:uppercase; color:var(--muted); text-decoration:none; padding:3px 8px; border-radius:3px; transition:all .12s; }}
  .mh-na:hover {{ color:var(--text); background:rgba(255,255,255,.06); }}
  .mh-na.on {{ color:var(--accent); background:rgba(255,255,255,.04); }}
  .mh-usr {{ position:relative; margin-left:auto; flex-shrink:0; }}
  .mh-usr-b {{ display:flex; align-items:center; gap:4px; background:none; border:1px solid var(--border); border-radius:4px; color:var(--muted); font-family:'DM Mono',monospace; font-size:.62rem; padding:4px 9px; cursor:pointer; white-space:nowrap; }}
  .mh-usr-b:hover {{ color:var(--text); border-color:var(--accent); }}
  .mh-usr-d {{ display:none; position:absolute; right:0; top:calc(100% + 5px); background:#0f0f0f; border:1px solid var(--border); border-radius:6px; padding:4px; min-width:130px; z-index:300; box-shadow:0 4px 16px rgba(0,0,0,.5); }}
  .mh-usr-d.open {{ display:block; }}
  .mh-usr-o {{ display:block; padding:4px 10px; border-radius:3px; font-family:'DM Mono',monospace; font-size:.62rem; color:var(--muted); text-decoration:none; cursor:pointer; white-space:nowrap; }}
  .mh-usr-o:hover {{ background:var(--border); color:var(--text); }}
  .mh-usr-o.cur {{ color:var(--accent); }}

  main {{
    position:relative; z-index:1;
    padding:32px 60px 80px; margin-top:var(--header-h);
  }}
  .section-label {{
    font-family:'DM Mono',monospace; font-size:.65rem;
    letter-spacing:.18em; text-transform:uppercase;
    color:var(--muted); margin-bottom:24px;
    padding-bottom:10px; border-bottom:1px solid var(--border);
  }}

  .users-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 16px;
  }}

  .user-card {{
    display: block;
    text-decoration: none;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 22px 20px 18px;
    transition: border-color .15s, transform .15s;
    position: relative;
    overflow: hidden;
  }}
  .user-card::after {{
    content: '';
    position: absolute; top: 0; left: 0; right: 0;
    height: 2px;
    background: var(--accent);
    transform: scaleX(0);
    transform-origin: left;
    transition: transform .25s ease;
  }}
  .user-card:hover {{ border-color: #333; transform: translateY(-2px); }}
  .user-card:hover::after {{ transform: scaleX(1); }}

  .uc-name {{
    font-family: 'Bebas Neue', sans-serif;
    font-size: 1.5rem;
    letter-spacing: .06em;
    color: var(--text);
    margin-bottom: 10px;
  }}
  .uc-stats {{
    display: flex; align-items: baseline; gap: 4px;
    margin-bottom: 12px;
  }}
  .uc-heard  {{ font-family: 'DM Mono', monospace; font-size: 1.4rem; color: var(--accent); font-weight: 500; }}
  .uc-sep    {{ font-family: 'DM Mono', monospace; font-size: .8rem; color: var(--muted); }}
  .uc-total  {{ font-family: 'DM Mono', monospace; font-size: .8rem; color: var(--muted); }}
  .uc-label  {{ font-size: .7rem; color: var(--muted); margin-left: 4px; }}

  .uc-bar-wrap {{
    height: 3px;
    background: var(--border);
    border-radius: 2px;
    overflow: hidden;
    margin-bottom: 6px;
  }}
  .uc-bar {{
    height: 100%;
    background: var(--accent);
    border-radius: 2px;
    transition: width .8s ease;
  }}
  .uc-pct {{
    font-family: 'DM Mono', monospace;
    font-size: .65rem;
    color: var(--muted);
    text-align: right;
  }}

  footer {{
    position:relative; z-index:1;
    padding:24px 60px; border-top:1px solid var(--border);
    font-family:'DM Mono',monospace; font-size:.65rem; color:var(--muted);
  }}

  @media (max-width:700px) {{
    main, footer {{ padding-left:20px; padding-right:20px; }}
  }}
</style>
</head>
<body>
<header>
  <div class="mh-title">{series_name}</div>
  <nav class="mh-nav">
    <a class="mh-na on" href="index.html">Colección</a>
    <a class="mh-na" href="../index_alternativo.html">Explorador</a>
    <a class="mh-na" href="../rym_genre_tree.html">Géneros RYM</a>
    <a class="mh-na" href="../estadisticas.html">Estadísticas</a>
  </nav>
  <div class="mh-usr">
    <button class="mh-usr-b" id="mhUBtn">👤 <span id="mhULbl">—</span></button>
    <div class="mh-usr-d" id="mhUDd"></div>
  </div>
</header>
<main>
  <div class="section-label">Users — click to explore</div>
  <div class="users-grid">
    {cards_html}
  </div>
</main>
<footer>Data from MusicBrainz &amp; Last.fm · Cover art from Cover Art Archive{' · Fuente: <a href="' + source_url + '" target="_blank" style="color:var(--muted);text-decoration:underline">' + series_name + '</a>' if source_url else ''}</footer>
<script>
// ── MH user switcher ──────────────────────────────────────────────────────
(function() {{
  const KEY = 'mh_user';
  const stored = localStorage.getItem(KEY);
  const lbl = document.getElementById('mhULbl');
  if (stored && lbl) lbl.textContent = stored;
  const btn = document.getElementById('mhUBtn');
  const dd  = document.getElementById('mhUDd');
  if (!btn || !dd) return;
  btn.addEventListener('click', e => {{ e.stopPropagation(); dd.classList.toggle('open'); }});
  document.addEventListener('click', () => dd.classList.remove('open'));
  if (stored) dd.innerHTML = `<span class="mh-usr-o cur">${{stored}}</span>`;
}})();
</script>
</body>
</html>
"""


def render_collection_html_v2(
    users_data: list[dict],
    series_name: str,
    generated: str,
    source_url: str = "",
) -> str:
    """
    Generates a single multi-user album grid index.html.
    User switching is done via modal popup + dynamic JSON fetch.
    `users_data` items: {user, heard, total, pct[, json_fname]}
    Sin json_fname, los datos se leen de data/albums.json + data/heard.json
    (ver mh_write_collection_data).
    """
    mh_users_js = json.dumps(
        [{"user": d["user"],
          "json": f"data/{d['json_fname']}" if d.get("json_fname") else None,
          "heard": d["heard"],
          "total": d.get("total", 0),
          "pct": d["pct"]}
         for d in users_data],
        ensure_ascii=False,
    )
    user_names = [d["user"] for d in users_data]

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{series_name}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<script defer src="https://cloud.umami.is/script.js" data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg:       #0a0a0a;
    --surface:  #111111;
    --border:   #1e1e1e;
    --accent:   #e8ff47;
    --heard:    #e8ff47;
    --pending:  #ff4747;
    --text:     #e0e0e0;
    --muted:    #555;
    --gap:      6px;
    --panel:    390px;
    --header-h: 80px;
  }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html {{ scroll-behavior: smooth; }}
  body {{
    background: var(--bg);
    color: var(--text);
    font-family: 'DM Sans', sans-serif;
    min-height: 100vh;
    overflow-x: hidden;
  }}

  header {{
    position: fixed; top: 0; left: 0; right: var(--panel);
    height: var(--header-h);
    z-index: 100;
    background: rgba(10,10,10,.97);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
    border-right: 1px solid var(--border);
    display: flex; flex-direction: column; overflow: hidden;
  }}
  .mh-r1 {{ display:flex; align-items:center; gap:10px; padding:0 16px; height:40px; flex-shrink:0; }}
  .mh-title {{ font-family:'Bebas Neue',sans-serif; font-size:1rem; letter-spacing:.1em; color:var(--text); white-space:nowrap; flex-shrink:0; }}
  .mh-nav {{ display:flex; gap:2px; flex-shrink:0; }}
  .mh-na {{ font-family:'DM Mono',monospace; font-size:.58rem; letter-spacing:.07em; text-transform:uppercase; color:var(--muted); text-decoration:none; padding:2px 7px; border-radius:3px; transition:all .12s; }}
  .mh-na:hover {{ color:var(--text); background:rgba(255,255,255,.06); }}
  .mh-na.on {{ color:var(--accent); background:rgba(255,255,255,.04); }}

  .hdr-r2 {{ display:flex; align-items:center; gap:8px; padding:0 16px; height:40px; flex-shrink:0; border-top:1px solid var(--border); overflow:hidden; }}
  .header-sub {{
    font-family: 'DM Mono', monospace; font-size: .62rem;
    color: var(--muted); line-height: 1.5; flex-shrink: 0; white-space:nowrap;
  }}
  .progress-wrap {{ width: 110px; flex-shrink: 0; }}
  .progress-bar {{ height: 3px; background: var(--border); border-radius: 2px; overflow: hidden; }}
  .progress-fill {{ height: 100%; background: var(--accent); border-radius: 2px; width: 0%; transition: width .4s ease; }}
  .progress-label {{ font-family: 'DM Mono', monospace; font-size: .6rem; color: var(--muted); margin-top: 3px; }}
  .progress-label span {{ color: var(--accent); }}

  .controls {{ display: flex; align-items: center; gap: 8px; margin-left: auto; flex-shrink: 0; }}
  .filter-btn {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 5px 11px; border-radius: 3px;
    border: 1px solid var(--border); background: transparent;
    color: var(--muted); cursor: pointer; transition: all .15s;
  }}
  .filter-btn:hover {{ border-color: var(--muted); color: var(--text); }}
  .filter-btn.active {{ border-color: var(--accent); color: var(--accent); background: rgba(232,255,71,.06); }}
  .search-box {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    padding: 5px 10px; background: var(--surface);
    border: 1px solid var(--border); border-radius: 3px;
    color: var(--text); width: 160px; outline: none; transition: border-color .15s;
  }}
  .search-box:focus {{ border-color: var(--accent); }}
  .search-box::placeholder {{ color: var(--muted); }}

  .genre-wrap {{ position: relative; }}
  .genre-btn {{
    font-family: 'DM Mono', monospace; font-size: .68rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 5px 11px; border-radius: 3px;
    border: 1px solid var(--border); background: transparent;
    color: var(--muted); cursor: pointer; transition: all .15s;
    display: flex; align-items: center; gap: 5px; white-space: nowrap;
  }}
  .genre-btn:hover {{ border-color: var(--muted); color: var(--text); }}
  .genre-btn.active {{ border-color: var(--accent); color: var(--accent); background: rgba(232,255,71,.06); }}
  .genre-btn .badge {{
    background: var(--accent); color: #000; border-radius: 10px;
    padding: 1px 6px; font-size: .58rem; font-weight: 700;
  }}
  .genre-dropdown {{
    display: none; position: fixed;
    background: #161616; border: 1px solid var(--border); border-radius: 4px;
    z-index: 9999; min-width: 220px; max-height: 360px;
    overflow-y: auto; padding: 6px 0;
    scrollbar-width: thin; scrollbar-color: var(--border) transparent;
    box-shadow: 0 8px 32px rgba(0,0,0,.6);
  }}
  .genre-dropdown.open {{ display: block; }}
  .genre-dropdown-header {{
    padding: 6px 12px 4px;
    font-family: 'DM Mono', monospace; font-size: .6rem;
    letter-spacing: .15em; text-transform: uppercase; color: var(--muted);
    border-bottom: 1px solid var(--border); margin-bottom: 4px;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .genre-clear {{ cursor: pointer; color: var(--accent); font-size: .6rem; }}
  .genre-item {{
    display: flex; align-items: center; gap: 8px;
    padding: 5px 12px; cursor: pointer;
  }}
  .genre-item:hover {{ background: rgba(255,255,255,.04); }}
  .genre-item input {{ accent-color: var(--accent); width: 13px; height: 13px; cursor: pointer; }}
  .genre-item label {{ font-size: .75rem; color: var(--text); cursor: pointer; flex: 1; }}
  .genre-count {{ color: var(--muted); font-family: 'DM Mono', monospace; font-size: .65rem; }}
  .grid-sizer {{
    display: flex; align-items: center; gap: 6px;
    font-family: 'DM Mono', monospace; font-size: .68rem; color: var(--muted);
    flex-shrink: 0;
  }}
  .grid-sizer input[type=range] {{ width: 70px; accent-color: var(--accent); cursor: pointer; }}

  #main {{
    padding: 14px 14px 60px; margin-top: var(--header-h); margin-right: var(--panel);
  }}
  .count-bar {{
    display: flex; justify-content: space-between; align-items: center;
    font-family: 'DM Mono', monospace; font-size: .65rem; color: var(--muted);
    padding-bottom: 10px; margin-bottom: 6px; border-bottom: 1px solid var(--border);
  }}
  #grid {{
    display: grid;
    grid-template-columns: repeat(10, 1fr);
    gap: var(--gap);
  }}
  .card {{
    position: relative; overflow: hidden;
    border-radius: 3px; cursor: pointer;
    background: var(--surface);
    aspect-ratio: 1;
    transition: transform .12s;
  }}
  .card:hover {{ transform: scale(1.03); z-index: 2; }}
  .card img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .card-overlay {{
    position: absolute; inset: 0;
    background: linear-gradient(to top, rgba(0,0,0,.9) 0%, transparent 55%);
    opacity: 0; transition: opacity .15s;
    display: flex; flex-direction: column; justify-content: flex-end;
    padding: 8px;
  }}
  .card:hover .card-overlay {{ opacity: 1; }}
  .card-num {{ font-family: 'DM Mono', monospace; font-size: .55rem; color: var(--muted); }}
  .card-title {{ font-size: .72rem; font-weight: 600; line-height: 1.2; }}
  .card-artist {{ font-size: .62rem; color: var(--muted); margin-top: 1px; }}
  .card.pending {{ outline: 1px solid var(--pending); }}
  .card.active-card {{ outline: 2px solid var(--accent) !important; }}
  .card.hidden {{ display: none; }}

  #panel {{
    position: fixed; top: var(--header-h); right: 0; bottom: 0;
    width: var(--panel);
    background: var(--surface); border-left: 1px solid var(--border);
    overflow-y: auto;
    display: flex; flex-direction: column;
  }}
  .panel-topbar {{
    padding: 10px 16px 8px;
    font-family: 'DM Mono', monospace; font-size: .55rem;
    letter-spacing: .15em; text-transform: uppercase; color: var(--muted);
    border-bottom: 1px solid var(--border); flex-shrink: 0;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .panel-topbar-label {{ color: var(--muted); }}
  .panel-cover {{
    width: 100%; aspect-ratio: 1; object-fit: cover; position: relative;
    display: flex; align-items: flex-end;
  }}
  .panel-cover img {{
    width: 100%; aspect-ratio: 1; object-fit: cover;
    max-height: 340px;
  }}
  .panel-cover-status {{
    position: absolute; bottom: 8px; right: 8px;
    font-family: 'DM Mono', monospace; font-size: .6rem; letter-spacing: .1em;
    text-transform: uppercase; padding: 3px 8px; border-radius: 2px; font-weight: 700;
  }}
  .panel-cover-status.heard   {{ background: var(--heard);   color: #000; }}
  .panel-cover-status.pending {{ background: var(--pending); color: #fff; }}
  .panel-body {{
    padding: 14px 16px 24px; flex: 1;
    scrollbar-width: thin; scrollbar-color: var(--border) transparent;
  }}
  .panel-num {{ font-family: 'DM Mono', monospace; font-size: .55rem; color: var(--muted); margin-bottom: 4px; }}
  .panel-title {{ font-family: 'Bebas Neue', sans-serif; font-size: 1.8rem; letter-spacing: .03em; line-height: 1.05; }}
  .panel-artist {{ font-size: .85rem; color: var(--muted); margin-top: 3px; }}
  .panel-year {{ font-family: 'DM Mono', monospace; font-size: .7rem; color: var(--muted); margin-top: 2px; margin-bottom: 10px; }}
  .panel-genres {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 10px; }}
  .panel-genre-tag {{ font-family: 'DM Mono', monospace; font-size: .55rem; letter-spacing: .08em;
    padding: 3px 7px; border-radius: 2px; background: rgba(255,255,255,.05); color: var(--muted); }}
  .panel-divider {{ height: 1px; background: var(--border); margin: 12px 0; }}
  .panel-section-label {{ font-family: 'DM Mono', monospace; font-size: .55rem; letter-spacing: .2em;
    text-transform: uppercase; color: var(--muted); margin-bottom: 8px; }}
  .panel-empty {{ padding: 40px 0; text-align: center; color: var(--muted);
    font-family: 'DM Mono', monospace; font-size: .75rem; }}
  .panel-empty-icon {{ font-size: 2rem; margin-bottom: 8px; opacity: .3; }}
  .panel-bio {{ font-size: .8rem; color: #aaa; line-height: 1.6; }}
  .desc-block {{ margin-bottom: 12px; }}
  .desc-source-label {{
    display: inline-flex; align-items: center; gap: 5px;
    font-family: 'DM Mono', monospace; font-size: .55rem; letter-spacing: .1em;
    text-transform: uppercase; margin-bottom: 4px;
  }}
  .desc-source-label::before {{ content: ''; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: currentColor; flex-shrink: 0; }}
  .desc-source-label.lfm {{ color: #d51007; }}
  .desc-source-label.mb  {{ color: #ba478f; }}
  .desc-source-label.artist {{ color: #6a9fb5; }}
  .desc-source-text {{ font-size: .75rem; color: #aaa; line-height: 1.6; }}
  .panel-links {{ display: flex; gap: 7px; flex-wrap: wrap; margin-top: 12px; }}
  .panel-link {{
    font-family: 'DM Mono', monospace; font-size: .62rem;
    letter-spacing: .08em; text-transform: uppercase;
    padding: 4px 10px; border-radius: 3px;
    border: 1px solid var(--border); color: var(--muted);
    text-decoration: none; transition: all .15s;
  }}
  .panel-link.rym{{border-color:#5baadb;color:#5baadb}}
  .panel-link.rym:hover{{background:rgba(48,81,159,.08)}}
  .panel-yt-wrap {{
    margin-top: 14px; border-radius: 4px; overflow: hidden;
    background: var(--surface); border: 1px solid var(--border);
  }}
  .panel-yt-wrap iframe {{ display: block; width: 100%; height: 150px; border: none; }}
  .panel-yt-placeholder {{
    height: 70px; display: flex; align-items: center; justify-content: center;
    font-family: 'DM Mono', monospace; font-size: .68rem; color: var(--muted);
  }}
  #empty {{ display: none; text-align: center; padding: 60px 0; font-family: 'DM Mono', monospace; color: var(--muted); font-size: .75rem; }}
  .page-footer {{
    position: fixed; bottom: 0; left: 0; right: var(--panel);
    height: 28px; background: rgba(10,10,10,.95);
    border-top: 1px solid var(--border);
    display: flex; align-items: center; padding: 0 16px;
    font-family: 'DM Mono', monospace; font-size: .58rem; color: var(--muted);
    z-index: 50;
  }}
  .page-footer a {{ color: var(--muted); text-decoration: underline; }}
  .panel-close-btn {{
    display: none;
    position: absolute; top: 13px; right: 13px;
    width: 34px; height: 34px; border-radius: 50%;
    background: rgba(255,255,255,.07); border: 1px solid var(--border);
    color: var(--text); font-size: 1rem; cursor: pointer;
    align-items: center; justify-content: center; z-index: 10;
    transition: background .15s; flex-shrink: 0;
  }}
  .panel-close-btn:hover {{ background: rgba(255,255,255,.18); }}

  /* ── mobile stats bar (hidden on desktop) ── */
  #mob-stats-bar {{
    display: none;
    align-items: center; justify-content: space-between;
    padding: 6px 8px; border-bottom: 1px solid var(--border);
    background: var(--surface); flex-wrap: wrap; gap: 5px;
  }}
  .mob-stat-row {{
    display: flex; flex-wrap: wrap; gap: 6px; align-items: center; flex: 1;
  }}
  .mob-stat-chip {{
    font-family: 'DM Mono', monospace; font-size: .55rem;
    letter-spacing: .04em; text-transform: uppercase;
    display: flex; align-items: center; gap: 4px;
  }}
  .mob-stat-dot {{
    width: 6px; height: 6px; border-radius: 50%; flex-shrink: 0;
  }}
  .mob-grid-ctrl {{
    display: flex; align-items: center; gap: 4px; flex-shrink: 0;
  }}
  .mob-grid-btn {{
    width: 26px; height: 26px; border: 1px solid var(--border); border-radius: 3px;
    background: none; color: var(--muted); font-size: .9rem; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    transition: all .12s;
  }}
  .mob-grid-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .mob-grid-lbl {{
    font-family: 'DM Mono', monospace; font-size: .6rem; color: var(--muted);
    min-width: 22px; text-align: center;
  }}

  @media (max-width: 600px) {{
    header {{ right: 0; height: auto; overflow: visible; }}
    .mh-r1 {{ padding: 0 8px; gap: 6px; min-height: 40px; }}
    .mh-title {{ font-size: .9rem; }}
    .mh-nav {{ gap: 1px; }}
    .mh-na {{ font-size: .5rem; padding: 2px 5px; letter-spacing: .04em; }}
    /* row 2 on mobile: show only filter buttons */
    .hdr-r2 {{ padding: 4px 8px; gap: 4px; height: auto; }}
    .header-sub, .progress-wrap, .search-box, .genre-wrap, .grid-sizer {{
      display: none !important;
    }}
    .controls {{ gap: 3px; margin-left: 0; }}
    .filter-btn {{ font-size: .55rem; padding: 3px 7px; letter-spacing: .04em; }}
    /* stats bar: fixed below header on mobile */
    #mob-stats-bar {{ display: flex; position: fixed; left: 0; right: 0; z-index: 90; }}
    /* main: no side margin, margin-top set by adjustMainTop() */
    #main {{ padding: 8px 6px 60px; margin-right: 0; margin-top: 0; }}
    .page-footer {{ right: 0; }}
    #panel {{ inset: 0; width: 100%; border-left: none; top: 0;
              transform: translateY(105%);
              transition: transform .28s cubic-bezier(.4,0,.2,1); }}
    #panel.panel-open {{ transform: translateY(0); }}
    .panel-close-btn {{ display: flex; }}
    .panel-cover {{ max-height: 50vw; }}
    .panel-yt-wrap iframe {{ height: 200px; }}
  }}
{_mh_user_modal_css()}
</style>
</head>
<body>
{_mh_user_modal_html(user_names)}

<header>
  <div class="mh-r1">
    <div class="mh-title">{series_name}</div>
    <nav class="mh-nav">
      <a class="mh-na on" href="index.html">Colección</a>
      <a class="mh-na" href="../index_alternativo.html">Explorador</a>
      <a class="mh-na" href="../rym_genre_tree.html">Géneros RYM</a>
      <a class="mh-na" href="../estadisticas.html">Estadísticas</a>
    </nav>
    {_mh_user_modal_btn()}
  </div>
  <div class="hdr-r2">
    <div class="header-sub" id="hdr-sub">— heard · — pending</div>
    <div class="progress-wrap">
      <div class="progress-bar"><div class="progress-fill" id="prog-fill"></div></div>
      <div class="progress-label"><span id="prog-pct">—</span></div>
    </div>
    <div class="controls">
      <button class="filter-btn active" id="btn-all"     onclick="setFilter('all')">All</button>
      <button class="filter-btn"        id="btn-heard"   onclick="setFilter('heard')">Heard</button>
      <button class="filter-btn"        id="btn-pending" onclick="setFilter('pending')">Pending</button>
      <button class="filter-btn"        id="btn-reco"    onclick="setFilter('reco')">Recomendados</button>
      <input class="search-box" id="search" placeholder="Search…" oninput="applyFilters()">
      <div class="genre-wrap">
        <button class="genre-btn" id="genre-btn" onclick="toggleGenreDropdown()">
          Genre <span class="badge" id="genre-badge" style="display:none">0</span> ▾
        </button>
      </div>
      <div class="grid-sizer">
        <span id="grid-label">10×</span>
        <input type="range" id="grid-slider" min="3" max="20" value="5" step="1" oninput="setGridSize(this.value)">
      </div>
    </div>
  </div>
</header>
<div class="genre-dropdown" id="genre-dropdown">
  <div class="genre-dropdown-header">
    Filter by genre
    <span class="genre-clear" onclick="clearGenres()">clear</span>
  </div>
  <div id="genre-list"></div>
</div>

<div id="mob-stats-bar">
  <div class="mob-stat-row" id="mob-stat-chips"></div>
  <div class="mob-grid-ctrl">
    <button class="mob-grid-btn" onclick="mobGridDec()">−</button>
    <span class="mob-grid-lbl" id="mob-grid-lbl">3×</span>
    <button class="mob-grid-btn" onclick="mobGridInc()">+</button>
  </div>
</div>

<main id="main">
  <div class="count-bar">
    <span>Showing <b id="vis-count">0</b> of <b id="total-count">0</b></span>
    <span><b id="vis-heard">0</b> heard · <b id="vis-pending">0</b> pending</span>
  </div>
  <div id="grid"></div>
  <div id="empty">No albums match your filters.</div>
</main>

<aside id="panel">
  <button class="panel-close-btn" onclick="closePanel()" aria-label="Close">✕</button>
  <div class="panel-topbar">
    <span class="panel-topbar-label">Album detail</span>
  </div>
  <div id="panel-cover-wrap" class="panel-cover" style="display:none">
    <img id="p-cover" src="" alt="">
    <span class="panel-cover-status" id="p-status"></span>
  </div>
  <div class="panel-body" id="panel-body">
    <div class="panel-empty">
      <div class="panel-empty-icon">◉</div>
      Click an album to see details
    </div>
  </div>
</aside>

<script>
let ALBUMS = [];
let filter = 'all';
let gridCols = 10;
let currentAlbum = null;
let selectedGenres = new Set();
let _userPct = null;
let RECO_SET = new Set();
let recoLoaded = false;
const SERIES_NAME = {json.dumps(series_name)};
const MH_USERS_DATA = {mh_users_js};
// Datos compartidos: albums.json una vez + heard.json {{user: [índices]}}
let _mhShared = null;
function mhFetchJSON(url) {{
  return fetch(url).then(r => {{ if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); }});
}}
function mhFetchUserAlbums(u) {{
  if (u.json) return mhFetchJSON(u.json);
  if (!_mhShared) _mhShared = Promise.all([mhFetchJSON('data/albums.json'), mhFetchJSON('data/heard.json')]);
  return _mhShared.then(([albums, heard]) => {{
    const s = new Set(heard[u.user] || []);
    return albums.map((a, i) => Object.assign({{}}, a, {{heard: s.has(i)}}));
  }});
}}

function thumbUrl(url) {{
  if (!url) return url;
  return url
    .replace(/\/front-500\\b/, '/front-250')
    .replace(/e\\.snmc\\.io\\/i\\/\\d+\\//, 'e.snmc.io/i/150/');
}}

const _imgObserver = new IntersectionObserver(entries => {{
  entries.forEach(e => {{
    if (e.isIntersecting) {{
      const img = e.target;
      if (img.dataset.src) {{ img.src = img.dataset.src; delete img.dataset.src; }}
      _imgObserver.unobserve(img);
    }}
  }});
}}, {{ rootMargin: '300px' }});

function setGridSize(val) {{
  gridCols = parseInt(val);
  document.getElementById('grid-label').textContent = val + '\\xd7';
  document.getElementById('grid').style.gridTemplateColumns = `repeat(${{gridCols}}, 1fr)`;
  try {{ localStorage.setItem('grid-cols', val); }} catch(e) {{}}
}}

function buildGenreList() {{
  const counts = {{}};
  ALBUMS.forEach(a => (a.genres || []).forEach(g => counts[g] = (counts[g] || 0) + 1));
  const sorted = Object.entries(counts).sort((a,b) => b[1]-a[1]);
  const list = document.getElementById('genre-list');
  list.innerHTML = '';
  sorted.forEach(([genre, count]) => {{
    const div = document.createElement('div');
    div.className = 'genre-item';
    const id = 'g-' + genre.replace(/[^a-z0-9]/g,'_');
    div.innerHTML = `<input type="checkbox" id="${{id}}" value="${{genre}}" onchange="toggleGenre('${{genre}}', this.checked)">
      <label for="${{id}}">${{genre}} <span class="genre-count">${{count}}</span></label>`;
    list.appendChild(div);
  }});
}}

function toggleGenreDropdown() {{
  const dd  = document.getElementById('genre-dropdown');
  const btn = document.getElementById('genre-btn');
  const open = !dd.classList.contains('open');
  dd.classList.toggle('open', open);
  btn.classList.toggle('active', open || selectedGenres.size > 0);
  if (open) {{
    const r = btn.getBoundingClientRect();
    dd.style.top  = (r.bottom + 4) + 'px';
    dd.style.left = Math.max(4, r.right - 220) + 'px';
  }}
}}
function toggleGenre(genre, checked) {{
  if (checked) selectedGenres.add(genre); else selectedGenres.delete(genre);
  updateGenreBadge(); applyFilters();
}}
function clearGenres() {{
  selectedGenres.clear();
  document.querySelectorAll('#genre-list input').forEach(i => i.checked = false);
  updateGenreBadge(); applyFilters();
}}
function updateGenreBadge() {{
  const badge = document.getElementById('genre-badge');
  const btn   = document.getElementById('genre-btn');
  if (selectedGenres.size > 0) {{
    badge.textContent = selectedGenres.size; badge.style.display = ''; btn.classList.add('active');
  }} else {{ badge.style.display = 'none'; btn.classList.remove('active'); }}
}}
document.addEventListener('click', e => {{
  if (!e.target.closest('.genre-wrap')) document.getElementById('genre-dropdown').classList.remove('open');
}});

function buildGrid() {{
  const grid = document.getElementById('grid');
  grid.innerHTML = ALBUMS.map((a, idx) => `
    <div class="card ${{a.heard ? 'heard' : 'pending'}}"
         data-title="${{a.title.toLowerCase().replace(/"/g,'&quot;')}}"
         data-artist="${{a.artist.toLowerCase().replace(/"/g,'&quot;')}}"
         data-heard="${{a.heard ? '1' : '0'}}"
         data-num="${{a.n}}"
         data-genres="${{(a.genres||[]).join(',')}}"
         data-mbid="${{a.mbid || ''}}"
         data-idx="${{idx}}"
         onclick="openPanel(ALBUMS[${{idx}}],this)">
      <img data-src="${{thumbUrl(a.cover)}}" src="{COVER_PLACEHOLDER}" alt="${{a.n}}"
           onerror="this.src='{COVER_PLACEHOLDER}'">
      <div class="card-overlay">
        <div class="card-num">#${{a.n}}</div>
        <div class="card-title">${{a.title}}</div>
        <div class="card-artist">${{a.artist}} · ${{a.year ?? ''}}</div>
      </div>
    </div>`).join('');
  // Tiered lazy loading: immediate → preload → observer
  const imgs = [...grid.querySelectorAll('img[data-src]')];
  const immediate = gridCols * 5;
  const preload   = gridCols * 10;
  imgs.slice(0, immediate).forEach(img => {{ img.src = img.dataset.src; delete img.dataset.src; }});
  setTimeout(() => {{
    imgs.slice(immediate, immediate + preload).forEach(img => {{
      if (img.dataset.src) {{ img.src = img.dataset.src; delete img.dataset.src; }}
    }});
  }}, 500);
  imgs.slice(immediate + preload).forEach(img => _imgObserver.observe(img));
  document.getElementById('total-count').textContent = ALBUMS.length;
  applyFilters();
}}

function closePanel() {{
  document.getElementById('panel').classList.remove('panel-open');
  document.querySelectorAll('.card.active-card').forEach(c => c.classList.remove('active-card'));
  currentAlbum = null;
}}

function openPanel(a, cardEl) {{
  document.querySelectorAll('.card.active-card').forEach(c => c.classList.remove('active-card'));
  cardEl.classList.add('active-card');
  currentAlbum = a;
  if (_isMobile()) document.getElementById('panel').classList.add('panel-open');
  const coverWrap = document.getElementById('panel-cover-wrap');
  coverWrap.style.display = '';
  const img = document.getElementById('p-cover');
  img.src = `https://coverartarchive.org/release-group/${{a.mbid}}/front-500`;
  img.onerror = function() {{ this.src = '{COVER_PLACEHOLDER}'; }};
  const statusEl = document.getElementById('p-status');
  statusEl.textContent = a.heard ? 'Heard' : 'Pending';
  statusEl.className   = 'panel-cover-status ' + (a.heard ? 'heard' : 'pending');
  const body = document.getElementById('panel-body');
  const genreTags = (a.genres || []).map(g => `<span class="panel-genre-tag">${{g}}</span>`).join('');
  const mbUrl = `https://musicbrainz.org/release-group/${{a.mbid}}`;
  const gen1001Url = a.spotify_id ? `https://1001albumsgenerator.com/albums/${{a.spotify_id}}` : '';
  const ytSearchUrl = `https://www.youtube.com/results?search_query=${{encodeURIComponent(a.artist + ' ' + a.title + ' full album')}}`;
  const ytBlock = a.yt_id
    ? `<iframe src="https://www.youtube.com/embed/${{a.yt_id}}" allow="autoplay; encrypted-media" allowfullscreen></iframe>
       <div style="padding:5px 10px;font-family:'DM Mono',monospace;font-size:.58rem;color:var(--muted)">
         <a href="${{ytSearchUrl}}" target="_blank" style="color:var(--muted);text-decoration:none">↗ open in YouTube</a>
       </div>`
    : `<div class="panel-yt-placeholder">No video cached — <a href="${{ytSearchUrl}}" target="_blank" style="color:var(--accent);text-decoration:none">Search YouTube ↗</a></div>`;
  const descSources = [
    {{ key: 'desc_lfm_album',  cls: 'lfm',     label: '💿 Album · Last.fm' }},
    {{ key: 'desc_lfm_artist', cls: 'artist',   label: '🎙 Artist · Last.fm' }},
    {{ key: 'desc_mb_album',   cls: 'mb',       label: '💿 Album · MusicBrainz' }},
    {{ key: 'desc_mb_artist',  cls: 'mb artist',label: '🎙 Artist · MusicBrainz' }},
  ];
  const descBlocks = descSources
    .filter(s => a[s.key] && a[s.key].length > 40)
    .map(s => `<div class="desc-block">
      <div class="desc-source-label ${{s.cls}}">${{s.label}}</div>
      <div class="desc-source-text">${{a[s.key]}}</div>
    </div>`).join('');
  body.innerHTML = `
    <div class="panel-num">#${{a.n}}</div>
    <div class="panel-title">${{a.title}}</div>
    <div class="panel-artist">${{a.artist}}</div>
    <div class="panel-year">${{a.year ?? ''}}</div>
    ${{genreTags ? `<div class="panel-genres">${{genreTags}}</div>` : ''}}
    <div class="panel-links">
      <a class="panel-link" href="${{mbUrl}}" target="_blank">MusicBrainz</a>
      ${{gen1001Url ? `<a class="panel-link" href="${{gen1001Url}}" target="_blank" style="border-color:#7b61ff;color:#7b61ff">1001gen</a>` : ''}}
      ${{a.rym ? `<a class="panel-link rym" href="${{a.rym}}" target="_blank">RYM</a>` : ''}}
    </div>
    <div class="panel-divider"></div>
    <div class="panel-section-label">About</div>
    <div class="panel-bio" id="p-bio">${{descBlocks || '<span style="color:var(--muted);font-size:.8rem">No info available.</span>'}}</div>
    <div class="panel-divider"></div>
    <div class="panel-section-label">Listen on YouTube</div>
    <div class="panel-yt-wrap">${{ytBlock}}</div>
  `;
}}

function setFilter(f) {{
  filter = f;
  ['all','heard','pending','reco'].forEach(x => {{
    const btn = document.getElementById('btn-' + x);
    if (!btn) return;
    btn.classList.toggle('active', x === f);
    if (x === 'pending') {{
      btn.style.borderColor = f === 'pending' ? 'var(--pending)' : '';
      btn.style.color       = f === 'pending' ? 'var(--pending)' : '';
      btn.style.background  = f === 'pending' ? 'rgba(255,71,71,.06)' : '';
    }}
    if (x === 'reco') {{
      btn.style.borderColor = f === 'reco' ? '#7b61ff' : '';
      btn.style.color       = f === 'reco' ? '#7b61ff' : '';
      btn.style.background  = f === 'reco' ? 'rgba(123,97,255,.06)' : '';
    }}
  }});
  if (f === 'reco' && !recoLoaded) loadRecoData();
  else applyFilters();
}}

function applyFilters() {{
  const q = document.getElementById('search').value.toLowerCase().trim();
  let vis = 0, visH = 0, visP = 0;
  document.querySelectorAll('.card').forEach(c => {{
    const matchFilter = filter === 'all'
      || (filter === 'heard'   && c.dataset.heard === '1')
      || (filter === 'pending' && c.dataset.heard === '0')
      || (filter === 'reco'    && c.dataset.heard === '0' && RECO_SET.has(c.dataset.mbid));
    const matchSearch = !q || c.dataset.title.includes(q) || c.dataset.artist.includes(q);
    const cardGenres = c.dataset.genres ? c.dataset.genres.split(',') : [];
    const matchGenre = selectedGenres.size === 0 || [...selectedGenres].some(g => cardGenres.includes(g));
    const show = matchFilter && matchSearch && matchGenre;
    c.classList.toggle('hidden', !show);
    if (show) {{ vis++; if (c.dataset.heard === '1') visH++; else visP++; }}
  }});
  document.getElementById('vis-count').textContent   = vis;
  document.getElementById('vis-heard').textContent   = visH;
  document.getElementById('vis-pending').textContent = visP;
  document.getElementById('empty').style.display     = vis === 0 ? 'block' : 'none';
  const pct = vis > 0 ? Math.round(visH / vis * 100) : 0;
  document.getElementById('prog-pct').textContent = (filter !== 'all' || q || selectedGenres.size > 0)
    ? pct + '%' : (_userPct !== null ? _userPct + '%' : '—');
}}

const _isMobile = () => window.matchMedia('(max-width: 600px)').matches;

function adjustMainTop() {{
  const hdr = document.querySelector('header').offsetHeight;
  const msb = document.getElementById('mob-stats-bar');
  const msbH = (msb && getComputedStyle(msb).display !== 'none') ? msb.offsetHeight : 0;
  if (msb && msbH > 0) msb.style.top = hdr + 'px';
  document.getElementById('main').style.marginTop = (hdr + msbH) + 'px';
}}
window.addEventListener('resize', adjustMainTop);

try {{
  const saved = localStorage.getItem('grid-cols');
  const defaultCols = _isMobile() ? 3 : 10;
  const v = saved ? Math.min(20, Math.max(3, parseInt(saved))) : defaultCols;
  document.getElementById('grid-slider').value = v;
  setGridSize(v);
}} catch(e) {{ setGridSize(_isMobile() ? 3 : 10); }}

// ── Dynamic user loading ──────────────────────────────────────────────────
function loadUserData(username) {{
  const u = MH_USERS_DATA.find(x => x.user === username);
  if (!u) return;
  try {{ localStorage.setItem('mh_user', username); }} catch(e) {{}}
  document.title = username + ' — ' + SERIES_NAME;
  _userPct = u.pct;
  document.getElementById('hdr-sub').textContent = u.heard + ' heard · ' + (u.total - u.heard) + ' pending';
  document.getElementById('prog-pct').textContent = u.pct + '%';
  document.getElementById('prog-fill').style.width = u.pct + '%';
  selectedGenres.clear(); updateGenreBadge();
  filter = 'all';
  RECO_SET = new Set(); recoLoaded = false;
  ['all','heard','pending','reco'].forEach(x => {{
    const btn = document.getElementById('btn-' + x);
    if (btn) {{ btn.classList.toggle('active', x === 'all'); btn.style.borderColor = ''; btn.style.color = ''; btn.style.background = ''; }}
  }});
  document.getElementById('search').value = '';
  updateMobStatsBar();
  mhFetchUserAlbums(u)
    .then(data => {{
      ALBUMS = data;
      buildGrid();
      buildGenreList();
      adjustMainTop();
      if (!_isMobile()) {{
        setTimeout(() => {{
          const firstCard = document.querySelector('.card:not(.hidden)');
          if (firstCard) {{
            const album = ALBUMS.find(a => a.n === parseInt(firstCard.dataset.num));
            if (album) openPanel(album, firstCard);
          }}
        }}, 100);
      }}
    }})
    .catch(err => {{
      document.getElementById('grid').innerHTML =
        '<div style="color:var(--muted);font-family:monospace;padding:40px">⚠ Could not load data: ' + err.message + '</div>';
    }});
}}

function loadRecoData() {{
  const currentUser = (() => {{ try {{ return localStorage.getItem('mh_user'); }} catch(e) {{ return null; }} }})();
  const others = MH_USERS_DATA.filter(u => u.user !== currentUser);
  if (others.length === 0) {{ recoLoaded = true; applyFilters(); return; }}
  let pending = others.length;
  others.forEach(u => {{
    mhFetchUserAlbums(u)
      .catch(() => [])
      .then(data => {{ data.forEach(a => {{ if (a.heard && a.mbid) RECO_SET.add(a.mbid); }}); }})
      .catch(() => {{}})
      .finally(() => {{ if (--pending === 0) {{ recoLoaded = true; applyFilters(); }} }});
  }});
}}

function updateMobStatsBar() {{
  const chips = document.getElementById('mob-stat-chips');
  if (!chips) return;
  const colors = ['#e8ff47','#47b4ff','#ff47b4','#47ffb4','#ff8c47','#c947ff'];
  chips.innerHTML = MH_USERS_DATA.map((u, i) => {{
    const color = colors[i % colors.length];
    return `<span class="mob-stat-chip"><span class="mob-stat-dot" style="background:${{color}}"></span>${{u.heard}}/${{u.total}}</span>`;
  }}).join('');
  const lbl = document.getElementById('mob-grid-lbl');
  if (lbl) lbl.textContent = gridCols + '\\xd7';
}}

function mobGridDec() {{
  const v = Math.max(2, gridCols - 1);
  const sl = document.getElementById('grid-slider');
  if (sl) sl.value = v;
  setGridSize(v);
  const lbl = document.getElementById('mob-grid-lbl');
  if (lbl) lbl.textContent = v + '\\xd7';
}}
function mobGridInc() {{
  const v = Math.min(8, gridCols + 1);
  const sl = document.getElementById('grid-slider');
  if (sl) sl.value = v;
  setGridSize(v);
  const lbl = document.getElementById('mob-grid-lbl');
  if (lbl) lbl.textContent = v + '\\xd7';
}}

// ── Init ──────────────────────────────────────────────────────────────────
(function() {{
  let initUser = null;
  try {{
    const s = localStorage.getItem('mh_user');
    if (s && MH_USERS_DATA.find(u => u.user === s)) initUser = s;
  }} catch(e) {{}}
  if (!initUser && MH_USERS_DATA.length) initUser = MH_USERS_DATA[0].user;
  if (initUser) loadUserData(initUser);
}})();
</script>
{_mh_user_modal_js(user_names, on_select_js="if (u) loadUserData(u);")}
<div class="page-footer">
  Fuente: {'<a href="' + source_url + '" target="_blank">' + series_name + '</a>' if source_url else series_name}
</div>
</body>
</html>
"""


def _mh_user_modal_css() -> str:
    """Shared CSS for the user modal button + overlay (inject inside <style>)."""
    return """
  /* ── MH user modal ── */
  .mh-usr-btn {
    display:flex; align-items:center; gap:4px;
    background:none; border:1px solid var(--border,#1e1e1e); border-radius:4px;
    color:var(--muted,#555); font-family:'DM Mono',monospace;
    font-size:.62rem; padding:4px 9px; cursor:pointer; flex-shrink:0;
    white-space:nowrap; transition:border-color .12s, color .12s;
  }
  .mh-usr-btn:hover { border-color:var(--accent,#c9a227); color:var(--text,#e0e0e0); }
  .mh-usr-btn.has-user { border-color:var(--accent,#c9a227); color:var(--accent,#c9a227); }
  .mh-modal-ov {
    display:none; position:fixed; inset:0; background:rgba(0,0,0,.78);
    z-index:500; align-items:center; justify-content:center;
  }
  .mh-modal-ov.open { display:flex; }
  .mh-modal-box {
    background:var(--surface,#111); border:1px solid var(--border,#1e1e1e);
    border-top:2px solid var(--accent,#c9a227); border-radius:6px;
    padding:1.4rem; width:min(300px,92vw); max-height:80vh; overflow-y:auto;
  }
  .mh-modal-title {
    font-family:'DM Mono',monospace; font-size:.6rem; letter-spacing:.2em;
    text-transform:uppercase; color:var(--muted,#555);
    margin-bottom:1rem; text-align:center;
  }
  .mh-usr-opt {
    padding:9px 12px; margin-bottom:5px;
    background:var(--surface2,#161616); border:1px solid var(--border,#1e1e1e);
    border-radius:4px; cursor:pointer; transition:all .15s;
    font-family:'DM Mono',monospace; font-size:.75rem;
    letter-spacing:.04em; color:var(--muted,#555);
  }
  .mh-usr-opt:hover { border-color:var(--accent,#c9a227); color:var(--text,#e0e0e0); }
  .mh-usr-opt.active { border-color:var(--accent,#c9a227); color:var(--accent,#c9a227); background:rgba(201,162,39,.07); }
  .mh-modal-close {
    display:block; margin:1rem auto 0; padding:6px 18px;
    background:var(--surface2,#161616); color:var(--muted,#555);
    border:1px solid var(--border,#1e1e1e); border-radius:4px;
    cursor:pointer; font-family:'DM Mono',monospace; font-size:.68rem;
  }
  .mh-modal-close:hover { color:var(--text,#e0e0e0); }"""


def _mh_user_modal_html(users: list[str]) -> str:
    """Shared modal overlay HTML (inject inside <body>, before <header>)."""
    return f"""
<div class="mh-modal-ov" id="mhUserModal">
  <div class="mh-modal-box">
    <div class="mh-modal-title">Seleccionar usuario</div>
    <div id="mhUserOpts"></div>
    <button class="mh-modal-close" id="mhModalClose">Cerrar</button>
  </div>
</div>"""


def _mh_user_modal_btn() -> str:
    """Button HTML for the header (inject at the end of <header>)."""
    return '<button class="mh-usr-btn" id="mhUserBtn" title="Seleccionar usuario">👤 <span id="mhULbl">—</span></button>'


def _mh_user_modal_js(users: list[str], on_select_js: str = "") -> str:
    """Shared JS for user modal logic.

    on_select_js: extra JS snippet called after a user is selected,
                  receives `username` (string or null).
    """
    users_json = json.dumps(users, ensure_ascii=False)
    return f"""
<script>
(function() {{
  const USERS = {users_json};
  const KEY   = 'mh_user';
  const modal  = document.getElementById('mhUserModal');
  const btn    = document.getElementById('mhUserBtn');
  const opts   = document.getElementById('mhUserOpts');
  const close  = document.getElementById('mhModalClose');
  if (!modal || !btn || !opts) return;

  function buildOpts() {{
    opts.innerHTML = '';
    const all = document.createElement('div');
    all.className = 'mh-usr-opt' + (localStorage.getItem(KEY) ? '' : ' active');
    all.textContent = 'Todos (sin filtro)';
    all.onclick = () => selectUser(null);
    opts.appendChild(all);
    USERS.forEach(u => {{
      const el = document.createElement('div');
      el.className = 'mh-usr-opt' + (localStorage.getItem(KEY) === u ? ' active' : '');
      el.textContent = u;
      el.onclick = () => selectUser(u);
      opts.appendChild(el);
    }});
  }}

  function updateBtn() {{
    const u = localStorage.getItem(KEY);
    const lbl = document.getElementById('mhULbl');
    if (lbl) lbl.textContent = u || '—';
    btn.title = u ? u : 'Seleccionar usuario';
    btn.classList.toggle('has-user', !!u);
  }}

  function selectUser(u) {{
    if (u) localStorage.setItem(KEY, u);
    else localStorage.removeItem(KEY);
    updateBtn();
    buildOpts();
    modal.classList.remove('open');
    {on_select_js}
  }}

  btn.addEventListener('click', e => {{ e.stopPropagation(); buildOpts(); modal.classList.add('open'); }});
  close.addEventListener('click', () => modal.classList.remove('open'));
  modal.addEventListener('click', e => {{ if (e.target === modal) modal.classList.remove('open'); }});
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') modal.classList.remove('open'); }});

  updateBtn();
}})();
</script>"""


def render_root_index_html(collections: list[dict], generated: str,
                            title: str = "Collections",
                            back_link: str = "",
                            users: list[str] = None) -> str:
    """Top-level index listing all music collections (reused for collection-group index too)."""
    cards_html = ""
    for c in collections:
        avg_pct  = c["avg_pct"]
        users_n  = c["users"]
        total    = c["total"]
        kind     = "singles" if c.get("unit") == "canciones" else "albums"
        cards_html += f"""
      <a class="col-card" data-kind="{kind}" href="{c.get('url', c['slug']+'/index.html')}">
        <div class="col-name">{c['name']}</div>
        <div class="col-meta">{users_n} users &middot; {total} {c.get('unit', 'albums')}</div>
        <div class="col-bar-wrap">
          <div class="col-bar" style="width:{avg_pct:.1f}%"></div>
        </div>
        <div class="col-pct">{avg_pct:.1f}% avg completion</div>
      </a>"""

    site_label = (
        f'<div class="site-label"><a href="{back_link}" '
        f'style="color:var(--muted);text-decoration:none;letter-spacing:.2em">'
        f'&larr; All Collections</a></div>'
        if back_link else
        '<div class="site-label">Must Hear Tracker</div>'
    )
    kinds = {"singles" if c.get("unit") == "canciones" else "albums" for c in collections}
    kind_filter = (
        '<div class="kind-seg" id="kind-seg">'
        '<button data-kind="albums">Álbumes</button>'
        '<button data-kind="singles">Singles</button></div>'
        if len(kinds) > 1 else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Must Hear — {title}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<!-- Umami Analytics -->
<script
    defer
    src="https://cloud.umami.is/script.js"
    data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"
></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg:#0a0a0a; --surface:#111; --border:#1e1e1e;
    --accent:#c9a227; --muted:#555; --text:#e0e0e0;
    --header-h:52px;
  }}
  *, *::before, *::after {{ box-sizing:border-box; margin:0; padding:0; }}
  body {{
    background:var(--bg); color:var(--text);
    font-family:'DM Sans',sans-serif; min-height:100vh;
  }}
  header {{
    position:fixed; top:0; left:0; right:0; z-index:100;
    height:var(--header-h);
    background:rgba(10,10,10,.97);
    backdrop-filter:blur(12px);
    border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:14px; padding:0 24px;
  }}
  .site-label {{
    font-family:'DM Mono',monospace; font-size:.6rem;
    letter-spacing:.18em; text-transform:uppercase;
    color:var(--muted);
  }}
  h1 {{
    font-family:'Bebas Neue',sans-serif;
    font-size:1.6rem; letter-spacing:.06em; line-height:1;
    color:var(--accent); white-space:nowrap;
  }}
  .header-meta {{
    font-family:'DM Mono',monospace; font-size:.6rem;
    color:var(--muted); margin-left:auto;
  }}
  .header-nav-link {{
    font-family:'DM Mono',monospace; font-size:.58rem;
    letter-spacing:.1em; text-transform:uppercase;
    padding:4px 10px; border-radius:3px;
    border:1px solid var(--border); color:var(--muted);
    text-decoration:none; transition:all .12s; flex-shrink:0;
  }}
  .header-nav-link:hover {{ border-color:var(--accent); color:var(--accent); }}
  main {{ position:relative; z-index:1; padding:24px 40px 80px; margin-top:var(--header-h); }}
  .section-label {{
    font-family:'DM Mono',monospace; font-size:.65rem;
    letter-spacing:.2em; text-transform:uppercase;
    color:var(--muted); margin-bottom:20px;
  }}
  .collections-grid {{
    display:grid;
    grid-template-columns:repeat(auto-fill,minmax(280px,1fr));
    gap:16px;
  }}
  .col-card {{
    display:block; text-decoration:none;
    background:var(--surface); border:1px solid var(--border);
    border-radius:6px; padding:26px 22px 20px;
    transition:border-color .15s, transform .15s;
    position:relative; overflow:hidden;
  }}
  .col-card::after {{
    content:''; position:absolute; top:0; left:0; right:0;
    height:3px; background:var(--accent);
    transform:scaleX(0); transform-origin:left;
    transition:transform .25s ease;
  }}
  .col-card:hover {{ border-color:#333; transform:translateY(-2px); }}
  .col-card:hover::after {{ transform:scaleX(1); }}
  .col-card.kind-hidden {{ display:none; }}
  .kind-seg {{ display:flex; border:1px solid var(--border); border-radius:3px; overflow:hidden; flex-shrink:0; }}
  .kind-seg button {{
    background:none; border:none; color:var(--muted); cursor:pointer;
    font-family:'DM Mono',monospace; font-size:.58rem; letter-spacing:.1em; text-transform:uppercase;
    padding:4px 10px; transition:all .12s;
  }}
  .kind-seg button + button {{ border-left:1px solid var(--border); }}
  .kind-seg button:hover {{ color:var(--text); }}
  .kind-seg button.on {{ background:#161616; color:var(--accent); }}
  .col-name {{
    font-family:'Bebas Neue',sans-serif;
    font-size:1.6rem; letter-spacing:.05em;
    color:var(--text); margin-bottom:8px; line-height:1.1;
  }}
  .col-meta {{
    font-family:'DM Mono',monospace; font-size:.65rem;
    color:var(--muted); margin-bottom:14px;
  }}
  .col-bar-wrap {{
    height:3px; background:var(--border);
    border-radius:2px; overflow:hidden; margin-bottom:6px;
  }}
  .col-bar {{
    height:100%; background:var(--accent);
    border-radius:2px; transition:width .8s ease;
  }}
  .col-pct {{
    font-family:'DM Mono',monospace; font-size:.62rem; color:var(--muted);
  }}
  footer {{
    padding:24px 40px; border-top:1px solid var(--border);
    font-family:'DM Mono',monospace; font-size:.65rem; color:var(--muted);
  }}
  @media (max-width:700px) {{
    main,footer {{ padding-left:20px; padding-right:20px; }}
  }}
  {_mh_user_modal_css()}
</style>
</head>
<body>
{_mh_user_modal_html(users or [])}
<header>
  {site_label}
  <h1>{title}</h1>
  {kind_filter}
  <div class="header-meta" id="col-count">{len(collections)} collection{'s' if len(collections) != 1 else ''}</div>
  <a class="header-nav-link" href="index_alternativo.html">Explorador ↗</a>
  <a class="header-nav-link" href="estadisticas.html">Estadísticas</a>
  {_mh_user_modal_btn()}
</header>
<main>
  <div class="section-label">All Lists</div>
  <div class="collections-grid">{cards_html}
  </div>
</main>
<footer>Generated {generated} · Data from MusicBrainz, Last.fm, RYM &amp; Scaruffi</footer>
{_mh_user_modal_js(users or [])}
<script>
(function() {{
  const seg = document.getElementById('kind-seg');
  if (!seg) return;
  const cards = document.querySelectorAll('.col-card[data-kind]');
  function apply(kind) {{
    let n = 0;
    cards.forEach(c => {{
      const hide = kind && c.dataset.kind !== kind;
      c.classList.toggle('kind-hidden', hide);
      if (!hide) n++;
    }});
    seg.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.kind === kind));
    document.getElementById('col-count').textContent = n + (n === 1 ? ' collection' : ' collections');
    try {{ localStorage.setItem('mh_kind', kind || ''); }} catch (e) {{}}
  }}
  seg.querySelectorAll('button').forEach(b => b.onclick = () =>
    apply(b.classList.contains('on') ? '' : b.dataset.kind));   // re-click → todas
  let saved = '';
  try {{ saved = localStorage.getItem('mh_kind') || ''; }} catch (e) {{}}
  apply(saved);
}})();
</script>
</body>
</html>
"""


def render_rym_charts_index_html(
    series: list[dict],
    genre_tree: list[dict],
    generated: str,
    users: list[str] = None,
) -> str:
    """
    Specialized index for RYM Charts — a lazily-rendered, collapsible genre tree.
    The full genre hierarchy (slug+name only) is embedded as JSON; children are
    rendered into the DOM on first expand. Genres with a scraped chart appear as
    links with stats; unscraped genres are shown greyed out but still expandable.
    """
    # ── pre-compute stats for each main genre ────────────────────────────────
    def _all_descendants(node: dict):
        for s in node.get("subgenres", []):
            yield s
            yield from _all_descendants(s)

    def _count_all(node: dict) -> int:
        return sum(1 + _count_all(s) for s in node.get("subgenres", []))

    def _chart_slug(genre_slug: str) -> str:
        return "rym_chart_all_time_" + genre_slug.replace("-", "_")

    # Normalize _2d_ encoding (series_meta uses it for hyphens) so lookup matches
    # _chart_slug() output which uses plain underscores.
    chart_lookup: dict[str, dict] = {}
    for s in series:
        chart_lookup[s["slug"].replace("_2d_", "_")] = s
    n_scraped    = len(chart_lookup)
    total_genres = sum(1 + _count_all(g) for g in genre_tree)

    # ── compact tree JSON (no descriptions — keep it lean ~360KB) ───────────
    def _compact(nodes: list[dict]) -> list[dict]:
        return [{"s": n["slug"], "n": n["name"],
                 "c": _compact(n.get("subgenres", []))} for n in nodes]

    compact_tree_json = json.dumps(_compact(genre_tree),
                                   ensure_ascii=False, separators=(",", ":"))

    # ── description index (slug → truncated desc, for JS panel) ──────────
    _desc_idx: dict[str, str] = {}
    def _collect_desc(nodes: list[dict]) -> None:
        for n in nodes:
            d = n.get("desc", "")
            if d:
                _desc_idx[n["slug"]] = (d[:130] + "…") if len(d) > 130 else d
            _collect_desc(n.get("subgenres", []))
    _collect_desc(genre_tree)
    desc_idx_json = json.dumps(_desc_idx, ensure_ascii=False, separators=(",", ":"))

    # ── chart data JSON (small: only scraped entries) ────────────────────────
    chart_data_json = json.dumps(
        {slug: {"total": s.get("total", 0), "pct": round(s.get("avg_pct", 0), 1)}
         for slug, s in chart_lookup.items()},
        ensure_ascii=False, separators=(",", ":"),
    )

    # ── static HTML rows for main genres (depth-0 only, includes description) ─
    main_rows_html = ""
    for g in genre_tree:
        slug   = g["slug"]
        name   = g["name"]
        desc   = g.get("desc", "")
        cslug  = _chart_slug(slug)
        chart  = chart_lookup.get(cslug)
        n_sc   = sum(1 for d in _all_descendants(g) if _chart_slug(d["slug"]) in chart_lookup)
        if chart:
            n_sc += 1  # count the main genre itself
        n_tot  = 1 + _count_all(g)
        kids   = g.get("subgenres", [])

        if chart:
            pct   = chart.get("avg_pct", 0)
            total = chart.get("total", 0)
            name_html  = f'<a class="gname scraped" href="{cslug}/index.html">{name}</a>'
            stats_html = (
                f'<span class="gstats">'
                f'<span class="gstats-bar"><span style="width:{pct:.0f}%"></span></span>'
                f'{total}&thinsp;álb&thinsp;·&thinsp;{pct:.0f}%</span>'
            )
        else:
            name_html  = f'<span class="gname unscraped">{name}</span>'
            stats_html = ""

        desc_short = (desc[:130] + "…") if len(desc) > 130 else desc
        desc_html  = f'<div class="gdesc">{desc_short}</div>' if desc_short else ""
        badge_html = f'<span class="gkids">{n_sc}/{n_tot}</span>'
        toggle_html = f'<span class="toggle" data-slug="{slug}">▶</span>' if kids else '<span class="toggle-ph"></span>'

        main_rows_html += (
            f'<div class="grow depth-0{" has-chart" if chart else ""}" data-slug="{slug}">'
            f'  {toggle_html}'
            f'  <div class="ginfo">'
            f'    <div class="gline">{name_html}{stats_html}{badge_html}</div>'
            f'    {desc_html}'
            f'  </div>'
            f'</div>'
            f'<div class="gchildren" id="gc-{slug}" style="display:none"></div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Must Hear — RYM Charts</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="icon" type="image/png" href="/images/discount.png" />
<script defer src="https://cloud.umami.is/script.js" data-website-id="5d84fd6c-0760-4a0c-a2d0-ffabb82179f5"></script>
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=DM+Mono:wght@400;500&family=DM+Sans:wght@300;400;500&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg:#0a0a0a; --surface:#111; --border:#1e1e1e;
    --accent:#c9a227; --muted:#555; --text:#e0e0e0; --header-h:52px;
  }}
  *, *::before, *::after {{ box-sizing:border-box; margin:0; padding:0; }}
  body {{ background:var(--bg); color:var(--text); font-family:'DM Sans',sans-serif; min-height:100vh; }}
  header {{
    position:fixed; top:0; left:0; right:0; z-index:100; height:var(--header-h);
    background:rgba(10,10,10,.97); backdrop-filter:blur(12px);
    border-bottom:1px solid var(--border);
    display:flex; align-items:center; gap:12px; padding:0 24px;
  }}
  /* ── MH unified nav ── */
  .mh-title {{ font-family:'Bebas Neue',sans-serif; font-size:1.1rem; letter-spacing:.1em; color:var(--text); white-space:nowrap; flex-shrink:0; }}
  .mh-nav {{ display:flex; gap:2px; flex-shrink:0; }}
  .mh-na {{ font-family:'DM Mono',monospace; font-size:.6rem; letter-spacing:.07em; text-transform:uppercase; color:var(--muted); text-decoration:none; padding:3px 8px; border-radius:3px; transition:all .12s; }}
  .mh-na:hover {{ color:var(--text); background:rgba(255,255,255,.06); }}
  .mh-na.on {{ color:var(--accent); background:rgba(255,255,255,.04); }}
  {_mh_user_modal_css()}
  /* ── tree controls bar ── */
  .tree-controls {{ display:flex; gap:8px; margin-bottom:16px; }}
  .hdr-btn {{
    font-family:'DM Mono',monospace; font-size:.55rem; letter-spacing:.08em; text-transform:uppercase;
    padding:3px 8px; border-radius:3px; border:1px solid var(--border);
    color:var(--muted); background:none; cursor:pointer; transition:all .12s;
  }}
  .hdr-btn:hover {{ border-color:var(--accent); color:var(--accent); }}
  main {{ padding:24px 40px 80px; margin-top:var(--header-h); max-width:960px; }}
  .section-label {{ font-family:'DM Mono',monospace; font-size:.65rem; letter-spacing:.2em; text-transform:uppercase; color:var(--muted); margin-bottom:12px; }}
  .genre-tree {{ display:flex; flex-direction:column; gap:2px; }}
  /* ── rows ── */
  .grow {{ display:flex; align-items:flex-start; gap:6px; border-bottom:1px solid var(--border); }}
  .depth-0 {{ padding:10px 12px; background:var(--surface); border-radius:4px; border-bottom:none; }}
  .depth-0 + .gchildren {{ margin-bottom:6px; border:1px solid var(--border); border-top:none; border-radius:0 0 4px 4px; padding:0; }}
  .depth-1 {{ padding:6px 8px 6px 28px; }}
  .depth-2 {{ padding:4px 8px 4px 52px; background:rgba(255,255,255,.015); font-size:.85em; }}
  .depth-3 {{ padding:3px 8px 3px 76px; opacity:.8; font-size:.8em; }}
  /* depth-4+ handled via inline --d variable set in JS */
  .depth-deep {{ padding:3px 8px; padding-left:calc(76px + (var(--d,4) - 3) * 24px); opacity:.75; font-size:.78em; }}
  /* ── toggle ── */
  .grow:has(.toggle[data-slug]) {{ cursor:pointer; }}
  .grow a {{ cursor:pointer; }}
  .toggle {{
    flex-shrink:0; width:18px; height:18px; display:inline-flex; align-items:center; justify-content:center;
    cursor:pointer; font-size:.6rem; color:var(--muted); transition:transform .15s, color .15s;
    user-select:none; margin-top:2px;
  }}
  .toggle.open {{ transform:rotate(90deg); color:var(--accent); }}
  .toggle-ph {{ flex-shrink:0; width:18px; }}
  /* ── content ── */
  .ginfo {{ flex:1; min-width:0; }}
  .gline {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; min-width:0; }}
  .gname {{ font-size:.88rem; font-weight:500; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:380px; }}
  a.gname.scraped {{ color:var(--text); text-decoration:none; transition:color .12s; }}
  a.gname.scraped:hover {{ color:var(--accent); }}
  .gname.unscraped {{ color:var(--muted); }}
  .depth-0 .gname {{ font-family:'Bebas Neue',sans-serif; font-size:1.3rem; letter-spacing:.04em; max-width:none; }}
  .depth-0 a.gname.scraped {{ color:var(--accent); }}
  .depth-0 .gname.unscraped {{ color:#666; }}
  .gstats {{
    display:inline-flex; align-items:center; gap:5px;
    font-family:'DM Mono',monospace; font-size:.58rem; color:var(--muted); flex-shrink:0;
  }}
  .gstats-bar {{ width:40px; height:3px; background:var(--border); border-radius:2px; overflow:hidden; flex-shrink:0; }}
  .gstats-bar span {{ display:block; height:100%; background:var(--accent); }}
  .gkids {{
    margin-left:auto; font-family:'DM Mono',monospace; font-size:.68rem;
    color:var(--muted); padding:2px 8px; border:1px solid var(--border); border-radius:10px; white-space:nowrap; flex-shrink:0;
  }}
  .gdesc {{ font-size:.82rem; color:var(--muted); margin-top:5px; line-height:1.5; max-width:700px; }}
  .gchildren {{ overflow:hidden; }}
  footer {{ padding:24px 40px; border-top:1px solid var(--border); font-family:'DM Mono',monospace; font-size:.65rem; color:var(--muted); }}
  @media (max-width:900px) {{
    main, footer {{ padding-left:16px; padding-right:16px; }}
    .gname {{ max-width:220px; }}
    .depth-2 {{ padding-left:36px; }} .depth-3 {{ padding-left:52px; }}
    .depth-deep {{ padding-left:calc(52px + (var(--d,4) - 3) * 16px); }}
  }}
</style>
</head>
{_mh_user_modal_html(users or [])}
<body>
<header>
  <div class="mh-title">RYM Charts</div>
  <nav class="mh-nav">
    <a class="mh-na" href="../index.html">Colección</a>
    <a class="mh-na" href="../index_alternativo.html">Explorador</a>
    <a class="mh-na" href="../rym_genre_tree.html">Géneros RYM</a>
    <a class="mh-na" href="../estadisticas.html">Estadísticas</a>
  </nav>
  <div style="margin-left:auto">{_mh_user_modal_btn()}</div>
</header>
<main>
  <div class="section-label">Géneros · {len(genre_tree)} principales · {total_genres} totales · {n_scraped} scrapeados</div>
  <div class="tree-controls">
    <button class="hdr-btn" onclick="expandAll()">Expandir todo</button>
    <button class="hdr-btn" onclick="collapseAll()">Colapsar todo</button>
  </div>
  <div class="genre-tree" id="gtree">
{main_rows_html}  </div>
</main>
<footer>Generated {generated} · Datos de RateYourMusic</footer>
<script>
const TREE_IDX = {{}};  // slug → compact node
const CHARTS   = {chart_data_json};
const DESC_IDX = {desc_idx_json};

(function buildIdx(nodes) {{
  for (const n of nodes) {{ TREE_IDX[n.s] = n; buildIdx(n.c || []); }}
}})({compact_tree_json});

function chartSlug(s) {{ return 'rym_chart_all_time_' + s.replace(/-/g,'_'); }}

function depthClass(depth) {{
  if (depth <= 3) return `depth-${{depth}}`;
  return `depth-deep" style="--d:${{depth}}`;  // closes class, injects style
}}

function renderNodes(nodes, depth) {{
  if (!nodes || !nodes.length) return '';
  const dcls = depthClass(depth);
  let h = '';
  for (const n of nodes) {{
    const cslug = chartSlug(n.s);
    const chart = CHARTS[cslug];
    const hasKids = n.c && n.c.length > 0;
    const tog = hasKids
      ? `<span class="toggle" data-slug="${{n.s}}">▶</span>`
      : '<span class="toggle-ph"></span>';
    const nameEl = chart
      ? `<a class="gname scraped" href="${{cslug}}/index.html">${{n.n}}</a>`
      : `<span class="gname unscraped">${{n.n}}</span>`;
    const stats = chart
      ? `<span class="gstats"><span class="gstats-bar"><span style="width:${{chart.pct}}%"></span></span>${{chart.total}}&thinsp;álb&thinsp;·&thinsp;${{chart.pct}}%</span>`
      : '';
    const desc = DESC_IDX[n.s] || '';
    const descHtml = desc ? `<div class="gdesc">${{desc}}</div>` : '';
    h += `<div class="grow ${{dcls}}${{chart?' has-chart':''}}" data-slug="${{n.s}}">${{tog}}<div class="ginfo"><div class="gline">${{nameEl}}${{stats}}</div>${{descHtml}}</div></div>`;
    if (hasKids) h += `<div class="gchildren" id="gc-${{n.s}}" style="display:none"></div>`;
  }}
  return h;
}}

// toggle: uses rowEl.nextElementSibling to avoid duplicate-ID issues
function toggle(slug, rowEl) {{
  let el = rowEl && rowEl.nextElementSibling;
  if (!el || !el.classList.contains('gchildren')) {{
    el = document.getElementById('gc-' + slug);  // static depth-0 fallback
  }}
  if (!el) return;
  const t = rowEl && rowEl.querySelector('.toggle[data-slug]');
  const isOpen = el.style.display !== 'none';
  if (!isOpen && !el.dataset.rendered) {{
    const node = TREE_IDX[slug];
    if (node) {{
      const depth = (parseInt(rowEl.className.match(/depth-(\\d+)/)?.[1])
                     || parseInt(rowEl.style.getPropertyValue('--d'))
                     || 0) + 1;
      el.innerHTML = renderNodes(node.c, depth);
      el.dataset.rendered = '1';
    }}
  }}
  el.style.display = isOpen ? 'none' : 'block';
  if (t) t.classList.toggle('open', !isOpen);
}}

// Single delegated listener on the whole tree — handles all depths
document.getElementById('gtree').addEventListener('click', e => {{
  const row = e.target.closest('.grow');
  if (!row) return;
  if (e.target.closest('a')) return;        // let name links navigate normally
  const t = row.querySelector('.toggle[data-slug]');
  if (!t) return;
  const slug = t.dataset.slug;
  toggle(slug, row);
}});

function expandAll() {{
  function doExpand(root) {{
    root.querySelectorAll('.gchildren').forEach(el => {{
      const row = el.previousElementSibling;
      if (!row) return;
      const t = row.querySelector('.toggle[data-slug]');
      if (!t) return;
      const slug = t.dataset.slug;
      if (!el.dataset.rendered) {{
        const node = TREE_IDX[slug];
        if (node) {{
          const depth = (parseInt(row.className.match(/depth-(\\d+)/)?.[1])
                         || parseInt(row.style.getPropertyValue('--d'))
                         || 0) + 1;
          el.innerHTML = renderNodes(node.c, depth);
          el.dataset.rendered = '1';
        }}
      }}
      el.style.display = 'block';
      t.classList.add('open');
    }});
  }}
  // Three passes: each pass exposes newly rendered .gchildren
  doExpand(document.getElementById('gtree'));
  doExpand(document.getElementById('gtree'));
  doExpand(document.getElementById('gtree'));
}}

function collapseAll() {{
  document.querySelectorAll('.gchildren').forEach(el => {{
    el.style.display = 'none';
    const row = el.previousElementSibling;
    const t = row && row.querySelector('.toggle[data-slug]');
    if (t) t.classList.remove('open');
  }});
}}


</script>
{_mh_user_modal_js(users or [])}
</body>
</html>
"""


def update_root_index(root_dir: Path, collection_name: str, slug: str,
                      users_index: list[dict], generated: str,
                      url: str = "", users: list[str] = None) -> None:
    """Read existing root index data (if any), upsert this collection, rewrite."""
    with _INDEX_LOCK:
        meta_file = root_dir / ".collections_meta.json"

        # Load existing metadata
        if meta_file.exists():
            collections = json.loads(meta_file.read_text())
        else:
            collections = []

        # Compute avg completion for this collection
        avg_pct = (sum(u["pct"] for u in users_index) / len(users_index)) if users_index else 0
        total   = users_index[0]["total"] if users_index else 0

        entry = {
            "slug":    slug,
            "name":    collection_name,
            "users":   len(users_index),
            "total":   total,
            "avg_pct": round(avg_pct, 1),
            "updated": generated,
        }
        if url:
            entry["url"] = url

        # Upsert by slug
        existing = [c for c in collections if c["slug"] != slug]
        existing.append(entry)
        existing.sort(key=lambda c: c["name"])

        meta_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2))

        # Render and write root index
        render_users = users or sorted(
            u["user"] for u in users_index if u.get("user") and u["user"] != "_group"
        ) or None
        html = render_root_index_html(existing, generated, users=render_users)
        (root_dir / "index.html").write_text(html, encoding="utf-8")
        print(f"📋 root index → {root_dir / 'index.html'} ({len(existing)} collections)")


def update_collection_group_index(root_dir: Path, collection_name: str,
                                   collection_slug: str, series_name: str,
                                   series_slug: str, users_index: list[dict],
                                   generated: str, users: list[str] = None) -> None:
    """Upsert a series into a collection-group index (e.g. pitchfork/index.html),
    then update the root index with the group as a single entry."""
    with _INDEX_LOCK:
        coll_dir  = root_dir / collection_slug
        coll_dir.mkdir(parents=True, exist_ok=True)
        meta_file = coll_dir / ".series_meta.json"

        series = json.loads(meta_file.read_text()) if meta_file.exists() else []

        avg_pct = (sum(u["pct"] for u in users_index) / len(users_index)) if users_index else 0
        total   = users_index[0]["total"] if users_index else 0

        entry = {
            "slug":    series_slug,
            "name":    series_name,
            "users":   len(users_index),
            "total":   total,
            "avg_pct": round(avg_pct, 1),
            "updated": generated,
        }
        existing_series = [s for s in series if s["slug"] != series_slug]
        existing_series.append(entry)
        existing_series.sort(key=lambda s: s["name"])
        meta_file.write_text(json.dumps(existing_series, ensure_ascii=False, indent=2))

        # For RYM Charts, use the genre-tree index if rym_genres.json is available
        genres_json = coll_dir / "rym_genres.json"
        if collection_slug == "rym_charts" and genres_json.exists():
            genre_tree = json.loads(genres_json.read_text())
            html = render_rym_charts_index_html(existing_series, genre_tree, generated, users=users)
        else:
            html = render_root_index_html(
                existing_series, generated,
                title=collection_name,
                back_link="../index.html",
                users=users,
            )
        (coll_dir / "index.html").write_text(html, encoding="utf-8")
        print(f"📋 group index → {coll_dir / 'index.html'} ({len(existing_series)} series)")

        # Update root index: represent the whole group as one entry
        group_avg   = round(sum(s["avg_pct"] for s in existing_series) / len(existing_series), 1)
        group_total = sum(s["total"] for s in existing_series)
        group_users = len(users_index)
        root_proxy  = [{"user": "_group", "pct": group_avg, "total": group_total, "heard": 0}
                       for _ in range(group_users)]
        update_root_index(
            root_dir,
            collection_name=collection_name,
            slug=collection_slug,
            users_index=root_proxy,
            generated=generated,
            url=f"{collection_slug}/index.html",
            users=users,
        )


# ── MAIN ──────────────────────────────────────────────────────────────────────


# ══════════════════════════════════════════════════════════════════════════════
# MUST HEAR DB LAYER  (--must-hear-db)
# Lee álbumes/descripciones/géneros/urls de must_hear.db (esquema normalizado).
# Los scrobbles siguen en rym_lastfm.db (--scrobbles-db).
# ══════════════════════════════════════════════════════════════════════════════

def mh_get_users(mh_conn: sqlite3.Connection) -> list[str]:
    """Lista de usuarios desde must_hear.db.users."""
    rows = mh_conn.execute("SELECT username FROM users ORDER BY username").fetchall()
    return [r[0] for r in rows]


_USER_ALBUMS_CACHE: dict[tuple, set] = {}
_USER_ALBUMS_LOCK = threading.Lock()


def mh_get_user_albums(scrobbles_conn: sqlite3.Connection, user: str) -> set[tuple]:
    """Memorizado por (fichero de DB, usuario): la DB de scrobbles no cambia
    durante una ejecución y se pedía una vez por colección (miles de veces)."""
    try:
        db_file = scrobbles_conn.execute("PRAGMA database_list").fetchone()[2]
    except Exception:
        db_file = ""
    key = (db_file, user)
    if db_file and key in _USER_ALBUMS_CACHE:
        return _USER_ALBUMS_CACHE[key]
    res = _mh_get_user_albums_uncached(scrobbles_conn, user)
    if db_file:
        with _USER_ALBUMS_LOCK:
            _USER_ALBUMS_CACHE[key] = res
    return res


def _mh_get_user_albums_uncached(scrobbles_conn: sqlite3.Connection, user: str) -> set[tuple]:
    """
    Devuelve set de (norm_artist, norm_album) escuchados por user.
    Compatible con schema old (tabla scrobbles con user TEXT) y
    new (tablas scrobbles_<user> con FKs a artists/albums).
    """
    if _scrobbles_schema(scrobbles_conn) == "new":
        tbl = _user_table_name(user)
        exists = scrobbles_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone()
        if not exists:
            return set()
        rows = scrobbles_conn.execute(f"""
            SELECT ar.name, al.name
            FROM {tbl} sc
            JOIN artists ar ON ar.id = sc.artist_id
            JOIN albums  al ON al.id = sc.album_id
            WHERE sc.album_id IS NOT NULL
        """).fetchall()
    else:
        rows = scrobbles_conn.execute(
            "SELECT artist, album FROM scrobbles "
            "WHERE user=? AND album IS NOT NULL AND album != ''",
            (user,)
        ).fetchall()
    return {(_norm(r[0]), _norm(r[1])) for r in rows}


def mh_populate_user_heard(mh_conn: sqlite3.Connection,
                            scrobbles_conn: sqlite3.Connection,
                            user: str, album_ids_heard: list[tuple]):
    """
    Puebla user_heard en must_hear.db para un usuario dado.
    album_ids_heard: lista de (album_id, first_heard_ts)
    """
    row = mh_conn.execute(
        "SELECT id FROM users WHERE username=?", (user,)
    ).fetchone()
    if not row:
        mh_conn.execute(
            "INSERT OR IGNORE INTO users (username, lastfm_username, added_timestamp) VALUES (?,?,?)",
            (user, user, int(time.time()))
        )
        row = mh_conn.execute("SELECT id FROM users WHERE username=?", (user,)).fetchone()
    user_id = row[0]
    for album_id, first_ts in album_ids_heard:
        mh_conn.execute(
            "INSERT OR IGNORE INTO user_heard (user_id, album_id, first_heard_at) VALUES (?,?,?)",
            (user_id, album_id, first_ts)
        )
    mh_conn.commit()


def mh_load_collection(mh_conn: sqlite3.Connection,
                        collection_slug: str) -> list[dict]:
    """
    Carga todos los álbumes de una colección desde must_hear.db.
    Devuelve lista de dicts con los mismos campos que series_cache.json
    más todos los campos enriquecidos (desc, genres, urls...).
    """
    rows = mh_conn.execute("""
        SELECT
            al.id,
            ar.name                AS artist,
            al.name                AS title,
            al.year,
            al.release_group_mbid  AS mbid,
            ca.rank,
            am.desc_lfm_album,
            am.desc_lfm_artist,
            am.desc_mb_album,
            am.desc_mb_artist,
            al.yt_id,
            al.rateyourmusic_url   AS rym,
            al.spotify_id,
            al.spotify_url,
            al.cover_url,
            al.scaruffi_rating,
            al.scaruffi_note,
            al.wikipedia_url,
            am.wikipedia_content,
            al.aoty_user_score,
            al.aoty_critic_score,
            al.metacritic_score,
            al.label
        FROM collection_albums ca
        JOIN collections c        ON c.id  = ca.collection_id
        JOIN albums al            ON al.id = ca.album_id
        JOIN artists ar           ON ar.id = al.artist_id
        LEFT JOIN album_metadata am ON am.album_id = al.id
        WHERE c.slug = ?
        ORDER BY ca.rank ASC NULLS LAST, al.year ASC
    """, (collection_slug,)).fetchall()

    col_names = [
        "id","artist","title","year","mbid","rank",
        "desc_lfm_album","desc_lfm_artist","desc_mb_album","desc_mb_artist",
        "yt_id","rym","spotify_id","spotify_url","cover_url",
        "scaruffi_rating","scaruffi_note","wikipedia_url","wikipedia_content",
        "aoty_user_score","aoty_critic_score","metacritic_score","label",
    ]

    albums = []
    for i, row in enumerate(rows):
        rd = dict(zip(col_names, row))
        rd["number"] = rd["rank"] or (i + 1)
        # Géneros desde album_genres (JOIN genres)
        genre_rows = mh_conn.execute("""
            SELECT g.name FROM genres g
            JOIN album_genres ag ON ag.genre_id = g.id
            WHERE ag.album_id = ?
            ORDER BY ag.weight DESC
            LIMIT 6
        """, (rd["id"],)).fetchall()
        rd["genres"] = [r[0] for r in genre_rows]
        albums.append(rd)

    return albums


def mh_write_collection_data(data_dir: Path, users_albums: dict) -> None:
    """
    Escribe los datos de una colección en formato compartido:
      data/albums.json — lista de álbumes (sin 'heard'), una sola vez
      data/heard.json  — {usuario: [índices en albums.json escuchados]}
    `users_albums`: {usuario: [dicts de álbum con 'heard']}, todos con el mismo
    orden de álbumes. Borra los antiguos data/<usuario>.json (copias completas).
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    base, heard = None, {}
    for user, albums_data in users_albums.items():
        if base is None:
            base = [{k: v for k, v in a.items() if k != "heard"} for a in albums_data]
        heard[user] = [i for i, a in enumerate(albums_data) if a.get("heard")]
    if base is None:
        return
    dump = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))
    (data_dir / "albums.json").write_text(dump(base), encoding="utf-8")
    (data_dir / "heard.json").write_text(dump(heard), encoding="utf-8")
    for user in users_albums:
        old = data_dir / (re.sub(r"[^a-z0-9]", "_", user.lower()) + ".json")
        if old.name not in ("albums.json", "heard.json"):
            old.unlink(missing_ok=True)


def mh_album_to_json(album: dict, heard: bool) -> dict:
    """
    Construye el dict JSON por álbum directamente desde must_hear.db,
    sin necesidad de los caches intermedios (desc_db, yt_cache, etc.).
    Mantiene la misma estructura de salida que album_to_json() para
    compatibilidad con los templates HTML existentes.
    """
    mbid = album.get("mbid", "")
    cover = album.get("cover_url") or (f"{CAA}/{mbid}/front-500" if mbid else "")
    return {
        "n":               album.get("number", 0),
        "title":           album.get("title", ""),
        "artist":          album.get("artist", ""),
        "year":            album.get("year"),
        "mbid":            mbid,
        "heard":           heard,
        "cover":           cover,
        "spotify_id":      album.get("spotify_id", ""),
        "spotify_url":     album.get("spotify_url", ""),
        "desc_lfm_album":  album.get("desc_lfm_album", ""),
        "desc_lfm_artist": album.get("desc_lfm_artist", ""),
        "desc_mb_album":   album.get("desc_mb_album", ""),
        "desc_mb_artist":  album.get("desc_mb_artist", ""),
        "yt_id":           album.get("yt_id", ""),
        "genres":          album.get("genres", []),
        "rym":             album.get("rym", ""),
        "scaruffi_rating":   album.get("scaruffi_rating"),
        "scaruffi_note":     album.get("scaruffi_note", ""),
        "wikipedia_url":     album.get("wikipedia_url", ""),
        "aoty_user_score":   album.get("aoty_user_score"),
        "aoty_critic_score": album.get("aoty_critic_score"),
        "metacritic_score":  album.get("metacritic_score"),
        "label":             album.get("label", ""),
    }


_ALBUM_METADATA_FIELDS = frozenset({
    "desc_lfm_album", "desc_lfm_artist",
    "desc_mb_album",  "desc_mb_artist",
    "wikipedia_content",
    "producers", "engineers", "credits",
})


def mh_fetch_covers(mh_conn: sqlite3.Connection, albums: list,
                     lfm_key: str = "", discogs_token: str = "") -> None:
    """
    Busca portadas de mayor calidad para los álbumes de una colección.

    Estrategia por prioridad:
      0. Bases propias (mb_proxy): portada que ya encontró otro proyecto
      1. front-250 en cover_url existente → reemplaza por front-500 (sin red)
      2. CAA: sigue redirect para obtener URL real de alta resolución (necesita mbid)
      3. Last.fm album.getInfo: extralarge/mega (~300-500 px)
      4. Discogs search: cover_image (suele ser 600 px+, requiere token)

    Guarda el resultado en albums.cover_url y actualiza album en memoria.
    """
    CAA_PREFIX = "https://coverartarchive.org/release-group"
    PLACEHOLDER = "2a96cbd8b46e442fc41c2b86b821562f"  # imagen vacía Last.fm
    ts = int(time.time())

    upgraded = fetched = already_ok = 0
    total = len(albums)

    for i, album in enumerate(albums, 1):
        album_id  = album["id"]
        mbid      = album.get("mbid", "")
        title     = album.get("title", "")
        artist    = album.get("artist", "")
        current   = album.get("cover_url") or ""

        print(f"  [{i}/{total}] {artist} — {title}", end="  ")

        # ── Upgrade rápido front-250 → front-500 ──────────────────────────────
        if "front-250" in current:
            new_url = current.replace("front-250", "front-500")
            mh_conn.execute(
                "UPDATE albums SET cover_url=?, last_updated=? WHERE id=?",
                (new_url, ts, album_id)
            )
            album["cover_url"] = new_url
            upgraded += 1
            print("⬆ 250→500")
            continue

        # Si ya tiene portada externa (no archive.org), saltamos
        if current and CAA_PREFIX not in current and "archive.org" not in current:
            already_ok += 1
            print("✓")
            continue

        new_cover = ""

        # ── Bases propias (las de CAA no valen aquí: son justo las que se comprueban) ──
        new_cover = next((u for u in base_propia.enlaces(base_propia.disco(artist, title), "portada")
                          if "archive.org" not in u), "")

        # ── Estrategia 1: CAA redirect (res completa, verifica existencia) ────
        if mbid and not new_cover:
            try:
                req = urllib.request.Request(
                    f"{CAA_PREFIX}/{mbid}/front",
                    headers={"User-Agent": UA}
                )
                with urllib.request.urlopen(req, timeout=12) as r:
                    new_cover = r.url   # URL real tras el redirect
            except Exception:
                pass
            time.sleep(0.3)

        # ── Estrategia 2: Last.fm album.getInfo ──────────────────────────────
        if not new_cover and lfm_key:
            try:
                params = urllib.parse.urlencode({
                    "method": "album.getinfo",
                    "artist": artist, "album": title,
                    "api_key": lfm_key, "format": "json",
                    "autocorrect": 1,
                })
                req = urllib.request.Request(
                    f"{LASTFM_API_URL}?{params}",
                    headers={"User-Agent": UA}
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read())
                images = data.get("album", {}).get("image", [])
                # reversed: empieza por mega/extralarge (los mayores)
                for img in reversed(images):
                    src = img.get("#text", "")
                    if src and PLACEHOLDER not in src:
                        new_cover = src
                        break
            except Exception:
                pass
            time.sleep(0.25)

        # ── Estrategia 3: Discogs search ──────────────────────────────────────
        if not new_cover and discogs_token:
            try:
                q = urllib.parse.urlencode({
                    "q": f"{artist} {title}",
                    "type": "release", "per_page": "1",
                })
                req = urllib.request.Request(
                    f"https://api.discogs.com/database/search?{q}",
                    headers={
                        "User-Agent":    UA,
                        "Authorization": f"Discogs token={discogs_token}",
                    }
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read())
                results = data.get("results", [])
                if results:
                    img = results[0].get("cover_image") or results[0].get("thumb", "")
                    if img:
                        new_cover = img
            except Exception:
                pass
            time.sleep(0.5)

        if new_cover:
            mh_conn.execute(
                "UPDATE albums SET cover_url=?, last_updated=? WHERE id=?",
                (new_cover, ts, album_id)
            )
            album["cover_url"] = new_cover
            fetched += 1
            print("🖼")
        else:
            print("✗ sin portada")

    mh_conn.commit()
    print(f"\n  portadas: {upgraded} actualizadas 250→500 · "
          f"{fetched} nuevas · {already_ok} ya correctas")


def mh_save_fetched_data(mh_conn: sqlite3.Connection, album_id: int, fields: dict):
    """
    Persiste datos recién obtenidos en must_hear.db.
    - Campos de texto largo → album_metadata
    - Resto (urls, ids, scores…) → albums
    Solo rellena campos vacíos (COALESCE). No sobreescribe.
    """
    valid = {k: v for k, v in fields.items() if v not in (None, "", [], {})}
    if not valid:
        return
    ts = int(time.time())

    meta_fields  = {k: v for k, v in valid.items() if k in _ALBUM_METADATA_FIELDS}
    album_fields = {k: v for k, v in valid.items() if k not in _ALBUM_METADATA_FIELDS}

    if album_fields:
        set_parts, params = [], []
        for col, val in album_fields.items():
            if isinstance(val, list):
                val = json.dumps(val, ensure_ascii=False)
            set_parts.append(f"{col} = COALESCE({col}, ?)")
            params.append(val)
        set_parts.append("last_updated = ?")
        params.extend([ts, album_id])
        mh_conn.execute(
            f"UPDATE albums SET {', '.join(set_parts)} WHERE id=?",
            params
        )

    if meta_fields:
        # Garantizar que existe la fila en album_metadata
        mh_conn.execute(
            "INSERT OR IGNORE INTO album_metadata (album_id) VALUES (?)",
            (album_id,)
        )
        set_parts, params = [], []
        for col, val in meta_fields.items():
            if isinstance(val, list):
                val = json.dumps(val, ensure_ascii=False)
            set_parts.append(f"{col} = COALESCE({col}, ?)")
            params.append(val)
        params.append(album_id)
        mh_conn.execute(
            f"UPDATE album_metadata SET {', '.join(set_parts)} WHERE album_id=?",
            params
        )


def mh_save_genres(mh_conn: sqlite3.Connection, album_id: int,
                   genres: list[str], source: str = "musicbrainz"):
    """Inserta géneros nuevos en genres + album_genres para un álbum."""
    ts = int(time.time())
    for g in genres:
        g = g.lower().strip()
        if not g:
            continue
        mh_conn.execute(
            "INSERT OR IGNORE INTO genres (name, source, last_updated) VALUES (?,?,?)",
            (g, source, ts)
        )
        gid = mh_conn.execute("SELECT id FROM genres WHERE name=?", (g,)).fetchone()[0]
        mh_conn.execute(
            "INSERT OR IGNORE INTO album_genres (album_id, genre_id, weight) VALUES (?,?,?)",
            (album_id, gid, 1.0)
        )


def mh_sync_mb_collection(mh_conn: sqlite3.Connection,
                           slug: str,
                           name: str,
                           source_url: str,
                           albums: list[dict]) -> list[dict]:
    """Upsert a MusicBrainz series into must_hear.db.
    The DB has NO unique constraints on slug/name/artist, so every table
    uses SELECT-first to avoid duplicates on repeated runs.
    Returns album list with 'id' field populated from DB."""
    ts = int(time.time())

    # ── 1. Collection row ─────────────────────────────────────────────────────
    row = mh_conn.execute(
        "SELECT id FROM collections WHERE slug=?", (slug,)
    ).fetchone()
    if row:
        coll_id = row[0]
        mh_conn.execute(
            "UPDATE collections SET name=?, source_url=?, source_type=?, "
            "last_updated=? WHERE id=?",
            (name, source_url, "musicbrainz", ts, coll_id)
        )
        print(f"  📋 Colección existente '{slug}' (id={coll_id}) — actualizando")
    else:
        mh_conn.execute(
            "INSERT INTO collections "
            "(name, slug, source_url, source_type, last_updated, added_timestamp) "
            "VALUES (?,?,?,?,?,?)",
            (name, slug, source_url, "musicbrainz", ts, ts)
        )
        coll_id = mh_conn.execute(
            "SELECT id FROM collections WHERE slug=?", (slug,)
        ).fetchone()[0]
        print(f"  📋 Colección nueva '{slug}' creada (id={coll_id})")
    mh_conn.commit()

    # ── 2. Albums ─────────────────────────────────────────────────────────────
    result = []
    for album in albums:
        artist_name = album.get("artist", "")
        title       = album.get("title", "")
        mbid        = album.get("mbid", "") or None
        year        = album.get("year")
        rank        = album.get("number", 0)

        # Artist: SELECT by name (idx_mh_artists_name), insert only if missing
        artist_row = mh_conn.execute(
            "SELECT id FROM artists WHERE name=?", (artist_name,)
        ).fetchone()
        if artist_row:
            artist_id = artist_row[0]
        else:
            mh_conn.execute(
                "INSERT INTO artists (name, added_timestamp) VALUES (?,?)",
                (artist_name, ts)
            )
            artist_id = mh_conn.execute(
                "SELECT id FROM artists WHERE name=?", (artist_name,)
            ).fetchone()[0]

        # Album: buscar por release_group_mbid primero (tiene UNIQUE constraint),
        # luego por (artist_id, name) como fallback.
        album_row = None
        if mbid:
            album_row = mh_conn.execute(
                "SELECT id FROM albums WHERE release_group_mbid=?", (mbid,)
            ).fetchone()
        if not album_row:
            album_row = mh_conn.execute(
                "SELECT id FROM albums WHERE artist_id=? AND name=?",
                (artist_id, title)
            ).fetchone()

        if album_row:
            album_id = album_row[0]
            # Solo escribir release_group_mbid si el campo está NULL en esta fila
            # (nunca sobreescribir — evita violar el UNIQUE constraint)
            mh_conn.execute(
                "UPDATE albums SET "
                "release_group_mbid = CASE WHEN release_group_mbid IS NULL THEN ? ELSE release_group_mbid END, "
                "year               = COALESCE(year, ?), "
                "last_updated       = ? "
                "WHERE id=?",
                (mbid, year, ts, album_id)
            )
        else:
            mh_conn.execute(
                "INSERT INTO albums "
                "(artist_id, name, year, release_group_mbid, added_timestamp) "
                "VALUES (?,?,?,?,?)",
                (artist_id, title, year, mbid, ts)
            )
            album_id = mh_conn.execute(
                "SELECT id FROM albums WHERE artist_id=? AND name=?",
                (artist_id, title)
            ).fetchone()[0]

        # collection_albums: SELECT by (collection_id, album_id) — no UNIQUE constraint
        ca_row = mh_conn.execute(
            "SELECT id FROM collection_albums "
            "WHERE collection_id=? AND album_id=?",
            (coll_id, album_id)
        ).fetchone()
        if not ca_row:
            mh_conn.execute(
                "INSERT INTO collection_albums (collection_id, album_id, rank) "
                "VALUES (?,?,?)",
                (coll_id, album_id, rank)
            )

        merged = dict(album)
        merged["id"] = album_id
        result.append(merged)

    # ── 3. Update total ───────────────────────────────────────────────────────
    mh_conn.execute(
        "UPDATE collections SET total_albums=?, last_updated=? WHERE id=?",
        (len(result), ts, coll_id)
    )
    mh_conn.commit()
    print(f"  💾 DB: '{slug}' → {len(result)} álbumes guardados en must_hear.db")
    return result


# ── GLOBAL DB OPERATIONS (no specific collection target) ─────────────────────

def mh_global_fetch_lastfm(mh_conn: sqlite3.Connection,
                             api_key: str, api_secret: str,
                             album_ids: list[int] | None = None) -> None:
    """Fetch Last.fm + MusicBrainz descriptions for albums in must_hear.db
    that are missing at least one description field.
    If album_ids is given, only those albums are processed (targeted mode).
    Persiste directamente en album_metadata usando mh_save_fetched_data."""

    # Álbumes con algún campo de descripción vacío
    if album_ids:
        placeholders = ",".join("?" * len(album_ids))
        rows = mh_conn.execute(f"""
            SELECT al.id, ar.name, al.name, al.release_group_mbid,
                   COALESCE(am.desc_lfm_album,  '') as dla,
                   COALESCE(am.desc_lfm_artist, '') as dlar,
                   COALESCE(am.desc_mb_album,   '') as dma,
                   COALESCE(am.desc_mb_artist,  '') as dmar
            FROM albums al
            JOIN artists ar ON ar.id = al.artist_id
            LEFT JOIN album_metadata am ON am.album_id = al.id
            WHERE al.id IN ({placeholders})
              AND (COALESCE(am.desc_lfm_album,  '') = ''
               OR  COALESCE(am.desc_lfm_artist, '') = ''
               OR  COALESCE(am.desc_mb_album,   '') = ''
               OR  COALESCE(am.desc_mb_artist,  '') = '')
            ORDER BY ar.name, al.name
        """, album_ids).fetchall()
    else:
        rows = mh_conn.execute("""
            SELECT al.id, ar.name, al.name, al.release_group_mbid,
                   COALESCE(am.desc_lfm_album,  '') as dla,
                   COALESCE(am.desc_lfm_artist, '') as dlar,
                   COALESCE(am.desc_mb_album,   '') as dma,
                   COALESCE(am.desc_mb_artist,  '') as dmar
            FROM albums al
            JOIN artists ar ON ar.id = al.artist_id
            LEFT JOIN album_metadata am ON am.album_id = al.id
            WHERE am.album_id IS NULL
               OR (COALESCE(am.desc_lfm_album,  '') = ''
              AND  COALESCE(am.desc_lfm_artist, '') = ''
              AND  COALESCE(am.desc_mb_album,   '') = ''
              AND  COALESCE(am.desc_mb_artist,  '') = '')
            ORDER BY ar.name, al.name
        """).fetchall()

    if not rows:
        print("✅ Todos los álbumes ya tienen descripciones en DB")
        return

    scope = f"{len(rows)} de {len(album_ids)} álbumes objetivo" if album_ids else f"{len(rows)} álbumes en toda la DB"
    print(f"📖 {scope} con alguna descripción vacía")

    DESC_FIELDS = ("desc_lfm_album", "desc_lfm_artist", "desc_mb_album", "desc_mb_artist")

    try:
        network = _LfmCompatNetwork(api_key=api_key, api_secret=api_secret)
    except Exception as e:
        print(f"  ❌ Error conectando con Last.fm: {e}")
        return

    ts      = int(time.time())
    updated = 0
    for i, (alb_id, artist, title, mbid, dla, dlar, dma, dmar) in enumerate(rows):
        if i % 25 == 0:
            print(f"  {i}/{len(rows)}...")

        entry = {
            "desc_lfm_album":  dla,
            "desc_lfm_artist": dlar,
            "desc_mb_album":   dma,
            "desc_mb_artist":  dmar,
        }
        changed = {}

        # ── Last.fm album wiki ───────────────────────────────────────────────
        if not entry["desc_lfm_album"]:
            try:
                wiki = _clean_lfm_text(
                    network.get_album(artist, title).get_wiki_summary() or ""
                )
                if len(wiki) > 40:
                    changed["desc_lfm_album"] = wiki[:800]
            except Exception:
                pass
            time.sleep(0.25)

        # ── Last.fm artist bio ───────────────────────────────────────────────
        if not entry["desc_lfm_artist"]:
            try:
                bio = _clean_lfm_text(
                    network.get_artist(artist).get_bio_summary() or ""
                )
                if len(bio) > 40:
                    changed["desc_lfm_artist"] = bio[:800]
            except Exception:
                pass
            time.sleep(0.25)

        # ── MusicBrainz annotation — álbum ──────────────────────────────────
        if not entry["desc_mb_album"] and mbid:
            try:
                url = f"{MB_WS}/release-group/{mbid}?inc=annotation&fmt=json"
                req = urllib.request.Request(url, headers={"User-Agent": "MustHearScraper/1.0"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = json.loads(r.read())
                ann = (data.get("annotation") or "").strip()
                if ann and len(ann) > 40:
                    changed["desc_mb_album"] = ann[:800]
            except Exception:
                pass
            time.sleep(0.5)

        # ── MusicBrainz annotation — artista ────────────────────────────────
        if not entry["desc_mb_artist"]:
            try:
                # Buscar MBID del artista desde MB
                q   = urllib.parse.quote(f'artist:"{artist}"')
                url = f"{MB_WS}/artist?query={q}&limit=1&fmt=json"
                req = urllib.request.Request(url, headers={"User-Agent": "MustHearScraper/1.0"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    data = json.loads(r.read())
                artists_mb = data.get("artists", [])
                if artists_mb:
                    ambid = artists_mb[0].get("id", "")
                    if ambid:
                        url2 = f"{MB_WS}/artist/{ambid}?inc=annotation&fmt=json"
                        req2 = urllib.request.Request(url2, headers={"User-Agent": "MustHearScraper/1.0"})
                        with urllib.request.urlopen(req2, timeout=600) as r2:
                            data2 = json.loads(r2.read())
                        ann = (data2.get("annotation") or "").strip()
                        if ann and len(ann) > 40:
                            changed["desc_mb_artist"] = ann[:800]
            except Exception:
                pass
            time.sleep(0.5)

        if changed:
            mh_save_fetched_data(mh_conn, alb_id, changed)
            updated += 1
            if updated % 50 == 0:
                mh_conn.commit()

    mh_conn.commit()
    print(f"✅ {updated}/{len(rows)} álbumes con nuevas descripciones guardadas en DB")


def _is_global_mode(args) -> bool:
    """True when no specific collection target was given → operate on whole DB.
    Los flags de enriquecimiento global (--lastfm-info, --youtube, --caratulas)
    sin --series/--name/--slug explícito implican siempre modo global."""
    has_enrichment_flag = (
        getattr(args, "lastfm_info", False) or
        getattr(args, "youtube",     False) or
        getattr(args, "caratulas",   False) or
        getattr(args, "genres",      False)
    )
    has_explicit_collection = (
        getattr(args, "slug",            None) or
        getattr(args, "scaruffi_decades", False) or
        getattr(args, "scaruffi_decade",  None) or
        getattr(args, "aoty_decades",     False) or
        getattr(args, "aoty_decade_list", None) or
        getattr(args, "sputnik_years",    None) or
        getattr(args, "rym_url",           None) or
        getattr(args, "rym_chart_url",    None) or
        getattr(args, "rym_genres_fetch", False) or
        getattr(args, "rym_genres_print", False) or
        getattr(args, "rym_genre",        None) or
        getattr(args, "rym_genre_all",    None) or
        getattr(args, "collection",       None) or
        args.series != DEFAULT_SERIES or
        args.name   != "1001 Albums You Must Hear Before You Die"
    )
    if has_enrichment_flag and not has_explicit_collection:
        return True
    return not has_explicit_collection


def mh_global_fetch_covers(mh_conn: sqlite3.Connection,
                            lfm_key: str = "", discogs_token: str = "") -> None:
    """Fetch HD covers for ALL albums in must_hear.db that are missing one."""
    PLACEHOLDER = "2a96cbd8b46e442fc41c2b86b821562f"
    rows = mh_conn.execute("""
        SELECT al.id, ar.name, al.name, al.release_group_mbid, al.cover_url
        FROM albums al JOIN artists ar ON ar.id = al.artist_id
        WHERE al.cover_url IS NULL OR al.cover_url = ''
           OR al.cover_url LIKE '%front-250%'
           OR instr(al.cover_url, ?) > 0
        ORDER BY ar.name, al.name
    """, (PLACEHOLDER,)).fetchall()
    if not rows:
        print("✅ Todos los álbumes ya tienen portada en DB")
        return
    albums = [
        {"id": r[0], "artist": r[1], "title": r[2], "mbid": r[3] or "", "cover_url": r[4] or ""}
        for r in rows
    ]
    print(f"🖼  {len(albums)} álbumes sin portada completa en toda la DB")
    mh_fetch_covers(mh_conn, albums, lfm_key=lfm_key, discogs_token=discogs_token)


def _load_proxies_from_env(env_path: str) -> list[str]:
    """Parse PROXY_N= lines from an .env file (only uncommented lines)."""
    import re as _re
    proxies = []
    try:
        for line in Path(env_path).read_text(errors="replace").splitlines():
            m = _re.match(r"^\s*PROXY_\d+\s*=\s*(.+)", line)
            if m:
                raw = m.group(1).strip().strip("'\"")
                if raw:
                    proxies.append(raw if "://" in raw else "http://" + raw)
    except FileNotFoundError:
        pass
    return proxies


def _is_public_proxy(p: str) -> bool:
    """True for unauthenticated non-local proxies (disposable public proxies)."""
    host_part = p.split("//")[-1]
    if "@" in host_part:
        return False                # has credentials → trusted
    bare = host_part.split(":")[0].lower()
    if bare in ("127.0.0.1", "localhost", "::1") or bare.startswith("100."):
        return False                # loopback or Tailscale CGNAT range
    return True                     # bare host:port with no auth → public


def _probe_proxies_from_env(env_path: str,
                             timeout: float = 1,
                             max_public: int = 50) -> list[str]:
    """Select proxies from env_path for the YouTube pool.

    - Private proxies (authenticated or local) are always included as-is.
    - Public proxies (bare host:port, zero-padded PROXY_NNN keys) are TCP-tested
      in parallel; only the fastest ``max_public`` are included.
    - The .env file is NOT modified here; dead proxies are only removed when
      they actually fail during YouTube searches (see _rotate_proxy).
    """
    import re as _re
    import socket
    import time as _time
    import concurrent.futures as _cf

    def _normalise(raw: str) -> str:
        raw = raw.strip().strip("'\"")
        return raw if "://" in raw else "http://" + raw

    try:
        text = Path(env_path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []

    private: list[str] = []
    public_candidates: list[str] = []

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Any uncommented PROXY_...= line (any digit count → catches Tailscale/Webshare header too)
        m = _re.match(r"PROXY_\d+\s*=\s*(.+)", line)
        if not m:
            continue
        url = _normalise(m.group(1))
        if _is_public_proxy(url):
            public_candidates.append(url)
        else:
            private.append(url)

    def _tcp_test(url: str) -> tuple[str, float | None]:
        host_port = url.split("//")[-1].split("@")[-1]
        host, _, port_s = host_port.rpartition(":")
        if not host or not port_s:
            return url, None
        try:
            port = int(port_s)
        except ValueError:
            return url, None
        t0 = _time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                pass
            return url, _time.monotonic() - t0
        except Exception:
            return url, None

    n = len(public_candidates)
    if n:
        workers = min(n, 256)
        print(f"  🔍 probando {n} proxies públicos (timeout={timeout}s) …")
        with _cf.ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_tcp_test, public_candidates))
        good_public = sorted(
            [(url, t) for url, t in results if t is not None],
            key=lambda x: x[1],
        )[:max_public]
        ms_range = (
            f"{good_public[0][1]*1000:.0f}–{good_public[-1][1]*1000:.0f} ms"
            if good_public else "—"
        )
        print(f"  ✅ {len(good_public)}/{n} públicos válidos  latencia {ms_range}")
        public_urls = [url for url, _ in good_public]
    else:
        public_urls = []

    if private:
        print(f"  🔒 {len(private)} proxies privados (sin prueba TCP)")

    return private + public_urls


def mh_global_fetch_youtube(mh_conn: sqlite3.Connection,
                             cooldown_days: int = 30,
                             proxies: list[str] | None = None,
                             commit_every: int = 25,
                             dead_threshold: int = 2,
                             env_path: str = "db/.env",
                             cookies_browser: str = "") -> None:
    """Fetch YouTube IDs for ALL albums in must_hear.db that are missing one.

    Uses a shared work queue: if a proxy dies (``dead_threshold`` consecutive
    failures), it is deactivated and its remaining work is picked up by other
    workers.  Commits to DB every ``commit_every`` results so progress is
    never lost on interruption.
    """
    import threading
    import queue as _queue

    # Ensure yt_searched_at column exists (one-time migration)
    cols = {r[1] for r in mh_conn.execute("PRAGMA table_info(albums)")}
    if "yt_searched_at" not in cols:
        mh_conn.execute("ALTER TABLE albums ADD COLUMN yt_searched_at INTEGER")
        mh_conn.commit()

    cooldown_sec = cooldown_days * 86400
    rows = mh_conn.execute("""
        SELECT al.id, ar.name, al.name
        FROM albums al JOIN artists ar ON ar.id = al.artist_id
        WHERE (al.yt_id IS NULL OR al.yt_id = '')
          AND (al.yt_searched_at IS NULL
               OR al.yt_searched_at < strftime('%s','now') - ?)
        ORDER BY ar.name, al.name
    """, (cooldown_sec,)).fetchall()
    if not rows:
        print("✅ Sin álbumes pendientes de búsqueda YouTube")
        return

    # Primero lo que ya encontró otro proyecto propio
    pendientes = []
    for alb_id, artist, title in rows:
        own = base_propia.enlace(base_propia.disco(artist, title), "youtube")
        if own:
            mh_conn.execute("UPDATE albums SET yt_id=?, last_updated=?, yt_searched_at=? WHERE id=?",
                            (own, int(time.time()), int(time.time()), alb_id))
        else:
            pendientes.append((alb_id, artist, title))
    mh_conn.commit()
    print(f"📚 {len(rows) - len(pendientes)} vídeos de las bases propias")
    rows = pendientes
    if not rows:
        return

    n_proxies = len(proxies) if proxies else 1
    print(f"🎬 {len(rows)} álbumes  ·  {n_proxies} {'proxies' if proxies else 'hilo local'}  "
          f"·  commit cada {commit_every}")

    ts      = int(time.time())
    total   = len(rows)
    work_q: _queue.Queue  = _queue.Queue()
    result_q: _queue.Queue = _queue.Queue()
    for row in rows:
        work_q.put(row)


    dead_proxies: set[str] = set()

    def _rotate_proxy(dead_url: str) -> str | None:
        """Comment out dead proxy, uncomment next public #PROXY_NNN=, return new URL."""
        import re as _re
        env = Path(env_path)
        try:
            lines = env.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError as e:
            print(f"  ⚠ _rotate_proxy: no se puede leer {env_path}: {e}")
            return None

        dead_bare = dead_url.split("//")[-1].strip()

        # Pass 1: delete the dead proxy line entirely
        out: list[str] = []
        deleted = False
        for line in lines:
            raw = line.rstrip("\r\n")
            if (not deleted
                    and not raw.startswith("#")
                    and "PROXY_" in raw
                    and "=" in raw):
                val = raw.split("=", 1)[1].strip().strip("'\"")
                val_bare = val.split("//")[-1].strip()
                if val_bare == dead_bare:
                    deleted = True
                    continue  # drop the line
            out.append(line)

        if not deleted:
            print(f"  ⚠ _rotate_proxy: no encontrado en .env: {dead_bare}")

        # Pass 2: activate next commented public PROXY_NNN=
        new_url: str | None = None
        out2: list[str] = []
        for line in out:
            raw = line.rstrip("\r\n")
            if (new_url is None
                    and _re.match(r"^#PROXY_\d{3,}=", raw)):
                val = raw[1:].split("=", 1)[1].strip().strip("'\"")
                full = val if "://" in val else "http://" + val
                if _is_public_proxy(full):
                    # uncomment: strip leading '#'
                    out2.append(line[1:])
                    new_url = full
                    continue
            out2.append(line)

        try:
            env.write_text("".join(out2), encoding="utf-8")
            print(f"  .env: eliminado {dead_bare}"
                  + (f"  →  activado {new_url.split('//')[-1]}" if new_url else "  (sin reemplazo)"))
        except OSError as e:
            print(f"  ⚠ _rotate_proxy: no se puede escribir {env_path}: {e}")
        return new_url

    def worker(proxy: str, label: str) -> None:
        consecutive_fail = 0
        disposable = _is_public_proxy(proxy)
        while True:
            try:
                alb_id, artist, title = work_q.get_nowait()
            except _queue.Empty:
                break

            if proxy in dead_proxies:
                work_q.put((alb_id, artist, title))
                break

            yt_id: str | None = None
            for attempt in range(3):
                result = _yt_search(f"{artist} {title} full album", proxy=proxy, cookies_browser=cookies_browser)
                if result is not None:
                    yt_id = result
                    consecutive_fail = 0
                    break
                wait = attempt + 1
                print(f"  [{label}] ⚠ intento {attempt+1}/3 +{wait}s — {artist} — {title}")
                time.sleep(wait)

            if yt_id is None:
                consecutive_fail += 1
                work_q.put((alb_id, artist, title))
                if disposable and consecutive_fail >= dead_threshold:
                    dead_proxies.add(proxy)
                    print(f"  [{label}] ✗ proxy público eliminado tras {consecutive_fail} fallos")
                    result_q.put(("DEAD", proxy))
                    break
                # authenticated/local proxy: log but keep trying
                if not disposable:
                    print(f"  [{label}] ⚠ fallo {consecutive_fail} (proxy de confianza, no se elimina)")
            else:
                result_q.put((alb_id, yt_id, artist, title, label))

        result_q.put(None)  # sentinel

    def _start_worker(proxy: str) -> threading.Thread:
        label = proxy.split("//")[-1].split("@")[-1] if proxy else "local"
        t = threading.Thread(target=worker, args=(proxy, label), daemon=True)
        t.start()
        return t

    if proxies:
        threads = [_start_worker(p) for p in proxies]
        n_workers = len(proxies)
    else:
        threads = [_start_worker("")]
        n_workers = 1

    # Main thread: sole writer
    done = found = skipped = pending = sentinels = 0
    while sentinels < n_workers:
        item = result_q.get()
        if item is None:
            sentinels += 1
            continue
        if isinstance(item, tuple) and len(item) == 2 and item[0] == "DEAD":
            new_proxy = _rotate_proxy(item[1])
            if new_proxy:
                new_label = new_proxy.split("//")[-1].split("@")[-1]
                print(f"  ↺ {item[1].split('//')[-1]} → {new_label}")
                threads.append(_start_worker(new_proxy))
                n_workers += 1
            continue
        alb_id, yt_id, artist, title, label = item
        if yt_id is None:
            skipped += 1
            continue
        if yt_id:
            mh_conn.execute(
                "UPDATE albums SET yt_id=?, last_updated=?, yt_searched_at=? WHERE id=?",
                (yt_id, ts, ts, alb_id),
            )
            found += 1
        else:
            mh_conn.execute(
                "UPDATE albums SET yt_searched_at=? WHERE id=?", (ts, alb_id)
            )
        done += 1
        pending += 1
        if pending >= commit_every:
            mh_conn.commit()
            pending = 0
        if yt_id or done % 50 == 0:
            print(f"  [{label}] {done}/{total}  ✓{found}  ✗{skipped}  "
                  f"{'✓' if yt_id else '·'} {artist} — {title}")

    if pending:
        mh_conn.commit()

    remaining = work_q.qsize()
    for t in threads:
        t.join()

    print(f"✅ {found}/{total} YouTube IDs guardados  "
          f"·  sin resultado:{done - found}  "
          f"·  proxies muertos:{len(dead_proxies)}  "
          f"·  sin procesar (proxies agotados):{remaining}")


def mh_global_fetch_genres(mh_conn: sqlite3.Connection) -> None:
    """Fetch MusicBrainz genres for albums that have NO entry in album_genres."""
    rows = mh_conn.execute("""
        SELECT al.id, ar.name, al.name, al.release_group_mbid
        FROM albums al
        JOIN artists ar ON ar.id = al.artist_id
        LEFT JOIN album_genres ag ON ag.album_id = al.id
        WHERE ag.album_id IS NULL
          AND al.release_group_mbid IS NOT NULL AND al.release_group_mbid != ''
        ORDER BY ar.name, al.name
    """).fetchall()

    if not rows:
        print("✅ Todos los álbumes con MBID ya tienen géneros en DB")
        return

    print(f"🎸 {len(rows)} álbumes sin géneros en toda la DB — consultando MusicBrainz...")
    found  = 0
    skipped = 0
    for i, (alb_id, artist, title, mbid) in enumerate(rows):
        if i % 25 == 0:
            print(f"  {i}/{len(rows)}...")
        try:
            url = f"{MB_WS}/release-group/{mbid}?inc=genres&fmt=json"
            req = urllib.request.Request(url, headers={
                "User-Agent": "MustHearAlbums/1.0 (https://github.com/musthear)",
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=600) as r:
                data = json.loads(r.read())
            genres_raw = [
                (g["name"].lower(), g.get("count", 1))
                for g in data.get("genres", [])
                if g["name"].lower() not in GENRE_BLACKLIST and len(g["name"]) > 2
            ]
            genres_raw.sort(key=lambda x: x[1], reverse=True)
            genres = [g for g, _ in genres_raw[:6]]
            if genres:
                mh_save_genres(mh_conn, alb_id, genres, source="musicbrainz")
                found += 1
            else:
                skipped += 1
        except Exception:
            skipped += 1
        time.sleep(1.1)  # MB rate limit

    mh_conn.commit()
    print(f"✅ {found}/{len(rows)} álbumes con géneros nuevos guardados ({skipped} sin géneros en MB)")


def _discover_group_slugs(root_dir: Path) -> dict:
    """Scan root_dir for .series_meta.json files to map series_slug → group_slug."""
    groups = {}
    for meta_file in root_dir.glob("*/.series_meta.json"):
        group_slug = meta_file.parent.name
        for s in json.loads(meta_file.read_text()):
            groups[s["slug"]] = group_slug
    return groups


def _regen_one_collection(mh_conn, scrobbles_conn, root_dir: Path,
                           slug: str, name: str, out_dir: Path,
                           users: list, generated: str,
                           collection_slug: str = None,
                           collection_name: str = None,
                           update_db: bool = True) -> None:
    """Regenerate HTML pages for one MusicBrainz-series collection using DB data."""
    source_url_row = mh_conn.execute(
        "SELECT source_url FROM collections WHERE slug=?", (slug,)
    ).fetchone()
    source_url = (source_url_row[0] or "") if source_url_row else ""
    albums = mh_load_collection(mh_conn, slug)
    if not albums:
        print(f"  ⚠ '{slug}' vacía, saltando")
        return
    print(f"  📦 {len(albums)} álbumes")
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = out_dir / "data"
    data_dir.mkdir(exist_ok=True)

    # Pass 1: collect per-user data, write JSON and update DB
    user_data = []
    for user in users:
        user_scrobbles = mh_get_user_albums(scrobbles_conn, user) if scrobbles_conn else set()
        albums_data    = []
        heard_ids      = []
        for album in albums:
            heard = check_heard(user_scrobbles, album)
            jdata = mh_album_to_json(album, heard)
            if heard:
                heard_ids.append((album["id"], 0))
            albums_data.append(jdata)

        heard_count = sum(1 for a in albums_data if a["heard"])
        pct         = round(heard_count / len(albums_data) * 100, 1) if albums_data else 0
        if heard_ids and update_db:
            mh_populate_user_heard(mh_conn, scrobbles_conn, user, heard_ids)
        user_data.append({
            "user": user, "albums_data": albums_data,
            "heard_count": heard_count, "pct": pct,
        })
        print(f"   {user}: {heard_count}/{len(albums_data)} ({pct}%)")

    mh_write_collection_data(data_dir, {d["user"]: d["albums_data"] for d in user_data})

    # Build sorted users_index with full data available
    users_index = sorted(
        [{"user": d["user"],
          "heard": d["heard_count"], "total": len(d["albums_data"]), "pct": d["pct"]}
         for d in user_data],
        key=lambda u: u["pct"], reverse=True,
    )

    # Pass 2: write single index.html with dynamic user switching (no per-user HTML files)
    (out_dir / "index.html").write_text(
        render_collection_html_v2(users_index, name, generated, source_url=source_url),
        encoding="utf-8"
    )
    print(f"  📋 {out_dir / 'index.html'}")

    usernames = [d["user"] for d in user_data]
    if collection_slug:
        update_collection_group_index(
            root_dir, collection_name, collection_slug,
            name, slug, users_index, generated, users=usernames,
        )
    else:
        update_root_index(root_dir, name, slug, users_index, generated, users=usernames)


def global_index_only(args, root_dir: Path, mh_conn, scrobbles_conn,
                      workers: int = 8) -> None:
    """Regenerate HTML pages for ALL known collections (scaruffi, aoty, MB series).

    RYM Charts (1512 collections) and MB series loops run in parallel using
    ThreadPoolExecutor.  Each thread opens its own DB connection so that
    SQLite is never shared across threads.  update_root_index /
    update_collection_group_index are protected by _INDEX_LOCK (RLock).
    """
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    users = getattr(args, "users", None) or (mh_get_users(mh_conn) if mh_conn else [])
    if not users:
        print("❌ No hay usuarios en la DB")
        return
    print(f"👥 {len(users)} usuarios: {', '.join(users)}")

    mh_db_path  = getattr(args, "must_hear_db", None)
    scr_db_path = getattr(args, "scrobbles_db", None) or getattr(args, "db", None)

    def _open_mh():
        if not mh_db_path:
            return None
        c = sqlite3.connect(mh_db_path)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def _open_scr():
        if not scr_db_path:
            return None
        c = sqlite3.connect(scr_db_path)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    # ── Scaruffi ──────────────────────────────────────────────────────────────
    if (root_dir / "scaruffi").exists():
        print("\n── Scaruffi ──────────────────────────────────────────────────")
        a = copy.copy(args)
        a.scaruffi_decades = True
        a.index_only       = True
        if mh_conn:
            a._sca_mh_conn = mh_conn
        run_scaruffi(a, root_dir)

    # ── AOTY ──────────────────────────────────────────────────────────────────
    if (root_dir / "aoty").exists():
        print("\n── AOTY ──────────────────────────────────────────────────────")
        try:
            from tools.must_hear.aoty_must_hear import run_aoty
            a = copy.copy(args)
            a.aoty_decades = None
            a.force_scrape = False
            a.scrobbles_db = scr_db_path
            if mh_conn:
                a._aoty_mh_conn = mh_conn
            run_aoty(a, root_dir)
        except Exception as e:
            print(f"  ⚠ AOTY error: {e}")

    # ── MusicBrainz series (from must_hear.db) ────────────────────────────────
    if not mh_conn:
        print("⚠ Sin --must-hear-db: no se pueden regenerar colecciones MB")
        return

    group_map   = _discover_group_slugs(root_dir)
    group_names = {}
    root_meta   = root_dir / ".collections_meta.json"
    if root_meta.exists():
        for c in json.loads(root_meta.read_text()):
            group_names[c["slug"]] = c["name"]

    # ── Sputnikmusic ──────────────────────────────────────────────────────────
    if (root_dir / "sputnik").exists():
        print("\n── Sputnikmusic ───────────────────────────────────────────────")
        try:
            from tools.must_hear.sputnik_must_hear import run_sputnik
            sp_rows = mh_conn.execute(
                "SELECT slug FROM collections WHERE slug LIKE 'sputnik_%'"
            ).fetchall()
            sp_years = sorted(
                int(r[0].replace("sputnik_", ""))
                for r in sp_rows
                if r[0].replace("sputnik_", "").isdigit()
            )
            if sp_years:
                a = copy.copy(args)
                a.sputnik_years   = sp_years
                a.force_scrape    = False
                a.index_only      = True
                a._sputnik_mh_conn = mh_conn
                run_sputnik(a, root_dir)
        except Exception as e:
            print(f"  ⚠ Sputnik error: {e}")

    # ── RYM Charts (parallelized) ──────────────────────────────────────────────
    rc_rows = mh_conn.execute(
        "SELECT slug, name, source_url FROM collections WHERE slug LIKE 'rym_chart_%'"
    ).fetchall()
    if rc_rows:
        print(f"\n── RYM Charts ({len(rc_rows)} colecciones, {workers} hilos) ──────────")
        try:
            from tools.must_hear.rym_charts_must_hear import run_rym_chart

            def _rym_worker(rc_slug, rc_name, rc_url):
                th_mh = _open_mh()
                try:
                    a = copy.copy(args)
                    a.index_only          = True
                    a.force_scrape        = False
                    a.rym_chart_url       = rc_url or (
                        "https://rateyourmusic.com/charts/top/album/"
                        + rc_slug.replace("rym_chart_", "") + "/")
                    a.slug                = rc_slug
                    a.name                = rc_name or ""
                    a._rym_chart_mh_conn  = th_mh
                    run_rym_chart(a, root_dir)
                finally:
                    if th_mh:
                        th_mh.close()

            n_workers = min(workers, len(rc_rows))
            with ThreadPoolExecutor(max_workers=n_workers) as pool:
                futs = {pool.submit(_rym_worker, s, n, u): s for s, n, u in rc_rows}
                done = 0
                for fut in as_completed(futs):
                    done += 1
                    rc_slug = futs[fut]
                    try:
                        fut.result()
                    except Exception as exc:
                        print(f"  ⚠ RYM Charts {rc_slug}: {exc}")
                    if done % 100 == 0 or done == len(rc_rows):
                        print(f"  … {done}/{len(rc_rows)} RYM charts listos")
        except Exception as e:
            print(f"  ⚠ RYM Charts error: {e}")

    # ── MB series (parallelized) ───────────────────────────────────────────────
    skip = {"scaruffi"}
    rows = mh_conn.execute("SELECT slug, name FROM collections ORDER BY name").fetchall()
    mb_rows = [(s, n) for s, n in rows
               if s not in skip and not s.startswith("aoty")
               and not s.startswith("scaruffi_")
               and not s.startswith("sputnik_")
               and not s.startswith("rym_chart_")]

    if mb_rows:
        print(f"\n── MB series ({len(mb_rows)} colecciones, {workers} hilos) ────────────")

        def _mb_worker(slug, name):
            th_mh  = _open_mh()
            th_scr = _open_scr()
            try:
                g_slug = group_map.get(slug)
                if g_slug:
                    out_dir = root_dir / g_slug / slug
                    g_name  = group_names.get(g_slug, g_slug.replace("_", " ").title())
                else:
                    out_dir = root_dir / slug
                    g_slug  = None
                    g_name  = None
                _regen_one_collection(
                    th_mh, th_scr, root_dir,
                    slug, name, out_dir, users, generated,
                    collection_slug=g_slug, collection_name=g_name,
                    update_db=False,
                )
            finally:
                if th_mh:  th_mh.close()
                if th_scr: th_scr.close()

        n_workers = min(workers, len(mb_rows))
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = {pool.submit(_mb_worker, s, n): s for s, n in mb_rows}
            done_mb = 0
            for fut in as_completed(futs):
                slug = futs[fut]
                done_mb += 1
                try:
                    fut.result()
                except Exception as exc:
                    print(f"  ⚠ MB {slug}: {exc}")
                if done_mb % 50 == 0 or done_mb == len(mb_rows):
                    print(f"  … {done_mb}/{len(mb_rows)} MB series listas")

    print(f"\n✅ Global index-only done → {root_dir / 'index.html'}")


def main():
    parser = argparse.ArgumentParser(description="1001 Albums Must Hear — HTML Generator")
    _default_mh  = "db/must_hear_rym_new.db"
    _default_scr = "db/lastfm_cache_rym_new_normalized.db"
    parser.add_argument("--must-hear-db", dest="must_hear_db",
                        default=_default_mh if Path(_default_mh).exists() else None,
                        help="Ruta a must_hear.db (esquema normalizado: albums, artists, genres...)")
    parser.add_argument("--scrobbles-db", dest="scrobbles_db", default=None,
                        help="Ruta a rym_lastfm.db (scrobbles para calcular heard). "
                             "Si no se indica, se usa --must-hear-db para usuarios y scrobbles.")
    # Compatibilidad: --db sigue funcionando como alias de --scrobbles-db
    parser.add_argument("--db", dest="db",
                        default=_default_scr if Path(_default_scr).exists() else None,
                        help="[legacy] Alias de --scrobbles-db para compatibilidad")
    parser.add_argument("--out",    default="docs/must_hear",
                        help="Directorio raíz de salida (contiene el index superior)")
    parser.add_argument("--series", default=DEFAULT_SERIES, help="URL de la serie en MusicBrainz")
    parser.add_argument("--name",   default="1001 Albums You Must Hear Before You Die",
                        help="Nombre de la serie (usado en títulos y en el index superior)")
    parser.add_argument("--collection", default=None,
                        help="Nombre del grupo/colección que agrupa varias series "
                             "(ej: 'pitchfork'). Crea docs/must_hear/<collection>/<serie>/")
    parser.add_argument("--slug",   default=None,
                        help="Nombre del subdirectorio para esta colección (auto si no se indica)")
    parser.add_argument("--cache",  default=None,
                        help="Caché local del scraping (por defecto <out>/<slug>/series_cache.json)")
    parser.add_argument("--users",       nargs="*", help="Usuarios específicos (por defecto todos)")
    parser.add_argument("--force-scrape", action="store_true",
                        help="Re-scrapear la fuente aunque haya caché (para cuando la colección fue actualizada)")
    # ── Fuentes de descripción (opcionales, combinables) ──
    parser.add_argument("--1001-albums", dest="gen_1001", action="store_true",
                        help="Scrape 1001albumsgenerator.com para descripciones y Spotify IDs")

    parser.add_argument("--lastfm-api-key",        dest="lastfm_api_key",        default=None,
                        help="Last.fm API key (para wiki de álbumes/artistas)")
    parser.add_argument("--lastfm-api-secret",     dest="lastfm_api_secret",     default=None,
                        help="Last.fm API secret")
    parser.add_argument("--lastfm-info",  dest="lastfm_info", action="store_true",
                        help="Fetch descripciones Last.fm + MusicBrainz para álbumes sin ella. "
                             "Credenciales en orden: --lastfm-api-key/secret → env "
                             "LASTFM_API_KEY/SECRET → SOPS (.encrypted.env). "
                             "Requiere --must-hear-db.")
    parser.add_argument("--youtube",      action="store_true",
                        help="Pre-fetch YouTube video IDs for all albums (saved in youtube_cache.json)")
    parser.add_argument("--youtube-proxies", default="", metavar="PROXY_LIST",
                        help="Comma-separated proxies. Bare user:pass@host:port gets http:// prepended.")
    parser.add_argument("--youtube-proxies-env", default="", metavar="PATH",
                        help="Ruta a .env con entradas PROXY_N= (comentadas o no). "
                             "Se combinan con --youtube-proxies. "
                             "Defecto: db/.env si existe.")
    parser.add_argument("--youtube-cookies-browser", default="", metavar="BROWSER",
                        help="Navegador del que extraer cookies para yt-dlp "
                             "(chrome, firefox, chromium, edge…). "
                             "Necesario para vídeos con restricción de edad.")
    parser.add_argument("--rateyourmusic", dest="rateyourmusic", action="store_true",
                        help="Pre-fetch RateYourMusic URLs via SearXNG (saved in rym_cache.json)")
    parser.add_argument("--searxng",      dest="searxng", default="http://localhost:8485",
                        help="URL base de la instancia SearXNG con JSON habilitado (default: http://localhost:8485)")
    parser.add_argument("--genres",       action="store_true",
                        help="Pre-fetch géneros desde MusicBrainz (guardado en genres_mb_cache.json)")
    parser.add_argument("--audit",        action="store_true",
                        help="Mostrar álbumes sin descripción / sin YouTube y salir")
    parser.add_argument("--index-only",   action="store_true",
                        help="Solo regenerar HTMLs y ambos índices desde caché existente, sin scrapear ni APIs")
    parser.add_argument("--index-workers", dest="index_workers", type=int, default=8,
                        help="Hilos paralelos para --index-only (default: 8)")
    parser.add_argument("--scaruffi-decades", dest="scaruffi_decades", action="store_true",
                        help="Scrapear decadas de Scaruffi (scaruffiplaylists.netlify.app)")
    parser.add_argument("--decade", dest="scaruffi_decade", nargs="+", metavar="DECADE",
                        help="Décadas a (re)scrapear: 60 70 80 90 00 10  (borra caché y re-fetcha)")
    parser.add_argument("--caratulas", dest="caratulas", action="store_true",
                        help="Buscar carátulas HD para álbumes Scaruffi (CAA → Last.fm → Discogs)")
    parser.add_argument("--discogs-token", dest="discogs_token", default="",
                        help="Token Discogs para carátulas HD (opcional, mejora resultados)")
    parser.add_argument("--scaruffi-debug",   dest="scaruffi_debug",   action="store_true",
                        help="Guardar HTML/Markdown crudo de Scaruffi para depurar el parser")
    parser.add_argument("--aoty-decades", dest="aoty_decades", action="store_true",
                        help="Scrapear décadas de AOTY (albumoftheyear.org/must-hear/YYYYs/)")
    parser.add_argument("--aoty-decade", dest="aoty_decade_list", nargs="+", metavar="DECADE",
                        help="Décadas AOTY específicas a (re)scrapear: 1950s 1960s ... 2020s")
    parser.add_argument("--aoty-force", dest="aoty_force_scrape", action="store_true",
                        help="Re-scrapear AOTY aunque haya caché")
    parser.add_argument("--sputnik-years", dest="sputnik_years", nargs="+", type=int,
                        metavar="YEAR",
                        help="Scrapear charts de Sputnikmusic: --sputnik-years 2020 2021 2022")
    parser.add_argument("--sputnik-force", dest="sputnik_force_scrape", action="store_true",
                        help="Re-scrapear Sputnikmusic aunque haya caché")
    parser.add_argument("--rym-list", dest="rym_url", default=None, metavar="URL",
                        help="URL de lista RateYourMusic a scrapear (abre navegador visible "
                             "para pasar Cloudflare; estado guardado en ~/.rym_playwright_state/)")
    parser.add_argument("--rym-chart", dest="rym_chart_url", default=None, metavar="URL",
                        help="URL de chart RateYourMusic (ej: rateyourmusic.com/charts/top/album/all-time/g:ambient-americana/)")
    parser.add_argument("--rym-chart-limit", dest="rym_chart_limit", type=int, default=0,
                        metavar="N",
                        help="Limitar el chart a N álbumes (0 = sin límite)")
    # ── RYM Genres ──
    parser.add_argument("--rym-genres-fetch", dest="rym_genres_fetch", action="store_true",
                        default=False,
                        help="Obtener árbol de géneros de rateyourmusic.com/genres/ y guardarlo")
    parser.add_argument("--rym-genres-print", dest="rym_genres_print", action="store_true",
                        default=False,
                        help="Mostrar árbol de géneros guardado")
    parser.add_argument("--rym-genre", dest="rym_genre", default=None, metavar="SLUG",
                        help="Scrapear chart del género/subgénero indicado (ej: dark-ambient)")
    parser.add_argument("--rym-genre-all", dest="rym_genre_all", default=None, metavar="PARENT",
                        help="Scrapear charts de todos los subgéneros de un género padre (ej: ambient)")
    parser.add_argument("--rym-genre-mermaid", dest="rym_genre_mermaid", action="store_true",
                        help="Generar página interactiva del árbol de géneros RYM (html_rym_genre_mermaid.py)")
    parser.add_argument("--genres-json", dest="genres_json", default="",
                        help="Ruta explícita a rym_genres.json (para --rym-genre-mermaid)")
    parser.add_argument("--output", dest="output", default="",
                        help="Ruta de salida para --rym-genre-mermaid")
    args = parser.parse_args()

    root_dir = Path(args.out)
    root_dir.mkdir(parents=True, exist_ok=True)

    # ── Conexiones a bases de datos ──────────────────────────────────────────
    # --db es alias legacy de --scrobbles-db
    scrobbles_db_path = args.scrobbles_db or args.db
    mh_db_path        = args.must_hear_db

    mh_conn         = None
    scrobbles_conn  = None

    if mh_db_path:
        p = Path(mh_db_path)
        if not p.exists():
            print(f"❌ --must-hear-db no existe: {p}", file=__import__("sys").stderr)
            return
        mh_conn = sqlite3.connect(str(p))
        mh_conn.execute("PRAGMA journal_mode=WAL")
        mh_conn.execute("PRAGMA synchronous=NORMAL")
        print(f"🗄  must_hear.db: {p}")

    if scrobbles_db_path:
        p = Path(scrobbles_db_path)
        if not p.exists():
            print(f"❌ --scrobbles-db no existe: {p}", file=__import__("sys").stderr)
            return
        scrobbles_conn = sqlite3.connect(str(p))
        scrobbles_conn.execute("PRAGMA query_only=ON")
        print(f"🗄  scrobbles.db: {p}")

    # ── Global mode: no specific collection target ────────────────────────────
    if mh_conn and _is_global_mode(args):
        if args.index_only:
            global_index_only(args, root_dir, mh_conn, scrobbles_conn,
                              workers=getattr(args, "index_workers", 8))
            if mh_conn: mh_conn.close()
            if scrobbles_conn: scrobbles_conn.close()
            return
        do_covers  = getattr(args, "caratulas",   False)
        do_youtube = getattr(args, "youtube",     False)
        do_lastfm  = getattr(args, "lastfm_info", False)
        do_genres  = getattr(args, "genres",      False)
        if do_covers or do_youtube or do_lastfm or do_genres:
            if do_covers:
                mh_global_fetch_covers(
                    mh_conn,
                    lfm_key=getattr(args, "lastfm_api_key", "") or "",
                    discogs_token=getattr(args, "discogs_token", "") or "",
                )
            if do_youtube:
                # Explicit proxies from --youtube-proxies flag
                yt_proxies = [
                    p if "://" in p else "http://" + p
                    for raw in args.youtube_proxies.split(",")
                    if (p := raw.strip())
                ]
                env_path = args.youtube_proxies_env or "db/.env"
                if not yt_proxies:
                    # Probe ALL PROXY_NNN= entries in .env, keep the fast ones
                    yt_proxies = _probe_proxies_from_env(env_path)
                else:
                    print(f"  Proxies explícitos: {len(yt_proxies)}")
                mh_global_fetch_youtube(mh_conn, proxies=yt_proxies or None,
                                        env_path=env_path,
                                        cookies_browser=getattr(args, "youtube_cookies_browser", ""))
            if do_genres:
                mh_global_fetch_genres(mh_conn)
            if do_lastfm:
                lfm_key, lfm_secret = _resolve_lastfm_credentials(args)
                if not lfm_key:
                    print("❌ --lastfm-info: no se encontraron credenciales.\n"
                          "   Usa --lastfm-api-key/secret, env LASTFM_API_KEY/SECRET, "
                          "o .encrypted.env con SOPS.",
                          file=__import__("sys").stderr)
                else:
                    print(f"\n📖 Last.fm + MusicBrainz descripciones (global DB)")
                    mh_global_fetch_lastfm(mh_conn, lfm_key, lfm_secret)
            if mh_conn: mh_conn.close()
            if scrobbles_conn: scrobbles_conn.close()
            return

    # Scaruffi mode: fully separate flow
    if getattr(args, "scaruffi_decades", False):
        if mh_conn:
            args._sca_mh_conn = mh_conn
        run_scaruffi(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # AOTY mode: fully separate flow
    if getattr(args, "aoty_decades", False) or getattr(args, "aoty_decade_list", None):
        from tools.must_hear.aoty_must_hear import run_aoty
        args.scrobbles_db   = scrobbles_db_path
        args.aoty_decades   = getattr(args, "aoty_decade_list", None)
        args.force_scrape   = getattr(args, "aoty_force_scrape", False)
        if mh_conn:
            args._aoty_mh_conn = mh_conn
        # Resolve Last.fm credentials (for description fetch + covers)
        if not getattr(args, "lastfm_api_key", None):
            _k, _s = _resolve_lastfm_credentials(args)
            if _k:
                args.lastfm_api_key    = _k
                args.lastfm_api_secret = _s
        run_aoty(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # Sputnikmusic mode: fully separate flow
    if getattr(args, "sputnik_years", None):
        from tools.must_hear.sputnik_must_hear import run_sputnik
        args.scrobbles_db     = scrobbles_db_path
        args.force_scrape     = getattr(args, "sputnik_force_scrape", False)
        if mh_conn:
            args._sputnik_mh_conn = mh_conn
        run_sputnik(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RateYourMusic list mode: fully separate flow
    if getattr(args, "rym_url", None):
        from tools.must_hear.rym_must_hear import run_rym
        args.scrobbles_db = scrobbles_db_path
        if mh_conn:
            args._rym_mh_conn = mh_conn
        run_rym(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RateYourMusic chart mode
    if getattr(args, "rym_chart_url", None):
        from tools.must_hear.rym_charts_must_hear import run_rym_chart
        args.scrobbles_db = scrobbles_db_path
        if mh_conn:
            args._rym_chart_mh_conn = mh_conn
        run_rym_chart(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RYM Genres — fetch tree
    if getattr(args, "rym_genres_fetch", False):
        from tools.must_hear.rym_genres_scraper import run_rym_genres_fetch
        run_rym_genres_fetch(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RYM Genres — print tree
    if getattr(args, "rym_genres_print", False):
        from tools.must_hear.rym_genres_scraper import run_rym_genres_print
        run_rym_genres_print(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RYM Genre — scrape one genre's chart
    if getattr(args, "rym_genre", None) and not getattr(args, "rym_genres_print", False):
        from tools.must_hear.rym_genres_scraper import run_rym_genre
        args.scrobbles_db = scrobbles_db_path
        if mh_conn:
            args._rym_chart_mh_conn = mh_conn
        run_rym_genre(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RYM Genre All — scrape all subgenres of a parent
    if getattr(args, "rym_genre_all", None):
        from tools.must_hear.rym_genres_scraper import run_rym_genre_all
        args.scrobbles_db = scrobbles_db_path
        if mh_conn:
            args._rym_chart_mh_conn = mh_conn
        run_rym_genre_all(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # RYM Genre Tree — full interactive mermaid page
    if getattr(args, "rym_genre_mermaid", False):
        import html_rym_genre_mermaid
        import types
        sub = types.SimpleNamespace(
            mh_db=str(mh_db_path),
            genres_json=getattr(args, "genres_json", ""),
            output=getattr(args, "output", ""),
        )
        html_rym_genre_mermaid.run(sub)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # Image OCR mode: --series points to an image file (jpg/png/etc.)
    _img_exts = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
    if any(args.series.lower().split("?")[0].endswith(ext) for ext in _img_exts):
        from tools.must_hear.fourchan import run_4chan
        args.scrobbles_db = scrobbles_db_path
        if mh_conn:
            args._4chan_mh_conn = mh_conn
        run_4chan(args, root_dir)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # ── Slug y directorio de salida ──────────────────────────────────────────
    if args.slug:
        slug = args.slug
    else:
        slug = re.sub(r"[^a-z0-9]+", "_", args.name.lower()).strip("_")
        slug = re.sub(r"_+", "_", slug)

    # --collection groups multiple series under a common subdirectory
    collection_name = getattr(args, "collection", None)
    if collection_name:
        collection_slug = re.sub(r"[^a-z0-9]+", "_", collection_name.lower()).strip("_")
        collection_slug = re.sub(r"_+", "_", collection_slug)
        out_dir = root_dir / collection_slug / slug
    else:
        collection_slug = None
        out_dir = root_dir / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    cache_path = Path(args.cache) if args.cache else out_dir / "series_cache.json"

    # ── 1. Lista de álbumes ──────────────────────────────────────────────────
    albums_from_db = False
    if mh_conn:
        # Modo must_hear.db: cargar directamente de la BD
        albums = mh_load_collection(mh_conn, slug)
        if albums and not args.force_scrape:
            albums_from_db = True
            print(f"\n📦 {len(albums)} álbumes desde must_hear.db (colección '{slug}')")
        else:
            if args.force_scrape:
                print(f"🔄 --force-scrape: re-scrapeando '{slug}' desde MusicBrainz...")
            else:
                print(f"ℹ  Colección '{slug}' no encontrada en must_hear.db, scrapeando desde MusicBrainz...")
            albums = fetch_series(args.series, cache_path, force=args.force_scrape)
            print(f"\n🎵 {len(albums)} álbumes en la serie")
    else:
        albums = fetch_series(args.series, cache_path, force=args.force_scrape)
        print(f"\n🎵 {len(albums)} álbumes en la serie")

    # ── 1b. Si tenemos must_hear.db pero la colección es nueva, persistirla ahora ─
    if mh_conn and not albums_from_db and albums:
        print(f"\n💾 Persistiendo colección '{slug}' en must_hear.db...")
        albums = mh_sync_mb_collection(
            mh_conn, slug, args.name, args.series, albums
        )
        albums_from_db = True

    # ── 1c. Descripciones e info enriquecida (solo si NO usamos must_hear.db) ─
    # Con must_hear.db ya vienen incluidas en mh_load_collection()
    if not albums_from_db:
        if args.index_only:
            desc_db = {}
            for fname in ("descriptions_lastfm_cache.json", "descriptions_1001_cache.json"):
                p = cache_path.parent / fname
                if p.exists():
                    data = json.loads(p.read_text())
                    for k, v in data.items():
                        v = _migrate_desc_entry(v)
                        if k not in desc_db:
                            desc_db[k] = v
                        else:
                            for field in ("desc_lfm_album","desc_lfm_artist","desc_mb_album","desc_mb_artist","spotify_id"):
                                if v.get(field) and not desc_db[k].get(field):
                                    desc_db[k][field] = v[field]
                    print(f"  📦 Desc cargado desde {fname}: {len(data)} entradas")
        else:
            desc_db = fetch_album_info(albums, cache_path, args)

        yt_cache_path = cache_path.parent / "youtube_cache.json"
        yt_cache = json.loads(yt_cache_path.read_text()) if yt_cache_path.exists() else {}
        if yt_cache:
            print(f"  📦 YouTube caché: {sum(1 for v in yt_cache.values() if v)}/{len(yt_cache)} con vídeo")
        if args.youtube and not args.index_only:
            print("\n🎬 YouTube pre-fetch")
            yt_cache = fetch_youtube_ids(albums, cache_path)

        genre_cache_path = cache_path.parent / "genres_mb_cache.json"
        genre_cache = json.loads(genre_cache_path.read_text()) if genre_cache_path.exists() else {}
        if genre_cache:
            print(f"  📦 Géneros: {sum(1 for v in genre_cache.values() if v)}/{len(genre_cache)} con géneros")
        if args.genres and not args.index_only:
            print("\n🎸 MusicBrainz géneros pre-fetch")
            genre_cache = fetch_genres_musicbrainz(albums, cache_path)

        rym_cache_path = cache_path.parent / "rym_cache.json"
        rym_cache = json.loads(rym_cache_path.read_text()) if rym_cache_path.exists() else {}
        if rym_cache:
            print(f"  📦 RYM: {sum(1 for v in rym_cache.values() if v)}/{len(rym_cache)} con URL")
        if args.rateyourmusic and not args.index_only:
            print("\n🎵 RateYourMusic pre-fetch")
            rym_cache = fetch_rym_urls(albums, cache_path, searxng=args.searxng, key_field="mbid")
    else:
        # Con must_hear.db: si se pasan flags de fetch, enriquecer y persistir
        if args.youtube and not args.index_only:
            print("\n🎬 YouTube pre-fetch")
            # Construir lista compatible con fetch_youtube_ids (incluir yt_id para que se salte los que ya tienen)
            yt_input = [{"artist": a["artist"], "title": a["title"],
                         "mbid": a["mbid"], "yt_id": a.get("yt_id", "")} for a in albums]
            yt_result = fetch_youtube_ids(yt_input, cache_path)
            for album in albums:
                yt_id = yt_result.get(album["mbid"], "")
                if yt_id:
                    album["yt_id"] = yt_id
                    mh_save_fetched_data(mh_conn, album["id"], {"yt_id": yt_id})
            mh_conn.commit()

        if args.genres and not args.index_only:
            print("\n🎸 MusicBrainz géneros pre-fetch")
            genre_input = [{"artist": a["artist"], "title": a["title"],
                            "mbid": a["mbid"]} for a in albums]
            genre_result = fetch_genres_musicbrainz(genre_input, cache_path)
            for album in albums:
                genres = genre_result.get(album["mbid"], [])
                if genres:
                    album["genres"] = genres
                    mh_save_genres(mh_conn, album["id"], genres, "musicbrainz")
            mh_conn.commit()

        if args.rateyourmusic and not args.index_only:
            print("\n🎵 RateYourMusic pre-fetch")
            rym_input = [{"artist": a["artist"], "title": a["title"],
                          "mbid": a["mbid"]} for a in albums]
            rym_result = fetch_rym_urls(rym_input, cache_path,
                                        searxng=args.searxng, key_field="mbid")
            for album in albums:
                rym_url = rym_result.get(album["mbid"], "")
                if rym_url:
                    album["rym"] = rym_url
                    mh_save_fetched_data(mh_conn, album["id"],
                                         {"rateyourmusic_url": rym_url})
            mh_conn.commit()

        if getattr(args, "caratulas", False) and not args.index_only:
            print("\n🖼  Portadas HD (CAA → Last.fm → Discogs)")
            mh_fetch_covers(
                mh_conn, albums,
                lfm_key=getattr(args, "lastfm_api_key", "") or "",
                discogs_token=getattr(args, "discogs_token", "") or "",
            )

        if args.lastfm_api_key and not args.index_only:
            print("\n📖 Last.fm / MusicBrainz descripciones pre-fetch")
            desc_input = [{"artist": a["artist"], "title": a["title"],
                           "mbid": a["mbid"]} for a in albums]
            fresh = fetch_album_info_lastfm(desc_input, cache_path,
                                             args.lastfm_api_key,
                                             args.lastfm_api_secret or "",
                                             fetch_mb=True)
            for album in albums:
                nk = _norm(album["artist"]) + "|||" + _norm(album["title"])
                v  = fresh.get(nk, {})
                for field in ("desc_lfm_album","desc_lfm_artist",
                              "desc_mb_album","desc_mb_artist"):
                    if v.get(field) and not album.get(field):
                        album[field] = v[field]
                        mh_save_fetched_data(mh_conn, album["id"],
                                             {field: v[field]})
            mh_conn.commit()

    # ── Audit mode ───────────────────────────────────────────────────────────
    if args.audit:
        print("\n🔍 AUDIT — álbumes con datos incompletos:")
        no_desc = [a for a in albums if not a.get("desc_lfm_album")]
        no_yt   = [a for a in albums if not a.get("yt_id")]
        for section, items in [
            (f"Sin descripción ({len(no_desc)})", no_desc),
            (f"Sin YouTube ({len(no_yt)})", no_yt),
        ]:
            print(f"\n{'─'*50}\n{section}:")
            for a in items[:20]:
                print(f"  #{a.get('number',0):4d}  {a['artist']} — {a['title']}")
            if len(items) > 20:
                print(f"  ... y {len(items)-20} más")
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return

    # ── 2. Usuarios ───────────────────────────────────────────────────────────
    if mh_conn:
        users = args.users or mh_get_users(mh_conn)
    elif scrobbles_conn:
        users = args.users or _scrobbles_get_users(scrobbles_conn)
    else:
        users = args.users or []
    print(f"👥 {len(users)} usuarios: {', '.join(users)}")
    if not users:
        # Sin usuarios se reescribiría la colección y el índice con todo a 0
        print("❌ 0 usuarios: revisa --must-hear-db / --db. No se escribe nada.",
              file=__import__("sys").stderr)
        if mh_conn: mh_conn.close()
        if scrobbles_conn: scrobbles_conn.close()
        return 1

    users_index = []
    heard_album_ids_by_user: dict[str, list] = {}  # para poblar user_heard
    users_albums: dict[str, list] = {}

    # ── 3. Por cada usuario ───────────────────────────────────────────────────
    for user in users:
        print(f"\n── {user} ──")

        # Obtener scrobbles del usuario
        if scrobbles_conn:
            user_scrobbles = mh_get_user_albums(scrobbles_conn, user)
        else:
            user_scrobbles = set()
        print(f"   {len(user_scrobbles)} scrobbles únicos")

        albums_data = []
        heard_ids   = []

        for album in albums:
            if albums_from_db:
                heard = check_heard(user_scrobbles, album)
                jdata = mh_album_to_json(album, heard)
                if heard:
                    heard_ids.append((album["id"], 0))
            else:
                heard = check_heard(user_scrobbles, album)
                jdata = album_to_json(album, heard, desc_db, yt_cache,
                                      genre_cache, rym_cache)
            albums_data.append(jdata)

        heard_count = sum(1 for a in albums_data if a["heard"])
        pct = round(heard_count / len(albums_data) * 100, 1) if albums_data else 0
        print(f"   ✅ {heard_count}/{len(albums_data)} escuchados ({pct}%)")

        # Poblar user_heard en must_hear.db
        if mh_conn and heard_ids and not args.index_only:
            mh_populate_user_heard(mh_conn, scrobbles_conn, user, heard_ids)

        users_albums[user] = albums_data

        users_index.append({
            "user":      user,
            "heard":     heard_count,
            "total":     len(albums_data),
            "pct":       pct,
        })

    mh_write_collection_data(out_dir / "data", users_albums)
    print(f"   💾 {out_dir / 'data'}/albums.json + heard.json")

    # ── 4. Collection index ───────────────────────────────────────────────────
    users_index.sort(key=lambda u: u["pct"], reverse=True)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    index_html = render_collection_html_v2(users_index, args.name, generated,
                                           source_url=getattr(args, "series", ""))
    (out_dir / "index.html").write_text(index_html, encoding="utf-8")
    print(f"\n📋 collection index → {out_dir / 'index.html'}")

    # ── 5. Root index ─────────────────────────────────────────────────────────
    if collection_slug:
        update_collection_group_index(
            root_dir, collection_name, collection_slug,
            args.name, slug, users_index, generated,
        )
        print(f"\n🎉 Listo! Abre: {root_dir / collection_slug / 'index.html'}")
    else:
        update_root_index(root_dir, args.name, slug, users_index, generated)
        print(f"\n🎉 Listo! Abre: {root_dir / 'index.html'}")

    if mh_conn: mh_conn.close()
    if scrobbles_conn: scrobbles_conn.close()

if __name__ == "__main__":
    raise SystemExit(main())
