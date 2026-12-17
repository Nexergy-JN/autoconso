# /// script
# requires-python = ">=3.12"
# dependencies = ["huawei-solar==3.2.4"]
# ///
"""Chercher la borne Huawei (SCharger) en Modbus TCP. LECTURE SEULE, rien n'est écrit.

Pour chaque adresse IP donnée, essaie :
  - la liste des appareils annoncés (identification Modbus) sur les adresses esclaves 0 et 1 ;
  - sur les adresses esclaves 0 à 20 : modèle onduleur (30000), modèle borne (30078),
    état du pistolet (31006) et puissance de charge (31024).

  uv run sonder_borne.py 172.22.22.196 172.22.22.110
"""

from __future__ import annotations

import asyncio
import sys

ETATS = {0: "libre", 1: "voiture branchée", 2: "attente programmée", 3: "en charge", 4: "charge terminée",
         5: "défaut", 6: "attente", 7: "mise à jour", 8: "démarrage", 9: "alarme",
         10: "attente solaire", 11: "charge solaire"}


async def essayer(client, nom):
    try:
        return (await asyncio.wait_for(client.get(nom), 4)).value
    except Exception:
        return None


async def sonder(ip: str) -> None:
    from huawei_solar import create_tcp_client, get_device_infos
    from huawei_solar import register_names as rn

    print(f"\n=== {ip} ===")
    base = create_tcp_client(ip, 502, unit_id=0)
    try:
        await asyncio.wait_for(base.connect(), 10)
    except Exception as e:
        print(f"  connexion impossible : {e!r}")
        return
    try:
        for u in (0, 1):
            try:
                infos = await asyncio.wait_for(get_device_infos(base.for_unit_id(u)), 8)
                for i in infos:
                    print(f"  [annoncé via esclave {u}] adresse {i.device_id} : {i.model} "
                          f"(parent {i.parent_device_id}, logiciel {i.software_version})")
            except Exception:
                pass
        trouve = False
        for u in range(0, 21):
            c = base.for_unit_id(u)
            onduleur = await essayer(c, rn.MODEL_NAME)
            borne = await essayer(c, rn.CHARGER_MODEL)
            etat = await essayer(c, rn.CHARGER_GUN_WORK_STATUS)
            kw = await essayer(c, rn.CHARGER_GUN_OUTPUT_POWER) if etat is not None else None
            if onduleur or borne or etat is not None:
                trouve = True
                txt = [f"  esclave {u} :"]
                if onduleur:
                    txt.append(f"onduleur {onduleur}")
                if borne:
                    txt.append(f"borne {borne}")
                if etat is not None:
                    txt.append(f"pistolet = {int(etat)} ({ETATS.get(int(etat), '?')}), {kw} kW")
                print(" ".join(txt))
        if not trouve:
            print("  aucune réponse Huawei sur les esclaves 0 à 20")
    finally:
        try:
            await base.disconnect()
        except Exception:
            pass


async def main(ips):
    for ip in ips:
        await sonder(ip)


if __name__ == "__main__":
    ips = sys.argv[1:] or [input("Adresse(s) IP à sonder, séparées par un espace : ").strip()]
    ips = [x for a in ips for x in a.split()]
    asyncio.run(main(ips))
