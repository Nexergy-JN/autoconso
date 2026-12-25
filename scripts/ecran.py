#!/usr/bin/env python3
"""Écran du client : le Pi sert sur le Wi-Fi de la maison une page à laisser ouverte sur un
vieux téléphone ou une tablette (conseil du moment, surplus, prix du jour, message de Nexergy).

LECTURE SEULE : ne parle jamais à l'onduleur. Les mesures viennent de ~/releves.sqlite, rempli
toutes les 5 minutes par releve.py ; les messages de ~/messages.json, écrit par releve.py --envoyer.
Les prix et les tarifs viennent de la page autoconsommation, le soleil prévu d'Open-Meteo.
Sans Internet, les mesures et le conseil de surplus continuent.

Bibliothèque standard seulement. ecran.html doit être dans le même dossier.

  python3 ecran.py --grd Oiken --kwc 17        # puis http://<nom-du-pi>.local:8080/ sur le téléphone
  python3 ecran.py --grd Oiken --etat          # affiche l'état du moment et s'arrête (vérification)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

SUISSE = ZoneInfo("Europe/Zurich")
SOURCE = "https://nexergy-jn.github.io/autoconso/"
TVA = 1.081
PREMIERE_ANNEE_MARCHE = 2027   # avant : simulation « reprise au prix du marché » pour tous (comme la page)

SURPLUS_ON_W = 2000            # conseil « lancer » dès ce surplus pendant 3 relevés (10 minutes)...
SURPLUS_OFF_W = 1000           # ... et jusqu'à ce qu'il repasse sous ce seuil, pour ne pas clignoter
RELEVES_ON = 3
MESURE_PERIMEE = timedelta(minutes=16)   # 3 relevés manqués
SOLEIL_W = 300                 # en dessous : on considère qu'il n'y a pas de soleil
RENDEMENT = 0.8


# ---------------------------------------------------------------- mesures et messages (fichiers locaux)

def lire_mesures(base: Path, maintenant: datetime) -> list[dict]:
    """Relevés des 3 dernières heures, du plus ancien au plus récent."""
    if not base.exists():
        return []
    depuis = (maintenant - timedelta(hours=3)).astimezone(timezone.utc).isoformat(timespec="minutes")
    db = sqlite3.connect(f"{base.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        rangs = db.execute("SELECT ts, puissance_w, reseau_w, bride FROM releves WHERE ts >= ? ORDER BY ts", (depuis,))
        return [{**dict(r), "ts": datetime.fromisoformat(r["ts"])} for r in rangs]
    except sqlite3.OperationalError:   # base occupée ou pas encore créée
        return []
    finally:
        db.close()


def lire_message(fichier: Path, maintenant: datetime) -> dict | None:
    """Le plus récent des messages encore valables (la liste est déjà triée par le serveur)."""
    try:
        for m in json.loads(fichier.read_text(encoding="utf-8")):
            if datetime.fromisoformat(m["expire_le"]) > maintenant:
                return {"texte": str(m["texte"]), "cree_le": m["cree_le"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


# ---------------------------------------------------------------- données d'Internet

def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def telecharger(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "nexergy-ecran/1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8")


def telecharger_tarifs(source: str) -> dict:
    try:
        return json.loads(telecharger(source + "data/tarifs.json"))
    except (OSError, ValueError):   # pas publié : tarifs intégrés à la page
        m = re.search(r"const DEFTAR=(\{.*?\});", telecharger(source + "index.html"))
        if not m:
            raise ValueError("tarifs introuvables")
        return json.loads(m.group(1))


class Internet:
    """Prix, tarifs et soleil prévu, rafraîchis en arrière-plan et gardés sur disque."""

    def __init__(self, a):
        self.a = a
        self.cache = a.cache
        self.d: dict = {}
        try:
            self.d = json.loads(self.cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    def rafraichir(self) -> None:
        a = self.a
        taches = {"prix": lambda: json.loads(telecharger(a.source + "data/dayahead.json"))["quart_heure"],
                  "tarifs": lambda: telecharger_tarifs(a.source)}
        if a.kwc:
            q = urllib.parse.urlencode({
                "latitude": a.latitude, "longitude": a.longitude, "hourly": "global_tilted_irradiance",
                "tilt": a.inclinaison, "azimuth": a.azimut, "timeformat": "unixtime", "forecast_days": 2,
                "timezone": "Europe/Zurich"})
            taches["soleil"] = lambda: json.loads(telecharger("https://api.open-meteo.com/v1/forecast?" + q))["hourly"]
        for nom, tache in taches.items():
            try:
                self.d = {**self.d, nom: tache()}
            except (OSError, ValueError, KeyError) as e:
                print(f"{datetime.now():%d.%m %H:%M} {nom} : pas de mise à jour ({e})", flush=True)
        try:
            self.cache.write_text(json.dumps(self.d), encoding="utf-8")
        except OSError as e:
            print(f"cache non écrit : {e}", flush=True)

    def boucle(self) -> None:
        while True:
            try:
                self.rafraichir()
            except Exception as e:   # l'écran doit continuer quoi qu'il arrive
                print(f"mise à jour impossible : {e!r}", flush=True)
            time.sleep(15 * 60)

    def tarif(self, annee: int) -> dict | None:
        """{"achat", "go_hiver", "go_ete", "marche"} du GRD pour l'année, en ct/kWh ; None si inconnu."""
        annees = (self.d.get("tarifs") or {}).get("annees") or {}
        if not annees:
            return None
        choix = max([a for a in map(int, annees) if a <= annee] or [min(map(int, annees))])
        for g in annees[str(choix)]:
            if norm(g["nom"]) == norm(self.a.grd):
                return {"achat": g["ht"] * TVA, "go_hiver": g["goH"], "go_ete": g["goE"],
                        "marche": g["pv"] == "marche"}
        return None

    def prix_reprise(self, jour: datetime, tarif: dict | None) -> list[tuple[datetime, float]]:
        """Quarts d'heure du jour : (début, spot + garantie d'origine en ct/kWh)."""
        if not tarif:
            return []
        go = tarif["go_hiver"] if jour.month >= 10 or jour.month <= 3 else tarif["go_ete"]
        out = []
        for q in self.d.get("prix") or []:
            t = datetime.fromisoformat(q["t"])
            if t.astimezone(SUISSE).date() == jour.date():
                out.append((t, q["ct_chf_kwh"] + go))
        return out

    def soleil_prevu(self) -> list[tuple[datetime, float]]:
        """Heures à venir : (début, production estimée en W)."""
        s = self.d.get("soleil") or {}
        if not self.a.kwc:
            return []
        # Open-Meteo donne la moyenne de l'heure qui précède l'horodatage.
        return [(datetime.fromtimestamp(t - 3600, SUISSE), (g or 0) * self.a.kwc * RENDEMENT)
                for t, g in zip(s.get("time") or [], s.get("global_tilted_irradiance") or [])]


