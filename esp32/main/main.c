// Nexergy - essai de la carte ESP32-S3 comme boîtier. LECTURE SEULE de l'onduleur Huawei.
//
// La carte lit l'onduleur toutes les 5 minutes, à hh:03, hh:08, hh:13... Le Raspberry Pi le fait à
// hh:00, hh:05, hh:10... : les deux peuvent donc rester en service sans se gêner sur le SDongle.
// Rien n'est envoyé sur Internet (sauf la demande de l'heure). Les relevés restent en mémoire vive
// et se consultent sur http://<adresse de la carte>/ depuis le réseau de la maison.
//
// Commandes par la prise USB-C (envoyées par carte_esp32.py) :
//   wifi <nom en hexa> <mot de passe en hexa>    onduleur <adresse IP>    etat    oublier
// Le mot de passe Wi-Fi n'est gardé que dans la carte, et n'est jamais affiché.

#include <arpa/inet.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>

#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_app_desc.h"
#include "esp_event.h"
#include "esp_http_server.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "huawei.h"
#include "modbus_tcp.h"
#include "nvs.h"
#include "nvs_flash.h"

#define ONDULEUR_PORT 502
#define ONDULEUR_UNITE 1
#define MINUTE_LECTURE 3       // minute dans chaque tranche de 5 (0 = celle du Pi)
#define DUREE_ESSAI_MS 25000   // deux essais au plus, finis avant la tranche suivante du Pi
#define NB_RELEVES 864         // 3 jours

typedef struct {
    time_t t;
    int erreur;  // MB_OK ou code
    huawei_mesures m;
} releve;

static struct {
    char onduleur[16];
    bool wifi_configure, wifi_connecte;
    char ip[16];
    int raison_wifi;  // dernière raison de déconnexion
    uint32_t coupures_wifi, demarrages;
    releve r[NB_RELEVES];
    uint32_t n;  // nombre total de relevés depuis le démarrage
    uint32_t echecs;
} E;
static SemaphoreHandle_t verrou;  // protège E

#define VERROUILLER() xSemaphoreTake(verrou, portMAX_DELAY)
#define LIBERER() xSemaphoreGive(verrou)

// ---------------------------------------------------------------- réglages gardés dans la carte

static void nvs_ecrire(const char *cle, const char *valeur)
{
    nvs_handle_t h;
    ESP_ERROR_CHECK(nvs_open("nexergy", NVS_READWRITE, &h));
    ESP_ERROR_CHECK(nvs_set_str(h, cle, valeur));
    ESP_ERROR_CHECK(nvs_commit(h));
    nvs_close(h);
}

static void lire_reglages(void)
{
    nvs_handle_t h;
    ESP_ERROR_CHECK(nvs_open("nexergy", NVS_READWRITE, &h));
    size_t l = sizeof E.onduleur;
    if (nvs_get_str(h, "onduleur", E.onduleur, &l) != ESP_OK) E.onduleur[0] = 0;
    nvs_get_u32(h, "demarrages", &E.demarrages);
    nvs_set_u32(h, "demarrages", ++E.demarrages);
    nvs_commit(h);
    nvs_close(h);
}

// ---------------------------------------------------------------- textes

static bool heure_connue(void) { return time(NULL) > 1750000000; }

static const char *texte_erreur(int e, char *tampon, size_t n)
{
    switch (e) {
    case MB_OK: return "ok";
    case MB_ERR_CONNEXION: return "connexion refusée par l'onduleur";
    case MB_ERR_DELAI: return "pas de réponse de l'onduleur";
    case MB_ERR_RESEAU: return "connexion coupée";
    case MB_ERR_FORMAT: return "réponse incompréhensible";
    }
    snprintf(tampon, n, "erreur Modbus %d", e);
    return tampon;
}

