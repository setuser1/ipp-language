"""High-level parse handling for the i++ compiler.

This module bridges the parser AST and the LLVM midlevel lowering pipeline.
It resolves imports through revised_codegen.imports, records lightweight import
metadata, and declares the program's types, functions, globals, and asm entry
points in an LLVM module.
"""

import dataclasses

import error_msgs
import parser

from llvmlite import ir

from revised_codegen import imports, type_system


DYNAM_TYPE = ir.LiteralStructType(
    [ir.PointerType(), ir.IntType(64), ir.IntType(64), ir.IntType(64)]
)

# Known C library and math prototypes used when the source only includes a
# header.  Each entry is (return type, parameter types, is_variadic).
_BUILTIN_PROTOTYPES = {
    "printf": ("int", ["string"], True),
    "fprintf": ("int", ["void*", "string"], True),
    "sprintf": ("int", ["string", "string"], True),
    "snprintf": ("int", ["string", "unsigned long", "string"], True),
    "scanf": ("int", ["string"], True),
    "puts": ("int", ["string"], False),
    "putchar": ("int", ["int"], False),
    "getchar": ("int", [], False),
    "strlen": ("unsigned long", ["string"], False),
    "strcmp": ("int", ["string", "string"], False),
    "strcpy": ("string", ["string", "string"], False),
    "strcat": ("string", ["string", "string"], False),
    "strdup": ("string", ["string"], False),
    "malloc": ("void*", ["unsigned long"], False),
    "calloc": ("void*", ["unsigned long", "unsigned long"], False),
    "realloc": ("void*", ["void*", "unsigned long"], False),
    "free": ("void", ["void*"], False),
    "exit": ("void", ["int"], False),
    "sqrt": ("double", ["double"], False),
    "pow": ("double", ["double", "double"], False),
    "atan2": ("double", ["double", "double"], False),
    "atan2f": ("float", ["float", "float"], False),
    "cos": ("double", ["double"], False),
    "sin": ("double", ["double"], False),
    "cosf": ("float", ["float"], False),
    "sinf": ("float", ["float"], False),
    "fabs": ("double", ["double"], False),
}

_PRIMITIVE_CALLS = {"len", "va_start", "va_arg", "va_end"}


def _walk_nodes(node):
    """Yield every parser AST node reachable from *node*."""
    if node is None or not isinstance(node, parser.Node):
        return
    yield node
    if not dataclasses.is_dataclass(node):
        return
    for field_info in dataclasses.fields(node):
        value = getattr(node, field_info.name)
        yield from _walk_value(value)