# ---------------------------------------------------------------- conseil

def heure(t: datetime) -> str:
    t = t.astimezone(SUISSE)
    return f"{t.hour} h" + (f" {t.minute:02d}" if t.minute else "")


def kw(w: float) -> str:
    return f"{w / 1000:.1f}".replace(".", ",") + " kW"


def surplus_etabli(mesures: list[dict]) -> bool:
    """Vrai après RELEVES_ON relevés d'au moins SURPLUS_ON_W, jusqu'à un relevé sous SURPLUS_OFF_W."""
    actif, suite = False, 0
    for m in mesures:
        r = m["reseau_w"] or 0
        suite = suite + 1 if r >= SURPLUS_ON_W else 0
        if suite >= RELEVES_ON:
            actif = True
        elif r < SURPLUS_OFF_W:
            actif = False
    return actif


def fin_de_plage(prix: list[tuple[datetime, float]], maintenant: datetime, garder) -> datetime | None:
    """Fin de la suite de quarts d'heure, à partir de maintenant, qui vérifient garder(prix)."""
    fin = None
    for t, p in prix:
        if t + timedelta(minutes=15) <= maintenant:
            continue
        if not garder(p):
            break
        fin = t + timedelta(minutes=15)
    return fin


def plage_de_surplus(soleil, maison_w: float, jour, apres: datetime) -> tuple[datetime, datetime] | None:
    """Première suite d'heures du jour où le soleil prévu dépasse la maison d'au moins SURPLUS_ON_W."""
    debut = fin = None
    for t, w in soleil:
        if t.date() != jour or t + timedelta(hours=1) <= apres:
            continue
        if w - maison_w >= SURPLUS_ON_W:
            debut, fin = debut or t, t + timedelta(hours=1)
        elif debut:
            break
    return (debut, fin) if debut else None


