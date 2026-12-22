"""[CC-BOITE] volet 1 — boîte de messages entre agents (Cowork, Claude Code) et Fabien.

Ce que ces tests PROTÈGENT :
- deux portes, un seul code : `/api/box` (owner, derrière Authelia) et `/api/v1/box` (jeton, invariant 10) ;
- côté jeton, l'EXPÉDITEUR est déduit du jeton : un agent ne peut pas signer « fabien » ;
- liste chronologique (le plus récent en DERNIER), 50 max = les 50 plus récents, filtres to/from/unread ;
- marquage lu idempotent, unitaire ou par lot (tout ou rien) ;
- jamais dans l'export (volatile, comme les notifications), jamais supprimé.
"""
import pytest

pytestmark = pytest.mark.unit


def _jeton(client, source="claude-code", scopes="read,write", name="agent"):
    t = client.post("/api/tokens", json={"name": name, "scopes": scopes, "source": source}).get_json()
    return {"Authorization": "Bearer " + t["token"]}


def _poste(client, to="cc", subject="Brief", body="Fais ceci", **kw):
    r = client.post("/api/box", json=dict({"recipient": to, "subject": subject, "body": body}, **kw))
    assert r.status_code == 201, r.data
    return r.get_json()


def test_poster_rend_l_objet(client):
    mid = client.post("/api/memos", json={"title": "Le mémo visé"}).get_json()["id"]
    m = _poste(client, to=" CC ", subject="Lot 1", body="**go**\n\n- a", memo_id=mid)
    assert set(m) >= {"id", "sender", "recipient", "subject", "body", "memo_id", "created_at", "read_at"}
    assert (m["sender"], m["recipient"], m["subject"], m["body"]) == ("fabien", "cc", "Lot 1", "**go**\n\n- a")
    assert m["memo_id"] == mid and m["memo_title"] == "Le mémo visé" and m["read_at"] is None


@pytest.mark.parametrize("corps, code", [
    ({"subject": "s", "body": "b"}, 400),
    ({"recipient": "x" * 33, "subject": "s", "body": "b"}, 400),
    ({"recipient": "cc", "subject": "", "body": "b"}, 400),
    ({"recipient": "cc", "subject": "s", "body": "  "}, 400),
    ({"recipient": "cc", "subject": "s", "body": "b", "memo_id": 999999}, 404),
    ({"recipient": "cc", "subject": "s", "body": "b", "memo_id": "abc"}, 400),
    ({"recipient": "cc", "subject": "s", "body": "b", "sender": "y" * 33}, 400),
])
def test_poster_refuse_l_invalide(client, corps, code):
    r = client.post("/api/box", json=corps)
    assert r.status_code == code and r.get_json()["error"]
    assert client.get("/api/box").get_json()["items"] == []


def test_noms_libres_sans_enum(client):
    assert _poste(client, to="flutter-app", sender="un robot")["sender"] == "un robot"
    assert _poste(client, to="z" * 32)["recipient"] == "z" * 32


def test_liste_chronologique_filtres_et_non_lus(client):
    a = _poste(client, to="cc", subject="1")
    b = _poste(client, to="cowork", subject="2", sender="cc")
    c = _poste(client, to="cc", subject="3", sender="cowork")
    lire = lambda q="": client.get("/api/box" + q).get_json()
    assert [m["id"] for m in lire()["items"]] == [a["id"], b["id"], c["id"]], "le plus récent en dernier"
    assert [m["subject"] for m in lire("?to=CC")["items"]] == ["1", "3"]
    assert [m["subject"] for m in lire("?from=cc")["items"]] == ["2"]
    assert [m["subject"] for m in lire("?to=cc&from=cowork")["items"]] == ["3"]
    r = client.post("/api/box/%d/read" % a["id"])
    assert r.status_code == 200 and r.get_json()["read_at"]
    assert [m["subject"] for m in lire("?to=cc&unread=1")["items"]] == ["3"]
    assert lire("?to=cc")["unread"] == 1 and lire()["unread"] == 2
    assert client.get("/api/activity").get_json()["box_unread"] == 2


def test_liste_plafonnee_aux_50_plus_recents(client):
    ids = [_poste(client, subject=str(i))["id"] for i in range(53)]
    assert [m["id"] for m in client.get("/api/box").get_json()["items"]] == ids[-50:]
    assert [m["id"] for m in client.get("/api/box?limit=500").get_json()["items"]] == ids[-50:]
    assert [m["id"] for m in client.get("/api/box?limit=2").get_json()["items"]] == ids[-2:]


def test_marquage_idempotent_et_404(client):
    a = _poste(client)
    t1 = client.post("/api/box/%d/read" % a["id"]).get_json()["read_at"]
    assert client.post("/api/box/%d/read" % a["id"]).get_json()["read_at"] == t1, "la première lecture fait foi"
    assert client.post("/api/box/9999/read").status_code == 404
    assert client.delete("/api/box/%d" % a["id"]).status_code in (404, 405), "pas de suppression"


def test_v1_expediteur_deduit_du_jeton(client):
    corps = {"recipient": "cc", "subject": "s", "body": "b"}
    for source, attendu in (("claude-chat", "cowork"), ("claude-code", "cc"), ("cli", "mon script")):
        r = client.post("/api/v1/box", json=corps, headers=_jeton(client, source, name="Mon script"))
        assert r.status_code == 201 and r.get_json()["sender"] == attendu
    h = _jeton(client)
    assert client.post("/api/v1/box", json=dict(corps, sender="fabien"), headers=h).status_code == 400
    assert client.post("/api/v1/box", json=dict(corps, sender="cc"), headers=h).status_code == 201


def test_v1_portes_et_lot(client):
    a, b = _poste(client, subject="1"), _poste(client, subject="2")
    assert client.get("/api/v1/box").status_code == 401
    lecteur, scribe = _jeton(client, scopes="read"), _jeton(client)
    assert len(client.get("/api/v1/box?to=cc&unread=1", headers=lecteur).get_json()["items"]) == 2
    assert client.post("/api/v1/box/%d/read" % a["id"], headers=lecteur).status_code == 403
    # lot : tout ou rien
    assert client.post("/api/v1/box/read", json={"ids": [a["id"], 9999]}, headers=scribe).status_code == 404
    assert client.get("/api/box").get_json()["unread"] == 2
    assert client.post("/api/v1/box/read", json={"ids": "x"}, headers=scribe).status_code == 400
    r = client.post("/api/v1/box/read", json={"ids": [a["id"], b["id"]]}, headers=scribe)
    assert r.status_code == 200 and r.get_json() == {"unread": 0}
    assert client.post("/api/v1/box/%d/read" % a["id"], headers=scribe).status_code == 200


def test_jamais_dans_l_export(client):
    _poste(client, body="SECRET-DE-BOITE")
    brut = client.get("/api/export").get_data(as_text=True)
    assert "SECRET-DE-BOITE" not in brut and "agent_messages" not in brut
