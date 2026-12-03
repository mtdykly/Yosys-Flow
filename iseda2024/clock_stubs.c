#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <sys/stat.h>
#include <time.h>
#include <caml/alloc.h>
#include <caml/fail.h>
#include <caml/mlvalues.h>

/* OCaml 4.x Unix.stat exposes mtime as a float, losing nanoseconds. */
CAMLprim value topo_mtime_ns(value path)
{
    struct stat st;
    if (stat(String_val(path), &st) != 0)
        caml_raise_sys_error(path);
    return caml_copy_int64((int64_t)st.st_mtim.tv_sec * 1000000000 + st.st_mtim.tv_nsec);
}

CAMLprim value topo_monotonic(value unit)
{
    struct timespec t;
    (void)unit;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0)
        caml_failwith("clock_gettime");
    return caml_copy_double((double)t.tv_sec + (double)t.tv_nsec / 1e9);
}
