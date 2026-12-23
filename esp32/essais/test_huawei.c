// Essai de huawei.c sur PC : test_huawei <port> -> affiche le code puis les cinq valeurs.
#include <stdio.h>
#include <stdlib.h>

#include "huawei.h"
#include "modbus_tcp.h"

int main(int argc, char **argv)
{
    if (argc != 2) return 2;
    huawei_mesures m;
    int e = huawei_lire("127.0.0.1", atoi(argv[1]), 1, mb_maintenant_ms() + 3000, &m);
    printf("%d %.2f %.2f %.2f %.0f %.0f\n", e, m.production_kwh, m.injection_kwh, m.soutirage_kwh, m.puissance_w, m.reseau_w);
    return 0;
}
