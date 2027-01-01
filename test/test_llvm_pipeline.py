import os
import shutil
import subprocess
import tempfile
import unittest

import lexer
import parser
import structurer

from revised_codegen import backend, higher, midlevel

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _compile_path(path):
    source_path = os.path.join(ROOT, path)
    with open(source_path, "r", encoding="utf-8") as handle:
        source = handle.read()
    ast = parser.Parser(lexer.Lexer(source).lex() + [("EOF", "EOF", 0, 0)]).parse_program()
    prepass = higher.front(ast, source_path=source_path)
    prepass.process()
    lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
    for declaration in prepass.ast.declarations:
        if isinstance(declaration, parser.Function):
            lowerer.lower_function(declaration)
    return prepass, lowerer, source_path


class LLVMPipelineTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "gcc is required to link executables")
    def test_core_fixtures_compile_and_run(self):
        cases = [
            ("test/baseline.ix", 0, "x"),
            ("test/full_c11.ix", 0, "Result: 120"),
            ("test/base_string_ops.ix", 11, None),
            ("test/allocate_free.ix", 0, None),
            ("test/typedef_size_t.ix", 42, None),
            ("test/test_no_libc_strings.ix", 3, None),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for relative_path, expected_rc, expected_output in cases:
                with self.subTest(fixture=relative_path):
                    prepass, _, source_path = _compile_path(relative_path)
                    output_path = os.path.join(tmp, os.path.basename(relative_path) + ".bin")
                    backend.build_executable(
                        prepass.ir_module,
                        output_path,
                        source_path=source_path,
                        asm_blocks=prepass.ir_module.asm_blocks,
                        variadic_functions=prepass.ir_module.variadic_functions,
                    )
                    result = subprocess.run(
                        [output_path], capture_output=True, text=True, check=False
                    )
                    self.assertEqual(result.returncode, expected_rc, result.stderr)
                    if expected_output is not None:
                        self.assertIn(expected_output, result.stdout)

    def test_structurer_core_output_feeds_llvm_pipeline(self):
        source = """
int helper(int value) { return value + 1; }
int main() { return helper(4); }
"""
        ast = parser.Parser(
            lexer.Lexer(source).lex() + [("EOF", "EOF", 0, 0)]
        ).parse_program()
        core = structurer.Structurer(ast).structure()
        prepass = higher.front(core)
        prepass.process()
        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        for declaration in prepass.ast.declarations:
            if isinstance(declaration, parser.Function):
                lowerer.lower_function(declaration)
        llvm_ir = str(prepass.ir_module.module)
        self.assertIn('call i32 @"helper"(i32 4)', llvm_ir)

    def test_plib_imports_and_variadic_lowering(self):
        prepass, _, _ = _compile_path("test/test_at_namespace.ix")
        llvm_ir = str(prepass.ir_module.module)
        self.assertIn('define void @"printd_printd__impl"', llvm_ir)
        self.assertIn('declare void @"printd_printd"', llvm_ir)
        self.assertEqual(
            [block.name for block in prepass.ir_module.asm_blocks],
            ["printd_sys_write"],
        )

    def test_unqualified_plib_call_resolves_to_prefixed_symbol(self):
        source = 'using <iodine/printd>;\nint main() { printd("hi"); return 0; }\n'
        ast = parser.Parser(
            lexer.Lexer(source).lex() + [("EOF", "EOF", 0, 0)]
        ).parse_program()
        prepass = higher.front(
            ast, source_path=os.path.join(ROOT, "test", "inline_import.ix")
        )
        prepass.process()
        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        for declaration in prepass.ast.declarations:
            if isinstance(declaration, parser.Function):
                lowerer.lower_function(declaration)
        llvm_ir = str(prepass.ir_module.module)
        self.assertIn('@"printd_printd"', llvm_ir)
        self.assertNotIn('@"printd"(', llvm_ir)

    def test_inline_asm_blocks_are_registered_once(self):
        prepass, _, _ = _compile_path("test/test_asm_param_len.ix")
        llvm_ir = str(prepass.ir_module.module)
        self.assertEqual(
            [block.name for block in prepass.ir_module.asm_blocks], ["print"]
        )
        self.assertIn('declare void @"print"', llvm_ir)
        self.assertIn('call void @"print"', llvm_ir)

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required to link executables")
    def test_multidimensional_arrays_unions_pointers_and_dynam_remove(self):
        source = r'''
int g[2][2] = {{5, 6}, {7, 8}};
union U { int i; char c; };
int main() {
    int a[2][2] = {{1, 2}, {3, 4}};
    union U u;
    u.i = 69;
    string names[2] = {"hi", "there"};
    dynam int d = [10, 20, 30];
    d.remove(1);
    int arr[3] = {1, 2, 3};
    int* p = arr;
    int total = a[1][0] + a[0][1] + g[1][1] + u.c + len(names[0])
        + len(names[1]) + d.len() + d[1] + *(p + 1) + p[2];
    return total;
}
'''
        ast = parser.Parser(
            lexer.Lexer(source).lex() + [("EOF", "EOF", 0, 0)]
        ).parse_program()
        source_path = os.path.join(ROOT, "test", "inline_collections.ix")
        prepass = higher.front(ast, source_path=source_path)
        prepass.process()
        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        for declaration in prepass.ast.declarations:
            if isinstance(declaration, parser.Function):
                lowerer.lower_function(declaration)
        with tempfile.TemporaryDirectory() as tmp:
            output_path = os.path.join(tmp, "collections")
            backend.build_executable(
                prepass.ir_module,
                output_path,
                source_path=source_path,
                asm_blocks=prepass.ir_module.asm_blocks,
                variadic_functions=prepass.ir_module.variadic_functions,
            )
            result = subprocess.run(
                [output_path], capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 126)

    @unittest.skipUnless(shutil.which("gcc"), "gcc is required to link executables")
    def test_aggregates_enums_goto_and_compound_literals(self):
        source = r'''
struct Pair { int x; int y; };
enum Color { RED, GREEN = 5, BLUE };
int garr[2] = {7, 8};
int main() {
    struct Pair p = (struct Pair){1, 2};
    int arr[2] = {3, 4};
    enum Color c = GREEN;
    int sum = p.x + p.y + arr[0] + arr[1] + garr[0] + garr[1];
    int i = 0;
loop:
    sum += i;
    i++;
    if (i < 3) goto loop;
    if (c == GREEN) { sum += 5; }
    return sum;
}
'''
        ast = parser.Parser(
            lexer.Lexer(source).lex() + [("EOF", "EOF", 0, 0)]
        ).parse_program()
        prepass = higher.front(
            ast, source_path=os.path.join(ROOT, "test", "inline_aggregate.ix")
        )
        prepass.process()
        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        for declaration in prepass.ast.declarations:
            if isinstance(declaration, parser.Function):
                lowerer.lower_function(declaration)
        with tempfile.TemporaryDirectory() as tmp:
            output_path = os.path.join(tmp, "aggregate")
            backend.build_executable(
                prepass.ir_module,
                output_path,
                source_path=os.path.join(ROOT, "test", "inline_aggregate.ix"),
                asm_blocks=prepass.ir_module.asm_blocks,
                variadic_functions=prepass.ir_module.variadic_functions,
            )
            result = subprocess.run(
                [output_path], capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 1 + 2 + 3 + 4 + 7 + 8 + 3 + 5)



if __name__ == "__main__":
    unittest.main()
