"""Native Linux x86_64 ELF backend for the LLVM mid-level IR pipeline.

The backend turns an LLVM module into an object file with llvmlite's LLVM
target machine, compiles runtime and variadic shim C sources with GCC, and
links everything (including NASM inline assembly objects) into an executable.
"""

import os
import shlex
import shutil
import subprocess
import tempfile

from llvmlite import binding as llvm

TARGET_TRIPLE = "x86_64-unknown-linux-gnu"

_C_TYPE_MAP = {
    "void": "void",
    "char": "char",
    "signed char": "signed char",
    "unsigned char": "unsigned char",
    "short": "short",
    "short int": "short",
    "unsigned short": "unsigned short",
    "unsigned short int": "unsigned short",
    "int": "int",
    "signed": "int",
    "signed int": "int",
    "unsigned": "unsigned int",
    "unsigned int": "unsigned int",
    "long": "long",
    "long int": "long",
    "unsigned long": "unsigned long",
    "unsigned long int": "unsigned long",
    "long long": "long long",
    "long long int": "long long",
    "unsigned long long": "unsigned long long",
    "unsigned long long int": "unsigned long long",
    "float": "float",
    "double": "double",
    "size_t": "unsigned long",
    "string": "char*",
    "va_list": "void*",
}


class BackendError(RuntimeError):
    """Raised when object emission, assembly, or linking fails."""


def _ir_text(ir_module):
    if isinstance(ir_module, str):
        return ir_module
    module = getattr(ir_module, "module", ir_module)
    return str(module)


def _target_machine(triple=None):
    try:
        llvm.initialize_native_target()
        llvm.initialize_native_asmprinter()
        target = llvm.Target.from_triple(triple or TARGET_TRIPLE)
        if triple is None:
            target = llvm.Target.from_default_triple()
        return target.create_target_machine()
    except Exception as exc:  # llvmlite raises RuntimeError for target errors
        raise BackendError(f"cannot create target machine: {exc}") from exc


def emit_object(ir_module, triple=None):
    """Compile an LLVM module to an ELF x86_64 object file and return its bytes."""
    text = _ir_text(ir_module)
    try:
        parsed = llvm.parse_assembly(text)
        parsed.verify()
    except Exception as exc:
        raise BackendError(f"invalid LLVM module: {exc}") from exc
    machine = _target_machine(triple)
    try:
        return machine.emit_object(parsed)
    except Exception as exc:
        raise BackendError(f"object emission failed: {exc}") from exc


def build_object(ir_module, output_path, triple=None):
    """Write the object code for ``ir_module`` to ``output_path``."""
    data = emit_object(ir_module, triple=triple)
    try:
        with open(output_path, "wb") as handle:
            handle.write(data)
    except OSError as exc:
        raise BackendError(f"cannot write object file '{output_path}': {exc}") from exc
    return output_path


def _c_type(type_name):
    normalized = " ".join(str(type_name).split())
    if "*" in normalized or normalized.endswith("]"):
        return "void*"
    if normalized in _C_TYPE_MAP:
        return _C_TYPE_MAP[normalized]
    raise BackendError(f"unsupported variadic parameter type '{type_name}'")


def _variadic_shim(item):
    name = item["name"]
    impl_name = item.get("impl_name", f"{name}_impl")
    ret_type = item.get("ret_type", "int")
    params = list(item.get("params", ()))
    named = [param for param in params if param[0] != "..."]
    if not named:
        raise BackendError(
            f"variadic function '{name}' needs at least one named parameter"
        )
    c_ret = _c_type(ret_type)
    c_named = [(type_name, param_name) for type_name, param_name in named]
    impl_params = ", ".join(f"{_c_type(t)} {n}" for t, n in c_named)
    decl_params = ", ".join(f"{_c_type(t)} {n}" for t, n in c_named)
    call_args = ", ".join(n for _, n in c_named)
    last_name = c_named[-1][1]
    lines = [
        f"extern {c_ret} {impl_name}({impl_params}, va_list);",
        f"{c_ret} {name}({decl_params}, ...) {{",
        "    va_list __hyp_ap;",
        f"    va_start(__hyp_ap, {last_name});",
    ]
    call = f"{impl_name}({call_args}, __hyp_ap)"
    if c_ret == "void":
        lines.append(f"    {call};")
        lines.append("    va_end(__hyp_ap);")
    else:
        lines.append(f"    {c_ret} __hyp_result = {call};")
        lines.append("    va_end(__hyp_ap);")
        lines.append("    return __hyp_result;")
    lines.append("}")
    return "\n".join(lines)


