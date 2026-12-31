/* The static library and Renios source fallback include this bridge.
 * Keep SQLite private even if other components use another version. */
#define SQLITE_THREADSAFE 1
#define SQLITE_OMIT_LOAD_EXTENSION 1
#define SQLITE_ENABLE_FTS3 1
#define SQLITE_ENABLE_FTS5 1
#define SQLITE_ENABLE_RTREE 1
#define SQLITE_API static
#include "RPKRSQLite3.c"

__attribute__((used, visibility("default")))
void *rpkrkr_sqlite_symbol(const char *name)
{
#define SQLITE_SYMBOL(function) \
    if (strcmp(name, "sqlite3_" #function) == 0) return (void *)sqlite3_##function
    SQLITE_SYMBOL(libversion);
    SQLITE_SYMBOL(compileoption_used);
    SQLITE_SYMBOL(open_v2);
    SQLITE_SYMBOL(close_v2);
    SQLITE_SYMBOL(prepare_v2);
    SQLITE_SYMBOL(sql);
    SQLITE_SYMBOL(step);
    SQLITE_SYMBOL(reset);
    SQLITE_SYMBOL(finalize);
    SQLITE_SYMBOL(bind_parameter_index);
    SQLITE_SYMBOL(bind_null);
    SQLITE_SYMBOL(bind_int64);
    SQLITE_SYMBOL(bind_double);
    SQLITE_SYMBOL(bind_text);
    SQLITE_SYMBOL(bind_blob);
    SQLITE_SYMBOL(column_count);
    SQLITE_SYMBOL(data_count);
    SQLITE_SYMBOL(column_type);
    SQLITE_SYMBOL(column_name);
    SQLITE_SYMBOL(column_int64);
    SQLITE_SYMBOL(column_double);
    SQLITE_SYMBOL(column_text);
    SQLITE_SYMBOL(column_bytes);
    SQLITE_SYMBOL(column_blob);
    SQLITE_SYMBOL(errcode);
    SQLITE_SYMBOL(errmsg);
    SQLITE_SYMBOL(get_autocommit);
    SQLITE_SYMBOL(stmt_readonly);
    SQLITE_SYMBOL(interrupt);
    SQLITE_SYMBOL(backup_init);
    SQLITE_SYMBOL(backup_step);
    SQLITE_SYMBOL(backup_finish);
    SQLITE_SYMBOL(create_function_v2);
    SQLITE_SYMBOL(set_authorizer);
    SQLITE_SYMBOL(value_text);
    SQLITE_SYMBOL(result_int);
#undef SQLITE_SYMBOL
    return NULL;
}
