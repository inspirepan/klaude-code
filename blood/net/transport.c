// Single-threaded libcurl multi adapter. Blood owns framing, retries and cancellation.
#define _POSIX_C_SOURCE 200809L
#include <curl/curl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

static const char *const retry_names[] = {"x-should-retry", "retry-after-ms", "retry-after"};
#define RETRY_COUNT (sizeof retry_names / sizeof retry_names[0])

typedef struct Transfer {
    struct Transfer *next;
    uint64_t id;
    CURL *easy;
    struct curl_slist *headers;
    unsigned char *pending;
    size_t used, cap;
    char retry[RETRY_COUNT][64];
    bool active, done, retry_ready;
    CURLcode code;
} Transfer;

static CURLM *multi;
static Transfer *transfers;
static uint64_t next_id;

static Transfer *lookup(uint64_t id) {
    for (Transfer *t = transfers; t; t = t->next)
        if (t->id == id) return t;
    return NULL;
}

static char *copy_arg(const unsigned char *bytes, size_t n) {
    if (n == SIZE_MAX || (n && memchr(bytes, 0, n))) return NULL;
    char *p = malloc(n + 1);
    if (!p) return NULL;
    if (n) memcpy(p, bytes, n);
    p[n] = 0;
    return p;
}

static size_t receive(char *data, size_t size, size_t count, void *user) {
    Transfer *t = user;
    if (size && count > (SIZE_MAX - t->used) / size) return 0;
    size_t n = size * count;
    if (t->used + n > t->cap) {
        size_t cap = t->used + n;
        if (cap <= SIZE_MAX / 2) cap *= 2;
        void *p = realloc(t->pending, cap);
        if (!p) return 0;
        t->pending = p;
        t->cap = cap;
    }
    if (n) memcpy(t->pending + t->used, data, n);
    t->used += n;
    return n;
}

// Only SigV4 transfers need these hints. Discard proxy and informational responses.
static size_t retry_headers(char *data, size_t size, size_t count, void *user) {
    Transfer *t = user;
    size_t n = size * count;
    if (n >= 5 && !memcmp(data, "HTTP/", 5)) {
        memset(t->retry, 0, sizeof t->retry);
        t->retry_ready = false;
    }
    if ((n == 2 && !memcmp(data, "\r\n", 2)) || (n == 1 && *data == '\n')) t->retry_ready = true;
    const char *colon = memchr(data, ':', n);
    if (!colon) return n;
    size_t key = (size_t)(colon - data);
    for (size_t i = 0; i < RETRY_COUNT; ++i) {
        if (key != strlen(retry_names[i]) || strncasecmp(data, retry_names[i], key)) continue;
        const char *start = colon + 1, *end = data + n;
        while (start < end && (*start == ' ' || *start == '\t')) ++start;
        while (end > start && strchr(" \t\r\n", end[-1])) --end;
        size_t len = (size_t)(end - start);
        if (len < sizeof t->retry[i]) {
            memcpy(t->retry[i], start, len);
            t->retry[i][len] = 0;
        }
        break;
    }
    return n;
}

uint64_t kc_http_retry_header(uint64_t id, uint64_t index, unsigned char *buf, size_t n) {
    Transfer *t = lookup(id);
    if (!t || index >= RETRY_COUNT) return 0;
    size_t len = strlen(t->retry[index]);
    if (len > n) return 0;
    if (len) memcpy(buf, t->retry[index], len);
    return len;
}

void kc_http_close(uint64_t id) {
    Transfer **at = &transfers;
    while (*at && (*at)->id != id) at = &(*at)->next;
    Transfer *t = *at;
    if (!t) return;
    *at = t->next;
    if (t->active) curl_multi_remove_handle(multi, t->easy);
    curl_easy_cleanup(t->easy);
    curl_slist_free_all(t->headers);
    free(t->pending);
    free(t);
}

void kc_http_shutdown(void) {
    while (transfers) kc_http_close(transfers->id);
    if (multi) {
        curl_multi_cleanup(multi);
        curl_global_cleanup();
        multi = NULL;
    }
}

uint64_t kc_http_open(const unsigned char *url, size_t n, uint64_t timeout_s) {
    if (!multi) {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) return 0;
        multi = curl_multi_init();
        if (!multi) { curl_global_cleanup(); return 0; }
    }
    char *str = copy_arg(url, n);
    if (!str) return 0;
    Transfer *t = calloc(1, sizeof *t);
    if (!t || !(t->easy = curl_easy_init())) { free(t); free(str); return 0; }
    t->id = ++next_id;
    t->next = transfers;
    transfers = t;
    CURL *e = t->easy;
    long timeout = timeout_s == 1200 ? 1200L : 300L;
    const char *cert_file = getenv("SSL_CERT_FILE");
    const char *cert_dir = getenv("SSL_CERT_DIR");
    bool failed = (cert_file && *cert_file && curl_easy_setopt(e, CURLOPT_CAINFO, cert_file)) ||
                  (cert_dir && *cert_dir && curl_easy_setopt(e, CURLOPT_CAPATH, cert_dir)) ||
                  curl_easy_setopt(e, CURLOPT_URL, str) ||
#if LIBCURL_VERSION_NUM >= 0x075500
                  curl_easy_setopt(e, CURLOPT_PROTOCOLS_STR, "http,https") ||
