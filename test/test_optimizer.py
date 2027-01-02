import unittest

from codegen.optimizer import Optimizer

from revised_codegen import higher, midlevel
from parser import Binary, Compound, Function, Literal, Program, Return, StructDef


def _bin(op, left, right):
    return Binary(op=op, left=Literal(value=left), right=Literal(value=right))


def _fn(expr, ret_type="int", name="test"):
    return Function(ret_type=ret_type, name=name, params=[], body=Compound(stmts=[Return(expr=expr)]))


def _optimizer(*declarations):
    return Optimizer(Program(declarations=list(declarations)), structor=None)


def _lowered_ir(expr, ret_type):
    function = _fn(expr, ret_type)
    _optimizer(function).optimize()
    prepass = higher.front(Program(declarations=[function]))
    prepass.process()
    midlevel.MidLevelLowerer(prepass.ir_module).lower_function(function)
    return str(prepass.ir_module.module)


class OptimizerTests(unittest.TestCase):
    def test_optimizer_runs_passes_in_declared_order(self):
        names = "collect_typedefs collect_static_symbols resolve_typedefs constant_fold dead_code "
        names += "struct_layout padding_analysis cache_line_analysis remove_unused_symbols "
        names += "return_path_validation"
        self.assertEqual([item.name for item in _optimizer().passes], names.split())

    def test_optimizer_records_ast_change_results_for_passes(self):
        opt = _optimizer(_fn(_bin("+", "1", "2"), name="answer"))
        opt.optimize()
        self.assertTrue(opt.pass_results["constant_fold"])
        self.assertFalse(opt.pass_results["struct_layout"])

    def test_constant_fold_replaces_return_expression(self):
        function = _fn(_bin("+", "1", "2"), name="answer")
        result = _optimizer(function).optimize()
        folded = function.body.stmts[0].expr
        self.assertIsInstance(folded, Literal)
        self.assertEqual(folded.value, 3)
        self.assertTrue(any("Constant fold" in change for change in result.changes))

    def test_dead_code_pass_removes_adjacent_empty_compounds(self):
        body = Compound(stmts=[Compound(stmts=[]), Compound(stmts=[])])
        function = Function(ret_type="void", name="empty", params=[], body=body)
        _optimizer(function).optimize()
        self.assertEqual(body.stmts, [])

    def test_struct_layout_analysis_records_padding_without_replacing_ast(self):
        struct = StructDef(name="Padded", fields=[("char", "first"), ("int", "second")])
        program = Program(declarations=[struct])
        layout = Optimizer(program, structor=None).optimize().layouts["Padded"]
        self.assertIs(program.declarations[0], struct)
        self.assertEqual([field.name for field in layout.fields], ["first", "second"])
        self.assertEqual((layout.fields[1].offset, layout.padding_bytes), (4, 3))

    def test_unsupported_constant_expression_is_left_unchanged(self):
        expression = _bin("/", "1", "0")
        function = _fn(expression, name="zero_division")
        _optimizer(function).optimize()
        self.assertIs(function.body.stmts[0].expr, expression)

    def test_constant_folded_float_remains_lowerable(self):
        self.assertIn("ret double", _lowered_ir(_bin("+", "1.5", "2.5"), "double"))

    def test_constant_fold_preserves_float_literal_precision(self):
        llvm_ir = _lowered_ir(_bin("+", "1.25f", "2.25f"), "float")
        self.assertIn("ret float", llvm_ir)
        self.assertNotIn("fptrunc", llvm_ir)

    def test_constant_fold_preserves_large_integer_width(self):
        self.assertIn("ret i64 2147483648", _lowered_ir(_bin("+", "2147483648", "0"), "long"))

    def test_large_integer_division_folds_exactly(self):
        function = _fn(_bin("/", "9007199254740993", "1"), "long")
        _optimizer(function).optimize()
        self.assertEqual(function.body.stmts[0].expr.value, 9007199254740993)
