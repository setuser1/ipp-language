"""Assembly and linking for i++ compiler (Linux x86_64 ELF only)."""

import os
import re
import shlex
import shutil
import subprocess
from typing import List, Optional, Tuple

X86_INT_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]
X86_FLOAT_REGS = ["xmm0", "xmm1", "xmm2", "xmm3", "xmm4", "xmm5", "xmm6", "xmm7"]

SYS_WRITE_X86 = 1
SYS_READ_X86 = 0
SYS_OPEN_X86 = 2
SYS_CLOSE_X86 = 3
SYS_EXIT_X86 = 60

SUPPORTED_TARGET_ARCH = "x86_64"
SUPPORTED_OUTPUT_FORMAT = "elf"


def emit_syscall(syscall_num: int, args: Optional[List[str]] = None) -> List[str]:
    """Emit a Linux x86_64 syscall instruction sequence."""
    if args is None:
        args = []

    lines = [f"mov rax, {syscall_num}"]
    for i, arg in enumerate(args[:6]):
        reg = X86_INT_REGS[i]
        lines.append(f"mov {reg}, {arg}")
    lines.append("syscall")
    return lines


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


def _build_param_map(params: List[Tuple[str, str]]) -> dict:
    """Build parameter to register mapping for the x86_64 System V ABI."""
    param_map = {}
    int_idx = 0
    float_idx = 0
    offset = 8

    for param_type, param_name in params:
        if param_type in ("float", "double"):
            if float_idx < len(X86_FLOAT_REGS):
                param_map[param_name] = X86_FLOAT_REGS[float_idx]
                float_idx += 1
            else:
                param_map[param_name] = f"[rbp-{offset}]"
                offset += 8
        else:
            if int_idx < len(X86_INT_REGS):
                param_map[param_name] = X86_INT_REGS[int_idx]
                int_idx += 1
            else:
                param_map[param_name] = f"[rbp-{offset}]"
                offset += 8

    return param_map


def _process_instructions(instructions: List[str], param_map: dict) -> List[str]:
    """Process instructions, replacing parameter names with registers."""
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

    def expand_len_instruction(instr):
        """Expand `mov <reg>, len(<ptr>)` into inline assembly."""
        nonlocal len_label_counter
        label_id = len_label_counter
        len_label_counter += 1
        return _expand_len_instruction(instr, str(label_id))

    def build_data_lines(asm_block):
        """Build data declarations for asm variables."""
        lines = []

        for var_info in asm_block.variables:
            name = var_info["name"]
            symbol_name = name
            lines.append(f"global {symbol_name}")
            data_decl = var_info.get("asm_line", "")
            if data_decl:
                if data_decl.startswith(f"{name}:"):
                    data_decl = f"{symbol_name}:{data_decl[len(name) + 1 :]}"
                lines.append(data_decl)

        return lines

    for asm_index, asm_block in enumerate(asm_blocks):
        get_asm_config(asm_block.syntax, target_arch, output_format)
        asm_format = "elf64"

        asm_stem = asm_block.name if asm_block.name else f"asm_block_{asm_index}"
        if asm_stem in emitted_asm_stems:
            continue
        emitted_asm_stems.add(asm_stem)
        asm_path = os.path.join(base_dir, f"{asm_stem}.s")
        obj_path = os.path.join(base_dir, f"{asm_stem}.o")

        if not shutil.which("nasm"):
            raise RuntimeError(
                "nasm not found in PATH. Install NASM to use inline assembly."
            )

        # Collect directives and instructions
        directives = []
        instructions = []
        for line in asm_block.lines:
            stripped = line.strip()
            # Skip syntax declaration and empty lines
            if not stripped or stripped.startswith("syntax"):
                continue
            # Labels end with : and are not directives
            if stripped.endswith(":"):
                instructions.append(stripped)
            elif stripped.startswith("section ") or stripped.startswith("."):
                directives.append(stripped)
            else:
                instructions.append(stripped)

        param_map = _build_param_map(asm_block.params)
        updated_instructions = _process_instructions(instructions, param_map)

        # Expand _write calls and len() instructions
        final_instructions = []
        for instr in updated_instructions:
            for expanded in _expand_write_call(instr):
                final_instructions.extend(expand_len_instruction(expanded))
        updated_instructions = final_instructions

        # Generate .asm file
        with open(asm_path, "w") as f:
            f.write("; Generated by Hypotenuse Compiler\n")
            # Write data section variables first if any
            data_lines = build_data_lines(asm_block)
            if data_lines:
                # Check if there's already a .data section in directives
                has_data_section = any(".data" in d for d in directives)
                if not has_data_section:
                    f.write("section .data\n")
                for data_line in data_lines:
                    f.write(f"{data_line}\n")
            # Write section directives (skip data, we already handled it)
            for directive in directives:
                if ".data" not in directive:
                    normalized = _normalize_directive_to_nasm(directive)
                    f.write(f"{normalized}\n")
            # Ensure we have a text section
            has_text_section = any(
                ".text" in d or ".section" in d for d in directives
            )
            if not has_text_section:
                f.write("section .text\n")
            if asm_block.is_function:
                # Global declaration and function label
                global_name = asm_block.name
                f.write(f"global {global_name}\n")
                f.write(f"{global_name}:\n")
                # Add prologue
                f.write("    push rbp\n")
                f.write("    mov rbp, rsp\n")
                # Save float registers that will be used (if any float params)
                for param_type, param_name in asm_block.params:
                    if param_type in ("float", "double"):
                        # Get the register for this param
                        reg = param_map.get(param_name, "")
                        if reg.startswith("xmm"):
                            f.write("    sub rsp, 8\n")
                            f.write(f"    movsd [rsp], {reg}\n")
                # Write instructions (skip user's ret, we add our own)
                for instr in updated_instructions:
                    instr_lower = instr.strip().lower()
                    if instr_lower == "ret":
                        continue  # Skip user's ret, we add our own
                    f.write(f"    {instr}\n")
                _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)
                # Epilogue (always needed)
                f.write("    pop rbp\n")
                f.write("    ret\n")
            else:
                for instr in updated_instructions:
                    f.write(f"{instr}\n")
                if asm_block.return_expr is not None:
                    _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)
                    f.write("    ret\n")

        # Assemble with NASM
        result = subprocess.run(
            ["nasm", "-f", asm_format, asm_path, "-o", obj_path],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"nasm failed: {result.stderr}")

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