static const char *cause_demarrage(void)
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "mise sous tension";
    case ESP_RST_SW: return "redémarrage demandé";
    case ESP_RST_USB: return "redémarrage par le PC";
    case ESP_RST_PANIC: return "PLANTAGE";
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT: return "BLOCAGE (chien de garde)";
    case ESP_RST_BROWNOUT: return "ALIMENTATION TROP FAIBLE";
    default: return "autre";
    }
}

static const char *nombre(double v, int dec, char *t, size_t n)
{
    if (isnan(v)) t[0] = 0;
    else snprintf(t, n, "%.*f", dec, v);
    return t;
}

static void afficher_releve(const releve *r)
{
    struct tm l;
    char h[24], a[24], b[24];
    localtime_r(&r->t, &l);
    strftime(h, sizeof h, "%d.%m.%Y %H:%M:%S", &l);
    if (r->erreur) {
        printf("RELEVE %s ECHEC : %s\n", h, texte_erreur(r->erreur, a, sizeof a));
        return;
    }
    printf("RELEVE %s\n", h);
#define LIGNE(nom, v, dec, unite) \
    printf("  %-22s %12s %s\n", nom, isnan(v) ? "(inconnu)" : nombre(v, dec, b, sizeof b), unite)
    LIGNE("production totale", r->m.production_kwh, 2, "kWh");
    LIGNE("injection totale", r->m.injection_kwh, 2, "kWh");
    LIGNE("soutirage total", r->m.soutirage_kwh, 2, "kWh");
    LIGNE("puissance onduleur", r->m.puissance_w, 0, "W");
    LIGNE("reseau (+ injection)", r->m.reseau_w, 0, "W");
}

static void afficher_etat(void)
{
    VERROUILLER();
    printf("ETAT version %s, %s\n", esp_app_get_description()->version, cause_demarrage());
    printf("  demarrages : %lu, en marche depuis %lld min\n", (unsigned long)E.demarrages, esp_timer_get_time() / 60000000);
    printf("  onduleur : %s\n", E.onduleur[0] ? E.onduleur : "(pas encore regle)");
    if (!E.wifi_configure) printf("  wifi : pas encore regle\n");
    else if (E.wifi_connecte) printf("  wifi : connecte, page http://%s/\n", E.ip);
    else printf("  wifi : NON connecte (raison %d)\n", E.raison_wifi);
    printf("  heure : %s\n", heure_connue() ? "connue" : "pas encore recue");
    printf("  releves : %lu, echecs : %lu, coupures wifi : %lu\n", (unsigned long)E.n, (unsigned long)E.echecs,
           (unsigned long)E.coupures_wifi);
    LIBERER();
}

// ---------------------------------------------------------------- Wi-Fi

static void sur_evenement(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    VERROUILLER();
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        if (E.wifi_connecte) E.coupures_wifi++;
        E.wifi_connecte = false;
        E.raison_wifi = ((wifi_event_sta_disconnected_t *)data)->reason;
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        E.wifi_connecte = true;
        esp_ip4addr_ntoa(&((ip_event_got_ip_t *)data)->ip_info.ip, E.ip, sizeof E.ip);
        printf("WIFI connecte, page http://%s/\n", E.ip);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_LOST_IP) {
        E.wifi_connecte = false;
    }
    LIBERER();
}

static void demarrer_wifi(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_t *n = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(n, "nexergy-esp32");
    wifi_init_config_t c = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&c));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, sur_evenement, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, ESP_EVENT_ANY_ID, sur_evenement, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    wifi_config_t w;
    // les réglages Wi-Fi sont gardés par la puce elle-même
    if (esp_wifi_get_config(WIFI_IF_STA, &w) == ESP_OK && w.sta.ssid[0]) E.wifi_configure = true;
    ESP_ERROR_CHECK(esp_wifi_start());

    esp_sntp_config_t s = ESP_NETIF_SNTP_DEFAULT_CONFIG("ch.pool.ntp.org");
    ESP_ERROR_CHECK(esp_netif_sntp_init(&s));
}

