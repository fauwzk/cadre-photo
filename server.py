#!/usr/bin/env python3
"""Cadre photo numérique local — serveur sans dépendances (Python 3.8+).

Lancement :   python server.py            (port 8080)
              python server.py --port 9000
Variables d'environnement optionnelles :
  CADRE_PORT=8080         port d'écoute
  CADRE_DATA_DIR=...      dossier des réglages (défaut : dossier du programme)
  CADRE_MEDIA_DIR=...     dossier des albums (défaut : CADRE_DATA_DIR/media)
  CADRE_PASSWORD=...      mot de passe de la page d'administration
  CADRE_NO_GEOCODE=1      ne pas envoyer les coordonnées GPS des photos à OpenStreetMap
                          (le nom des lieux ne sera alors pas affiché)
"""
import argparse
import base64
import hashlib
import http.cookies
import json
import mimetypes
import os
import queue
import random
import re
import shutil
import socket
import string
import struct
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import icloud

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(ROOT, "static")
# Dossiers de données (dans Docker : /data, à monter comme volume)
DATA_DIR = os.environ.get("CADRE_DATA_DIR") or ROOT
MEDIA_DIR = os.environ.get("CADRE_MEDIA_DIR") or os.path.join(DATA_DIR, "media")
DATA_FILE = os.path.join(DATA_DIR, "data.json")
META_FILE = os.path.join(DATA_DIR, "meta.json")
ICLOUD_FILE = os.path.join(DATA_DIR, "icloud.json")
PASSWORD = os.environ.get("CADRE_PASSWORD", "")
GEOCODE = not os.environ.get("CADRE_NO_GEOCODE")
USER_AGENT = "CadrePhotoLocal/1.1 (self-hosted digital photo frame)"
COOKIE = "cadre_id"

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif"}
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".webm"}
mimetypes.add_type("video/mp4", ".m4v")
mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/avif", ".avif")

DEFAULT_DEVICE = {
    "name": "Nouvel appareil",
    "albums": [],
    "interval": 10,        # secondes par photo
    "order": "random",     # ordre des photos : random, oldest, newest
    "byAlbum": False,      # album par album (albums tirés au hasard) — si plusieurs albums
    "showAlbumName": True, # nom de l'album affiché — si plusieurs albums
    "font": "system",      # system, serif, rounded, mono, condensed, script
    "textSize": "m",       # s, m, l, xl
    "layout": "classic",   # classic, mirror, top, center, minimal, custom
    "layoutCustom": None,  # disposition personnalisée : {"clock"|"caption"|"album": {"x": %, "y": %, "s": taille}}
    "orientation": "auto", # auto = suit l'appareil ; portrait, portrait2, landscape, landscape2 = forcé (2 = sens inverse)
    "showVideos": True,    # afficher les vidéos des albums choisis
    "fit": "contain",      # contain = photo entière, cover = remplit l'écran, auto = recadre si peu de perte
    "cropMax": 25,         # mode auto : part maximale de la photo coupée (%)
    "fill": "black",       # bandes autour d'une photo entière : black, blur (photo floutée)
    "showClock": False,    # heure + date de l'appareil
    "showCaption": True,   # date et lieu de chaque photo
    "weatherPlace": "",    # ville pour la météo (vide = pas de météo)
    "videoSound": "tap",   # muted = jamais de son, tap = son en touchant l'écran, on = son dès le début
    "notifyNew": True,     # pop-up quand des photos arrivent
    "notifySound": True,   # petit son avec le pop-up
    "notifyTone": "chime", # chime, bell, pop, soft, triple
    "notifySettings": True, # pop-up « Réglages mis à jour » après chaque enregistrement
    "notifyVolume": 60,    # volume du son (%)
    "notifyDuration": 8,   # durée d'affichage du pop-up (s)
    "nightEnabled": True,  # mode nuit actif (avec les heures ci-dessous)
    "sleepStart": "",      # début du mode nuit, ex. "22:00"
    "sleepEnd": "",        # fin du mode nuit, ex. "07:00"
    "nightMode": "black",  # black = écran noir, clock = horloge seule, dim = photos assombries
    "nightDim": 30,        # luminosité des photos en mode « dim » (%)
    "nightClockLevel": 55, # luminosité de l'horloge en mode « clock » (%)
}

lock = threading.Lock()
last_seen = {}  # id -> timestamp (en mémoire)
reload_at = {}  # id -> horodatage de la dernière demande « Relancer » depuis l'admin
test_at = {}    # id -> horodatage de la dernière demande « Tester la notification »
status = {}     # id -> état envoyé par l'appareil (batterie, réseau, photo en cours…), en mémoire


# ---------------------------------------------------------------- données
def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"devices": {}}


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def save_data(data):
    save_json(DATA_FILE, data)


