# /// script
# requires-python = ">=3.12"
# dependencies = ["huawei-solar==3.2.4"]
# ///
"""Relever les compteurs de l'onduleur et les garder dans un fichier local (SQLite).

Nexergy - espace client : LECTURE SEULE, rien n'est écrit dans l'onduleur. À lancer toutes
les 5 minutes (cron), juste APRÈS brider_huawei.py sur la même ligne, pour que les deux
scripts ne parlent jamais en même temps au SDongle.

Envoi au serveur (étape 2, option --envoyer) : aux quarts d'heure (hh:00, :15, :30, :45), les
relevés pas encore envoyés partent vers nexergy.ch/espace, avec la clé du Pi lue dans
~/.nexergy_cle (créée dans la page d'administration). Sans Internet, rien n'est perdu : les
relevés restent dans le fichier local et partent au prochain envoi réussi. La réponse du serveur
peut contenir des messages pour l'écran du client (ecran.py) : ils sont gardés dans ~/messages.json.

Format commun à toutes les marques
  Chaque relevé contient les mêmes champs, quelle que soit la marque de l'onduleur :
    production_kwh   énergie AC sortie de l'onduleur depuis sa mise en service (compteur)
    injection_kwh    énergie injectée dans le réseau (compteur, si compteur réseau)
    soutirage_kwh    énergie achetée au réseau (compteur, si compteur réseau)
    charge_kwh       énergie chargée dans la batterie (compteur, si batterie)
    decharge_kwh     énergie déchargée de la batterie (compteur, si batterie)
    puissance_w      puissance AC de l'onduleur au moment du relevé
    reseau_w         puissance au compteur réseau (+ = injection, - = soutirage)
    batterie_w       puissance batterie (+ = charge, - = décharge)
    soc_pct          état de charge de la batterie
    bride            1 si brider_huawei.py était en train de brider, sinon 0
  Un champ inconnu (pas de compteur, pas de batterie) reste vide.
  On garde les compteurs cumulés : la différence entre deux relevés donne l'énergie exacte
  de la période, même si un relevé manque.

Pilotes : huawei (disponible). fronius, sma, solaredge : prévus (SunSpec), pas encore écrits.

Utilisation
  uv run releve.py --hote 172.22.22.110 --lire        # affiche un relevé, n'enregistre rien
  uv run releve.py --hote 172.22.22.110               # relève et enregistre (cron */5)
  uv run releve.py --bilan 7                          # totaux par jour des 7 derniers jours
  uv run releve.py --exporter releves.csv             # quarts d'heure en CSV (Excel)
  uv run releve.py --exporter releves.csv --depuis 2026-12-19
  uv run releve.py --hote 172.22.22.110 --envoyer     # relève, et envoie aux quarts d'heure
  uv run releve.py --envoyer-maintenant               # envoie tout de suite ce qui attend (test)
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DEFAUT = Path.home() / "releves.sqlite"
ETAT_BRIDAGE = Path.home() / ".brider_huawei_etat.json"  # écrit par brider_huawei.py
FORMAT_VERSION = 1
URL_SERVEUR = "https://nexergy.ch/espace/api/releves.php"
CLE_DEFAUT = Path.home() / ".nexergy_cle"
MESSAGES = Path.home() / "messages.json"  # lu par ecran.py
LOT = 500  # relevés par envoi (~1 jour et demi)

CHAMPS = ["production_kwh", "injection_kwh", "soutirage_kwh", "charge_kwh", "decharge_kwh",
          "puissance_w", "reseau_w", "batterie_w", "soc_pct"]
COMPTEURS = ["production_kwh", "injection_kwh", "soutirage_kwh", "charge_kwh", "decharge_kwh"]


# ---------------------------------------------------------------- pilotes

class Pilote:
    """Interface commune : chaque marque rend le même dictionnaire de mesures."""

    marque = "?"

    def __init__(self, hote: str, port: int, unite: int):
        self.hote, self.port, self.unite = hote, port, unite
        self.modele = ""
        self.serie = ""

    async def connecter(self) -> None:
        raise NotImplementedError

    async def lire(self) -> dict:
        """{champ: valeur ou None} pour chaque nom de CHAMPS."""
        raise NotImplementedError

    async def fermer(self) -> None:
        pass


class PiloteHuawei(Pilote):
    marque = "huawei"

    async def connecter(self) -> None:
        from huawei_solar import create_device_instance, create_tcp_client

        self.client = create_tcp_client(self.hote, self.port, unit_id=self.unite)
        self.appareil = await create_device_instance(self.client)
        self.modele = getattr(self.appareil, "model_name", "") or ""
        self.serie = getattr(self.appareil, "serial_number", "") or ""

    async def _valeur(self, nom) -> float | None:
        try:
            return float((await self.appareil.get(nom)).value)
        except Exception:
            return None  # registre absent (pas de compteur, pas de batterie) ou illisible

    async def lire(self) -> dict:
        from huawei_solar import register_names as rn

        m = {
            "production_kwh": await self._valeur(rn.ACCUMULATED_YIELD_ENERGY),
            "puissance_w": await self._valeur(rn.ACTIVE_POWER),
        }
        if getattr(self.appareil, "power_meter_online", False):
            m["injection_kwh"] = await self._valeur(rn.GRID_EXPORTED_ENERGY)
            m["soutirage_kwh"] = await self._valeur(rn.GRID_ACCUMULATED_ENERGY)
            m["reseau_w"] = await self._valeur(rn.POWER_METER_ACTIVE_POWER)
        if await self._a_une_batterie():
            m["soc_pct"] = await self._valeur(rn.STORAGE_STATE_OF_CAPACITY)
            m["batterie_w"] = await self._valeur(rn.STORAGE_CHARGE_DISCHARGE_POWER)
            m["charge_kwh"] = await self._valeur(rn.STORAGE_TOTAL_CHARGE)
            m["decharge_kwh"] = await self._valeur(rn.STORAGE_TOTAL_DISCHARGE)
        return {c: m.get(c) for c in CHAMPS}

    async def _a_une_batterie(self) -> bool:
        try:
            from huawei_solar.register_values import StorageProductModel

            return self.appareil.battery_type != StorageProductModel.NONE
        except Exception:
            return False

    async def fermer(self) -> None:
        try:
            await self.appareil.stop()
        except Exception:
            pass


class PilotePrevu(Pilote):
    async def connecter(self) -> None:
        raise SystemExit(f"Le pilote « {self.marque} » est prévu (SunSpec) mais pas encore écrit.")


class PiloteFronius(PilotePrevu):
    marque = "fronius"


class PiloteSMA(PilotePrevu):
    marque = "sma"


class PiloteSolarEdge(PilotePrevu):
    marque = "solaredge"


PILOTES = {p.marque: p for p in (PiloteHuawei, PiloteFronius, PiloteSMA, PiloteSolarEdge)}


# ---------------------------------------------------------------- base locale

def ouvrir_base(fichier: Path) -> sqlite3.Connection:
    db = sqlite3.connect(fichier)
    db.execute(f"""CREATE TABLE IF NOT EXISTS releves (
        ts TEXT PRIMARY KEY,           -- heure UTC du relevé, arrondie aux 5 min
        marque TEXT, modele TEXT, serie TEXT,
        {", ".join(f"{c} REAL" for c in CHAMPS)},
        bride INTEGER,
        format INTEGER,
        envoye INTEGER DEFAULT 0       -- pour l'étape 2 (envoi au serveur)
    )""")
    return db


def heure_arrondie(maintenant: datetime | None = None) -> datetime:
    t = (maintenant or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)


def enregistrer(db: sqlite3.Connection, ts: datetime, pilote: Pilote, mesures: dict, bride: int) -> None:
    cols = ["ts", "marque", "modele", "serie", *CHAMPS, "bride", "format"]
    vals = [ts.isoformat(timespec="minutes"), pilote.marque, pilote.modele, pilote.serie,
            *(mesures.get(c) for c in CHAMPS), bride, FORMAT_VERSION]
    db.execute(f"INSERT OR REPLACE INTO releves ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
    db.commit()


def etat_bridage(fichier: Path) -> int:
    try:
        return 1 if json.loads(fichier.read_text()).get("bride") else 0
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return 0


# ---------------------------------------------------------------- calculs

def lignes(db: sqlite3.Connection, depuis: datetime | None = None) -> list[dict]:
    db.row_factory = sqlite3.Row
    sql, args = "SELECT * FROM releves", ()
    if depuis:
        # un relevé avant le début, pour que le premier intervalle soit complet
        sql += " WHERE ts >= (SELECT COALESCE(MAX(ts), '') FROM releves WHERE ts < ?)"
        args = (depuis.astimezone(timezone.utc).isoformat(timespec="minutes"),)
    return [dict(r) for r in db.execute(sql + " ORDER BY ts", args)]


def ecart(a: dict, b: dict, champ: str) -> float | None:
    """Énergie entre deux relevés ; None si inconnue ou compteur remis à zéro."""
    if a.get(champ) is None or b.get(champ) is None:
        return None
    d = b[champ] - a[champ]
    return d if d >= 0 else None


def energies(a: dict, b: dict) -> dict:
    """Énergies (kWh) entre deux relevés, avec la consommation de la maison déduite.

    Huawei hybride : la production AC de l'onduleur contient déjà la décharge de la batterie
    et ne contient pas ce que le PV a mis directement dans la batterie. D'où :
      consommation = production AC + soutirage - injection
      PV réel      = production AC + charge - décharge
    """
    e = {c: ecart(a, b, c) for c in COMPTEURS}
    p, s, i = e["production_kwh"], e["soutirage_kwh"], e["injection_kwh"]
    e["consommation_kwh"] = p + s - i if None not in (p, s, i) else None
    ch, dch = e["charge_kwh"], e["decharge_kwh"]
    e["pv_kwh"] = p + ch - dch if None not in (p, ch, dch) else p
    return e


def par_periode(rel: list[dict], cle) -> list[tuple[str, dict, dict]]:
    """Regroupe les relevés par période (cle(ts local) -> nom) : (nom, premier, dernier).

    Le relevé de début est le dernier de la période précédente, pour ne rien perdre entre deux.
    """
    out: list[tuple[str, dict, dict]] = []
    precedent = None
    for r in rel:
        local = datetime.fromisoformat(r["ts"]).astimezone()
        nom = cle(local)
        if out and out[-1][0] == nom:
            out[-1] = (nom, out[-1][1], r)
        else:
            out.append((nom, precedent or r, r))
        precedent = r
    return out


def jour(t: datetime) -> str:
    # le relevé de minuit clôt la journée précédente
    return (t - timedelta(minutes=1)).strftime("%Y-%m-%d")


def debut_quart(t: datetime) -> str:
    # un relevé à hh:15 clôt le quart hh:00-hh:15
    t = t - timedelta(minutes=1)
    return t.replace(minute=t.minute - t.minute % 15).strftime("%Y-%m-%d %H:%M")


def fmt(v: float | None, n: int = 2) -> str:
    return "" if v is None else f"{v:.{n}f}"


# ---------------------------------------------------------------- envoi au serveur

def lire_cle(fichier: Path) -> str | None:
    try:
        cle = fichier.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return cle or None


def envoyer_lot(url: str, cle: str, lot: list[dict]) -> dict:
    corps = json.dumps({"format": FORMAT_VERSION, "messages": True, "releves": lot}).encode()
    req = urllib.request.Request(url, data=corps, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cle}",
        "User-Agent": "nexergy-releve/1",
    })
    with urllib.request.urlopen(req, timeout=30) as rep:
        return json.loads(rep.read().decode())


def garder_messages(rep: dict, fichier: Path) -> None:
    """Remplace la liste gardée par celle du serveur ; un serveur qui n'en parle pas ne change rien."""
    if not isinstance(rep.get("messages"), list):
        return
    try:
        provisoire = fichier.with_suffix(".tmp")
        provisoire.write_text(json.dumps(rep["messages"], ensure_ascii=False), encoding="utf-8")
        provisoire.replace(fichier)  # jamais de fichier à moitié écrit pour ecran.py
    except OSError as e:
        print(f"{datetime.now():%d.%m %H:%M} messages non enregistrés : {e}")


