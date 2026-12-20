"""Synchronisation des albums partagés iCloud à partir de leur lien public.

Deux formats de lien sont pris en charge :
  - nouveau : https://photos.icloud.com/shared/album/085FPKN_xB8K…   (CloudKit, photos originales)
  - ancien  : https://www.icloud.com/sharedalbum/#B0aXXXX…           (« Site web public », ~2048 px)

Ces interfaces sont celles qu'utilisent les pages web d'Apple ; elles ne sont pas
officielles. Si Apple les modifie, la synchronisation s'arrête (les photos déjà
téléchargées restent) jusqu'à une mise à jour de ce fichier.
"""
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"
SYNC_EVERY = 15 * 60  # secondes entre deux vérifications automatiques
TEST_BASE = os.environ.get("CADRE_ICLOUD_BASE")  # pour les tests (faux serveur, ancien format)

EXT_BY_TYPE = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-m4v": ".m4v",
}
VIDEO_UTIS = {"com.apple.quicktime-movie", "public.mpeg-4", "com.apple.m4v-video", "public.movie", "public.avi"}
EXT_BY_UTI = {
    "public.jpeg": ".jpg", "public.png": ".png", "public.heic": ".heic", "public.heif": ".heic",
    "com.compuserve.gif": ".gif", "org.webmproject.webp": ".webp",
    "com.apple.quicktime-movie": ".mov", "public.mpeg-4": ".mp4", "com.apple.m4v-video": ".m4v",
}


class ICloudError(Exception):
    pass


def parse_link(url):
    """-> ("ck", clé) pour le nouveau format, ("stream", jeton) pour l'ancien, ou None."""
    url = (url or "").strip()
    m = re.search(r"/album/([A-Za-z0-9_-]{10,})", url)
    if m:
        return "ck", m.group(1)
    m = re.search(r"#([A-Za-z0-9]{10,})", url)
    if m:
        return "stream", m.group(1)
    if re.fullmatch(r"[AB][A-Za-z0-9]{9,}", url):
        return "stream", url
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", url):
        return "ck", url
    return None


def public_url(kind, key):
    if kind == "ck":
        return "https://photos.icloud.com/shared/album/" + key
    return "https://www.icloud.com/sharedalbum/#" + key


def _request_json(url, body, origin):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "text/plain", "Origin": origin, "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_error(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403, 404, 410):
            return ICloudError("Album introuvable ou plus partagé publiquement (erreur %d)" % e.code)
        return ICloudError("iCloud a répondu avec l'erreur %d" % e.code)
    if isinstance(e, (urllib.error.URLError, OSError)):
        return ICloudError("iCloud injoignable (%s)" % getattr(e, "reason", e))
    return ICloudError("Réponse iCloud illisible")


def _stamp(dt):
    return dt.strftime("%Y%m%d_%H%M%S_") if dt else ""


