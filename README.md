# autoconso
Conseil d'autoconsommation

## Alertes mail du lendemain

Après la récupération des prix (Action « Mise à jour day-ahead »), `scripts/alertes_mail.py`
envoie un mail depuis info@nexergy.ch (SMTP Infomaniak) quand demain a quelque chose de particulier :

- **prix d'injection négatif (spot + garantie d'origine du GRD)** au moins 1 h entre 8h et 18h → conseiller de consommer à ces heures ;
- **injection (spot + garantie d'origine) plus chère que le prix d'achat TTC** du GRD au moins 1 h entre 8h et 18h
  → conseiller de décaler la consommation.

Chaque client reçoit un mail personnalisé selon son GRD (en 2026 : tous les clients, simulation « prix du marché » ; dès 2027 : seulement si son GRD rachète au prix du marché),
et Nexergy reçoit un résumé pour tous les GRD.

Les données personnelles ne sont **jamais** dans le dépôt : elles sont dans des secrets GitHub
(Settings → Secrets and variables → Actions) :

| Secret | Contenu |
|---|---|
| `SMTP_PASSWORD` | mot de passe de info@nexergy.ch (sans lui, aucun mail n'est envoyé) |
| `ALERTES_CLIENTS` | une ligne par client : `Nom ; e-mail ; GRD` (nom du GRD comme dans Tarifs_GRD.xlsx) |
| `ALERTES_ADMIN` | facultatif : adresse qui reçoit le résumé (par défaut info@nexergy.ch) |

Test : Actions → « Mise à jour day-ahead » → Run workflow → cocher « Mail de test » (résumé seulement, aucun client).

## Bridage de l'injection PV aux prix négatifs

Après les prix, `scripts/consignes.py` publie `data/consignes.json` : pour chaque **profil générique**
(aucune donnée client), les créneaux où l'injection doit être limitée (0 W) :

- `spot_negatif` : spot CH négatif ;
- `rachat_negatif_<grd>` (ex. `rachat_negatif_oiken`) : spot + garantie d'origine du GRD négatif.

Chez le client, un Raspberry Pi lance `scripts/brider_huawei.py` toutes les 5 minutes : il lit
`https://nexergy-jn.github.io/autoconso/data/consignes.json` et applique la consigne à l'onduleur
Huawei SUN2000 en Modbus TCP (via le SDongle). **Sécurité locale** : fichier injoignable, périmé
(plus de 48 h), expiré ou de version inconnue ⇒ retour aux réglages d'origine de l'onduleur.

```
uv run scripts/brider_huawei.py --hote 192.168.1.50 --lire                       # lecture seule
uv run scripts/brider_huawei.py --hote 192.168.1.50 --profil rachat_negatif_oiken  # cron */5
```

Avec une borne de recharge, ajouter `--borne` : marge de 500 W pendant la charge (`--marge-voiture`) et relâche 5 min / 30 min pour laisser démarrer la voiture. Sans `--borne` : bridage simple à 0 W.

Sans compteur Huawei, l'onduleur ne peut limiter que sa production totale : `--production-min 1500`
garde 1,5 kW pendant les créneaux (part fixe d'autoconsommation) au lieu de couper à 0.

**Kostal Plenticore** (essai réel à faire) : `scripts/brider_kostal.py`, à garder à côté de
`brider_huawei.py`. Modbus TCP intégré à l'onduleur (port 1502, adresse 71). La consigne Kostal
(registre 533) limite la production et non l'injection : avec un compteur, le script suit la
consommation de la maison toutes les 10 secondes pendant le créneau.

## Relevé des données de l'onduleur (espace client, étape 1)

`scripts/releve.py` lit les compteurs de l'onduleur toutes les 5 minutes et les garde dans un
fichier SQLite **sur le Pi** (`~/releves.sqlite`). Lecture seule : rien n'est écrit dans l'onduleur,
rien n'est envoyé sur Internet, et aucune donnée client n'arrive dans ce dépôt public.

Le format des relevés est commun à toutes les marques (compteurs cumulés en kWh : production,
injection, soutirage, charge et décharge batterie ; plus état de charge et bridage en cours).
Pilote disponible : `huawei`. Prévus (SunSpec) : `fronius`, `sma`, `solaredge`.

Le lancer sur la même ligne cron que le bridage, **après** lui, pour ne jamais ouvrir deux
connexions en même temps sur le SDongle :

```
*/5 * * * * uv run brider_huawei.py --hote 172.22.22.110 ... >> brider.log 2>&1 ; uv run releve.py --hote 172.22.22.110 >> releve.log 2>&1
```

```
uv run scripts/releve.py --hote 172.22.22.110 --lire     # affiche un relevé, n'enregistre rien
uv run scripts/releve.py --bilan 7                       # kWh par jour (à comparer avec FusionSolar)
uv run scripts/releve.py --exporter releves.csv          # quarts d'heure pour Excel (séparateur ;)
```

## Écran du client

`scripts/ecran.py` sert sur le Wi-Fi de la maison une page à laisser ouverte sur un vieux téléphone ou une
tablette : conseil du moment, surplus, prix du jour et message de Nexergy. Il lit seulement `~/releves.sqlite`
et ne parle jamais à l'onduleur. `scripts/ecran.html` doit être dans le même dossier.

```
python3 ecran.py --grd Oiken --kwc 17 --etat     # affiche l'état du moment, pour vérifier
python3 ecran.py --grd Oiken --kwc 17            # puis http://<nom-du-pi>.local:8080/ sur le téléphone
```

- « Lancer une machine » : au moins 2 kW injectés pendant 3 relevés (10 minutes), jusqu'à passer sous 1 kW.
- « Consommer au maximum » : spot + garantie d'origine négatif. « Ne rien lancer » : injecter rapporte plus.
- `--kwc` (avec `--inclinaison` et `--azimut`) active la prévision de surplus d'Open-Meteo.
- Les messages écrits dans l'administration arrivent avec `releve.py --envoyer`, dans `~/messages.json`.
- La page n'a pas de mot de passe : toute personne sur ce Wi-Fi peut la voir. Ne pas ouvrir le port 8080 sur Internet.

Tests : `python3 tests/tester_ecran.py`
