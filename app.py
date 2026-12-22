import base64
import calendar
import hashlib
import hmac
import html
import io
import ipaddress
import json
import mimetypes
import os
import secrets
import smtplib
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from urllib.parse import unquote, urljoin, urlparse

import re

# [VOTE-DECISION] Fuseau de l'app pour interpréter vote_deadline (ISO local sans TZ).
# tzdata (requirements) fournit la base IANA sur python:slim ; repli fixe si absente.
try:
    from zoneinfo import ZoneInfo
    _APP_TZ = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover - repli si tzdata manquante
    _APP_TZ = timezone(timedelta(hours=1))

# [HUB-EMAIL-INVITE] Charge .env en dev (os.environ déjà rempli par env_file en Docker).
# Secret SMTP lu UNIQUEMENT depuis l'environnement — jamais en base/export/front/logs.
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

import exifread
import requests
import urllib3

# [IMAGE-THUMBS] Pillow pour les dérivées (vignettes + taille écran). Originaux JAMAIS modifiés.
# Import gardé : si absent, la génération est no-op et les routes servent l'original (dégradation
# propre). ExifRead reste la lib d'EXIF (inchangée).
try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover
    Image = None
    ImageOps = None
from flask import (
    Flask,
    Response,
    after_this_request,
    g,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

APP_VERSION = "30"  # X = version du format d'export (invariant 1) — v30 = [DASH-API] memos.source (provenance : '' = UI, sinon la source du jeton API) ; v29 = [MEMO-URLS] liens attachés au mémo (table memo_urls) ; v28 = [LINK-REFS] un lien relié à un mémo ou un dossier ; v27 = [MEMO-LINKS] liens entre mémos ; v26 = [GUEST-HOME] created_by sur les projets ; v25 = [PROJECT-NAME-PER-FOLDER] uid/parent_uid/project_uid + unicité par dossier ; v24 = [MEMO-DATE-RANGE] date de fin (plage) ; v23 = [FOLDER-ATTACHMENTS] ; v22 = [ATTACHMENTS] ; v21 = [COMMENT-REACTIONS]


def _build_version():
    """Version complète de build « X.Y.Z » = premier tag [VX.Y.Z] de REALISATION.md
    (entrées newest-first, donc le premier rencontré = version courante). Source de
    vérité UNIQUE (pas de constante à maintenir en double). Repli sur APP_VERSION si
    le fichier manque (ex. image sans REALISATION.md — mais le Dockerfile le copie)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "REALISATION.md")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.search(r"\[V(\d+\.\d+\.\d+)\]", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return APP_VERSION


BUILD_VERSION = _build_version()
DB_PATH = os.environ.get("DB_PATH", "/app/data/dashboard.db")
UPLOAD_DIR = os.path.join(os.path.dirname(DB_PATH), "uploads")
BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")
BACKUP_KEEP_DAYS = int(os.environ.get("BACKUP_KEEP_DAYS", "7"))
# [IMAGE-TRASH] Délai de rétention des images supprimées — DISTINCT de BACKUP_KEEP_DAYS (7 j) :
# une photo de voyage se regrette plus tard qu'un mémo.
IMAGE_TRASH_DAYS = int(os.environ.get("IMAGE_TRASH_DAYS", "30"))
ALLOWED_IMG_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
SAFE_IMG_NAME = re.compile(r"^[0-9a-f]{32}\.(png|jpg|jpeg|gif|webp)$")
DUE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")  # [OFFLINE] uid client

# [IMAGE-THUMBS] Images dérivées (donnée DÉRIVÉE, re-calculable → jamais dans l'export). Deux
# tailles JPEG q82, orientation EXIF appliquée. Stockées sous data/uploads/derived/ (préfixe
# t_/s_, pas de collision avec les noms uuid4 originaux). Ne JAMAIS toucher ce dossier dans un
# commit (même règle que data/uploads/). GIF (animé) → pas de dérivée ; image plus petite que la
# cible → pas d'agrandissement (route sert l'original) ; échec Pillow → fallback original.
DERIVED_DIR = os.path.join(UPLOAD_DIR, "derived")
DERIVED_SIZES = {"t": 400, "s": 1600}
DERIVED_QUALITY = 82


def _derived_name(size, name):
    return size + "_" + name + ".jpg"


def _gen_derived(name):
    """Génère les dérivées t/s manquantes de l'image ORIGINALE `name`. Idempotent (skip si déjà
    présent). Silencieux : ne lève jamais (fallback original assuré côté route)."""
    if Image is None or not SAFE_IMG_NAME.match(name):
        return
    ext = name.rsplit(".", 1)[-1].lower()
    if ext == "gif":  # animé possible → jamais de dérivée
        return
    src = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(src):
        return
    try:
        os.makedirs(DERIVED_DIR, exist_ok=True)
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)  # applique l'orientation EXIF
            if im.mode != "RGB":
                im = im.convert("RGB")
            w, h = im.size
            for size, target in DERIVED_SIZES.items():
                dpath = os.path.join(DERIVED_DIR, _derived_name(size, name))
                if os.path.isfile(dpath):
                    continue
                if max(w, h) <= target:  # pas d'agrandissement → l'original suffit
                    continue
                cp = im.copy()
                cp.thumbnail((target, target), Image.LANCZOS)
                cp.save(dpath, "JPEG", quality=DERIVED_QUALITY, optimize=True)
    except Exception:
        pass


def _derived_ready(name, size):
    """Nom de fichier dérivé SERVABLE (dans DERIVED_DIR) pour (name, size), généré à la volée si
    absent (filet backfill). None si pas de dérivée (gif / plus petit que la cible / échec) →
    l'appelant sert l'original (jamais de 404 pour une image existante)."""
    if size not in DERIVED_SIZES or not SAFE_IMG_NAME.match(name):
        return None
    if name.rsplit(".", 1)[-1].lower() == "gif":
        return None
    dname = _derived_name(size, name)
    dpath = os.path.join(DERIVED_DIR, dname)
    if os.path.isfile(dpath):
        return dname
    _gen_derived(name)  # filet : génère à la volée puis re-teste
    return dname if os.path.isfile(dpath) else None


def _delete_derived(name):
    """Supprime les dérivées t_/s_ d'une image (purge en cascade avec l'original)."""
    name = os.path.basename(str(name or ""))
    if not name:
        return
    for size in DERIVED_SIZES:
        try:
            os.remove(os.path.join(DERIVED_DIR, _derived_name(size, name)))
        except OSError:
            pass


def _looks_like_image(head, ext):
    if ext in ("jpg", "jpeg"):
        return head[:3] == b"\xff\xd8\xff"
    if ext == "png":
        return head[:8] == b"\x89PNG\r\n\x1a\n"
    if ext == "gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    if ext == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    return False


# ───────────────────────── [LINK-OG] aperçu OpenGraph des liens ─────────────────────────
# Enrichit une card de lien avec les métadonnées de `url_public` : titre, description, domaine
# et une MINIATURE téléchargée puis cachée localement (jamais un lien vers l'image distante —
# ni fuite d'IP du visiteur, ni card cassée le jour où la source disparaît).
#
# Trois règles portent tout le reste :
#
#   1. `url_public` SEUL. `url_local` (192.168.x, le LAN) n'entre jamais ici. C'est la moitié
#      du problème SSRF réglée à la source : le seul champ fetchable est celui qui, par
#      définition, désigne l'extérieur.
#   2. La garde SSRF s'applique AVANT le premier octet et À CHAQUE REDIRECTION. Un hôte public
#      qui renvoie un 302 vers 169.254.169.254 est le trou classique ; on ne suit donc jamais
#      une redirection sans re-résoudre et re-valider sa cible.
#   3. Le fetch ne vit JAMAIS dans le chemin de sauvegarde. Créer ou modifier un lien pose
#      `og_status='pending'` et répond tout de suite : un site lent ne doit pas faire attendre
#      un enregistrement. C'est le refresh explicite ou le sweep qui va chercher la matière.
#
# Les colonnes `og_*` sont de la donnée DÉRIVÉE, recalculable depuis `url_public` : jamais
# exportées (invariant 1, `APP_VERSION` reste 27), au même titre que `data/uploads/derived/`.
# Le cache image vit sous `data/uploads/og/<uid_du_lien>.jpg` — un fichier par lien, écrasé au
# refresh, donc idempotent et sans doublon possible.

OG_TIMEOUT = 3                      # s — un site lent est un site sans aperçu, pas une attente
OG_HTML_MAX = 512 * 1024            # on ne lit que la tête de page : les balises y sont
OG_IMG_MAX = 5 * 1024 * 1024        # plafond de TÉLÉCHARGEMENT (le brut est jeté ensuite)
OG_MAX_REDIRECTS = 3
OG_THUMB_PX = 600                   # on ne stocke QUE la vignette, jamais un PNG 4K
# Délai au-delà duquel une RÉSERVATION de sweep est considérée périmée (worker mort en plein
# téléchargement). Assez long pour couvrir un fetch (timeout 3 s × page + image), assez court
# pour qu'un lien ne reste jamais durablement sans aperçu.
OG_CLAIM_TTL = 120
OG_TITLE_MAX = 300
OG_DESC_MAX = 600
# UA d'aspirateur de métadonnées, pas de navigateur déguisé : le jeton produit est honnête,
# et le préfixe « Mozilla/5.0 (compatible ) » est ce que la plupart des sites attendent pour
# servir leurs balises OG. (Un « +URL » de contact n'aurait rien à pointer ici.)
OG_UA = "Mozilla/5.0 (compatible; dash-perso/%s)" % APP_VERSION
# Le cache ne sert que des `<uid>.jpg` : ni traversée de chemin, ni extension exotique.
SAFE_OG_NAME = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jpg$"
)


def _og_dir():
    """Dossier du cache OG. FONCTION et pas constante, délibérément : `UPLOAD_DIR` est
    ré-orienté vers un tmp_path par les fixtures de test, et une constante figée à l'import
    écrirait dans le VRAI volume pendant la suite. Résoudre au dernier moment supprime cette
    classe de bug au lieu d'en confier la charge au prochain qui écrira un test."""
    return os.path.join(UPLOAD_DIR, "og")


def _og_resolve(host):
    """Toutes les IP derrière `host`. Un littéral IP est rendu tel quel (aucun DNS) — c'est
    aussi le point de couture que les tests remplacent pour ne pas dépendre d'un résolveur."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [ipaddress.ip_address(i[4][0]) for i in infos]


def _og_ip_public(ip):
    """Vrai seulement pour une IP routable sur l'internet public. On refuse en bloc privé,
    loopback, link-local (dont 169.254.169.254, l'endpoint métadonnée des clouds), multicast,
    réservé et non spécifié — et on refuse aussi l'IPv4 mappée en IPv6, qui est le contournement
    évident (::ffff:127.0.0.1)."""
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def _og_url_allowed(url):
    """Garde SSRF, appelée avant CHAQUE requête (première URL comme chaque redirection)."""
    try:
        u = urlparse(url)
    except Exception:
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = u.hostname
    if not host:
        return False
    try:
        ips = _og_resolve(host)
    except Exception:
        return False        # hôte irrésoluble = pas d'aperçu, jamais un appel à l'aveugle
    return bool(ips) and all(_og_ip_public(ip) for ip in ips)


def _og_http_get(url, max_bytes):
    """GET borné et SSRF-safe. Rend {url, ctype, body} ou None.

    Les redirections sont suivies À LA MAIN (`allow_redirects=False`) : c'est la seule façon de
    re-valider chaque saut. Le corps est lu par morceaux et COUPÉ au plafond — un serveur
    hostile qui ouvre un robinet sans fin remplirait sinon la RAM du worker.
    """
    seen = url
    for _ in range(OG_MAX_REDIRECTS + 1):
        if not _og_url_allowed(seen):
            return None
        r = None
        try:
            r = requests.get(
                seen, timeout=OG_TIMEOUT, allow_redirects=False, stream=True,
                headers={"User-Agent": OG_UA, "Accept-Language": "fr,en;q=0.8"},
            )
            code = getattr(r, "status_code", 0)
            if code in (301, 302, 303, 307, 308):
                loc = (r.headers.get("Location") or "").strip()
                if not loc:
                    return None
                seen = urljoin(seen, loc)
                continue
            if code != 200:
                return None
            body = bytearray()
            for chunk in r.iter_content(8192):
                if not chunk:
                    continue
                body += chunk
                if len(body) >= max_bytes:
                    del body[max_bytes:]
                    break
            return {
                "url": seen,
                # entête COMPLET, pas seulement le type : le `charset=` vit dans ses paramètres
                "ctype": (r.headers.get("Content-Type") or "").strip().lower(),
                "body": bytes(body),
            }
        except Exception:
            return None
        finally:
            try:
                if r is not None:
                    r.close()
            except Exception:
                pass
    return None             # trop de redirections


_OG_META_RE = re.compile(r"<meta\s[^>]*>", re.I)
_OG_ATTR_RE = re.compile(r"([a-zA-Z:-]+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)")
_OG_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def _og_parse(text, base_url):
    """Extrait (title, desc, image_url) d'une page. OG d'abord, repli `<title>` /
    `<meta name=description>` ensuite. L'URL d'image est rendue ABSOLUE (une balise porte
    souvent `/img/cover.jpg`) et le texte est dé-échappé puis borné."""
    metas = []
    for tag in _OG_META_RE.findall(text or ""):
        attrs = {}
        for k, v in _OG_ATTR_RE.findall(tag):
            attrs[k.lower()] = v.strip("\"'")
        metas.append(attrs)

    def _meta(*cles):
        for attrs in metas:
            nom = (attrs.get("property") or attrs.get("name") or "").lower()
            if nom in cles and (attrs.get("content") or "").strip():
                return html.unescape(attrs["content"]).strip()
        return ""

    titre = _meta("og:title", "twitter:title")
    if not titre:
        m = _OG_TITLE_RE.search(text or "")
        if m:
            titre = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    desc = _meta("og:description", "twitter:description", "description")
    img = _meta("og:image", "og:image:url", "og:image:secure_url", "twitter:image")
    if img:
        try:
            img = urljoin(base_url, img)
        except Exception:
            img = ""
    return {
        "title": titre[:OG_TITLE_MAX],
        "desc": desc[:OG_DESC_MAX],
        "image_url": img,
    }


def _og_domain(url):
    host = (urlparse(url).hostname or "") if url else ""
    return (host[4:] if host.startswith("www.") else host)[:120]


def _fetch_og(url):
    """LE fetcher — owner-only, `url_public` seulement. Rend un dict, ne lève jamais.

    `status` vaut `ok` (des balises ont été lues), `none` (page servie mais muette) ou `failed`
    (refus SSRF, réseau, code non-200). `image_bytes` est le BRUT téléchargé : c'est l'appelant
    qui le réduit en vignette puis le jette.
    """
    out = {"status": "failed", "title": "", "desc": "", "domain": "", "image_bytes": b""}
    try:
        if not _og_url_allowed(url):
            return out                       # refus AVANT le premier octet
        out["domain"] = _og_domain(url)
        page = _og_http_get(url, OG_HTML_MAX)
        if not page:
            return out
        charset = "utf-8"
        m = re.search(r"charset=([\w-]+)", page["ctype"] or "")
        if m:
            charset = m.group(1)
        try:
            text = page["body"].decode(charset, "replace")
        except (LookupError, UnicodeDecodeError):
            text = page["body"].decode("utf-8", "replace")
        meta = _og_parse(text, page["url"])
        out["title"] = meta["title"]
        out["desc"] = meta["desc"]
        out["status"] = "ok" if (meta["title"] or meta["desc"] or meta["image_url"]) else "none"
        if meta["image_url"]:
            img = _og_http_get(meta["image_url"], OG_IMG_MAX)
            if img and img["body"]:
                out["image_bytes"] = img["body"]
    except Exception:
        pass
    return out


def _og_store_image(uid, raw):
    """Range le brut en VIGNETTE JPEG bornée (`<uid>.jpg`) et rend son nom, '' si impossible.

    Signature vérifiée avant d'ouvrir quoi que ce soit (même doctrine que `_save_uploaded_image` :
    on ne fait pas confiance au Content-Type d'un serveur distant). Le brut n'est jamais écrit
    sur le volume — seule la vignette y arrive.
    """
    if Image is None or not raw or not uid:
        return ""
    tete = raw[:12]
    if not any(_looks_like_image(tete, e) for e in ("jpg", "png", "gif", "webp")):
        return ""
    nom = uid + ".jpg"
    if not SAFE_OG_NAME.match(nom):
        return ""
    try:
        os.makedirs(_og_dir(), exist_ok=True)
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((OG_THUMB_PX, OG_THUMB_PX), Image.LANCZOS)
            im.save(os.path.join(_og_dir(), nom), "JPEG",
                    quality=DERIVED_QUALITY, optimize=True)
        return nom
    except Exception:
        return ""


def _og_delete_image(uid):
    """Purge la vignette d'un lien (URL vidée, lien supprimé, refresh sans image)."""
    if not uid:
        return
    try:
        os.remove(os.path.join(_og_dir(), uid + ".jpg"))
    except OSError:
        pass


def _og_apply(db, row):
    """Va chercher l'OG d'un lien et écrit le résultat. Best-effort : ne lève jamais.

    Sur `failed`, on GARDE l'aperçu déjà en cache et on ne touche qu'au statut : une coupure
    réseau ne doit pas effacer une card qui s'affichait très bien hier. Sur `ok`/`none`, le
    résultat fait autorité et remplace tout — y compris en vidant une image disparue.
    """
    try:
        url = (_row_get(row, "url_public", "") or "").strip()
        uid = _row_get(row, "uid", "") or ""
        lid = row["id"]
        now = datetime.now(timezone.utc).isoformat()
        if not url:
            _og_delete_image(uid)
            db.execute(
                "UPDATE links SET og_title='', og_desc='', og_domain='', og_image='', "
                "og_fetched_at='', og_status='' WHERE id=?", (lid,)
            )
            db.commit()
            return
        res = _fetch_og(url)
        if res["status"] == "failed":
            db.execute("UPDATE links SET og_status='failed', og_fetched_at=? WHERE id=?",
                       (now, lid))
            db.commit()
            return
        nom = _og_store_image(uid, res["image_bytes"]) if res["image_bytes"] else ""
        if not nom:
            _og_delete_image(uid)        # pas de vignette périmée sur une card rafraîchie
        db.execute(
            "UPDATE links SET og_title=?, og_desc=?, og_domain=?, og_image=?, "
            "og_fetched_at=?, og_status=? WHERE id=?",
            (res["title"], res["desc"], res["domain"], nom, now, res["status"], lid),
        )
        db.commit()
    except Exception:
        pass


def _og_sweep(limit=200, pause=0.0):
    """Ramasse les liens sans aperçu : jamais fetchés, `pending` posés par create/update, et
    `failed` (on RETENTE — un échec est souvent une coupure passagère). Les `ok` et les `none`
    sont SAUTÉS, sinon chaque passage re-taperait tous les sites du dashboard.

    Idempotent et relançable sans danger : un fichier par lien, écrasé. Rend le nombre traité.
    Ouvre sa propre connexion (il tourne aussi hors contexte Flask, depuis le thread daemon).
    """
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    except Exception:
        return 0
    fait = 0
    try:
        # Une ligne est à traiter si elle n'a jamais été touchée, ou si elle est `pending`/
        # `failed` ET que sa dernière tentative est ASSEZ VIEILLE. Cette borne d'âge est la
        # moitié utile de la protection multi-worker : elle écarte ce qu'un autre worker vient
        # tout juste de réserver, et elle rend au sweep les lignes qu'un worker mort en plein
        # téléchargement aurait sinon condamnées à ne plus jamais être reprises.
        perime = (datetime.now(timezone.utc) - timedelta(seconds=OG_CLAIM_TTL)).isoformat()
        rows = conn.execute(
            "SELECT id, uid, url_public, og_fetched_at FROM links "
            "WHERE COALESCE(url_public, '') <> '' "
            "AND (COALESCE(og_fetched_at, '') = '' "
            "     OR (COALESCE(og_status, '') IN ('pending', 'failed') "
            "         AND og_fetched_at < ?)) "
            "ORDER BY position, id LIMIT ?", (perime, limit)
        ).fetchall()
        for r in rows:
            # [LINK-OG] CLAIM ATOMIQUE. Ce thread démarre à l'import du module, donc une fois
            # PAR WORKER gunicorn — et le Dockerfile en lance deux. Sans réservation, les deux
            # partaient chercher les mêmes liens : requêtes sortantes en double, et surtout deux
            # processus écrivant la même vignette au même instant, donc un JPEG déchiré. C'est
            # l'exigence que `_backup_loop` énonce déjà pour lui-même (« multi-workers OK »).
            # Le premier qui bascule `og_fetched_at` prend la ligne ; l'autre, s'il l'avait lue
            # au même instant, voit sa valeur attendue périmée et passe son chemin. Aucun état
            # bloquant à la clé : la réservation ne touche PAS `og_status`, donc un worker qui
            # meurt en plein téléchargement laisse la ligne en `pending`/`failed`, et la borne
            # d'âge ci-dessus la rend au sweep passé `OG_CLAIM_TTL`.
            pris = conn.execute(
                "UPDATE links SET og_fetched_at = ? WHERE id = ? "
                "AND COALESCE(og_fetched_at, '') = ?",
                (datetime.now(timezone.utc).isoformat(), r["id"],
                 _row_get(r, "og_fetched_at", "") or ""),
            )
            conn.commit()
            if not pris.rowcount:
                continue
            _og_apply(conn, r)
            fait += 1
            if pause:
                time.sleep(pause)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return fait


def _backfill_og():
    """Thread daemon : le sweep au démarrage, comme `_backfill_derived`. Le sommeil initial
    n'est pas décoratif — il laisse le worker servir la page avant de sortir sur le réseau, et
    il garantit qu'aucune suite de tests (qui vit quelques secondes) ne le déclenche."""
    time.sleep(30)
    fait = _og_sweep(pause=0.5)
    try:
        app.logger.info("[LINK-OG] sweep : %d lien(s) traité(s)", fait)
    except Exception:
        pass


def _save_uploaded_image(f, allowed_ext):
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in allowed_ext:
        return None, "format non supporté (" + ", ".join(sorted(allowed_ext)) + ")"
    head = f.stream.read(12)
    f.stream.seek(0)
    if not _looks_like_image(head, ext):
        return None, "le fichier n'est pas une vraie image " + ext.upper()
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    name = f"{uuid.uuid4().hex}.{ext}"
    f.save(os.path.join(UPLOAD_DIR, name))
    _gen_derived(name)  # [IMAGE-THUMBS] vignettes t/s (owner + invité, tous les appelants)
    return name, None

app = Flask(__name__)
# [ATTACHMENTS] pièces jointes jusqu'à 300 Mo/fichier → plafond de corps de requête à ~320 Mo
# (marge pour l'entête multipart + petits champs). Le worker gunicorn a besoin d'un --timeout
# allongé (Dockerfile) pour ne pas couper un upload lent de 300 Mo.
app.config["MAX_CONTENT_LENGTH"] = 320 * 1024 * 1024


# ─────────────────────────── [ATTACHMENTS] pièces jointes ───────────────────────────
# Généralise l'upload d'images : tout type de fichier accepté, stocké sur disque (nom seul en
# base). Types « aperçu sûr » (image/pdf/audio validés par SIGNATURE) → inline possible ; tout
# le reste → téléchargement forcé (Content-Disposition: attachment), jamais inline (anti-XSS :
# aucun HTML/SVG/script rendu). Table `attachments` additive, distincte de `memos.images`
# (qui reste dédiée aux photos EXIF/carte).
ATTACH_MAX = 300 * 1024 * 1024
SAFE_ATTACH_NAME = re.compile(r"^[0-9a-f]{32}(?:\.[A-Za-z0-9]{1,12})?$")


def _clean_orig_name(name):
    """Nom d'origine assaini (pour le download), extension conservée. Jamais de chemin/HTML."""
    base = os.path.basename(str(name or "")).strip()
    base = re.sub(r"[^\w.\- ]", "_", base)[:200]
    return base or "fichier"


def _attach_preview(head, ext):
    """(mime, preview) — preview True SEULEMENT pour image/pdf/audio validés par signature.
    Tout le reste → (mime deviné, False) = servi en téléchargement forcé (anti-XSS)."""
    if ext in ALLOWED_IMG_EXT and _looks_like_image(head, ext):
        return ("image/" + ("jpeg" if ext in ("jpg", "jpeg") else ext), True)
    if ext == "pdf" and head[:5] == b"%PDF-":
        return ("application/pdf", True)
    if ext == "mp3" and (head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return ("audio/mpeg", True)
    if ext == "wav" and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ("audio/wav", True)
    if ext == "ogg" and head[:4] == b"OggS":
        return ("audio/ogg", True)
    if ext in ("m4a", "aac", "mp4") and head[4:8] == b"ftyp":
        # [VOICE-MESSAGES] Safari/iOS MediaRecorder produit audio/mp4 (conteneur ftyp).
        return ("audio/mp4", True)
    # [VOICE-MESSAGES] webm/opus (Chrome/Firefox MediaRecorder) — signature EBML.
    if ext == "webm" and head[:4] == b"\x1a\x45\xdf\xa3":
        return ("audio/webm", True)
    if ext == "flac" and head[:4] == b"fLaC":
        return ("audio/flac", True)
    return (mimetypes.guess_type("x." + ext)[0] or "application/octet-stream", False)


def _save_attachment(f):
    """Sauvegarde STREAMÉE sur disque (jamais 300 Mo en RAM ; f.save = copyfileobj). Garde de
    taille APRÈS écriture (le plafond MAX_CONTENT_LENGTH borne déjà le corps). Retourne
    ({filename, orig, mime, size, preview}, None) ou (None, err)."""
    orig = _clean_orig_name(f.filename)
    raw_ext = orig.rsplit(".", 1)[-1].lower() if "." in orig else ""
    ext = re.sub(r"[^a-z0-9]", "", raw_ext)[:12]
    head = f.stream.read(16)
    f.stream.seek(0)
    mime, preview = _attach_preview(head, ext)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    name = uuid.uuid4().hex + (("." + ext) if ext else "")
    path = os.path.join(UPLOAD_DIR, name)
    f.save(path)  # streamé sur disque
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    if size > ATTACH_MAX:
        try:
            os.remove(path)
        except OSError:
            pass
        return None, "fichier trop volumineux (max 300 Mo)"
    return {"filename": name, "orig": orig, "mime": mime, "size": size, "preview": preview}, None


def _attach_row_dict(r, url):
    return {
        "id": r["id"], "name": r["filename"],
        "orig_name": r["orig_name"] or r["filename"],
        "mime": r["mime"] or "", "size": r["size"] or 0,
        "preview": bool(r["preview"]), "created_at": r["created_at"], "url": url,
    }


def _attachments_map(db, memo_ids, url_fn):
    """{memo_id: [attach_dict]} pour un lot de mémos ; `url_fn(row)` construit l'URL (owner/invité)."""
    ids = [i for i in memo_ids if i is not None]
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    out = {}
    for r in db.execute(
        f"SELECT * FROM attachments WHERE memo_id IN ({ph}) ORDER BY id", ids
    ).fetchall():
        out.setdefault(r["memo_id"], []).append(_attach_row_dict(r, url_fn(r)))
    return out


def _serve_attachment_row(r, force_download):
    """Sert un fichier joint : inline si type « aperçu sûr » ET pas de download forcé, sinon
    téléchargement forcé (attachment) avec le nom d'origine. Jamais inline pour un non-média."""
    name = os.path.basename(r["filename"])
    if not SAFE_ATTACH_NAME.match(name):
        return "", 404
    inline = bool(r["preview"]) and not force_download
    return send_from_directory(
        UPLOAD_DIR, name, max_age=3600,
        as_attachment=(not inline),
        download_name=(r["orig_name"] or name),
        mimetype=(r["mime"] or None),
    )


def _delete_attachment_file(filename):
    name = os.path.basename(str(filename or ""))
    if SAFE_ATTACH_NAME.match(name):
        try:
            os.remove(os.path.join(UPLOAD_DIR, name))
        except OSError:
            pass


def _import_memo_attachments(db, memo_id, memo_uid, att_list, now):
    """[ATTACHMENTS] v22 : import ADDITIF non destructif. N'ajoute que les fichiers dont le binaire
    EXISTE sur le volume (comme les images) et pas déjà rattachés (dédup par (memo_id, filename))."""
    if not isinstance(att_list, list):
        return
    have = {r["filename"] for r in db.execute(
        "SELECT filename FROM attachments WHERE memo_id = ?", (memo_id,)
    ).fetchall()}
    for a in att_list:
        if not isinstance(a, dict):
            continue
        fn = os.path.basename(str(a.get("filename") or ""))
        if not SAFE_ATTACH_NAME.match(fn) or fn in have:
            continue
        if not os.path.isfile(os.path.join(UPLOAD_DIR, fn)):
            continue  # binaire absent → ignoré (tolérant, comme les références d'image orphelines)
        try:
            size = int(a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (memo_id, memo_uid, fn, _clean_orig_name(a.get("orig_name") or fn), str(a.get("mime") or "")[:100],
             size, 1 if a.get("preview") else 0, (a.get("created_at") or "").strip() or now, str(a.get("created_by") or "").strip()[:200]),
        )
        have.add(fn)


def _project_attachments_list(db, project_id, url_fn):
    """[FOLDER-ATTACHMENTS] Pièces jointes rattachées à UN dossier (project_id rempli, memo_id=0)."""
    return [
        _attach_row_dict(r, url_fn(r))
        for r in db.execute(
            "SELECT * FROM attachments WHERE project_id = ? ORDER BY id", (project_id,)
        ).fetchall()
    ]


def _import_project_attachments(db, project_id, att_list, now):
    """[FOLDER-ATTACHMENTS] v23 : import ADDITIF non destructif des fichiers d'un DOSSIER. Même
    règle que les mémos : binaire présent + pas déjà rattaché (dédup par (project_id, filename))."""
    if not isinstance(att_list, list):
        return
    have = {r["filename"] for r in db.execute(
        "SELECT filename FROM attachments WHERE project_id = ?", (project_id,)
    ).fetchall()}
    for a in att_list:
        if not isinstance(a, dict):
            continue
        fn = os.path.basename(str(a.get("filename") or ""))
        if not SAFE_ATTACH_NAME.match(fn) or fn in have:
            continue
        if not os.path.isfile(os.path.join(UPLOAD_DIR, fn)):
            continue
        try:
            size = int(a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, project_id, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (0, '', ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (project_id, fn, _clean_orig_name(a.get("orig_name") or fn), str(a.get("mime") or "")[:100],
             size, 1 if a.get("preview") else 0, (a.get("created_at") or "").strip() or now, str(a.get("created_by") or "").strip()[:200]),
        )
        have.add(fn)


# ─────────────────────────── [MEMO-URLS] liens attachés au mémo (v29) ───────────────────────────
# Même modèle que les pièces jointes : table additive par mémo, section dans l'éditeur, rangée en
# pied de card, parité invités — ici sans binaire. Un lien de suivi de colis appartient AU MÉMO :
# il n'a rien à faire dans la curation de la vue Liens (link_refs v28), et noyé dans le texte il
# devient introuvable. Les URL DÉTECTÉES dans le contenu sont calculées au rendu, jamais stockées.
MEMO_URLS_MAX = 20          # plafond par mémo (400 explicite au-delà)
MEMO_URL_MAX_LEN = 2048
MEMO_URL_LABEL_MAX = 120


def _clean_memo_url(value):
    """`http://` ou `https://` UNIQUEMENT (jamais `javascript:`/`data:`), ≤ 2048, espaces trimés,
    **pas de normalisation agressive** : la query d'un lien de suivi en dépend. '' = invalide."""
    u = str(value or "").strip()
    if not u or len(u) > MEMO_URL_MAX_LEN or any(c in u for c in "\r\n\t <>\"'"):
        return ""
    try:
        parsed = urlparse(u)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return u


def _clean_url_label(value):
    """Texte brut (échappé au rendu, jamais filtré ni interprété), une ligne, ≤ 120."""
    return re.sub(r"\s+", " ", str(value or "")).strip()[:MEMO_URL_LABEL_MAX]


def _memo_url_dict(r, owner_name=None):
    cb = (r["created_by"] or "").strip()
    return {
        "id": r["id"], "url": r["url"], "label": r["label"] or "", "position": r["position"] or 0,
        "og_title": r["og_title"] or "", "og_domain": r["og_domain"] or "",
        "created_at": r["created_at"] or "", "created_by": cb,
        "created_by_display": cb if cb else (owner_name or ""),
    }


def _memo_urls_map(db, memo_ids, owner_name=None):
    """{memo_id: [url_dict]} pour un lot de mémos, ordre `position, id`."""
    ids = [i for i in memo_ids if i is not None]
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    out = {}
    for r in db.execute(
        f"SELECT * FROM memo_urls WHERE memo_id IN ({ph}) ORDER BY position, id", ids
    ).fetchall():
        out.setdefault(r["memo_id"], []).append(_memo_url_dict(r, owner_name))
    return out


def _share_memo_urls(urls):
    """PROJECTION STRICTE pour les invités (invariant 5) : `{url, label, og_title, og_domain}` —
    pas d'id, pas de `created_by`, pas de `position` (l'ordre de la liste suffit)."""
    return [{"url": u["url"], "label": u.get("label", "") or "",
             "og_title": u.get("og_title", "") or "", "og_domain": u.get("og_domain", "") or ""}
            for u in (urls or [])]


def _memo_url_og(url):
    """(og_title, og_domain, fetched_at) — le domaine est PUR (urlparse, toujours rempli) ; le
    titre vient de `_fetch_og` (SSRF-safe, [LINK-OG]) et son échec est SILENCIEUX : l'aperçu est
    un bonus, jamais un blocage de l'ajout."""
    domain = _og_domain(url)
    title = ""
    try:
        meta = _fetch_og(url) or {}
        title = str(meta.get("title") or "")[:300]
    except Exception:
        title = ""
    return title, domain, datetime.now(timezone.utc).isoformat()


def _insert_memo_url(db, memo, url, label, created_by, now):
    """Insère une URL (déjà validée) en fin de liste, aperçu compris. Rend (row, err_json, code)."""
    n = db.execute("SELECT COUNT(*) FROM memo_urls WHERE memo_id = ?", (memo["id"],)).fetchone()[0]
    if n >= MEMO_URLS_MAX:
        return None, {"error": f"Déjà {MEMO_URLS_MAX} liens sur ce mémo (maximum)."}, 400
    if db.execute("SELECT 1 FROM memo_urls WHERE memo_id = ? AND url = ?", (memo["id"], url)).fetchone():
        return None, {"error": "Ce lien est déjà attaché à ce mémo."}, 409
    pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM memo_urls WHERE memo_id = ?", (memo["id"],)).fetchone()[0]
    og_title, og_domain, fetched = _memo_url_og(url)
    cur = db.execute(
        "INSERT INTO memo_urls (memo_id, memo_uid, url, label, position, created_at, created_by, og_title, og_domain, og_fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (memo["id"], memo["uid"] or "", url, label, pos, now, created_by, og_title, og_domain, fetched),
    )
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (now, memo["id"]))
    return db.execute("SELECT * FROM memo_urls WHERE id = ?", (cur.lastrowid,)).fetchone(), None, None


def _import_memo_urls(db, memo_id, memo_uid, url_list, now):
    """[MEMO-URLS] v29 : import ADDITIF non destructif, TOLÉRANT. URL invalide ignorée (jamais de
    400), `INSERT OR IGNORE` sur `UNIQUE(memo_id, url)` (ré-import = 0 doublon), une URL locale
    n'est jamais retirée, un libellé local non vide n'est jamais écrasé par un vide. `og_domain`
    est recalculé (pur) ; `og_title` restera vide jusqu'à un prochain aperçu — c'est une dérivée.
    Rend le nombre de lignes AJOUTÉES."""
    if not isinstance(url_list, list):
        return 0
    added = 0
    for i, u in enumerate(url_list):
        if not isinstance(u, dict):
            continue
        url = _clean_memo_url(u.get("url"))
        if not url:
            continue
        label = _clean_url_label(u.get("label"))
        try:
            pos = int(u.get("position", i))
        except (TypeError, ValueError):
            pos = i
        existing = db.execute("SELECT id, label FROM memo_urls WHERE memo_id = ? AND url = ?", (memo_id, url)).fetchone()
        if existing:
            if label and not (existing["label"] or "").strip():
                db.execute("UPDATE memo_urls SET label = ? WHERE id = ?", (label, existing["id"]))
            continue
        db.execute(
            "INSERT OR IGNORE INTO memo_urls (memo_id, memo_uid, url, label, position, created_at, created_by, og_title, og_domain, og_fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, NULL)",
            (memo_id, memo_uid or "", url, label, pos, (str(u.get("created_at") or "")).strip() or now,
             str(u.get("created_by") or "").strip()[:200], _og_domain(url)),
        )
        added += 1
    return added


# Patience d'une requête devant une base verrouillée. Les 5 s par défaut de sqlite3 ne suffisent pas
# quand un rendu PDF charge le worker : un lecteur ralenti garde son verrou plus longtemps, et l'écriture
# d'à côté finissait en 500 « database is locked ». DOIT rester sous `API_TIMEOUT` (30 s) du MCP.
DB_BUSY_TIMEOUT = 20


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        db = g._database = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
    return db


@app.teardown_appcontext
def close_db(_exc):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            descr TEXT DEFAULT '',
            url_public TEXT DEFAULT '',
            url_local TEXT DEFAULT '',
            memo TEXT DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            position INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            color TEXT DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS priorities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            color TEXT DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    if conn.execute("SELECT COUNT(*) FROM priorities").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO priorities (id, name, color, position) VALUES (?, ?, ?, ?)",
            [
                (1, "P1", "#f44336", 0),
                (2, "P2", "#ffc107", 1),
                (3, "P3", "#4caf50", 2),
            ],
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            can_edit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS share_guests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            share_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            name TEXT DEFAULT '',
            guest_token TEXT NOT NULL UNIQUE,
            -- [GUEST-AUTO-APPROVE] Défaut APPROUVÉ : un invité qui s'enregistre (PIN du lien) est
            -- opérationnel immédiatement. Le rôle reste celui du partage — l'auto-approbation
            -- ouvre la porte, PAS les droits. La révocation ('rejected' / suppression) reste le
            -- seul contrôle owner. (Un DEFAULT ne se change pas sur une table existante : la
            -- migration ci-dessous s'en charge pour l'existant.)
            status TEXT NOT NULL DEFAULT 'approved',
            created_at TEXT DEFAULT '',
            approved_at TEXT DEFAULT ''
        )
        """
    )
    # [GUEST-AUTO-APPROVE] Migration DOUCE, idempotente : les invités restés « en attente »
    # passent approuvés (décision Fabien : plus personne à valider). N'affecte NI les révoqués
    # ('rejected' — la révocation reste), NI les rôles. Aucun changement de schéma nécessaire
    # (le DEFAULT ne vaut que pour les nouvelles bases ; les INSERT posent le statut en clair).
    conn.execute(
        "UPDATE share_guests SET status = 'approved', "
        "approved_at = CASE WHEN COALESCE(approved_at, '') = '' THEN ? ELSE approved_at END "
        "WHERE status = 'pending'",
        (datetime.now(timezone.utc).isoformat(),),
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_id INTEGER NOT NULL,
            memo_uid TEXT DEFAULT '',
            editor TEXT NOT NULL,
            share_id INTEGER,
            before TEXT,
            after TEXT,
            edited_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        )
        """
    )
    # [ONE-LINK-MULTI] Un hub par e-mail invité : agrège ses shares (un seul lien + un seul
    # code, stables). Additif, jamais exporté. Réutilise shares/share_guests tels quels.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS guest_hubs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            name TEXT DEFAULT '',
            hub_token TEXT NOT NULL UNIQUE,
            pin TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_uid TEXT DEFAULT '',
            content TEXT NOT NULL,
            project TEXT DEFAULT '',
            done_at TEXT NOT NULL
        )
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(links)").fetchall()}
    if "memo" not in cols:
        conn.execute("ALTER TABLE links ADD COLUMN memo TEXT DEFAULT ''")
    if "category_id" not in cols:
        conn.execute("ALTER TABLE links ADD COLUMN category_id INTEGER")
    if "tags" not in cols:
        conn.execute("ALTER TABLE links ADD COLUMN tags TEXT DEFAULT ''")
    for col in ("uid", "created_at", "updated_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE links ADD COLUMN {col} TEXT DEFAULT ''")
    # [LINK-OG] colonnes DÉRIVÉES (recalculables depuis url_public) → jamais exportées,
    # invariant 1 inchangé : APP_VERSION reste 27. Additif, jamais destructif.
    for col in ("og_title", "og_desc", "og_domain", "og_image", "og_fetched_at", "og_status"):
        if col not in cols:
            conn.execute(f"ALTER TABLE links ADD COLUMN {col} TEXT DEFAULT ''")
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(memos)").fetchall()}
    for col in ("uid", "updated_at"):
        if col not in mcols:
            conn.execute(f"ALTER TABLE memos ADD COLUMN {col} TEXT DEFAULT ''")
    if "done" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN done INTEGER NOT NULL DEFAULT 0")
    if "due_date" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN due_date TEXT DEFAULT ''")
    if "priority" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    if "subtasks" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN subtasks TEXT DEFAULT '[]'")
    if "project_id" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN project_id INTEGER")
    if "images" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN images TEXT DEFAULT '[]'")
    if "recurrence" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN recurrence TEXT DEFAULT ''")
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(categories)").fetchall()}
    if "color" not in ccols:
        conn.execute("ALTER TABLE categories ADD COLUMN color TEXT DEFAULT ''")
    if "emoji" not in ccols:
        conn.execute("ALTER TABLE categories ADD COLUMN emoji TEXT DEFAULT ''")
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
    if "tags" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN tags TEXT DEFAULT ''")
    if "emoji" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN emoji TEXT DEFAULT ''")
    if "parent_id" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN parent_id INTEGER")
    if "emoji" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN emoji TEXT DEFAULT ''")
    if "location" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN location TEXT DEFAULT ''")
    if "location" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN location TEXT DEFAULT ''")
    # [MAP-TIMELINE] flag « voyage » héritable : NULL = hérite, 1 = voyage, 0 = non.
    if "is_trip" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN is_trip INTEGER DEFAULT NULL")
    if "title" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN title TEXT DEFAULT ''")
    if "assignees" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN assignees TEXT DEFAULT '[]'")
    if "deleted_at" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN deleted_at TEXT DEFAULT ''")
    if "description" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN description TEXT DEFAULT ''")
    if "marker_color" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN marker_color TEXT DEFAULT ''")
    if "marker_color" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN marker_color TEXT DEFAULT ''")
    if "map_groups" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN map_groups TEXT DEFAULT '[]'")
    if "due_time" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN due_time TEXT DEFAULT ''")
    # [FESTIVAL-VOTE] heure de fin optionnelle (même gabarit que due_time). NON exportée
    # en V23.1 (comme votes.event_date) → pas de bump : format d'export reste v23.
    # [MEMO-PDF v2] cache des PDF générés (donnée DÉRIVÉE, jamais exportée). share_id 0 = owner.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pdf_cache (kind TEXT NOT NULL, target_id INTEGER NOT NULL, "
        "share_id INTEGER NOT NULL DEFAULT 0, fingerprint TEXT DEFAULT '', generated_at TEXT DEFAULT '', "
        "size INTEGER DEFAULT 0, filename TEXT DEFAULT '', claimed_at TEXT DEFAULT '', "
        "PRIMARY KEY (kind, target_id, share_id))"
    )
    if "end_time" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN end_time TEXT DEFAULT ''")
    if "created_by" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN created_by TEXT DEFAULT ''")
    # [MEMO-DATE-RANGE] Plage de dates : date de FIN optionnelle (hôtels multi-nuits, événements
    # multi-jours). Date YYYY-MM-DD, valide seulement si due_date posée et due_end >= due_date.
    # ⚠️ EXPORTÉE (donnée utilisateur réelle) → PREMIER BUMP depuis v23 : format d'export v24
    # (invariant 1). Absente à l'import (v1→v23) = NULL = mémo mono-jour (compat totale, invariant 2).
    if "due_end" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN due_end TEXT DEFAULT ''")
    # [VOTE-EXCLUDE] Mémo « hors vote » : visible/éditable mais PAS une option du vote.
    # Additif, non exporté (comme les voix — donnée d'atelier, pas de bump : export v20).
    if "vote_excluded" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN vote_excluded INTEGER DEFAULT 0")
    # [VOTE-DECISION] Dossier en mode vote (V1 « choisir un »). Colonnes additives sur
    # projects, jamais destructif (invariant 1). Absent = vote_enabled=0 → dossier normal.
    # vote_winner_ids (TEXT JSON) = gel de l'ex æquo §9.a ET marqueur « déjà figé »
    # ('' = jamais figé, '[]'/'[id,...]' = figé) — sert le snapshot paresseux idempotent.
    for col, ddl in (
        ("vote_enabled", "INTEGER DEFAULT 0"),
        ("vote_mode", "TEXT DEFAULT ''"),
        ("vote_deadline", "TEXT DEFAULT ''"),
        ("vote_closed", "INTEGER DEFAULT 0"),
        ("vote_winner_id", "INTEGER"),
        ("vote_winner_ids", "TEXT DEFAULT ''"),
    ):
        if col not in pcols:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_id INTEGER NOT NULL,
            memo_uid TEXT DEFAULT '',
            author TEXT NOT NULL DEFAULT 'moi',
            share_id INTEGER,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    ccols = {r[1] for r in conn.execute("PRAGMA table_info(memo_comments)").fetchall()}
    if "parent_id" not in ccols:
        conn.execute("ALTER TABLE memo_comments ADD COLUMN parent_id INTEGER")
    if "priority" not in ccols:
        conn.execute("ALTER TABLE memo_comments ADD COLUMN priority INTEGER DEFAULT 0")
    # [COMMENTS-V2 addendum] Pierre tombale : suppression DOUCE d'un message (la ligne survit pour
    # que le fil garde son contexte — les réponses restent en place), mais le CORPS est VIDÉ en base
    # au même moment (l'auteur a retiré ses mots : ils ne voyagent plus, ni payload ni export).
    # Colonne additive, jamais destructive (invariant 1). Vide = message vivant.
    if "deleted_at" not in ccols:
        conn.execute("ALTER TABLE memo_comments ADD COLUMN deleted_at TEXT DEFAULT ''")
    # [SYSTEM-LINES-COUNT] Nature d'une ligne du fil : '' = message d'humain, 'log' = ligne écrite
    # par l'app (« 📎 a ajouté … », « 🗑 a supprimé … »). Colonne additive, jamais destructive.
    # Elle existe pour ne PAS inférer un type sur du TEXTE au moment de compter : le badge 💬
    # annonce des messages, pas des journaux (mesuré : 7 pour 3 messages + 4 journaux).
    if "kind" not in ccols:
        conn.execute("ALTER TABLE memo_comments ADD COLUMN kind TEXT DEFAULT ''")
    # Rattrapage des lignes ANTÉRIEURES à la colonne : elles n'ont aucun marqueur, leur corps est
    # la seule trace. C'est le SEUL endroit où l'on devine à partir du texte, et c'est assumé.
    # Idempotent (`kind = ''` + motifs ancrés) → sûr à chaque démarrage. Il tourne aussi APRÈS un
    # import : les commentaires restaurés retrouvent leur `kind` tout seuls, ce qui permet de NE PAS
    # exporter le champ (aucun bump de format, invariant 1 intact).
    conn.execute(
        "UPDATE memo_comments SET kind = 'log' WHERE COALESCE(kind, '') = '' AND ("
        "body LIKE '📎 a ajouté le fichier %' OR body LIKE '📎 a ajouté % fichiers : %' "
        "OR body LIKE '🗑 a supprimé le fichier %')"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_seen (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comment_id INTEGER NOT NULL,
            viewer TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            UNIQUE(comment_id, viewer)
        )
        """
    )
    # [COMMENT-REACTIONS] v21 : réactions emoji (palette fixe) sur les commentaires. Additif,
    # jamais destructif. Une réaction max par (commentaire, emoji, votant). voter = '' owner /
    # « Nom <email> » invité (pattern created_by). Exportées (v21) ; purgées en cascade.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_reactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comment_id INTEGER NOT NULL,
            emoji TEXT NOT NULL,
            voter TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(comment_id, emoji, voter)
        )
        """
    )
    # ───────────────────────── [COMMENT-VOTE] mini-scrutin dans une bulle ─────────────────────────
    # Le scrutin EST un commentaire (`memo_comments.kind = 'poll'`, colonne posée en
    # [V27.28.205]) : il hérite gratuitement du fil, des réponses, du tri, de la suppression
    # douce et du badge 💬 — un scrutin ouvert par quelqu'un EST un message, contrairement aux
    # lignes système. Deux tables additives portent le reste. Jamais destructives.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_poll_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comment_id INTEGER NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            label TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comment_poll_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            comment_id INTEGER NOT NULL,
            option_id INTEGER NOT NULL,
            -- Pattern `created_by` v19 : '' = le propriétaire, sinon « Nom <email> ».
            voter TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            -- CHOIX UNIQUE porté par le SCHÉMA : une seule voix par personne et par scrutin.
            -- Changer d'avis = un UPDATE de cette ligne, jamais une seconde.
            UNIQUE(comment_id, voter)
        )
        """
    )
    # Clôture : posée sur le commentaire porteur (une colonne de plus, pas une table de plus).
    if "poll_closed_at" not in ccols:
        conn.execute("ALTER TABLE memo_comments ADD COLUMN poll_closed_at TEXT DEFAULT ''")
    # [FAVORITES] Projets/vues épinglés en tête de la sidebar. OWNER-ONLY, additif, JAMAIS
    # exporté/importé (pas de bump de format — reste v21) : donnée de confort locale, comme
    # les accusés de lecture. Ordre = date d'ajout (position). Purge en cascade à la
    # suppression du projet (delete_project). UNIQUE(kind, ref) → POST idempotent.
    # [FAVORITES V1.1] modèle TYPÉ {kind, ref} (kind='project'|'view'). Migration douce depuis
    # le schéma V1 (favorites(project_id PK)) : rebuild en portant chaque favori projet en
    # {kind:'project', ref:project_id}, sans perte. V1 jamais déployé → sur un serveur neuf on
    # crée directement le schéma typé. Donnée de confort NON exportée → ré-écriture in-place sûre.
    fav_cols = [r[1] for r in conn.execute("PRAGMA table_info(favorites)").fetchall()]
    if fav_cols and "kind" not in fav_cols:  # ancien schéma V1 présent → migrer vers typé
        conn.execute("ALTER TABLE favorites RENAME TO favorites_v1")
        conn.execute(
            """CREATE TABLE favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                ref TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(kind, ref)
            )"""
        )
        conn.execute(
            "INSERT INTO favorites (kind, ref, position, created_at) "
            "SELECT 'project', CAST(project_id AS TEXT), position, created_at FROM favorites_v1"
        )
        conn.execute("DROP TABLE favorites_v1")
    else:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS favorites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                ref TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(kind, ref)
            )"""
        )
    # [ATTACHMENTS] Pièces jointes génériques (tout type) rattachées à un mémo. Additive,
    # distincte de memos.images (photos EXIF/carte). Noms de fichiers seuls en base, binaire
    # sur le volume data/uploads/. `preview` = type « aperçu sûr » (image/pdf/audio validé par
    # signature) ; sinon téléchargement forcé. `share_id` = provenance invité (comme les révisions).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_id INTEGER NOT NULL,
            memo_uid TEXT DEFAULT '',
            filename TEXT NOT NULL,
            orig_name TEXT DEFAULT '',
            mime TEXT DEFAULT '',
            size INTEGER DEFAULT 0,
            preview INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            created_by TEXT DEFAULT '',
            share_id INTEGER
        )
        """
    )
    # [FOLDER-ATTACHMENTS] v23 : une pièce jointe peut viser un DOSSIER au lieu d'un mémo.
    # Colonne additive `project_id` (nullable) : rempli = attache de dossier (memo_id = 0,
    # aucun mémo n'a l'id 0 → invisible des requêtes mémo `WHERE memo_id = ?`) ; NULL = attache
    # de mémo (comportement v22 inchangé). Additif, jamais destructif (invariant 1).
    acols = {r[1] for r in conn.execute("PRAGMA table_info(attachments)").fetchall()}
    if "project_id" not in acols:
        conn.execute("ALTER TABLE attachments ADD COLUMN project_id INTEGER")
    # [MEMO-URLS] v29 : des LIENS attachés au mémo, comme les fichiers — sans binaire. Table
    # additive, `CREATE TABLE IF NOT EXISTS`, jamais destructive (invariant 1). `og_*` = dérivées
    # (aperçu [LINK-OG], recalculables) → jamais exportées. `UNIQUE(memo_id, url)` = la dédup
    # qui rend le ré-import idempotent. `created_by` = pattern v19 ('' owner, sinon « Nom <email> »).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_urls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_id INTEGER NOT NULL,
            memo_uid TEXT DEFAULT '',
            url TEXT NOT NULL,
            label TEXT DEFAULT '',
            position INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            created_by TEXT DEFAULT '',
            og_title TEXT DEFAULT '',
            og_domain TEXT DEFAULT '',
            og_fetched_at TEXT,
            UNIQUE(memo_id, url)
        )
        """
    )
    # [PHOTO-MAP] Métadonnées EXIF des images, donnée DÉRIVÉE des fichiers (jamais
    # exportée, pas de bump de version) : remplie à l'upload + backfill, pour que la
    # carte du projet lise les lieux/dates sans re-parser/re-géocoder à chaque ouverture.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS image_meta (
            filename TEXT PRIMARY KEY,
            memo_id INTEGER,
            memo_uid TEXT DEFAULT '',
            lat REAL,
            lng REAL,
            label TEXT DEFAULT '',
            taken_at TEXT DEFAULT '',
            has_gps INTEGER NOT NULL DEFAULT 0,
            created_at TEXT
        )
        """
    )
    # [VOTE-DECISION] Voix (personne, mémo) portées par un dossier. Additif, jamais
    # exporté en V1 (donnée d'atelier éphémère, précédent comment_seen). L'index unique
    # (project_id, voter) garantit « single = une voix par (personne, dossier) » en BASE ;
    # extension V2 multi = échange du seul index (colonnes inchangées, §3.1).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            memo_id INTEGER NOT NULL,
            voter TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    # [FESTIVAL-VOTE] Coups de cœur ❤️ : voix nominatives « incontournable » sur un mémo
    # (passage), portées par le dossier RACINE (project_id = racine → contrôle anti-chevauchement
    # scopé au festival, cf. _toggle_heart). voter = même sémantique que memo_votes.voter
    # ('' owner / « Nom <email> » invité). Unicité (memo_id, voter). Additive, NON exportée
    # (donnée d'atelier éphémère, précédent memo_votes) → pas de bump : export reste v23.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_hearts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            memo_id INTEGER NOT NULL,
            voter TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(memo_id, voter)
        )
        """
    )
    # [MEMO-LINKS] D1 : liens entre mémos. Symétrique en EFFET (visible/suivable des deux côtés)
    # mais orienté en MÉMOIRE : src = le mémo depuis lequel le lien a été posé (pilote le style
    # des chips, D3). UNE seule ligne par paire quel que soit le sens → index unique sur la paire
    # NON ORDONNÉE (CASE déterministe, pas de fonction non déterministe dans l'index).
    # Additive (CREATE TABLE IF NOT EXISTS), jamais destructive. created_by = pattern v19.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memo_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            src_memo_id INTEGER NOT NULL,
            dst_memo_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_memo_links_pair ON memo_links ("
        "CASE WHEN src_memo_id < dst_memo_id THEN src_memo_id ELSE dst_memo_id END, "
        "CASE WHEN src_memo_id < dst_memo_id THEN dst_memo_id ELSE src_memo_id END)"
    )
    # ───────────── [LINK-REFS] v28 : un LIEN relié à un mémo ou à un dossier ─────────────
    # Table ADDITIVE (`CREATE TABLE IF NOT EXISTS`), jamais destructive (invariant 1). La
    # relation est orientée en base (le lien la porte) mais se LIT des deux côtés : c'est une
    # relation, pas un champ. `kind` borne les cibles à deux familles — un CHECK plutôt qu'une
    # convention, pour qu'une faute de frappe ne crée pas une troisième famille silencieuse.
    # `created_by` = pattern v19 ('' = propriétaire). UNIQUE(link_id, kind, target_id) : reposer
    # la même relation est idempotent, jamais un doublon.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS link_refs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link_id INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('memo', 'project')),
            target_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            UNIQUE(link_id, kind, target_id)
        )
        """
    )
    # ───────────── [GUEST-ROLES V2 · T1] rôles et surcharges par (invité × dossier) ─────────────
    # Spec §8 : une ligne = le rôle et/ou les surcharges d'UN invité sur UN dossier, hérités par
    # tous ses descendants ; absence de ligne = on hérite du dossier ancêtre le plus proche, sinon
    # du rôle du LIEN. Tables ADDITIVES (`CREATE TABLE IF NOT EXISTS`), jamais destructives, et
    # JAMAIS exportées (les partages/invités ne le sont pas — invariant 1, `APP_VERSION` reste 27).
    # `caps_add`/`caps_remove` = listes JSON de capacités atomiques (§2). T1 pose la table et le
    # moteur de lecture ; les routes d'écriture owner arrivent en T3 (page Partages V2).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS guest_roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guest_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            caps_add TEXT NOT NULL DEFAULT '[]',
            caps_remove TEXT NOT NULL DEFAULT '[]',
            granted_by TEXT NOT NULL DEFAULT '',
            granted_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # Une seule ligne par (invité, dossier) : re-nommer un invité sur un dossier MET À JOUR.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_guest_roles_guest_project "
        "ON guest_roles(guest_id, project_id)"
    )
    # Spec §8 : demandes de rôle (« je demande Commentateur sur ce dossier ») — table posée en T1,
    # consommée en T2 (accueil & demandes). Additive, non exportée.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS role_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guest_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            role_requested TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT '',
            decided_at TEXT NOT NULL DEFAULT '',
            decided_by TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_role_requests_guest ON role_requests(guest_id, project_id)"
    )
    # ───────── [GUEST-ROLES V2 · T4] journal des actes d'administration (spec §4) ─────────
    # Décision Fabien : NOTIFICATION, pas d'approbation préalable. Un Admin invité agit tout de
    # suite ; l'owner voit passer chaque acte et peut le révoquer d'un clic. La table garde donc de
    # quoi ANNULER : qui a fait quoi, sur qui, où, et surtout `prev_role`/`prev_caps` — l'état
    # d'avant. Sans cette mémoire, « révoquer » ne saurait pas quoi restaurer.
    # Additive, non exportée (les partages/invités ne le sont pas — `APP_VERSION` reste 27).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL DEFAULT '',
            actor_guest_id INTEGER,
            target_guest_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            action TEXT NOT NULL DEFAULT 'set_role',
            role TEXT NOT NULL DEFAULT '',
            prev_role TEXT NOT NULL DEFAULT '',
            prev_caps_add TEXT NOT NULL DEFAULT '[]',
            prev_caps_remove TEXT NOT NULL DEFAULT '[]',
            had_row INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            revoked_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_admin_actions_created ON admin_actions(created_at DESC)"
    )
    # [IMAGE-TRASH] Corbeille des IMAGES (invariant 7 transposé aux photos) : supprimer une image
    # (owner OU invité) retire son nom de `memos.images` mais GARDE le fichier sur le volume
    # jusqu'à la purge (30 j). Une ligne = une image en attente. `deleted_by` suit le pattern
    # `created_by` v19 ('' = propriétaire, résolu à l'affichage ; sinon « Nom <email> »).
    # Table additive, JAMAIS exportée (le nom a déjà quitté memos.images → l'export l'ignore).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS image_trash (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            memo_id INTEGER NOT NULL,
            memo_uid TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL,
            deleted_by TEXT NOT NULL DEFAULT '',
            deleted_at TEXT NOT NULL,
            share_id INTEGER
        )
        """
    )
    # Un fichier n'appartient qu'à un mémo : une seule ligne par filename (ré-entrée = remplacement).
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_image_trash_filename ON image_trash(filename)"
    )
    # [VOTE-GROUPS] V20.9 : votes NOMMÉS multiples par dossier. vote_id sur memo_votes :
    # NULL = voix du vote du DOSSIER (V1/V2, zéro migration) ; non NULL = voix d'un vote nommé.
    vcols = {r[1] for r in conn.execute("PRAGMA table_info(memo_votes)").fetchall()}
    if "vote_id" not in vcols:
        conn.execute("ALTER TABLE memo_votes ADD COLUMN vote_id INTEGER")
    # [VOTE-MULTI] V2 : index unique ÉLARGI (project_id, voter, memo_id) → autorise N mémos
    # par personne (mode multi). En single, l'unicité une-voix-par-personne devient
    # applicative (`_cast_vote` UPDATE la ligne). [VOTE-GROUPS] rendu PARTIEL `WHERE vote_id
    # IS NULL` : ne gouverne QUE le vote-dossier ; les votes nommés (project_id = porteur
    # partagé) sont protégés à part par `ux_memo_votes_named` (D1 : un mémo dans 2 votes).
    votes_idx = {r[1] for r in conn.execute("PRAGMA index_list(memo_votes)").fetchall()}
    if "ux_memo_votes_single" in votes_idx:
        conn.execute("DROP INDEX ux_memo_votes_single")
    _multi = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_memo_votes_multi'"
    ).fetchone()
    if _multi and _multi[0] and "vote_id" not in (_multi[0] or ""):
        conn.execute("DROP INDEX ux_memo_votes_multi")  # ancien non partiel → recréer partiel
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_memo_votes_multi "
        "ON memo_votes(project_id, voter, memo_id) WHERE vote_id IS NULL"
    )
    # SQLite : les NULL sont distincts dans un UNIQUE → l'index partiel WHERE vote_id IS NOT NULL
    # protège les votes nommés (une voix par (vote, personne, mémo)) sans toucher le vote-dossier.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_memo_votes_named "
        "ON memo_votes(vote_id, voter, memo_id) WHERE vote_id IS NOT NULL"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS votes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            vote_mode TEXT DEFAULT '',
            vote_deadline TEXT DEFAULT '',
            vote_closed INTEGER DEFAULT 0,
            vote_winner_ids TEXT DEFAULT '',
            created_by TEXT DEFAULT '',
            created_at TEXT,
            event_date TEXT DEFAULT ''
        )
        """
    )
    # [VOTE-V1.1] date de l'événement (créneau) d'un vote nommé — planifie le gagnant unique
    # à la clôture (due_date/due_time). Distinct de vote_deadline. Additif, non exporté.
    vtcols = {r[1] for r in conn.execute("PRAGMA table_info(votes)").fetchall()}
    if "event_date" not in vtcols:
        conn.execute("ALTER TABLE votes ADD COLUMN event_date TEXT DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vote_options (
            vote_id INTEGER NOT NULL,
            memo_id INTEGER NOT NULL,
            UNIQUE(vote_id, memo_id)
        )
        """
    )
    # [VOTE-GROUPS] permission de création héritable (modèle is_trip) : '' hérité / 'owner' / 'guests'.
    if "vote_create" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN vote_create TEXT DEFAULT ''")
    scols = {r[1] for r in conn.execute("PRAGMA table_info(shares)").fetchall()}
    if "pin" not in scols:
        conn.execute("ALTER TABLE shares ADD COLUMN pin TEXT DEFAULT ''")
    # [GUEST-ROLES] Rôle d'invité à 4 niveaux (viewer/commenter/contributor/editor). Additif,
    # jamais destructif (invariant 1) ; `can_edit` CONSERVÉ (= editor). Migration douce : à la
    # 1re fois, les liens existants sont figés dans leur comportement actuel — can_edit=1 → editor,
    # can_edit=0 → commenter (préserve réactions/vote/commentaires des liens « lecture » d'aujourd'hui).
    if "role" not in scols:
        conn.execute("ALTER TABLE shares ADD COLUMN role TEXT DEFAULT ''")
        conn.execute(
            "UPDATE shares SET role = CASE WHEN can_edit = 1 THEN 'editor' ELSE 'commenter' END "
            "WHERE COALESCE(role, '') = ''"
        )
    # ───────── [GUEST-ROLES V2 · T2] accueil : `welcome_role` + message, et rôle PAR INVITÉ ─────────
    # §11.6 : `welcome_role` est la valeur COPIÉE À L'ARRIVÉE — à ne jamais confondre avec
    # `projects.role_floor`, qui est un plancher PERMANENT appliqué à tout le monde en continu.
    # Backfill = le rôle actuel du lien (même règle que `_share_role`, `can_edit` en repli) : un
    # nouvel arrivant sur un lien existant obtient donc exactement ce qu'il obtenait hier. Le défaut
    # « Lecteur » ne vaut que pour les partages créés SANS rôle explicite.
    if "welcome_role" not in scols:
        conn.execute("ALTER TABLE shares ADD COLUMN welcome_role TEXT DEFAULT ''")
        conn.execute(
            "UPDATE shares SET welcome_role = "
            "COALESCE(NULLIF(role, ''), CASE WHEN can_edit = 1 THEN 'editor' ELSE 'viewer' END) "
            "WHERE COALESCE(welcome_role, '') = ''"
        )
    # Message d'accueil affiché au nouvel approuvé (§5). Vide = aucun bandeau : zéro rupture.
    if "welcome_message" not in scols:
        conn.execute("ALTER TABLE shares ADD COLUMN welcome_message TEXT DEFAULT ''")
    # ───────── [GUEST-SWITCHES · T3bis] les trois interrupteurs du partage (spec §6) ─────────
    # Tous à 1 = comportement d'AVANT le lot, à l'octet près : un partage existant ne change pas de
    # visage. Ils ne gouvernent que les invités IDENTIFIÉS (§11.2) — la lecture anonyme par jeton
    # reste ce qu'elle est, et ces réglages ne peuvent rien lui cacher puisqu'on ignore qui c'est.
    if "sw_history" not in scols:      # historique antérieur à l'arrivée de la personne
        conn.execute("ALTER TABLE shares ADD COLUMN sw_history INTEGER DEFAULT 1")
    if "sw_cross" not in scols:        # fils des AUTRES invités (OFF = les siens + ceux de l'owner)
        conn.execute("ALTER TABLE shares ADD COLUMN sw_cross INTEGER DEFAULT 1")
    if "sw_votes" not in scols:        # voter et créer des scrutins (OFF = coupe tout, §11.4)
        conn.execute("ALTER TABLE shares ADD COLUMN sw_votes INTEGER DEFAULT 1")
    # Rôle porté par L'INVITÉ (§5 « le rôle descend du lien vers l'invité à l'arrivée »). '' = hérite
    # du lien, ce qui est l'état de TOUS les invités existants → comportement strictement identique.
    # C'est ce qui rend les « deux étages » possibles : modifier le lien ne touche plus les personnes
    # déjà entrées, et une personne se règle sans toucher le lien.
    gcols = {r[1] for r in conn.execute("PRAGMA table_info(share_guests)").fetchall()}
    if "role" not in gcols:
        conn.execute("ALTER TABLE share_guests ADD COLUMN role TEXT DEFAULT ''")
    # [GUEST-ROLES] Overrides granulaires (abaissent l'exigence d'UNE action sur UN mémo/dossier,
    # héritables comme is_trip). NON exportés (donnée d'atelier, précédent vote_excluded) : '' = hérite,
    # 'all' = ouvert à tous les invités (viewer). Absents = compat ascendante v1→v23 identique.
    if "perm_vote" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN perm_vote TEXT DEFAULT ''")
    if "perm_comment" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN perm_comment TEXT DEFAULT ''")
    if "perm_vote" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN perm_vote TEXT DEFAULT ''")
    if "perm_comment" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN perm_comment TEXT DEFAULT ''")
    # [GUEST-ROLES passe 2] Zone invités : role_floor héritable (élévation SEULE du rôle dans un
    # sous-arbre) ; created_by attribue un dossier perso à un invité (par e-mail, pattern created_by v19).
    # [GUEST-HOME] V26 : `created_by` est désormais EXPORTÉ (v26) ; `guest_space` est MORT (l'ancien
    # provisioning `_provision_guest_spaces` a été retiré), la colonne reste en base sans migration
    # destructive (invariant 1). `role_floor` et `_owns_guest_space_folder` sont CONSERVÉS.
    if "role_floor" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN role_floor TEXT DEFAULT ''")
    if "guest_space" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN guest_space INTEGER DEFAULT 0")  # [GUEST-HOME] colonne morte, gardée (compat)
    if "created_by" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN created_by TEXT DEFAULT ''")
    # [PROJECT-NAME-PER-FOLDER] v25 : unicité des noms de dossiers PAR DOSSIER PARENT (plus
    # globale). SQLite ne sait pas RETIRER une contrainte UNIQUE → rebuild de la table projects
    # (pattern [FAVORITES V1.1] : rename → create SANS UNIQUE(name) → port en préservant les id
    # (référencés par memos.project_id/shares/attachments/favorites/votes) → drop). Guard
    # idempotent : ne rebuild que tant que l'index par parent n'existe pas ; sûr multi-workers.
    _pidx = {r[1] for r in conn.execute("PRAGMA index_list(projects)").fetchall()}
    if "ux_projects_name_parent" not in _pidx:
        _info = conn.execute("PRAGMA table_info(projects)").fetchall()
        _coldefs, _colnames = [], []
        for _cid, _cn, _ct, _nn, _df, _pk in _info:  # (cid, name, type, notnull, dflt, pk)
            _colnames.append(_cn)
            if _pk:  # id INTEGER PRIMARY KEY AUTOINCREMENT — jamais d'UNIQUE reconstruit
                _coldefs.append(f"{_cn} {_ct or 'INTEGER'} PRIMARY KEY AUTOINCREMENT")
                continue
            _d = f"{_cn} {_ct or 'TEXT'}"
            if _nn:
                _d += " NOT NULL"
            if _df is not None:
                _d += f" DEFAULT {_df}"  # dflt renvoyé par PRAGMA = littéral SQL ('', 0, NULL…)
            _coldefs.append(_d)
        _cols_csv = ", ".join(_colnames)
        conn.execute("ALTER TABLE projects RENAME TO projects_v24")
        conn.execute("CREATE TABLE projects (\n  " + ",\n  ".join(_coldefs) + "\n)")
        conn.execute(f"INSERT INTO projects ({_cols_csv}) SELECT {_cols_csv} FROM projects_v24")
        conn.execute("DROP TABLE projects_v24")
        # ⚠️ COALESCE(parent_id, 0) OBLIGATOIRE : dans un UNIQUE SQLite les NULL sont DISTINCTS →
        # sans COALESCE, plusieurs homonymes à la racine (parent NULL) resteraient possibles.
        # Les id commencent à 1 → 0 est une valeur de « parent racine » libre et sûre.
        conn.execute(
            "CREATE UNIQUE INDEX ux_projects_name_parent ON projects(COALESCE(parent_id, 0), name)"
        )
    # uid stable sur les projets (invariant 3, pattern memos.uid) : le nom n'est plus une clef
    # fiable dès qu'un homonyme existe → c'est l'uid qui porte le match export/import (v25).
    if "uid" not in {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}:
        conn.execute("ALTER TABLE projects ADD COLUMN uid TEXT DEFAULT ''")
    # [HUB-SESSION] jeton de session par hub (transporté en cookie HttpOnly) ; '' = aucune session.
    hcols = {r[1] for r in conn.execute("PRAGMA table_info(guest_hubs)").fetchall()}
    if "session_token" not in hcols:
        conn.execute("ALTER TABLE guest_hubs ADD COLUMN session_token TEXT DEFAULT ''")
    # [GUEST-EDIT] dernière connexion PAR INVITÉ (une date par personne, pas par dossier).
    if "last_seen_at" not in hcols:
        conn.execute("ALTER TABLE guest_hubs ADD COLUMN last_seen_at TEXT DEFAULT ''")
    for row in conn.execute(
        "SELECT id FROM shares WHERE pin = '' OR pin IS NULL"
    ).fetchall():
        conn.execute(
            "UPDATE shares SET pin = ? WHERE id = ?",
            (f"{secrets.randbelow(10000):04d}", row[0]),
        )
    now = datetime.now(timezone.utc).isoformat()
    for row in conn.execute("SELECT id FROM links WHERE uid = '' OR uid IS NULL").fetchall():
        conn.execute(
            "UPDATE links SET uid = ?, created_at = ?, updated_at = ? WHERE id = ?",
            (str(uuid.uuid4()), now, now, row[0]),
        )
    for row in conn.execute("SELECT id, created_at FROM memos WHERE uid = '' OR uid IS NULL").fetchall():
        conn.execute(
            "UPDATE memos SET uid = ?, updated_at = ? WHERE id = ?",
            (str(uuid.uuid4()), row[1] or now, row[0]),
        )
    # [PROJECT-NAME-PER-FOLDER] v25 : backfill uid des projets (jamais régénéré ensuite — invariant 3).
    for row in conn.execute("SELECT id FROM projects WHERE uid = '' OR uid IS NULL").fetchall():
        conn.execute("UPDATE projects SET uid = ? WHERE id = ?", (str(uuid.uuid4()), row[0]))
    # [DASH-API] v30 : provenance d'un mémo. '' = UI (défaut), sinon la `source` du jeton API qui l'a
    # écrit en dernier (création ou modification). Additive, backfill implicite par le DEFAULT.
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(memos)").fetchall()}
    if "source" not in mcols:
        conn.execute("ALTER TABLE memos ADD COLUMN source TEXT DEFAULT ''")
    # [DASH-API] jetons de l'API v1 : seule l'EMPREINTE sha256 est stockée (le clair n'est montré
    # qu'à la création). Non exportés (comme session_token). `CREATE TABLE IF NOT EXISTS`.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            scopes TEXT NOT NULL DEFAULT 'read',
            source TEXT NOT NULL DEFAULT 'other',
            created_at TEXT NOT NULL,
            expires_at TEXT DEFAULT '',
            last_used_at TEXT DEFAULT '',
            revoked_at TEXT DEFAULT ''
        )
        """
    )
    # [DASH-API] traçabilité : un appel = une ligne (jamais le contenu). Non exportée, purge > 90 j.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_id INTEGER,
            at TEXT NOT NULL,
            method TEXT NOT NULL,
            route TEXT NOT NULL,
            memo_id INTEGER,
            args_summary TEXT DEFAULT '',
            ip TEXT DEFAULT '',
            status INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # [DASH-MCP] lot B : quel client parle avec ce jeton (`X-Dash-Client: mcp/1.0.0 (claude-chat)`).
    # Colonnes additives, NON exportées (api_tokens n'est jamais exportée). Zéro bump.
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(api_tokens)").fetchall()}
    for col in ("client_name", "client_version", "last_seen_version"):
        if col not in tcols:
            conn.execute(f"ALTER TABLE api_tokens ADD COLUMN {col} TEXT DEFAULT ''")
    # [NOTIF-CENTER] une ligne par (événement, destinataire). '' = owner, 'g:<share_guests.id>' = invité.
    # Volatile, JAMAIS exportée (comme activity_seen_at). `CREATE TABLE IF NOT EXISTS`, jamais destructive.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT DEFAULT '',
            recipient TEXT NOT NULL,
            level TEXT NOT NULL,
            kind TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT '',
            actor_kind TEXT NOT NULL DEFAULT '',
            share_id INTEGER,
            project_id INTEGER,
            memo_id INTEGER,
            memo_uid TEXT DEFAULT '',
            comment_id INTEGER,
            title TEXT DEFAULT '',
            excerpt TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            read_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notif_recipient ON notifications (recipient, level, read_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notif_memo ON notifications (memo_id)")
    # [CC-BOITE] messages entre agents. Volatile, JAMAIS exportée (comme notifications). Additive.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            memo_id INTEGER,
            created_at TEXT NOT NULL,
            read_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_box_recipient ON agent_messages (recipient, read_at)")
    conn.commit()
    conn.close()


@app.route("/")
def index():
    # Footer owner : version COMPLÈTE de build (X.Y.Z) pour distinguer local/Zimaboard.
    return render_template("index.html", version=BUILD_VERSION, pdf_enabled=_weasy() is not None)


@app.route("/api/version", methods=["GET"])
def api_version():
    # Version courante exposée (même exposition que /api/links, pas d'auth propre).
    return jsonify({"version": BUILD_VERSION, "export": int(APP_VERSION),
                    "pdf_enabled": _weasy() is not None})  # [MEMO-PDF v2]


# ─────────────────────────── [PWA] manifest + Share Target (owner) ───────────────────────────
# Icônes committées dans static/ (générées depuis favicon.svg, invariant 6 — zéro build/CDN).
# Pas de service worker (phase 1) : installabilité = manifest + HTTPS.
PWA_THEME = "#0e1217"

def _pwa_icons(base):
    """Liste d'icônes du manifest (base = préfixe d'URL : /static ou /share/assets)."""
    return [
        {"src": base + "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": base + "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": base + "/icon-192-maskable.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
        {"src": base + "/icon-512-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ]


def _manifest_response(data):
    resp = jsonify(data)
    resp.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
    return resp


@app.route("/sw.js")
def service_worker():
    """[OFFLINE] Service worker owner servi à la RACINE (scope `/`), version injectée depuis
    BUILD_VERSION (un déploiement = un nouveau cache purgé à l'activation). Derrière Authelia
    comme le reste de l'owner. Jamais mis en cache par lui-même (no-store)."""
    path = os.path.join(app.static_folder, "sw.js")
    try:
        with open(path, encoding="utf-8") as f:
            js = f.read()
    except OSError:
        return "", 404
    js = js.replace("__BUILD__", BUILD_VERSION)
    resp = Response(js, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/manifest.webmanifest")
def pwa_manifest():
    """Manifest owner (derrière Authelia — l'installation se fait connecté). Share Target Android
    → l'app s'ouvre sur /?title=&text=&url= (repris par le lecteur [WEB-CAPTURE], forme sans capture=)."""
    return _manifest_response({
        "name": "Dashboard", "short_name": "Dashboard", "lang": "fr",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": PWA_THEME, "theme_color": PWA_THEME,
        "icons": _pwa_icons("/static"),
        "share_target": {"action": "/", "method": "GET",
                         "params": {"title": "title", "text": "text", "url": "url"}},
    })


# ---------------------------------------------------------------- links

LINK_FIELDS = (
    "id, name, descr, url_public, url_local, memo, position, category_id, "
    "uid, created_at, updated_at, tags, "
    # [LINK-OG] dérivés : servis au front, POPÉS de l'export (cf. `out_links`)
    "og_title, og_desc, og_domain, og_image, og_fetched_at, og_status"
)


def _clean_emoji(value):
    return (str(value or "")).strip()[:8]


def _clean_location(value):
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return ""
    if not isinstance(value, dict):
        return ""
    try:
        lat = float(value.get("lat"))
        lng = float(value.get("lng"))
    except (TypeError, ValueError):
        return ""
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return ""
    label = str(value.get("label") or "").strip()[:80]
    return json.dumps({"lat": round(lat, 6), "lng": round(lng, 6), "label": label}, ensure_ascii=False)


def _parse_location(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _reverse_geocode(lat, lng):
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={
                "format": "jsonv2",
                "lat": lat,
                "lon": lng,
                "zoom": 16,
                "accept-language": "fr",
            },
            headers={"User-Agent": f"dash-perso/{APP_VERSION}"},
            timeout=4,
        )
        if not r.ok:
            return ""
        data = r.json() or {}
        a = data.get("address") or {}
        place = (
            a.get("amenity")
            or a.get("suburb")
            or a.get("neighbourhood")
            or a.get("road")
            or ""
        )
        city = (
            a.get("city")
            or a.get("town")
            or a.get("village")
            or a.get("municipality")
            or ""
        )
        label = ", ".join(p for p in (place, city) if p) or (data.get("name") or "")
        return str(label)[:80]
    except Exception:
        return ""


# [IMAGE-EXIF] Lecture EXIF à la volée (jamais stockée, jamais exportée).
# Cache mémoire (lat,lng arrondis) -> label pour ne pas marteler Nominatim
# (mémorise aussi "" : un échec ne sera pas re-tenté). Non persistant — vidé au
# redémarrage, ce qui est conforme au contrat (rien en base).
_exif_geo_cache = {}


def _exif_dms_to_deg(value, ref):
    # value = liste de 3 Ratio exifread [deg, min, sec] ; ref = 'N'/'S'/'E'/'W'.
    try:
        d, m, s = [float(x.num) / float(x.den) for x in value.values]
        deg = d + m / 60.0 + s / 3600.0
        if str(ref).strip().upper() in ("S", "W"):
            deg = -deg
        return deg
    except Exception:
        return None


def _image_exif(name):
    # Renvoie {lat,lng,label,datetime} pour un fichier image déjà validé, ou None
    # si illisible / sans GPS ni date de prise de vue (no-op silencieux).
    path = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            tags = exifread.process_file(f, details=False)
    except Exception:
        return None
    if not tags:
        return None

    lat = lng = None
    try:
        glat = tags.get("GPS GPSLatitude")
        glng = tags.get("GPS GPSLongitude")
        if glat is not None and glng is not None:
            lat = _exif_dms_to_deg(glat, tags.get("GPS GPSLatitudeRef", "N"))
            lng = _exif_dms_to_deg(glng, tags.get("GPS GPSLongitudeRef", "E"))
            if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
                lat = lng = None
    except Exception:
        lat = lng = None

    dt = ""
    try:
        raw = tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime")
        if raw:
            # Format EXIF "YYYY:MM:DD HH:MM:SS" -> ISO "YYYY-MM-DDTHH:MM:SS".
            d_part, _, t_part = str(raw).strip().partition(" ")
            d_iso = d_part.replace(":", "-")
            dt = (d_iso + "T" + t_part).strip("T")
    except Exception:
        dt = ""

    if lat is None and not dt:
        return None

    label = ""
    if lat is not None:
        key = (round(lat, 4), round(lng, 4))
        if key in _exif_geo_cache:
            label = _exif_geo_cache[key]
        else:
            label = _reverse_geocode(lat, lng)
            _exif_geo_cache[key] = label

    return {
        "lat": round(lat, 6) if lat is not None else None,
        "lng": round(lng, 6) if lng is not None else None,
        "label": label,
        "datetime": dt,
    }


def _record_image_meta(db, name, memo_id, memo_uid):
    # [PHOTO-MAP] Persiste l'EXIF d'une image à l'ajout (lieu + date de prise de vue),
    # donnée DÉRIVÉE. Réutilise _image_exif (un seul géocodage par coords, caché).
    # Idempotent (PK filename via INSERT OR REPLACE). Silencieux : ne bloque jamais
    # l'upload — un échec d'extraction laisse simplement l'image hors du calque carte.
    try:
        meta = _image_exif(name) or {}
        lat = meta.get("lat")
        lng = meta.get("lng")
        db.execute(
            "INSERT OR REPLACE INTO image_meta "
            "(filename, memo_id, memo_uid, lat, lng, label, taken_at, has_gps, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                name,
                memo_id,
                memo_uid or "",
                lat,
                lng,
                meta.get("label", "") or "",
                meta.get("datetime", "") or "",
                1 if lat is not None else 0,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except Exception:
        pass


def _forget_image_meta(db, names):
    # [PHOTO-MAP] Retire les lignes image_meta des fichiers supprimés définitivement
    # (la donnée dérivée suit le cycle de vie du fichier — pas de marqueur fantôme).
    # `db` peut être une connexion request (get_db) OU la connexion de _purge_trash.
    # `names` accepte : un nom seul, une liste de noms, ou une chaîne JSON-liste
    # (comme memos.images, pour réutiliser _delete_image_files au même endroit).
    if isinstance(names, str):
        s = names.strip()
        if s[:1] in ("[", "{"):
            try:
                names = json.loads(s)
            except Exception:
                names = []
        else:
            names = [names]
    names = [os.path.basename(str(n)) for n in (names or [])]
    if not names:
        return
    try:
        placeholders = ",".join("?" * len(names))
        db.execute(
            f"DELETE FROM image_meta WHERE filename IN ({placeholders})", names
        )
    except Exception:
        pass


def _geocode_search(q):
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": q,
                "format": "jsonv2",
                "limit": 5,
                "accept-language": "fr",
                "addressdetails": 1,
            },
            headers={"User-Agent": f"dash-perso/{APP_VERSION}"},
            timeout=5,
        )
        if not r.ok:
            return []
        out = []
        for item in r.json() or []:
            try:
                a = item.get("address") or {}
                name = (
                    item.get("name")
                    or a.get("amenity")
                    or a.get("shop")
                    or a.get("tourism")
                    or a.get("road")
                    or ""
                )
                city = (
                    a.get("city")
                    or a.get("town")
                    or a.get("village")
                    or a.get("municipality")
                    or ""
                )
                short = ", ".join(p for p in (name, city) if p) or str(
                    item.get("display_name") or ""
                )[:60]
                out.append(
                    {
                        "label": short[:60],
                        "full": str(item.get("display_name") or "")[:160],
                        "lat": float(item["lat"]),
                        "lng": float(item["lon"]),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out
    except Exception:
        return []


def _enrich_location(loc_json):
    loc = _parse_location(loc_json)
    if not loc or (loc.get("label") or "").strip():
        return loc_json
    label = _reverse_geocode(loc["lat"], loc["lng"])
    if label:
        loc["label"] = label
        return json.dumps(loc, ensure_ascii=False)
    return loc_json


def _normalize_tags(value):
    if not value:
        return ""
    parts = re.split(r"[,\s#]+", str(value).lower())
    seen = []
    for p in parts:
        p = p.strip()
        if p and p not in seen:
            seen.append(p)
    return " ".join(seen)


@app.route("/api/links", methods=["GET"])
def list_links():
    db = get_db()
    rows = db.execute(f"SELECT {LINK_FIELDS} FROM links ORDER BY position, id").fetchall()
    # [LINK-REFS] v28 : `refs` est RUNTIME-ONLY (l'export porte `link_refs` par uid), au même
    # titre que `links` sur un mémo. Toujours présent, à [] — le front somme sans garde.
    refs = _link_refs_for_links(db, [r["id"] for r in rows])
    out = []
    for r in rows:
        d = dict(r)
        d["refs"] = refs.get(r["id"], [])
        out.append(d)
    return jsonify(out)


@app.route("/api/links", methods=["POST"])
def create_link():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    db = get_db()
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM links").fetchone()[0]
    now = datetime.now(timezone.utc).isoformat()
    url_public = _normalize_url(data.get("url_public", ""))
    cur = db.execute(
        "INSERT INTO links (name, descr, url_public, url_local, memo, position, category_id, "
        "uid, created_at, updated_at, tags, og_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            name,
            data.get("descr", ""),
            url_public,
            _normalize_url(data.get("url_local", "")),
            data.get("memo", ""),
            max_pos + 1,
            _valid_category_id(db, data.get("category_id")),
            str(uuid.uuid4()),
            now,
            now,
            _normalize_tags(data.get("tags", "")),
            # [LINK-OG] on MARQUE, on ne fetch pas : un site lent ne fait jamais attendre un
            # enregistrement. Le refresh explicite ou le sweep ira chercher la matière.
            "pending" if url_public else "",
        ),
    )
    db.commit()
    row = db.execute(
        f"SELECT {LINK_FIELDS} FROM links WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/links/<int:link_id>", methods=["PUT"])
def update_link(link_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM links WHERE id = ?", (link_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    category_id = (
        _valid_category_id(db, data.get("category_id"))
        if "category_id" in data
        else existing["category_id"]
    )
    tags = (
        _normalize_tags(data.get("tags"))
        if "tags" in data
        else (existing["tags"] or "")
    )
    url_public = _normalize_url(data.get("url_public", existing["url_public"]))
    db.execute(
        "UPDATE links SET name=?, descr=?, url_public=?, url_local=?, memo=?, category_id=?, "
        "tags=?, updated_at=? WHERE id=?",
        (
            data.get("name", existing["name"]),
            data.get("descr", existing["descr"]),
            url_public,
            _normalize_url(data.get("url_local", existing["url_local"])),
            data.get("memo", existing["memo"]),
            category_id,
            tags,
            datetime.now(timezone.utc).isoformat(),
            link_id,
        ),
    )
    # [LINK-OG] L'aperçu appartient à une URL, pas au lien : il n'est jeté que si cette URL
    # change. Un renommage ou une étiquette ne doit surtout pas faire disparaître la card le
    # temps qu'un sweep repasse. Ici non plus, aucun appel réseau — on repose `pending`.
    if url_public != (existing["url_public"] or ""):
        _og_delete_image(_row_get(existing, "uid", "") or "")
        db.execute(
            "UPDATE links SET og_title='', og_desc='', og_domain='', og_image='', "
            "og_fetched_at='', og_status=? WHERE id=?",
            ("pending" if url_public else "", link_id),
        )
    db.commit()
    _favicon_cache.pop(link_id, None)
    row = db.execute(
        f"SELECT {LINK_FIELDS} FROM links WHERE id = ?", (link_id,)
    ).fetchone()
    return jsonify(dict(row))


@app.route("/api/links/<int:link_id>", methods=["DELETE"])
def delete_link(link_id):
    db = get_db()
    row = db.execute("SELECT uid FROM links WHERE id = ?", (link_id,)).fetchone()
    # [LINK-REFS] v28 : les relations partent avec leur porteur — jamais de ref orpheline.
    db.execute("DELETE FROM link_refs WHERE link_id = ?", (link_id,))
    db.execute("DELETE FROM links WHERE id = ?", (link_id,))
    db.commit()
    _og_delete_image((_row_get(row, "uid", "") or "") if row else "")  # [LINK-OG] pas d'orphelin
    _favicon_cache.pop(link_id, None)
    return "", 204


@app.route("/api/links/<int:link_id>/og-refresh", methods=["POST"])
def link_og_refresh(link_id):
    """[LINK-OG] Rafraîchir l'aperçu d'un lien. OWNER-ONLY (derrière Authelia) — aucune variante
    sous `/share/*` : rien de public ne doit pouvoir déclencher un appel sortant depuis le
    serveur (invariant 5). Best-effort : renvoie toujours le lien, à jour ou inchangé."""
    db = get_db()
    row = db.execute("SELECT id, uid, url_public FROM links WHERE id = ?", (link_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    _og_apply(db, row)
    return jsonify(dict(db.execute(
        f"SELECT {LINK_FIELDS} FROM links WHERE id = ?", (link_id,)
    ).fetchone()))


@app.route("/api/og-image/<name>")
def og_image(name):
    """[LINK-OG] Sert la vignette cachée. Le nom est un `<uid>.jpg` et rien d'autre : ni
    traversée de chemin, ni extension exotique. Revalidation plutôt que cache figé — le fichier
    garde son nom quand son contenu change (leçon [PHOTO-ROTATE-MEMCACHE]), le front y ajoute
    `?v=og_fetched_at` pour que le premier affichage après un Rafraîchir soit le bon."""
    name = os.path.basename(name)
    if not SAFE_OG_NAME.match(name):
        return "", 404
    if not os.path.isfile(os.path.join(_og_dir(), name)):
        return "", 404
    return _image_response(_og_dir(), name)


@app.route("/api/links/reorder", methods=["POST"])
def reorder_links():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    db = get_db()
    for pos, lid in enumerate(ids):
        db.execute("UPDATE links SET position=? WHERE id=?", (pos, lid))
    db.commit()
    return jsonify({"ok": True})


# ----------------------------------------------------------- categories


@app.route("/api/categories", methods=["GET"])
def list_categories():
    rows = (
        get_db()
        .execute(
            "SELECT c.id, c.name, c.position, c.color, c.emoji, COUNT(l.id) AS link_count "
            "FROM categories c LEFT JOIN links l ON l.category_id = c.id "
            "GROUP BY c.id ORDER BY c.position, c.id"
        )
        .fetchall()
    )
    return jsonify([dict(r) for r in rows])


@app.route("/api/categories", methods=["POST"])
def create_category():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    db = get_db()
    if db.execute("SELECT 1 FROM categories WHERE name = ?", (name,)).fetchone():
        return jsonify({"error": "category already exists"}), 409
    max_pos = db.execute(
        "SELECT COALESCE(MAX(position), -1) FROM categories"
    ).fetchone()[0]
    color = (data.get("color") or "").strip()
    emoji = _clean_emoji(data.get("emoji"))
    cur = db.execute(
        "INSERT INTO categories (name, position, color, emoji) VALUES (?, ?, ?, ?)",
        (name, max_pos + 1, color, emoji),
    )
    db.commit()
    return (
        jsonify(
            {"id": cur.lastrowid, "name": name, "position": max_pos + 1, "color": color, "emoji": emoji}
        ),
        201,
    )


@app.route("/api/categories/<int:cat_id>", methods=["PUT"])
def update_category(cat_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute(
        "SELECT * FROM categories WHERE id = ?", (cat_id,)
    ).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    name = (data.get("name", existing["name"]) or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    color = (data.get("color", existing["color"]) or "").strip()
    emoji = _clean_emoji(data.get("emoji", existing["emoji"]))
    db.execute(
        "UPDATE categories SET name = ?, color = ?, emoji = ? WHERE id = ?",
        (name, color, emoji, cat_id),
    )
    db.commit()
    return jsonify({"id": cat_id, "name": name, "color": color, "emoji": emoji})


@app.route("/api/categories/<int:cat_id>", methods=["DELETE"])
def delete_category(cat_id):
    db = get_db()
    db.execute("UPDATE links SET category_id = NULL WHERE category_id = ?", (cat_id,))
    db.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
    db.commit()
    return "", 204


@app.route("/api/categories/reorder", methods=["POST"])
def reorder_categories():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    db = get_db()
    for pos, cid in enumerate(ids):
        db.execute("UPDATE categories SET position=? WHERE id=?", (pos, cid))
    db.commit()
    return jsonify({"ok": True})


# -------------------------------------------------------------- projects


def _clean_is_trip(value):
    """[MAP-TIMELINE] Tri-état : 1 = voyage, 0 = non, None = hérite. Jamais autre chose."""
    if value is True or value == 1:
        return 1
    if value is False or value == 0:
        return 0
    return None


def _resolve_trip(db, project_id):
    """[MAP-TIMELINE] Résolution « au plus proche » : remonte le projet puis ses
    ancêtres, le premier is_trip non NULL tranche. Aucun tranché → pas voyage
    (défaut). Garde anti-cycle (les cycles sont déjà interdits par _resolve_parent)."""
    seen = set()
    pid = project_id
    while pid is not None and pid not in seen:
        seen.add(pid)
        row = db.execute(
            "SELECT parent_id, is_trip FROM projects WHERE id = ?", (pid,)
        ).fetchone()
        if not row:
            return False
        v = _row_get(row, "is_trip", None)
        if v == 1:
            return True
        if v == 0:
            return False
        pid = row["parent_id"]
    return False


@app.route("/api/projects", methods=["GET"])
def list_projects():
    db = get_db()
    sql = (
        "SELECT p.id, p.name, p.color, p.position, p.tags, p.emoji, p.parent_id, p.location, p.description, p.marker_color, p.is_trip, "
        "p.vote_enabled, p.vote_mode, p.vote_deadline, p.vote_closed, p.vote_winner_id, p.vote_winner_ids, p.vote_create, p.perm_vote, p.perm_comment, p.role_floor, "
        "COUNT(CASE WHEN m.done = 0 AND COALESCE(m.deleted_at, '') = '' THEN m.id END) AS memo_count "
        "FROM projects p LEFT JOIN memos m ON m.project_id = p.id "
        "GROUP BY p.id ORDER BY p.position, p.id"
    )
    rows = db.execute(sql).fetchall()
    # [VOTE-DECISION] gel paresseux du gagnant à la 1re lecture après deadline (§2.7).
    if [1 for r in rows if r["vote_enabled"] and _ensure_vote_snapshot(db, r)]:
        db.commit()
    owner_name = _owner_name(db)
    # [FOLDER-ATTACHMENTS] map project_id -> [attach_dict] en un seul SELECT.
    proj_att = {}
    for a in db.execute("SELECT * FROM attachments WHERE project_id IS NOT NULL ORDER BY id").fetchall():
        proj_att.setdefault(a["project_id"], []).append(_attach_row_dict(a, _owner_attach_url(a)))
    prmap = _link_refs_by_target(db, "project", [r["id"] for r in rows])  # [LINK-REFS] v28
    out = []
    for r in rows:
        d = dict(r)
        for k in ("vote_enabled", "vote_mode", "vote_deadline", "vote_closed", "vote_winner_id", "vote_winner_ids"):
            d.pop(k, None)
        d.update(_vote_project_payload(db, r, owner=True))
        # [VOTE-GROUPS] votes nommés + permission (brut pour les chips owner + résolu affiché).
        d["votes"] = _project_named_votes(db, r["id"], "", owner_name, is_owner=True)
        d["vote_create"] = _row_get(r, "vote_create", "") or ""
        d["vote_create_resolved"] = _resolve_vote_create(db, r["id"])
        d["can_create_vote"] = True  # owner crée toujours
        d["attachments"] = proj_att.get(r["id"], [])  # [FOLDER-ATTACHMENTS]
        d["link_refs"] = prmap.get(r["id"], [])  # [LINK-REFS] v28 (runtime-only)
        out.append(d)
    return jsonify(out)


# [PROJECT-NAME-PER-FOLDER] v25 : message unique + garde d'unicité PAR DOSSIER PARENT.
PROJECT_NAME_TAKEN_MSG = "un dossier de ce nom existe déjà à cet endroit"


def _sibling_name_taken(db, name, parent_id, exclude_id=None):
    """Un dossier FRÈRE (même parent, racine incluse) porte-t-il déjà ce nom ? Comparaison
    sensible à la casse, inchangée (D1). parent_id None = racine (COALESCE → 0, les id ≥ 1)."""
    q = "SELECT 1 FROM projects WHERE name = ? AND COALESCE(parent_id, 0) = COALESCE(?, 0)"
    args = [name, parent_id]
    if exclude_id is not None:
        q += " AND id != ?"
        args.append(exclude_id)
    return db.execute(q, args).fetchone() is not None


@app.route("/api/projects", methods=["POST"])
def create_project():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    db = get_db()
    # POST crée à la RACINE (le front fait un PUT ensuite pour déplacer) → garde à la racine ;
    # le PUT (update_project) revalide au déplacement (D4).
    if _sibling_name_taken(db, name, None):
        return jsonify({"error": PROJECT_NAME_TAKEN_MSG}), 409
    max_pos = db.execute(
        "SELECT COALESCE(MAX(position), -1) FROM projects"
    ).fetchone()[0]
    color = (data.get("color") or "").strip()
    tags = _normalize_tags(data.get("tags", ""))
    emoji = _clean_emoji(data.get("emoji"))
    description = _clean_description(data.get("description"))
    marker_color = _clean_hex_color(data.get("marker_color"), "")
    is_trip = _clean_is_trip(data.get("is_trip"))  # [MAP-TIMELINE]
    cur = db.execute(
        "INSERT INTO projects (name, color, position, tags, emoji, description, marker_color, is_trip, uid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, color, max_pos + 1, tags, emoji, description, marker_color, is_trip, str(uuid.uuid4())),
    )
    db.commit()
    return (
        jsonify(
            {"id": cur.lastrowid, "name": name, "color": color, "position": max_pos + 1, "tags": tags, "emoji": emoji, "description": description, "marker_color": marker_color, "is_trip": is_trip}
        ),
        201,
    )


@app.route("/api/projects/<int:project_id>", methods=["PUT"])
def update_project(project_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute(
        "SELECT * FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    name = (data.get("name", existing["name"]) or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    color = (data.get("color", existing["color"]) or "").strip()
    tags = (
        _normalize_tags(data.get("tags"))
        if "tags" in data
        else (existing["tags"] or "")
    )
    emoji = _clean_emoji(data.get("emoji", existing["emoji"]))
    location = (
        _enrich_location(_clean_location(data.get("location")))
        if "location" in data
        else (existing["location"] or "")
    )
    description = (
        _clean_description(data.get("description"))
        if "description" in data
        else _row_get(existing, "description")
    )
    if "parent_id" in data:
        parent_id, err = _resolve_parent(db, project_id, data.get("parent_id"))
        if err:
            return jsonify({"error": err}), 400
    else:
        parent_id = existing["parent_id"]
    marker_color = (
        _clean_hex_color(data.get("marker_color"), "")
        if "marker_color" in data
        else _row_get(existing, "marker_color")
    )
    # [MAP-TIMELINE] flag voyage tri-état (owner-only — cette route est derrière Authelia).
    is_trip = (
        _clean_is_trip(data.get("is_trip"))
        if "is_trip" in data
        else _row_get(existing, "is_trip", None)
    )
    # [VOTE-DECISION] config du vote (owner-only, derrière Authelia). Additif : activer
    # ne touche pas les voix ; désactiver les CONSERVE (masquées, restaurées si réactivé).
    vote_enabled = (
        (1 if data.get("vote_enabled") else 0)
        if "vote_enabled" in data
        else _row_get(existing, "vote_enabled", 0)
    )
    vote_mode = (
        _clean_vote_mode(data.get("vote_mode"))
        if "vote_mode" in data
        else (_row_get(existing, "vote_mode", "") or "")
    )
    vote_deadline = (
        _clean_vote_deadline(data.get("vote_deadline"))
        if "vote_deadline" in data
        else (_row_get(existing, "vote_deadline", "") or "")
    )
    # [VOTE-GROUPS] permission de création de votes nommés ('' hérité / 'owner' / 'guests').
    vote_create = (
        _clean_vote_create(data.get("vote_create"))
        if "vote_create" in data
        else (_row_get(existing, "vote_create", "") or "")
    )
    # [GUEST-ROLES] overrides héritables owner-only ('' hérite / 'all' ouvre à tous les invités).
    perm_vote = (
        _clean_perm(data.get("perm_vote"))
        if "perm_vote" in data
        else (_row_get(existing, "perm_vote", "") or "")
    )
    perm_comment = (
        _clean_perm(data.get("perm_comment"))
        if "perm_comment" in data
        else (_row_get(existing, "perm_comment", "") or "")
    )
    # [GUEST-ROLES passe 2] zone invités : role_floor héritable (élévation seule ; viewer interdit
    # comme plancher). Owner-only, non exporté. [GUEST-HOME] `guest_space` retiré (colonne morte).
    def _clean_floor(v):
        v = (str(v or "")).strip().lower()
        return v if v in ("commenter", "contributor", "editor") else ""
    role_floor = (
        _clean_floor(data.get("role_floor"))
        if "role_floor" in data
        else (_row_get(existing, "role_floor", "") or "")
    )
    # [PROJECT-NAME-PER-FOLDER] v25 : garde d'unicité PAR PARENT (couvre rename ET déplacement D4
    # en une fois — combinaison (nouveau nom, nouveau parent)). Remplace l'IntegrityError 500 latent.
    if _sibling_name_taken(db, name, parent_id, exclude_id=project_id):
        return jsonify({"error": PROJECT_NAME_TAKEN_MSG}), 409
    db.execute(
        "UPDATE projects SET name = ?, color = ?, tags = ?, emoji = ?, parent_id = ?, location = ?, description = ?, marker_color = ?, is_trip = ?, "
        "vote_enabled = ?, vote_mode = ?, vote_deadline = ?, vote_create = ?, perm_vote = ?, perm_comment = ?, role_floor = ? WHERE id = ?",
        (name, color, tags, emoji, parent_id, location, description, marker_color, is_trip,
         vote_enabled, vote_mode, vote_deadline, vote_create, perm_vote, perm_comment, role_floor, project_id),
    )
    # [VOTE-MULTI] bascule multi→single : purge des voix surnuméraires (garde la + récente
    # par votant). Le front prévient (confirm danger) ; le serveur applique la règle.
    if _clean_vote_mode(_row_get(existing, "vote_mode", "")) == "multi" and _clean_vote_mode(vote_mode) == "single":
        _collapse_votes_to_single(db, project_id)
    db.commit()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    out = {"id": project_id, "name": name, "color": color, "tags": tags, "emoji": emoji, "parent_id": parent_id, "location": _parse_location(location), "description": description, "marker_color": marker_color, "is_trip": is_trip, "perm_vote": perm_vote, "perm_comment": perm_comment, "role_floor": role_floor}
    out.update(_vote_project_payload(db, row, owner=True))
    out["vote_create"] = vote_create
    out["vote_create_resolved"] = _resolve_vote_create(db, project_id)
    out["votes"] = _project_named_votes(db, project_id, "", _owner_name(db), is_owner=True)
    return jsonify(out)


@app.route("/api/projects/<int:project_id>/vote/close", methods=["POST"])
def close_vote(project_id):
    # [VOTE-DECISION] Clôture manuelle owner-only : fige le gagnant immédiatement.
    # {winner_id} optionnel = arbitrage d'un ex æquo (§9.a). Idempotent.
    db = get_db()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    if not row["vote_enabled"]:
        return jsonify({"error": "pas un vote"}), 400
    winner_id = None
    data = request.get_json(silent=True) or {}
    if data.get("winner_id") not in (None, "", 0):
        try:
            winner_id = int(data["winner_id"])
        except (TypeError, ValueError):
            winner_id = None
    _freeze_vote(db, project_id, manual_winner_id=winner_id)
    db.execute("UPDATE projects SET vote_closed = 1 WHERE id = ?", (project_id,))
    db.commit()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    return jsonify(_vote_project_payload(db, row, owner=True))


@app.route("/api/projects/<int:project_id>/vote/reopen", methods=["POST"])
def reopen_vote(project_id):
    # [VOTE-DECISION] Réouverture owner-only : EXIGE une deadline redéfinie ou effacée
    # (§2.7) ; refuse une deadline déjà dépassée (400). Efface le gel, conserve les voix.
    db = get_db()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    if not row["vote_enabled"]:
        return jsonify({"error": "pas un vote"}), 400
    data = request.get_json(silent=True) or {}
    new_deadline = _clean_vote_deadline(data.get("vote_deadline"))
    if new_deadline and _deadline_passed(new_deadline):
        return jsonify({"error": "la nouvelle deadline est déjà dépassée"}), 400
    db.execute(
        "UPDATE projects SET vote_closed = 0, vote_winner_id = NULL, vote_winner_ids = '', vote_deadline = ? WHERE id = ?",
        (new_deadline, project_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    return jsonify(_vote_project_payload(db, row, owner=True))


@app.route("/api/projects/<int:project_id>/vote/reset", methods=["POST"])
def reset_vote(project_id):
    # [VOTE-RESET] Remise à zéro owner-only : supprime TOUTES les voix + efface le gel +
    # rouvre. Même garde que reopen : deadline redéfinie/effacée (400 si dépassée). La
    # config (enabled/mode) et les mémos ne sont PAS touchés.
    db = get_db()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    if not row["vote_enabled"]:
        return jsonify({"error": "pas un vote"}), 400
    data = request.get_json(silent=True) or {}
    new_deadline = _clean_vote_deadline(data.get("vote_deadline"))
    if new_deadline and _deadline_passed(new_deadline):
        return jsonify({"error": "la nouvelle deadline est déjà dépassée"}), 400
    db.execute("DELETE FROM memo_votes WHERE project_id = ?", (project_id,))
    db.execute(
        "UPDATE projects SET vote_closed = 0, vote_winner_id = NULL, vote_winner_ids = '', vote_deadline = ? WHERE id = ?",
        (new_deadline, project_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    return jsonify(_vote_project_payload(db, row, owner=True))


def _do_named_vote(db, vid, memo, voter, is_owner):
    """[VOTE-GROUPS] Voter dans un vote NOMMÉ. `memo` = ligne {id, project_id}. Renvoie une
    réponse Flask (payload du vote) ou une erreur 400/409. Scope + option revalidés serveur."""
    try:
        vid = int(vid)
    except (TypeError, ValueError):
        return jsonify({"error": "pas une option de vote"}), 400
    vote = _vote_row(db, vid)
    if not vote:
        return jsonify({"error": "pas une option de vote"}), 400
    if memo["id"] not in set(_vote_option_ids(db, vid, live_only=False)):
        return jsonify({"error": "pas une option de vote"}), 400
    if memo["id"] not in _vote_scope_memo_ids(db, vote["project_id"]):
        return jsonify({"error": "pas une option de vote"}), 400
    if _ensure_named_snapshot(db, vote):
        db.commit()
        vote = _vote_row(db, vid)
    if _named_vote_is_closed(vote):
        return jsonify({"error": "vote clos"}), 409
    _cast_named_vote(db, vote, memo["id"], voter)
    db.commit()
    return jsonify({"vote_id": vid, "project_id": vote["project_id"],
                    "vote": _named_vote_payload(db, vote, voter, _owner_name(db), is_owner)})


@app.route("/api/memos/<int:memo_id>/vote", methods=["POST"])
def vote_memo(memo_id):
    # [VOTE-DECISION/VOTE-GROUPS] Voter (owner, voter = ''). {vote_id} → vote nommé ;
    # absent/null = vote du DOSSIER (compat V1/V2). 400 pas-option, 409 clos.
    db = get_db()
    data = request.get_json(silent=True) or {}
    memo = db.execute(
        "SELECT id, project_id, vote_excluded FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''",
        (memo_id,),
    ).fetchone()
    if not memo or not memo["project_id"]:
        return jsonify({"error": "pas une option de vote"}), 400
    vid = data.get("vote_id")
    if vid not in (None, "", 0):  # [VOTE-GROUPS] vote nommé (vote_excluded ne s'y applique pas)
        return _do_named_vote(db, vid, memo, "", is_owner=True)
    if _row_get(memo, "vote_excluded", 0):
        return jsonify({"error": "pas une option de vote"}), 400  # [VOTE-EXCLUDE]
    proj = db.execute("SELECT * FROM projects WHERE id = ?", (memo["project_id"],)).fetchone()
    if not proj or not proj["vote_enabled"]:
        return jsonify({"error": "pas une option de vote"}), 400
    if _ensure_vote_snapshot(db, proj):
        db.commit()
        proj = db.execute("SELECT * FROM projects WHERE id = ?", (memo["project_id"],)).fetchone()
    if _vote_is_closed(proj):
        return jsonify({"error": "vote clos"}), 409
    _cast_vote(db, proj["id"], memo_id, "", _clean_vote_mode(proj["vote_mode"]))  # [VOTE-MULTI]
    db.commit()
    pv = _vote_project_payload(db, proj, owner=True)
    return jsonify({"project_id": proj["id"], "vote": pv,
                    "options": _vote_options_payload(db, proj["id"], "", _owner_name(db), pv)})


@app.route("/api/memos/<int:memo_id>/heart", methods=["POST"])
def heart_memo(memo_id):
    # [FESTIVAL-VOTE] Coup de cœur ❤️ (owner, voter = ''). Toggle ; contrôle serveur du
    # chevauchement de créneau dans le dossier RACINE → 409 {conflict} sans `replace`, sinon
    # retire l'ancien et pose le nouveau. Générique : marche pour tout mémo à créneau.
    db = get_db()
    data = request.get_json(silent=True) or {}
    memo = db.execute(
        "SELECT * FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''", (memo_id,)
    ).fetchone()
    if not memo:
        return jsonify({"error": "not found"}), 404
    kind, payload = _toggle_heart(db, memo, "", bool(data.get("replace")))
    if kind == "conflict":
        return jsonify({"error": "créneau en conflit", "conflict": payload}), 409
    db.commit()
    return jsonify(_heart_result(db, memo_id, "", _owner_name(db)))


@app.route("/api/projects/<int:project_id>/festival-results", methods=["GET"])
def festival_results(project_id):
    # [FESTIVAL-VOTE] Écran Résultats (owner). Agrège racine + descendants.
    db = get_db()
    proj = db.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not proj:
        return jsonify({"error": "not found"}), 404
    scope = _project_descendants(db, project_id)
    return jsonify(_festival_results(db, project_id, scope))


# ─────────────────── [VOTE-GROUPS] routes votes nommés (owner, derrière Authelia) ───────────────────

def _create_named_vote(db, project_id, data, created_by):
    """Crée un vote nommé + ses options. Renvoie (payload, status). created_by = '' (owner) ou
    « Nom <email> » (invité). Revalide nom (unique/dossier), ≥1 option dans le périmètre."""
    name = _clean_vote_name(data.get("name"))
    if not name:
        return {"error": "nom requis"}, 400
    if _vote_name_exists(db, project_id, name):
        return {"error": "un vote porte déjà ce nom dans ce dossier"}, 409
    scope = _vote_scope_memo_ids(db, project_id)
    valid, seen = [], set()
    for m in (data.get("memo_ids") or []):
        try:
            mid = int(m)
        except (TypeError, ValueError):
            continue
        if mid in scope and mid not in seen:
            seen.add(mid)
            valid.append(mid)
    if not valid:
        return {"error": "au moins une option requise"}, 400
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO votes (project_id, name, vote_mode, vote_deadline, vote_closed, vote_winner_ids, created_by, created_at, event_date) "
        "VALUES (?, ?, ?, ?, 0, '', ?, ?, ?)",
        (project_id, name, _clean_vote_mode(data.get("vote_mode")), _clean_vote_deadline(data.get("vote_deadline")), created_by, now,
         _clean_vote_deadline(data.get("event_date"))),  # [VOTE-V1.1]
    )
    vid = cur.lastrowid
    _set_vote_options(db, vid, project_id, valid)
    db.commit()
    return None, vid


def _update_named_vote(db, vote, data):
    """Applique un PUT à un vote nommé (nom/mode/deadline/options). Renvoie (err, status) ou (None, None)."""
    vid = vote["id"]
    if "name" in data:
        name = _clean_vote_name(data.get("name"))
        if not name:
            return {"error": "nom requis"}, 400
        if _vote_name_exists(db, vote["project_id"], name, exclude_vid=vid):
            return {"error": "un vote porte déjà ce nom dans ce dossier"}, 409
        db.execute("UPDATE votes SET name = ? WHERE id = ?", (name, vid))
    if "vote_mode" in data:
        old_mode = _clean_vote_mode(vote["vote_mode"])
        new_mode = _clean_vote_mode(data.get("vote_mode"))
        db.execute("UPDATE votes SET vote_mode = ? WHERE id = ?", (new_mode, vid))
        if old_mode == "multi" and new_mode == "single":
            _collapse_named_to_single(db, vid)  # purge « plus récente gagne »
    if "vote_deadline" in data:
        db.execute("UPDATE votes SET vote_deadline = ? WHERE id = ?", (_clean_vote_deadline(data.get("vote_deadline")), vid))
    if "event_date" in data:  # [VOTE-V1.1]
        db.execute("UPDATE votes SET event_date = ? WHERE id = ?", (_clean_vote_deadline(data.get("event_date")), vid))
    if "memo_ids" in data:
        valid = _set_vote_options(db, vid, vote["project_id"], data.get("memo_ids"))
        if not valid:
            return {"error": "au moins une option requise"}, 400
    db.commit()
    return None, None


@app.route("/api/projects/<int:project_id>/votes", methods=["POST"])
def create_project_vote(project_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone():
        return jsonify({"error": "not found"}), 404
    err, res = _create_named_vote(db, project_id, request.get_json(silent=True) or {}, "")
    if err:
        return jsonify(err), res
    return jsonify(_named_vote_payload(db, _vote_row(db, res), "", _owner_name(db), True)), 201


@app.route("/api/votes/<int:vid>", methods=["PUT"])
def put_named_vote(vid):
    db = get_db()
    vote = _vote_row(db, vid)
    if not vote:
        return jsonify({"error": "not found"}), 404
    err, status = _update_named_vote(db, vote, request.get_json(silent=True) or {})
    if err:
        return jsonify(err), status
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), "", _owner_name(db), True))


@app.route("/api/votes/<int:vid>/close", methods=["POST"])
def close_named_vote(vid):
    db = get_db()
    vote = _vote_row(db, vid)
    if not vote:
        return jsonify({"error": "not found"}), 404
    _freeze_named_vote(db, vid)
    db.execute("UPDATE votes SET vote_closed = 1 WHERE id = ?", (vid,))
    db.commit()
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), "", _owner_name(db), True))


@app.route("/api/votes/<int:vid>/reopen", methods=["POST"])
def reopen_named_vote(vid):
    db = get_db()
    vote = _vote_row(db, vid)
    if not vote:
        return jsonify({"error": "not found"}), 404
    new_deadline = _clean_vote_deadline((request.get_json(silent=True) or {}).get("vote_deadline"))
    if new_deadline and _deadline_passed(new_deadline):
        return jsonify({"error": "la nouvelle deadline est déjà dépassée"}), 400
    db.execute("UPDATE votes SET vote_closed = 0, vote_winner_ids = '', vote_deadline = ? WHERE id = ?", (new_deadline, vid))
    db.commit()
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), "", _owner_name(db), True))


@app.route("/api/votes/<int:vid>/reset", methods=["POST"])
def reset_named_vote(vid):
    db = get_db()
    vote = _vote_row(db, vid)
    if not vote:
        return jsonify({"error": "not found"}), 404
    new_deadline = _clean_vote_deadline((request.get_json(silent=True) or {}).get("vote_deadline"))
    if new_deadline and _deadline_passed(new_deadline):
        return jsonify({"error": "la nouvelle deadline est déjà dépassée"}), 400
    db.execute("DELETE FROM memo_votes WHERE vote_id = ?", (vid,))
    db.execute("UPDATE votes SET vote_closed = 0, vote_winner_ids = '', vote_deadline = ? WHERE id = ?", (new_deadline, vid))
    db.commit()
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), "", _owner_name(db), True))


@app.route("/api/votes/<int:vid>", methods=["DELETE"])
def delete_named_vote_route(vid):
    db = get_db()
    if not _vote_row(db, vid):
        return jsonify({"error": "not found"}), 404
    _delete_named_vote(db, vid)  # supprime vote + options + voix ; AUCUN mémo supprimé
    db.commit()
    return "", 204


@app.route("/api/projects/<int:project_id>", methods=["DELETE"])
def delete_project(project_id):
    db = get_db()
    # [FESTIVAL-VOTE] ❤️ purgés : ceux des mémos du dossier (avant de les détacher) ET ceux
    # portés par ce dossier comme racine (project_id = racine).
    db.execute("DELETE FROM memo_hearts WHERE memo_id IN (SELECT id FROM memos WHERE project_id = ?)", (project_id,))
    db.execute("DELETE FROM memo_hearts WHERE project_id = ?", (project_id,))
    db.execute("UPDATE memos SET project_id = NULL WHERE project_id = ?", (project_id,))
    db.execute("UPDATE projects SET parent_id = NULL WHERE parent_id = ?", (project_id,))
    db.execute("DELETE FROM memo_votes WHERE project_id = ?", (project_id,))  # [VOTE-DECISION] dossier + nommés (porteur)
    # [VOTE-GROUPS] votes nommés du dossier + leurs options (leurs voix parties ci-dessus)
    db.execute("DELETE FROM vote_options WHERE vote_id IN (SELECT id FROM votes WHERE project_id = ?)", (project_id,))
    db.execute("DELETE FROM votes WHERE project_id = ?", (project_id,))
    db.execute("DELETE FROM favorites WHERE kind = 'project' AND ref = ?", (str(project_id),))  # [FAVORITES] purge en cascade
    # [LINK-REFS] v28 : les relations portées par ce dossier partent avec lui (pas d'orphelin).
    db.execute("DELETE FROM link_refs WHERE kind = 'project' AND target_id = ?", (project_id,))
    # [FOLDER-ATTACHMENTS] purge en cascade des fichiers du dossier (binaires + lignes).
    for a in db.execute("SELECT filename FROM attachments WHERE project_id = ?", (project_id,)).fetchall():
        _delete_attachment_file(a["filename"])
    db.execute("DELETE FROM attachments WHERE project_id = ?", (project_id,))
    _pdf_forget(db, "project", project_id)   # [MEMO-PDF v2] PDF owner + invités du dossier
    db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    _purge_shares_for(db, "project", project_id)   # [CASCADE-SHARES] partages ET leurs invités
    db.commit()
    return "", 204


@app.route("/api/projects/reorder", methods=["POST"])
def reorder_projects():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    db = get_db()
    for pos, pid in enumerate(ids):
        db.execute("UPDATE projects SET position=? WHERE id=?", (pos, pid))
    db.commit()
    return jsonify({"ok": True})


def _valid_project_id(db, project_id):
    if project_id in (None, "", 0):
        return None
    row = db.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
    return row["id"] if row else None


# ─────────────────────────── [VOTE-DECISION] vote helpers ───────────────────────────
# Dossier en mode vote (V1 « choisir un »). État clos DÉRIVÉ à chaque lecture ; gagnant
# figé PARESSEUSEMENT (snapshot) à la 1re lecture constatant open→closed. Aucun cron.

VOTE_DEADLINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")


def _clean_vote_deadline(value):
    """ISO local 'YYYY-MM-DDTHH:mm' (interprété Europe/Paris) ou '' — jamais de HTML."""
    v = str(value or "").strip()
    if not v:
        return ""
    # tolère les secondes que renvoient certains <input type=datetime-local>
    if len(v) == 19 and v[16] == ":":
        v = v[:16]
    return v if VOTE_DEADLINE_RE.match(v) else ""


def _clean_vote_mode(value):
    return "multi" if str(value or "").strip() == "multi" else "single"


def _deadline_passed(deadline):
    """La deadline (ISO local sans TZ = Europe/Paris, fuseau de l'app) est-elle dépassée ?"""
    d = str(deadline or "").strip()
    if not d:
        return False
    try:
        dt = datetime.fromisoformat(d)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_APP_TZ)
    return datetime.now(timezone.utc) > dt


def _vote_is_closed(row):
    return bool(row["vote_closed"]) or _deadline_passed(row["vote_deadline"])


def _voter_email(voter):
    """Partie e-mail d'un voter « Nom <email> » (identifiant STABLE, survit au renommage).
    '' pour le propriétaire (voter vide). Sert le match des cascades (§3.1)."""
    m = re.search(r"<([^<>]+)>\s*$", str(voter or ""))
    return (m.group(1).strip().lower() if m else "")


def _voter_key(voter):
    """Clé d'identité d'un voter : '' = owner, sinon e-mail (repli chaîne minuscule)."""
    v = str(voter or "").strip()
    if not v:
        return ""
    return _voter_email(v) or v.lower()


def _vote_display_name(voter, owner_name):
    """Nom AFFICHABLE d'un voter — jamais l'e-mail brut (owner-only, invariant 5)."""
    v = str(voter or "").strip()
    if not v:
        return owner_name
    m = re.match(r"^(.*?)\s*<[^<>]+>\s*$", v)
    name = (m.group(1).strip() if m else v)
    return name or owner_name


def _compute_winners(db, project_id):
    """(winner_id | None, [winner_ids]) selon les voix courantes. Options = mémos enfants
    DIRECTS non corbeille. Ex æquo → winner_id None, winner_ids = tous les mémos de tête.
    Zéro voix → (None, [])."""
    rows = db.execute(
        "SELECT v.memo_id AS mid, COUNT(*) AS n FROM memo_votes v "
        "JOIN memos m ON m.id = v.memo_id "
        "WHERE v.project_id = ? AND v.vote_id IS NULL AND m.project_id = ? AND COALESCE(m.deleted_at, '') = '' "  # [VOTE-GROUPS] vote-dossier seul
        "AND COALESCE(m.vote_excluded, 0) = 0 "  # [VOTE-EXCLUDE] un mémo exclu n'est jamais gagnant
        "GROUP BY v.memo_id",
        (project_id, project_id),
    ).fetchall()
    if not rows:
        return None, []
    top = max(r["n"] for r in rows)
    winners = sorted(r["mid"] for r in rows if r["n"] == top)
    if not winners:
        return None, []
    if len(winners) == 1:
        return winners[0], winners
    return None, winners


def _freeze_vote(db, project_id, manual_winner_id=None):
    """Écrit le snapshot du gagnant. manual_winner_id = arbitrage owner d'un ex æquo
    (§9.a) : n'est retenu que s'il fait partie des mémos de tête. Idempotent au niveau
    appelant (n'appeler que si pas déjà figé, sauf clôture manuelle)."""
    winner_id, winner_ids = _compute_winners(db, project_id)
    if manual_winner_id is not None and manual_winner_id in winner_ids:
        winner_id, winner_ids = manual_winner_id, [manual_winner_id]
    db.execute(
        "UPDATE projects SET vote_winner_id = ?, vote_winner_ids = ? WHERE id = ?",
        (winner_id, json.dumps(winner_ids), project_id),
    )
    return winner_id, winner_ids


def _ensure_vote_snapshot(db, row):
    """Gel PARESSEUX : si le vote est passé open→closed PAR DEADLINE et jamais figé
    (vote_winner_ids == ''), fige maintenant. Renvoie True si une écriture a eu lieu
    (l'appelant doit committer). Idempotent : ne refige jamais un gel existant."""
    if not row["vote_enabled"]:
        return False
    if row["vote_closed"]:
        return False  # clôture manuelle : déjà figée à la clôture
    if (row["vote_winner_ids"] or "") != "":
        return False  # déjà figé
    if not _deadline_passed(row["vote_deadline"]):
        return False
    _freeze_vote(db, row["id"])
    return True


def _vote_project_payload(db, row, owner=False):
    """Payload vote d'un dossier (résolu à la lecture). Suppose le snapshot déjà assuré."""
    if not row["vote_enabled"]:
        return {"vote_enabled": False}
    closed = _vote_is_closed(row)
    state = "closed" if closed else "open"
    winner_id, winner_ids = None, []
    if closed:
        wr = db.execute(
            "SELECT vote_winner_id, vote_winner_ids FROM projects WHERE id = ?",
            (row["id"],),
        ).fetchone()
        winner_id = wr["vote_winner_id"]
        try:
            winner_ids = json.loads(wr["vote_winner_ids"]) if (wr["vote_winner_ids"] or "") else []
        except Exception:
            winner_ids = []
    out = {
        "vote_enabled": True,
        "vote_mode": row["vote_mode"] or "single",
        "vote_deadline": row["vote_deadline"] or "",
        "vote_state": state,
        "vote_winner_id": winner_id,
        "vote_winner_ids": winner_ids,
    }
    if owner:
        out["vote_closed"] = bool(row["vote_closed"])
    return out


def _vote_voters_map(db, project_id):
    out = {}
    for r in db.execute(
        "SELECT memo_id, voter FROM memo_votes WHERE project_id = ? AND vote_id IS NULL",  # [VOTE-GROUPS] dossier
        (project_id,),
    ).fetchall():
        out.setdefault(r["memo_id"], []).append(r["voter"])
    return out


def _memo_vote_fields(voters, me, owner_name, pv, memo_id):
    """Champs vote d'un mémo-option pour l'appelant `me` (voter, '' = owner)."""
    mine_key = _voter_key(me) if me is not None else "\x00none"
    return {
        "vote_count": len(voters),
        "vote_voters": [_vote_display_name(v, owner_name) for v in voters],
        "vote_mine": any(_voter_key(v) == mine_key for v in voters),
        "is_winner": pv["vote_state"] == "closed"
        and (memo_id == pv["vote_winner_id"] or memo_id in pv["vote_winner_ids"]),
    }


def _find_vote(db, project_id, voter):
    """Voix existante de `voter` dans le dossier (match par e-mail → robuste au renommage)."""
    key = _voter_key(voter)
    for r in db.execute(
        "SELECT id, memo_id, voter FROM memo_votes WHERE project_id = ? AND vote_id IS NULL",  # [VOTE-GROUPS] dossier
        (project_id,),
    ).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _find_vote_for_memo(db, project_id, memo_id, voter):
    """Voix de `voter` sur CE mémo précis (match par e-mail). [VOTE-MULTI]"""
    key = _voter_key(voter)
    for r in db.execute(
        "SELECT id, voter FROM memo_votes WHERE project_id = ? AND memo_id = ? AND vote_id IS NULL",  # [VOTE-GROUPS] dossier
        (project_id, memo_id),
    ).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _cast_vote(db, project_id, memo_id, voter, mode="single"):
    """single : toggle (re-cliquer sa voix = retirer) / retarget (voter un autre = déplacer
    la voix unique). multi : toggle par (voter, mémo) — voter un 2ᵉ mémo n'écrase pas le 1ᵉʳ,
    re-cliquer retire cette voix-là seulement. [VOTE-MULTI]"""
    now = datetime.now(timezone.utc).isoformat()
    if mode == "multi":
        existing = _find_vote_for_memo(db, project_id, memo_id, voter)
        if existing:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (existing["id"],))
        else:
            db.execute(
                "INSERT INTO memo_votes (project_id, memo_id, voter, created_at) VALUES (?, ?, ?, ?)",
                (project_id, memo_id, voter, now),
            )
        return
    existing = _find_vote(db, project_id, voter)
    if existing:
        if existing["memo_id"] == memo_id:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (existing["id"],))
        else:
            db.execute(
                "UPDATE memo_votes SET memo_id = ?, voter = ?, created_at = ? WHERE id = ?",
                (memo_id, voter, now, existing["id"]),
            )
    else:
        db.execute(
            "INSERT INTO memo_votes (project_id, memo_id, voter, created_at) VALUES (?, ?, ?, ?)",
            (project_id, memo_id, voter, now),
        )


def _collapse_votes_to_single(db, project_id):
    """[VOTE-MULTI] Bascule multi→single : chaque votant ne garde que sa voix LA PLUS
    RÉCENTE (created_at), les autres sont supprimées (réutilise « plus récente gagne » §7)."""
    seen = set()
    for r in db.execute(
        "SELECT id, voter FROM memo_votes WHERE project_id = ? AND vote_id IS NULL "  # [VOTE-GROUPS] dossier
        "ORDER BY created_at DESC, id DESC",
        (project_id,),
    ).fetchall():
        k = _voter_key(r["voter"])
        if k in seen:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (r["id"],))
        else:
            seen.add(k)


def _vote_options_payload(db, project_id, me, owner_name, pv):
    """Liste [{memo_id, vote_count, vote_voters, vote_mine, is_winner}] des options d'un
    dossier au vote — renvoyée au client après un vote pour patcher l'UI sans recharger."""
    vmap = _vote_voters_map(db, project_id)
    opts = []
    for r in db.execute(
        "SELECT id FROM memos WHERE project_id = ? AND COALESCE(deleted_at, '') = '' "
        "AND COALESCE(vote_excluded, 0) = 0 ORDER BY position, id",  # [VOTE-EXCLUDE]
        (project_id,),
    ).fetchall():
        voters = vmap.get(r["id"], [])
        opts.append({"memo_id": r["id"], **_memo_vote_fields(voters, me, owner_name, pv, r["id"])})
    return opts


def _purge_shares_for(conn, kind, target_id):
    """Supprime les partages qui visent CETTE cible, ET tout ce qui pendait à leurs invités.

    [CASCADE-SHARES] Constat de la passe Cowork (8/08) : supprimer un dossier ou purger un mémo
    effaçait bien les `shares`, mais laissait leurs `share_guests` derrière — invisibles de l'API,
    donc insupprimables autrement qu'en SQL. Dix rangées s'étaient accumulées depuis des mois.
    Les trois portes (suppression de dossier, purge d'un mémo, purge automatique de la corbeille)
    passent maintenant par ici. Même doctrine que la cascade de `DELETE /api/guests` (V27.31.212) :
    on nettoie à la source plutôt que d'apprendre à vivre avec des orphelins.

    Les `guest_hubs` ne sont PAS touchés : un hub appartient à une PERSONNE (son lien, son code),
    pas à un partage — la personne peut avoir d'autres accès, et lui recréer un hub lui changerait
    son lien. Un hub sans accès est inerte."""
    rows = conn.execute(
        "SELECT id FROM share_guests WHERE share_id IN "
        "(SELECT id FROM shares WHERE kind = ? AND target_id = ?)", (kind, target_id),
    ).fetchall()
    for g in rows:
        conn.execute("DELETE FROM guest_roles WHERE guest_id = ?", (g[0],))
        conn.execute("DELETE FROM role_requests WHERE guest_id = ?", (g[0],))
        # [T4] Le journal d'un invité disparu n'a plus de sens : ses lignes s'afficheraient
        # « (invité retiré) » et encombreraient la file d'actes de l'owner.
        conn.execute("DELETE FROM admin_actions WHERE target_guest_id = ? OR actor_guest_id = ?", (g[0], g[0]))
    conn.execute(
        "DELETE FROM share_guests WHERE share_id IN "
        "(SELECT id FROM shares WHERE kind = ? AND target_id = ?)", (kind, target_id),
    )
    for sh in conn.execute("SELECT id FROM shares WHERE kind = ? AND target_id = ?", (kind, target_id)).fetchall():
        _pdf_forget(conn, share_id=sh[0])   # [MEMO-PDF v2] PDF invités du partage
    conn.execute("DELETE FROM shares WHERE kind = ? AND target_id = ?", (kind, target_id))


def _share_scope_project_ids(db, share):
    """Dossiers couverts par un partage (pour scoper les cascades de voix)."""
    if share["kind"] == "project":
        return _project_descendants(db, share["target_id"])
    row = db.execute(
        "SELECT project_id FROM memos WHERE id = ?", (share["target_id"],)
    ).fetchone()
    return [row["project_id"]] if row and row["project_id"] else []


def _delete_votes_for_email(db, email, project_ids):
    """Supprime les voix d'un e-mail (match STABLE §3.1), restreintes à `project_ids`
    (None = tous). Utilisé quand un invité perd un accès (retrait/refus/suppression)."""
    email = (email or "").strip().lower()
    if not email:
        return
    if project_ids is None:
        rows = db.execute("SELECT id, voter FROM memo_votes").fetchall()
    else:
        if not project_ids:
            return
        ph = ",".join("?" * len(project_ids))
        rows = db.execute(
            f"SELECT id, voter FROM memo_votes WHERE project_id IN ({ph})",
            list(project_ids),
        ).fetchall()
    for r in rows:
        if _voter_email(r["voter"]) == email:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (r["id"],))


# ───────────────────────── [FESTIVAL-VOTE] coups de cœur ❤️ ─────────────────────────
# « Incontournable » nominatif sur un passage. Règle dure (SERVEUR) : une même personne ne
# peut avoir deux ❤️ dont les créneaux se CHEVAUCHENT (on n'est pas à deux concerts à la
# fois), à l'échelle du dossier RACINE (Glenmor vs Gwernig = même festival → conflit).
# Non exporté (donnée d'atelier, précédent memo_votes).

def _project_root(db, project_id):
    """Remonte au dossier RACINE (parent_id NULL) via les parents. Anti-cycle. None si pas de dossier."""
    if not project_id:
        return None
    seen = set()
    pid = project_id
    while pid is not None and pid not in seen:
        seen.add(pid)
        row = db.execute("SELECT parent_id FROM projects WHERE id = ?", (pid,)).fetchone()
        if not row:
            return None
        if row["parent_id"] is None:
            return pid
        pid = row["parent_id"]
    return pid


def _slot_minutes(due_date, due_time, end_time):
    """Créneau ABSOLU en minutes (datetime réel), ou None si pas de créneau.

    [FESTIVAL-DATES] Les mémos portent désormais leur VRAIE date calendaire (un passage
    d'après-minuit est daté au lendemain — RILÈS = lundi 2026-07-20 00:30). Donc PLUS de
    « début < 12:00 → +24h » : `due_date` gère déjà le passage au jour suivant. On garde
    seulement « fin ≤ début → fin +1440 » (heure de fin après minuit, relative au début —
    ex. NICK CAVE 22:00 → 00:30). Sans `end_time` → durée par défaut 60 min. La date est
    repliée en minutes absolues (`toordinal()*1440`) → chevauchement = datetimes absolus.

    Exemples :
      KATY PERRY jeu 22:30→00:00 : début 1350, fin 1440 (00:00 ≤ 1350 → +1440).
      NICK CAVE ven 22:00→00:30  : début 1320, fin 30 → 30 ≤ 1320 → 1470 (durée 150).
      RILÈS lun 00:30→02:00      : début 30, fin 120 (base LUNDI) ; TOMORA dim 23:10→00:25 :
      début 1390, fin 1465 (base DIMANCHE) → pas de conflit (jours réels différents).
      VALD sam 00:35→01:35 vs JETLAG sam 01:00→03:00 (même date réelle) → conflit.
    """
    if not due_date or not due_time:
        return None
    dt = _clean_due_time(due_time)
    if not dt:
        return None
    try:
        d = datetime.strptime(due_date, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    base = d.toordinal() * 1440
    start = int(dt[:2]) * 60 + int(dt[3:5])
    et = _clean_due_time(end_time)
    if et:
        end = int(et[:2]) * 60 + int(et[3:5])
        if end <= start:  # fin après minuit, relative au début (ex. 22:00 → 00:30)
            end += 1440
    else:
        end = start + 60
    return (base + start, base + end)


def _voter_hearts_in_root(db, root_id, voter):
    """❤️ du votant (match e-mail stable) dans le dossier RACINE, avec le créneau du mémo."""
    key = _voter_key(voter)
    out = []
    for r in db.execute(
        "SELECT h.id AS hid, h.memo_id AS memo_id, h.voter AS voter, "
        "m.due_date AS due_date, m.due_time AS due_time, m.end_time AS end_time, "
        "m.title AS title, m.content AS content, m.location AS location, m.project_id AS project_id "
        "FROM memo_hearts h JOIN memos m ON m.id = h.memo_id "
        "WHERE h.project_id = ? AND COALESCE(m.deleted_at, '') = ''",
        (root_id,),
    ).fetchall():
        if _voter_key(r["voter"]) == key:
            out.append(r)
    return out


def _find_heart(db, memo_id, voter):
    """❤️ existant du votant sur CE mémo (match par e-mail → robuste au renommage)."""
    key = _voter_key(voter)
    for r in db.execute(
        "SELECT id, voter FROM memo_hearts WHERE memo_id = ?", (memo_id,)
    ).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _heart_conflict_payload(db, hrow):
    """{memo_id, artist, scene, day, start, end} d'un ❤️ en conflit (pour le 409 + l'UI)."""
    scene = ""
    if hrow["project_id"]:
        p = db.execute("SELECT name FROM projects WHERE id = ?", (hrow["project_id"],)).fetchone()
        scene = p["name"] if p else ""
    return {
        "memo_id": hrow["memo_id"],
        "artist": (hrow["title"] or _text_excerpt(hrow["content"], 60) or ""),
        "scene": scene,
        "day": hrow["due_date"] or "",
        "start": hrow["due_time"] or "",
        "end": _row_get(hrow, "end_time") or "",
    }


def _toggle_heart(db, memo, voter, replace=False):
    """Toggle ❤️ (re-cliquer = retirer). Sinon contrôle de chevauchement contre les ❤️ du
    même votant dans le dossier RACINE. Conflit → si `replace` retire l'ancien et pose le
    nouveau (atomique) ; sinon renvoie ('conflict', payload). Renvoie ('removed'|'added', None)."""
    root = _project_root(db, memo["project_id"]) if memo["project_id"] else None
    existing = _find_heart(db, memo["id"], voter)
    if existing:
        db.execute("DELETE FROM memo_hearts WHERE id = ?", (existing["id"],))
        return ("removed", None)
    slot = _slot_minutes(memo["due_date"], memo["due_time"], _row_get(memo, "end_time"))
    conflict = None
    if slot and root:
        for h in _voter_hearts_in_root(db, root, voter):
            if h["memo_id"] == memo["id"]:
                continue
            hslot = _slot_minutes(h["due_date"], h["due_time"], _row_get(h, "end_time"))
            if hslot and slot[0] < hslot[1] and hslot[0] < slot[1]:
                conflict = h
                break
    if conflict is not None:
        if not replace:
            return ("conflict", _heart_conflict_payload(db, conflict))
        db.execute("DELETE FROM memo_hearts WHERE id = ?", (conflict["hid"],))
    db.execute(
        "INSERT INTO memo_hearts (project_id, memo_id, voter, created_at) VALUES (?, ?, ?, ?)",
        (root or 0, memo["id"], voter, datetime.now(timezone.utc).isoformat()),
    )
    return ("added", None)


def _heart_fields(voters, me, owner_name):
    """Champs ❤️ d'un mémo pour l'appelant `me` (voter, '' = owner). voters = liste brute."""
    mine_key = _voter_key(me) if me is not None else "\x00none"
    return {
        "hearts_count": len(voters),
        "heart_voters": [_vote_display_name(v, owner_name) for v in voters],
        "hearts_mine": any(_voter_key(v) == mine_key for v in voters),
    }


def _hearts_map(db, memo_ids=None):
    """{memo_id: [voter, ...]} des ❤️ (tous, ou restreints à memo_ids)."""
    if memo_ids is None:
        rows = db.execute("SELECT memo_id, voter FROM memo_hearts").fetchall()
    else:
        if not memo_ids:
            return {}
        ph = ",".join("?" * len(memo_ids))
        rows = db.execute(
            f"SELECT memo_id, voter FROM memo_hearts WHERE memo_id IN ({ph})", list(memo_ids)
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r["memo_id"], []).append(r["voter"])
    return out


def _heart_result(db, memo_id, me, owner_name):
    """Payload renvoyé après un toggle ❤️ : compteur + ma voix + votants (noms affichables)."""
    voters = [r["voter"] for r in db.execute(
        "SELECT voter FROM memo_hearts WHERE memo_id = ?", (memo_id,)
    ).fetchall()]
    return _heart_fields(voters, me, owner_name)


def _delete_hearts_for_email(db, email, project_ids):
    """Miroir de `_delete_votes_for_email` : retire les ❤️ d'un e-mail (match STABLE),
    restreints à `project_ids` (racines ; None = tous). Utilisé quand un invité perd un accès."""
    email = (email or "").strip().lower()
    if not email:
        return
    if project_ids is None:
        rows = db.execute("SELECT id, voter FROM memo_hearts").fetchall()
    else:
        if not project_ids:
            return
        ph = ",".join("?" * len(project_ids))
        rows = db.execute(
            f"SELECT id, voter FROM memo_hearts WHERE project_id IN ({ph})", list(project_ids)
        ).fetchall()
    for r in rows:
        if _voter_email(r["voter"]) == email:
            db.execute("DELETE FROM memo_hearts WHERE id = ?", (r["id"],))


def _festival_results(db, project_id, scope_pids):
    """Agrégat Résultats d'un dossier festival : passages (mémos à créneau) du périmètre
    `scope_pids` avec leurs ❤️ (noms) et le total de voix « Envies » (votes nommés).
    scene = nom du sous-dossier porteur. Trié (❤️ desc, votes desc)."""
    if not scope_pids:
        return {"passages": [], "voters": [], "total_voters": 0}
    ph = ",".join("?" * len(scope_pids))
    rows = db.execute(
        f"SELECT * FROM memos WHERE project_id IN ({ph}) AND COALESCE(deleted_at, '') = '' "
        "ORDER BY due_date, due_time, position, id",
        list(scope_pids),
    ).fetchall()
    memo_ids = [r["id"] for r in rows]
    hmap = _hearts_map(db, memo_ids)
    # Voix « Envies » : voix des votes NOMMÉS (vote_id NON NULL) sur ces mémos — on collecte les
    # VOTANTS (pour le planning « Par ami »), pas seulement le compte. [FESTIVAL-PLANNINGS]
    vvoters = {}
    if memo_ids:
        mph = ",".join("?" * len(memo_ids))
        for r in db.execute(
            f"SELECT memo_id, voter FROM memo_votes "
            f"WHERE memo_id IN ({mph}) AND vote_id IS NOT NULL",
            memo_ids,
        ).fetchall():
            vvoters.setdefault(r["memo_id"], []).append(r["voter"])
    pnames = {
        p["id"]: p["name"]
        for p in db.execute(f"SELECT id, name FROM projects WHERE id IN ({ph})", list(scope_pids)).fetchall()
    }
    owner_name = _owner_name(db)
    all_voters = set()
    passages = []
    for r in rows:
        if not (r["due_date"] and r["due_time"]):
            continue  # un passage a un créneau (générique, pas de flag festival en dur)
        voters = hmap.get(r["id"], [])
        for v in voters:
            all_voters.add(_voter_key(v))
        wvoters = vvoters.get(r["id"], [])  # votants « Envies » (noms anonymisés comme les ❤️)
        passages.append({
            "memo_id": r["id"],
            "project_id": r["project_id"],  # [FESTIVAL-PLANNINGS] → pastille couleur scène (front)
            "title": r["title"] or _text_excerpt(r["content"], 60),
            "scene": pnames.get(r["project_id"], ""),
            "due_date": r["due_date"],
            "due_time": r["due_time"],
            "end_time": _row_get(r, "end_time"),
            "hearts": [_vote_display_name(v, owner_name) for v in voters],
            "votes": len(wvoters),
            "vote_voters": [_vote_display_name(v, owner_name) for v in wvoters],  # [FESTIVAL-PLANNINGS]
        })
    passages.sort(key=lambda p: (-len(p["hearts"]), -p["votes"], p["due_date"], p["due_time"]))
    voter_names = sorted({_vote_display_name(v, owner_name)
                          for vs in hmap.values() for v in vs})
    return {"passages": passages, "voters": voter_names, "total_voters": len(voter_names)}


# ───────────────────── [VOTE-GROUPS] V20.9 : votes NOMMÉS multiples par dossier ─────────────────────
# Un dossier porte N votes nommés (table `votes`), chacun sur un sous-ensemble EXPLICITE de
# ses mémos (dossier + descendants) via `vote_options`. Voix = memo_votes.vote_id NON NULL.
# Le vote-dossier V1/V2 (vote_id NULL) reste INCHANGÉ. Non exporté (D4).

VOTE_CREATE_VALUES = ("owner", "guests")


def _resolve_vote_create(db, project_id):
    """Permission de création héritable (modèle `_resolve_trip`) : le projet puis ses ancêtres,
    la 1re valeur non vide tranche. Défaut racine = 'guests' (les invités peuvent, D3)."""
    seen = set()
    pid = project_id
    while pid is not None and pid not in seen:
        seen.add(pid)
        row = db.execute("SELECT parent_id, vote_create FROM projects WHERE id = ?", (pid,)).fetchone()
        if not row:
            return "guests"
        v = (_row_get(row, "vote_create", "") or "").strip()
        if v in VOTE_CREATE_VALUES:
            return v
        pid = row["parent_id"]
    return "guests"


def _clean_vote_create(value):
    v = (str(value or "")).strip()
    return v if v in VOTE_CREATE_VALUES else ""


def _clean_vote_name(value):
    return re.sub(r"[<>]", "", str(value or "")).strip()[:80]


def _vote_scope_memo_ids(db, project_id):
    """Mémos éligibles comme options d'un vote de ce dossier : porteur + descendants, non corbeille."""
    ids = _project_descendants(db, project_id)
    ph = ",".join("?" * len(ids))
    return {
        r["id"] for r in db.execute(
            f"SELECT id FROM memos WHERE project_id IN ({ph}) AND COALESCE(deleted_at,'')=''", ids
        ).fetchall()
    }


def _vote_row(db, vid):
    return db.execute("SELECT * FROM votes WHERE id = ?", (vid,)).fetchone()


def _vote_option_ids(db, vid, live_only=True):
    if live_only:
        rows = db.execute(
            "SELECT o.memo_id AS memo_id FROM vote_options o JOIN memos m ON m.id = o.memo_id "
            "WHERE o.vote_id = ? AND COALESCE(m.deleted_at,'')='' ORDER BY m.position, m.id", (vid,)
        ).fetchall()
    else:
        rows = db.execute("SELECT memo_id FROM vote_options WHERE vote_id = ?", (vid,)).fetchall()
    return [r["memo_id"] for r in rows]


def _named_vote_is_closed(row):
    return bool(row["vote_closed"]) or _deadline_passed(row["vote_deadline"])


def _compute_named_winners(db, vid):
    """Mémos de tête d'un vote nommé (options vivantes du vote). Ex æquo inclus, zéro voix → []."""
    rows = db.execute(
        "SELECT v.memo_id AS mid, COUNT(*) AS n FROM memo_votes v "
        "JOIN vote_options o ON o.vote_id = v.vote_id AND o.memo_id = v.memo_id "
        "JOIN memos m ON m.id = v.memo_id "
        "WHERE v.vote_id = ? AND COALESCE(m.deleted_at,'')='' GROUP BY v.memo_id",
        (vid,),
    ).fetchall()
    if not rows:
        return []
    top = max(r["n"] for r in rows)
    return sorted(r["mid"] for r in rows if r["n"] == top)


def _freeze_named_vote(db, vid):
    winners = _compute_named_winners(db, vid)
    db.execute("UPDATE votes SET vote_winner_ids = ? WHERE id = ?", (json.dumps(winners), vid))
    # [VOTE-V1.1] planifie le gagnant à la clôture SI date d'événement posée ET gagnant UNIQUE.
    # Ex æquo → aucun write (pas deux mémos sur le même créneau ; l'owner départage puis re-clôt).
    # Le write ÉCRASE due_date/due_time du gagnant (objet même du vote-créneau). Même site que
    # le snapshot → vaut pour la clôture manuelle ET par deadline (_ensure_named_snapshot).
    if len(winners) == 1:
        row = db.execute("SELECT event_date FROM votes WHERE id = ?", (vid,)).fetchone()
        ev = _clean_vote_deadline(_row_get(row, "event_date", "")) if row else ""
        if ev:
            db.execute(
                "UPDATE memos SET due_date = ?, due_time = ?, updated_at = ? WHERE id = ?",
                (ev[:10], ev[11:16], datetime.now(timezone.utc).isoformat(), winners[0]),
            )
    return winners


def _ensure_named_snapshot(db, row):
    """Gel paresseux d'un vote nommé (mécanique `_ensure_vote_snapshot` généralisée)."""
    if row["vote_closed"]:
        return False
    if (row["vote_winner_ids"] or "") != "":
        return False
    if not _deadline_passed(row["vote_deadline"]):
        return False
    _freeze_named_vote(db, row["id"])
    return True


def _named_voters_map(db, vid):
    out = {}
    for r in db.execute("SELECT memo_id, voter FROM memo_votes WHERE vote_id = ?", (vid,)).fetchall():
        out.setdefault(r["memo_id"], []).append(r["voter"])
    return out


def _find_named_vote(db, vid, voter):
    key = _voter_key(voter)
    for r in db.execute("SELECT id, memo_id, voter FROM memo_votes WHERE vote_id = ?", (vid,)).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _find_named_vote_for_memo(db, vid, memo_id, voter):
    key = _voter_key(voter)
    for r in db.execute("SELECT id, voter FROM memo_votes WHERE vote_id = ? AND memo_id = ?", (vid, memo_id)).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _cast_named_vote(db, vote, memo_id, voter):
    """Toggle/retarget d'une voix dans un vote NOMMÉ (`vote` = ligne `votes`)."""
    now = datetime.now(timezone.utc).isoformat()
    vid, pid = vote["id"], vote["project_id"]
    if _clean_vote_mode(vote["vote_mode"]) == "multi":
        existing = _find_named_vote_for_memo(db, vid, memo_id, voter)
        if existing:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (existing["id"],))
        else:
            db.execute("INSERT INTO memo_votes (project_id, memo_id, voter, created_at, vote_id) VALUES (?,?,?,?,?)",
                       (pid, memo_id, voter, now, vid))
        return
    existing = _find_named_vote(db, vid, voter)
    if existing:
        if existing["memo_id"] == memo_id:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (existing["id"],))
        else:
            db.execute("UPDATE memo_votes SET memo_id = ?, voter = ?, created_at = ? WHERE id = ?",
                       (memo_id, voter, now, existing["id"]))
    else:
        db.execute("INSERT INTO memo_votes (project_id, memo_id, voter, created_at, vote_id) VALUES (?,?,?,?,?)",
                   (pid, memo_id, voter, now, vid))


def _collapse_named_to_single(db, vid):
    seen = set()
    for r in db.execute("SELECT id, voter FROM memo_votes WHERE vote_id = ? ORDER BY created_at DESC, id DESC", (vid,)).fetchall():
        k = _voter_key(r["voter"])
        if k in seen:
            db.execute("DELETE FROM memo_votes WHERE id = ?", (r["id"],))
        else:
            seen.add(k)


def _vote_manages(vote_row, viewer_key, is_owner):
    """Peut gérer ce vote ? owner = tout ; invité = seulement SES créations (match e-mail)."""
    if is_owner:
        return True
    return viewer_key != "" and _voter_key(vote_row["created_by"]) == viewer_key


def _named_vote_payload(db, row, viewer, owner_name, is_owner):
    """Payload d'un vote nommé. viewer = voter appelant ('' owner, None anonyme)."""
    closed = _named_vote_is_closed(row)
    winner_ids = []
    if closed:
        try:
            winner_ids = json.loads(row["vote_winner_ids"]) if (row["vote_winner_ids"] or "") else []
        except Exception:
            winner_ids = []
    viewer_key = _voter_key(viewer) if viewer is not None else "\x00none"
    vmap = _named_voters_map(db, row["id"])
    opts = []
    for mid in _vote_option_ids(db, row["id"]):
        voters = vmap.get(mid, [])
        opts.append({
            "memo_id": mid,
            "vote_count": len(voters),
            "vote_voters": [_vote_display_name(v, owner_name) for v in voters],
            "vote_mine": any(_voter_key(v) == viewer_key for v in voters),
            "is_winner": closed and mid in winner_ids,
        })
    created = (row["created_by"] or "").strip()
    mine = (is_owner and not created) or (viewer_key != "\x00none" and viewer_key != "" and _voter_key(created) == viewer_key)
    return {
        "id": row["id"],
        "name": row["name"],
        "vote_mode": _clean_vote_mode(row["vote_mode"]),
        "vote_deadline": row["vote_deadline"] or "",
        "event_date": _row_get(row, "event_date", "") or "",  # [VOTE-V1.1]
        "vote_state": "closed" if closed else "open",
        "vote_winner_ids": winner_ids,
        "options": opts,
        "mine": bool(mine),
        "created_by_display": _vote_display_name(created, owner_name) if created else owner_name,
    }


def _project_named_votes(db, project_id, viewer, owner_name, is_owner):
    """Votes nommés d'un dossier (gel paresseux inclus). [] si aucun."""
    rows = db.execute("SELECT * FROM votes WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    if [1 for r in rows if _ensure_named_snapshot(db, r)]:
        db.commit()
        rows = db.execute("SELECT * FROM votes WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    return [_named_vote_payload(db, r, viewer, owner_name, is_owner) for r in rows]


def _delete_named_vote(db, vid):
    db.execute("DELETE FROM memo_votes WHERE vote_id = ?", (vid,))
    db.execute("DELETE FROM vote_options WHERE vote_id = ?", (vid,))
    db.execute("DELETE FROM votes WHERE id = ?", (vid,))


def _set_vote_options(db, vid, project_id, memo_ids):
    """Fixe la liste d'options (adhésion EXPLICITE) : memo_ids revalidés dans le périmètre du
    dossier. Retirer une option → supprime ses voix DANS CE VOTE. Renvoie la liste validée."""
    scope = _vote_scope_memo_ids(db, project_id)
    wanted, seen = [], set()
    for m in (memo_ids or []):
        try:
            mid = int(m)
        except (TypeError, ValueError):
            continue
        if mid in scope and mid not in seen:
            seen.add(mid)
            wanted.append(mid)
    current = set(_vote_option_ids(db, vid, live_only=False))
    for mid in current - seen:  # retraits → purge des voix de cette option DANS CE VOTE
        db.execute("DELETE FROM vote_options WHERE vote_id = ? AND memo_id = ?", (vid, mid))
        db.execute("DELETE FROM memo_votes WHERE vote_id = ? AND memo_id = ?", (vid, mid))
    for mid in seen - current:
        db.execute("INSERT OR IGNORE INTO vote_options (vote_id, memo_id) VALUES (?, ?)", (vid, mid))
    return wanted


def _prune_memo_from_out_of_scope_votes(db, memo_id):
    """[VOTE-GROUPS §7] Mémo déplacé hors du périmètre d'un vote → retiré de ses options + voix
    de cette option purgées (revalidation serveur du périmètre porteur + descendants)."""
    for r in db.execute(
        "SELECT o.vote_id AS vid, v.project_id AS pid FROM vote_options o "
        "JOIN votes v ON v.id = o.vote_id WHERE o.memo_id = ?", (memo_id,)
    ).fetchall():
        if memo_id not in _vote_scope_memo_ids(db, r["pid"]):
            db.execute("DELETE FROM vote_options WHERE vote_id = ? AND memo_id = ?", (r["vid"], memo_id))
            db.execute("DELETE FROM memo_votes WHERE vote_id = ? AND memo_id = ?", (r["vid"], memo_id))


def _vote_name_exists(db, project_id, name, exclude_vid=None):
    q = "SELECT id FROM votes WHERE project_id = ? AND lower(name) = lower(?)"
    args = [project_id, name]
    if exclude_vid is not None:
        q += " AND id != ?"
        args.append(exclude_vid)
    return db.execute(q, args).fetchone() is not None


def _project_descendants(db, root_id):
    ids = [root_id]
    seen = {root_id}
    queue = [root_id]
    while queue:
        pid = queue.pop()
        for r in db.execute(
            "SELECT id FROM projects WHERE parent_id = ?", (pid,)
        ).fetchall():
            if r["id"] not in seen:
                seen.add(r["id"])
                ids.append(r["id"])
                queue.append(r["id"])
    return ids


def _geo_photo_counts(db, memo_ids):
    """[MAP-PHOTO-COUNT] Nombre de photos GÉOLOCALISÉES par mémo, en un seul passage.

    Le filtre est volontairement le MÊME que celui de `_project_photos` ci-dessous — `has_gps`
    et l'exclusion de la corbeille image. Les deux doivent rester alignés : un compteur qui
    annonce un point que le calque n'affiche pas est pire qu'un compteur absent, parce qu'il
    fait ouvrir une carte vide.

    En batch (jamais dans `_memo_dict`, qui ne fait aucune requête) : la liste des mémos est
    déjà chargée, une requête par mémo transformerait l'affichage du board en N+1.
    """
    if not memo_ids:
        return {}
    ph = ",".join("?" * len(memo_ids))
    return {
        r["memo_id"]: r["n"]
        for r in db.execute(
            f"SELECT memo_id, COUNT(*) AS n FROM image_meta "
            f"WHERE has_gps = 1 AND memo_id IN ({ph}) "
            f"AND filename NOT IN (SELECT filename FROM image_trash) "
            f"GROUP BY memo_id",
            list(memo_ids),
        ).fetchall()
    }


def _project_photos(db, memo_ids):
    # [PHOTO-MAP] Lit le calque photo depuis image_meta (donnée dérivée, déjà géocodée
    # à l'upload) pour un ensemble de mémos NON corbeille. Aucune écriture, aucun appel
    # réseau. Renvoie aussi project_id + groups du mémo porteur → le front réutilise le
    # même focus sous-projet/groupe que les points-mémo. Photos sans GPS incluses (pas
    # de marqueur côté front, mais listables dans la frise si elles ont une date).
    if not memo_ids:
        return []
    placeholders = ",".join("?" * len(memo_ids))
    rows = db.execute(
        f"SELECT im.filename, im.memo_id, im.lat, im.lng, im.label, im.taken_at, "
        f"im.has_gps, m.project_id, m.map_groups, m.title, m.emoji "
        f"FROM image_meta im JOIN memos m ON m.id = im.memo_id "
        f"WHERE im.memo_id IN ({placeholders}) AND COALESCE(m.deleted_at, '') = '' "
        # [IMAGE-TRASH] une image en corbeille disparaît AUSSI du calque photo : le fichier
        # survit, mais image_meta est conservée telle quelle (restauration sans re-géocodage).
        f"AND im.filename NOT IN (SELECT filename FROM image_trash) "
        f"ORDER BY im.taken_at, im.filename",
        list(memo_ids),
    ).fetchall()
    out = []
    for r in rows:
        try:
            groups = json.loads(r["map_groups"] or "[]")
        except Exception:
            groups = []
        out.append({
            "filename": r["filename"],
            "memo_id": r["memo_id"],
            "project_id": r["project_id"],
            "lat": r["lat"],
            "lng": r["lng"],
            "label": r["label"] or "",
            "taken_at": r["taken_at"] or "",
            "has_gps": bool(r["has_gps"]),
            "groups": groups if isinstance(groups, list) else [],
            "title": (r["emoji"] + " " if r["emoji"] else "") + (r["title"] or ""),
        })
    return out


@app.route("/api/projects/<int:project_id>/photos", methods=["GET"])
def project_photos(project_id):
    # [PHOTO-MAP] Calque photo d'un projet, récursif sur ses sous-projets. Lecture seule.
    db = get_db()
    if not _valid_project_id(db, project_id):
        return jsonify({"error": "not found"}), 404
    proj_ids = _project_descendants(db, project_id)
    placeholders = ",".join("?" * len(proj_ids))
    memo_ids = [
        r["id"]
        for r in db.execute(
            f"SELECT id FROM memos WHERE project_id IN ({placeholders}) "
            "AND COALESCE(deleted_at, '') = ''",
            proj_ids,
        ).fetchall()
    ]
    return jsonify(_project_photos(db, memo_ids))


def _resolve_parent(db, project_id, parent_value):
    if parent_value in (None, "", 0):
        return None, None
    try:
        pid = int(parent_value)
    except (TypeError, ValueError):
        return None, "parent invalide"
    if pid == project_id:
        return None, "un projet ne peut pas être son propre parent"
    if not db.execute("SELECT 1 FROM projects WHERE id = ?", (pid,)).fetchone():
        return None, "projet parent introuvable"
    if project_id is not None and pid in _project_descendants(db, project_id):
        return None, "impossible : le parent choisi est un sous-projet de ce projet"
    return pid, None


def _valid_priority(db, value):
    try:
        p = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if p <= 0:
        return 0
    row = db.execute("SELECT 1 FROM priorities WHERE id = ?", (p,)).fetchone()
    return p if row else 0


# ------------------------------------------------------------ priorities


@app.route("/api/priorities", methods=["GET"])
def list_priorities():
    rows = (
        get_db()
        .execute(
            "SELECT p.id, p.name, p.color, p.position, "
            "COUNT(CASE WHEN COALESCE(m.deleted_at, '') = '' THEN m.id END) AS memo_count "
            "FROM priorities p LEFT JOIN memos m ON m.priority = p.id "
            "GROUP BY p.id ORDER BY p.position, p.id"
        )
        .fetchall()
    )
    return jsonify([dict(r) for r in rows])


@app.route("/api/priorities", methods=["POST"])
def create_priority():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    db = get_db()
    if db.execute("SELECT 1 FROM priorities WHERE name = ?", (name,)).fetchone():
        return jsonify({"error": "priority already exists"}), 409
    max_pos = db.execute(
        "SELECT COALESCE(MAX(position), -1) FROM priorities"
    ).fetchone()[0]
    color = (data.get("color") or "").strip()
    cur = db.execute(
        "INSERT INTO priorities (name, color, position) VALUES (?, ?, ?)",
        (name, color, max_pos + 1),
    )
    db.commit()
    return (
        jsonify(
            {"id": cur.lastrowid, "name": name, "color": color, "position": max_pos + 1}
        ),
        201,
    )


@app.route("/api/priorities/<int:prio_id>", methods=["PUT"])
def update_priority(prio_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute(
        "SELECT * FROM priorities WHERE id = ?", (prio_id,)
    ).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    name = (data.get("name", existing["name"]) or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    color = (data.get("color", existing["color"]) or "").strip()
    db.execute(
        "UPDATE priorities SET name = ?, color = ? WHERE id = ?",
        (name, color, prio_id),
    )
    db.commit()
    return jsonify({"id": prio_id, "name": name, "color": color})


@app.route("/api/priorities/<int:prio_id>", methods=["DELETE"])
def delete_priority(prio_id):
    db = get_db()
    db.execute("UPDATE memos SET priority = 0 WHERE priority = ?", (prio_id,))
    db.execute("DELETE FROM priorities WHERE id = ?", (prio_id,))
    db.commit()
    return "", 204


# ---------------------------------------------------------------- memos


RECURRENCES = {"daily", "weekly", "monthly", "quarterly", "yearly"}


def _valid_recurrence(value):
    value = (value or "").strip().lower()
    return value if value in RECURRENCES else ""


def _add_months(d, n):
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _next_due(due_str, recurrence):
    today = date.today()
    try:
        d = date.fromisoformat(due_str) if due_str else today
    except ValueError:
        d = today

    def step(x):
        if recurrence == "daily":
            return x + timedelta(days=1)
        if recurrence == "weekly":
            return x + timedelta(weeks=1)
        if recurrence == "monthly":
            return _add_months(x, 1)
        if recurrence == "quarterly":
            return _add_months(x, 3)
        if recurrence == "yearly":
            return _add_months(x, 12)
        return x

    nxt = step(d)
    while nxt <= today:
        nxt = step(nxt)
    return nxt.isoformat()


# ───────────────────────── [MEMO-LINKS] liens entre mémos (D1/D4) ─────────────────────────
MEMO_LINKS_MAX = 20  # plafond par mémo (garde-fou anti-dérive, 400 explicite au-delà)


def _memo_link_rows(db, memo_ids):
    """Liens touchant `memo_ids`, mémos en corbeille EXCLUS (masqués mais conservés, D1)."""
    ids = [int(i) for i in memo_ids if i]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    return db.execute(
        f"SELECT l.* FROM memo_links l "
        f"JOIN memos ms ON ms.id = l.src_memo_id JOIN memos md ON md.id = l.dst_memo_id "
        f"WHERE (l.src_memo_id IN ({ph}) OR l.dst_memo_id IN ({ph})) "
        f"AND COALESCE(ms.deleted_at, '') = '' AND COALESCE(md.deleted_at, '') = '' "
        f"ORDER BY l.id",
        ids + ids,
    ).fetchall()


def _memo_link_title(row):
    """Titre affichable d'un mémo relié — TEXTE seulement (jamais de HTML, cf. points d'attention)."""
    title = (_row_get(row, "title", "") or "").strip()
    if title:
        return title[:80]
    txt = re.sub(r"<[^>]+>", " ", _row_get(row, "content", "") or "")
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()[:80]


def _links_map(db, memo_ids, scope_ids=None):
    """{memo_id: [{memo_id, direction, title, emoji, project_id}]} borné au scope du LECTEUR :
    un lien vers un mémo hors scope est OMIS silencieusement (jamais de titre-fantôme, D4).
    direction 'out' = ce mémo est la source (chip pleine), 'in' = il est référencé (chip pointillée)."""
    out = {}
    rows = _memo_link_rows(db, memo_ids)
    if not rows:
        return out
    others = {r["src_memo_id"] for r in rows} | {r["dst_memo_id"] for r in rows}
    ph = ",".join("?" * len(others))
    infos = {
        m["id"]: m
        for m in db.execute(f"SELECT * FROM memos WHERE id IN ({ph})", list(others)).fetchall()
    }
    allowed = set(int(i) for i in scope_ids) if scope_ids is not None else None
    known = set(int(i) for i in memo_ids)
    for r in rows:
        for mid, other, direction in (
            (r["src_memo_id"], r["dst_memo_id"], "out"),
            (r["dst_memo_id"], r["src_memo_id"], "in"),
        ):
            if mid not in known:
                continue
            if allowed is not None and (other not in allowed or mid not in allowed):
                continue  # hors scope du lecteur → omis
            info = infos.get(other)
            if info is None:
                continue
            out.setdefault(mid, []).append({
                "memo_id": other,
                "direction": direction,
                "title": _memo_link_title(info),
                "emoji": _row_get(info, "emoji", "") or "",
                "project_id": _row_get(info, "project_id", None),
            })
    return out


def _link_pair_exists(db, a, b):
    return db.execute(
        "SELECT id FROM memo_links WHERE (src_memo_id = ? AND dst_memo_id = ?) "
        "OR (src_memo_id = ? AND dst_memo_id = ?)",
        (a, b, b, a),
    ).fetchone()


def _link_count(db, memo_id):
    return db.execute(
        "SELECT COUNT(*) FROM memo_links l "
        "JOIN memos ms ON ms.id = l.src_memo_id JOIN memos md ON md.id = l.dst_memo_id "
        "WHERE (l.src_memo_id = ? OR l.dst_memo_id = ?) "
        "AND COALESCE(ms.deleted_at, '') = '' AND COALESCE(md.deleted_at, '') = ''",
        (memo_id, memo_id),
    ).fetchone()[0]


def _create_memo_link(db, src_id, dst_id, created_by=""):
    """Pose un lien src→dst. Renvoie (payload, status). Auto-lien 400, plafond 20/mémo 400,
    re-poser dans l'autre sens = no-op idempotent (une seule ligne par paire non ordonnée)."""
    if src_id == dst_id:
        return {"error": "Un mémo ne peut pas être relié à lui-même."}, 400
    if _link_pair_exists(db, src_id, dst_id):
        return {"ok": True, "already": True}, 200
    for mid in (src_id, dst_id):
        if _link_count(db, mid) >= MEMO_LINKS_MAX:
            return {"error": f"Ce mémo a déjà {MEMO_LINKS_MAX} liens (maximum)."}, 400
    db.execute(
        "INSERT OR IGNORE INTO memo_links (src_memo_id, dst_memo_id, created_at, created_by) "
        "VALUES (?, ?, ?, ?)",
        (src_id, dst_id, datetime.now(timezone.utc).isoformat(), created_by or ""),
    )
    db.commit()
    return {"ok": True}, 201


def _delete_memo_link(db, a, b):
    db.execute(
        "DELETE FROM memo_links WHERE (src_memo_id = ? AND dst_memo_id = ?) "
        "OR (src_memo_id = ? AND dst_memo_id = ?)",
        (a, b, b, a),
    )
    db.commit()


LINK_REFS_MAX = 20  # [LINK-REFS] plafond par lien ET par cible (400 explicite au-delà)


def _ref_int(v):
    """Un id venu du JSON : entier ou rien. Une chaîne, un null, un objet → 0, donc « cible
    introuvable » (404) plutôt qu'une exception à 500."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _link_ref_target_ok(db, kind, target_id):
    """La cible existe-t-elle VRAIMENT ? Un mémo en corbeille n'est pas une cible (invariant 7)."""
    if kind == "memo":
        return db.execute(
            "SELECT id FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''", (target_id,)
        ).fetchone()
    if kind == "project":
        return db.execute("SELECT id FROM projects WHERE id = ?", (target_id,)).fetchone()
    return None


def _link_ref_rows(db, link_ids=None, kind=None, target_ids=None):
    """Relations vivantes. Les mémos en CORBEILLE sont exclus — masqués partout, conservés en
    base : restaurer le mémo rend ses relations, comme pour les liens mémo↔mémo de v27 (D1)."""
    where, args = ["1=1"], []
    if link_ids is not None:
        ids = [int(i) for i in link_ids]
        if not ids:
            return []
        where.append("r.link_id IN (%s)" % ",".join("?" * len(ids)))
        args += ids
    if kind:
        where.append("r.kind = ?")
        args.append(kind)
    if target_ids is not None:
        ids = [int(i) for i in target_ids]
        if not ids:
            return []
        where.append("r.target_id IN (%s)" % ",".join("?" * len(ids)))
        args += ids
    return db.execute(
        "SELECT r.* FROM link_refs r "
        "WHERE " + " AND ".join(where) + " AND ("
        "  r.kind = 'project' OR EXISTS (SELECT 1 FROM memos m WHERE m.id = r.target_id "
        "                                AND COALESCE(m.deleted_at, '') = '')) "
        "ORDER BY r.id",
        args,
    ).fetchall()


def _link_ref_chip(row):
    """De quoi DESSINER le chip d'un lien, pas le lien : nom, favicon, URLs, domaine OG."""
    return {
        "link_id": row["id"],
        "name": row["name"],
        "favicon": "/api/favicon/%d" % row["id"],
        "url_public": row["url_public"] or "",
        "url_local": row["url_local"] or "",
        "og_domain": _row_get(row, "og_domain", "") or "",
    }


def _link_refs_for_links(db, link_ids):
    """{link_id: [{kind, id, uid, title, emoji, project_id}]} — le côté « vu depuis le lien »."""
    rows = _link_ref_rows(db, link_ids=link_ids)
    if not rows:
        return {}
    mids = [r["target_id"] for r in rows if r["kind"] == "memo"]
    pids = [r["target_id"] for r in rows if r["kind"] == "project"]
    memos, projs = {}, {}
    if mids:
        ph = ",".join("?" * len(mids))
        memos = {m["id"]: m for m in db.execute(
            f"SELECT * FROM memos WHERE id IN ({ph})", mids).fetchall()}
    if pids:
        ph = ",".join("?" * len(pids))
        projs = {p["id"]: p for p in db.execute(
            f"SELECT id, name, emoji, parent_id, uid FROM projects WHERE id IN ({ph})", pids).fetchall()}
    out = {}
    for r in rows:
        if r["kind"] == "memo":
            m = memos.get(r["target_id"])
            if not m:
                continue
            out.setdefault(r["link_id"], []).append({
                "kind": "memo", "id": m["id"], "uid": _row_get(m, "uid", "") or "",
                # Titre TEXTE seulement, jamais de HTML (même garde que `_memo_link_title`).
                "title": _memo_link_title(m), "emoji": _row_get(m, "emoji", "") or "",
                "project_id": _row_get(m, "project_id", None),
            })
        else:
            p = projs.get(r["target_id"])
            if not p:
                continue
            out.setdefault(r["link_id"], []).append({
                "kind": "project", "id": p["id"], "uid": _row_get(p, "uid", "") or "",
                "title": p["name"], "emoji": _row_get(p, "emoji", "") or "",
                "project_id": _row_get(p, "parent_id", None),
            })
    return out


def _link_refs_by_target(db, kind, target_ids):
    """{target_id: [chip]} — le côté « vu depuis le mémo ou le dossier »."""
    rows = _link_ref_rows(db, kind=kind, target_ids=target_ids)
    if not rows:
        return {}
    lids = sorted({r["link_id"] for r in rows})
    ph = ",".join("?" * len(lids))
    liens = {l["id"]: l for l in db.execute(
        f"SELECT {LINK_FIELDS} FROM links WHERE id IN ({ph})", lids).fetchall()}
    out = {}
    for r in rows:
        l = liens.get(r["link_id"])
        if l:
            out.setdefault(r["target_id"], []).append(_link_ref_chip(l))
    return out


def _share_link_refs(chips):
    """[LINK-REFS] PROJECTION STRICTE pour les invités (tranche C, invariant 5).

    Relier un lien à un mémo partagé est un acte du PROPRIÉTAIRE : c'est son consentement à
    montrer ce lien, pas à ouvrir la table `links`. L'invité reçoit donc trois champs et pas un
    de plus — jamais `url_local` (un service du LAN n'a rien à faire chez lui), jamais la note
    `memo`, jamais les tags, jamais d'id. Un lien SANS `url_public` n'est pas exposé du tout :
    il n'existe que sur le réseau de Fabien, le montrer ne servirait qu'à frustrer.
    """
    out = []
    for c in chips or []:
        if not (c.get("url_public") or "").strip():
            continue
        out.append({
            "name": c.get("name", ""),
            "url_public": c.get("url_public", ""),
            "og_domain": c.get("og_domain", "") or "",
        })
    return out


def _link_ref_add(db, link_id, kind, target_id, created_by=""):
    """Pose la relation. UNE seule fonction d'écriture, quel que soit le côté d'où l'on écrit."""
    if kind not in ("memo", "project"):
        return {"error": "kind invalide"}, 400
    if not db.execute("SELECT id FROM links WHERE id = ?", (link_id,)).fetchone():
        return {"error": "lien introuvable"}, 404
    if not _link_ref_target_ok(db, kind, target_id):
        return {"error": "cible introuvable"}, 404
    if db.execute(
        "SELECT id FROM link_refs WHERE link_id = ? AND kind = ? AND target_id = ?",
        (link_id, kind, target_id),
    ).fetchone():
        return {"ok": True, "already": True}, 200
    n_lien = db.execute("SELECT COUNT(*) FROM link_refs WHERE link_id = ?", (link_id,)).fetchone()[0]
    n_cible = db.execute(
        "SELECT COUNT(*) FROM link_refs WHERE kind = ? AND target_id = ?", (kind, target_id)
    ).fetchone()[0]
    if n_lien >= LINK_REFS_MAX or n_cible >= LINK_REFS_MAX:
        return {"error": f"Déjà {LINK_REFS_MAX} relations (maximum)."}, 400
    db.execute(
        "INSERT OR IGNORE INTO link_refs (link_id, kind, target_id, created_at, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (link_id, kind, target_id, datetime.now(timezone.utc).isoformat(), created_by or ""),
    )
    db.commit()
    return {"ok": True}, 201


def _link_ref_del(db, link_id, kind, target_id):
    db.execute(
        "DELETE FROM link_refs WHERE link_id = ? AND kind = ? AND target_id = ?",
        (link_id, kind, target_id),
    )
    db.commit()


def _memo_dict(row, owner_name=None, links=None):
    d = dict(row)
    d["links"] = links or []  # [MEMO-LINKS] runtime-only, JAMAIS exporté (l'export a `memo_links`)
    # [LINK-REFS] v28 : idem, runtime-only (l'export porte `link_refs` par uid). Posée ici pour
    # que TOUS les payloads mémo aient la même forme — un `undefined` côté front serait un piège.
    d["link_refs"] = []
    d["urls"] = []  # [MEMO-URLS] v29 : rempli par les routes de liste (même forme partout)
    cb = (d.get("created_by") or "").strip()
    # '' = propriétaire (résolu à l'affichage, survit au renommage owner) ;
    # chaîne non vide = identité invité « Nom <email> ».
    d["created_by_display"] = cb if cb else (owner_name or "")
    try:
        d["subtasks"] = json.loads(d.get("subtasks") or "[]")
    except Exception:
        d["subtasks"] = []
    try:
        d["images"] = json.loads(d.get("images") or "[]")
    except Exception:
        d["images"] = []
    try:
        d["assignees"] = json.loads(d.get("assignees") or "[]")
    except Exception:
        d["assignees"] = []
    try:
        d["map_groups"] = json.loads(d.get("map_groups") or "[]")
    except Exception:
        d["map_groups"] = []
    d["location"] = _parse_location(d.get("location"))
    d["done"] = bool(d.get("done"))
    d["vote_excluded"] = bool(d.get("vote_excluded"))  # [VOTE-EXCLUDE]
    d["due_end"] = d.get("due_end") or ""  # [MEMO-DATE-RANGE] NULL → ''
    return d


def _images_json(value, check_files=False):
    if not isinstance(value, list):
        return "[]"
    clean = []
    for name in value:
        name = os.path.basename(str(name or "").strip())
        if not SAFE_IMG_NAME.match(name):
            continue
        if check_files and not os.path.isfile(os.path.join(UPLOAD_DIR, name)):
            continue
        clean.append(name)
    return json.dumps(clean)


def _delete_image_files(images_json_str):
    try:
        names = json.loads(images_json_str or "[]")
    except Exception:
        return
    for name in names:
        name = os.path.basename(str(name))
        if SAFE_IMG_NAME.match(name):
            try:
                os.remove(os.path.join(UPLOAD_DIR, name))
            except OSError:
                pass
            _delete_derived(name)  # [IMAGE-THUMBS] purge t_/s_ avec l'original


# ─────────────────────────── [IMAGE-TRASH] corbeille des images ───────────────────────────
# Doctrine invariant 7 (suppression douce) transposée aux photos : plus AUCUN hard delete au
# geste — ni owner, ni invité. Le nom quitte `memos.images` (l'image disparaît donc de toutes
# les vues, export compris) mais le FICHIER reste sur le volume jusqu'à la purge (30 j), avec
# ses dérivées [IMAGE-THUMBS] (elles servent la miniature de l'aperçu corbeille).
def _image_trash_put(db, memo_row, names, deleted_by="", share_id=None):
    """Envoie des images en corbeille. N'écrit RIEN sur le fichier ni sur les dérivées."""
    if isinstance(names, str):
        names = [names]
    now = datetime.now(timezone.utc).isoformat()
    memo_uid = _row_get(memo_row, "uid", "") if memo_row is not None else ""
    memo_id = memo_row["id"] if memo_row is not None else 0
    for n in names or []:
        n = os.path.basename(str(n))
        if not SAFE_IMG_NAME.match(n):
            continue
        db.execute(
            "INSERT OR REPLACE INTO image_trash (memo_id, memo_uid, filename, deleted_by, "
            "deleted_at, share_id) VALUES (?, ?, ?, ?, ?, ?)",
            (memo_id, memo_uid, n, deleted_by or "", now, share_id),
        )
    if share_id is not None and memo_row is not None:   # [NOTIF-CENTER]
        share = db.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()
        guest = db.execute("SELECT * FROM share_guests WHERE share_id = ? AND lower(email) = ?",
                           (share_id, (_voter_email(deleted_by) or "").lower())).fetchone()
        _notify_share_activity(db, memo_row, "image_delete", guest, share, excerpt="%d photo(s)" % len([x for x in (names or []) if x]))


def _image_trash_forget(db, names):
    """Retire des lignes de corbeille SANS toucher aux fichiers (restauration)."""
    if isinstance(names, str):
        names = [names]
    names = [os.path.basename(str(n)) for n in (names or [])]
    if not names:
        return
    placeholders = ",".join("?" * len(names))
    db.execute(f"DELETE FROM image_trash WHERE filename IN ({placeholders})", names)


def _image_trash_burn(db, names):
    """Purge DÉFINITIVE : fichier + dérivées + méta carte + ligne de corbeille."""
    if isinstance(names, str):
        names = [names]
    names = [os.path.basename(str(n)) for n in (names or [])]
    names = [n for n in names if SAFE_IMG_NAME.match(n)]
    if not names:
        return
    for n in names:
        try:
            os.remove(os.path.join(UPLOAD_DIR, n))
        except OSError:
            pass
        _delete_derived(n)  # [IMAGE-THUMBS]
    _forget_image_meta(db, names)  # [PHOTO-MAP]
    _image_trash_forget(db, names)


def _image_trash_burn_memo(db, memo_id):
    """Cascade : le mémo est purgé pour de bon → ses images en corbeille partent avec lui
    (sinon les fichiers deviendraient orphelins, leur nom ayant quitté memos.images)."""
    rows = db.execute(
        "SELECT filename FROM image_trash WHERE memo_id = ?", (memo_id,)
    ).fetchall()
    _image_trash_burn(db, [r["filename"] for r in rows])


def _subtasks_json(value):
    if not isinstance(value, list):
        return "[]"
    clean = []
    for st in value:
        if isinstance(st, dict) and (st.get("content") or "").strip():
            clean.append(
                {"content": st["content"].strip(), "done": bool(st.get("done"))}
            )
    return json.dumps(clean, ensure_ascii=False)


def _assignees_json(value):
    """Liste de personnes (noms ou e-mails, saisie libre), nettoyée et dédupliquée."""
    if not isinstance(value, list):
        return "[]"
    clean, seen = [], set()
    for a in value:
        name = re.sub(r"[<>&\"']", "", str(a or "")).strip()[:60]
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(name)
        if len(clean) >= 20:
            break
    return json.dumps(clean, ensure_ascii=False)


def _map_groups_json(value):
    """Groupes de carte d'un mémo (étiquettes nommées, saisie libre), nettoyés/dédupliqués."""
    if not isinstance(value, list):
        return "[]"
    clean, seen = [], set()
    for g in value:
        name = re.sub(r"[<>&\"']", "", str(g or "")).strip()[:60]
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(name)
        if len(clean) >= 30:
            break
    return json.dumps(clean, ensure_ascii=False)


def _clean_title(value):
    return re.sub(r"[<>]", "", str(value or "")).strip()[:200]


def _clean_description(value):
    return re.sub(r"[<>]", "", str(value or "")).strip()[:1000]


def _clean_due_time(value):
    v = str(value or "").strip()
    return v if DUE_TIME_RE.match(v) else ""


DUE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_due_end(value):
    """[MEMO-DATE-RANGE] date de fin : YYYY-MM-DD strict sinon '' (jamais de HTML). La cohérence
    (>= due_date, exige due_date, exclusive de la récurrence) est vérifiée par l'appelant → 400."""
    v = str(value or "").strip()
    return v if DUE_DATE_RE.match(v) else ""


@app.route("/api/memos", methods=["GET"])
def list_memos():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM memos WHERE COALESCE(deleted_at, '') = '' ORDER BY position, id"
    ).fetchall()
    guest_last = {}
    for r in db.execute(
        "SELECT memo_id, editor, before IS NULL AS created, edited_at "
        "FROM memo_revisions WHERE share_id IS NOT NULL "
        "ORDER BY edited_at DESC, id DESC"
    ).fetchall():
        if r["memo_id"] not in guest_last:
            guest_last[r["memo_id"]] = r
    ccounts = {
        r["memo_id"]: r["n"]
        for r in db.execute(
            # [COMMENTS-V2 addendum] Les pierres tombales ne comptent pas dans le badge 💬 :
            # le compteur annonce des messages, un message retiré n'en est plus un.
            # [SYSTEM-LINES-COUNT] Idem pour les lignes système (« 📎 a ajouté … ») : ce sont des
            # journaux de l'app, pas des messages. Filtrées sur la COLONNE `kind`, jamais sur le
            # motif du texte — un humain a le droit d'écrire « 📎 a ajouté … » à la main.
            "SELECT memo_id, COUNT(*) AS n FROM memo_comments "
            "WHERE COALESCE(deleted_at, '') = '' AND COALESCE(kind, '') <> 'log' GROUP BY memo_id"
        ).fetchall()
    }
    owner_name = _owner_name(db)
    # [VOTE-DECISION] contexte vote : dossiers activés (+ gel paresseux), voix par mémo.
    enabled = db.execute("SELECT * FROM projects WHERE vote_enabled = 1").fetchall()
    if [1 for pr in enabled if _ensure_vote_snapshot(db, pr)]:
        db.commit()
        enabled = db.execute("SELECT * FROM projects WHERE vote_enabled = 1").fetchall()
    vpay = {pr["id"]: _vote_project_payload(db, pr, owner=True) for pr in enabled}
    vmap = {pr["id"]: _vote_voters_map(db, pr["id"]) for pr in enabled}
    amap = _attachments_map(db, [r["id"] for r in rows], lambda r: "/api/attachments/" + str(r["id"]))  # [ATTACHMENTS]
    hmap = _hearts_map(db)  # [FESTIVAL-VOTE] ❤️ par mémo
    lmap = _links_map(db, [r["id"] for r in rows])  # [MEMO-LINKS] owner = tout (mono-base)
    rrmap = _link_refs_by_target(db, "memo", [r["id"] for r in rows])  # [LINK-REFS] v28
    gmap = _geo_photo_counts(db, [r["id"] for r in rows])  # [MAP-PHOTO-COUNT]
    umap = _memo_urls_map(db, [r["id"] for r in rows], owner_name)  # [MEMO-URLS] v29
    out = []
    for row in rows:
        d = _memo_dict(row, owner_name, lmap.get(row["id"], []))
        d["link_refs"] = rrmap.get(row["id"], [])  # [LINK-REFS] v28
        d["urls"] = umap.get(d["id"], [])  # [MEMO-URLS] v29
        d["attachments"] = amap.get(d["id"], [])  # [ATTACHMENTS]
        d.update(_heart_fields(hmap.get(d["id"], []), "", owner_name))  # [FESTIVAL-VOTE] owner = voter ''
        g = guest_last.get(d["id"])
        if g:
            d["guest_editor"] = g["editor"]
            d["guest_action"] = "created" if g["created"] else "edited"
            d["guest_at"] = g["edited_at"]
        d["comment_count"] = ccounts.get(d["id"], 0)
        # [MAP-PHOTO-COUNT] Donnée DÉRIVÉE (jamais exportée) : elle sert au front à décider si le
        # bouton Carte a lieu d'être. Toujours présente, à 0 par défaut — le front somme sans garde.
        d["geo_photo_count"] = gmap.get(d["id"], 0)
        pv = vpay.get(d.get("project_id"))
        if pv and not d.get("vote_excluded"):  # [VOTE-EXCLUDE] mémo exclu = pas une option
            voters = vmap[d["project_id"]].get(d["id"], [])
            d.update(_memo_vote_fields(voters, "", owner_name, pv, d["id"]))
        out.append(d)
    return jsonify(out)


@app.route("/api/memos", methods=["POST"])
def create_memo():
    payload, status = _create_memo_core(get_db(), request.get_json(silent=True) or {})
    return jsonify(payload), status


def _create_memo_core(db, data, source=""):
    """Création d'un mémo — UN seul code d'insertion pour l'UI (`source=''`) et l'API v1
    ([DASH-API], `source` = celle du jeton). Rend (payload, status)."""
    content = (data.get("content") or "").strip()
    title = _clean_title(data.get("title"))
    if not content and not title:
        return {"error": "content required"}, 400
    _dd = (data.get("due_date") or "").strip()
    _rec = _valid_recurrence(data.get("recurrence"))
    # [MEMO-DATE-RANGE] date de fin (mêmes garde-fous que _perform_memo_update).
    _de = _clean_due_end(data.get("due_end")) if _dd else ""
    if _de:
        if _de < _dd:
            return {"error": "la date de fin doit être ≥ la date de début"}, 400
        if _rec:
            return {"error": "récurrence et plage de dates sont exclusives"}, 400
    elif data.get("due_end") and not _dd:
        return {"error": "une date de fin exige une date de début"}, 400
    # [OFFLINE] Idempotence du rejeu de la file hors ligne : le client peut fournir un `uid` (UUID
    # généré à la note). Si un mémo NON supprimé porte déjà cet uid → on le renvoie tel quel (aucun
    # doublon, rejeu sûr même après coupure en plein milieu). uid invalide/absent → généré serveur.
    client_uid = str(data.get("uid") or "").strip()
    if UUID_RE.match(client_uid):
        dup = db.execute(
            "SELECT * FROM memos WHERE uid = ? AND COALESCE(deleted_at,'') = ''", (client_uid,)
        ).fetchone()
        if dup:
            return _memo_dict(dup, _owner_name(db)), 200
        uid = client_uid
    else:
        uid = str(uuid.uuid4())
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM memos").fetchone()[0]
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO memos (content, position, created_at, uid, updated_at, "
        "done, due_date, due_time, end_time, due_end, priority, subtasks, project_id, recurrence, emoji, location, "
        "title, assignees, marker_color, map_groups, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            content,
            max_pos + 1,
            now,
            uid,
            now,
            1 if data.get("done") else 0,
            _dd,
            _clean_due_time(data.get("due_time")) if _dd else "",
            # [FESTIVAL-VOTE] fin : dépend de la date ET de l'heure de début (une fin sans début n'existe pas)
            _clean_due_time(data.get("end_time"))
            if (_dd and _clean_due_time(data.get("due_time")))
            else "",
            _de,  # [MEMO-DATE-RANGE]
            _valid_priority(db, data.get("priority")),
            _subtasks_json(data.get("subtasks")),
            _valid_project_id(db, data.get("project_id")),
            _rec,
            _clean_emoji(data.get("emoji")),
            _enrich_location(_clean_location(data.get("location"))),
            title,
            _assignees_json(data.get("assignees")),
            _clean_hex_color(data.get("marker_color"), ""),
            _map_groups_json(data.get("map_groups")),
            source or "",  # [DASH-API] v30
        ),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (cur.lastrowid,)).fetchone()
    try:
        _notify_body_mentions(db, row["id"], content, ("api:" + source) if source else "moi")  # [NOTIF-CENTER]
        db.commit()
    except Exception:
        pass
    return _memo_dict(row, _owner_name(db)), 201


def _memo_snapshot(content, done, due_date, priority, subtasks_json, recurrence,
                   title="", assignees_json="[]", due_time="", end_time="", due_end=""):
    try:
        subs = json.loads(subtasks_json or "[]")
    except Exception:
        subs = []
    try:
        assignees = json.loads(assignees_json or "[]")
    except Exception:
        assignees = []
    return {
        "content": content,
        "done": bool(done),
        "due_date": due_date or "",
        "due_time": due_time or "",
        "priority": priority or 0,
        "subtasks": subs,
        "recurrence": recurrence or "",
        "title": title or "",
        "assignees": assignees,
        "end_time": end_time or "",  # [FESTIVAL-VOTE]
        "due_end": due_end or "",    # [MEMO-DATE-RANGE]
    }


def _row_get(row, key, default=""):
    try:
        return row[key] if row[key] is not None else default
    except (KeyError, IndexError):
        return default


def _log_revision(db, memo_row, after, editor, share_id=None):
    before = _memo_snapshot(
        memo_row["content"], memo_row["done"], memo_row["due_date"],
        memo_row["priority"], memo_row["subtasks"], memo_row["recurrence"],
        _row_get(memo_row, "title"), _row_get(memo_row, "assignees", "[]"),
        _row_get(memo_row, "due_time"), _row_get(memo_row, "end_time"),  # [FESTIVAL-VOTE]
        _row_get(memo_row, "due_end"),  # [MEMO-DATE-RANGE]
    )
    if before == after:
        return
    db.execute(
        "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            memo_row["id"],
            memo_row["uid"] or "",
            editor,
            share_id,
            json.dumps(before, ensure_ascii=False),
            json.dumps(after, ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    if share_id is not None:   # [NOTIF-CENTER] une révision d'invité = activité pour l'owner et les autres invités
        share = db.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()
        guest = db.execute("SELECT * FROM share_guests WHERE share_id = ? AND lower(email) = ?",
                           (share_id, (_voter_email(editor) or "").lower())).fetchone()
        fresh = dict(memo_row)
        fresh["title"] = after.get("title") or fresh.get("title") or ""
        _notify_share_activity(db, fresh, "edit", guest, share, excerpt=_revision_nature(before, after))


def _revision_nature(before, after):
    """La NATURE d'une révision, lisible : « sous-tâche cochée », « texte modifié », « dates modifiées »…
    joints par « · » ; '' si rien d'identifiable. Sert d'`excerpt` à l'entrée `activity/edit`."""
    parts = []
    if (before.get("title") or "") != (after.get("title") or ""):
        parts.append("titre modifié")
    if (before.get("content") or "") != (after.get("content") or ""):
        parts.append("texte modifié")
    if any((before.get(k) or "") != (after.get(k) or "") for k in ("due_date", "due_time", "end_time", "due_end", "recurrence")):
        parts.append("dates modifiées")
    sb, sa = before.get("subtasks") or [], after.get("subtasks") or []
    if sb != sa:
        if len(sb) == len(sa) and all((x.get("content") or "") == (y.get("content") or "") for x, y in zip(sb, sa)):
            cochees = sum(1 for x, y in zip(sb, sa) if not x.get("done") and y.get("done"))
            decochees = sum(1 for x, y in zip(sb, sa) if x.get("done") and not y.get("done"))
            if cochees and not decochees:
                parts.append("sous-tâche cochée" if cochees == 1 else "%d sous-tâches cochées" % cochees)
            elif decochees and not cochees:
                parts.append("sous-tâche décochée" if decochees == 1 else "%d sous-tâches décochées" % decochees)
            else:
                parts.append("sous-tâches modifiées")
        else:
            parts.append("sous-tâches modifiées")
    if bool(before.get("done")) != bool(after.get("done")):
        parts.append("terminé" if after.get("done") else "rouvert")
    if (before.get("priority") or 0) != (after.get("priority") or 0):
        parts.append("priorité modifiée")
    if (before.get("assignees") or []) != (after.get("assignees") or []):
        parts.append("assignés modifiés")
    return " · ".join(parts)


def _perform_memo_update(db, existing, data, editor="moi", share_id=None, source=None):
    # [DASH-API] `source` : None = inchangée (UI, invité) ; chaîne = dernière écriture par l'API.
    memo_id = existing["id"]
    content = (data.get("content", existing["content"]) or "").strip()
    title = (
        _clean_title(data.get("title"))
        if "title" in data
        else _row_get(existing, "title")
    )
    if not content and not title:
        return {"error": "content required"}, 400
    assignees = (
        _assignees_json(data.get("assignees"))
        if "assignees" in data
        else (_row_get(existing, "assignees", "[]") or "[]")
    )
    done = 1 if data.get("done", existing["done"]) else 0
    due_date = (data.get("due_date", existing["due_date"]) or "").strip()
    priority = _valid_priority(db, data.get("priority", existing["priority"]))
    if "subtasks" in data:
        subtasks = _subtasks_json(data.get("subtasks"))
    else:
        subtasks = existing["subtasks"] or "[]"
    project_id = (
        _valid_project_id(db, data.get("project_id"))
        if "project_id" in data
        else existing["project_id"]
    )
    recurrence = (
        _valid_recurrence(data.get("recurrence"))
        if "recurrence" in data
        else (existing["recurrence"] or "")
    )
    due_time = (
        _clean_due_time(data.get("due_time"))
        if "due_time" in data
        else _row_get(existing, "due_time")
    )
    end_time = (  # [FESTIVAL-VOTE]
        _clean_due_time(data.get("end_time"))
        if "end_time" in data
        else _row_get(existing, "end_time")
    )
    # [MEMO-DATE-RANGE] date de fin (plage). 400 SEULEMENT si le client fournit EXPLICITEMENT une
    # fin invalide (sans date, < début, ou avec récurrence). Une fin HÉRITÉE de l'existant quand on
    # efface la date est simplement vidée (spec « effacer la date efface la fin »), pas un 400.
    explicit_end = _clean_due_end(data.get("due_end")) if "due_end" in data else None
    due_end = explicit_end if explicit_end is not None else _clean_due_end(_row_get(existing, "due_end"))
    if explicit_end and not due_date:
        return {"error": "une date de fin exige une date de début"}, 400
    if due_end and due_date and due_end < due_date:
        return {"error": "la date de fin doit être ≥ la date de début"}, 400
    if due_end and recurrence:
        return {"error": "récurrence et plage de dates sont exclusives"}, 400

    now = datetime.now(timezone.utc).isoformat()
    was_done = bool(existing["done"])
    if done and not was_done:
        proj = None
        if project_id:
            proj = db.execute(
                "SELECT name FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        db.execute(
            "INSERT INTO memo_history (memo_uid, content, project, done_at) "
            "VALUES (?, ?, ?, ?)",
            (existing["uid"] or "", content, proj["name"] if proj else "", now),
        )
        if recurrence:
            done = 0
            due_date = _next_due(due_date, recurrence)
    elif was_done and not done:
        db.execute(
            "DELETE FROM memo_history WHERE id = ("
            "SELECT id FROM memo_history WHERE memo_uid = ? "
            "ORDER BY done_at DESC, id DESC LIMIT 1)",
            (existing["uid"] or "",),
        )

    if not due_date:
        due_time = ""
        due_end = ""  # [MEMO-DATE-RANGE] effacer la date efface la fin
    if not due_time:  # [FESTIVAL-VOTE] une fin sans début (ou sans date) n'existe pas
        end_time = ""
    after = _memo_snapshot(content, done, due_date, priority, subtasks, recurrence,
                           title, assignees, due_time, end_time, due_end)
    _log_revision(db, existing, after, editor, share_id)

    emoji = _clean_emoji(data.get("emoji", existing["emoji"]))
    location = (
        _enrich_location(_clean_location(data.get("location")))
        if "location" in data
        else (existing["location"] or "")
    )
    marker_color = (
        _clean_hex_color(data.get("marker_color"), "")
        if "marker_color" in data
        else _row_get(existing, "marker_color")
    )
    map_groups = (
        _map_groups_json(data.get("map_groups"))
        if "map_groups" in data
        else (_row_get(existing, "map_groups", "[]") or "[]")
    )
    db.execute(
        "UPDATE memos SET content=?, done=?, due_date=?, due_time=?, end_time=?, due_end=?, priority=?, subtasks=?, "
        "project_id=?, recurrence=?, emoji=?, location=?, title=?, assignees=?, "
        "marker_color=?, map_groups=?, updated_at=? WHERE id=?",
        (
            content,
            done,
            due_date,
            due_time,
            end_time,  # [FESTIVAL-VOTE]
            due_end,   # [MEMO-DATE-RANGE]
            priority,
            subtasks,
            project_id,
            recurrence,
            emoji,
            location,
            title,
            assignees,
            marker_color,
            map_groups,
            now,
            memo_id,
        ),
    )
    if source is not None:
        db.execute("UPDATE memos SET source = ? WHERE id = ?", (source, memo_id))  # [DASH-API] v30
    if content != (existing["content"] or ""):   # [NOTIF-CENTER] @mentions du corps
        try:
            _notify_body_mentions(db, memo_id, content, ("api:" + source) if source else editor, share_id)
        except Exception:
            pass
    db.commit()
    # [VOTE-GROUPS §7] Mémo déplacé → retiré des votes nommés dont il sort du périmètre.
    if project_id != existing["project_id"]:
        _prune_memo_from_out_of_scope_votes(db, memo_id)
        db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return _memo_dict(row), 200


@app.route("/api/memos/<int:memo_id>", methods=["PUT"])
def update_memo(memo_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    payload, status = _perform_memo_update(db, existing, data)
    # [VOTE-EXCLUDE] owner-only (jamais dans _perform_memo_update → share ne peut pas le poser).
    # Sortir un mémo du vote supprime ses voix (cohérent : plus une option).
    touched = False
    if status == 200 and "vote_excluded" in data:
        excl = 1 if data.get("vote_excluded") else 0
        db.execute("UPDATE memos SET vote_excluded = ? WHERE id = ?", (excl, memo_id))
        if excl:
            db.execute("DELETE FROM memo_votes WHERE memo_id = ?", (memo_id,))
        touched = True
    # [GUEST-ROLES] overrides granulaires owner-only (jamais via /share). '' = hérite, 'all' = ouvert
    # à tous les invités (abaisse à viewer). Non exportés (donnée d'atelier, précédent vote_excluded).
    if status == 200 and "perm_vote" in data:
        db.execute("UPDATE memos SET perm_vote = ? WHERE id = ?", (_clean_perm(data.get("perm_vote")), memo_id))
        touched = True
    if status == 200 and "perm_comment" in data:
        db.execute("UPDATE memos SET perm_comment = ? WHERE id = ?", (_clean_perm(data.get("perm_comment")), memo_id))
        touched = True
    if touched:
        db.commit()
        row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
        payload = _memo_dict(row, _owner_name(db))
    return jsonify(payload), status


@app.route("/api/memos/<int:memo_id>", methods=["DELETE"])
def delete_memo(memo_id):
    # Suppression douce : le mémo part dans la corbeille (restaurable), purge auto après BACKUP_KEEP_DAYS jours.
    db = get_db()
    now = datetime.now(timezone.utc).isoformat()
    db.execute("UPDATE memos SET deleted_at = ? WHERE id = ?", (now, memo_id))
    db.commit()
    return "", 204


def _purge_memo_row(db, memo_id):
    row = db.execute("SELECT images FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if row:
        _delete_image_files(row["images"])
        _forget_image_meta(db, row["images"])  # [PHOTO-MAP]
    # [IMAGE-TRASH] les images DÉJÀ en corbeille de ce mémo partent avec lui (leur nom a quitté
    # memos.images : sans cette cascade, les fichiers resteraient orphelins sur le volume).
    _image_trash_burn_memo(db, memo_id)
    # [ATTACHMENTS] purge des fichiers joints + lignes (le binaire suit le mémo purgé).
    for a in db.execute("SELECT filename FROM attachments WHERE memo_id = ?", (memo_id,)).fetchall():
        _delete_attachment_file(a["filename"])
    db.execute("DELETE FROM attachments WHERE memo_id = ?", (memo_id,))
    db.execute("DELETE FROM memo_urls WHERE memo_id = ?", (memo_id,))  # [MEMO-URLS] v29 : cascade
    db.execute("DELETE FROM notifications WHERE memo_id = ?", (memo_id,))  # [NOTIF-CENTER] cascade
    _pdf_forget(db, "memo", memo_id)   # [MEMO-PDF v2] PDF du mémo purgé
    db.execute("DELETE FROM memos WHERE id = ?", (memo_id,))
    _purge_shares_for(db, "memo", memo_id)   # [CASCADE-SHARES] partages ET leurs invités
    # [COMMENT-REACTIONS] purge des réactions AVANT les commentaires (comment_id → orphelin sinon).
    db.execute("DELETE FROM comment_reactions WHERE comment_id IN (SELECT id FROM memo_comments WHERE memo_id = ?)", (memo_id,))
    # [COMMENT-VOTE] scrutins du mémo : options et voix AVANT les commentaires porteurs.
    db.execute("DELETE FROM comment_poll_votes WHERE comment_id IN (SELECT id FROM memo_comments WHERE memo_id = ?)", (memo_id,))
    db.execute("DELETE FROM comment_poll_options WHERE comment_id IN (SELECT id FROM memo_comments WHERE memo_id = ?)", (memo_id,))
    db.execute("DELETE FROM memo_comments WHERE memo_id = ?", (memo_id,))
    db.execute("DELETE FROM memo_votes WHERE memo_id = ?", (memo_id,))  # [VOTE-DECISION] voix dossier + nommées
    db.execute("DELETE FROM vote_options WHERE memo_id = ?", (memo_id,))  # [VOTE-GROUPS] retire des options nommées
    db.execute("DELETE FROM memo_hearts WHERE memo_id = ?", (memo_id,))  # [FESTIVAL-VOTE] ❤️ purgés
    # [MEMO-LINKS] purge en cascade des liens (les deux sens) — la corbeille les MASQUE,
    # la purge définitive les supprime (D1).
    db.execute("DELETE FROM memo_links WHERE src_memo_id = ? OR dst_memo_id = ?", (memo_id, memo_id))
    # [LINK-REFS] v28 : même doctrine — la corbeille MASQUE, la purge définitive supprime.
    db.execute("DELETE FROM link_refs WHERE kind = 'memo' AND target_id = ?", (memo_id,))


# [LINK-REFS] v28 — owner uniquement (derrière Authelia). AUCUNE route sous `/share/*` :
# relier est un acte du propriétaire, l'invité ne fait que LIRE la projection (invariant 5).
# La lecture passe par les payloads existants (links / memos / projects), aucune route neuve.
@app.route("/api/links/<int:link_id>/refs", methods=["POST"])
def add_link_ref(link_id):
    data = request.get_json(silent=True) or {}
    payload, code = _link_ref_add(
        get_db(), link_id, (data.get("kind") or "").strip(), _ref_int(data.get("target_id")))
    return jsonify(payload), code


@app.route("/api/links/<int:link_id>/refs/<kind>/<int:target_id>", methods=["DELETE"])
def del_link_ref(link_id, kind, target_id):
    _link_ref_del(get_db(), link_id, kind, target_id)
    return "", 204


# Miroirs de confort : écrire depuis le mémo ou le dossier, sans que le front ait à retourner
# la relation dans l'autre sens. MÊME fonction d'écriture, mêmes gardes — jamais dupliquée.
@app.route("/api/memos/<int:memo_id>/link-refs", methods=["POST"])
def add_memo_link_ref(memo_id):
    data = request.get_json(silent=True) or {}
    payload, code = _link_ref_add(get_db(), _ref_int(data.get("link_id")), "memo", memo_id)
    return jsonify(payload), code


@app.route("/api/memos/<int:memo_id>/link-refs/<int:link_id>", methods=["DELETE"])
def del_memo_link_ref(memo_id, link_id):
    _link_ref_del(get_db(), link_id, "memo", memo_id)
    return "", 204


@app.route("/api/projects/<int:project_id>/link-refs", methods=["POST"])
def add_project_link_ref(project_id):
    data = request.get_json(silent=True) or {}
    payload, code = _link_ref_add(get_db(), _ref_int(data.get("link_id")), "project", project_id)
    return jsonify(payload), code


@app.route("/api/projects/<int:project_id>/link-refs/<int:link_id>", methods=["DELETE"])
def del_project_link_ref(project_id, link_id):
    _link_ref_del(get_db(), link_id, "project", project_id)
    return "", 204


# [MEMO-LINKS] D4 — owner : tout (mono-base). Pose et retrait du lien ; la LECTURE passe par
# les payloads mémo existants (`links`), aucune route de lecture nouvelle.
@app.route("/api/memos/<int:memo_id>/links", methods=["POST"])
def add_memo_link(memo_id):
    db = get_db()
    data = request.get_json(silent=True) or {}
    try:
        other = int(data.get("memo_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "memo_id requis"}), 400
    if other == memo_id:  # auto-lien : 400 explicite AVANT la recherche (sinon 404 trompeur)
        return jsonify({"error": "Un mémo ne peut pas être relié à lui-même."}), 400
    rows = db.execute(
        "SELECT id FROM memos WHERE id IN (?, ?) AND COALESCE(deleted_at, '') = ''",
        (memo_id, other),
    ).fetchall()
    if len({r["id"] for r in rows}) != 2:
        return jsonify({"error": "mémo introuvable"}), 404
    payload, status = _create_memo_link(db, memo_id, other, "")
    return jsonify(payload), status


@app.route("/api/memos/<int:memo_id>/links/<int:other_id>", methods=["DELETE"])
def remove_memo_link(memo_id, other_id):
    db = get_db()
    _delete_memo_link(db, memo_id, other_id)
    return "", 204


@app.route("/api/trash", methods=["GET"])
def list_trash():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM memos WHERE COALESCE(deleted_at, '') != '' "
        "ORDER BY deleted_at DESC, id DESC"
    ).fetchall()
    return jsonify([_memo_dict(r) for r in rows])


@app.route("/api/trash/<int:memo_id>/restore", methods=["POST"])
def restore_memo(memo_id):
    db = get_db()
    db.execute("UPDATE memos SET deleted_at = '' WHERE id = ?", (memo_id,))
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not row:
        return "", 404
    return jsonify(_memo_dict(row))


@app.route("/api/trash/<int:memo_id>", methods=["DELETE"])
def purge_memo(memo_id):
    db = get_db()
    _purge_memo_row(db, memo_id)
    db.commit()
    return "", 204


@app.route("/api/trash", methods=["DELETE"])
def empty_trash():
    db = get_db()
    ids = [
        r["id"]
        for r in db.execute(
            "SELECT id FROM memos WHERE COALESCE(deleted_at, '') != ''"
        ).fetchall()
    ]
    for mid in ids:
        _purge_memo_row(db, mid)
    db.commit()
    return jsonify({"purged": len(ids)})


# ─────────────────────────── [IMAGE-TRASH] routes owner ───────────────────────────
# Owner-only (derrière Authelia, invariant 5) : l'invité supprime en douceur mais ne voit
# jamais la corbeille — c'est le propriétaire qui arbitre restauration / purge définitive.
def _image_trash_dict(r, owner_name):
    by = r["deleted_by"] or ""
    return {
        "id": r["id"],
        "memo_id": r["memo_id"],
        "memo_uid": r["memo_uid"],
        "filename": r["filename"],
        "url": "/uploads/" + r["filename"],
        "deleted_at": r["deleted_at"],
        "deleted_by": by,
        # Pattern v19 : '' = le propriétaire, résolu à l'affichage (survit au renommage owner).
        "deleted_by_display": by or owner_name,
        "by_guest": bool(by),
        # Titre TEXTE du mémo porteur (jamais de HTML) ; '' si le mémo a disparu (LEFT JOIN).
        "memo_title": _memo_link_title(r),
        "memo_deleted": bool((_row_get(r, "memo_deleted_at", "") or "").strip()),
    }


@app.route("/api/image-trash", methods=["GET"])
def list_image_trash():
    db = get_db()
    rows = db.execute(
        "SELECT it.*, m.title AS title, m.content AS content, "
        "m.deleted_at AS memo_deleted_at FROM image_trash it "
        "LEFT JOIN memos m ON m.id = it.memo_id "
        "ORDER BY it.deleted_at DESC, it.id DESC"
    ).fetchall()
    owner_name = _owner_name(db)
    return jsonify([_image_trash_dict(r, owner_name) for r in rows])


@app.route("/api/image-trash/<int:row_id>/restore", methods=["POST"])
def restore_image_trash(row_id):
    db = get_db()
    r = db.execute("SELECT * FROM image_trash WHERE id = ?", (row_id,)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    name = r["filename"]
    # Le fichier a pu disparaître du volume (purge manuelle, restauration partielle) : on ne
    # remet JAMAIS dans le mémo un nom sans binaire (règle des références orphelines).
    if not os.path.isfile(os.path.join(UPLOAD_DIR, name)):
        _image_trash_forget(db, name)
        db.commit()
        return jsonify({"error": "fichier introuvable sur le disque"}), 410
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (r["memo_id"],)).fetchone()
    if not memo:
        return jsonify({"error": "mémo introuvable"}), 404
    try:
        images = json.loads(memo["images"] or "[]")
    except Exception:
        images = []
    if name not in images:
        images.append(name)  # remise en FIN de liste (l'ordre d'origine n'est pas mémorisé)
    _image_trash_forget(db, name)
    db.execute(
        "UPDATE memos SET images = ?, updated_at = ? WHERE id = ?",
        (json.dumps(images), datetime.now(timezone.utc).isoformat(), memo["id"]),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo["id"],)).fetchone()
    return jsonify(_memo_dict(row))


@app.route("/api/image-trash/<int:row_id>", methods=["DELETE"])
def purge_image_trash(row_id):
    db = get_db()
    r = db.execute("SELECT filename FROM image_trash WHERE id = ?", (row_id,)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    _image_trash_burn(db, r["filename"])
    db.commit()
    return "", 204


@app.route("/api/image-trash", methods=["DELETE"])
def empty_image_trash():
    db = get_db()
    names = [r["filename"] for r in db.execute("SELECT filename FROM image_trash").fetchall()]
    _image_trash_burn(db, names)
    db.commit()
    return jsonify({"purged": len(names)})


@app.route("/api/memos/<int:memo_id>/duplicate", methods=["POST"])
def duplicate_memo(memo_id):
    db = get_db()
    src = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not src:
        return "", 404
    now = datetime.now(timezone.utc).isoformat()
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM memos").fetchone()[0]
    title = _row_get(src, "title", "") or ""
    new_title = (title + " (copie)") if title else ""
    cur = db.execute(
        "INSERT INTO memos (content, position, created_at, uid, updated_at, "
        "done, due_date, due_time, end_time, priority, subtasks, project_id, recurrence, emoji, location, "
        "title, assignees) "
        "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            src["content"], max_pos + 1, now, str(uuid.uuid4()), now,
            _row_get(src, "due_date", ""), _row_get(src, "due_time", ""),
            _row_get(src, "end_time", ""),  # [FESTIVAL-VOTE]
            _row_get(src, "priority", 0),
            _row_get(src, "subtasks", "[]"), _row_get(src, "project_id"),
            _row_get(src, "recurrence", ""), _row_get(src, "emoji", ""),
            _row_get(src, "location", ""), new_title, _row_get(src, "assignees", "[]"),
        ),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(_memo_dict(row)), 201


def _image_response(directory, filename):
    """[PHOTO-ROTATE-POLISH] Sert une image en REVALIDATION plutôt qu'en cache figé.

    Le nom d'un fichier ne change pas quand on pivote la photo : seul son contenu change. Avec
    l'ancien `max_age=86400`, le navigateur resservait donc l'image d'avant pendant 24 h — sans
    même demander. L'utilisateur croyait que sa sauvegarde n'avait pas pris, recliquait, et
    chaque clic re-pivotait pour de vrai (90 → 180 → 270). Le `?v=<secondes>` qui compensait
    côté front ne pouvait pas suffire : deux sauvegardes dans la même seconde donnent la même URL.

    `no-cache` ne veut pas dire « ne mets pas en cache » mais « revalide avant de servir » : le
    navigateur garde l'image et demande juste si elle a changé. Tant que non, `send_from_directory`
    répond **304** sans corps (l'ETag est dérivé du mtime et de la taille) — le coût est une
    requête vide, pas un transfert. Dès qu'une rotation réécrit le fichier, l'ETag change et la
    bonne image arrive du premier coup, dans la visionneuse comme sur la vignette.
    """
    resp = send_from_directory(directory, filename, max_age=0, conditional=True)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    name = os.path.basename(filename)
    if not SAFE_IMG_NAME.match(name):
        return "", 404
    # [IMAGE-THUMBS] ?size=t|s → dérivée servable si dispo, sinon original (compat totale).
    size = request.args.get("size")
    if size in DERIVED_SIZES:
        dname = _derived_ready(name, size)
        if dname:
            return _image_response(DERIVED_DIR, dname)
    return _image_response(UPLOAD_DIR, name)


@app.route("/api/image-exif/<name>")
def image_exif(name):
    # [IMAGE-EXIF] Métadonnées photo lues à la volée (propriétaire). Lecture seule,
    # rien stocké. Symétrique de /uploads/<name> : tout fichier valide est lisible.
    name = os.path.basename(name)
    if not SAFE_IMG_NAME.match(name):
        return "", 404
    return jsonify(_image_exif(name) or {})


@app.route("/api/memos/<int:memo_id>/images", methods=["POST"])
def add_memo_image(memo_id):
    db = get_db()
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify({"error": "image file required"}), 400
    name, err = _save_uploaded_image(f, ALLOWED_IMG_EXT)
    if err:
        return jsonify({"error": err}), 400
    try:
        images = json.loads(existing["images"] or "[]")
    except Exception:
        images = []
    images.append(name)
    db.execute(
        "UPDATE memos SET images = ?, updated_at = ? WHERE id = ?",
        (json.dumps(images), datetime.now(timezone.utc).isoformat(), memo_id),
    )
    db.commit()
    # [PHOTO-MAP] Persiste l'EXIF du fichier (lieu/date) pour le calque carte. Donnée
    # dérivée : aucune écriture sur le mémo. Géocodage caché, fait ici une seule fois.
    _record_image_meta(db, name, memo_id, existing["uid"])
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return jsonify(_memo_dict(row)), 201


@app.route("/api/memos/<int:memo_id>/images/<name>", methods=["DELETE"])
def delete_memo_image(memo_id, name):
    name = os.path.basename(name)
    db = get_db()
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    try:
        images = json.loads(existing["images"] or "[]")
    except Exception:
        images = []
    if name not in images:
        return jsonify({"error": "image not found"}), 404
    images = [n for n in images if n != name]
    # [IMAGE-TRASH] suppression DOUCE : le fichier survit 30 j (restaurable), seul son nom
    # quitte le mémo. deleted_by = '' → le propriétaire (résolu à l'affichage, pattern v19).
    _image_trash_put(db, existing, name, deleted_by="", share_id=None)
    db.execute(
        "UPDATE memos SET images = ?, updated_at = ? WHERE id = ?",
        (json.dumps(images), datetime.now(timezone.utc).isoformat(), memo_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return jsonify(_memo_dict(row))


# ─────────────────────── [PHOTO-ROTATE-SAVE] pivoter et ENREGISTRER ───────────────────────
# La visionneuse savait déjà pivoter (transform CSS), mais rien n'était persisté : à la
# fermeture, la photo repartait de travers. Cette route rend le geste durable.
#
# `Image.ROTATE_*` de Pillow tourne en sens ANTI-horaire, alors que `rotate(deg)` en CSS — donc
# les flèches de la visionneuse — tourne en sens HORAIRE. D'où le croisement 90↔270 ci-dessous :
# le confondre livrerait une fonctionnalité qui tourne dans le mauvais sens, ce qu'aucun test de
# dimensions ne verrait (un quart de tour et son inverse échangent tous deux largeur et hauteur).
# `transpose` plutôt que `rotate` : exact, sans ré-échantillonnage — la seule perte est celle du
# ré-encodage JPEG.
_ROTATE_TRANSPOSE = {}
if Image is not None:
    _ROTATE_TRANSPOSE = {90: Image.ROTATE_270, 180: Image.ROTATE_180, 270: Image.ROTATE_90}

ROTATABLE_EXT = ("jpg", "jpeg", "png", "webp")   # gif exclu : animé possible, jamais de dérivée


@app.route("/api/images/<name>/rotate", methods=["POST"])
def rotate_image(name):
    """[PHOTO-ROTATE-SAVE] Pivote physiquement l'image ORIGINALE d'un quart de tour (owner).

    Owner-only en v1, et c'est délibéré : il n'existe AUCUNE variante `/share/*` (invariant 5).
    Un invité ne réécrit pas le fichier du propriétaire — un geste de redressement est destructif
    au sens où il remplace l'original, contrairement à tout ce que `/share/*` autorise.

    Le point délicat est l'EXIF. Ce que l'utilisateur voit, c'est la dérivée, produite par
    `_gen_derived` qui applique `ImageOps.exif_transpose` : l'affiché vaut donc déjà
    « original redressé par son tag ». On cuit cette orientation dans les pixels, on applique la
    rotation demandée, puis on remet `Orientation = 1` — sans quoi la génération suivante
    re-tournerait par-dessus (double rotation). Le reste de l'EXIF est PRÉSERVÉ : les tags GPS et
    date alimentent la carte du projet, et redresser une photo ne la déplace ni ne la date à
    nouveau.
    """
    if Image is None:
        return jsonify({"error": "rotation indisponible (Pillow absent)"}), 503
    if not SAFE_IMG_NAME.match(name or ""):
        return jsonify({"error": "nom d'image invalide"}), 400
    ext = name.rsplit(".", 1)[-1].lower()
    if ext not in ROTATABLE_EXT:
        return jsonify({"error": "format non pivotable (gif animé)"}), 400
    try:
        angle = int((request.get_json(silent=True) or {}).get("angle")) % 360
    except (TypeError, ValueError):
        return jsonify({"error": "angle invalide"}), 400
    if angle not in _ROTATE_TRANSPOSE:
        return jsonify({"error": "angle invalide (90, 180 ou 270 attendus)"}), 400
    src = os.path.join(UPLOAD_DIR, name)
    if not os.path.isfile(src):
        return jsonify({"error": "not found"}), 404

    try:
        with Image.open(src) as im:
            fmt = im.format or ("PNG" if ext == "png" else "WEBP" if ext == "webp" else "JPEG")
            exif = im.getexif()                       # lu AVANT transpose (qui retire le tag)
            im = ImageOps.exif_transpose(im)          # les pixels deviennent ce qu'on voyait
            im = im.transpose(_ROTATE_TRANSPOSE[angle])
            exif[0x0112] = 1                          # Orientation neutralisée, GPS/date gardés
            kw = {}
            if fmt == "JPEG":
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                kw = {"quality": 92, "optimize": True, "exif": exif.tobytes()}
            elif fmt == "WEBP":
                kw = {"quality": 92, "exif": exif.tobytes()}
            im.save(src, fmt, **kw)                   # Option A : on écrase l'original
    except Exception:
        app.logger.warning("rotate: échec du traitement de %s", name)
        return jsonify({"error": "image illisible"}), 400

    # Les dérivées portent l'ancienne orientation : les purger NE SUFFIT PAS (`_gen_derived` est
    # idempotent et saute ce qui existe — mais surtout la vignette doit être droite tout de
    # suite, sans attendre qu'un affichage la regénère).
    _delete_derived(name)
    _gen_derived(name)
    return jsonify({"ok": True, "name": name, "rotated_at": int(time.time())})


# ─────────────────────────── [ATTACHMENTS] routes owner ───────────────────────────
def _owner_attach_url(r):
    return "/api/attachments/" + str(r["id"])


@app.route("/api/memos/<int:memo_id>/attachments", methods=["GET"])
def list_attachments(memo_id):
    db = get_db()
    if not db.execute("SELECT 1 FROM memos WHERE id = ?", (memo_id,)).fetchone():
        return jsonify({"error": "not found"}), 404
    return jsonify(_attachments_map(db, [memo_id], _owner_attach_url).get(memo_id, []))


@app.route("/api/memos/<int:memo_id>/attachments", methods=["POST"])
def add_attachment(memo_id):
    db = get_db()
    memo = db.execute("SELECT id, uid FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not memo:
        return jsonify({"error": "not found"}), 404
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    files = [f for f in files if f and f.filename]
    if not files:
        return jsonify({"error": "file required"}), 400
    now = datetime.now(timezone.utc).isoformat()
    added_names = []
    for f in files:
        info, err = _save_attachment(f)
        if err:
            return jsonify({"error": err}), 400
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', NULL)",
            (memo_id, memo["uid"], info["filename"], info["orig"], info["mime"], info["size"], 1 if info["preview"] else 0, now),
        )
        added_names.append(info["orig"])
    _attach_log_comment(db, memo, True, added_names, "moi", None)  # [ATTACHMENTS-COMMENT]
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (now, memo_id))
    db.commit()
    return jsonify(_attachments_map(db, [memo_id], _owner_attach_url).get(memo_id, [])), 201


@app.route("/api/attachments/<int:att_id>", methods=["GET"])
def download_attachment(att_id):
    db = get_db()
    r = db.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if not r:
        return "", 404
    return _serve_attachment_row(r, request.args.get("download") in ("1", "true", "yes"))


@app.route("/api/attachments/<int:att_id>", methods=["DELETE"])
def delete_attachment(att_id):
    db = get_db()
    r = db.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    _delete_attachment_file(r["filename"])
    db.execute("DELETE FROM attachments WHERE id = ?", (att_id,))
    memo = db.execute("SELECT id, uid FROM memos WHERE id = ?", (r["memo_id"],)).fetchone()
    if memo:
        _attach_log_comment(db, memo, False, [r["orig_name"] or r["filename"]], "moi", None)  # [ATTACHMENTS-COMMENT]
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), r["memo_id"]))
    db.commit()
    return "", 204


# ─────────────────────────── [MEMO-URLS] routes owner (v29) ───────────────────────────
def _live_memo(db, memo_id):
    """Le mémo s'il existe ET n'est pas en corbeille (un mémo en corbeille ne répond plus ses
    liens — invariant 7 : masqués, conservés)."""
    return db.execute(
        "SELECT id, uid, project_id FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''", (memo_id,)
    ).fetchone()


@app.route("/api/memos/<int:memo_id>/urls", methods=["GET"])
def list_memo_urls(memo_id):
    db = get_db()
    if not _live_memo(db, memo_id):
        return jsonify({"error": "not found"}), 404
    return jsonify(_memo_urls_map(db, [memo_id], _owner_name(db)).get(memo_id, []))


@app.route("/api/memos/<int:memo_id>/urls", methods=["POST"])
def add_memo_url(memo_id):
    db = get_db()
    memo = _live_memo(db, memo_id)
    if not memo:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    url = _clean_memo_url(data.get("url"))
    if not url:
        return jsonify({"error": "Seules les adresses http(s) sont acceptées (2048 caractères max)."}), 400
    row, err, code = _insert_memo_url(db, memo, url, _clean_url_label(data.get("label")), "",
                                      datetime.now(timezone.utc).isoformat())
    if err:
        return jsonify(err), code
    db.commit()
    return jsonify(_memo_url_dict(row, _owner_name(db))), 201


@app.route("/api/memos/<int:memo_id>/urls/<int:url_id>", methods=["PUT"])
def update_memo_url(memo_id, url_id):
    """`label` et/ou `position`. L'URL elle-même ne se modifie pas (retirer puis rattacher :
    c'est ce qui garde la dédup et l'aperçu cohérents)."""
    db = get_db()
    if not _live_memo(db, memo_id):
        return jsonify({"error": "not found"}), 404
    r = db.execute("SELECT * FROM memo_urls WHERE id = ? AND memo_id = ?", (url_id, memo_id)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    if "label" in data:
        db.execute("UPDATE memo_urls SET label = ? WHERE id = ?", (_clean_url_label(data.get("label")), url_id))
    if "position" in data:
        try:
            pos = max(0, int(data.get("position")))
        except (TypeError, ValueError):
            pos = r["position"] or 0
        # Réordonne la liste entière : l'item visé prend `pos`, les autres se resserrent (0..n-1).
        others = [x["id"] for x in db.execute(
            "SELECT id FROM memo_urls WHERE memo_id = ? AND id != ? ORDER BY position, id", (memo_id, url_id)
        ).fetchall()]
        others.insert(min(pos, len(others)), url_id)
        for i, uid_ in enumerate(others):
            db.execute("UPDATE memo_urls SET position = ? WHERE id = ?", (i, uid_))
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), memo_id))
    db.commit()
    fresh = db.execute("SELECT * FROM memo_urls WHERE id = ?", (url_id,)).fetchone()
    return jsonify(_memo_url_dict(fresh, _owner_name(db)))


@app.route("/api/memos/<int:memo_id>/urls/<int:url_id>", methods=["DELETE"])
def delete_memo_url(memo_id, url_id):
    db = get_db()
    if not _live_memo(db, memo_id):
        return jsonify({"error": "not found"}), 404
    r = db.execute("SELECT id FROM memo_urls WHERE id = ? AND memo_id = ?", (url_id, memo_id)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    db.execute("DELETE FROM memo_urls WHERE id = ?", (url_id,))
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), memo_id))
    db.commit()
    return "", 204


# ─────────────────── [FOLDER-ATTACHMENTS] pièces jointes de dossier (owner) ───────────────────
@app.route("/api/projects/<int:project_id>/attachments", methods=["GET"])
def list_project_attachments(project_id):
    db = get_db()
    if not _valid_project_id(db, project_id):
        return jsonify({"error": "not found"}), 404
    return jsonify(_project_attachments_list(db, project_id, _owner_attach_url))


@app.route("/api/projects/<int:project_id>/attachments", methods=["POST"])
def add_project_attachment(project_id):
    db = get_db()
    if not _valid_project_id(db, project_id):
        return jsonify({"error": "not found"}), 404
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    files = [f for f in files if f and f.filename]
    if not files:
        return jsonify({"error": "file required"}), 400
    now = datetime.now(timezone.utc).isoformat()
    for f in files:
        info, err = _save_attachment(f)
        if err:
            return jsonify({"error": err}), 400
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, project_id, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (0, '', ?, ?, ?, ?, ?, ?, ?, '', NULL)",
            (project_id, info["filename"], info["orig"], info["mime"], info["size"], 1 if info["preview"] else 0, now),
        )
    db.commit()
    return jsonify(_project_attachments_list(db, project_id, _owner_attach_url)), 201


# ─────────────────── [FILES-VIEW] vues « retrouver les fichiers » (owner) ───────────────────
def _owner_img_url(name):
    return "/uploads/" + name


@app.route("/api/projects/<int:project_id>/files", methods=["GET"])
def project_files(project_id):
    db = get_db()
    if not _valid_project_id(db, project_id):
        return jsonify({"error": "not found"}), 404
    subtree = request.args.get("subtree", "1") not in ("0", "false", "no")
    pids = _project_descendants(db, project_id) if subtree else [project_id]
    ph = ",".join("?" * len(pids))
    memos = db.execute(
        f"SELECT id, project_id, title, content, images FROM memos "
        f"WHERE project_id IN ({ph}) AND COALESCE(deleted_at, '') = '' ORDER BY position, id", pids
    ).fetchall()
    return jsonify(_collect_files(db, memos, pids, lambda i: "/api/attachments/" + str(i), _owner_img_url))


@app.route("/api/files", methods=["GET"])
def all_files():
    db = get_db()
    pids = [r["id"] for r in db.execute("SELECT id FROM projects").fetchall()]
    memos = db.execute(
        "SELECT id, project_id, title, content, images FROM memos "
        "WHERE COALESCE(deleted_at, '') = '' ORDER BY position, id"
    ).fetchall()
    return jsonify(_collect_files(db, memos, pids, lambda i: "/api/attachments/" + str(i), _owner_img_url))


# ─────────────────── [PHOTO-BATCH-DOWNLOAD] téléchargement en .zip d'un lot ───────────────────
# Récupère d'un coup, en .zip, les fichiers d'un mémo OU d'un dossier (récursif optionnel). DEUX
# stocks de fichiers coexistent et sont affichés dans l'app : la table `attachments` (tout type,
# V22) et la colonne legacy `memos.images` (photos EXIF/carte). Le filtre « photos » = UNION
# (attachments mime image/* + toutes les images legacy). Le zip est construit sur un fichier
# TEMPORAIRE (jamais 300 Mo en RAM), streamé par send_file puis supprimé (after_this_request).
# ZIP_STORED : les médias sont déjà compressés → pas de re-compression coûteuse sur le Zimaboard.
def _zip_seg(s, fallback="fichier"):
    """Segment de chemin de zip assaini : jamais de séparateur, ni HTML, ni chemin absolu."""
    base = os.path.basename(str(s or "")).strip().replace("/", "_").replace("\\", "_")
    base = re.sub(r"[^\w.\- ]", "_", base).strip(". ")[:120]
    return base or fallback


def _memo_zip_files(db, memo_row, scope):
    """[{disk, name}] des fichiers d'un mémo pour `scope` ('all'|'photos'). Union attachments +
    images legacy ; ne renvoie QUE les binaires réellement présents sur le volume (tolérant)."""
    photos_only = scope != "all"
    out, seen = [], set()
    for r in db.execute(
        "SELECT * FROM attachments WHERE memo_id = ? ORDER BY id", (memo_row["id"],)
    ).fetchall():
        mime = r["mime"] or ""
        if photos_only and not mime.startswith("image/"):
            continue
        disk = os.path.basename(r["filename"] or "")
        if not SAFE_ATTACH_NAME.match(disk) or disk in seen:
            continue
        path = os.path.join(UPLOAD_DIR, disk)
        if not os.path.isfile(path):
            continue
        seen.add(disk)
        out.append({"disk": path, "name": r["orig_name"] or disk})
    try:
        imgs = json.loads(memo_row["images"] or "[]")  # legacy : toujours des photos
    except Exception:
        imgs = []
    for name in imgs:
        disk = os.path.basename(str(name or ""))
        if not SAFE_IMG_NAME.match(disk) or disk in seen:
            continue
        path = os.path.join(UPLOAD_DIR, disk)
        if not os.path.isfile(path):
            continue
        seen.add(disk)
        out.append({"disk": path, "name": disk})
    return out


# ─────────────────── [FILES-VIEW] agrégation « retrouver les fichiers » ───────────────────
def _project_crumb(db, project_id, cache):
    """Fil d'Ariane racine→dossier : [{id, name, emoji}]. Mémoïsé par appel (anti-boucle)."""
    if project_id in cache:
        return cache[project_id]
    chain, cur, guard = [], project_id, 0
    while cur is not None and guard < 60:
        r = db.execute("SELECT id, name, emoji, parent_id FROM projects WHERE id = ?", (cur,)).fetchone()
        if not r:
            break
        chain.append({"id": r["id"], "name": r["name"], "emoji": r["emoji"] or ""})
        cur = r["parent_id"]
        guard += 1
    chain.reverse()
    cache[project_id] = chain
    return chain


def _collect_files(db, memo_rows, project_ids, att_url, img_url):
    """[FILES-VIEW] Agrège en une liste plate : pièces jointes de DOSSIER (project_ids), pièces
    jointes de MÉMO + images legacy (memo_rows). Chaque entrée porte sa SOURCE (type + id cible +
    fil d'Ariane cliquable) pour « retrouver facilement ». URLs construites par les callbacks
    (owner / invité). Les images legacy sont toujours des photos (mime image/*)."""
    cache = {}
    out = []
    pset = list(project_ids or [])
    if pset:
        ph = ",".join("?" * len(pset))
        for a in db.execute(f"SELECT * FROM attachments WHERE project_id IN ({ph}) ORDER BY id", pset).fetchall():
            crumb = _project_crumb(db, a["project_id"], cache)
            out.append({
                "kind": "attachment", "id": a["id"], "filename": a["filename"],
                "orig_name": a["orig_name"] or a["filename"], "mime": a["mime"] or "",
                "size": a["size"] or 0, "preview": bool(a["preview"]), "created_at": a["created_at"] or "",
                "url": att_url(a["id"]),
                "source": {"type": "project", "id": a["project_id"],
                           "title": crumb[-1]["name"] if crumb else "", "crumb": crumb},
            })
    mids = [m["id"] for m in memo_rows]
    att_by_mid = {}
    if mids:
        phm = ",".join("?" * len(mids))
        for a in db.execute(f"SELECT * FROM attachments WHERE memo_id IN ({phm}) ORDER BY id", mids).fetchall():
            att_by_mid.setdefault(a["memo_id"], []).append(a)
    for m in memo_rows:
        crumb = _project_crumb(db, m["project_id"], cache) if m["project_id"] else []
        title = m["title"] or _text_excerpt(m["content"]) or ("Mémo #" + str(m["id"]))
        src = {"type": "memo", "id": m["id"], "title": title, "crumb": crumb}
        for a in att_by_mid.get(m["id"], []):
            out.append({
                "kind": "attachment", "id": a["id"], "filename": a["filename"],
                "orig_name": a["orig_name"] or a["filename"], "mime": a["mime"] or "",
                "size": a["size"] or 0, "preview": bool(a["preview"]), "created_at": a["created_at"] or "",
                "url": att_url(a["id"]), "source": src,
            })
        try:
            imgs = json.loads(m["images"] or "[]")
        except Exception:
            imgs = []
        for name in imgs:
            nm = os.path.basename(str(name or ""))
            if not SAFE_IMG_NAME.match(nm):
                continue
            out.append({
                "kind": "image", "id": None, "filename": nm, "orig_name": nm,
                "mime": "image/*", "size": 0, "preview": True, "created_at": "",
                "url": img_url(nm), "source": src,
            })
    return out


def _project_path_names(db, root_id, project_id):
    """Noms de dossiers assainis de l'enfant de `root_id` jusqu'à `project_id` inclus (vide si
    project_id == root_id). Anti-boucle par garde de profondeur."""
    chain, cur, guard = [], project_id, 0
    while cur is not None and cur != root_id and guard < 60:
        r = db.execute("SELECT name, parent_id FROM projects WHERE id = ?", (cur,)).fetchone()
        if not r:
            break
        chain.append(_zip_seg(r["name"], "dossier"))
        cur = r["parent_id"]
        guard += 1
    chain.reverse()
    return chain


def _project_zip_entries(db, root_id, scope, include_subs):
    """[{disk, arc}] pour un dossier : arborescence lisible SousDossier/TitreMémo/fichier.
    include_subs=False → uniquement les mémos DIRECTEMENT dans le dossier."""
    pids = _project_descendants(db, root_id) if include_subs else [root_id]
    ph = ",".join("?" * len(pids))
    rows = db.execute(
        f"SELECT * FROM memos WHERE project_id IN ({ph}) AND COALESCE(deleted_at, '') = '' "
        "ORDER BY position, id",
        pids,
    ).fetchall()
    entries = []
    for m in rows:
        files = _memo_zip_files(db, m, scope)
        if not files:
            continue
        title = _zip_seg(m["title"] or _text_excerpt(m["content"]) or ("memo-" + str(m["id"])), "memo-" + str(m["id"]))
        folder = "/".join(_project_path_names(db, root_id, m["project_id"]) + [title])
        for f in files:
            entries.append({"disk": f["disk"], "arc": folder + "/" + _zip_seg(f["name"])})
    # [FOLDER-ATTACHMENTS] fichiers rattachés aux dossiers eux-mêmes → à la racine du dossier.
    photos_only = scope != "all"
    for pid in pids:
        prefix = _project_path_names(db, root_id, pid)
        for r in db.execute("SELECT * FROM attachments WHERE project_id = ? ORDER BY id", (pid,)).fetchall():
            if photos_only and not (r["mime"] or "").startswith("image/"):
                continue
            disk = os.path.basename(r["filename"] or "")
            if not SAFE_ATTACH_NAME.match(disk):
                continue
            path = os.path.join(UPLOAD_DIR, disk)
            if not os.path.isfile(path):
                continue
            entries.append({"disk": path, "arc": "/".join(prefix + [_zip_seg(r["orig_name"] or disk)])})
    return entries


def _memo_zip_entries(db, memo_row, scope):
    """[{disk, arc}] à plat pour un mémo (arc = nom d'origine assaini)."""
    return [{"disk": f["disk"], "arc": _zip_seg(f["name"])} for f in _memo_zip_files(db, memo_row, scope)]


def _send_zip(entries, base_name):
    """Construit un zip temporaire (dédup des collisions d'arc), le streame en pièce jointe puis
    le supprime. base_name → nom du fichier ; send_file/Werkzeug encode RFC 5987 (accents OK)."""
    if not entries:
        return "", 404
    tmp = tempfile.NamedTemporaryFile(prefix="dashzip_", suffix=".zip", delete=False)
    tmp.close()
    try:
        with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            used = set()
            for e in entries:
                arc = e["arc"]
                if arc in used:
                    root, ext = os.path.splitext(arc)
                    i = 2
                    while f"{root} ({i}){ext}" in used:
                        i += 1
                    arc = f"{root} ({i}){ext}"
                used.add(arc)
                zf.write(e["disk"], arc)
    except Exception:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
        return "", 500

    @after_this_request
    def _cleanup(resp):
        try:
            os.remove(tmp.name)
        except OSError:
            pass
        return resp

    return send_file(
        tmp.name, mimetype="application/zip", as_attachment=True,
        download_name=_zip_seg(base_name, "fichiers") + ".zip", max_age=0,
    )


def _zip_scope(args):
    return "all" if args.get("scope") == "all" else "photos"


def _zip_subs(args):
    return args.get("subprojects", "1") not in ("0", "false", "no")


def _zip_base(label, scope, fallback):
    return (label or fallback) + ("-fichiers" if scope == "all" else "-photos")


@app.route("/api/memos/<int:memo_id>/download.zip")
def download_memo_zip(memo_id):
    db = get_db()
    row = db.execute(
        "SELECT * FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''", (memo_id,)
    ).fetchone()
    if not row:
        return "", 404
    scope = _zip_scope(request.args)
    base = _zip_base(row["title"] or _text_excerpt(row["content"]), scope, "memo-" + str(memo_id))
    return _send_zip(_memo_zip_entries(db, row, scope), base)


@app.route("/api/projects/<int:project_id>/download.zip")
def download_project_zip(project_id):
    db = get_db()
    proj = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not proj:
        return "", 404
    scope = _zip_scope(request.args)
    entries = _project_zip_entries(db, project_id, scope, _zip_subs(request.args))
    return _send_zip(entries, _zip_base(proj["name"], scope, "dossier-" + str(project_id)))


# ─────────────────────────── [MEMO-PRINT] vue imprimable (owner) ───────────────────────────
# v1 de [MEMO-PDF] : une page HTML autonome, sans JS, que le NAVIGATEUR transforme en PDF
# (⌘P / « Enregistrer en PDF »). Lecture seule, owner seulement (derrière Authelia) : AUCUNE
# route /share/**/print (invariant 5). Mémos hors corbeille uniquement (invariant 7). Les <img>
# du contenu Quill sont retirées (pas de réseau en avion) et remplacées par « 📎 n fichier(s) ».
# [MEMO-PDF v2] Le même rendu nourrit le PDF serveur (WeasyPrint) : `_print_context` construit les
# données UNE fois, `_print_html` les rend ; l'empreinte du cache est calculée sur ces données.
# Incrémenter PRINT_TEMPLATE_VERSION à chaque changement de `templates/print.html` : tous les PDF
# en cache deviennent périmés et le sweep les régénère.
PRINT_TEMPLATE_VERSION = 1
_PRINT_MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
_PRINT_DAYS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
_PRINT_STRIP_RE = re.compile(r"<img\b[^>]*>|<script\b.*?</script\s*>|<script\b[^>]*>", re.I | re.S)


def _print_day(s, weekday=True):
    """'2026-11-03' → 'mar. 3 nov.' (ou '3 nov.' sans le jour). Chaîne invalide → telle quelle."""
    try:
        d = date.fromisoformat((s or "")[:10])
    except ValueError:
        return s or ""
    txt = "%d %s" % (d.day, _PRINT_MONTHS[d.month - 1])
    return (_PRINT_DAYS[d.weekday()] + " " + txt) if weekday else txt


def _print_memo(m):
    """Enrichit un dict mémo (owner `_memo_dict` ou invité `_share_memo_dict`) des champs
    d'affichage du gabarit print.html."""
    when = ""
    if m.get("due_date"):
        when = _print_day(m["due_date"])
        if m.get("due_end") and m["due_end"] > m["due_date"]:
            when = _print_day(m["due_date"], False) + " → " + _print_day(m["due_end"], False)
        if m.get("due_time"):
            when += " · " + m["due_time"]
            if m.get("end_time"):
                when += "–" + m["end_time"]
    m["print_when"] = when
    m["print_body"] = _PRINT_STRIP_RE.sub("", m.get("content") or "")
    m["print_files"] = len(m.get("images") or []) + len(m.get("attachments") or [])
    return m


def _print_memos(db, where, args, guest=False):
    """Mémos hors corbeille enrichis (urls, PJ). Owner : `_memo_dict` (même sérialisation que
    l'API). Invité : `_share_memo_dict`, la projection STRICTE de share_data (invariant 5)."""
    rows = db.execute(
        "SELECT * FROM memos WHERE COALESCE(deleted_at, '') = '' AND " + where + " ORDER BY position, id",
        args,
    ).fetchall()
    ids = [r["id"] for r in rows]
    owner_name = _owner_name(db)
    umap = _memo_urls_map(db, ids, owner_name)
    amap = _attachments_map(db, ids, lambda r: "/api/attachments/" + str(r["id"]))
    out = []
    for r in rows:
        if guest:
            d = _share_memo_dict(r, urls=umap.get(r["id"], []))
            d["attachments"] = [{} for _ in amap.get(r["id"], [])]   # le compte seul
        else:
            d = _memo_dict(r, owner_name)
            d["urls"] = umap.get(d["id"], [])
            d["attachments"] = amap.get(d["id"], [])
        out.append(_print_memo(d))
    return out


def _print_folder_order(db, root_id):
    """Sous-arbre en ordre d'arbre : parent avant ses enfants, frères par `position`.
    Mêmes ids que `_project_descendants`, ordre lisible en plus (sommaire + sections)."""
    allowed = set(_project_descendants(db, root_id))
    kids = {}
    for r in db.execute("SELECT id, parent_id FROM projects ORDER BY position, id").fetchall():
        if r["id"] in allowed:
            kids.setdefault(r["parent_id"], []).append(r["id"])
    order, stack = [], [root_id]
    while stack:
        pid = stack.pop()
        order.append(pid)
        stack.extend(reversed([k for k in kids.get(pid, []) if k != root_id and k not in order]))
    return order


def _print_folders(db):
    return {r["id"]: dict(r) for r in db.execute("SELECT id, uid, name, emoji, parent_id FROM projects").fetchall()}


def _print_path(folders, pid, stop=None):
    """Chemin « A › B › C » jusqu'à la racine — ou jusqu'à `stop` inclus (périmètre invité :
    jamais le nom d'un dossier PARENT de la cible partagée)."""
    names, guard = [], 0
    while pid in folders and guard < 60:
        names.append(folders[pid]["name"])
        if pid == stop:
            break
        pid = folders[pid]["parent_id"]
        guard += 1
    return " › ".join(reversed(names))


def _print_label(folders, pid):
    f = folders.get(pid)
    return ((f.get("emoji") or "") + " " + f["name"]).strip() if f else "Inbox"


def _print_context(db, kind, target_id, share=None):
    """Données du gabarit print.html (SANS la date du jour, pour que l'empreinte n'en dépende pas),
    ou None si la cible n'existe pas / est en corbeille / sort du périmètre de `share`."""
    folders = _print_folders(db)
    guest = share is not None
    if kind == "project":
        if target_id not in folders:
            return None
        stop = None
        if guest:
            if share["kind"] != "project" or target_id not in set(_project_descendants(db, share["target_id"])):
                return None
            stop = share["target_id"]
        order = _print_folder_order(db, target_id)
        memos = _print_memos(db, "project_id IN (%s)" % ",".join("?" * len(order)), order, guest)
        for m in memos:
            m["print_folder"] = _print_label(folders, m.get("project_id"))
        dated = sorted((m for m in memos if m.get("due_date")),
                       key=lambda m: (m["due_date"], m.get("due_time") or "", m.get("position") or 0, m["id"]))
        days = []
        for m in dated:
            if not days or days[-1]["date"] != m["due_date"]:
                days.append({"date": m["due_date"], "label": _print_day(m["due_date"]), "memos": []})
            days[-1]["memos"].append(m)
        sections, n = [], 1
        for pid in order:
            ms = [m for m in memos if m.get("project_id") == pid]
            if not ms:
                continue
            n += 1
            ms.sort(key=lambda m: (m.get("due_date") or "9999", m.get("position") or 0, m["id"]))
            sections.append({"id": pid, "num": n, "label": _print_label(folders, pid),
                             "path": _print_path(folders, pid, stop), "memos": ms})
        return {"mode": "project", "title": folders[target_id]["name"],
                "heading": _print_label(folders, target_id), "n_memos": len(memos),
                "n_folders": len(order), "days": days, "sections": sections}
    if guest and target_id not in {m["id"] for m in _share_scope_memos(db, share)}:
        return None
    memos = _print_memos(db, "id = ?", (target_id,), guest)
    if not memos:
        return None
    m = memos[0]
    if not guest:
        m["print_folder"] = _print_path(folders, m.get("project_id")) or "Inbox"
    elif share["kind"] == "project":
        m["print_folder"] = _print_path(folders, m.get("project_id"), share["target_id"])
    else:
        m["print_folder"] = ""                        # mémo partagé seul : son dossier est hors périmètre
    title = m.get("title") or _text_excerpt(m.get("content")) or "(sans titre)"
    return {"mode": "memo", "title": title, "heading": ((m.get("emoji") or "") + " " + title).strip(), "memo": m}


def _print_html(ctx):
    return render_template("print.html", today=date.today().strftime("%d/%m/%Y"), **ctx)


def _print_response(html):
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/print/project/<int:project_id>")
def print_project(project_id):
    ctx = _print_context(get_db(), "project", project_id)
    return _print_response(_print_html(ctx)) if ctx else ("", 404)


@app.route("/print/memo/<int:memo_id>")
def print_memo(memo_id):
    ctx = _print_context(get_db(), "memo", memo_id)
    return _print_response(_print_html(ctx)) if ctx else ("", 404)


# ─────────────────────────── [MEMO-PDF v2] PDF serveur + cache ───────────────────────────
# Le PDF = `print.html` passé à WeasyPrint, en A5 (le @page du gabarit). Rangé dans
# `uploads/pdf/` (même volume, JAMAIS exporté : donnée dérivée recalculable comme `derived/`), suivi
# par la table additive `pdf_cache`. « À jour » = empreinte identique ET fichier présent. L'empreinte
# est le sha256 des DONNÉES du gabarit (contenu, structure, chemins) + PRINT_TEMPLATE_VERSION (+ le
# partage et son rôle pour un PDF invité) : elle bouge exactement quand le PDF changerait.
# WeasyPrint est importé PARESSEUSEMENT : sans Pango (dev), l'app démarre, le PDF répond 503 et la
# v1 Imprimer reste là. Deux garde-fous mémoire : un rendu à la fois par processus (`_PDF_LOCK`) et
# un CLAIM en base entre workers gunicorn (même doctrine que [LINK-OG] : la ligne se réserve par
# `claimed_at`, et une réservation plus vieille que PDF_CLAIM_TTL est reprise).
PDF_CLAIM_TTL = 120          # s — au-delà, un worker mort en plein rendu est considéré perdu
PDF_WAIT = 90                # s — attente max d'une génération tenue par un autre worker
PDF_SWEEP_EVERY = 600        # s — 10 min entre deux passages du sweep
PDF_SWEEP_MAX = 20           # générations max par passage
_PDF_LOCK = threading.Lock()
_WEASY = []                  # cache de l'import paresseux : [module] ou [None]
PDF_UNAVAILABLE = "PDF indisponible sur cette installation"


class PdfBusy(Exception):
    """La cible est en cours de génération par un autre worker depuis trop longtemps."""


def _weasy():
    """Le module weasyprint, ou None s'il (ou une de ses libs système) manque. Mis en cache."""
    if not _WEASY:
        try:
            import weasyprint  # noqa: import paresseux VOLONTAIRE (voir l'en-tête de section)
            _WEASY.append(weasyprint)
        except Exception:
            _WEASY.append(None)
    return _WEASY[0]


def _pdf_dir():
    return os.path.join(UPLOAD_DIR, "pdf")


def _pdf_filename(db, kind, target_id, share_id=0):
    table = "projects" if kind == "project" else "memos"
    r = db.execute(f"SELECT uid FROM {table} WHERE id = ?", (target_id,)).fetchone()
    uid = (_row_get(r, "uid", "") if r else "") or str(target_id)
    return ("share-%d-" % share_id if share_id else "") + "%s-%s.pdf" % (kind, uid)


def _pdf_fingerprint(ctx, share=None):
    payload = {"v": PRINT_TEMPLATE_VERSION, "ctx": ctx,
               "share": [share["id"], _row_get(share, "role", "")] if share is not None else None}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def _pdf_write(html, path):
    """Rend `html` en PDF vers `path`, de façon atomique (temp + os.replace)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp-%d" % os.getpid()
    try:
        _weasy().HTML(string=html, base_url=app.root_path).write_pdf(tmp)
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _pdf_row(db, kind, target_id, share_id):
    return db.execute("SELECT * FROM pdf_cache WHERE kind = ? AND target_id = ? AND share_id = ?",
                      (kind, target_id, share_id)).fetchone()


def _pdf_status(db, kind, target_id, share=None):
    """{fresh, generated_at, size} — ou None si la cible n'existe pas / sort du périmètre."""
    ctx = _print_context(db, kind, target_id, share)
    if ctx is None:
        return None
    sid = share["id"] if share is not None else 0
    row = _pdf_row(db, kind, target_id, sid)
    path = os.path.join(_pdf_dir(), _pdf_filename(db, kind, target_id, sid))
    fresh = bool(row and row["fingerprint"] == _pdf_fingerprint(ctx, share) and os.path.isfile(path))
    return {"fresh": fresh, "generated_at": (row["generated_at"] if row else "") or "",
            "size": (row["size"] if row else 0) or 0, "enabled": _weasy() is not None}


def _pdf_ensure(db, kind, target_id, share=None, force=False):
    """Garantit un PDF à jour et rend (chemin, empreinte, titre), ou None (404). Lève PdfBusy si un
    autre worker tient la cible plus de PDF_WAIT secondes."""
    ctx = _print_context(db, kind, target_id, share)
    if ctx is None:
        return None
    fp = _pdf_fingerprint(ctx, share)
    sid = share["id"] if share is not None else 0
    name = _pdf_filename(db, kind, target_id, sid)
    path = os.path.join(_pdf_dir(), name)
    db.execute("INSERT OR IGNORE INTO pdf_cache (kind, target_id, share_id, filename) VALUES (?, ?, ?, ?)",
               (kind, target_id, sid, name))
    db.commit()
    fin = time.time() + PDF_WAIT
    while True:
        row = _pdf_row(db, kind, target_id, sid)
        if not force and row and row["fingerprint"] == fp and os.path.isfile(path):
            return path, fp, ctx["title"]
        now = datetime.now(timezone.utc)
        pris = db.execute(
            "UPDATE pdf_cache SET claimed_at = ? WHERE kind = ? AND target_id = ? AND share_id = ? "
            "AND (COALESCE(claimed_at, '') = '' OR claimed_at < ?)",
            (now.isoformat(), kind, target_id, sid, (now - timedelta(seconds=PDF_CLAIM_TTL)).isoformat()),
        )
        db.commit()
        if pris.rowcount:
            break
        if time.time() > fin:
            raise PdfBusy()
        time.sleep(0.25)
        force = False   # un autre worker génère : ce qu'il produira vaut le « force » demandé
    try:
        html = _print_html(ctx)
        with _PDF_LOCK:
            _pdf_write(html, path)
        db.execute(
            "UPDATE pdf_cache SET fingerprint = ?, generated_at = ?, size = ?, filename = ?, claimed_at = '' "
            "WHERE kind = ? AND target_id = ? AND share_id = ?",
            (fp, datetime.now(timezone.utc).isoformat(), os.path.getsize(path), name, kind, target_id, sid),
        )
        db.commit()
    except BaseException:
        db.execute("UPDATE pdf_cache SET claimed_at = '' WHERE kind = ? AND target_id = ? AND share_id = ?",
                   (kind, target_id, sid))
        db.commit()
        raise
    return path, fp, ctx["title"]


def _pdf_ensure_standalone(kind, target_id, share=None, force=False):
    """`_pdf_ensure` hors requête (sweep, autre worker) : sa propre connexion + contexte Flask."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        with app.app_context():
            return _pdf_ensure(conn, kind, target_id, share, force)
    finally:
        conn.close()


def _pdf_forget(db, kind=None, target_id=None, share_id=None):
    """Purge fichiers + lignes : d'une cible (tous partages confondus) ou d'un partage."""
    if share_id is not None:
        rows = db.execute("SELECT * FROM pdf_cache WHERE share_id = ?", (share_id,)).fetchall()
    else:
        rows = db.execute("SELECT * FROM pdf_cache WHERE kind = ? AND target_id = ?", (kind, target_id)).fetchall()
    for r in rows:
        nom = os.path.basename(r["filename"] or "")
        if nom:
            try:
                os.remove(os.path.join(_pdf_dir(), nom))
            except OSError:
                pass
        db.execute("DELETE FROM pdf_cache WHERE kind = ? AND target_id = ? AND share_id = ?",
                   (r["kind"], r["target_id"], r["share_id"]))


def _pdf_send(res):
    path, fp, title = res
    resp = send_file(path, mimetype="application/pdf", as_attachment=True,
                     download_name=(title or "document") + ".pdf", etag=False, max_age=0)
    resp.headers["ETag"] = '"%s"' % fp
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _pdf_route(kind, target_id, share=None):
    if _weasy() is None:
        return PDF_UNAVAILABLE, 503
    try:
        res = _pdf_ensure(get_db(), kind, target_id, share, force=request.args.get("force") == "1")
    except PdfBusy:
        return "PDF en cours de génération, réessaie dans un instant", 503
    return _pdf_send(res) if res else ("", 404)


@app.route("/api/projects/<int:project_id>/pdf")
def project_pdf(project_id):
    return _pdf_route("project", project_id)


@app.route("/api/memos/<int:memo_id>/pdf")
def memo_pdf(memo_id):
    return _pdf_route("memo", memo_id)


@app.route("/api/projects/<int:project_id>/pdf/status")
def project_pdf_status(project_id):
    st = _pdf_status(get_db(), "project", project_id)
    return jsonify(st) if st else (jsonify({"error": "not found"}), 404)


@app.route("/api/memos/<int:memo_id>/pdf/status")
def memo_pdf_status(memo_id):
    st = _pdf_status(get_db(), "memo", memo_id)
    return jsonify(st) if st else (jsonify({"error": "not found"}), 404)


# Invité (invariant 5) : sous /share/*, jeton seul (lecture, comme le .zip), la cible doit être dans
# le périmètre ; rendu avec la PROJECTION invitée, dans un fichier À PART (share-<id>-…). Pas de
# sweep pour les invités : génération à la demande seulement.
@app.route("/share/<token>/project/<int:project_id>/pdf")
def share_project_pdf(token, project_id):
    share = _share_by_token(get_db(), token)
    return _pdf_route("project", project_id, share) if share else ("", 404)


@app.route("/share/<token>/memo/<int:memo_id>/pdf")
def share_memo_pdf(token, memo_id):
    share = _share_by_token(get_db(), token)
    return _pdf_route("memo", memo_id, share) if share else ("", 404)


def _pdf_sweep(limit=PDF_SWEEP_MAX, pause=1.0):
    """Régénère les PDF owner périmés ou absents : tous les dossiers qui ont au moins un mémo
    (sous-arbre compris), et les mémos modifiés depuis 24 h ou déjà demandés une fois. Un à la fois,
    `pause` entre deux, au plus `limit` par passage. Rend le nombre généré. Ne lève jamais."""
    if _weasy() is None:
        return 0
    try:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
    except Exception:
        return 0
    fait = 0
    try:
        with app.app_context():
            pleins = {r[0] for r in conn.execute(
                "SELECT DISTINCT project_id FROM memos WHERE COALESCE(deleted_at, '') = '' AND project_id IS NOT NULL")}
            cibles = []
            for r in conn.execute("SELECT id FROM projects ORDER BY position, id").fetchall():
                if pleins.intersection(_project_descendants(conn, r["id"])):
                    cibles.append(("project", r["id"]))
            hier = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            for r in conn.execute(
                "SELECT id FROM memos WHERE COALESCE(deleted_at, '') = '' AND (COALESCE(updated_at, '') >= ? "
                "OR id IN (SELECT target_id FROM pdf_cache WHERE kind = 'memo' AND share_id = 0)) ORDER BY id",
                (hier,),
            ).fetchall():
                cibles.append(("memo", r["id"]))
            for kind, tid in cibles:
                if fait >= limit:
                    break
                try:
                    st = _pdf_status(conn, kind, tid)
                    if not st or st["fresh"]:
                        continue
                    _pdf_ensure(conn, kind, tid)
                    fait += 1
                except Exception:
                    continue
                if pause:
                    time.sleep(pause)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return fait


def _pdf_loop():
    """Thread daemon : sommeil initial (jamais pendant les tests, qui posent aussi PDF_SWEEP=0),
    puis un passage toutes les 10 min."""
    if os.environ.get("PDF_SWEEP", "1") == "0":
        return
    time.sleep(60)
    while True:
        n = _pdf_sweep()
        if n:
            try:
                app.logger.info("[MEMO-PDF] sweep : %d PDF régénéré(s)", n)
            except Exception:
                pass
        time.sleep(PDF_SWEEP_EVERY)


@app.route("/api/history", methods=["GET"])
def list_history():
    rows = (
        get_db()
        .execute(
            "SELECT id, memo_uid, content, project, done_at FROM memo_history "
            "ORDER BY done_at DESC, id DESC"
        )
        .fetchall()
    )
    return jsonify([dict(r) for r in rows])


@app.route("/api/history", methods=["DELETE"])
def purge_history():
    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM memo_history").fetchone()[0]
    db.execute("DELETE FROM memo_history")
    db.commit()
    return jsonify({"purged": count})


@app.route("/api/memos/reorder", methods=["POST"])
def reorder_memos():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    db = get_db()
    for pos, mid in enumerate(ids):
        db.execute("UPDATE memos SET position=? WHERE id=?", (pos, mid))
    db.commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- utils


def _normalize_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    return url if urlparse(url).scheme else "http://" + url


def _valid_category_id(db, cat_id):
    if cat_id in (None, "", 0):
        return None
    row = db.execute("SELECT id FROM categories WHERE id = ?", (cat_id,)).fetchone()
    return row["id"] if row else None


def _check_url(url, timeout=3):
    if not url:
        return "unknown"
    try:
        r = requests.get(url, timeout=timeout, allow_redirects=True, verify=False)
        return "online" if r.status_code < 500 else "offline"
    except Exception:
        return "offline"


_favicon_cache = {}


@app.route("/api/favicon/<int:link_id>", methods=["GET"])
def link_favicon(link_id):
    if link_id in _favicon_cache:
        cached = _favicon_cache[link_id]
        if cached is None:
            return "", 404
        return Response(
            cached[0], mimetype=cached[1], headers={"Cache-Control": "max-age=86400"}
        )
    row = get_db().execute(
        "SELECT url_local, url_public FROM links WHERE id = ?", (link_id,)
    ).fetchone()
    if not row:
        return "", 404
    for base in (row["url_local"], row["url_public"]):
        if not base:
            continue
        try:
            r = requests.get(
                base.rstrip("/") + "/favicon.ico",
                timeout=3,
                allow_redirects=True,
                verify=False,
            )
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
            if r.ok and r.content and ("image" in ctype or "icon" in ctype):
                _favicon_cache[link_id] = (r.content, ctype or "image/x-icon")
                return Response(
                    r.content,
                    mimetype=ctype or "image/x-icon",
                    headers={"Cache-Control": "max-age=86400"},
                )
        except Exception:
            pass
    _favicon_cache[link_id] = None
    return "", 404


@app.route("/api/links/status", methods=["GET"])
def links_status():
    rows = get_db().execute("SELECT id, url_public, url_local FROM links").fetchall()
    tasks = []
    for r in rows:
        tasks.append((r["id"], "public", r["url_public"]))
        tasks.append((r["id"], "local", r["url_local"]))
    with ThreadPoolExecutor(max_workers=20) as ex:
        statuses = list(ex.map(_check_url, [u for _, _, u in tasks]))
    result = {}
    for (lid, kind, _), st in zip(tasks, statuses):
        result.setdefault(str(lid), {})[kind] = st
    return jsonify(result)


# ---------------------------------------------------------------- shares


def _text_excerpt(raw, n=80):
    """Extrait TEXTE d'un contenu de mémo (titres dérivés : vue Fichiers, noms de zip, libellés
    de partage…). ⚠️ Le paramètre s'appelait `html` et masquait le MODULE `html` — d'où l'absence
    de `unescape` ici alors que `_memo_link_title` en fait un : une apostrophe tapée dans Quill
    ressortait en « &#39; » jusque dans les noms de fichiers du zip. Même ordre que
    `_memo_link_title` : on retire les balises D'ABORD, on désescape ENSUITE (sinon un
    « &lt;b&gt; » écrit par l'utilisateur redeviendrait une balise avant d'être retiré).
    Sortie = texte pur, consommée en `textContent` côté client — jamais en `innerHTML`."""
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n]


def _share_by_token(db, token):
    if not token or len(token) < 16:
        return None
    return db.execute("SELECT * FROM shares WHERE token = ?", (token,)).fetchone()


# ─────────────────── [GUEST-ROLES V2 · T1] CAPACITÉS atomiques — le moteur ───────────────────
# Spec §1 : « le serveur vérifie des CAPACITÉS, jamais des noms de rôles ». `_can()` est l'UNIQUE
# porte (invariant 5) ; les rôles ne sont que des PRÉRÉGLAGES (§3), et les 25 routes d'écriture
# passent toutes par `_role_gate`. Les identifiants de rôle STOCKÉS restent ceux de la base
# (viewer/commenter/contributor/editor + moderator/admin réservés) — aucune migration de colonne :
# c'est leur TRADUCTION EN CAPACITÉS qui porte désormais la vérité.

SHARE_ROLES = ("viewer", "commenter", "contributor", "editor")
# [GUEST-ROLES V2 · T4] Rôles attribuables à une PERSONNE sur un dossier (surcharge `guest_roles`).
# `shares.role` reste borné aux quatre historiques — un LIEN ne fabrique pas des administrateurs à
# la chaîne ; Modérateur et Administrateur se confient à quelqu'un, nommément (spec §4).
ASSIGNABLE_ROLES = SHARE_ROLES + ("moderator", "admin")
# Rangs : ne servent plus à autoriser (c'est `_can`), seulement à ORDONNER (hub : « rôle le plus
# haut gagne ») et à afficher. `moderator`/`admin` sont réservés (leurs capacités arrivent en T3/T4).
_ROLE_RANK = {"viewer": 0, "commenter": 1, "contributor": 2, "editor": 3,
              "moderator": 4, "admin": 5}

# Capacités atomiques (spec §2, amendée §11.3 : `creer` et `editer` sont SÉPARÉES).
CAP_VOIR = "voir"
CAP_COMMENTER = "commenter"     # écrire, répondre, réagir, accuser réception, vocal (§11.5)
CAP_VOTER = "voter"             # voter (dossier ET scrutin de fil), coup de cœur ❤️
CAP_COCHER = "cocher"           # cocher une liste : `done` / `subtasks` (§11.7 : vérifié PAR CHAMP)
CAP_CREER = "creer"             # créer mémo/sous-dossier, uploader photo/fichier
CAP_EDITER = "editer"           # modifier/supprimer TOUT, déplacer, éditer un dossier
CAP_CREER_VOTE = "creer-vote"   # scrutins de DOSSIER (§11.4 : `/vote_choix` reste à `commenter`)
CAP_MODERER = "moderer"         # réservé T3/T4 — aucune route ne l'exige aujourd'hui
CAP_ADMINISTRER = "administrer" # réservé T3/T4

ALL_CAPS = (CAP_VOIR, CAP_COMMENTER, CAP_VOTER, CAP_COCHER, CAP_CREER, CAP_EDITER,
            CAP_CREER_VOTE, CAP_MODERER, CAP_ADMINISTRER)

# Rôle → capacités (spec §3). Le mapping est calé sur le comportement d'AVANT, capacité par
# capacité — c'est lui qui garantit « comportement identique après migration » :
#   viewer      → Lecteur ;
#   commenter   → Commentateur (commenter + voter, §3) ;
#   contributor → Commentateur + `creer` (§11.3 : aucun 6e rôle, aucune perte — « éditer les
#                 siens » reste la mécanique `own`, cf. `_role_allows`) ;
#   editor      → Éditeur (cocher + editer + creer + creer-vote).
_ROLE_CAPS = {
    "viewer": frozenset({CAP_VOIR}),
    "commenter": frozenset({CAP_VOIR, CAP_COMMENTER, CAP_VOTER}),
    "contributor": frozenset({CAP_VOIR, CAP_COMMENTER, CAP_VOTER, CAP_CREER}),
    "editor": frozenset({CAP_VOIR, CAP_COMMENTER, CAP_VOTER, CAP_COCHER, CAP_CREER,
                         CAP_EDITER, CAP_CREER_VOTE}),
    # Réservés (T3/T4) : définis pour que `guest_roles` puisse déjà les porter sans code mort.
    "moderator": frozenset({CAP_VOIR, CAP_COMMENTER, CAP_VOTER, CAP_COCHER, CAP_CREER,
                            CAP_EDITER, CAP_CREER_VOTE, CAP_MODERER}),
    "admin": frozenset(ALL_CAPS),
}

# Action de route → capacité requise. Remplace `_ACTION_MIN_ROLE` : mêmes clefs (les 25 appels
# n'ont pas changé de vocabulaire), mais la réponse est une capacité, pas un rang.
# [S2 / §11.7] Les SEULS champs qu'ouvre la capacité `cocher` seule (cf. `share_update_memo`).
_TICK_FIELDS = frozenset({"done", "subtasks"})

_ACTION_CAP = {
    "read": CAP_VOIR,            # lire / écouter / télécharger
    "comment": CAP_COMMENTER,    # commenter, vocal-commentaire, marquer vu, scrutin de fil
    "react": CAP_COMMENTER,      # réagir 😊 (ouvrable à tous par perm_comment)
    "vote": CAP_VOTER,           # voter / coup de cœur (ouvrable à tous par perm_vote)
    "create": CAP_CREER,         # créer mémo/sous-dossier, uploader photo/fichier/vocal
    "create_vote": CAP_CREER_VOTE,  # scrutin de DOSSIER (création ET gestion — E8)
    "tick": CAP_COCHER,          # cocher seul (§11.7 / S2 : vérifié par champ)
    "own": CAP_EDITER,           # cas spécial : editer, OU creer + être l'auteur (voir plus bas)
    "edit": CAP_EDITER,          # tout modifier, déplacer, éditer un dossier
}


def _clean_role(value):
    v = (str(value or "")).strip()
    # [GUEST-ROLES V2 · T4] `moderator` et `admin` sont désormais LIVRÉS : leurs capacités
    # s'exercent (modération des fils, délégation bornée au sous-arbre) et sont testées. Une valeur
    # inconnue → '' (repli sur `can_edit`), jamais un 500.
    return v if v in ASSIGNABLE_ROLES else ""


def _clean_link_role(value):
    """Rôle d'un LIEN (`shares.role`, `welcome_role`) — borné aux quatre rôles historiques.

    [GUEST-ROLES V2 · T4] Un lien ne fabrique pas des administrateurs à la chaîne : Modérateur et
    Administrateur se confient à quelqu'un, nommément, par une surcharge `guest_roles` (spec §4).
    Coller un lien dans un groupe ne doit jamais distribuer le pouvoir de nommer."""
    v = (str(value or "")).strip()
    return v if v in SHARE_ROLES else ""


def _share_role(share):
    """Rôle résolu d'un partage : `role` non vide sinon repli sur `can_edit`
    (editor / viewer). Les liens migrés portent déjà un role explicite."""
    r = _clean_role(_row_get(share, "role", ""))
    if r:
        return r
    return "editor" if share["can_edit"] else "viewer"


def _guest_link_role(share, guest=None):
    """[GUEST-ROLES V2 · T2] Rôle de BASE d'un invité sur un lien : le sien (`share_guests.role`,
    copié de `welcome_role` à son arrivée) s'il en a un, sinon celui du LIEN.

    C'est le premier des « deux étages » de la spec §5 : une fois la personne entrée, son rôle lui
    appartient — modifier le lien après coup ne vaut que pour les futurs arrivants. Un invité
    d'avant T2 a `role = ''` : il hérite du lien, donc rien ne change pour lui."""
    r = _clean_role(_row_get(guest, "role", "")) if guest is not None else ""
    return r or _share_role(share)


# ───────────── [GUEST-SWITCHES · T3bis] les trois interrupteurs (spec §6) ─────────────
# Ils ne valent QUE pour les invités identifiés (§11.2). Absents d'un partage restauré d'un vieil
# export → ON, donc rendu identique : c'est la compat ascendante de l'invariant 1 transposée aux
# réglages. `sw_votes` s'applique par les CAPACITÉS (`_guest_caps`), ce qui couvre d'un coup toutes
# les routes de vote sans en instrumenter aucune ; les deux autres filtrent ce qu'on SERT.

def _sw_on(share, col):
    """Interrupteur d'un partage : absent ou NULL = ON (comportement d'avant le lot)."""
    v = _row_get(share, col, 1)
    return True if v is None or v == "" else bool(v)


def _share_switches(share):
    return {
        "history": _sw_on(share, "sw_history"),
        "cross": _sw_on(share, "sw_cross"),
        "votes": _sw_on(share, "sw_votes"),
    }


def _comment_visible(c, share, guest):
    """Ce commentaire est-il visible par CET invité identifié, vu les interrupteurs du partage ?

    ① `sw_history` OFF → rien de ce qui précède son `approved_at` (il arrive dans une conversation
       en cours, il n'en lit pas l'avant).
    ② `sw_cross` OFF → seulement SES fils et ceux de l'owner. On raisonne par FIL, pas par message :
       une réponse suit le sort de son message racine, sinon on servirait des réponses sans la
       question. Le paramètre `roots` porte l'auteur de chaque racine.
    Un invité voit TOUJOURS ce qu'il a écrit lui-même."""
    sw = _share_switches(share)
    if sw["history"] and sw["cross"]:
        return True
    mine = _voter_key(_row_get(c, "author", "")) == _voter_key(
        f"{guest['name'] or guest['email']} <{guest['email']}>") if guest else False
    if not sw["history"] and not mine:
        appr = (_row_get(guest, "approved_at", "") or "") if guest else ""
        if appr and (_row_get(c, "created_at", "") or "") < appr:
            return False
    return True


def _visible_comments(db, share, guest, crows):
    """Filtre un lot de commentaires pour un invité identifié (interrupteurs ① et ②).
    Anonyme (`guest` None) → aucun filtrage : les interrupteurs ne le concernent pas (§11.2)."""
    sw = _share_switches(share)
    if guest is None or (sw["history"] and sw["cross"]):
        return crows
    me_key = _voter_key(f"{guest['name'] or guest['email']} <{guest['email']}>")
    # L'owner se reconnaît à l'ABSENCE d'e-mail dans l'auteur, jamais à son nom : ses messages sont
    # stockés « moi » (pattern `created_by` v19, résolu à l'affichage) et son nom peut changer.
    # Comparer au nom faisait disparaître ses fils dès que l'affichage différait du stockage.
    is_owner = lambda a: not _voter_email(a or "")
    root_author, root_owner = {}, {}
    for c in crows:
        if not _row_get(c, "parent_id", None):
            root_author[c["id"]] = _voter_key(_row_get(c, "author", ""))
            root_owner[c["id"]] = is_owner(_row_get(c, "author", ""))
    out = []
    for c in crows:
        rid = _row_get(c, "parent_id", None) or c["id"]
        rauth = root_author.get(rid)
        if not sw["cross"] and rauth is not None:
            # Fil d'un AUTRE invité (ni le mien, ni celui de l'owner) → caché en entier.
            if rauth != me_key and not root_owner.get(rid):
                continue
        if not _comment_visible(c, share, guest):
            continue
        out.append(c)
    return out


def _clean_welcome_message(value):
    """Mot d'accueil : TEXTE PUR, jamais de HTML (il est rendu en `textContent` côté invité, comme
    les extraits). 400 caractères suffisent à dire bonjour."""
    txt = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()[:400]


def _welcome_role(share):
    """Rôle d'accueil du lien (§11.6). Repli sur le rôle du lien pour les partages d'avant T2 dont
    la colonne n'aurait pas été backfillée (base restaurée d'un export ancien, par exemple)."""
    return _clean_role(_row_get(share, "welcome_role", "")) or _share_role(share)


def _clean_perm(value):
    """Override d'action : '' = hérite (matrice), 'all' = ouvert à tous les invités (viewer)."""
    v = (str(value or "")).strip().lower()
    return "all" if v == "all" else ""


# ── Chaîne d'ancêtres, mise en cache PAR REQUÊTE (spec §9 : « `can()` doit être O(1)-ish ») ──
# Les trois mécanismes d'élévation par-ressource (role_floor, overrides perm_*, dossier perso) et
# les surcharges par-personne remontaient chacun l'arbre avec un SELECT par niveau — soit 3 à 4
# balayages PAR MÉMO dans `share_data`/`hub_data`. On ne remonte plus qu'UNE fois par dossier et
# par requête, et tout le monde lit la même chaîne. Anti-cycle conservé (`seen`).
_CHAIN_COLS = "id, parent_id, role_floor, created_by, perm_comment, perm_vote"


def _req_cache(name):
    """Petit cache attaché à la requête courante. Hors contexte Flask (threads de sauvegarde ou
    de backfill), renvoie un dict jetable : on perd le cache, jamais la correction."""
    try:
        cache = getattr(g, name, None)
        if cache is None:
            cache = {}
            setattr(g, name, cache)
        return cache
    except RuntimeError:  # pas de contexte d'application
        return {}


def _bust_chain_cache():
    """À appeler après avoir CRÉÉ ou DÉPLACÉ un dossier dans la même requête : la chaîne
    d'ancêtres mise en cache ne décrit plus l'arbre."""
    try:
        g.pop("_chain_cache", None)
    except RuntimeError:
        pass


def _proj_chain(db, project_id):
    """Lignes du dossier PUIS de ses ancêtres, du plus proche à la racine. Cache par requête."""
    if project_id is None:
        return []
    cache = _req_cache("_chain_cache")
    if project_id in cache:
        return cache[project_id]
    out, seen, pid = [], set(), project_id
    while pid is not None and pid not in seen:
        seen.add(pid)
        row = db.execute(
            f"SELECT {_CHAIN_COLS} FROM projects WHERE id = ?", (pid,)
        ).fetchone()
        if not row:
            break
        out.append(row)
        pid = row["parent_id"]
    cache[project_id] = out
    return out


def _resolve_project_perm(db, project_id, col):
    """Override héritable d'un dossier (modèle `_resolve_trip`) : le projet puis ses
    ancêtres, la 1re valeur 'all' l'emporte. Aucun → '' (pas d'ouverture)."""
    for row in _proj_chain(db, project_id):
        if _clean_perm(_row_get(row, col, "")) == "all":
            return "all"
    return ""


def _resolve_memo_perm(db, memo_row, action):
    """Override RÉSOLU d'un mémo pour 'vote'/'comment' : override du mémo, sinon héritage
    dossier. Renvoie 'all' (= capacité ouverte à TOUT invité) ou ''. Ne peut qu'ouvrir."""
    col = "perm_vote" if action == "vote" else "perm_comment"
    if _clean_perm(_row_get(memo_row, col, "")) == "all":
        return "all"
    pid = _row_get(memo_row, "project_id", None)
    if pid:
        return _resolve_project_perm(db, pid, col)
    return ""


def _guest_owns(guest, row):
    """L'invité est-il l'auteur de `row` ? Match par e-mail sur `created_by`
    (« Nom <email> », robuste au renommage). Owner (created_by='') → False."""
    if not guest:
        return False
    ge = (guest["email"] or "").strip().lower()
    return bool(ge) and _voter_email(_row_get(row, "created_by", "")) == ge


# ───────────── [GUEST-ROLES passe 2] rôle effectif : zone invités + dossier perso ─────────────
# Le rôle effectif d'un invité sur un dossier/mémo = base du lien, ÉLEVÉE (jamais abaissée) par :
#   1. `role_floor` héritable du sous-arbre (zone « Espace famille » : tous les invités du lien) ;
#   2. la propriété d'un dossier perso (`projects.created_by` = son e-mail) → éditeur plein dans SON
#      sous-arbre (dossiers `guest_space` auto-provisionnés). Résolution en UN point (invariant 5).

def _resolve_role_floor(db, project_id):
    """role_floor résolu « au plus proche » (modèle `_resolve_trip`) : le projet puis ses ancêtres,
    la 1re valeur non vide tranche. Valeurs valides = commenter|contributor|editor (viewer interdit
    comme plancher — un plancher n'abaisse jamais). Aucune → '' (pas de plancher).

    [GUEST-ROLES V2 §11.6] Ce mécanisme SURVIT tel quel : c'est une élévation PAR RESSOURCE, et le
    plus permissif gagne face aux surcharges par personne."""
    for row in _proj_chain(db, project_id):
        v = _clean_role(_row_get(row, "role_floor", ""))
        if v in ("commenter", "contributor", "editor"):
            return v
    return ""


def _owns_guest_space_folder(db, guest_email, project_id):
    """L'invité (par e-mail) possède-t-il un dossier ANCÊTRE de `project_id` (ou lui-même) ?
    Un dossier perso porte `projects.created_by = « Nom <email> »` — posé par `_ensure_guest_home`
    ET, depuis T1 (§11.7/S4), par `share_add_project` : un sous-dossier créé par un invité lui
    appartient enfin vraiment. Si oui → capacités d'éditeur plein dans tout ce sous-arbre.
    Robuste au renommage (match e-mail)."""
    ge = (guest_email or "").strip().lower()
    if not ge:
        return False
    for row in _proj_chain(db, project_id):
        if _voter_email(_row_get(row, "created_by", "")) == ge:
            return True
    return False


def _clean_caps(value):
    """Liste JSON de capacités → set validé contre `ALL_CAPS` (jamais de valeur inventée)."""
    if isinstance(value, (list, tuple)):
        raw = value
    else:
        try:
            raw = json.loads(value or "[]")
        except Exception:
            return set()
    if not isinstance(raw, list):
        return set()
    return {c for c in raw if isinstance(c, str) and c in ALL_CAPS}


def _resolve_guest_overrides(db, guest_id, project_id):
    """[GUEST-ROLES V2 §8] Ligne `guest_roles` la PLUS PROCHE pour cet invité (le dossier lui-même,
    sinon son ancêtre le plus proche) → (role, caps_add, caps_remove). Le plus proche tranche
    ENTIÈREMENT (pas de fusion entre niveaux : une ligne posée sur un sous-dossier est la parole
    finale pour ce sous-arbre). Aucune ligne → ('', set(), set()) = on hérite du lien."""
    if not guest_id or project_id is None:
        return "", set(), set()
    chain = _proj_chain(db, project_id)
    if not chain:
        return "", set(), set()
    ids = [r["id"] for r in chain]
    ph = ",".join("?" * len(ids))
    rows = {
        r["project_id"]: r
        for r in db.execute(
            f"SELECT project_id, role, caps_add, caps_remove FROM guest_roles "
            f"WHERE guest_id = ? AND project_id IN ({ph})",
            [guest_id, *ids],
        ).fetchall()
    }
    for pid in ids:  # du plus proche à la racine
        r = rows.get(pid)
        if r:
            return (_clean_role(_row_get(r, "role", "")),
                    _clean_caps(_row_get(r, "caps_add", "[]")),
                    _clean_caps(_row_get(r, "caps_remove", "[]")))
    return "", set(), set()


def _guest_caps(db, share, guest=None, project_id=None, memo_row=None):
    """CAPACITÉS EFFECTIVES d'un invité sur un dossier (spec §1 — la seule vérité).

    Ordre de composition (§11.6 « le plus permissif gagne », puis retrait absolu) :
      BASE : le rôle de la PERSONNE (`share_guests.role`, copié de `welcome_role` à l'arrivée),
             à défaut celui du LIEN (`shares.role`, repli `can_edit`) — [T2].
             Un `role` posé sur un DOSSIER (`guest_roles`) REMPLACE cette base pour son sous-arbre :
             c'est « le rôle de cette personne ICI », pas un bonus. Sans ce remplacement, §5 serait
             inopérant — on ne saurait que monter, jamais régler.
      ÉLÉVATIONS PAR RESSOURCE, toujours unionnées (« le plus permissif gagne », §11.6) :
             plancher de zone `role_floor` · dossier perso (éditeur plein) ·
             `perm_comment`/`perm_vote = 'all'` du mémo ou de son sous-arbre.
      PUIS : ∪ `caps_add` (par personne), − `caps_remove` (retrait ciblé ABSOLU, appliqué en
             DERNIER : il tient même en zone élevée).
    Rien n'abaisse en dehors de `caps_remove` et du remplacement explicite de rôle."""
    if project_id is None and memo_row is not None:
        project_id = _row_get(memo_row, "project_id", None)
    base = set(_ROLE_CAPS.get(_guest_link_role(share, guest), _ROLE_CAPS["viewer"]))
    elevations = set()   # par RESSOURCE : jamais perdues, même si le rôle est remplacé
    add, remove = set(), set()
    if project_id is not None:
        fl = _resolve_role_floor(db, project_id)
        if fl:
            elevations |= _ROLE_CAPS.get(fl, frozenset())
        ge = ((guest["email"] if guest else "") or "").strip().lower()
        if ge and _owns_guest_space_folder(db, ge, project_id):
            # [GUEST-ROLES V2 · T4] « Créateur = Admin de naissance » (spec §4) : qui a créé un
            # dossier l'administre, lui et ses descendants — c'est ce qui lui permet d'y inviter et
            # d'y nommer sans passer par l'owner. Vaut aussi pour l'espace perso [GUEST-HOME], et
            # c'est cohérent : chez soi, on est chez soi. Le pré-requis (`created_by` posé à la
            # création invitée) a été livré en T3.
            elevations |= _ROLE_CAPS["admin"]
        gid = _row_get(guest, "id", None) if guest is not None else None
        if gid:
            grole, add, remove = _resolve_guest_overrides(db, gid, project_id)
            if grole:
                base = set(_ROLE_CAPS.get(grole, frozenset()))
    if memo_row is not None:
        if _resolve_memo_perm(db, memo_row, "comment") == "all":
            elevations.add(CAP_COMMENTER)
        if _resolve_memo_perm(db, memo_row, "vote") == "all":
            elevations.add(CAP_VOTER)
    caps = (base | elevations | add) - remove
    # [GUEST-SWITCHES · T3bis] L'interrupteur « Votes » du partage coupe TOUT (§11.4) : voter,
    # coup de cœur, scrutins de dossier. Il agit ici, sur la capacité — donc d'un seul coup sur
    # toutes les routes de vote, sans en instrumenter aucune. Il ne vise que les invités
    # identifiés : un anonyme n'a de toute façon aucune capacité d'écriture (§11.2).
    if guest is not None and not _sw_on(share, "sw_votes"):
        caps -= {CAP_VOTER, CAP_CREER_VOTE}
    return caps


def _can(db, share, cap, guest=None, memo_row=None, project_id=None):
    """`can(invité, capacité, dossier)` — LA porte de la spec §1. Tout le reste en dépend."""
    return cap in _guest_caps(db, share, guest=guest, project_id=project_id, memo_row=memo_row)


def _can_anywhere(db, share, cap, guest=None):
    """Même question, mais « quelque part dans le périmètre du partage » — pour les rares routes
    SANS cible (ex. `geocode`) : le lien, puis chaque dossier du scope (E6). S'arrête au premier
    oui ; l'immense majorité des cas répond dès le rôle du lien, sans toucher la base."""
    if cap in _ROLE_CAPS.get(_guest_link_role(share, guest), frozenset()):
        return True
    for pid in _share_scope_project_ids(db, share):
        if _can(db, share, cap, guest=guest, project_id=pid):
            return True
    return False


def _role_allows(db, share, action, guest=None, memo_row=None, project_id=None):
    """Traduction ACTION DE ROUTE → capacité, au-dessus de `_can` (§1). Signature et vocabulaire
    d'actions inchangés : les 25 routes d'écriture n'ont pas bougé, c'est l'INTÉRIEUR qui a changé.

    'own' = « modifier/supprimer cet item » : `editer` (tout), OU `creer` + en être l'auteur
    (§11.3 : « éditer les siens » reste une propriété de la RESSOURCE, pas un rôle)."""
    caps = _guest_caps(db, share, guest=guest, project_id=project_id, memo_row=memo_row)
    if action == "own":
        if CAP_EDITER in caps:
            return True
        return CAP_CREER in caps and _guest_owns(guest, memo_row)
    return _ACTION_CAP.get(action, CAP_EDITER) in caps


# ───────────────────────── [GUEST-HOME] espace personnel de l'invité ─────────────────────────
# À l'APPROBATION (register PIN, ré-approbation, approbation manuelle owner, hub_approve), l'invité
# reçoit — UNE seule fois par e-mail — SON espace, HORS de tout dossier partagé : un sous-dossier
# « 🏠 Prénom » (created_by = « Nom <email> ») sous un dossier racine « 👥 Invités » (owner), plus un
# partage dédié role=editor + share_guest auto-approuvé → l'espace apparaît dans son hub sans PIN.
# Le moteur de droits reste `_owns_guest_space_folder` (created_by) : éditeur plein dans SON sous-arbre.

GUEST_HOME_ROOT_NAME = "Invités"   # dossier racine owner « 👥 Invités » (created_by='')
GUEST_HOME_ROOT_EMOJI = "👥"


def _find_guest_home(db, email):
    """Dossier perso existant d'un e-mail (dédup par created_by, robuste au renommage).
    Renvoie l'id ou None. Match par `_voter_email` (partie e-mail de « Nom <email> »).

    [GUEST-ROLES V2 · T1 — S4] La recherche est BORNÉE aux enfants directs du dossier racine
    « 👥 Invités ». Depuis que `share_add_project` pose `created_by` (pré-requis §4), un invité
    possède aussi ses propres SOUS-DOSSIERS : sans cette borne, le premier d'entre eux aurait pu
    passer pour son espace perso — et `_ensure_home_access` lui aurait fabriqué un partage éditeur
    sur un dossier partagé. Sémantique inchangée pour l'existant (tous les `created_by` de projets
    d'avant T1 SONT des espaces perso)."""
    ge = (email or "").strip().lower()
    if not ge:
        return None
    root = db.execute(
        "SELECT id FROM projects WHERE name = ? AND parent_id IS NULL", (GUEST_HOME_ROOT_NAME,)
    ).fetchone()
    if not root:
        return None
    for r in db.execute(
        "SELECT id, created_by FROM projects WHERE parent_id = ? AND COALESCE(created_by, '') != ''",
        (root["id"],),
    ).fetchall():
        if _voter_email(r["created_by"]) == ge:
            return r["id"]
    return None


def _ensure_home_access(db, home_id, email, name):
    """Partage dédié (kind=project, role=editor) + share_guest auto-approuvé pour l'e-mail sur
    SON dossier perso. Idempotent (réutilise un partage editor existant, n'ajoute pas de doublon
    de guest). Garantit aussi le hub. Aucun PIN à saisir : l'invité est déjà approuvé (invariant 5 :
    scope = son dossier ; les écritures repassent par la matrice / `_owns_guest_space_folder`)."""
    ge = (email or "").strip().lower()
    now = datetime.now(timezone.utc).isoformat()
    share = db.execute(
        "SELECT * FROM shares WHERE kind = 'project' AND target_id = ? "
        "AND COALESCE(NULLIF(role, ''), CASE WHEN can_edit = 1 THEN 'editor' ELSE 'commenter' END) = 'editor' "
        "ORDER BY id LIMIT 1",
        (home_id,),
    ).fetchone()
    if share:
        share_id = share["id"]
    else:
        share_id = db.execute(
            # [T2] Chez soi, on arrive éditeur : `welcome_role` explicite, sinon le défaut Lecteur
            # ferait entrer l'invité en lecture seule dans son PROPRE espace.
            "INSERT INTO shares (token, kind, target_id, can_edit, role, created_at, pin, welcome_role) "
            "VALUES (?, 'project', ?, 1, 'editor', ?, ?, 'editor')",
            (secrets.token_urlsafe(24), home_id, now, f"{secrets.randbelow(10000):04d}"),
        ).lastrowid
    existing = db.execute(
        "SELECT * FROM share_guests WHERE share_id = ? AND lower(email) = ?", (share_id, ge)
    ).fetchone()
    if existing:
        if existing["status"] != "approved":
            db.execute(
                "UPDATE share_guests SET status = 'approved', approved_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
    else:
        db.execute(
            "INSERT INTO share_guests (share_id, email, name, guest_token, status, created_at, approved_at) "
            "VALUES (?, ?, ?, ?, 'approved', ?, ?)",
            (share_id, ge, (name or "").strip()[:60], secrets.token_urlsafe(24), now, now),
        )
    db.commit()
    _ensure_hub(db, ge, name)  # [ONE-LINK-MULTI] l'espace apparaît dans le hub de l'e-mail


def _ensure_guest_home(db, email, name):
    """[GUEST-HOME] Garantit l'espace personnel d'un invité (idempotent, dédup GLOBALE par e-mail).
    Créé à l'approbation, UNE seule fois. Renvoie l'id du dossier « 🏠 Prénom » (ou None si e-mail
    invalide). Si l'espace existe déjà (created_by match) → aucun dossier créé, on (re)garantit juste
    l'accès (partage editor + guest approuvé) — c'est la ré-approbation qui « raccroche » l'espace."""
    ge = (email or "").strip().lower()
    if not ge or "@" not in ge or len(ge) > 120:
        return None
    home_id = _find_guest_home(db, ge)
    if home_id is None:
        # 1) dossier racine « 👥 Invités » (owner, created_by='') — créé au 1er besoin.
        root = db.execute(
            "SELECT id FROM projects WHERE name = ? AND parent_id IS NULL", (GUEST_HOME_ROOT_NAME,)
        ).fetchone()
        if root:
            root_id = root["id"]
        else:
            max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0]
            root_id = db.execute(
                "INSERT INTO projects (name, color, position, tags, emoji, parent_id, created_by, uid) "
                "VALUES (?, '', ?, '', ?, NULL, '', ?)",
                (GUEST_HOME_ROOT_NAME, max_pos + 1, GUEST_HOME_ROOT_EMOJI, str(uuid.uuid4())),
            ).lastrowid
        # 2) dossier « 🏠 Prénom » de l'invité (prénom = 1er mot du nom, repli partie locale e-mail).
        base = ((name or "").strip().split() or [""])[0] or ge.split("@")[0]
        nm = base
        if _sibling_name_taken(db, nm, root_id):
            nm = base + " · " + ge.split("@")[0]
            n = 2
            while _sibling_name_taken(db, nm, root_id):
                nm = base + " · " + ge.split("@")[0] + " " + str(n)
                n += 1
        created_by = f"{(name or '').strip() or ge} <{ge}>"
        max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0]
        home_id = db.execute(
            "INSERT INTO projects (name, color, position, tags, emoji, parent_id, created_by, uid) "
            "VALUES (?, '', ?, '', '🏠', ?, ?, ?)",
            (nm, max_pos + 1, root_id, created_by, str(uuid.uuid4())),
        ).lastrowid
        db.commit()
    _ensure_home_access(db, home_id, ge, name)
    return home_id


def _approved_or_403(db, share):
    """Moitié « approbation » de `_role_gate`, exposée à part pour que chaque route garde SON ordre
    de contrôles (périmètre → 404 avant capacité → 403). Retourne (guest, None) ou (None, erreur)."""
    guest = _guest_from_request(db, share)
    if not guest or guest["status"] != "approved":
        return None, (
            jsonify({"error": "guest_required",
                     "status": guest["status"] if guest else "anonymous"}),
            403,
        )
    return guest, None


def _role_gate(db, share, action, memo_row=None, project_id=None, guest=None, require_approved=True):
    """LE préambule unique des routes /share d'écriture (dette réglée en T1 : plus aucune route ne
    réécrit ces contrôles à la main). Retourne (guest, None) si OK, sinon (None, (json, code)).
    Approbation TOUJOURS requise pour écrire (invariant 5) ; 403 générique (pas de fuite).
    `guest` déjà résolu → on ne rejoue pas la requête (les routes qui vérifient le PÉRIMÈTRE entre
    les deux étages passent leur invité ici, ce qui préserve l'ordre 404-avant-403).
    `memo_row`/`project_id` donnent le contexte (auteur, overrides, zone, surcharges)."""
    if require_approved and guest is None:
        guest, err = _approved_or_403(db, share)
        if err:
            return None, err
    if not _role_allows(db, share, action, guest=guest, memo_row=memo_row, project_id=project_id):
        return None, (jsonify({"error": "non autorisé"}), 403)
    return guest, None


# ───────────────── [GUEST-ROLES V2 · T2] demandes de rôle (spec §5) ─────────────────
# « Bienvenue — tu es Lecteur ; tu peux demander un rôle. » Un invité approuvé demande, l'owner
# accorde en un clic. L'accord écrit une surcharge `guest_roles` que le moteur T1 lit déjà : aucune
# mécanique neuve, aucun droit qui ne passe pas par `can()`.
# Bornes VOLONTAIRES : on ne peut demander que Commentateur ou Éditeur. Modérateur et
# Administrateur relèvent de la DÉLÉGATION (T4) et ne se réclament pas — ils se confient.
REQUESTABLE_ROLES = ("commenter", "editor")


def _clean_requested_role(value):
    v = (str(value or "")).strip().lower()
    return v if v in REQUESTABLE_ROLES else ""


def _share_request_project(db, share):
    """Dossier visé par une demande sur ce partage : la cible pour un partage de dossier, le
    dossier PORTEUR pour un partage de mémo (une surcharge se pose toujours sur un dossier).
    None = demande impossible (mémo sans dossier) : on refuse plutôt que d'inventer une cible."""
    if share["kind"] == "project":
        return share["target_id"]
    row = db.execute("SELECT project_id FROM memos WHERE id = ?", (share["target_id"],)).fetchone()
    return (row["project_id"] or None) if row else None


def _pending_role_request(db, guest_id, project_id):
    if not guest_id or not project_id:
        return None
    return db.execute(
        "SELECT * FROM role_requests WHERE guest_id = ? AND project_id = ? AND status = 'pending' "
        "ORDER BY id DESC LIMIT 1",
        (guest_id, project_id),
    ).fetchone()


def _role_request_payload(db, share, guest):
    """Ce que l'invité voit de SA demande : le rôle demandé et rien d'autre. Un refus n'est jamais
    annoncé (§ « refus silencieux ») — la demande disparaît, comme si elle n'avait pas eu lieu.

    On ne propose plus de demander à qui détient DÉJÀ `editer` sur le dossier : le plus haut rôle
    demandable est Éditeur, donc l'invité n'aurait rien à y gagner — et un bouton qui ne sert à
    rien est un bouton qui ment."""
    pid = _share_request_project(db, share)
    pend = _pending_role_request(db, _row_get(guest, "id", None), pid) if guest is not None else None
    served = bool(pid) and _can(db, share, CAP_EDITER, guest=guest, project_id=pid)
    return {
        "can_request": bool(guest is not None and pid and not served),
        "pending": (_clean_requested_role(_row_get(pend, "role_requested", "")) if pend else ""),
        "roles": list(REQUESTABLE_ROLES),
    }


def _apply_welcome_role(db, guest_id, share):
    """[GUEST-ROLES V2 · T2] À l'ARRIVÉE : copie `welcome_role` du lien sur l'invité, une seule
    fois. Ne touche JAMAIS un invité qui a déjà un rôle propre (une ré-approbation, ou le PIN
    resaisi, ne doit pas écraser un réglage individuel — c'est la promesse « les surcharges
    individuelles ne sont jamais écrasées par une action de masse », §5). Ne commit pas : l'appelant
    le fait dans sa transaction."""
    if not guest_id or share is None:
        return
    db.execute(
        "UPDATE share_guests SET role = ? WHERE id = ? AND COALESCE(role, '') = ''",
        (_welcome_role(share), guest_id),
    )


def _guest_for_email(db, share, email):
    """Ligne `share_guests` APPROUVÉE de cet e-mail sur CE partage (None sinon). Cache par requête :
    `share_data`/`hub_data` la redemanderaient une fois par mémo. Sert à donner à `_guest_caps` le
    `guest_id` dont dépendent les surcharges `guest_roles`."""
    ge = (email or "").strip().lower()
    if not ge or not share:
        return None
    cache = _req_cache("_guest_cache")
    key = (share["id"], ge)
    if key not in cache:
        cache[key] = db.execute(
            "SELECT * FROM share_guests WHERE share_id = ? AND lower(email) = ? "
            "AND status = 'approved'",
            (share["id"], ge),
        ).fetchone()
    return cache[key]


def _memo_guest_caps(db, share, memo_row, guest_email):
    """Capacités RÉSOLUES d'un invité (lien + e-mail) sur un mémo → booléens serveur exposés à
    share_data/hub (invariant 5). Miroir EXACT de ce que les routes autoriseront : même `_guest_caps`
    (zone, dossier perso, surcharges `guest_roles`, overrides perm_*), même règle `own` pour
    `can_edit`. L'UI ne calcule rien, elle reflète (§1)."""
    guest = _guest_for_email(db, share, guest_email)
    caps = _guest_caps(db, share, guest=guest, memo_row=memo_row)
    ge = (guest_email or "").strip().lower()
    owns = bool(ge) and _voter_email(_row_get(memo_row, "created_by", "")) == ge
    can_edit = CAP_EDITER in caps or (CAP_CREER in caps and owns)
    return {"can_comment": CAP_COMMENTER in caps, "can_vote": CAP_VOTER in caps,
            "can_edit": bool(can_edit), "mine": owns}


# ───────────────────────── [ONE-LINK-MULTI] hubs invité ─────────────────────────
# Le lien appartient à la personne (e-mail), pas au dossier. Un hub agrège les
# share_guests d'un e-mail sous un seul hub_token + un seul pin (invariant 5 :
# n'expose jamais plus que l'union de ses shares ; chaque /share garde son scope).

def _hub_by_token(db, hub_token):
    if not hub_token or len(hub_token) < 16:
        return None
    return db.execute(
        "SELECT * FROM guest_hubs WHERE hub_token = ?", (hub_token,)
    ).fetchone()


def _ensure_hub(db, email, name=""):
    """Garantit le hub d'un e-mail (idempotent). Crée hub_token + pin à la 1re fois ;
    ne change jamais un hub_token/pin existant. Met à jour le nom si fourni (cosmétique)."""
    email = (email or "").strip().lower()
    if not email or "@" not in email or len(email) > 120:
        return None
    name = (name or "").strip()[:60]
    row = db.execute("SELECT * FROM guest_hubs WHERE email = ?", (email,)).fetchone()
    if row:
        if name and name != (row["name"] or ""):
            db.execute("UPDATE guest_hubs SET name = ? WHERE id = ?", (name, row["id"]))
            db.commit()
            row = db.execute("SELECT * FROM guest_hubs WHERE id = ?", (row["id"],)).fetchone()
        return row
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO guest_hubs (email, name, hub_token, pin, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (email, name, secrets.token_urlsafe(24), f"{secrets.randbelow(10000):04d}", now),
    )
    db.commit()
    return db.execute("SELECT * FROM guest_hubs WHERE email = ?", (email,)).fetchone()


def _hub_folders(db, email):
    """Liste des accès (share_guests) d'un e-mail, joints à leur share. Cibles supprimées
    exclues. Renvoie de quoi ouvrir chaque /share sans re-code (guest_token inclus).

    [GUEST-ROLES V2 · T1 — E9] Filtre `status = 'approved'` : la requête lisait `g.status` sans
    jamais s'en servir, si bien qu'un invité RÉVOQUÉ recevait encore le JETON du partage dont on
    venait de le retirer — et la lecture, elle, ne demande aucune approbation (E1). La révocation
    ne retirait donc pas la lecture. Elle la retire maintenant."""
    email = (email or "").strip().lower()
    rows = db.execute(
        "SELECT g.guest_token, g.status, s.token, s.kind, s.target_id, s.can_edit "
        "FROM share_guests g JOIN shares s ON s.id = g.share_id "
        "WHERE lower(g.email) = ? AND g.status = 'approved' ORDER BY g.id",
        (email,),
    ).fetchall()
    out = []
    for r in rows:
        if r["kind"] == "memo":
            t = db.execute(
                "SELECT content, title, emoji FROM memos WHERE id = ? "
                "AND COALESCE(deleted_at,'') = ''", (r["target_id"],)
            ).fetchone()
            if not t:
                continue
            label = _row_get(t, "title") or _text_excerpt(t["content"], 60)
            emoji, color = _row_get(t, "emoji"), ""
        else:
            t = db.execute(
                "SELECT name, emoji, color FROM projects WHERE id = ?", (r["target_id"],)
            ).fetchone()
            if not t:
                continue
            label, emoji, color = t["name"], _row_get(t, "emoji"), _row_get(t, "color")
        out.append({
            "token": r["token"],
            "guest_token": r["guest_token"],
            "label": label,
            "emoji": emoji or "",
            "color": color or "",
            "kind": r["kind"],
            "can_edit": bool(r["can_edit"]),
            "url": f"/share/{r['token']}",
        })
    return out


def _touch_guest_seen(db, email):
    """[GUEST-EDIT] Dernière connexion PAR INVITÉ (une date par personne, pas par
    dossier), posée quand l'invité PROUVE son identité : bon PIN (hub_approve),
    /data du hub prouvé (cookie ou header), ou X-Guest-Token APPROUVÉ sur un
    /share/<token>/data direct. Sans hub pour cet e-mail → no-op silencieux.
    Throttle 5 min : le refresh auto des pages invité tourne toutes les 15 s —
    sans garde, une écriture SQLite par invité actif toutes les 15 s (inutile
    sur le Zimaboard). Jamais exposé côté invité (owner-only via /api/hubs)."""
    email = (email or "").strip().lower()
    if not email:
        return
    hub = db.execute(
        "SELECT id, last_seen_at FROM guest_hubs WHERE email = ?", (email,)
    ).fetchone()
    if not hub:
        return
    now = datetime.now(timezone.utc)
    last = _row_get(hub, "last_seen_at") or ""
    if last:
        try:
            if (now - datetime.fromisoformat(last)).total_seconds() < 300:
                return
        except ValueError:
            pass
    db.execute(
        "UPDATE guest_hubs SET last_seen_at = ? WHERE id = ?",
        (now.isoformat(), hub["id"]),
    )
    db.commit()


# Throttle des tentatives de PIN par hub_token (le PIN du hub déverrouille TOUS les
# dossiers de la personne → cible sensible). Fenêtre glissante en mémoire (best-effort
# par worker ; le plafond share_guests reste la garde dure côté écriture).
_HUB_PIN_ATTEMPTS = {}
_HUB_PIN_MAX = 10
_HUB_PIN_WINDOW = 600  # secondes


def _hub_pin_throttled(hub_token):
    now = time.time()
    hits = [t for t in _HUB_PIN_ATTEMPTS.get(hub_token, []) if now - t < _HUB_PIN_WINDOW]
    _HUB_PIN_ATTEMPTS[hub_token] = hits
    return len(hits) >= _HUB_PIN_MAX


def _hub_pin_fail(hub_token):
    _HUB_PIN_ATTEMPTS.setdefault(hub_token, []).append(time.time())


# [GUEST-ROLES V2 · T1 — E3] Parité pour le PIN d'un PARTAGE : `share_register` comparait le code
# à 4 chiffres sans throttle ni temps constant, alors que le hub avait les deux depuis toujours.
# Même fenêtre, même plafond, même mémoire (best-effort par worker — comme le hub).
_SHARE_PIN_ATTEMPTS = {}
_SHARE_PIN_MAX = _HUB_PIN_MAX
_SHARE_PIN_WINDOW = _HUB_PIN_WINDOW


def _share_pin_throttled(token):
    now = time.time()
    hits = [t for t in _SHARE_PIN_ATTEMPTS.get(token, []) if now - t < _SHARE_PIN_WINDOW]
    _SHARE_PIN_ATTEMPTS[token] = hits
    return len(hits) >= _SHARE_PIN_MAX


def _share_pin_fail(token):
    _SHARE_PIN_ATTEMPTS.setdefault(token, []).append(time.time())


# ───────────────────────── [HUB-EMAIL-INVITE] envoi du lien-hub par e-mail ─────────────────────────
# Secret SMTP lu UNIQUEMENT depuis l'environnement. Jamais stocké en base, jamais exporté,
# jamais renvoyé au front, jamais loggué (ni SMTP_PASS ni le code en clair).

def _smtp_config():
    """Config SMTP depuis l'env. Renvoie None si SMTP_PASS vide (feature désactivée)."""
    pwd = (os.environ.get("SMTP_PASS") or "").strip()
    if not pwd:
        return None
    host = (os.environ.get("SMTP_HOST") or "").strip()
    if not host:
        return None
    try:
        port = int((os.environ.get("SMTP_PORT") or "587").strip())
    except ValueError:
        port = 587
    user = (os.environ.get("SMTP_USER") or "").strip()
    sender = (os.environ.get("SMTP_FROM") or user or "").strip()
    if not sender:
        return None
    return {"host": host, "port": port, "user": user, "pwd": pwd, "from": sender}


# Rate-limit des envois (anti-abus). Fenêtre glissante en mémoire, par worker.
_INVITE_SENT = []
_INVITE_MAX = 5
_INVITE_WINDOW = 60  # secondes


def _invite_throttled():
    now = time.time()
    _INVITE_SENT[:] = [t for t in _INVITE_SENT if now - t < _INVITE_WINDOW]
    return len(_INVITE_SENT) >= _INVITE_MAX


def _mask_email(addr):
    """[GUEST-SETTINGS] « fabien.uhart@gmail.com » → « f•••@g•••.com » : de quoi RECONNAÎTRE
    l'adresse sans la ré-exposer. Tolérant : une entrée sans « @ » ressort vide."""
    addr = (addr or "").strip()
    if "@" not in addr:
        return ""
    local, _, domain = addr.partition("@")
    head = (local[:1] or "") + "•••"
    tld = domain.rpartition(".")[2]
    return head + "@" + (domain[:1] or "") + "•••" + ("." + tld if tld and tld != domain else "")


def _send_hub_invite(cfg, to_email, name, hub_url, pin):
    """Envoie le lien-hub + code à l'e-mail DU HUB (jamais un destinataire libre du client).
    starttls sur 587. Lève en cas d'échec SMTP (le secret n'apparaît jamais dans le message)."""
    greeting = name.strip() if (name or "").strip() else "Bonjour"
    body = (
        f"{greeting},\n\n"
        f"Vous avez accès à des dossiers partagés sur le Dashboard.\n\n"
        f"Votre lien personnel (tous vos dossiers, à garder) :\n  {hub_url}\n\n"
        f"Votre code d'accès à 4 chiffres : {pin}\n\n"
        f"Ouvrez le lien, saisissez le code une fois, et vous accédez à tout.\n"
        f"Ce lien et ce code sont personnels — ne les partagez pas.\n"
    )
    msg = EmailMessage()
    msg["Subject"] = "Vos dossiers partagés — Dashboard"
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg.set_content(body)  # set_content gère l'échappement/encodage (pas d'injection d'en-têtes)
    _smtp_send(cfg, msg)


def _smtp_send(cfg, msg):
    """Transport commun (starttls sur 587). Lève en cas d'échec — l'appelant journalise
    SANS jamais faire apparaître le secret SMTP ni un code d'accès."""
    with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as s:
        s.ehlo()
        s.starttls(context=ssl.create_default_context())
        s.ehlo()
        if cfg["user"]:
            s.login(cfg["user"], cfg["pwd"])
        s.send_message(msg)


# ───────────────────────── [GUEST-MAIL] récap d'invitation owner → invité ─────────────────────────
# Même brique SMTP que [HUB-EMAIL-INVITE], dans l'AUTRE SENS : l'owner envoie à son invité le lien
# du partage + le code. Owner-only (derrière Authelia) — aucune route publique nouvelle, invariant 5
# non concerné. Destinataire FORCÉ = l'e-mail enregistré de l'invité (jamais une adresse libre du
# client → pas de relais ouvert). Le CODE ne doit jamais atterrir dans les logs.

RECAP_DEFAULT_MSG = "Je te partage ça sur mon Dashboard — jettes-y un œil quand tu veux."


def _clean_recap_message(value):
    """Mot d'accueil libre de l'owner. Le corps du mail est du TEXTE BRUT (pas de HTML) : on
    retire les caractères de contrôle (dont les CR, qui serviraient une injection si le texte
    passait un jour en en-tête) et on borne la longueur. Vide → phrase par défaut."""
    txt = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    txt = "".join(c for c in txt if c == "\n" or ord(c) >= 32)
    return txt.strip()[:600] or RECAP_DEFAULT_MSG


def _hdr_safe(value, limit=70):
    """Valeur destinée à un EN-TÊTE (Subject) : une seule ligne, bornée. Sans ça, un nom de
    dossier contenant un saut de ligne casserait l'en-tête (injection)."""
    txt = " ".join(str(value or "").split())
    return txt[:limit]


def _send_share_recap(cfg, to_email, guest_name, owner_name, kind, target, share_url, pin, message):
    """Récap d'invitation : mot d'accueil + lien du partage (+ code si fourni). Texte simple,
    aucun HTML — les clients mail font ce qu'ils veulent, le texte passe partout."""
    what = "le mémo" if kind == "memo" else "le dossier"
    label = _hdr_safe(target) or ("un mémo" if kind == "memo" else "un dossier")
    who = _hdr_safe(owner_name, 40) or "Quelqu'un"
    greeting = (guest_name or "").strip() or "Bonjour"
    lines = [
        f"{greeting},",
        "",
        message,
        "",
        ("Le mémo" if kind == "memo" else "Le dossier") + f" : « {label} »",
        f"Ton lien : {share_url}",
        "",
    ]
    if pin:
        lines += [f"Ton code d'accès à 4 chiffres : {pin}", ""]
    else:
        lines += ["Le code d'accès à 4 chiffres t'est communiqué séparément.", ""]
    lines += [
        "Ouvre le lien, saisis le code une fois, et c'est bon.",
        "Ce lien est personnel — ne le partage pas.",
        "",
    ]
    msg = EmailMessage()
    msg["Subject"] = f"{who} te partage {what} « {label} »"
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg.set_content("\n".join(lines))  # gère échappement/encodage (pas d'injection d'en-têtes)
    _smtp_send(cfg, msg)


def _share_memo_dict(row, links=None, link_refs=None, urls=None):
    d = _memo_dict(row, None, links)
    return {
        "id": d["id"],
        "content": d["content"],
        "done": d["done"],
        "due_date": d["due_date"],
        "due_time": d.get("due_time", "") or "",
        "due_end": d.get("due_end", "") or "",  # [MEMO-DATE-RANGE] plage (exposée aux invités)
        "end_time": d.get("end_time", "") or "",  # [FESTIVAL-VOTE]
        "priority": d["priority"],
        "subtasks": d["subtasks"],
        "images": d["images"],
        "recurrence": d["recurrence"],
        "emoji": d.get("emoji", ""),
        "project_id": d.get("project_id"),
        "location": d.get("location"),
        "title": d.get("title", "") or "",
        "assignees": d.get("assignees", []),
        "point_color": d.get("marker_color", "") or "",
        "map_groups": d.get("map_groups", []),
        "created_at": d.get("created_at", "") or "",
        "vote_excluded": bool(d.get("vote_excluded")),  # [VOTE-EXCLUDE] lecture invité (badge)
        "links": d.get("links", []),  # [MEMO-LINKS] déjà borné au scope par l'appelant (D4)
        # [LINK-REFS] v28 : projection STRICTE {name, url_public, og_domain}, rien d'autre —
        # la table `links` reste hors du périmètre invité (invariant 5, cf. `_share_link_refs`).
        "link_refs": _share_link_refs(link_refs),
        # [MEMO-URLS] v29 : projection STRICTE {url, label, og_title, og_domain} (invariant 5).
        "urls": _share_memo_urls(urls),
    }


def _share_scope_memos(db, share, deleted=False):
    cond = "COALESCE(deleted_at, '') {} ''".format("!=" if deleted else "=")
    if share["kind"] == "memo":
        row = db.execute(
            f"SELECT * FROM memos WHERE id = ? AND {cond}", (share["target_id"],)
        ).fetchone()
        return [row] if row else []
    ids = _project_descendants(db, share["target_id"])
    placeholders = ",".join("?" * len(ids))
    return db.execute(
        f"SELECT * FROM memos WHERE project_id IN ({placeholders}) AND {cond} "
        "ORDER BY position, id",
        ids,
    ).fetchall()


@app.route("/api/shares", methods=["GET"])
def list_shares():
    db = get_db()
    rows = db.execute("SELECT * FROM shares ORDER BY id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if r["kind"] == "memo":
            t = db.execute(
                "SELECT content, title FROM memos WHERE id = ?", (r["target_id"],)
            ).fetchone()
            d["target"] = (
                (_row_get(t, "title") or _text_excerpt(t["content"])) if t else None
            )
        else:
            t = db.execute(
                "SELECT name FROM projects WHERE id = ?", (r["target_id"],)
            ).fetchone()
            d["target"] = t["name"] if t else None
        d["guests"] = [
            {
                "id": g["id"],
                "email": g["email"],
                "name": g["name"],
                "status": g["status"],
            }
            for g in db.execute(
                "SELECT * FROM share_guests WHERE share_id = ? ORDER BY id",
                (r["id"],),
            ).fetchall()
        ]
        out.append(d)
    return jsonify(out)


@app.route("/api/guests/grant", methods=["POST"])
def grant_guest_project():
    # Ouvre l'accès d'un invité (par e-mail) à un projet : réutilise un partage projet
    # aux mêmes droits si possible, sinon en crée un, et pré-approuve l'invité.
    db = get_db()
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or "").strip()[:60]
    # [GUEST-ROLES] role prioritaire ; repli can_edit pour compat API.
    role = _clean_link_role(data.get("role")) or ("editor" if data.get("can_edit") else "viewer")
    can_edit = 1 if role == "editor" else 0
    try:
        project_id = int(data.get("project_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "project_id requis"}), 400
    if not email or "@" not in email or len(email) > 120:
        return jsonify({"error": "e-mail invalide"}), 400
    proj = db.execute("SELECT id, name FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not proj:
        return jsonify({"error": "projet introuvable"}), 404
    now = datetime.now(timezone.utc).isoformat()
    # Réutilise un partage projet de MÊME rôle (sinon un contributeur hériterait des droits d'un éditeur).
    share = db.execute(
        "SELECT * FROM shares WHERE kind = 'project' AND target_id = ? "
        "AND COALESCE(NULLIF(role, ''), CASE WHEN can_edit = 1 THEN 'editor' ELSE 'commenter' END) = ? "
        "ORDER BY id LIMIT 1",
        (project_id, role),
    ).fetchone()
    if share:
        share_id, token, pin, reused = share["id"], share["token"], share["pin"], True
    else:
        token = secrets.token_urlsafe(24)
        pin = f"{secrets.randbelow(10000):04d}"
        cur = db.execute(
            # [T2] L'octroi owner porte SON rôle comme rôle d'accueil : celui que Fabien vient de
            # choisir dans la pop-in, pas le défaut Lecteur.
            "INSERT INTO shares (token, kind, target_id, can_edit, role, created_at, pin, welcome_role) "
            "VALUES (?, 'project', ?, ?, ?, ?, ?, ?)",
            (token, project_id, can_edit, role, now, pin, role),
        )
        share_id, reused = cur.lastrowid, False
    existing = db.execute(
        "SELECT * FROM share_guests WHERE share_id = ? AND email = ?", (share_id, email)
    ).fetchone()
    if existing:
        guest_id = existing["id"]
        db.execute(
            "UPDATE share_guests SET status = 'approved', approved_at = ?, "
            "name = COALESCE(NULLIF(?, ''), name) WHERE id = ?",
            (now, name, guest_id),
        )
    else:
        cur = db.execute(
            "INSERT INTO share_guests (share_id, email, name, guest_token, status, created_at, approved_at, role) "
            "VALUES (?, ?, ?, ?, 'approved', ?, ?, ?)",
            (share_id, email, name, secrets.token_urlsafe(24), now, now, role),
        )
        guest_id = cur.lastrowid
    db.commit()
    hub = _ensure_hub(db, email, name)  # [ONE-LINK-MULTI] garantit le hub de l'e-mail
    _ensure_guest_home(db, email, name)  # [GUEST-HOME] octroi owner = invité approuvé → espace perso
    return jsonify({
        "share_id": share_id, "token": token, "pin": pin, "can_edit": bool(can_edit), "role": role,
        "project": proj["name"], "reused": reused, "url": f"/share/{token}",
        "hub_token": hub["hub_token"] if hub else "", "hub_pin": hub["pin"] if hub else "",
        # [GUEST-MAIL] l'accès créé/réactivé, pour proposer « ✉ Envoyer le récap » dans la foulée.
        "guest_id": guest_id,
    })


@app.route("/api/shares", methods=["POST"])
def create_share():
    data = request.get_json(silent=True) or {}
    kind = (data.get("kind") or "").strip()
    if kind not in ("memo", "project"):
        return jsonify({"error": "kind must be memo or project"}), 400
    try:
        target_id = int(data.get("target_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "target_id required"}), 400
    db = get_db()
    table = "memos" if kind == "memo" else "projects"
    if not db.execute(f"SELECT 1 FROM {table} WHERE id = ?", (target_id,)).fetchone():
        return jsonify({"error": "target not found"}), 404
    token = secrets.token_urlsafe(24)
    pin = f"{secrets.randbelow(10000):04d}"
    # [GUEST-ROLES] `role` (4 niveaux) est la source de vérité ; `can_edit` en dérive (= editor)
    # pour rester cohérent avec le code historique. Repli sur can_edit si role absent (compat API).
    role = _clean_link_role(data.get("role")) or ("editor" if data.get("can_edit") else "viewer")
    can_edit = 1 if role == "editor" else 0
    # [GUEST-ROLES V2 · T2] Rôle d'ACCUEIL du nouveau lien (§5) : celui que l'owner vient de
    # choisir. Le défaut « Lecteur » de la spec ne s'applique donc qu'à un partage créé SANS rôle
    # explicite — sinon créer un lien « Éditeur » ferait entrer ses invités en lecture seule.
    welcome_role = _clean_link_role(data.get("welcome_role")) or role
    wmsg = _clean_welcome_message(data.get("welcome_message"))
    cur = db.execute(
        "INSERT INTO shares (token, kind, target_id, can_edit, role, created_at, pin, "
        "welcome_role, welcome_message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            token,
            kind,
            target_id,
            can_edit,
            role,
            datetime.now(timezone.utc).isoformat(),
            pin,
            welcome_role,
            wmsg,
        ),
    )
    db.commit()
    return (
        jsonify(
            {
                "id": cur.lastrowid,
                "token": token,
                "kind": kind,
                "target_id": target_id,
                "can_edit": bool(can_edit),
                "role": role,
                "pin": pin,
                "welcome_role": welcome_role,
                "welcome_message": wmsg,
            }
        ),
        201,
    )


@app.route("/api/shares/<int:share_id>", methods=["PUT"])
def update_share(share_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    pin = (str(data.get("pin", existing["pin"])) or "").strip()
    if not re.match(r"^\d{4}$", pin):
        return jsonify({"error": "le code doit faire 4 chiffres"}), 400
    # [GUEST-ROLES] `role` prioritaire (repli can_edit pour compat) ; can_edit = (role==editor).
    if "role" in data or _clean_link_role(data.get("role")):
        role = _clean_link_role(data.get("role")) or _share_role(existing)
    elif "can_edit" in data:
        role = "editor" if data.get("can_edit") else "viewer"
    else:
        role = _share_role(existing)
    can_edit = 1 if role == "editor" else 0
    # [GUEST-ROLES V2 · T2] Réglages d'ACCUEIL du lien (§5, « lien collé dans WhatsApp ») : ils ne
    # valent que pour les FUTURS arrivants — les personnes déjà entrées portent leur propre rôle et
    # ne bougent pas. Champs OPTIONNELS : absents = inchangés (la saisie arrive avec la page
    # Partages V2 en T3 ; ici, seule l'API existe).
    welcome_role = _clean_link_role(data.get("welcome_role")) if "welcome_role" in data else ""
    if not welcome_role:
        welcome_role = _welcome_role(existing)
    wmsg = existing["welcome_message"] if "welcome_message" not in data else _clean_welcome_message(
        data.get("welcome_message"))
    # [GUEST-SWITCHES · T3bis] Les trois interrupteurs (§6). Champs OPTIONNELS : absents = inchangés,
    # ce qui permet d'écrire l'un sans réécrire les autres depuis n'importe quel appelant.
    sw = {}
    for key, col in (("sw_history", "sw_history"), ("sw_cross", "sw_cross"), ("sw_votes", "sw_votes")):
        sw[col] = (1 if data.get(key) else 0) if key in data else (1 if _sw_on(existing, col) else 0)
    db.execute(
        "UPDATE shares SET pin = ?, can_edit = ?, role = ?, welcome_role = ?, welcome_message = ?, "
        "sw_history = ?, sw_cross = ?, sw_votes = ? WHERE id = ?",
        (pin, can_edit, role, welcome_role, wmsg,
         sw["sw_history"], sw["sw_cross"], sw["sw_votes"], share_id),
    )
    db.commit()
    return jsonify({"id": share_id, "pin": pin, "can_edit": bool(can_edit), "role": role,
                    "welcome_role": welcome_role, "welcome_message": wmsg,
                    "sw_history": bool(sw["sw_history"]), "sw_cross": bool(sw["sw_cross"]),
                    "sw_votes": bool(sw["sw_votes"])})


@app.route("/api/shares/<int:share_id>", methods=["DELETE"])
def delete_share(share_id):
    db = get_db()
    share = db.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()
    if share:  # [VOTE-DECISION] les invités perdent l'accès → leurs voix du périmètre partent
        scope = _share_scope_project_ids(db, share)
        for g in db.execute(
            "SELECT email FROM share_guests WHERE share_id = ?", (share_id,)
        ).fetchall():
            _delete_votes_for_email(db, g["email"], scope)
            _delete_hearts_for_email(db, g["email"], scope)  # [FESTIVAL-VOTE]
    # [CASCADE-SHARES] Cette route supprimait déjà ses `share_guests`, mais pas ce qui pendait à
    # eux : rôles et demandes restaient, inertes mais accumulés (même défaut que les trois autres
    # portes, corrigé dans le même lot).
    for g in db.execute("SELECT id FROM share_guests WHERE share_id = ?", (share_id,)).fetchall():
        db.execute("DELETE FROM guest_roles WHERE guest_id = ?", (g["id"],))
        db.execute("DELETE FROM role_requests WHERE guest_id = ?", (g["id"],))
        db.execute("DELETE FROM admin_actions WHERE target_guest_id = ? OR actor_guest_id = ?", (g["id"], g["id"]))
    db.execute("DELETE FROM share_guests WHERE share_id = ?", (share_id,))
    _pdf_forget(db, share_id=share_id)   # [MEMO-PDF v2] PDF invités de ce partage
    db.execute("DELETE FROM shares WHERE id = ?", (share_id,))
    db.commit()
    return "", 204


def _get_state(db, key, default=""):
    row = db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def _set_state(db, key, value):
    db.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _owner_name(db):
    """Nom du propriétaire (mentions @, assignations, accusés de lecture).
    Configurable dans Paramètres ; défaut « Fabien »."""
    return (_get_state(db, "owner_name", "Fabien") or "Fabien").strip() or "Fabien"


_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
DEFAULT_MARKER_COLOR = "#e53935"


def _clean_hex_color(value, default):
    """Renvoie une couleur #rrggbb valide, sinon le défaut. Jamais de HTML."""
    v = (str(value or "")).strip()
    return v if _HEX_COLOR_RE.match(v) else default


def _map_marker_color(db):
    """Couleur de repli des points de la carte (mémo sans priorité ni projet).
    Configurable dans Paramètres ; défaut rouge visible."""
    return _clean_hex_color(
        _get_state(db, "map_marker_color", DEFAULT_MARKER_COLOR), DEFAULT_MARKER_COLOR
    )


# ───────────────────────── [FX-CONVERTER] taux de change ─────────────────────────
# Widget convertisseur de devises (voyage Japon, JPY↔EUR). Taux BCE base EUR,
# source Frankfurter (gratuit, sans clé). Cache technique dans app_state (clé
# 'fx_cache'), 1 fetch/jour maximum (refresh paresseux, aucun cron/thread).
# NON exporté (cache technique), NON dans _data_version (volatile — sinon faux reload).
FX_SOURCE_URL = "https://api.frankfurter.app/latest?from=EUR"
_FX_CCY_RE = re.compile(r"^[A-Z]{3}$")


def _fx_today():
    """Jour courant Europe/Paris (gate du refresh 1/jour)."""
    return datetime.now(_APP_TZ).date().isoformat()


def _fx_fetch_rates():
    """Fetch live des taux base EUR (urllib stdlib, timeout court). None si échec/format douteux."""
    try:
        req = urllib.request.Request(
            FX_SOURCE_URL, headers={"User-Agent": f"dash-perso/{APP_VERSION}"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rates = data.get("rates")
        if not isinstance(rates, dict) or not rates:
            return None
        clean = {}
        for k, v in rates.items():
            if isinstance(k, str) and _FX_CCY_RE.match(k) and isinstance(v, (int, float)):
                clean[k] = float(v)
        clean["EUR"] = 1.0  # base
        if len(clean) < 2:
            return None
        return {"date": str(data.get("date") or _fx_today())[:10], "base": "EUR", "rates": clean}
    except Exception:
        return None


def _fx_rates(db):
    """Taux servis au widget. Refresh paresseux (gate = jour de fetch Europe/Paris, robuste
    aux week-ends où la date BCE ne change pas). Échec réseau → dernier cache ; aucun cache
    → {date:None, rates:None}. Jamais de crash/500."""
    today = _fx_today()
    cached = None
    raw = _get_state(db, "fx_cache", "")
    if raw:
        try:
            c = json.loads(raw)
            if isinstance(c, dict):
                cached = c
        except Exception:
            cached = None
    cached_ok = bool(cached and isinstance(cached.get("rates"), dict) and cached.get("rates"))
    if cached_ok and cached.get("fetched_day") == today:
        return {"date": cached.get("date"), "base": cached.get("base", "EUR"), "rates": cached["rates"]}
    fresh = _fx_fetch_rates()
    if fresh:
        fresh["fetched_day"] = today
        fresh["fetched_at"] = datetime.now(timezone.utc).isoformat()
        _set_state(db, "fx_cache", json.dumps(fresh, ensure_ascii=False))
        db.commit()
        return {"date": fresh["date"], "base": fresh["base"], "rates": fresh["rates"]}
    if cached_ok:  # échec réseau : sert le dernier cache connu
        return {"date": cached.get("date"), "base": cached.get("base", "EUR"), "rates": cached["rates"]}
    return {"date": None, "base": "EUR", "rates": None}


@app.route("/api/fx", methods=["GET"])
def api_fx():
    """Owner (derrière Authelia). Lecture seule, aucune donnée utilisateur."""
    return jsonify(_fx_rates(get_db()))


@app.route("/share/<token>/fx", methods=["GET"])
def share_fx(token):
    """Invité : token revalidé, PAS d'approbation ni can_edit (taux publics). Sous /share/* (bypass)."""
    db = get_db()
    if not _share_by_token(db, token):
        return jsonify({"error": "invalid"}), 404
    return jsonify(_fx_rates(db))


@app.route("/share/hub/<hub_token>/fx", methods=["GET"])
def hub_fx(hub_token):
    """Hub : hub revalidé, même logique publique. Sous /share/hub/* (bypass Authelia)."""
    db = get_db()
    if not _hub_by_token(db, hub_token):
        return jsonify({"error": "invalid"}), 404
    return jsonify(_fx_rates(db))


@app.route("/api/settings", methods=["GET"])
def get_settings():
    db = get_db()
    return jsonify(
        {
            "owner_name": _owner_name(db),
            "map_marker_color": _map_marker_color(db),
            "reaction_emojis": _reaction_palette(db),  # [REACTION-PALETTE] palette configurable
            # [HUB-EMAIL-INVITE] booléen seulement — JAMAIS le secret SMTP.
            "smtp_enabled": _smtp_config() is not None,
            # [TOOLBAR-LAYOUT] horloge secondaire = réglage SERVEUR (tous les appareils), '' = aucune.
            "extra_tz": _get_state(db, "extra_tz", ""),
        }
    )


@app.route("/api/settings", methods=["PUT"])
def put_settings():
    db = get_db()
    data = request.get_json(silent=True) or {}
    if "owner_name" in data:
        name = (str(data.get("owner_name") or "")).strip()[:40]
        if not name:
            return jsonify({"error": "nom vide"}), 400
        _set_state(db, "owner_name", name)
        db.commit()
    if "map_marker_color" in data:
        color = _clean_hex_color(data.get("map_marker_color"), DEFAULT_MARKER_COLOR)
        _set_state(db, "map_marker_color", color)
        db.commit()
    if "extra_tz" in data:
        # [TOOLBAR-LAYOUT] identifiant IANA (« Asia/Tokyo ») ou '' ; forme validée par regex,
        # jamais de HTML ni d'espace — le front retombe sur l'identifiant brut s'il ne le connaît pas.
        tz = (str(data.get("extra_tz") or "")).strip()
        if tz and not re.match(r"^[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){0,2}$", tz) or len(tz) > 64:
            return jsonify({"error": "fuseau invalide"}), 400
        _set_state(db, "extra_tz", tz)
        db.commit()
    if "reaction_emojis" in data:
        # [REACTION-PALETTE] Config owner-only de la palette. Validation STRICTE de chaque emoji
        # (un seul grapheme, aucune injection). Liste vide autorisée (owner retire tout).
        raw = data.get("reaction_emojis")
        if not isinstance(raw, list):
            return jsonify({"error": "reaction_emojis doit être une liste"}), 400
        if len(raw) > 40:
            return jsonify({"error": "trop de réactions"}), 400
        cleaned = []
        for e in raw:
            c = _clean_reaction_emoji(e)
            if not c:
                return jsonify({"error": "emoji invalide"}), 400
            if c not in cleaned:
                cleaned.append(c)
        _set_state(db, "reaction_emojis", json.dumps(cleaned, ensure_ascii=False))
        db.commit()
    return jsonify(
        {
            "owner_name": _owner_name(db),
            "map_marker_color": _map_marker_color(db),
            "reaction_emojis": _reaction_palette(db),
        }
    )


# [FAVORITES] Projets/vues épinglés (owner-only, derrière Authelia — RIEN côté /share). Modèle
# TYPÉ {kind, ref} : kind='project' (ref=id projet) | 'view' (ref ∈ FAV_VIEWS). Liste ordonnée par
# position (date d'ajout) ; les favoris projet dont le projet a disparu sont filtrés (défense en
# profondeur avec la purge en cascade de delete_project). Jamais exporté. Toggle par (kind, ref).
FAV_VIEWS = ("plan", "agenda", "memos")


def _clean_favorite(data):
    """Valide un favori {kind, ref} → (kind, ref_text) ou (None, None). ref stocké en TEXT."""
    kind = str((data or {}).get("kind") or "").strip()
    ref = (data or {}).get("ref")
    if kind == "view":
        r = str(ref if ref is not None else "").strip()
        return ("view", r) if r in FAV_VIEWS else (None, None)
    if kind == "project":
        try:
            return ("project", str(int(ref)))
        except (TypeError, ValueError):
            return (None, None)
    return (None, None)


def _favorites_payload(db):
    """Liste TYPÉE ordonnée des favoris, projets disparus filtrés (défense en profondeur)."""
    proj_ids = {r["id"] for r in db.execute("SELECT id FROM projects").fetchall()}
    out = []
    for r in db.execute(
        "SELECT kind, ref FROM favorites ORDER BY position, created_at, id"
    ).fetchall():
        if r["kind"] == "project":
            try:
                pid = int(r["ref"])
            except (TypeError, ValueError):
                continue
            if pid in proj_ids:  # projet supprimé → jamais renvoyé
                out.append({"kind": "project", "ref": pid})
        elif r["kind"] == "view" and r["ref"] in FAV_VIEWS:
            out.append({"kind": "view", "ref": r["ref"]})
    return out


@app.route("/api/favorites", methods=["GET"])
def list_favorites():
    db = get_db()
    return jsonify({"favorites": _favorites_payload(db)})


@app.route("/api/favorites/reorder", methods=["PUT"])
def reorder_favorites():
    # [FAVORITES V1.2] Réordonne la liste TYPÉE (owner-only). Reçoit l'ordre complet [{kind,ref}] ;
    # revalide chaque item, met à jour `position` pour ceux qui existent, ignore les disparus
    # (aucun 500). Ordre MIXTE projet/vue assumé. Renvoie la liste à jour comme GET.
    db = get_db()
    data = request.get_json(silent=True) or {}
    order = data.get("order")
    if not isinstance(order, list):
        return jsonify({"error": "order doit être une liste"}), 400
    pos = 0
    for it in order:
        kind, ref = _clean_favorite(it if isinstance(it, dict) else {})
        if not kind:
            continue
        cur = db.execute(
            "UPDATE favorites SET position = ? WHERE kind = ? AND ref = ?", (pos, kind, ref)
        )
        if cur.rowcount:  # item réellement présent → position consommée
            pos += 1
    db.commit()
    return jsonify({"favorites": _favorites_payload(db)})


@app.route("/api/favorites", methods=["POST"])
def add_favorite():
    db = get_db()
    kind, ref = _clean_favorite(request.get_json(silent=True) or {})
    if not kind:
        return jsonify({"error": "favori invalide"}), 400
    if kind == "project" and not db.execute(
        "SELECT 1 FROM projects WHERE id = ?", (int(ref),)
    ).fetchone():
        return jsonify({"error": "not found"}), 404
    # Idempotent : ne recrée ni ne réordonne un favori déjà présent (INSERT OR IGNORE).
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM favorites").fetchone()[0]
    db.execute(
        "INSERT OR IGNORE INTO favorites (kind, ref, position, created_at) VALUES (?, ?, ?, ?)",
        (kind, ref, max_pos + 1, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    return jsonify({"favorite": True, "kind": kind, "ref": ref})


@app.route("/api/favorites", methods=["DELETE"])
def remove_favorite():
    db = get_db()
    kind, ref = _clean_favorite(request.get_json(silent=True) or {})
    if not kind:
        return jsonify({"error": "favori invalide"}), 400
    db.execute("DELETE FROM favorites WHERE kind = ? AND ref = ?", (kind, ref))
    db.commit()
    return jsonify({"favorite": False, "kind": kind, "ref": ref})


@app.route("/api/guests", methods=["GET"])
def list_guests():
    db = get_db()
    rows = db.execute(
        "SELECT g.*, s.kind, s.target_id, s.can_edit, s.token FROM share_guests g "
        "JOIN shares s ON s.id = g.share_id ORDER BY g.id DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("guest_token", None)
        # [GUEST-ROLES V2 · T2] Le chip de la fiche invité doit dire ce que CETTE PERSONNE peut,
        # pas ce que le lien permet : sans ça, un invité promu par un accord de demande restait
        # affiché « lecture » — l'owner venait pourtant de cliquer « Accorder ». On résout donc le
        # rôle effectif sur le dossier visé (rôle propre, surcharges `guest_roles`, zone, dossier
        # perso), exactement comme le fera la route quand l'invité écrira.
        share = db.execute("SELECT * FROM shares WHERE id = ?", (r["share_id"],)).fetchone()
        pid = _share_request_project(db, share) if share else None
        if share:
            d["can_edit"] = _can(db, share, CAP_EDITER, guest=r, project_id=pid)
            grole, gadd, grem = _resolve_guest_overrides(db, r["id"], pid) if pid else ("", set(), set())
            d["role_effective"] = grole or _guest_link_role(share, r)
            d["welcome_role"] = _welcome_role(share)
            # [GUEST-ROLES V2 · T3] De quoi peindre la pastille de la fiche invité : le rôle du LIEN,
            # d'où vient le rôle effectif (la maquette impose que la pastille dise sa provenance —
            # bord tireté = ajustement individuel), les ajustements fins, le dossier visé, et le
            # nombre de personnes que le lien concerne (le popover en a besoin pour prévenir avant
            # de changer quelque chose qui touche plusieurs personnes).
            d["role_link"] = _guest_link_role(share, r)
            d["role_source"] = "override" if grole else "link"
            d["caps_add"] = sorted(gadd)
            d["caps_remove"] = sorted(grem)
            d["project_id"] = pid
            d["welcome_message"] = _row_get(share, "welcome_message", "") or ""
            d["link_guests"] = db.execute(
                "SELECT COUNT(*) FROM share_guests WHERE share_id = ? AND status = 'approved'",
                (share["id"],),
            ).fetchone()[0]
        if r["kind"] == "memo":
            t = db.execute(
                "SELECT content, title FROM memos WHERE id = ?", (r["target_id"],)
            ).fetchone()
            d["target"] = (
                (_row_get(t, "title") or _text_excerpt(t["content"], 60))
                if t else "(supprimé)"
            )
        else:
            t = db.execute(
                "SELECT name FROM projects WHERE id = ?", (r["target_id"],)
            ).fetchone()
            d["target"] = (t["name"] if t else "(supprimé)")
        out.append(d)
    return jsonify(out)


@app.route("/api/guests/<int:guest_id>", methods=["PUT"])
def update_guest(guest_id):
    data = request.get_json(silent=True) or {}
    status = (data.get("status") or "").strip()
    # [GUEST-AUTO-APPROVE] « pending » n'est plus un état posable : il n'y a plus de file de
    # validation. Restent 'approved' (réactiver un invité révoqué) et 'rejected' (RÉVOCATION,
    # seul contrôle owner désormais).
    if status not in ("approved", "rejected"):
        return jsonify({"error": "status invalide"}), 400
    db = get_db()
    row = db.execute(
        "SELECT email, name FROM share_guests WHERE id = ?", (guest_id,)
    ).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    db.execute(
        "UPDATE share_guests SET status = ?, approved_at = ? WHERE id = ?",
        (
            status,
            datetime.now(timezone.utc).isoformat() if status == "approved" else "",
            guest_id,
        ),
    )
    db.commit()
    if status == "approved":  # [GUEST-HOME] approbation manuelle owner → espace perso (idempotent)
        _ensure_guest_home(db, row["email"], row["name"])
    return jsonify({"id": guest_id, "status": status})


# ───────────── [GUEST-ROLES V2 · T3] fiche invité : rôle et ajustements par dossier ─────────────

# ───────────── [GUEST-ROLES V2 · T4] délégation : poser un rôle et le JOURNALISER ─────────────

def _apply_guest_role(db, guest_id, project_id, role, add, rem, actor, actor_guest_id=None,
                      journal=True):
    """Pose (ou retire) la surcharge d'une personne sur un dossier, en gardant l'état d'AVANT.

    Un seul chemin d'écriture pour l'owner et pour un Admin invité : même effet, même trace. Le
    journal enregistre `prev_*` parce que « révoquer d'un clic » (spec §4) doit savoir quoi
    restaurer — annuler une nomination, ce n'est pas retirer tout rôle, c'est remettre celui d'avant.
    `journal=False` sert aux actes de l'owner qu'on ne veut pas voir remonter comme « actes
    d'administration à surveiller » : c'est lui le point de référence, pas un délégué."""
    prev = db.execute(
        "SELECT role, caps_add, caps_remove FROM guest_roles WHERE guest_id = ? AND project_id = ?",
        (guest_id, project_id),
    ).fetchone()
    now = datetime.now(timezone.utc).isoformat()
    if not role and not add and not rem:
        db.execute("DELETE FROM guest_roles WHERE guest_id = ? AND project_id = ?", (guest_id, project_id))
    else:
        db.execute(
            "INSERT INTO guest_roles (guest_id, project_id, role, caps_add, caps_remove, granted_by, granted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(guest_id, project_id) DO UPDATE SET role = excluded.role, "
            "caps_add = excluded.caps_add, caps_remove = excluded.caps_remove, "
            "granted_by = excluded.granted_by, granted_at = excluded.granted_at",
            (guest_id, project_id, role, json.dumps(sorted(add)), json.dumps(sorted(rem)), actor, now),
        )
    if journal:
        db.execute(
            "INSERT INTO admin_actions (actor, actor_guest_id, target_guest_id, project_id, action, "
            "role, prev_role, prev_caps_add, prev_caps_remove, had_row, created_at) "
            "VALUES (?, ?, ?, ?, 'set_role', ?, ?, ?, ?, ?, ?)",
            (actor, actor_guest_id, guest_id, project_id, role,
             (_row_get(prev, "role", "") if prev else ""),
             (_row_get(prev, "caps_add", "[]") if prev else "[]"),
             (_row_get(prev, "caps_remove", "[]") if prev else "[]"),
             1 if prev else 0, now),
        )
    # [NOTIF-CENTER] la personne visée l'apprend ; l'owner aussi quand c'est un DÉLÉGUÉ qui agit.
    target = db.execute("SELECT * FROM share_guests WHERE id = ?", (guest_id,)).fetchone()
    a_label, a_kind, _ = _notif_actor(db, actor)
    if actor_guest_id is not None:
        a_kind = "guest"
    rs = ["g:%d" % guest_id] + ([""] if actor_guest_id is not None else [])
    _notify(db, rs, "me", "role_granted", a_label, a_kind,
            share_id=target["share_id"] if target else None, project_id=project_id,
            title=_project_name(db, project_id),
            excerpt=({"admin": "Admin", "editor": "Éditeur", "commenter": "Commentateur", "viewer": "Lecteur"}.get(role, role) if role else "rôle retiré"))


def _admin_scope_ok(db, share, guest, project_id):
    """Cet invité peut-il ADMINISTRER ce dossier ? `administrer` est résolu sur le dossier VISÉ, ce
    qui borne mécaniquement la délégation à son sous-arbre : la capacité vient soit d'une surcharge
    posée sur un ancêtre, soit de la propriété du dossier (créateur = admin de naissance). Remonter
    la chaîne, c'est exactement ce que fait `_guest_caps` (spec §4)."""
    return _can(db, share, CAP_ADMINISTRER, guest=guest, project_id=project_id)


@app.route("/share/<token>/guests/<int:target_id>/role", methods=["PUT"])
def share_set_guest_role(token, target_id):
    """[GUEST-ROLES V2 · T4] Un Admin INVITÉ nomme quelqu'un, dans son sous-arbre (spec §4).

    Route publique sous /share/* (bypass Authelia existant — invariant 5). Les gardes, dans l'ordre
    où elles comptent :
      · invité APPROUVÉ, et `administrer` sur le dossier VISÉ (donc dans son sous-arbre) ;
      · la cible doit être un invité DU MÊME LIEN — on ne redistribue pas les droits d'autrui ;
      · on ne se nomme pas soi-même (un Admin ne s'élève pas, il élève les autres) ;
      · le rôle accordé ne dépasse JAMAIS `admin` — « délègue jusqu'à Administrateur, comme eux » ;
      · l'owner est hors d'atteinte : il n'est pas un `share_guest`, aucune cible ne le désigne.
    Chaque acte est journalisé et remonte à l'owner (🔔), qui peut le révoquer d'un clic."""
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    pid = data.get("project_id") or _share_request_project(db, share)
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return jsonify({"error": "project_id invalide"}), 400
    scope = set(_project_descendants(db, share["target_id"])) if share["kind"] == "project" else {pid}
    if pid not in scope:
        return jsonify({"error": "ce dossier n'est pas dans le périmètre de ce partage"}), 400
    if not _admin_scope_ok(db, share, guest, pid):
        return jsonify({"error": "non autorisé"}), 403
    if target_id == guest["id"]:
        return jsonify({"error": "on ne change pas son propre rôle"}), 403
    target = db.execute("SELECT * FROM share_guests WHERE id = ?", (target_id,)).fetchone()
    if not target or target["share_id"] != share["id"]:
        return jsonify({"error": "not found"}), 404
    role = _clean_role(data.get("role"))
    add = _clean_caps(data.get("caps_add") or [])
    rem = _clean_caps(data.get("caps_remove") or [])
    actor = f"{guest['name'] or guest['email']} <{guest['email']}>"
    _apply_guest_role(db, target_id, pid, role, add, rem, actor, actor_guest_id=guest["id"])
    db.commit()
    return jsonify({"guest_id": target_id, "project_id": pid, "role": role,
                    "caps_add": sorted(add), "caps_remove": sorted(rem),
                    "source": "override" if (role or add or rem) else "link"})


def _admin_projects(db, share, guest):
    """Les dossiers du partage que CET invité administre — sa zone d'action, et rien de plus.

    L'admin-ship ne se déduit pas du partage : il se gagne par surcharge posée sur un ancêtre ou
    par propriété (créateur = admin de naissance), donc souvent sur un seul sous-dossier. On teste
    donc dossier par dossier, comme le fera la route d'écriture — une seule source de vérité."""
    if share["kind"] != "project":
        pid = _share_request_project(db, share)
        return [pid] if (pid and _admin_scope_ok(db, share, guest, pid)) else []
    out = []
    for pid in _project_descendants(db, share["target_id"])[:200]:   # borne de sûreté
        if _admin_scope_ok(db, share, guest, pid):
            out.append(pid)
    return out


@app.route("/share/<token>/admin", methods=["GET"])
def share_admin_view(token):
    """[GUEST-ROLES V2 · T4b] Ce qu'un Admin INVITÉ voit dans « Gérer les accès » (maquette).

    Route publique sous /share/* (bypass Authelia existant — invariant 5), LECTURE seule. Ce
    qu'elle expose est exactement ce sur quoi elle laisse agir, ni plus ni moins :
      · les dossiers du partage que cette personne administre (② de la maquette) ;
      · les invités **approuvés du même lien** (le rôle affiché est résolu sur un dossier
        réellement administré — une surcharge posée sur un dossier voisin ne transparaît pas)
        — **jamais l'owner** (il n'est pas un `share_guest`, aucune ligne ne le désigne) et
        **jamais soi-même**, qui apparaît verrouillé plus haut dans l'UI ;
      · les demandes de rôle **en attente** portant sur un dossier administré (④).
    Ce panneau n'est pas la page Partages de l'owner en petit : c'est une fenêtre sur SON
    périmètre — les DOSSIERS et les DEMANDES s'arrêtent au sous-arbre administré, et un rôle
    réglé ailleurs ne s'y lit pas. La liste des personnes, elle, est celle du lien : quelqu'un
    entré par le même jeton n'est pas un secret pour un autre porteur de ce jeton.
    L'e-mail des autres n'est PAS exposé (le nom suffit à nommer quelqu'un — même doctrine que les
    votants de [COMMENT-REACTIONS])."""
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    admin_pids = _admin_projects(db, share, guest)
    if not admin_pids:
        return jsonify({"error": "non autorisé"}), 403
    root_pid = admin_pids[0]
    names = {}
    for pid in admin_pids:
        r = db.execute("SELECT name FROM projects WHERE id = ?", (pid,)).fetchone()
        if r:
            names[pid] = r["name"] or ""
    admin_set = set(admin_pids)
    people = []
    for r in db.execute(
        "SELECT * FROM share_guests WHERE share_id = ? AND status = 'approved' AND id != ? ORDER BY id",
        (share["id"], guest["id"]),
    ).fetchall():
        # Le rôle se lit SUR UN DOSSIER : on montre celui de la surcharge la plus proche dans mon
        # sous-arbre quand il y en a une (c'est là que la personne a été réglée), sinon celui de la
        # racine que j'administre. Sans ça, la rangée dirait « Lecteur » à quelqu'un qu'on vient de
        # nommer Éditeur sur un sous-dossier — le mensonge déjà corrigé en T2 côté owner.
        over = db.execute(
            "SELECT project_id, role FROM guest_roles WHERE guest_id = ? AND role != '' ORDER BY project_id",
            (r["id"],),
        ).fetchall()
        mine = [o for o in over if o["project_id"] in admin_set]
        pid = mine[0]["project_id"] if mine else root_pid
        grole = _resolve_guest_overrides(db, r["id"], pid)[0]
        people.append({
            "id": r["id"],
            "name": (r["name"] or r["email"] or "").split("@")[0],
            "project_id": pid,
            "project": names.get(pid, ""),
            "role_effective": grole or _guest_link_role(share, r),
            "role_link": _guest_link_role(share, r),
            "role_source": "override" if grole else "link",
        })
    requests_out = [
        q for q in _pending_role_requests(db)
        if q["project_id"] in admin_set
        and db.execute("SELECT share_id FROM share_guests WHERE id = ?", (q["guest_id"],)).fetchone()["share_id"] == share["id"]
        and q["guest_id"] != guest["id"]
    ]
    for q in requests_out:
        q.pop("email", None)   # le nom suffit : l'e-mail reste owner-only
    return jsonify({
        "me": {"id": guest["id"], "name": (guest["name"] or guest["email"] or "").split("@")[0]},
        "root_id": root_pid,
        "root": names.get(root_pid, ""),
        "folders": [{"id": p, "name": names.get(p, "")} for p in admin_pids],
        "guests": people,
        "requests": requests_out,
        "roles": list(ASSIGNABLE_ROLES),
    })


@app.route("/share/<token>/role-request/<int:req_id>", methods=["POST"])
def share_decide_role_request(token, req_id):
    """[GUEST-ROLES V2 · T4b] Un Admin invité accorde (ou écarte) une demande de son sous-arbre (④).

    Accorder passe par `_apply_guest_role` — **la même porte que la nomination manuelle** (T4a), donc
    l'acte est journalisé, remonte à l'owner (🔔) et reste **révocable**. C'est le point important :
    un délégué ne dispose d'aucun chemin d'écriture qui échapperait au journal, sinon « révoquer
    d'un clic » ne vaudrait que pour la moitié de ses actes.
    Écarter ne notifie rien et n'écrit aucun rôle : la demande sort de la file, sans « refusé »
    signifié à personne (même doctrine que la décision owner).
    Gardes identiques à T4a : invité approuvé, `administrer` sur le dossier VISÉ par la demande,
    demandeur du MÊME lien, et jamais soi-même."""
    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "").strip().lower()
    if decision not in ("grant", "ignore"):
        return jsonify({"error": "decision must be grant or ignore"}), 400
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    r = db.execute("SELECT * FROM role_requests WHERE id = ?", (req_id,)).fetchone()
    if not r or r["status"] != "pending":
        return jsonify({"error": "not found"}), 404
    if r["guest_id"] == guest["id"]:
        return jsonify({"error": "on ne tranche pas sa propre demande"}), 403
    asker = db.execute("SELECT * FROM share_guests WHERE id = ?", (r["guest_id"],)).fetchone()
    if not asker or asker["share_id"] != share["id"]:
        return jsonify({"error": "not found"}), 404
    pid = r["project_id"]
    if not pid or not _admin_scope_ok(db, share, guest, pid):
        return jsonify({"error": "non autorisé"}), 403
    now = datetime.now(timezone.utc).isoformat()
    role = _clean_requested_role(r["role_requested"])
    if decision == "grant" and role:
        actor = f"{guest['name'] or guest['email']} <{guest['email']}>"
        # Les ajustements fins déjà posés sur cette personne (par l'owner, ou par la fiche invité
        # de T3) sont RELUS et repassés tels quels : `_apply_guest_role` réécrit la ligne entière,
        # donc lui donner des ensembles vides effacerait ces réglages. La décision owner prend le
        # même soin (« on ne détruit jamais un réglage fin en accordant un rôle ») — accorder une
        # demande n'est pas une remise à zéro.
        # ⚠ On lit la ligne EXACTE (guest, dossier), pas `_resolve_guest_overrides` : celui-ci
        # remonte au plus proche ANCÊTRE, et recopier ses caps ici fabriquerait sur ce dossier des
        # réglages qui n'y étaient pas — en figeant du même coup un héritage qui devait rester vivant.
        _row = db.execute(
            "SELECT caps_add, caps_remove FROM guest_roles WHERE guest_id = ? AND project_id = ?",
            (r["guest_id"], pid),
        ).fetchone()
        keep_add = _clean_caps(json.loads(_row["caps_add"] or "[]")) if _row else set()
        keep_rem = _clean_caps(json.loads(_row["caps_remove"] or "[]")) if _row else set()
        _apply_guest_role(db, r["guest_id"], pid, role, keep_add, keep_rem, actor,
                          actor_guest_id=guest["id"])
    db.execute(
        "UPDATE role_requests SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
        ("granted" if decision == "grant" else "refused", now, str(guest["id"]), req_id),
    )
    db.commit()
    return jsonify({"id": req_id, "status": "granted" if decision == "grant" else "refused",
                    "guest_id": r["guest_id"], "project_id": pid,
                    "role": role if decision == "grant" else ""})


@app.route("/api/guests/<int:guest_id>/role", methods=["PUT"])
def set_guest_role(guest_id):
    """Rôle et ajustements fins d'UNE personne sur UN dossier (surcharge `guest_roles`).

    C'est l'étage « personne » de la maquette : ce qu'on pose ici ne touche QUE cet invité, jamais
    les autres entrés par le même lien. `role: ''` + aucun ajustement = on retire la surcharge et
    la personne retombe sur le rôle du lien (le popover appelle ça « suit le lien »).

    `caps_add`/`caps_remove` sont les trois états de la maquette : neutre (dans aucune liste),
    accordé, retiré. Le retrait est ABSOLU (§11.6) — il tient même si le dossier est ouvert à tous,
    et c'est précisément pourquoi il se règle ici, personne par personne."""
    db = get_db()
    g = db.execute("SELECT * FROM share_guests WHERE id = ?", (guest_id,)).fetchone()
    if not g:
        return jsonify({"error": "not found"}), 404
    share = db.execute("SELECT * FROM shares WHERE id = ?", (g["share_id"],)).fetchone()
    if not share:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    pid = data.get("project_id") or _share_request_project(db, share)
    if not pid:
        return jsonify({"error": "aucun dossier à régler ici"}), 400
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return jsonify({"error": "project_id invalide"}), 400
    # Le dossier doit appartenir au PÉRIMÈTRE du partage : on ne règle pas les droits de quelqu'un
    # sur un dossier auquel son lien ne donne pas accès (ce serait un accès créé en douce).
    scope = set(_project_descendants(db, share["target_id"])) if share["kind"] == "project" else {pid}
    if pid not in scope:
        return jsonify({"error": "ce dossier n'est pas dans le périmètre de ce partage"}), 400
    role = _clean_role(data.get("role"))
    add = _clean_caps(data.get("caps_add") or [])
    rem = _clean_caps(data.get("caps_remove") or [])
    # [T4] Même chemin d'écriture que la délégation invitée, mais SANS entrée au journal : le
    # journal sert à surveiller ce que les délégués font, pas à se surveiller soi-même.
    _apply_guest_role(db, guest_id, pid, role, add, rem, "", journal=False)
    db.commit()
    return jsonify({"guest_id": guest_id, "project_id": pid, "role": role,
                    "caps_add": sorted(add), "caps_remove": sorted(rem),
                    "source": "override" if (role or add or rem) else "link"})


def _admin_actions_payload(db, limit=30):
    """Actes d'administration des DÉLÉGUÉS, du plus récent au plus ancien, avec de quoi les lire
    en une phrase (« Phiphi a nommé Zack Éditeur sur Voyage eclipse ») et les révoquer."""
    out = []
    for r in db.execute(
        "SELECT a.*, t.name AS target_name, t.email AS target_email, p.name AS project_name "
        "FROM admin_actions a "
        "LEFT JOIN share_guests t ON t.id = a.target_guest_id "
        "LEFT JOIN projects p ON p.id = a.project_id "
        "ORDER BY a.created_at DESC, a.id DESC LIMIT ?", (limit,),
    ).fetchall():
        out.append({
            "id": r["id"],
            "actor": (r["actor"] or "").replace("<", "").split(" ")[0] or "Un admin",
            "actor_full": r["actor"],
            "target": r["target_name"] or r["target_email"] or "(invité retiré)",
            "project": r["project_name"] or "(dossier supprimé)",
            "role": r["role"],
            "prev_role": r["prev_role"],
            "created_at": r["created_at"],
            "revoked": bool((r["revoked_at"] or "").strip()),
        })
    return out


@app.route("/api/admin-actions", methods=["GET"])
def list_admin_actions():
    return jsonify(_admin_actions_payload(get_db()))


@app.route("/api/admin-actions/<int:action_id>/revoke", methods=["POST"])
def revoke_admin_action(action_id):
    """Révoque un acte d'un délégué : REMET L'ÉTAT D'AVANT (spec §4, « l'owner révoque tout d'un
    clic »). Ce n'est pas « retirer le rôle » — si la personne était déjà Commentatrice avant d'être
    nommée Éditrice, elle redevient Commentatrice, pas rien. Un acte déjà révoqué ne l'est pas deux
    fois (404) : rejouer une révocation écraserait un réglage posé entre-temps."""
    db = get_db()
    a = db.execute("SELECT * FROM admin_actions WHERE id = ?", (action_id,)).fetchone()
    if not a or (a["revoked_at"] or "").strip():
        return jsonify({"error": "not found"}), 404
    now = datetime.now(timezone.utc).isoformat()
    if a["had_row"]:
        db.execute(
            "INSERT INTO guest_roles (guest_id, project_id, role, caps_add, caps_remove, granted_by, granted_at) "
            "VALUES (?, ?, ?, ?, ?, '', ?) "
            "ON CONFLICT(guest_id, project_id) DO UPDATE SET role = excluded.role, "
            "caps_add = excluded.caps_add, caps_remove = excluded.caps_remove, granted_at = excluded.granted_at",
            (a["target_guest_id"], a["project_id"], a["prev_role"],
             a["prev_caps_add"], a["prev_caps_remove"], now),
        )
    else:
        # Il n'y avait aucune surcharge avant l'acte : la révocation la fait disparaître, et la
        # personne retombe sur le rôle de son lien.
        db.execute("DELETE FROM guest_roles WHERE guest_id = ? AND project_id = ?",
                   (a["target_guest_id"], a["project_id"]))
    db.execute("UPDATE admin_actions SET revoked_at = ? WHERE id = ?", (now, action_id))
    db.commit()
    return jsonify({"id": action_id, "revoked": True, "restored_role": a["prev_role"]})


@app.route("/api/shares/<int:share_id>/propagate", methods=["POST"])
def propagate_welcome_role(share_id):
    """Applique le rôle d'accueil du lien aux personnes DÉJÀ entrées par lui (spec §5, « et les
    déjà-entrés ? »).

    Par défaut, changer le rôle d'accueil ne vaut que pour les futurs arrivants — c'est tout
    l'intérêt des deux étages. Cette route est l'action EXPLICITE que la maquette place derrière un
    second bouton. Elle réécrit `share_guests.role`, donc elle **ne touche à aucune surcharge** :
    une personne ajustée à la main sur un dossier garde son ajustement (les lignes `guest_roles`
    priment sur leur sous-arbre). C'est la promesse « jamais écrasé par une action de masse »."""
    db = get_db()
    share = db.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()
    if not share:
        return jsonify({"error": "not found"}), 404
    wrole = _welcome_role(share)
    cur = db.execute(
        "UPDATE share_guests SET role = ? WHERE share_id = ? AND status = 'approved'",
        (wrole, share_id),
    )
    db.commit()
    # Nombre de personnes qui gardent malgré tout un réglage propre sur un dossier : l'UI le dit,
    # pour que « appliqué à N personnes » ne se lise pas comme « tout a été aligné ».
    kept = db.execute(
        "SELECT COUNT(DISTINCT gr.guest_id) FROM guest_roles gr "
        "JOIN share_guests g ON g.id = gr.guest_id WHERE g.share_id = ?", (share_id,),
    ).fetchone()[0]
    return jsonify({"share_id": share_id, "role": wrole, "updated": cur.rowcount, "overrides_kept": kept})


@app.route("/api/guests/<int:guest_id>/send-recap", methods=["POST"])
def send_guest_recap(guest_id):
    """[GUEST-MAIL] Envoie à CET invité le récap de son accès : mot d'accueil + lien du partage
    (+ code, optionnel). Owner-only (derrière Authelia) : aucune route publique nouvelle,
    invariant 5 non concerné. Le destinataire est FORCÉ = l'e-mail enregistré de l'invité — le
    corps de requête ne porte QUE le mot d'accueil et la case « inclure le code » (jamais une
    adresse → pas de relais ouvert). Rate-limit partagé avec [HUB-EMAIL-INVITE]. Ni le secret
    SMTP ni le CODE n'apparaissent dans les logs. Export 27 inchangé (rien de persisté)."""
    cfg = _smtp_config()
    if not cfg:
        return jsonify({"error": "SMTP non configuré (renseigner SMTP_* dans .env)"}), 400
    if _invite_throttled():
        return jsonify({"error": "trop d'envois, réessaie dans une minute"}), 429
    db = get_db()
    row = db.execute(
        "SELECT g.id, g.email, g.name, g.status, s.kind, s.target_id, s.token, s.pin "
        "FROM share_guests g JOIN shares s ON s.id = g.share_id WHERE g.id = ?",
        (guest_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "invité introuvable"}), 404
    to_email = parseaddr(row["email"] or "")[1].strip().lower()  # destinataire = e-mail de l'invité, point.
    if "@" not in to_email:
        return jsonify({"error": "e-mail de l'invité invalide"}), 400
    data = request.get_json(silent=True) or {}
    message = _clean_recap_message(data.get("message"))
    # Case cochée par défaut (décision Fabien) : lien + code dans le même mail, cercle privé.
    include_pin = data.get("include_pin", True) is not False
    pin = (_row_get(row, "pin") or "") if include_pin else ""
    if row["kind"] == "memo":
        t = db.execute(
            "SELECT content, title FROM memos WHERE id = ?", (row["target_id"],)
        ).fetchone()
        target = (_row_get(t, "title") or _text_excerpt(t["content"], 60)) if t else ""
    else:
        t = db.execute(
            "SELECT name FROM projects WHERE id = ?", (row["target_id"],)
        ).fetchone()
        target = t["name"] if t else ""
    share_url = request.host_url.rstrip("/") + "/share/" + row["token"]
    try:
        _send_share_recap(
            cfg, to_email, row["name"] or "", _owner_name(db),
            row["kind"], target, share_url, pin, message,
        )
    except Exception:
        # Ne jamais exposer/loguer le secret SMTP, le détail brut ni le CODE.
        app.logger.warning("send-recap: échec SMTP pour l'invité %s", guest_id)
        return jsonify({"error": "échec de l'envoi (voir la configuration SMTP)"}), 502
    _INVITE_SENT.append(time.time())
    return jsonify({"ok": True, "email": to_email, "pin_included": bool(pin)})


@app.route("/api/guests/rename", methods=["POST"])
def rename_guest():
    """Renomme un invité (tous ses accès, par e-mail). Cosmétique : les attributions
    déjà enregistrées (assignés, commentaires) gardent l'ancien nom."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    name = (str(data.get("name") or "")).strip()[:60]
    if not email:
        return jsonify({"error": "email requis"}), 400
    if not name:
        return jsonify({"error": "nom vide"}), 400
    db = get_db()
    cur = db.execute(
        "UPDATE share_guests SET name = ? WHERE lower(email) = ?", (name, email)
    )
    db.commit()
    return jsonify({"email": email, "name": name, "updated": cur.rowcount})


@app.route("/api/guests/update", methods=["POST"])
def update_guest_identity():
    """[GUEST-EDIT] Modifie l'identité d'un invité (owner-only) : nom et/ou e-mail.
    Re-keyage atomique share_guests + guest_hubs (pending inclus, un seul commit) ;
    collision avec un e-mail déjà invité → 409 sans rien modifier (jamais de fusion
    silencieuse — invariant 5). Lien (hub_token), code (pin), session (session_token)
    et guest_token INTACTS : transparent pour l'invité. L'historique (commentaires
    signés, memos.created_by, memo_revisions.editor) n'est PAS réécrit (comme le
    renommage existant)."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    name = (str(data.get("name") or "")).strip()[:60]
    new_email = (str(data.get("new_email") or "")).strip().lower()
    if not email:
        return jsonify({"error": "email requis"}), 400
    db = get_db()
    has_access = (
        db.execute(
            "SELECT 1 FROM share_guests WHERE lower(email) = ? LIMIT 1", (email,)
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM guest_hubs WHERE email = ? LIMIT 1", (email,)
        ).fetchone()
    )
    if not has_access:
        return jsonify({"error": "invité introuvable"}), 404
    if new_email == email:
        new_email = ""
    if new_email:
        if "@" not in new_email or len(new_email) > 120:
            return jsonify({"error": "e-mail invalide"}), 400
        clash = (
            db.execute(
                "SELECT 1 FROM share_guests WHERE lower(email) = ? LIMIT 1", (new_email,)
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM guest_hubs WHERE email = ? LIMIT 1", (new_email,)
            ).fetchone()
        )
        if clash:
            return jsonify({"error": "cet e-mail a déjà des accès"}), 409
    updated = 0
    if name:
        updated += db.execute(
            "UPDATE share_guests SET name = ? WHERE lower(email) = ?", (name, email)
        ).rowcount
        db.execute("UPDATE guest_hubs SET name = ? WHERE email = ?", (name, email))
    if new_email:
        updated += db.execute(
            "UPDATE share_guests SET email = ? WHERE lower(email) = ?", (new_email, email)
        ).rowcount
        db.execute(
            "UPDATE guest_hubs SET email = ? WHERE email = ?", (new_email, email)
        )
    db.commit()
    return jsonify({"email": new_email or email, "name": name, "updated": updated})


@app.route("/api/guests/<int:guest_id>", methods=["DELETE"])
def delete_guest(guest_id):
    # Suppression (a) : retire UN accès dossier d'un invité. Le hub & le code restent,
    # le dossier disparaît simplement de sa page hub (et son /share cesse pour lui).
    db = get_db()
    g = db.execute(
        "SELECT sg.email AS email, s.kind AS kind, s.target_id AS target_id "
        "FROM share_guests sg JOIN shares s ON s.id = sg.share_id WHERE sg.id = ?",
        (guest_id,),
    ).fetchone()
    if g:  # [VOTE-DECISION] cascade des voix de cet accès (scope du partage concerné)
        scope = _share_scope_project_ids(db, g)
        _delete_votes_for_email(db, g["email"], scope)
        _delete_hearts_for_email(db, g["email"], scope)  # [FESTIVAL-VOTE]
    # [GUEST-ROLES V2 · T2-FIX] Cascade des tables T1/T2 (constat de la passe Cowork sur 211) :
    # sans elle, retirer un accès laissait derrière lui la surcharge de rôle et les demandes de cet
    # invité. Inertes — plus aucun `guest_id` ne les atteint — mais elles s'accumulent et la fiche
    # invité de T3 les relirait. On nettoie à la source plutôt que d'apprendre à vivre avec.
    db.execute("DELETE FROM guest_roles WHERE guest_id = ?", (guest_id,))
    db.execute("DELETE FROM role_requests WHERE guest_id = ?", (guest_id,))
    db.execute("DELETE FROM admin_actions WHERE target_guest_id = ? OR actor_guest_id = ?", (guest_id, guest_id))
    db.execute("DELETE FROM share_guests WHERE id = ?", (guest_id,))
    db.commit()
    return "", 204


# ───────────────── [ONE-LINK-MULTI] gestion des hubs (owner-only, derrière Authelia) ─────────────────

@app.route("/api/hubs", methods=["GET"])
def list_hubs():
    """Un hub par e-mail (créé à la volée pour les invités historiques — idempotent).
    Sert l'en-tête « par personne » de 🔗 Partages : lien-hub + code + accès."""
    db = get_db()
    emails = [
        r["email"] for r in db.execute(
            "SELECT DISTINCT lower(email) AS email FROM share_guests WHERE email != ''"
        ).fetchall()
    ]
    out = {}
    for email in emails:
        name = ""
        nrow = db.execute(
            "SELECT name FROM share_guests WHERE lower(email) = ? AND COALESCE(name,'') != '' "
            "ORDER BY id LIMIT 1", (email,)
        ).fetchone()
        if nrow:
            name = nrow["name"]
        hub = _ensure_hub(db, email, name)
        if not hub:
            continue
        out[email] = {
            "email": email,
            "name": hub["name"] or "",
            "hub_token": hub["hub_token"],
            "pin": hub["pin"] or "",
            "url": f"/share/hub/{hub['hub_token']}",
            "folders_count": len(_hub_folders(db, email)),
            # [GUEST-EDIT] dernière connexion (ISO, '' = jamais) — owner-only,
            # jamais dans share_data/hub_data.
            "last_seen_at": _row_get(hub, "last_seen_at") or "",
        }
    return jsonify(list(out.values()))


@app.route("/api/hubs/<hub_token>", methods=["DELETE"])
def delete_hub(hub_token):
    # Suppression (b) : RETIRER L'INVITÉ — coupe tout. Supprime tous ses share_guests
    # ET le hub → lien mort. Les shares (dossiers) subsistent pour d'autres invités.
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "hub introuvable"}), 404
    _delete_votes_for_email(db, hub["email"], None)  # [VOTE-DECISION] coupe tout → toutes ses voix
    _delete_hearts_for_email(db, hub["email"], None)  # [FESTIVAL-VOTE] et tous ses ❤️
    db.execute("DELETE FROM share_guests WHERE lower(email) = ?", (hub["email"],))
    db.execute("DELETE FROM guest_hubs WHERE id = ?", (hub["id"],))
    db.commit()
    return "", 204


@app.route("/api/hubs/<hub_token>/rotate", methods=["POST"])
def rotate_hub(hub_token):
    # (c) Régénérer le LIEN : nouveau hub_token, accès & code conservés. Nouvelle URL à renvoyer.
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "hub introuvable"}), 404
    new_token = secrets.token_urlsafe(24)
    # [HUB-SESSION] Nouveau lien ⇒ nouvelle session : l'ancien cookie (path périmé) n'est plus
    # jamais envoyé, ET le token serveur change (ceinture + bretelles) → tous re-PIN.
    db.execute(
        "UPDATE guest_hubs SET hub_token = ?, session_token = ? WHERE id = ?",
        (new_token, secrets.token_urlsafe(24), hub["id"]),
    )
    db.commit()
    return jsonify({"hub_token": new_token, "url": f"/share/hub/{new_token}", "pin": hub["pin"] or ""})


@app.route("/api/hubs/<hub_token>/rotate-pin", methods=["POST"])
def rotate_hub_pin(hub_token):
    # (d) Régénérer le CODE : nouveau pin, lien & accès conservés. Découplé de (c).
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "hub introuvable"}), 404
    new_pin = f"{secrets.randbelow(10000):04d}"
    # [HUB-SESSION] Nouveau code ⇒ nouvelle session : toutes les sessions cookie retombent
    # sur l'écran code (révocation globale, tous les appareils).
    db.execute(
        "UPDATE guest_hubs SET pin = ?, session_token = ? WHERE id = ?",
        (new_pin, secrets.token_urlsafe(24), hub["id"]),
    )
    db.commit()
    return jsonify({"hub_token": hub_token, "pin": new_pin})


@app.route("/api/hubs/<hub_token>/send-invite", methods=["POST"])
def send_hub_invite(hub_token):
    # [HUB-EMAIL-INVITE] Envoie le lien-hub + code à l'e-mail DE CE HUB (jamais un destinataire
    # libre du client → pas de relais ouvert). Owner-only (derrière Authelia). Secret hors base.
    cfg = _smtp_config()
    if not cfg:
        return jsonify({"error": "SMTP non configuré (renseigner SMTP_* dans .env)"}), 400
    if _invite_throttled():
        return jsonify({"error": "trop d'envois, réessaie dans une minute"}), 429
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "hub introuvable"}), 404
    to_email = parseaddr(hub["email"] or "")[1].strip().lower()  # destinataire = e-mail du hub, point.
    if "@" not in to_email:
        return jsonify({"error": "e-mail du hub invalide"}), 400
    hub_url = request.host_url.rstrip("/") + "/share/hub/" + hub["hub_token"]
    try:
        _send_hub_invite(cfg, to_email, hub["name"] or "", hub_url, hub["pin"] or "")
    except Exception:
        # Ne jamais exposer/loguer le secret ni le détail SMTP brut.
        app.logger.warning("send-invite: échec SMTP pour le hub %s", hub["id"])
        return jsonify({"error": "échec de l'envoi (voir la configuration SMTP)"}), 502
    _INVITE_SENT.append(time.time())
    return jsonify({"ok": True, "email": to_email})


def _data_version(db):
    """[AUTO-REFRESH] Empreinte cheap de l'état des données visibles du dashboard.

    Change dès qu'une donnée change, quelle que soit l'origine (owner, invité,
    autre onglet/appareil, API) → le poll du front recharge sur toute variation.
    Colonnes légères uniquement : le contenu des mémos/liens n'est jamais lu
    (toute édition bump `updated_at`) ; positions incluses (les reorders ne
    touchent pas `updated_at`). `app_state` exclut `activity_seen_at` (volatile,
    propre au badge — sinon « marquer vu » déclencherait un reload inutile).
    Lecture seule, aucun changement d'export.
    """
    h = hashlib.md5()
    queries = (
        "SELECT id, position, category_id, updated_at FROM links ORDER BY id",
        "SELECT id, name, color, emoji, position FROM categories ORDER BY id",
        "SELECT id, position, project_id, priority, done, due_date, due_time, due_end, "
        "end_time, deleted_at, updated_at, perm_vote, perm_comment FROM memos ORDER BY id",  # [FESTIVAL-VOTE] end_time ; [GUEST-ROLES] perm_* ; [MEMO-DATE-RANGE] due_end
        "SELECT * FROM projects ORDER BY id",
        "SELECT * FROM priorities ORDER BY id",
        "SELECT * FROM shares ORDER BY id",
        "SELECT id, share_id, email, name, status, approved_at FROM share_guests ORDER BY id",
        "SELECT id, email, name, pin FROM guest_hubs ORDER BY id",
        # [COMMENTS-V2 addendum] MAX(deleted_at) : une suppression douce ne bouge ni le COUNT ni
        # les MAX ci-dessus — sans ce signal, le poll owner ne verrait pas la pierre tombale.
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(created_at), ''), COALESCE(MAX(deleted_at), '') FROM memo_comments",
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM comment_reactions",  # [COMMENT-REACTIONS]
        # [VOTE-DECISION] voix ; les flags/état de vote des projets sont déjà couverts par
        # le « SELECT * FROM projects » ci-dessus (vote_enabled/deadline/closed/winner…).
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(created_at), '') FROM memo_votes",
        # [FESTIVAL-VOTE] coups de cœur ❤️ (poser/retirer un ❤️ rafraîchit les clients).
        "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(created_at), '') FROM memo_hearts",
        # [VOTE-GROUPS] votes nommés + options + rattachement des voix (memo_votes.vote_id).
        "SELECT id, name, vote_mode, vote_deadline, vote_closed, vote_winner_ids, created_by, event_date FROM votes ORDER BY id",
        "SELECT vote_id, memo_id FROM vote_options ORDER BY vote_id, memo_id",
        "SELECT COALESCE(vote_id, -1) AS vid, COUNT(*) FROM memo_votes GROUP BY vid ORDER BY vid",
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM memo_history",
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM attachments",  # [ATTACHMENTS]
        # [IMAGE-TRASH] restaurer bump memos.updated_at, mais PURGER ne touche aucun mémo :
        # sans ce signal, la vue Corbeille d'un autre onglet garderait l'image fantôme.
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM image_trash",
        "SELECT kind, ref, position FROM favorites ORDER BY position, kind, ref",  # [FAVORITES]
        # [FX-CONVERTER] exclut fx_cache (volatile, refresh quotidien) comme activity_seen_at.
        "SELECT key, value FROM app_state WHERE key NOT IN ('activity_seen_at', 'fx_cache') ORDER BY key",
    )
    for q in queries:
        for row in db.execute(q):
            h.update(repr(tuple(row)).encode())
        h.update(b"|")
    return h.hexdigest()


@app.route("/api/activity", methods=["GET"])
def activity():
    db = get_db()
    # [GUEST-AUTO-APPROVE] plus de file de validation → le compteur reste exposé (compat des
    # appelants) mais vaut 0 : plus aucun invité ne peut être « en attente ».
    pending = 0
    revisions = db.execute(
        "SELECT r.*, m.content AS memo_content FROM memo_revisions r "
        "LEFT JOIN memos m ON m.id = r.memo_id "
        "WHERE r.share_id IS NOT NULL ORDER BY r.edited_at DESC, r.id DESC LIMIT 50"
    ).fetchall()
    seen_at = _get_state(db, "activity_seen_at", "")
    out_rev = []
    unseen = 0
    for r in revisions:
        d = {
            "id": r["id"],
            "memo_id": r["memo_id"],
            "editor": r["editor"],
            "edited_at": r["edited_at"],
            "memo_content": r["memo_content"],
            "created": r["before"] is None,
            "before": json.loads(r["before"]) if r["before"] else None,
            "after": json.loads(r["after"]) if r["after"] else None,
        }
        if r["edited_at"] > seen_at:
            unseen += 1
        out_rev.append(d)
    unseen += db.execute(
        "SELECT COUNT(*) FROM memo_comments WHERE share_id IS NOT NULL AND created_at > ? "
        "AND COALESCE(deleted_at, '') = ''",   # [COMMENTS-V2 addendum] pas de 🔔 sur une tombale
        (seen_at,),
    ).fetchone()[0]
    # [GUEST-ROLES V2 · T2] Les demandes de rôle voyagent avec l'activité : l'owner les voit là où
    # il voit déjà « ce que les invités ont fait », et décide sans second appel ni second écran.
    role_reqs = _pending_role_requests(db)
    # [GUEST-ROLES V2 · T4] Les actes des délégués remontent avec l'activité : décision Fabien =
    # notification, PAS d'approbation préalable (spec §4). Un acte non révoqué et postérieur au
    # dernier « vu » compte dans le 🔔 — l'owner apprend qu'on a nommé quelqu'un chez lui.
    admin_acts = _admin_actions_payload(db)
    unseen += sum(1 for a in admin_acts if not a["revoked"] and (a["created_at"] or "") > seen_at)
    unread_me = _notif_unread(db, "")   # [NOTIF-CENTER] le badge = « pour moi » non lues, rien d'autre
    return jsonify(
        {
            "pending_guests": pending,
            "unseen": unread_me,          # compat : même valeur que unread_me pendant ce lot, retiré en V2
            "unread_me": unread_me,
            "box_unread": _box_unread(db),   # [CC-BOITE] badge de la sidebar
            "role_requests": role_reqs,
            "admin_actions": admin_acts,
            "revisions": out_rev,
            "data_version": _data_version(db),
            "build_version": BUILD_VERSION,  # [UPDATE-PROMPT] invite si ≠ version embarquée au rendu
        }
    )


# ───────── [GUEST-ROLES V2 · T2] demandes de rôle — côté owner (derrière Authelia) ─────────
# Aucune route publique nouvelle : l'invité demande sous /share/*, l'owner décide ici.

def _pending_role_requests(db):
    """Demandes EN ATTENTE, enrichies de quoi décider sans rien chercher : qui, quel dossier, quel
    rôle demandé, quel rôle déjà détenu. Les demandes tranchées ne remontent pas (c'est une file)."""
    out = []
    for r in db.execute(
        "SELECT rr.*, g.name, g.email, g.role AS guest_role, g.share_id, p.name AS project_name "
        "FROM role_requests rr "
        "JOIN share_guests g ON g.id = rr.guest_id "
        "LEFT JOIN projects p ON p.id = rr.project_id "
        "WHERE rr.status = 'pending' ORDER BY rr.created_at DESC, rr.id DESC LIMIT 50"
    ).fetchall():
        share = db.execute("SELECT * FROM shares WHERE id = ?", (r["share_id"],)).fetchone()
        out.append({
            "id": r["id"],
            "guest_id": r["guest_id"],
            "name": r["name"] or r["email"],
            "email": r["email"],
            "project_id": r["project_id"],
            "project": r["project_name"] or "",
            "role_requested": r["role_requested"],
            "current_role": (_clean_role(r["guest_role"]) or (_share_role(share) if share else "")),
            "created_at": r["created_at"],
        })
    return out


@app.route("/api/role-requests", methods=["GET"])
def list_role_requests():
    return jsonify(_pending_role_requests(get_db()))


@app.route("/api/role-requests/<int:req_id>", methods=["POST"])
def decide_role_request(req_id):
    """Accord ou refus en UN clic. L'accord écrit une surcharge `guest_roles` (invité × dossier) —
    le moteur T1 la lit déjà, l'invité gagne la capacité SANS se ré-inscrire ni recharger un lien.
    Le refus ne notifie rien : la demande disparaît, l'invité n'est pas humilié par un « refusé ».
    Owner-only (derrière Authelia)."""
    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "").strip().lower()
    if decision not in ("grant", "refuse"):
        return jsonify({"error": "decision must be grant or refuse"}), 400
    db = get_db()
    r = db.execute("SELECT * FROM role_requests WHERE id = ?", (req_id,)).fetchone()
    if not r or r["status"] != "pending":
        return jsonify({"error": "not found"}), 404
    now = datetime.now(timezone.utc).isoformat()
    role = _clean_requested_role(r["role_requested"])
    if decision == "grant" and role:
        # Upsert de la surcharge : le rôle accordé REMPLACE la base sur ce dossier et ses
        # descendants (cf. `_guest_caps`). `caps_add`/`caps_remove` d'une ligne existante — posés à
        # la main ou, demain, par la fiche invité de T3 — sont PRÉSERVÉS : on ne détruit jamais un
        # réglage fin en accordant un rôle.
        db.execute(
            "INSERT INTO guest_roles (guest_id, project_id, role, caps_add, caps_remove, granted_by, granted_at) "
            "VALUES (?, ?, ?, '[]', '[]', '', ?) "
            "ON CONFLICT(guest_id, project_id) DO UPDATE SET role = excluded.role, granted_at = excluded.granted_at",
            (r["guest_id"], r["project_id"], role, now),
        )
    db.execute(
        "UPDATE role_requests SET status = ?, decided_at = ?, decided_by = '' WHERE id = ?",
        ("granted" if decision == "grant" else "refused", now, req_id),
    )
    db.commit()
    return jsonify({"id": req_id, "status": "granted" if decision == "grant" else "refused"})


@app.route("/api/activity/seen", methods=["POST"])
def activity_seen():
    db = get_db()
    _set_state(db, "activity_seen_at", datetime.now(timezone.utc).isoformat())
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/memos/<int:memo_id>/revisions", methods=["GET"])
def memo_revisions(memo_id):
    db = get_db()
    rows = db.execute(
        "SELECT * FROM memo_revisions WHERE memo_id = ? ORDER BY edited_at DESC, id DESC LIMIT 100",
        (memo_id,),
    ).fetchall()
    out = []
    for r in rows:
        out.append(
            {
                "id": r["id"],
                "editor": r["editor"],
                "edited_at": r["edited_at"],
                "before": json.loads(r["before"]) if r["before"] else None,
                "after": json.loads(r["after"]) if r["after"] else None,
            }
        )
    return jsonify(out)


@app.route("/api/memos/<int:memo_id>/restore", methods=["POST"])
def memo_restore(memo_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    rev = db.execute(
        "SELECT * FROM memo_revisions WHERE id = ? AND memo_id = ?",
        (data.get("revision_id"), memo_id),
    ).fetchone()
    if not rev:
        return jsonify({"error": "revision not found"}), 404
    which = "before" if data.get("which") == "before" else "after"
    snap_raw = rev[which]
    if not snap_raw:
        return jsonify({"error": "pas d'état pour cette version"}), 400
    snap = json.loads(snap_raw)
    after = _memo_snapshot(
        snap.get("content", ""),
        1 if snap.get("done") else 0,
        snap.get("due_date", ""),
        snap.get("priority", 0),
        json.dumps(snap.get("subtasks") or []),
        snap.get("recurrence", ""),
        _clean_title(snap.get("title", _row_get(existing, "title"))),
        json.dumps(snap.get("assignees") if snap.get("assignees") is not None
                   else json.loads(_row_get(existing, "assignees", "[]") or "[]"),
                   ensure_ascii=False),
        _clean_due_time(snap.get("due_time")) if snap.get("due_date") else "",
        # [FESTIVAL-VOTE] fin restaurée (dépend de la date ET de l'heure de début)
        _clean_due_time(snap.get("end_time"))
        if (snap.get("due_date") and _clean_due_time(snap.get("due_time"))) else "",
    )
    _log_revision(db, existing, after, "moi (restauration)")
    db.execute(
        "UPDATE memos SET content=?, done=?, due_date=?, due_time=?, end_time=?, priority=?, subtasks=?, "
        "recurrence=?, title=?, assignees=?, updated_at=? WHERE id=?",
        (
            after["content"],
            1 if after["done"] else 0,
            after["due_date"],
            after["due_time"],
            after["end_time"],  # [FESTIVAL-VOTE]
            after["priority"],
            json.dumps(after["subtasks"], ensure_ascii=False),
            after["recurrence"],
            after["title"],
            json.dumps(after["assignees"], ensure_ascii=False),
            datetime.now(timezone.utc).isoformat(),
            memo_id,
        ),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return jsonify(_memo_dict(row))


# [COMMENT-REACTIONS] / [REACTION-PALETTE] V21.0.57 : palette CONFIGURABLE (owner).
# REACTION_EMOJIS = SEED par défaut (6 base) tant qu'aucune config n'est enregistrée dans
# `app_state`. L'owner ajoute/retire dans les Paramètres (modèle priorités/catégories) ;
# la validation des réactions se fait contre la palette configurée, plus contre cette constante.
REACTION_EMOJIS = ("👍", "👎", "❤️", "😂", "😮", "🎉")

# Codepoints "accessoires" d'un grapheme emoji — autorisés, mais ne comptent JAMAIS comme base.
_EMOJI_ZWJ = 0x200D
_EMOJI_VS = (0xFE0E, 0xFE0F)               # sélecteurs de variation (texte/emoji)
_EMOJI_SKIN = range(0x1F3FB, 0x1F400)      # modificateurs de teinte de peau
_EMOJI_ENCLOSE = (0x20E3, 0x20E0)          # keycap / cercle englobant
_EMOJI_REGIONAL = range(0x1F1E6, 0x1F200)  # indicateurs régionaux (drapeaux)


def _is_emoji_core(cp):
    """cp appartient-il à une plage pictographique emoji (base autonome) ?"""
    return (
        0x1F000 <= cp <= 0x1FAFF          # pictographes, symboles & suppléments
        or 0x2600 <= cp <= 0x27BF         # symboles divers + dingbats
        or 0x2B00 <= cp <= 0x2BFF         # ⭐ ⬆ …
        or 0x2300 <= cp <= 0x23FF         # ⌚ ⏰ ⏳ …
        or 0x2190 <= cp <= 0x21FF         # flèches (↔️ …)
        or cp in (0x203C, 0x2049)         # ‼ ⁉
        or cp in (0x00A9, 0x00AE, 0x2122, 0x2139)  # © ® ™ ℹ
    )


def _clean_reaction_emoji(raw):
    """[REACTION-PALETTE] Valide un AJOUT de réaction : UN SEUL grapheme emoji, rien d'autre.
    Python pur (plages Unicode + garde de longueur), jamais de librairie/CDN (invariant 6).
    Rejette texte, HTML, espaces, multi-caractères et deux emojis collés → renvoie '' (→ 400)."""
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    cps = [ord(c) for c in s]
    if len(cps) > 10:                      # garde de longueur (séquence ZWJ ≈ 7-8 cp max)
        return ""
    bases = 0                              # bases pictographiques NON jointes par ZWJ
    regional = 0
    has_core = False
    for i, cp in enumerate(cps):
        if cp == _EMOJI_ZWJ or cp in _EMOJI_VS or cp in _EMOJI_SKIN or cp in _EMOJI_ENCLOSE:
            continue                       # accessoires (teinte, VS, ZWJ, keycap) : jamais une base
        if cp in _EMOJI_REGIONAL:
            regional += 1
            has_core = True
            continue
        if _is_emoji_core(cp):
            has_core = True
            if i == 0 or cps[i - 1] != _EMOJI_ZWJ:
                bases += 1                 # nouvelle base (sauf maillon d'une séquence ZWJ)
            continue
        return ""                          # tout le reste (ASCII, lettres, <, >, &, espace…) → rejet
    if not has_core:
        return ""                          # que des accessoires (VS/ZWJ seuls) → rejet
    if regional:                           # drapeau = exactement 2 indicateurs = 1 grapheme
        return s if (regional == 2 and not bases) else ""
    return s if bases == 1 else ""         # 0 base ou ≥2 (deux emojis) → rejet


def _reaction_palette(db):
    """[REACTION-PALETTE] Palette configurée. Défaut = REACTION_EMOJIS (6 base) tant qu'aucune
    config `reaction_emojis` n'est enregistrée. Liste ordonnée, dédupliquée, re-validée.
    Peut être vide si l'owner a tout retiré (aucune réaction possible)."""
    row = db.execute("SELECT value FROM app_state WHERE key = 'reaction_emojis'").fetchone()
    if row is None:
        return list(REACTION_EMOJIS)
    try:
        lst = json.loads(row["value"])
    except (ValueError, TypeError):
        return list(REACTION_EMOJIS)
    if not isinstance(lst, list):
        return list(REACTION_EMOJIS)
    out = []
    for e in lst:
        c = _clean_reaction_emoji(e)
        if c and c not in out:
            out.append(c)
    return out


def _valid_reaction_emoji(value, palette):
    """Réaction acceptée = présente dans la palette CONFIGURÉE (base + ajouts). '' sinon → 400."""
    v = str(value or "").strip()
    return v if v in palette else ""


def _comment_reactions_map(db, comment_ids):
    """{comment_id: [{emoji, voter}]} pour un lot de commentaires (brut, non agrégé)."""
    ids = [c for c in comment_ids if c is not None]
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    out = {}
    for rr in db.execute(
        f"SELECT comment_id, emoji, voter FROM comment_reactions WHERE comment_id IN ({ph}) "
        "ORDER BY created_at, id", ids
    ).fetchall():
        out.setdefault(rr["comment_id"], []).append({"emoji": rr["emoji"], "voter": rr["voter"]})
    return out


def _aggregate_reactions(reacts, me, owner_name, palette=None):
    """Agrège [{emoji, voter}] → [{emoji, count, mine, voters(noms affichables)}] dans l'ordre
    de la palette CONFIGURÉE (`palette`, défaut = 6 base). `me` = identité appelant ('' owner,
    None anonyme) ; e-mail jamais exposé. Les emojis présents mais HORS palette (ex. retirés
    après coup) sont affichés APRÈS, jamais masqués (non destructif à l'affichage)."""
    by_emoji = {}
    for rr in (reacts or []):
        by_emoji.setdefault(rr["emoji"], []).append(rr["voter"])
    order = list(palette) if palette else list(REACTION_EMOJIS)
    for e in by_emoji:
        if e not in order:
            order.append(e)
    mine_key = _voter_key(me) if me is not None else "\x00none"
    out = []
    for emoji in order:
        voters = by_emoji.get(emoji)
        if not voters:
            continue
        out.append({
            "emoji": emoji,
            "count": len(voters),
            "mine": any(_voter_key(v) == mine_key for v in voters),
            "voters": [_vote_display_name(v, owner_name) for v in voters],
        })
    return out


def _find_reaction(db, comment_id, emoji, voter):
    """Réaction de `voter` sur (commentaire, emoji) — match par e-mail (robuste au renommage)."""
    key = _voter_key(voter)
    for r in db.execute(
        "SELECT id, voter FROM comment_reactions WHERE comment_id = ? AND emoji = ?",
        (comment_id, emoji),
    ).fetchall():
        if _voter_key(r["voter"]) == key:
            return r
    return None


def _toggle_reaction(db, comment_id, emoji, voter):
    """Toggle : re-cliquer sa réaction la retire. Une réaction max par (commentaire, emoji, votant)."""
    existing = _find_reaction(db, comment_id, emoji, voter)
    if existing:
        db.execute("DELETE FROM comment_reactions WHERE id = ?", (existing["id"],))
    else:
        db.execute(
            "INSERT INTO comment_reactions (comment_id, emoji, voter, created_at) VALUES (?, ?, ?, ?)",
            (comment_id, emoji, voter, datetime.now(timezone.utc).isoformat()),
        )


def _comment_dict(r, seen_map=None, reactions_map=None, me=None, owner_name="", palette=None,
                  can_delete=None, poll=None):
    # [COMMENTS-V2 addendum] `deleted` = pierre tombale : la ligne reste (le fil garde son contexte)
    # mais le corps est déjà vide en base — auteur et heure sont conservés, rien d'autre ne sort.
    # `can_delete` : le serveur tranche (invariant 5). None ⇒ règle « l'auteur supprime son message »,
    # matchée par E-MAIL (identifiant stable, robuste au renommage d'invité [GUEST-EDIT]) ; les
    # appels owner passent True (modération sur tout).
    deleted = bool(_row_get(r, "deleted_at", "") or "")
    if can_delete is None:
        can_delete = (not deleted) and bool(_voter_email(r["author"])) \
            and _voter_key(r["author"]) == _voter_key(me or "")
    return {
        "id": r["id"],
        "memo_id": r["memo_id"],
        "author": r["author"],
        "body": "" if deleted else r["body"],
        "created_at": r["created_at"],
        "guest": r["share_id"] is not None,
        "parent_id": _row_get(r, "parent_id"),
        "priority": 0 if deleted else (_row_get(r, "priority", 0) or 0),
        "deleted": deleted,
        "can_delete": bool(can_delete) and not deleted,
        "seen": [] if deleted else (seen_map or {}).get(r["id"], []),
        # [COMMENT-REACTIONS] agrégées pour l'appelant (me) ; voters = noms affichables seuls.
        "reactions": [] if deleted else _aggregate_reactions((reactions_map or {}).get(r["id"]), me, owner_name, palette),
        # [SYSTEM-LINES-COUNT] '' = message d'humain, 'log' = ligne écrite par l'app. Runtime-only,
        # JAMAIS exporté (comme `created_by_display`) : au réimport, le rattrapage d'`init_db()`
        # re-pose la valeur — donc aucun champ nouveau dans le format, aucun bump.
        "kind": _row_get(r, "kind", "") or "",
        # [COMMENT-VOTE] état du scrutin porté par CE commentaire (None pour un message ordinaire,
        # None aussi sur une tombale : les voix sont purgées avec le corps). Runtime-only.
        "poll": None if deleted else poll,
    }


def _comment_seen_map(db, comment_ids):
    ids = [c for c in comment_ids if c is not None]
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    out = {}
    for s in db.execute(
        f"SELECT comment_id, viewer FROM comment_seen WHERE comment_id IN ({ph}) "
        "ORDER BY seen_at, id",
        ids,
    ).fetchall():
        out.setdefault(s["comment_id"], []).append(s["viewer"])
    return out


def _mark_comments_seen(db, memo_id, viewer):
    viewer = (viewer or "").strip()[:140]
    if not viewer:
        return
    now = datetime.now(timezone.utc).isoformat()
    for c in db.execute(
        "SELECT id FROM memo_comments WHERE memo_id = ? AND COALESCE(deleted_at, '') = ''",
        (memo_id,),   # [COMMENTS-V2 addendum]
    ).fetchall():
        db.execute(
            "INSERT OR IGNORE INTO comment_seen (comment_id, viewer, seen_at) VALUES (?, ?, ?)",
            (c["id"], viewer, now),
        )


def _valid_comment_priority(db, value):
    """[COMMENT-PRIO-CONFIG] Priorité d'un commentaire = un id de la liste CONFIGURÉE
    (Paramètres → Priorités : P1…P4, « + Ajouter »), plus le 1-3 câblé d'origine.
    Source de vérité unique = la table `priorities`. Tout id inconnu (ou une priorité
    supprimée depuis) retombe sur 0 = « pas de priorité » — jamais d'erreur 400."""
    try:
        p = int(value)
    except (TypeError, ValueError):
        return 0
    if p <= 0:
        return 0
    row = db.execute("SELECT 1 FROM priorities WHERE id = ?", (p,)).fetchone()
    return p if row else 0


def _valid_parent_comment(db, memo_id, parent_id):
    # Un seul niveau : si on répond à une réponse, on rattache au commentaire racine.
    try:
        pid = int(parent_id)
    except (TypeError, ValueError):
        return None
    row = db.execute(
        "SELECT id, parent_id FROM memo_comments WHERE id = ? AND memo_id = ?",
        (pid, memo_id),
    ).fetchone()
    if not row:
        return None
    return row["parent_id"] or row["id"]


def _clean_comment_body(value):
    return re.sub(r"[<>]", "", str(value or "")).strip()[:2000]


def _insert_comment(db, memo_row, body, author, share_id=None, parent_id=None, priority=0, kind=""):
    # [SYSTEM-LINES-COUNT] `kind` : '' = message d'humain (défaut), 'log' = ligne écrite par l'app.
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO memo_comments (memo_id, memo_uid, author, share_id, body, created_at, parent_id, priority, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (memo_row["id"], memo_row["uid"] or "", author, share_id, body, now, parent_id, priority, kind or ""),
    )
    row = db.execute("SELECT * FROM memo_comments WHERE id = ?", (cur.lastrowid,)).fetchone()
    if (kind or "") in ("", "poll"):   # [NOTIF-CENTER] un message d'humain notifie ; une ligne système, non
        try:
            _notify_comment(db, memo_row, row)
        except Exception:
            pass
    return row


# [COMMENTS-V2 addendum] Marqueur de message vocal posé dans le corps du commentaire par le front
# (`[audio:<nom de fichier stocké>]`) — même forme que VOICE_MARKER_RE côté navigateur.
VOICE_BODY_RE = re.compile(r"\[audio:([0-9a-f]{32}(?:\.[a-z0-9]{1,12})?)\]", re.I)


def _soft_delete_comment(db, row):
    """Pierre tombale : la LIGNE survit (le fil garde son contexte, les réponses restent en place)
    mais le CONTENU est VIDÉ en base — les mots retirés ne voyagent plus dans les payloads ni dans
    l'export. Les réactions et les accusés de lecture partent avec le message (une tombale n'a plus
    d'actions). Vocal : le fichier de la pièce jointe référencée est PURGÉ, et la ligne système
    « 📎 a ajouté le fichier … » qui l'annonçait est retirée (log machine, pas un message d'humain :
    pas de tombale pour elle) — sinon elle réapparaîtrait, la bulle vocale n'étant plus là.
    Idempotent : re-supprimer une tombale ne fait rien."""
    if (_row_get(row, "deleted_at", "") or ""):
        return
    body = row["body"] or ""
    for fname in VOICE_BODY_RE.findall(body):
        att = db.execute(
            "SELECT * FROM attachments WHERE memo_id = ? AND filename = ?",
            (row["memo_id"], fname),
        ).fetchone()
        if not att:
            continue
        _delete_attachment_file(att["filename"])
        db.execute("DELETE FROM attachments WHERE id = ?", (att["id"],))
        orig = att["orig_name"] or att["filename"]
        db.execute(
            "DELETE FROM memo_comments WHERE memo_id = ? AND body LIKE ? AND body LIKE ?",
            (row["memo_id"], "📎%", "%" + orig + "%"),
        )
    db.execute("DELETE FROM comment_reactions WHERE comment_id = ?", (row["id"],))
    db.execute("DELETE FROM comment_seen WHERE comment_id = ?", (row["id"],))
    _purge_poll(db, row["id"])   # [COMMENT-VOTE] une tombale n'a plus d'actions : options et voix partent
    db.execute(
        "UPDATE memo_comments SET body = '', deleted_at = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), row["id"]),
    )


def _attach_log_comment(db, memo_row, added, names, author, share_id):
    """[ATTACHMENTS-COMMENT] Commentaire automatique d'ajout/suppression de fichier, attribué à
    l'auteur de l'action. Le « par qui » vient de l'attribution du commentaire (author) — pas
    répété dans le corps.
    [SYSTEM-LINES-COUNT] Posé en `kind='log'` : la ligne s'affiche toujours dans le fil (ligne
    plate [SYSTEM-LINES-MONO]) mais ne compte PLUS dans le badge 💬. Elle continue en revanche de
    déclencher 🔔 quand elle vient d'un invité (share_id) — savoir qu'un invité a déposé un fichier
    reste une notification légitime ; c'est le COMPTEUR de messages qui mentait, pas l'alerte."""
    names = [n for n in (names or []) if n]
    if not names:
        return
    if added:
        body = ("📎 a ajouté le fichier « %s »" % names[0]) if len(names) == 1 else (
            "📎 a ajouté %d fichiers : %s" % (len(names), ", ".join(names)))
    else:
        body = "🗑 a supprimé le fichier « %s »" % names[0]
    _insert_comment(db, memo_row, body, author, share_id, kind="log")


# ───────────────────────── [COMMENT-VOTE] scrutin dans une bulle de commentaire ─────────────────
# Commande `/vote_choix option 1 ; option 2 ; option 3` tapée dans le composeur. Le scrutin n'a
# PAS de route de création : il naît de la route de commentaire EXISTANTE (owner et invité), donc
# les gardes de périmètre et de rôle déjà en place s'appliquent telles quelles — rien à revalider
# ailleurs (invariant 5). Créer un scrutin = commenter : la capacité requise est `comment`.

POLL_CMD_RE = re.compile(r"^\s*/vote_choix\b(.*)$", re.I | re.S)
POLL_MAX_OPTIONS = 10
POLL_OPTION_MAX = 80


def _parse_poll_command(body):
    """`/vote_choix a ; b ; c` → ['a','b','c'], sinon None (ce n'est pas une commande).
    Séparateur « ; », minimum 2 options — un scrutin à une seule option n'est pas un choix.
    Renvoie [] si la commande est reconnue mais mal formée : l'appelant tranche (400 explicite),
    on ne poste JAMAIS silencieusement « /vote_choix ramen » comme message ordinaire."""
    # Le corps peut arriver en HTML (Quill) : on parse le TEXTE. `_text_excerpt` retire les
    # balises ET désescape ([V27.28.203]) — sans ça, « d&#39;Osaka » deviendrait une option.
    m = POLL_CMD_RE.match(_text_excerpt(body, 2000))
    if not m:
        return None
    seen, opts = set(), []
    for raw in m.group(1).split(";"):
        label = " ".join(raw.split())[:POLL_OPTION_MAX]
        if not label or label.lower() in seen:
            continue                      # doublons écartés : deux options identiques ne se votent pas
        seen.add(label.lower())
        opts.append(label)
    return opts[:POLL_MAX_OPTIONS] if len(opts) >= 2 else []


def _poll_body(labels):
    """Corps du commentaire PORTEUR. Il doit rester lisible tout seul : les tables du scrutin ne
    sont PAS exportées (limitation assumée, même doctrine que les tombales), donc après un cycle
    export/import il ne reste que ce texte — un relevé du scrutin plutôt qu'une bulle vide."""
    return "🗳 Vote : " + " · ".join(labels)


def _create_poll(db, comment_row, labels, created_by):
    now = datetime.now(timezone.utc).isoformat()
    for i, label in enumerate(labels):
        db.execute(
            "INSERT INTO comment_poll_options (comment_id, position, label) VALUES (?, ?, ?)",
            (comment_row["id"], i, label),
        )
    return now


def _poll_payload(db, comment_row, me="", owner_name="", is_owner=False):
    """État complet d'un scrutin pour l'appelant. `me` = identité du LECTEUR (pattern voter :
    '' = propriétaire). Les votants sortent en NOM AFFICHABLE seulement — jamais l'e-mail brut
    (owner-only, invariant 5), même règle que les réactions."""
    cid = comment_row["id"]
    options = db.execute(
        "SELECT id, label FROM comment_poll_options WHERE comment_id = ? ORDER BY position, id", (cid,)
    ).fetchall()
    if not options:
        return None
    votes = db.execute(
        "SELECT option_id, voter FROM comment_poll_votes WHERE comment_id = ? ORDER BY created_at, id", (cid,)
    ).fetchall()
    by_opt = {}
    mine = None
    for v in votes:
        by_opt.setdefault(v["option_id"], []).append(v["voter"])
        if _voter_key(v["voter"]) == _voter_key(me):
            mine = v["option_id"]
    closed = bool((_row_get(comment_row, "poll_closed_at", "") or "").strip())
    counts = {o["id"]: len(by_opt.get(o["id"], [])) for o in options}
    top = max(counts.values()) if counts else 0
    return {
        "closed": closed,
        "total": sum(counts.values()),
        # Clore : le CRÉATEUR ou le propriétaire (le serveur tranche, invariant 5).
        "can_close": bool(is_owner or (_voter_key(comment_row["author"]) == _voter_key(me) and _voter_key(me))),
        "mine": mine,
        "options": [
            {
                "id": o["id"],
                "label": o["label"],
                "count": counts[o["id"]],
                # Gagnant(s) : seulement une fois CLOS, et seulement s'il y a eu des voix.
                "winner": bool(closed and top > 0 and counts[o["id"]] == top),
                "voters": [_vote_display_name(v, owner_name) for v in by_opt.get(o["id"], [])],
            }
            for o in options
        ],
    }


def _polls_map(db, comment_rows, me="", owner_name="", is_owner=False):
    """{comment_id: payload} pour les commentaires porteurs seulement (une requête par scrutin,
    et il y en a très peu par fil — pas de N+1 à l'échelle d'un mémo)."""
    out = {}
    for r in comment_rows:
        if (_row_get(r, "kind", "") or "") == "poll":
            p = _poll_payload(db, r, me=me, owner_name=owner_name, is_owner=is_owner)
            if p:
                out[r["id"]] = p
    return out


def _purge_poll(db, comment_id):
    """Options + voix d'un scrutin. Appelé par la suppression douce (tombale) et par la purge
    définitive du mémo : une tombale n'a plus d'actions, donc plus de voix à porter."""
    db.execute("DELETE FROM comment_poll_votes WHERE comment_id = ?", (comment_id,))
    db.execute("DELETE FROM comment_poll_options WHERE comment_id = ?", (comment_id,))


def _poll_comment(db, comment_id):
    """Commentaire porteur d'un scrutin VIVANT (jamais une tombale), sinon None."""
    row = db.execute(
        "SELECT * FROM memo_comments WHERE id = ? AND COALESCE(kind,'') = 'poll' "
        "AND COALESCE(deleted_at,'') = ''",
        (comment_id,),
    ).fetchone()
    return row


def _cast_poll_vote(db, comment_row, option_id, voter):
    """Vote au toucher : (payload_erreur, status) ou (None, None) si c'est passé.
    Toucher une AUTRE option = changer d'avis (une seule ligne, remplacée) ; re-toucher la SIENNE
    = retirer sa voix. Le choix unique est garanti par `UNIQUE(comment_id, voter)`, pas par le
    front — un double envoi ne peut pas fabriquer deux voix."""
    if (_row_get(comment_row, "poll_closed_at", "") or "").strip():
        return {"error": "ce vote est clos"}, 409
    opt = db.execute(
        "SELECT id FROM comment_poll_options WHERE id = ? AND comment_id = ?",
        (option_id, comment_row["id"]),
    ).fetchone()
    if not opt:
        return {"error": "option inconnue"}, 404
    cur = db.execute(
        "SELECT id, option_id FROM comment_poll_votes WHERE comment_id = ? AND voter = ?",
        (comment_row["id"], voter),
    ).fetchone()
    if cur and cur["option_id"] == option_id:
        db.execute("DELETE FROM comment_poll_votes WHERE id = ?", (cur["id"],))   # retrait
    elif cur:
        db.execute("UPDATE comment_poll_votes SET option_id = ?, created_at = ? WHERE id = ?",
                   (option_id, datetime.now(timezone.utc).isoformat(), cur["id"]))
    else:
        db.execute(
            "INSERT INTO comment_poll_votes (comment_id, option_id, voter, created_at) VALUES (?, ?, ?, ?)",
            (comment_row["id"], option_id, voter, datetime.now(timezone.utc).isoformat()),
        )
    return None, None


@app.route("/api/memos/<int:memo_id>/comments", methods=["GET"])
def list_comments(memo_id):
    db = get_db()
    rows = db.execute(
        "SELECT * FROM memo_comments WHERE memo_id = ? ORDER BY created_at, id",
        (memo_id,),
    ).fetchall()
    ids = [r["id"] for r in rows]
    seen = _comment_seen_map(db, ids)
    reacts = _comment_reactions_map(db, ids)  # [COMMENT-REACTIONS]
    owner_name = _owner_name(db)
    palette = _reaction_palette(db)  # [REACTION-PALETTE]
    polls = _polls_map(db, rows, me="", owner_name=owner_name, is_owner=True)  # [COMMENT-VOTE]
    # can_delete=True : l'owner modère tout (y compris les messages d'invités).
    return jsonify([_comment_dict(r, seen, reacts, me="", owner_name=owner_name, palette=palette,
                                  can_delete=True, poll=polls.get(r["id"])) for r in rows])


@app.route("/api/memos/<int:memo_id>/comments", methods=["POST"])
def add_comment(memo_id):
    db = get_db()
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not memo:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    body = _clean_comment_body(data.get("body"))
    if not body:
        return jsonify({"error": "body required"}), 400
    parent_id = _valid_parent_comment(db, memo_id, data.get("parent_id")) if data.get("parent_id") else None
    priority = _valid_comment_priority(db, data.get("priority"))
    # [COMMENT-VOTE] `/vote_choix a ; b ; c` → commentaire PORTEUR (kind='poll') + ses options.
    # Commande reconnue mais mal formée ⇒ 400 explicite : on ne poste jamais « /vote_choix ramen »
    # comme un message ordinaire, l'utilisateur croirait avoir créé un vote.
    labels = _parse_poll_command(body)
    if labels is not None:
        if not labels:
            return jsonify({"error": "Il faut au moins deux options, séparées par « ; »."}), 400
        row = _insert_comment(db, memo, _poll_body(labels), "moi", parent_id=parent_id,
                              priority=priority, kind="poll")
        _create_poll(db, row, labels, "")
        db.commit()
        return jsonify(_comment_dict(row, can_delete=True, poll=_poll_payload(
            db, row, me="", owner_name=_owner_name(db), is_owner=True))), 201
    row = _insert_comment(db, memo, body, "moi", parent_id=parent_id, priority=priority)
    db.commit()
    return jsonify(_comment_dict(row, can_delete=True)), 201


# ───────────────────────── [COMMENT-VOTE] voter / clore — côté propriétaire ─────────────────────
# Derrière Authelia (aucune route publique nouvelle ici : le pendant invité vit sous /share/*).

@app.route("/api/comment-polls/<int:comment_id>/vote", methods=["POST"])
def poll_vote_owner(comment_id):
    db = get_db()
    row = _poll_comment(db, comment_id)
    if not row:
        return jsonify({"error": "not found"}), 404
    try:
        option_id = int((request.get_json(silent=True) or {}).get("option_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "option_id requis"}), 400
    err, status = _cast_poll_vote(db, row, option_id, "")   # propriétaire = voter ''
    if err:
        return jsonify(err), status
    db.commit()
    return jsonify(_poll_payload(db, row, me="", owner_name=_owner_name(db), is_owner=True))


@app.route("/api/comment-polls/<int:comment_id>/close", methods=["POST"])
def poll_close_owner(comment_id):
    db = get_db()
    row = _poll_comment(db, comment_id)
    if not row:
        return jsonify({"error": "not found"}), 404
    if not (_row_get(row, "poll_closed_at", "") or "").strip():
        db.execute("UPDATE memo_comments SET poll_closed_at = ? WHERE id = ?",
                   (datetime.now(timezone.utc).isoformat(), comment_id))
        db.commit()
        row = _poll_comment(db, comment_id) or row
    return jsonify(_poll_payload(db, row, me="", owner_name=_owner_name(db), is_owner=True))


@app.route("/api/memos/<int:memo_id>/comments/seen", methods=["POST"])
def mark_comments_seen_owner(memo_id):
    db = get_db()
    _mark_comments_seen(db, memo_id, _owner_name(db))
    db.commit()
    return "", 204


@app.route("/api/comments/<int:comment_id>", methods=["DELETE"])
def delete_comment(comment_id):
    # [COMMENTS-V2 addendum] L'owner modère TOUT (comme avant), mais la suppression est désormais
    # DOUCE : pierre tombale au lieu d'un trou dans le fil — les réponses gardent leur contexte.
    db = get_db()
    row = db.execute("SELECT * FROM memo_comments WHERE id = ?", (comment_id,)).fetchone()
    if not row:
        return "", 204                                   # idempotent (déjà parti)
    _soft_delete_comment(db, row)
    db.commit()
    return "", 204


def _react_result(db, comment_id, me):
    """Réactions agrégées d'un commentaire pour l'appelant (renvoyé après un toggle)."""
    reacts = _comment_reactions_map(db, [comment_id]).get(comment_id)
    return {"reactions": _aggregate_reactions(reacts, me, _owner_name(db), _reaction_palette(db))}


@app.route("/api/comments/<int:comment_id>/react", methods=["POST"])
def react_comment(comment_id):
    # [COMMENT-REACTIONS] Réagir (owner, voter = ''). Toggle. 400 hors palette, 404 inconnu.
    db = get_db()
    # [COMMENTS-V2 addendum] une pierre tombale n'a plus d'actions : on ne réagit pas à un
    # message supprimé (le front n'affiche pas la palette, le serveur le garantit).
    if not db.execute(
        "SELECT 1 FROM memo_comments WHERE id = ? AND COALESCE(deleted_at, '') = ''",
        (comment_id,),
    ).fetchone():
        return jsonify({"error": "not found"}), 404
    emoji = _valid_reaction_emoji((request.get_json(silent=True) or {}).get("emoji"), _reaction_palette(db))
    if not emoji:
        return jsonify({"error": "emoji hors palette"}), 400
    _toggle_reaction(db, comment_id, emoji, "")
    db.commit()
    return jsonify(_react_result(db, comment_id, ""))


SHARE_ASSETS = {"quill.min.js", "quill.snow.css", "leaflet.js", "leaflet.css", "gsap.min.js", "favicon.svg", "Inter.woff2",
                "leaflet.markercluster.js", "MarkerCluster.css", "MarkerCluster.Default.css",  # [PHOTO-CLUSTER]
                "quill-table-better.js", "quill-table-better.css",  # [MEMO-TABLES]
                "plan-overlay-2026.png",  # [FESTIVAL-MAP-OVERLAY] surcouche de plan du festival
                "icon-192.png", "icon-512.png", "icon-192-maskable.png", "icon-512-maskable.png",  # [PWA] icônes invité
                "apple-touch-icon.png"}


@app.route("/api/geocode")
def geocode():
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return jsonify({"results": []})
    return jsonify({"results": _geocode_search(q)})


@app.route("/api/qr")
def qr_code():
    data = (request.args.get("data") or "").strip()
    if not data or len(data) > 1024:
        return "", 400
    import io
    import qrcode
    import qrcode.image.svg
    qr = qrcode.QRCode(box_size=10, border=2, image_factory=qrcode.image.svg.SvgPathImage)
    qr.add_data(data)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image().save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml")


@app.route("/share/assets/<name>")
def share_assets(name):
    if name not in SHARE_ASSETS:
        return "", 404
    return send_from_directory(app.static_folder, name, max_age=86400)


@app.route("/share/<token>")
def share_page(token):
    if not _share_by_token(get_db(), token):
        return "Lien de partage invalide ou révoqué.", 404
    return render_template("share.html", version=APP_VERSION, build=BUILD_VERSION, share_token=token,
                           pdf_enabled=_weasy() is not None)  # [MEMO-PDF v2]


@app.route("/share/<token>/manifest.webmanifest")
def share_manifest(token):
    """[PWA] Manifest invité GÉNÉRÉ (un manifest statique ne connaît pas le token). N'expose que
    l'URL que l'invité connaît déjà (invariant 5) : start_url = son accès. PAS de share_target
    (capture owner-only). Sous /share/* (bypass Authelia). Token invalide → 404."""
    if not _share_by_token(get_db(), token):
        return "", 404
    return _manifest_response({
        "name": "Dossier partagé", "short_name": "Partage", "lang": "fr",
        "start_url": "/share/" + token, "scope": "/share/" + token,
        "display": "standalone", "background_color": PWA_THEME, "theme_color": PWA_THEME,
        "icons": _pwa_icons("/share/assets"),
    })


# ───────────── [ONE-LINK-MULTI] routes publiques du hub (bypass Authelia) ─────────────
# [HUB-ROUTE-PREFIX] Préfixe /share/hub/<token> : couvert par le bypass Authelia /share/*
# (aucun changement Caddy). hub_token = 24 octets aléatoires (jamais "hub"/"data"/"assets"),
# et le segment statique "hub" distingue de /share/<token> et /share/<token>/data (Werkzeug).

@app.route("/share/hub/<hub_token>")
def hub_page(hub_token):
    # Shell statique : aucune donnée invité dans le HTML (la liste vient de /approve après PIN).
    if not _hub_by_token(get_db(), hub_token):
        return "Lien invalide ou révoqué.", 404
    return render_template("hub.html", version=APP_VERSION, build=BUILD_VERSION,
                           pdf_enabled=_weasy() is not None)  # [MEMO-PDF v2]


@app.route("/share/hub/<hub_token>/manifest.webmanifest")
def hub_manifest(hub_token):
    """[PWA] Manifest du hub invité (généré, start_url = le hub que l'invité connaît). Invariant 5,
    sous /share/*. Pas de share_target. Hub invalide → 404."""
    if not _hub_by_token(get_db(), hub_token):
        return "", 404
    url = "/share/hub/" + hub_token
    return _manifest_response({
        "name": "Mes dossiers partagés", "short_name": "Partages", "lang": "fr",
        "start_url": url, "scope": url,
        "display": "standalone", "background_color": PWA_THEME, "theme_color": PWA_THEME,
        "icons": _pwa_icons("/share/assets"),
    })


# [HUB-SESSION] Cookie de session du hub : HttpOnly (illisible en JS), Path scopé à CE hub
# (deux invités sur le même navigateur coexistent ; jamais envoyé à /share/<token> ni au reste
# de l'app ; rotation du lien → l'ancien path n'est plus jamais envoyé), 180 j glissants
# (re-posé à chaque /data prouvé). Secure conditionnel : X-Forwarded-Proto posé par Caddy en
# prod, absent en HTTP local (localhost:8099) pour rester testable.
def _set_hub_session_cookie(resp, hub_token, session_token):
    secure = request.is_secure or (request.headers.get("X-Forwarded-Proto") or "").lower() == "https"
    resp.set_cookie(
        "dashhubsession", session_token,
        max_age=15552000, path=f"/share/hub/{hub_token}",
        httponly=True, samesite="Lax", secure=secure,
    )


@app.route("/share/hub/<hub_token>/approve", methods=["POST"])
def hub_approve(hub_token):
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    # Réponse 403 générique et indiscernable (hub inexistant ≡ pin faux) → pas d'énumération.
    if not hub:
        return jsonify({"error": "code invalide"}), 403
    if _hub_pin_throttled(hub_token):
        return jsonify({"error": "trop de tentatives, réessaie plus tard"}), 429
    data = request.get_json(silent=True) or {}
    pin = (str(data.get("pin") or "")).strip()
    # Comparaison à temps constant (anti-timing).
    if not pin or not hmac.compare_digest(pin, hub["pin"] or ""):
        _hub_pin_fail(hub_token)
        return jsonify({"error": "code invalide"}), 403
    # Cascade d'approbation : UNIQUEMENT les share_guests de CET e-mail (jamais d'un autre).
    # [GUEST-ROLES V2 · T1 — E10] …et JAMAIS un accès révoqué : `status != 'approved'` ramassait
    # aussi les `rejected`, donc le PIN du hub annulait silencieusement une révocation. Seul
    # l'owner réactive (`PUT /api/guests/<id>`).
    now = datetime.now(timezone.utc).isoformat()
    _hub_email = (hub["email"] or "").strip().lower()
    # [T2] Les accès que CETTE cascade fait passer à « approuvé » sont des ARRIVÉES : ils reçoivent
    # le rôle d'accueil de leur lien. Relevés AVANT l'UPDATE, sinon on ne saurait plus lesquels.
    # Les invités DÉJÀ approuvés ne sont pas touchés : leur rôle continue de suivre le lien, comme
    # hier — on ne fige personne au passage d'un simple PIN.
    _arrivals = db.execute(
        "SELECT id, share_id FROM share_guests "
        "WHERE lower(email) = ? AND status NOT IN ('approved', 'rejected')",
        (_hub_email,),
    ).fetchall()
    db.execute(
        "UPDATE share_guests SET status = 'approved', "
        "approved_at = CASE WHEN COALESCE(approved_at,'')='' THEN ? ELSE approved_at END "
        "WHERE lower(email) = ? AND status NOT IN ('approved', 'rejected')",
        (now, _hub_email),
    )
    for _a in _arrivals:
        _s = db.execute("SELECT * FROM shares WHERE id = ?", (_a["share_id"],)).fetchone()
        _apply_welcome_role(db, _a["id"], _s)
    # [HUB-SESSION] Bon PIN → session serveur (un token par hub, partagé par les appareils),
    # transportée en cookie HttpOnly. Générée au premier besoin, invalidée par rotate/rotate-pin.
    session_token = _row_get(hub, "session_token") or ""
    if not session_token:
        session_token = secrets.token_urlsafe(24)
        db.execute(
            "UPDATE guest_hubs SET session_token = ? WHERE id = ?", (session_token, hub["id"])
        )
    db.commit()
    _touch_guest_seen(db, hub["email"])  # [GUEST-EDIT] bon PIN = identité prouvée
    _ensure_guest_home(db, hub["email"], hub["name"])  # [GUEST-HOME] approbation par PIN → espace perso
    resp = jsonify({"name": hub["name"] or "", "folders": _hub_folders(db, hub["email"])})
    _set_hub_session_cookie(resp, hub_token, session_token)
    return resp


def _hub_approved_shares(db, email):
    """Shares APPROUVÉS de cet e-mail, enrichis du scope (anti-chevauchement). UNIQUEMENT
    cet e-mail (invariant 5). Chaque share : token, can_edit, kind, target, desc_set, spec."""
    email = (email or "").strip().lower()
    rows = db.execute(
        # [T2] `g.role` = le rôle PROPRE de cette personne sur ce lien ('' = hérite du lien).
        "SELECT s.id, s.token, s.kind, s.target_id, s.can_edit, s.role, "
        "s.welcome_role, g.role AS guest_role "
        "FROM shares s JOIN share_guests g ON g.share_id = s.id "
        "WHERE lower(g.email) = ? AND g.status = 'approved' ORDER BY s.id",
        (email,),
    ).fetchall()
    out = []
    seen = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        if r["kind"] == "project":
            desc = set(_project_descendants(db, r["target_id"]))
            spec = len(desc)
        else:
            desc = set()
            spec = 0  # un share mémo est le plus spécifique possible
        # [T2] Le rôle qui compte pour CETTE personne : le sien s'il existe, sinon celui du lien.
        role = _clean_role(_row_get(r, "guest_role", "")) or _share_role(r)
        out.append({
            "id": r["id"], "token": r["token"],
            # [T2] `can_edit` = éditeur POUR CETTE PERSONNE (le lien peut l'être sans qu'elle le soit).
            "can_edit": _ROLE_RANK.get(role, 0) >= _ROLE_RANK["editor"],
            "role": role, "kind": r["kind"], "target_id": r["target_id"], "desc": desc, "spec": spec,
            # `role` ci-dessus porte DÉJÀ le rôle propre de la personne : ce dict passe ensuite à
            # `_can(db, win, …)`, où `_share_role(win)` le relira tel quel. Les deux champs bruts
            # sont conservés pour la lisibilité et pour le payload du hub.
            "welcome_role": _row_get(r, "welcome_role", ""),
            "guest_role": _row_get(r, "guest_role", ""),
        })
    return out


def _hub_winner(covering):
    """Share gagnant pour un item couvert par plusieurs shares : [GUEST-ROLES] rôle le PLUS haut
    (editor>contributor>commenter>viewer) > spécificité > id."""
    return sorted(
        covering, key=lambda s: (-_ROLE_RANK.get(s.get("role", "viewer"), 0), s["spec"], s["id"])
    )[0]


def _hub_root_welcome(db, s, email):
    """[GUEST-ROLES V2 · T2] Accueil d'une racine du hub : le mot de bienvenue du lien et l'état de
    la demande de rôle de CETTE personne. `s` est un dict de `_hub_approved_shares` — on relit le
    partage complet, qui seul porte `welcome_message`."""
    share = db.execute("SELECT * FROM shares WHERE id = ?", (s["id"],)).fetchone()
    if not share:
        return {"welcome_message": "", "role_request": {"can_request": False, "pending": "",
                                                        "roles": list(REQUESTABLE_ROLES)}}
    guest = _guest_for_email(db, share, email)
    return {
        "welcome_message": _row_get(share, "welcome_message", "") or "",
        "role_request": _role_request_payload(db, share, guest),
    }


def _hub_proof(db, hub):
    """[HUB-SESSION] Preuve d'accès au hub : cookie de session OU header (repli).
    - cookie `dashhubsession` : comparé (temps constant) au session_token de CE hub —
      le hub est déjà résolu par hub_token, donc un cookie volé/forgé présenté sur un
      autre hub échoue ;
    - header `X-Guest-Token` (existant, inchangé) : un guest_token APPROUVÉ dont
      l'e-mail == celui du hub. JAMAIS de confiance au hub_token seul (il est dans l'URL)."""
    cookie = (request.cookies.get("dashhubsession") or "").strip()
    session_token = _row_get(hub, "session_token") or ""
    if cookie and session_token and hmac.compare_digest(cookie, session_token):
        return True
    gtok = (request.headers.get("X-Guest-Token") or "").strip()
    if not gtok:
        return None
    return db.execute(
        "SELECT * FROM share_guests WHERE guest_token = ? AND status = 'approved' "
        "AND lower(email) = ?",
        (gtok, (hub["email"] or "").strip().lower()),
    ).fetchone()


@app.route("/share/hub/<hub_token>/data")
def hub_data(hub_token):
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "invalid"}), 404
    # Pas de master token : preuve = cookie de session OU guest_token approuvé de CET e-mail
    # (sinon 403, écran code). [HUB-SESSION] Le cookie n'authentifie QUE cette lecture — la
    # cascade d'approbation reste réservée au PIN (approve), il ne promeut jamais un pending.
    if not _hub_proof(db, hub):
        return jsonify({"error": "code requis"}), 403
    _touch_guest_seen(db, hub["email"])  # [GUEST-EDIT] preuve valide (cookie ou header)
    # [GUEST-HOME 2bis] provision PARESSEUSE : les invités APPROUVÉS AVANT le lot n'ont jamais
    # (ré)déclenché « à l'approbation ». Preuve OK = e-mail approuvé → on garantit l'espace au 1er
    # chargement du hub. Idempotent (dédup GLOBALE par e-mail) : 1 SELECT/req, aucun doublon.
    _ensure_guest_home(db, hub["email"], hub["name"])
    shares = _hub_approved_shares(db, hub["email"])
    proj_shares = [s for s in shares if s["kind"] == "project"]
    memo_shares = [s for s in shares if s["kind"] == "memo"]

    all_p = {
        r["id"]: r for r in db.execute(
            "SELECT id, name, emoji, color, parent_id, location, description, marker_color FROM projects"
        ).fetchall()
    }
    proj_names = {
        pid: ((p["emoji"] + " ") if p["emoji"] else "") + p["name"]
        for pid, p in all_p.items()
    }

    # ── Union des projets (dédup par id), tagués du share gagnant ──
    union_pids = set()
    for s in proj_shares:
        union_pids |= s["desc"]
    projects = []
    win_by_pid = {}
    for pid in union_pids:
        p = all_p.get(pid)
        if not p:
            continue
        covering = [s for s in proj_shares if pid in s["desc"]]
        win = _hub_winner(covering)
        parent = p["parent_id"] if p["parent_id"] in union_pids else None  # jamais de parent hors union
        projects.append({
            "id": p["id"], "name": p["name"], "emoji": p["emoji"], "color": p["color"],
            "parent_id": parent, "location": _parse_location(p["location"]),
            "description": _row_get(p, "description"), "point_color": _row_get(p, "marker_color"),
            "share_token": win["token"], "can_edit": win["can_edit"],
            "role": win.get("role", "viewer"),  # [GUEST-ROLES]
            # [GUEST-ROLES V2] capacité `creer` EFFECTIVE sur CE dossier (zone, dossier perso,
            # surcharges `guest_roles`) — E2 : plus jamais le rôle brut du lien.
            "can_add": _can(db, win, CAP_CREER, guest=_guest_for_email(db, win, hub["email"]),
                            project_id=p["id"]),
            # [MAP-TIMELINE] booléen résolu serveur (lecture seule côté invité).
            "trip": _resolve_trip(db, p["id"]),
        })
        win_by_pid[p["id"]] = win  # [GUEST-ROLES V2] le share gagnant, réutilisé pour les capacités

    # ── Union des mémos (dédup par id), tagués du share gagnant ──
    def _cover_memo(memo_pid, memo_id):
        cov = [s for s in proj_shares if memo_pid in s["desc"]]
        cov += [s for s in memo_shares if s["target_id"] == memo_id]
        return cov

    def _collect_memos(deleted):
        rows_by_id = {}
        for s in shares:
            share = {"kind": s["kind"], "target_id": s["target_id"]}
            for r in _share_scope_memos(db, share, deleted=deleted):
                rows_by_id[r["id"]] = r
        return rows_by_id

    rows_by_id = _collect_memos(False)
    memo_ids = list(rows_by_id.keys())
    comments_by_memo = {}
    if memo_ids:
        ph = ",".join("?" * len(memo_ids))
        crows = db.execute(
            f"SELECT * FROM memo_comments WHERE memo_id IN ({ph}) ORDER BY created_at, id",
            memo_ids,
        ).fetchall()
        # [GUEST-SWITCHES · T3bis] Le hub agrège PLUSIEURS partages, et les interrupteurs sont par
        # partage : on filtre donc mémo par mémo, avec le partage gagnant de chacun — sinon un
        # réglage strict sur un dossier serait contourné en passant par le hub.
        _by_memo = {}
        for c in crows:
            _by_memo.setdefault(c["memo_id"], []).append(c)
        _kept = []
        for _mid, _lst in _by_memo.items():
            _r = rows_by_id.get(_mid)
            _cov = _cover_memo(_r["project_id"], _mid) if _r else []
            if not _cov:
                continue
            _w = _hub_winner(_cov)
            _sh = db.execute("SELECT * FROM shares WHERE id = ?", (_w["id"],)).fetchone()
            if not _sh:
                continue
            _kept.extend(_visible_comments(db, _sh, _guest_for_email(db, _sh, hub["email"]), _lst))
        crows = _kept
        cseen = _comment_seen_map(db, [c["id"] for c in crows])
        creacts = _comment_reactions_map(db, [c["id"] for c in crows])  # [COMMENT-REACTIONS]
        _cname = _owner_name(db)
        _cpalette = _reaction_palette(db)  # [REACTION-PALETTE]
        _cme = f"{hub['name'] or hub['email']} <{hub['email']}>"
        _cpolls = _polls_map(db, crows, me=_cme, owner_name=_cname)  # [COMMENT-VOTE]
        for c in crows:
            comments_by_memo.setdefault(c["memo_id"], []).append(_comment_dict(
                c, cseen, creacts, me=_cme, owner_name=_cname, palette=_cpalette,
                poll=_cpolls.get(c["id"])))
    # [VOTE-DECISION] contexte vote de l'union hub (gel paresseux inclus). Identité du
    # votant = e-mail du hub (le match des voix est par e-mail → robuste au renommage).
    vote_owner_name = _owner_name(db)
    me = f"{hub['name'] or hub['email']} <{hub['email']}>"
    vote_pids = set(union_pids) | {r["project_id"] for r in rows_by_id.values() if r["project_id"]}
    vpay, vmap = {}, {}
    if vote_pids:
        ph = ",".join("?" * len(vote_pids))
        venabled = db.execute(
            f"SELECT * FROM projects WHERE vote_enabled = 1 AND id IN ({ph})", list(vote_pids)
        ).fetchall()
        if [1 for pr in venabled if _ensure_vote_snapshot(db, pr)]:
            db.commit()
            venabled = db.execute(
                f"SELECT * FROM projects WHERE vote_enabled = 1 AND id IN ({ph})", list(vote_pids)
            ).fetchall()
        for pr in venabled:
            vpay[pr["id"]] = _vote_project_payload(db, pr, owner=False)
            vmap[pr["id"]] = _vote_voters_map(db, pr["id"])
    for pr in projects:
        pr.update(vpay.get(pr["id"], {"vote_enabled": False}))
        # [VOTE-GROUPS] votes nommés + permission résolue (can_edit du dossier ET 'guests').
        pr["votes"] = _project_named_votes(db, pr["id"], me, vote_owner_name, is_owner=False)
        # [GUEST-ROLES V2] miroir exact de la route : capacité `creer-vote` (≠ `creer`) + 'guests'.
        _w = win_by_pid.get(pr["id"])
        pr["can_create_vote"] = bool(_w) and _resolve_vote_create(db, pr["id"]) == "guests" and _can(
            db, _w, CAP_CREER_VOTE, guest=_guest_for_email(db, _w, hub["email"]), project_id=pr["id"])
    # [FOLDER-ATTACHMENTS] pièces jointes de dossier, URL scopée au share couvrant CE dossier.
    if union_pids:
        ph = ",".join("?" * len(union_pids))
        pamap = {}
        for a in db.execute(f"SELECT * FROM attachments WHERE project_id IN ({ph}) ORDER BY id", list(union_pids)).fetchall():
            pamap.setdefault(a["project_id"], []).append(a)
        for pr in projects:
            tok = pr["share_token"]
            pr["attachments"] = [_attach_row_dict(a, "/share/" + tok + "/attachment/" + str(a["id"])) for a in pamap.get(pr["id"], [])]
    memos = []
    hub_links = _links_map(db, list(rows_by_id.keys()), scope_ids=list(rows_by_id.keys()))  # [MEMO-LINKS]
    hub_refs = _link_refs_by_target(db, "memo", list(rows_by_id.keys()))  # [LINK-REFS] v28
    hub_urls = _memo_urls_map(db, list(rows_by_id.keys()))  # [MEMO-URLS] v29 (projeté)
    for mid, r in rows_by_id.items():
        covering = _cover_memo(r["project_id"], mid)
        if not covering:
            continue  # sécurité : jamais un mémo hors des shares de l'e-mail
        win = _hub_winner(covering)
        # [MEMO-LINKS] borné aux mémos du hub ; [LINK-REFS] projeté strictement (3 champs).
        d = _share_memo_dict(r, hub_links.get(mid, []), hub_refs.get(mid, []), hub_urls.get(mid, []))
        d["project"] = proj_names.get(r["project_id"], "")
        d["comments"] = comments_by_memo.get(mid, [])
        d["share_token"] = win["token"]
        # [GUEST-ROLES] caps résolues au rôle du share gagnant + e-mail du hub (can_edit = own-or-editor).
        d.update(_memo_guest_caps(db, win, r, hub["email"]))
        # [ATTACHMENTS] URL scopée au share couvrant ce mémo (token propre à chaque dossier du hub).
        d["attachments"] = _attachments_map(db, [mid], lambda r, t=win["token"]: "/share/" + t + "/attachment/" + str(r["id"])).get(mid, [])
        pv = vpay.get(r["project_id"])
        if pv and not _row_get(r, "vote_excluded", 0):  # [VOTE-EXCLUDE]
            voters = vmap[r["project_id"]].get(mid, [])
            d.update(_memo_vote_fields(voters, me, vote_owner_name, pv, mid))
        memos.append(d)

    # ── Racines (sidebar) : une par share ──
    roots = []
    for s in shares:
        if s["kind"] == "project":
            p = all_p.get(s["target_id"])
            if not p:
                continue
            roots.append({
                "share_token": s["token"], "can_edit": s["can_edit"], "kind": "project",
                "role": s.get("role", "viewer"),  # [GUEST-ROLES]
                "can_add": _can(db, s, CAP_CREER, guest=_guest_for_email(db, s, hub["email"]),
                                project_id=s["target_id"]),  # [GUEST-ROLES V2] E2
                # [T2] accueil et demande de rôle, PAR DOSSIER : le hub agrège plusieurs partages,
                # chacun avec son mot d'accueil et sa file. L'écriture repart, elle, sur
                # /share/<token>/role-request avec le guest_token du dossier (aucune route de hub).
                **_hub_root_welcome(db, s, hub["email"]),
                "root_id": s["target_id"],
                "label": p["name"], "emoji": p["emoji"], "color": p["color"],
            })
        else:
            m = db.execute(
                "SELECT content, title, emoji FROM memos WHERE id = ? AND COALESCE(deleted_at,'')=''",
                (s["target_id"],),
            ).fetchone()
            if not m:
                continue
            roots.append({
                "share_token": s["token"], "can_edit": s["can_edit"], "kind": "memo",
                "role": s.get("role", "viewer"),  # [GUEST-ROLES]
                # Partage d'un MÉMO : pas de dossier de contexte → capacités du lien seul.
                "can_add": _can(db, s, CAP_CREER, guest=_guest_for_email(db, s, hub["email"])),
                "memo_id": s["target_id"],
                "label": _row_get(m, "title") or _text_excerpt(m["content"], 60),
                "emoji": _row_get(m, "emoji"), "color": "",
            })

    # ── Corbeille (union des shares can_edit), taguée du share gagnant ──
    trash = []
    del_rows = _collect_memos(True)
    for mid, r in del_rows.items():
        # [GUEST-ROLES V2] visible dès qu'on a `creer` EFFECTIVEMENT sur le dossier du mémo
        # (E2 : le rôle brut du lien masquait la corbeille à un invité élevé par zone/dossier
        # perso, alors que la route de restauration, elle, disait oui). Restaurer reste `own`.
        covering = [s for s in _cover_memo(r["project_id"], mid)
                    if _can(db, s, CAP_CREER, guest=_guest_for_email(db, s, hub["email"]),
                            project_id=r["project_id"])]
        if not covering:
            continue
        win = _hub_winner(covering)
        td = _share_memo_dict(r)
        td["deleted_at"] = _row_get(r, "deleted_at", "")
        td["share_token"] = win["token"]
        td.update(_memo_guest_caps(db, win, r, hub["email"]))
        trash.append(td)

    # ── Membres : union (propriétaire + invités approuvés de tous ses shares) ──
    members = [_owner_name(db)]
    share_ids = [s["id"] for s in shares]
    if share_ids:
        ph = ",".join("?" * len(share_ids))
        for g in db.execute(
            f"SELECT DISTINCT name, email FROM share_guests "
            f"WHERE share_id IN ({ph}) AND status = 'approved'",
            share_ids,
        ).fetchall():
            label = g["name"] or g["email"]
            if label and label not in members:
                members.append(label)

    # [NOTIF-CENTER] agrégé sur tous les partages du hub (recipients = ses lignes share_guests)
    _nr, _nsh, _nn = _hub_notif_scope(db, hub)
    _mu = {}
    for _r in _nr:
        for k, v in _notif_memo_unread(db, _r, _nsh).items():
            _mu[str(k)] = _mu.get(str(k), 0) + v
    resp = jsonify({
        "kind": "hub",
        "name": hub["name"] or "",
        "roots": roots,
        "unread_me": sum(_notif_unread(db, _r, _nsh) for _r in _nr),
        "memo_unread": _mu,
        "projects": projects,
        "memos": memos,
        "trash": trash,
        "members": members,
        "priorities": [
            dict(r) for r in db.execute(
                "SELECT id, name, color FROM priorities ORDER BY position, id"
            ).fetchall()
        ],
        "marker_color": _map_marker_color(db),
        "reaction_emojis": _reaction_palette(db),  # [REACTION-PALETTE] palette consommée par les invités
        "build_version": BUILD_VERSION,  # [UPDATE-PROMPT] invite de rechargement si ≠ version embarquée
        # [HUB-TOKEN-REFRESH] jetons par dossier rafraîchis à CHAQUE chargement (pas qu'à approve)
        # → un dossier ajouté après coup devient éditable sans re-saisir le code. L'invité est
        # déjà prouvé (hubProof) ; on ne fait que reposer des guest_token qu'il a droit d'avoir.
        "folders": _hub_folders(db, hub["email"]),
        # [GUEST-RESEND-LINK] booléen anodin (jamais le secret) : le front masque le bouton
        # « Recevoir mon lien » si l'envoi d'e-mail n'est pas configuré.
        "smtp_enabled": _smtp_config() is not None,
    })
    # [HUB-SESSION] Expiration glissante : re-pose le cookie à chaque /data prouvé (Max-Age
    # repart pour 180 j). Le token n'est généré qu'à approve — rien à poser s'il est vide.
    session_token = _row_get(hub, "session_token") or ""
    if session_token:
        _set_hub_session_cookie(resp, hub_token, session_token)
    return resp


# [GUEST-RESEND-LINK] rate-limit PAR HUB : ~2 envois/heure (fenêtre glissante en mémoire,
# best-effort par worker — le destinataire forcé reste la garde dure anti-abus).
_RESEND_SENT = {}
_RESEND_MAX = 2
_RESEND_WINDOW = 3600  # secondes


def _resend_throttled(hub_id):
    now = time.time()
    lst = [t for t in _RESEND_SENT.get(hub_id, []) if now - t < _RESEND_WINDOW]
    _RESEND_SENT[hub_id] = lst
    return len(lst) >= _RESEND_MAX


@app.route("/share/hub/<hub_token>/send-link", methods=["POST"])
def hub_send_link(hub_token):
    """[GUEST-RESEND-LINK] L'invité connecté se renvoie SON lien + code à l'adresse
    DÉJÀ enregistrée du hub (pas de modification d'adresse par l'invité — identité
    e-mail owner-only, cf. [GUEST-EDIT]). Route publique sous /share/* (bypass
    Authelia existant — invariant 5, jamais de nouveau préfixe de premier niveau).
    Preuve requise (_hub_proof : cookie de session OU X-Guest-Token approuvé) sinon
    403 générique ; destinataire FORCÉ = e-mail du hub (le corps de la requête est
    IGNORÉ — jamais une adresse du client) ; rate-limit ~2/h par hub → 429 ;
    corps mail réutilisé de [HUB-EMAIL-INVITE] ; secret SMTP jamais exposé/logué."""
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    # 403 générique indiscernable (hub inexistant ≡ preuve absente) → pas d'énumération.
    if not hub or not _hub_proof(db, hub):
        return jsonify({"error": "accès refusé"}), 403
    cfg = _smtp_config()
    if not cfg:
        return jsonify({"error": "envoi par e-mail non disponible"}), 400
    if _resend_throttled(hub["id"]):
        return jsonify({"error": "trop d'envois — réessaie plus tard"}), 429
    to_email = parseaddr(hub["email"] or "")[1].strip().lower()  # destinataire = e-mail du hub, point.
    if "@" not in to_email:
        return jsonify({"error": "envoi impossible"}), 400
    hub_url = request.host_url.rstrip("/") + "/share/hub/" + hub["hub_token"]
    try:
        _send_hub_invite(cfg, to_email, hub["name"] or "", hub_url, hub["pin"] or "")
    except Exception:
        # Ne jamais exposer/loguer le secret ni le détail SMTP brut.
        app.logger.warning("send-link: échec SMTP pour le hub %s", hub["id"])
        return jsonify({"error": "échec de l'envoi"}), 502
    _RESEND_SENT.setdefault(hub["id"], []).append(time.time())
    # [GUEST-SETTINGS] le front confirme « envoyé à f•••@g•••.com » : on renvoie l'adresse
    # MASQUÉE (jamais l'adresse complète dans un payload, même à son propriétaire — c'est un
    # accusé, pas une donnée). Aucune route nouvelle : seul le corps de réponse s'enrichit.
    return jsonify({"ok": True, "sent_to": _mask_email(to_email)})


@app.route("/share/<token>/data")
def share_data(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    # [GUEST-EDIT] dernière connexion : un invité peut n'utiliser que son lien direct
    # (sans passer par le hub). Header APPROUVÉ uniquement ; sans hub → no-op.
    gtok = (request.headers.get("X-Guest-Token") or "").strip()
    me = None  # [VOTE-DECISION] identité du votant appelant (None = anonyme)
    my_email = ""  # [GUEST-ROLES] e-mail de l'appelant approuvé (pour les caps « SES items »)
    my_guest = None  # ligne share_guests de l'appelant (surcharges `guest_roles`)
    if gtok:
        # ⚠ nommé `grow` et pas `g` : `g` est le contexte Flask, dont dépendent les caches de
        # `_proj_chain`/`_guest_for_email`. L'ombrer ici casserait tout le moteur de capacités.
        grow = db.execute(
            "SELECT * FROM share_guests WHERE guest_token = ? AND share_id = ? "
            "AND status = 'approved'",
            (gtok, share["id"]),
        ).fetchone()
        if grow:
            _touch_guest_seen(db, grow["email"])
            me = f"{grow['name'] or grow['email']} <{grow['email']}>"
            my_email = grow["email"] or ""
            my_guest = grow
            # [GUEST-HOME 2bis] provision PARESSEUSE : couvre les invités approuvés AVANT le lot qui
            # n'ouvrent jamais leur hub (lien direct). Guest APPROUVÉ (filtré par le SELECT) uniquement,
            # jamais anonyme/pending. Idempotent (dédup par e-mail), 1 SELECT/req.
            _ensure_guest_home(db, my_email, grow["name"])
    # [T2] Le rôle annoncé à la page est celui de LA PERSONNE (le sien s'il en a un, sinon celui du
    # lien) — sinon l'UI afficherait les droits du lien à quelqu'un qui ne les a pas, et le serveur
    # refuserait ensuite : exactement le genre d'écart que l'invariant « l'UI ne fait que refléter »
    # interdit.
    my_role = _guest_link_role(share, my_guest)
    my_link_caps = _guest_caps(db, share, guest=my_guest)  # capacités du LIEN seul (sans dossier)
    rows = _share_scope_memos(db, share)
    memos = []
    proj_names = {}
    scope_projects = []
    if share["kind"] == "project":
        all_p = {
            r["id"]: r
            for r in db.execute(
                "SELECT id, name, emoji, color, parent_id, location, description, marker_color FROM projects"
            ).fetchall()
        }
        proj_names = {
            pid: ((p["emoji"] + " ") if p["emoji"] else "") + p["name"]
            for pid, p in all_p.items()
        }
        for pid in _project_descendants(db, share["target_id"]):
            p = all_p.get(pid)
            if p:
                scope_projects.append(
                    {
                        "id": p["id"],
                        "name": p["name"],
                        "emoji": p["emoji"],
                        "color": p["color"],
                        "parent_id": p["parent_id"],
                        "location": _parse_location(p["location"]),
                        "description": _row_get(p, "description"),
                        "point_color": _row_get(p, "marker_color"),
                        # [MAP-TIMELINE] booléen RÉSOLU par le serveur (l'arbre du partage
                        # peut être tronqué au scope) — lecture seule côté invité.
                        "trip": _resolve_trip(db, p["id"]),
                    }
                )
    memo_ids = [r["id"] for r in rows]
    comments_by_memo = {}
    if memo_ids:
        ph = ",".join("?" * len(memo_ids))
        crows = db.execute(
            f"SELECT * FROM memo_comments WHERE memo_id IN ({ph}) ORDER BY created_at, id",
            memo_ids,
        ).fetchall()
        # [GUEST-SWITCHES · T3bis] Filtrage AVANT tout le reste : ce qui n'est pas visible pour cet
        # invité ne doit pas non plus lui être compté, ni voir ses réactions ou son scrutin servis.
        crows = _visible_comments(db, share, my_guest, crows)
        cseen = _comment_seen_map(db, [c["id"] for c in crows])
        creacts = _comment_reactions_map(db, [c["id"] for c in crows])  # [COMMENT-REACTIONS]
        _cname = _owner_name(db)
        _cpalette = _reaction_palette(db)  # [REACTION-PALETTE]
        _cpolls = _polls_map(db, crows, me=me, owner_name=_cname)  # [COMMENT-VOTE]
        for c in crows:
            comments_by_memo.setdefault(c["memo_id"], []).append(_comment_dict(
                c, cseen, creacts, me=me, owner_name=_cname, palette=_cpalette,
                poll=_cpolls.get(c["id"])))
    # [VOTE-DECISION] contexte vote des dossiers du périmètre (gel paresseux inclus).
    vote_owner_name = _owner_name(db)
    vote_pids = {r["project_id"] for r in rows if r["project_id"]}
    vote_pids |= {p["id"] for p in scope_projects}
    vpay, vmap = {}, {}
    if vote_pids:
        ph = ",".join("?" * len(vote_pids))
        venabled = db.execute(
            f"SELECT * FROM projects WHERE vote_enabled = 1 AND id IN ({ph})", list(vote_pids)
        ).fetchall()
        if [1 for pr in venabled if _ensure_vote_snapshot(db, pr)]:
            db.commit()
            venabled = db.execute(
                f"SELECT * FROM projects WHERE vote_enabled = 1 AND id IN ({ph})", list(vote_pids)
            ).fetchall()
        for pr in venabled:
            vpay[pr["id"]] = _vote_project_payload(db, pr, owner=False)
            vmap[pr["id"]] = _vote_voters_map(db, pr["id"])
    # [FOLDER-ATTACHMENTS] pièces jointes de dossier du périmètre (un seul SELECT).
    if scope_projects:
        spids = [p["id"] for p in scope_projects]
        ph = ",".join("?" * len(spids))
        pamap = {}
        for a in db.execute(f"SELECT * FROM attachments WHERE project_id IN ({ph}) ORDER BY id", spids).fetchall():
            pamap.setdefault(a["project_id"], []).append(
                _attach_row_dict(a, "/share/" + token + "/attachment/" + str(a["id"])))
        for p in scope_projects:
            p["attachments"] = pamap.get(p["id"], [])
    for p in scope_projects:
        p.update(vpay.get(p["id"], {"vote_enabled": False}))
        # [VOTE-GROUPS] votes nommés + permission résolue (booléen lecture seule, façon `trip`).
        p["votes"] = _project_named_votes(db, p["id"], me, vote_owner_name, is_owner=False)
        # [GUEST-ROLES V2] capacité `creer` EFFECTIVE sur CE dossier (zone, dossier perso, surcharges).
        p["can_add"] = _can(db, share, CAP_CREER, guest=my_guest, project_id=p["id"])
        # [GUEST-ROLES V2] miroir de la route : `creer-vote` (≠ `creer`) + permission 'guests'.
        p["can_create_vote"] = (me is not None and _resolve_vote_create(db, p["id"]) == "guests"
                                and _can(db, share, CAP_CREER_VOTE, guest=my_guest, project_id=p["id"]))
    # [T2-FIX] Rôle EFFECTIF le plus haut du périmètre : le rôle de base peut être relevé par une
    # surcharge accordée sur un dossier. Sans lui, le survol du chip annonçait « Lecteur » à
    # quelqu'un devenu Commentateur — la même demi-vérité que le chip lui-même.
    # ⚠ `my_guest` est None pour un lecteur ANONYME : `_row_get(None, …)` lève un TypeError que son
    # try/except (KeyError, IndexError) ne rattrape pas. La garde est donc explicite.
    my_role_effective = my_role
    if my_guest is not None:
        for _p in scope_projects:
            _gr = _resolve_guest_overrides(db, my_guest["id"], _p["id"])[0]
            if _gr and _ROLE_RANK.get(_gr, 0) > _ROLE_RANK.get(my_role_effective, 0):
                my_role_effective = _gr
    att_map = _attachments_map(db, [r["id"] for r in rows], lambda a: "/share/" + token + "/attachment/" + str(a["id"]))  # [ATTACHMENTS]
    hmap = _hearts_map(db, memo_ids)  # [FESTIVAL-VOTE] ❤️ par mémo (scope du partage)
    # [MEMO-LINKS] liens BORNÉS au scope du partage : un lien vers un mémo hors scope est
    # simplement omis (jamais de titre-fantôme — D4, invariant 5).
    lmap = _links_map(db, memo_ids, scope_ids=memo_ids)
    rrmap = _link_refs_by_target(db, "memo", memo_ids)  # [LINK-REFS] v28 (projection stricte)
    umap = _memo_urls_map(db, memo_ids)  # [MEMO-URLS] v29 (projeté dans _share_memo_dict)
    for r in rows:
        d = _share_memo_dict(r, lmap.get(r["id"], []), rrmap.get(r["id"], []), umap.get(r["id"], []))
        if share["kind"] == "project" and r["project_id"] != share["target_id"]:
            d["project"] = proj_names.get(r["project_id"], "")
        d["comments"] = comments_by_memo.get(r["id"], [])
        d["attachments"] = att_map.get(r["id"], [])  # [ATTACHMENTS]
        d.update(_heart_fields(hmap.get(r["id"], []), me, vote_owner_name))  # [FESTIVAL-VOTE]
        pv = vpay.get(r["project_id"])
        if pv and not _row_get(r, "vote_excluded", 0):  # [VOTE-EXCLUDE]
            voters = vmap[r["project_id"]].get(r["id"], [])
            d.update(_memo_vote_fields(voters, me, vote_owner_name, pv, r["id"]))
        d.update(_memo_guest_caps(db, share, r, my_email))  # [GUEST-ROLES] caps résolues serveur
        memos.append(d)
    payload = {
        "projects": scope_projects,
        "root_id": share["target_id"] if share["kind"] == "project" else None,
        "kind": share["kind"],
        # [T2] `can_edit` suit lui aussi la personne : un lien éditeur dont l'invité est arrivé
        # Lecteur ne doit pas faire apparaître les boutons d'édition. Et symétriquement — même
        # logique que `can_add` juste en dessous — il suffit d'être éditeur QUELQUE PART dans le
        # périmètre (surcharge accordée sur un sous-dossier) pour que la page cesse de s'annoncer
        # « lecture seule » : sinon on montrerait MOINS que ce que le serveur autorise.
        "can_edit": (CAP_EDITER in my_link_caps) or any(
            _can(db, share, CAP_EDITER, guest=my_guest, project_id=p["id"]) for p in scope_projects),
        "role": my_role,  # [GUEST-ROLES] rôle de BASE (lien ou personne)
        "role_effective": my_role_effective,
        # [GUEST-ROLES V2 · T4b] « Gérer les accès » ne s'affiche QUE pour un Admin (maquette ①).
        # Vrai dès qu'on administre UN dossier du périmètre — l'admin-ship se gagne par surcharge
        # ou par propriété (créateur = admin de naissance), donc souvent sur un sous-dossier seul.
        # Le bouton n'est qu'un raccourci : la route `/share/<token>/admin` revérifie tout (le
        # front ne décide jamais d'un droit, invariant 5).
        "can_admin": my_guest is not None and any(
            _can(db, share, CAP_ADMINISTRER, guest=my_guest, project_id=p["id"]) for p in scope_projects),
        # can_add global = au moins un dossier du périmètre addable (zone/perso inclus) ; l'UI filtre
        # le sélecteur de dossier sur `project.can_add`. [GUEST-ROLES passe 2]
        "can_add": (CAP_CREER in my_link_caps) or any(p.get("can_add") for p in scope_projects),
        "can_comment_default": CAP_COMMENTER in my_link_caps,
        "can_vote_default": CAP_VOTER in my_link_caps,
        # [T2-FIX] « lecture seule » est FAUX dès qu'on peut écrire quoi que ce soit, pas seulement
        # éditer : un invité passé Commentateur sur le dossier racine voyait le composeur ET le chip
        # « 👁 lecture seule » (écart relevé par la passe Cowork sur 211). `can_write` = « peut
        # écrire quelque chose, quelque part dans le périmètre ». Dérivé des booléens DÉJÀ calculés
        # par mémo et par dossier → aucun appel supplémentaire à `_guest_caps`.
        "can_write": bool(
            (my_link_caps & {CAP_COMMENTER, CAP_VOTER, CAP_COCHER, CAP_CREER, CAP_EDITER})
            or any(p.get("can_add") for p in scope_projects)
            or any(m.get("can_comment") or m.get("can_vote") or m.get("can_edit") for m in memos)
        ),
        # [GUEST-ROLES V2 · T2] accueil (§5) : mot de bienvenue paramétré par l'owner (vide = pas de
        # bandeau) et état de la demande de rôle de CET invité (jamais celle d'un autre).
        "welcome_message": _row_get(share, "welcome_message", "") or "",
        "role_request": _role_request_payload(db, share, my_guest),
        "memos": memos,
        "priorities": [
            dict(r)
            for r in db.execute(
                "SELECT id, name, color FROM priorities ORDER BY position, id"
            ).fetchall()
        ],
        "marker_color": _map_marker_color(db),
        "reaction_emojis": _reaction_palette(db),  # [REACTION-PALETTE] palette consommée par les invités
        "build_version": BUILD_VERSION,  # [UPDATE-PROMPT] invite de rechargement si ≠ version embarquée
    }
    if share["kind"] == "project":
        proj = db.execute(
            "SELECT name, color, emoji, description FROM projects WHERE id = ?", (share["target_id"],)
        ).fetchone()
        if not proj:
            return jsonify({"error": "invalid"}), 404
        payload["title"] = (proj["emoji"] + " " if proj["emoji"] else "") + proj["name"]
        payload["color"] = proj["color"]
        payload["description"] = _row_get(proj, "description")
        payload["vote"] = vpay.get(share["target_id"], {"vote_enabled": False})  # [VOTE-DECISION]
    else:
        payload["title"] = "Mémo partagé"
        payload["color"] = ""
        payload["description"] = ""
    # Personnes du partage (suggestions d'assignés + récap) : propriétaire + invités approuvés
    members = [_owner_name(db)]
    for g in db.execute(
        "SELECT name, email FROM share_guests WHERE share_id = ? AND status = 'approved' ORDER BY id",
        (share["id"],),
    ).fetchall():
        label = g["name"] or g["email"]
        if label and label not in members:
            members.append(label)
    payload["members"] = members
    # Corbeille du périmètre (mémos supprimés, restaurables) — visible si modifiable.
    trash = []
    # [GUEST-ROLES V2] E2 : visible mémo par mémo, sur la capacité `creer` EFFECTIVE au dossier du
    # mémo (le rôle brut du lien masquait la corbeille d'une zone où l'invité peut pourtant écrire).
    # Restaurer reste `own` côté route — on ne montre jamais plus que ce qui est déjà lisible.
    for r in _share_scope_memos(db, share, deleted=True):
        if not _can(db, share, CAP_CREER, guest=my_guest, memo_row=r):
            continue
        td = _share_memo_dict(r)
        td["deleted_at"] = _row_get(r, "deleted_at", "")
        td.update(_memo_guest_caps(db, share, r, my_email))
        trash.append(td)
    payload["trash"] = trash
    # [NOTIF-CENTER] compteur de la cloche + chip « n pour toi » par mémo, pour CET invité, CE partage.
    if my_guest is not None:
        rec = "g:%d" % my_guest["id"]
        payload["unread_me"] = _notif_unread(db, rec, [share["id"]])
        payload["memo_unread"] = {str(k): v for k, v in _notif_memo_unread(db, rec, [share["id"]]).items()}
    else:
        payload["unread_me"] = 0
        payload["memo_unread"] = {}
    return jsonify(payload)


def _guest_from_request(db, share):
    token = (request.headers.get("X-Guest-Token") or "").strip()
    if not token:
        return None
    return db.execute(
        "SELECT * FROM share_guests WHERE guest_token = ? AND share_id = ?",
        (token, share["id"]),
    ).fetchone()


@app.route("/share/<token>/register", methods=["POST"])
def share_register(token):
    db = get_db()
    share = _share_by_token(db, token)
    # [GUEST-ROLES] tout lien (même « suiveur ») peut approuver par PIN : un suiveur reste en
    # lecture, mais un override perm_comment/perm_vote='all' peut lui ouvrir une action. L'approbation
    # ne donne aucun droit d'écriture par elle-même — chaque écriture repasse par la matrice.
    if not share:
        return jsonify({"error": "invalid"}), 404
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or "").strip()[:60]
    pin = (str(data.get("pin") or "")).strip()
    if not email or "@" not in email or len(email) > 120:
        return jsonify({"error": "e-mail invalide"}), 400
    # [GUEST-ROLES V2 · T1 — E3] Parité hub : throttle AVANT la comparaison, comparaison à temps
    # constant. Un PIN à 4 chiffres ne doit pas être énumérable par quiconque détient le lien.
    if _share_pin_throttled(token):
        return jsonify({"error": "trop de tentatives, réessaie plus tard"}), 429
    if not pin or not hmac.compare_digest(pin, share["pin"] or ""):
        _share_pin_fail(token)
        return jsonify({"error": "code invalide — demande le code à 4 chiffres au propriétaire"}), 403
    now = datetime.now(timezone.utc).isoformat()
    existing = db.execute(
        "SELECT * FROM share_guests WHERE share_id = ? AND email = ?",
        (share["id"], email),
    ).fetchone()
    # [GUEST-ROLES V2 · T1 — E10] La RÉVOCATION tient : un invité passé à `rejected` ne se
    # ré-approuve plus tout seul en resaisissant le code. Message clair (ce n'est pas un code
    # faux — le lui dire évite qu'il s'acharne), et seul l'owner peut le réactiver (/api/guests).
    if existing and existing["status"] == "rejected":
        return jsonify({"error": "Ton accès à ce partage a été retiré par le propriétaire — "
                                 "le code ne suffit pas à le rouvrir."}), 403
    if existing:
        if existing["status"] != "approved":
            db.execute(
                "UPDATE share_guests SET status = 'approved', approved_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
        _apply_welcome_role(db, existing["id"], share)  # [T2] sans jamais écraser un rôle propre
        db.commit()
        _ensure_hub(db, email, name)  # [ONE-LINK-MULTI]
        _ensure_guest_home(db, email, name)  # [GUEST-HOME] espace perso (idempotent, ré-approbation raccroche)
        return jsonify(
            {"guest_token": existing["guest_token"], "status": "approved", "email": email}
        )
    if db.execute(
        "SELECT COUNT(*) FROM share_guests WHERE share_id = ?", (share["id"],)
    ).fetchone()[0] >= 30:
        return jsonify({"error": "trop de demandes pour ce lien"}), 429
    gtoken = secrets.token_urlsafe(24)
    # [T2] Le nouvel arrivant reçoit le rôle d'ACCUEIL du lien (§5), pas le rôle du lien : c'est
    # ce qui permet de modifier le lien après coup sans toucher aux gens déjà entrés. Sur un lien
    # d'avant T2, `welcome_role` a été backfillé au rôle du lien → arrivée identique à hier.
    db.execute(
        "INSERT INTO share_guests (share_id, email, name, guest_token, status, created_at, approved_at, role) "
        "VALUES (?, ?, ?, ?, 'approved', ?, ?, ?)",
        (share["id"], email, name, gtoken, now, now, _welcome_role(share)),
    )
    # [NOTIF-CENTER] « un nouvel utilisateur est sur l'application » — la 1re visite seulement (INSERT).
    _notify(db, [""], "me", "guest_new", name or email, "guest", share_id=share["id"],
            project_id=share["target_id"] if share["kind"] == "project" else None,
            title=_share_label(db, share), excerpt=email)
    db.commit()
    _ensure_hub(db, email, name)  # [ONE-LINK-MULTI]
    _ensure_guest_home(db, email, name)  # [GUEST-HOME] espace perso du nouvel invité approuvé
    return jsonify({"guest_token": gtoken, "status": "approved", "email": email}), 201


@app.route("/share/<token>/me")
def share_me(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest = _guest_from_request(db, share)
    if not guest:
        return jsonify({"status": "anonymous"})
    return jsonify(
        {"status": guest["status"], "email": guest["email"], "name": guest["name"]}
    )


@app.route("/share/<token>/role-request", methods=["POST"])
def share_role_request(token):
    """[GUEST-ROLES V2 · T2] L'invité demande un rôle (§5). Route publique sous /share/* (bypass
    Authelia existant — invariant 5, jamais de préfixe de premier niveau). Invité APPROUVÉ requis :
    demander n'est pas écrire, mais ça engage une identité. La demande ne CRÉE aucun droit — elle
    attend l'accord de l'owner, qui écrit alors une surcharge lue par `can()`.

    Anti-spam : une seule demande en attente par (invité × dossier) ; re-demander pendant qu'une
    demande dort renvoie simplement l'existante (200, pas d'erreur — l'invité n'a rien fait de mal).
    """
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    role = _clean_requested_role((request.get_json(silent=True) or {}).get("role"))
    if not role:
        # Modérateur/Administrateur ne se demandent pas (T4) : refus explicite, pas un 500.
        return jsonify({"error": "rôle non demandable"}), 400
    pid = _share_request_project(db, share)
    if not pid:
        return jsonify({"error": "aucun dossier à demander ici"}), 400
    now = datetime.now(timezone.utc).isoformat()
    pend = _pending_role_request(db, guest["id"], pid)
    if pend:
        if _clean_requested_role(_row_get(pend, "role_requested", "")) == role:
            return jsonify(_role_request_payload(db, share, guest))
        db.execute("UPDATE role_requests SET role_requested = ?, created_at = ? WHERE id = ?",
                   (role, now, pend["id"]))
    else:
        db.execute(
            "INSERT INTO role_requests (guest_id, project_id, role_requested, status, created_at) "
            "VALUES (?, ?, ?, 'pending', ?)", (guest["id"], pid, role, now))
        _notify(db, [""], "me", "role_request", _notif_guest_label(guest), "guest", share_id=share["id"],  # [NOTIF-CENTER]
                project_id=pid, title=_project_name(db, pid), excerpt="Éditeur" if role == "editor" else "Commentateur")
    # 🔔 owner par le circuit d'activité EXISTANT (une ligne `memo_revisions` de partage, comme
    # « 📁 Projet créé » ou « 🗑 Photo supprimée ») : aucun circuit de notification nouveau.
    proj = db.execute("SELECT name FROM projects WHERE id = ?", (pid,)).fetchone()
    label = "Éditeur" if role == "editor" else "Commentateur"
    db.execute(
        "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
        "VALUES (0, '', ?, ?, NULL, ?, ?)",
        (
            f"{guest['name'] or guest['email']} <{guest['email']}>",
            share["id"],
            json.dumps(
                {"content": f"🙋 Demande le rôle {label} sur « {proj['name'] if proj else '?'} »",
                 "done": False, "due_date": "", "priority": 0, "subtasks": [], "recurrence": ""},
                ensure_ascii=False,
            ),
            now,
        ),
    )
    db.commit()
    return jsonify(_role_request_payload(db, share, guest)), 201


@app.route("/share/<token>/memo/<int:memo_id>", methods=["PUT"])
def share_update_memo(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    allowed_ids = {r["id"] for r in _share_scope_memos(db, share)}
    if memo_id not in allowed_ids:
        return jsonify({"error": "not found"}), 404
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    raw = request.get_json(silent=True) or {}
    data = {
        k: raw[k]
        for k in ("content", "done", "subtasks", "due_date", "due_time", "due_end", "end_time", "priority", "recurrence", "location", "title", "assignees", "marker_color", "map_groups")
        if k in raw
    }
    # [GUEST-ROLES] `editer` → tout ; `creer` → uniquement SES mémos (created_by).
    can_full = _role_allows(db, share, "own", guest=guest, memo_row=existing)
    if not can_full:
        # [GUEST-ROLES V2 · T1 — S2] `cocher` est une capacité SÉPARÉE (§11.7) et ce PUT est la
        # seule route qui écrit un mémo : la frontière ne peut donc être que PAR CHAMP. Qui n'a
        # pas le droit d'éditer ce mémo mais détient `cocher` peut modifier `done`/`subtasks`,
        # RIEN d'autre — tout autre champ dans le corps fait échouer la requête entière (jamais
        # d'écriture partielle silencieuse). C'est un AJOUT : personne ne perd de droit ici, et
        # sans surcharge `cocher` accordée, la route se comporte exactement comme avant.
        if not (data and set(data) <= _TICK_FIELDS and "project_id" not in raw
                and _role_allows(db, share, "tick", guest=guest, memo_row=existing)):
            return jsonify({"error": "non autorisé"}), 403
    if can_full and "project_id" in raw and share["kind"] == "project":
        try:
            wanted = int(raw["project_id"])
        except (TypeError, ValueError):
            wanted = None
        # [GUEST-ROLES passe 2] déplacer un mémo = créer à destination : rang effectif contributeur
        # sur le dossier CIBLE (un invité élevé seulement dans sa zone n'en sort rien). Un vrai
        # changement vers une cible interdite/hors scope = 403 EXPLICITE (cohérent avec le
        # déplacement de dossier) ; une cible == projet courant est un no-op toléré.
        if wanted is not None and wanted != _row_get(existing, "project_id", None):
            if wanted not in _project_descendants(db, share["target_id"]) \
               or not _role_allows(db, share, "create", guest=guest, project_id=wanted):
                return jsonify({"error": "non autorisé"}), 403
            data["project_id"] = wanted
    editor = guest["name"] or guest["email"]
    payload, status = _perform_memo_update(
        db, existing, data, editor=f"{editor} <{guest['email']}>", share_id=share["id"]
    )
    if status == 200:
        if "project_id" in data and data["project_id"] != _row_get(existing, "project_id", None):   # [NOTIF-CENTER]
            moved = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
            _notify_share_activity(db, moved, "memo_move", guest, share, excerpt=_project_name(db, data["project_id"]))
            db.commit()
        payload = _share_memo_dict_from_payload(payload)
    return jsonify(payload), status


# [GUEST-ROLES V2 · T1] `_share_guest_or_403` a été SUPPRIMÉ ici : plus aucun appelant depuis que
# la matrice a remplacé `can_edit`, et il portait encore l'ancien modèle (« lecture seule » dès que
# `can_edit = 0`). Le préambule unique est désormais `_approved_or_403` + `_role_gate`.


@app.route("/share/<token>/memo/<int:memo_id>", methods=["DELETE"])
def share_delete_memo(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if memo_id not in {r["id"] for r in _share_scope_memos(db, share)}:
        return jsonify({"error": "not found"}), 404
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    guest, err = _role_gate(db, share, "own", guest=guest, memo_row=row)  # [GUEST-ROLES] own-or-editor
    if err:
        return err
    now = datetime.now(timezone.utc).isoformat()
    _notify_share_activity(db, row, "memo_delete", guest, share)   # [NOTIF-CENTER] (avant la corbeille : la ligne reste visible)
    db.execute("UPDATE memos SET deleted_at = ? WHERE id = ?", (now, memo_id))
    db.commit()
    return "", 204


@app.route("/share/<token>/memo/<int:memo_id>/restore", methods=["POST"])
def share_restore_memo(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if memo_id not in {r["id"] for r in _share_scope_memos(db, share, deleted=True)}:
        return jsonify({"error": "not found"}), 404
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    guest, err = _role_gate(db, share, "own", guest=guest, memo_row=row)  # [GUEST-ROLES] own-or-editor
    if err:
        return err
    db.execute("UPDATE memos SET deleted_at = '' WHERE id = ?", (memo_id,))
    db.commit()
    return "", 204


GUEST_IMG_EXT = {"png", "jpg", "jpeg"}


@app.route("/share/<token>/memo/<int:memo_id>/images", methods=["POST"])
def share_add_image(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = {r["id"]: r for r in _share_scope_memos(db, share)}
    if memo_id not in scope:
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] uploader = contributeur (rang effectif sur le dossier du mémo : zone/perso inclus).
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=_row_get(scope[memo_id], "project_id", None))
    if err:
        return err
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify({"error": "image file required"}), 400
    name, err = _save_uploaded_image(f, GUEST_IMG_EXT)
    if err:
        return jsonify({"error": err}), 400
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    try:
        images = json.loads(existing["images"] or "[]")
    except Exception:
        images = []
    images.append(name)
    db.execute(
        "UPDATE memos SET images = ?, updated_at = ? WHERE id = ?",
        (json.dumps(images), datetime.now(timezone.utc).isoformat(), memo_id),
    )
    db.commit()
    # [PHOTO-MAP] Idem côté invité : persiste l'EXIF (scope déjà vérifié plus haut).
    _record_image_meta(db, name, memo_id, existing["uid"])
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return jsonify(_share_memo_dict(row)), 201


@app.route("/share/<token>/memo/<int:memo_id>/images/<name>", methods=["DELETE"])
def share_delete_image(token, memo_id, name):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    allowed_ids = {r["id"] for r in _share_scope_memos(db, share)}
    if memo_id not in allowed_ids:
        return jsonify({"error": "not found"}), 404
    name = os.path.basename(name)
    existing = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    # [GUEST-ROLES] supprimer une image = éditer le mémo (own-or-editor : pas de created_by par image).
    guest, err = _role_gate(db, share, "own", guest=guest, memo_row=existing)
    if err:
        return err
    try:
        images = json.loads(existing["images"] or "[]")
    except Exception:
        images = []
    if name not in images:
        return jsonify({"error": "image not found"}), 404
    images = [n for n in images if n != name]
    # [IMAGE-TRASH] suppression DOUCE côté invité aussi : rien n'est détruit au geste. Le
    # propriétaire voit l'image dans sa corbeille pendant 30 j, marquée « supprimée par X »,
    # avec Restaurer / Supprimer définitivement.
    editor = guest["name"] or guest["email"]
    by = f"{editor} <{guest['email']}>"
    _image_trash_put(db, existing, name, deleted_by=by, share_id=share["id"])
    # Notification owner : entrée dans le journal d'activité (🔔 + « modifications par invité »
    # de 🔗 Partages) — même mécanique que les autres actions d'invité, aucune route nouvelle.
    label = _memo_link_title(existing) or "(mémo)"  # titre ou extrait TEXTE (jamais de HTML)
    db.execute(
        "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
        "VALUES (?, ?, ?, ?, NULL, ?, ?)",
        (
            memo_id,
            _row_get(existing, "uid", ""),
            by,
            share["id"],
            json.dumps(
                {"content": f"🗑 Photo supprimée de « {label} » — restaurable {IMAGE_TRASH_DAYS} jours",
                 "done": False, "due_date": "", "priority": 0, "subtasks": [], "recurrence": ""},
                ensure_ascii=False,
            ),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    db.execute(
        "UPDATE memos SET images = ?, updated_at = ? WHERE id = ?",
        (json.dumps(images), datetime.now(timezone.utc).isoformat(), memo_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return jsonify(_share_memo_dict(row))


# ─────────────────────────── [ATTACHMENTS] routes invité (sous /share/*) ───────────────────────────
# Invariant 5 : upload = invité APPROUVÉ + can_edit + mémo DANS le scope ; download = tout invité
# ayant accès (le fichier doit appartenir à un mémo du scope). Non-média TOUJOURS en attachment.
@app.route("/share/<token>/memo/<int:memo_id>/attachments", methods=["POST"])
def share_add_attachment(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = {r["id"]: r for r in _share_scope_memos(db, share)}
    if memo_id not in scope:
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] uploader = contributeur (rang effectif sur le dossier du mémo).
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=_row_get(scope[memo_id], "project_id", None))
    if err:
        return err
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    files = [f for f in files if f and f.filename]
    if not files:
        return jsonify({"error": "file required"}), 400
    memo = db.execute("SELECT id, uid FROM memos WHERE id = ?", (memo_id,)).fetchone()
    by = f"{guest['name'] or guest['email']} <{guest['email']}>"
    now = datetime.now(timezone.utc).isoformat()
    added_names = []
    for f in files:
        info, err = _save_attachment(f)
        if err:
            return jsonify({"error": err}), 400
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (memo_id, memo["uid"], info["filename"], info["orig"], info["mime"], info["size"], 1 if info["preview"] else 0, now, by, share["id"]),
        )
        added_names.append(info["orig"])
    _attach_log_comment(db, memo, True, added_names, by, share["id"])  # [ATTACHMENTS-COMMENT] déclenche 🔔
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (now, memo_id))
    db.commit()
    url_fn = lambda r: "/share/" + token + "/attachment/" + str(r["id"])
    return jsonify(_attachments_map(db, [memo_id], url_fn).get(memo_id, [])), 201


# ─────────────────────────── [MEMO-URLS] routes invité (sous /share/*) ───────────────────────────
# Invariant 5 : écrire = invité APPROUVÉ + capacité (même matrice que les pièces jointes : ajouter =
# `create`, retirer = `own` → éditeur tout, contributeur ses propres liens) + mémo DANS le scope
# (404 avant 403, jamais de fuite). Lecture : projection stricte via `_share_memo_dict`.
def _share_memo_urls_payload(db, memo_id):
    return _share_memo_urls(_memo_urls_map(db, [memo_id]).get(memo_id, []))


@app.route("/share/<token>/memo/<int:memo_id>/urls", methods=["POST"])
def share_add_memo_url(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = {r["id"]: r for r in _share_scope_memos(db, share)}
    if memo_id not in scope:
        return jsonify({"error": "not found"}), 404
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=_row_get(scope[memo_id], "project_id", None))
    if err:
        return err
    data = request.get_json(silent=True) or {}
    url = _clean_memo_url(data.get("url"))
    if not url:
        return jsonify({"error": "Seules les adresses http(s) sont acceptées (2048 caractères max)."}), 400
    memo = db.execute("SELECT id, uid FROM memos WHERE id = ?", (memo_id,)).fetchone()
    by = f"{guest['name'] or guest['email']} <{guest['email']}>"
    row, err, code = _insert_memo_url(db, memo, url, _clean_url_label(data.get("label")), by,
                                      datetime.now(timezone.utc).isoformat())
    if err:
        return jsonify(err), code
    db.commit()
    return jsonify(_share_memo_urls_payload(db, memo_id)), 201


@app.route("/share/<token>/memo/<int:memo_id>/urls", methods=["DELETE"])
def share_delete_memo_url(token, memo_id):
    """Retrait PAR URL (corps `{url}`) : la projection invitée n'a pas d'id, et l'URL exacte est
    déjà la clé unique du mémo."""
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = {r["id"]: r for r in _share_scope_memos(db, share)}
    if memo_id not in scope:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    r = db.execute("SELECT * FROM memo_urls WHERE memo_id = ? AND url = ?", (memo_id, url)).fetchone() if url else None
    if not r:
        return jsonify({"error": "not found"}), 404
    guest, err = _role_gate(db, share, "own", guest=guest, memo_row=r, project_id=_row_get(scope[memo_id], "project_id", None))
    if err:
        return err
    db.execute("DELETE FROM memo_urls WHERE id = ?", (r["id"],))
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), memo_id))
    db.commit()
    return "", 204


# [FOLDER-ATTACHMENTS] Upload invité d'un fichier sur un DOSSIER : partage de projet only, dossier
# dans le sous-arbre autorisé, invité approuvé + can_edit (invariant 5, mêmes gardes que les mémos).
@app.route("/share/<token>/project/<int:project_id>/attachments", methods=["POST"])
def share_add_project_attachment(token, project_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if share["kind"] != "project" or project_id not in set(_project_descendants(db, share["target_id"])):
        return jsonify({"error": "not found"}), 404
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=project_id)  # capacité `creer`
    if err:
        return err
    files = request.files.getlist("files") or ([request.files["file"]] if "file" in request.files else [])
    files = [f for f in files if f and f.filename]
    if not files:
        return jsonify({"error": "file required"}), 400
    by = f"{guest['name'] or guest['email']} <{guest['email']}>"
    now = datetime.now(timezone.utc).isoformat()
    for f in files:
        info, err = _save_attachment(f)
        if err:
            return jsonify({"error": err}), 400
        db.execute(
            "INSERT INTO attachments (memo_id, memo_uid, project_id, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
            "VALUES (0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, info["filename"], info["orig"], info["mime"], info["size"], 1 if info["preview"] else 0, now, by, share["id"]),
        )
    db.commit()
    url_fn = lambda r: "/share/" + token + "/attachment/" + str(r["id"])
    return jsonify(_project_attachments_list(db, project_id, url_fn)), 201


# [FILES-VIEW] Vue « retrouver les fichiers » d'un dossier partagé, bornée au sous-arbre du token
# (invariant 5). Lecture seule (comme share_data), pas de vue globale côté invité.
@app.route("/share/<token>/project/<int:project_id>/files")
def share_project_files(token, project_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share or share["kind"] != "project":
        return jsonify({"error": "not found"}), 404
    if project_id not in set(_project_descendants(db, share["target_id"])):
        return jsonify({"error": "not found"}), 404
    pids = _project_descendants(db, project_id)  # ⊆ sous-arbre autorisé (descendants d'un projet du scope)
    ph = ",".join("?" * len(pids))
    memos = db.execute(
        f"SELECT id, project_id, title, content, images FROM memos "
        f"WHERE project_id IN ({ph}) AND COALESCE(deleted_at, '') = '' ORDER BY position, id", pids
    ).fetchall()
    files = _collect_files(
        db, memos, pids,
        lambda i: "/share/" + token + "/attachment/" + str(i),
        lambda n: "/share/" + token + "/image/" + n,
    )
    return jsonify(files)


def _attach_in_share_scope(db, share, r):
    """[FOLDER-ATTACHMENTS] Pièce jointe (mémo OU dossier) dans le périmètre du partage (invariant 5).
    Fichier de dossier : uniquement un partage de projet dont le dossier est un descendant."""
    if r["project_id"]:
        return share["kind"] == "project" and r["project_id"] in set(_project_descendants(db, share["target_id"]))
    return r["memo_id"] in {m["id"] for m in _share_scope_memos(db, share)}


@app.route("/share/<token>/attachment/<int:att_id>")
def share_download_attachment(token, att_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return "", 404
    r = db.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if not r or not _attach_in_share_scope(db, share, r):
        return "", 404
    return _serve_attachment_row(r, request.args.get("download") in ("1", "true", "yes"))


@app.route("/share/<token>/attachment/<int:att_id>", methods=["DELETE"])
def share_delete_attachment(token, att_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    r = db.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if not r or not _attach_in_share_scope(db, share, r):
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] `editer` → toute PJ ; `creer` → uniquement les siennes (attachment.created_by).
    # [GUEST-ROLES V2 · T1 — E4] Le CONTEXTE DOSSIER est enfin passé : la ligne `attachments` ne
    # porte `project_id` que pour une PJ de DOSSIER ; pour une PJ de mémo il est NULL, si bien que
    # les élévations (zone, dossier perso, surcharges) étaient ignorées — on pouvait DÉPOSER une
    # pièce jointe sans pouvoir la RETIRER. On résout le dossier via le mémo porteur.
    att_pid = _row_get(r, "project_id", None)
    if not att_pid and r["memo_id"]:
        m = db.execute("SELECT project_id FROM memos WHERE id = ?", (r["memo_id"],)).fetchone()
        att_pid = m["project_id"] if m else None
    guest, err = _role_gate(db, share, "own", guest=guest, memo_row=r, project_id=att_pid)
    if err:
        return err
    _delete_attachment_file(r["filename"])
    db.execute("DELETE FROM attachments WHERE id = ?", (att_id,))
    memo = db.execute("SELECT id, uid FROM memos WHERE id = ?", (r["memo_id"],)).fetchone()
    if memo:  # [ATTACHMENTS-COMMENT] déclenche 🔔 (invité approuvé, dans le scope — invariant 5)
        by = f"{guest['name'] or guest['email']} <{guest['email']}>"
        _attach_log_comment(db, memo, False, [r["orig_name"] or r["filename"]], by, share["id"])
    db.execute("UPDATE memos SET updated_at = ? WHERE id = ?", (datetime.now(timezone.utc).isoformat(), r["memo_id"]))
    db.commit()
    return "", 204


# [PHOTO-BATCH-DOWNLOAD] Zip côté invité : lecture seule scopée au token (comme share_image /
# share_download_attachment — pas d'approbation requise pour LIRE). L'invité ne peut zipper que ce
# que son token couvre ; subprojects borné au sous-arbre autorisé (invariant 5).
@app.route("/share/<token>/memo/<int:memo_id>/download.zip")
def share_download_memo_zip(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return "", 404
    if memo_id not in {m["id"] for m in _share_scope_memos(db, share)}:
        return "", 404
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    scope = _zip_scope(request.args)
    base = _zip_base(row["title"] or _text_excerpt(row["content"]), scope, "memo-" + str(memo_id))
    return _send_zip(_memo_zip_entries(db, row, scope), base)


@app.route("/share/<token>/project/<int:project_id>/download.zip")
def share_download_project_zip(token, project_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share or share["kind"] != "project":
        return "", 404
    # le dossier demandé doit être la cible du partage OU un de ses descendants → tout son
    # sous-arbre est alors, lui aussi, dans le périmètre autorisé.
    if project_id not in set(_project_descendants(db, share["target_id"])):
        return "", 404
    proj = db.execute("SELECT name FROM projects WHERE id = ?", (project_id,)).fetchone()
    scope = _zip_scope(request.args)
    entries = _project_zip_entries(db, project_id, scope, _zip_subs(request.args))
    return _send_zip(entries, _zip_base(proj["name"] if proj else "", scope, "dossier-" + str(project_id)))


def _share_memo_dict_from_payload(d):
    return {
        "id": d["id"],
        "content": d["content"],
        "done": d["done"],
        "due_date": d["due_date"],
        "due_time": d.get("due_time", "") or "",
        "due_end": d.get("due_end", "") or "",  # [MEMO-DATE-RANGE] plage (exposée aux invités)
        "end_time": d.get("end_time", "") or "",  # [FESTIVAL-VOTE]
        "priority": d["priority"],
        "subtasks": d["subtasks"],
        "images": d["images"],
        "recurrence": d["recurrence"],
        "emoji": d.get("emoji", ""),
        "project_id": d.get("project_id"),
        "location": d.get("location"),
        "title": d.get("title", "") or "",
        "assignees": d.get("assignees", []),
        "point_color": d.get("marker_color", "") or "",
        "map_groups": d.get("map_groups", []),
        "created_at": d.get("created_at", "") or "",
        "vote_excluded": bool(d.get("vote_excluded")),  # [VOTE-EXCLUDE]
    }


@app.route("/share/<token>/memos", methods=["POST"])
def share_add_memo(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    if share["kind"] != "project":
        return jsonify({"error": "non autorisé"}), 403
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    title = _clean_title(data.get("title"))
    if not content and not title:
        return jsonify({"error": "content required"}), 400
    assignees = _assignees_json(data.get("assignees"))
    target_project = share["target_id"]
    if data.get("project_id"):
        try:
            wanted = int(data["project_id"])
        except (TypeError, ValueError):
            wanted = None
        if wanted in _project_descendants(db, share["target_id"]):
            target_project = wanted
    # [GUEST-ROLES] créer = contributeur sur le dossier CIBLE (zone role_floor / dossier perso inclus).
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=target_project)
    if err:
        return err
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM memos").fetchone()[0]
    now = datetime.now(timezone.utc).isoformat()
    new_uid = str(uuid.uuid4())
    editor = guest["name"] or guest["email"]
    created_by = f"{editor} <{guest['email']}>"
    cur = db.execute(
        "INSERT INTO memos (content, position, created_at, uid, updated_at, "
        "done, due_date, priority, subtasks, project_id, recurrence, title, assignees, created_by) "
        "VALUES (?, ?, ?, ?, ?, 0, '', 0, '[]', ?, '', ?, ?, ?)",
        (content, max_pos + 1, now, new_uid, now, target_project, title, assignees, created_by),
    )
    db.execute(
        "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
        "VALUES (?, ?, ?, ?, NULL, ?, ?)",
        (
            cur.lastrowid,
            new_uid,
            f"{editor} <{guest['email']}>",
            share["id"],
            json.dumps(_memo_snapshot(content, 0, "", 0, "[]", "", title, assignees), ensure_ascii=False),
            now,
        ),
    )
    row = db.execute("SELECT * FROM memos WHERE id = ?", (cur.lastrowid,)).fetchone()
    _notify_share_activity(db, row, "memo_create", guest, share, excerpt=title)   # [NOTIF-CENTER]
    _notify_body_mentions(db, row["id"], content, f"{editor} <{guest['email']}>", share["id"])
    db.commit()
    return jsonify(_share_memo_dict(row)), 201


@app.route("/share/<token>/projects", methods=["POST"])
def share_add_project(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    if share["kind"] != "project":
        return jsonify({"error": "non autorisé"}), 403
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    parent_id = share["target_id"]
    if data.get("parent_id"):
        try:
            wanted = int(data["parent_id"])
        except (TypeError, ValueError):
            wanted = None
        if wanted in _project_descendants(db, share["target_id"]):
            parent_id = wanted
    # [GUEST-ROLES V2 · T1 — E5] Le DROIT d'abord, l'unicité ensuite : l'ordre inverse renvoyait un
    # 409 « ce nom existe déjà » à un simple lecteur, qui pouvait ainsi sonder les noms de dossiers
    # du sous-arbre (409 ≠ 403). On ne dit plus rien à qui n'a pas le droit d'écrire.
    guest, err = _role_gate(db, share, "create", guest=guest, project_id=parent_id)
    if err:
        return err
    # [PROJECT-NAME-PER-FOLDER] v25 : garde d'unicité scopée au parent VISÉ (D1).
    if _sibling_name_taken(db, name, parent_id):
        return jsonify({"error": PROJECT_NAME_TAKEN_MSG}), 409
    max_pos = db.execute(
        "SELECT COALESCE(MAX(position), -1) FROM projects"
    ).fetchone()[0]
    # [GUEST-ROLES V2 · T1 — S4] `created_by` est enfin posé à la création INVITÉE (pré-requis de
    # la spec §4 « créateur = Admin de naissance ») : un sous-dossier créé par un invité naissait
    # avec `created_by = ''`, c'est-à-dire attribué au PROPRIÉTAIRE — la propriété n'existait donc
    # que pour l'espace perso auto-provisionné. Champ v26 EXISTANT → aucun bump d'export.
    # Effet immédiat : `_owns_guest_space_folder` reconnaît ce dossier → son créateur y a les
    # capacités d'éditeur, sur ce sous-arbre seulement. L'existant reste irrattrapable (assumé).
    cur = db.execute(
        "INSERT INTO projects (name, color, position, tags, emoji, parent_id, uid, created_by) "
        "VALUES (?, '', ?, '', ?, ?, ?, ?)",
        (name, max_pos + 1, _clean_emoji(data.get("emoji")), parent_id, str(uuid.uuid4()),
         f"{guest['name'] or guest['email']} <{guest['email']}>"),
    )
    editor = guest["name"] or guest["email"]
    parent_name = db.execute(
        "SELECT name FROM projects WHERE id = ?", (parent_id,)
    ).fetchone()["name"]
    db.execute(
        "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
        "VALUES (0, '', ?, ?, NULL, ?, ?)",
        (
            f"{editor} <{guest['email']}>",
            share["id"],
            json.dumps(
                {"content": f"📁 Projet « {name} » créé dans « {parent_name} »",
                 "done": False, "due_date": "", "priority": 0, "subtasks": [], "recurrence": ""},
                ensure_ascii=False,
            ),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    db.commit()
    return jsonify({"id": cur.lastrowid, "name": name, "parent_id": parent_id}), 201


@app.route("/share/<token>/project/<int:proj_id>", methods=["PUT"])
def share_update_project(token, proj_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    if share["kind"] != "project":
        return jsonify({"error": "non autorisé"}), 403
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = set(_project_descendants(db, share["target_id"]))
    if proj_id not in scope:
        return jsonify({"error": "projet hors du partage"}), 404
    existing = db.execute(
        "SELECT * FROM projects WHERE id = ?", (proj_id,)
    ).fetchone()
    if not existing:
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] éditer un dossier = éditeur effectif SUR ce dossier (zone/perso peut élever).
    guest, err = _role_gate(db, share, "edit", guest=guest, project_id=proj_id)
    if err:
        return err
    # Garde-fou : l'invité ne peut PAS supprimer/renommer la racine d'un dossier perso qui n'est
    # pas le sien via cette route ; la suppression du dossier reste owner-only (aucune route /share).
    data = request.get_json(silent=True) or {}
    updates = {}

    if "parent_id" in data:
        if proj_id == share["target_id"]:
            return jsonify({"error": "la racine du partage ne peut pas être déplacée"}), 400
        try:
            parent_id = int(data.get("parent_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "parent invalide"}), 400
        if parent_id not in scope:
            return jsonify({"error": "parent hors du partage"}), 400
        # [GUEST-ROLES passe 2] pas de déplacement HORS de sa zone d'édition : la cible doit être
        # éditable par l'invité (un invité élevé seulement dans sa zone ne sort rien de la zone).
        guest, err = _role_gate(db, share, "edit", guest=guest, project_id=parent_id)
        if err:
            return err
        resolved, err = _resolve_parent(db, proj_id, parent_id)
        if err:
            return jsonify({"error": err}), 400
        updates["parent_id"] = resolved

    renamed_from = None
    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name required"}), 400
        if name != existing["name"]:
            renamed_from = existing["name"]
            updates["name"] = name
    if "emoji" in data:
        updates["emoji"] = _clean_emoji(data.get("emoji"))
    if "color" in data:
        updates["color"] = (data.get("color") or "").strip()
    if "marker_color" in data:
        updates["marker_color"] = _clean_hex_color(data.get("marker_color"), "")
    if "location" in data:
        updates["location"] = _enrich_location(_clean_location(data.get("location")))
    if "description" in data:
        updates["description"] = _clean_description(data.get("description"))

    if not updates:
        return jsonify({"error": "rien à modifier"}), 400
    # [PROJECT-NAME-PER-FOLDER] v25 : garde d'unicité PAR PARENT sur le résultat final (couvre
    # rename ET déplacement D4 — le nom peut entrer en collision au nouveau parent). Scope invité
    # inchangé (invariant 5 : proj_id/parent déjà revalidés dans le périmètre du partage).
    final_name = updates.get("name", existing["name"])
    final_parent = updates.get("parent_id", existing["parent_id"])
    if ("name" in updates or "parent_id" in updates) and _sibling_name_taken(
        db, final_name, final_parent, exclude_id=proj_id
    ):
        return jsonify({"error": PROJECT_NAME_TAKEN_MSG}), 409
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    db.execute(
        f"UPDATE projects SET {set_clause} WHERE id = ?",
        (*updates.values(), proj_id),
    )
    if "parent_id" in updates:
        _bust_chain_cache()  # l'arbre a bougé : la chaîne d'ancêtres en cache est périmée
    if renamed_from:
        editor = guest["name"] or guest["email"]
        db.execute(
            "INSERT INTO memo_revisions (memo_id, memo_uid, editor, share_id, before, after, edited_at) "
            "VALUES (0, '', ?, ?, NULL, ?, ?)",
            (
                f"{editor} <{guest['email']}>",
                share["id"],
                json.dumps(
                    {"content": f"📁 Projet « {renamed_from} » renommé en « {updates['name']} »",
                     "done": False, "due_date": "", "priority": 0, "subtasks": [], "recurrence": ""},
                    ensure_ascii=False,
                ),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    db.commit()
    row = db.execute("SELECT * FROM projects WHERE id = ?", (proj_id,)).fetchone()
    return jsonify({"id": proj_id, "name": row["name"], "emoji": row["emoji"], "color": row["color"], "parent_id": row["parent_id"], "description": _row_get(row, "description"), "point_color": _row_get(row, "marker_color")})


@app.route("/share/<token>/memo/<int:memo_id>/comments", methods=["POST"])
def share_add_comment(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    allowed_ids = {r["id"] for r in _share_scope_memos(db, share)}
    if memo_id not in allowed_ids:
        return jsonify({"error": "not found"}), 404
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    # [GUEST-ROLES] commenter = commentateur (ou override perm_comment='all' → viewer).
    guest, err = _role_gate(db, share, "comment", guest=guest, memo_row=memo)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    body = _clean_comment_body(data.get("body"))
    if not body:
        return jsonify({"error": "body required"}), 400
    parent_id = _valid_parent_comment(db, memo_id, data.get("parent_id")) if data.get("parent_id") else None
    priority = _valid_comment_priority(db, data.get("priority"))
    author = guest["name"] or guest["email"]
    me = f"{author} <{guest['email']}>"
    # [COMMENT-VOTE] même commande côté invité : aucune route nouvelle, donc aucun périmètre
    # nouveau — les gardes ci-dessus (invité approuvé, mémo dans le scope, capacité `comment`)
    # sont exactement celles d'un message. Créer un scrutin = commenter.
    labels = _parse_poll_command(body)
    if labels is not None:
        # [GUEST-SWITCHES · T3bis] `/vote_choix` coûte `commenter` (§11.4) : la capacité `voter` ne
        # le couvre donc pas, et l'interrupteur « Votes » doit le dire ICI. Message EXPLICITE — un
        # refus muet ferait croire à une commande cassée, alors que c'est un réglage du partage.
        if not _sw_on(share, "sw_votes"):
            return jsonify({"error": "Les votes sont désactivés sur ce partage."}), 403
        if not labels:
            return jsonify({"error": "Il faut au moins deux options, séparées par « ; »."}), 400
        row = _insert_comment(db, memo, _poll_body(labels), me, share["id"],
                              parent_id=parent_id, priority=priority, kind="poll")
        _create_poll(db, row, labels, me)
        db.commit()
        return jsonify(_comment_dict(row, can_delete=True, poll=_poll_payload(
            db, row, me=me, owner_name=_owner_name(db)))), 201
    row = _insert_comment(db, memo, body, me, share["id"], parent_id=parent_id, priority=priority)
    db.commit()
    return jsonify(_comment_dict(row, can_delete=True)), 201


# [MEMO-LINKS] D4 — invité : routes publiques sous /share/* (bypass Authelia existant,
# invariant 5 — aucun préfixe de premier niveau). Invité APPROUVÉ requis + capacité d'écriture
# sur les DEUX mémos (matrice [GUEST-ROLES] action 'own' : éditeur oui, commentateur/suiveur non
# — relier modifie la donnée). Les deux mémos doivent être dans le scope de CE partage : un mémo
# de l'espace perso ou d'un autre partage → 403 EXPLICITE (exposition consentie = tranche B,
# non livrée). Scope revalidé serveur à la pose comme à la lecture.
def _share_link_guard(db, token, memo_id, other_id):
    """(share, guest, memo, other, erreur) — erreur = (payload, status) si refus."""
    share = _share_by_token(db, token)
    if not share:
        return None, None, None, None, ({"error": "invalid"}, 404)
    guest = _guest_from_request(db, share)
    if not guest or guest["status"] != "approved":
        return None, None, None, None, ({"error": "guest_required"}, 403)
    allowed_ids = {r["id"] for r in _share_scope_memos(db, share)}
    if memo_id not in allowed_ids:
        return None, None, None, None, ({"error": "not found"}, 404)
    if other_id not in allowed_ids:
        return None, None, None, None, (
            {"error": "Ce mémo est hors du périmètre de ce partage — impossible de le relier ici."},
            403,
        )
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    other = db.execute("SELECT * FROM memos WHERE id = ?", (other_id,)).fetchone()
    if not memo or not other:
        return None, None, None, None, ({"error": "not found"}, 404)
    for row in (memo, other):
        if not _role_allows(db, share, "own", guest=guest, memo_row=row):
            return None, None, None, None, ({"error": "non autorisé"}, 403)
    return share, guest, memo, other, None


@app.route("/share/<token>/memo/<int:memo_id>/links", methods=["POST"])
def share_add_memo_link(token, memo_id):
    db = get_db()
    # Jeton d'abord (un token invalide répond 404, jamais un 400 qui laisserait deviner
    # l'existence de la route), puis format du corps.
    if not _share_by_token(db, token):
        return jsonify({"error": "invalid"}), 404
    data = request.get_json(silent=True) or {}
    try:
        other_id = int(data.get("memo_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "memo_id requis"}), 400
    share, guest, memo, other, err = _share_link_guard(db, token, memo_id, other_id)
    if err:
        return jsonify(err[0]), err[1]
    author = guest["name"] or guest["email"]
    payload, status = _create_memo_link(db, memo_id, other_id, f"{author} <{guest['email']}>")
    return jsonify(payload), status


@app.route("/share/<token>/memo/<int:memo_id>/links/<int:other_id>", methods=["DELETE"])
def share_remove_memo_link(token, memo_id, other_id):
    db = get_db()
    share, guest, memo, other, err = _share_link_guard(db, token, memo_id, other_id)
    if err:
        return jsonify(err[0]), err[1]
    _delete_memo_link(db, memo_id, other_id)
    return "", 204


@app.route("/share/<token>/comment/<int:comment_id>", methods=["DELETE"])
def share_delete_comment(token, comment_id):
    # [COMMENTS-V2 addendum] L'AUTEUR supprime SON message, invité compris. Route publique sous
    # /share/* (bypass Authelia existant, invariant 5 — aucun préfixe de premier niveau).
    # C'est le SERVEUR qui tranche : invité APPROUVÉ + mémo du commentaire dans le scope de CE
    # partage + identité de l'auteur vérifiée par E-MAIL (stable au renommage [GUEST-EDIT]).
    # Viser le message d'un autre → 403. `can_edit` NON requis : retirer ses propres mots n'est pas
    # éditer le mémo — c'est le pendant du droit d'avoir écrit.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    row = db.execute("SELECT * FROM memo_comments WHERE id = ?", (comment_id,)).fetchone()
    if not row or row["memo_id"] not in {r["id"] for r in _share_scope_memos(db, share)}:
        return jsonify({"error": "not found"}), 404
    me = f"{guest['name'] or guest['email']} <{guest['email']}>"
    mine = bool(_voter_email(row["author"])) and _voter_key(row["author"]) == _voter_key(me)
    # [GUEST-ROLES V2 · T4] `moderer` prend corps : un Modérateur pose une tombale sur le message
    # d'un AUTRE (spec §2). La doctrine de la tombale ne bouge pas (invariant 7 : le corps est vidé,
    # la ligne survit pour que les réponses gardent leur contexte) — c'est seulement QUI a le droit
    # de la poser qui s'élargit. Le message de l'owner reste hors d'atteinte : modérer les invités
    # n'est pas modérer le propriétaire.
    memo_row = db.execute("SELECT * FROM memos WHERE id = ?", (row["memo_id"],)).fetchone()
    can_moderate = _can(db, share, CAP_MODERER, guest=guest, memo_row=memo_row) \
        and bool(_voter_email(row["author"]))
    if not mine and not can_moderate:
        return jsonify({"error": "Seul l'auteur peut supprimer son message."}), 403
    _soft_delete_comment(db, row)
    db.commit()
    return "", 204


# ───────────────────────── [COMMENT-VOTE] voter / clore — côté invité ─────────────────────────
# Sous /share/* (bypass Authelia EXISTANT — invariant 5, jamais de préfixe de premier niveau).
# Voter exige un invité APPROUVÉ et la capacité `comment` : voter n'est pas éditer, mais ce n'est
# pas non plus une lecture — c'est prendre la parole. Le périmètre est revalidé serveur à chaque
# appel (le mémo porteur doit être dans le scope de CE partage), jamais déduit du front.

def _share_poll_guard(db, token, comment_id):
    """(share, guest, comment, me, erreur). Erreur = (payload, status)."""
    share = _share_by_token(db, token)
    if not share:
        return None, None, None, None, ({"error": "invalid"}, 404)
    guest = _guest_from_request(db, share)
    if not guest or guest["status"] != "approved":
        return None, None, None, None, ({"error": "guest_required"}, 403)
    row = _poll_comment(db, comment_id)
    if not row:
        return None, None, None, None, ({"error": "not found"}, 404)
    allowed_ids = {r["id"] for r in _share_scope_memos(db, share)}
    if row["memo_id"] not in allowed_ids:
        return None, None, None, None, ({"error": "not found"}, 404)
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (row["memo_id"],)).fetchone()
    if not _role_allows(db, share, "comment", guest=guest, memo_row=memo):
        return None, None, None, None, ({"error": "non autorisé"}, 403)
    name = guest["name"] or guest["email"]
    return share, guest, row, f"{name} <{guest['email']}>", None


@app.route("/share/<token>/comment-poll/<int:comment_id>/vote", methods=["POST"])
def poll_vote_guest(token, comment_id):
    db = get_db()
    share, guest, row, me, err = _share_poll_guard(db, token, comment_id)
    if err:
        return jsonify(err[0]), err[1]
    # [GUEST-SWITCHES · T3bis] Voter dans un scrutin de FIL est un vote : l'interrupteur le coupe
    # aussi (§11.4 « coupe tout »). Le scrutin déjà posé reste LISIBLE — on ne réécrit pas le passé,
    # on ferme la participation. Clore, lui, reste possible pour son auteur : c'est du ménage.
    if not _sw_on(share, "sw_votes"):
        return jsonify({"error": "Les votes sont désactivés sur ce partage."}), 403
    try:
        option_id = int((request.get_json(silent=True) or {}).get("option_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "option_id requis"}), 400
    verr, status = _cast_poll_vote(db, row, option_id, me)
    if verr:
        return jsonify(verr), status
    db.commit()
    return jsonify(_poll_payload(db, row, me=me, owner_name=_owner_name(db)))


@app.route("/share/<token>/comment-poll/<int:comment_id>/close", methods=["POST"])
def poll_close_guest(token, comment_id):
    db = get_db()
    share, guest, row, me, err = _share_poll_guard(db, token, comment_id)
    if err:
        return jsonify(err[0]), err[1]
    # Clore appartient au CRÉATEUR — et, depuis T4, au MODÉRATEUR : « clore tout scrutin » est
    # l'une des deux prérogatives de `moderer` (spec §2). L'owner, lui, passe par sa propre route.
    memo_row = db.execute("SELECT * FROM memos WHERE id = ?", (row["memo_id"],)).fetchone()
    if _voter_key(row["author"]) != _voter_key(me) \
       and not _can(db, share, CAP_MODERER, guest=guest, memo_row=memo_row):
        return jsonify({"error": "seul l'auteur du vote peut le clore"}), 403
    if not (_row_get(row, "poll_closed_at", "") or "").strip():
        db.execute("UPDATE memo_comments SET poll_closed_at = ? WHERE id = ?",
                   (datetime.now(timezone.utc).isoformat(), comment_id))
        db.commit()
        row = _poll_comment(db, comment_id) or row
    return jsonify(_poll_payload(db, row, me=me, owner_name=_owner_name(db)))


@app.route("/share/<token>/comment/<int:comment_id>/react", methods=["POST"])
def share_react_comment(token, comment_id):
    # [COMMENT-REACTIONS] Réagir côté invité. Route publique sous /share/* (bypass Authelia,
    # invariant 5). can_edit NON requis (décision 2 : réagir n'est pas éditer) mais invité
    # APPROUVÉ requis + mémo du commentaire dans le scope. 400 hors palette.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    crow = db.execute(
        "SELECT id, memo_id FROM memo_comments WHERE id = ? AND COALESCE(deleted_at, '') = ''",
        (comment_id,),
    ).fetchone()   # [COMMENTS-V2 addendum] pas de réaction sur une tombale
    if not crow or crow["memo_id"] not in {r["id"] for r in _share_scope_memos(db, share)}:
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] réagir = commentateur (ou override perm_comment='all' du mémo → viewer).
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (crow["memo_id"],)).fetchone()
    guest, err = _role_gate(db, share, "react", guest=guest, memo_row=memo)
    if err:
        return err
    emoji = _valid_reaction_emoji((request.get_json(silent=True) or {}).get("emoji"), _reaction_palette(db))
    if not emoji:
        return jsonify({"error": "emoji hors palette"}), 400
    voter = f"{guest['name'] or guest['email']} <{guest['email']}>"
    _toggle_reaction(db, comment_id, emoji, voter)
    db.commit()
    return jsonify(_react_result(db, comment_id, voter))


@app.route("/share/<token>/memo/<int:memo_id>/vote", methods=["POST"])
def share_vote_memo(token, memo_id):
    # [VOTE-DECISION] Voter côté invité. Route publique sous /share/* (bypass Authelia,
    # invariant 5). can_edit NON requis (§2.3 : voter n'est pas éditer) mais invité
    # APPROUVÉ requis + scope revalidé serveur. 409 si le dossier est clos (§9.c).
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if memo_id not in {r["id"] for r in _share_scope_memos(db, share)}:
        return jsonify({"error": "not found"}), 404
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if not memo or not memo["project_id"]:
        return jsonify({"error": "pas une option de vote"}), 400
    # [GUEST-ROLES] voter = commentateur (ou override perm_vote='all' du mémo/dossier → viewer).
    guest, err = _role_gate(db, share, "vote", guest=guest, memo_row=memo)
    if err:
        return err
    voter = f"{guest['name'] or guest['email']} <{guest['email']}>"
    vid = (request.get_json(silent=True) or {}).get("vote_id")
    if vid not in (None, "", 0):  # [VOTE-GROUPS] vote nommé — porteur DOIT être dans le scope partagé
        try:
            vote = _vote_row(db, int(vid))
        except (TypeError, ValueError):
            vote = None
        if not vote or vote["project_id"] not in set(_share_scope_project_ids(db, share)):
            return jsonify({"error": "pas une option de vote"}), 400
        return _do_named_vote(db, vid, memo, voter, is_owner=False)
    if _row_get(memo, "vote_excluded", 0):
        return jsonify({"error": "pas une option de vote"}), 400  # [VOTE-EXCLUDE]
    proj = db.execute("SELECT * FROM projects WHERE id = ?", (memo["project_id"],)).fetchone()
    if not proj or not proj["vote_enabled"]:
        return jsonify({"error": "pas une option de vote"}), 400
    if _ensure_vote_snapshot(db, proj):
        db.commit()
        proj = db.execute("SELECT * FROM projects WHERE id = ?", (memo["project_id"],)).fetchone()
    if _vote_is_closed(proj):
        return jsonify({"error": "vote clos"}), 409
    _cast_vote(db, proj["id"], memo_id, voter, _clean_vote_mode(proj["vote_mode"]))  # [VOTE-MULTI]
    _notify(db, [""], "me", "vote", _notif_guest_label(guest), "guest", share_id=share["id"], memo_row=memo, excerpt="a voté")  # [NOTIF-CENTER]
    db.commit()
    pv = _vote_project_payload(db, proj, owner=False)
    return jsonify({"project_id": proj["id"], "vote": pv,
                    "options": _vote_options_payload(db, proj["id"], voter, _owner_name(db), pv)})


@app.route("/share/<token>/memo/<int:memo_id>/heart", methods=["POST"])
def share_heart_memo(token, memo_id):
    # [FESTIVAL-VOTE] Coup de cœur ❤️ côté invité. Route publique sous /share/* (bypass
    # Authelia, invariant 5). can_edit NON requis (précédent COMMENT-REACTIONS : réagir/❤️
    # n'est pas éditer) mais invité APPROUVÉ requis + scope revalidé serveur. Contrôle de
    # chevauchement + 409 identiques à l'owner. anonyme 403, hors scope 404.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if memo_id not in {r["id"] for r in _share_scope_memos(db, share)}:
        return jsonify({"error": "not found"}), 404
    memo = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    # [GUEST-ROLES] coup de cœur = voter (commentateur, ou override perm_vote='all' → viewer).
    guest, err = _role_gate(db, share, "vote", guest=guest, memo_row=memo)
    if err:
        return err
    voter = f"{guest['name'] or guest['email']} <{guest['email']}>"
    data = request.get_json(silent=True) or {}
    kind, payload = _toggle_heart(db, memo, voter, bool(data.get("replace")))
    if kind == "conflict":
        return jsonify({"error": "créneau en conflit", "conflict": payload}), 409
    if kind != "removed":   # [NOTIF-CENTER] poser un ❤️ notifie ; le retirer, non
        _notify(db, [""], "me", "vote", _notif_guest_label(guest), "guest", share_id=share["id"], memo_row=memo, excerpt="❤️ coup de cœur")
    db.commit()
    return jsonify(_heart_result(db, memo_id, voter, _owner_name(db)))


@app.route("/share/<token>/festival-results", methods=["GET"])
def share_festival_results(token):
    # [FESTIVAL-VOTE] Écran Résultats côté invité (tout invité du lien, lecture). Scope =
    # périmètre du partage (racine + descendants) — invariant 5, jamais au-delà.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    scope = _share_scope_project_ids(db, share)
    root = share["target_id"] if share["kind"] == "project" else None
    return jsonify(_festival_results(db, root, scope))


# ─────────────────── [VOTE-GROUPS] routes votes nommés côté invité (sous /share/*) ───────────────────
# Gate §4 : invité approuvé sur lien can_edit + permission résolue 'guests' (création) ;
# gestion = créateur seulement (match e-mail). 403 « non autorisé » GÉNÉRIQUE (indiscernable).

def _share_vote_guest_or_403(db, share):
    # [GUEST-ROLES] approbation requise ; la capacité EFFECTIVE est vérifiée par l'appelant AVEC le
    # contexte projet (zone/perso/surcharges peuvent élever), en plus de la permission 'guests'.
    guest = _guest_from_request(db, share)
    if not guest or guest["status"] != "approved":
        return None, (jsonify({"error": "non autorisé"}), 403)
    return guest, None


def _share_managed_vote(db, share, guest, vid):
    """Vote existant, porteur dans le scope, géré par cet invité (créateur) ET capacité TOUJOURS
    détenue. Sinon 403 générique.

    [GUEST-ROLES V2 · T1 — E8] La capacité est revérifiée À L'USAGE : ces cinq routes ne
    regardaient que « qui l'a créé », si bien qu'un invité rétrogradé gardait le droit de rouvrir,
    de RÉINITIALISER (= effacer les voix de tout le monde) et de supprimer ses anciens scrutins.
    C'était le seul endroit du repo où un droit survivait à la perte du rôle."""
    vote = _vote_row(db, vid)
    if not vote or vote["project_id"] not in set(_share_scope_project_ids(db, share)):
        return None, (jsonify({"error": "non autorisé"}), 403)
    gkey = _voter_key(f"{guest['name'] or guest['email']} <{guest['email']}>")
    if not _vote_manages(vote, gkey, False):
        return None, (jsonify({"error": "non autorisé"}), 403)
    if not _can(db, share, CAP_CREER_VOTE, guest=guest, project_id=vote["project_id"]):
        return None, (jsonify({"error": "non autorisé"}), 403)
    return vote, None


def _share_restrict_memo_ids(db, share, memo_ids):
    """Limite les options proposées par un invité aux mémos de SON scope de partage."""
    allowed = {r["id"] for r in _share_scope_memos(db, share)}
    out = []
    for m in (memo_ids or []):
        try:
            mid = int(m)
        except (TypeError, ValueError):
            continue
        if mid in allowed:
            out.append(mid)
    return out


@app.route("/share/<token>/votes", methods=["POST"])
def share_create_vote(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _share_vote_guest_or_403(db, share)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    scope_pids = set(_share_scope_project_ids(db, share))
    pid = share["target_id"] if share["kind"] == "project" else None
    if data.get("project_id"):
        try:
            wanted = int(data["project_id"])
        except (TypeError, ValueError):
            wanted = None
        if wanted in scope_pids:
            pid = wanted
    # [GUEST-ROLES V2] créer un scrutin de DOSSIER = capacité `creer-vote` EFFECTIVE sur le dossier
    # (zone/perso/surcharges inclus) ET permission de création 'guests' héritée. (§11.4 : le scrutin
    # de FIL `/vote_choix` reste, lui, au prix de `commenter` — ce n'est pas la même capacité.)
    if pid is None or pid not in scope_pids or _resolve_vote_create(db, pid) != "guests" \
       or not _role_allows(db, share, "create_vote", guest=guest, project_id=pid):
        return jsonify({"error": "non autorisé"}), 403
    data["memo_ids"] = _share_restrict_memo_ids(db, share, data.get("memo_ids"))
    created_by = f"{guest['name'] or guest['email']} <{guest['email']}>"
    err2, res = _create_named_vote(db, pid, data, created_by)
    if err2:
        return jsonify(err2), res
    return jsonify(_named_vote_payload(db, _vote_row(db, res), created_by, _owner_name(db), False)), 201


@app.route("/share/<token>/votes/<int:vid>", methods=["PUT"])
def share_put_vote(token, vid):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _share_vote_guest_or_403(db, share)
    if err:
        return err
    vote, err2 = _share_managed_vote(db, share, guest, vid)
    if err2:
        return err2
    data = request.get_json(silent=True) or {}
    if "memo_ids" in data:
        data["memo_ids"] = _share_restrict_memo_ids(db, share, data.get("memo_ids"))
    err3, status = _update_named_vote(db, vote, data)
    if err3:
        return jsonify(err3), status
    voter = f"{guest['name'] or guest['email']} <{guest['email']}>"
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), voter, _owner_name(db), False))


def _share_vote_action(token, vid, action):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _share_vote_guest_or_403(db, share)
    if err:
        return err
    vote, err2 = _share_managed_vote(db, share, guest, vid)
    if err2:
        return err2
    voter = f"{guest['name'] or guest['email']} <{guest['email']}>"
    if action == "close":
        _freeze_named_vote(db, vid)
        db.execute("UPDATE votes SET vote_closed = 1 WHERE id = ?", (vid,))
        db.commit()
    else:  # reopen / reset
        new_deadline = _clean_vote_deadline((request.get_json(silent=True) or {}).get("vote_deadline"))
        if new_deadline and _deadline_passed(new_deadline):
            return jsonify({"error": "la nouvelle deadline est déjà dépassée"}), 400
        if action == "reset":
            db.execute("DELETE FROM memo_votes WHERE vote_id = ?", (vid,))
        db.execute("UPDATE votes SET vote_closed = 0, vote_winner_ids = '', vote_deadline = ? WHERE id = ?", (new_deadline, vid))
        db.commit()
    return jsonify(_named_vote_payload(db, _vote_row(db, vid), voter, _owner_name(db), False))


@app.route("/share/<token>/votes/<int:vid>/close", methods=["POST"])
def share_close_vote(token, vid):
    return _share_vote_action(token, vid, "close")


@app.route("/share/<token>/votes/<int:vid>/reopen", methods=["POST"])
def share_reopen_vote(token, vid):
    return _share_vote_action(token, vid, "reopen")


@app.route("/share/<token>/votes/<int:vid>/reset", methods=["POST"])
def share_reset_vote(token, vid):
    return _share_vote_action(token, vid, "reset")


@app.route("/share/<token>/votes/<int:vid>", methods=["DELETE"])
def share_delete_vote(token, vid):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _share_vote_guest_or_403(db, share)
    if err:
        return err
    vote, err2 = _share_managed_vote(db, share, guest, vid)
    if err2:
        return err2
    _delete_named_vote(db, vid)
    db.commit()
    return "", 204


@app.route("/share/<token>/memo/<int:memo_id>/seen", methods=["POST"])
def share_mark_seen(token, memo_id):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    scope = {r["id"]: r for r in _share_scope_memos(db, share)}
    if memo_id not in scope:
        return jsonify({"error": "not found"}), 404
    # [GUEST-ROLES] marquer vu = `commenter` (le lecteur lit sans écrire d'accusé).
    # [GUEST-ROLES V2 · T1 — E7] Avec le CONTEXTE du mémo : sans lui, un invité élevé à
    # commentateur par sa zone commentait (route `comments`) mais son 👁 était refusé ici.
    guest, err = _role_gate(db, share, "comment", guest=guest, memo_row=scope[memo_id])
    if err:
        return err
    _mark_comments_seen(db, memo_id, guest["name"] or guest["email"])
    db.commit()
    return "", 204


@app.route("/share/<token>/geocode")
def share_geocode(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    # [GUEST-ROLES] géocodage = aide à la création/édition → capacité `creer` requise.
    # [GUEST-ROLES V2 · T1 — E6] La route n'a AUCUNE cible (ni mémo ni dossier) : elle ne pouvait
    # donc juger que sur le rôle brut du lien, et refusait la recherche d'adresse à un invité qui
    # peut créer dans sa zone ou son dossier perso. On demande donc « `creer` QUELQUE PART dans le
    # périmètre » — la réponse ne dépend d'aucun dossier, et Nominatim ne voit rien du partage.
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    if not _can_anywhere(db, share, CAP_CREER, guest=guest):
        return jsonify({"error": "non autorisé"}), 403
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return jsonify({"results": []})
    return jsonify({"results": _geocode_search(q)})


@app.route("/share/<token>/image/<name>")
def share_image(token, name):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return "", 404
    name = os.path.basename(name)
    if not SAFE_IMG_NAME.match(name):
        return "", 404
    # [IMAGE-THUMBS] taille dérivée demandée (validée par liste blanche). Le contrôle de scope
    # ci-dessous est INCHANGÉ (invariant 5) : la dérivée n'est servie que si l'original est
    # dans le périmètre du partage.
    size = request.args.get("size")
    for row in _share_scope_memos(db, share):
        try:
            if name in json.loads(row["images"] or "[]"):
                if size in DERIVED_SIZES:
                    dname = _derived_ready(name, size)
                    if dname:
                        return send_from_directory(DERIVED_DIR, dname, max_age=3600)
                return send_from_directory(UPLOAD_DIR, name, max_age=3600)
        except Exception:
            continue
    return "", 404


@app.route("/share/<token>/image-exif/<name>")
def share_image_exif(token, name):
    # [IMAGE-EXIF] Métadonnées photo à la volée pour un invité — MÊME contrôle de
    # scope que share_image (invariant 5) : le fichier doit appartenir à un mémo du
    # partage, sinon 404. Aucune fuite d'EXIF hors périmètre, aucune nouvelle capacité.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return "", 404
    name = os.path.basename(name)
    if not SAFE_IMG_NAME.match(name):
        return "", 404
    for row in _share_scope_memos(db, share):
        try:
            if name in json.loads(row["images"] or "[]"):
                return jsonify(_image_exif(name) or {})
        except Exception:
            continue
    return "", 404


@app.route("/share/<token>/photos", methods=["GET"])
def share_photos(token):
    # [PHOTO-MAP] Calque photo d'un partage, STRICTEMENT scopé (invariant 5) : même
    # périmètre que share_image / share_data (jeton + _share_scope_memos), jamais une
    # image hors partage. Lecture seule, aucune nouvelle capacité publique. Le front
    # filtre ensuite par sous-projet/groupe comme pour les points-mémo.
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    ids = [r["id"] for r in _share_scope_memos(db, share)]
    return jsonify(_project_photos(db, ids))


# -------------------------------------------------------- export/import


@app.route("/api/export", methods=["GET"])
def export_links():
    return jsonify(_build_export(get_db()))


def _export_slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return (s or "dossier")[:60]


@app.route("/api/projects/<int:project_id>/export", methods=["GET"])
def export_project_subtree(project_id):
    # [EXPORT-SUBTREE] Export d'un dossier SEUL (owner-only, derrière Authelia — pas de
    # variante /share). JSON v20 standard filtré au sous-arbre → avalé par l'import existant.
    db = get_db()
    row = db.execute("SELECT name FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    resp = jsonify(_build_export(db, root_id=project_id))
    resp.headers["Content-Disposition"] = (
        'attachment; filename="dossier-' + _export_slug(row["name"]) + '-v20.json"'
    )
    return resp


def _build_export(db, root_id=None):
    # [EXPORT-SUBTREE] root_id non nul → export FILTRÉ au sous-arbre (dossier + descendants +
    # leurs mémos/commentaires/historique). MÊME format v20, MÊMES exclusions que l'export
    # global (pas de binaires d'image — juste les noms de fichiers, comme le global ; pas de
    # votes/voix/config vote). L'import existant l'avale tel quel (upsert par uid/nom, invariant 2).
    subtree = None if root_id is None else set(_project_descendants(db, root_id))
    cats = {
        r["id"]: r["name"]
        for r in db.execute("SELECT id, name FROM categories").fetchall()
    }
    # Un sous-arbre n'embarque ni liens (rattachés aux catégories, pas aux projets) ni
    # catégories (aucun mémo/projet ne les référence). Les PRIORITÉS restent (référentiel :
    # `memos.priority` est remappé par NOM à l'import — invariant 1 v10).
    links = [] if subtree is not None else db.execute(
        f"SELECT {LINK_FIELDS} FROM links ORDER BY position, id"
    ).fetchall()
    if subtree is not None:
        ph = ",".join("?" * len(subtree))
        memos = db.execute(
            f"SELECT * FROM memos WHERE COALESCE(deleted_at, '') = '' AND project_id IN ({ph}) "
            "ORDER BY position, id", list(subtree)
        ).fetchall()
    else:
        memos = db.execute(
            "SELECT * FROM memos WHERE COALESCE(deleted_at, '') = '' ORDER BY position, id"
        ).fetchall()
    categories = [] if subtree is not None else db.execute(
        "SELECT name, position, color, emoji FROM categories ORDER BY position, id"
    ).fetchall()
    all_projects = db.execute(
        "SELECT id, name, position, color, tags, emoji, parent_id, location, description, marker_color, is_trip, uid, created_by FROM projects ORDER BY position, id"
    ).fetchall()
    # proj_names = TOUS les projets (pour résoudre le nom du parent, y compris le parent du
    # dossier racine qui est HORS du sous-arbre → à l'import il raccroche si ce nom existe,
    # sinon le dossier atterrit à la racine). Export = seulement les projets du sous-arbre.
    proj_names = {r["id"]: r["name"] for r in all_projects}
    # [PROJECT-NAME-PER-FOLDER] v25 : proj_uids doublé de proj_names → l'import résout uid-d'abord
    # (le nom n'est plus une clef fiable dès qu'un homonyme existe). Le parent hors sous-arbre
    # ([EXPORT-SUBTREE]) est émis en parent_uid + parent (nom) comme aujourd'hui.
    proj_uids = {r["id"]: (_row_get(r, "uid", "") or "") for r in all_projects}
    projects = all_projects if subtree is None else [r for r in all_projects if r["id"] in subtree]
    # uids des mémos du périmètre → filtre commentaires + historique (par memo_uid).
    memo_uids = {m["uid"] for m in memos if m["uid"]} if subtree is not None else None
    out_links = []
    for r in links:
        d = dict(r)
        d.pop("id", None)
        d["category"] = cats.get(d.pop("category_id", None), "")
        # [LINK-OG] données DÉRIVÉES (recalculables depuis url_public) → hors export, comme
        # `created_by_display` ou les images de `derived/`. Invariant 1 : APP_VERSION reste 27.
        for k in ("og_title", "og_desc", "og_domain", "og_image", "og_fetched_at", "og_status"):
            d.pop(k, None)
        out_links.append(d)
    # [ATTACHMENTS] v22 : pièces jointes nichées par mémo (noms de fichiers seuls, jamais le binaire).
    att_by_id = {}
    if memos:
        ph_m = ",".join("?" * len(memos))
        for a in db.execute(
            "SELECT memo_id, filename, orig_name, mime, size, preview, created_at, created_by "
            f"FROM attachments WHERE memo_id IN ({ph_m}) ORDER BY id", [m["id"] for m in memos]
        ).fetchall():
            att_by_id.setdefault(a["memo_id"], []).append({
                "filename": a["filename"], "orig_name": a["orig_name"] or a["filename"],
                "mime": a["mime"] or "", "size": a["size"] or 0,
                "preview": 1 if a["preview"] else 0, "created_at": a["created_at"], "created_by": a["created_by"] or "",
            })
    # [MEMO-URLS] v29 : liens attachés nichés par mémo — JAMAIS les dérivées `og_*`.
    urls_by_id = {}
    if memos:
        ph_u = ",".join("?" * len(memos))
        for u in db.execute(
            "SELECT memo_id, url, label, position, created_at, created_by "
            f"FROM memo_urls WHERE memo_id IN ({ph_u}) ORDER BY position, id", [m["id"] for m in memos]
        ).fetchall():
            urls_by_id.setdefault(u["memo_id"], []).append({
                "url": u["url"], "label": u["label"] or "", "position": u["position"] or 0,
                "created_at": u["created_at"] or "", "created_by": u["created_by"] or "",
            })
    out_memos = []
    for r in memos:
        d = _memo_dict(r)
        mid = d.pop("id", None)
        d.pop("urls", None)  # runtime-only ici : la liste exportée est reconstruite sans og_*
        d.pop("created_by_display", None)  # runtime-only, jamais exporté ; created_by (brut) reste
        d.pop("links", None)  # [MEMO-LINKS] runtime-only : les liens voyagent dans `memo_links` (uid)
        d.pop("end_time", None)  # [FESTIVAL-VOTE] non exporté (export reste v23, comme les voix)
        d.pop("perm_vote", None)  # [GUEST-ROLES] override d'atelier, jamais exporté (comme les voix)
        d.pop("perm_comment", None)
        _pid = d.pop("project_id", None)
        d["project"] = proj_names.get(_pid, "")
        d["project_uid"] = proj_uids.get(_pid, "")  # [PROJECT-NAME-PER-FOLDER] v25 (résolution uid-d'abord)
        d["attachments"] = att_by_id.get(mid, [])  # [ATTACHMENTS] v22
        d["urls"] = urls_by_id.get(mid, [])  # [MEMO-URLS] v29
        out_memos.append(d)
    # [FOLDER-ATTACHMENTS] v23 : pièces jointes de dossier nichées par projet (noms de fichiers
    # seuls, jamais le binaire — comme les mémos). Rattachées par NOM à l'import (comme le reste
    # d'un projet). Absent chez un importeur v1→v22 = aucune pièce jointe de dossier (compat).
    proj_att_by_id = {}
    if projects:
        ph_p = ",".join("?" * len(projects))
        for a in db.execute(
            "SELECT project_id, filename, orig_name, mime, size, preview, created_at, created_by "
            f"FROM attachments WHERE project_id IN ({ph_p}) ORDER BY id", [p["id"] for p in projects]
        ).fetchall():
            proj_att_by_id.setdefault(a["project_id"], []).append({
                "filename": a["filename"], "orig_name": a["orig_name"] or a["filename"],
                "mime": a["mime"] or "", "size": a["size"] or 0,
                "preview": 1 if a["preview"] else 0, "created_at": a["created_at"], "created_by": a["created_by"] or "",
            })
    out_projects = [
        {
            "name": r["name"],
            "position": r["position"],
            "color": r["color"],
            "tags": r["tags"],
            "emoji": r["emoji"],
            # [PROJECT-NAME-PER-FOLDER] v25 : uid (identité stable) + parent_uid (résolution par uid) ;
            # name/parent (nom) RESTENT émis (lisibilité + compat v1→v24, import tolérant).
            "uid": proj_uids.get(r["id"], ""),
            "parent_uid": proj_uids.get(r["parent_id"], "") if r["parent_id"] else "",
            "parent": proj_names.get(r["parent_id"], ""),
            "location": _parse_location(r["location"]),
            "description": _row_get(r, "description"),
            "marker_color": _row_get(r, "marker_color"),
            # [MAP-TIMELINE] v20 : valeur BRUTE non résolue (null = hérite).
            "is_trip": _row_get(r, "is_trip", None),
            # [GUEST-HOME] v26 : created_by du projet (dossier perso d'un invité = « Nom <email> »,
            # owner = ''). Sans lui, la dédup D1 et l'élévation par propriété seraient perdues après
            # restauration (re-approbation → espace dupliqué). Compat v1→v25 : absent → ''.
            "created_by": _row_get(r, "created_by", "") or "",
            "attachments": proj_att_by_id.get(r["id"], []),  # [FOLDER-ATTACHMENTS] v23
        }
        for r in projects
    ]
    history = db.execute(
        "SELECT memo_uid, content, project, done_at FROM memo_history "
        "ORDER BY done_at, id"
    ).fetchall()
    if subtree is not None:
        history = [r for r in history if r["memo_uid"] in memo_uids]
    priorities = db.execute(
        "SELECT id, name, color, position FROM priorities ORDER BY position, id"
    ).fetchall()
    comments = db.execute(
        "SELECT c.id, c.memo_uid, c.author, c.body, c.created_at, "
        "COALESCE(c.priority, 0) AS priority, p.created_at AS parent_created_at "
        "FROM memo_comments c LEFT JOIN memo_comments p ON p.id = c.parent_id "
        "WHERE c.memo_uid != '' AND COALESCE(c.deleted_at, '') = '' "
        "ORDER BY c.created_at, c.id"   # [COMMENTS-V2 addendum] tombales exclues
    ).fetchall()
    if subtree is not None:
        comments = [r for r in comments if r["memo_uid"] in memo_uids]
    # [COMMENT-REACTIONS] v21 : réactions brutes (voter comme created_by v19) nichées par commentaire.
    reacts_by_cid = {}
    for rr in db.execute("SELECT comment_id, emoji, voter, created_at FROM comment_reactions ORDER BY created_at, id").fetchall():
        reacts_by_cid.setdefault(rr["comment_id"], []).append(
            {"emoji": rr["emoji"], "voter": rr["voter"], "created_at": rr["created_at"]})
    out_comments = []
    for r in comments:
        d = dict(r)
        cid = d.pop("id", None)
        d["reactions"] = reacts_by_cid.get(cid, [])
        out_comments.append(d)
    # [MEMO-LINKS] v27 : liens entre mémos par UID (jamais d'id). Bornés aux mémos exportés
    # (sous-arbre [EXPORT-SUBTREE] inclus) et hors corbeille — un lien vers un mémo non exporté
    # est simplement omis (l'import est tolérant). Absent chez un importeur v1→v26 = aucun lien.
    memo_uid_by_id = {r["id"]: (_row_get(r, "uid", "") or "") for r in memos}
    out_memo_links = []
    if memo_uid_by_id:
        ph_l = ",".join("?" * len(memo_uid_by_id))
        ids_l = list(memo_uid_by_id.keys())
        for r in db.execute(
            f"SELECT * FROM memo_links WHERE src_memo_id IN ({ph_l}) AND dst_memo_id IN ({ph_l}) ORDER BY id",
            ids_l + ids_l,
        ).fetchall():
            su, du = memo_uid_by_id.get(r["src_memo_id"], ""), memo_uid_by_id.get(r["dst_memo_id"], "")
            if not su or not du:
                continue
            out_memo_links.append({
                "src_uid": su, "dst_uid": du,
                "created_at": r["created_at"], "created_by": r["created_by"] or "",
            })
    # [LINK-REFS] v28 : relations lien↔(mémo|dossier) par UID, jamais d'id — un id n'a aucun
    # sens dans une autre base. BORNÉES aux objets exportés (sous-arbre [EXPORT-SUBTREE] inclus) :
    # une relation vers un mémo ou un dossier hors périmètre est OMISE, sinon l'export porterait
    # un uid que rien, dans ce même fichier, ne permet de résoudre. Mémos en corbeille exclus
    # (ils ne sont pas exportés). Absent chez un importeur v1→v27 = aucune relation.
    link_uid_by_id = {r["id"]: (_row_get(r, "uid", "") or "") for r in links}
    out_link_refs = []
    if link_uid_by_id:
        ph_r = ",".join("?" * len(link_uid_by_id))
        for r in db.execute(
            f"SELECT * FROM link_refs WHERE link_id IN ({ph_r}) ORDER BY id",
            list(link_uid_by_id.keys()),
        ).fetchall():
            lu = link_uid_by_id.get(r["link_id"], "")
            tu = (memo_uid_by_id.get(r["target_id"], "") if r["kind"] == "memo"
                  else proj_uids.get(r["target_id"], "") if r["target_id"] in set(
                      p["id"] for p in projects) else "")
            if not lu or not tu:
                continue
            out_link_refs.append({
                "link_uid": lu, "kind": r["kind"], "target_uid": tu,
                "created_at": r["created_at"], "created_by": r["created_by"] or "",
            })
    result = {
        "version": int(APP_VERSION),  # [LINK-REFS] v28 (source unique = APP_VERSION)
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "categories": [dict(r) for r in categories],
        "projects": out_projects,
        "priorities": [dict(r) for r in priorities],
        "links": out_links,
        "memos": out_memos,
        "history": [dict(r) for r in history],
        "comments": out_comments,
        "memo_links": out_memo_links,  # [MEMO-LINKS] v27
        "link_refs": out_link_refs,  # [LINK-REFS] v28
    }
    # [REACTION-PALETTE] v21 : palette custom exportée avec les réglages (comme les priorités).
    # Émise SEULEMENT si l'owner a configuré une palette (clé présente) → un export par défaut
    # reste sans le champ, donc l'import v20/v21 sans palette = base par défaut, aucun crash.
    if db.execute("SELECT 1 FROM app_state WHERE key = 'reaction_emojis'").fetchone():
        result["reaction_emojis"] = _reaction_palette(db)
    return result


def _rotate_backups():
    cutoff = time.time() - BACKUP_KEEP_DAYS * 86400
    for name in os.listdir(BACKUP_DIR):
        p = os.path.join(BACKUP_DIR, name)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def _create_backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        data = _build_export(conn)
        day = date.today().isoformat()
        json_path = os.path.join(BACKUP_DIR, f"export-{day}.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        db_copy = os.path.join(BACKUP_DIR, f"dashboard-{day}.db")
        dest = sqlite3.connect(db_copy)
        with dest:
            conn.backup(dest)
        dest.close()
        _rotate_backups()
        return [os.path.basename(json_path), os.path.basename(db_copy)]
    finally:
        conn.close()


def _maybe_backup():
    day = date.today().isoformat()
    if not os.path.exists(os.path.join(BACKUP_DIR, f"export-{day}.json")):
        _create_backup()


def _purge_trash():
    # Purge définitive des mémos en corbeille depuis plus de BACKUP_KEEP_DAYS jours.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=BACKUP_KEEP_DAYS)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM memos WHERE COALESCE(deleted_at, '') != '' "
                "AND deleted_at < ?",
                (cutoff,),
            ).fetchall()
        ]
        for mid in ids:
            r = conn.execute("SELECT images FROM memos WHERE id = ?", (mid,)).fetchone()
            if r:
                _delete_image_files(r["images"])
                _forget_image_meta(conn, r["images"])  # [PHOTO-MAP]
            _image_trash_burn_memo(conn, mid)  # [IMAGE-TRASH] cascade (fichiers orphelins sinon)
            conn.execute("DELETE FROM memos WHERE id = ?", (mid,))
            _purge_shares_for(conn, "memo", mid)   # [CASCADE-SHARES] partages ET leurs invités
            conn.execute("DELETE FROM memo_comments WHERE memo_id = ?", (mid,))
            conn.execute("DELETE FROM memo_hearts WHERE memo_id = ?", (mid,))  # [FESTIVAL-VOTE]
            conn.execute("DELETE FROM memo_links WHERE src_memo_id = ? OR dst_memo_id = ?", (mid, mid))  # [MEMO-LINKS]
            conn.execute("DELETE FROM memo_urls WHERE memo_id = ?", (mid,))  # [MEMO-URLS] v29
        conn.commit()
    finally:
        conn.close()


def _purge_image_trash():
    # [IMAGE-TRASH] Purge définitive des images en corbeille depuis plus de IMAGE_TRASH_DAYS
    # jours (30 par défaut, distinct des 7 j des mémos). Même boucle quotidienne que _purge_trash.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=IMAGE_TRASH_DAYS)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        names = [
            r["filename"]
            for r in conn.execute(
                "SELECT filename FROM image_trash WHERE deleted_at < ?", (cutoff,)
            ).fetchall()
        ]
        if names:
            _image_trash_burn(conn, names)
            conn.commit()
    finally:
        conn.close()


def _backfill_image_meta():
    # [PHOTO-MAP] Remplit image_meta pour les images ajoutées AVANT la feature.
    # Idempotent : ne traite que les filenames absents de image_meta (skip le reste,
    # donc une 2e passe ne fait rien). Throttlé : ne dort 1.1 s qu'APRÈS une image
    # qui a réellement déclenché un appel réseau Nominatim (GPS non encore en cache),
    # pour ne pas marteler le géocodeur (~1 req/s). Daemon, connexion propre, n'ouvre
    # jamais le boot : un échec par image est silencieux.
    time.sleep(20)
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    except Exception:
        return
    try:
        known = {r["filename"] for r in conn.execute(
            "SELECT filename FROM image_meta"
        ).fetchall()}
        rows = conn.execute(
            "SELECT id, uid, images FROM memos WHERE COALESCE(deleted_at, '') = ''"
        ).fetchall()
        for r in rows:
            try:
                names = json.loads(r["images"] or "[]")
            except Exception:
                names = []
            for name in names:
                name = os.path.basename(str(name))
                if not name or name in known:
                    continue
                cache_size = len(_exif_geo_cache)
                _record_image_meta(conn, name, r["id"], r["uid"])
                conn.commit()
                known.add(name)
                # Géocode réseau réel = le cache a grandi → respecter le débit Nominatim.
                if len(_exif_geo_cache) > cache_size:
                    time.sleep(1.1)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _backfill_derived():
    # [IMAGE-THUMBS] Génère les dérivées t/s des images ajoutées AVANT la feature. Modèle de
    # _backfill_image_meta : daemon, connexion propre, idempotent (skip si les 2 dérivées existent
    # déjà OU inutiles = gif/petite), throttle CPU léger, jamais bloquant, un échec par image
    # silencieux. Log le nombre d'images traitées à la fin.
    if Image is None:
        return
    time.sleep(25)
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    except Exception:
        return
    done = 0
    try:
        os.makedirs(DERIVED_DIR, exist_ok=True)
        rows = conn.execute(
            "SELECT images FROM memos WHERE COALESCE(deleted_at, '') = ''"
        ).fetchall()
        seen = set()
        for r in rows:
            try:
                names = json.loads(r["images"] or "[]")
            except Exception:
                names = []
            for name in names:
                name = os.path.basename(str(name))
                if not name or name in seen or not SAFE_IMG_NAME.match(name):
                    continue
                seen.add(name)
                if name.rsplit(".", 1)[-1].lower() == "gif":
                    continue
                t_ok = os.path.isfile(os.path.join(DERIVED_DIR, _derived_name("t", name)))
                s_ok = os.path.isfile(os.path.join(DERIVED_DIR, _derived_name("s", name)))
                if t_ok and s_ok:
                    continue
                _gen_derived(name)
                done += 1
                time.sleep(0.05)  # throttle CPU léger, jamais bloquant
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    try:
        app.logger.info("[IMAGE-THUMBS] backfill dérivées : %d image(s) traitée(s)", done)
    except Exception:
        pass


def _backup_loop():
    time.sleep(15)
    while True:
        try:
            _maybe_backup()
        except Exception:
            pass
        try:
            _purge_trash()
        except Exception:
            pass
        try:
            _purge_image_trash()  # [IMAGE-TRASH] rétention propre (30 j), indépendante des mémos
        except Exception:
            pass
        try:
            _purge_api_audit()  # [DASH-API] audit > 90 j
        except Exception:
            pass
        try:
            _purge_notifications()  # [NOTIF-CENTER] lues > 90 j, non lues > 365 j
        except Exception:
            pass
        time.sleep(3600)


@app.route("/api/backups", methods=["GET"])
def list_backups():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    out = []
    for name in sorted(os.listdir(BACKUP_DIR), reverse=True):
        p = os.path.join(BACKUP_DIR, name)
        if os.path.isfile(p):
            out.append(
                {
                    "name": name,
                    "size": os.path.getsize(p),
                    "mtime": datetime.fromtimestamp(
                        os.path.getmtime(p), tz=timezone.utc
                    ).isoformat(),
                }
            )
    return jsonify({"backups": out, "keep_days": BACKUP_KEEP_DAYS})


@app.route("/api/backups", methods=["POST"])
def create_backup_now():
    return jsonify({"created": _create_backup()}), 201


def _memo_import_sig(content, title, done, due_date, due_time):
    """[IMPORT-PREVIEW] Signature de comparaison d'un mémo (indépendante de l'instance et de
    updated_at) : contenu visible. Deux mémos de même signature = « identiques » → skip."""
    return "\x01".join([
        (content or "").strip(),
        (title or "").strip(),
        "1" if done else "0",
        (due_date or "").strip(),
        (due_time or "").strip(),
    ])


def _import_dry_run(db, data):
    """[IMPORT-PREVIEW] Analyse LECTURE PURE d'un fichier d'import (aucune écriture, aucun
    bump _data_version) → rapport {projects (arbre), memos, bilan}. Statuts D2 :
    project new/merge (par nom) ; mémo new/skip/conflict(active|trashed) (par uid + signature)."""
    # [PROJECT-NAME-PER-FOLDER] v25 : merge/new résolu uid-d'abord (un projet renommé mais réimporté
    # par le même uid = merge, pas « new ») ; repli par nom (compat v1→v24, noms globalement uniques).
    existing_proj = {(r["name"] or "").strip().lower() for r in db.execute("SELECT name FROM projects").fetchall()}
    existing_uids = {(r["uid"] or "").strip() for r in db.execute("SELECT uid FROM projects WHERE COALESCE(uid,'') != ''").fetchall()}
    by_name = {}
    for p in (data.get("projects") or []):
        if not isinstance(p, dict):
            continue
        nm = (p.get("name") or "").strip()
        if not nm:
            continue
        puid = (p.get("uid") or "").strip()
        is_merge = (puid and puid in existing_uids) or nm.lower() in existing_proj
        by_name[nm] = {"name": nm, "parent": (p.get("parent") or "").strip(),
                       "status": "merge" if is_merge else "new", "children": []}
    roots = []
    for node in by_name.values():
        par = node["parent"]
        (by_name[par]["children"] if (par and par in by_name) else roots).append(node)
    def _clean(n):
        return {"name": n["name"], "status": n["status"], "children": [_clean(c) for c in n["children"]]}
    proj_tree = [_clean(r) for r in roots]
    proj_new = sum(1 for n in by_name.values() if n["status"] == "new")
    proj_merge = len(by_name) - proj_new

    memos_by_uid = {r["uid"]: r for r in db.execute("SELECT * FROM memos WHERE uid != ''").fetchall()}
    out_memos = []
    c_new = c_skip = c_active = c_trashed = 0
    for m in (data.get("memos") or []):
        if not isinstance(m, dict):
            continue
        content = (m.get("content") or "").strip()
        title = _clean_title(m.get("title"))
        if not content and not title:
            continue
        uid = (m.get("uid") or "").strip()
        row = memos_by_uid.get(uid) if uid else None
        entry = {"uid": uid, "title": title or _text_excerpt(content, 60),
                 "project_name": (m.get("project") or "").strip()}
        if not row:
            entry["status"] = "new"; c_new += 1
        elif (_row_get(row, "deleted_at") or "").strip():
            entry.update(status="conflict", conflict_kind="trashed",
                         updated_local=(row["updated_at"] or ""), updated_fichier=(m.get("updated_at") or ""))
            c_trashed += 1
        else:
            sig_f = _memo_import_sig(content, title, m.get("done"), (m.get("due_date") or "").strip(), m.get("due_time"))
            sig_d = _memo_import_sig(row["content"], _row_get(row, "title"), row["done"], row["due_date"], _row_get(row, "due_time"))
            if sig_f == sig_d:
                entry["status"] = "skip"; c_skip += 1
            else:
                entry.update(status="conflict", conflict_kind="active",
                             updated_local=(row["updated_at"] or ""), updated_fichier=(m.get("updated_at") or ""))
                c_active += 1
        out_memos.append(entry)
    return {
        "projects": proj_tree,
        "memos": out_memos,
        "bilan": {"projects_new": proj_new, "projects_merge": proj_merge, "memos_new": c_new,
                  "memos_skip": c_skip, "conflicts_active": c_active, "conflicts_trashed": c_trashed},
    }


@app.route("/api/import", methods=["POST"])
def import_links():
    data = request.get_json(silent=True) or {}
    links = data.get("links")
    memos = data.get("memos") or []
    categories = data.get("categories") or []
    if not isinstance(links, list) and not isinstance(memos, list):
        return jsonify({"error": "expected JSON with 'links' and/or 'memos' lists"}), 400
    links = links if isinstance(links, list) else []
    memos = memos if isinstance(memos, list) else []

    db = get_db()

    # [EXPORT-SUBTREE] Import CIBLÉ « Importer ici » : query param optionnel target_parent_id.
    # Ne s'applique qu'aux projets RACINE du fichier qui sont NOUVEAUX (nom inconnu) — invariant 2 :
    # l'import ajoute, il ne réorganise pas. Absent = comportement actuel exact.
    # Cible validée STRICTEMENT : projet existant ET pas lui-même un élément du fichier (anti-cycle).
    target_parent_id = None
    tp_raw = request.args.get("target_parent_id")
    if tp_raw not in (None, "", "0"):
        try:
            tp = int(tp_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "target_parent_id invalide"}), 400
        trow = db.execute("SELECT name FROM projects WHERE id = ?", (tp,)).fetchone()
        if not trow:
            return jsonify({"error": "dossier cible introuvable"}), 400
        file_names_lc = {
            (p.get("name") or "").strip().lower()
            for p in (data.get("projects") or []) if isinstance(p, dict)
        }
        if (trow["name"] or "").strip().lower() in file_names_lc:
            return jsonify({"error": "le dossier cible fait partie du fichier importé (cycle)"}), 400
        target_parent_id = tp

    # [IMPORT-PREVIEW] Dry-run : analyse LECTURE PURE (aucune écriture, pas de commit ni de bump
    # _data_version) → rapport. Retour AVANT toute écriture (ensure_category/project écrivent).
    if request.args.get("dry_run") in ("1", "true", "yes"):
        return jsonify(_import_dry_run(db, data))

    # [IMPORT-PREVIEW] Résolutions par uid : 'overwrite' | 'duplicate' | 'skip'. Absent = skip
    # (= comportement V20.12 : newer-wins par uid). Seul le flux « Importer ici » les envoie.
    res_map = data.get("resolutions") if isinstance(data.get("resolutions"), dict) else {}

    cat_ids = {}

    def ensure_category(name, color="", emoji=""):
        name = (name or "").strip()
        if not name:
            return None
        if name in cat_ids:
            return cat_ids[name]
        row = db.execute(
            "SELECT id, color, emoji FROM categories WHERE name = ?", (name,)
        ).fetchone()
        if row:
            cat_ids[name] = row["id"]
            if color and not (row["color"] or "").strip():
                db.execute(
                    "UPDATE categories SET color = ? WHERE id = ?", (color, row["id"])
                )
            if emoji and not (row["emoji"] or "").strip():
                db.execute(
                    "UPDATE categories SET emoji = ? WHERE id = ?",
                    (_clean_emoji(emoji), row["id"]),
                )
        else:
            max_pos = db.execute(
                "SELECT COALESCE(MAX(position), -1) FROM categories"
            ).fetchone()[0]
            cur = db.execute(
                "INSERT INTO categories (name, position, color, emoji) VALUES (?, ?, ?, ?)",
                (name, max_pos + 1, color or "", _clean_emoji(emoji)),
            )
            cat_ids[name] = cur.lastrowid
        return cat_ids[name]

    for cat in categories:
        if isinstance(cat, dict):
            ensure_category(
                cat.get("name"),
                (cat.get("color") or "").strip(),
                cat.get("emoji") or "",
            )
        else:
            ensure_category(cat)

    # [PROJECT-NAME-PER-FOLDER] v25 : résolution des projets UID-D'ABORD puis par (nom, parent).
    # Le nom n'est plus une clef fiable dès qu'un homonyme existe → c'est l'uid qui porte le match
    # (invariant 3). Compat v1→v24 : sans uid, résolution (nom, parent) = par CHEMIN, plus jamais
    # à plat (les vieux exports avaient des noms globalement uniques → chemin toujours résolvable).
    proj_ids = {}          # nom -> id local (dernier gagne ; fallback mémos/pièces jointes + vieux exports)
    proj_by_uid = {}       # uid FICHIER -> id local (résolution uid-d'abord)
    new_projects = set()   # [EXPORT-SUBTREE] noms CRÉÉS par cet import (racines ciblables)

    # Entrées projet du fichier (on tolère les entrées « chaîne nue » des très vieux exports).
    file_projects = []
    for p in (data.get("projects") or []):
        if isinstance(p, dict) and (p.get("name") or "").strip():
            file_projects.append(p)
        elif not isinstance(p, dict) and (str(p) or "").strip():
            file_projects.append({"name": str(p).strip()})
    file_uid_entries = {(e.get("uid") or "").strip() for e in file_projects if (e.get("uid") or "").strip()}
    file_names_all = {(e.get("name") or "").strip() for e in file_projects}

    def _enrich_project(pid, e):
        """Enrichit les champs VIDES d'un projet existant (non destructif, invariant 2)."""
        row = db.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if not row:
            return
        color = (e.get("color") or "").strip()
        if color and not (row["color"] or "").strip():
            db.execute("UPDATE projects SET color = ? WHERE id = ?", (color, pid))
        tags = e.get("tags") or ""
        if tags and not (row["tags"] or "").strip():
            db.execute("UPDATE projects SET tags = ? WHERE id = ?", (_normalize_tags(tags), pid))
        emoji = e.get("emoji") or ""
        if emoji and not (row["emoji"] or "").strip():
            db.execute("UPDATE projects SET emoji = ? WHERE id = ?", (_clean_emoji(emoji), pid))
        location = e.get("location")
        if location and not (row["location"] or "").strip():
            db.execute("UPDATE projects SET location = ? WHERE id = ?", (_clean_location(location), pid))
        description = e.get("description") or ""
        if description and not (_row_get(row, "description") or "").strip():
            db.execute("UPDATE projects SET description = ? WHERE id = ?", (_clean_description(description), pid))
        marker = e.get("marker_color") or ""
        if marker and not (_row_get(row, "marker_color") or "").strip():
            db.execute("UPDATE projects SET marker_color = ? WHERE id = ?", (_clean_hex_color(marker, ""), pid))
        # [MAP-TIMELINE] v20 : upsert non destructif — n'enrichit que si l'existant n'a PAS tranché (NULL).
        it = _clean_is_trip(e.get("is_trip"))
        if it is not None and _row_get(row, "is_trip", None) is None:
            db.execute("UPDATE projects SET is_trip = ? WHERE id = ?", (it, pid))
        # [GUEST-HOME] v26 : created_by enrichi seulement si VIDE (non destructif). Restaure la
        # propriété d'un dossier perso après import sur base neuve → la ré-approbation raccroche.
        cby = (e.get("created_by") or "").strip()
        if cby and not (_row_get(row, "created_by", "") or "").strip():
            db.execute("UPDATE projects SET created_by = ? WHERE id = ?", (cby, pid))

    def _ensure_project_entry(e, parent_local):
        """Résout/crée UN projet du fichier, son parent DÉJÀ résolu (parent_local, None = racine).
        1) par uid (nom différent = RENOMMÉ, newer-wins) ; 2) par (nom, parent) ; 3) création."""
        name = (e.get("name") or "").strip()
        uid = (e.get("uid") or "").strip()
        if uid:  # 1) identité stable — l'uid porte le match, plus de doublon (invariant 3)
            row = db.execute("SELECT * FROM projects WHERE uid = ?", (uid,)).fetchone()
            if row:
                local = row["id"]
                # Le nom local n'est PAS écrasé (invariant 2 : les projets n'ont pas d'updated_at,
                # donc « newer-wins » est indécidable → on ne détruit jamais un renommage local).
                _enrich_project(local, e)  # enrichit seulement les champs VIDES
                proj_by_uid[uid] = local
                proj_ids[row["name"]] = local
                return local
        # 2) par (nom, parent) résolu — vieux exports (noms uniques) ET 1re adoption d'un projet uid.
        row = db.execute(
            "SELECT id FROM projects WHERE name = ? AND COALESCE(parent_id, 0) = COALESCE(?, 0)",
            (name, parent_local),
        ).fetchone()
        if row:
            local = row["id"]
            _enrich_project(local, e)
            if uid:
                proj_by_uid[uid] = local  # mappe l'uid FICHIER ; l'uid LOCAL reste inchangé (invariant 3)
            proj_ids[name] = local
            return local
        # 3) création (uid conservé si fourni, sinon généré) — parent déjà résolu → pas de collision racine.
        new_uid = uid or str(uuid.uuid4())
        max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0]
        cur = db.execute(
            "INSERT INTO projects (name, color, position, tags, emoji, location, description, marker_color, is_trip, parent_id, uid, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, (e.get("color") or "").strip(), max_pos + 1, _normalize_tags(e.get("tags") or ""),
             _clean_emoji(e.get("emoji")), _clean_location(e.get("location")), _clean_description(e.get("description") or ""),
             _clean_hex_color(e.get("marker_color") or "", ""), _clean_is_trip(e.get("is_trip")), parent_local, new_uid,
             (e.get("created_by") or "").strip()),  # [GUEST-HOME] v26 (absent v1→v25 → '')
        )
        local = cur.lastrowid
        proj_by_uid[new_uid] = local
        proj_ids[name] = local
        new_projects.add(name)
        return local

    def _resolve_parent_local(e):
        """(parent_local, defer). defer=True → le parent est un projet du fichier pas encore résolu."""
        puid = (e.get("parent_uid") or "").strip()
        pname = (e.get("parent") or "").strip()
        if puid:
            if puid in proj_by_uid:
                return proj_by_uid[puid], False
            if puid in file_uid_entries:
                return None, True  # parent (uid) dans le fichier, pas encore résolu → différer
            row = db.execute("SELECT id FROM projects WHERE uid = ?", (puid,)).fetchone()
            return (row["id"] if row else None), False  # hors fichier → existant, sinon racine
        if pname:
            if pname in proj_ids:
                return proj_ids[pname], False
            if pname in file_names_all:
                return None, True  # parent (nom) dans le fichier, pas encore résolu → différer
            row = db.execute("SELECT id FROM projects WHERE name = ? ORDER BY id LIMIT 1", (pname,)).fetchone()
            return (row["id"] if row else None), False
        return None, False  # pas de parent → racine

    # Résolution en ordre topologique (le fichier peut lister un enfant avant son parent).
    entry_local = {}  # index d'entrée -> id local (pour les pièces jointes de dossier)
    pending = list(enumerate(file_projects))
    guard = 0
    while pending:
        guard += 1
        progressed = False
        still = []
        for idx, e in pending:
            pl, defer = _resolve_parent_local(e)
            if defer:
                still.append((idx, e))
                continue
            entry_local[idx] = _ensure_project_entry(e, pl)
            progressed = True
        pending = still
        if not progressed or guard > len(file_projects) + 2:
            # cycle résiduel / parent introuvable → rattacher à la racine (déterministe, jamais d'erreur).
            for idx, e in pending:
                entry_local[idx] = _ensure_project_entry(e, None)
            break

    # [EXPORT-SUBTREE] « Importer ici » : rattache les RACINES NOUVELLES du fichier (parent hors
    # fichier) au dossier cible. N'affecte QUE les projets créés par cet import (jamais un existant
    # → invariant 2) ; « racine nouvelle » évaluée par uid-puis-chemin ([V20.12.53] mis à jour v25).
    if target_parent_id is not None:
        for idx, e in enumerate(file_projects):
            name = (e.get("name") or "").strip()
            if name not in new_projects:
                continue  # projet existant → jamais déplacé
            puid = (e.get("parent_uid") or "").strip()
            pname = (e.get("parent") or "").strip()
            has_parent_in_file = (puid and puid in file_uid_entries) or (not puid and bool(pname) and pname in file_names_all)
            if has_parent_in_file:
                continue  # a un parent DANS le fichier → sous-dossier, pas une racine
            child_id = entry_local.get(idx)
            if not child_id:
                continue
            resolved, err = _resolve_parent(db, child_id, target_parent_id)
            if err or _sibling_name_taken(db, name, resolved, exclude_id=child_id):
                continue  # collision au dossier cible → laisser à la racine (tolérant, jamais de 409)
            db.execute("UPDATE projects SET parent_id = ? WHERE id = ?", (resolved, child_id))

    def _resolve_memo_project(m):
        """[PROJECT-NAME-PER-FOLDER] v25 : projet d'un mémo, uid-d'abord puis par nom. Nom inconnu
        (mémo référençant un projet absent de projects[]) → création à la racine (comportement
        d'ensure_project préservé)."""
        pu = (m.get("project_uid") or "").strip()
        if pu:
            if pu in proj_by_uid:
                return proj_by_uid[pu]
            row = db.execute("SELECT id FROM projects WHERE uid = ?", (pu,)).fetchone()
            if row:
                return row["id"]
        name = (m.get("project") or "").strip()
        if not name:
            return None
        if name in proj_ids:
            return proj_ids[name]
        row = db.execute("SELECT id FROM projects WHERE name = ? ORDER BY id LIMIT 1", (name,)).fetchone()
        if row:
            return row["id"]
        return _ensure_project_entry({"name": name}, None)

    # [FOLDER-ATTACHMENTS] v23 : pièces jointes de dossier (par index d'entrée → id résolu, robuste
    # aux homonymes v25). Rattachées comme le reste du projet.
    _now_pa = datetime.now(timezone.utc).isoformat()
    for idx, proj in enumerate(file_projects):
        pid = entry_local.get(idx)
        if pid:
            _import_project_attachments(db, pid, proj.get("attachments"), _now_pa)

    prio_map = {}
    for pr in data.get("priorities") or []:
        if not isinstance(pr, dict):
            continue
        pr_name = (pr.get("name") or "").strip()
        if not pr_name:
            continue
        row = db.execute(
            "SELECT id FROM priorities WHERE name = ?", (pr_name,)
        ).fetchone()
        if row:
            local_id = row["id"]
        else:
            max_pos = db.execute(
                "SELECT COALESCE(MAX(position), -1) FROM priorities"
            ).fetchone()[0]
            cur = db.execute(
                "INSERT INTO priorities (name, color, position) VALUES (?, ?, ?)",
                (pr_name, (pr.get("color") or "").strip(), max_pos + 1),
            )
            local_id = cur.lastrowid
        try:
            prio_map[int(pr.get("id"))] = local_id
        except (TypeError, ValueError):
            pass

    # [REACTION-PALETTE] Restaure la palette custom SI le fichier en fournit une ET qu'aucune
    # config locale n'existe (non destructif : ne clobbe jamais la palette courante de l'owner).
    # Fichier v20/v21 sans le champ = base par défaut, aucun crash. Chaque emoji re-validé.
    rp = data.get("reaction_emojis")
    if isinstance(rp, list) and db.execute(
        "SELECT 1 FROM app_state WHERE key = 'reaction_emojis'"
    ).fetchone() is None:
        cleaned = []
        for e in rp:
            c = _clean_reaction_emoji(e)
            if c and c not in cleaned:
                cleaned.append(c)
        if cleaned:
            _set_state(db, "reaction_emojis", json.dumps(cleaned, ensure_ascii=False))

    def map_priority(value):
        try:
            p = int(value or 0)
        except (TypeError, ValueError):
            return 0
        if p <= 0:
            return 0
        return _valid_priority(db, prio_map.get(p, p))

    now = datetime.now(timezone.utc).isoformat()

    existing_links = {
        (
            (r["name"] or "").strip().lower(),
            r["url_public"] or "",
            r["url_local"] or "",
        ): r
        for r in db.execute("SELECT * FROM links").fetchall()
    }
    links_by_uid = {
        r["uid"]: r
        for r in db.execute("SELECT * FROM links WHERE uid != ''").fetchall()
    }
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM links").fetchone()[0]
    imported_links = updated_links = skipped_links = 0
    for link in links:
        name = (link.get("name") or "").strip()
        if not name:
            continue
        url_public = _normalize_url(link.get("url_public", ""))
        url_local = _normalize_url(link.get("url_local", ""))
        uid = (link.get("uid") or "").strip()

        if uid and uid in links_by_uid:
            existing = links_by_uid[uid]
            incoming_date = link.get("updated_at") or ""
            if incoming_date and incoming_date > (existing["updated_at"] or ""):
                db.execute(
                    "UPDATE links SET name=?, descr=?, url_public=?, url_local=?, memo=?, "
                    "category_id=?, tags=?, updated_at=? WHERE id=?",
                    (
                        name,
                        link.get("descr", existing["descr"]),
                        url_public,
                        url_local,
                        link.get("memo", existing["memo"]),
                        ensure_category(link.get("category", "")),
                        _normalize_tags(link.get("tags", existing["tags"])),
                        incoming_date,
                        existing["id"],
                    ),
                )
                _favicon_cache.pop(existing["id"], None)
                updated_links += 1
            else:
                skipped_links += 1
            continue

        key = (name.lower(), url_public, url_local)
        if key in existing_links:
            existing = existing_links[key]
            if existing is not None:
                updates = {}
                if not (existing["descr"] or "").strip() and (link.get("descr") or "").strip():
                    updates["descr"] = link["descr"]
                if not (existing["memo"] or "").strip() and (link.get("memo") or "").strip():
                    updates["memo"] = link["memo"]
                if existing["category_id"] is None and (link.get("category") or "").strip():
                    updates["category_id"] = ensure_category(link["category"])
                if not (existing["tags"] or "").strip() and (link.get("tags") or "").strip():
                    updates["tags"] = _normalize_tags(link["tags"])
                if updates:
                    updates["updated_at"] = now
                    set_clause = ", ".join(f"{k} = ?" for k in updates)
                    db.execute(
                        f"UPDATE links SET {set_clause} WHERE id = ?",
                        (*updates.values(), existing["id"]),
                    )
                    updated_links += 1
                    continue
            skipped_links += 1
            continue
        existing_links[key] = None
        max_pos += 1
        new_uid = uid or str(uuid.uuid4())
        db.execute(
            "INSERT INTO links (name, descr, url_public, url_local, memo, position, "
            "category_id, uid, created_at, updated_at, tags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                link.get("descr", ""),
                url_public,
                url_local,
                link.get("memo", ""),
                max_pos,
                ensure_category(link.get("category", "")),
                new_uid,
                link.get("created_at") or now,
                link.get("updated_at") or now,
                _normalize_tags(link.get("tags", "")),
            ),
        )
        links_by_uid[new_uid] = db.execute(
            "SELECT * FROM links WHERE uid = ?", (new_uid,)
        ).fetchone()
        imported_links += 1

    existing_memos = set()
    for r in db.execute("SELECT content, title FROM memos").fetchall():
        c = (r["content"] or "").strip()
        existing_memos.add(c if c else "\x00title:" + (_row_get(r, "title") or "").strip())
    memos_by_uid = {
        r["uid"]: r
        for r in db.execute("SELECT * FROM memos WHERE uid != ''").fetchall()
    }
    max_mpos = db.execute("SELECT COALESCE(MAX(position), -1) FROM memos").fetchone()[0]
    imported_memos = updated_memos = skipped_memos = 0
    imported_memo_urls = 0  # [MEMO-URLS] v29
    for memo in memos:
        if isinstance(memo, dict):
            content = (memo.get("content") or "").strip()
            uid = (memo.get("uid") or "").strip()
            created = memo.get("created_at") or now
            updated = memo.get("updated_at") or ""
            done = 1 if memo.get("done") else 0
            due_date = (memo.get("due_date") or "").strip()
            priority = map_priority(memo.get("priority"))
            subtasks = _subtasks_json(memo.get("subtasks"))
            project_id = _resolve_memo_project(memo)  # [PROJECT-NAME-PER-FOLDER] v25 : uid-d'abord
            images = _images_json(memo.get("images"), check_files=True)
            recurrence = _valid_recurrence(memo.get("recurrence"))
            memo_emoji = _clean_emoji(memo.get("emoji"))
            memo_location = _clean_location(memo.get("location"))
            title = _clean_title(memo.get("title"))
            assignees = _assignees_json(memo.get("assignees"))
            memo_marker = _clean_hex_color(memo.get("marker_color"), "")
            memo_groups = _map_groups_json(memo.get("map_groups"))
            memo_time = _clean_due_time(memo.get("due_time")) if due_date else ""
            # [FESTIVAL-VOTE] end_time accepté EN ENTRÉE d'import (jamais réémis à l'export →
            # sortie toujours v23). Dépend de la date ET de l'heure de début.
            memo_end = _clean_due_time(memo.get("end_time")) if (due_date and memo_time) else ""
            # [MEMO-DATE-RANGE] v24 : date de fin. Import TOLÉRANT (jamais de 400 — invariant 2) :
            # une fin invalide (sans date, < début, ou avec récurrence) est simplement ignorée.
            memo_due_end = _clean_due_end(memo.get("due_end")) if due_date else ""
            if memo_due_end and (memo_due_end < due_date or recurrence):
                memo_due_end = ""
            memo_created_by = str(memo.get("created_by") or "").strip()[:200]
            # [DASH-API] v30 : provenance. Absente (v1→v29) ou inconnue → '' (= UI). Jamais de 400.
            memo_source = str(memo.get("source") or "").strip()
            if memo_source not in API_SOURCES:
                memo_source = ""
        else:
            content = str(memo).strip()
            uid = ""
            created = now
            updated = ""
            done = 0
            due_date = ""
            priority = 0
            subtasks = "[]"
            project_id = None
            images = "[]"
            recurrence = ""
            memo_emoji = ""
            memo_location = ""
            title = ""
            assignees = "[]"
            memo_marker = ""
            memo_groups = "[]"
            memo_time = ""
            memo_end = ""  # [FESTIVAL-VOTE]
            memo_due_end = ""  # [MEMO-DATE-RANGE]
            memo_created_by = ""
            memo_source = ""
        if not content and not title:
            continue

        res = str(res_map.get(uid) or "").strip().lower() if uid else ""
        # [IMPORT-SKIP-FIX] « Ignorer » ignore. L'écran « Importer ici » propose Écraser /
        # Dupliquer / Ignorer conflit par conflit ; `skip` est donc un choix EXPLICITE de
        # l'utilisateur, pas une absence de choix (celle-là n'envoie rien et garde le
        # newer-wins par défaut, juste en dessous). Sans ce court-circuit, un fichier plus
        # récent écrasait le mémo qu'on venait de demander de laisser tranquille — le code
        # contredisait le bouton. On sort AVANT le bloc de conflit, ce qui couvre aussi un
        # `skip` posé sur un uid non conflictuel : ignorer, c'est ne rien importer du tout
        # pour ce mémo (pièces jointes comprises).
        if res == "skip":
            skipped_memos += 1
            continue
        # [IMPORT-PREVIEW] 'duplicate' → ne touche pas l'existant, tombe vers l'INSERT (uid neuf).
        if uid and uid in memos_by_uid and res != "duplicate":
            existing = memos_by_uid[uid]
            merged_images = images if images != "[]" else (existing["images"] or "[]")
            merged_marker = memo_marker or _row_get(existing, "marker_color")
            merged_time = memo_time or _row_get(existing, "due_time")
            if not due_date:
                merged_time = ""
            # [FESTIVAL-VOTE] fin : upsert non destructif (une fin présente n'est jamais
            # écrasée par une absente) ; vidée si pas d'heure de début.
            merged_end = memo_end or _row_get(existing, "end_time")
            if not merged_time:
                merged_end = ""
            # [MEMO-DATE-RANGE] fin de plage : upsert non destructif (fin présente jamais écrasée
            # par une absente) ; vidée si pas de date, < date, ou récurrence présente.
            merged_due_end = memo_due_end or _clean_due_end(_row_get(existing, "due_end"))
            if not due_date or (merged_due_end and merged_due_end < due_date) or recurrence:
                merged_due_end = ""
            merged_created_by = memo_created_by or _row_get(existing, "created_by")
            merged_source = memo_source or _row_get(existing, "source")  # [DASH-API] v30 : jamais effacée par du vide
            if res == "overwrite":
                # [IMPORT-PREVIEW] Écraser/Restaurer : force la mise à jour, restaure si en corbeille
                # (deleted_at=''), rattache au projet visé par l'import (project_id résolu du fichier).
                db.execute(
                    "UPDATE memos SET content=?, done=?, due_date=?, due_time=?, end_time=?, due_end=?, priority=?, "
                    "subtasks=?, project_id=?, images=?, recurrence=?, emoji=?, location=?, "
                    "title=?, assignees=?, marker_color=?, map_groups=?, created_by=?, source=?, deleted_at='', updated_at=? WHERE id=?",
                    (content, done, due_date, merged_time, merged_end, merged_due_end, priority, subtasks, project_id, merged_images, recurrence, memo_emoji, memo_location, title, assignees, merged_marker, memo_groups, merged_created_by, merged_source, (updated or now), existing["id"]),
                )
                updated_memos += 1
            elif updated and updated > (existing["updated_at"] or ""):
                db.execute(
                    "UPDATE memos SET content=?, done=?, due_date=?, due_time=?, end_time=?, due_end=?, priority=?, "
                    "subtasks=?, project_id=?, images=?, recurrence=?, emoji=?, location=?, "
                    "title=?, assignees=?, marker_color=?, map_groups=?, created_by=?, source=?, updated_at=? WHERE id=?",
                    (content, done, due_date, merged_time, merged_end, merged_due_end, priority, subtasks, project_id, merged_images, recurrence, memo_emoji, memo_location, title, assignees, merged_marker, memo_groups, merged_created_by, merged_source, updated, existing["id"]),
                )
                updated_memos += 1
            else:
                skipped_memos += 1
            _import_memo_attachments(db, existing["id"], uid, memo.get("attachments"), now)  # [ATTACHMENTS] v22
            imported_memo_urls += _import_memo_urls(db, existing["id"], uid, memo.get("urls"), now)  # [MEMO-URLS] v29
            continue

        # INSERT (mémo nouveau OU 'duplicate' explicite). Le dédup par contenu est court-circuité
        # pour une duplication demandée (on VEUT une copie), et l'uid est régénéré.
        # [IMPORT-CONTENT-DEDUP-FIX] ...et il ne s'applique QU'AUX MÉMOS SANS UID.
        # Ce garde-fou date d'avant les uid (v1 : des chaînes de texte, rien pour les distinguer) ;
        # le contenu était alors la seule identité disponible. Depuis, l'uid est l'identité — et
        # deux mémos distincts partagent LÉGITIMEMENT un texte : « J3 matin. », une réservation
        # recopiée d'un ancien voyage. Un mémo porteur d'un uid qui n'a pas été retrouvé plus haut
        # est donc un mémo NOUVEAU, point : l'insérer est la seule réponse juste.
        # Le défaut était silencieux et coûteux — 12 mémos sur 51 disparus à l'import d'un export
        # de « Voyage Japon » (diagnostic Cowork) : les vols et hôtels entraient en collision avec
        # un ancien voyage de démo, et Ueno/Akihabara l'un avec l'autre — donc perdus même sur une
        # base vierge. `skipped_memos` comptait ces pertes comme des doublons évités.
        # Les imports legacy sans uid gardent leur anti-doublon par contenu, inchangé.
        if res != "duplicate" and not uid:
            dedup_key = content if content else "\x00title:" + title
            if dedup_key in existing_memos:
                skipped_memos += 1
                continue
            existing_memos.add(dedup_key)
        max_mpos += 1
        new_uid = str(uuid.uuid4()) if res == "duplicate" else (uid or str(uuid.uuid4()))
        db.execute(
            "INSERT INTO memos (content, position, created_at, uid, updated_at, "
            "done, due_date, due_time, end_time, due_end, priority, subtasks, project_id, images, recurrence, emoji, location, "
            "title, assignees, marker_color, map_groups, created_by, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (content, max_mpos, created, new_uid, updated or created, done, due_date, memo_time, memo_end, memo_due_end, priority, subtasks, project_id, images, recurrence, memo_emoji, memo_location, title, assignees, memo_marker, memo_groups, memo_created_by, memo_source),
        )
        memos_by_uid[new_uid] = db.execute(
            "SELECT * FROM memos WHERE uid = ?", (new_uid,)
        ).fetchone()
        # [IMPORT-CONTENT-DEDUP-FIX] `memo` peut être une simple CHAÎNE (export v1 : `memos` est
        # une liste de textes). Appeler `.get()` dessus levait une AttributeError non rattrapée →
        # **500 sur tout import v1 comportant un mémo au contenu neuf**, c'est-à-dire sur la
        # compat ascendante que l'invariant 1 promet depuis toujours. Défaut ANTÉRIEUR à ce lot,
        # trouvé en écrivant les tests : la branche legacy n'était couverte nulle part.
        _import_memo_attachments(
            db, memos_by_uid[new_uid]["id"], new_uid,
            memo.get("attachments") if isinstance(memo, dict) else None, now,   # [ATTACHMENTS] v22
        )
        imported_memo_urls += _import_memo_urls(  # [MEMO-URLS] v29
            db, memos_by_uid[new_uid]["id"], new_uid,
            memo.get("urls") if isinstance(memo, dict) else None, now,
        )
        imported_memos += 1

    existing_hist = {
        (r["memo_uid"], r["done_at"])
        for r in db.execute("SELECT memo_uid, done_at FROM memo_history").fetchall()
    }
    imported_history = 0
    for h in data.get("history") or []:
        if not isinstance(h, dict):
            continue
        h_content = (h.get("content") or "").strip()
        h_done_at = (h.get("done_at") or "").strip()
        if not h_content or not h_done_at:
            continue
        key = ((h.get("memo_uid") or "").strip(), h_done_at)
        if key in existing_hist:
            continue
        db.execute(
            "INSERT INTO memo_history (memo_uid, content, project, done_at) "
            "VALUES (?, ?, ?, ?)",
            (key[0], h_content, (h.get("project") or "").strip(), h_done_at),
        )
        existing_hist.add(key)
        imported_history += 1

    existing_comments = set()
    comment_id_by_key = {}
    for r in db.execute(
        "SELECT id, memo_uid, created_at, author FROM memo_comments"
    ).fetchall():
        existing_comments.add((r["memo_uid"], r["created_at"], r["author"]))
        comment_id_by_key[(r["memo_uid"], r["created_at"])] = r["id"]
    imported_comments = 0
    for c in data.get("comments") or []:
        if not isinstance(c, dict):
            continue
        c_uid = (c.get("memo_uid") or "").strip()
        c_body = _clean_comment_body(c.get("body"))
        c_at = (c.get("created_at") or "").strip()
        c_author = str(c.get("author") or "moi").strip()[:140] or "moi"
        if not c_uid or not c_body or not c_at:
            continue
        memo_row = memos_by_uid.get(c_uid)
        if not memo_row:
            continue
        key = (c_uid, c_at, c_author)
        if key in existing_comments:
            cid = comment_id_by_key.get((c_uid, c_at))
        else:
            c_prio = _valid_comment_priority(db, c.get("priority"))
            parent_at = (c.get("parent_created_at") or "").strip()
            parent_id = comment_id_by_key.get((c_uid, parent_at)) if parent_at else None
            cur = db.execute(
                "INSERT INTO memo_comments (memo_id, memo_uid, author, share_id, body, created_at, parent_id, priority) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
                (memo_row["id"], c_uid, c_author, c_body, c_at, parent_id, c_prio),
            )
            existing_comments.add(key)
            cid = cur.lastrowid
            comment_id_by_key[(c_uid, c_at)] = cid
            imported_comments += 1
        # [COMMENT-REACTIONS] v21 : additif non destructif — AJOUTE les réactions manquantes
        # (dédup par UNIQUE(comment_id, emoji, voter)), emoji hors palette ignoré. Compat v1→v20 :
        # champ absent = aucune réaction. Voter brut (comme created_by v19).
        if cid is not None:
            for rr in (c.get("reactions") or []):
                if not isinstance(rr, dict):
                    continue
                # Validation de FORMAT (pas de palette) : un import est non destructif et
                # additif — on préserve les réactions historiques, même sur un emoji retiré
                # de la palette courante (invariant 2). Seule la garbage (texte/HTML) est rejetée.
                r_emoji = _clean_reaction_emoji(rr.get("emoji"))
                if not r_emoji:
                    continue
                r_voter = str(rr.get("voter") or "").strip()[:200]
                r_at = (rr.get("created_at") or "").strip() or now
                db.execute(
                    "INSERT OR IGNORE INTO comment_reactions (comment_id, emoji, voter, created_at) VALUES (?, ?, ?, ?)",
                    (cid, r_emoji, r_voter, r_at),
                )

    # [MEMO-LINKS] v27 : liens entre mémos, résolus UID-D'ABORD (les deux mémos par uid ;
    # sinon lien IGNORÉ — tolérant, jamais de 400). Dédup par paire NON ORDONNÉE (index unique
    # + garde applicative) → ré-import v27 = 0 doublon. ADDITIF NON DESTRUCTIF : on n'enlève
    # jamais un lien local. Absent (v1→v26) = aucun lien = rendu identique (invariant 2).
    imported_memo_links = 0
    for ml in data.get("memo_links") or []:
        if not isinstance(ml, dict):
            continue
        src_row = memos_by_uid.get((ml.get("src_uid") or "").strip())
        dst_row = memos_by_uid.get((ml.get("dst_uid") or "").strip())
        if not src_row or not dst_row or src_row["id"] == dst_row["id"]:
            continue
        if _link_pair_exists(db, src_row["id"], dst_row["id"]):
            continue
        db.execute(
            "INSERT OR IGNORE INTO memo_links (src_memo_id, dst_memo_id, created_at, created_by) "
            "VALUES (?, ?, ?, ?)",
            (
                src_row["id"], dst_row["id"],
                (ml.get("created_at") or "").strip() or now,
                str(ml.get("created_by") or "")[:200],
            ),
        )
        imported_memo_links += 1

    # [LINK-REFS] v28 : relations lien↔(mémo|dossier), résolues UID-D'ABORD et TOLÉRANTES —
    # un uid inconnu (export partiel, sous-arbre) fait IGNORER la relation, jamais un 400.
    # `INSERT OR IGNORE` sur la clé unique → ré-import v28 = 0 doublon. ADDITIF NON DESTRUCTIF :
    # une relation locale n'est jamais retirée. Absent (v1→v27) = aucune relation (invariant 2).
    imported_link_refs = 0
    if data.get("link_refs"):
        liens_par_uid = {
            r["uid"]: r["id"] for r in db.execute(
                "SELECT id, uid FROM links WHERE COALESCE(uid, '') <> ''").fetchall()
        }
        proj_par_uid = {
            r["uid"]: r["id"] for r in db.execute(
                "SELECT id, uid FROM projects WHERE COALESCE(uid, '') <> ''").fetchall()
        }
        for lr in data["link_refs"]:
            if not isinstance(lr, dict):
                continue
            kind = (lr.get("kind") or "").strip()
            if kind not in ("memo", "project"):
                continue
            lid = liens_par_uid.get((lr.get("link_uid") or "").strip())
            tu = (lr.get("target_uid") or "").strip()
            if kind == "memo":
                row = memos_by_uid.get(tu)
                tid = row["id"] if row else None
            else:
                tid = proj_par_uid.get(tu)
            if not lid or not tid:
                continue
            cur = db.execute(
                "INSERT OR IGNORE INTO link_refs (link_id, kind, target_id, created_at, created_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (lid, kind, tid, (lr.get("created_at") or "").strip() or now,
                 str(lr.get("created_by") or "")[:200]),
            )
            if cur.rowcount:
                imported_link_refs += 1

    db.commit()
    return jsonify(
        {
            "imported": imported_links,
            "updated": updated_links,
            "skipped": skipped_links,
            "imported_memos": imported_memos,
            "updated_memos": updated_memos,
            "skipped_memos": skipped_memos,
            "imported_history": imported_history,
            "imported_comments": imported_comments,
            "imported_memo_links": imported_memo_links,  # [MEMO-LINKS] v27
            "imported_link_refs": imported_link_refs,  # [LINK-REFS] v28
            "imported_memo_urls": imported_memo_urls,  # [MEMO-URLS] v29
        }
    )


# ═══════════════════════════ [NOTIF-CENTER] centre de notifications, owner ET invités ═══════════════════════════
# Doctrine : une ligne est ÉCRITE au moment de l'événement (fan-out par destinataire) — jamais un flux
# recalculé à la volée — c'est la seule façon d'avoir un « non lu » PAR PERSONNE et des compteurs justes.
# Table volatile, HORS export (comme `activity_seen_at`). Deux niveaux : `me` (« pour moi », compte dans le
# badge) et `activity` (onglet discret, ne compte pas). Invariant 5 : un invité ne reçoit que ce qui vient
# de SON partage, et les routes invité filtrent `recipient` ET `share_id` (double ceinture).
NOTIF_KEEP_DAYS = (90, 365)        # (lues, non lues) — purge quotidienne
NOTIF_EXCERPT_MAX = 240
NOTIF_LEVELS = ("me", "activity")
NOTIF_MENTION_RE = re.compile(r"@([^\s@<>\"',;:!?()\[\]]{1,60})")
NOTIF_DATA_MENTION_RE = re.compile(r'data-mention="([^"]{1,80})"')


def _notif_excerpt(text):
    t = _html_to_text(text or "") if ("<" in str(text or "")) else re.sub(r"\s+", " ", str(text or "")).strip()
    return t[:NOTIF_EXCERPT_MAX]


def _notify(db, recipients, level, kind, actor, actor_kind, share_id=None, project_id=None,
            memo_row=None, comment_id=None, title="", excerpt=""):
    """Écrit UNE ligne par destinataire distinct. `recipients` = itérable de '' (owner) / 'g:<id>'.
    Jamais d'exception vers l'appelant : une notification qui échoue ne doit pas faire échouer l'acte."""
    if level not in NOTIF_LEVELS:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    memo_id = memo_row["id"] if memo_row is not None else None
    memo_uid = (_row_get(memo_row, "uid", "") or "") if memo_row is not None else ""
    if memo_row is not None and not title:
        title = _row_get(memo_row, "title", "") or _notif_excerpt(_row_get(memo_row, "content", ""))[:80]
    if memo_row is not None and project_id is None:
        project_id = _row_get(memo_row, "project_id", None)
    n = 0
    for r in dict.fromkeys(recipients or []):
        if r is None:
            continue
        try:
            db.execute(
                "INSERT INTO notifications (uid, recipient, level, kind, actor, actor_kind, share_id, project_id, "
                "memo_id, memo_uid, comment_id, title, excerpt, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), r, level, kind, (actor or "")[:80], actor_kind, share_id, project_id, memo_id,
                 memo_uid, comment_id, (title or "")[:200], _notif_excerpt(excerpt), now),
            )
            n += 1
        except Exception:
            pass
    return n


def _project_name(db, pid):
    if not pid:
        return ""
    r = db.execute("SELECT name FROM projects WHERE id = ?", (pid,)).fetchone()
    return r["name"] if r else ""


def _share_label(db, share):
    """Nom lisible d'un partage : le dossier ciblé, ou le titre du mémo partagé."""
    if share["kind"] == "project":
        return _project_name(db, share["target_id"])
    m = db.execute("SELECT title FROM memos WHERE id = ?", (share["target_id"],)).fetchone()
    return (m["title"] if m else "") or "mémo partagé"


def _notif_guest_label(guest):
    return (guest["name"] or guest["email"] or "invité")[:80]


def _shares_for_memo(db, memo_row):
    """Les partages dont le périmètre couvre ce mémo (dossier englobant, ou partage du mémo lui-même)."""
    if memo_row is None:
        return []
    out = []
    pid = _row_get(memo_row, "project_id", None)
    for sh in db.execute("SELECT * FROM shares ORDER BY id").fetchall():
        if sh["kind"] == "memo" and sh["target_id"] == memo_row["id"]:
            out.append(sh)
        elif sh["kind"] == "project" and pid is not None and pid in set(_project_descendants(db, sh["target_id"])):
            out.append(sh)
    return out


def _guests_of_shares(db, shares):
    """[(share, guest)] pour tous les invités APPROUVÉS des partages donnés."""
    out = []
    for sh in shares:
        for g in db.execute(
            "SELECT * FROM share_guests WHERE share_id = ? AND status = 'approved' ORDER BY id", (sh["id"],)
        ).fetchall():
            out.append((sh, g))
    return out


def _notif_actor(db, author, share_id=None):
    """(label, actor_kind, email) à partir d'un auteur « moi » / « Nom <email> » / « api:<source> »."""
    a = str(author or "").strip()
    if a.startswith("api:"):
        return a[4:] or "api", "api", ""
    email = _voter_email(a) if a else ""
    if not a or a == "moi" or (not email and a == _owner_name(db)):
        return _owner_name(db), "owner", ""
    return re.sub(r"\s*<[^>]*>", "", a).strip()[:80] or email, "guest", (email or "").lower()


def _mention_targets(text, owner_name, pairs):
    """Qui est mentionné dans `text` ? Rend {recipient: share_id}. `@Nom` (texte) et `data-mention="Nom"`
    (HTML du corps). Comparaison pliée (accents, casse) sur le nom affiché ou la partie locale de l'e-mail."""
    raw = str(text or "")
    names = set(m.group(1) for m in NOTIF_DATA_MENTION_RE.finditer(raw))
    plain = _html_to_text(raw) if "<" in raw else raw
    names |= set(m.group(1) for m in NOTIF_MENTION_RE.finditer(plain))
    folded = {_search_fold(n).rstrip(".") for n in names if n}
    if not folded:
        return {}
    out = {}
    if owner_name and _search_fold(owner_name) in folded:
        out[""] = None
    for sh, g in pairs:
        cands = {_search_fold(g["name"] or ""), _search_fold((g["email"] or "").split("@")[0])}
        # un nom composé « Jean Dupont » mentionné « @Jean » : on accepte aussi le premier mot
        first = _search_fold((g["name"] or "").split(" ")[0]) if g["name"] else ""
        if first:
            cands.add(first)
        if folded & {c for c in cands if c}:
            out["g:%d" % g["id"]] = sh["id"]
    return out


def _notify_comment(db, memo_row, comment_row):
    """Fan-out d'un commentaire : `mention` > `reply` > `comment`, une seule ligne par destinataire,
    jamais l'auteur. Réponse = `parent_id` (la règle « 24 h sur le même mémo » du brief est écartée :
    `memo_comments.parent_id` existe, c'est lui qui fait foi)."""
    if memo_row is None or comment_row is None:
        return
    author = comment_row["author"]
    share_id = _row_get(comment_row, "share_id", None)
    actor, actor_kind, actor_email = _notif_actor(db, author, share_id)
    owner_name = _owner_name(db)
    body = comment_row["body"] or ""
    shares = _shares_for_memo(db, memo_row)
    pairs = _guests_of_shares(db, shares)
    mine = {""} if actor_kind == "owner" else {"g:%d" % g["id"] for sh, g in pairs if (g["email"] or "").lower() == actor_email}
    targets = {}   # recipient -> (kind, share_id)
    for r, sid in _mention_targets(body, owner_name, pairs).items():
        targets[r] = ("mention", sid if sid is not None else share_id)
    pid = _row_get(comment_row, "parent_id", None)
    if pid:
        parent = db.execute("SELECT author, share_id FROM memo_comments WHERE id = ?", (pid,)).fetchone()
        if parent:
            p_label, p_kind, p_email = _notif_actor(db, parent["author"], parent["share_id"])
            if p_kind == "owner":
                targets.setdefault("", ("reply", share_id))
            elif p_kind == "guest":
                for sh, g in pairs:
                    if (g["email"] or "").lower() == p_email:
                        targets.setdefault("g:%d" % g["id"], ("reply", sh["id"]))
    if actor_kind != "owner":
        targets.setdefault("", ("comment", share_id))
    created_email = (_voter_email(_row_get(memo_row, "created_by", "") or "") or "").lower()
    try:
        assignees = {_search_fold(a) for a in json.loads(_row_get(memo_row, "assignees", "[]") or "[]")}
    except Exception:
        assignees = set()
    commenters = {(_voter_email(r["author"]) or "").lower() for r in db.execute(
        "SELECT author FROM memo_comments WHERE memo_id = ? AND id != ? AND COALESCE(deleted_at,'') = ''",
        (memo_row["id"], comment_row["id"])).fetchall()}
    for sh, g in pairs:
        r = "g:%d" % g["id"]
        if r in targets:
            continue
        ge = (g["email"] or "").lower()
        if ge == created_email or _search_fold(g["name"] or "") in assignees or ge in commenters:
            targets[r] = ("comment", sh["id"])
    for r in mine:
        targets.pop(r, None)
    by_kind = {}
    for r, (kind, sid) in targets.items():
        by_kind.setdefault((kind, sid), []).append(r)
    for (kind, sid), rs in by_kind.items():
        _notify(db, rs, "me", kind, actor, actor_kind, share_id=sid, memo_row=memo_row,
                comment_id=comment_row["id"], excerpt=body)


def _notify_body_mentions(db, memo_id, content, editor, share_id=None):
    """`@Nom` / `data-mention` dans le CORPS d'un mémo à l'enregistrement → `me/mention`."""
    if not content or ("@" not in content and "data-mention" not in content):
        return
    memo_row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    if memo_row is None:
        return
    actor, actor_kind, actor_email = _notif_actor(db, editor, share_id)
    pairs = _guests_of_shares(db, _shares_for_memo(db, memo_row))
    targets = _mention_targets(content, _owner_name(db), pairs)
    mine = {""} if actor_kind == "owner" else {"g:%d" % g["id"] for sh, g in pairs if (g["email"] or "").lower() == actor_email}
    for r in mine:
        targets.pop(r, None)
    by_share = {}
    for r, sid in targets.items():
        by_share.setdefault(sid if sid is not None else share_id, []).append(r)
    for sid, rs in by_share.items():
        _notify(db, rs, "me", "mention", actor, actor_kind, share_id=sid, memo_row=memo_row,
                excerpt=_html_to_text(content)[:NOTIF_EXCERPT_MAX])


def _notify_share_activity(db, memo_row, kind, guest, share, excerpt=""):
    """Activité d'un invité (edit / memo_create / memo_move / memo_delete / image_delete) → owner + les
    AUTRES invités du partage, jamais l'auteur."""
    if memo_row is None or share is None:
        return
    actor = _notif_guest_label(guest) if guest is not None else "invité"
    gemail = ((guest["email"] if guest is not None else "") or "").lower()
    rs = [""] + ["g:%d" % g["id"] for g in db.execute(
        "SELECT id, email FROM share_guests WHERE share_id = ? AND status = 'approved'", (share["id"],)
    ).fetchall() if (g["email"] or "").lower() != gemail]
    _notify(db, rs, "activity", kind, actor, "guest", share_id=share["id"], memo_row=memo_row, excerpt=excerpt)


def _notify_api_write(db, memo_id, label):
    """Écriture via /api/v1 (ou le MCP) → `activity/api_write` pour l'OWNER seulement, `actor` =
    `client_name` du jeton (sinon sa `source`). Jamais côté invité."""
    tok = getattr(g, "api_token", None)
    if tok is None:
        return
    memo_row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    xc = X_DASH_CLIENT_RE.match((request.headers.get("X-Dash-Client") or "").strip())
    actor = (xc.group(1) if xc else (_row_get(tok, "client_name", "") or tok["source"] or "api"))
    _notify(db, [""], "activity", "api_write", actor, "api", memo_row=memo_row, excerpt=label)


def _notif_filter_sql(recipient, level, share_ids=None, since=""):
    where = ["n.recipient = ?", "(n.memo_id IS NULL OR COALESCE(m.deleted_at, '') = '')"]
    args = [recipient]
    if level:
        where.append("n.level = ?")
        args.append(level)
    if share_ids is not None:
        ids = [int(s) for s in share_ids]
        if not ids:
            where.append("0")
        else:
            where.append("n.share_id IN (%s)" % ",".join("?" * len(ids)))
            args.extend(ids)
    if since:
        where.append("n.created_at > ?")
        args.append(since)
    return " AND ".join(where), args


def _notif_unread(db, recipient, share_ids=None):
    where, args = _notif_filter_sql(recipient, "me", share_ids)
    return db.execute(
        "SELECT COUNT(*) FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id WHERE " + where + " AND n.read_at IS NULL",
        args).fetchone()[0]


def _notif_memo_unread(db, recipient, share_ids=None):
    where, args = _notif_filter_sql(recipient, "me", share_ids)
    return {r["memo_id"]: r["n"] for r in db.execute(
        "SELECT n.memo_id, COUNT(*) AS n FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id WHERE " + where +
        " AND n.read_at IS NULL AND n.memo_id IS NOT NULL GROUP BY n.memo_id", args).fetchall()}


def _notif_items(db, recipient, level, share_ids=None, since="", share_names=None):
    """Page d'items + next_cursor (offset opaque). `limit` ≤ 100, défaut 30."""
    try:
        limit = max(1, min(100, int(request.args.get("limit") or 30)))
    except (TypeError, ValueError):
        limit = 30
    cur = request.args.get("cursor") or "0"
    start = int(cur) if re.match(r"^\d+$", cur) else 0
    where, args = _notif_filter_sql(recipient, level if level in NOTIF_LEVELS else None, share_ids, since)
    rows = db.execute(
        "SELECT n.*, m.title AS memo_title_now, m.deleted_at AS memo_deleted_at, p.name AS project_name "
        "FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id LEFT JOIN projects p ON p.id = n.project_id "
        "WHERE " + where + " ORDER BY n.created_at DESC, n.id DESC LIMIT ? OFFSET ?", args + [limit + 1, start]
    ).fetchall()
    items = []
    for r in rows[:limit]:
        d = dict(r)
        d["memo_title"] = (d.pop("memo_title_now", None) or d.get("title") or "")
        d["memo_deleted"] = bool(d.pop("memo_deleted_at", "") or "")
        d["project_name"] = d.get("project_name") or ""
        d["read"] = bool(d.get("read_at"))
        if share_names is not None:
            d["share_name"] = share_names.get(d.get("share_id"), "")
        items.append(d)
    return {"items": items, "next_cursor": str(start + limit) if len(rows) > limit else None}


def _notif_mark_read(db, recipient, data, share_ids=None):
    """`{ids:[…]}` ou `{level, all:true}`. Rend (ok, 404?) : un id hors périmètre → 404, RIEN modifié."""
    now = datetime.now(timezone.utc).isoformat()
    data = data or {}
    if data.get("all"):
        level = data.get("level") if data.get("level") in NOTIF_LEVELS else "me"
        where, args = _notif_filter_sql(recipient, level, share_ids)
        ids = [r["id"] for r in db.execute(
            "SELECT n.id FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id WHERE " + where + " AND n.read_at IS NULL", args).fetchall()]
    elif data.get("memo_id") is not None:
        # ouvrir la card d'un mémo lit ce qu'on m'y adressait (chip « n pour toi »), rien d'autre
        try:
            mid = int(data.get("memo_id"))
        except (TypeError, ValueError):
            return False
        where, args = _notif_filter_sql(recipient, "me", share_ids)
        ids = [r["id"] for r in db.execute(
            "SELECT n.id FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id WHERE " + where +
            " AND n.read_at IS NULL AND n.memo_id = ?", args + [mid]).fetchall()]
    else:
        try:
            ids = [int(i) for i in (data.get("ids") or [])]
        except (TypeError, ValueError):
            return False
        if not ids:
            return True
        where, args = _notif_filter_sql(recipient, None, share_ids)
        ok = {r["id"] for r in db.execute(
            "SELECT n.id FROM notifications n LEFT JOIN memos m ON m.id = n.memo_id WHERE " + where +
            " AND n.id IN (%s)" % ",".join("?" * len(ids)), args + ids).fetchall()}
        if set(ids) - ok:
            return False
    for i in ids:
        db.execute("UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ?", (now, i))
    db.commit()
    return True


def _purge_notifications():
    """Lues > 90 j et non lues > 365 j (NOTIF_KEEP_DAYS). Démarrage + boucle horaire."""
    read_days, unread_days = NOTIF_KEEP_DAYS
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM notifications WHERE read_at IS NOT NULL AND read_at < ?",
                     ((now - timedelta(days=read_days)).isoformat(),))
        conn.execute("DELETE FROM notifications WHERE read_at IS NULL AND created_at < ?",
                     ((now - timedelta(days=unread_days)).isoformat(),))
        conn.commit()
    finally:
        conn.close()


# ───────────────────────── routes OWNER (derrière Authelia) ─────────────────────────

@app.route("/api/notifications", methods=["GET"])
def list_notifications():
    db = get_db()
    level = request.args.get("level") or "me"
    if level not in NOTIF_LEVELS:
        return jsonify({"error": "level invalide"}), 400
    out = _notif_items(db, "", level)
    out["unread_me"] = _notif_unread(db, "")
    return jsonify(out)


@app.route("/api/notifications/read", methods=["POST"])
def read_notifications():
    db = get_db()
    if not _notif_mark_read(db, "", request.get_json(silent=True) or {}):
        return jsonify({"error": "not found"}), 404
    return jsonify({"unread_me": _notif_unread(db, "")})


# ───────────────────────── routes INVITÉ (sous /share/*, invariant 5) ─────────────────────────
# Le destinataire est DÉDUIT du jeton invité (jamais un paramètre) ; les items sont filtrés
# `recipient` ET `share_id = partage du token` (double ceinture, testée).

@app.route("/share/<token>/notifications", methods=["GET"])
def share_notifications(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    level = request.args.get("level") or "me"
    if level not in NOTIF_LEVELS:
        return jsonify({"error": "level invalide"}), 400
    rec = "g:%d" % guest["id"]
    out = _notif_items(db, rec, level, share_ids=[share["id"]])
    out["unread_me"] = _notif_unread(db, rec, [share["id"]])
    return jsonify(out)


@app.route("/share/<token>/notifications/read", methods=["POST"])
def share_read_notifications(token):
    db = get_db()
    share = _share_by_token(db, token)
    if not share:
        return jsonify({"error": "invalid"}), 404
    guest, err = _approved_or_403(db, share)
    if err:
        return err
    rec = "g:%d" % guest["id"]
    if not _notif_mark_read(db, rec, request.get_json(silent=True) or {}, share_ids=[share["id"]]):
        return jsonify({"error": "not found"}), 404
    return jsonify({"unread_me": _notif_unread(db, rec, [share["id"]])})


def _hub_notif_scope(db, hub):
    """(recipients, share_ids, share_names) du hub : les lignes `share_guests` approuvées de cet e-mail."""
    shares = _hub_approved_shares(db, hub["email"])
    share_ids = [s["id"] for s in shares]
    recips, names = [], {}
    for s in shares:
        g = _guest_for_email(db, s, hub["email"])
        if g is not None:
            recips.append("g:%d" % g["id"])
        if s["kind"] == "project":
            p = db.execute("SELECT name FROM projects WHERE id = ?", (s["target_id"],)).fetchone()
            names[s["id"]] = p["name"] if p else ""
        else:
            m = db.execute("SELECT title FROM memos WHERE id = ?", (s["target_id"],)).fetchone()
            names[s["id"]] = (m["title"] if m else "") or "mémo partagé"
    return recips, share_ids, names


def _hub_notif_union(db, recips, share_ids, names, level):
    pages = [_notif_items(db, r, level, share_ids=share_ids, share_names=names) for r in recips]
    items = sorted((i for p in pages for i in p["items"]), key=lambda i: (i["created_at"], i["id"]), reverse=True)
    return {"items": items, "next_cursor": next((p["next_cursor"] for p in pages if p["next_cursor"]), None)}


@app.route("/share/hub/<hub_token>/notifications", methods=["GET"])
def hub_notifications(hub_token):
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "invalid"}), 404
    if not _hub_proof(db, hub):
        return jsonify({"error": "code requis"}), 403
    level = request.args.get("level") or "me"
    if level not in NOTIF_LEVELS:
        return jsonify({"error": "level invalide"}), 400
    recips, share_ids, names = _hub_notif_scope(db, hub)
    out = _hub_notif_union(db, recips, share_ids, names, level)
    out["unread_me"] = sum(_notif_unread(db, r, share_ids) for r in recips)
    return jsonify(out)


@app.route("/share/hub/<hub_token>/notifications/read", methods=["POST"])
def hub_read_notifications(hub_token):
    db = get_db()
    hub = _hub_by_token(db, hub_token)
    if not hub:
        return jsonify({"error": "invalid"}), 404
    if not _hub_proof(db, hub):
        return jsonify({"error": "code requis"}), 403
    recips, share_ids, names = _hub_notif_scope(db, hub)
    data = request.get_json(silent=True) or {}
    ok = False
    if data.get("all"):
        for r in recips:
            ok = _notif_mark_read(db, r, data, share_ids=share_ids) or ok
        ok = True
    else:
        ids = data.get("ids") or []
        rows = db.execute("SELECT id, recipient FROM notifications WHERE id IN (%s)" % ",".join("?" * len(ids)) if ids else "SELECT id, recipient FROM notifications WHERE 0", ids).fetchall()
        by = {}
        for r in rows:
            by.setdefault(r["recipient"], []).append(r["id"])
        if len(rows) != len(set(int(i) for i in ids)) or any(r not in recips for r in by):
            return jsonify({"error": "not found"}), 404
        ok = all(_notif_mark_read(db, r, {"ids": v}, share_ids=share_ids) for r, v in by.items())
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"unread_me": sum(_notif_unread(db, r, share_ids) for r in recips)})



# ═══════════════════════════ [DASH-API] API v1 — jeton Bearer, hors Authelia ═══════════════════════════
# Pourquoi : Claude (chat et Claude Code), un CLI et plus tard l'appli mobile lisent et écrivent dans le
# dashboard SANS passer par Chrome. Les humains continuent d'entrer par Authelia ; l'API est exposée par
# une règle bypass `/api/v1/*` (docs/infra/authelia-api-v1.md), donc le JETON EST LA SEULE PORTE
# (invariant 10) : jamais le cookie de session, 401 `{}` sans indice, 403 sur scope insuffisant, quotas,
# audit de chaque appel, provenance `memos.source` (export v30). La GESTION des jetons reste un acte du
# propriétaire derrière Authelia (`/api/tokens`, onglet Paramètres › Appareils connectés) — un jeton volé
# ne fabrique pas d'autres jetons (§ 1.6 du brief).
import unicodedata
from functools import wraps
from html.parser import HTMLParser

from flask import Blueprint
from werkzeug.datastructures import FileStorage

from api.v1.openapi import OPENAPI

API_SOURCES = ("claude-chat", "claude-code", "cli", "flutter", "other")
API_SCOPES = ("read", "read,write")
API_BODY_MAX = 256 * 1024           # corps JSON ≤ 256 Ko → 413
API_RATE = {"read": 120, "write": 30, "anon": 20}   # par minute ; anon = par IP sans jeton
API_AUDIT_DAYS = 90                 # purge de `api_audit` (comme _og_sweep : au démarrage + boucle horaire)
API_FILTERS = ("open", "today", "scheduled", "overdue", "done", "history")
API_SORTS = ("manual", "newest", "updated", "due")
API_TOKEN_PREFIX = "dash_"
# [DASH-MCP] versions des clients officiels, servies par GET /api/v1/client-versions (un client compare
# et propose la mise à jour). None = client pas encore livré.
CLIENT_VERSIONS = {"mcp": "1.1.0", "cli": None, "extension": None}
X_DASH_CLIENT_RE = re.compile(r"^([a-z][a-z0-9-]{0,30})/([\w.+-]{1,40})(?:\s+\((.{0,80})\))?$")

# Compteurs d'abus EN MÉMOIRE DE PROCESSUS, clé (sujet, nature, minute). Gunicorn tourne 2 workers :
# le quota effectif est donc « par worker » (au pire ×2) — accepté, Caddy n'a pas de rate limit sans
# plugin et l'intention est de freiner un script fou, pas de facturer au tick.
_api_rate = {}
_api_rate_lock = threading.Lock()


def _api_rate_reset():
    """Remise à zéro (tests ; équivaut à un redémarrage du serveur)."""
    with _api_rate_lock:
        _api_rate.clear()


def _api_rate_hit(subject, kind):
    """Compte un appel. Rend (autorisé, secondes avant la prochaine minute)."""
    now = time.time()
    minute = int(now // 60)
    with _api_rate_lock:
        for k in [k for k in _api_rate if k[2] != minute]:
            del _api_rate[k]
        n = _api_rate.get((subject, kind, minute), 0) + 1
        _api_rate[(subject, kind, minute)] = n
    return n <= API_RATE[kind], max(1, 60 - int(now % 60))


def _api_token_hash(plain):
    return hashlib.sha256(str(plain or "").encode("utf-8")).hexdigest()


def _clean_api_expires(value):
    """'' (jamais) ou un instant ISO normalisé en UTC. Date seule acceptée (= minuit UTC). Invalide → None."""
    v = str(value or "").strip()
    if not v:
        return ""
    try:
        if DUE_DATE_RE.match(v):
            dt = datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _api_token_new(db, name, scopes, source, expires_at):
    """Crée un jeton. Rend (row, jeton en clair) — le clair n'existe qu'ici, jamais stocké ni loggé."""
    plain = API_TOKEN_PREFIX + secrets.token_urlsafe(30)[:40]
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO api_tokens (name, token_hash, scopes, source, created_at, expires_at, last_used_at, revoked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '', '')",
        (name, _api_token_hash(plain), scopes, source, now, expires_at or ""),
    )
    return db.execute("SELECT * FROM api_tokens WHERE id = ?", (cur.lastrowid,)).fetchone(), plain


def _api_token_dict(r):
    """Projection owner : JAMAIS `token_hash`."""
    return {
        "id": r["id"], "name": r["name"], "scopes": r["scopes"], "source": r["source"],
        "created_at": r["created_at"] or "", "expires_at": r["expires_at"] or "",
        "last_used_at": r["last_used_at"] or "", "revoked_at": r["revoked_at"] or "",
        "client_name": _row_get(r, "client_name", "") or "", "client_version": _row_get(r, "client_version", "") or "",
        "last_seen_version": _row_get(r, "last_seen_version", "") or "",
    }


def _api_token_from_request(db):
    """Le jeton porté par `Authorization: Bearer …`, s'il est valide (non révoqué, non expiré).
    Comparaison d'empreintes en temps constant sur TOUTES les lignes (quelques jetons : négligeable),
    jamais un `WHERE token_hash = ?` dont le temps dépendrait de l'égalité. Rend None sans distinguer
    les cas (le 401 ne donne aucun indice)."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    plain = auth[7:].strip()
    if not plain.startswith(API_TOKEN_PREFIX) or len(plain) > 200:
        return None
    h = _api_token_hash(plain)
    found = None
    for r in db.execute("SELECT * FROM api_tokens").fetchall():
        if hmac.compare_digest(r["token_hash"], h):
            found = r
    if found is None:
        return None
    if (found["revoked_at"] or ""):
        return None
    exp = found["expires_at"] or ""
    if exp and exp <= datetime.now(timezone.utc).isoformat():
        return None
    return found


def _api_client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    return (request.remote_addr or "")[:64]


def _api_args_summary():
    """≤ 200 car., JAMAIS le contenu : noms des clés du corps, paires de la query (valeurs tronquées)."""
    parts = []
    for k, v in request.args.items():
        parts.append("%s=%s" % (k[:20], str(v)[:30]))
    if request.method in ("POST", "PATCH", "PUT", "DELETE"):
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            parts.append("body:" + ",".join(sorted(str(k)[:20] for k in body.keys())[:20]))
    return " ".join(parts)[:200]


def _api_audit(db, token_id, status, memo_id=None):
    try:
        route = (request.url_rule.rule if request.url_rule else request.path)
        route = re.sub(r"<(?:[a-z]+:)?([a-z_]+)>", r"<\1>", route)
        db.execute(
            "INSERT INTO api_audit (token_id, at, method, route, memo_id, args_summary, ip, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (token_id, datetime.now(timezone.utc).isoformat(), request.method, route[:200], memo_id,
             _api_args_summary(), _api_client_ip(), int(status)),
        )
        db.commit()
    except Exception:
        pass


def _purge_api_audit():
    """Purge > API_AUDIT_DAYS (90 j). Appelée au démarrage et dans la boucle horaire."""
    limite = (datetime.now(timezone.utc) - timedelta(days=API_AUDIT_DAYS)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM api_audit WHERE at < ?", (limite,))
        conn.commit()
    finally:
        conn.close()


def _api_json(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    return resp


api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")


@api_v1.after_request
def _api_v1_headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def require_token(scope, body_max=API_BODY_MAX):
    """Porte unique de l'API v1 (invariant 10). `scope` ∈ {'read','write'} : ce que la route EXIGE.
    La vue décorée porte `_requires_token` — la batterie d'invariants parcourt `app.url_map` et refuse
    toute route /api/v1 sans cette marque."""
    assert scope in ("read", "write")

    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            db = get_db()
            tok = _api_token_from_request(db)
            if tok is None:
                ok, retry = _api_rate_hit("ip:" + _api_client_ip(), "anon")
                status = 401 if ok else 429
                _api_audit(db, None, status)
                resp = _api_json({}, status)
                if status == 429:
                    resp.headers["Retry-After"] = str(retry)
                return resp
            if scope == "write" and "write" not in (tok["scopes"] or "").split(","):
                _api_audit(db, tok["id"], 403)
                return _api_json({"error": "scope insuffisant"}, 403)
            kind = "write" if request.method in ("POST", "PATCH", "PUT", "DELETE") else "read"
            ok, retry = _api_rate_hit("tok:%d" % tok["id"], kind)
            if not ok:
                _api_audit(db, tok["id"], 429)
                resp = _api_json({"error": "quota dépassé"}, 429)
                resp.headers["Retry-After"] = str(retry)
                return resp
            if kind == "write" and (request.content_length or 0) > body_max:
                _api_audit(db, tok["id"], 413)
                if body_max != API_BODY_MAX:
                    return _api_json(*_attach_too_big())
                return _api_json({"error": "corps trop volumineux (256 Ko max)"}, 413)
            g.api_token = tok
            g.api_memo_id = None
            db.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?",
                       (datetime.now(timezone.utc).isoformat(), tok["id"]))
            # [DASH-MCP] `X-Dash-Client: <nom>/<version> (<libellé>)` : nom + première version vue, et la
            # dernière version vue (un vieux client se repère dans Appareils connectés). Jamais obligatoire.
            xc = X_DASH_CLIENT_RE.match((request.headers.get("X-Dash-Client") or "").strip())
            if xc:
                cname, cver = xc.group(1), xc.group(2)
                db.execute("UPDATE api_tokens SET last_seen_version = ?, "
                           "client_name = CASE WHEN COALESCE(client_name, '') = '' THEN ? ELSE client_name END, "
                           "client_version = CASE WHEN COALESCE(client_version, '') = '' THEN ? ELSE client_version END "
                           "WHERE id = ?", (cver, cname, cver, tok["id"]))
            db.commit()
            resp = app.make_response(fn(*args, **kwargs))
            memo_id = kwargs.get("memo_id") or getattr(g, "api_memo_id", None)
            _api_audit(db, tok["id"], resp.status_code, memo_id)
            return resp

        wrapper._requires_token = scope
        return wrapper

    return deco


# ───────────────────────── règles des six tuiles, portées depuis le board ─────────────────────────
# Portage à l'IDENTIQUE de `memoDueEndDay` / `memoCoversDay` (partial) et des compteurs de `renderBoard`
# (index.html). La fixture jumelle `tests/fixtures/tiles_cases.json` est jouée des deux côtés.

def _memo_due_end_day(m):
    """Fin effective : `due_end` si plage valide (≥ due_date), sinon `due_date`."""
    de = m.get("due_end") or ""
    dd = m.get("due_date") or ""
    return de if (de and dd and de >= dd) else dd


def _memo_covers_day(m, day):
    s = m.get("due_date") or ""
    if not s or not day:
        return False
    return s <= day <= _memo_due_end_day(m)


def _memo_in_tile(m, filt, today):
    done = bool(m.get("done"))
    dd = m.get("due_date") or ""
    if filt == "done":
        return done
    if done:
        return False
    if filt == "open":
        return True
    if filt == "overdue":
        return bool(dd) and _memo_due_end_day(m) < today
    if filt == "today":
        return _memo_covers_day(m, today)
    if filt == "scheduled":
        return bool(dd) and dd > today
    return False


def _tile_counts(memos, today):
    """Les cinq compteurs de mémos (`history` se compte à part : lignes de memo_history)."""
    c = {"all": 0, "overdue": 0, "today": 0, "scheduled": 0, "done": 0}
    for m in memos:
        if bool(m.get("done")):
            c["done"] += 1
            continue
        c["all"] += 1
        if _memo_in_tile(m, "overdue", today):
            c["overdue"] += 1
        if _memo_in_tile(m, "today", today):
            c["today"] += 1
        if _memo_in_tile(m, "scheduled", today):
            c["scheduled"] += 1
    return c


def _api_sort_memos(items, mode):
    """Portage de `sortMemos` (index.html) : manuel = position ; `due` = datés d'abord (date, sans
    heure avant avec heure, heure, id), puis les sans-date dans l'ordre manuel."""
    if mode == "newest":
        return sorted(items, key=lambda m: (m.get("created_at") or "", m.get("id") or 0), reverse=True)
    if mode == "updated":
        return sorted(items, key=lambda m: (m.get("updated_at") or "", m.get("id") or 0), reverse=True)
    if mode == "due":
        avec = [m for m in items if m.get("due_date")]
        sans = [m for m in items if not m.get("due_date")]
        avec.sort(key=lambda m: (m["due_date"], 1 if m.get("due_time") else 0, m.get("due_time") or "", m.get("id") or 0))
        return avec + sans
    return list(items)


# ───────────────────────── texte : HTML ⇄ texte, nettoyage, pliage de recherche ─────────────────────────

_HTML_BLOCK_END_RE = re.compile(r"</(?:p|div|li|h[1-6]|tr|blockquote|pre|td|th)>|<br\s*/?>", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(h):
    """HTML déshabillé : fins de blocs → espace, balises retirées, entités décodées, blancs réduits."""
    if not h:
        return ""
    t = _HTML_BLOCK_END_RE.sub(" ", str(h))
    t = _HTML_TAG_RE.sub("", t)
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _text_to_html(t):
    """Texte brut → paragraphes ÉCHAPPÉS (`\\n\\n` = nouveau paragraphe, `\\n` = <br>). Jamais de HTML brut."""
    t = str(t or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not t:
        return ""
    out = []
    for para in re.split(r"\n\s*\n", t):
        lines = [html.escape(l.strip(), quote=False) for l in para.split("\n") if l.strip()]
        if lines:
            out.append("<p>" + "<br>".join(lines) + "</p>")
    return "".join(out)


_HTML_DROP = {"script", "style", "iframe", "object", "embed", "link", "meta", "form", "input", "button",
              "textarea", "select", "svg", "math", "template", "noscript"}
_HTML_ALLOW = {"p", "br", "strong", "b", "em", "i", "u", "s", "strike", "a", "ul", "ol", "li", "h1", "h2", "h3",
               "h4", "h5", "h6", "blockquote", "pre", "code", "span", "div", "sub", "sup", "table", "thead",
               "tbody", "tfoot", "tr", "td", "th", "col", "colgroup", "hr", "img"}
_HTML_VOID = {"br", "hr", "col", "img"}
# [CC-BOITE] seule image admise : une pièce jointe du dashboard (jamais un pisteur externe).
_HTML_IMG_OK_RE = re.compile(r"^/api/attachments/\d+$")
_HTML_ATTR_ALLOW = {"href", "class", "style", "data-list", "data-mention", "colspan", "rowspan", "target", "rel",
                    "data-row", "data-cell", "width", "height", "spellcheck", "contenteditable"}
_HTML_STYLE_OK_RE = re.compile(r"^\s*(color|background-color|background|text-align|width|height)\s*:\s*[#\w\s(),.%-]+$", re.I)
_HTML_HREF_OK_RE = re.compile(r"^\s*(https?:|mailto:|/|#|\.)", re.I)


class _MemoHtmlCleaner(HTMLParser):
    """Même doctrine que `sanitizeHTML` du front (script/style/iframe/… retirés AVEC leur contenu,
    attributs `on*` et `javascript:` retirés) + une liste blanche de balises/attributs : une balise
    inconnue disparaît, son TEXTE reste. Le texte est ré-échappé en sortie."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self._drop = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _HTML_DROP:
            if tag not in _HTML_VOID:
                self._drop += 1
            return
        if self._drop or tag not in _HTML_ALLOW:
            return
        if tag == "img":
            d = {(k or "").lower(): v or "" for k, v in attrs}
            if _HTML_IMG_OK_RE.match(d.get("src", "")):
                self.out.append('<img src="%s" alt="%s">' % (d["src"], html.escape(d.get("alt", ""), quote=True)))
            return
        clean = []
        for k, v in attrs:
            k = (k or "").lower()
            v = v if v is not None else ""
            if k.startswith("on") or k not in _HTML_ATTR_ALLOW:
                continue
            if k == "href" and not _HTML_HREF_OK_RE.match(v):
                continue
            if k == "style" and not all(_HTML_STYLE_OK_RE.match(d) for d in v.split(";") if d.strip()):
                continue
            clean.append(' %s="%s"' % (k, html.escape(v, quote=True)))
        self.out.append("<%s%s>" % (tag, "".join(clean)))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _HTML_DROP:
            if tag not in _HTML_VOID and self._drop:
                self._drop -= 1
            return
        if self._drop or tag not in _HTML_ALLOW or tag in _HTML_VOID:
            return
        self.out.append("</%s>" % tag)

    def handle_data(self, data):
        if not self._drop:
            self.out.append(html.escape(data, quote=False))


def _clean_memo_html(h):
    h = str(h or "").strip()
    if not h:
        return ""
    p = _MemoHtmlCleaner()
    p.feed(h)
    p.close()
    return "".join(p.out).strip()


def _search_fold(s):
    """Portage de `searchFold` (partial) : NFD + accents retirés, minuscules, apostrophes/guillemets
    typographiques normalisés, blancs réduits."""
    s = unicodedata.normalize("NFD", str(s if s is not None else ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = s.replace("‘", "'").replace("’", "'").replace("‛", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def _search_match(words, *fields):
    """« Tous les mots, n'importe quel ordre », champs pris ENSEMBLE (`searchMatch` du partial)."""
    if not words:
        return True
    hay = _search_fold(" ".join(str(f) for f in fields if f))
    return all(w in hay for w in words)


def _memo_has_hashtag(m, tag):
    """`#tag` écrit dans le corps ou le titre, plié, borne de fin stricte (`#note` ≠ `#notes`)."""
    t = _search_fold(tag).lstrip("#")
    if not t:
        return False
    hay = _search_fold((m.get("title") or "") + " " + _html_to_text(m.get("content") or ""))
    return re.search(r"#" + re.escape(t) + r"(?![\w-])", hay) is not None


# ───────────────────────── helpers de scope / de payload ─────────────────────────

def _api_scope_ids(db, folder, subtree):
    """`folder` absent → None (tout) ; 'inbox' → {None} ; id → {id} (+ descendants si subtree).
    Dossier inconnu → lève ValueError (la route répond 404)."""
    if folder is None or folder == "":
        return None
    if str(folder).lower() == "inbox":
        return {None}
    try:
        fid = int(folder)
    except (TypeError, ValueError):
        raise ValueError("folder")
    if not db.execute("SELECT 1 FROM projects WHERE id = ?", (fid,)).fetchone():
        raise ValueError("folder")
    ids = {fid}
    if str(subtree or "") in ("1", "true"):
        ids |= set(_project_descendants(db, fid))
    return ids


def _api_live_rows(db, scope_ids=None):
    rows = db.execute(
        "SELECT * FROM memos WHERE COALESCE(deleted_at, '') = '' ORDER BY position, id"
    ).fetchall()
    if scope_ids is None:
        return rows
    return [r for r in rows if r["project_id"] in scope_ids]


def _api_memo_items(db, rows):
    """`_memo_dict` + `urls` + `attachments` + `content_text`, même forme pour toutes les listes."""
    owner_name = _owner_name(db)
    ids = [r["id"] for r in rows]
    umap = _memo_urls_map(db, ids, owner_name) if ids else {}
    amap = _attachments_map(db, ids, lambda r: "/api/attachments/" + str(r["id"])) if ids else {}
    out = []
    for r in rows:
        d = _memo_dict(r, owner_name)
        d["urls"] = umap.get(r["id"], [])
        d["attachments"] = amap.get(r["id"], [])
        d["content_text"] = _html_to_text(d.get("content") or "")
        d["source"] = d.get("source") or ""
        out.append(d)
    return out


def _api_memo_lite(r):
    return {"id": r["id"], "uid": r["uid"] or "", "title": _row_get(r, "title"), "done": bool(r["done"]),
            "due_date": r["due_date"] or "", "due_end": _row_get(r, "due_end") or "", "due_time": _row_get(r, "due_time"),
            "priority": r["priority"] or 0, "project_id": r["project_id"]}


def _api_today():
    t = (request.args.get("today") or "").strip()
    if t:
        if not DUE_DATE_RE.match(t):
            return None
        return t
    return date.today().isoformat()


def _api_memo_or_404(db, memo_id):
    """Ligne COMPLÈTE du mémo s'il est vivant (hors corbeille), sinon None → la route répond 404."""
    return db.execute(
        "SELECT * FROM memos WHERE id = ? AND COALESCE(deleted_at, '') = ''", (memo_id,)
    ).fetchone()


def _api_source():
    tok = getattr(g, "api_token", None)
    return (tok["source"] if tok else "") or "other"


def _api_translate_write(db, data):
    """Vocabulaire API → vocabulaire interne, avec les garde-fous propres à l'API. Rend (data, err, code)."""
    d = dict(data or {})
    if "folder_id" in d:
        fid = d.pop("folder_id")
        if fid in (None, "", 0):
            d["project_id"] = None
        else:
            try:
                fid = int(fid)
            except (TypeError, ValueError):
                return None, {"error": "folder_id invalide"}, 400
            if not db.execute("SELECT 1 FROM projects WHERE id = ?", (fid,)).fetchone():
                return None, {"error": "dossier introuvable"}, 404
            d["project_id"] = fid
    if "due_date" in d and d.get("due_date") not in (None, "") and not DUE_DATE_RE.match(str(d["due_date"])):
        return None, {"error": "due_date : format YYYY-MM-DD attendu"}, 400
    if "due_date" in d and d.get("due_date") is None:
        d["due_date"] = ""
    if "due_end" in d and d.get("due_end") is None:
        d["due_end"] = ""
    if "content_text" in d:
        d["content"] = _text_to_html(d.pop("content_text"))
    elif "content" in d:
        d["content"] = _clean_memo_html(d.get("content"))
    tags = d.pop("tags", None)
    if isinstance(tags, list) and tags:
        base = d.get("content") or ""
        hay = _search_fold(_html_to_text(base))
        neufs = []
        for t in tags:
            t = re.sub(r"[^\w-]", "", str(t or "").strip().lstrip("#"))[:40]
            if t and not re.search(r"#" + re.escape(_search_fold(t)) + r"(?![\w-])", hay) and t not in neufs:
                neufs.append(t)
        if neufs:
            d["content"] = base + "<p>" + " ".join("#" + t for t in neufs) + "</p>"
    return d, None, None


def _api_memo_response(db, memo_id, status=200):
    row = db.execute("SELECT * FROM memos WHERE id = ?", (memo_id,)).fetchone()
    return _api_json(_api_memo_items(db, [row])[0], status)


# ───────────────────────── lecture (scope read) ─────────────────────────

@api_v1.route("/me", methods=["GET"])
@require_token("read")
def api_v1_me():
    t = g.api_token
    return _api_json({"name": t["name"], "scopes": (t["scopes"] or "").split(","), "source": t["source"],
                      "expires_at": t["expires_at"] or ""})


@api_v1.route("/openapi.json", methods=["GET"])
@require_token("read")
def api_v1_openapi():
    spec = dict(OPENAPI)
    spec["info"] = dict(OPENAPI["info"], **{"x-build": BUILD_VERSION, "x-export": int(APP_VERSION)})
    return _api_json(spec)


@api_v1.route("/client-versions", methods=["GET"])
@require_token("read")
def api_v1_client_versions():
    """[DASH-MCP] versions courantes des clients officiels (constante) — un client se compare à elle."""
    return _api_json(CLIENT_VERSIONS)


@api_v1.route("/notifications", methods=["GET"])
@require_token("read")
def api_v1_notifications():
    """[NOTIF-CENTER] les notifications de l'OWNER (le jeton est le sien), même payload que /api/notifications."""
    db = get_db()
    level = request.args.get("level") or "me"
    if level not in NOTIF_LEVELS:
        return _api_json({"error": "level invalide"}, 400)
    since = (request.args.get("since") or "").strip().replace(" ", "+")
    if since and not re.match(r"^\d{4}-\d{2}-\d{2}", since):
        return _api_json({"error": "since : instant ISO attendu"}, 400)
    out = _notif_items(db, "", level, since=since)
    out["unread_me"] = _notif_unread(db, "")
    return _api_json(out)


@api_v1.route("/notifications/read", methods=["POST"])
@require_token("write")
def api_v1_notifications_read():
    db = get_db()
    if not _notif_mark_read(db, "", request.get_json(silent=True) or {}):
        return _api_json({"error": "not found"}, 404)
    return _api_json({"unread_me": _notif_unread(db, "")})


@api_v1.route("/tree", methods=["GET"])
@require_token("read")
def api_v1_tree():
    db = get_db()
    counts = {}
    for r in db.execute(
        "SELECT project_id, done, COUNT(*) AS n FROM memos WHERE COALESCE(deleted_at, '') = '' "
        "GROUP BY project_id, done"
    ).fetchall():
        c = counts.setdefault(r["project_id"], {"open": 0, "done": 0})
        c["done" if r["done"] else "open"] += r["n"]
    folders = []
    for p in db.execute("SELECT id, uid, name, emoji, color, parent_id, position FROM projects ORDER BY position, id").fetchall():
        folders.append({"id": p["id"], "uid": p["uid"] or "", "name": p["name"], "emoji": p["emoji"] or "",
                        "color": p["color"] or "", "parent_id": p["parent_id"], "position": p["position"],
                        "counts": counts.get(p["id"], {"open": 0, "done": 0})})
    memos = [_api_memo_lite(r) for r in _api_live_rows(db)]
    return _api_json({"folders": folders, "memos": memos})


def _api_history_items(db):
    return [dict(r) for r in db.execute(
        "SELECT id, memo_uid, content, project, done_at FROM memo_history ORDER BY done_at DESC, id DESC"
    ).fetchall()]


def _api_paginate(items):
    """`limit` (défaut 50, plafonné 200) + `cursor` (offset opaque). Rend (page, err, code)."""
    try:
        limit = int(request.args.get("limit") or 50)
    except (TypeError, ValueError):
        return None, {"error": "limit invalide"}, 400
    limit = max(1, min(200, limit))
    cur = request.args.get("cursor") or "0"
    if not re.match(r"^\d+$", cur):
        return None, {"error": "cursor invalide"}, 400
    start = int(cur)
    page = items[start:start + limit]
    nxt = str(start + limit) if start + limit < len(items) else None
    return {"items": page, "next_cursor": nxt}, None, None


@api_v1.route("/memos", methods=["GET"])
@require_token("read")
def api_v1_memos():
    db = get_db()
    filt = request.args.get("filter") or ""
    if filt and filt not in API_FILTERS:
        return _api_json({"error": "filter invalide"}, 400)
    sort = request.args.get("sort") or "manual"
    if sort not in API_SORTS:
        return _api_json({"error": "sort invalide"}, 400)
    # Un « + » de fuseau non encodé arrive en espace : on le rend (tolérance, pas une grammaire).
    since = (request.args.get("since") or "").strip().replace(" ", "+")
    if since and not re.match(r"^\d{4}-\d{2}-\d{2}", since):
        return _api_json({"error": "since : instant ISO attendu"}, 400)
    today = _api_today()
    if today is None:
        return _api_json({"error": "today : format YYYY-MM-DD attendu"}, 400)
    try:
        scope = _api_scope_ids(db, request.args.get("folder"), request.args.get("subtree"))
    except ValueError:
        return _api_json({"error": "dossier introuvable"}, 404)
    if filt == "history":
        page, err, code = _api_paginate(_api_history_items(db))
        return _api_json(err, code) if err else _api_json(page)
    items = _api_memo_items(db, _api_live_rows(db, scope))
    if filt:
        items = [m for m in items if _memo_in_tile(m, filt, today)]
    if since:
        items = [m for m in items if (m.get("updated_at") or "") > since]
    items = _api_sort_memos(items, sort)
    page, err, code = _api_paginate(items)
    return _api_json(err, code) if err else _api_json(page)


@api_v1.route("/memos/<int:memo_id>", methods=["GET"])
@require_token("read")
def api_v1_memo(memo_id):
    db = get_db()
    row = _api_memo_or_404(db, memo_id)
    if not row:
        return _api_json({"error": "not found"}, 404)
    d = _api_memo_items(db, [row])[0]
    crows = db.execute("SELECT * FROM memo_comments WHERE memo_id = ? ORDER BY created_at, id", (memo_id,)).fetchall()
    ids = [r["id"] for r in crows]
    seen = _comment_seen_map(db, ids)
    reacts = _comment_reactions_map(db, ids)
    owner_name = _owner_name(db)
    palette = _reaction_palette(db)
    polls = _polls_map(db, crows, me="", owner_name=owner_name, is_owner=True)
    d["comments"] = [_comment_dict(r, seen, reacts, me="", owner_name=owner_name, palette=palette,
                                   can_delete=True, poll=polls.get(r["id"])) for r in crows]
    return _api_json(d)


@api_v1.route("/counts", methods=["GET"])
@require_token("read")
def api_v1_counts():
    db = get_db()
    today = _api_today()
    if today is None:
        return _api_json({"error": "today : format YYYY-MM-DD attendu"}, 400)
    try:
        scope = _api_scope_ids(db, request.args.get("folder"), request.args.get("subtree"))
    except ValueError:
        return _api_json({"error": "dossier introuvable"}, 404)
    rows = _api_live_rows(db, scope)
    c = _tile_counts([{"done": r["done"], "due_date": r["due_date"], "due_end": _row_get(r, "due_end")} for r in rows], today)
    c["history"] = db.execute("SELECT COUNT(*) FROM memo_history").fetchone()[0]
    return _api_json(c)


@api_v1.route("/search", methods=["GET"])
@require_token("read")
def api_v1_search():
    db = get_db()
    q = (request.args.get("q") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    if not q and not tag:
        return _api_json({"error": "q ou tag requis"}, 400)
    bornes = {}
    for k in ("due_from", "due_to", "created_from", "created_to"):
        v = (request.args.get(k) or "").strip()
        if v and not DUE_DATE_RE.match(v):
            return _api_json({"error": k + " : format YYYY-MM-DD attendu"}, 400)
        bornes[k] = v
    try:
        scope = _api_scope_ids(db, request.args.get("folder"), "1")
    except ValueError:
        return _api_json({"error": "dossier introuvable"}, 404)
    words = _search_fold(q).split() if q else []
    out = []
    for m in _api_memo_items(db, _api_live_rows(db, scope)):
        if tag and not _memo_has_hashtag(m, tag):
            continue
        if words and not _search_match(
            words, m.get("title"), m.get("content_text"),
            " ".join(m.get("assignees") or []),
            " ".join(st.get("content", "") for st in (m.get("subtasks") or [])),
            " ".join((u.get("label") or "") + " " + (u.get("url") or "") for u in (m.get("urls") or [])),
        ):
            continue
        dd = m.get("due_date") or ""
        if (bornes["due_from"] or bornes["due_to"]) and not dd:
            continue
        if bornes["due_from"] and dd < bornes["due_from"]:
            continue
        if bornes["due_to"] and dd > bornes["due_to"]:
            continue
        cd = (m.get("created_at") or "")[:10]
        if bornes["created_from"] and cd < bornes["created_from"]:
            continue
        if bornes["created_to"] and cd > bornes["created_to"]:
            continue
        out.append(m)
    page, err, code = _api_paginate(out)
    return _api_json(err, code) if err else _api_json(page)


@api_v1.route("/plan", methods=["GET"])
@require_token("read")
def api_v1_plan():
    """La vue Plan (`renderTreeView`) : dossiers racines → mémos actifs (terminés compris, corbeille
    exclue) puis sous-dossiers ; `count` = mémos NON terminés du sous-arbre ; Inbox = mémos sans dossier."""
    db = get_db()
    projects = db.execute("SELECT id, uid, name, emoji, color, parent_id, position FROM projects ORDER BY position, id").fetchall()
    rows = _api_live_rows(db)
    by_proj = {}
    for r in rows:
        by_proj.setdefault(r["project_id"], []).append(r)
    kids = {}
    for p in projects:
        kids.setdefault(p["parent_id"], []).append(p)

    def memo_row(r):
        d = _api_memo_lite(r)
        try:
            d["assignees"] = json.loads(_row_get(r, "assignees", "[]") or "[]")
        except Exception:
            d["assignees"] = []
        d["location"] = _parse_location(_row_get(r, "location"))
        return d

    def count_active(pid):
        n = sum(1 for r in by_proj.get(pid, []) if not r["done"])
        for c in kids.get(pid, []):
            n += count_active(c["id"])
        return n

    def node(p):
        return {"id": p["id"], "uid": p["uid"] or "", "name": p["name"], "emoji": p["emoji"] or "",
                "color": p["color"] or "", "count": count_active(p["id"]),
                "memos": [memo_row(r) for r in by_proj.get(p["id"], [])],
                "children": [node(c) for c in kids.get(p["id"], [])]}

    return _api_json({"roots": [node(p) for p in kids.get(None, [])],
                      "inbox": {"memos": [memo_row(r) for r in by_proj.get(None, [])]}})


@api_v1.route("/export", methods=["GET"])
@require_token("read")
def api_v1_export():
    return _api_json(_build_export(get_db()))


# ───────────────────────── écriture (scope write) ─────────────────────────

@api_v1.route("/memos", methods=["POST"])
@require_token("write")
def api_v1_create_memo():
    db = get_db()
    data, err, code = _api_translate_write(db, request.get_json(silent=True) or {})
    if err:
        return _api_json(err, code)
    urls = data.pop("urls", None)
    payload, status = _create_memo_core(db, data, source=_api_source())
    if status != 201:
        return _api_json(payload, status)
    g.api_memo_id = payload["id"]
    _notify_api_write(db, payload["id"], "création")   # [NOTIF-CENTER]
    db.commit()
    if isinstance(urls, list):
        memo = db.execute("SELECT * FROM memos WHERE id = ?", (payload["id"],)).fetchone()
        now = datetime.now(timezone.utc).isoformat()
        for u in urls[:MEMO_URLS_MAX]:
            if not isinstance(u, dict):
                continue
            url = _clean_memo_url(u.get("url"))
            if url:
                _insert_memo_url(db, memo, url, _clean_url_label(u.get("label")), "", now)
        db.commit()
    return _api_memo_response(db, payload["id"], 201)


def _api_update(db, existing, data, label="modification"):
    payload, status = _perform_memo_update(db, existing, data, editor="api:" + _api_source(), source=_api_source())
    if status != 200:
        return _api_json(payload, status)
    _notify_api_write(db, existing["id"], label)   # [NOTIF-CENTER]
    db.commit()
    return _api_memo_response(db, existing["id"])


@api_v1.route("/memos/<int:memo_id>", methods=["PATCH"])
@require_token("write")
def api_v1_patch_memo(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    data, err, code = _api_translate_write(db, request.get_json(silent=True) or {})
    if err:
        return _api_json(err, code)
    data.pop("urls", None)
    return _api_update(db, existing, data)


@api_v1.route("/memos/<int:memo_id>/append", methods=["POST"])
@require_token("write")
def api_v1_append_memo(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    data, err, code = _api_translate_write(db, request.get_json(silent=True) or {})
    if err:
        return _api_json(err, code)
    ajout = (data.get("content") or "").strip()
    if not ajout:
        return _api_json({"error": "content ou content_text requis"}, 400)
    return _api_update(db, existing, {"content": (existing["content"] or "") + ajout}, label="ajout de texte")


@api_v1.route("/memos/<int:memo_id>/move", methods=["POST"])
@require_token("write")
def api_v1_move_memo(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    body = request.get_json(silent=True) or {}
    data, err, code = _api_translate_write(db, {"folder_id": body.get("folder_id")})
    if err:
        return _api_json(err, code)
    return _api_update(db, existing, {"project_id": data.get("project_id")}, label="déplacement")


@api_v1.route("/memos/<int:memo_id>/done", methods=["POST"])
@require_token("write")
def api_v1_done_memo(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    return _api_update(db, existing, {"done": True}, label="terminé")


@api_v1.route("/memos/<int:memo_id>/undone", methods=["POST"])
@require_token("write")
def api_v1_undone_memo(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    return _api_update(db, existing, {"done": False}, label="rouvert")


@api_v1.route("/memos/<int:memo_id>/subtasks", methods=["POST"])
@require_token("write")
def api_v1_add_subtask(memo_id):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    body = request.get_json(silent=True) or {}
    content = str(body.get("content") or "").strip()
    if not content:
        return _api_json({"error": "content requis"}, 400)
    try:
        subs = json.loads(existing["subtasks"] or "[]")
    except Exception:
        subs = []
    subs.append({"content": content, "done": bool(body.get("done"))})
    payload, status = _perform_memo_update(db, existing, {"subtasks": subs}, editor="api:" + _api_source(), source=_api_source())
    if status != 200:
        return _api_json(payload, status)
    _notify_api_write(db, memo_id, "sous-tâche ajoutée")   # [NOTIF-CENTER]
    db.commit()
    return _api_memo_response(db, memo_id, 201)


@api_v1.route("/memos/<int:memo_id>/subtasks/<int:n>", methods=["PATCH"])
@require_token("write")
def api_v1_patch_subtask(memo_id, n):
    db = get_db()
    existing = _api_memo_or_404(db, memo_id)
    if not existing:
        return _api_json({"error": "not found"}, 404)
    try:
        subs = json.loads(existing["subtasks"] or "[]")
    except Exception:
        subs = []
    if n < 0 or n >= len(subs):
        return _api_json({"error": "sous-tâche introuvable"}, 404)
    body = request.get_json(silent=True) or {}
    if "done" in body:
        subs[n]["done"] = bool(body.get("done"))
    if "content" in body:
        c = str(body.get("content") or "").strip()
        if not c:
            return _api_json({"error": "content vide"}, 400)
        subs[n]["content"] = c
    return _api_update(db, existing, {"subtasks": subs}, label="sous-tâche")


@api_v1.route("/memos/<int:memo_id>/urls", methods=["POST"])
@require_token("write")
def api_v1_add_url(memo_id):
    db = get_db()
    memo = _api_memo_or_404(db, memo_id)
    if not memo:
        return _api_json({"error": "not found"}, 404)
    data = request.get_json(silent=True) or {}
    url = _clean_memo_url(data.get("url"))
    if not url:
        return _api_json({"error": "Seules les adresses http(s) sont acceptées (2048 caractères max)."}, 400)
    row, err, code = _insert_memo_url(db, memo, url, _clean_url_label(data.get("label")), "",
                                      datetime.now(timezone.utc).isoformat())
    if err:
        return _api_json(err, code)
    db.execute("UPDATE memos SET source = ? WHERE id = ?", (_api_source(), memo_id))
    db.commit()
    return _api_json(_memo_url_dict(row, _owner_name(db)), 201)


@api_v1.route("/memos/<int:memo_id>/urls/<int:url_id>", methods=["DELETE"])
@require_token("write")
def api_v1_delete_url(memo_id, url_id):
    db = get_db()
    if not _api_memo_or_404(db, memo_id):
        return _api_json({"error": "not found"}, 404)
    r = db.execute("SELECT id FROM memo_urls WHERE id = ? AND memo_id = ?", (url_id, memo_id)).fetchone()
    if not r:
        return _api_json({"error": "not found"}, 404)
    db.execute("DELETE FROM memo_urls WHERE id = ?", (url_id,))
    db.execute("UPDATE memos SET updated_at = ?, source = ? WHERE id = ?",
               (datetime.now(timezone.utc).isoformat(), _api_source(), memo_id))
    db.commit()
    return "", 204


@api_v1.route("/memos/<int:memo_id>/comments", methods=["POST"])
@require_token("write")
def api_v1_add_comment(memo_id):
    db = get_db()
    memo = _api_memo_or_404(db, memo_id)
    if not memo:
        return _api_json({"error": "not found"}, 404)
    data = request.get_json(silent=True) or {}
    body = _clean_comment_body(data.get("content") if "content" in data else data.get("body"))
    if not body:
        return _api_json({"error": "content requis"}, 400)
    row = _insert_comment(db, memo, body, "moi")
    db.commit()
    return _api_json(_comment_dict(row, can_delete=True), 201)


@api_v1.route("/memos/<int:memo_id>", methods=["DELETE"])
@require_token("write")
def api_v1_trash_memo(memo_id):
    """Suppression DOUCE (invariant 7) : `deleted_at` posé, jamais de DELETE SQL."""
    db = get_db()
    if not _api_memo_or_404(db, memo_id):
        return _api_json({"error": "not found"}, 404)
    _notify_api_write(db, memo_id, "envoyé à la corbeille")   # [NOTIF-CENTER] avant : la ligne reste visible
    db.execute("UPDATE memos SET deleted_at = ?, source = ? WHERE id = ?",
               (datetime.now(timezone.utc).isoformat(), _api_source(), memo_id))
    db.commit()
    return "", 204


@api_v1.route("/memos/<int:memo_id>/restore", methods=["POST"])
@require_token("write")
def api_v1_restore_memo(memo_id):
    db = get_db()
    row = db.execute(
        "SELECT * FROM memos WHERE id = ? AND COALESCE(deleted_at, '') != ''", (memo_id,)
    ).fetchone()
    if not row:
        return _api_json({"error": "pas en corbeille"}, 404)
    db.execute("UPDATE memos SET deleted_at = '', source = ? WHERE id = ?", (_api_source(), memo_id))
    _notify_api_write(db, memo_id, "restauré")   # [NOTIF-CENTER]
    db.commit()
    return _api_memo_response(db, memo_id)


def _api_folder_dict(db, pid):
    p = db.execute("SELECT id, uid, name, emoji, color, parent_id, position FROM projects WHERE id = ?", (pid,)).fetchone()
    c = {"open": 0, "done": 0}
    for r in db.execute(
        "SELECT done, COUNT(*) AS n FROM memos WHERE project_id = ? AND COALESCE(deleted_at, '') = '' GROUP BY done", (pid,)
    ).fetchall():
        c["done" if r["done"] else "open"] = r["n"]
    return {"id": p["id"], "uid": p["uid"] or "", "name": p["name"], "emoji": p["emoji"] or "",
            "color": p["color"] or "", "parent_id": p["parent_id"], "position": p["position"], "counts": c}


def _api_parent(db, project_id, value):
    pid, err = _resolve_parent(db, project_id, value)
    if err:
        return None, _api_json({"error": err}, 404 if "introuvable" in err else 400)
    return pid, None


@api_v1.route("/folders", methods=["POST"])
@require_token("write")
def api_v1_create_folder():
    db = get_db()
    data = request.get_json(silent=True) or {}
    name = re.sub(r"[<>]", "", str(data.get("name") or "")).strip()[:120]
    if not name:
        return _api_json({"error": "name required"}, 400)
    parent_id, err = _api_parent(db, None, data.get("parent_id"))
    if err:
        return err
    if _sibling_name_taken(db, name, parent_id):
        return _api_json({"error": PROJECT_NAME_TAKEN_MSG}, 409)
    max_pos = db.execute("SELECT COALESCE(MAX(position), -1) FROM projects").fetchone()[0]
    cur = db.execute(
        "INSERT INTO projects (name, color, position, tags, emoji, description, marker_color, parent_id, uid) "
        "VALUES (?, ?, ?, '', ?, '', '', ?, ?)",
        (name, _clean_hex_color(data.get("color"), "") or (str(data.get("color") or "").strip()[:20]),
         max_pos + 1, _clean_emoji(data.get("emoji")), parent_id, str(uuid.uuid4())),
    )
    db.commit()
    return _api_json(_api_folder_dict(db, cur.lastrowid), 201)


@api_v1.route("/folders/<int:folder_id>", methods=["PATCH"])
@require_token("write")
def api_v1_patch_folder(folder_id):
    db = get_db()
    existing = db.execute("SELECT * FROM projects WHERE id = ?", (folder_id,)).fetchone()
    if not existing:
        return _api_json({"error": "not found"}, 404)
    data = request.get_json(silent=True) or {}
    name = re.sub(r"[<>]", "", str(data.get("name", existing["name"]) or "")).strip()[:120]
    if not name:
        return _api_json({"error": "name required"}, 400)
    if "parent_id" in data:
        parent_id, err = _api_parent(db, folder_id, data.get("parent_id"))
        if err:
            return err
    else:
        parent_id = existing["parent_id"]
    if _sibling_name_taken(db, name, parent_id, exclude_id=folder_id):
        return _api_json({"error": PROJECT_NAME_TAKEN_MSG}, 409)
    emoji = _clean_emoji(data.get("emoji", existing["emoji"]))
    color = (_clean_hex_color(data.get("color"), "") or str(data.get("color") or "").strip()[:20]) if "color" in data else (existing["color"] or "")
    db.execute("UPDATE projects SET name = ?, parent_id = ?, emoji = ?, color = ? WHERE id = ?",
               (name, parent_id, emoji, color, folder_id))
    db.commit()
    return _api_json(_api_folder_dict(db, folder_id))


# ───────────────────────── [CC-BOITE] pièces jointes par l'API (base64 ou URL) ─────────────────────────
ATTACH_API_MAX = 15 * 1024 * 1024       # après décodage ; l'UI garde ses 300 Mo (multipart streamé)
ATTACH_API_BODY = 21 * 1024 * 1024      # corps JSON : 15 Mo en base64 (×4/3) + marge
ATTACH_URL_TIMEOUT = 30                 # s — délai GLOBAL, redirections et goutte-à-goutte compris
_MIME_RE = re.compile(r"^[a-z0-9.+-]{1,60}/[a-z0-9.+-]{1,60}$")


def _attach_too_big():
    return {"error": "fichier trop volumineux (15 Mo max par l'API ; au-delà, joins-le depuis l'interface)"}, 413


def _attach_fetch(url):
    """Télécharge `url` pour en faire une pièce jointe. Rend ({url, ctype, body}, None, None) ou (None, err, code).
    Même garde SSRF que [LINK-OG], re-validée à chaque redirection ; un fichier trop gros est REFUSÉ, pas tronqué."""
    fin = time.monotonic() + ATTACH_URL_TIMEOUT
    trop_lent = {"error": "téléchargement trop long (%d s max)" % ATTACH_URL_TIMEOUT}, 504
    seen = url
    for _ in range(OG_MAX_REDIRECTS + 1):
        if not _og_url_allowed(seen):
            return None, {"error": "adresse refusée : http(s) public seulement (ni réseau local, ni hôte introuvable)"}, 400
        reste = fin - time.monotonic()
        if reste <= 0:
            return (None,) + trop_lent
        r = None
        try:
            r = requests.get(seen, timeout=(min(10, reste), reste), allow_redirects=False, stream=True,
                             headers={"User-Agent": OG_UA})
            if r.status_code in (301, 302, 303, 307, 308):
                loc = (r.headers.get("Location") or "").strip()
                if not loc:
                    return None, {"error": "redirection sans destination"}, 502
                seen = urljoin(seen, loc)
                continue
            if r.status_code != 200:
                return None, {"error": "le site a répondu %d" % r.status_code}, 502
            if str(r.headers.get("Content-Length") or "").isdigit() and int(r.headers["Content-Length"]) > ATTACH_API_MAX:
                return (None,) + _attach_too_big()
            body = bytearray()
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > ATTACH_API_MAX:
                    return (None,) + _attach_too_big()
                if time.monotonic() > fin:
                    return (None,) + trop_lent
            if not body:
                return None, {"error": "le site a rendu un fichier vide"}, 502
            return {"url": seen, "ctype": (r.headers.get("Content-Type") or "").split(";")[0].strip().lower(),
                    "body": bytes(body)}, None, None
        except requests.Timeout:
            return (None,) + trop_lent
        except Exception:
            return None, {"error": "téléchargement impossible"}, 502
        finally:
            if r is not None:
                r.close()
    return None, {"error": "trop de redirections"}, 502


def _api_attach(db, memo, raw, filename, mime="", inline=False):
    """Pièce jointe identique à celle de l'UI (`_save_attachment`, table, ligne 📎 du fil). `mime` est INDICATIF :
    il complète un nom sans extension ou un type inconnu ; l'aperçu, lui, vient toujours de la signature."""
    mime = str(mime or "").strip().lower()
    mime = mime if _MIME_RE.match(mime) else ""
    name = str(filename or "").strip() or "fichier"
    if "." not in name and mime:
        name += mimetypes.guess_extension(mime) or ""
    info, err = _save_attachment(FileStorage(stream=io.BytesIO(raw), filename=name))
    if err:
        return {"error": err}, 400
    if mime and info["mime"] == "application/octet-stream":
        info["mime"] = mime
    now = datetime.now(timezone.utc).isoformat()
    cur = db.execute(
        "INSERT INTO attachments (memo_id, memo_uid, filename, orig_name, mime, size, preview, created_at, created_by, share_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', NULL)",
        (memo["id"], memo["uid"], info["filename"], info["orig"], info["mime"], info["size"], 1 if info["preview"] else 0, now))
    att_id = cur.lastrowid
    _attach_log_comment(db, memo, True, [info["orig"]], "moi", None)
    db.execute("UPDATE memos SET updated_at = ?, source = ? WHERE id = ?", (now, _api_source(), memo["id"]))
    inline = bool(inline) and info["preview"] and info["mime"].startswith("image/")
    if inline:
        base = memo["content"] or ""
        if base and not _HTML_TAG_RE.search(base):
            base = _text_to_html(base)      # vieux mémo en texte brut : sinon il serait relu comme du HTML
        base += '<p><img src="/api/attachments/%d" alt="%s"></p>' % (att_id, html.escape(info["orig"], quote=True))
        _perform_memo_update(db, memo, {"content": base}, editor="api:" + _api_source(), source=_api_source())
    _notify_api_write(db, memo["id"], "fichier joint")
    db.commit()
    row = db.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    return dict(_attach_row_dict(row, _owner_attach_url(row)), memo_id=memo["id"], inline=inline), 201


@api_v1.route("/memos/<int:memo_id>/attachments", methods=["GET"])
@require_token("read")
def api_v1_list_attachments(memo_id):
    db = get_db()
    if not _api_memo_or_404(db, memo_id):
        return _api_json({"error": "not found"}, 404)
    return _api_json({"items": _attachments_map(db, [memo_id], _owner_attach_url).get(memo_id, [])})


@api_v1.route("/memos/<int:memo_id>/attachments", methods=["POST"])
@require_token("write", body_max=ATTACH_API_BODY)
def api_v1_add_attachment(memo_id):
    db = get_db()
    memo = _api_memo_or_404(db, memo_id)
    if not memo:
        return _api_json({"error": "not found"}, 404)
    data = request.get_json(silent=True) or {}
    b64 = data.get("content_base64")
    if not str(data.get("filename") or "").strip():
        return _api_json({"error": "filename requis"}, 400)
    if not isinstance(b64, str) or not b64.strip():
        return _api_json({"error": "content_base64 requis"}, 400)
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", re.sub(r"^data:[^,]{0,200},", "", b64)), validate=True)
    except ValueError:
        return _api_json({"error": "content_base64 : base64 invalide"}, 400)
    if len(raw) > ATTACH_API_MAX:
        return _api_json(*_attach_too_big())
    return _api_json(*_api_attach(db, memo, raw, data["filename"], data.get("mime"), data.get("inline") is True))


@api_v1.route("/memos/<int:memo_id>/attachments/from-url", methods=["POST"])
@require_token("write")
def api_v1_add_attachment_from_url(memo_id):
    db = get_db()
    memo = _api_memo_or_404(db, memo_id)
    if not memo:
        return _api_json({"error": "not found"}, 404)
    data = request.get_json(silent=True) or {}
    got, err, code = _attach_fetch(str(data.get("url") or "").strip())
    if err:
        return _api_json(err, code)
    memo = _api_memo_or_404(db, memo_id)       # relu : jusqu'à 30 s ont passé, le contenu a pu changer
    if not memo:
        return _api_json({"error": "not found"}, 404)
    name = str(data.get("filename") or "").strip() or os.path.basename(unquote(urlparse(got["url"]).path))
    return _api_json(*_api_attach(db, memo, got["body"], name, got["ctype"], data.get("inline") is True))


# ───────────────────────── [CC-BOITE] la boîte, côté jeton ─────────────────────────

@api_v1.route("/box", methods=["GET"])
@require_token("read")
def api_v1_box_list():
    return _api_json(_box_list(get_db(), request.args))


@api_v1.route("/box", methods=["POST"])
@require_token("write")
def api_v1_box_post():
    data = request.get_json(silent=True) or {}
    sender = BOX_SENDER_BY_SOURCE.get(_api_source()) or _box_name(g.api_token["name"])[:BOX_NAME_MAX]
    if data.get("sender") and _box_name(data["sender"]) != _box_name(sender):
        return _api_json({"error": "sender est déduit du jeton (« %s »)" % sender}, 400)
    return _api_json(*_box_post(get_db(), data, sender))


@api_v1.route("/box/<int:msg_id>/read", methods=["POST"])
@require_token("write")
def api_v1_box_read(msg_id):
    return _api_json(*_box_mark_one(get_db(), msg_id))


@api_v1.route("/box/read", methods=["POST"])
@require_token("write")
def api_v1_box_read_many():
    """Par lot : `box_read` marque jusqu'à 50 messages, or le quota est de 30 écritures par minute."""
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > BOX_LIMIT or not all(type(i) is int for i in ids):
        return _api_json({"error": "ids : 1 à %d entiers" % BOX_LIMIT}, 400)
    db = get_db()
    if not _box_mark(db, ids):
        return _api_json({"error": "message introuvable"}, 404)
    return _api_json({"unread": _box_unread(db)})


app.register_blueprint(api_v1)


# ───────────────────────── [CC-BOITE] boîte de messages entre agents ─────────────────────────
# Cowork, Claude Code et Fabien s'écrivent ici au lieu de passer par le copier-coller. Deux portes,
# un seul code : `/api/box` (page owner, derrière Authelia) et `/api/v1/box` (jeton, MCP). Noms en
# texte libre borné. Volatile comme `notifications` : JAMAIS exportée ; aucune suppression.
BOX_NAME_MAX = 32
BOX_SUBJECT_MAX = 200
BOX_BODY_MAX = 200 * 1024
BOX_LIMIT = 50
# Côté jeton, l'expéditeur est DÉDUIT (un agent ne signe pas « fabien ») ; autre source = nom du jeton.
BOX_SENDER_BY_SOURCE = {"claude-chat": "cowork", "claude-code": "cc"}


def _box_name(v):
    return re.sub(r"\s+", " ", str(v or "")).strip().lower()


def _box_dict(r):
    return {k: r[k] for k in ("id", "sender", "recipient", "subject", "body", "memo_id", "memo_title", "created_at", "read_at")}


_BOX_SELECT = ("SELECT b.*, m.title AS memo_title FROM agent_messages b "
               "LEFT JOIN memos m ON m.id = b.memo_id AND COALESCE(m.deleted_at, '') = '' ")


def _box_unread(db, where="1", args=()):
    return db.execute("SELECT COUNT(*) FROM agent_messages b WHERE b.read_at IS NULL AND " + where, args).fetchone()[0]


def _box_list(db, q):
    """`{items, unread}` : les `limit` (≤ 50) plus récents, le plus récent en DERNIER ; `unread` = non lus
    des mêmes to/from, au-delà de la page."""
    where, args = ["1"], []
    for param, col in (("to", "recipient"), ("from", "sender")):
        if (q.get(param) or "").strip():
            where.append("b.%s = ?" % col)
            args.append(_box_name(q.get(param)))
    w = " AND ".join(where)
    try:
        limit = max(1, min(BOX_LIMIT, int(q.get("limit") or BOX_LIMIT)))
    except (TypeError, ValueError):
        limit = BOX_LIMIT
    lus = " AND b.read_at IS NULL" if q.get("unread") in ("1", "true") else ""
    rows = db.execute(_BOX_SELECT + "WHERE " + w + lus + " ORDER BY b.id DESC LIMIT ?", args + [limit]).fetchall()
    return {"items": [_box_dict(r) for r in reversed(rows)], "unread": _box_unread(db, w, args)}


def _box_post(db, data, sender):
    """Rend (payload, code)."""
    sender, recipient = _box_name(sender), _box_name(data.get("recipient"))
    subject = re.sub(r"\s+", " ", str(data.get("subject") or "")).strip()
    body = str(data.get("body") or "").strip()
    for champ, v in (("sender", sender), ("recipient", recipient)):
        if not v or len(v) > BOX_NAME_MAX:
            return {"error": "%s : 1 à %d caractères" % (champ, BOX_NAME_MAX)}, 400
    if not subject or len(subject) > BOX_SUBJECT_MAX:
        return {"error": "subject : 1 à %d caractères" % BOX_SUBJECT_MAX}, 400
    if not body:
        return {"error": "body requis"}, 400
    if len(body.encode("utf-8")) > BOX_BODY_MAX:
        return {"error": "message trop long (%d Ko max)" % (BOX_BODY_MAX // 1024)}, 413
    memo_id = data.get("memo_id")
    if memo_id is not None:
        if not isinstance(memo_id, int) or isinstance(memo_id, bool):
            return {"error": "memo_id invalide"}, 400
        if not _api_memo_or_404(db, memo_id):
            return {"error": "mémo introuvable"}, 404
    cur = db.execute(
        "INSERT INTO agent_messages (sender, recipient, subject, body, memo_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (sender, recipient, subject, body, memo_id, datetime.now(timezone.utc).isoformat()))
    db.commit()
    return _box_dict(db.execute(_BOX_SELECT + "WHERE b.id = ?", (cur.lastrowid,)).fetchone()), 201


def _box_mark(db, ids):
    """Marque lus, tout ou rien ; la première lecture fait foi. Faux si un id est inconnu."""
    ids = list(dict.fromkeys(ids))
    ph = ",".join("?" * len(ids))
    if db.execute("SELECT COUNT(*) FROM agent_messages WHERE id IN (%s)" % ph, ids).fetchone()[0] != len(ids):
        return False
    db.execute("UPDATE agent_messages SET read_at = ? WHERE read_at IS NULL AND id IN (%s)" % ph,
               [datetime.now(timezone.utc).isoformat()] + ids)
    db.commit()
    return True


def _box_mark_one(db, msg_id):
    if not _box_mark(db, [msg_id]):
        return {"error": "message introuvable"}, 404
    return _box_dict(db.execute(_BOX_SELECT + "WHERE b.id = ?", (msg_id,)).fetchone()), 200


@app.route("/api/box", methods=["GET"])
def box_list():
    return jsonify(_box_list(get_db(), request.args))


@app.route("/api/box", methods=["POST"])
def box_post():
    data = request.get_json(silent=True) or {}
    payload, code = _box_post(get_db(), data, data.get("sender") or "fabien")
    return jsonify(payload), code


@app.route("/api/box/<int:msg_id>/read", methods=["POST"])
def box_read(msg_id):
    payload, code = _box_mark_one(get_db(), msg_id)
    return jsonify(payload), code


# ───────────────────────── gestion des jetons — OWNER, derrière Authelia (pas sous /api/v1) ─────────────────────────

@app.route("/api/tokens", methods=["GET"])
def list_api_tokens():
    db = get_db()
    return jsonify([_api_token_dict(r) for r in db.execute("SELECT * FROM api_tokens ORDER BY id").fetchall()])


@app.route("/api/tokens", methods=["POST"])
def create_api_token():
    data = request.get_json(silent=True) or {}
    name = re.sub(r"[<>]", "", str(data.get("name") or "")).strip()[:80]
    scopes = str(data.get("scopes") or "read").strip().replace(" ", "")
    source = str(data.get("source") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    if scopes not in API_SCOPES:
        return jsonify({"error": "scopes : 'read' ou 'read,write'"}), 400
    if source not in API_SOURCES:
        return jsonify({"error": "source invalide"}), 400
    expires = _clean_api_expires(data.get("expires_at"))
    if expires is None:
        return jsonify({"error": "expires_at : date ou instant ISO attendu"}), 400
    db = get_db()
    row, plain = _api_token_new(db, name, scopes, source, expires)
    db.commit()
    out = _api_token_dict(row)
    out["token"] = plain   # affiché UNE fois ; jamais relisible ensuite
    return jsonify(out), 201


@app.route("/api/tokens/<int:token_id>", methods=["DELETE"])
def revoke_api_token(token_id):
    db = get_db()
    row = db.execute("SELECT id FROM api_tokens WHERE id = ?", (token_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    db.execute("UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND COALESCE(revoked_at, '') = ''",
               (datetime.now(timezone.utc).isoformat(), token_id))
    db.commit()
    return "", 204


@app.route("/api/tokens/audit", methods=["GET"])
def list_api_audit():
    db = get_db()
    try:
        limit = max(1, min(500, int(request.args.get("limit") or 50)))
    except (TypeError, ValueError):
        limit = 50
    tid = request.args.get("token_id")
    if tid:
        try:
            rows = db.execute("SELECT * FROM api_audit WHERE token_id = ? ORDER BY id DESC LIMIT ?", (int(tid), limit)).fetchall()
        except ValueError:
            return jsonify({"error": "token_id invalide"}), 400
    else:
        rows = db.execute("SELECT * FROM api_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return jsonify([dict(r) for r in rows])


try:
    _purge_api_audit()
    _purge_notifications()
except Exception:
    pass


init_db()
os.makedirs(DERIVED_DIR, exist_ok=True)  # [IMAGE-THUMBS] dossier des dérivées (même volume)
threading.Thread(target=_backup_loop, daemon=True).start()
threading.Thread(target=_backfill_image_meta, daemon=True).start()  # [PHOTO-MAP]
threading.Thread(target=_backfill_og, daemon=True).start()  # [LINK-OG] sweep des aperçus manquants
threading.Thread(target=_backfill_derived, daemon=True).start()  # [IMAGE-THUMBS]
threading.Thread(target=_pdf_loop, daemon=True).start()  # [MEMO-PDF v2] sweep des PDF périmés
