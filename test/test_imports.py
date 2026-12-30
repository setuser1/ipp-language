import copy
import os
import unittest

import lexer
import parser as p

from revised_codegen import imports

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _parse(path):
    with open(path, "r") as handle:
        source = handle.read()
    tokens = lexer.Lexer(source).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    ast = p.Parser(tokens).parse_program()
    return ast, source


def _fixture(name):
    path = os.path.join(ROOT, "test", name)
    ast, _ = _parse(path)
    return ast, path


def _walk(node, predicate):
    found = []
    seen = set()

    def visit(value):
        if value is None or id(value) in seen:
            return
        if isinstance(value, (str, int, float, bool)):
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
            return
        if hasattr(value, "__dict__"):
            seen.add(id(value))
            if predicate(value):
                found.append(value)
            for attr in vars(value).values():
                visit(attr)

    visit(node)
    return found


def _calls(node):
    calls = _walk(node, lambda value: isinstance(value, p.Call))
    return [
        call.callee.name
        for call in calls
        if isinstance(call.callee, p.Var)
    ]


class ImportResolutionTests(unittest.TestCase):
    def test_at_namespace_resolves_exposed_printd_call_and_prefixed_functions(self):
        ast, path = _fixture("test_at_namespace.ix")
        original = copy.deepcopy(ast)
        resolution = imports.resolve_ast(ast, path)
        self.assertEqual(ast, original)
        names = [decl.name for decl in resolution.declarations if isinstance(decl, p.Function)]
        self.assertIn("printd_printd", names)
        self.assertIn("printd_print_c", names)
        self.assertIn("printd_print_num", names)
        self.assertNotIn("printd", names)
        main = next(decl for decl in resolution.declarations if getattr(decl, "name", None) == "main")
        self.assertEqual(_calls(main), ["printd_printd"])
        self.assertEqual(resolution.specific_imports["printd"], ("printd", None))
        asm_names = [block.name for block in resolution.asm_blocks]
        self.assertIn("printd_sys_write", asm_names)

    def test_expose_declaration_resolves_bare_imported_function(self):
        source = 'using printd from <iodine/printd>;\nexpose printd;\nint main() { printd("hi"); return 0; }\n'
        tokens = lexer.Lexer(source).lex()
        tokens.append(("EOF", "EOF", 0, 0))
        ast = p.Parser(tokens).parse_program()
        resolution = imports.resolve_ast(ast, os.path.join(ROOT, "test", "x.ix"))
        main = next(decl for decl in resolution.declarations if getattr(decl, "name", None) == "main")
        self.assertEqual(_calls(main), ["printd_printd"])
        self.assertEqual(resolution.exposed_funcs["printd"], "printd_printd")

    def test_selective_imports_resolve_strlen_and_printd(self):
        ast, path = _fixture("issue-109-selective-import-full.ix")
        resolution = imports.resolve_ast(ast, path)
        main = next(decl for decl in resolution.declarations if getattr(decl, "name", None) == "main")
        calls = _calls(main)
        self.assertIn("string_strlen", calls)
        self.assertIn("printd_printd", calls)
        names = [decl.name for decl in resolution.declarations if isinstance(decl, p.Function)]
        self.assertIn("string_strlen", names)
        self.assertIn("printd_printd", names)
        self.assertIn("printd_print_lld", names)
        asm_names = [block.name for block in resolution.asm_blocks]
        self.assertIn("string_strlen_asm", asm_names)
        self.assertIn("printd_sys_write", asm_names)

    def test_specific_import_and_at_call_resolve_to_plib_function(self):
        ast, path = _fixture("test_at_match_funcname.ix")
        resolution = imports.resolve_ast(ast, path)
        main = next(decl for decl in resolution.declarations if getattr(decl, "name", None) == "main")
        self.assertEqual(_calls(main), ["mylib_foo"])
        names = [decl.name for decl in resolution.declarations if isinstance(decl, p.Function)]
        self.assertIn("mylib_foo", names)
        self.assertNotIn("mylib_long_function_name", names)

    def test_plib_internal_at_calls_resolve_to_space_functions(self):
        ast, path = _fixture("test_at_namespace.ix")
        resolution = imports.resolve_ast(ast, path)
        printd_fn = next(
            decl for decl in resolution.declarations
            if getattr(decl, "name", None) == "printd_printd"
        )
        calls = _calls(printd_fn)
        self.assertIn("printd_print_c", calls)
        self.assertIn("printd_print_num", calls)

    def test_main_space_functions_are_prefixed_and_calls_resolved(self):
        source = """
space math {
    int double_it(int x) { return x * 2; }
    int use_it(int y) { return double_it(y); }
}
int main() { return use_it(3); }
"""
        tokens = lexer.Lexer(source).lex()
        tokens.append(("EOF", "EOF", 0, 0))
        ast = p.Parser(tokens).parse_program()
        resolution = imports.resolve_ast(ast)
        names = [decl.name for decl in resolution.declarations if isinstance(decl, p.Function)]
        self.assertIn("math_double_it", names)
        self.assertIn("math_use_it", names)
        use_it = next(
            decl for decl in resolution.declarations
            if getattr(decl, "name", None) == "math_use_it"
        )
        self.assertIn("math_double_it", _calls(use_it))

    def test_declarations_keep_includes_and_exclude_import_nodes(self):
        ast, path = _fixture("test_at_namespace.ix")
        resolution = imports.resolve_ast(ast, path)
        self.assertTrue(any(isinstance(decl, p.Include) for decl in resolution.declarations))
        self.assertFalse(
            any(isinstance(decl, (p.UsingDecl, p.ExposeDecl, p.SpaceDecl)) for decl in resolution.declarations)
        )
        self.assertEqual(resolution.program.declarations, resolution.declarations)

    def test_explicit_at_namespace_alias_resolves(self):
        source = 'using printd from <iodine/printd>;\nint main() { printd@printd("hi"); return 0; }\n'
        tokens = lexer.Lexer(source).lex()
        tokens.append(("EOF", "EOF", 0, 0))
        ast = p.Parser(tokens).parse_program()
        resolution = imports.resolve_ast(ast, os.path.join(ROOT, "test", "x.ix"))
        main = next(decl for decl in resolution.declarations if getattr(decl, "name", None) == "main")
        self.assertEqual(_calls(main), ["printd_printd"])

    def test_unknown_namespace_raises_syntax_error(self):
        source = "int main() { foo@missinglib(1); return 0; }\n"
        tokens = lexer.Lexer(source).lex()
        tokens.append(("EOF", "EOF", 0, 0))
        ast = p.Parser(tokens).parse_program()
        with self.assertRaises(SyntaxError):
            imports.resolve_ast(ast)


if __name__ == "__main__":
    unittest.main()