def safe_name(name):
    """Nom de fichier/album sans séparateurs ni '..'."""
    name = (name or "").strip().replace("/", "-").replace("\\", "-")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "", name)
    name = name.strip(". ")
    return name[:120]


def album_path(album):
    album = safe_name(album)
    if not album:
        return None
    p = os.path.realpath(os.path.join(MEDIA_DIR, album))
    if os.path.dirname(p) != os.path.realpath(MEDIA_DIR):
        return None
    return p


def media_kind(fname):
    ext = os.path.splitext(fname)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


def media_url(album, fname):
    return "/media/" + urllib.parse.quote(album) + "/" + urllib.parse.quote(fname)


def http_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- métadonnées (date, GPS)
def parse_tiff(t):
    """Lit date de prise de vue et GPS dans un bloc EXIF (format TIFF)."""
    if len(t) < 8:
        return {}
    e = "<" if t[:2] == b"II" else ">" if t[:2] == b"MM" else None
    if not e:
        return {}

    def u16(o):
        return struct.unpack_from(e + "H", t, o)[0]

    def u32(o):
        return struct.unpack_from(e + "I", t, o)[0]

    sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8, 13: 4}

    def ifd(off):
        out = {}
        if off <= 0 or off + 2 > len(t):
            return out
        for i in range(min(u16(off), 400)):
            p = off + 2 + i * 12
            if p + 12 > len(t):
                break
            tag, typ, cnt = u16(p), u16(p + 2), u32(p + 4)
            size = sizes.get(typ)
            if not size or cnt > 10000:
                continue
            ln = size * cnt
            vo = p + 8 if ln <= 4 else u32(p + 8)
            if vo + ln > len(t):
                continue
            if typ == 2:
                out[tag] = t[vo:vo + ln].split(b"\0")[0].decode("ascii", "ignore")
            elif typ == 3:
                out[tag] = [u16(vo + 2 * k) for k in range(cnt)]
            elif typ in (4, 13):
                out[tag] = [u32(vo + 4 * k) for k in range(cnt)]
            elif typ == 5:
                out[tag] = [(u32(vo + 8 * k), u32(vo + 8 * k + 4)) for k in range(min(cnt, 10))]
        return out

    res = {}
    i0 = ifd(u32(4))
    ex = ifd(i0[0x8769][0]) if i0.get(0x8769) else {}
    dt = ex.get(0x9003) or ex.get(0x9004) or i0.get(0x0132)
    if dt:
        m = re.match(r"(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", dt)
        if m and m.group(1) not in ("0000", "1970"):
            res["date"] = "%s-%s-%sT%s:%s:%s" % m.groups()
    if i0.get(0x8825):
        g = ifd(i0[0x8825][0])

        def deg(v):
            return sum((a / b if b else 0) / (60 ** k) for k, (a, b) in enumerate(v[:3]))

        if g.get(2) and g.get(4):
            lat, lon = deg(g[2]), deg(g[4])
            if str(g.get(1, "N")).upper().startswith("S"):
                lat = -lat
            if str(g.get(3, "E")).upper().startswith("W"):
                lon = -lon
            if (abs(lat) > 1e-4 or abs(lon) > 1e-4) and abs(lat) <= 90 and abs(lon) <= 180:
                res["lat"], res["lon"] = round(lat, 5), round(lon, 5)
    return res


def read_image_meta(path):
    heif = path.lower().endswith((".heic", ".heif", ".avif"))
    with open(path, "rb") as f:
        head = f.read((6 if heif else 1) * 1024 * 1024)
    i = head.find(b"Exif\x00\x00")
    if i >= 0:
        return parse_tiff(head[i + 6:])
    i = head.find(b"eXIf")  # PNG
    if i >= 0:
        return parse_tiff(head[i + 4:])
    return {}


def read_video_meta(path):
    """MP4/MOV : date (Apple creationdate ou mvhd) et position GPS (ISO 6709)."""
    res, moov = {}, None
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            h = f.read(16)
            if len(h) < 8:
                break
            ln, typ = struct.unpack(">I4s", h[:8])
            hl = 8
            if ln == 1 and len(h) >= 16:
                ln, hl = struct.unpack(">Q", h[8:16])[0], 16
            elif ln == 0:
                ln = size - pos
            if ln < hl:
                break
            if typ == b"moov":
                if ln <= 64 * 1024 * 1024:
                    f.seek(pos + hl)
                    moov = f.read(ln - hl)
                break
            pos += ln
    if not moov:
        return res
    m = re.search(rb"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})[+-]\d{2}:?\d{2}", moov)
    if m:
        res["date"] = "%s-%s-%sT%s:%s:%s" % tuple(x.decode() for x in m.groups())
    else:
        i = moov.find(b"mvhd")
        if i >= 0 and i + 16 <= len(moov):
            ct = struct.unpack_from(">Q" if moov[i + 4] == 1 else ">I", moov, i + 8)[0]
            ts = ct - 2082844800  # époque 1904 -> 1970
            if 315532800 < ts < time.time() + 86400:  # après 1980 et pas dans le futur
                res["date"] = datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")
    m = re.search(rb"([+-]\d{1,2}\.\d{2,})([+-]\d{1,3}\.\d{2,})", moov)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if abs(lat) <= 90 and abs(lon) <= 180 and (abs(lat) > 1e-4 or abs(lon) > 1e-4):
            res["lat"], res["lon"] = round(lat, 5), round(lon, 5)
    return res


