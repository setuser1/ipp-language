"""C runtime support library for the LLVM IR codegen pipeline.

The runtime is emitted as C11 and compiled with gcc when programs are linked.
It provides heap allocation, string helpers, dynamic-array helpers, and
variadic-argument helpers used by lowered LLVM IR.
"""

RUNTIME_C = r"""
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>

typedef struct {
    void* data;
    long long size;
    long long capacity;
    long long elem_size;
} __HypDynam;

void* __hyp_malloc(long long size) {
    if (size <= 0) {
        return 0;
    }
    return malloc((size_t) size);
}

void __hyp_free(void* p) {
    free(p);
}

void* __hyp_realloc(void* p, long long size) {
    if (size <= 0) {
        return 0;
    }
    return realloc(p, (size_t) size);
}

long long __hyp_strlen(const char* s) {
    if (!s) {
        return 0;
    }
    return (long long) strlen(s);
}

char* __hyp_strdup(const char* s) {
    if (!s) {
        return 0;
    }
    size_t length = strlen(s) + 1;
    char* copy = (char*) malloc(length);
    if (copy) {
        memcpy(copy, s, length);
    }
    return copy;
}

char* __hyp_strconcat(const char* a, const char* b) {
    if (!a) {
        a = "";
    }
    if (!b) {
        b = "";
    }
    size_t a_len = strlen(a);
    size_t b_len = strlen(b);
    char* result = (char*) malloc(a_len + b_len + 1);
    if (!result) {
        return 0;
    }
    memcpy(result, a, a_len);
    memcpy(result + a_len, b, b_len + 1);
    return result;
}

int __hyp_strcmp(const char* a, const char* b) {
    if (!a) {
        a = "";
    }
    if (!b) {
        b = "";
    }
    return strcmp(a, b);
}

void __hyp_dynam_init(void* vec, long long elem_size, long long capacity) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d) {
        return;
    }
    if (capacity < 4) {
        capacity = 4;
    }
    if (elem_size <= 0) {
        elem_size = 1;
    }
    d->elem_size = elem_size;
    d->size = 0;
    d->capacity = capacity;
    d->data = malloc((size_t) (capacity * elem_size));
}

void __hyp_dynam_push(void* vec, const void* elem_ptr) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d || !elem_ptr) {
        return;
    }
    if (!d->data || d->capacity <= 0) {
        long long capacity = d->capacity < 4 ? 4 : d->capacity * 2;
        long long elem_size = d->elem_size > 0 ? d->elem_size : 1;
        d->data = realloc(d->data, (size_t) (capacity * elem_size));
        d->capacity = capacity;
        d->elem_size = elem_size;
    }
    if (d->size >= d->capacity) {
        long long capacity = d->capacity < 4 ? 4 : d->capacity * 2;
        void* data = realloc(d->data, (size_t) (capacity * d->elem_size));
        if (!data) {
            return;
        }
        d->data = data;
        d->capacity = capacity;
    }
    memcpy((char*) d->data + d->size * d->elem_size, elem_ptr, (size_t) d->elem_size);
    d->size += 1;
}

void* __hyp_dynam_at(void* vec, long long index) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d || !d->data || index < 0 || index >= d->size) {
        return 0;
    }
    return (char*) d->data + index * d->elem_size;
}

void __hyp_dynam_pop(void* vec, void* out_ptr) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d || d->size <= 0) {
        return;
    }
    d->size -= 1;
    if (out_ptr && d->data) {
        memcpy(out_ptr, (char*) d->data + d->size * d->elem_size, (size_t) d->elem_size);
    }
}

void __hyp_dynam_remove(void* vec, long long index) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d || !d->data || index < 0 || index >= d->size) {
        return;
    }
    if (index + 1 < d->size) {
        memmove(
            (char*) d->data + index * d->elem_size,
            (char*) d->data + (index + 1) * d->elem_size,
            (size_t) ((d->size - index - 1) * d->elem_size)
        );
    }
    d->size -= 1;
}

long long __hyp_dynam_len(void* vec) {
    __HypDynam* d = (__HypDynam*) vec;
    return d ? d->size : 0;
}

void __hyp_dynam_free(void* vec) {
    __HypDynam* d = (__HypDynam*) vec;
    if (!d) {
        return;
    }
    free(d->data);
    d->data = 0;
    d->size = 0;
    d->capacity = 0;
}

long long __hyp_va_i64(void* ap) {
    return va_arg(*(va_list*) ap, long);
}

double __hyp_va_f64(void* ap) {
    return va_arg(*(va_list*) ap, double);
}

void* __hyp_va_ptr(void* ap) {
    return va_arg(*(va_list*) ap, void*);
}
"""
