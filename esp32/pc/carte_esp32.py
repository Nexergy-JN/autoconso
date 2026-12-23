# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["esptool==5.7.0", "pyserial>=3.5"]
# ///
"""Dialoguer avec la carte ESP32-S3 (SB202-003) branchée en USB-C au PC.

  uv run carte_esp32.py identifier    # quelle puce, quelle mémoire, est-elle verrouillée ?
  uv run carte_esp32.py sauvegarder   # copie toute la mémoire dans un fichier .bin
  uv run carte_esp32.py installer     # EFFACE la carte et y met le programme Nexergy
  uv run carte_esp32.py configurer    # donne à la carte le Wi-Fi et l'adresse de l'onduleur
  uv run carte_esp32.py etat          # état de la carte et ses derniers messages
  uv run carte_esp32.py restaurer     # remet l'ancien programme depuis la sauvegarde

« identifier » et « sauvegarder » ne font que LIRE la carte. « installer » refuse de démarrer sans
une sauvegarde complète à côté de ce fichier. Le mot de passe Wi-Fi va directement du clavier à la
carte : il n'est écrit dans aucun fichier du PC.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports

DOSSIER = Path(__file__).resolve().parent
JOURNAL = DOSSIER / "resultat_carte.txt"
VID_ESPRESSIF = 0x303A
PROGRAMME = DOSSIER / "nexergy_esp32_complet.bin"
TAILLE_FLASH = 16 * 1024 * 1024
ONDULEUR_DEFAUT = "172.22.22.110"
AIDE_PORT = """
La carte n'est pas visible. À essayer dans l'ordre :
  1. un autre câble USB-C (beaucoup de câbles ne font que charger) et une autre prise du PC ;
  2. débrancher la carte, garder le petit bouton S2 appuyé, rebrancher, attendre 2 s, relâcher ;
  3. relancer ce choix.
"""


def dire(texte: str) -> None:
    print(texte, flush=True)
    with JOURNAL.open("a", encoding="utf-8") as f:
        f.write(texte + "\n")


def trouver_port(force: str | None) -> str | None:
    ports = list(list_ports.comports())
    dire("Ports série du PC :" + ("" if ports else " aucun"))
    for p in ports:
        ident = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "sans identifiant USB"
        dire(f"  {p.device}  {p.description}  [{ident}]")
    if force:
        return force
    espressif = [p.device for p in ports if p.vid == VID_ESPRESSIF]
    if len(espressif) == 1:
        return espressif[0]
    if len(espressif) > 1:
        dire("Plusieurs cartes Espressif sont branchées : n'en laisser qu'une.")
        return None
    dire(AIDE_PORT)
    return None


def esptool(port: str, *args: str, montrer: bool = False) -> tuple[int, str]:
    """Lance esptool ; montrer=True laisse passer l'affichage (barre de progression)."""
    cmd = [sys.executable, "-m", "esptool", "--chip", "esp32s3", "--port", port, *args]
    if montrer:
        return subprocess.run(cmd).returncode, ""
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


def verrous(sortie: str) -> list[str]:
    """Protections qui empêcheraient de mettre notre programme (lues dans get-security-info)."""
    v = []
    if re.search(r"Secure Boot:\s*Enabled", sortie, re.I):
        v.append("démarrage sécurisé actif : seul un programme signé par le fabricant démarre")
    if re.search(r"Flash Encryption:\s*Enabled", sortie, re.I):
        v.append("mémoire chiffrée : la sauvegarde serait illisible")
    if re.search(r"in Secure Download Mode", sortie, re.I):
        v.append("mode de téléchargement restreint")
    return v


def identifier(port: str) -> int:
    # sans redémarrage à la fin : l'ancien programme pourrait couper le port USB avant la 2e lecture
    code_secu, secu = esptool(port, "--after", "no-reset", "get-security-info")
    dire(secu)
    v = verrous(secu)
    if v:
        dire("RÉSULTAT : la carte répond, mais elle est VERROUILLÉE :")
        for x in v:
            dire(f"  - {x}")
        return 1
    code, sortie = esptool(port, "flash-id")
    dire(sortie)
    if code:
        dire(f"ÉCHEC : le port {port} existe mais la puce ne répond pas correctement.")
        dire(AIDE_PORT)
        return 1
    if code_secu or "Secure Boot:" not in secu or "Flash Encryption:" not in secu:
        dire("RÉSULTAT : la carte répond, mais l'état des protections n'a pas pu être lu.")
        return 1
    dire("RÉSULTAT : la carte répond et n'est pas verrouillée. On peut continuer.")
    return 0


def sauvegarder(port: str) -> int:
    fichier = DOSSIER / f"sauvegarde_carte_{datetime.now():%Y%m%d_%H%M%S}.bin"
    partiel = fichier.with_suffix(".partiel")
    print("Lecture de toute la mémoire, plusieurs minutes. Ne pas débrancher.", flush=True)
    code, _ = esptool(port, "read-flash", "0", "ALL", str(partiel), montrer=True)
    if code or not partiel.exists() or partiel.stat().st_size == 0:
        partiel.unlink(missing_ok=True)
        dire("ÉCHEC de la sauvegarde. Rien n'a été modifié dans la carte ; on peut recommencer.")
        return 1
    partiel.rename(fichier)
    donnees = fichier.read_bytes()
    dire(f"RÉSULTAT : sauvegarde de {len(donnees) / 1048576:.0f} Mo dans {fichier.name}")
    dire(f"  empreinte SHA-256 : {hashlib.sha256(donnees).hexdigest()}")
    return 0


