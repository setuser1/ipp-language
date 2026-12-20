import unittest

from type_system import llvm_type, normalize_parameter


class TypeSystemTests(unittest.TestCase):
    def test_normalize_parameter_accepts_two_and_three_item_parameters(self):
        self.assertEqual(normalize_parameter(("int", "value")), ("int", "value"))
        self.assertEqual(normalize_parameter(["long", "items", 4]), ("long", "items"))

    def test_normalize_parameter_rejects_malformed_parameters(self):
        for parameter in (("int",), ("int", "value", 1, 2), ("int", 3)):
            with self.subTest(parameter=parameter), self.assertRaises(ValueError):
                normalize_parameter(parameter)

    def test_llvm_type_maps_supported_types_and_normalizes_whitespace(self):
        self.assertEqual(str(llvm_type(" unsigned   int ")), "i32")
        self.assertEqual(str(llvm_type("long")), "i64")
        self.assertEqual(str(llvm_type("char *")), "ptr")

    def test_llvm_type_rejects_unsupported_types(self):
        with self.assertRaisesRegex(ValueError, "unsupported LLVM type"):
            llvm_type("struct Point")


if __name__ == "__main__":
    unittest.main()
