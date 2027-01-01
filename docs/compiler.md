# The Hypotenuse Compiler

<p align="center">
  <img src="../assets/logo.png" alt="i++ Logo" width="120"/>
</p>

The Hypotenuse Compiler transforms i++ source files into native Linux ELF x86_64 binaries through a multi-stage pipeline.

---

## Compiler Pipeline

```
.ix source
     │
     ▼
  1 Lexer          (lexer.py)       ──▶  token stream
     │
     ▼
  2 Parser         (parser.py)      ──▶  partial AST (syntax only)
     │
     ▼
  3 Structurer     (structurer.py)  ──▶  flat Caller/Callee graph and clean core output
     │
     ▼
  4 Simulation Pass                 ──▶  constant folding, last-use analysis,
     │                                      robbery validation
     ▼
  5 Highering (`revised_codegen/higher.py`) ──▶  resolved imports, types, globals
     │
     ▼
  6 Mid-level Lowering (`revised_codegen/midlevel.py`) ──▶  LLVM IR module
     │
     ▼
  7 Backend (`revised_codegen/backend.py`) ──▶  LLVM object + runtime C + .asm objects
     │
     ▼
  8 GCC Linker                      ──▶  native ELF binary
```

## Stage Details

### 1. Lexer (`lexer.py`)

Tokenizes the source file into a flat `(type, value)` token stream. Handles comments, preprocessor directives, all i++ keywords, operators, and literals.

### 2. Parser (`parser.py`)

Builds an **AST** from the token stream using a recursive-descent parser with full operator precedence. Covers expressions, statements, declarations, functions, structs, for/while/if, and more.

### 3. Structurer (`structurer.py`)

The parser produces a partial AST that records syntax only. The structurer resolves it through a flat caller/callee relationship graph: Caller 0 is the program, Caller/Callee 1 is `main`, and every line is a directed relationship that records its source location and scope context. Line targets use `&&` chains (every point must resolve) and `&` scoped points (`scope & item`). Shared nodes are reused by numeric ID, and the worklist stops expansion at recursive calls, cycles, and runtime boundaries such as external or library calls.

The structurer evaluates `constexpr` and `fexpr` values during structuring and turns them into literals. It rebuilds a clean core output (`CoreProgram`) with resolved runtime call nodes that store the final symbol, signature, and type. Codegen and assembly emission consume only that core output; they do not read the relationship graph. The graph is lookup metadata used during resolution, not a caller/callee hierarchy.

### 4. Simulation Pass

A static analysis pass that performs:

- Constant folding
- Last-use analysis (for `autoremove`)
- Robbery validation

### 5. Highering

The LLVM pipeline lives in `src/revised_codegen/`. `higher.py` resolves `include`, `using`, `expose`, spaces, typedefs, structs, globals, and function declarations into a typed IR module. `imports.py` handles local and PLIB imports. `type_system.py` maps source types to LLVM types.

### 6. Mid-level Lowering

`midlevel.py` lowers the resolved AST into LLVM IR. Strings, arrays, `dynam`, `Alloc`/`Free`, `sizeof`, variadic functions, and inline `asm` blocks are supported. Small runtime helpers live in `runtime.py`.

### 7. Backend

- LLVM emits a native object file from the IR
- GCC compiles the runtime helpers and variadic shims
- NASM assembles each `asm` block into an object file

If `llvmlite` is not installed, the CLI falls back to the legacy C generator in `src/codegen/codegen.py`.

### 8. Linker

GCC links all objects into the final native ELF binary. 🎉

---

## CLI Reference

```bash
python3 src/main.py [options] <file>
```

| Flag              | Description                                   |
| ----------------- | --------------------------------------------- |
| `-t` / `--tokens` | Print lexed tokens and scope graph, then exit |
| `-p` / `--print`  | Print structure graph instead of compiling    |
| `-o PATH`         | Write compiled output to PATH                 |
| `-a` / `--asm`    | Show generated assembly (WIP)                 |
| `-T ARCH` / `--target ARCH` | Target architecture for asm blocks (supported: `x86_64`) |
| `-F FORMAT` / `--format FORMAT` | Object file format (supported: `elf`, Linux x86_64) |
| `-c` / `--compile` | Compile with gcc to executable               |
| `-C` / `--cflags` | Pass extra flags to gcc                       |
| `-i` / `--install` | Install file to PLIBS folder                 |
| `-r` / `--remove` | Remove a .ih file from PLIBS folder        |

### Example

```bash
# Compile a file
python3 src/main.py hello.ix

# Debug tokens and scope graph
python3 src/main.py -t hello.ix

# Print structure graph
python3 src/main.py -p hello.ix

# Compile with gcc and extra flags
python3 src/main.py -c -C "$(sdl2-config --cflags --libs)" graphics.ix

# Install a library
python3 src/main.py -i mylib.ih
```

---

## Target

| Details           | Linux      |
| ----------------- | ---------- |
| Architecture      | x86_64     |
| Platform          | Linux      |
| Output format     | ELF        |
| Backend           | GCC + NASM |
| Compiler language | Python 3   |
