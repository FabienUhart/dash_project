"""[CC-BOITE] volet 2 — pièces jointes par l'API v1 (base64 ou URL), même stockage que l'UI.

Ce que ces tests PROTÈGENT :
- la pièce est EXACTEMENT celle de l'interface (même table, même fichier, même ligne 📎 du fil) ;
- plafond 15 Mo après décodage, message clair, rien d'écrit au-delà ;
- `preview` vient de la SIGNATURE, jamais du mime annoncé (anti-XSS) ;
- par URL : http/https publics seulement, chaque redirection re-validée (SSRF), dépassement refusé (pas tronqué) ;
- `inline=true` : balise <img> en fin de contenu, conservée par une réécriture via l'API, et seulement elle.
"""
import base64
import io
import os

import pytest

pytestmark = pytest.mark.unit

try:
    from PIL import Image
except ImportError:                                       # pragma: no cover
    Image = None


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


def _b64(raw):
    return base64.b64encode(raw).decode()


@pytest.fixture
def h(client):
    t = client.post("/api/tokens", json={"name": "scribe", "scopes": "read,write", "source": "claude-code"}).get_json()
    return {"Authorization": "Bearer " + t["token"]}


@pytest.fixture
def memo(client):
    return client.post("/api/memos", json={"title": "Porteur", "content": "<p>avant</p>"}).get_json()["id"]


def _contenu(client, mid):
    return [m for m in client.get("/api/memos").get_json() if m["id"] == mid][0]["content"]


def _joindre(client, h, mid, **kw):
    return client.post("/api/v1/memos/%d/attachments" % mid, json=kw, headers=h)


def _fichiers(app_module):
    d = app_module.UPLOAD_DIR
    return [f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f))] if os.path.isdir(d) else []


def test_joindre_comme_l_interface(client, h, memo):
    r = _joindre(client, h, memo, filename="notes été.txt", content_base64=_b64("bonjour".encode()))
    assert r.status_code == 201, r.data
    a = r.get_json()
    assert a["orig_name"] == "notes été.txt" and a["size"] == 7 and a["mime"] == "text/plain"
    assert a["url"] == "/api/attachments/%d" % a["id"] and a["preview"] is False and a["inline"] is False
    ui = client.get("/api/memos/%d/attachments" % memo).get_json()
    assert [x["id"] for x in ui] == [a["id"]]
    assert client.get(a["url"]).data == b"bonjour"
    assert client.get("/api/v1/memos/%d/attachments" % memo, headers=h).get_json()["items"] == ui
    fil = client.get("/api/memos/%d/comments" % memo).get_data(as_text=True)
    assert "a ajout" in fil, "même ligne de journal que l'UI"
    assert _contenu(client, memo) == "<p>avant</p>"


def test_grand_corps_accepte_et_plafond_15_mo(client, h, memo, app_module):
    assert _joindre(client, h, memo, filename="gros.bin", content_base64=_b64(b"x" * (2 * 1024 * 1024))).status_code == 201
    pile = app_module.ATTACH_API_MAX
    assert pile == 15 * 1024 * 1024
    assert _joindre(client, h, memo, filename="pile.bin", content_base64=_b64(b"x" * pile)).status_code == 201
    avant = _fichiers(app_module)
    r = _joindre(client, h, memo, filename="trop.bin", content_base64=_b64(b"x" * (pile + 1)))
    assert r.status_code == 413 and "15 Mo" in r.get_json()["error"]
    r = _joindre(client, h, memo, filename="trop.bin", content_base64=_b64(b"x" * (pile + 3_000_000)))
    assert r.status_code == 413 and "15 Mo" in r.get_json()["error"]
    assert _fichiers(app_module) == avant, "rien d'écrit"
    # le plafond de 256 Ko reste en place ailleurs
    assert client.post("/api/v1/memos", json={"content": "x" * 300_000}, headers=h).status_code == 413


