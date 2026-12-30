import os
import shutil
import subprocess
import tempfile
import unittest

from revised_codegen.runtime import RUNTIME_C


RUNTIME_PROGRAM = r"""
#include <stdio.h>
#include <stdlib.h>

typedef struct {
    void* data;
    long long size;
    long long capacity;
    long long elem_size;
} Dynam;

void* __hyp_malloc(long long size);
void __hyp_free(void* p);
void* __hyp_realloc(void* p, long long size);
long long __hyp_strlen(const char* s);
char* __hyp_strdup(const char* s);
char* __hyp_strconcat(const char* a, const char* b);
int __hyp_strcmp(const char* a, const char* b);
void __hyp_dynam_init(void* vec, long long elem_size, long long capacity);
void __hyp_dynam_push(void* vec, const void* elem_ptr);
void* __hyp_dynam_at(void* vec, long long index);
void __hyp_dynam_pop(void* vec, void* out_ptr);
long long __hyp_dynam_len(void* vec);
void __hyp_dynam_free(void* vec);
long long __hyp_va_i64(void* ap);
double __hyp_va_f64(void* ap);
void* __hyp_va_ptr(void* ap);

static void impl(const char* fmt, va_list ap) {
    long long i = __hyp_va_i64(ap);
    double f = __hyp_va_f64(ap);
    const char* s = (const char*) __hyp_va_ptr(ap);
    printf("%s %lld %.2f %s\n", fmt, i, f, s);
}

static void wrapper(const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    impl(fmt, ap);
    va_end(ap);
}

int main(void) {
    if (__hyp_strlen(0) != 0) return 1;
    if (__hyp_strdup(0) != 0) return 2;
    if (__hyp_strconcat(0, 0) == 0) return 3;
    if (__hyp_strcmp(0, 0) != 0) return 4;

    char* joined = __hyp_strconcat("hello", " world");
    if (!joined || __hyp_strcmp(joined, "hello world") != 0) return 5;
    char* copy = __hyp_strdup(joined);
    if (!copy || copy == joined || __hyp_strcmp(copy, joined) != 0) return 6;
    if (__hyp_strlen(joined) != 11) return 7;
    __hyp_free(copy);
    __hyp_free(joined);

    void* block = __hyp_malloc(16);
    if (!block) return 8;
    block = __hyp_realloc(block, 32);
    if (!block) return 9;
    __hyp_free(block);

    Dynam d;
    __hyp_dynam_init(&d, sizeof(long long), 1);
    if (__hyp_dynam_len(&d) != 0) return 10;
    for (long long i = 0; i < 10; i++) {
        __hyp_dynam_push(&d, &i);
    }
    if (__hyp_dynam_len(&d) != 10) return 11;
    long long* at = (long long*) __hyp_dynam_at(&d, 7);
    if (!at || *at != 7) return 12;
    long long last = -1;
    __hyp_dynam_pop(&d, &last);
    if (last != 9 || __hyp_dynam_len(&d) != 9) return 13;
    __hyp_dynam_pop(&d, &last);
    if (last != 8 || __hyp_dynam_len(&d) != 8) return 14;
    __hyp_dynam_free(&d);
    if (__hyp_dynam_len(&d) != 0) return 15;

    wrapper("vals", 42LL, 1.5, "text");
    return 0;
}
"""


@unittest.skipUnless(shutil.which("gcc"), "gcc is required")
class RuntimeTests(unittest.TestCase):
    def test_runtime_compiles_and_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "program.c")
            binary = os.path.join(tmp, "program")
            with open(source, "w") as handle:
                handle.write(RUNTIME_C)
                handle.write(RUNTIME_PROGRAM)
            compile_result = subprocess.run(
                ["gcc", "-std=c11", source, "-o", binary],
                capture_output=True,
                text=True,
            )
            self.assertEqual(compile_result.returncode, 0, compile_result.stderr)
            run_result = subprocess.run(
                [binary], capture_output=True, text=True
            )
            self.assertEqual(run_result.returncode, 0, run_result.stderr)
            self.assertEqual(run_result.stdout, "vals 42 1.50 text\n")

    def test_runtime_compiles_as_warning_free_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "runtime.c")
            obj = os.path.join(tmp, "runtime.o")
            with open(source, "w") as handle:
                handle.write(RUNTIME_C)
            result = subprocess.run(
                ["gcc", "-std=c11", "-Wall", "-Wextra", "-c", source, "-o", obj],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
