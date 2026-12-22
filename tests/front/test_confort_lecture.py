"""[CONFORT-LECTURE] Retrouver dans l'arbre, agrandir et lire, lecture par défaut.

Brief Cowork du 22/12/2026 (mémos Dash #676 [TREE-REVEAL] et #677 [LECTURE-LARGE]).

Ce que ces parcours PROTÈGENT :

A. **revealInTree(folderId)** : ouvrir un dossier (ou un mémo) déplie la branche de l'arbre de
   gauche, fait défiler la sidebar jusqu'à lui SEULEMENT s'il est hors de vue, et le surligne un
   instant (classe `tree-reveal`, retirée ensuite). Le **cadenas** de l'en-tête « 📂 Dossiers »
   coupe ce suivi, réglage mémorisé (`treeFollow`) ; le bouton **Retrouver** (viseur) du dossier et
   de la fiche le fait à la demande. **Fil d'Ariane** cliquable sous le titre du dossier et dans la
   fiche, calculé depuis l'arbre chargé.
B. **Fiche de lecture** : Agrandir (classe `mv-full`, CSS seulement — invariant 8), Échap
   plein écran → normal → fermé ; largeur (étroit / moyen / large) et taille du texte (A- / A+)
   mémorisées ; mode lecture (la barre et les métadonnées s'effacent au défilement).
C. **Lecture par défaut** : la liste MÉMOS de droite, la carte, la recherche et les liens entre
   mémos ouvrent la FICHE DE LECTURE ; double-clic dans le texte ou ✎ = édition. Une création
   ouvre toujours l'éditeur.
"""
import pytest
import requests
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

BUREAU = {"width": 1280, "height": 800}
MOBILE = {"width": 412, "height": 915}

_PROJETS, _MEMOS = [], []


@pytest.fixture(autouse=True)
def _nettoyer(live_server):
    _PROJETS.clear(); _MEMOS.clear()
    yield
    for mid in _MEMOS:
        for url in ("/api/memos/%d", "/api/trash/%d"):
            try:
                requests.delete(live_server + url % mid, timeout=5)
            except Exception:
                pass
    for pid in reversed(_PROJETS):
        try:
            requests.delete(live_server + "/api/projects/%d" % pid, timeout=5)
        except Exception:
            pass
    _PROJETS.clear(); _MEMOS.clear()


def _projet(live_server, nom, parent=None):
    r = requests.post(live_server + "/api/projects", json={"name": nom}, timeout=5)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    _PROJETS.append(pid)
    if parent:
        r = requests.put(live_server + "/api/projects/%d" % pid, json={"parent_id": parent}, timeout=5)
        assert r.status_code == 200, r.text
    return pid


def _memo(live_server, titre, pid=None, contenu=None):
    body = {"title": titre, "content": contenu or ("<p>" + titre + " — texte de lecture.</p>")}
    if pid:
        body["project_id"] = pid
    r = requests.post(live_server + "/api/memos", json=body, timeout=5)
    assert r.status_code in (200, 201), r.text
    _MEMOS.append(r.json()["id"])
    return r.json()["id"]


def _arbre(live_server, remplissage=30):
    """Mine › Loisir › Achat, précédé de `remplissage` dossiers racine (arbre long : Achat hors de vue)."""
    for i in range(remplissage):
        _projet(live_server, "CL %02d remplissage" % i)
    mine = _projet(live_server, "ZZ Mine")
    loisir = _projet(live_server, "Loisir", parent=mine)
    achat = _projet(live_server, "Achat", parent=loisir)
    return mine, loisir, achat


