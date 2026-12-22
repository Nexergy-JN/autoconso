# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Appliquer sur un onduleur Kostal Plenticore les consignes de bridage publiées par l'appli autoconso.

Nexergy - équivalent de brider_huawei.py (à garder dans le même dossier : la lecture des
consignes est commune). À lancer toutes les 5 minutes (cron) sur un appareil du réseau local.

Différence avec Huawei
  La consigne Modbus de Kostal (registre 533) limite la PRODUCTION de l'onduleur, en % de sa
  puissance nominale (1 à 100 %), pas l'injection. Donc, pendant un créneau à brider :
    - avec compteur : le programme reste actif --duree secondes et recalcule la limite toutes
      les --pas secondes = consommation de la maison + injection permise ;
    - sans compteur : production limitée à --production-min (défaut 0 W).
  Le minimum possible est 1 % (55 W sur un Plenticore 5.5).
  Hors créneau, ou si les consignes sont illisibles ou périmées : 100 % (pleine puissance).

Sécurité
  Le registre 533 est effacé par l'onduleur à chaque redémarrage (retour à 100 %). Les réglages
  de l'installateur ne sont pas touchés. En revanche, si ce programme cesse de tourner pendant un
  bridage, la dernière limite reste active jusqu'au redémarrage de l'onduleur ou à --retablir.

Préparation : page web de l'onduleur > Réglages > Modbus / SunSpec (TCP) > activer.

Utilisation
  uv run brider_kostal.py --chercher                          # trouve l'onduleur sur le réseau local
  uv run brider_kostal.py --hote 192.168.1.60 --lire          # lecture seule, aucun changement
  uv run brider_kostal.py --simuler                           # affiche la décision, n'écrit rien
  uv run brider_kostal.py --hote 192.168.1.60 --test-bridage  # essai de 2 min, puis retour à 100 %
  uv run brider_kostal.py --hote 192.168.1.60 --retablir      # remet 100 %
  uv run brider_kostal.py --hote 192.168.1.60 --profil rachat_negatif_oiken   # cron */5
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import struct
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from brider_huawei import URL_CONSIGNES, decider, ecrire_etat, lire_etat

ETAT_DEFAUT = Path.home() / ".brider_kostal_etat.json"

# registres (documentation « KOSTAL Interface MODBUS-TCP SunSpec with Control »)
R_ORDRE = 5             # ordre des mots des nombres à virgule : 0 = CDAB, 1 = ABCD
R_CONSO_BATTERIE = 106  # maison alimentée par la batterie (W)
R_CONSO_RESEAU = 108    # maison alimentée par le réseau (W)
R_CONSO_PV = 116        # maison alimentée par le PV (W)
R_PUISSANCE_AC = 172    # puissance AC de l'onduleur (W)
R_SOC = 210             # état de charge de la batterie (%)
R_TENSION_BATTERIE = 216
R_TENSION_COMPTEUR = 230  # tension phase 1 vue par le compteur (V)
R_COMPTEUR = 252        # puissance au compteur (W) ; + = soutirage, - = injection (compteur côté réseau)
R_PUISSANCE_MAX = 531   # puissance nominale (W)
R_LIMITE = 533          # limite de production (%), 1 à 100, non mémorisée
R_NOM = 768


class ErreurModbus(Exception):
    pass


class Kostal:
    """Client Modbus TCP minimal : lecture (0x03) et écriture d'un registre (0x06)."""

    def __init__(self, hote: str, port: int, unite: int):
        self.unite, self.numero = unite, 0
        self.s = socket.create_connection((hote, port), timeout=10)
        try:
            self.ordre = self.u16(R_ORDRE)
        except Exception:
            self.s.close()
            raise

    def fermer(self) -> None:
        self.s.close()

    def _recevoir(self, n: int) -> bytes:
        b = b""
        while len(b) < n:
            x = self.s.recv(n - len(b))
            if not x:
                raise ErreurModbus("connexion fermée par l'onduleur")
            b += x
        return b

    def _echange(self, pdu: bytes) -> bytes:
        self.numero = (self.numero + 1) % 65536
        self.s.sendall(struct.pack(">HHHB", self.numero, 0, len(pdu) + 1, self.unite) + pdu)
        numero, _, longueur, _ = struct.unpack(">HHHB", self._recevoir(7))
        r = self._recevoir(longueur - 1)
        if numero != self.numero:
            raise ErreurModbus("réponse inattendue")
        if r[0] & 0x80:
            raise ErreurModbus(f"refusé par l'onduleur (code {r[1]})")
        return r

    def lire(self, adresse: int, n: int) -> bytes:
        r = self._echange(struct.pack(">BHH", 3, adresse, n))
        if len(r) != 2 + 2 * n:
            raise ErreurModbus("réponse incomplète")
        return r[2:]

    def u16(self, adresse: int) -> int:
        return struct.unpack(">H", self.lire(adresse, 1))[0]

    def reel(self, adresse: int) -> float:
        b = self.lire(adresse, 2)
        v = struct.unpack(">f", b if self.ordre == 1 else b[2:] + b[:2])[0]
        if not math.isfinite(v):
            raise ErreurModbus(f"valeur illisible (registre {adresse})")
        return v

    def texte(self, adresse: int, n: int) -> str:
        return self.lire(adresse, n).split(b"\0")[0].decode(errors="ignore").strip()

    def limiter(self, pct: int) -> None:
        self._echange(struct.pack(">BHH", 6, R_LIMITE, max(1, min(100, pct))))

    # --- mesures

    def a_un_compteur(self) -> bool:
        try:
            return self.reel(R_TENSION_COMPTEUR) > 100
        except ErreurModbus:
            return False

    def consommation(self) -> float:
        """Consommation de la maison (W), calculée par l'onduleur avec son compteur."""
        return sum(max(0.0, self.reel(r)) for r in (R_CONSO_BATTERIE, R_CONSO_RESEAU, R_CONSO_PV))


