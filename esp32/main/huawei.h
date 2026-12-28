// Lecture d'un onduleur Huawei SUN2000 par son SDongle. Mêmes registres et mêmes champs que
// scripts/releve.py (sans la batterie).
#pragma once
#include <math.h>
#include <stdint.h>

typedef struct {
    // NAN = inconnu (pas de compteur, registre absent)
    double production_kwh;
    double injection_kwh;
    double soutirage_kwh;
    double puissance_w;
    double reseau_w;  // + = injection, - = soutirage
} huawei_mesures;

// Rend MB_OK ou le code d'erreur (modbus_tcp.h). Ouvre puis referme la connexion :
// le SDongle n'accepte qu'un interlocuteur à la fois.
int huawei_lire(const char *ip, uint16_t port, uint8_t unite, int64_t limite_ms, huawei_mesures *m);
