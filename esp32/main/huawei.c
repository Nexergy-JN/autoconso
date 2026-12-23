#include "huawei.h"

#include <unistd.h>

#include "modbus_tcp.h"

#define REG_PUISSANCE 32080   // I32, W
#define REG_PRODUCTION 32106  // U32, 0.01 kWh
#define REG_COMPTEUR 37100    // U16, 1 = compteur en service
#define REG_RESEAU 37113      // I32, W
#define REG_ENERGIES 37119    // I32 injection puis I32 soutirage, 0.01 kWh

static uint32_t u32(const uint16_t *r) { return (uint32_t)r[0] << 16 | r[1]; }

static double entier_signe(const uint16_t *r)
{
    uint32_t v = u32(r);
    return v == 0x7FFFFFFF ? NAN : (double)(int32_t)v;
}

// Un registre absent laisse la valeur inconnue ; toute autre erreur annule le relevé.
static int lire(int fd, uint8_t unite, uint16_t adresse, uint16_t n, uint16_t *r, int64_t limite_ms, int *present)
{
    usleep(50 * 1000);  // le SDongle n'aime pas les demandes trop rapprochées
    int e = mb_lire(fd, unite, adresse, n, r, limite_ms);
    *present = e == MB_OK;
    return e == MB_EXC_ADRESSE ? MB_OK : e;
}

int huawei_lire(const char *ip, uint16_t port, uint8_t unite, int64_t limite_ms, huawei_mesures *m)
{
    *m = (huawei_mesures){NAN, NAN, NAN, NAN, NAN};
    int fd, e, ok;
    uint16_t r[4];
    if ((e = mb_connecter(ip, port, limite_ms, &fd)) != MB_OK) return e;
    sleep(1);  // le SDongle ignore les demandes envoyées juste après la connexion

    if ((e = lire(fd, unite, REG_PRODUCTION, 2, r, limite_ms, &ok)) != MB_OK) goto fin;
    if (ok && u32(r) != 0xFFFFFFFF) m->production_kwh = u32(r) / 100.0;
    if ((e = lire(fd, unite, REG_PUISSANCE, 2, r, limite_ms, &ok)) != MB_OK) goto fin;
    if (ok) m->puissance_w = entier_signe(r);

    if ((e = lire(fd, unite, REG_COMPTEUR, 1, r, limite_ms, &ok)) != MB_OK) goto fin;
    if (!ok || r[0] != 1) goto fin;
    if ((e = lire(fd, unite, REG_RESEAU, 2, r, limite_ms, &ok)) != MB_OK) goto fin;
    if (ok) m->reseau_w = entier_signe(r);
    if ((e = lire(fd, unite, REG_ENERGIES, 4, r, limite_ms, &ok)) != MB_OK) goto fin;
    if (ok) {
        m->injection_kwh = fabs(entier_signe(r)) / 100.0;  // parfois rendu en négatif
        m->soutirage_kwh = entier_signe(r + 2) / 100.0;
    }
fin:
    mb_fermer(fd);
    return e;
}
