"""
Envoie un mail de conseil quand les prix day-ahead de demain ont quelque chose
de particulier, personnalisé selon le GRD de chaque client.

Lancé par GitHub Actions juste après scripts/fetch_dayahead.py.

Données lues :
  - data/dayahead.json                 (prix de demain)
  - data/tarifs.json, sinon DEFTAR dans index.html (tarifs des GRD)
  - variables d'environnement (secrets GitHub, jamais dans le dépôt) :
      SMTP_PASSWORD     mot de passe de info@nexergy.ch          (obligatoire)
      ALERTES_CLIENTS   une ligne par client : Nom ; e-mail ; GRD (facultatif)
      ALERTES_ADMIN     adresse qui reçoit le résumé (défaut : SMTP_USER)
      SMTP_USER / SMTP_HOST / SMTP_PORT   (défaut info@nexergy.ch / mail.infomaniak.com / 465)
      ALERTES_TEST=1    envoie seulement le résumé à l'admin, même sans événement
      ALERTES_TOUS_GRD=1  alerte aussi les clients dont le GRD ne rachète pas au prix du marché
  Avant 2027, tous les clients sont alertés (simulation « reprise au prix du marché », comme la page).

Confidentialité : le dépôt est public, les journaux d'Actions aussi.
Ce script n'écrit JAMAIS de nom ni d'adresse dans le journal, seulement des nombres.
"""

import json
import os
import re
import smtplib
import ssl
import sys
import unicodedata
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DAYAHEAD = ROOT / "data" / "dayahead.json"
TARIFS = ROOT / "data" / "tarifs.json"
INDEX = ROOT / "index.html"
ETAT = ROOT / "data" / "alertes_etat.json"  # seulement la date du dernier envoi (aucune donnée perso)

TVA = 1.081
URL_PAGE = "https://nexergy.ch/autoconsommation"

# ---- Seuils (à valider) -------------------------------------------------------
HEURE_DEBUT, HEURE_FIN = 8, 18   # plage où le PV produit (heures locales, fin exclue)
SEUIL_NEGATIF = 0.0              # ct/kWh : spot + GO en dessous = injection facturée
PREMIERE_ANNEE_MARCHE = 2027    # avant : simulation « reprise au prix du marché » pour tous (comme la page)
MIN_HEURES = 1                   # nombre d'heures minimum (8h–18h) pour déclencher une alerte
# --------------------------------------------------------------------------------


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def charger_tarifs():
    if TARIFS.exists():
        return json.loads(TARIFS.read_text(encoding="utf-8")), "data/tarifs.json"
    m = re.search(r"const DEFTAR=(\{.*?\});", INDEX.read_text(encoding="utf-8"))
    if not m:
        raise RuntimeError("tarifs introuvables (ni data/tarifs.json ni DEFTAR dans index.html)")
    return json.loads(m.group(1)), "tarifs intégrés à index.html"


def grds_annee(tarifs, annee):
    annees = sorted(int(a) for a in tarifs["annees"])
    choix = max([a for a in annees if a <= annee] or [annees[0]])
    return {norm(g["nom"]): g for g in tarifs["annees"][str(choix)]}, choix


def lire_clients(texte):
    clients, erreurs = [], 0
    for ligne in (texte or "").splitlines():
        ligne = ligne.strip()
        if not ligne or ligne.startswith("#"):
            continue
        morceaux = [p.strip() for p in ligne.split(";")]
        if len(morceaux) != 3 or "@" not in morceaux[1]:
            erreurs += 1
            continue
        clients.append({"nom": morceaux[0], "email": morceaux[1], "grd": morceaux[2]})
    return clients, erreurs


def fmt_h(h):
    return f"{h}h"


def ct(x):
    return f"{x:.1f}".replace(".", ",")


def plages(heures):
    """[9,10,11,14] -> 'de 9h à 12h et de 14h à 15h'"""
    out, debut, prec = [], None, None
    for h in sorted(heures):
        if debut is None:
            debut = prec = h
        elif h == prec + 1:
            prec = h
        else:
            out.append(f"de {fmt_h(debut)} à {fmt_h(prec + 1)}")
            debut = prec = h
    if debut is not None:
        out.append(f"de {fmt_h(debut)} à {fmt_h(prec + 1)}")
    return " et ".join(out)


