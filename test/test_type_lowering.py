import unittest

from llvmlite import ir

from revised_codegen import type_lowering as tl

I8, I32, I64 = ir.IntType(8), ir.IntType(32), ir.IntType(64)
D, P8, P32 = ir.DoubleType(), ir.PointerType(I8), ir.PointerType(I32)


def _builder():
    fn = ir.Function(ir.Module(name="test"), ir.FunctionType(ir.VoidType(), []), name="convert")
    return ir.IRBuilder(fn.append_basic_block("entry"))


class TypeLoweringTests(unittest.TestCase):
    def test_cast_value_uses_signed_or_unsigned_integer_extension(self):
        b = _builder()
        s, u = (tl.cast_value(ir.Constant(I8, 1), I32, flag, b) for flag in (False, True))
        self.assertEqual((s.type, u.type), (I32, I32))
        self.assertIn("sext i8 1 to i32", str(b.block))
        self.assertIn("zext i8 1 to i32", str(b.block))

    def test_cast_value_preserves_integer_float_and_pointer_conversions(self):
        b = _builder()
        i, d, p = ir.Constant(I32, 7), ir.Constant(D, 1.5), ir.Constant(P8, None)
        ftypes = [tl.cast_value(i, D, flag, b).type for flag in (False, True)]
        si = tl.cast_value(d, I32, False, b, target_unsigned=False)
        ui = tl.cast_value(d, I32, False, b, target_unsigned=True)
        cp = tl.cast_value(p, P32, False, b)
        self.assertEqual(ftypes, [D, D])
        self.assertEqual((si.type, ui.type, cp.type), (I32, I32, P32))
        text = str(b.block)
        self.assertIn("sitofp i32 7 to double", text)
        self.assertIn("uitofp i32 7 to double", text)
        self.assertEqual((si.opname, ui.opname), ("fptosi", "fptoui"))
        self.assertIn("bitcast i8* null to i32*", text)

    def test_coerce_pair_promotes_mixed_numeric_operands(self):
        b = _builder()
        left, right = tl.coerce_pair(ir.Constant(I32, 1), ir.Constant(I64, 2), False, False, b)
        self.assertEqual((left.type, right.type), (I64, I64))
        self.assertIn("sext i32 1 to i64", str(b.block))

    def test_common_value_type_rejects_incompatible_types(self):
        with self.assertRaisesRegex(ValueError, "incompatible conditional expression"):
            tl.common_value_type(ir.PointerType(), D)

    def test_pointee_type_maps_pointer_and_string_types(self):
        self.assertEqual((tl.pointee_type("int *"), tl.pointee_type("string")), (I32, I8))
        self.assertIsNone(tl.pointee_type("int"))

    def test_type_classification_handles_unsigned_and_numeric_types(self):
        self.assertTrue(tl.is_numeric_type(D))
        self.assertTrue(tl.is_unsigned_type(" unsigned int "))
        self.assertFalse(tl.is_unsigned_type("int"))
