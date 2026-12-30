import unittest

from llvmlite import binding, ir

import higher
import lexer
import midlevel
import parser


def _fn(body, ret_type="int", name="test", params=()):
    return parser.Function(
        ret_type=ret_type,
        name=name,
        params=list(params),
        body=body if isinstance(body, parser.Compound) else parser.Compound(stmts=body),
    )


def _body(*statements):
    return parser.Compound(stmts=list(statements))


def _lower(function):
    prepass = higher.front(parser.Program(declarations=[function]))
    prepass.process()
    lowerer = midlevel.MidLevelLowerer(prepass.ir_module)
    return prepass, lowerer


def _lowered_ir(function):
    prepass, lowerer = _lower(function)
    lowerer.lower_function(prepass.ast.declarations[0])
    lowerer.verify_module()
    return str(prepass.ir_module.module)


class IRModuleTests(unittest.TestCase):
    def _expression_context(self, argument_types=()):
        ir_module = higher.IRModule()
        function = ir_module.add_function(
            "expression_test", ir.VoidType(), list(argument_types)
        )
        context = midlevel.FunctionLoweringContext(
            module=ir_module.module,
            function=function,
            builder=ir.IRBuilder(function.append_basic_block("entry")),
        )
        return ir_module, context, midlevel.MidLevelLowerer(ir_module)

    def _lower_expression(self, node):
        ir_module, context, lowerer = self._expression_context()
        value = lowerer.lower_expression(node, context)
        if not context.builder.block.is_terminated:
            context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        return value, str(ir_module.module)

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
        self.assertEqual([arg.name for arg in function.args], ["left", "right"])
        self.assertIn("sum", str(module.module))
        self.assertIn("i32", str(module.module))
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
                "run", ir.VoidType(), [ir.IntType(32), ir.IntType(32)], ["value"]
            )

    def test_front_declares_parser_function_in_llvm_module(self):
        prepass = higher.front(
            parser.Program(declarations=[_fn([], name="answer", params=[("int", "value")])])
        )
        handoff = prepass.process()
        self.assertIn("answer", handoff["ir"]["llvm_ir"])
        self.assertIn("i32", handoff["ir"]["llvm_ir"])
        self.assertEqual(handoff["ir"]["functions"][0]["name"], "answer")

    def test_midlevel_sets_up_empty_void_function_and_parameters(self):
        prepass, lowerer = _lower(
            _fn([], ret_type="void", name="run", params=[("int", "value")])
        )
        context = lowerer.lower_function(prepass.ast.declarations[0])
        function = prepass.ir_module.functions["run"]
        self.assertEqual(context.function, function)
        self.assertIn("value", context.locals)
        self.assertEqual(len(function.blocks), 1)
        self.assertTrue(function.blocks[0].is_terminated)
        llvm_ir = str(prepass.ir_module.module)
        for expected in ("entry:", "alloca i32", "ret void"):
            self.assertIn(expected, llvm_ir)

    def test_midlevel_rejects_unknown_function_before_adding_a_block(self):
        ir_module = higher.IRModule()
        lowerer = midlevel.MidLevelLowerer(ir_module)
        with self.assertRaisesRegex(midlevel.MidLevelLoweringError, "is not declared"):
            lowerer.lower_function(_fn([], ret_type="void", name="missing"))
        self.assertEqual(len(ir_module.module.global_values), 0)

    def test_midlevel_lowers_explicit_void_return(self):
        prepass, lowerer = _lower(
            _fn([parser.Return(expr=None)], ret_type="void", name="run")
        )
        lowerer.lower_function(prepass.ast.declarations[0])
        self.assertEqual(len(prepass.ir_module.functions["run"].blocks), 1)
        self.assertIn("ret void", str(prepass.ir_module.module))
        lowerer.verify_module()

    def test_midlevel_lowers_local_declaration_assignment_and_return(self):
        function = _fn(
            [
                parser.Declaration(
                    var_type="int", name="value", initializer=parser.Literal("1")
                ),
                parser.Assignment(
                    target=parser.Var("value"), value=parser.Var("input")
                ),
                parser.Return(expr=parser.Var("value")),
            ],
            name="answer",
            params=[("int", "input")],
        )
        prepass, lowerer = _lower(function)
        context = lowerer.lower_function(prepass.ast.declarations[0])
        llvm_ir = str(prepass.ir_module.module)
        for expected in ("store i32 1", 'store i32 %"input.1"', 'ret i32 %"value"'):
            self.assertIn(expected, llvm_ir)
        self.assertIn("value", context.locals)
        lowerer.verify_module()

    def test_midlevel_restores_shadowed_local_after_compound_scope(self):
        function = _fn(
            [
                _body(
                    parser.Declaration(
                        var_type="int", name="value", initializer=parser.Literal("9")
                    ),
                    parser.Assignment(
                        target=parser.Var("value"), value=parser.Literal("10")
                    ),
                ),
                parser.Return(expr=parser.Var("value")),
            ],
            name="scoped",
            params=[("int", "value")],
        )
        prepass, lowerer = _lower(function)
        context = lowerer.lower_function(prepass.ast.declarations[0])
        self.assertIn("value", context.locals)
        llvm_ir = str(prepass.ir_module.module)
        for expected in ('ret i32 %"value.1"', "store i32 9", "store i32 10"):
            self.assertIn(expected, llvm_ir)
        lowerer.verify_module()

    def test_midlevel_lowers_ternary_expression(self):
        branch = parser.Binary("branch", parser.Var("left"), parser.Var("right"))
        llvm_ir = _lowered_ir(
            _fn(
                [parser.Return(parser.Binary("?:", parser.Var("condition"), branch))],
                name="select",
                params=[("int", "condition"), ("int", "left"), ("int", "right")],
            )
        )
        self.assertIn("ternary.true:", llvm_ir)
        self.assertRegex(llvm_ir, r"phi\s+i32")

    def test_midlevel_lowers_typed_pointer_arithmetic(self):
        llvm_ir = _lowered_ir(
            _fn(
                [parser.Return(parser.Binary("+", parser.Var("data"), parser.Var("offset")))],
                ret_type="char*",
                name="advance",
                params=[("char*", "data"), ("int", "offset")],
            )
        )
        self.assertIn("sext i32", llvm_ir)
        self.assertIn("getelementptr i8", llvm_ir)

    def test_midlevel_does_not_treat_string_concatenation_as_pointer_offset(self):
        prepass, lowerer = _lower(
            _fn(
                [parser.Return(parser.Binary("+", parser.Var("left"), parser.Var("right")))],
                ret_type="string",
                name="join",
                params=[("string", "left"), ("string", "right")],
            )
        )
        with self.assertRaisesRegex(
            midlevel.UnsupportedMidLevelLoweringError, "unsupported binary operator"
        ):
            lowerer.lower_function(prepass.ast.declarations[0])

    def test_midlevel_lowers_branches_loops_and_switch(self):
        index = parser.Var("index")
        function = _fn(
            [
                parser.Declaration(
                    var_type="int", name="index", initializer=parser.Literal("0")
                ),
                parser.If(
                    cond=parser.Var("index"),
                    then_branch=parser.Assignment(index, parser.Literal("1")),
                    else_branch=parser.Assignment(index, parser.Literal("2")),
                ),
                parser.While(
                    cond=parser.Var("index"),
                    body=_body(parser.Unary("--", parser.Var("index")), parser.Continue()),
                ),
                parser.Do(body=parser.Break(), cond=parser.Literal("0")),
                parser.For(
                    init=_body(
                        parser.Declaration(
                            var_type="int",
                            name="loop_index",
                            initializer=parser.Literal("0"),
                        ),
                        parser.Assignment(index, parser.Var("loop_index")),
                    ),
                    cond=parser.Literal("0"),
                    post=parser.Unary("++", parser.Var("loop_index"), prefix=False),
                    body=parser.Break(),
                ),
                parser.Switch(
                    expr=parser.Var("index"),
                    cases=[
                        (parser.Literal("0"), parser.Break()),
                        (None, parser.Assignment(parser.Var("index"), parser.Literal("3"))),
                    ],
                ),
            ],
            ret_type="void",
            name="control",
        )
        llvm_ir = _lowered_ir(function)
        for label in ("if.then", "while.cond", "do.cond", "for.inc", "switch.end"):
            self.assertIn(label, llvm_ir)
        self.assertIn("switch i32", llvm_ir)

    def test_midlevel_rejects_nonvoid_fallthrough(self):
        prepass, lowerer = _lower(
            _fn(
                [
                    parser.If(
                        cond=parser.Literal("1"),
                        then_branch=parser.Return(parser.Literal("1")),
                        else_branch=None,
                    )
                ],
                name="missing_return",
            )
        )
        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError, "can reach its end without returning"
        ):
            lowerer.lower_function(prepass.ast.declarations[0])

    def test_midlevel_rejects_empty_nonvoid_function_before_adding_a_block(self):
        prepass, lowerer = _lower(_fn([], name="answer"))
        with self.assertRaisesRegex(midlevel.MidLevelLoweringError, "empty non-void"):
            lowerer.lower_function(prepass.ast.declarations[0])
        self.assertEqual(len(prepass.ir_module.functions["answer"].blocks), 0)

    def _lower_with_mismatch(self, function, parameter_types, parameter_names, message):
        ir_module = higher.IRModule()
        ir_module.add_function(
            function.name, ir.VoidType(), parameter_types, parameter_names
        )
        lowerer = midlevel.MidLevelLowerer(ir_module)
        with self.assertRaisesRegex(midlevel.MidLevelLoweringError, message):
            lowerer.lower_function(function)
        self.assertEqual(len(ir_module.functions[function.name].blocks), 0)

    def test_midlevel_rejects_duplicate_parameter_names(self):
        self._lower_with_mismatch(
            _fn([], ret_type="void", name="run", params=[("int", "value")] * 2),
            [ir.IntType(32), ir.IntType(32)],
            ["value", "value"],
            "duplicate parameter name",
        )

    def test_midlevel_rejects_parameter_name_mismatch(self):
        self._lower_with_mismatch(
            _fn([], ret_type="void", name="run", params=[("int", "ast_name")]),
            [ir.IntType(32)],
            ["registered_name"],
            "parameter name mismatch",
        )

    def test_midlevel_rejects_parameter_type_mismatch(self):
        self._lower_with_mismatch(
            _fn([], ret_type="void", name="run", params=[("int", "value")]),
            [ir.DoubleType()],
            ["value"],
            "parameter type mismatch",
        )

    def test_midlevel_rejects_return_type_mismatch(self):
        ir_module = higher.IRModule()
        ir_module.add_function("answer", ir.IntType(32), [], [])
        lowerer = midlevel.MidLevelLowerer(ir_module)
        with self.assertRaisesRegex(midlevel.MidLevelLoweringError, "return type mismatch"):
            lowerer.lower_function(_fn([], ret_type="void", name="answer"))
        self.assertEqual(len(ir_module.functions["answer"].blocks), 0)

    def test_lexer_parser_higher_midlevel_pipeline(self):
        ast = parser.Parser(lexer.Lexer("void run(int value) {}").lex()).parse_program()
        prepass = higher.front(ast, "lexer-parser.ix")
        prepass.process()
        context = midlevel.MidLevelLowerer(prepass.ir_module).lower_function(
            ast.declarations[0]
        )
        binding.parse_assembly(str(prepass.ir_module.module)).verify()
        self.assertEqual(context.function.name, "run")
        self.assertIn("value", context.locals)
        self.assertIn("ret void", str(prepass.ir_module.module))

    def test_midlevel_lowers_integer_binary_and_unary_expressions(self):
        expr = parser.Unary("-", parser.Binary("+", parser.Literal("20"), parser.Literal("22")))
        value, llvm_ir = self._lower_expression(expr)
        self.assertEqual(value.type, ir.IntType(32))
        self.assertIn("add i32 20, 22", llvm_ir)
        self.assertIn("sub i32 0,", llvm_ir)

    def test_midlevel_handles_hexadecimal_integer_literal_width(self):
        expr = parser.Binary(">", parser.Literal("0"), parser.Literal("0xFFFFFFFF"))
        value, llvm_ir = self._lower_expression(expr)
        self.assertEqual(value.type, ir.IntType(1))
        self.assertIn("icmp ugt i32", llvm_ir)

    def test_midlevel_lowers_local_load_and_unsigned_comparison(self):
        ir_module, context, lowerer = self._expression_context()
        slot = context.builder.alloca(ir.IntType(32), name="count.addr")
        context.builder.store(ir.Constant(ir.IntType(32), 4), slot)
        context.locals["count"] = slot
        context.unsigned_locals["count"] = True
        value = lowerer.lower_expression(
            parser.Binary("<", parser.Var("count"), parser.Literal("5u")), context
        )
        self.assertEqual(value.type, ir.IntType(1))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        self.assertIn("icmp ult", str(ir_module.module))

    def test_midlevel_lowers_exponent_float_literal(self):
        value, _ = self._lower_expression(parser.Literal("1e10"))
        self.assertEqual(value.type, ir.DoubleType())

    def test_midlevel_right_shift_uses_left_signedness(self):
        ir_module, context, lowerer = self._expression_context()
        context.locals["signed"] = context.builder.alloca(ir.IntType(32), name="signed.addr")
        context.locals["unsigned"] = context.builder.alloca(ir.IntType(32), name="unsigned.addr")
        context.unsigned_locals["unsigned"] = True
        value = lowerer.lower_expression(
            parser.Binary(">>", parser.Var("signed"), parser.Var("unsigned")), context
        )
        self.assertEqual(value.type, ir.IntType(32))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        self.assertIn("ashr i32", str(ir_module.module))

    def test_midlevel_mixed_unsigned_and_wider_signed_comparison_is_signed(self):
        ir_module, context, lowerer = self._expression_context()
        context.locals["unsigned"] = context.builder.alloca(ir.IntType(32), name="unsigned.addr")
        context.unsigned_locals["unsigned"] = True
        value = lowerer.lower_expression(
            parser.Binary(
                "<", parser.Var("unsigned"), parser.Cast("long", parser.Literal("-1"))
            ),
            context,
        )
        self.assertEqual(value.type, ir.IntType(1))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        llvm_ir = str(ir_module.module)
        self.assertIn("sext i32", llvm_ir)
        self.assertIn("icmp slt i64", llvm_ir)

    def test_midlevel_lowers_address_and_dereference_of_local(self):
        ir_module, context, lowerer = self._expression_context()
        context.locals["number"] = context.builder.alloca(ir.IntType(32), name="number.addr")
        value = lowerer.lower_expression(
            parser.Unary("*", parser.Unary("&", parser.Var("number"))), context
        )
        self.assertEqual(value.type, ir.IntType(32))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        self.assertIn("load i32", str(ir_module.module))

    def test_midlevel_preserves_signed_extension_before_unsigned_comparison(self):
        ir_module, context, lowerer = self._expression_context()
        slot = context.builder.alloca(ir.IntType(32), name="signed.addr")
        context.builder.store(ir.Constant(ir.IntType(32), 1), slot)
        context.locals["signed"] = slot
        value = lowerer.lower_expression(
            parser.Binary(
                ">", parser.Var("signed"), parser.Cast("unsigned long", parser.Literal("2"))
            ),
            context,
        )
        self.assertEqual(value.type, ir.IntType(1))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        llvm_ir = str(ir_module.module)
        self.assertIn("sext i32", llvm_ir)
        self.assertIn("icmp ugt i64", llvm_ir)

    def test_midlevel_short_circuits_logical_expressions(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function("side_effect", ir.IntType(32), [])
        value = lowerer.lower_expression(
            parser.Binary("&&", parser.Literal("0"), parser.Call(parser.Var("side_effect"), [])),
            context,
        )
        self.assertEqual(value.type, ir.IntType(1))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        llvm_ir = str(ir_module.module)
        self.assertIn("logic.rhs:", llvm_ir)
        self.assertIn('call i32 @"side_effect"()', llvm_ir)

    def test_midlevel_lowers_casts_and_declared_library_calls(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function("printd", ir.IntType(32), [ir.IntType(64)])
        value = lowerer.lower_expression(
            parser.Call(parser.LibAccess("printd"), [parser.Cast("long", parser.Literal("7"))]),
            context,
        )
        self.assertEqual(value.type, ir.IntType(32))
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        llvm_ir = str(ir_module.module)
        self.assertIn("sext i32 7 to i64", llvm_ir)
        self.assertIn('call i32 @"printd"(i64', llvm_ir)

    def test_midlevel_resolves_parser_library_call_name(self):
        ir_module, context, lowerer = self._expression_context()
        ir_module.add_function("printd", ir.VoidType(), [ir.IntType(32)])
        lowerer.lower_expression(
            parser.Call(parser.Var("lib~printd"), [parser.Literal("1")]), context
        )
        context.builder.ret_void()
        binding.parse_assembly(str(ir_module.module)).verify()
        self.assertIn('call void @"printd"(i32 1)', str(ir_module.module))

    def test_midlevel_lowers_string_literal_to_private_global(self):
        value, llvm_ir = self._lower_expression(parser.Literal('"hello"'))
        self.assertIsInstance(value.type, ir.PointerType)
        self.assertIn('@".str.0" = private unnamed_addr constant', llvm_ir)
        self.assertIn("hello\\00", llvm_ir)

    def test_midlevel_rejects_unresolved_expression_symbols(self):
        ir_module, context, lowerer = self._expression_context()
        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError, "unresolved local variable 'missing'"
        ):
            lowerer.lower_expression(parser.Var("missing"), context)
        with self.assertRaisesRegex(
            midlevel.MidLevelLoweringError, "unresolved function 'missing'"
        ):
            lowerer.lower_expression(parser.Call(parser.Var("missing"), []), context)

    def test_front_tracks_using_import_metadata(self):
        declaration = parser.UsingDecl(item="printd", source='"mylib.ih"', alias="printer")
        handoff = higher.front(parser.Program(declarations=[declaration])).process()
        expected = [{"kind": "using", "item": "printd", "source": '"mylib.ih"', "alias": "printer"}]
        self.assertEqual(handoff["ir"]["imports"], expected)

    def test_midlevel_rejects_asm_block_with_explicit_diagnostic(self):
        asm = parser.AsmBlock(ret_type=None, name=None, params=[], lines=[], is_function=False)
        prepass, lowerer = _lower(_fn([asm], ret_type="void", name="with_asm"))
        with self.assertRaisesRegex(
            midlevel.UnsupportedMidLevelLoweringError,
            "unsupported statement node 'AsmBlock'",
        ):
            lowerer.lower_function(prepass.ast.declarations[0])


if __name__ == "__main__":
    unittest.main()
