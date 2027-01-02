"""Assembly generation, NASM assembly, and linking for i++ (Linux x86_64 ELF only)."""

import os
import re
import shlex
import shutil
import subprocess
from typing import List, Optional, Tuple

X86_INT_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]
X86_FLOAT_REGS = ["xmm0", "xmm1", "xmm2", "xmm3", "xmm4", "xmm5", "xmm6", "xmm7"]

SUPPORTED_TARGET_ARCH = "x86_64"
SUPPORTED_OUTPUT_FORMAT = "elf"


def _validate_syntax_support(syntax: str) -> None:
    """Reject asm syntax values that do not target Linux x86_64 ELF."""
    syntax_lower = syntax.lower()
    if "arm64" in syntax_lower or "macho" in syntax_lower or "x86_64" not in syntax_lower:
        raise ValueError(
            f"unsupported asm syntax '{syntax}'; only Linux x86_64 ELF syntax is supported"
        )


def get_asm_config(
    asm_block_syntax: Optional[str] = None,
    target_arch: Optional[str] = None,
    output_format: Optional[str] = None,
) -> Tuple[bool, str]:
    """Return assembly configuration for Linux x86_64 ELF.

    The first tuple item is kept for callers that still unpack an
    architecture flag; it is always False (not ARM64).
    """
    if target_arch not in (None, SUPPORTED_TARGET_ARCH):
        raise ValueError(
            f"unsupported target architecture '{target_arch}'; expected '{SUPPORTED_TARGET_ARCH}'"
        )
    if output_format not in (None, SUPPORTED_OUTPUT_FORMAT):
        raise ValueError(
            f"unsupported object format '{output_format}'; expected '{SUPPORTED_OUTPUT_FORMAT}'"
        )
    if asm_block_syntax:
        _validate_syntax_support(asm_block_syntax)

    return False, "elf64"


def _normalize_directive_to_nasm(directive: str) -> str:
    """Convert GAS-style directives to NASM syntax.

    Converts:
        .section .text -> section .text
        .section .data -> section .data
        Other directives are returned as-is
    """
    directive = directive.strip()
    if directive.startswith(".section "):
        return directive[1:]
    return directive


def _expand_write_call(instr: str) -> List[str]:
    """Replace _write calls with pure syscalls."""
    stripped = instr.strip()
    if "bl" in stripped.lower() and "_write" in stripped:
        return ["mov rax, 1", "syscall"]
    return [instr]


def _expand_len_instruction(instr: str, label_suffix: str = "") -> List[str]:
    """Expand len() into inline assembly.

    Args:
        instr: The instruction string to process
        label_suffix: Optional suffix for labels to make them unique
    """
    match = re.match(r"^\s*mov\s+([^,]+),\s*len\(([^)]+)\)\s*$", instr)
    if not match:
        return [instr]

    dest = match.group(1).strip()
    src = match.group(2).strip()

    if label_suffix:
        loop_label = f".hyp_len_loop_{label_suffix}"
        done_label = f".hyp_len_done_{label_suffix}"
    else:
        loop_label = ".hyp_len_loop"
        done_label = ".hyp_len_done"

    return [
        f"mov r10, {src}",
        f"xor {dest}, {dest}",
        f"{loop_label}:",
        f"cmp byte [r10 + {dest}], 0",
        f"je {done_label}",
        f"inc {dest}",
        f"jmp {loop_label}",
        f"{done_label}:",
    ]


def _split_binary_expr(expr: str):
    parts = expr.split()
    if len(parts) == 3 and parts[1] in ("+", "-", "*", "/", "%"):
        return parts[0], parts[1], parts[2]
    return None


def _emit_integer_expr_x86(f, expr: str, dst: str):
    binary = _split_binary_expr(expr)
    if not binary:
        f.write(f"    mov {dst}, {expr}\n")
        return
    left, op, right = binary
    f.write(f"    mov {dst}, {left}\n")
    if op == "+":
        f.write(f"    add {dst}, {right}\n")
    elif op == "-":
        f.write(f"    sub {dst}, {right}\n")
    elif op == "*":
        f.write(f"    imul {dst}, {right}\n")
    elif op in ("/", "%"):
        f.write("    cqo\n")
        f.write(f"    mov r10, {right}\n")
        f.write("    idiv r10\n")
        if op == "%":
            f.write(f"    mov {dst}, rdx\n")


