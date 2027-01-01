#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct sqlite3 Db;
typedef struct sqlite3_stmt Stmt;
enum { ROW = 100, DONE = 101 };

typedef struct {
    void *lib;
    Db *db;
    Stmt *lookup, *mark, *put;
    int usage, failed;
    int (*open)(const char *, Db **);
    int (*close)(Db *);
    int (*exec)(Db *, const char *, int (*)(void *,int,char **,char **), void *, char **);
    int (*prepare_v2)(Db *, const char *, int, Stmt **, const char **);
    int (*bind_text)(Stmt *, int, const char *, int, void (*)(void *));
    int (*step)(Stmt *);
    int (*reset)(Stmt *);
    int (*finalize)(Stmt *);
    int (*column_bytes)(Stmt *, int);
    const unsigned char *(*column_text)(Stmt *, int);
} Index;

static const char schema[] =
    "PRAGMA busy_timeout=100;"
    "CREATE TABLE IF NOT EXISTS sessions(path TEXT PRIMARY KEY,stamp TEXT,body TEXT,"
        "id TEXT AS (json_extract(body,'$.id')),work_dir TEXT AS (json_extract(body,'$.work_dir')),"
        "updated_at REAL AS (json_extract(body,'$.updated_at')),title TEXT AS (json_extract(body,'$.title')),"
        "parent_id TEXT AS (json_extract(body,'$.parent_session_id')),archived INTEGER AS (json_extract(body,'$.archived')));"
    "CREATE INDEX IF NOT EXISTS by_id ON sessions(id);"
    "CREATE INDEX IF NOT EXISTS by_work ON sessions(work_dir,updated_at DESC);"
    "CREATE TABLE IF NOT EXISTS usage(path TEXT PRIMARY KEY,stamp TEXT,body TEXT);"
    "CREATE VIEW IF NOT EXISTS daily_usage AS SELECT u.path AS session_dir,"
        "json_extract(e.value,'$.date') AS date,json_extract(e.value,'$.model_name') AS model,"
        "json_extract(e.value,'$.provider') AS provider,json_extract(e.value,'$.input_tokens') AS input_tokens,"
        "json_extract(e.value,'$.output_tokens') AS output_tokens,json_extract(e.value,'$.cached_tokens') AS cached_tokens,"
        "json_extract(e.value,'$.cache_write_tokens') AS cache_write_tokens,json_extract(e.value,'$.cost_usd') AS cost_usd,"
        "json_extract(e.value,'$.cost_cny') AS cost_cny FROM usage u, json_each(u.body,'$.entries') e;"
    "CREATE VIEW IF NOT EXISTS compactions AS SELECT path,json_extract(body,'$.compactions') AS count,"
        "json_extract(body,'$.context_after') AS context_after,json_extract(body,'$.precompaction.attempts') AS attempts,"
        "json_extract(body,'$.precompaction.adopted') AS adopted,json_extract(body,'$.precompaction.adoption_rate') AS adoption_rate,"
        "json_extract(body,'$.precompaction.discarded_known_tokens') AS discarded_tokens,"
        "json_extract(body,'$.precompaction.reasons') AS reasons FROM usage;"
    "CREATE TEMP TABLE seen(path TEXT PRIMARY KEY);"
    "CREATE TEMP TABLE pending(path TEXT PRIMARY KEY,stamp TEXT,body TEXT);";

static void dispose(Index *s) {
    if (s->db) {
        s->finalize(s->lookup);
        s->finalize(s->mark);
        s->finalize(s->put);
        s->close(s->db);
    }
    if (s->lib) dlclose(s->lib);
    free(s);
}

