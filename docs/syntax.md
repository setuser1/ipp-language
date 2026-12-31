# i++ Syntax Guide

<p align="center">
  <img src="../assets/logo.png" alt="i++ Logo" width="120"/>
</p>

A complete reference for i++ syntax with examples. i++ inherits C11 syntax and extends it with new constructs.

---

## File Extensions

| Extension | Purpose         |
| --------- | --------------- |
| `.ix`   | i++ source file  |
| `.ih`   | i++ library file |

The compiler detects whether a file is an **executable** (has a `main` function) or a **library** (`.ih` extension).

> Library files (`.ih`) are written in i++ using the same features as regular code: `dynam` arrays, `typed struct` inheritance, custom types, etc. Unlike C/C++ headers, there's no separate header syntax, preprocessor, or implementation file — a `.ih` file is complete and self-contained.

---

## Base Functions

These functions are built into the language itself, not part of iodine.

### `len(collection)` — Length

Returns the length of strings, `dynam` arrays, and `tuple` collections.

```c
string s = "hello";
int l = len(s);        // l = 5

dynam int arr = [1, 2, 3];
int n = len(arr);      // n = 3

tuple t = [1, "hi", 3.14];
int t_len = len(t);    // t_len = 3
```

---

## Imports

```c
// Import a standard library file by filename
using <iodine/printd>

// Import specific function from a system library
using printd from <iodine/printd>

// Import from a local library
using helper from "utils"

// Globalize an entire library (all symbols in scope)
expose printd

// Globalize a specific namespace from a library
expose printd@lib;

// Explicit access - function@namespace syntax
printd@lib("value: %d\n", 42);

// Intra-file variable import
using functionName&myVar
```

> The compiler auto-imports what is used. That includes all functions and variables referenced in a file. If none are present, the compiler will not insert them.

---

## Variables

```c
// Standard C types
int x = 5;
float pi = 3.14;
char c = 'A';

// i++ string type *NEW*
string name = "Hypotenuse";

// Dynamic / inferred type *NEW*
auto value = 42;
auto label = "hello";

// Multiple variable packing *NEW*
auto x, z, w = 10;   // all three initialized to 10
```

---

## Control Flow

```c
// Standard if/else
if (x > 0) {
    printd(x);
} else {
    printd(0);
}

// For loop
for (int i = 0; i < 10; i++) {
    printd(i);
}

// While loop
while (x > 0) {
    x--;
}
```

---

## Functions

```c
// Standard function
int add(int a, int b) {
    return a + b;
}

// Variadic argument stream *NEW*
int sum(tuple args*) {
    // args is a pointer to the argument stream
}
```

---

## Lambdas (`lamb`)

Named lambdas — return type is optional.

```c
lamb double(int num) = num*2;
lamb add(int a, int b) = a + b;

auto result = double(5);  // result = 10
```

---

## Structs

### Plain Struct

```c
struct Point(int x, int y) {
    init {
        self.x = x;
        self.y = y;
    }

    int distanceTo(Point other) {
        // ...
    }
    end {...}
}
```

### Typed Struct (Native Type + Inheritance)

```c
typed struct Animal(string name) {
    init {...}
    string speak() {
        return "...";
    }
    end {...}
}

// Single inheritance
typed struct Dog&Animal(string name) {
    init {...}
    string speak() {
        return "Woof!";
    }
    end {...}
}

// Multiple inheritance
typed struct PoliceDog&Dog&Animal(string name, int badge) {
    init {...}
    // conflicts resolved via parent namespace: obj.Dog.speak()
    end {...}
}
```

---

## Memory

```c
// Heap allocation
allocate int arr[100];
free(arr);

// Auto-freed at last use
autoremove allocate int buf[512];

// Custom size types
allocate int x(200) = 100000000000;

// Robbery: another pointer takes ownership
autoremove allocate int p[10];
int* q = &p;   // q becomes a plain variable, p drops
```

---

## Dynamic Arrays (`dynam`)

```c
dynam int numbers = [1, 2, 3, 4, 5];
numbers.push(6);
numbers.remove(0);
int count = len(numbers);
```

> `len()` is a base function — built into the language.

---

## Tuples

```c
tuple t = [1, "hello", 3.14];
int count = len(t);   // count = 3
```

> `len()` is a base function — built into the language.

---

## Compile-Time Evaluation (`constexpr`, `fexpr`)

### `constexpr` — C++-style compile-time constants

```c
constexpr int N = 2 + 3 * 4;      // 14

constexpr int square(int x) {
    return x * x;
}

constexpr int S = square(7);      // 49

int main(void) {
    constexpr int local = square(5);  // 25
    int arr[N];                        // N is replaced by 14
    return local + S;
}
```

- `constexpr` variables must be scalar and must have a compile-time initializer.
- `constexpr` functions can be called at runtime, and constant calls are evaluated at compile time in other `constexpr`/`fexpr` contexts.
- The compiler rejects a `constexpr` initializer that depends on runtime values.

### `fexpr` — forced compile-time expressions

```c
int a = fexpr(10 + 32);           // 42, forced at compile time
int b = fexpr square(4);          // 16

fexpr int twice(int x) {
    return x * 2;
}

int c = twice(21);                // every call is evaluated at compile time
```

- `fexpr(expr)` or `fexpr expr` forces compile-time evaluation. If the expression is not compile-time evaluable, the compiler stops with an error.
- `fexpr` on a function checks the body at definition time and requires every call to be compile-time evaluable. A call with a runtime argument stops compilation.
- `fexpr int x = expr;` declares a forced compile-time scalar variable.

> Compile-time evaluation supports literals, arithmetic, comparisons, logical and bitwise operators, casts, `if`/`else`, `while`, `for`, local variables, and calls to other `constexpr`/`fexpr` functions. I/O and other runtime calls are rejected.

---

## Inline Assembly (`asm`)

```c
asm addInts(int a, int b) {
    syntax x86_64_linux
    .section .text
    mov rax, a
    mov rbx, b
    add rax, rbx
    return
}

// Anonymous assembly block
asm {
    .syntax x86_64_linux
    section .data
    char[20] msg = "Hello, World!\n"
    section .text
    ; assembly code here
}
```

See [assembly.md](assembly.md) for full details.

---

## Namespace Access

```c
// Access a namespace member with '@' (namespace@function)
random@mySpace()

// Expose a standard library file (all symbols global)
expose printd

// Expose a specific namespace
expose mySpace
random()   // now accessible directly

// Declare a space
space mySpace {
	int myspacevar = 0;
}
```