def analyser(prix_h, g, mois):
    """prix_h : {heure: ct CHF/kWh}. Retourne la liste des événements pour ce GRD."""
    go = g["goH"] if (mois >= 10 or mois <= 3) else g["goE"]
    achat = g["ht"] * TVA
    jour = {h: p for h, p in prix_h.items() if HEURE_DEBUT <= h < HEURE_FIN}
    ev = []
    neg = sorted(h for h, p in jour.items() if p + go < SEUIL_NEGATIF)
    if len(neg) >= MIN_HEURES:
        ev.append({
            "type": "negatif", "heures": neg,
            "titre": "Prix négatifs",
            "action": f"Autoconsommez au maximum {plages(neg)}",
            "detail": "Injecter coûte au lieu de rapporter. Faites tourner vos appareils à ces heures, "
                      "ou limitez la production si votre installation le permet.",
        })
    haut = sorted(h for h, p in jour.items() if p + go > achat)
    if len(haut) >= MIN_HEURES:
        ev.append({
            "type": "haut", "heures": haut,
            "titre": "Injection plus intéressante que l'autoconsommation",
            "action": f"Évitez d'autoconsommer {plages(haut)}",
            "detail": f"Le courant injecté sera mieux payé que votre tarif d'achat "
                      f"({ct(achat)} ct/kWh). Décalez vos appareils hors de ces heures.",
        })
    ev.sort(key=lambda e: e["heures"][0])  # ordre chronologique
    return ev, achat, go


COUL = {"negatif": "#1f6fd1", "haut": "#e07b00"}


def graphique(prix_h, achat, go, ev):
    """PNG : prix de rachat (spot + GO) heure par heure, ligne du tarif d'achat, heures en alerte colorées."""
    import io
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    couleur_h = {}
    for e in ev:
        for h in e["heures"]:
            couleur_h[h] = COUL[e["type"]]
    hs = sorted(prix_h)
    vals = [prix_h[h] + go for h in hs]
    fig, ax = plt.subplots(figsize=(6, 3.3), dpi=110)
    ax.bar(hs, vals, width=0.8, align="edge", color=[couleur_h.get(h, "#c9ced6") for h in hs])
    ax.axhline(achat, color="#333", lw=1.4, ls="--")
    ax.text(0.2, achat, f" votre tarif d'achat {ct(achat)} ct", va="bottom", fontsize=10, color="#333")
    ax.axhline(0, color="#999", lw=0.8)
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 3))
    ax.set_xticklabels([f"{h}h" for h in range(0, 25, 3)], fontsize=10)
    ax.tick_params(axis="y", labelsize=10)
    ax.set_ylabel("ct/kWh", fontsize=10)
    ax.set_title("Prix de rachat de demain, heure par heure", fontsize=11, loc="left")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def mail_client(nom, g, jour_txt, ev, achat, go, prix_h):
    """Retourne (sujet, texte brut, html, png)."""
    from html import escape
    if ev:
        sujet = f"Demain {jour_txt} : " + " · ".join(e["action"] for e in ev)
    else:
        sujet = f"Demain {jour_txt} : pas de situation particulière"
    lignes = [f"Bonjour {nom},", "", f"Demain {jour_txt}, situation particulière :", ""]
    for e in ev:
        lignes += [f"► {e['action']}", f"  {e['detail']}", ""]
    if not ev:
        lignes += ["Rien de particulier demain.", ""]
    rappel = g.get("_rappel") or []
    if rappel:
        lignes += ["Rappel pour aujourd'hui : " + " · ".join(e["action"] for e in rappel), ""]
    lignes += [f"Détail : {URL_PAGE}", "", "Nexergy", "",
               "Pour ne plus recevoir ces alertes, répondez simplement à ce mail."]
    texte = "\n".join(lignes)

    blocs = "".join(
        f'<div style="border-left:6px solid {COUL[e["type"]]};padding:8px 12px;margin:0 0 12px;background:#f6f7f9">'
        f'<div style="font-size:18px;font-weight:bold;color:{COUL[e["type"]]}">{escape(e["action"])}</div>'
        f'<div style="font-size:14px;color:#444;margin-top:4px">{escape(e["detail"])}</div></div>'
        for e in ev) or '<p style="font-size:16px">Rien de particulier demain.</p>'
    rappel_html = (
        '<p style="font-size:14px;margin:12px 0;padding:8px 12px;background:#f6f7f9">'
        "<b>Rappel pour aujourd'hui :</b> " + escape(" · ".join(e["action"] for e in rappel)) + "</p>"
    ) if rappel else ""
    html = f"""<!DOCTYPE html><html><body style="margin:0;padding:16px;font-family:Arial,Helvetica,sans-serif;color:#222">
<div style="max-width:600px;margin:auto">
<p style="font-size:15px;margin:0 0 12px">Bonjour {escape(nom)},<br>demain <b>{escape(jour_txt)}</b>, situation particulière ({escape(g['nom'])}) :</p>
{blocs}
<img src="cid:graph" alt="Graphique des prix de demain" style="width:100%;max-width:600px;height:auto;display:block;margin:8px 0">
{rappel_html}
<p style="font-size:13px;margin:12px 0"><a href="{URL_PAGE}">Voir le détail et le conseil pour vos appareils</a></p>
<p style="font-size:13px;margin:0">Nexergy</p>
<p style="font-size:11px;color:#888;margin-top:16px">Pour ne plus recevoir ces alertes, répondez simplement à ce mail.</p>
</div></body></html>"""
    return sujet, texte, html, graphique(prix_h, achat, go, ev)