# ------------------------------------------------------------------ nouveau format (CloudKit)
class CloudKitSource:
    """Lien photos.icloud.com/shared/album/<clé> : jeton anonyme puis requêtes CloudKit."""
    CK = "https://ckdatabasews.icloud.com/database/1/com.apple.photos.cloud/production"
    ORIGIN = "https://photos.icloud.com"

    def __init__(self, key, host=None):
        self.key, self.host, self._urls, self._thumbs = key, host, {}, {}

    def _resolve(self):
        url = "%s/public/records/resolve?remapEnums=true&getCurrentSyncToken=true&sharing_url_key=%s" % (
            self.CK, urllib.parse.quote(self.key))
        try:
            res = (_request_json(url, {"shortGUIDs": [{"value": self.key}]}, self.ORIGIN).get("results") or [{}])[0]
        except Exception as e:
            raise _http_error(e)
        acc = res.get("anonymousPublicAccess")
        if not acc or not res.get("zoneID"):
            if res.get("requireAppleLogin") or res.get("serverErrorCode"):
                raise ICloudError("Cet album n'est pas public : activez le partage par lien dans Photos")
            raise ICloudError("Album introuvable : vérifiez le lien")
        title = (((res.get("share") or {}).get("fields") or {}).get("cloudkit.title") or {}).get("value")
        return acc, res["zoneID"], title

    def listing(self):
        acc, zone, title = self._resolve()
        self.host = acc.get("databasePartition")
        params = "remapEnums=true&getCurrentSyncToken=true&sharing_url_key=%s&publicAccessAuthToken=%s" % (
            urllib.parse.quote(self.key), urllib.parse.quote(acc["token"], safe=""))
        url = "%s/database/1/com.apple.photos.cloud/production/shared/records/query?%s" % (self.host, params)
        body = {"query": {"recordType": "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
                          "filterBy": [{"fieldName": "direction", "comparator": "EQUALS",
                                        "fieldValue": {"value": "ASCENDING", "type": "STRING"}}]},
                "zoneID": zone, "resultsLimit": 200}
        records = []
        for _ in range(500):  # pagination (200 enregistrements par page)
            try:
                res = _request_json(url, body, self.ORIGIN)
            except Exception as e:
                raise _http_error(e)
            records.extend(res.get("records") or [])
            if not res.get("continuationMarker"):
                break
            body["continuationMarker"] = res["continuationMarker"]
        masters = {r["recordName"]: r for r in records if r.get("recordType") == "CPLMaster"}
        items, self._urls = {}, {}
        for a in records:
            if a.get("recordType") != "CPLAsset":
                continue
            af = a.get("fields") or {}
            m = masters.get(((af.get("masterRef") or {}).get("value") or {}).get("recordName"))
            if not m:
                continue
            it = self._item(a["recordName"], af, m.get("fields") or {})
            if it:
                items[a["recordName"]] = it
        return title, items

    def _item(self, guid, af, mf):
        uti = (mf.get("itemType") or {}).get("value", "")
        # Une « Live Photo » contient aussi un petit clip (resVid…) : seul le type du fichier dit si c'est une vidéo.
        video = uti in VIDEO_UTIS or "movie" in uti or "video" in uti
        if video:  # MP4 720p (lisible partout) avant les versions plus lourdes
            choices = [(mf, "resVidMedRes"), (mf, "resVidLargeRes"), (mf, "resOriginalRes"), (mf, "resVidSmallRes")]
        elif uti in ("public.jpeg", "public.png", "com.compuserve.gif"):  # retouchée puis originale
            choices = [(af, "resJPEGFullRes"), (mf, "resOriginalRes"), (mf, "resJPEGMedRes")]
        else:  # HEIC et autres : illisibles par beaucoup de navigateurs -> version JPEG d'Apple
            choices = [(af, "resJPEGFullRes"), (mf, "resJPEGFullRes"), (mf, "resJPEGMedRes"), (mf, "resOriginalRes")]
        for fields, name in choices:
            res = (fields.get(name) or {}).get("value")
            if isinstance(res, dict) and res.get("downloadURL"):
                break
        else:
            return None
        try:
            fname = base64.b64decode((mf.get("filenameEnc") or {}).get("value", "")).decode("utf-8")
        except Exception:
            fname = ""
        ext = EXT_BY_UTI.get((fields.get(name.replace("Res", "FileType")) or {}).get("value", ""))
        if not ext and name == "resOriginalRes":
            ext = os.path.splitext(fname)[1].lower().replace(".jpeg", ".jpg") or None
        dt = None
        ms = (af.get("assetDate") or mf.get("originalCreationDate") or {}).get("value")
        if isinstance(ms, (int, float)):  # date de prise de vue, à l'heure locale du lieu
            off = (af.get("timeZoneOffset") or {}).get("value") or 0
            dt = datetime(1970, 1, 1) + timedelta(milliseconds=ms, seconds=off)
        self._urls[guid] = res["downloadURL"].replace("${f}", urllib.parse.quote(fname or "photo"))
        for fields, tname in ((af, "resJPEGThumbRes"), (mf, "resJPEGThumbRes"), (mf, "resVidSmallRes")):
            t = (fields.get(tname) or {}).get("value")
            if isinstance(t, dict) and t.get("downloadURL"):
                self._thumbs[guid] = t["downloadURL"].replace("${f}", "thumb.jpg")
                break
        return {"stamp": _stamp(dt), "video": video, "ext": ext, "by": None, "caption": None,
                "date": dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else None}

    def urls(self, guids):
        return {g: self._urls[g] for g in guids if g in self._urls}

    def thumbs(self):
        return dict(self._thumbs)