def envoyer(db: sqlite3.Connection, url: str, fichier_cle: Path) -> int:
    """Envoie les relevés pas encore envoyés, par lots. 0 = tout est parti, 1 = erreur (on réessaiera)."""
    cle = lire_cle(fichier_cle)
    if not cle:
        print(f"{datetime.now():%d.%m %H:%M} envoi impossible : clé absente ({fichier_cle})")
        return 1
    db.row_factory = sqlite3.Row
    total, rejetes = 0, 0
    while True:
        rangs = [dict(r) for r in db.execute(
            "SELECT * FROM releves WHERE COALESCE(envoye, 0) = 0 ORDER BY ts LIMIT ?", (LOT,))]
        if not rangs:
            break
        lot = [{k: r[k] for k in ("ts", "marque", "modele", "serie", *CHAMPS, "bride", "format")} for r in rangs]
        try:
            rep = envoyer_lot(url, cle, lot)
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode()).get("erreur", "")
            except Exception:
                detail = ""
            print(f"{datetime.now():%d.%m %H:%M} envoi refusé par le serveur : HTTP {e.code} {detail}")
            return 1
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            print(f"{datetime.now():%d.%m %H:%M} envoi impossible (réseau) : {e}")
            return 1
        if not rep.get("ok"):
            print(f"{datetime.now():%d.%m %H:%M} envoi refusé : {rep}")
            return 1
        garder_messages(rep, MESSAGES)
        # acceptés ou rejetés : un relevé rejeté ne deviendra pas valable en le renvoyant
        db.executemany("UPDATE releves SET envoye = 1 WHERE ts = ?", [(r["ts"],) for r in rangs])
        db.commit()
        total += len(rangs)
        rejetes += len(rep.get("rejetes") or [])
        if len(rangs) < LOT:
            break
    if total:
        extra = f", {rejetes} rejeté(s) par le serveur" if rejetes else ""
        print(f"{datetime.now():%d.%m %H:%M} {total} relevé(s) envoyé(s){extra}")
    return 0


