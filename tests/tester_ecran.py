"""Tests de l'écran du client (scripts/ecran.py) et de la réception des messages (releve.py).

  python3 tests/tester_ecran.py
"""

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import ecran  # noqa: E402
import releve  # noqa: E402

MIDI = datetime(2027, 1, 15, 12, 35, tzinfo=ecran.SUISSE)
MARCHE = {"achat": 23.4, "go_hiver": 1.0, "go_ete": 0.5, "marche": True}


def mesures(*reseau, production=4000, fin=MIDI, bride=0):
    n = len(reseau)
    return [{"ts": fin - timedelta(minutes=5 * (n - 1 - i)), "puissance_w": production, "reseau_w": r, "bride": bride}
            for i, r in enumerate(reseau)]


def prix(defaut, **heures):
    """Prix du 15.01.2027 au quart d'heure ; h12=-3 change l'heure 12."""
    jour = MIDI.replace(hour=0, minute=0)
    return [(jour + timedelta(minutes=15 * i), heures.get(f"h{i // 4}", defaut)) for i in range(96)]


def soleil(jour, **heures):
    return [(MIDI.replace(hour=h, minute=0) + timedelta(days=jour), heures.get(f"h{h}", 0)) for h in range(24)]


class Conseil(unittest.TestCase):
    def dire(self, m, p=None, tarif=MARCHE, s=(), quand=MIDI):
        return ecran.conseiller(quand, m, p if p is not None else prix(10), tarif, s)

    def test_surplus(self):
        c = self.dire(mesures(3000, 3100, 3200))
        self.assertEqual((c["etat"], c["titre"]), ("lancer", "Lancer une machine"))
        self.assertIn("3,2 kW", c["raison"])

    def test_surplus_trop_court_ou_trop_petit(self):
        self.assertEqual(self.dire(mesures(0, 3100, 3200))["etat"], "rien")
        self.assertEqual(self.dire(mesures(1900, 1900, 1900))["etat"], "rien")

    def test_surplus_ne_clignote_pas(self):
        self.assertEqual(self.dire(mesures(2500, 2500, 2500, 1500))["etat"], "lancer")
        self.assertEqual(self.dire(mesures(2500, 2500, 2500, 900, 1500))["etat"], "rien")

    def test_prix_negatif(self):
        c = self.dire(mesures(0, 0, 0), prix(10, h12=-3, h13=-1))
        self.assertEqual(c["etat"], "max")
        self.assertIn("jusqu'à 14 h.", c["raison"])

    def test_prix_negatif_sans_soleil(self):
        self.assertEqual(self.dire(mesures(-500, production=0), prix(-3))["etat"], "rien")

    def test_prix_negatif_pendant_un_bridage(self):
        self.assertEqual(self.dire(mesures(0, production=200, bride=1), prix(-3))["etat"], "max")

    def test_injecter_rapporte_plus(self):
        c = self.dire(mesures(3000, 3000, 3000), prix(10, h12=30))
        self.assertEqual((c["etat"], c["titre"]), ("attendre", "Ne rien lancer"))
        self.assertIn("13 h", c["raison"])

    def test_grd_hors_marche(self):
        fixe = {**MARCHE, "marche": False}
        self.assertEqual(self.dire(mesures(3000, 3000, 3000), prix(-3), fixe)["etat"], "lancer")
        # avant 2027 : simulation « prix du marché » pour tous
        m = mesures(3000, 3000, 3000, fin=MIDI.replace(year=2026))
        p = [(t.replace(year=2026), v) for t, v in prix(-3)]
        self.assertEqual(self.dire(m, p, fixe, quand=MIDI.replace(year=2026))["etat"], "max")

    def test_attendre_le_surplus_prevu(self):
        c = self.dire(mesures(-400, production=400), s=soleil(0, h14=5000, h15=4000))
        self.assertEqual((c["etat"], c["titre"]), ("attendre", "Attendre 14 h"))
        self.assertIn("entre 14 h et 16 h", c["raison"])

    def test_demain(self):
        soir = MIDI.replace(hour=19)
        c = self.dire(mesures(-900, production=0, fin=soir), s=soleil(1, h11=5000), quand=soir)
        self.assertEqual(c["titre"], "Plus de soleil")
        self.assertIn("demain dès 11 h", c["raison"])

    def test_panne(self):
        self.assertEqual(self.dire([])["etat"], "panne")
        self.assertIn("12 h 35", self.dire(mesures(3000), quand=MIDI + timedelta(minutes=20))["raison"])
        self.assertEqual(self.dire(mesures(None))["etat"], "panne")

    def test_sans_internet(self):
        c = ecran.conseiller(MIDI, mesures(3000, 3000, 3000), [], None, [])
        self.assertEqual(c["etat"], "lancer")


