# Essai d'une carte ESP32-S3 comme boîtier

Programme d'essai pour la carte « SB202-003 » (module ESP32-S3-WROOM-1 N16R2), en alternative au
Raspberry Pi. **Lecture seule** : il lit les compteurs d'un onduleur Huawei SUN2000 (Modbus TCP par le
SDongle, mêmes registres que `scripts/releve.py`), n'écrit rien dans l'onduleur et n'envoie rien au
serveur.

- Relevé toutes les 5 minutes à hh:03, hh:08, etc. Le Pi lit à hh:00, hh:05, etc. : les deux peuvent
  rester en service, le SDongle n'ayant jamais deux interlocuteurs à la fois.
- Page de consultation sur `http://<adresse de la carte>/`, relevés en CSV (3 jours, en mémoire vive :
  ils sont perdus si la carte redémarre). La page n'a pas de mot de passe : réseau de la maison seulement.
- Le Wi-Fi se règle par la grosse prise USB (USB-A) de la carte ; l'USB-C ne semble que l'alimenter. Le mot de passe reste dans la carte, en clair dans sa mémoire.
- Redémarrage automatique si le programme se bloque.

## Dossiers

- `main/` : programme de la carte (C, ESP-IDF 5.5) ;
- `essais/` : essai du code de lecture contre un faux SDongle, `python3 essais/tester.py` (gcc) ;
- `pc/` : outil Windows, `tester_carte.bat` (identifier, sauvegarder, installer, régler, restaurer).

## Compiler

```
docker run --rm -v "$PWD":/p -w /p espressif/idf:v5.5.7 bash -c "idf.py build && cd build && \
  python -m esptool --chip esp32s3 merge_bin -o nexergy_esp32_complet.bin @flash_args"
```

Copier ensuite `build/nexergy_esp32_complet.bin` à côté de `pc/tester_carte.bat`.
