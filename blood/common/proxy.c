#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#ifdef __APPLE__
#include <CoreFoundation/CoreFoundation.h>
#include <CFNetwork/CFNetwork.h>

// Link the macOS frameworks only in Apple builds.
__asm__(".linker_option \"-framework\", \"CoreFoundation\"\n.linker_option \"-framework\", \"CFNetwork\"");

static int configured(const char *key) {
    const char *value = getenv(key);
    return value && *value;
}

static void proxy_address(CFDictionaryRef proxy, char *out, size_t capacity) {
    CFStringRef type = CFDictionaryGetValue(proxy, kCFProxyTypeKey);
    if (!type || !(CFEqual(type, kCFProxyTypeHTTP) || CFEqual(type, kCFProxyTypeHTTPS))) return;
    CFStringRef host = CFDictionaryGetValue(proxy, kCFProxyHostNameKey);
    CFNumberRef number = CFDictionaryGetValue(proxy, kCFProxyPortNumberKey);
    char name[1024];
    int port;
    if (!host || !CFStringGetCString(host, name, sizeof(name), kCFStringEncodingUTF8) ||
        !number || !CFNumberGetValue(number, kCFNumberIntType, &port) || port <= 0 || port > 65535) return;
    const char *format = strchr(name, ':') ? "http://[%s]:%d" : "http://%s:%d";
    snprintf(out, capacity, format, name, port);
}
#endif

uint64_t kc_io_system_proxy(const uint8_t *url, size_t n, uint8_t *out, size_t capacity) {
    if (!capacity) return 0;
    out[0] = 0;
#ifdef __APPLE__
    if (configured("all_proxy") || configured("ALL_PROXY")) return 0;
    if (n >= 8 && !strncasecmp((const char *)url, "https://", 8)) {
        if (configured("https_proxy") || configured("HTTPS_PROXY")) return 0;
    } else if (n < 7 || strncasecmp((const char *)url, "http://", 7) || configured("http_proxy")) return 0;

    CFURLRef target = CFURLCreateWithBytes(NULL, url, n, kCFStringEncodingUTF8, NULL);
    if (!target) return 0;
    CFStringRef host = CFURLCopyHostName(target);
    if (host && CFStringCompare(host, CFSTR("localhost"), kCFCompareCaseInsensitive) != kCFCompareEqualTo &&
        !CFStringHasPrefix(host, CFSTR("127.")) && !CFEqual(host, CFSTR("::1"))) {
        CFDictionaryRef settings = CFNetworkCopySystemProxySettings();
        if (settings) {
            CFArrayRef proxies = CFNetworkCopyProxiesForURL(target, settings);
            if (proxies) {
                if (CFArrayGetCount(proxies)) proxy_address(CFArrayGetValueAtIndex(proxies, 0), (char *)out, capacity);
                CFRelease(proxies);
            }
            CFRelease(settings);
        }
    }
    if (host) CFRelease(host);
    CFRelease(target);
#endif
    return strlen((char *)out);
}