# ------------------------------------------------------------------ ancien format (sharedstreams)
BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _stream_host(token):
    try:
        p = BASE62.index(token[1]) if token[0] == "A" else BASE62.index(token[1]) * 62 + BASE62.index(token[2])
    except (ValueError, IndexError):
        p = 23
    return "p%02d-sharedstreams.icloud.com" % p


class StreamSource:
    """Lien icloud.com/sharedalbum/#<jeton> (« Site web public »)."""

    def __init__(self, key, host=None):
        self.key, self.host, self._photos = key, host or _stream_host(key), {}

    def _post(self, endpoint, body):
        for _ in range(4):
            base = TEST_BASE or ("https://" + self.host)
            try:
                return _request_json("%s/%s/sharedstreams/%s" % (base, self.key, endpoint), body, "https://www.icloud.com")
            except urllib.error.HTTPError as e:
                if e.code == 330:  # l'album est hébergé sur un autre serveur Apple
                    new = e.headers.get("X-Apple-MMe-Host")
                    try:
                        new = json.loads(e.read().decode("utf-8")).get("X-Apple-MMe-Host") or new
                    except ValueError:
                        pass
                    if new and new != self.host:
                        self.host = new
                        continue
                raise _http_error(e)
            except Exception as e:
                raise _http_error(e)
        raise ICloudError("Redirection iCloud impossible")

    @staticmethod
    def _best(photo, smallest=False):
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
        return (min if smallest else max)(cands, key=area)[1]

    def listing(self):
        data = self._post("webstream", {"streamCtag": None})
        self._photos = {p["photoGuid"]: p for p in data.get("photos") or [] if p.get("photoGuid")}
        items = {}
        for g, p in self._photos.items():
            dt = None
            raw = p.get("dateCreated") or p.get("batchDateCreated") or ""
            try:
                dt = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).astimezone()
            except ValueError:
                pass
            items[g] = {"stamp": _stamp(dt), "video": p.get("mediaAssetType") == "video", "ext": None,
                        "by": p.get("contributorFirstName") or p.get("contributorFullName"),
                        "caption": (p.get("caption") or "").strip() or None,
                        "date": dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else None}
        return data.get("streamName"), items

    def thumbs(self):
        return self.urls(list(self._photos), smallest=True)

    def urls(self, guids, smallest=False):
        out = {}
        for i in range(0, len(guids), 20):
            chunk = guids[i:i + 20]
            items = self._post("webasseturls", {"photoGuids": chunk}).get("items") or {}
            for g in chunk:
                der = self._best(self._photos.get(g, {}), smallest)
                it = items.get(der["checksum"]) if der else None
                if it:
                    out[g] = "%s://%s%s" % ("http" if TEST_BASE else "https", it["url_location"], it["url_path"])
        return out


def make_source(kind, key, host=None):
    return (CloudKitSource if kind == "ck" else StreamSource)(key, host)


def open_link(url):
    """Vérifie un lien d'album partagé. -> (kind, key, host, title, nombre d'éléments)"""
    parsed = parse_link(url)
    if not parsed:
        raise ICloudError("Lien non reconnu : copiez le lien de partage de l'album "
                          "(https://photos.icloud.com/shared/album/… ou https://www.icloud.com/sharedalbum/#…)")
    src = make_source(*parsed)
    title, items = src.listing()
    return parsed[0], parsed[1], src.host, title, len(items)


def _download(url, folder, base, ext_hint, is_video):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r:
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = ext_hint or EXT_BY_TYPE.get(ctype)  # le type annoncé par Apple est parfois faux (JPEG « image/heic »)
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