def _safe_flags(extra_flags):
    if not extra_flags:
        return []
    flags = [flag for flag in extra_flags.split() if flag.strip()]
    safe = []
    skip_next = False
    allowed_exact = {"-Wall", "-Wextra", "-Werror", "-pedantic", "-m32", "-m64", "-g"}
    for flag in flags:
        if skip_next:
            skip_next = False
            continue
        if flag == "-o":
            skip_next = True
            continue
        if (
            flag.startswith(("-l", "-L", "-I", "-D", "-Wl,", "-march=", "-mcpu=", "-mtune=", "-std="))
            or flag in allowed_exact
            or flag in ("-O0", "-O1", "-O2", "-O3", "-Os", "-Ofast")
        ):
            safe.append(flag)
    return safe


def build_executable(
    ir_module,
    output_path,
    source_path=None,
    target_arch=None,
    output_format=None,
    cflags=None,
    asm_blocks=(),
    variadic_functions=(),
    runtime_source=None,
):
    """Compile ``ir_module`` and link a native executable at ``output_path``."""
    compiler = os.environ.get("CC", "gcc")
    compiler_cmd = shlex.split(compiler)
    if not compiler_cmd or not shutil.which(compiler_cmd[0]):
        raise BackendError(
            f"{compiler or 'gcc'} not found in PATH. Set CC or install GCC."
        )

    if runtime_source is None:
        try:
            from revised_codegen import runtime
        except ImportError as exc:
            raise BackendError(f"runtime module not available: {exc}") from exc
        runtime_source = runtime.RUNTIME_C

    asm_objects = []
    if asm_blocks:
        try:
            from codegen import assembler
        except ImportError as exc:
            raise BackendError(f"assembler module not available: {exc}") from exc
        try:
            asm_objects = assembler.assemble_asm_blocks(
                list(asm_blocks),
                source_path or output_path,
                target_arch,
                output_format,
            )
        except Exception as exc:
            raise BackendError(f"inline assembly failed: {exc}") from exc

    with tempfile.TemporaryDirectory(prefix="hyp-backend-") as tmp:
        object_path = os.path.join(tmp, "main.o")
        build_object(ir_module, object_path)

        runtime_path = os.path.join(tmp, "runtime.c")
        with open(runtime_path, "w", encoding="utf-8") as handle:
            handle.write(runtime_source)

        sources = [runtime_path]
        shims = [_variadic_shim(item) for item in variadic_functions]
        if shims:
            shim_path = os.path.join(tmp, "variadic_shims.c")
            with open(shim_path, "w", encoding="utf-8") as handle:
                handle.write("#include <stdarg.h>\n\n")
                handle.write("\n\n".join(shims))
                handle.write("\n")
            sources.append(shim_path)

        cmd = (
            compiler_cmd
            + [object_path]
            + [path for path in sources]
            + list(asm_objects)
            + ["-o", output_path]
            + _safe_flags(cflags)
        )
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as exc:
            raise BackendError(f"cannot run {compiler_cmd[0]}: {exc}") from exc
        if result.returncode != 0:
            raise BackendError(f"{compiler_cmd[0]} failed: {result.stderr}")

    return output_path