def pourcent(watts: float, nominale: int) -> int:
    """Limite en %, arrondie vers le bas pour ne pas injecter plus que permis."""
    return max(1, min(100, math.floor(100 * watts / nominale)))


def reguler(k: Kostal, injection_w: int, production_min: int, duree: int, pas: int) -> None:
    """Tient la limite pendant `duree` secondes (une seule écriture sans compteur)."""
    nominale = k.u16(R_PUISSANCE_MAX)
    if not nominale:
        raise ErreurModbus("puissance nominale illisible")
    if not k.a_un_compteur():
        w = max(injection_w, production_min)
        k.limiter(pourcent(w, nominale))
        print(f"-> sans compteur : production limitée à {pourcent(w, nominale)} %")
        return
    fin, dernier = time.monotonic() + duree, None
    while True:
        conso = k.consommation()
        pct = pourcent(conso + injection_w, nominale)
        if pct != dernier:
            k.limiter(pct)
            dernier = pct
        print(f"   {datetime.now():%H:%M:%S} maison {conso:.0f} W, limite {pct} %, "
              f"onduleur {k.reel(R_PUISSANCE_AC):.0f} W, compteur {k.reel(R_COMPTEUR):.0f} W", flush=True)
        if time.monotonic() + pas > fin:
            return
        time.sleep(pas)


def afficher(k: Kostal) -> None:
    def essai(nom, f):
        try:
            print(f"  {nom} : {f()}")
        except ErreurModbus as e:
            print(f"  {nom} : illisible ({e})")

    essai("modèle", lambda: k.texte(R_NOM, 32))
    essai("puissance nominale", lambda: f"{k.u16(R_PUISSANCE_MAX)} W")
    essai("limite de production (registre 533, parfois lu 0 sans limite)", lambda: f"{k.u16(R_LIMITE)} %")
    essai("puissance de l'onduleur", lambda: f"{k.reel(R_PUISSANCE_AC):.0f} W")
    compteur = k.a_un_compteur()
    print(f"  compteur détecté : {'oui' if compteur else 'non'}")
    if compteur:
        essai("puissance au compteur", lambda: f"{k.reel(R_COMPTEUR):.0f} W (- = injection si compteur côté réseau)")
        essai("consommation de la maison", lambda: f"{k.consommation():.0f} W")
    essai("tension de la batterie", lambda: f"{k.reel(R_TENSION_BATTERIE):.0f} V (0 = pas de batterie)")
    essai("charge de la batterie", lambda: f"{k.reel(R_SOC):.0f} %")


def port_ouvert(ip: str, port: int) -> bool:
    try:
        socket.create_connection((ip, port), timeout=1).close()
        return True
    except OSError:
        return False


def sonder(ip: str, port: int, unite: int) -> str | None:
    """Décrit l'appareil s'il ressemble à un Kostal, sinon None (lecture seule, sans mot de passe)."""
    if port_ouvert(ip, port):
        try:
            k = Kostal(ip, port, unite)
            try:
                return f"{k.texte(R_NOM, 32) or 'onduleur'}, Modbus ACTIF"
            finally:
                k.fermer()
        except (OSError, ErreurModbus):
            return f"port {port} ouvert, mais pas de réponse à l'adresse Modbus {unite}"
    if port_ouvert(ip, 80):
        # page web de l'onduleur : version de son interface, lisible sans connexion
        try:
            sans_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with sans_proxy.open(f"http://{ip}/api/v1/info/version", timeout=4) as r:
                v = json.loads(r.read(10000))
            if "api_version" in v and "sw_version" in v:
                return f"onduleur Kostal probable ({v.get('hostname', '?')}), Modbus PAS ENCORE activé"
        except (OSError, ValueError, TypeError):
            pass
    return None