# ------------------------------------------------------------------ synchronisation
class ICloudSync:
    """État dans icloud.json : {"albums": {nom_album: {kind, token, host, title, files: {guid: {...}}, ignored: [...]}}}"""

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

    def add(self, name, kind, token, host, title, mode="all", videos=True):
        with self.lock:
            self.state["albums"][name] = {"kind": kind, "token": token, "host": host, "title": title, "files": {},
                                          "ignored": [], "selected": [], "mode": mode, "videos": bool(videos),
                                          "lastSync": 0, "lastTry": 0, "lastError": None}
            self._save()
        if mode == "all":
            self.request(name)

    def catalog(self, name):
        """Contenu de l'album iCloud pour choisir quoi importer (vignettes temporaires d'Apple)."""
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return None
            kind, token, host = a.get("kind", "stream"), a["token"], a.get("host")
        src = make_source(kind, token, host)
        title, items = src.listing()
        thumbs = src.thumbs()
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return None
            out = [{"id": g, "date": it.get("date"), "video": it["video"], "thumb": thumbs.get(g),
                    "imported": g in a["files"], "checked": self._picked(a, g)}
                   for g, it in items.items()]
            out.sort(key=lambda x: x["date"] or "")
            return {"title": title or a.get("title"), "mode": a.get("mode", "all"),
                    "videos": a.get("videos", True), "items": out}

    def configure(self, name, mode, videos, checked, seen):
        """mode « all » : tout sauf ce qui est décoché (les nouvelles photos arrivent seules) ;
        mode « selected » : uniquement ce qui est coché."""
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return False
            checked, seen = set(checked), set(seen)
            a["mode"] = "selected" if mode == "selected" else "all"
            a["videos"] = bool(videos)
            a["selected"] = sorted(checked)
            a["ignored"] = sorted((set(a.get("ignored", [])) - seen) | (seen - checked))
            self._save()
        self.request(name)
        return True

    @staticmethod
    def _picked(a, guid):
        if a.get("mode") == "selected":
            return guid in a.get("selected", [])
        return guid not in a.get("ignored", [])

    def _wanted(self, a, items):
        return {g for g, it in items.items()
                if self._picked(a, g) and (a.get("videos", True) or not it["video"])}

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
                    a["selected"] = [g for g in a.get("selected", []) if g != guid]
                    self._save()
                    return

    def status(self, name):
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return None
            return {"title": a.get("title"), "count": len(a["files"]), "lastSync": a.get("lastSync"),
                    "mode": a.get("mode", "all"), "videos": a.get("videos", True),
                    "lastError": a.get("lastError"), "syncing": name in self.running or name in self.force,
                    "url": public_url(a.get("kind", "stream"), a["token"])}

    def extras(self, name):
        """{fichier: {"by": prénom, "caption": légende}} pour l'affichage."""
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return {}
            return {i["file"]: {"by": i.get("by"), "caption": i.get("caption")} for i in a["files"].values()}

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
            kind, token, host = a.get("kind", "stream"), a["token"], a.get("host")
        folder = self.album_dir(name)
        if not folder or not os.path.isdir(folder):
            raise ICloudError("Dossier de l'album introuvable")
        src = make_source(kind, token, host)
        title, items = src.listing()
        with self.lock:
            a = self.state["albums"].get(name)
            if not a:
                return
            a["host"] = src.host
            if title:
                a["title"] = title
            wanted = self._wanted(a, items)
            # retirés de l'album iCloud, décochés ou vidéos désactivées -> supprimés ici aussi
            for guid in [g for g in a["files"] if g not in wanted]:
                try:
                    os.remove(os.path.join(folder, a["files"][guid]["file"]))
                except OSError:
                    pass
                del a["files"][guid]
            a["ignored"] = [g for g in a["ignored"] if g in items]
            a["selected"] = [g for g in a.get("selected", []) if g in items]
            todo = [g for g in items if g in wanted and
                    (g not in a["files"] or not os.path.exists(os.path.join(folder, a["files"][g]["file"])))]
            self._save()
        errors, started = 0, time.time()
        for i in range(0, len(todo), 20):
            chunk = todo[i:i + 20]
            if time.time() - started > 15 * 60:  # liens de téléchargement temporaires : on les renouvelle
                title, items = src.listing()
                started = time.time()
            urls = src.urls(chunk)
            for guid in chunk:
                it = items.get(guid)
                if not it or guid not in urls:
                    errors += 1
                    continue
                guid8 = re.sub(r"[^A-Za-z0-9]", "", guid)[:8] or "photo"
                try:
                    fname = _download(urls[guid], folder, "icloud_" + it["stamp"] + guid8, it["ext"], it["video"])
                except Exception as e:
                    print("Téléchargement iCloud impossible :", guid, e)
                    errors += 1
                    continue
                with self.lock:
                    a = self.state["albums"].get(name)
                    if not a:  # album délié pendant le téléchargement
                        return
                    a["files"][guid] = {"file": fname, "by": it["by"], "caption": it["caption"]}
            self._save()
        if errors:
            raise ICloudError("%d fichier(s) non téléchargé(s), nouvel essai à la prochaine synchro" % errors)