class Nuit(unittest.TestCase):
    def test_plage(self):
        self.assertEqual(ecran.arguments(["--grd", "Oiken"]).nuit, [22, 6])
        self.assertEqual(ecran.arguments(["--grd", "Oiken", "--nuit", "0-5"]).nuit, [0, 5])
        self.assertIsNone(ecran.arguments(["--grd", "Oiken", "--nuit", "non"]).nuit)
        for faux in ("24-6", "22", "6-6", "soir"):
            with self.assertRaises(ecran.argparse.ArgumentTypeError):
                ecran.plage_nuit(faux)


class Serveur(unittest.TestCase):
    def test_bout_en_bout(self):
        racine = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            a = ecran.arguments(["--grd", "oiken", "--base", str(d / "r.sqlite"), "--messages", str(d / "m.json"),
                                 "--cache", str(d / "c.json"), "--port", "0", "--adresse", "127.0.0.1",
                                 "--source", racine.as_uri() + "/"])
            internet = ecran.Internet(a)
            internet.rafraichir()   # fichiers du dépôt : ceux que publie GitHub Pages
            self.assertAlmostEqual(internet.tarif(2026)["achat"], 22.008 * 1.081)
            self.assertTrue(internet.tarif(2027)["marche"])
            self.assertEqual(ecran.Internet(a).tarif(2026), internet.tarif(2026))   # relu du disque

            maintenant = datetime.now(timezone.utc)
            with releve.ouvrir_base(a.base) as db:
                pilote = releve.PiloteHuawei("x", 502, 1)
                for i in (2, 1, 0):
                    releve.enregistrer(db, releve.heure_arrondie(maintenant - timedelta(minutes=5 * i)), pilote,
                                       {"puissance_w": 4100, "reseau_w": 3200}, 0)
            valable = (maintenant + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            releve.garder_messages({"messages": [
                {"id": 2, "texte": "expiré", "cree_le": "2026-01-01T00:00:00Z", "expire_le": "2026-01-02T00:00:00Z"},
                {"id": 1, "texte": "<b>Contrôle</b> mardi", "cree_le": "2026-12-24T10:45:00Z", "expire_le": valable}]}, a.messages)
            releve.garder_messages({"ok": True}, a.messages)   # ancien serveur : ne change rien

            srv = ecran.serveur(a, internet)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_port}/"
            with urllib.request.urlopen(url + "etat.json?1") as r:
                e = json.load(r)
            self.assertEqual((e["production_w"], e["maison_w"], e["reseau_w"]), (4100, 900, 3200))
            self.assertEqual(e["message"]["texte"], "<b>Contrôle</b> mardi")
            with urllib.request.urlopen(url) as r:
                self.assertIn(b"etat.json", r.read())
            for chemin in ("releves.sqlite", "../ecran.py", ".nexergy_cle"):
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + chemin)
            releve.garder_messages({"messages": []}, a.messages)   # message retiré
            self.assertIsNone(ecran.lire_message(a.messages, maintenant))
            srv.shutdown()
            srv.server_close()

    def test_base_absente_ou_vide(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "r.sqlite"
            self.assertEqual(ecran.lire_mesures(f, MIDI), [])
            sqlite3.connect(f).close()
            self.assertEqual(ecran.lire_mesures(f, MIDI), [])


if __name__ == "__main__":
    unittest.main()
