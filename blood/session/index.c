#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct sqlite3 Db;
typedef struct sqlite3_stmt Stmt;
enum { SEARCH = 2, ROW = 100, DONE = 101 };

typedef struct {
    void *lib;
    Db *db;
    Stmt *lookup, *mark, *put, *results;
    int mode, failed, retry_row;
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
    "CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY,sid TEXT,event INTEGER,turn INTEGER,kind TEXT,"
        "human INTEGER,body TEXT,grams TEXT);"
    "CREATE INDEX IF NOT EXISTS by_session ON docs(sid);"
    "CREATE VIRTUAL TABLE IF NOT EXISTS history USING fts5(body,content='docs',content_rowid='id',tokenize='trigram');"
    "CREATE VIRTUAL TABLE IF NOT EXISTS han USING fts5(grams,content='docs',content_rowid='id',"
        "tokenize='ascii',detail=none,columnsize=0);"
    "CREATE TRIGGER IF NOT EXISTS remove_doc AFTER DELETE ON docs BEGIN "
        "INSERT INTO history(history,rowid,body) VALUES('delete',old.id,old.body); END;"
    "CREATE TRIGGER IF NOT EXISTS add_doc AFTER INSERT ON docs BEGIN "
        "INSERT INTO history(rowid,body) VALUES(new.id,new.body); END;"
    "CREATE TEMP TABLE seen(sid TEXT PRIMARY KEY,selected INTEGER);"
    "CREATE TEMP TABLE pending(sid TEXT PRIMARY KEY,stamp TEXT,body TEXT);";

static const char han_triggers[] =
    "CREATE TRIGGER IF NOT EXISTS remove_grams AFTER DELETE ON docs WHEN old.grams<>'' BEGIN "
        "INSERT INTO han(han,rowid,grams) VALUES('delete',old.id,old.grams); END;"
    "CREATE TRIGGER IF NOT EXISTS add_grams AFTER INSERT ON docs WHEN new.grams<>'' BEGIN "
        "INSERT INTO han(rowid,grams) VALUES(new.id,new.grams); END;";

static const char search_sync[] =
    "DELETE FROM docs WHERE sid IN (SELECT sid FROM sources WHERE sid NOT IN (SELECT sid FROM seen) UNION ALL SELECT sid FROM pending);"
    "DELETE FROM sources WHERE sid NOT IN (SELECT sid FROM seen);"
    "REPLACE INTO sources SELECT sid,stamp FROM pending;"
    "INSERT INTO docs(sid,event,turn,kind,body,human,grams) SELECT p.sid,"
        "json_extract(j.value,'$.event'),json_extract(j.value,'$.turn'),json_extract(j.value,'$.kind'),"
        "json_extract(j.value,'$.text'),json_extract(j.value,'$.human'),json_extract(j.value,'$.grams') "
        "FROM pending p,json_each(p.body) j;";

static int begin_search(Index *s) {
    if (s->exec(s->db, "BEGIN IMMEDIATE", NULL, NULL, NULL)) return -1;
    Stmt *q = NULL;
    if (s->prepare_v2(s->db, "SELECT 1 FROM pragma_table_info('docs') WHERE name='human'", -1, &q, NULL)) return -1;
    int status = s->step(q);
    s->finalize(q);
    if (status != ROW && status != DONE) return -1;
    if (status == DONE && s->exec(s->db, "ALTER TABLE docs ADD COLUMN human INTEGER;"
        "ALTER TABLE docs ADD COLUMN grams TEXT;", NULL, NULL, NULL)) return -1;
    return s->exec(s->db, han_triggers, NULL, NULL, NULL);
}

static void dispose(Index *s) {
    if (s->db) {
        s->finalize(s->lookup);
        s->finalize(s->mark);
        s->finalize(s->put);
        s->finalize(s->results);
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
    if (mode == SEARCH && begin_search(s)) goto fail;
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

int32_t kc_index_search(int64_t handle, const uint8_t *words, size_t wn, const uint8_t *han, size_t hn,
                        const uint8_t *shorts, size_t sn, const uint8_t *phrase, size_t pn,
                        const uint8_t *limit, size_t ln, int32_t by_session) {
    Index *s = (Index *)(intptr_t)handle;
    if (s->failed || s->mode != SEARCH || s->exec(s->db, search_sync, NULL, NULL, NULL)) return -1;
    const char *matches =
        "WITH candidates(id,score) AS ("
        "SELECT rowid,rank FROM history WHERE ?1<>'' AND history MATCH ?1 "
        "AND (?2='' OR rowid IN (SELECT rowid FROM han WHERE han MATCH ?2)) "
        "UNION ALL SELECT rowid,0 FROM han WHERE ?1='' AND ?2<>'' AND han MATCH ?2 "
        "UNION ALL SELECT d.id,0 FROM seen CROSS JOIN docs d ON d.sid=seen.sid "
        "WHERE ?1='' AND ?2='' AND selected),"
        "matches AS (SELECT d.id,d.sid,event,human,score,CASE WHEN ?4<>'' THEN instr(lower(body),lower(?4))>0 ELSE 0 END exact "
        "FROM candidates c CROSS JOIN docs d ON d.id=c.id JOIN seen USING(sid) "
        "WHERE selected AND (?3='[]' OR NOT EXISTS (SELECT 1 FROM json_each(?3) WHERE instr(lower(body),lower(value))=0)) "
        ") ";
    const char *pick = by_session
        ? ", ranked AS (SELECT *, row_number() OVER (PARTITION BY sid ORDER BY human DESC,exact DESC,score,event DESC) AS n FROM matches) "
          ", hits AS (SELECT id,human,score,exact FROM ranked WHERE n=1) "
        : ", hits AS (SELECT id,human,score,exact FROM matches ORDER BY human DESC,exact DESC,score,sid,event DESC LIMIT ?5) ";
    const char *result =
        "SELECT json_object('session',sid,'event',event,'turn',turn,'kind',kind,'body',body) "
        "FROM hits JOIN docs USING(id) ORDER BY hits.human DESC,exact DESC,score,sid,event DESC";
    Stmt *q = NULL;
    char sql[2048];
    int size = snprintf(sql, sizeof sql, "%s%s%s", matches, pick, result);
    if (size < 0 || (size_t)size >= sizeof sql || s->prepare_v2(s->db, sql, -1, &q, NULL)) return -1;
    s->results = q;
    if (bind_value(s, q, 1, words, wn) || bind_value(s, q, 2, han, hn) ||
        bind_value(s, q, 3, shorts, sn) || bind_value(s, q, 4, phrase, pn) || (!by_session && bind_value(s, q, 5, limit, ln))) return -1;
    return s->exec(s->db, "COMMIT", NULL, NULL, NULL);
}

int64_t kc_index_next(int64_t handle, uint8_t *buf, size_t cap) {
    Index *s = (Index *)(intptr_t)handle;
    Stmt *q = s->results;
    if (!s->retry_row) {
        int status = s->step(q);
        if (status == DONE) return 0;
        if (status != ROW) return -1;
    }
    const unsigned char *data = s->column_text(q, 0);
    int bytes = s->column_bytes(q, 0);
    if (!data || bytes <= 0) return -1;
    s->retry_row = (size_t)bytes > cap;
    if (!s->retry_row) memcpy(buf, data, bytes);
    return bytes;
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
