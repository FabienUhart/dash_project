"""[CC-BOITE] Panneau « Boîte agents » de la barre latérale, et image jointe insérée dans un mémo.

Ce que ces parcours PROTÈGENT :
- l'entrée est sous le dossier « Idées » (repli : après Fichiers), avec le nombre de non-lus ;
- messages chronologiques, markdown rendu SANS jamais interpréter de HTML (un agent n'injecte rien) ;
- « Marquer lu » et le badge suivent ; Fabien poste lui-même ; aucune suppression proposée ;
- l'image `inline` s'affiche chez l'owner, survit à l'éditeur, et passe par l'URL du jeton chez un invité.
"""
import base64
import io

import pytest
import requests
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e
_A_PURGER = []


@pytest.fixture(autouse=True)
def _nettoyer(live_server):
    yield
    for it in requests.get(live_server + "/api/box", timeout=5).json()["items"]:
        requests.post(live_server + "/api/box/%d/read" % it["id"], timeout=5)
    while _A_PURGER:
        requests.delete(live_server + _A_PURGER.pop(), timeout=5)


def _msg(live_server, **kw):
    r = requests.post(live_server + "/api/box", timeout=5, json=dict(
        {"sender": "cowork", "recipient": "cc", "subject": "Sujet", "body": "Corps"}, **kw))
    assert r.status_code == 201, r.text
    return r.json()