@pytest.mark.parametrize("kw", [
    {"content_base64": "YQ=="}, {"filename": "a.txt"}, {"filename": "a.txt", "content_base64": ""},
    {"filename": "a.txt", "content_base64": "pas du base64 !"}, {"filename": "a.txt", "content_base64": 12},
])
def test_entrees_invalides_400(client, h, memo, kw):
    r = _joindre(client, h, memo, **kw)
    assert r.status_code == 400 and r.get_json()["error"]


def test_portes(client, h, memo):
    lecteur = client.post("/api/tokens", json={"name": "l", "scopes": "read", "source": "cli"}).get_json()["token"]
    kw = {"filename": "a.txt", "content_base64": "YQ=="}
    assert client.post("/api/v1/memos/%d/attachments" % memo, json=kw).status_code == 401
    assert _joindre(client, {"Authorization": "Bearer " + lecteur}, memo, **kw).status_code == 403
    assert _joindre(client, h, 99999, **kw).status_code == 404
    client.delete("/api/memos/%d" % memo)
    assert _joindre(client, h, memo, **kw).status_code == 404, "corbeille"
    assert client.delete("/api/v1/memos/%d/attachments" % memo, headers=h).status_code == 405, "pas de suppression"


def test_mime_indicatif_la_signature_decide(client, h, memo):
    a = _joindre(client, h, memo, filename="faux.png", mime="image/png", content_base64=_b64(b"<script>1</script>")).get_json()
    assert a["preview"] is False
    r = client.get(a["url"])
    assert "attachment" in r.headers["Content-Disposition"], "jamais servi inline"
    a = _joindre(client, h, memo, filename="rapport", mime="application/json", content_base64=_b64(b"{}")).get_json()
    assert a["mime"] == "application/json" and a["orig_name"] == "rapport.json"
    a = _joindre(client, h, memo, filename="photo", mime="image/png", content_base64=_b64(_png())).get_json()
    assert a["preview"] is True and a["mime"] == "image/png"


def test_inline_ajoute_l_image_et_survit_a_l_api(client, h, memo):
    a = _joindre(client, h, memo, filename='ph"o.png', content_base64=_b64(_png()), inline=True).get_json()
    assert a["inline"] is True
    c = _contenu(client, memo)
    assert c.startswith("<p>avant</p>") and c.count("<img") == 1 and 'src="/api/attachments/%d"' % a["id"] in c
    r = client.patch("/api/v1/memos/%d" % memo, headers=h, json={
        "content": c + '<img src="https://pisteur.test/x.png"><img src="javascript:alert(1)"><img src="/api/attachments/1" onerror="x()">'})
    c2 = r.get_json()["content"]
    assert 'src="/api/attachments/%d"' % a["id"] in c2
    assert "pisteur" not in c2 and "javascript" not in c2 and "onerror" not in c2
    # un fichier qui n'est pas une image : joint, mais pas inséré
    b = _joindre(client, h, memo, filename="a.txt", content_base64="YQ==", inline=True).get_json()
    assert b["inline"] is False and "/api/attachments/%d" % b["id"] not in _contenu(client, memo)


def test_inline_sur_un_memo_en_texte_brut(client, h):
    mid = client.post("/api/memos", json={"content": "1 < 2\nsuite"}).get_json()["id"]
    _joindre(client, h, mid, filename="p.png", content_base64=_b64(_png()), inline=True)
    c = _contenu(client, mid)
    assert c.startswith("<p>1 &lt; 2<br>suite</p>") and "<img" in c


# ------------------------------------------------------------------ par URL


class _Rep:
    def __init__(self, body=b"", code=200, headers=None):
        self.status_code, self._b, self.headers = code, body, headers or {}

    def iter_content(self, n):
        for i in range(0, len(self._b), n):
            yield self._b[i:i + n]

    def close(self):
        pass


