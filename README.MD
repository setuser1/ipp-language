# The Iodine Compiler

<p align="center">
  <img src="assets/logo.png" alt="i++ Logo"/>
</p>

## What is i++?

j++ is the compiler for **i++ (i++)** — a new systems programming language born out of frustration with C's lack of features and C++'s overwhelming complexity.

i++ compiles through an **LLVM IR** pipeline to native **Linux ELF x86_64** binaries. It uses **GCC and NASM** for linking and inline assembly, and keeps a legacy C generator as a fallback. It's C-compatible, kinda modern? And designed to be learnable.

> _The future of C and the end of C++_

---

## Supported Architectures

The i++ compiler and standard library support multiple architectures:

| Architecture | Platform | Format   | Status  |
| ------------ | -------- | -------- | ------- |
| **x86_64**   | Linux    | ELF64    | Partial |

---

### Standard Library (iodine) Architecture Support

- **printd.ih** — Type-aware printing for Linux x86_64
- **string.ih** — String operations (strcmp, strcpy, strcat, etc.) with an x86_64 implementation
- **streamer.ih** — File I/O and syscall wrappers for Linux x86_64
- **Syscalls** — All syscalls use the Linux x86_64 ABI (`mov rax, N; syscall`)

---

## Install Guide

1. Make sure you have **Linux** and **Python 3.14+**
2. Clone the repo and `cd` into it
3. Run `make full-install`

```bash
git clone https://github.com/setuser1/ipp-language
cd ipp-language/
make full-install
```

### Using Apple's `container` CLI on macOS (host tooling for Linux x86_64)

Apple Silicon macOS can host the Linux x86_64 container workflow. These targets build and run the compiler inside a `linux/amd64` container; macOS is not a supported compilation target. The `container` tool is optimized for Apple Silicon and provides native virtualization.

#### Installation

Install the `container` CLI by downloading the latest signed installer package from the [GitHub release page](https://github.com/apple/container/releases). After installation, start the system service:

```bash
container system start
```

#### Building the Compiler

Use `make container-build` to build the compiler using Apple's `container` CLI:

```bash
make container-build
```

This will create `jpp-container` in the `dist/` directory.

#### Running the Compiler

Use `make container-run` to run the compiler inside the container:

```bash
make container-run test/baseline.ix
```

Or inspect a specific example:

```bash
make container-run test/baseline.ix -p
```

#### Linting

Use `make container-lint` to run linting checks inside the container:

```bash
make container-lint
```

#### Local Compiler Suite

Run `make test` to compile eleven focused compiler cases locally. The suite is not run by GitHub Actions.

---

## Documentation

Full language and compiler documentation lives in the [`docs/`](docs/) folder.

Detailed online documentation is available at:
<https://hypotenuse.mintlify.app>

---

## Contributing

See [`contributing.md`](contributing.md) to get involved!
