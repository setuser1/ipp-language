import unittest

from llvmlite import ir

import type_lowering


def _builder():
    module = ir.Module(name="type_lowering_test")
    function = ir.Function(
        module,
        ir.FunctionType(ir.VoidType(), []),
        name="convert",
    )
    return ir.IRBuilder(function.append_basic_block("entry"))


class TypeLoweringTests(unittest.TestCase):
    def test_cast_value_uses_signed_or_unsigned_integer_extension(self):
        builder = _builder()
        value = ir.Constant(ir.IntType(8), 1)

        signed = type_lowering.cast_value(
            value,
            ir.IntType(32),
            unsigned=False,
            builder=builder,
        )
        unsigned = type_lowering.cast_value(
            value,
            ir.IntType(32),
            unsigned=True,
            builder=builder,
        )

        self.assertEqual(signed.type, ir.IntType(32))
        self.assertEqual(unsigned.type, ir.IntType(32))
        self.assertIn("sext i8 1 to i32", str(builder.block))
        self.assertIn("zext i8 1 to i32", str(builder.block))

    def test_cast_value_preserves_integer_float_and_pointer_conversions(self):
        builder = _builder()
        integer = ir.Constant(ir.IntType(32), 7)
        floating = ir.Constant(ir.DoubleType(), 1.5)
        source_pointer = ir.Constant(ir.PointerType(ir.IntType(8)), None)

        signed_float = type_lowering.cast_value(
            integer,
            ir.DoubleType(),
            unsigned=False,
            builder=builder,
        )
        unsigned_float = type_lowering.cast_value(
            integer,
            ir.DoubleType(),
            unsigned=True,
            builder=builder,
        )
        signed_integer = type_lowering.cast_value(
            floating,
            ir.IntType(32),
            unsigned=False,
            builder=builder,
            target_unsigned=False,
        )
        unsigned_integer = type_lowering.cast_value(
            floating,
            ir.IntType(32),
            unsigned=False,
            builder=builder,
            target_unsigned=True,
        )
        converted_pointer = type_lowering.cast_value(
            source_pointer,
            ir.PointerType(ir.IntType(32)),
            unsigned=False,
            builder=builder,
        )

        self.assertEqual(signed_float.type, ir.DoubleType())
        self.assertEqual(unsigned_float.type, ir.DoubleType())
        self.assertEqual(signed_integer.type, ir.IntType(32))
        self.assertEqual(unsigned_integer.type, ir.IntType(32))
        self.assertEqual(converted_pointer.type, ir.PointerType(ir.IntType(32)))
        instructions = str(builder.block)
        self.assertIn("sitofp i32 7 to double", instructions)
        self.assertIn("uitofp i32 7 to double", instructions)
        self.assertEqual(signed_integer.opname, "fptosi")
        self.assertEqual(unsigned_integer.opname, "fptoui")
        self.assertIn("bitcast i8* null to i32*", instructions)

    def test_coerce_pair_promotes_mixed_numeric_operands(self):
        builder = _builder()

        left, right = type_lowering.coerce_pair(
            ir.Constant(ir.IntType(32), 1),
            ir.Constant(ir.IntType(64), 2),
            left_unsigned=False,
            right_unsigned=False,
            builder=builder,
        )

        self.assertEqual(left.type, ir.IntType(64))
        self.assertEqual(right.type, ir.IntType(64))
        self.assertIn("sext i32 1 to i64", str(builder.block))

    def test_common_value_type_rejects_incompatible_types(self):
        with self.assertRaisesRegex(ValueError, "incompatible conditional expression"):
            type_lowering.common_value_type(
                ir.PointerType(),
                ir.DoubleType(),
            )

    def test_pointee_type_maps_pointer_and_string_types(self):
        self.assertEqual(type_lowering.pointee_type("int *"), ir.IntType(32))
        self.assertEqual(type_lowering.pointee_type("string"), ir.IntType(8))
        self.assertIsNone(type_lowering.pointee_type("int"))

    def test_type_classification_handles_unsigned_and_numeric_types(self):
        self.assertTrue(type_lowering.is_numeric_type(ir.DoubleType()))
        self.assertTrue(type_lowering.is_unsigned_type(" unsigned int "))
        self.assertFalse(type_lowering.is_unsigned_type("int"))


if __name__ == "__main__":
    unittest.main()
