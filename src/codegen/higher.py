"""High-level parse handling for the i++ compiler.

This module bridges the parser AST and the LLVM midlevel lowering pipeline.
It keeps lightweight import metadata while declaring parser functions in an
LLVM module.
"""

import error_msgs
import parser
import type_system

from llvmlite import ir


class IRModule:
    """LLVM module and symbol table for the lowering pipeline."""

    def __init__(self, source_path=None, name="module", target_triple=""):
        self.source_path = source_path
        self.module = ir.Module(name=name)
        if target_triple:
            self.module.triple = target_triple

        self.imports = []
        self.functions = {}
        self.declarations = []
        self.globals = []
        self.metadata = {}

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

    def __init__(self, ast, source_path=None):
        self.ast = ast
        self.source_path = source_path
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

        def visit(current):
            if isinstance(current, parser.Function):
                self.used_in_main.setdefault("functions", []).append(current.name)
            elif isinstance(current, parser.Call):
                self.used_in_main.setdefault("calls", []).append(
                    getattr(current, "name", None)
                )
            elif isinstance(current, parser.LibAccess):
                self.used_in_main.setdefault("lib_access", []).append(current.symbol)
            elif isinstance(current, parser.Include):
                self.used_in_main.setdefault("includes", []).append(
                    getattr(current, "path", None)
                )

            fields = (
                "declarations",
                "stmts",
                "body",
                "cond",
                "then_branch",
                "else_branch",
                "expr",
                "cases",
                "params",
            )
            for field_name in fields:
                child = getattr(current, field_name, None)
                if isinstance(child, list):
                    for item in child:
                        if item is not None:
                            visit(item)
                elif child is not None and hasattr(child, "__class__"):
                    visit(child)

        visit(node)
        return self.used_in_main

    def _lower_node(self, node):
        """Lower one top-level AST node into the IR handoff payload."""
        if node is None:
            return None

        if isinstance(node, parser.Function):
            normalized_params = [
                type_system.normalize_parameter(parameter) for parameter in node.params
            ]
            self.ir_module.add_function(
                node.name,
                type_system.llvm_type(node.ret_type),
                [type_system.llvm_type(parameter_type) for parameter_type, _ in normalized_params],
                [parameter_name for _, parameter_name in normalized_params],
            )
            return {
                "kind": "function",
                "name": node.name,
                "ret_type": node.ret_type,
                "params": node.params,
            }

        if isinstance(node, parser.Declaration):
            self.ir_module.declarations.append(
                {
                    "kind": "declaration",
                    "name": node.name,
                    "type": node.var_type,
                    "initializer": getattr(node, "initializer", None),
                }
            )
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
            lowered = self._lower_node(decl)
            if lowered is not None:
                self.ir_module.globals.append(lowered)

        return self.ir_module.to_dict()

    def process(self, structor=None):
        """Run the semantic prepass and return the lowering handoff payload."""
        self.structor = structor
        self.track_imports()
        self.validate_exposes()
        self.scan_main_dependencies(self.ast)
        ir_handoff = self.lower_to_ir()

        return {
            "main_ast": self.ast,
            "ir": ir_handoff,
            "tracked_plibs": self.tracked_plibs,
            "alias_to_lib": self.alias_to_lib,
            "specific_imports": self.specific_imports,
            "exposed_libs": self.exposed_libs,
            "exposed_funcs": self.exposed_funcs,
            "used_in_main": self.used_in_main,
            "lowering_metadata": self.ir_module.metadata,
        }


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
