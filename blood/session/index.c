#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct sqlite3 Db;
typedef struct sqlite3_stmt Stmt;
enum { SEARCH = 2, ROW = 100, DONE = 101 };

typedef struct {
    void *lib;
    Db *db;
    Stmt *lookup, *mark, *put;
    int mode, failed;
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

static const char search_schema[] =
    "PRAGMA busy_timeout=3000;"
    "CREATE TABLE IF NOT EXISTS sources(sid TEXT PRIMARY KEY,stamp TEXT);"
    "CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY,sid TEXT,event INTEGER,turn INTEGER,kind TEXT,body TEXT);"
    "CREATE INDEX IF NOT EXISTS by_session ON docs(sid);"
    "CREATE VIRTUAL TABLE IF NOT EXISTS history USING fts5(body,content='docs',content_rowid='id',tokenize='trigram');"
    "CREATE TRIGGER IF NOT EXISTS remove_doc AFTER DELETE ON docs BEGIN "
        "INSERT INTO history(history,rowid,body) VALUES('delete',old.id,old.body); END;"
    "CREATE TRIGGER IF NOT EXISTS add_doc AFTER INSERT ON docs BEGIN "
        "INSERT INTO history(rowid,body) VALUES(new.id,new.body); END;"
    "CREATE TEMP TABLE seen(sid TEXT PRIMARY KEY,selected INTEGER);"
    "CREATE TEMP TABLE pending(sid TEXT PRIMARY KEY,stamp TEXT,body TEXT);";

static const char search_sync[] =
    "DELETE FROM docs WHERE sid IN (SELECT sid FROM sources WHERE sid NOT IN (SELECT sid FROM seen) UNION ALL SELECT sid FROM pending);"
    "DELETE FROM sources WHERE sid NOT IN (SELECT sid FROM seen);"
    "REPLACE INTO sources SELECT sid,stamp FROM pending;"
    "INSERT INTO docs(sid,event,turn,kind,body) SELECT p.sid,"
        "json_extract(j.value,'$.event'),json_extract(j.value,'$.turn'),json_extract(j.value,'$.kind'),"
        "json_extract(j.value,'$.text') FROM pending p,json_each(p.body) j;";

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

int64_t kc_index_open(const uint8_t *path, size_t n, int32_t mode) {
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
    s->mode = mode;
    const char *query = mode == SEARCH ? "SELECT 'true' FROM sources WHERE sid=? AND stamp=?"
                      : mode ? "SELECT body FROM usage WHERE path=? AND stamp=?"
                              : "SELECT body FROM sessions WHERE path=? AND stamp=?";
    const char *mark = mode == SEARCH ? "INSERT INTO seen VALUES(?,length(?)>0)" : "INSERT OR IGNORE INTO seen VALUES(?)";
    if (s->open(file, &s->db) || s->exec(s->db, mode == SEARCH ? search_schema : schema, NULL, NULL, NULL) ||
        s->prepare_v2(s->db, query, -1, &s->lookup, NULL) ||
        s->prepare_v2(s->db, mark, -1, &s->mark, NULL) ||
        s->prepare_v2(s->db, "REPLACE INTO pending VALUES(?,?,?)", -1, &s->put, NULL)) goto fail;
    if (mode == SEARCH && s->exec(s->db, "BEGIN IMMEDIATE", NULL, NULL, NULL)) goto fail;
    if (!mode && s->exec(s->db, "BEGIN", NULL, NULL, NULL)) goto fail;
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
    int hit = !s->failed && s->step(q) == ROW;
    if (hit || s->mode == SEARCH) {
        if (bind_value(s, s->mark, 1, key, kn) ||
            (s->mode == SEARCH && bind_value(s, s->mark, 2, stamp, sn)) || s->step(s->mark) != DONE) s->failed = 1;
        s->reset(s->mark);
    }
    if (hit) {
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

int64_t kc_index_search(int64_t handle, const uint8_t *term, size_t n, const uint8_t *limit, size_t ln,
                        uint8_t *buf, size_t cap) {
    Index *s = (Index *)(intptr_t)handle;
    if (s->failed || s->mode != SEARCH || s->exec(s->db, search_sync, NULL, NULL, NULL)) return -1;
    const char *sql =
        "SELECT json_group_array(json_object('session',sid,'event',event,'turn',turn,'kind',kind,'snippet',excerpt)) FROM ("
        "SELECT d.sid,event,turn,kind,snippet(history,0,'','','…',56) AS excerpt,rank AS score "
        "FROM history JOIN docs d ON d.id=history.rowid JOIN seen USING(sid) "
        "WHERE selected AND length(?1)>=3 AND history MATCH ('\"'||replace(?1,'\"','\"\"')||'\"') "
        "UNION ALL "
        "SELECT d.sid,event,turn,kind,substr(body,max(1,instr(lower(body),lower(?1))-24),56),0 "
        "FROM seen JOIN docs d USING(sid) WHERE selected AND length(?1)<3 AND instr(lower(body),lower(?1))>0 "
        "ORDER BY score,sid,event DESC LIMIT ?2)";
    Stmt *q = NULL;
    int64_t size = -1;
    if (!s->prepare_v2(s->db, sql, -1, &q, NULL) && !bind_value(s, q, 1, term, n) &&
        !bind_value(s, q, 2, limit, ln) && s->step(q) == ROW) {
        const unsigned char *data = s->column_text(q, 0);
        int bytes = s->column_bytes(q, 0);
        if (data && bytes > 0 && (size_t)bytes <= cap) {
            memcpy(buf, data, bytes);
            size = bytes;
        }
    }
    s->finalize(q);
    if (size > 0 && s->exec(s->db, "COMMIT", NULL, NULL, NULL)) return -1;
    return size;
}

void kc_index_close(int64_t handle) {
    Index *s = (Index *)(intptr_t)handle;
    if (s->mode == SEARCH) { dispose(s); return; }
    const char *sync = s->mode ?
        "BEGIN IMMEDIATE; DELETE FROM usage WHERE path NOT IN seen;"
        "REPLACE INTO usage SELECT * FROM pending; COMMIT;" :
        "COMMIT; BEGIN IMMEDIATE; DELETE FROM sessions WHERE path NOT IN seen;"
        "REPLACE INTO sessions(path,stamp,body) SELECT * FROM pending; COMMIT;";
    if (!s->failed) s->exec(s->db, sync, NULL, NULL, NULL);
    dispose(s);
}
