"""Synchronisation des albums partagés iCloud (option « Site web public » activée).

Utilise l'interface du site public des albums partagés d'Apple. Elle n'est pas
officielle : si Apple la modifie, la synchronisation s'arrête (les photos déjà
téléchargées restent) jusqu'à une mise à jour de ce fichier.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
USER_AGENT = "Mozilla/5.0 (CadrePhotoLocal)"
SYNC_EVERY = 15 * 60  # secondes entre deux vérifications automatiques
TEST_BASE = os.environ.get("CADRE_ICLOUD_BASE")  # pour les tests (faux serveur iCloud)

EXT_BY_TYPE = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-m4v": ".m4v",
}


class ICloudError(Exception):
    pass


def parse_token(url):
    """Extrait l'identifiant d'un lien https://www.icloud.com/sharedalbum/#B0aXXXX"""
    url = (url or "").strip()
    m = re.search(r"#([A-Za-z0-9]{10,})", url) or re.fullmatch(r"([A-Za-z0-9]{10,})", url)
    return m.group(1) if m else None


def _host_for(token):
    try:
        if token[0] == "A":
            p = BASE62.index(token[1])
        else:
            p = BASE62.index(token[1]) * 62 + BASE62.index(token[2])
    except (ValueError, IndexError):
        p = 23
    return "p%02d-sharedstreams.icloud.com" % p


def _post(host, token, endpoint, body):
    """POST vers l'API des albums partagés ; suit la redirection « 330 » d'Apple."""
    for _ in range(4):
        base = TEST_BASE or ("https://" + host)
        req = urllib.request.Request(
            "%s/%s/sharedstreams/%s" % (base, token, endpoint),
            data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Origin": "https://www.icloud.com",
                     "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return host, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 330:  # l'album est hébergé sur un autre serveur Apple
                new = e.headers.get("X-Apple-MMe-Host")
                try:
                    new = json.loads(e.read().decode("utf-8")).get("X-Apple-MMe-Host") or new
                except ValueError:
                    pass
                if not new or new == host:
                    break
                host = new
                continue
            if e.code in (403, 404):
                raise ICloudError("Album introuvable : vérifiez que « Site web public » est activé")
            raise ICloudError("iCloud a répondu avec l'erreur %d" % e.code)
        except (urllib.error.URLError, OSError) as e:
            raise ICloudError("iCloud injoignable (%s)" % getattr(e, "reason", e))
        except ValueError:
            raise ICloudError("Réponse iCloud illisible")
    raise ICloudError("Redirection iCloud impossible")


def fetch_stream(token, host=None):
    host, data = _post(host or _host_for(token), token, "webstream", {"streamCtag": None})
    return host, data


def best_derivative(photo):
    """Version la plus grande disponible (hors image d'aperçu des vidéos)."""
    cands = [(k, d) for k, d in (photo.get("derivatives") or {}).items()
             if k != "PosterFrame" and isinstance(d, dict) and d.get("checksum")]
    if not cands:
        return None

    def area(kd):
        k, d = kd
        try:
            a = int(d.get("width") or 0) * int(d.get("height") or 0)
        except (TypeError, ValueError):
            a = 0
        return a or int(re.sub(r"\D", "", k) or 0)
    return max(cands, key=area)[1]


def _base_name(photo):
    guid = re.sub(r"[^A-Za-z0-9]", "", photo.get("photoGuid", ""))[:8] or "photo"
    stamp = ""
    raw = photo.get("dateCreated") or photo.get("batchDateCreated") or ""
    try:
        dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).astimezone()
        stamp = dt.strftime("%Y%m%d_%H%M%S_")
    except ValueError:
        pass
    return "icloud_" + stamp + guid


def _download(url, folder, base, is_video):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = EXT_BY_TYPE.get(ctype)
        if not ext:
            m = re.search(r"\.(jpe?g|png|heic|gif|webp|mp4|mov|m4v)(?:\?|$)", url, re.I)
            ext = "." + m.group(1).lower().replace("jpeg", "jpg") if m else (".mp4" if is_video else ".jpg")
        final = os.path.join(folder, base + ext)
        tmp = final + ".part"
        with open(tmp, "wb") as f:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
    os.replace(tmp, final)
    return os.path.basename(final)