def _boot(page, live_server, largeur=1280):
    page.set_viewport_size({"width": largeur, "height": 850})
    page.goto(live_server + "/", wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")


def test_panneau_affichage_badge_marquer_lu_et_poster(page, live_server, console_errors):
    mid = requests.post(live_server + "/api/memos", json={"title": "Mémo du lot"}, timeout=5).json()["id"]
    _A_PURGER.extend(["/api/trash/%d" % mid, "/api/memos/%d" % mid])
    _msg(live_server, subject="Premier", memo_id=mid,
         body="## Titre\n\n**gras** et `code`\n\n- un\n- deux\n\n<img src=x onerror=\"window.__pwn=1\"> [lien](https://ok.test) [non](javascript:alert(1))\n\n```\na < b\n```")
    _msg(live_server, sender="cc", recipient="cowork", subject="Second")
    _boot(page, live_server)
    entree = page.locator("nav#sidebar .box-nav")
    expect(entree).to_have_count(1)
    expect(entree.locator(".count")).to_have_text("2")
    entree.click()
    dlg = page.locator("#box-dialog")
    msgs = dlg.locator(".box-msg")
    expect(msgs).to_have_count(2)
    expect(msgs.nth(0).locator(".box-subject")).to_have_text("Premier")
    expect(msgs.nth(0)).to_contain_text("cowork → cc")
    corps = msgs.nth(0).locator(".box-body")
    expect(corps.locator("strong")).to_have_text("gras")
    expect(corps.locator("li")).to_have_count(2)
    expect(corps.locator("pre")).to_have_text("a < b")
    expect(corps.locator("a")).to_have_count(1)
    assert corps.locator("img").count() == 0 and page.evaluate("() => window.__pwn") is None
    expect(dlg.get_by_text("Supprimer")).to_have_count(0)
    # marquer lu
    msgs.nth(0).get_by_role("button", name="Marquer lu").click()
    expect(msgs.nth(0).get_by_role("button", name="Marquer lu")).to_have_count(0)
    expect(entree.locator(".count")).to_have_text("1")
    # Fabien poste
    dlg.locator("#box-to").fill("cc")
    dlg.locator("#box-subject").fill("GO")
    dlg.locator("#box-text").fill("Tu peux y aller")
    dlg.get_by_role("button", name="Envoyer").click()
    expect(msgs).to_have_count(3)
    expect(msgs.nth(2)).to_contain_text("fabien → cc")
    expect(dlg.locator("#box-text")).to_have_value("")
    # le mémo lié s'ouvre
    msgs.nth(0).locator(".box-memo").click()
    expect(page.locator("#memo-view-dialog")).to_contain_text("Mémo du lot")
    assert console_errors == []


def test_entree_sous_idees_et_en_mobile(page, live_server, console_errors):
    pid = requests.post(live_server + "/api/projects", json={"name": "Idées"}, timeout=5).json()["id"]
    _A_PURGER.append("/api/projects/%d" % pid)
    _boot(page, live_server)
    assert page.evaluate("(id) => document.querySelector(\"nav#sidebar [data-proj-id='\" + id + \"']\").nextElementSibling.classList.contains('box-nav')", pid)
    expect(page.locator("nav#sidebar .box-nav")).to_have_count(1)
    expect(page.locator("nav#sidebar .box-nav .count")).to_be_hidden()   # rien à lire : pas de badge
    _boot(page, live_server, 412)
    page.click("#folders-btn")
    page.locator("#fs-shortcuts .cat-item", has_text="Boîte agents").click()
    boite = page.locator("#box-dialog").bounding_box()
    assert boite["x"] >= 0 and boite["x"] + boite["width"] <= 412
    assert console_errors == []


def test_image_inline_owner_editeur_et_invite(page, live_server, console_errors):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (2400, 60), (10, 120, 200)).save(buf, "PNG")
    pid = requests.post(live_server + "/api/projects", json={"name": "Boîte image"}, timeout=5).json()["id"]
    mid = requests.post(live_server + "/api/memos", json={"title": "Avec image", "content": "<p>texte</p>", "project_id": pid}, timeout=5).json()["id"]
    jeton = requests.post(live_server + "/api/tokens", json={"name": "t", "scopes": "read,write", "source": "claude-code"}, timeout=5).json()
    _A_PURGER.extend(["/api/projects/%d" % pid, "/api/trash/%d" % mid, "/api/memos/%d" % mid, "/api/tokens/%d" % jeton["id"]])
    r = requests.post(live_server + "/api/v1/memos/%d/attachments" % mid, timeout=5, headers={"Authorization": "Bearer " + jeton["token"]},
                      json={"filename": "p.png", "content_base64": base64.b64encode(buf.getvalue()).decode(), "inline": True})
    assert r.status_code == 201 and r.json()["inline"], r.text
    src = r.json()["url"]
    _boot(page, live_server)
    page.evaluate("(id) => openMemoRead(state.memos.find(m => m.id === id))", mid)
    img = page.locator("#memo-view-dialog .mv-body img")
    expect(img).to_have_attribute("src", src)
    page.wait_for_function("() => { const i = document.querySelector('#memo-view-dialog .mv-body img'); return i.complete && i.naturalWidth > 0; }")
    assert page.evaluate("() => { const s = document.querySelector('#memo-view-dialog .mv-scroll'); return s.scrollWidth - s.clientWidth; }") <= 0
    # l'éditeur ne la perd pas
    page.locator("#memo-view-dialog .mv-edit").click()
    expect(page.locator("#quill-editor .ql-editor img")).to_have_attribute("src", src)
    assert src in page.evaluate("() => quillInstance.root.innerHTML")
    # l'invité la reçoit par l'URL de SON jeton
    share = requests.post(live_server + "/api/shares", json={"kind": "project", "target_id": pid}, timeout=5).json()
    tok = share["token"]
    demandes = []
    page.on("request", lambda q: demandes.append(q.url))
    page.goto(live_server + "/share/" + tok, wait_until="networkidle")
    attendu = "/share/%s/attachment/%s" % (tok, src.rsplit("/", 1)[1])
    expect(page.locator("img[src='%s']" % attendu).first).to_be_attached()
    assert not [u for u in demandes if "/api/attachments/" in u]
    requests.delete(live_server + "/api/shares/%d" % share["id"], timeout=5)
    assert console_errors == []
