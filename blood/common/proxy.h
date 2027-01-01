#include <curl/curl.h>
#include <stdint.h>
#include <string.h>

uint64_t kc_io_system_proxy(const uint8_t *, size_t, uint8_t *, size_t);

static CURLcode kc_curl_proxy(CURL *easy, const char *url) {
    uint8_t proxy[1100];
    if (!kc_io_system_proxy((const uint8_t *)url, strlen(url), proxy, sizeof(proxy))) return CURLE_OK;
    return curl_easy_setopt(easy, CURLOPT_PROXY, (char *)proxy);
}