class ICloudSync:
    """État dans icloud.json : {"albums": {nom_album: {token, host, title, files: {guid: {...}}, ignored: [...]}}}"""

    def __init__(self, state_file, album_dir):
        self.state_file = state_file
        self.album_dir = album_dir  # nom d'album -> chemin du dossier (ou None)
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.running, self.force = set(), set()
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("albums", {})

    # -- état
    def _save(self):
        with self.lock:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_file)

    def album_for_token(self, token):
        with self.lock:
            for name, a in self.state["albums"].items():
                if a["token"] == token:
                    return name
        return None

    def add(self, name, token, host, title):
        with self.lock:
            self.state["albums"][name] = {"token": token, "host": host, "title": title, "files": {},
                                          "ignored": [], "lastSync": 0, "lastTry": 0, "lastError": None}
            self._save()
        self.request(name)

    def unlink(self, name):
        with self.lock:
            if self.state["albums"].pop(name, None) is not None:
                self._save()

    def rename(self, old, new):
        with self.lock:
            if old in self.state["albums"]:
                self.state["albums"][new] = self.state["albums"].pop(old)
                self._save()

    def forget_file(self, name, fname):
        """Fichier supprimé dans l'admin : ne pas le retélécharger."""
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return
            for guid, info in list(a["files"].items()):
                if info.get("file") == fname:
                    del a["files"][guid]
                    a["ignored"].append(guid)
                    self._save()
                    return

    def status(self, name):
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return None
            return {"title": a.get("title"), "count": len(a["files"]), "lastSync": a.get("lastSync"),
                    "lastError": a.get("lastError"), "syncing": name in self.running or name in self.force,
                    "url": "https://www.icloud.com/sharedalbum/#" + a["token"]}

    def extras(self, name):
        """{fichier: {"by": prénom, "caption": légende}} pour l'affichage."""
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return {}
            return {i["file"]: {"by": i.get("by"), "caption": i.get("caption")} for i in a["files"].values()}

    # -- synchronisation
    def request(self, name):
        with self.lock:
            self.force.add(name)
        self.wake.set()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        self.wake.set()

    def _loop(self):
        while True:
            self.wake.wait(60)
            self.wake.clear()
            now = time.time()
            with self.lock:
                names = [n for n, a in self.state["albums"].items()
                         if n in self.force or now - a.get("lastTry", 0) > SYNC_EVERY]
            for n in names:
                self._sync_safe(n)

    def _sync_safe(self, name):
        with self.lock:
            self.force.discard(name)
            a = self.state["albums"].get(name)
            if not a:
                return
            a["lastTry"] = time.time()
            self.running.add(name)
        try:
            self._sync(name)
            with self.lock:
                if name in self.state["albums"]:
                    self.state["albums"][name].update(lastSync=time.time(), lastError=None)
        except Exception as e:
            print("Synchro iCloud « %s » : %s" % (name, e))
            with self.lock:
                if name in self.state["albums"]:
                    self.state["albums"][name]["lastError"] = str(e)
        finally:
            with self.lock:
                self.running.discard(name)
                self._save()

    def _sync(self, name):
        with self.lock:
            a = self.state["albums"][name]
            token, host, ignored = a["token"], a["host"], set(a["ignored"])
        folder = self.album_dir(name)
        if not folder or not os.path.isdir(folder):
            raise ICloudError("Dossier de l'album introuvable")
        host, data = fetch_stream(token, host)
        photos = {p["photoGuid"]: p for p in data.get("photos") or [] if p.get("photoGuid")}
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return
            a["host"] = host
            if data.get("streamName"):
                a["title"] = data["streamName"]
            # photos retirées de l'album iCloud -> supprimées ici aussi
            for guid in [g for g in a["files"] if g not in photos]:
                try:
                    os.remove(os.path.join(folder, a["files"][guid]["file"]))
                except OSError:
                    pass
                del a["files"][guid]
            a["ignored"] = [g for g in a["ignored"] if g in photos]
            todo = [g for g in photos if g not in ignored and
                    (g not in a["files"] or not os.path.exists(os.path.join(folder, a["files"][g]["file"])))]
            self._save()
        errors = 0
        for i in range(0, len(todo), 20):
            chunk = todo[i:i + 20]
            host, res = _post(host, token, "webasseturls", {"photoGuids": chunk})
            items = res.get("items") or {}
            for guid in chunk:
                p = photos[guid]
                der = best_derivative(p)
                it = items.get(der["checksum"]) if der else None
                if not it:
                    errors += 1
                    continue
                scheme = "http" if TEST_BASE else "https"
                url = "%s://%s%s" % (scheme, it["url_location"], it["url_path"])
                try:
                    fname = _download(url, folder, _base_name(p), p.get("mediaAssetType") == "video")
                except Exception as e:
                    print("Téléchargement iCloud impossible :", guid, e)
                    errors += 1
                    continue
                with self.lock:
                    a = self.state["albums"].get(name)
                    if not a:  # album délié pendant le téléchargement
                        return
                    a["files"][guid] = {"file": fname, "by": p.get("contributorFirstName") or p.get("contributorFullName"),
                                        "caption": (p.get("caption") or "").strip() or None}
            self._save()
        if errors:
            raise ICloudError("%d fichier(s) non téléchargé(s), nouvel essai à la prochaine synchro" % errors)
