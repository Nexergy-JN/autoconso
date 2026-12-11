#!/usr/bin/env python3
"""Convertit Tarifs_GRD.xlsx (un onglet par année) en data/tarifs.json lu par la page.
Usage : python scripts/tarifs_vers_json.py [Tarifs_GRD.xlsx] [data/tarifs.json]"""
import json, os, sys

def _num(v):
    return float(v) if isinstance(v, (int, float)) else None


def _type_reprise(txt):
    t = (txt or "").lower()
    if "march" in t:
        return "marche"
    if "trim" in t:
        return "trim"
    if "mens" in t:
        return "mens"
    if "fixe" in t:
        return "fixe"
    return "autre"


def _blocs_feuille(rows):
    """Une feuille -> {annee: [grds]} (un ou plusieurs blocs côte à côte, l'année est en première ligne)."""
    lig_annee, lig_nom, lig_sous, lig_saison = rows[0], rows[3], rows[4], rows[5]
    blocs = [(i, int(v)) for i, v in enumerate(lig_annee) if isinstance(v, (int, float)) and 2000 < v < 2100]
    out = {}
    for n, (c0, an) in enumerate(blocs):
        c1 = blocs[n + 1][0] if n + 1 < len(blocs) else len(lig_nom)
        def col(lig, label):
            for i in range(c0, c1):
                if isinstance(lig[i], str) and lig[i].strip().lower() == label.lower():
                    return i
            return None
        c = {k: col(lig_sous, lbl) for k, lbl in [("ach", "Acheminement"), ("sg", "Swissgrid"), ("pcp", "PCP"),
             ("rcp", "RCP"), ("res", "Réserve"), ("sol", "Solidaire"), ("ht", "HT"), ("sys", "Système")]}
        c["goh"], c["goe"] = col(lig_saison, "hiver"), col(lig_saison, "été")
        manque = [k for k, v in c.items() if v is None and k != "sg"]
        if manque:
            raise RuntimeError(f"année {an} : colonnes introuvables dans l'Excel : {manque}")
        c["fixe"] = c["sys"] + 1 if c["sys"] + 1 < c["goh"] else None
        grds = []
        for r in rows[6:]:
            nom = r[c0] if c0 < len(r) else None
            if not isinstance(nom, str) or not nom.strip():
                continue
            g = lambda k: (_num(r[c[k]]) if c.get(k) is not None else None) or 0.0
            energie = _num(r[c0 + 1]) or 0.0
            reseau = g("ach") + g("sg") + g("pcp")
            taxes = g("rcp") + g("res") + g("sol")
            ht = _num(r[c["ht"]]) or round(energie + reseau + taxes, 4)
            pv = r[c["sys"]] if isinstance(r[c["sys"]], str) else ""
            grds.append({"nom": nom.strip(), "ht": round(ht, 4), "energie": round(energie, 4),
                         "reseau": round(reseau, 4), "taxes": round(taxes, 4),
                         "pv": _type_reprise(pv), "pvTexte": pv.strip(),
                         "fixe": _num(r[c["fixe"]]) if c["fixe"] is not None else None,
                         "goH": _num(r[c["goh"]]) or 0.0, "goE": _num(r[c["goe"]]) or 0.0})
        out[an] = grds
    return out


def lire_tarifs(chemin, annee=None):
    """Lit TOUTES les années du fichier Excel (un onglet par année, ou plusieurs blocs dans un onglet).
    Renvoie {"annees": {"2026": [grds], "2027": [grds]}} ; la page choisit l'année en cours toute seule
    (annee=... force l'année, utile pour tester)."""
    try:
        import openpyxl
    except ImportError:
        raise RuntimeError("la librairie openpyxl est nécessaire pour lire l'Excel : pip install openpyxl")
    wb = openpyxl.load_workbook(chemin, data_only=True)
    tout = {}
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        if len(rows) < 7:
            continue
        try:
            tout.update(_blocs_feuille(rows))
        except (IndexError, TypeError):
            continue
    if not tout:
        raise RuntimeError("aucune année trouvée (l'année doit figurer en A1 de chaque onglet)")
    res = {"annees": {str(a): tout[a] for a in sorted(tout)}}
    if annee:
        res["force"] = int(annee)
    return res


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "Tarifs_GRD.xlsx"
    dst = sys.argv[2] if len(sys.argv) > 2 else os.path.join("data", "tarifs.json")
    t = lire_tarifs(src)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=1)
    print("OK :", dst, "-", ", ".join(f"{a} ({len(g)} GRD)" for a, g in t["annees"].items()))
