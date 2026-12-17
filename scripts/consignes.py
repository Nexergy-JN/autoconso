#!/usr/bin/env python3
"""Consignes de bridage de l'injection PV, calculées à partir des prix day-ahead CH.

Lit data/dayahead.json (pas de 15 min) et écrit data/consignes.json : pour chaque
profil, la liste des créneaux où l'injection doit être limitée.

Le boîtier local (Raspberry Pi, scripts/brider_huawei.py) ne fait qu'appliquer ces
consignes. Si le fichier est introuvable, périmé ou invalide, il revient au
fonctionnement normal.

Profils GÉNÉRIQUES uniquement : le dépôt est public, aucune donnée client ici.
  - spot_negatif         : brider quand le spot est négatif ;
  - rachat_negatif_<grd> : brider quand spot + garantie d'origine du GRD est négatif
                           (pour les clients repris au prix du marché).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alertes_mail import charger_tarifs, grds_annee, norm  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DAYAHEAD = ROOT / "data" / "dayahead.json"
OUT = ROOT / "data" / "consignes.json"

VERSION = 1
INJECTION_BRIDEE_W = 0     # consigne pendant un créneau : injection max (W)
VALIDITE_MAX_H = 48        # le boîtier ignore un fichier plus vieux que ça


def creneaux(quarts, seuil_de):
    """Regroupe les quarts d'heure consécutifs dont le prix est sous le seuil."""
    out = []
    for q in quarts:
        debut = datetime.fromisoformat(q["t"])
        fin = debut + timedelta(minutes=15)
        if q["ct_chf_kwh"] < seuil_de(debut):
            if out and out[-1]["fin"] == fin_iso(debut):
                out[-1]["fin"] = fin_iso(fin)
            else:
                out.append({"debut": fin_iso(debut), "fin": fin_iso(fin),
                            "injection_max_w": INJECTION_BRIDEE_W})
    return out


def fin_iso(d):
    return d.isoformat(timespec="minutes")


def go_du_mois(g, mois):
    return g["goH"] if (mois >= 10 or mois <= 3) else g["goE"]


def main():
    da = json.loads(DAYAHEAD.read_text(encoding="utf-8"))
    quarts = da.get("quart_heure") or []
    if not quarts:
        print("pas de prix au quart d'heure : consignes non mises à jour")
        return 0

    profils = {
        "spot_negatif": {
            "description": "Brider quand le prix spot CH est négatif.",
            "creneaux": creneaux(quarts, lambda d: 0.0),
        }
    }

    try:
        tarifs, _ = charger_tarifs()
        annee = datetime.fromisoformat(quarts[0]["t"]).year
        grds, _ = grds_annee(tarifs, annee)
        for g in grds.values():
            profils[f"rachat_negatif_{norm(g['nom'])}"] = {
                "description": f"Brider quand spot + garantie d'origine {g['nom']} est négatif.",
                "creneaux": creneaux(quarts, lambda d, g=g: -go_du_mois(g, d.month)),
            }
    except Exception as e:  # les tarifs ne doivent jamais bloquer la consigne de base
        print(f"tarifs GRD indisponibles ({e}) : seul le profil spot_negatif est publié")

    derniere = datetime.fromisoformat(quarts[-1]["t"]) + timedelta(minutes=15)
    data = {
        "version": VERSION,
        "genere_le": datetime.now(timezone.utc).astimezone(derniere.tzinfo).isoformat(timespec="minutes"),
        "prix_du": da.get("genere_le"),
        "valable_jusqu_a": fin_iso(derniere),
        "validite_max_h": VALIDITE_MAX_H,
        "regle": "Hors créneau, ou si ce fichier est périmé ou illisible : fonctionnement normal.",
        "profils": profils,
    }

    ancien = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    if {k: v for k, v in ancien.items() if k != "genere_le"} == {k: v for k, v in data.items() if k != "genere_le"}:
        print("consignes inchangées")
        return 0
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    n = sum(len(p["creneaux"]) for p in profils.values())
    print(f"consignes écrites : {len(profils)} profils, {n} créneaux, valables jusqu'au {data['valable_jusqu_a']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