FILENAME_DATE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[ _T-]?(?:at )?([01]\d|2[0-3])[-_.:h]?([0-5]\d)[-_.:m]?([0-5]\d)?)?(?!\d)")


def date_from_filename(fname):
    m = FILENAME_DATE.search(fname)
    if not m:
        return None
    y, mo, d, h, mi, s = m.groups()
    if h is None:
        return "%s-%s-%s" % (y, mo, d)
    return "%s-%s-%sT%s:%s:%s" % (y, mo, d, h, mi, s or "00")


meta_lock = threading.Lock()
_meta = None
geo_queue = queue.Queue()
geo_pending = set()


def get_meta():
    global _meta
    if _meta is None:
        try:
            with open(META_FILE, "r", encoding="utf-8") as f:
                _meta = json.load(f)
        except (OSError, ValueError):
            _meta = {}
        _meta.setdefault("files", {})
        _meta.setdefault("places", {})
        _meta.setdefault("focus", {})  # "album/fichier" -> [x %, y %] : point à garder quand la photo est recadrée
    return _meta


def place_key(lat, lon):
    return "%.2f,%.2f" % (lat, lon)  # ~1 km : suffisant pour un nom de ville


def file_meta(album, fname, path):
    """Date / lieu d'un fichier, mis en cache tant que le fichier ne change pas."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    sig = "%d-%d" % (st.st_size, int(st.st_mtime))
    key = album + "/" + fname
    with meta_lock:
        meta = get_meta()
        info = meta["files"].get(key)
        if not info or info.get("sig") != sig:
            try:
                info = read_video_meta(path) if media_kind(fname) == "video" else read_image_meta(path)
            except Exception as ex:  # fichier abîmé : on ignore
                print("Métadonnées illisibles :", key, ex)
                info = {}
            if not info.get("date"):
                d = date_from_filename(fname)
                if d:
                    info["date"] = d
            info["sig"] = sig
            meta["files"][key] = info
            meta["_dirty"] = True
        out = {"date": info.get("date")}
        if key in meta["focus"]:
            out["focus"] = meta["focus"][key]
        if "lat" in info:
            pk = place_key(info["lat"], info["lon"])
            out["place"] = meta["places"].get(pk)
            if out["place"] is None and GEOCODE and pk not in geo_pending:
                geo_pending.add(pk)
                geo_queue.put(pk)
        return out


def flush_meta():
    with meta_lock:
        meta = get_meta()
        if meta.pop("_dirty", False):
            save_json(META_FILE, meta)


def geo_worker():
    """Convertit les coordonnées GPS en nom de lieu (OpenStreetMap, 1 requête/s max)."""
    while True:
        pk = geo_queue.get()
        lat, lon = pk.split(",")
        try:
            j = http_json("https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=10"
                          "&accept-language=fr&lat=%s&lon=%s" % (lat, lon))
            a = j.get("address", {})
            city = (a.get("city") or a.get("town") or a.get("village") or a.get("municipality")
                    or a.get("county") or a.get("state"))
            name = ", ".join(x for x in (city, a.get("country")) if x) or (j.get("display_name") or "")[:60]
            with meta_lock:
                meta = get_meta()
                meta["places"][pk] = name or ""
                meta["_dirty"] = True
            flush_meta()
        except Exception as ex:
            print("Nom de lieu indisponible pour", pk, ":", ex)
            time.sleep(30)
        finally:
            with meta_lock:
                geo_pending.discard(pk)
        time.sleep(1.2)


def list_albums():
    os.makedirs(MEDIA_DIR, exist_ok=True)
    out = []
    for album in sorted(os.listdir(MEDIA_DIR), key=str.lower):
        p = os.path.join(MEDIA_DIR, album)
        if not os.path.isdir(p) or album.startswith("."):
            continue
        items = []
        extras = SYNC.extras(album)  # prénom de la personne et légende (albums iCloud)
        for fname in sorted(os.listdir(p), key=str.lower):
            kind = media_kind(fname)
            if kind:
                it = {"name": fname, "type": kind, "url": media_url(album, fname)}
                it.update(file_meta(album, fname, os.path.join(p, fname)))
                it.update(extras.get(fname, {}))
                items.append(it)
        out.append({"name": album, "count": len(items), "items": items, "icloud": SYNC.status(album)})
    flush_meta()
    return out


# Albums partagés iCloud synchronisés automatiquement (un album du cadre par lien iCloud)
SYNC = icloud.ICloudSync(ICLOUD_FILE, album_path)


# ---------------------------------------------------------------- météo (Open-Meteo, sans clé)
weather_cache = {}  # "lat,lon" -> {"ts": ..., "data": ...}


def geocode_city(name):
    j = http_json("https://geocoding-api.open-meteo.com/v1/search?count=1&language=fr&format=json&name="
                  + urllib.parse.quote(name))
    r = (j.get("results") or [None])[0]
    if not r:
        return None
    label = r["name"] + (", " + r["country"] if r.get("country") else "")
    return {"name": r["name"], "label": label, "lat": r["latitude"], "lon": r["longitude"]}


def get_weather(w):
    key = "%.3f,%.3f" % (w["lat"], w["lon"])
    c = weather_cache.get(key)
    if c and time.time() - c["ts"] < 900:
        return c["data"]
    try:
        j = http_json("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
                      "&current=temperature_2m,weather_code,is_day"
                      "&daily=temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=1"
                      % (w["lat"], w["lon"]), timeout=6)
        cur, d = j["current"], j["daily"]
        data = {"place": w["name"], "temp": cur["temperature_2m"], "code": cur["weather_code"],
                "isDay": cur.get("is_day", 1), "max": d["temperature_2m_max"][0],
                "min": d["temperature_2m_min"][0], "utcOffset": j.get("utc_offset_seconds", 0)}
        weather_cache[key] = {"ts": time.time(), "data": data}
        return data
    except Exception as ex:
        print("Météo indisponible :", ex)
        old = c["data"] if c else None
        weather_cache[key] = {"ts": time.time() - 600, "data": old}  # nouvel essai dans 5 min
        return old


def lan_ips():
    primary, ips = None, set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # aucun paquet envoyé : sert à trouver l'interface principale
        primary = s.getsockname()[0]
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass
    ips.discard(primary)
    return ([primary] if primary else []) + sorted(ips)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "CadrePhoto/1.1"

    def log_message(self, fmt, *args):
        if "/api/playlist" in self.path:  # trop bavard
            return
        super().log_message(fmt, *args)

    # -- utilitaires
    def send_json(self, obj, status=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def error(self, status, msg):
        self.send_json({"error": msg}, status)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", errors="replace"))
        except ValueError:
            return {}

    def cookie(self, name):
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        return c[name].value if name in c else None

    def is_admin(self):
        if not PASSWORD:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                user_pass = base64.b64decode(auth[6:]).decode("utf-8")
                return user_pass.split(":", 1)[1] == PASSWORD
            except Exception:
                return False
        return False

    def require_admin(self):
        if self.is_admin():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Cadre photo"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def parts(self):
        u = urllib.parse.urlparse(self.path)
        segs = [urllib.parse.unquote(s) for s in u.path.split("/") if s]
        return segs, urllib.parse.parse_qs(u.query)

    # -- routes
    def do_GET(self):
        segs, q = self.parts()
        try:
            if not segs:  # adresse IP seule : page d'accueil avec le bouton « Lancer »
                return self.send_static("index.html")
            if segs == ["api", "whoami"]:
                return self.api_whoami(q.get("id", [""])[0])
            if segs == ["admin"]:
                if not self.require_admin():
                    return
                return self.send_static("admin.html")
            if segs == ["frame"]:
                return self.send_static("frame.html")
            if segs[0] == "static" and len(segs) == 2:
                return self.send_static(segs[1])
            if segs[0] == "media" and len(segs) == 3:
                return self.send_media(segs[1], segs[2])
            if segs == ["api", "playlist"]:
                return self.api_playlist(q.get("device", [""])[0], q)
            if segs[0] == "api":
                if not self.require_admin():
                    return
                if segs == ["api", "albums"]:
                    return self.send_json(list_albums())
                if len(segs) == 4 and segs[:2] == ["api", "icloud"] and segs[3] == "catalog":
                    try:
                        cat = SYNC.catalog(safe_name(segs[2]))
                    except icloud.ICloudError as e:
                        return self.error(502, str(e))
                    return self.send_json(cat) if cat else self.error(404, "Album iCloud inconnu")
                if segs == ["api", "devices"]:
                    with lock:
                        data = load_data()
                    now = time.time()
                    devs = []
                    for did, d in data["devices"].items():
                        ls = last_seen.get(did, d.get("lastSeen", 0))
                        dev = dict(DEFAULT_DEVICE)
                        dev.update(d)
                        if "order" not in d and "shuffle" in d:  # anciens réglages
                            dev["order"] = "random" if d["shuffle"] else "oldest"
                        if isinstance(dev["videoSound"], bool):
                            dev["videoSound"] = "on" if dev["videoSound"] else "tap"
                        if dev["order"] == "albums":
                            dev.update(order="oldest", byAlbum=True)
                        dev.update(id=did, lastSeen=ls, online=(now - ls) < 150, status=status.get(did))
                        devs.append(dev)
                    devs.sort(key=lambda d: d.get("created", 0))
                    return self.send_json(devs)
                if segs == ["api", "info"]:
                    return self.send_json({"ips": lan_ips(), "port": self.server.server_address[1]})
            self.error(404, "Introuvable")
        except ConnectionError:  # client parti (vidéo interrompue…)
            pass

    def do_POST(self):
        segs, q = self.parts()
        if segs == ["api", "register"]:
            return self.api_register()
        if len(segs) == 4 and segs[:2] == ["api", "devices"] and segs[3] == "night":
            # bouton 🌙 du cadre : l'appareil active ou désactive son propre mode nuit
            with lock:
                data = load_data()
                dev = data["devices"].get(segs[2])
                if not dev:
                    return self.error(404, "Appareil inconnu")
                dev["nightEnabled"] = bool(self.read_json().get("enabled"))
                save_data(data)
            return self.send_json({"ok": True, "nightEnabled": dev["nightEnabled"]})
        if not self.require_admin():
            return
        if segs == ["api", "albums"]:
            name = safe_name(self.read_json().get("name"))
            p = album_path(name)
            if not p:
                return self.error(400, "Nom d'album invalide")
            os.makedirs(p, exist_ok=True)
            return self.send_json({"ok": True, "name": name})
        if segs == ["api", "upload"]:
            return self.api_upload(q)
        if len(segs) == 4 and segs[:2] == ["api", "devices"] and segs[3] == "reload":
            reload_at[segs[2]] = time.time()  # le cadre se relance à sa prochaine vérification (30 s max)
            return self.send_json({"ok": True})
        if len(segs) == 4 and segs[:2] == ["api", "devices"] and segs[3] == "test-notify":
            test_at[segs[2]] = time.time()
            return self.send_json({"ok": True})
        if segs == ["api", "icloud"]:
            return self.api_icloud_link(self.read_json())
        if len(segs) == 4 and segs[:2] == ["api", "icloud"] and segs[3] == "sync":
            SYNC.request(safe_name(segs[2]))
            return self.send_json({"ok": True})
        if len(segs) == 3 and segs[:2] == ["api", "albums"]:
            return self.api_rename_album(segs[2])
        self.error(404, "Introuvable")

    def do_PUT(self):
        segs, _ = self.parts()
        if not self.require_admin():
            return
        if len(segs) == 3 and segs[:2] == ["api", "devices"]:
            return self.api_update_device(segs[2], self.read_json())
        if len(segs) == 5 and segs[:2] == ["api", "media"] and segs[4] == "focus":
            b = self.read_json()
            key = safe_name(segs[2]) + "/" + safe_name(segs[3])
            with meta_lock:
                meta = get_meta()
                if b.get("x") is None:
                    meta["focus"].pop(key, None)
                else:
                    meta["focus"][key] = [max(0, min(100, round(float(b["x"]), 1))), max(0, min(100, round(float(b["y"]), 1)))]
                meta["_dirty"] = True
            flush_meta()
            return self.send_json({"ok": True})
        if len(segs) == 3 and segs[:2] == ["api", "icloud"]:
            b = self.read_json()
            ok = SYNC.configure(safe_name(segs[2]), b.get("mode"), b.get("videos", True) is not False,
                                [str(x) for x in b.get("checked") or []], [str(x) for x in b.get("seen") or []])
            return self.send_json({"ok": True}) if ok else self.error(404, "Album iCloud inconnu")
        self.error(404, "Introuvable")

    def do_DELETE(self):
        segs, _ = self.parts()
        if not self.require_admin():
            return
        if len(segs) == 3 and segs[:2] == ["api", "devices"]:
            with lock:
                data = load_data()
                data["devices"].pop(segs[2], None)
                save_data(data)
            return self.send_json({"ok": True})
        if len(segs) == 3 and segs[:2] == ["api", "albums"]:
            p = album_path(segs[2])
            SYNC.unlink(safe_name(segs[2]))
            if p and os.path.isdir(p):
                shutil.rmtree(p)
            return self.send_json({"ok": True})
        if len(segs) == 3 and segs[:2] == ["api", "icloud"]:  # délier (les fichiers restent)
            SYNC.unlink(safe_name(segs[2]))
            return self.send_json({"ok": True})
        if len(segs) == 4 and segs[:2] == ["api", "media"]:
            p = album_path(segs[2])
            fname = safe_name(segs[3])
            if p and fname:
                fp = os.path.join(p, fname)
                if os.path.isfile(fp):
                    os.remove(fp)
                SYNC.forget_file(safe_name(segs[2]), fname)
            return self.send_json({"ok": True})
        self.error(404, "Introuvable")

    # -- implémentations
    def redirect(self, loc):
        self.send_response(302)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_static(self, name):
        name = safe_name(name)
        fp = os.path.join(STATIC_DIR, name)
        if not name or not os.path.isfile(fp):
            return self.error(404, "Introuvable")
        with open(fp, "rb") as f:
            body = f.read()
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def send_media(self, album, fname):
        p = album_path(album)
        fname = safe_name(fname)
        if not p or not fname or not media_kind(fname):
            return self.error(404, "Introuvable")
        fp = os.path.join(p, fname)
        if not os.path.isfile(fp):
            return self.error(404, "Introuvable")
        size = os.path.getsize(fp)
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        status = 200
        if rng:  # indispensable pour la lecture vidéo sur iPhone/iPad
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                s, e = m.groups()
                if s == "" and e:
                    start = max(0, size - int(e))
                else:
                    start = int(s or 0)
                    if e:
                        end = min(int(e), size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "public, max-age=86400")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(fp, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def api_upload(self, q):
        album = (q.get("album") or [""])[0]
        p = album_path(album)
        fname = safe_name((q.get("name") or [""])[0])
        if not p:
            return self.error(400, "Album invalide")
        if not fname or not media_kind(fname):
            return self.error(400, "Type de fichier non pris en charge")
        os.makedirs(p, exist_ok=True)
        base, ext = os.path.splitext(fname)
        dest = os.path.join(p, fname)
        i = 1
        while os.path.exists(dest):
            dest = os.path.join(p, "%s (%d)%s" % (base, i, ext))
            i += 1
        remaining = int(self.headers.get("Content-Length") or 0)
        tmp = dest + ".part"
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining > 0:
                raise IOError("envoi interrompu")
            os.replace(tmp, dest)
        except Exception as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            return self.error(500, str(e))
        self.send_json({"ok": True, "name": os.path.basename(dest)})

    def api_rename_album(self, old):
        new = safe_name(self.read_json().get("name"))
        po, pn = album_path(old), album_path(new)
        if not po or not pn or not os.path.isdir(po):
            return self.error(400, "Nom invalide")
        if os.path.exists(pn):
            return self.error(409, "Un album porte déjà ce nom")
        os.rename(po, pn)
        old_s = safe_name(old)
        SYNC.rename(old_s, new)
        with meta_lock:  # les points d'intérêt suivent l'album renommé
            meta = get_meta()
            for k in [k for k in meta["focus"] if k.startswith(old_s + "/")]:
                meta["focus"][new + k[len(old_s):]] = meta["focus"].pop(k)
            meta["_dirty"] = True
        flush_meta()
        with lock:
            data = load_data()
            for d in data["devices"].values():
                d["albums"] = [new if a == old_s else a for a in d.get("albums", [])]
            save_data(data)
        self.send_json({"ok": True, "name": new})

    def api_icloud_link(self, body):
        mode = "selected" if body.get("mode") == "selected" else "all"
        try:
            kind, token, host, title, count = icloud.open_link(body.get("url"))
        except icloud.ICloudError as e:
            return self.error(400, str(e))
        existing = SYNC.album_for_token(token)
        if existing:
            return self.error(409, "Cet album iCloud est déjà importé (« %s »)" % existing)
        base = safe_name(title) or "Album iCloud"
        name, i = base, 1
        while os.path.exists(album_path(name)):
            i += 1
            name = "%s (%d)" % (base, i)
        os.makedirs(album_path(name), exist_ok=True)
        SYNC.add(name, kind, token, host, title or name, mode, body.get("videos", True) is not False)
        self.send_json({"ok": True, "name": name, "photos": count})

    def api_update_device(self, did, body):
        # Lieu météo : on le cherche avant de toucher aux données (requête Internet)
        weather = Ellipsis
        if "weatherPlace" in body:
            wp = str(body.get("weatherPlace") or "").strip()[:80]
            with lock:
                cur = load_data()["devices"].get(did, {})
            if wp != cur.get("weatherPlace", "") or (wp and not cur.get("weather")):
                if not wp:
                    weather = None
                else:
                    try:
                        weather = geocode_city(wp)
                    except Exception:
                        return self.error(502, "Impossible de joindre le service météo (Internet ?)")
                    if not weather:
                        return self.error(400, "Lieu « %s » introuvable" % wp)
        with lock:
            data = load_data()
            dev = data["devices"].get(did)
            if not dev:
                return self.error(404, "Appareil inconnu")
            for k, default in DEFAULT_DEVICE.items():
                if k in body:
                    v = body[k]
                    if k == "interval":
                        v = max(3, min(86400, int(v or 10)))  # 3 s à 1 jour
                    elif k == "albums":
                        v = [safe_name(a) for a in v if safe_name(a)]
                    elif k == "videoSound":
                        v = v if v in ("muted", "tap", "on") else "tap"
                    elif k == "order":
                        v = v if v in ("random", "oldest", "newest") else "random"
                    elif k == "textSize":
                        v = v if v in ("s", "m", "l", "xl") else "m"
                    elif k == "layout":
                        v = v if v in ("classic", "mirror", "top", "center", "minimal", "custom") else "classic"
                    elif k == "layoutCustom":
                        v = clean_layout(v)
                    elif k == "font":
                        v = v if v in ("system", "serif", "rounded", "mono", "condensed", "script") else "system"
                    elif k == "orientation":
                        v = v if v in ("auto", "portrait", "portrait2", "landscape", "landscape2") else "auto"
                    elif k == "nightMode":
                        v = v if v in ("black", "clock", "dim") else "black"
                    elif isinstance(default, bool):
                        v = bool(v)
                    elif k == "notifyTone":
                        v = v if v in ("chime", "bell", "pop", "soft", "triple") else "chime"
                    elif k == "notifyVolume":
                        v = max(10, min(100, int(v or 60)))
                    elif k == "notifyDuration":
                        v = max(3, min(60, int(v or 8)))
                    elif k == "fit":
                        v = v if v in ("contain", "cover", "auto") else "contain"
                    elif k == "fill":
                        v = v if v in ("black", "blur") else "black"
                    elif k == "cropMax":
                        v = max(0, min(60, int(v if v is not None else 25)))
                    elif k == "nightClockLevel":
                        v = max(5, min(100, int(v or 55)))
                    elif isinstance(default, int):
                        v = max(5, min(90, int(v or 30)))
                    elif isinstance(default, str):
                        v = str(v).strip()[:80]
                    dev[k] = v
            if weather is not Ellipsis:
                dev["weather"] = weather
            save_data(data)
            w = dev.get("weather")
        self.send_json({"ok": True, "weatherLabel": w["label"] if w else ""})

    def api_register(self):
        """Un appareil garde toujours le même identifiant : lien (?id=), stockage local ou cookie."""
        body = self.read_json()
        clean = lambda s: re.sub(r"[^A-Za-z0-9_-]", "", str(s or ""))[:40]
        asked, from_cookie = clean(body.get("id")), clean(self.cookie(COOKIE))
        with lock:
            data = load_data()
            devs = data["devices"]
            if body.get("fromUrl") and asked:
                did = asked
            elif asked in devs:
                did = asked
            elif from_cookie in devs:
                did = from_cookie
            else:
                did = asked or from_cookie or "".join(
                    random.choice(string.ascii_lowercase + string.digits) for _ in range(10))
            dev = devs.get(did)
            if not dev:
                dev = dict(DEFAULT_DEVICE)
                dev["name"] = guess_name(body.get("ua", ""), len(devs) + 1)
                dev["created"] = time.time()
                devs[did] = dev
            dev["ua"] = str(body.get("ua", ""))[:300]
            dev["screen"] = str(body.get("screen", ""))[:30]
            vp = viewport(body.get("vw"), body.get("vh"))
            if vp:
                dev["viewport"] = vp
            r = ratio(body.get("dpr"))
            if r:
                dev["dpr"] = r
            dev["lastSeen"] = time.time()
            save_data(data)
        last_seen[did] = time.time()
        self.send_json({"id": did}, headers={
            "Set-Cookie": "%s=%s; Path=/; Max-Age=315360000; HttpOnly; SameSite=Lax" % (COOKIE, did)})

    def api_whoami(self, asked):
        """Page d'accueil : cet appareil est-il déjà connu ? (stockage local ou cookie)"""
        with lock:
            devs = load_data()["devices"]
        for did in (asked, self.cookie(COOKIE)):
            if did and did in devs:
                return self.send_json({"id": did, "name": devs[did].get("name")})
        self.send_json({})

    def api_playlist(self, did, q):
        with lock:
            data = load_data()
            dev = data["devices"].get(did)
            if not dev:
                return self.error(404, "Appareil inconnu")
            if not q.get("preview"):  # l'aperçu de l'admin ne compte pas comme une connexion
                last_seen[did] = time.time()
                try:
                    st = json.loads(q.get("st", ["{}"])[0])
                    if isinstance(st, dict):
                        status[did] = {k: st[k] for k in list(st)[:20] if isinstance(st[k], (str, int, float, bool, type(None)))
                                       and len(str(st[k])) < 200}
                        status[did]["at"] = time.time()
                except ValueError:
                    pass
                vp = viewport(q.get("vw", [0])[0], q.get("vh", [0])[0])
                r = ratio(q.get("dpr", [0])[0])
                if (vp and vp != dev.get("viewport")) or (r and r != dev.get("dpr")):
                    dev["viewport"] = vp or dev.get("viewport")  # taille d'affichage (change en pivotant)
                    dev["dpr"] = r or dev.get("dpr")              # pixels physiques par pixel CSS
                    save_data(data)
        cfg = dict(DEFAULT_DEVICE)
        cfg.update(dev)
        if "order" not in dev and "shuffle" in dev:  # anciens réglages
            cfg["order"] = "random" if dev["shuffle"] else "oldest"
        if cfg["order"] == "albums":  # ancien réglage
            cfg.update(order="oldest", byAlbum=True)
        if isinstance(cfg["videoSound"], bool):  # anciens réglages
            cfg["videoSound"] = "on" if cfg["videoSound"] else "tap"
        for k in ("ua", "screen", "viewport", "dpr", "lastSeen", "created", "shuffle"):
            cfg.pop(k, None)
        albums = {a["name"]: a for a in list_albums()}
        items = []
        for name in cfg["albums"]:
            if name in albums:
                for it in albums[name]["items"]:
                    if it["type"] == "video" and not cfg["showVideos"]:
                        continue
                    items.append({"url": it["url"], "type": it["type"], "album": name, "focus": it.get("focus"), "date": it.get("date"),
                                  "place": it.get("place"), "by": it.get("by"), "caption": it.get("caption")})
        if cfg["order"] in ("oldest", "newest"):  # par date de prise de vue (sans date : à la fin)
            dated = sorted((i for i in items if i["date"]), key=lambda i: i["date"], reverse=cfg["order"] == "newest")
            items = dated + [i for i in items if not i["date"]]
        # plusieurs albums réellement présents ? (sinon « album par album » et le nom n'ont pas de sens)
        cfg["multiAlbum"] = len({i["album"] for i in items}) > 1
        payload = {"config": cfg, "items": items}
        payload["version"] = hashlib.md5(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        payload["weather"] = get_weather(cfg["weather"]) if cfg.get("weather") else None
        payload["reload"] = reload_at.get(did, 0)
        payload["test"] = test_at.get(did, 0)
        self.send_json(payload)


def clean_layout(v):
    """Disposition personnalisée : position (en % de l'écran) et taille de chaque bloc."""
    if not isinstance(v, dict):
        return None
    out = {}
    for name in ("clock", "caption", "album"):
        b = v.get(name)
        if isinstance(b, dict):
            try:
                out[name] = {"x": max(0.0, min(100.0, round(float(b.get("x", 50)), 1))),
                             "y": max(0.0, min(100.0, round(float(b.get("y", 50)), 1))),
                             "s": max(0.5, min(2.5, round(float(b.get("s", 1)), 2)))}
            except (TypeError, ValueError):
                pass
    return out or None


def viewport(w, h):
    try:
        w, h = int(float(w)), int(float(h))
    except (TypeError, ValueError):
        return None
    return "%dx%d" % (w, h) if 100 <= w <= 10000 and 100 <= h <= 10000 else None


def ratio(v):
    try:
        v = round(float(v), 2)
    except (TypeError, ValueError):
        return None
    return v if 0.5 <= v <= 5 else None


def guess_name(ua, n):
    ua = ua or ""
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua or ("Macintosh" in ua and "Mobile" in ua):
        return "iPad"
    if "Android" in ua:
        return "Tablette Android" if "Mobile" not in ua else "Téléphone Android"
    return "Appareil %d" % n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("CADRE_PORT") or 8080))
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    if GEOCODE:
        threading.Thread(target=geo_worker, daemon=True).start()
    SYNC.start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print("Cadre photo démarré (données : %s, albums : %s)." % (DATA_DIR, MEDIA_DIR))
    if os.path.exists("/.dockerenv"):
        print("  Dans Docker : utilisez l'adresse IP du NAS, ex. http://IP-DU-NAS:%d/admin" % args.port)
    for ip in lan_ips() or ["localhost"]:
        print("  Admin : http://%s:%d/admin" % (ip, args.port))
        print("  Cadre : http://%s:%d/frame" % (ip, args.port))
    if PASSWORD:
        print("  (admin protégé par mot de passe)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