static bool de_hexa(const char *h, uint8_t *sortie, size_t max)
{
    size_t l = strlen(h);
    if (l % 2 || l / 2 > max) return false;
    for (size_t i = 0; i < l / 2; i++) {
        char p[3] = {h[2 * i], h[2 * i + 1], 0}, *fin;
        sortie[i] = strtoul(p, &fin, 16);
        if (*fin) return false;
    }
    return true;
}

static void regler_wifi(const char *nom, const char *mdp)
{
    wifi_config_t w = {0};
    if (!de_hexa(nom, w.sta.ssid, sizeof w.sta.ssid) || !w.sta.ssid[0] ||
        !de_hexa(mdp, w.sta.password, sizeof w.sta.password)) {
        printf("ERREUR nom ou mot de passe Wi-Fi invalide\n");
        return;
    }
    // sans mot de passe : réseau ouvert ; sinon WPA2 au minimum
    w.sta.threshold.authmode = w.sta.password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    w.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    w.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    esp_err_t e = ESP_FAIL;
    for (int i = 0; i < 10 && e != ESP_OK; i++) {  // refusé tant qu'une connexion est en cours
        esp_wifi_disconnect();
        vTaskDelay(pdMS_TO_TICKS(300));
        e = esp_wifi_set_config(WIFI_IF_STA, &w);
    }
    memset(&w, 0, sizeof w);
    if (e != ESP_OK) {
        printf("ERREUR reglage Wi-Fi refuse : %s\n", esp_err_to_name(e));
        return;
    }
    VERROUILLER();
    E.wifi_configure = true;
    LIBERER();
    printf("OK wifi\n");
}

// ---------------------------------------------------------------- page web locale (consultation)

static void ajouter(httpd_req_t *q, const char *fmt, ...)
{
    char t[400];
    va_list a;
    va_start(a, fmt);
    vsnprintf(t, sizeof t, fmt, a);
    va_end(a);
    httpd_resp_sendstr_chunk(q, t);
}

// Copie sous verrou, pour ne pas bloquer les relevés pendant l'envoi de la page.
static bool copier_releve(uint32_t i, releve *r)
{
    VERROUILLER();
    bool ok = i < E.n && E.n - i <= NB_RELEVES;
    if (ok) *r = E.r[i % NB_RELEVES];
    LIBERER();
    return ok;
}

static esp_err_t page_accueil(httpd_req_t *q)
{
    releve r;
    char a[24], h[32] = "";
    VERROUILLER();
    uint32_t n = E.n, echecs = E.echecs, coupures = E.coupures_wifi, dem = E.demarrages;
    LIBERER();
    httpd_resp_set_type(q, "text/html; charset=utf-8");
    httpd_resp_sendstr_chunk(q,
        "<!doctype html><html lang=fr><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<meta http-equiv=refresh content=60><title>Nexergy ESP32</title>"
        "<style>body{font:17px sans-serif;max-width:32em;margin:2em auto;padding:0 1em;color:#123}"
        "h1{color:#005c95;font-size:1.4em}td{padding:.35em 1em .35em 0;border-bottom:1px solid #ddd}"
        "td+td{text-align:right}</style><h1>Essai de la carte ESP32</h1>");
    if (n == 0 || !copier_releve(n - 1, &r)) {
        httpd_resp_sendstr_chunk(q, "<p>Pas encore de relevé : le premier arrive dans 5 minutes au plus.</p>");
    } else {
        struct tm l;
        localtime_r(&r.t, &l);
        strftime(h, sizeof h, "%d.%m.%Y à %H:%M", &l);
        ajouter(q, "<p>Dernier relevé le %s : %s</p><table>", h, texte_erreur(r.erreur, a, sizeof a));
#define RANG(nom, v, dec, unite) \
        ajouter(q, "<tr><td>%s<td>%s %s", nom, isnan(v) ? "inconnu" : nombre(v, dec, a, sizeof a), isnan(v) ? "" : unite)
        if (!r.erreur) {
            RANG("Production totale", r.m.production_kwh, 2, "kWh");
            RANG("Injection totale", r.m.injection_kwh, 2, "kWh");
            RANG("Soutirage total", r.m.soutirage_kwh, 2, "kWh");
            RANG("Puissance de l'onduleur", r.m.puissance_w, 0, "W");
            RANG("Réseau (+ injection, - soutirage)", r.m.reseau_w, 0, "W");
        }
        httpd_resp_sendstr_chunk(q, "</table>");
    }
    ajouter(q, "<p>Depuis le démarrage : %lu relevés, dont %lu échecs, et %lu coupures Wi-Fi.<br>"
               "En marche depuis %lld h. Démarrages : %lu (dernier : %s).</p>"
               "<p><a href=/releves.csv>Télécharger les relevés (CSV)</a></p>",
            (unsigned long)n, (unsigned long)echecs, (unsigned long)coupures, esp_timer_get_time() / 3600000000LL,
            (unsigned long)dem, cause_demarrage());
    return httpd_resp_sendstr_chunk(q, NULL);
}

