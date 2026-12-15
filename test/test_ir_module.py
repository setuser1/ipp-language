import unittest

from llvmlite import binding, ir

import higher
import lexer
import midlevel
import parser


class IRModuleTests(unittest.TestCase):
    def _expression_context(self, module=None, argument_types=()):
        ir_module = module or higher.IRModule()
        function = ir_module.add_function(
            "expression_test",
            ir.VoidType(),
            list(argument_types),
        )
        block = function.append_basic_block("entry")
        context = midlevel.FunctionLoweringContext(
            module=ir_module.module,
            function=function,
            builder=ir.IRBuilder(block),
        )
        return ir_module, context, midlevel.MidLevelLowerer(ir_module)

    def _verify_expression_module(self, ir_module, context):
        if not context.builder.block.is_terminated:
            context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()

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
        prepass.process()
        context = midlevel.MidLevelLowerer(prepass.ir_module).lower_function(
            ast.declarations[0]
        )

        binding_module = prepass.ir_module.module
        binding.parse_assembly(str(binding_module)).verify()
        self.assertEqual(context.function.name, "run")
        self.assertIn("value", context.locals)
        self.assertIn("ret void", str(binding_module))

    def test_midlevel_lowers_integer_binary_and_unary_expressions(self):
        ir_module, context, lowerer = self._expression_context()

        value = lowerer.lower_expression(
            parser.Unary(
                "-",
                parser.Binary("+", parser.Literal("20"), parser.Literal("22")),
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(32))
        self._verify_expression_module(ir_module, context)
        llvm_ir = str(ir_module.module)
        self.assertIn("add i32 20, 22", llvm_ir)
        self.assertIn("sub i32 0,", llvm_ir)

    def test_midlevel_handles_hexadecimal_integer_literal_width(self):
        ir_module, context, lowerer = self._expression_context()

        value = lowerer.lower_expression(
            parser.Binary(
                ">",
                parser.Literal("0"),
                parser.Literal("0xFFFFFFFF"),
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(1))
        self._verify_expression_module(ir_module, context)
        self.assertIn("icmp ugt i32", str(ir_module.module))

    def test_midlevel_lowers_local_load_and_unsigned_comparison(self):
        ir_module, context, lowerer = self._expression_context()
        slot = context.builder.alloca(ir.IntType(32), name="count.addr")
        context.builder.store(ir.Constant(ir.IntType(32), 4), slot)
        context.locals["count"] = slot
        context.unsigned_locals["count"] = True

        value = lowerer.lower_expression(
            parser.Binary("<", parser.Var("count"), parser.Literal("5u")),
            context,
        )

        self.assertEqual(value.type, ir.IntType(1))
        self._verify_expression_module(ir_module, context)
        self.assertIn("icmp ult", str(ir_module.module))

    def test_midlevel_lowers_address_and_dereference_of_local(self):
        ir_module, context, lowerer = self._expression_context()
        context.locals["number"] = context.builder.alloca(
            ir.IntType(32),
            name="number.addr",
        )

        value = lowerer.lower_expression(
            parser.Unary(
                "*",
                parser.Unary("&", parser.Var("number")),
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(32))
        self._verify_expression_module(ir_module, context)
        self.assertIn("load i32", str(ir_module.module))

    def test_midlevel_preserves_signed_extension_before_unsigned_comparison(self):
        ir_module, context, lowerer = self._expression_context()
        slot = context.builder.alloca(ir.IntType(32), name="signed.addr")
        context.builder.store(ir.Constant(ir.IntType(32), 1), slot)
        context.locals["signed"] = slot

        value = lowerer.lower_expression(
            parser.Binary(
                ">",
                parser.Var("signed"),
                parser.Cast("unsigned long", parser.Literal("2")),
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(1))
        self._verify_expression_module(ir_module, context)
        llvm_ir = str(ir_module.module)
        self.assertIn("sext i32", llvm_ir)
        self.assertIn("icmp ugt i64", llvm_ir)

    def test_midlevel_short_circuits_logical_expressions(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function(
            "side_effect",
            ir.IntType(32),
            [],
        )

        value = lowerer.lower_expression(
            parser.Binary(
                "&&",
                parser.Literal("0"),
                parser.Call(parser.Var("side_effect"), []),
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(1))
        self._verify_expression_module(ir_module, context)
        llvm_ir = str(ir_module.module)
        self.assertIn("logic.rhs:", llvm_ir)
        self.assertIn('call i32 @"side_effect"()', llvm_ir)

    def test_midlevel_lowers_casts_and_declared_library_calls(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function("printd", ir.IntType(32), [ir.IntType(64)])

        value = lowerer.lower_expression(
            parser.Call(
                parser.LibAccess("printd"),
                [parser.Cast("long", parser.Literal("7"))],
            ),
            context,
        )

        self.assertEqual(value.type, ir.IntType(32))
        self._verify_expression_module(ir_module, context)
        llvm_ir = str(ir_module.module)
        self.assertIn("sext i32 7 to i64", llvm_ir)
        self.assertIn('call i32 @"printd"(i64', llvm_ir)

    def test_midlevel_resolves_parser_library_call_name(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function("printd", ir.VoidType(), [ir.IntType(32)])

        lowerer.lower_expression(
            parser.Call(parser.Var("lib~printd"), [parser.Literal("1")]),
            context,
        )

        self._verify_expression_module(ir_module, context)
        self.assertIn('call void @"printd"(i32 1)', str(ir_module.module))

    def test_midlevel_lowers_string_literal_to_private_global(self):
        ir_module, context, lowerer = self._expression_context()

        value = lowerer.lower_expression(parser.Literal('"hello"'), context)

        self.assertIsInstance(value.type, ir.PointerType)
        self._verify_expression_module(ir_module, context)
        llvm_ir = str(ir_module.module)
        self.assertIn('@".str.0" = private unnamed_addr constant', llvm_ir)
        self.assertIn("hello\\00", llvm_ir)

    def test_midlevel_rejects_unresolved_expression_symbols(self):
        ir_module, context, lowerer = self._expression_context()

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "unresolved local variable 'missing'",
        ):
            lowerer.lower_expression(parser.Var("missing"), context)

        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError,
            "unresolved function 'missing'",
        ):
            lowerer.lower_expression(
                parser.Call(parser.Var("missing"), []),
                context,
            )


if __name__ == "__main__":
    unittest.main()