def _emit_return_expr(f, return_expr, ret_type):
    """Emit instructions that place a simple return expression in the ABI register."""
    if return_expr is None or return_expr == "":
        return
    if ret_type in ("float", "double"):
        f.write(f"    movq xmm0, {return_expr}\n")
        return
    _emit_integer_expr_x86(f, return_expr, "rax")


def _build_param_map(params: List[tuple]) -> dict:
    """Map parameters to x86_64 stack slots saved from ABI registers."""
    param_map = {}
    offset = 8
    for _, param_name in params:
        param_map[param_name] = f"[rbp-{offset}]"
        offset += 8
    return param_map


def _process_instructions(instructions: List[str], param_map: dict) -> List[str]:
    """Process instructions, replacing parameter names with stack slots."""
    updated = []
    for instr in instructions:
        if instr.strip().endswith(":"):
            updated.append(instr)
            continue
        mnemonic_match = re.match(r"^(\s*[A-Za-z_.][A-Za-z0-9_.]*\b)(.*)$", instr)
        if mnemonic_match:
            prefix = mnemonic_match.group(1)
            result = mnemonic_match.group(2)
        else:
            prefix = ""
            result = instr
        for param_name, addr in param_map.items():
            pattern = r"\b" + re.escape(param_name) + r"\b"
            result = re.sub(pattern, addr, result)
        updated.append(prefix + result)
    return updated


def _build_data_lines(asm_block):
    """Build data declarations for asm variables."""
    lines = []
    for var_info in asm_block.variables:
        name = var_info["name"]
        lines.append(f"global {name}")
        data_decl = var_info.get("asm_line", "")
        if data_decl:
            if data_decl.startswith(f"{name}:"):
                data_decl = f"{name}:{data_decl[len(name) + 1 :]}"
            lines.append(data_decl)
    return lines


def _write_nasm_file(asm_block, output_path: str, len_label_counter: int = 0) -> int:
    """Write one NASM .s file for an asm block and return the next len label id."""
    directives = []
    instructions = []
    for line in asm_block.lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("syntax"):
            continue
        if stripped.endswith(":"):
            instructions.append(stripped)
        elif stripped.startswith("section ") or stripped.startswith("."):
            directives.append(stripped)
        else:
            instructions.append(stripped)

    param_map = _build_param_map(asm_block.params)
    updated_instructions = _process_instructions(instructions, param_map)

    def expand_len_instruction(instr):
        nonlocal len_label_counter
        expanded = _expand_len_instruction(instr, str(len_label_counter))
        if expanded != [instr]:
            len_label_counter += 1
        return expanded

    final_instructions = []
    for instr in updated_instructions:
        for expanded in _expand_write_call(instr):
            final_instructions.extend(expand_len_instruction(expanded))

    data_lines = _build_data_lines(asm_block)
    with open(output_path, "w") as f:
        f.write("; Generated by Hypotenuse Compiler\n")
        if data_lines:
            has_data_section = any(".data" in directive for directive in directives)
            if not has_data_section:
                f.write("section .data\n")
            for data_line in data_lines:
                f.write(f"{data_line}\n")
        for directive in directives:
            if ".data" not in directive:
                normalized = _normalize_directive_to_nasm(directive)
                f.write(f"{normalized}\n")
        has_text_section = any(
            ".text" in directive or ".section" in directive
            for directive in directives
        )
        if not has_text_section:
            f.write("section .text\n")

        if asm_block.is_function and asm_block.name:
            global_name = asm_block.name
            f.write(f"global {global_name}\n")
            f.write(f"{global_name}:\n")
            f.write("    push rbp\n")
            f.write("    mov rbp, rsp\n")
            if asm_block.params:
                stack_bytes = ((len(asm_block.params) * 8 + 15) // 16) * 16
                f.write(f"    sub rsp, {stack_bytes}\n")
                int_idx = 0
                float_idx = 0
                for param_type, param_name in asm_block.params:
                    if param_type in ("float", "double"):
                        if float_idx < len(X86_FLOAT_REGS):
                            reg = X86_FLOAT_REGS[float_idx]
                            slot = param_map[param_name]
                            f.write(f"    movsd {slot}, {reg}\n")
                        float_idx += 1
                    else:
                        if int_idx < len(X86_INT_REGS):
                            reg = X86_INT_REGS[int_idx]
                            slot = param_map[param_name]
                            f.write(f"    mov {slot}, {reg}\n")
                        int_idx += 1
            for instr in final_instructions:
                if instr.strip().lower() == "ret":
                    continue
                f.write(f"    {instr}\n")
            _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)
            if asm_block.params:
                f.write("    mov rsp, rbp\n")
            f.write("    pop rbp\n")
            f.write("    ret\n")
        else:
            for instr in final_instructions:
                f.write(f"{instr}\n")
            if asm_block.return_expr is not None:
                _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)
                f.write("    ret\n")
    return len_label_counter