static esp_err_t page_csv(httpd_req_t *q)
{
    httpd_resp_set_type(q, "text/csv; charset=utf-8");
    httpd_resp_set_hdr(q, "Content-Disposition", "attachment; filename=releves_esp32.csv");
    httpd_resp_sendstr_chunk(q, "ts_utc;production_kwh;injection_kwh;soutirage_kwh;puissance_w;reseau_w;erreur\r\n");
    VERROUILLER();
    uint32_t n = E.n;
    LIBERER();
    for (uint32_t i = n > NB_RELEVES ? n - NB_RELEVES : 0; i < n; i++) {
        releve r;
        struct tm u;
        char h[24], a[24], b[24], c[24], d[24], e[24], x[24];
        if (!copier_releve(i, &r)) continue;
        gmtime_r(&r.t, &u);
        strftime(h, sizeof h, "%Y-%m-%dT%H:%M:%SZ", &u);
        ajouter(q, "%s;%s;%s;%s;%s;%s;%s\r\n", h, nombre(r.m.production_kwh, 2, a, sizeof a),
                nombre(r.m.injection_kwh, 2, b, sizeof b), nombre(r.m.soutirage_kwh, 2, c, sizeof c),
                nombre(r.m.puissance_w, 0, d, sizeof d), nombre(r.m.reseau_w, 0, e, sizeof e),
                r.erreur ? texte_erreur(r.erreur, x, sizeof x) : "");
    }
    return httpd_resp_sendstr_chunk(q, NULL);
}

static void demarrer_page(void)
{
    httpd_config_t c = HTTPD_DEFAULT_CONFIG();
    c.stack_size = 8192;
    c.lru_purge_enable = true;
    httpd_handle_t s;
    ESP_ERROR_CHECK(httpd_start(&s, &c));
    const httpd_uri_t accueil = {.uri = "/", .method = HTTP_GET, .handler = page_accueil};
    const httpd_uri_t csv = {.uri = "/releves.csv", .method = HTTP_GET, .handler = page_csv};
    ESP_ERROR_CHECK(httpd_register_uri_handler(s, &accueil));
    ESP_ERROR_CHECK(httpd_register_uri_handler(s, &csv));
}

// ---------------------------------------------------------------- relevés

static int minute_de_tranche(time_t t) { return (int)(t / 60 % 5); }