def chercher(a) -> int:
    from chercher_dongle import reseaux_locaux

    prefixes = [a.reseau.rstrip(".")] if a.reseau else reseaux_locaux()
    if not prefixes:
        print("Aucun réseau local trouvé. Indiquez-le : --chercher --reseau 192.168.1")
        return 1
    trouve = False
    for p in prefixes:
        print(f"Recherche sur {p}.1 à {p}.254 (moins d'une minute)...", flush=True)
        ips = [f"{p}.{i}" for i in range(1, 255)]
        with ThreadPoolExecutor(64) as ex:
            for ip, r in zip(ips, ex.map(lambda ip: sonder(ip, a.port, a.unite), ips)):
                if r:
                    trouve = True
                    print(f"  {ip} : {r}")
                    if "PAS ENCORE" in r:
                        print(f"     Ouvrez http://{ip} dans le navigateur, puis Réglages > Modbus / SunSpec (TCP).")
    if not trouve:
        print("Aucun onduleur Kostal trouvé. Vérifiez que le PC est sur le même réseau que l'onduleur")
        print("(pas un Wi-Fi invité), ou lisez l'adresse IP dans la box.")
    return 0


def principal(a) -> int:
    if a.chercher:
        return chercher(a)
    etat = lire_etat(a.etat)
    if a.simuler:
        print(decider(a.url, a.profil)[1])
        print(f"état enregistré : {'bridé' if etat.get('bride') else 'normal'}")
        return 0

    w = None
    if not (a.lire or a.retablir or a.test_bridage):
        w, explication = decider(a.url, a.profil)
        print(explication)
        if w is None and not etat.get("bride"):
            print("-> aucun changement")
            return 0

    try:
        k = Kostal(a.hote, a.port, a.unite)
    except (OSError, ErreurModbus) as e:
        print(f"Connexion à l'onduleur impossible ({a.hote}:{a.port}, adresse {a.unite}) : {e}")
        print("Vérifiez l'IP, et Réglages > Modbus / SunSpec (TCP) activé dans la page web de l'onduleur.")
        return 2
    try:
        if a.lire:
            afficher(k)
            return 0

        if a.test_bridage or w is not None:
            # noté AVANT d'écrire, pour que le prochain passage remette 100 % quoi qu'il arrive
            ecrire_etat(a.etat, {"bride": True, "depuis": datetime.now().isoformat(timespec="minutes")})

        if a.test_bridage:
            print("essai : injection max 0 W pendant 2 minutes, puis retour à 100 %")
            try:
                reguler(k, 0, a.production_min, 120, a.pas)
                if not k.a_un_compteur():
                    for _ in range(12):
                        time.sleep(a.pas)
                        print(f"   onduleur {k.reel(R_PUISSANCE_AC):.0f} W", flush=True)
            finally:
                retablir(a, k)
        elif w is not None:
            try:
                reguler(k, w, a.production_min, a.duree, a.pas)
            except (OSError, ErreurModbus):
                retablir(a, k)  # mesure perdue : pleine puissance plutôt qu'une limite figée
                raise
        else:  # fin de créneau, ou --retablir
            retablir(a, k)
        return 0
    except KeyboardInterrupt:
        print("interrompu")
        return 1
    except (OSError, ErreurModbus) as e:
        print(f"Erreur de communication avec l'onduleur : {e}")
        return 2
    finally:
        k.fermer()


def retablir(a, k: Kostal) -> None:
    """Remet 100 %, avec une nouvelle connexion si l'actuelle est coupée."""
    try:
        k.limiter(100)
    except (OSError, ErreurModbus):
        neuf = Kostal(a.hote, a.port, a.unite)
        try:
            neuf.limiter(100)
        finally:
            neuf.fermer()
    ecrire_etat(a.etat, {"bride": False})
    print("-> production remise à 100 %")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hote", help="adresse IP de l'onduleur, ex. 192.168.1.60")
    p.add_argument("--port", type=int, default=1502)
    p.add_argument("--unite", type=int, default=71, help="adresse Modbus de l'onduleur (71 d'origine)")
    p.add_argument("--profil", default="spot_negatif",
                   help="profil de consignes : spot_negatif (défaut) ou rachat_negatif_<grd>")
    p.add_argument("--production-min", type=int, default=0,
                   help="sans compteur : production gardée pendant un bridage, en W")
    p.add_argument("--duree", type=int, default=270, help="durée d'un passage de régulation en s (cron 5 min : 270)")
    p.add_argument("--pas", type=int, default=10, help="secondes entre deux réglages")
    p.add_argument("--reseau", help="avec --chercher : réseau à parcourir, ex. 192.168.1")
    p.add_argument("--url", default=URL_CONSIGNES)
    p.add_argument("--etat", type=Path, default=ETAT_DEFAUT)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--chercher", action="store_true", help="cherche l'onduleur sur le réseau local")
    g.add_argument("--lire", action="store_true", help="lecture seule")
    g.add_argument("--simuler", action="store_true", help="affiche la décision sans toucher à l'onduleur")
    g.add_argument("--retablir", action="store_true", help="remet la production à 100 %%")
    g.add_argument("--test-bridage", action="store_true", help="essai de 2 minutes, puis retour à 100 %%")
    a = p.parse_args()
    if not (a.simuler or a.chercher) and not a.hote:
        p.error("--hote est obligatoire (sauf avec --simuler ou --chercher)")
    sys.exit(principal(a))


if __name__ == "__main__":
    main()