def _boot(page, live_server, viewport=BUREAU, storage=None):
    page.set_viewport_size(viewport)
    page.goto(live_server + "/", wait_until="domcontentloaded")
    if storage:
        page.evaluate("(s) => { Object.entries(s).forEach(([k, v]) => localStorage.setItem(k, v)); }", storage)
        page.reload(wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")
    page.wait_for_selector("#folders-btn" if viewport is MOBILE else "nav#sidebar .cat-item", timeout=10_000)
    page.wait_for_timeout(300)


def _replier(*ids):
    return {"sbProjOpen:%d" % i: "0" for i in ids}


def _item(page, pid):
    return page.locator("nav#sidebar .cat-item[data-proj-id='%d']" % pid)


def _dans_la_vue(page, pid):
    return page.evaluate("""(pid) => {
      const it = document.querySelector("nav#sidebar .cat-item[data-proj-id='" + pid + "']");
      if (!it) return false;
      const nav = document.getElementById('sidebar').getBoundingClientRect();
      const r = it.getBoundingClientRect();
      return r.top >= nav.top - 1 && r.bottom <= nav.bottom + 1 && r.height > 0;
    }""", pid)


def _ouvrir_dossier(page, pid):
    page.evaluate("(id) => openFolderFromSearch(id)", pid)   # le chemin de la recherche
    page.wait_for_timeout(150)


_BRUIT_404 = "the server responded with a status of 404"


def _erreurs_js(errors):
    return [e for e in errors if _BRUIT_404 not in e]


# ============================================================ A. retrouver dans l'arbre


def test_reveal_deplie_defile_et_surligne(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server)
    _boot(page, live_server, storage=_replier(mine, loisir))
    assert _item(page, achat).count() == 0, "préparation : la branche doit être repliée"
    _ouvrir_dossier(page, achat)
    expect(_item(page, achat)).to_have_count(1)
    assert page.evaluate("(ids) => ids.map(i => localStorage.getItem('sbProjOpen:' + i))", [mine, loisir]) == ["1", "1"]
    expect(_item(page, achat)).to_have_class(__import__("re").compile(r"\btree-reveal\b"))
    page.wait_for_timeout(900)   # défilement doux
    assert _dans_la_vue(page, achat), "le dossier doit être amené dans la zone visible de la sidebar"
    page.wait_for_timeout(2200)
    assert "tree-reveal" not in (_item(page, achat).get_attribute("class") or ""), \
        "le surlignage est bref, pas permanent"
    assert _erreurs_js(console_errors) == []


def test_reveal_ne_defile_pas_si_deja_visible(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=0)
    # fenêtre haute : la base est partagée, les dossiers laissés par d'autres fichiers allongent la sidebar
    _boot(page, live_server, viewport={"width": 1280, "height": 1300})
    assert _dans_la_vue(page, achat)
    avant = page.evaluate("() => document.getElementById('sidebar').scrollTop")
    _ouvrir_dossier(page, achat)
    page.wait_for_timeout(700)
    assert page.evaluate("() => document.getElementById('sidebar').scrollTop") == avant
    assert _erreurs_js(console_errors) == []


def test_ouvrir_un_memo_revele_son_dossier(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=5)
    mid = _memo(live_server, "CL mémo rangé", pid=achat)
    _boot(page, live_server, storage=_replier(mine, loisir))
    page.evaluate("(id) => openMemoRead(state.memos.find(m => m.id === id))", mid)
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    expect(_item(page, achat)).to_have_count(1)
    assert _erreurs_js(console_errors) == []


def test_cadenas_coupe_le_suivi_memorise_et_retrouver_reste_possible(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=5)
    _boot(page, live_server, storage=_replier(mine, loisir))
    lock = page.locator("nav#sidebar .sb-section-head[data-section='dossiers'] .sb-follow")
    expect(lock).to_have_attribute("aria-pressed", "false")   # cadenas ouvert : suivi actif par défaut
    lock.click()
    expect(lock).to_have_attribute("aria-pressed", "true")    # verrouillé : l'arbre ne suit plus
    assert page.evaluate("() => localStorage.getItem('treeFollow')") == "0"
    assert page.evaluate("() => localStorage.getItem('sbSection:dossiers')") != "0", \
        "le cadenas ne replie pas la section"
    _ouvrir_dossier(page, achat)
    page.wait_for_timeout(300)
    assert _item(page, achat).count() == 0, "suivi coupé : l'arbre reste plié comme on l'a laissé"

    page.reload(wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")
    page.wait_for_selector("nav#sidebar .cat-item", timeout=10_000)
    expect(page.locator("nav#sidebar .sb-section-head[data-section='dossiers'] .sb-follow")) \
        .to_have_attribute("aria-pressed", "true")

    _ouvrir_dossier(page, achat)
    page.locator("#board-title ~ * .hdr-btn[data-act='reveal'], .hdr-btn[data-act='reveal']").first.click()
    expect(_item(page, achat)).to_have_count(1)
    assert _erreurs_js(console_errors) == []


def test_fil_ariane_trois_niveaux_cliquable(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=0)
    mid = _memo(live_server, "CL mémo du fil", pid=achat)
    _boot(page, live_server)
    _ouvrir_dossier(page, achat)
    crumb = page.locator("#board-crumb")
    expect(crumb).to_be_visible()
    assert [t.strip() for t in crumb.locator(".me-crumb-node").all_inner_texts()] == ["ZZ Mine", "Loisir", "Achat"]
    crumb.locator(".me-crumb-node", has_text="Loisir").click()
    page.wait_for_timeout(200)
    assert page.evaluate("() => state.memoProject") == loisir

    page.evaluate("(id) => openMemoRead(state.memos.find(m => m.id === id))", mid)
    fiche = page.locator("#memo-view-dialog")
    noeuds = fiche.locator(".mv-crumb-node")
    assert [t.strip() for t in noeuds.all_inner_texts()] == ["ZZ Mine", "Loisir", "Achat"]
    noeuds.filter(has_text="ZZ Mine").click()
    expect(fiche).to_be_hidden()
    assert page.evaluate("() => state.memoProject") == mine
    assert _erreurs_js(console_errors) == []


def test_fiche_bouton_retrouver(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=5)
    mid = _memo(live_server, "CL mémo viseur", pid=achat)
    _boot(page, live_server, storage={**_replier(mine, loisir), "treeFollow": "0"})
    page.evaluate("(id) => openMemoRead(state.memos.find(m => m.id === id))", mid)
    assert _item(page, achat).count() == 0
    page.locator("#memo-view-dialog .mv-reveal").click()
    expect(_item(page, achat)).to_have_count(1)
    assert _erreurs_js(console_errors) == []


def test_telephone_fil_ariane_sans_arbre(page, live_server, console_errors):
    mine, loisir, achat = _arbre(live_server, remplissage=0)
    _boot(page, live_server, viewport=MOBILE)
    _ouvrir_dossier(page, achat)
    expect(page.locator("#board-crumb")).to_be_visible()
    assert _erreurs_js(console_errors) == []


# ============================================================ B. agrandir et lire


def _ouvrir_fiche(page, mid):
    page.evaluate("(id) => openMemoRead(state.memos.find(m => m.id === id))", mid)
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    return page.locator("#memo-view-dialog")


def test_echap_plein_ecran_puis_normal_puis_ferme(page, live_server, console_errors):
    mid = _memo(live_server, "CL long", contenu="<p>" + "Texte long. " * 400 + "</p>")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    fiche.locator(".mv-full-btn").click()
    expect(fiche).to_have_class(__import__("re").compile(r"\bmv-full\b"))
    page.wait_for_timeout(450)   # transition CSS de 0,22 s
    box = fiche.bounding_box()
    assert box["width"] >= BUREAU["width"] - 2 and box["height"] >= BUREAU["height"] - 2, box
    # barre réduite : Fermer, Modifier, Réduire — plus le pied (Imprimer, PDF…)
    expect(fiche.locator(".mv-foot")).to_be_hidden()
    for cls in (".mv-close", ".mv-edit", ".mv-full-btn"):
        expect(fiche.locator(".mv-bar " + cls)).to_be_visible()
    page.keyboard.press("Escape")
    expect(fiche).to_be_visible()
    expect(fiche).not_to_have_class(__import__("re").compile(r"\bmv-full\b"))
    page.keyboard.press("Escape")
    expect(fiche).to_be_hidden()
    assert _erreurs_js(console_errors) == []


def test_largeur_et_taille_du_texte_memorisees(page, live_server, console_errors):
    mid = _memo(live_server, "CL réglages")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    taille0 = page.evaluate("() => parseFloat(getComputedStyle(document.querySelector('#memo-view-dialog .mv-body')).fontSize)")
    fiche.locator(".mv-font-up").click()
    fiche.locator(".mv-font-up").click()
    taille2 = page.evaluate("() => parseFloat(getComputedStyle(document.querySelector('#memo-view-dialog .mv-body')).fontSize)")
    assert taille2 > taille0
    fiche.locator(".mv-width[data-w='narrow']").click()
    expect(fiche.locator(".mv-width[data-w='narrow']")).to_have_attribute("aria-pressed", "true")
    stock = page.evaluate("() => [localStorage.getItem('mvFont'), localStorage.getItem('mvWidth')]")
    assert stock[1] == "narrow" and stock[0] not in (None, "", "0")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")
    page.wait_for_selector("nav#sidebar .cat-item", timeout=10_000)
    fiche = _ouvrir_fiche(page, mid)
    assert page.evaluate("() => parseFloat(getComputedStyle(document.querySelector('#memo-view-dialog .mv-body')).fontSize)") == taille2
    expect(fiche.locator(".mv-width[data-w='narrow']")).to_have_attribute("aria-pressed", "true")
    larg = page.evaluate("() => document.querySelector('#memo-view-dialog .mv-col').getBoundingClientRect().width")
    taille = page.evaluate("() => parseFloat(getComputedStyle(document.querySelector('#memo-view-dialog .mv-body')).fontSize)")
    assert larg <= taille * 0.62 * 72 + 40, "étroit = ~70 caractères"
    fiche.locator(".mv-font-down").click()
    assert page.evaluate("() => parseFloat(getComputedStyle(document.querySelector('#memo-view-dialog .mv-body')).fontSize)") < taille2
    assert _erreurs_js(console_errors) == []


def test_mode_lecture_efface_barre_et_metadonnees(page, live_server, console_errors):
    mid = _memo(live_server, "CL lecture", contenu="<p>" + "Paragraphe. " * 600 + "</p>")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    page.evaluate("() => { const s = document.querySelector('#memo-view-dialog .mv-scroll'); s.scrollTop = 400; s.dispatchEvent(new Event('scroll')); }")
    expect(fiche).to_have_class(__import__("re").compile(r"\bmv-quiet\b"))
    page.wait_for_timeout(450)   # fondu CSS de 0,25 s
    assert page.evaluate("() => getComputedStyle(document.querySelector('#memo-view-dialog .mv-bar')).opacity") == "0"
    assert page.evaluate("() => getComputedStyle(document.querySelector('#memo-view-dialog .mv-meta')).opacity") == "0"
    # survol du haut : ça revient
    b = fiche.bounding_box()
    page.mouse.move(b["x"] + b["width"] / 2, b["y"] + 8)
    expect(fiche).not_to_have_class(__import__("re").compile(r"\bmv-quiet\b"))
    assert _erreurs_js(console_errors) == []


def test_telephone_ni_agrandir_ni_largeur(page, live_server, console_errors):
    mid = _memo(live_server, "CL mobile")
    _boot(page, live_server, viewport=MOBILE)
    fiche = _ouvrir_fiche(page, mid)
    expect(fiche.locator(".mv-full-btn")).to_be_hidden()
    expect(fiche.locator(".mv-width").first).to_be_hidden()
    expect(fiche.locator(".mv-font-up")).to_be_visible()
    assert _erreurs_js(console_errors) == []


def test_pas_de_gsap_sur_la_fiche(page, live_server, console_errors):
    """Invariant 8 : agrandir par classe CSS, jamais de transform posé sur le <dialog>."""
    mid = _memo(live_server, "CL invariant 8")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    fiche.locator(".mv-full-btn").click()
    page.wait_for_timeout(400)
    assert page.evaluate("() => document.getElementById('memo-view-dialog').style.transform") in ("", "none")
    assert page.evaluate("() => document.getElementById('memo-view-dialog').matches(':modal')")
    assert _erreurs_js(console_errors) == []


# ---- [V30.6.289] plein écran : la fiche défile, la page derrière ne bouge pas, rien n'est coupé

_LONG = ("<p>" + "Texte long à lire. " * 700 + "</p><p>https://exemple.test/" + "segment" * 60 + "</p>"
         "<p>FIN DE LA FICHE</p>")


def _plein_ecran(page, live_server, storage=None):
    """Fiche longue en plein écran, au-dessus d'une page longue déjà défilée à 300 px."""
    mid = _memo(live_server, "CL plein écran", contenu=_LONG)
    _boot(page, live_server, storage=storage)
    page.evaluate("() => { const d = document.createElement('div'); d.style.height = '3000px'; document.body.appendChild(d); window.scrollTo(0, 300); }")
    assert page.evaluate("() => window.scrollY") == 300
    fiche = _ouvrir_fiche(page, mid)
    page.wait_for_timeout(350)   # animation d'entrée (dlg-in : translate + scale) terminée
    normal = fiche.bounding_box()
    fiche.locator(".mv-full-btn").click()
    page.wait_for_timeout(450)   # transition CSS de 0,22 s
    return fiche, normal


def _geometrie(page):
    return page.evaluate("""() => {
      const box = (s) => { const r = document.querySelector('#memo-view-dialog' + s).getBoundingClientRect();
        return { l: r.left, r: r.right, t: r.top, b: r.bottom, w: r.width, h: r.height }; };
      const s = document.querySelector('#memo-view-dialog .mv-scroll'), d = document.getElementById('memo-view-dialog');
      return { dlg: box(''), bar: box(' .mv-bar'), zone: box(' .mv-scroll'), col: box(' .mv-col'),
        vw: innerWidth, vh: innerHeight, scrollX: s.scrollWidth - s.clientWidth, scrollY: s.scrollHeight - s.clientHeight,
        dlgX: d.scrollWidth - d.clientWidth, dlgY: d.scrollHeight - d.clientHeight };
    }""")


def _exactement_la_fenetre(g):
    assert abs(g["dlg"]["l"]) < 1 and abs(g["dlg"]["t"]) < 1, g
    assert abs(g["dlg"]["r"] - g["vw"]) < 1 and abs(g["dlg"]["b"] - g["vh"]) < 1, g
    assert g["dlgX"] <= 0 and g["dlgY"] <= 0, "rien ne dépasse du dialog : %s" % g
    assert abs(g["zone"]["t"] - g["bar"]["b"]) < 1 and abs(g["zone"]["b"] - g["vh"]) < 1, g


def test_plein_ecran_la_molette_defile_la_fiche_pas_la_page(page, live_server, console_errors):
    fiche, _ = _plein_ecran(page, live_server)
    g = _geometrie(page)
    _exactement_la_fenetre(g)
    assert g["scrollY"] > 0, g
    page.mouse.move(BUREAU["width"] / 2, BUREAU["height"] / 2)
    for _i in range(30):   # bien au-delà du bas : le surplus ne doit pas passer à la page
        page.mouse.wheel(0, 1500)
        page.wait_for_timeout(20)
    page.wait_for_timeout(300)
    bas = page.evaluate("() => { const s = document.querySelector('#memo-view-dialog .mv-scroll'); return s.scrollHeight - s.clientHeight - s.scrollTop; }")
    assert bas <= 1, "le bas de la fiche est atteint (reste %s px)" % bas
    expect(fiche.get_by_text("FIN DE LA FICHE")).to_be_in_viewport()
    assert page.evaluate("() => window.scrollY") == 300
    assert _erreurs_js(console_errors) == []


@pytest.mark.parametrize("largeur", ["narrow", "medium", "wide"])
def test_plein_ecran_fenetre_retrecie_rien_n_est_coupe(page, live_server, console_errors, largeur):
    fiche, _ = _plein_ecran(page, live_server, storage={"mvWidth": largeur})
    for w, h in ((1280, 800), (900, 793), (412, 915)):
        page.set_viewport_size({"width": w, "height": h})   # sans attente : la fiche suit d'emblée
        g = _geometrie(page)
        _exactement_la_fenetre(g)
        assert g["scrollX"] <= 0, "débordement horizontal à %d px : %s" % (w, g)
        assert g["col"]["l"] >= 0 and g["col"]["r"] <= w, g
        assert abs(g["col"]["l"] - (w - g["col"]["r"])) <= 16, "colonne centrée (ascenseur près) : %s" % g
        expect(fiche.locator(".mv-full-btn")).to_be_visible()   # toujours un moyen de réduire
    assert _erreurs_js(console_errors) == []


def test_sortie_du_plein_ecran_revient_a_l_etat_normal(page, live_server, console_errors):
    fiche, normal = _plein_ecran(page, live_server)
    page.keyboard.press("Escape")
    page.wait_for_timeout(450)
    apres = fiche.bounding_box()
    assert all(abs(apres[k] - normal[k]) < 1 for k in normal), (normal, apres)
    expect(fiche.locator(".mv-foot")).to_be_visible()
    assert page.evaluate("() => window.scrollY") == 300
    page.keyboard.press("Escape")
    expect(fiche).to_be_hidden()
    assert page.evaluate("() => window.scrollY") == 300
    page.mouse.move(BUREAU["width"] / 2, BUREAU["height"] / 2)
    page.mouse.wheel(0, 200)
    page.wait_for_function("() => window.scrollY > 300", timeout=3_000)   # la page redéfile
    assert _erreurs_js(console_errors) == []


def test_mode_normal_la_page_derriere_ne_bouge_pas(page, live_server, console_errors):
    fiche, _ = _plein_ecran(page, live_server)
    page.keyboard.press("Escape")
    page.wait_for_timeout(450)
    page.mouse.move(5, BUREAU["height"] / 2)   # sur le voile, hors de la fiche
    page.mouse.wheel(0, 600)
    page.wait_for_timeout(300)
    assert page.evaluate("() => window.scrollY") == 300
    assert _erreurs_js(console_errors) == []


# ============================================================ C. lecture par défaut


def _aucun_editeur(page):
    assert not page.evaluate("() => document.getElementById('memo-edit-dialog').open"), "l'éditeur ne doit pas s'ouvrir"
    assert page.locator("#memo-view-dialog .ql-toolbar, #memo-view-dialog [contenteditable='true'], "
                        "#memo-view-dialog input, #memo-view-dialog textarea").count() == 0


def test_liste_memos_de_droite_ouvre_en_lecture(page, live_server, console_errors):
    _memo(live_server, "CL depuis la liste")
    _boot(page, live_server)
    page.locator("#memos .memo-note", has_text="CL depuis la liste").first.click()
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    _aucun_editeur(page)
    assert _erreurs_js(console_errors) == []


def test_carte_ouvre_en_lecture(page, live_server, console_errors):
    pid = _projet(live_server, "CL dossier carte")
    _memo(live_server, "CL carte", pid=pid)
    _boot(page, live_server)
    _ouvrir_dossier(page, pid)
    page.locator("#memo-board .task .task-title", has_text="CL carte").first.click()
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    _aucun_editeur(page)
    assert _erreurs_js(console_errors) == []


def test_recherche_ouvre_en_lecture(page, live_server, console_errors):
    _memo(live_server, "CL cherchable zorglub")
    _boot(page, live_server)
    page.fill("#search", "zorglub")
    page.wait_for_selector("#search-board .sr-memo", timeout=5_000)
    page.locator("#search-board .sr-memo .task-title").first.click()
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    _aucun_editeur(page)
    assert _erreurs_js(console_errors) == []


def test_lien_entre_memos_ouvre_en_lecture(page, live_server, console_errors):
    pid = _projet(live_server, "CL dossier liens")
    a = _memo(live_server, "CL source du lien", pid=pid)
    b = _memo(live_server, "CL cible du lien", pid=pid)
    r = requests.post(live_server + "/api/memos/%d/links" % a, json={"memo_id": b}, timeout=5)
    assert r.status_code in (200, 201), r.text
    _boot(page, live_server)
    _ouvrir_dossier(page, pid)
    page.locator("#memo-board .task[data-memo-id='%d'] .memo-link-chip, "
                 "#memo-board .task[data-memo-id='%d'] [data-link-memo]" % (a, a)).first.click()
    expect(page.locator("#memo-view-dialog")).to_be_visible()
    assert "CL cible du lien" in page.locator("#memo-view-dialog").inner_text()
    _aucun_editeur(page)
    assert _erreurs_js(console_errors) == []


def test_double_clic_dans_le_texte_passe_en_edition(page, live_server, console_errors):
    mid = _memo(live_server, "CL double-clic")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    fiche.locator(".mv-body").dblclick()
    expect(page.locator("#memo-edit-dialog")).to_be_visible()
    expect(fiche).to_be_hidden()
    assert _erreurs_js(console_errors) == []


def test_crayon_passe_en_edition(page, live_server, console_errors):
    mid = _memo(live_server, "CL crayon")
    _boot(page, live_server)
    fiche = _ouvrir_fiche(page, mid)
    fiche.locator(".mv-bar .mv-edit").click()
    expect(page.locator("#memo-edit-dialog")).to_be_visible()
    assert _erreurs_js(console_errors) == []


def test_creation_ouvre_toujours_l_editeur(page, live_server, console_errors):
    _boot(page, live_server)
    page.evaluate("() => agendaDayCfg().createForDay('2026-12-24')")
    expect(page.locator("#memo-edit-dialog")).to_be_visible()
    assert not page.evaluate("() => { const d = document.getElementById('memo-view-dialog'); return !!(d && d.open); }")
    _MEMOS.extend(page.evaluate("() => state.memos.filter(m => m.due_date === '2026-12-24').map(m => m.id)"))
    assert _erreurs_js(console_errors) == []


# ============================================================ D. étiquette du dossier sur la carte

def test_etiquette_dossier_de_la_carte_ouvre_et_revele(page, live_server, console_errors):
    """Pied de carte « ● Achat » : un clic ouvre le dossier et déplie sa branche dans l'arbre."""
    mine, loisir, achat = _arbre(live_server)
    _memo(live_server, "CL étiquette xylophone", achat)
    _boot(page, live_server, storage=_replier(mine, loisir))
    page.fill("#search", "xylophone")                       # carte hors de son dossier
    page.wait_for_selector("#search-board .sr-memo", timeout=5_000)
    etiquette = page.locator("#search-board .sr-memo .foot-proj").first
    expect(etiquette).to_have_attribute("role", "button")
    etiquette.click()
    page.wait_for_timeout(200)
    assert page.evaluate("() => state.view === 'memos' && state.memoProject") == achat
    assert page.evaluate("(ids) => ids.map(i => localStorage.getItem('sbProjOpen:' + i))",
                         [mine, loisir]) == ["1", "1"]
    expect(_item(page, achat)).to_be_visible()
    expect(_item(page, achat)).to_have_class(__import__("re").compile(r"\btree-reveal\b"))
    expect(page.locator("#memo-view-dialog")).to_be_hidden()   # l'étiquette n'ouvre pas la fiche
    assert _erreurs_js(console_errors) == []
