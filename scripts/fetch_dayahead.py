"""
Récupère les prix day-ahead suisses (zone CH) sur Energy-Charts
et écrit data/dayahead.json pour l'application d'autoconsommation Nexergy.

Lancé automatiquement chaque jour par GitHub Actions
(.github/workflows/dayahead.yml). Peut aussi être lancé à la main :
    python scripts/fetch_dayahead.py

Sortie : prix d'aujourd'hui et de demain, au quart d'heure et à l'heure,
en EUR/MWh (source) et en ct CHF/kWh (converti au taux BCE du jour).
Source : Energy-Charts / Fraunhofer ISE — licence CC BY 4.0.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Zurich")
API_PRICE = "https://api.energy-charts.info/price"
API_FX = "https://api.frankfurter.app/latest?from=EUR&to=CHF"
FX_FALLBACK = 0.94  # utilisé seulement si le taux du jour est indisponible
OUT = Path(__file__).resolve().parent.parent / "data" / "dayahead.json"
HIST_DIR = OUT.parent / "historique"  # un fichier par mois + index.json (mode admin de la page)


def get_fx():
    try:
        r = requests.get(API_FX, timeout=30)
        r.raise_for_status()
        return float(r.json()["rates"]["CHF"]), "BCE (frankfurter.app)"
    except Exception as e:  # noqa: BLE001
        print(f"Taux EUR/CHF indisponible ({e}), valeur de secours {FX_FALLBACK}")
        return FX_FALLBACK, "valeur de secours"


def get_prices(start, end):
    r = requests.get(
        API_PRICE,
        params={"bzn": "CH", "start": start.isoformat(), "end": end.isoformat()},
        timeout=60,
    )
    r.raise_for_status()
    d = r.json()
    pts = []
    for ts, p in zip(d["unix_seconds"], d["price"]):
        if p is None:
            continue
        t = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(TZ)
        pts.append((t, float(p)))
    return pts


def to_hourly(pts):
    buckets = {}
    for t, p in pts:
        key = t.replace(minute=0, second=0, microsecond=0)
        buckets.setdefault(key, []).append(p)
    return [(k, sum(v) / len(v)) for k, v in sorted(buckets.items())]


def serialize(pts, fx):
    return [
        {
            "t": t.isoformat(),
            "eur_mwh": round(p, 2),
            "ct_chf_kwh": round(p * fx / 10, 3),  # EUR/MWh -> ct CHF/kWh
        }
        for t, p in pts
    ]


def update_historique(pts, step_min):
    """Ajoute les jours complets (aujourd'hui, et demain s'il est publié) à data/historique/AAAA-MM.json
    et met à jour index.json. Résolution d'origine conservée (la page étend les jours horaires)."""
    expected = 24 * 60 // step_min
    jours = {}
    for t, p in pts:
        j = jours.setdefault(t.date().isoformat(), {"u": [], "p": []})
        j["u"].append(int(t.timestamp()))
        j["p"].append(round(p, 2))
    HIST_DIR.mkdir(parents=True, exist_ok=True)
    idx_path = HIST_DIR / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else {"jours": [], "mois": []}
    for jour, v in jours.items():
        if len(v["u"]) < expected - 4:  # jour incomplet (tolérance changement d'heure) : ignoré
            continue
        mois = jour[:7]
        f = HIST_DIR / f"{mois}.json"
        d = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        d[jour] = v
        f.write_text(json.dumps(dict(sorted(d.items())), separators=(",", ":")), encoding="utf-8")
        if jour not in idx["jours"]:
            idx["jours"].append(jour)
        if mois not in idx["mois"]:
            idx["mois"].append(mois)
    idx["jours"].sort(); idx["mois"].sort()
    idx_path.write_text(json.dumps(idx, separators=(",", ":")), encoding="utf-8")


def main():
    today = datetime.now(TZ).date()
    tomorrow = today + timedelta(days=1)
    if OUT.exists():
        old = json.loads(OUT.read_text(encoding="utf-8"))
        if old.get("demain_disponible") and old.get("demain") == tomorrow.isoformat():
            print("Prix de demain déjà enregistrés : rien à faire.")
            return 0
    pts = get_prices(today, tomorrow + timedelta(days=1))

    # Les données de la veille (si l'API en renvoie) sont écartées
    pts = [(t, p) for t, p in pts if t.date() in (today, tomorrow)]
    n_tomorrow = sum(1 for t, _ in pts if t.date() == tomorrow)

    # L'API peut renvoyer de l'horaire ou du quart d'heure : on détecte le pas
    step_min = 60
    if len(pts) > 1:
        step_min = int((pts[1][0] - pts[0][0]).total_seconds() // 60) or 60
    expected = 24 * 60 // step_min
    tomorrow_ok = n_tomorrow >= expected - 4  # tolérance changement d'heure

    if not tomorrow_ok and OUT.exists():
        old = json.loads(OUT.read_text(encoding="utf-8"))
        if old.get("demain_disponible") and old.get("demain") == tomorrow.isoformat():
            print("Prix de demain pas encore publiés ; fichier existant conservé.")
            return 0

    fx, fx_src = get_fx()
    quarter = pts if step_min == 15 else []
    data = {
        "genere_le": datetime.now(TZ).isoformat(timespec="minutes"),
        "zone": "CH",
        "aujourd_hui": today.isoformat(),
        "demain": tomorrow.isoformat(),
        "demain_disponible": tomorrow_ok,
        "eur_chf": round(fx, 4),
        "eur_chf_source": fx_src,
        "pas_source_min": step_min,
        "quart_heure": serialize(quarter, fx),
        "heure": serialize(to_hourly(pts), fx),
        "source": "Energy-Charts / Fraunhofer ISE (CC BY 4.0)",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    update_historique(pts, step_min)
    print(f"OK : {len(pts)} points, demain complet = {tomorrow_ok}, EUR/CHF = {fx}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
