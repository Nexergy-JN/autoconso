name: Mise à jour day-ahead

on:
  schedule:
    # Heures en UTC. 11:20 et 13:20 UTC = 12:20 et 14:20 en hiver (13:20 / 15:20 en été).
    # Le 2e passage rattrape un éventuel retard de publication.
    - cron: "20 11 * * *"
    - cron: "20 13 * * *"
  workflow_dispatch: {}   # bouton « Run workflow » pour lancer à la main

permissions:
  contents: write

jobs:
  update:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Installer les dépendances
        run: pip install requests

      - name: Récupérer les prix day-ahead CH
        run: python scripts/fetch_dayahead.py

      - name: Enregistrer le fichier mis à jour
        run: |
          git config user.name "nexergy-bot"
          git config user.email "actions@users.noreply.github.com"
          git add data/dayahead.json
          git diff --cached --quiet || git commit -m "Day-ahead CH $(date -u +%F)"
          git push
