// Single-threaded CONNECT_ONLY sockets. Blood owns the handshake and message framing.
#include <curl/curl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct KcWsSocket {
    struct KcWsSocket *next;
    uint64_t id;
    CURLM *multi;
    CURL *easy;
    int connected;
} KcWsSocket;

static KcWsSocket *ws_sockets;
static uint64_t ws_id;

static KcWsSocket *ws_lookup(uint64_t id) {
    for (KcWsSocket *s = ws_sockets; s; s = s->next)
        if (s->id == id) return s;
    return NULL;
}

void kc_ws_close(uint64_t id) {
    KcWsSocket **at = &ws_sockets;
    while (*at && (*at)->id != id) at = &(*at)->next;
    KcWsSocket *s = *at;
    if (!s) return;
    *at = s->next;
    curl_multi_remove_handle(s->multi, s->easy);
    curl_easy_cleanup(s->easy);
    curl_multi_cleanup(s->multi);
    free(s);
    curl_global_cleanup();
}

uint64_t kc_ws_open(const unsigned char *url, size_t n) {
    if (n == 0 || n == SIZE_MAX || memchr(url, 0, n)) return 0;
    if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) return 0;
    char *target = malloc(n + 1);
    KcWsSocket *s = calloc(1, sizeof *s);
    if (!s || !target || !(s->multi = curl_multi_init()) || !(s->easy = curl_easy_init())) {
        if (s && s->multi) curl_multi_cleanup(s->multi);
        free(target);
        free(s);
        curl_global_cleanup();
        return 0;
    }
    memcpy(target, url, n);
    target[n] = 0;
    s->id = ++ws_id;
    s->next = ws_sockets;
    ws_sockets = s;
    CURL *e = s->easy;
    const char *cafile = getenv("SSL_CERT_FILE");
    const char *capath = getenv("SSL_CERT_DIR");
    int failed = curl_easy_setopt(e, CURLOPT_URL, target) ||
                 (cafile && *cafile && curl_easy_setopt(e, CURLOPT_CAINFO, cafile)) ||
                 (capath && *capath && curl_easy_setopt(e, CURLOPT_CAPATH, capath)) ||
#if LIBCURL_VERSION_NUM >= 0x075500
                 curl_easy_setopt(e, CURLOPT_PROTOCOLS_STR, "http,https") ||
#else
                 curl_easy_setopt(e, CURLOPT_PROTOCOLS, CURLPROTO_HTTP | CURLPROTO_HTTPS) ||
#endif
                 curl_easy_setopt(e, CURLOPT_CONNECT_ONLY, 1L) ||
                 curl_easy_setopt(e, CURLOPT_HTTP_VERSION, CURL_HTTP_VERSION_1_1) ||
                 curl_easy_setopt(e, CURLOPT_HTTPPROXYTUNNEL, 1L) ||
                 curl_easy_setopt(e, CURLOPT_SSL_VERIFYPEER, 1L) ||
                 curl_easy_setopt(e, CURLOPT_SSL_VERIFYHOST, 2L) ||
                 curl_easy_setopt(e, CURLOPT_NOSIGNAL, 1L) ||
                 curl_easy_setopt(e, CURLOPT_TCP_KEEPALIVE, 1L) ||
                 curl_easy_setopt(e, CURLOPT_TCP_KEEPIDLE, 60L) ||
                 curl_easy_setopt(e, CURLOPT_TCP_KEEPINTVL, 10L) ||
                 curl_easy_setopt(e, CURLOPT_CONNECTTIMEOUT, 15L) ||
                 curl_multi_add_handle(s->multi, e) != CURLM_OK;
    free(target);
    if (failed) { kc_ws_close(s->id); return 0; }
    return s->id;
}

// Keep the easy handle attached until close, including after CONNECT_ONLY completes.
int32_t kc_ws_poll(uint64_t id) {
    KcWsSocket *s = ws_lookup(id);
    if (!s) return -1;
    if (s->connected) return 1;
    int running = 0, remaining = 0;
    if (curl_multi_perform(s->multi, &running) != CURLM_OK) return -1;
    CURLMsg *msg;
    while ((msg = curl_multi_info_read(s->multi, &remaining))) {
        if (msg->msg != CURLMSG_DONE) continue;
        if (msg->data.result != CURLE_OK) return -1;
        s->connected = 1;
        return 1;
    }
    return running ? 0 : -1;
}

// Zero means would block. A negative result signals failure or EOF.
int64_t kc_ws_send(uint64_t id, const unsigned char *data, size_t n) {
    KcWsSocket *s = ws_lookup(id);
    if (!s || !s->connected) return -1;
    size_t count = 0;
    CURLcode code = curl_easy_send(s->easy, data, n, &count);
    if (code == CURLE_AGAIN) return 0;
    return code == CURLE_OK ? (int64_t)count : -1;
}

int64_t kc_ws_recv(uint64_t id, unsigned char *data, size_t n) {
    KcWsSocket *s = ws_lookup(id);
    if (!s || !s->connected) return -1;
    size_t count = 0;
    CURLcode code = curl_easy_recv(s->easy, data, n, &count);
    if (code == CURLE_AGAIN) return 0;
    if (code != CURLE_OK) return -1;
    return count ? (int64_t)count : -2;
}
