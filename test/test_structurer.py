import dataclasses
import unittest

import lexer
import parser as p
import structurer


def _parse(source: str):
    tokens = lexer.Lexer(source).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    return p.Parser(tokens).parse_program()


def _walk(node, predicate):
    found = []
    if isinstance(node, p.Node):
        if predicate(node):
            found.append(node)
        if dataclasses.is_dataclass(node):
            for field_info in dataclasses.fields(node):
                found.extend(_walk(getattr(node, field_info.name), predicate))
    elif isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_walk(item, predicate))
    return found


class StructurerGraphTests(unittest.TestCase):
    def test_program_and_main_are_fixed_nodes_and_shared_targets_reuse_ids(self):
        source = """
int add(int a, int b) { return a + b; }
int main() {
    int x = add(1, 2);
    int y = add(x, 3);
    return y;
}
"""
        structurer_obj = structurer.Structurer(_parse(source))
        structurer_obj.structure()
        graph = structurer_obj.graph

        self.assertIn(structurer.PROGRAM_ID, graph.callers)
        self.assertIn(structurer.MAIN_ID, graph.callers)
        self.assertIn(structurer.MAIN_ID, graph.callees)
        self.assertEqual(graph.callers[structurer.PROGRAM_ID].name, "program")
        self.assertEqual(graph.callers[structurer.MAIN_ID].name, "main")
        self.assertEqual(graph.callees[structurer.MAIN_ID].name, "main")

        entry_line = graph.callers[structurer.PROGRAM_ID].lines[0]
        self.assertEqual(entry_line.target, structurer.LineTarget.point("main"))
        self.assertEqual(entry_line.resolved_ids, [structurer.MAIN_ID])

        main_calls = [
            line for line in graph.callers[structurer.MAIN_ID].lines
            if line.kind == "expression" and "add" in str(line.target)
        ]
        self.assertGreaterEqual(len(main_calls), 2)
        add_ids = {
            resolved
            for line in main_calls
            for point, resolved in zip(line.target.points, line.resolved_ids)
            if point.name == "add"
        }
        self.assertEqual(len(add_ids), 1)
        add_id = next(iter(add_ids))
        self.assertIn(add_id, graph.callers)
        self.assertEqual(graph.callees[add_id].signature, "int (int a, int b)")

    def test_chain_line_requires_every_point(self):
        source = """
int g;
int h;
int main() {
    return g && h;
}
"""
        structurer_obj = structurer.Structurer(_parse(source))
        structurer_obj.structure()
        lines = structurer_obj.graph.callers[structurer.MAIN_ID].lines
        chain_lines = [
            line for line in lines if line.target.operator == "&&"
        ]
        self.assertTrue(chain_lines)
        chain = chain_lines[0]
        self.assertEqual([point.name for point in chain.target.points], ["g", "h"])
        self.assertEqual(len(chain.resolved_ids), 2)

        missing_ast = p.Program(declarations=[
            p.Function(
                ret_type="int",
                name="main",
                params=[],
                body=p.Compound(stmts=[
                    p.Return(expr=p.Binary(
                        op="&&",
                        left=p.Var("missing"),
                        right=p.Var("g"),
                    )),
                ]),
            ),
        ])
        with self.assertRaises(structurer.StructurerError):
            structurer.Structurer(missing_ast).structure()

    def test_scoped_point_resolves_program_scope_item(self):
        source = """
int program_var;
int main() {
    return program_var;
}
"""
        structurer_obj = structurer.Structurer(_parse(source))
        structurer_obj.structure()
        lines = structurer_obj.graph.callers[structurer.MAIN_ID].lines
        scoped_lines = [
            line for line in lines if line.target.operator == "&"
        ]
        self.assertEqual(len(scoped_lines), 1)
        line = scoped_lines[0]
        point = line.target.points[0]
        self.assertEqual(point.scope, "program")
        self.assertEqual(point.name, "program_var")
        self.assertEqual(str(line.target), "program & program_var")
        callee = structurer_obj.graph.callees[line.resolved_ids[0]]
        self.assertEqual(callee.name, "program_var")
        self.assertTrue(callee.is_variable)

    def test_recursive_and_runtime_boundaries_store_call_metadata(self):
        source = """
int fact(int n) {
    if (n <= 1) return 1;
    return n * fact(n - 1);
}
int main() {
    printf("x");
    return fact(3);
}
"""
        structurer_obj = structurer.Structurer(_parse(source))
        core = structurer_obj.structure()

        recursive_calls = [
            call for call in core.calls
            if call.symbol == "fact" and call.boundary == "recursive"
        ]
        self.assertTrue(recursive_calls)
        for call in recursive_calls:
            self.assertEqual(call.signature, "int (int n)")
            self.assertEqual(call.result_type, "int")

        printf_calls = [call for call in core.calls if call.symbol == "printf"]
        self.assertTrue(printf_calls)
        self.assertEqual(printf_calls[0].boundary, "runtime")

        core_call_nodes = _walk(
            core.program,
            lambda node: isinstance(node, p.Call)
            and hasattr(node, "resolved_call"),
        )
        self.assertTrue(core_call_nodes)
        for node in core_call_nodes:
            self.assertIsInstance(node.resolved_call, structurer.CoreCall)
            self.assertTrue(node.resolved_call.symbol)
            self.assertFalse(hasattr(node.resolved_call, "graph"))
            self.assertFalse(hasattr(node.resolved_call, "callee"))

        recursive_lines = [
            line
            for caller in structurer_obj.graph.callers.values()
            for line in caller.lines
            if line.boundary == "recursive"
        ]
        self.assertTrue(recursive_lines)

    def test_core_output_is_clean_and_resolution_reuses_folded_tree(self):
        source = """
int main() {
    int value = 1 + 2;
    return value;
}
"""
        core = structurer.Structurer(_parse(source)).structure()
        self.assertFalse(hasattr(core, "graph"))
        field_names = {field_info.name for field_info in dataclasses.fields(core)}
        self.assertNotIn("graph", field_names)
        self.assertNotIn("callers", field_names)
        self.assertNotIn("callees", field_names)
        self.assertIs(core.to_ast(), core.program)
        self.assertIs(core.resolution.program, core.program)
        self.assertEqual(core.resolution.declarations, core.program.declarations)

    def test_constexpr_and_fexpr_values_become_literals(self):
        source = """
constexpr int N = 2 + 3 * 4;
constexpr int square(int x) { return x * x; }
int main() {
    constexpr int local = square(5);
    int a = fexpr(10 + 32);
    int b = N + local;
    return a + b;
}
"""
        core = structurer.Structurer(_parse(source)).structure()
        self.assertEqual(core.constants["N"], 14)
        self.assertFalse(_walk(core.program, lambda node: isinstance(node, p.Fexpr)))
        self.assertFalse(_walk(
            core.program,
            lambda node: isinstance(node, p.Call)
            and isinstance(node.callee, p.Var)
            and node.callee.name == "square",
        ))
        main = next(
            decl for decl in core.program.declarations
            if isinstance(decl, p.Function) and decl.name == "main"
        )
        declarations = [
            stmt for stmt in main.body.stmts
            if isinstance(stmt, p.Declaration)
        ]
        by_name = {decl.name: decl for decl in declarations}
        self.assertEqual(by_name["local"].initializer.value, "25")
        self.assertEqual(by_name["a"].initializer.value, "42")
        b_init = by_name["b"].initializer
        self.assertIsInstance(b_init, p.Binary)
        self.assertEqual(b_init.left.value, "14")
        self.assertEqual(b_init.right.value, "25")
        return_stmt = main.body.stmts[-1]
        self.assertEqual(return_stmt.expr.left.name, "a")
        self.assertEqual(return_stmt.expr.right.name, "b")

    def test_uncomputable_fexpr_and_constexpr_raise_errors(self):
        cases = [
            (
                "int main() { int x = 1; return fexpr(x); }",
                "fexpr expression is not compile-time evaluable",
            ),
            (
                "int main() { int x = 1; constexpr int z = x; return z; }",
                "constexpr variable 'z' is not compile-time evaluable",
            ),
            (
                "fexpr int twice(int x) { return x * 2; }\n"
                "int main() { int n = 3; return twice(n); }",
                "call to fexpr function 'twice' is not compile-time evaluable",
            ),
        ]
        for source, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(RuntimeError, message):
                    structurer.Structurer(_parse(source)).structure()

    def test_for_loop_expressions_are_resolved_into_lines(self):
        source = """
int main() {
    int i = 0;
    for (i = 0; i < 2; i++) { }
    return i;
}
"""
        structurer_obj = structurer.Structurer(_parse(source))
        structurer_obj.structure()
        lines = structurer_obj.graph.callers[structurer.MAIN_ID].lines
        self.assertTrue(any("i" in str(line.target) for line in lines))

        bad_source = """
int main() {
    int i = 0;
    for (; 0; i = missing) { }
    return i;
}
"""
        with self.assertRaises(structurer.StructurerError):
            structurer.Structurer(_parse(bad_source)).structure()

    def test_structure_can_run_more_than_once(self):
        source = "int main() { return 1; }"
        structurer_obj = structurer.Structurer(_parse(source))
        first = structurer_obj.structure()
        second = structurer_obj.structure()
        self.assertEqual(len(first.program.declarations), len(second.program.declarations))
        self.assertEqual(
            sorted(structurer_obj.graph.callers),
            [structurer.PROGRAM_ID, structurer.MAIN_ID],
        )

    def test_validated_asm_blocks_are_part_of_core_output(self):
        source = """
asm int answer() {
    syntax x86_64_linux
    SECTION .TEXT
    mov rax, 42
    return
}
int main() { return answer(); }
"""
        core = structurer.Structurer(_parse(source)).structure()
        names = [block.name for block in core.asm_blocks]
        self.assertEqual(names, ["answer"])


if __name__ == "__main__":
    unittest.main()