def moment_d_envoyer(ts: datetime) -> bool:
    return ts.minute % 15 == 0


# ---------------------------------------------------------------- commandes

async def relever(a) -> int:
    pilote = PILOTES[a.marque](a.hote, a.port, a.unite)
    for essai in (1, 2):
        try:
            await asyncio.wait_for(pilote.connecter(), 30)
            break
        except (Exception, asyncio.TimeoutError) as e:
            if essai == 2:
                print(f"{datetime.now():%d.%m %H:%M} connexion impossible ({a.hote}:{a.port}) : {e!r}")
                return 2
            await asyncio.sleep(5)
    try:
        mesures = await asyncio.wait_for(pilote.lire(), 60)
    finally:
        await pilote.fermer()

    bride = etat_bridage(a.etat_bridage)
    if a.lire:
        print(f"{pilote.marque} {pilote.modele} (n° {pilote.serie})")
        for c in CHAMPS:
            print(f"  {c:15} {fmt(mesures[c], 2) or '(inconnu)'}")
        print(f"  {'bride':15} {bride}")
        return 0

    ts = heure_arrondie()
    with ouvrir_base(a.base) as db:
        enregistrer(db, ts, pilote, mesures, bride)
        connus = sum(v is not None for v in mesures.values())
        print(f"{datetime.now():%d.%m %H:%M} relevé enregistré ({connus}/{len(CHAMPS)} mesures)")
        if a.envoyer and moment_d_envoyer(ts):
            envoyer(db, a.url, a.cle)  # une erreur d'envoi ne fait pas échouer le relevé
    return 0


