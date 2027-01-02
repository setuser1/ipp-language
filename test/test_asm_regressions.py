import os
import subprocess
import tempfile
import unittest
from unittest import mock

from codegen import assembler
import parser as p
from lexer import Lexer


def parse_source(source: str):
    tokens = Lexer(source).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    return p.Parser(tokens).parse_program()


class WriteSyscallTests(unittest.TestCase):
    def test_x86_write_uses_syscall(self):
        self.assertEqual(
            assembler._expand_write_call("bl _write"),
            ["mov rax, 1", "syscall"],
        )


class AsmSyntaxValidationTests(unittest.TestCase):
    def test_macho_syntax_is_rejected_with_replacement(self):
        source = """asm int f() {
    syntax arm64_macho
    section .text
    mov x0, #1
    return
}
"""
        with self.assertRaises(SyntaxError) as context:
            parse_source(source)
        message = str(context.exception)
        self.assertIn("unsupported syntax arm64_macho", message)
        self.assertIn("syntax x86_64_linux", message)

    def test_arm64_linux_syntax_is_rejected(self):
        source = """asm int f() {
    syntax arm64_linux
    section .text
    mov x0, #1
    return
}
"""
        with self.assertRaises(SyntaxError) as context:
            parse_source(source)
        message = str(context.exception)
        self.assertIn("unsupported syntax arm64_linux", message)
        self.assertIn("syntax x86_64_linux", message)

    def test_x86_64_linux_syntax_is_accepted(self):
        source = """asm int f() {
    syntax x86_64_linux
    section .text
    mov rax, 1
    return
}
"""
        parse_source(source)


class BackendConfigTests(unittest.TestCase):
    def test_backend_targets_x86_64_elf(self):
        self.assertEqual(assembler.get_asm_config("x86_64_linux"), (False, "elf64"))

    def test_backend_rejects_arm_and_macho(self):
        for syntax in ("arm64_linux", "arm64_macho"):
            with self.subTest(syntax=syntax):
                with self.assertRaises(ValueError):
                    assembler.get_asm_config(syntax)

    def test_assembler_rejects_unsupported_cli_values(self):
        with self.assertRaises(ValueError):
            assembler.get_asm_config(None, target_arch="arm64")
        with self.assertRaises(ValueError):
            assembler.get_asm_config(None, output_format="macho")


class MergedNasmGenerationTests(unittest.TestCase):
    def test_assemble_asm_blocks_emits_safe_parameter_and_len_code(self):
        source = """asm void print(string text) {
    syntax x86_64_linux
    section .text
    mov rax, 1
    mov rdi, 1
    mov rsi, text
    mov rdx, len(text)
    syscall
}

int main() {
    return 0;
}
"""
        program = parse_source(source)
        asm_blocks = [
            declaration
            for declaration in program.declarations
            if isinstance(declaration, p.AsmBlock)
        ]
        self.assertEqual(len(asm_blocks), 1)
        with tempfile.TemporaryDirectory() as tmp:
            source_path = os.path.join(tmp, "inline_asm.ix")
            fake_result = subprocess.CompletedProcess(["nasm"], 0, "", "")
            with mock.patch.object(
                assembler.shutil, "which", return_value="/usr/bin/nasm"
            ), mock.patch.object(
                assembler.subprocess, "run", return_value=fake_result
            ) as run:
                objects = assembler.assemble_asm_blocks([asm_blocks[0]], source_path)
            self.assertEqual(objects, [os.path.join(tmp, "print.o")])
            run.assert_called_once()
            generated_path = os.path.join(tmp, "print.s")
            with open(generated_path, "r", encoding="utf-8") as handle:
                generated = handle.read()
        self.assertIn("section .text", generated)
        self.assertIn("global print", generated)
        self.assertIn("print:", generated)
        self.assertIn("sub rsp, 16", generated)
        self.assertIn("mov [rbp-8], rdi", generated)
        self.assertIn("mov rsi, [rbp-8]", generated)
        self.assertIn("mov r10, [rbp-8]", generated)
        self.assertIn("je .hyp_len_done_0", generated)
        self.assertIn("    ret", generated)


def _preprocess_source(source):
    import sys

    src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    codegen_dir = os.path.join(src_dir, "codegen")
    saved_path = list(sys.path)
    sys.path[:] = [src_dir] + [
        entry for entry in saved_path if os.path.abspath(entry) != codegen_dir
    ]
    try:
        import main as compiler_main

        return compiler_main.preprocess_source(source)
    finally:
        sys.path[:] = saved_path


class PreprocessorTests(unittest.TestCase):
    def test_generic_directives_and_x86_64_macro(self):
        source = """#define FEATURE 1
#ifdef FEATURE
int enabled = 1;
#else
int disabled = 1;
#endif
#if defined(__x86_64__)
int is_x86_64 = 1;
#else
int not_x86_64 = 1;
#endif
#ifdef __ARM64__
int is_arm64 = 1;
#endif
#ifdef __aarch64__
int is_aarch64 = 1;
#endif
"""
        output = _preprocess_source(source)
        self.assertIn("int enabled = 1;", output)
        self.assertNotIn("int disabled = 1;", output)
        self.assertIn("int is_x86_64 = 1;", output)
        self.assertNotIn("int not_x86_64 = 1;", output)
        self.assertNotIn("int is_arm64 = 1;", output)
        self.assertNotIn("int is_aarch64 = 1;", output)


if __name__ == "__main__":
    unittest.main()