def texte_admin(jour_txt, annee_tar, src_tar, par_grd, prix_h, nb_envoyes, inconnus, nb_erreurs, test):
    jour = [p for h, p in prix_h.items() if HEURE_DEBUT <= h < HEURE_FIN]
    lignes = [("[TEST] " if test else "") + f"Résumé day-ahead pour demain, {jour_txt}", "",
              f"Spot {fmt_h(HEURE_DEBUT)}–{fmt_h(HEURE_FIN)} : min {ct(min(jour))}, "
              f"max {ct(max(jour))}, moyenne {ct(sum(jour) / len(jour))} ct CHF/kWh",
              f"Tarifs utilisés : {annee_tar} ({src_tar})", ""]
    for nom, (ev, achat, go, marche) in par_grd.items():
        etat = ", ".join(e["titre"] for e in ev) if ev else "rien de particulier"
        rep = "" if marche else " [reprise non indexée au marché]"
        lignes.append(f"- {nom} (achat {ct(achat)} ct TTC, GO {ct(go)}){rep} : {etat}")
    lignes += ["", f"Mails clients envoyés : {nb_envoyes}"]
    if inconnus:
        lignes.append("Clients avec un GRD non reconnu (pas de mail) : " + ", ".join(inconnus))
    if nb_erreurs:
        lignes.append(f"Lignes de la liste clients illisibles : {nb_erreurs} (format : Nom ; e-mail ; GRD)")
    lignes += ["", URL_PAGE]
    return "\n".join(lignes)


class Envoi:
    def __init__(self):
        self.user = os.environ.get("SMTP_USER") or "info@nexergy.ch"
        self.host = os.environ.get("SMTP_HOST") or "mail.infomaniak.com"
        self.port = int(os.environ.get("SMTP_PORT") or 465)
        self.pwd = os.environ.get("SMTP_PASSWORD")
        self.smtp = None

    def __enter__(self):
        self.smtp = smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), timeout=60)
        self.smtp.login(self.user, self.pwd)
        return self

    def __exit__(self, *a):
        try:
            self.smtp.quit()
        except Exception:  # noqa: BLE001
            pass

    def envoyer(self, a, sujet, corps, html=None, png=None):
        msg = EmailMessage()
        msg["From"] = formataddr(("Nexergy", self.user))
        msg["To"] = a
        msg["Subject"] = sujet
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.user.split("@")[-1])
        msg.set_content(corps)
        if html:
            msg.add_alternative(html, subtype="html")
            if png:
                msg.get_payload()[1].add_related(png, maintype="image", subtype="png", cid="<graph>",
                                                 filename="prix-demain.png")
        self.smtp.send_message(msg)


JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def main():
    test = os.environ.get("ALERTES_TEST") == "1"
    tous = os.environ.get("ALERTES_TOUS_GRD") == "1"
    if not os.environ.get("SMTP_PASSWORD"):
        print("Secret SMTP_PASSWORD absent : alertes mail désactivées.")
        return 0

    da = json.loads(DAYAHEAD.read_text(encoding="utf-8"))
    if not da.get("demain_disponible"):
        print("Prix de demain pas encore publiés : pas d'alerte.")
        return 0
    demain = date.fromisoformat(da["demain"])
    etat = json.loads(ETAT.read_text(encoding="utf-8")) if ETAT.exists() else {}
    if etat.get("dernier_jour") == demain.isoformat() and not test:
        print("Alertes déjà traitées pour demain.")
        return 0

    prix_h = {}
    for p in da["heure"]:
        t = datetime.fromisoformat(p["t"])
        if t.date() == demain:
            prix_h[t.hour] = p["ct_chf_kwh"]

    auj = date.fromisoformat(da["aujourd_hui"])
    prix_auj = {}
    for p in da["heure"]:
        t = datetime.fromisoformat(p["t"])
        if t.date() == auj:
            prix_auj[t.hour] = p["ct_chf_kwh"]

    tarifs, src_tar = charger_tarifs()
    grds, annee_tar = grds_annee(tarifs, demain.year)
    par_grd = {}
    for g in grds.values():
        ev, achat, go = analyser(prix_h, g, demain.month)
        g["_rappel"] = analyser(prix_auj, g, auj.month)[0] if prix_auj else []
        marche = g["pv"] == "marche" or demain.year < PREMIERE_ANNEE_MARCHE
        par_grd[g["nom"]] = (ev, achat, go, marche)

    clients, nb_erreurs = lire_clients(os.environ.get("ALERTES_CLIENTS"))
    jour_txt = f"{JOURS[demain.weekday()]} {demain.day} {MOIS[demain.month - 1]}"
    a_envoyer, inconnus = [], []
    for c in clients:
        g = grds.get(norm(c["grd"]))
        if not g:
            inconnus.append(f"{c['nom']} ({c['grd']})")
            continue
        ev, achat, go, marche = par_grd[g["nom"]]
        if ev and (marche or tous):
            a_envoyer.append((c, g, ev, achat, go))

    quelque_chose = any(v[0] for v in par_grd.values())
    admin = os.environ.get("ALERTES_ADMIN") or os.environ.get("SMTP_USER") or "info@nexergy.ch"
    nb_envoyes = 0
    with Envoi() as smtp:
        if not test:
            for c, g, ev, achat, go in a_envoyer:
                try:
                    sujet, texte, html, png = mail_client(c["nom"], g, jour_txt, ev, achat, go, prix_h)
                    smtp.envoyer(c["email"], sujet, texte, html, png)
                    nb_envoyes += 1
                except Exception as e:  # noqa: BLE001
                    print(f"Échec d'un envoi client : {type(e).__name__}")
        if test:
            # Exemple de mail client pour voir le rendu : un GRD avec alerte, sinon le premier.
            g = next((grds[norm(n)] for n, v in par_grd.items() if v[0]), next(iter(grds.values())))
            ev, achat, go, _ = par_grd[g["nom"]]
            sujet, texte, html, png = mail_client("Prénom Nom", g, jour_txt, ev, achat, go, prix_h)
            smtp.envoyer(admin, "[TEST exemple client] " + sujet, texte, html, png)
        if quelque_chose or test or inconnus or nb_erreurs:
            smtp.envoyer(admin, ("[TEST] " if test else "") + f"Day-ahead {jour_txt} : résumé des alertes",
                         texte_admin(jour_txt, annee_tar, src_tar, par_grd, prix_h,
                                     nb_envoyes, inconnus, nb_erreurs, test))

    if not test:
        ETAT.write_text(json.dumps({"dernier_jour": demain.isoformat()}), encoding="utf-8")
    nb_ev = sum(1 for v in par_grd.values() if v[0])
    print(f"OK : {len(clients)} clients lus, {nb_envoyes} mails envoyés, "
          f"{nb_ev} GRD avec événement, {len(inconnus)} GRD inconnus, {nb_erreurs} lignes illisibles"
          + (" (mode test)" if test else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
