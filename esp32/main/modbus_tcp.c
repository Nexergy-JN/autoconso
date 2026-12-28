#include "modbus_tcp.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

int64_t mb_maintenant_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static int attendre(int fd, int ecriture, int64_t limite_ms)
{
    int64_t reste = limite_ms - mb_maintenant_ms();
    if (reste <= 0) return MB_ERR_DELAI;
    fd_set s;
    FD_ZERO(&s);
    FD_SET(fd, &s);
    struct timeval tv = {.tv_sec = reste / 1000, .tv_usec = (reste % 1000) * 1000};
    int n = select(fd + 1, ecriture ? NULL : &s, ecriture ? &s : NULL, NULL, &tv);
    return n > 0 ? MB_OK : n == 0 ? MB_ERR_DELAI : MB_ERR_RESEAU;
}

int mb_connecter(const char *ip, uint16_t port, int64_t limite_ms, int *fd)
{
    struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(port)};
    if (inet_pton(AF_INET, ip, &a.sin_addr) != 1) return MB_ERR_CONNEXION;
    int s = socket(AF_INET, SOCK_STREAM, 0);
    if (s < 0) return MB_ERR_RESEAU;
    fcntl(s, F_SETFL, fcntl(s, F_GETFL, 0) | O_NONBLOCK);
    if (connect(s, (struct sockaddr *)&a, sizeof a) != 0) {
        int r = errno == EINPROGRESS ? attendre(s, 1, limite_ms) : MB_ERR_CONNEXION;
        int err = 0;
        socklen_t l = sizeof err;
        if (r == MB_OK && (getsockopt(s, SOL_SOCKET, SO_ERROR, &err, &l) != 0 || err != 0)) r = MB_ERR_CONNEXION;
        if (r != MB_OK) {
            close(s);
            return r;
        }
    }
    *fd = s;
    return MB_OK;
}

static int recevoir(int fd, uint8_t *p, size_t n, int64_t limite_ms)
{
    while (n > 0) {
        int r = attendre(fd, 0, limite_ms);
        if (r != MB_OK) return r;
        ssize_t k = recv(fd, p, n, 0);
        if (k == 0) return MB_ERR_RESEAU;
        if (k < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) continue;
            return MB_ERR_RESEAU;
        }
        p += k;
        n -= k;
    }
    return MB_OK;
}

int mb_lire(int fd, uint8_t unite, uint16_t adresse, uint16_t nombre, uint16_t *valeurs, int64_t limite_ms)
{
    static uint16_t compteur;
    if (nombre == 0 || nombre > MB_MAX_REGISTRES) return MB_ERR_FORMAT;
    uint16_t id = ++compteur;
    uint8_t q[12] = {id >> 8, id & 0xFF, 0, 0, 0, 6, unite, 3, adresse >> 8, adresse & 0xFF, 0, nombre};
    int r = attendre(fd, 1, limite_ms);
    if (r != MB_OK) return r;
    if (send(fd, q, sizeof q, 0) != sizeof q) return MB_ERR_RESEAU;

    for (;;) {
        uint8_t e[7], corps[2 + 2 * MB_MAX_REGISTRES];
        if ((r = recevoir(fd, e, sizeof e, limite_ms)) != MB_OK) return r;
        size_t l = (size_t)(e[4] << 8 | e[5]);  // unité + corps
        if (e[2] || e[3] || l < 3 || l - 1 > sizeof corps) return MB_ERR_FORMAT;
        l -= 1;
        if ((r = recevoir(fd, corps, l, limite_ms)) != MB_OK) return r;
        if ((e[0] << 8 | e[1]) != id) continue;  // réponse en retard à une demande précédente
        if (e[6] != unite) return MB_ERR_FORMAT;
        if (corps[0] == (3 | 0x80)) return corps[1] ? corps[1] : MB_ERR_FORMAT;
        if (corps[0] != 3 || corps[1] != 2 * nombre || l != 2u + 2 * nombre) return MB_ERR_FORMAT;
        for (int i = 0; i < nombre; i++) valeurs[i] = corps[2 + 2 * i] << 8 | corps[3 + 2 * i];
        return MB_OK;
    }
}

void mb_fermer(int fd)
{
    shutdown(fd, SHUT_RDWR);
    close(fd);
}