def derniere_sauvegarde() -> Path | None:
    completes = [f for f in DOSSIER.glob("sauvegarde_carte_*.bin") if f.stat().st_size == TAILLE_FLASH]
    return max(completes, key=lambda f: f.name, default=None)


def ecrire_memoire(port: str, image: Path) -> int:
    code, _ = esptool(port, "write-flash", "--erase-all", "0", str(image), montrer=True)
    if code:
        dire("ÉCHEC de l'écriture. Relancer le même choix ; la carte reste récupérable par le bouton S2.")
    return code


def installer(port: str) -> int:
    if not PROGRAMME.exists():
        dire(f"Le fichier {PROGRAMME.name} manque : extraire tout le zip dans le même dossier.")
        return 1
    if not derniere_sauvegarde():
        dire("Pas de sauvegarde complète (16 Mo) dans ce dossier : faire d'abord le choix 2.")
        return 1
    if identifier(port):
        return 1
    if input("Effacer la carte et installer le programme Nexergy ? (oui/non) ").strip().lower() != "oui":
        dire("Annulé, rien n'a été modifié.")
        return 1
    if ecrire_memoire(port, PROGRAMME):
        return 1
    dire("RÉSULTAT : programme installé. Débrancher et rebrancher la carte, puis régler le Wi-Fi.")
    return 0


def restaurer(port: str) -> int:
    image = derniere_sauvegarde()
    if not image:
        dire("Aucune sauvegarde complète (16 Mo) dans ce dossier.")
        return 1
    if input(f"Remettre l'ancien programme ({image.name}) ? (oui/non) ").strip().lower() != "oui":
        dire("Annulé, rien n'a été modifié.")
        return 1
    if ecrire_memoire(port, image):
        return 1
    dire("RÉSULTAT : ancien programme remis.")
    return 0


def ouvrir(port: str) -> serial.Serial:
    s = serial.Serial(baudrate=115200, timeout=0.2, write_timeout=5)
    s.dtr = s.rts = False  # sinon l'ouverture du port peut redémarrer la carte
    s.port = port
    s.open()
    return s


def ecouter(s: serial.Serial, secondes: float, fin: str | None = None) -> str:
    """Affiche ce que dit la carte ; s'arrête après « fin » ou au bout du temps."""
    recu, limite = "", time.monotonic() + secondes
    while time.monotonic() < limite:
        bloc = s.read(256).decode("utf-8", errors="replace").replace("\r", "")
        if bloc:
            print(bloc, end="", flush=True)
            recu += bloc
        if (fin and fin in recu) or "ERREUR" in recu and recu.endswith("\n"):
            break
    with JOURNAL.open("a", encoding="utf-8") as f:
        f.write(recu)
    return recu


def commande(s: serial.Serial, texte: str, fin: str, secondes: float = 8) -> str | None:
    """Envoie une commande ; rend la réponse, ou None si « fin » n'y est pas."""
    s.write(f"\n{texte}\n".encode())
    recu = ecouter(s, secondes, fin)
    return recu if fin in recu else None


def configurer(port: str) -> int:
    print("La carte ne connaît que le Wi-Fi 2,4 GHz.")
    nom = input("Nom du Wi-Fi : ").strip()
    mdp = getpass.getpass("Mot de passe du Wi-Fi (rien ne s'affiche, c'est normal) : ")
    ip = input(f"Adresse de l'onduleur [{ONDULEUR_DEFAUT}] : ").strip() or ONDULEUR_DEFAUT
    if not nom:
        dire("Nom du Wi-Fi vide, rien n'a été envoyé.")
        return 1
    with ouvrir(port) as s:
        if not commande(s, f"onduleur {ip}", "OK onduleur"):
            dire("ÉCHEC : la carte n'a pas accepté l'adresse, ou ne répond pas (programme installé ?).")
            return 1
        recu = commande(s, f"wifi {nom.encode().hex()} {mdp.encode().hex()}", "OK wifi")
        if recu is None:
            dire("ÉCHEC : la carte n'a pas accepté le Wi-Fi.")
            return 1
        print("Connexion au Wi-Fi, 40 secondes au plus...")
        if "WIFI connecte" not in recu and "WIFI connecte" not in ecouter(s, 40, "/\n"):
            dire("ÉCHEC : pas de connexion. Vérifier le nom, le mot de passe et le 2,4 GHz, puis recommencer.")
            return 1
    dire("RÉSULTAT : carte connectée au Wi-Fi. Premier relevé dans 5 minutes au plus, sur la page ci-dessus.")
    return 0


def etat(port: str) -> int:
    with ouvrir(port) as s:
        ok = commande(s, "etat", "coupures wifi")
        ecouter(s, 1)
    if not ok:
        dire("La carte ne répond pas : le programme Nexergy est-il installé ?")
    return 0 if ok else 1


ACTIONS = {"identifier": identifier, "sauvegarder": sauvegarder, "installer": installer,
           "configurer": configurer, "etat": etat, "restaurer": restaurer}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=list(ACTIONS))
    p.add_argument("--port", help="port série, ex. COM5 (sinon trouvé tout seul)")
    a = p.parse_args()
    dire(f"\n===== {datetime.now():%d.%m.%Y %H:%M} {a.action} =====")
    port = trouver_port(a.port)
    if not port:
        return 1
    dire(f"Carte sur {port}")
    try:
        return ACTIONS[a.action](port)
    except serial.SerialException as e:
        dire(f"ÉCHEC : port {port} inutilisable ({e}). Débrancher, rebrancher et recommencer.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
