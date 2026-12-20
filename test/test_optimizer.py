import unittest

import higher
import midlevel
from optimizer import Optimizer
from parser import Binary, Compound, Function, Literal, Program, Return, StructDef


class OptimizerTests(unittest.TestCase):
    def test_optimizer_runs_passes_in_declared_order(self):
        optimizer = Optimizer(Program(declarations=[]), structor=None)

        self.assertEqual(
            [optimization_pass.name for optimization_pass in optimizer.passes],
            [
                "collect_typedefs",
                "collect_static_symbols",
                "resolve_typedefs",
                "constant_fold",
                "dead_code",
                "struct_layout",
                "padding_analysis",
                "cache_line_analysis",
                "remove_unused_symbols",
                "return_path_validation",
            ],
        )

    def test_optimizer_records_ast_change_results_for_passes(self):
        function = Function(
            ret_type="int",
            name="answer",
            params=[],
            body=Compound(
                stmts=[
                    Return(
                        expr=Binary(
                            op="+",
                            left=Literal(value="1"),
                            right=Literal(value="2"),
                        )
                    )
                ]
            ),
        )
        optimizer = Optimizer(Program(declarations=[function]), structor=None)

        optimizer.optimize()

        self.assertTrue(optimizer.pass_results["constant_fold"])
        self.assertFalse(optimizer.pass_results["struct_layout"])

    def test_constant_fold_replaces_return_expression(self):
        expression = Binary(
            op="+",
            left=Literal(value="1"),
            right=Literal(value="2"),
        )
        function = Function(
            ret_type="int",
            name="answer",
            params=[],
            body=Compound(stmts=[Return(expr=expression)]),
        )
        program = Program(declarations=[function])

        result = Optimizer(program, structor=None).optimize()

        folded = function.body.stmts[0].expr
        self.assertIsInstance(folded, Literal)
        self.assertEqual(folded.value, 3)
        self.assertTrue(any("Constant fold" in change for change in result.changes))

    def test_dead_code_pass_removes_adjacent_empty_compounds(self):
        body = Compound(stmts=[Compound(stmts=[]), Compound(stmts=[])])
        function = Function(
            ret_type="void",
            name="empty",
            params=[],
            body=body,
        )
        program = Program(declarations=[function])

        Optimizer(program, structor=None).optimize()

        self.assertEqual(body.stmts, [])

    def test_struct_layout_analysis_records_padding_without_replacing_ast(self):
        struct = StructDef(
            name="Padded",
            fields=[("char", "first"), ("int", "second")],
        )
        program = Program(declarations=[struct])

        result = Optimizer(program, structor=None).optimize()

        layout = result.layouts["Padded"]
        self.assertIs(program.declarations[0], struct)
        self.assertEqual([field.name for field in layout.fields], ["first", "second"])
        self.assertEqual(layout.fields[1].offset, 4)
        self.assertEqual(layout.padding_bytes, 3)

    def test_unsupported_constant_expression_is_left_unchanged(self):
        expression = Binary(
            op="/",
            left=Literal(value="1"),
            right=Literal(value="0"),
        )
        function = Function(
            ret_type="int",
            name="zero_division",
            params=[],
            body=Compound(stmts=[Return(expr=expression)]),
        )

        Optimizer(Program(declarations=[function]), structor=None).optimize()

        self.assertIs(function.body.stmts[0].expr, expression)

    def test_constant_folded_float_remains_lowerable(self):
        function = Function(
            ret_type="double",
            name="folded_double",
            params=[],
            body=Compound(
                stmts=[
                    Return(
                        expr=Binary(
                            op="+",
                            left=Literal(value="1.5"),
                            right=Literal(value="2.5"),
                        )
                    )
                ]
            ),
        )
        program = Program(declarations=[function])
        Optimizer(program, structor=None).optimize()
        prepass = higher.front(program)
        prepass.process()

        midlevel.MidLevelLowerer(prepass.ir_module).lower_function(function)

        self.assertIn("ret double", str(prepass.ir_module.module))

    def test_constant_fold_preserves_float_literal_precision(self):
        function = Function(
            ret_type="float",
            name="folded_float",
            params=[],
            body=Compound(
                stmts=[
                    Return(
                        expr=Binary(
                            op="+",
                            left=Literal(value="1.25f"),
                            right=Literal(value="2.25f"),
                        )
                    )
                ]
            ),
        )
        program = Program(declarations=[function])
        Optimizer(program, structor=None).optimize()
        prepass = higher.front(program)
        prepass.process()

        midlevel.MidLevelLowerer(prepass.ir_module).lower_function(function)

        llvm_ir = str(prepass.ir_module.module)
        self.assertIn("ret float", llvm_ir)
        self.assertNotIn("fptrunc", llvm_ir)

    def test_constant_fold_preserves_large_integer_width(self):
        function = Function(
            ret_type="long",
            name="folded_long",
            params=[],
            body=Compound(
                stmts=[
                    Return(
                        expr=Binary(
                            op="+",
                            left=Literal(value="2147483648"),
                            right=Literal(value="0"),
                        )
                    )
                ]
            ),
        )
        program = Program(declarations=[function])
        Optimizer(program, structor=None).optimize()
        prepass = higher.front(program)
        prepass.process()

        midlevel.MidLevelLowerer(prepass.ir_module).lower_function(function)

        self.assertIn("ret i64 2147483648", str(prepass.ir_module.module))

    def test_large_integer_division_folds_exactly(self):
        function = Function(
            ret_type="long",
            name="exact_division",
            params=[],
            body=Compound(
                stmts=[
                    Return(
                        expr=Binary(
                            op="/",
                            left=Literal(value="9007199254740993"),
                            right=Literal(value="1"),
                        )
                    )
                ]
            ),
        )

        Optimizer(Program(declarations=[function]), structor=None).optimize()

        self.assertEqual(function.body.stmts[0].expr.value, 9007199254740993)


if __name__ == "__main__":
    unittest.main()
