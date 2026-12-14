import unittest

from llvmlite import binding, ir

import higher
import lexer
import midlevel
import parser


class IRModuleTests(unittest.TestCase):
    def test_module_configuration_and_function_declaration(self):
        module = higher.IRModule(
            source_path="sample.ix",
            name="sample",
            target_triple="x86_64-unknown-linux-gnu",
        )
        function = module.add_function(
            "sum",
            ir.IntType(32),
            [ir.IntType(32), ir.IntType(32)],
            ["left", "right"],
        )

        self.assertEqual(module.module.name, "sample")
        self.assertEqual(module.module.triple, "x86_64-unknown-linux-gnu")
        self.assertEqual(function.args[0].name, "left")
        self.assertEqual(function.args[1].name, "right")
        llvm_ir = str(module.module)
        self.assertIn("sum", llvm_ir)
        self.assertIn("i32", llvm_ir)
        self.assertEqual(module.to_dict()["functions"][0]["name"], "sum")

    def test_duplicate_function_symbol_is_rejected(self):
        module = higher.IRModule()
        module.add_function("run", ir.VoidType(), [])

        with self.assertRaisesRegex(ValueError, "duplicate LLVM symbol: run"):
            module.add_function("run", ir.VoidType(), [])

    def test_parameter_names_must_match_parameter_types(self):
        module = higher.IRModule()

        with self.assertRaisesRegex(ValueError, "parameter_names must match"):
            module.add_function(
                "run",
                ir.VoidType(),
                [ir.IntType(32), ir.IntType(32)],
                ["value"],
            )

    def test_front_declares_parser_function_in_llvm_module(self):
        function = parser.Function(
            ret_type="int",
            name="answer",
            params=[("int", "value")],
            body=parser.Compound(stmts=[]),
        )
        prepass = higher.front(parser.Program(declarations=[function]))

        handoff = prepass.process()

        self.assertIn("answer", handoff["ir"]["llvm_ir"])
        self.assertIn("i32", handoff["ir"]["llvm_ir"])
        self.assertEqual(handoff["ir"]["functions"][0]["name"], "answer")

    def test_midlevel_sets_up_empty_void_function_and_parameters(self):
        prepass = higher.front(
            parser.Program(
                declarations=[
                    parser.Function(
                        ret_type="void",
                        name="run",
                        params=[("int", "value")],
                        body=parser.Compound(stmts=[]),
                    )
                ]
            )
        )
        prepass.process()

        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        context = lowerer.lower_function(prepass.ast.declarations[0])

        function = prepass.ir_module.functions["run"]
        self.assertEqual(context.function, function)
        self.assertIn("value", context.locals)
        self.assertEqual(len(function.blocks), 1)
        self.assertTrue(function.blocks[0].is_terminated)
        llvm_ir = str(prepass.ir_module.module)
        self.assertIn("entry:", llvm_ir)
        self.assertIn("alloca i32", llvm_ir)
        self.assertIn("ret void", llvm_ir)

    def test_midlevel_rejects_unknown_function_before_adding_a_block(self):
        ir_module = higher.IRModule()
        lowerer = midlevel.MidLevelLowerer(ir_module)
        function = parser.Function(
            ret_type="void",
            name="missing",
            params=[],
            body=parser.Compound(stmts=[]),
        )

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "is not declared",
        ):
            lowerer.lower_function(function)

        self.assertEqual(len(ir_module.module.global_values), 0)

    def test_midlevel_rejects_nonempty_body_without_mutating_function(self):
        prepass = higher.front(
            parser.Program(
                declarations=[
                    parser.Function(
                        ret_type="void",
                        name="run",
                        params=[],
                        body=parser.Compound(
                            stmts=[parser.Return(expr=None)],
                        ),
                    )
                ]
            )
        )
        prepass.process()

        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        with self.assertRaisesRegex(
            midlevel.UnsupportedMidLevelLoweringError,
            "non-empty body",
        ):
            lowerer.lower_function(prepass.ast.declarations[0])

        self.assertEqual(len(prepass.ir_module.functions["run"].blocks), 0)

    def test_midlevel_rejects_empty_nonvoid_function_before_adding_a_block(self):
        prepass = higher.front(
            parser.Program(
                declarations=[
                    parser.Function(
                        ret_type="int",
                        name="answer",
                        params=[],
                        body=parser.Compound(stmts=[]),
                    )
                ]
            )
        )
        prepass.process()

        lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "empty non-void",
        ):
            lowerer.lower_function(prepass.ast.declarations[0])

        self.assertEqual(len(prepass.ir_module.functions["answer"].blocks), 0)

    def test_midlevel_rejects_duplicate_parameter_names(self):
        ir_module = higher.IRModule()
        ir_module.add_function(
            "run",
            ir.VoidType(),
            [ir.IntType(32), ir.IntType(32)],
            ["value", "value"],
        )
        lowerer = midlevel.MidLevelLowerer(ir_module)
        function = parser.Function(
            ret_type="void",
            name="run",
            params=[("int", "value"), ("int", "value")],
            body=parser.Compound(stmts=[]),
        )

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "duplicate parameter name",
        ):
            lowerer.lower_function(function)

    def test_midlevel_rejects_parameter_name_mismatch(self):
        ir_module = higher.IRModule()
        ir_module.add_function(
            "run",
            ir.VoidType(),
            [ir.IntType(32)],
            ["registered_name"],
        )
        lowerer = midlevel.MidLevelLowerer(ir_module)
        function = parser.Function(
            ret_type="void",
            name="run",
            params=[("int", "ast_name")],
            body=parser.Compound(stmts=[]),
        )

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "parameter name mismatch",
        ):
            lowerer.lower_function(function)

        self.assertEqual(len(ir_module.functions["run"].blocks), 0)

    def test_midlevel_rejects_parameter_type_mismatch(self):
        ir_module = higher.IRModule()
        ir_module.add_function(
            "run",
            ir.VoidType(),
            [ir.DoubleType()],
            ["value"],
        )
        lowerer = midlevel.MidLevelLowerer(ir_module)
        function = parser.Function(
            ret_type="void",
            name="run",
            params=[("int", "value")],
            body=parser.Compound(stmts=[]),
        )

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "parameter type mismatch",
        ):
            lowerer.lower_function(function)

        self.assertEqual(len(ir_module.functions["run"].blocks), 0)

    def test_midlevel_rejects_return_type_mismatch(self):
        ir_module = higher.IRModule()
        ir_module.add_function(
            "answer",
            ir.IntType(32),
            [],
            [],
        )
        lowerer = midlevel.MidLevelLowerer(ir_module)
        function = parser.Function(
            ret_type="void",
            name="answer",
            params=[],
            body=parser.Compound(stmts=[]),
        )

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "return type mismatch",
        ):
            lowerer.lower_function(function)

        self.assertEqual(len(ir_module.functions["answer"].blocks), 0)

    def test_lexer_parser_higher_midlevel_pipeline(self):
        tokens = lexer.Lexer("void run(int value) {}").lex()
        ast = parser.Parser(tokens).parse_program()

        prepass = higher.front(ast, "lexer-parser.ix")
        handoff = prepass.process()
        context = midlevel.MidLevelLowerer(prepass.ir_module).lower_function(
            ast.declarations[0]
        )

        binding_module = prepass.ir_module.module
        binding.parse_assembly(str(binding_module)).verify()
        self.assertEqual(context.function.name, "run")
        self.assertIn("value", context.locals)
        self.assertIn("ret void", str(binding_module))


if __name__ == "__main__":
    unittest.main()
