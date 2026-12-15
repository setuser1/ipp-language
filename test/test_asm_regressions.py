import unittest

import parser as p
from assembler import _expand_write_call as assembler_write_call
from lexer import Lexer
from nasmgen import _expand_write_call as nasmgen_write_call


def parse_source(source: str):
    tokens = Lexer(source).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    return p.Parser(tokens).parse_program()


class WriteSyscallTests(unittest.TestCase):
    def test_arm64_write_uses_linux_syscall(self):
        for expand in (assembler_write_call, nasmgen_write_call):
            with self.subTest(module=expand.__module__):
                self.assertEqual(
                    expand("bl _write", True), ["mov x8, #64", "svc #0"]
                )

    def test_x86_write_uses_syscall(self):
        for expand in (assembler_write_call, nasmgen_write_call):
            with self.subTest(module=expand.__module__):
                self.assertEqual(
                    expand("bl _write", False), ["mov rax, 1", "syscall"]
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
        self.assertIn("syntax arm64_linux", message)

    def test_arm64_linux_syntax_is_accepted(self):
        source = """asm int f() {
    syntax arm64_linux
    section .text
    mov x0, #1
    return
}
"""
        parse_source(source)


if __name__ == "__main__":
    unittest.main()
