// Modbus TCP, LECTURE SEULE : seule la fonction 3 (lire des registres) existe ici.
#pragma once
#include <stdint.h>

typedef enum {
    MB_OK = 0,
    MB_ERR_CONNEXION = -1,  // l'onduleur n'accepte pas la connexion
    MB_ERR_DELAI = -2,      // pas de réponse à temps
    MB_ERR_RESEAU = -3,     // connexion coupée
    MB_ERR_FORMAT = -4,     // réponse incompréhensible
    // > 0 : code d'exception Modbus renvoyé par l'appareil
} mb_resultat;

#define MB_EXC_ADRESSE 2  // registre absent
#define MB_MAX_REGISTRES 32

int64_t mb_maintenant_ms(void);

// Les « limite_ms » sont des instants sur l'horloge mb_maintenant_ms().
int mb_connecter(const char *ip, uint16_t port, int64_t limite_ms, int *fd);
int mb_lire(int fd, uint8_t unite, uint16_t adresse, uint16_t nombre, uint16_t *valeurs, int64_t limite_ms);
void mb_fermer(int fd);
