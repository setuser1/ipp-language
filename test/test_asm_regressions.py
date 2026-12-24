import unittest

import assembler
import nasmgen
import parser as p
from assembler import _expand_write_call as assembler_write_call
from lexer import Lexer
from nasmgen import _expand_write_call as nasmgen_write_call


def parse_source(source: str):
    tokens = Lexer(source).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    return p.Parser(tokens).parse_program()


class WriteSyscallTests(unittest.TestCase):
    def test_x86_write_uses_syscall(self):
        for expand in (assembler_write_call, nasmgen_write_call):
            with self.subTest(module=expand.__module__):
                self.assertEqual(expand("bl _write"), ["mov rax, 1", "syscall"])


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
        self.assertEqual(nasmgen.get_asm_config("x86_64_linux"), (False, "elf64"))

    def test_backend_rejects_arm_and_macho(self):
        for config in (assembler.get_asm_config, nasmgen.get_asm_config):
            with self.subTest(module=config.__module__):
                with self.assertRaises(ValueError):
                    config("arm64_linux")
                with self.assertRaises(ValueError):
                    config("arm64_macho")

    def test_assembler_rejects_unsupported_cli_values(self):
        with self.assertRaises(ValueError):
            assembler.get_asm_config(None, target_arch="arm64")
        with self.assertRaises(ValueError):
            assembler.get_asm_config(None, output_format="macho")


def _preprocess_source(source):
    import os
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