static void relever(void)
{
    char ip[16];
    VERROUILLER();
    strcpy(ip, E.onduleur);
    LIBERER();
    releve r = {0};
    for (int essai = 0; essai < 2; essai++) {
        if (essai) sleep(5);
        r.t = time(NULL);
        r.erreur = huawei_lire(ip, ONDULEUR_PORT, ONDULEUR_UNITE, mb_maintenant_ms() + DUREE_ESSAI_MS, &r.m);
        esp_task_wdt_reset();
        if (r.erreur == MB_OK) break;
    }
    if (r.erreur) r.m = (huawei_mesures){NAN, NAN, NAN, NAN, NAN};
    VERROUILLER();
    E.r[E.n % NB_RELEVES] = r;
    E.n++;
    if (r.erreur) E.echecs++;
    LIBERER();
    afficher_releve(&r);
}

static void traiter_ligne(char *l)
{
    char *reste = NULL, *cmd = strtok_r(l, " ", &reste);
    if (!cmd) return;
    char *a = strtok_r(NULL, " ", &reste), *b = strtok_r(NULL, " ", &reste);
    if (!strcmp(cmd, "etat")) {
        afficher_etat();
    } else if (!strcmp(cmd, "wifi") && a) {
        regler_wifi(a, b ? b : "");
    } else if (!strcmp(cmd, "onduleur") && a) {
        struct in_addr x;
        if (strlen(a) >= sizeof E.onduleur || inet_pton(AF_INET, a, &x) != 1) {
            printf("ERREUR adresse invalide\n");
            return;
        }
        nvs_ecrire("onduleur", a);
        VERROUILLER();
        strcpy(E.onduleur, a);
        LIBERER();
        printf("OK onduleur\n");
    } else if (!strcmp(cmd, "oublier")) {
        esp_wifi_restore();
        nvs_ecrire("onduleur", "");
        printf("OK oublier\n");
        fflush(stdout);
        sleep(1);
        esp_restart();
    } else {
        printf("ERREUR commande inconnue\n");
    }
}

static void tache_commandes(void *arg)
{
    static char l[256];
    size_t n = 0;
    for (;;) {
        int c = getchar();
        if (c == EOF) {
            clearerr(stdin);
            vTaskDelay(pdMS_TO_TICKS(50));
        } else if (c == '\n' || c == '\r') {
            if (n < sizeof l) {
                l[n] = 0;
                traiter_ligne(l);
            } else {
                printf("ERREUR ligne trop longue\n");
            }
            memset(l, 0, sizeof l);  // ne pas garder le mot de passe en mémoire
            n = 0;
        } else {
            if (n < sizeof l) l[n] = c;
            if (n <= sizeof l) n++;
        }
    }
}

void app_main(void)
{
    verrou = xSemaphoreCreateMutex();
    usb_serial_jtag_driver_config_t u = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&u));
    usb_serial_jtag_vfs_use_driver();
    setvbuf(stdin, NULL, _IONBF, 0);
    setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3", 1);
    tzset();

    esp_err_t e = nvs_flash_init();
    if (e == ESP_ERR_NVS_NO_FREE_PAGES || e == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        e = nvs_flash_init();
    }
    ESP_ERROR_CHECK(e);
    lire_reglages();
    demarrer_wifi();
    demarrer_page();
    xTaskCreate(tache_commandes, "commandes", 6144, NULL, 5, NULL);
    ESP_ERROR_CHECK(esp_task_wdt_add(NULL));

    time_t derniere_tranche = 0;
    int secondes_sans_wifi = 0;
    for (;;) {
        esp_task_wdt_reset();
        VERROUILLER();
        bool configure = E.wifi_configure, connecte = E.wifi_connecte, onduleur = E.onduleur[0];
        LIBERER();
        if (configure && !connecte && secondes_sans_wifi++ % 15 == 0) esp_wifi_connect();
        if (connecte) secondes_sans_wifi = 0;

        time_t t = time(NULL);
        if (connecte && onduleur && heure_connue() && t / 300 != derniere_tranche &&
            minute_de_tranche(t) == MINUTE_LECTURE) {
            derniere_tranche = t / 300;
            relever();
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}
