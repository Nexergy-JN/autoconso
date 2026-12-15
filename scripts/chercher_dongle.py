# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Cherche sur le réseau local un onduleur Huawei joignable en Modbus TCP (port 502).

Lecture seule : ouvre le port 502 de chaque adresse du réseau (x.x.x.1 à 254), puis,
s'il répond, lit le nom du modèle (registre 30000) avec l'adresse esclave 1, puis 0.
Aucun réglage n'est écrit.

  uv run chercher_dongle.py                 # réseau détecté automatiquement
  uv run chercher_dongle.py 192.168.1       # forcer le réseau à scanner
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import struct
import sys

PORT = 502
DELAI_CONNEXION = 0.6


def reseaux_locaux() -> list[str]:
    """Préfixes /24 des cartes réseau du PC (ex. '192.168.1')."""
    ips = set()
    try:  # carte qui sert à sortir sur internet
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    out = []
    for ip in sorted(ips):
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not ip.startswith("169.254"):
            out.append(ip.rsplit(".", 1)[0])
    return sorted(set(out))


async def port_ouvert(ip: str) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, PORT), DELAI_CONNEXION)
        w.close()
        return True
    except Exception:
        return False


async def lire_modele(ip: str, unite: int) -> str | None:
    """Lit 15 registres à partir de 30000 (nom du modèle Huawei), fonction 0x03."""
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(ip, PORT), 3)
    except Exception:
        return None
    try:
        await asyncio.sleep(1)  # le SDongle aime un petit délai après la connexion
        w.write(struct.pack(">HHHBBHH", 1, 0, 6, unite, 3, 30000, 15))
        await w.drain()
        entete = await asyncio.wait_for(r.readexactly(9), 5)
        _, _, _, _, fonction, n = struct.unpack(">HHHBBB", entete)
        if fonction != 3:
            return None
        texte = (await asyncio.wait_for(r.readexactly(n), 5)).split(b"\0")[0].decode(errors="ignore").strip()
        return texte or "?"
    except Exception:
        return None
    finally:
        w.close()


async def principal(prefixes: list[str]) -> int:
    if not prefixes:
        print("Aucun réseau local trouvé. Indiquez-le : chercher_dongle.py 192.168.1")
        return 1
    trouves = []
    for p in prefixes:
        print(f"Recherche sur {p}.1 à {p}.254 (port {PORT})...")
        ips = [f"{p}.{i}" for i in range(1, 255)]
        res = await asyncio.gather(*(port_ouvert(ip) for ip in ips))
        trouves += [ip for ip, ok in zip(ips, res) if ok]

    if not trouves:
        print("\nAucun appareil n'a le port 502 ouvert.")
        print("=> Modbus TCP n'est probablement pas encore activé sur le dongle,")
        print("   ou le PC n'est pas sur le même réseau que le dongle.")
        return 0

    print(f"\nPort 502 ouvert sur : {', '.join(trouves)}")
    for ip in trouves:
        for unite in (1, 0):
            modele = await lire_modele(ip, unite)
            if modele:
                print(f"  {ip} : onduleur trouvé, modèle « {modele} », adresse esclave {unite}")
                print(f"  => Modbus TCP est ACTIF. Dans tester_onduleur.bat, IP = {ip}, adresse = {unite}")
                break
        else:
            print(f"  {ip} : port 502 ouvert, mais pas de réponse Huawei (autre appareil, ou mode restreint)")
    return 0


if __name__ == "__main__":
    pre = [a.rstrip(".") for a in sys.argv[1:]] or reseaux_locaux()
    sys.exit(asyncio.run(principal(pre)))
