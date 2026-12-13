# autoconso
Conseil d'autoconsommation

## Alertes mail du lendemain

Après la récupération des prix (Action « Mise à jour day-ahead »), `scripts/alertes_mail.py`
envoie un mail depuis info@nexergy.ch (SMTP Infomaniak) quand demain a quelque chose de particulier :

- **prix négatifs** au moins 1 h entre 8h et 18h → conseiller de consommer à ces heures ;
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