int64_t kc_index_open(const uint8_t *path, size_t n, int32_t usage) {
    if (!n || n >= PATH_MAX || memchr(path, 0, n)) return 0;
    char file[PATH_MAX];
    memcpy(file, path, n);
    file[n] = 0;
    Index *s = calloc(1, sizeof *s);
    if (!s) return 0;
#ifdef __APPLE__
    s->lib = dlopen("/usr/lib/libsqlite3.dylib", RTLD_NOW | RTLD_LOCAL);
#else
    s->lib = dlopen("libsqlite3.so.0", RTLD_NOW | RTLD_LOCAL);
#endif
    if (!s->lib) goto fail;
#define LOAD(name) if (!(s->name = dlsym(s->lib, "sqlite3_" #name))) goto fail
    LOAD(open); LOAD(close); LOAD(exec); LOAD(prepare_v2); LOAD(bind_text);
    LOAD(step); LOAD(reset); LOAD(finalize); LOAD(column_bytes); LOAD(column_text);
#undef LOAD
    int fd = open(file, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) goto fail;
    close(fd);
    s->usage = usage;
    const char *query = usage ? "SELECT body FROM usage WHERE path=? AND stamp=?"
                              : "SELECT body FROM sessions WHERE path=? AND stamp=?";
    if (s->open(file, &s->db) || s->exec(s->db, schema, NULL, NULL, NULL) ||
        s->prepare_v2(s->db, query, -1, &s->lookup, NULL) ||
        s->prepare_v2(s->db, "INSERT OR IGNORE INTO seen VALUES(?)", -1, &s->mark, NULL) ||
        s->prepare_v2(s->db, "REPLACE INTO pending VALUES(?,?,?)", -1, &s->put, NULL)) goto fail;
    if (!usage && s->exec(s->db, "BEGIN", NULL, NULL, NULL)) goto fail;
    return (intptr_t)s;
fail:
    dispose(s);
    return 0;
}

static int bind_value(Index *s, Stmt *q, int i, const uint8_t *p, size_t n) {
    return n > INT_MAX || s->bind_text(q, i, (const char *)p, (int)n, (void (*)(void *))-1);
}

int64_t kc_index_get(int64_t handle, const uint8_t *key, size_t kn, const uint8_t *stamp, size_t sn,
                     uint8_t *buf, size_t cap) {
    Index *s = (Index *)(intptr_t)handle;
    Stmt *q = s->lookup;
    int64_t size = 0;
    if (bind_value(s, q, 1, key, kn) || bind_value(s, q, 2, stamp, sn)) s->failed = 1;
    if (!s->failed && s->step(q) == ROW) {
        if (bind_value(s, s->mark, 1, key, kn) || s->step(s->mark) != DONE) s->failed = 1;
        s->reset(s->mark);
        const unsigned char *data = s->column_text(q, 0);
        size = data ? s->column_bytes(q, 0) : 0;
        if (size && (size_t)size <= cap) memcpy(buf, data, size);
    }
    if (s->reset(q)) s->failed = 1;
    return size;
}

void kc_index_put(int64_t handle, const uint8_t *key, size_t kn, const uint8_t *stamp, size_t sn,
                  const uint8_t *body, size_t bn) {
    Index *s = (Index *)(intptr_t)handle;
    Stmt *q = s->put;
    if (bind_value(s, q, 1, key, kn) || bind_value(s, q, 2, stamp, sn) ||
        bind_value(s, q, 3, body, bn) || s->step(q) != DONE) s->failed = 1;
    s->reset(q);
}

void kc_index_close(int64_t handle) {
    Index *s = (Index *)(intptr_t)handle;
    const char *sync = s->usage ?
        "BEGIN IMMEDIATE; DELETE FROM usage WHERE path NOT IN seen;"
        "REPLACE INTO usage SELECT * FROM pending; COMMIT;" :
        "COMMIT; BEGIN IMMEDIATE; DELETE FROM sessions WHERE path NOT IN seen;"
        "REPLACE INTO sessions(path,stamp,body) SELECT * FROM pending; COMMIT;";
    if (!s->failed) s->exec(s->db, sync, NULL, NULL, NULL);
    dispose(s);
}