def conseiller(maintenant: datetime, mesures: list[dict], prix, tarif: dict | None, soleil) -> dict:
    """{"etat", "titre", "raison"} : ce que la page affiche en grand."""
    def c(etat, titre, raison):
        return {"etat": etat, "titre": titre, "raison": raison}

    derniere = mesures[-1] if mesures else None
    if not derniere or maintenant - derniere["ts"] > MESURE_PERIMEE:
        if not derniere:
            return c("panne", "Pas de mesure", "Le boîtier ne reçoit plus rien de l'onduleur.")
        return c("panne", "Pas de mesure", f"Dernière mesure de l'onduleur à {heure(derniere['ts'])}.")

    production, reseau = derniere["puissance_w"], derniere["reseau_w"]
    if production is None or reseau is None:
        return c("panne", "Pas de mesure", "Le compteur du réseau ne répond pas.")
    maison = max(production - reseau, 0)

    # Le prix ne compte que si l'injection est payée au prix du marché (ou simulée avant 2027).
    actuel = next((p for t, p in prix if t <= maintenant < t + timedelta(minutes=15)), None)
    if tarif and not tarif["marche"] and maintenant.year >= PREMIERE_ANNEE_MARCHE:
        actuel = None
    if actuel is not None and (production >= SOLEIL_W or derniere["bride"]):
        if actuel < 0:
            fin = fin_de_plage(prix, maintenant, lambda p: p < 0)
            return c("max", "Consommer au maximum",
                     f"Injecter coûte de l'argent jusqu'à {heure(fin)}. Voiture, chauffe-eau, machines : maintenant.")
        if actuel > tarif["achat"] and reseau > 0:
            fin = fin_de_plage(prix, maintenant, lambda p: p > tarif["achat"])
            return c("attendre", "Ne rien lancer",
                     f"Jusqu'à {heure(fin)}, injecter rapporte plus que consommer sur place.")

    if surplus_etabli(mesures):
        return c("lancer", "Lancer une machine",
                 f"{kw(reseau)} de soleil en trop. Bon moment pour le lave-linge ou le lave-vaisselle.")

    local = maintenant.astimezone(SUISSE)
    plage = plage_de_surplus(soleil, maison, local.date(), maintenant)
    if plage:
        if plage[0] > maintenant:
            return c("attendre", f"Attendre {heure(plage[0])}",
                     f"Surplus de soleil prévu entre {heure(plage[0])} et {heure(plage[1])}.")
        return c("attendre", "Attendre un peu", f"Le surplus est prévu jusqu'à {heure(plage[1])}, mais il n'est pas encore là.")
    demain = plage_de_surplus(soleil, maison, local.date() + timedelta(days=1), maintenant)
    suite = f"Surplus prévu demain dès {heure(demain[0])}." if demain else "Ce qui peut attendre passera mieux au soleil."
    if production < SOLEIL_W:
        return c("rien", "Plus de soleil" if local.hour >= 12 else "Pas encore de soleil", suite)
    return c("rien", "Pas assez de soleil", suite)