def bilan(a) -> int:
    depuis = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=a.bilan - 1)
    with ouvrir_base(a.base) as db:
        rel = lignes(db, depuis)
    if len(rel) < 2:
        print("pas encore assez de relevés")
        return 0
    print(f"{'jour':10}  {'PV':>7}  {'inject.':>7}  {'achat':>7}  {'conso':>7}  {'relevés':>7}  (kWh)")
    for nom, debut, fin in par_periode(rel, jour):
        if debut is fin or nom < depuis.strftime("%Y-%m-%d"):
            continue
        e = energies(debut, fin)
        n = sum(1 for r in rel if jour(datetime.fromisoformat(r["ts"]).astimezone()) == nom)
        print(f"{nom:10}  {fmt(e['pv_kwh'], 1):>7}  {fmt(e['injection_kwh'], 1):>7}  "
              f"{fmt(e['soutirage_kwh'], 1):>7}  {fmt(e['consommation_kwh'], 1):>7}  {n:>7}")
    print("relevés attendus : 288 par jour complet (toutes les 5 min)")
    return 0


def exporter(a) -> int:
    depuis = datetime.fromisoformat(a.depuis).astimezone() if a.depuis else None
    with ouvrir_base(a.base) as db:
        rel = lignes(db, depuis)
    entetes = ["debut_quart", "pv_kwh", "production_onduleur_kwh", "injection_kwh", "soutirage_kwh",
               "consommation_kwh", "charge_kwh", "decharge_kwh", "soc_pct", "bride"]
    n = 0
    with open(a.exporter, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(entetes)
        for nom, debut, fin in par_periode(rel, debut_quart):
            if debut is fin or (depuis and nom < depuis.strftime("%Y-%m-%d %H:%M")):
                continue
            e = energies(debut, fin)
            w.writerow([nom, fmt(e["pv_kwh"], 3), fmt(e["production_kwh"], 3), fmt(e["injection_kwh"], 3),
                        fmt(e["soutirage_kwh"], 3), fmt(e["consommation_kwh"], 3), fmt(e["charge_kwh"], 3),
                        fmt(e["decharge_kwh"], 3), fmt(fin.get("soc_pct"), 0), fin.get("bride") or 0])
            n += 1
    print(f"{n} quarts d'heure exportés dans {a.exporter}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--marque", choices=sorted(PILOTES), default="huawei")
    p.add_argument("--hote", help="adresse IP de l'onduleur ou du SDongle, ex. 172.22.22.110")
    p.add_argument("--port", type=int, default=502)
    p.add_argument("--unite", type=int, default=1, help="unit ID Modbus (1 via SDongle Huawei)")
    p.add_argument("--base", type=Path, default=BASE_DEFAUT, help=f"fichier SQLite (défaut {BASE_DEFAUT})")
    p.add_argument("--etat-bridage", type=Path, default=ETAT_BRIDAGE, help="fichier d'état de brider_huawei.py")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--lire", action="store_true", help="affiche un relevé sans l'enregistrer")
    g.add_argument("--bilan", type=int, metavar="JOURS", help="totaux par jour des N derniers jours")
    g.add_argument("--exporter", metavar="FICHIER.csv", help="export des quarts d'heure (séparateur ;)")
    g.add_argument("--envoyer-maintenant", action="store_true",
                   help="envoie tout de suite au serveur les relevés en attente, sans lire l'onduleur")
    p.add_argument("--depuis", metavar="AAAA-MM-JJ", help="avec --exporter : date de début")
    p.add_argument("--envoyer", action="store_true", help="après le relevé, envoyer au serveur aux quarts d'heure")
    p.add_argument("--url", default=URL_SERVEUR, help=f"adresse du serveur (défaut {URL_SERVEUR})")
    p.add_argument("--cle", type=Path, default=CLE_DEFAUT, help=f"fichier contenant la clé du Pi (défaut {CLE_DEFAUT})")
    a = p.parse_args()

    if a.envoyer_maintenant:
        with ouvrir_base(a.base) as db:
            code = envoyer(db, a.url, a.cle)
            reste = db.execute("SELECT COUNT(*) FROM releves WHERE COALESCE(envoye, 0) = 0").fetchone()[0]
        print("rien en attente" if not reste else f"{reste} relevé(s) encore en attente")
        sys.exit(code)
    if a.bilan:
        sys.exit(bilan(a))
    if a.exporter:
        sys.exit(exporter(a))
    if not a.hote:
        p.error("--hote est nécessaire pour lire l'onduleur")
    sys.exit(asyncio.run(relever(a)))


if __name__ == "__main__":
    main()