@pytest.fixture
def web(app_module, monkeypatch):
    """Faux internet : {url: _Rep | Exception} ; tout hôte *.test est public, `lan.test` est privé."""
    import ipaddress
    pages, vus = {}, []

    def _get(url, **kw):
        vus.append(url)
        assert kw["allow_redirects"] is False and kw["stream"] is True
        r = pages[url]
        if isinstance(r, Exception):
            raise r
        return r

    def _resolve(host):
        try:
            return [ipaddress.ip_address(host)]
        except ValueError:
            return [ipaddress.ip_address("192.168.1.39" if host == "lan.test" else "93.184.216.34")]

    monkeypatch.setattr(app_module.requests, "get", _get)
    monkeypatch.setattr(app_module, "_og_resolve", _resolve)
    pages["vus"] = vus
    return pages


def _depuis(client, h, mid, **kw):
    return client.post("/api/v1/memos/%d/attachments/from-url" % mid, json=kw, headers=h)


def test_url_telecharge_suit_les_redirections(client, h, memo, web):
    web["https://a.test/x"] = _Rep(code=302, headers={"Location": "https://b.test/dir/ma%20photo.png?v=2"})
    web["https://b.test/dir/ma%20photo.png?v=2"] = _Rep(_png(), headers={"Content-Type": "image/png"})
    r = _depuis(client, h, memo, url="https://a.test/x", inline=True)
    assert r.status_code == 201, r.data
    a = r.get_json()
    assert a["orig_name"] == "ma photo.png" and a["preview"] is True and a["inline"] is True
    assert client.get(a["url"]).data == _png()


def test_url_nom_choisi_ou_deduit(client, h, memo, web):
    web["https://a.test/"] = _Rep(b"%PDF-1.4 x", headers={"Content-Type": "application/pdf; charset=x"})
    assert _depuis(client, h, memo, url="https://a.test/").get_json()["orig_name"] == "fichier.pdf"
    assert _depuis(client, h, memo, url="https://a.test/", filename="billet").get_json()["orig_name"] == "billet.pdf"


@pytest.mark.parametrize("url", ["ftp://a.test/x", "file:///etc/passwd", "http://127.0.0.1:8099/api/export",
                                 "http://169.254.169.254/", "http://lan.test/x", "", None])
def test_url_interdite_sans_aucun_appel(client, h, memo, web, url):
    r = _depuis(client, h, memo, url=url)
    assert r.status_code == 400 and r.get_json()["error"] and web["vus"] == []


def test_url_redirigee_vers_le_reseau_local_refusee(client, h, memo, web):
    web["https://a.test/x"] = _Rep(code=302, headers={"Location": "http://lan.test/admin"})
    assert _depuis(client, h, memo, url="https://a.test/x").status_code == 400
    assert web["vus"] == ["https://a.test/x"]


def test_url_plafond_erreurs_et_delai(client, h, memo, web, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ATTACH_API_MAX", 1000)
    web["https://a.test/annonce"] = _Rep(b"x", headers={"Content-Length": "5000"})
    web["https://a.test/ment"] = _Rep(b"x" * 1001)
    web["https://a.test/404"] = _Rep(b"non", code=404)
    web["https://a.test/lent"] = app_module.requests.Timeout("lent")
    web["https://a.test/vide"] = _Rep(b"")
    web["https://a.test/boucle"] = _Rep(code=302, headers={"Location": "https://a.test/boucle"})
    for chemin, code in (("annonce", 413), ("ment", 413), ("404", 502), ("lent", 504), ("vide", 502), ("boucle", 502)):
        r = _depuis(client, h, memo, url="https://a.test/" + chemin)
        assert r.status_code == code and r.get_json()["error"], chemin
    assert client.get("/api/memos/%d/attachments" % memo).get_json() == []
    # goutte-à-goutte : le délai est GLOBAL, pas par morceau
    monkeypatch.setattr(app_module, "ATTACH_URL_TIMEOUT", -1)
    web["https://a.test/ok"] = _Rep(b"ok")
    assert _depuis(client, h, memo, url="https://a.test/ok").status_code == 504
