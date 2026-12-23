"""Essaie le code de lecture de la carte contre un faux SDongle (sans carte) : python3 essais/tester.py"""

import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ICI = Path(__file__).resolve().parent
MAIN = ICI.parent / "main"


def i32(v):
    return list(struct.unpack(">HH", struct.pack(">i", v)))


NORMAL = {32106: i32(7629512), 32080: i32(1280), 37100: [1], 37113: i32(-350), 37119: i32(6477801) + i32(1707855)}


class FauxDongle(threading.Thread):
    """mode : normal, morceaux, retard, exception, muet, coupe, charabia"""

    def __init__(self, registres, mode="normal"):
        super().__init__(daemon=True)
        self.reg, self.mode, self.fonctions = registres, mode, set()
        self.s = socket.create_server(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        self.start()

    def run(self):
        c, _ = self.s.accept()
        with c:
            while len(q := c.recv(12)) == 12:
                tid, _, _, u, f, adr, n = struct.unpack(">HHHBBHH", q)
                self.fonctions.add(f)
                r = self.reg.get(adr)
                if self.mode == "muet":
                    time.sleep(5)
                    return
                if self.mode == "coupe":
                    return
                if self.mode == "charabia":
                    c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    continue
                if self.mode == "exception":
                    pdu = bytes([f | 0x80, 6])
                elif r is None:
                    pdu = bytes([f | 0x80, 2])
                else:
                    assert len(r) == n, f"{n} registres demandés à {adr}"
                    pdu = bytes([f, 2 * n]) + struct.pack(f">{n}H", *r)
                rep = struct.pack(">HHHB", tid, 0, len(pdu) + 1, u) + pdu
                if self.mode == "retard":  # une vieille réponse arrive d'abord
                    rep = struct.pack(">HHHB", (tid - 1) & 0xFFFF, 0, 5, u) + bytes([3, 2, 9, 9]) + rep
                if self.mode == "morceaux":
                    for b in rep:
                        c.sendall(bytes([b]))
                        time.sleep(0.002)
                else:
                    c.sendall(rep)


BON = "0 76295.12 64778.01 17078.55 1280 -350"
SANS = {k: v for k, v in NORMAL.items() if k < 37000}
CAS = [
    ("normal", NORMAL, "normal", BON),
    ("réponse en morceaux", NORMAL, "morceaux", BON),
    ("réponse en retard ignorée", NORMAL, "retard", BON),
    ("injection rendue négative", NORMAL | {37119: i32(-6477801) + i32(1707855)}, "normal", BON),
    ("compteur absent", SANS, "normal", "0 76295.12 nan nan 1280 nan"),
    ("compteur hors service", NORMAL | {37100: [0]}, "normal", "0 76295.12 nan nan 1280 nan"),
    ("valeurs invalides", NORMAL | {32080: i32(0x7FFFFFFF), 32106: [0xFFFF, 0xFFFF]}, "normal",
     "0 nan 64778.01 17078.55 nan -350"),
    ("onduleur occupé", NORMAL, "exception", "6 "),
    ("pas de réponse", NORMAL, "muet", "-2 "),
    ("connexion coupée", NORMAL, "coupe", "-3 "),
    ("réponse incompréhensible", NORMAL, "charabia", "-4 "),
]


def main():
    with tempfile.TemporaryDirectory() as d:
        exe = f"{d}/test_huawei"
        subprocess.run(["gcc", "-std=gnu17", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined", f"-I{MAIN}",
                        ICI / "test_huawei.c", MAIN / "huawei.c", MAIN / "modbus_tcp.c", "-lm", "-o", exe], check=True)
        lancer = lambda port: subprocess.Popen([exe, str(port)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        faux = [FauxDongle(r, m) for _, r, m, _ in CAS]
        procs = [lancer(f.port) for f in faux]
        with socket.socket() as libre:  # port sans personne derrière
            libre.bind(("127.0.0.1", 0))
            port_ferme = libre.getsockname()[1]
        procs.append(lancer(port_ferme))
        rates = 0
        for (nom, _, _, attendu), p in zip(CAS + [("personne au bout", None, None, "-1 ")], procs):
            sortie = p.communicate(timeout=20)[0].strip()
            ok = sortie == attendu if attendu[-1] != " " else sortie.startswith(attendu)
            rates += not ok
            print("ok   " if ok else "RATÉ ", nom, "" if ok else f": {sortie!r} au lieu de {attendu!r}")
        ecrit = set().union(*(f.fonctions for f in faux)) - {3}
        print("ok    lecture seule (fonction 3 uniquement)" if not ecrit else f"RATÉ  fonctions utilisées : {ecrit}")
    return 1 if rates or ecrit else 0


if __name__ == "__main__":
    sys.exit(main())
