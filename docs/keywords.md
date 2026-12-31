# i++ Keyword Reference

<p align="center">
  <img src="../assets/logo.png" alt="i++ Logo" width="120"/>
</p>

This document lists all keywords in i++, their purpose, and basic usage. Keywords marked "_future_" are planned but not yet implemented.

---

## Type Keywords

| Keyword    | Description                         |
| ---------- | ----------------------------------- |
| `int`      | Signed integer                      |
| `char`     | Single character / byte             |
| `float`    | Single-precision float              |
| `double`   | Double-precision float              |
| `void`     | No type / no return                 |
| `short`    | Short integer                       |
| `long`     | Long integer                        |
| `signed`   | Explicitly signed integer           |
| `unsigned` | Unsigned integer                    |
| `string`   | First-class string type             |
| `auto`     | Dynamic / inferred type             |
| `dynam`    | Dynamic array                       |
| `tuple`    | Dynamic heterogeneous list          |

---

## Structure Keywords

| Keyword   | Description                              |
| --------- | ---------------------------------------- |
| `struct`  | Plain struct (no inheritance)            |
| `space`   | Library namespace declaration            |
| `typed`   | Typed struct (with inheritance)          |
| `typedef` | C11 type alias                           |
| `union`   | C11 union                                |
| `enum`    | C11 enumeration                          |

---

## Control Flow

| Keyword                       | Description              |
| ----------------------------- | ------------------------ |
| `if` / `else`                 | Conditional branching    |
| `while`                       | While loop               |
| `for`                         | For loop                 |
| `do`                          | Do-while loop            |
| `switch` / `case` / `default` | Switch statement         |
| `break`                       | Break out of loop/switch |
| `continue`                    | Skip to next iteration   |
| `return`                      | Return from function     |
| `goto`                        | C11 goto                 |

---

## Memory Keywords

| Keyword      | Description                                          |
| ------------ | ---------------------------------------------------- |
| `allocate`   | Heap allocation (`allocate type name [size]`)        |
| `free`       | Manual heap deallocation                             |
| `autoremove` | Heap alloc freed at last use (simulation pass)       |

---

## Module / Import Keywords

| Keyword     | Description                               |
| ----------- | ----------------------------------------- |
| `using`     | Import a symbol from a library            |
| `expose`    | Globalize a library or namespace          |
| `@`         | Explicit namespace access operator        |
| `overwrite` | Overwrite base syntax with library syntax |

---

## Other Keywords

| Keyword    | Description                                 |
| ---------- | ------------------------------------------- |
| `asm`      | Inline assembly block                       |
| `lamb`     | Named lambda                                |
| `self`     | Optional struct self-reference              |
| `init`     | Struct constructor lifecycle function       |
| `end`      | Struct destructor lifecycle function        |
| `sizeof`   | C11 size operator                           |
| `const`    | Constant qualifier                          |
| `volatile` | Volatile qualifier                          |
| `static`   | Static storage                              |
| `extern`   | External linkage                            |
| `inline`   | Inline hint                                 |
| `register` | Register hint                               |
| `constexpr` | Compile-time constant variable or function  |
| `fexpr`     | Forced compile-time expression or function  |

---

## Compile-Time Evaluation Keywords

### `constexpr`

Marks a variable or function for compile-time evaluation, like C++ `constexpr`.

```c
constexpr int N = 2 + 3 * 4;   // N is evaluated to 14 at compile time

constexpr int square(int x) {
    return x * x;
}

constexpr int S = square(7);   // S is evaluated to 49 at compile time
```

- A `constexpr` variable must have a scalar type and an initializer that can be evaluated at compile time. The compiler evaluates it and fails with a compile error if it cannot.
- A `constexpr` function can be called at runtime like a normal function. Calls with constant arguments can also be evaluated at compile time inside other `constexpr` or `fexpr` contexts.
- A `constexpr` function body can use literals, arithmetic, comparisons, `if`/`else`, `while`, `for`, local variables, and calls to other `constexpr`/`fexpr` functions.

### `fexpr`

Forced expression. `fexpr` does the same compile-time evaluation as `constexpr`, but it is forced: the compiler stops with an error if the expression or function cannot be evaluated at compile time.

```c
int a = fexpr(10 + 32);        // evaluated to 42 at compile time
int b = fexpr square(4);       // evaluated to 16 at compile time

fexpr int twice(int x) {
    return x * 2;
}

int c = twice(21);             // every call must be compile-time evaluable
```

- `fexpr(expr)` evaluates `expr` at compile time and replaces it with the result. If `expr` depends on runtime values, compilation fails.
- `fexpr` on a function marks it as forced: the compiler checks the function body at definition time, and each call must have constant arguments. A call with runtime arguments is a compile error.
- `fexpr int x = expr;` declares a forced compile-time variable (same rules as `constexpr` variables).

---

## Deprecated Keywords

These C11 keywords are **not supported** in i++ and will raise a `SyntaxError`:

| Keyword                | Reason                     |
| ---------------------- | -------------------------- |
| `auto` _(C11 meaning)_ | Repurposed as dynamic type |
| `restrict`             | _REMOVED_                  |
| `_Bool`                | _REMOVED_                  |
| `_Complex`             | _REMOVED_                  |
| `_Imaginary`           | _REMOVED_                  |
