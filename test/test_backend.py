import os
import shutil
import tempfile
import unittest

from llvmlite import ir

from revised_codegen import backend


class BackendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "gcc is not available")
    def test_build_executable_links_and_runs_llvm_module(self):
        module = ir.Module(name="hello")
        main_type = ir.FunctionType(ir.IntType(32), [])
        main = ir.Function(module, main_type, name="main")
        builder = ir.IRBuilder(main.append_basic_block("entry"))
        builder.ret(ir.Constant(ir.IntType(32), 7))
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "hello")
            result = backend.build_executable(module, output, runtime_source="")
            self.assertEqual(result, output)
            self.assertTrue(os.path.isfile(output))
            status = os.system(f"'{output}' >/dev/null 2>&1")
            self.assertEqual(os.waitstatus_to_exitcode(status), 7)

    def test_emit_object_returns_elf_bytes(self):
        module = ir.Module(name="obj")
        function = ir.Function(
            module, ir.FunctionType(ir.IntType(32), []), name="answer"
        )
        builder = ir.IRBuilder(function.append_basic_block("entry"))
        builder.ret(ir.Constant(ir.IntType(32), 42))
        data = backend.emit_object(module)
        self.assertTrue(data.startswith(b"\x7fELF"))
        self.assertGreater(len(data), 100)

    def test_emit_object_rejects_invalid_module(self):
        with self.assertRaises(backend.BackendError):
            backend.emit_object("this is not llvm ir")

    @unittest.skipUnless(shutil.which("gcc"), "gcc is not available")
    def test_variadic_shim_calls_implementation(self):
        module = ir.Module(name="varargs")
        va_type = ir.PointerType(ir.IntType(8))
        impl_type = ir.FunctionType(
            ir.VoidType(), [va_type, va_type]
        )
        impl = ir.Function(module, impl_type, name="emit_impl")
        impl_builder = ir.IRBuilder(impl.append_basic_block("entry"))
        impl_builder.ret_void()

        emit_type = ir.FunctionType(
            ir.VoidType(), [va_type], var_arg=True
        )
        emit = ir.Function(module, emit_type, name="emit")
        main_type = ir.FunctionType(ir.IntType(32), [])
        main = ir.Function(module, main_type, name="main")
        builder = ir.IRBuilder(main.append_basic_block("entry"))
        text = builder.alloca(ir.ArrayType(ir.IntType(8), 2), name="text")
        builder.store(
            ir.Constant(ir.ArrayType(ir.IntType(8), 2), bytearray(b"x\0")), text
        )
        builder.call(
            emit,
            [builder.bitcast(text, va_type), ir.Constant(ir.IntType(32), 5)],
        )
        builder.ret(ir.Constant(ir.IntType(32), 0))

        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "varargs")
            backend.build_executable(
                module,
                output,
                runtime_source="",
                variadic_functions=[
                    {
                        "name": "emit",
                        "impl_name": "emit_impl",
                        "ret_type": "void",
                        "params": [("string", "fmt"), ("...", "...")],
                    }
                ],
            )
            status = os.system(f"'{output}' >/dev/null 2>&1")
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)


if __name__ == "__main__":
    unittest.main()