def etat(a, internet: Internet, maintenant: datetime | None = None) -> dict:
    maintenant = maintenant or datetime.now(timezone.utc)
    local = maintenant.astimezone(SUISSE)
    mesures = lire_mesures(a.base, maintenant)
    tarif = internet.tarif(local.year)
    prix = internet.prix_reprise(local, tarif)
    d = conseiller(maintenant, mesures, prix, tarif, internet.soleil_prevu())
    m = mesures[-1] if mesures and d["etat"] != "panne" else None
    heures: dict[int, list[float]] = {}
    for t, p in prix:
        heures.setdefault(t.astimezone(SUISSE).hour, []).append(p)
    d.update({
        "production_w": m["puissance_w"] if m else None,
        "maison_w": max(m["puissance_w"] - m["reseau_w"], 0) if m else None,
        "reseau_w": m["reseau_w"] if m else None,
        "prix": [round(sum(heures[h]) / len(heures[h]), 1) if h in heures else None for h in range(24)] if heures else None,
        "prix_nom": "Prix de reprise" if tarif and tarif["marche"] else "Prix du marché",
        "message": lire_message(a.messages, maintenant),
        "nuit": a.nuit,
        "version": a.version,
    })
    return d


# ---------------------------------------------------------------- serveur

def serveur(a, internet: Internet) -> ThreadingHTTPServer:
    class Page(BaseHTTPRequestHandler):
        timeout = 20

        def do_GET(self):
            chemin = self.path.split("?")[0]
            try:
                if chemin == "/":
                    self.rendre(200, "text/html; charset=utf-8", a.html)
                elif chemin == "/etat.json":
                    self.rendre(200, "application/json; charset=utf-8",
                                json.dumps(etat(a, internet), ensure_ascii=False).encode())
                else:
                    self.rendre(404, "text/plain; charset=utf-8", "introuvable".encode())
            except (BrokenPipeError, ConnectionResetError):
                pass   # téléphone parti entre-temps

        def rendre(self, code, genre, corps: bytes):
            self.send_response(code)
            self.send_header("Content-Type", genre)
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corps)

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer((a.adresse, a.port), Page)


def plage_nuit(texte: str) -> list[int] | None:
    """« 22-6 » -> [22, 6] ; « non » -> None."""
    if texte == "non":
        return None
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", texte)
    if not m or int(m[1]) > 23 or int(m[2]) > 23 or int(m[1]) == int(m[2]):
        raise argparse.ArgumentTypeError("attendu : heure de début-heure de fin, ex. 22-6, ou « non »")
    return [int(m[1]), int(m[2])]


def arguments(argv=None):
    maison = Path.home()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--grd", required=True, help="nom du GRD comme dans la page, ex. Oiken")
    p.add_argument("--kwc", type=float, help="puissance des panneaux ; sans elle, pas de prévision de surplus")
    p.add_argument("--inclinaison", type=float, default=30, help="des panneaux, en degrés (défaut 30)")
    p.add_argument("--azimut", type=float, default=0, help="0 = sud, -90 = est, 90 = ouest (défaut 0)")
    p.add_argument("--latitude", type=float, default=46.24, help="défaut : Valais central, comme la page")
    p.add_argument("--longitude", type=float, default=7.38)
    p.add_argument("--nuit", type=plage_nuit, default="22-6", metavar="22-6",
                   help="heures où l'écran est noir (défaut 22-6), ou « non »")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--adresse", default="0.0.0.0", help="défaut : toute la maison")
    p.add_argument("--base", type=Path, default=maison / "releves.sqlite")
    p.add_argument("--messages", type=Path, default=maison / "messages.json")
    p.add_argument("--cache", type=Path, default=maison / ".nexergy_ecran.json")
    p.add_argument("--source", default=SOURCE, help=argparse.SUPPRESS)
    p.add_argument("--etat", action="store_true", help="affiche l'état du moment et s'arrête")
    a = p.parse_args(argv)
    a.html = Path(__file__).resolve().with_name("ecran.html").read_bytes()
    a.version = hashlib.sha256(a.html).hexdigest()[:12]   # la page se recharge seule quand elle change
    return a


def main() -> int:
    a = arguments()
    internet = Internet(a)
    if a.etat:
        internet.rafraichir()
        if not internet.tarif(datetime.now(SUISSE).year):
            print(f"attention : GRD « {a.grd} » introuvable dans les tarifs")
        print(json.dumps(etat(a, internet), ensure_ascii=False, indent=1))
        return 0
    threading.Thread(target=internet.boucle, daemon=True).start()
    print(f"écran prêt sur le port {a.port}", flush=True)
    serveur(a, internet).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
