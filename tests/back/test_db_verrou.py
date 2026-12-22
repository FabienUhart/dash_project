"""[CC-BOITE] V30.7.291 — une écriture attend un lecteur lent au lieu de répondre 500.

Cas réel (prod, 22 déc. 2026, 18:18:19 UTC) : premier `box_post` de Claude Code refusé par un 500,
`sqlite3.OperationalError: database is locked` au `db.commit()` de `require_token`. Un lecteur a gardé
son verrou partagé au-delà des 5 s de patience par défaut de sqlite3. Le contenu n'y était pour rien.
"""
import sqlite3
import threading

import pytest

pytestmark = pytest.mark.unit


def test_box_post_attend_un_lecteur_lent(client):
    import app
    t = client.post("/api/tokens", json={"name": "cc", "scopes": "read,write", "source": "claude-code"}).get_json()
    lecteur = sqlite3.connect(app.DB_PATH, check_same_thread=False)
    lecteur.execute("BEGIN")
    lecteur.execute("SELECT COUNT(*) FROM memos").fetchone()   # verrou partagé, tenu par la transaction
    fin = threading.Timer(6.5, lecteur.rollback)               # plus long que les 5 s par défaut
    fin.start()
    try:
        r = client.post("/api/v1/box", headers={"Authorization": "Bearer " + t["token"]}, json={
            "recipient": "cowork", "subject": "Re: Test de la boîte — premier message de Cowork", "body": "Reçu"})
    finally:
        fin.join()
        lecteur.close()
    assert r.status_code == 201, r.data
    assert r.get_json()["sender"] == "cc"
    assert len(client.get("/api/box?to=cowork").get_json()["items"]) == 1, "écrit une seule fois"


def test_l_attente_reste_sous_le_delai_du_mcp():
    """Sinon le MCP abandonne avant la base : l'agent croit à un échec, réessaie, et crée un doublon."""
    import app
    from dash_mcp import server
    assert 5 < app.DB_BUSY_TIMEOUT < server.API_TIMEOUT