#else
                  curl_easy_setopt(e, CURLOPT_PROTOCOLS, CURLPROTO_HTTP | CURLPROTO_HTTPS) ||
#endif
                  curl_easy_setopt(e, CURLOPT_NOSIGNAL, 1L) ||
                  curl_easy_setopt(e, CURLOPT_CONNECTTIMEOUT, 15L) ||
                  curl_easy_setopt(e, CURLOPT_TIMEOUT, timeout) ||
                  curl_easy_setopt(e, CURLOPT_LOW_SPEED_LIMIT, 1L) ||
                  curl_easy_setopt(e, CURLOPT_LOW_SPEED_TIME, timeout - 15) ||
                  curl_easy_setopt(e, CURLOPT_ACCEPT_ENCODING, "") ||
                  curl_easy_setopt(e, CURLOPT_WRITEFUNCTION, receive) ||
                  curl_easy_setopt(e, CURLOPT_WRITEDATA, t) ||
                  curl_easy_setopt(e, CURLOPT_PRIVATE, t);
    free(str);
    if (failed) { kc_http_close(t->id); return 0; }
    return t->id;
}

bool kc_http_header(uint64_t id, const unsigned char *bytes, size_t n) {
    Transfer *t = lookup(id);
    if (!t || t->active) return false;
    char *s = copy_arg(bytes, n);
    if (!s) return false;
    struct curl_slist *p = strpbrk(s, "\r\n") ? NULL : curl_slist_append(t->headers, s);
    free(s);
    if (!p) return false;
    t->headers = p;
    return true;
}

bool kc_http_sigv4(uint64_t id, const unsigned char *provider, size_t pn,
                   const unsigned char *user, size_t un, const unsigned char *password, size_t sn) {
    Transfer *t = lookup(id);
    if (!t || t->active) return false;
    char *p = copy_arg(provider, pn), *u = copy_arg(user, un), *s = copy_arg(password, sn);
    bool ok = p && u && s && !curl_easy_setopt(t->easy, CURLOPT_AWS_SIGV4, p)
        && !curl_easy_setopt(t->easy, CURLOPT_HEADERFUNCTION, retry_headers)
        && !curl_easy_setopt(t->easy, CURLOPT_HEADERDATA, t)
        && !curl_easy_setopt(t->easy, CURLOPT_USERNAME, u)
        && !curl_easy_setopt(t->easy, CURLOPT_PASSWORD, s);
    free(p); free(u); free(s);
    return ok;
}

bool kc_http_submit(uint64_t id, const unsigned char *bytes, size_t n) {
    Transfer *t = lookup(id);
    if (!t || t->active) return false;
    CURL *e = t->easy;
    if (curl_easy_setopt(e, CURLOPT_HTTPHEADER, t->headers)
        || curl_easy_setopt(e, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)n)
        || curl_easy_setopt(e, CURLOPT_COPYPOSTFIELDS, bytes)
        || curl_multi_add_handle(multi, e) != CURLM_OK) return false;
    t->active = true;
    return true;
}

bool kc_http_pending(void) { return transfers != NULL; }

void kc_http_poll(void) {
    if (!transfers) return;
    int running, left;
    CURLMcode result = curl_multi_perform(multi, &running);
    if (result != CURLM_OK && result != CURLM_CALL_MULTI_PERFORM) {
        for (Transfer *t = transfers; t; t = t->next) {
            t->done = true;
            t->code = CURLE_RECV_ERROR;
        }
    }
    CURLMsg *msg;
    while ((msg = curl_multi_info_read(multi, &left))) {
        Transfer *t = NULL;
        if (msg->msg == CURLMSG_DONE && !curl_easy_getinfo(msg->easy_handle, CURLINFO_PRIVATE, &t) && t) {
            t->done = true;
            t->code = msg->data.result;
        }
    }
}

uint64_t kc_http_size(uint64_t id) {
    Transfer *t = lookup(id);
    return t ? t->used : 0;
}

void kc_http_read(uint64_t id, unsigned char *out, size_t n) {
    Transfer *t = lookup(id);
    if (!t || n != t->used) return;
    if (n) memcpy(out, t->pending, n);
    t->used = 0;
}

int32_t kc_http_status(uint64_t id, uint64_t *status, uint64_t *retry, uint64_t *headers) {
    Transfer *t = lookup(id);
    if (!t) return CURLE_FAILED_INIT;
    long response = 0;
    curl_off_t after = 0;
    curl_easy_getinfo(t->easy, CURLINFO_RESPONSE_CODE, &response);
    curl_easy_getinfo(t->easy, CURLINFO_RETRY_AFTER, &after);
    *status = response > 0 ? (uint64_t)response : 0;
    *retry = after > 0 ? (uint64_t)after : 0;
    *headers = t->retry_ready;
    t->retry_ready = false;
    return t->done ? (int32_t)t->code : -1;
}

void kc_http_error(int32_t code, unsigned char *buf, size_t n) {
    const char *message = curl_easy_strerror((CURLcode)code);
    size_t len = strlen(message);
    if (n) memcpy(buf, message, n < len ? n : len);
}

void kc_io_scrub(void) { unsetenv("OSC7577_TOKEN"); }

bool kc_io_assets(const unsigned char *bytes, size_t n) {
    char *path = copy_arg(bytes, n);
    bool ok = path && !setenv("KLAUDE_ASSETS", path, 1);
    free(path);
    return ok;
}
