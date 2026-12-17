# /// script
# requires-python = ">=3.12"
# dependencies = ["huawei-solar==3.2.4"]
# ///
"""Appliquer sur un onduleur Huawei SUN2000 les consignes de bridage publiées par l'appli autoconso.

Nexergy - script à lancer toutes les 5 minutes (cron) sur un appareil du réseau local
(Raspberry Pi, NAS, PC...). Il ne calcule rien : l'Action GitHub « Mise à jour day-ahead »
publie data/consignes.json (créneaux où brider, par profil), ce script l'applique.

Principe
  1. Télécharge consignes.json et cherche si l'heure actuelle tombe dans un créneau
     du profil choisi (--profil, défaut spot_negatif).
  2. Si oui, limite l'injection à la consigne (0 W en général) :
       - avec compteur DTSU666-H : injection max = consigne (la maison reste alimentée) ;
       - sans compteur            : production réduite à --production-min (défaut 0 W),
                                    pour garder une part fixe d'autoconsommation.
     Avec --borne (installation avec borne de recharge) : si la voiture charge, l'injection
     est limitée à --marge-voiture (500 W) au lieu de 0, et le bridage est relâché 5 min
     toutes les 30 min pour laisser démarrer une voiture branchée entre-temps.
  3. Sinon, remet EXACTEMENT les réglages d'origine (sauvegardés au premier bridage).
  Sécurité locale : fichier injoignable, périmé ou invalide => fonctionnement normal.
  N'écrit dans l'onduleur qu'aux changements de consigne (quelques dizaines de fois par an).

Utilisation
  uv run brider_huawei.py --hote 192.168.1.50 --lire        # lecture seule, aucun changement
  uv run brider_huawei.py --simuler                         # affiche la décision, n'écrit rien
  uv run brider_huawei.py --hote 192.168.1.50               # fonctionnement normal (cron)
  uv run brider_huawei.py --hote 192.168.1.50 --retablir    # remet les réglages d'origine
  uv run brider_huawei.py --hote 192.168.1.50 --test-bridage  # bride tout de suite (essai), puis --retablir
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

URL_CONSIGNES = "https://nexergy-jn.github.io/autoconso/data/consignes.json"
ETAT_DEFAUT = Path.home() / ".brider_huawei_etat.json"
VERSION_CONNUE = 1


# ---------------------------------------------------------------- consignes

def lire_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "brider-huawei/2.0", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def consigne_actuelle(c: dict, profil: str, maintenant: datetime) -> tuple[int | None, str]:
    """Injection max (W) à appliquer maintenant, ou None = fonctionnement normal."""
    if c.get("version") != VERSION_CONNUE:
        return None, f"version de consignes inconnue ({c.get('version')})"
    genere = datetime.fromisoformat(c["genere_le"])
    if maintenant - genere > timedelta(hours=float(c.get("validite_max_h", 48))):
        return None, f"consignes périmées (générées le {genere:%d.%m %H:%M})"
    if maintenant >= datetime.fromisoformat(c["valable_jusqu_a"]):
        return None, "consignes expirées"
    p = c.get("profils", {}).get(profil)
    if p is None:
        return None, f"profil « {profil} » absent du fichier"
    for cr in p.get("creneaux", []):
        if datetime.fromisoformat(cr["debut"]) <= maintenant < datetime.fromisoformat(cr["fin"]):
            w = int(cr["injection_max_w"])
            if w < 0:
                return None, "consigne invalide"
            return w, f"créneau {cr['debut'][11:16]}-{cr['fin'][11:16]} : injection max {w} W"
    return None, "hors créneau"


def decider(url: str, profil: str) -> tuple[int | None, str]:
    """Retourne (injection max en W ou None, explication). Toute erreur => None (normal)."""
    maintenant = datetime.now().astimezone()
    try:
        w, pourquoi = consigne_actuelle(lire_json(url), profil, maintenant)
    except Exception as e:  # réseau, JSON, clé manquante...
        w, pourquoi = None, f"consignes illisibles ({e})"
    return w, f"{maintenant:%d.%m %H:%M} [{profil}] {pourquoi} -> {'BRIDER' if w is not None else 'normal'}"


# ---------------------------------------------------------------- état

def lire_etat(fichier: Path) -> dict:
    try:
        return json.loads(fichier.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"bride": False}


def ecrire_etat(fichier: Path, etat: dict) -> None:
    fichier.write_text(json.dumps(etat, indent=1))


# ---------------------------------------------------------------- onduleur

async def connecter(hote: str, port: int, unite: int, mot_de_passe: str | None):
    from huawei_solar import create_device_instance, create_tcp_client

    client = create_tcp_client(hote, port, unit_id=unite)
    appareil = await create_device_instance(client)
    if mot_de_passe and hasattr(appareil, "login"):
        await appareil.login("installer", mot_de_passe)
    return appareil


async def a_un_compteur(appareil) -> bool:
    from huawei_solar import register_names as rn
    from huawei_solar.register_values import MeterStatus

    try:
        return (await appareil.get(rn.METER_STATUS)).value == MeterStatus.NORMAL
    except Exception:
        return False


# Borne Huawei (SCharger) derrière le même dongle : état du pistolet (registre 31006)
ETATS_BORNE_SOLAIRE = {3, 8, 10, 11}  # en charge, démarrage, attente solaire, charge solaire


async def lister_appareils(appareil) -> list:
    """Appareils vus par le dongle (onduleur, compteur, borne...) avec leur adresse Modbus."""
    from huawei_solar import get_device_infos

    for client in (appareil.client.for_unit_id(0), appareil.client):
        try:
            infos = await get_device_infos(client)
            if infos:
                return infos
        except Exception:
            continue
    return []


async def adresse_borne(appareil, forcee: int | None) -> int | None:
    if forcee is not None:
        return forcee
    for i in await lister_appareils(appareil):
        if i.device_id is not None and (i.model or "").startswith("SmartAcGun"):
            return i.device_id
    return None


async def etat_borne(appareil, unite: int) -> tuple[int, float] | None:
    """(état du pistolet, puissance de charge kW), ou None si illisible."""
    from huawei_solar import register_names as rn

    try:
        c = appareil.client.for_unit_id(unite)
        etat = int((await c.get(rn.CHARGER_GUN_WORK_STATUS)).value)
        kw = float((await c.get(rn.CHARGER_GUN_OUTPUT_POWER)).value)
        return etat, kw
    except Exception:
        return None


async def consommation_maison(appareil) -> float | None:
    """Consommation de la maison en W = production onduleur - injection au compteur."""
    from huawei_solar import register_names as rn

    try:
        prod = float((await appareil.get(rn.ACTIVE_POWER)).value)
        injection = float((await appareil.get(rn.POWER_METER_ACTIVE_POWER)).value)  # + = vers le réseau
        return prod - injection
    except Exception:
        return None


async def lire_reglages(appareil) -> dict:
    from huawei_solar import register_names as rn

    noms = {
        "mode": rn.ACTIVE_POWER_CONTROL_MODE,
        "injection_max_w": rn.MAXIMUM_FEED_GRID_POWER_WATT,
        "injection_max_pct": rn.MAXIMUM_FEED_GRID_POWER_PERCENT,
        "production_pct": rn.ACTIVE_POWER_PERCENTAGE_DERATING,
    }
    out = {}
    for cle, nom in noms.items():
        try:
            v = (await appareil.get(nom)).value
            out[cle] = int(v) if cle == "mode" else v
        except Exception as e:
            out[cle] = None
            print(f"  (lecture {cle} impossible : {e})")
    return out


async def brider(appareil, avec_compteur: bool, injection_w: int, puissance_w: int, production_min_w: int = 0) -> None:
    from huawei_solar import register_names as rn
    from huawei_solar.register_values import ActivePowerControlMode as M

    if avec_compteur:
        await appareil.set(rn.MAXIMUM_FEED_GRID_POWER_WATT, injection_w)
        await appareil.set(rn.ACTIVE_POWER_CONTROL_MODE, M.POWER_LIMITED_GRID_CONNECTION_WATT)
    else:
        # sans compteur, on ne peut limiter que la production totale : on garde au moins
        # production_min_w pour couvrir une part fixe de l'autoconsommation
        w = max(injection_w, production_min_w)
        await appareil.set(rn.ACTIVE_POWER_PERCENTAGE_DERATING, round(min(100.0, 100.0 * w / puissance_w), 1))


async def retablir(appareil, origine: dict, avec_compteur: bool) -> None:
    from huawei_solar import register_names as rn
    from huawei_solar.register_values import ActivePowerControlMode as M

    if avec_compteur:
        if origine.get("injection_max_w") is not None:
            await appareil.set(rn.MAXIMUM_FEED_GRID_POWER_WATT, int(origine["injection_max_w"]))
        if origine.get("injection_max_pct") is not None:
            await appareil.set(rn.MAXIMUM_FEED_GRID_POWER_PERCENT, float(origine["injection_max_pct"]))
        mode = origine.get("mode")
        await appareil.set(rn.ACTIVE_POWER_CONTROL_MODE, M(mode) if mode is not None else M.UNLIMITED)
    else:
        pct = origine.get("production_pct")
        await appareil.set(rn.ACTIVE_POWER_PERCENTAGE_DERATING, float(pct) if pct is not None else 100.0)


# ---------------------------------------------------------------- programme

async def principal(a) -> int:
    etat = lire_etat(a.etat)

    if a.simuler:
        print(decider(a.url, a.profil)[1])
        print(f"état enregistré : {'bridé' if etat.get('bride') else 'normal'}")
        return 0

    try:
        appareil = await asyncio.wait_for(connecter(a.hote, a.port, a.unite, a.mot_de_passe), 30)
    except (Exception, asyncio.TimeoutError) as e:
        print(f"Connexion à l'onduleur impossible ({a.hote}:{a.port}, adresse {a.unite}) : {e!r}")
        print("Vérifiez l'IP du SDongle, Modbus TCP activé sans restriction, et l'adresse esclave (1 ou 0).")
        return 2
    try:
        compteur = await a_un_compteur(appareil)

        if a.lire:
            print(f"compteur Huawei détecté : {'oui' if compteur else 'non'}")
            for k, v in (await lire_reglages(appareil)).items():
                print(f"  {k} = {v}")
            print("appareils vus par le dongle :")
            for i in await lister_appareils(appareil):
                print(f"  adresse {i.device_id} : {i.model} (logiciel {i.software_version})")
            conso = await consommation_maison(appareil)
            print(f"consommation maison : {conso:.0f} W" if conso is not None else "consommation maison : illisible")
            ub = await adresse_borne(appareil, a.unite_borne)
            if ub is None:
                print("borne Huawei : non trouvée")
            else:
                eb = await etat_borne(appareil, ub)
                print(f"borne Huawei (adresse {ub}) : " + (f"état {eb[0]}, {eb[1]} kW" if eb else "illisible"))
            return 0

        if a.retablir:
            if etat.get("bride"):
                await retablir(appareil, etat["origine"], etat["avec_compteur"])
                ecrire_etat(a.etat, {"bride": False})
                print("réglages d'origine remis")
            else:
                print("rien à faire : pas bridé")
            return 0

        if a.test_bridage:
            w, explication = 0, "essai manuel : injection max 0 W -> BRIDER"
        else:
            w, explication = decider(a.url, a.profil)
        print(explication)

        if w is not None and not a.test_bridage and a.borne:
            en_charge = None  # None = inconnu
            try:
                ub = await adresse_borne(appareil, a.unite_borne)
                eb = await etat_borne(appareil, ub) if ub is not None else None
            except Exception:
                eb = None  # borne illisible
            if eb:
                en_charge = eb[0] in ETATS_BORNE_SOLAIRE
                print(f"   borne : état {eb[0]}, {eb[1]} kW")
            elif a.conso_voiture > 0:
                # borne illisible : repli sur la consommation de la maison (onduleur - injection compteur)
                conso = await consommation_maison(appareil)
                if conso is not None:
                    en_charge = conso >= a.conso_voiture
                    print(f"   maison {conso:.0f} W (seuil voiture {a.conso_voiture} W)")
            if en_charge:
                if a.marge_voiture > 0:
                    # on laisse un petit surplus visible pour que la borne en mode solaire garde
                    # (ou augmente) sa puissance ; le reste du surplus est coupé
                    w = max(w, a.marge_voiture)
                    print(f"   voiture en charge -> injection limitée à {w} W (marge pour la borne)")
                else:
                    print("   voiture en charge -> pas de bridage")
                    w = None
            elif etat.get("bride") and a.fenetre_demarrage and datetime.now().minute % 30 < 5:
                # fenêtre de 5 min toutes les 30 min : la borne voit le surplus et peut démarrer
                print("   fenêtre de démarrage voiture (5 min / 30 min) -> bridage relâché")
                w = None

        if w is not None and not etat.get("bride"):
            origine = await lire_reglages(appareil)
            # on enregistre l'origine AVANT d'écrire, pour toujours pouvoir revenir
            etat = {"bride": True, "avec_compteur": compteur, "origine": origine, "consigne_w": w,
                    "depuis": datetime.now().isoformat(timespec="minutes")}
            ecrire_etat(a.etat, etat)
            await brider(appareil, compteur, w, a.puissance, a.production_min)
            print(f"-> injection bridée à {w} W" if compteur
                  else f"-> production limitée à {max(w, a.production_min)} W (sans compteur)")
        elif w is not None and etat.get("consigne_w") != w:
            await brider(appareil, etat["avec_compteur"], w, a.puissance, a.production_min)
            etat["consigne_w"] = w
            ecrire_etat(a.etat, etat)
            print(f"-> nouvelle consigne : {w} W")
        elif w is None and etat.get("bride"):
            await retablir(appareil, etat["origine"], etat["avec_compteur"])
            ecrire_etat(a.etat, {"bride": False})
            print("-> réglages d'origine remis")
        else:
            print("-> aucun changement")
        return 0
    finally:
        try:
            await appareil.stop()
        except Exception:
            pass


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hote", help="adresse IP du SDongle, ex. 192.168.1.50")
    p.add_argument("--port", type=int, default=502)
    p.add_argument("--unite", type=int, default=1, help="unit ID Modbus de l'onduleur (1 via SDongle)")
    p.add_argument("--mot-de-passe", help="mot de passe 'installer' si le SDongle refuse l'écriture")
    p.add_argument("--profil", default="spot_negatif",
                   help="profil de consignes : spot_negatif (défaut) ou rachat_negatif_<grd>, ex. rachat_negatif_oiken")
    p.add_argument("--puissance", type=int, default=17000,
                   help="puissance nominale de l'onduleur en W (sert seulement sans compteur)")
    p.add_argument("--production-min", type=int, default=0,
                   help="sans compteur : production gardée pendant un bridage, en W (ex. 1500 = 1,5 kW "
                        "pour couvrir la consommation de base). Défaut 0 = coupure complète.")
    p.add_argument("--unite-borne", type=int, help="adresse Modbus de la borne Huawei (sinon détectée)")
    p.add_argument("--borne", action="store_true",
                   help="installation AVEC borne de recharge : active la marge pendant la charge et la fenêtre "
                        "de démarrage. Sans cette option : bridage simple à la consigne (0 W).")
    p.add_argument("--marge-voiture", type=int, default=500,
                   help="voiture en charge : injection max laissée (W) pour que la borne voie un surplus. "
                        "0 = ne pas brider du tout pendant la charge. Défaut 500.")
    p.add_argument("--sans-fenetre", dest="fenetre_demarrage", action="store_false",
                   help="ne pas relâcher le bridage 5 min toutes les 30 min (démarrage de la voiture)")
    p.add_argument("--conso-voiture", type=int, default=5000,
                   help="si la borne est illisible : pas de bridage quand la maison consomme au moins "
                        "ces W (voiture en charge probable). 0 = désactivé. Défaut 5000.")
    p.add_argument("--url", default=URL_CONSIGNES)
    p.add_argument("--etat", type=Path, default=ETAT_DEFAUT)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--lire", action="store_true", help="lecture seule des réglages")
    g.add_argument("--simuler", action="store_true", help="affiche la décision sans toucher à l'onduleur")
    g.add_argument("--retablir", action="store_true", help="remet les réglages d'origine")
    g.add_argument("--test-bridage", action="store_true", help="bride tout de suite (essai), à annuler par --retablir")
    a = p.parse_args()
    if not a.simuler and not a.hote:
        p.error("--hote est obligatoire (sauf avec --simuler)")
    sys.exit(asyncio.run(principal(a)))


if __name__ == "__main__":
    main()