def _walk_value(value):
    if isinstance(value, parser.Node):
        yield from _walk_nodes(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_value(item)


class IRModule:
    """LLVM module and symbol table for the lowering pipeline."""

    def __init__(self, source_path=None, name="module", target_triple=""):
        self.source_path = source_path
        self.module = ir.Module(name=name)
        if target_triple:
            self.module.triple = target_triple

        self.imports = []
        self.functions = {}
        self.externals = {}
        self.declarations = []
        self.globals = []
        self.metadata = {}

        self.typedefs = {}
        self.struct_defs = {}
        self.struct_types = {}
        self.enum_constants = {}
        self.global_variables = {}
        self.global_types = {}
        self.global_initializers = []
        self.variadic_impls = {}
        self.variadic_functions = []
        self.asm_blocks = []
        self.includes = []
        self.resolution = None

    def add_function(self, name, return_type, parameter_types, parameter_names=()):
        """Declare a function in the LLVM module and return its LLVM value."""
        if name in self.module.globals:
            raise ValueError(f"duplicate LLVM symbol: {name}")
        if parameter_names and len(parameter_names) != len(parameter_types):
            raise ValueError("parameter_names must match parameter_types")

        function_type = ir.FunctionType(return_type, parameter_types)
        function = ir.Function(self.module, function_type, name=name)
        for argument, parameter_name in zip(function.args, parameter_names):
            argument.name = parameter_name
        self.functions[name] = function
        return function

    def add_variadic_function(self, name, return_type, parameter_types, parameter_names=()):
        """Declare a C variadic public function and its fixed-argument implementation."""
        if name in self.module.globals:
            raise ValueError(f"duplicate LLVM symbol: {name}")
        if len(parameter_names) != len(parameter_types):
            raise ValueError("parameter_names must match parameter_types")

        public_type = ir.FunctionType(return_type, parameter_types, var_arg=True)
        public = ir.Function(self.module, public_type, name=name)
        for argument, parameter_name in zip(public.args, parameter_names):
            argument.name = parameter_name
        self.functions[name] = public

        impl_name = f"{name}__impl"
        impl_type = ir.FunctionType(
            return_type, list(parameter_types) + [ir.PointerType()]
        )
        impl = ir.Function(self.module, impl_type, name=impl_name)
        for argument, parameter_name in zip(impl.args, parameter_names):
            argument.name = parameter_name
        impl.args[-1].name = "__va_list"
        self.variadic_impls[name] = impl
        return public, impl

    def declare_external(self, name, return_type, parameter_types, var_arg=False):
        """Declare an external C function once and return its LLVM function."""
        existing = self.functions.get(name)
        if existing is not None:
            return existing
        function_type = ir.FunctionType(return_type, parameter_types, var_arg=var_arg)
        function = ir.Function(self.module, function_type, name=name)
        self.functions[name] = function
        self.externals[name] = function
        return function

    def add_global(self, name, value_type, initializer=None, constant=False):
        """Create a global variable and return it."""
        if name in self.module.globals:
            raise ValueError(f"duplicate LLVM symbol: {name}")
        global_value = ir.GlobalVariable(self.module, value_type, name=name)
        if constant:
            global_value.global_constant = True
        if initializer is not None:
            global_value.initializer = initializer
        else:
            global_value.initializer = ir.Constant(value_type, None)
        self.global_variables[name] = global_value
        return global_value

    def to_dict(self):
        return {
            "kind": "module",
            "source_path": self.source_path,
            "imports": self.imports,
            "functions": [
                {
                    "kind": "function",
                    "name": name,
                    "signature": str(function.function_type),
                    "params": [argument.name for argument in function.args],
                }
                for name, function in self.functions.items()
            ],
            "declarations": self.declarations,
            "globals": self.globals,
            "metadata": self.metadata,
            "llvm_ir": str(self.module),
        }


class front:
    """Semantic prepass that prepares an IR handoff."""

    def __init__(self, ast, source_path=None, resolved=None, preprocess=None):
        from structurer import CoreProgram

        if isinstance(ast, CoreProgram):
            if resolved is None:
                resolved = ast.resolution
            ast = ast.program
        self.ast = ast
        self.original_ast = ast
        self.source_path = source_path
        self._resolved = resolved
        self._preprocess = preprocess
        self.tracked_plibs = {}
        self.alias_to_lib = {}
        self.specific_imports = {}
        self.exposed_libs = set()
        self.exposed_funcs = {}
        self.used_in_main = {}
        self.namespace_imports = set()
        self._scoped_var_imports = {}
        self._alias_to_lib = self.alias_to_lib
        self._specific_imports = self.specific_imports
        self._exposed_libs = self.exposed_libs
        self._exposed_funcs = self.exposed_funcs
        self.ir_module = IRModule(source_path=source_path)

    def track_imports(self):
        """Collect using-declaration metadata."""
        if self._resolved is not None:
            self.ir_module.imports = list(self._resolved.imports)
            for item in self._resolved.imports:
                self.tracked_plibs.setdefault(item["source"], item["source"])
            return
        for decl in getattr(self.ast, "declarations", ()):
            if isinstance(decl, parser.UsingDecl):
                self.ir_module.imports.append(
                    {
                        "kind": "using",
                        "item": decl.item,
                        "source": decl.source,
                        "alias": decl.alias,
                    }
                )
                self.tracked_plibs.setdefault(decl.source, decl.source)

    def validate_exposes(self):
        """Placeholder for future expose/import policy checks."""

    def scan_main_dependencies(self, node):
        """Walk the AST and collect main-program usage metadata."""
        self.used_in_main = {}
        if node is None:
            return self.used_in_main

        for current in _walk_nodes(node):
            if isinstance(current, parser.Function):
                self.used_in_main.setdefault("functions", []).append(current.name)
            elif isinstance(current, parser.Call):
                callee = current.callee
                name = getattr(callee, "name", None) or getattr(callee, "symbol", None)
                if name is not None:
                    self.used_in_main.setdefault("calls", []).append(name)
            elif isinstance(current, parser.LibAccess):
                self.used_in_main.setdefault("lib_access", []).append(current.symbol)
            elif isinstance(current, parser.Include):
                self.used_in_main.setdefault("includes", []).append(
                    getattr(current, "path", None)
                )
        return self.used_in_main

    # ------------------------------------------------------------------ types

    def _resolve_type_name(self, type_name):
        resolved = type_system.resolve_typedef_name(type_name, self.ir_module.typedefs)
        return type_system.normalize_type_name(resolved)

    def _ir_type(self, type_name):
        resolved = self._resolve_type_name(type_name)
        if resolved.startswith("dynam "):
            return DYNAM_TYPE
        if resolved.endswith("*"):
            return ir.PointerType()
        base = resolved
        if base.startswith("struct "):
            base = base[7:].strip()
        elif base.startswith("union "):
            base = base[6:].strip()
        if base in self.ir_module.struct_types:
            return self.ir_module.struct_types[base]
        if resolved == "variant":
            raise ValueError("unsupported LLVM type: variant")
        return type_system.llvm_type(resolved)

    def _array_shape(self, node):
        dims = []
        if getattr(node, "dimensions", None):
            dims = list(node.dimensions)
        elif getattr(node, "array_size", None) is not None:
            size = node.array_size
            dims = list(size) if isinstance(size, list) else [size]
        if not dims:
            return None
        resolved_dims = []
        initializer = getattr(node, "initializer", None)
        for index, dim in enumerate(dims):
            if isinstance(dim, str):
                try:
                    dim = int(dim, 0)
                except ValueError:
                    dim = self.ir_module.enum_constants.get(dim)
            if dim is None:
                dim = self._infer_dimension(initializer, index)
            if not isinstance(dim, int) or dim <= 0:
                raise ValueError(
                    f"cannot determine array size for '{node.name}'"
                )
            resolved_dims.append(dim)
        return resolved_dims

    def _infer_dimension(self, initializer, depth):
        current = initializer
        for _ in range(depth):
            if isinstance(current, parser.InitList) and current.elements:
                current = current.elements[0]
            else:
                current = None
                break
        if isinstance(current, parser.InitList):
            return len(current.elements)
        if isinstance(current, parser.Literal) and isinstance(current.value, str):
            if current.value.startswith('"'):
                try:
                    return len(ast_literal_eval(current.value)) + 1
                except (SyntaxError, ValueError):
                    return len(current.value) - 1
        return None

    def _declaration_type(self, node):
        element_type = self._ir_type(node.var_type)
        shape = self._array_shape(node)
        if not shape:
            return element_type
        array_type = element_type
        for dim in reversed(shape):
            array_type = ir.ArrayType(array_type, dim)
        return array_type

    def _prepare_types(self):
        for decl in getattr(self.ast, "declarations", ()):
            if isinstance(decl, parser.Typedef):
                self.ir_module.typedefs[decl.alias] = decl.actual_type
                self.ir_module.declarations.append(
                    {
                        "kind": "typedef",
                        "alias": decl.alias,
                        "actual_type": decl.actual_type,
                    }
                )
            elif isinstance(decl, parser.StructDef):
                name = decl.name or "<anonymous>"
                self.ir_module.struct_defs[name] = decl
                struct_type = ir.global_context.get_identified_type(
                    f"struct.{name}"
                )
                self.ir_module.struct_types[name] = struct_type
            elif isinstance(decl, parser.UnionDef):
                name = decl.name or "<anonymous>"
                self.ir_module.struct_defs[name] = decl
                if name not in self.ir_module.struct_types:
                    self.ir_module.struct_types[name] = ir.global_context.get_identified_type(
                        f"union.{name}"
                    )
            elif isinstance(decl, parser.EnumDef):
                counter = 0
                for item in decl.values:
                    if len(item) == 2:
                        name, value = item
                    else:
                        name, value = item[0], None
                    if value is not None:
                        if isinstance(value, str):
                            try:
                                counter = int(value, 0)
                            except ValueError:
                                counter = self.ir_module.enum_constants.get(value, counter)
                        else:
                            counter = int(value)
                    self.ir_module.enum_constants[name] = counter
                    counter += 1

        # Fill struct bodies after all names and typedefs are known.
        for name, decl in self.ir_module.struct_defs.items():
            struct_type = self.ir_module.struct_types.get(name)
            if struct_type is None:
                continue
            if isinstance(decl, parser.UnionDef):
                # Model a union as a struct whose first field covers storage.
                field_types = []
                for field_type, _ in decl.fields:
                    try:
                        field_types.append(self._ir_type(field_type))
                    except ValueError:
                        continue
                if not field_types:
                    field_types = [ir.IntType(8)]
                if not getattr(struct_type, "is_opaque", True):
                    continue
                struct_type.set_body(field_types[0])
                continue
            field_types = [
                self._ir_type(field_type) for field_type, _ in decl.fields
            ]
            if getattr(struct_type, "is_opaque", True):
                struct_type.set_body(*field_types)

    # ------------------------------------------------------------- declarations

    def _declare_functions(self):
        for decl in getattr(self.ast, "declarations", ()):
            if isinstance(decl, parser.Function):
                self._declare_function(decl)
            elif isinstance(decl, parser.AsmBlock):
                self._declare_asm(decl)
            elif isinstance(decl, parser.Declaration):
                if "(prototype)" in decl.var_type or "(func prototype)" in decl.var_type:
                    continue
                self._declare_global(decl)

    def _declare_function(self, decl):
        params = list(decl.params)
        variadic = bool(params) and params[-1][0] == "..."
        if variadic:
            named_params = [
                type_system.normalize_parameter(param)
                for param in params
                if param[0] != "..."
            ]
            parameter_types = [
                self._ir_type(parameter_type) for parameter_type, _ in named_params
            ]
            parameter_names = [name for _, name in named_params]
            return_type = self._ir_type(decl.ret_type)
            public, _ = self.ir_module.add_variadic_function(
                decl.name, return_type, parameter_types, parameter_names
            )
            self.ir_module.variadic_functions.append(
                {
                    "name": decl.name,
                    "impl_name": f"{decl.name}__impl",
                    "ret_type": decl.ret_type,
                    "params": [list(param[:2]) for param in params],
                }
            )
            self.ir_module.declarations.append(
                {
                    "kind": "function",
                    "name": decl.name,
                    "ret_type": decl.ret_type,
                    "params": decl.params,
                }
            )
            return public
        normalized_params = [
            type_system.normalize_parameter(parameter) for parameter in params
        ]
        return_type = self._ir_type(decl.ret_type)
        parameter_types = [
            self._ir_type(parameter_type)
            for parameter_type, _ in normalized_params
        ]
        parameter_names = [name for _, name in normalized_params]
        function = self.ir_module.add_function(
            decl.name, return_type, parameter_types, parameter_names
        )
        self.ir_module.declarations.append(
            {
                "kind": "function",
                "name": decl.name,
                "ret_type": decl.ret_type,
                "params": decl.params,
            }
        )
        return function

    def _declare_asm(self, decl):
        if not (decl.is_function and decl.name):
            return
        normalized_params = [
            type_system.normalize_parameter(parameter)
            for parameter in decl.params
            if parameter[0] != "..."
        ]
        return_type = self._ir_type(decl.ret_type or "void")
        parameter_types = [
            self._ir_type(parameter_type)
            for parameter_type, _ in normalized_params
        ]
        parameter_names = [name for _, name in normalized_params]
        self.ir_module.declare_external(
            decl.name, return_type, parameter_types
        )
        if decl.name in self.ir_module.functions:
            function = self.ir_module.functions[decl.name]
            for argument, parameter_name in zip(function.args, parameter_names):
                argument.name = parameter_name

    def _record_global_declaration(self, decl):
        self.ir_module.globals.append(
            {
                "kind": "declaration",
                "name": decl.name,
                "type": decl.var_type,
                "initializer": getattr(decl, "initializer", None),
            }
        )
        self.ir_module.declarations.append(
            {"kind": "declaration", "name": decl.name, "type": decl.var_type}
        )

    def _declare_global(self, decl):
        if decl.var_type.startswith("dynam ") or self._array_shape(decl):
            # Arrays and dynamic arrays are initialized by the mid-level pass.
            value_type = self._declaration_type(decl)
            self.ir_module.global_types[decl.name] = self._resolve_type_name(decl.var_type)
            self.ir_module.add_global(decl.name, value_type, None)
            self.ir_module.global_initializers.append(decl)
            self._record_global_declaration(decl)
            return value_type
        value_type = self._ir_type(decl.var_type)
        resolved_type = self._resolve_type_name(decl.var_type)
        self.ir_module.global_types[decl.name] = resolved_type
        initializer = self._constant_initializer(decl, value_type)
        if initializer is None:
            self.ir_module.global_initializers.append(decl)
            initializer = ir.Constant(value_type, None)
        global_value = self.ir_module.add_global(
            decl.name, value_type, initializer
        )
        self._record_global_declaration(decl)
        return global_value

    def _constant_initializer(self, decl, value_type):
        initializer = getattr(decl, "initializer", None)
        if initializer is None:
            return ir.Constant(value_type, None)
        if isinstance(initializer, parser.InitList):
            return self._constant_init_list(initializer, value_type)
        if isinstance(initializer, parser.Literal) and isinstance(
            initializer.value, str
        ):
            value = initializer.value
            if value.startswith('"'):
                return None
            try:
                if value.startswith("'"):
                    char = ast_literal_eval(value)
                    if isinstance(value_type, ir.IntType):
                        return ir.Constant(value_type, ord(char))
                    return None
                if "." in value or "e" in value.lower():
                    number = float(value.rstrip("fFlL"))
                    if isinstance(value_type, (ir.FloatType, ir.DoubleType)):
                        return ir.Constant(value_type, number)
                    return None
                number = int(value.rstrip("uUlL"), 0)
                if isinstance(value_type, ir.IntType):
                    return ir.Constant(value_type, number)
                return None
            except (SyntaxError, ValueError):
                return None
        if isinstance(initializer, parser.Unary) and initializer.op == "-":
            inner = self._constant_initializer(
                parser.Declaration(decl.var_type, decl.name, initializer.operand),
                value_type,
            )
            if isinstance(inner, ir.Constant) and isinstance(
                value_type, (ir.IntType, ir.FloatType, ir.DoubleType)
            ):
                value = inner.constant
                if value is not None and not isinstance(value, (ir.Constant, ir.Value)):
                    try:
                        return ir.Constant(value_type, -value)
                    except TypeError:
                        pass
            return None
        return None

    def _constant_init_list(self, init_list, value_type):
        if not isinstance(value_type, ir.ArrayType):
            return None
        elements = []
        for index in range(value_type.count):
            if index < len(init_list.elements):
                element = init_list.elements[index]
                element_type = value_type.element
                if isinstance(element, parser.InitList):
                    constant = self._constant_init_list(element, element_type)
                elif isinstance(element, parser.Literal):
                    constant = self._constant_initializer(
                        parser.Declaration("", "", element), element_type
                    )
                else:
                    constant = None
                if constant is None:
                    constant = ir.Constant(element_type, None)
                elements.append(constant)
            else:
                elements.append(ir.Constant(value_type.element, None))
        return ir.Constant(value_type, elements)

    def _declare_external_calls(self):
        for decl in getattr(self.ast, "declarations", ()):
            if not isinstance(decl, parser.Function):
                continue
            for node in _walk_nodes(decl.body):
                if not isinstance(node, parser.Call):
                    continue
                callee = node.callee
                if not isinstance(callee, parser.Var):
                    continue
                name = callee.name
                if name in self.ir_module.functions:
                    continue
                if name in _PRIMITIVE_CALLS:
                    continue
                if name in self.ir_module.enum_constants:
                    continue
                if name in _BUILTIN_PROTOTYPES:
                    ret_type, params, var_arg = _BUILTIN_PROTOTYPES[name]
                    try:
                        return_type = self._ir_type(ret_type)
                        parameter_types = [self._ir_type(item) for item in params]
                    except ValueError:
                        continue
                    self.ir_module.declare_external(
                        name, return_type, parameter_types, var_arg=var_arg
                    )
                    continue
                arg_types = []
                for argument in node.args:
                    arg_types.append(self._infer_expression_ir_type(argument))
                self.ir_module.declare_external(
                    name, ir.IntType(32), arg_types
                )

    def _infer_expression_ir_type(self, node):
        if isinstance(node, parser.Literal) and isinstance(node.value, str):
            value = node.value
            if value.startswith('"'):
                return ir.PointerType()
            if value.startswith("'"):
                return ir.IntType(8)
            if "." in value or "e" in value.lower():
                return ir.FloatType() if value.lower().endswith("f") else ir.DoubleType()
            return ir.IntType(64 if value.lower().endswith("ll") else 32)
        if isinstance(node, parser.Cast):
            try:
                return self._ir_type(node.cast_type)
            except ValueError:
                return ir.IntType(32)
        if isinstance(node, parser.Literal) and isinstance(node.value, int):
            return ir.IntType(32)
        return ir.IntType(32)

    def _lower_node(self, node):
        """Lower one top-level AST node into the IR handoff payload."""
        if node is None:
            return None

        if isinstance(node, parser.Function):
            return {
                "kind": "function",
                "name": node.name,
                "ret_type": node.ret_type,
                "params": node.params,
            }

        if isinstance(node, parser.Declaration):
            return {"kind": "declaration", "name": node.name, "type": node.var_type}

        if isinstance(node, parser.UsingDecl):
            return {
                "kind": "using",
                "item": node.item,
                "source": node.source,
                "alias": node.alias,
            }

        if isinstance(node, parser.SpaceDecl):
            return {"kind": "space", "name": node.name}

        if isinstance(node, parser.Include):
            return {"kind": "include", "path": getattr(node, "path", None)}

        if isinstance(node, parser.Compound):
            return {"kind": "compound", "stmt_count": len(node.stmts)}

        return {"kind": node.__class__.__name__.lower()}

    def lower_to_ir(self):
        """Lower the parsed AST into an IR-style payload while retaining metadata."""
        if self.ir_module is None:
            self.ir_module = IRModule(source_path=self.source_path)

        self.ir_module.metadata = {
            "phase": "lowering_handoff_template",
            "source_path": self.source_path,
            "tracked_plibs": list(self.tracked_plibs.keys()),
            "used_in_main": self.used_in_main,
        }

        for decl in getattr(self.ast, "declarations", ()):
            if isinstance(decl, (parser.Typedef, parser.StructDef, parser.UnionDef,
                                 parser.EnumDef, parser.Include, parser.Define)):
                continue
            lowered = self._lower_node(decl)
            if lowered is not None and not isinstance(decl, parser.AsmBlock):
                self.ir_module.globals.append(lowered)

        return self.ir_module.to_dict()

    def process(self, structor=None):
        """Run the semantic prepass and return the lowering handoff payload."""
        self.structor = structor
        if self._resolved is None:
            self._resolved = imports.resolve_ast(
                self.original_ast,
                source_path=self.source_path,
                preprocess=self._preprocess,
            )
        self.ast = self._resolved.program
        self.ir_module.resolution = self._resolved
        self.ir_module.asm_blocks = list(self._resolved.asm_blocks)
        self.ir_module.globals = []
        self.track_imports()
        self.validate_exposes()
        self.scan_main_dependencies(self.original_ast)

        self._prepare_types()
        self._declare_functions()
        self._declare_external_calls()
        for decl in getattr(self.ast, "declarations", ()):
            if isinstance(decl, parser.Include):
                self.ir_module.includes.append(decl)

        ir_handoff = self.lower_to_ir()

        self.alias_to_lib = dict(self._resolved.alias_to_lib)
        self._alias_to_lib = self.alias_to_lib
        self.specific_imports = dict(self._resolved.specific_imports)
        self._specific_imports = self.specific_imports
        self.exposed_funcs = dict(self._resolved.exposed_funcs)
        self._exposed_funcs = self.exposed_funcs
        self.exposed_libs = set(self._resolved.exposed_funcs.values())

        return {
            "main_ast": self.original_ast,
            "resolved_ast": self.ast,
            "ir": ir_handoff,
            "tracked_plibs": self.tracked_plibs,
            "alias_to_lib": self.alias_to_lib,
            "specific_imports": self.specific_imports,
            "exposed_libs": self.exposed_libs,
            "exposed_funcs": self.exposed_funcs,
            "used_in_main": self.used_in_main,
            "lowering_metadata": self.ir_module.metadata,
        }


def ast_literal_eval(value):
    import ast

    return ast.literal_eval(value)


class error(Exception):
    def __init__(self, ErrorType, message, ErrorCode=None):
        self.ErrorType = ErrorType
        self.ErrorCode = ErrorCode
        self.message = message
        super().__init__(self.message)

    def assert_error(self):
        fallback = self.message or "An unknown compiler error occurred"
        message = error_msgs.get_error_msg(self.ErrorCode, fallback)
        raise self.ErrorType(message)