def generate_nasm_file(asm_block, output_path: str, format_str: str = "elf64"):
    """Generate a NASM-compatible .s file from an AsmBlock node.

    Args:
        asm_block: AsmBlock AST node
        output_path: Path to write the .s file
        format_str: Object format (only 'elf64' is supported)
    """
    if format_str not in (None, "elf64"):
        raise ValueError(
            f"unsupported object format '{format_str}'; expected 'elf64'"
        )
    _write_nasm_file(asm_block, output_path)


def emit_nasm_file(asm_block, output_path: str, syntax: str) -> str:
    """Emit a NASM-compatible .s file from an AsmBlock node.

    Args:
        asm_block: AsmBlock AST node from parser
        output_path: Path to write the .s file
        syntax: Optional syntax override (e.g., "x86_64_elf")

    Returns:
        The output_path that was written to
    """
    _, format_str = get_asm_config(syntax)
    generate_nasm_file(asm_block, output_path, format_str)
    return output_path


def _require_nasm() -> None:
    """Raise a clear error when NASM is not installed."""
    if not shutil.which("nasm"):
        raise RuntimeError(
            "nasm not found in PATH. Install NASM to use inline assembly."
        )


def assemble_with_nasm(asm_path: str, obj_path: str, format_str: str = "elf64") -> str:
    """Assemble a .s file with NASM.

    Args:
        asm_path: Path to the .s file
        obj_path: Optional output path for .o file (defaults to same dir with .o extension)
        format_str: Object format (only 'elf64' is supported)

    Returns:
        Path to the generated object file

    Raises:
        RuntimeError: If NASM is not found or assembly fails
    """
    _require_nasm()

    if obj_path is None:
        base, _ = os.path.splitext(asm_path)
        obj_path = base + ".o"

    if format_str is None:
        _, format_str = get_asm_config(None)
    elif format_str != "elf64":
        raise ValueError(f"unsupported object format '{format_str}'; expected 'elf64'")

    result = subprocess.run(
        ["nasm", "-f", format_str, asm_path, "-o", obj_path],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(f"NASM assembly failed: {result.stderr}")

    return obj_path


def emit_and_assemble(asm_block, output_path: str, syntax: str) -> str:
    """Generate and assemble an asm block in one step.

    Args:
        asm_block: AsmBlock AST node from parser
        output_path: Path to write the .s file
        syntax: Optional syntax override (e.g., "x86_64_elf")

    Returns:
        Path to the generated object file
    """
    emit_nasm_file(asm_block, output_path, syntax)
    _, format_str = get_asm_config(syntax)
    obj_path = output_path.replace(".s", ".o")
    return assemble_with_nasm(output_path, obj_path, format_str)


def assemble_asm_blocks(asm_blocks, source_path, target_arch=None, output_format=None):
    """Generate .asm files from asm blocks and assemble with NASM.

    Args:
        asm_blocks: List of AsmBlock nodes
        source_path: Path to source file
        target_arch: Optional target architecture; only 'x86_64' is supported.
        output_format: Optional object file format; only 'elf' is supported.
    """
    if target_arch not in (None, SUPPORTED_TARGET_ARCH):
        raise ValueError(
            f"unsupported target architecture '{target_arch}'; expected '{SUPPORTED_TARGET_ARCH}'"
        )
    if output_format not in (None, SUPPORTED_OUTPUT_FORMAT):
        raise ValueError(
            f"unsupported object format '{output_format}'; expected '{SUPPORTED_OUTPUT_FORMAT}'"
        )

    if not asm_blocks:
        return []

    base_dir = os.path.dirname(source_path) or "."
    object_files = []
    len_label_counter = 0
    emitted_asm_stems = set()

    for asm_index, asm_block in enumerate(asm_blocks):
        get_asm_config(asm_block.syntax, target_arch, output_format)

        asm_stem = asm_block.name if asm_block.name else f"asm_block_{asm_index}"
        if asm_stem in emitted_asm_stems:
            continue
        emitted_asm_stems.add(asm_stem)
        asm_path = os.path.join(base_dir, f"{asm_stem}.s")
        obj_path = os.path.join(base_dir, f"{asm_stem}.o")

        _require_nasm()
        len_label_counter = _write_nasm_file(
            asm_block, asm_path, len_label_counter
        )
        assemble_with_nasm(asm_path, obj_path, "elf64")
        object_files.append(obj_path)

    return object_files


def compile_with_gcc(c_path, output_path=None, extra_flags=None, asm_objects=None):
    """Compile C file to executable with gcc or the compiler named by CC."""
    compiler = os.environ.get("CC", "gcc")
    compiler_cmd = shlex.split(compiler)
    if not compiler_cmd:
        raise RuntimeError(
            "C compiler command is empty. Set CC or install GCC to use --compile."
        )

    if not shutil.which(compiler_cmd[0]):
        raise RuntimeError(
            f"{compiler_cmd[0]} not found in PATH. Set CC or install GCC to use --compile."
        )

    if output_path is None:
        output_path = os.path.splitext(c_path)[0]
    # else: output_path is already set correctly, no need for reassignment

    cmd = compiler_cmd + [c_path, "-o", output_path]
    # Add asm object files
    if asm_objects:
        cmd.extend(asm_objects)
    # Basic validation for extra_flags to prevent obvious injection attempts
    if extra_flags:
        # Split and filter out any empty strings or potentially dangerous flags
        flags = [flag for flag in extra_flags.split() if flag.strip()]
        # Additional safety: reject flags that try to change output file or perform dangerous operations
        safe_flags = []
        skip_next = False
        for i, flag in enumerate(flags):
            if skip_next:
                skip_next = False
                continue
            # Skip -o and its argument as we control the output file
            if flag == "-o":
                skip_next = True  # Skip the next argument (output file)
                continue
            # Allow library/include/linker flags
            if (
                flag.startswith("-l")
                or flag.startswith("-L")
                or flag.startswith("-I")
                or flag.startswith("-D")
            ):
                safe_flags.append(flag)
            # Allow linker flags
            elif flag.startswith("-Wl,"):
                safe_flags.append(flag)
            # Allow common warning/optimization/debug flags
            elif (
                flag in ["-Wall", "-Wextra", "-Werror", "-pedantic"]
                or flag in ["-m32", "-m64"]
                or flag.startswith("-march=")
                or flag.startswith("-mcpu=")
                or flag.startswith("-mtune=")
                or flag.startswith("-std=")
                or flag in ["-O0", "-O1", "-O2", "-O3", "-Os", "-Ofast"]
                or flag == "-g"
            ):
                safe_flags.append(flag)
            # Ignore other flags for safety

        cmd.extend(safe_flags)

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        raise RuntimeError(f"{compiler_cmd[0]} failed: {result.stderr}")

    return output_path


def print_asm_block(asm_block):
    """Print an asm block in a readable format."""
    # Simple print of the block structure
    print(f"  asm block: {asm_block.name or '<anonymous>'}")
    print(f"    syntax: {asm_block.syntax or '<none>'}")
    print(f"    params: {[(t, n) for t, n in asm_block.params]}")
    print(f"    return type: {asm_block.ret_type}")
    if asm_block.variables:
        print(f"    variables: {[v['name'] for v in asm_block.variables]}")
