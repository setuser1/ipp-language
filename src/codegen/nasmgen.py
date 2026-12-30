"""NASM code generation for inline assembly blocks (Linux x86_64 ELF only)."""

import os
import re
import subprocess
from typing import List

from assembler import (
    X86_FLOAT_REGS,
    X86_INT_REGS,
    _emit_return_expr,
    _expand_write_call as _assembler_expand_write_call,
    _normalize_directive_to_nasm,
    _process_instructions,
    get_asm_config,
)


def _expand_len_instruction(instr: str, label_suffix: str = "") -> List[str]:
    """Expand len() into inline assembly.

    Args:
        instr: The instruction string to process
        label_suffix: Optional suffix for labels to make them unique
    """
    match = re.match(r"^\s*mov\s+([^,]+),\s*len\(([^)]+)\)\s*$", instr)
    if not match:
        return [instr]
    dst = match.group(1).strip()
    src = match.group(2).strip()

    return [
        f"mov rcx, {src}",
        f"mov {dst}, rcx",
        "xor rax, rax",
        f".{label_suffix if label_suffix else ''}hyp_len_loop:",
        "cmp byte [rcx], 0",
        f"je .{label_suffix if label_suffix else ''}hyp_len_done",
        "inc rcx",
        f"jmp .{label_suffix if label_suffix else ''}hyp_len_loop",
        f".{label_suffix if label_suffix else ''}hyp_len_done:",
        f"sub rcx, {src}",
        f"mov {dst}, rcx",
    ]


def _expand_write_call(instr: str) -> List[str]:
    """Replace _write calls with pure syscalls."""
    return _assembler_expand_write_call(instr)


def _build_param_map(params: List[tuple]) -> dict:
    """Map parameters to x86_64 stack slots saved from ABI registers."""
    param_map = {}
    offset = 8
    for _, param_name in params:
        param_map[param_name] = f"[rbp-{offset}]"
        offset += 8
    return param_map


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
    _generate_x86_asm(asm_block, output_path)


def _generate_x86_asm(asm_block, output_path: str):
    """Generate x86_64 NASM assembly."""
    directives = []
    instructions = []

    for line in asm_block.lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("syntax"):
            continue
        # Labels end with : and are not directives
        if stripped.endswith(":"):
            instructions.append(stripped)
        elif (
            "section" in stripped
            or stripped.startswith(".")
            or stripped.startswith("global")
        ):
            directives.append(stripped)
        else:
            instructions.append(stripped)

    param_map = _build_param_map(asm_block.params)
    updated_instructions = _process_instructions(instructions, param_map)

    data_lines = _build_data_section(asm_block.variables)
    with open(output_path, "w") as f:
        if data_lines:
            f.write("section .data\n")
            for dl in data_lines:
                f.write(f"{dl}\n")
            f.write("\n")

        has_text_section = any(".text" in d or "section" in d for d in directives)
        if not has_text_section:
            f.write("section .text\n")

        for d in directives:
            if ".data" not in d.lower():
                normalized = _normalize_directive_to_nasm(d)
                f.write(f"{normalized}\n")

        if asm_block.is_function and asm_block.name:
            global_name = asm_block.name
            f.write(f"global {global_name}\n")
            f.write(f"{global_name}:\n")

            f.write("    push rbp\n")
            f.write("    mov rbp, rsp\n")

            # Save parameters from ABI registers to their stack slots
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

            for instr in updated_instructions:
                instr_lower = instr.strip().lower()
                if instr_lower == "ret":
                    continue
                f.write(f"    {instr}\n")

            _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)

            f.write("    pop rbp\n")
            f.write("    ret\n")
        else:
            for instr in updated_instructions:
                f.write(f"{instr}\n")
            if asm_block.return_expr is not None:
                _emit_return_expr(f, asm_block.return_expr, asm_block.ret_type)
                f.write("    ret\n")


def _build_data_section(variables: List[dict]) -> List[str]:
    """Build data section lines for variables."""
    lines = []
    if not variables:
        return lines

    for var_info in variables:
        name = var_info["name"]
        var_type = var_info["type"]
        array_size = var_info.get("size")
        initializer = var_info.get("initializer")

        lines.append(f"global {name}")
        lines.append(f"{name}:")

        type_to_nasm = {
            "string": "db",
            "char": "db",
            "short": "dw",
            "int": "dd",
            "long": "dd",
            "float": "dd",
            "double": "dq",
        }
        nasm_directive = type_to_nasm.get(var_type, "dd")
        if array_size:
            lines.append(f"    times {array_size} {nasm_directive} {initializer or 0}")
        else:
            lines.append(f"    {nasm_directive} {initializer or 0}")

        lines.append("")

    return lines[:-1] if lines else lines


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
    import shutil

    if not shutil.which("nasm"):
        raise RuntimeError("nasm not found in PATH. Install NASM to use inline assembly.")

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


def print_asm_block(asm_block):
    """Print an asm block in a readable format."""
    # Simple print of the block structure
    print(f"  asm block: {asm_block.name or '<anonymous>'}")
    print(f"    syntax: {asm_block.syntax or '<none>'}")
    print(f"    params: {[(t, n) for t, n in asm_block.params]}")
    print(f"    return type: {asm_block.ret_type}")
    if asm_block.variables:
        print(f"    variables: {[v['name'] for v in asm_block.variables]}")
