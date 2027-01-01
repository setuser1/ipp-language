"""Mid-level LLVM IR lowering.

This stage follows higher.front.lower_to_ir(). higher.py owns the semantic
prepass, library/import metadata, dependency scanning, LLVM module/symbol
creation, and the AST-to-description handoff.

midlevel.py owns function setup, statement/control-flow lowering, and
expression/type lowering.
"""

import ast
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from llvmlite import binding, ir

import parser

from revised_codegen import type_lowering, type_system

__all__ = [
    'FunctionLoweringContext',
    'MidLevelLowerer',
    'MidLevelLoweringError',
    'UnsupportedMidLevelLoweringError',
]

DYNAM_TYPE = ir.LiteralStructType(
    [ir.PointerType(), ir.IntType(64), ir.IntType(64), ir.IntType(64)]
)

_DYNAM_FIELDS = ("data", "size", "capacity", "elem_size")


def _split_literal_suffix(value, non_decimal):
    pattern = r"[uUlL]+$" if non_decimal else r"[uUlLfF]+$"
    match = re.search(pattern, value)
    suffix = match.group(0).lower() if match else ""
    return value[:-len(suffix)] if suffix else value, suffix


def _parse_integer_literal(value):
    non_decimal = value.lower().startswith(("0x", "0b", "0o")) or (
        len(value) > 1 and value.startswith("0")
    )
    number, suffix = _split_literal_suffix(value, non_decimal)
    if number.lower().startswith(("0x", "0b", "0o")):
        integer_value = int(number, 0)
    elif len(number) > 1 and number.startswith("0"):
        integer_value = int(number, 8)
    else:
        integer_value = int(number, 10)
    return number, integer_value, suffix, non_decimal


class MidLevelLoweringError(ValueError):
    """Raised when an AST function cannot be lowered safely."""


class UnsupportedMidLevelLoweringError(MidLevelLoweringError):
    """Raised when the mid-level pass has not implemented required lowering."""


@dataclass
class FunctionLoweringContext:
    """State shared while lowering one LLVM function body."""

    module: ir.Module
    function: ir.Function
    builder: ir.IRBuilder
    locals: Dict[str, ir.AllocaInstr] = field(default_factory=dict)
    unsigned_locals: Dict[str, bool] = field(default_factory=dict)
    pointer_targets: Dict[str, ir.Type] = field(default_factory=dict)
    scope_stack: List[Dict[str, object]] = field(default_factory=list)
    return_type: ir.Type = field(default_factory=ir.VoidType)
    return_unsigned: bool = False
    break_targets: List[ir.Block] = field(default_factory=list)
    continue_targets: List[ir.Block] = field(default_factory=list)
    local_types: Dict[str, str] = field(default_factory=dict)
    local_arrays: Dict[str, list] = field(default_factory=dict)
    label_blocks: Dict[str, ir.Block] = field(default_factory=dict)
    va_list_arg: Optional[ir.Value] = None


class MidLevelLowerer:
    """Set up LLVM function bodies using declarations from higher.IRModule."""

    def __init__(self, ir_module):
        if not hasattr(ir_module, "module") or not hasattr(ir_module, "functions"):
            raise TypeError("ir_module must provide module and functions")
        self.ir_module = ir_module
        self.contexts = {}
        self._global_init_function = None
        self._globals_initialized = False

    # -------------------------------------------------------------- functions

    def lower_function(self, function_node):
        """Create entry-block setup for one parser.Function declaration."""
        if not isinstance(function_node, parser.Function):
            raise TypeError("function_node must be a parser.Function")

        function = self.ir_module.functions.get(function_node.name)
        if function is None:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' is not declared in the LLVM module"
            )
        if not isinstance(function_node.body, parser.Compound):
            raise UnsupportedMidLevelLoweringError(
                f"function '{function_node.name}' does not have a compound body"
            )

        variadic_impls = getattr(self.ir_module, "variadic_impls", {})
        is_variadic = function_node.name in variadic_impls
        target_function = variadic_impls[function_node.name] if is_variadic else function

        raw_params = list(function_node.params)
        named_raw_params = [
            parameter for parameter in raw_params if parameter[0] != "..."
        ]
        normalized_params = [
            type_system.normalize_parameter(parameter)
            for parameter in named_raw_params
        ]
        parameter_names = [name for _, name in normalized_params]
        duplicate_names = {
            name for name in parameter_names if parameter_names.count(name) > 1
        }
        if duplicate_names:
            duplicate = sorted(duplicate_names)[0]
            raise MidLevelLoweringError(
                f"duplicate parameter name '{duplicate}' in function "
                f"'{function_node.name}'"
            )
        expected_argument_count = len(normalized_params) + (1 if is_variadic else 0)
        if len(normalized_params) != len([p for p in raw_params if p[0] != "..."]) or (
            len(target_function.args) != expected_argument_count
        ):
            raise MidLevelLoweringError(
                f"parameter count mismatch for function '{function_node.name}'"
            )
        expected_arg_names = (
            parameter_names + ["__va_list"] if is_variadic else parameter_names
        )
        if [argument.name for argument in target_function.args] != expected_arg_names:
            raise MidLevelLoweringError(
                f"parameter name mismatch for function '{function_node.name}'"
            )

        return_type = " ".join(function_node.ret_type.split())
        try:
            expected_return_type = self._llvm_type(return_type)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported return type '{return_type}' for function "
                f"'{function_node.name}'"
            ) from exc
        if str(target_function.function_type.return_type) != str(expected_return_type):
            raise MidLevelLoweringError(
                f"return type mismatch for function '{function_node.name}'"
            )

        for (parameter_type, parameter_name), argument in zip(
            normalized_params, target_function.args
        ):
            try:
                expected_parameter_type = self._llvm_type(parameter_type)
            except ValueError as exc:
                raise MidLevelLoweringError(
                    f"unsupported parameter type '{parameter_type}' for "
                    f"'{parameter_name}' in function '{function_node.name}'"
                ) from exc
            if str(argument.type) != str(expected_parameter_type):
                raise MidLevelLoweringError(
                    f"parameter type mismatch for '{parameter_name}' in "
                    f"function '{function_node.name}'"
                )

        if not function_node.body.stmts and return_type != "void":
            raise MidLevelLoweringError(
                f"function '{function_node.name}' has an empty non-void body"
            )
        if target_function.blocks:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' already has an entry block"
            )

        builder = ir.IRBuilder(target_function.append_basic_block("entry"))
        context = FunctionLoweringContext(
            module=self.ir_module.module,
            function=target_function,
            builder=builder,
            return_type=expected_return_type,
            return_unsigned=self._is_unsigned_type(return_type),
            scope_stack=[{}],
        )
        if function_node.name == "main":
            self._ensure_global_initializers()
            if self._global_init_function is not None:
                builder.call(self._global_init_function, [])
        if is_variadic:
            context.va_list_arg = target_function.args[-1]

        for argument, (parameter_type, parameter_name) in zip(
            target_function.args, normalized_params
        ):
            slot = self._allocate_local(
                target_function, argument.type, f"{parameter_name}.addr", builder
            )
            builder.store(argument, slot)
            context.locals[parameter_name] = slot
            context.local_types[parameter_name] = self._resolve_source_type(
                parameter_type
            )
            context.scope_stack[0][parameter_name] = None

        context.unsigned_locals = {
            name: self._is_unsigned_type(parameter_type)
            for parameter_type, name in normalized_params
        }
        context.pointer_targets = {}
        for parameter_type, name in normalized_params:
            pointee = self._pointee_llvm_type(parameter_type)
            if pointee is not None:
                context.pointer_targets[name] = pointee

        for statement in function_node.body.stmts:
            if builder.block.is_terminated and not isinstance(statement, parser.Label):
                continue
            self._lower_statement(statement, context)

        if not builder.block.is_terminated:
            if isinstance(expected_return_type, ir.VoidType):
                builder.ret_void()
            else:
                raise MidLevelLoweringError(
                    f"function '{function_node.name}' can reach its end without "
                    "returning a value"
                )

        for block in context.label_blocks.values():
            if not block.is_terminated:
                builder.position_at_end(block)
                builder.unreachable()

        self.verify_module()
        self.contexts[function_node.name] = context
        return context

    # ------------------------------------------------------------------ types

    def _resolve_source_type(self, type_name):
        typedefs = getattr(self.ir_module, "typedefs", {})
        resolved = type_system.resolve_typedef_name(type_name, typedefs)
        return type_system.normalize_type_name(resolved)

    def _llvm_type(self, type_name):
        resolved = self._resolve_source_type(type_name)
        if resolved.startswith("dynam "):
            return DYNAM_TYPE
        if resolved.endswith("*"):
            return ir.PointerType()
        if resolved.startswith("enum "):
            return ir.IntType(32)
        base = resolved
        if base.startswith("struct "):
            base = base[7:].strip()
        elif base.startswith("union "):
            base = base[6:].strip()
        struct_types = getattr(self.ir_module, "struct_types", {})
        if base in struct_types:
            return struct_types[base]
        if resolved == "variant":
            raise ValueError("unsupported LLVM type: variant")
        return type_system.llvm_type(resolved)

    def _declaration_source_type(self, node):
        return self._resolve_source_type(node.var_type)

    def _array_shape(self, node):
        dims = []
        if getattr(node, "dimensions", None):
            dims = list(node.dimensions)
        elif getattr(node, "array_size", None) is not None:
            size = node.array_size
            dims = list(size) if isinstance(size, list) else [size]
        if not dims:
            return None
        enum_constants = getattr(self.ir_module, "enum_constants", {})
        shape = []
        initializer = getattr(node, "initializer", None)
        for index, dim in enumerate(dims):
            if isinstance(dim, str):
                try:
                    dim = int(dim, 0)
                except ValueError:
                    dim = enum_constants.get(dim)
            if dim is None:
                dim = self._infer_dimension(initializer, index)
            if not isinstance(dim, int) or dim <= 0:
                raise UnsupportedMidLevelLoweringError(
                    f"cannot determine array size for '{node.name}'"
                )
            shape.append(dim)
        return shape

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
                    return len(ast.literal_eval(current.value)) + 1
                except (SyntaxError, ValueError):
                    return len(current.value) - 1
        return None

    def _declaration_type(self, node):
        source_type = self._resolve_source_type(node.var_type)
        if source_type.startswith("dynam "):
            return DYNAM_TYPE
        value_type = self._llvm_type(source_type)
        shape = self._array_shape(node)
        if not shape:
            return value_type
        array_type = value_type
        for dim in reversed(shape):
            array_type = ir.ArrayType(array_type, dim)
        return array_type

    def _is_unsigned_type(self, type_name):
        resolved = self._resolve_source_type(type_name)
        return type_lowering.is_unsigned_type(resolved)

    def _pointee_llvm_type(self, type_name):
        resolved = self._resolve_source_type(type_name)
        if resolved in ("string", "va_list"):
            return ir.IntType(8)
        if not resolved.endswith("*"):
            return None
        resolved = resolved[:-1].strip()
        if not resolved:
            return None
        try:
            target = self._llvm_type(resolved)
        except ValueError:
            return None
        if isinstance(target, ir.VoidType):
            return None
        return target

    def _struct_name_for(self, source_type):
        resolved = self._resolve_source_type(source_type)
        if resolved.endswith("*"):
            resolved = resolved[:-1].strip()
        if resolved.startswith("struct "):
            return resolved[7:].strip()
        if resolved.startswith("union "):
            return resolved[6:].strip()
        struct_defs = getattr(self.ir_module, "struct_defs", {})
        if resolved in struct_defs:
            return resolved
        return None

    def _struct_fields(self, source_type):
        name = self._struct_name_for(source_type)
        if name is None:
            raise UnsupportedMidLevelLoweringError(
                f"unknown struct type '{source_type}'"
            )
        decl = getattr(self.ir_module, "struct_defs", {}).get(name)
        if decl is None:
            raise UnsupportedMidLevelLoweringError(
                f"unknown struct type '{source_type}'"
            )
        fields = []
        for entry in decl.fields:
            field_type, field_name = entry[0], entry[1]
            fields.append((field_name, self._resolve_source_type(field_type)))
        return name, fields

    def _field_info(self, source_type, field_name):
        name, fields = self._struct_fields(source_type)
        decl = getattr(self.ir_module, "struct_defs", {}).get(name)
        is_union = isinstance(decl, parser.UnionDef)
        for index, (candidate, field_type) in enumerate(fields):
            if candidate == field_name:
                struct_type = getattr(self.ir_module, "struct_types", {}).get(name)
                return (0 if is_union else index), field_type, struct_type
        raise MidLevelLoweringError(
            f"struct '{name}' has no field '{field_name}'"
        )

    def _llvm_size(self, value_type):
        if isinstance(value_type, ir.IntType):
            return max(1, value_type.width // 8)
        if isinstance(value_type, ir.FloatType):
            return 4
        if isinstance(value_type, ir.DoubleType):
            return 8
        if isinstance(value_type, ir.PointerType):
            return 8
        if isinstance(value_type, ir.ArrayType):
            return value_type.count * self._llvm_size(value_type.element)
        if isinstance(value_type, ir.LiteralStructType):
            offset = 0
            max_align = 1
            for element in value_type.elements:
                size = self._llvm_size(element)
                align = self._llvm_align(element)
                max_align = max(max_align, align)
                offset = (offset + align - 1) // align * align
                offset += size
            return (offset + max_align - 1) // max_align * max_align
        identified = getattr(value_type, "is_opaque", None)
        if identified is not None and not value_type.is_opaque:
            offset = 0
            max_align = 1
            for element in value_type.elements:
                size = self._llvm_size(element)
                align = self._llvm_align(element)
                max_align = max(max_align, align)
                offset = (offset + align - 1) // align * align
                offset += size
            return (offset + max_align - 1) // max_align * max_align
        raise UnsupportedMidLevelLoweringError(
            f"cannot compute size of type '{value_type}'"
        )

    def _llvm_align(self, value_type):
        size = self._llvm_size(value_type)
        align = 1
        while align < 8 and align * 2 <= size:
            align *= 2
        return align

    # ---------------------------------------------------------------- globals

    def _ensure_global_initializers(self):
        if self._globals_initialized:
            return
        self._globals_initialized = True
        pending = list(getattr(self.ir_module, "global_initializers", ()))
        if not pending:
            return
        init_function = ir.Function(
            self.ir_module.module, ir.FunctionType(ir.VoidType(), []), name="__hyp_global_init"
        )
        self._global_init_function = init_function
        builder = ir.IRBuilder(init_function.append_basic_block("entry"))
        context = FunctionLoweringContext(
            module=self.ir_module.module,
            function=init_function,
            builder=builder,
            return_type=ir.VoidType(),
            scope_stack=[{}],
        )
        for declaration in pending:
            self._lower_global_initializer(declaration, context)
        if not builder.block.is_terminated:
            builder.ret_void()

    def _lower_global_initializer(self, declaration, context):
        global_value = getattr(self.ir_module, "global_variables", {}).get(declaration.name)
        if global_value is None:
            return
        source_type = self._declaration_source_type(declaration)
        value_type = global_value.value_type
        if source_type.startswith("dynam "):
            elem_type = source_type[6:].strip()
            self._emit_dynam_init(global_value, elem_type, context)
            if declaration.initializer is not None:
                self._emit_dynam_initializer(
                    global_value,
                    global_value,
                    elem_type,
                    declaration.initializer,
                    context,
                    free_old=False,
                )
            return
        if declaration.initializer is None:
            return
        if isinstance(value_type, ir.ArrayType):
            self._initialize_aggregate(
                global_value, value_type, source_type, declaration.initializer, context
            )
            return
        if source_type == "string":
            value = self._lower_expression(declaration.initializer, context)
            value = self._cast_value(value, ir.PointerType(), False, context.builder)
            value = self._call_helper(
                context, "__hyp_strdup", ir.PointerType(), [value]
            )
            context.builder.store(value, global_value)
            return
        if isinstance(declaration.initializer, (parser.InitList, parser.CompoundLiteral)):
            self._initialize_aggregate(
                global_value,
                value_type,
                source_type,
                declaration.initializer,
                context,
            )
            return
        value = self._lower_expression(declaration.initializer, context)
        value = self._cast_value(
            value,
            value_type,
            self._expression_is_unsigned(declaration.initializer, context),
            context.builder,
            self._is_unsigned_type(source_type),
        )
        context.builder.store(value, global_value)

    # ------------------------------------------------------------- declarations

    def _lower_declaration(self, node, context):
        if "(func prototype)" in node.var_type or "(prototype)" in node.var_type:
            raise UnsupportedMidLevelLoweringError(
                f"local function prototype '{node.name}' is not supported"
            )
        if node.name in context.scope_stack[-1]:
            raise MidLevelLoweringError(
                f"duplicate local declaration '{node.name}' in the same scope"
            )
        source_type = self._declaration_source_type(node)
        try:
            value_type = self._declaration_type(node)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported local type '{node.var_type}' for '{node.name}'"
            ) from exc
        if isinstance(value_type, ir.VoidType):
            raise MidLevelLoweringError(
                f"local variable '{node.name}' cannot have type void"
            )

        slot = self._allocate_local(
            context.function, value_type, f"{node.name}.addr", context.builder
        )
        previous = self._current_binding(node.name, context)
        context.scope_stack[-1][node.name] = previous
        context.locals[node.name] = slot
        context.local_types[node.name] = source_type
        context.unsigned_locals[node.name] = self._is_unsigned_type(source_type)
        shape = self._array_shape(node) if not source_type.startswith("dynam ") else None
        if shape:
            context.local_arrays[node.name] = shape
        else:
            context.local_arrays.pop(node.name, None)
        pointee_type = self._pointee_llvm_type(source_type)
        if pointee_type is None:
            context.pointer_targets.pop(node.name, None)
        else:
            context.pointer_targets[node.name] = pointee_type

        if source_type.startswith("dynam "):
            elem_type = source_type[6:].strip()
            if node.initializer is not None and isinstance(node.initializer, parser.InitList):
                self._emit_dynam_initializer(
                    slot, slot, elem_type, node.initializer, context, free_old=False
                )
            else:
                self._emit_dynam_init(slot, elem_type, context)
                if node.initializer is not None:
                    self._dynam_push_element(slot, elem_type, node.initializer, context)
            return

        if isinstance(value_type, ir.ArrayType):
            if node.initializer is not None:
                self._initialize_aggregate(
                    slot, value_type, source_type, node.initializer, context
                )
            else:
                context.builder.store(ir.Constant(value_type, None), slot)
            return

        if source_type == "string":
            if node.initializer is not None:
                value = self._lower_expression(node.initializer, context)
                value = self._cast_value(value, ir.PointerType(), False, context.builder)
                value = self._call_helper(
                    context, "__hyp_strdup", ir.PointerType(), [value]
                )
                context.builder.store(value, slot)
            else:
                context.builder.store(ir.Constant(ir.PointerType(), None), slot)
            return

        if self._struct_name_for(source_type) is not None and not isinstance(
            value_type, ir.PointerType
        ):
            context.builder.store(ir.Constant(value_type, None), slot)
            if node.initializer is not None:
                self._initialize_aggregate(
                    slot, value_type, source_type, node.initializer, context
                )
            return

        if node.initializer is not None:
            value = self._lower_expression(node.initializer, context)
            value = self._cast_value(
                value,
                value_type,
                self._expression_is_unsigned(node.initializer, context),
                context.builder,
                context.unsigned_locals[node.name],
            )
            context.builder.store(value, slot)

    @staticmethod
    def _pointer_to(builder, pointer, target_type, name=""):
        if target_type is None:
            return pointer
        pointer_type = getattr(pointer, "type", None)
        if isinstance(pointer_type, ir.PointerType):
            pointee = getattr(pointer_type, "pointee", None)
            if pointee is not None and pointee != target_type:
                desired = target_type
                if (
                    isinstance(target_type, ir.PointerType)
                    and getattr(target_type, "pointee", None) is None
                ):
                    desired = ir.PointerType(ir.IntType(8))
                return builder.bitcast(
                    pointer, ir.PointerType(desired), name=name or "ptr.cast"
                )
        return pointer

    def _gep(
        self,
        builder,
        pointer,
        indices,
        source_etype,
        result_type=None,
        name="",
        inbounds=False,
    ):
        result = builder.gep(
            pointer,
            indices,
            inbounds=inbounds,
            name=name,
            source_etype=source_etype,
        )
        return self._pointer_to(builder, result, result_type or source_etype, name=f"{name}.cast" if name else "")

    def _initialize_aggregate(self, pointer, value_type, source_type, initializer, context):
        builder = context.builder
        if isinstance(value_type, ir.ArrayType) and source_type == "char":
            if isinstance(initializer, parser.Literal) and isinstance(
                initializer.value, str
            ) and initializer.value.startswith('"'):
                try:
                    text = ast.literal_eval(initializer.value)
                except (SyntaxError, ValueError):
                    text = ""
                data = (text.encode("utf-8") + b"\0")[: value_type.count]
                for index in range(value_type.count):
                    byte = data[index] if index < len(data) else 0
                    slot = self._gep(
                        builder,
                        pointer,
                        [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), index)],
                        value_type,
                        ir.IntType(8),
                    )
                    builder.store(ir.Constant(ir.IntType(8), byte), slot)
                return
        if isinstance(initializer, parser.InitList):
            element_index = 0
            ordered = list(initializer.elements)
            if not isinstance(value_type, ir.ArrayType):
                # Handle designated initializers for structs.
                for element in ordered:
                    if isinstance(element, parser.DesignatedInit):
                        index, field_type, struct_type = self._field_info(
                            source_type, element.field
                        )
                        field_ptr = self._gep(
                            builder,
                            pointer,
                            [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), index)],
                            value_type,
                            self._llvm_type(field_type),
                        )
                        if isinstance(element.value, parser.InitList):
                            self._initialize_aggregate(
                                field_ptr,
                                self._llvm_type(field_type),
                                field_type,
                                element.value,
                                context,
                            )
                        else:
                            value = self._lower_expression(element.value, context)
                            value = self._cast_value(
                                value,
                                self._llvm_type(field_type),
                                self._expression_is_unsigned(element.value, context),
                                builder,
                                self._is_unsigned_type(field_type),
                            )
                            builder.store(value, field_ptr)
                    else:
                        fields = self._struct_fields(source_type)[1]
                        if element_index >= len(fields):
                            break
                        field_type = fields[element_index][1]
                        field_ptr = self._gep(
                            builder,
                            pointer,
                            [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), element_index)],
                            value_type,
                            self._llvm_type(field_type),
                        )
                        if isinstance(element, parser.InitList):
                            self._initialize_aggregate(
                                field_ptr,
                                self._llvm_type(field_type),
                                field_type,
                                element,
                                context,
                            )
                        else:
                            value = self._lower_expression(element, context)
                            value = self._cast_value(
                                value,
                                self._llvm_type(field_type),
                                self._expression_is_unsigned(element, context),
                                builder,
                                self._is_unsigned_type(field_type),
                            )
                            builder.store(value, field_ptr)
                        element_index += 1
                return
            for element in ordered:
                if isinstance(element, parser.ArrayDesignation):
                    try:
                        index = int(str(element.index.value), 0)
                    except (AttributeError, ValueError):
                        index = element_index
                    if element.is_range and element.end_index is not None:
                        try:
                            end = int(str(element.end_index.value), 0)
                        except (AttributeError, ValueError):
                            end = index
                        indices = range(index, end + 1)
                    else:
                        indices = [index]
                    for target_index in indices:
                        if target_index >= value_type.count:
                            continue
                        element_ptr = self._gep(
                            builder,
                            pointer,
                            [
                                ir.Constant(ir.IntType(32), 0),
                                ir.Constant(ir.IntType(32), target_index),
                            ],
                            value_type,
                            value_type.element,
                        )
                        value = self._lower_expression(element.value, context)
                        value = self._cast_value(
                            value,
                            value_type.element,
                            self._expression_is_unsigned(element.value, context),
                            builder,
                        )
                        builder.store(value, element_ptr)
                    element_index = index + 1
                    continue
                if element_index >= value_type.count:
                    break
                element_type = value_type.element
                element_ptr = self._gep(
                    builder,
                    pointer,
                    [
                        ir.Constant(ir.IntType(32), 0),
                        ir.Constant(ir.IntType(32), element_index),
                    ],
                    value_type,
                    element_type,
                )
                if isinstance(element, parser.InitList):
                    self._initialize_aggregate(
                        element_ptr, element_type, source_type, element, context
                    )
                elif isinstance(element_type, ir.ArrayType):
                    self._initialize_aggregate(
                        element_ptr, element_type, source_type, element, context
                    )
                else:
                    value = self._lower_expression(element, context)
                    value = self._cast_value(
                        value,
                        element_type,
                        self._expression_is_unsigned(element, context),
                        builder,
                    )
                    builder.store(value, element_ptr)
                element_index += 1
            return
        if isinstance(initializer, parser.InitList) is False and isinstance(
            initializer, parser.CompoundLiteral
        ):
            self._initialize_aggregate(
                pointer, value_type, source_type,
                parser.InitList(elements=list(initializer.elements)), context
            )
            return
        # Scalar fallback store.
        value = self._lower_expression(initializer, context)
        if isinstance(value_type, ir.ArrayType):
            if isinstance(value, ir.Constant):
                builder.store(value, pointer)
            return
        value = self._cast_value(
            value, value_type, self._expression_is_unsigned(initializer, context), builder
        )
        builder.store(value, pointer)

    def _emit_dynam_init(self, pointer, elem_type, context):
        elem_size = ir.Constant(ir.IntType(64), self._llvm_size(self._llvm_type(elem_type)))
        capacity = ir.Constant(ir.IntType(64), 4)
        self._call_helper(context, "__hyp_dynam_init", ir.VoidType(), [pointer, elem_size, capacity])

    def _emit_dynam_initializer(
        self, lvalue_pointer, target_pointer, elem_type, initializer, context, free_old=True
    ):
        if free_old:
            self._call_helper(context, "__hyp_dynam_free", ir.VoidType(), [target_pointer])
        self._emit_dynam_init(target_pointer, elem_type, context)
        if isinstance(initializer, parser.InitList):
            for element in initializer.elements:
                if isinstance(element, parser.DesignatedInit):
                    element = element.value
                self._dynam_push_element(target_pointer, elem_type, element, context)

    def _dynam_push_element(self, vec_pointer, elem_type, element_node, context):
        elem_llvm = self._llvm_type(elem_type)
        temp = self._allocate_local(
            context.function, elem_llvm, "dynam.tmp", context.builder
        )
        value = self._lower_expression(element_node, context)
        value = self._cast_value(
            value,
            elem_llvm,
            self._expression_is_unsigned(element_node, context),
            context.builder,
            self._is_unsigned_type(elem_type),
        )
        context.builder.store(value, temp)
        self._call_helper(
            context,
            "__hyp_dynam_push",
            ir.VoidType(),
            [vec_pointer, temp],
        )

    def _call_helper(self, context, name, return_type, arguments):
        module = self.ir_module.module
        function = module.globals.get(name)
        if function is None or not isinstance(function, ir.Function):
            parameter_types = [
                ir.PointerType() if isinstance(argument.type, ir.PointerType) else argument.type
                for argument in arguments
            ]
            function = ir.Function(
                module,
                ir.FunctionType(return_type, parameter_types),
                name=name,
            )
        call = context.builder.call(function, arguments)
        if isinstance(return_type, ir.VoidType):
            call.name = ""
        return call

    # ------------------------------------------------------------- expressions

    @staticmethod
    def _parse_quoted_literal(value, kind):
        try:
            return ast.literal_eval(value)
        except (SyntaxError, ValueError) as exc:
            raise MidLevelLoweringError(f"invalid {kind} literal {value!r}") from exc

    @staticmethod
    def _require_local(name, context):
        slot = context.locals.get(name)
        if slot is None:
            raise MidLevelLoweringError(f"unresolved local variable '{name}'")
        return slot

    def _lower_expression(self, node, context):
        if isinstance(node, parser.Literal):
            return self._lower_literal(node.value, context)
        if isinstance(node, parser.Assignment):
            return self._lower_assignment(node, context)
        if isinstance(node, parser.Var):
            return self._lower_var(node, context)
        if isinstance(node, parser.TypeExpr):
            return self._lower_type_expr_value(node, context)
        if isinstance(node, parser.LibAccess):
            function = self._resolve_function(node.symbol)
            if function is None:
                raise MidLevelLoweringError(
                    f"unresolved library function '{node.symbol}'"
                )
            return function
        if isinstance(node, parser.Unary):
            return self._lower_unary(node, context)
        if isinstance(node, parser.Binary):
            return self._lower_binary(node, context)
        if isinstance(node, parser.Cast):
            value = self._lower_expression(node.operand, context)
            try:
                target_type = self._llvm_type(node.cast_type)
            except ValueError as exc:
                raise MidLevelLoweringError(
                    f"unsupported cast type '{node.cast_type}'"
                ) from exc
            return self._cast_value(
                value,
                target_type,
                self._expression_is_unsigned(node.operand, context),
                context.builder,
                self._is_unsigned_type(node.cast_type),
            )
        if isinstance(node, parser.Call):
            return self._lower_call(node, context)
        if isinstance(node, parser.ArrayAccess):
            pointer, _, value_type = self._lvalue(node, context)
            return context.builder.load(pointer, name="elem", typ=value_type)
        if isinstance(node, parser.FieldAccess):
            pointer, source_type, _ = self._lvalue(node, context)
            value_type = self._llvm_type(source_type)
            return context.builder.load(pointer, name=node.field_name, typ=value_type)
        if isinstance(node, parser.Comma):
            self._lower_expression(node.left, context)
            return self._lower_expression(node.right, context)
        if isinstance(node, parser.CompoundLiteral):
            return self._lower_compound_literal(node, context)
        if isinstance(node, parser.Generic):
            return self._lower_generic(node, context)
        if isinstance(node, parser.InitList):
            raise UnsupportedMidLevelLoweringError(
                "initializer list cannot be used as a standalone expression"
            )
        raise UnsupportedMidLevelLoweringError(
            f"unsupported expression node '{type(node).__name__}'"
        )

    def _lower_type_expr_value(self, node, context):
        raise UnsupportedMidLevelLoweringError(
            f"type expression '{node.type_name}' cannot be evaluated"
        )

    def _lower_var(self, node, context):
        slot = context.locals.get(node.name)
        if slot is not None:
            if node.name in context.local_arrays:
                return slot
            return context.builder.load(
                slot, name=node.name, typ=slot.allocated_type
            )
        global_value = getattr(self.ir_module, "global_variables", {}).get(node.name)
        if global_value is not None:
            value_type = global_value.value_type
            if isinstance(value_type, ir.ArrayType):
                return global_value
            return context.builder.load(
                global_value, name=node.name, typ=value_type
            )
        enum_constants = getattr(self.ir_module, "enum_constants", {})
        if node.name in enum_constants:
            value = enum_constants[node.name]
            width = 64 if value > 0x7FFFFFFF or value < -0x80000000 else 32
            return ir.Constant(ir.IntType(width), value)
        function = self._resolve_function(node.name)
        if function is not None:
            return function
        raise MidLevelLoweringError(f"unresolved local variable '{node.name}'")

    def _lower_literal(self, value, context):
        if isinstance(value, bool):
            return ir.Constant(ir.IntType(1), int(value))
        if isinstance(value, int):
            bit_width = 64 if value > 0x7FFFFFFF or value < -0x80000000 else 32
            return ir.Constant(ir.IntType(bit_width), value)
        if not isinstance(value, str):
            raise MidLevelLoweringError(f"unsupported literal value {value!r}")

        if value.startswith('"'):
            string_value = self._parse_quoted_literal(value, "string")
            if not isinstance(string_value, str):
                raise MidLevelLoweringError(f"invalid string literal {value!r}")
            encoded = string_value.encode("utf-8") + b"\0"
            array_type = ir.ArrayType(ir.IntType(8), len(encoded))
            name = self._next_string_name(context.module)
            global_string = ir.GlobalVariable(context.module, array_type, name)
            global_string.linkage = "private"
            global_string.global_constant = True
            global_string.unnamed_addr = True
            global_string.initializer = ir.Constant(array_type, bytearray(encoded))
            return self._gep(
                context.builder,
                global_string,
                [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), 0)],
                array_type,
                ir.IntType(8),
                name="string",
                inbounds=True,
            )

        if value.startswith("'"):
            character = self._parse_quoted_literal(value, "character")
            if not isinstance(character, str) or len(character) != 1:
                raise MidLevelLoweringError(
                    f"unsupported character literal {value!r}"
                )
            if ord(character) > 0xFF:
                raise MidLevelLoweringError(
                    f"character literal is outside the supported byte range: {value!r}"
                )
            return ir.Constant(ir.IntType(8), ord(character))

        integer_literal = value.lower().startswith(("0x", "0b", "0o"))
        number, suffix = _split_literal_suffix(value, integer_literal)
        if "." in number or (not integer_literal and "e" in number.lower()):
            if "l" in suffix:
                raise UnsupportedMidLevelLoweringError(
                    "long double literal lowering is not implemented"
                )
            try:
                floating_value = float(number)
            except ValueError as exc:
                raise MidLevelLoweringError(
                    f"invalid floating-point literal {value!r}"
                ) from exc
            float_type = ir.FloatType() if "f" in suffix else ir.DoubleType()
            return ir.Constant(float_type, floating_value)
        try:
            integer_type = self._integer_literal_type(value)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"invalid integer literal {value!r}"
            ) from exc
        return ir.Constant(integer_type, _parse_integer_literal(value)[1])

    @staticmethod
    def _integer_literal_type(value):
        _, integer_value, suffix, non_decimal = _parse_integer_literal(value)
        needs_64_bits = "l" in suffix or integer_value > 0xFFFFFFFF
        if integer_value > 0x7FFFFFFF and "u" not in suffix and not non_decimal:
            needs_64_bits = True
        return ir.IntType(64 if needs_64_bits else 32)

    @staticmethod
    def _next_string_name(module):
        index = 0
        while f".str.{index}" in module.globals:
            index += 1
        return f".str.{index}"

    def _lower_unary(self, node, context):
        builder = context.builder
        if node.op == "sizeof":
            size = self._sizeof_operand(node.operand, context)
            return ir.Constant(ir.IntType(64), size)
        if node.op == "&":
            if not isinstance(
                node.operand, (parser.Var, parser.FieldAccess, parser.ArrayAccess, parser.Unary)
            ):
                raise UnsupportedMidLevelLoweringError(
                    "address-of is currently supported only for local variables"
                )
            pointer, _, _ = self._lvalue(node.operand, context)
            return pointer
        if node.op == "*":
            target_type = self._pointer_target_type(node.operand, context)
            pointer = self._lower_expression(node.operand, context)
            if not isinstance(pointer.type, ir.PointerType):
                raise MidLevelLoweringError("cannot dereference a non-pointer value")
            if target_type is None:
                raise UnsupportedMidLevelLoweringError(
                    "cannot determine the pointee type for dereference"
                )
            return builder.load(pointer, name="deref", typ=target_type)

        if node.op in ("++", "--"):
            if not isinstance(
                node.operand, (parser.Var, parser.FieldAccess, parser.ArrayAccess, parser.Unary)
            ):
                raise UnsupportedMidLevelLoweringError(
                    f"'{node.op}' requires a local variable"
                )
            pointer, source_type, value_type = self._lvalue(node.operand, context)
            old_value = builder.load(pointer, typ=value_type)
            if isinstance(value_type, ir.IntType):
                one = ir.Constant(value_type, 1)
                operation, name = (
                    (builder.add, "inc") if node.op == "++" else (builder.sub, "dec")
                )
            elif isinstance(value_type, (ir.FloatType, ir.DoubleType)):
                one = ir.Constant(value_type, 1.0)
                operation, name = (
                    (builder.fadd, "finc") if node.op == "++" else (builder.fsub, "fdec")
                )
            elif isinstance(value_type, ir.PointerType):
                one = ir.Constant(ir.IntType(64), 1)
                element = self._pointee_llvm_type(source_type) or ir.IntType(8)
                sign = -1 if node.op == "--" else 1
                offset = ir.Constant(ir.IntType(64), sign)
                new_value = builder.gep(old_value, [offset], source_etype=element)
                builder.store(new_value, pointer)
                return new_value if node.prefix else old_value
            else:
                raise MidLevelLoweringError(
                    f"'{node.op}' requires an arithmetic local variable"
                )
            new_value = operation(old_value, one, name=name)
            builder.store(new_value, pointer)
            return new_value if node.prefix else old_value

        value = self._lower_expression(node.operand, context)
        if node.op == "+":
            if not type_lowering.is_numeric_type(value.type):
                raise MidLevelLoweringError("unary '+' requires a numeric operand")
            return value
        if node.op == "-":
            if isinstance(value.type, ir.IntType):
                return builder.neg(value, name="neg")
            if isinstance(value.type, (ir.FloatType, ir.DoubleType)):
                return builder.fneg(value, name="fneg")
            raise MidLevelLoweringError("unary '-' requires a numeric operand")
        if node.op == "~":
            if not isinstance(value.type, ir.IntType):
                raise MidLevelLoweringError("bitwise '~' requires an integer operand")
            return builder.not_(value, name="not")
        if node.op == "!":
            return builder.not_(self._to_bool(value, builder), name="not")
        raise UnsupportedMidLevelLoweringError(
            f"unsupported unary operator '{node.op}'"
        )

    def _sizeof_operand(self, operand, context):
        if isinstance(operand, parser.TypeExpr):
            try:
                value_type = self._llvm_type(operand.type_name)
            except ValueError as exc:
                raise MidLevelLoweringError(
                    f"unsupported sizeof type '{operand.type_name}'"
                ) from exc
            return self._llvm_size(value_type)
        source_type = self._expression_source_type(operand, context)
        if isinstance(operand, parser.Var) and operand.name in context.local_arrays:
            shape = context.local_arrays[operand.name]
            size = self._llvm_size(self._llvm_type(source_type))
            for dim in shape:
                size *= dim
            return size
        try:
            return self._llvm_size(self._llvm_type(source_type))
        except (ValueError, UnsupportedMidLevelLoweringError) as exc:
            raise MidLevelLoweringError(
                f"unsupported sizeof operand '{source_type}'"
            ) from exc

    def _lower_binary(self, node, context):
        if node.op in ("&&", "||"):
            return self._lower_logical_binary(node, context)
        if node.op == "?:":
            return self._lower_conditional_binary(node, context)

        if node.op == "+":
            left_type = self._expression_source_type(node.left, context)
            right_type = self._expression_source_type(node.right, context)
            left_is_string = left_type == "string"
            right_is_string = right_type == "string"
            if left_is_string and right_is_string:
                left = self._lower_expression(node.left, context)
                right = self._lower_expression(node.right, context)
                left = self._cast_value(left, ir.PointerType(), False, context.builder)
                right = self._cast_value(right, ir.PointerType(), False, context.builder)
                return self._call_helper(
                    context, "__hyp_strconcat", ir.PointerType(), [left, right]
                )
            if left_is_string or right_is_string:
                pointer_expr, index_expr = (
                    (node.left, node.right)
                    if left_is_string
                    else (node.right, node.left)
                )
                pointer = self._lower_expression(pointer_expr, context)
                index = self._lower_expression(index_expr, context)
                index = self._cast_value(index, ir.IntType(64), False, context.builder)
                return self._gep(
                    context.builder,
                    pointer,
                    [index],
                    ir.IntType(8),
                    ir.IntType(8),
                    name="ptr.offset",
                )
            offset = self._lower_pointer_offset(node, context)
            if offset is not None:
                return offset
        elif node.op == "-":
            offset = self._lower_pointer_offset(node, context)
            if offset is not None:
                return offset

        if node.op in ("==", "!=", "<", "<=", ">", ">="):
            left_source = self._expression_source_type(node.left, context)
            right_source = self._expression_source_type(node.right, context)
            if left_source == "string" or right_source == "string":
                left = self._lower_expression(node.left, context)
                right = self._lower_expression(node.right, context)
                left = self._cast_value(left, ir.PointerType(), False, context.builder)
                right = self._cast_value(right, ir.PointerType(), False, context.builder)
                compared = self._call_helper(
                    context, "__hyp_strcmp", ir.IntType(32), [left, right]
                )
                return context.builder.icmp_signed(
                    node.op, compared, ir.Constant(ir.IntType(32), 0), name="cmp"
                )

        left = self._lower_expression(node.left, context)
        right = self._lower_expression(node.right, context)
        left_unsigned = self._expression_is_unsigned(node.left, context)
        right_unsigned = self._expression_is_unsigned(node.right, context)
        if node.op in ("<<", ">>"):
            unsigned = left_unsigned
        else:
            unsigned = type_lowering.usual_arithmetic_unsigned(
                left.type, right.type, left_unsigned, right_unsigned
            )
        left, right = self._coerce_pair(
            left, right, left_unsigned, right_unsigned, context.builder
        )

        if node.op in ("==", "!=", "<", "<=", ">", ">="):
            if isinstance(left.type, ir.IntType):
                compare = (
                    context.builder.icmp_unsigned
                    if unsigned
                    else context.builder.icmp_signed
                )
                return compare(node.op, left, right, name="cmp")
            if isinstance(left.type, (ir.FloatType, ir.DoubleType)):
                compare = (
                    context.builder.fcmp_unordered
                    if node.op == "!="
                    else context.builder.fcmp_ordered
                )
                return compare(node.op, left, right, name="fcmp")
            if isinstance(left.type, ir.PointerType) and node.op in ("==", "!="):
                return context.builder.icmp_unsigned(node.op, left, right, name="pcmp")
            raise MidLevelLoweringError(
                f"operator '{node.op}' does not support {left.type}"
            )

        builder = context.builder
        if isinstance(left.type, ir.IntType):
            operations = {
                "+": builder.add,
                "-": builder.sub,
                "*": builder.mul,
                "&": builder.and_,
                "|": builder.or_,
                "^": builder.xor,
                "<<": builder.shl,
            }
            if node.op in operations:
                return operations[node.op](left, right, name="op")
            signed_operations = {
                "/": ((builder.udiv, builder.sdiv), "div"),
                "%": ((builder.urem, builder.srem), "rem"),
                ">>": ((builder.lshr, builder.ashr), "shr"),
            }
            if node.op in signed_operations:
                (unsigned_op, signed_op), name = signed_operations[node.op]
                return (unsigned_op if unsigned else signed_op)(left, right, name=name)
        elif isinstance(left.type, (ir.FloatType, ir.DoubleType)):
            operations = {
                "+": builder.fadd,
                "-": builder.fsub,
                "*": builder.fmul,
                "/": builder.fdiv,
            }
            if node.op in operations:
                return operations[node.op](left, right, name="fop")
        raise UnsupportedMidLevelLoweringError(
            f"unsupported binary operator '{node.op}' for {left.type}"
        )

    def _lower_pointer_offset(self, node, context):
        """Lower pointer +/- integer arithmetic, or return None when not applicable."""
        left_target = self._pointer_target_type(node.left, context)
        right_target = self._pointer_target_type(node.right, context)
        if left_target is not None and right_target is None:
            pointer_expression, index_expression = node.left, node.right
            subtract_index = node.op == "-"
        elif node.op == "+" and right_target is not None and left_target is None:
            pointer_expression, index_expression = node.right, node.left
            subtract_index = False
        else:
            return None
        left_source = self._expression_source_type(node.left, context)
        right_source = self._expression_source_type(node.right, context)
        if left_source == "string" and right_source == "string":
            return None
        pointer = self._lower_expression(pointer_expression, context)
        index = self._lower_expression(index_expression, context)
        if not isinstance(index.type, ir.IntType):
            raise MidLevelLoweringError(
                "pointer arithmetic requires an integer offset"
            )
        index = self._cast_value(
            index,
            ir.IntType(64),
            self._expression_is_unsigned(index_expression, context),
            context.builder,
        )
        if subtract_index:
            index = context.builder.neg(index, name="index.neg")
        return context.builder.gep(
            pointer,
            [index],
            name="ptr.offset",
            source_etype=self._pointer_target_type(pointer_expression, context),
        )

    def _lower_conditional_binary(self, node, context):
        if not isinstance(node.right, parser.Binary) or node.right.op != "branch":
            raise MidLevelLoweringError("malformed ternary expression")
        builder = context.builder
        condition = self._to_bool(self._lower_expression(node.left, context), builder)
        true_block = context.function.append_basic_block("ternary.true")
        false_block = context.function.append_basic_block("ternary.false")
        end_block = context.function.append_basic_block("ternary.end")
        builder.cbranch(condition, true_block, false_block)

        builder.position_at_end(true_block)
        true_value = self._lower_expression(node.right.left, context)
        true_unsigned = self._expression_is_unsigned(node.right.left, context)
        true_exit = builder.block

        builder.position_at_end(false_block)
        false_value = self._lower_expression(node.right.right, context)
        false_unsigned = self._expression_is_unsigned(node.right.right, context)
        false_exit = builder.block

        result_type = self._common_value_type(true_value.type, false_value.type)

        def cast_and_branch(value, unsigned_value, exit_block):
            builder.position_at_end(exit_block)
            result = self._cast_value(value, result_type, unsigned_value, builder)
            builder.branch(end_block)
            return result

        true_value = cast_and_branch(true_value, true_unsigned, true_exit)
        false_value = cast_and_branch(false_value, false_unsigned, false_exit)

        builder.position_at_end(end_block)
        result = builder.phi(result_type, name="ternary")
        result.add_incoming(true_value, true_exit)
        result.add_incoming(false_value, false_exit)
        return result

    def _lower_logical_binary(self, node, context):
        builder = context.builder
        left = self._to_bool(self._lower_expression(node.left, context), builder)
        left_block = builder.block
        right_block = context.function.append_basic_block("logic.rhs")
        end_block = context.function.append_basic_block("logic.end")
        if node.op == "&&":
            builder.cbranch(left, right_block, end_block)
            short_value = ir.Constant(ir.IntType(1), 0)
        else:
            builder.cbranch(left, end_block, right_block)
            short_value = ir.Constant(ir.IntType(1), 1)

        builder.position_at_end(right_block)
        right = self._to_bool(self._lower_expression(node.right, context), builder)
        right_exit = builder.block
        builder.branch(end_block)

        builder.position_at_end(end_block)
        result = builder.phi(ir.IntType(1), name="logic")
        result.add_incoming(short_value, left_block)
        result.add_incoming(right, right_exit)
        return result

    def _lower_call(self, node, context):
        callee = node.callee
        resolved_call = getattr(node, "resolved_call", None)
        if isinstance(callee, parser.FieldAccess):
            if callee.field_name in ("push", "pop", "len", "remove"):
                return self._lower_dynam_method(node, callee, context)
        if isinstance(callee, parser.Var):
            name = callee.name
            if resolved_call is not None and resolved_call.symbol:
                name = resolved_call.symbol
            if name == "len":
                return self._lower_len_call(node, context)
            if name == "va_start":
                return self._lower_va_start(node, context)
            if name == "va_arg":
                return self._lower_va_arg(node, context)
            if name == "va_end":
                return ir.Constant(ir.IntType(32), 0)
            function = self._resolve_function(name)
            if function is None:
                raise MidLevelLoweringError(f"unresolved function '{name}'")
        elif isinstance(callee, parser.LibAccess):
            function = self._lower_expression(callee, context)
        elif isinstance(callee, parser.FieldAccess):
            raise UnsupportedMidLevelLoweringError(
                f"unsupported method '{callee.field_name}'"
            )
        else:
            raise UnsupportedMidLevelLoweringError(
                f"unsupported call target '{type(callee).__name__}'"
            )

        fixed_count = len(function.args)
        is_variadic = function.function_type.var_arg
        if is_variadic:
            if len(node.args) < fixed_count:
                raise MidLevelLoweringError(
                    f"argument count mismatch calling '{function.name}'"
                )
        elif len(node.args) != fixed_count:
            raise MidLevelLoweringError(
                f"argument count mismatch calling '{function.name}'"
            )
        declaration = self._function_declaration(function.name)
        parameter_types = (
            [
                type_system.normalize_parameter(parameter)[0]
                for parameter in declaration["params"]
                if parameter[0] != "..."
            ]
            if declaration is not None
            else []
        )
        arguments = []
        for index, (expression, parameter) in enumerate(zip(node.args, function.args)):
            value = self._lower_expression(expression, context)
            target_unsigned = (
                self._is_unsigned_type(parameter_types[index])
                if index < len(parameter_types)
                else False
            )
            arguments.append(
                self._cast_value(
                    value,
                    parameter.type,
                    self._expression_is_unsigned(expression, context),
                    context.builder,
                    target_unsigned,
                )
            )
        if is_variadic:
            for expression in node.args[fixed_count:]:
                value = self._lower_expression(expression, context)
                if isinstance(value.type, ir.FloatType):
                    value = context.builder.fpext(value, ir.DoubleType(), name="vararg")
                elif isinstance(value.type, ir.IntType) and value.type.width < 32:
                    value = self._cast_value(
                        value,
                        ir.IntType(32),
                        self._expression_is_unsigned(expression, context),
                        context.builder,
                    )
                arguments.append(value)
        call_name = (
            "" if isinstance(function.function_type.return_type, ir.VoidType) else "call"
        )
        return context.builder.call(function, arguments, name=call_name)

    def _lower_len_call(self, node, context):
        if len(node.args) != 1:
            raise MidLevelLoweringError("len() expects exactly one argument")
        argument = node.args[0]
        source_type = self._expression_source_type(argument, context)
        if source_type == "string":
            value = self._lower_expression(argument, context)
            value = self._cast_value(value, ir.PointerType(), False, context.builder)
            length = self._call_helper(
                context, "__hyp_strlen", ir.IntType(64), [value]
            )
            return context.builder.trunc(length, ir.IntType(32), name="len")
        if source_type.startswith("dynam "):
            pointer, _, _ = self._lvalue(argument, context)
            length = self._call_helper(
                context, "__hyp_dynam_len", ir.IntType(64), [pointer]
            )
            return context.builder.trunc(length, ir.IntType(32), name="len")
        if isinstance(argument, parser.Var) and argument.name in context.local_arrays:
            shape = context.local_arrays[argument.name]
            total = 1
            for dim in shape:
                total *= dim
            return ir.Constant(ir.IntType(32), total)
        if source_type.endswith("*"):
            pointer = self._lower_expression(argument, context)
            length = self._call_helper(
                context, "__hyp_strlen", ir.IntType(64), [pointer]
            )
            return context.builder.trunc(length, ir.IntType(32), name="len")
        raise UnsupportedMidLevelLoweringError(
            f"len() is not supported for '{source_type}'"
        )

    def _lower_va_start(self, node, context):
        if len(node.args) != 2 or not isinstance(node.args[0], parser.Var):
            raise MidLevelLoweringError("va_start expects va_list and a parameter")
        pointer, _, _ = self._lvalue(node.args[0], context)
        if context.va_list_arg is None:
            raise MidLevelLoweringError(
                "va_start can only be used inside a variadic function"
            )
        context.builder.store(context.va_list_arg, pointer)
        return ir.Constant(ir.IntType(32), 0)

    def _lower_va_arg(self, node, context):
        if len(node.args) != 2 or not isinstance(node.args[0], parser.Var):
            raise MidLevelLoweringError("va_arg expects a va_list and a type")
        type_arg = node.args[1]
        if isinstance(type_arg, parser.TypeExpr):
            type_name = type_arg.type_name
        else:
            type_name = self._expression_source_type(type_arg, context)
        pointer, _, _ = self._lvalue(node.args[0], context)
        ap = context.builder.load(pointer, name="va_list", typ=ir.PointerType())
        try:
            target_type = self._llvm_type(type_name)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported va_arg type '{type_name}'"
            ) from exc
        if isinstance(target_type, (ir.FloatType, ir.DoubleType)):
            value = self._call_helper(
                context, "__hyp_va_f64", ir.DoubleType(), [ap]
            )
            return self._cast_value(
                value, target_type, False, context.builder
            )
        if isinstance(target_type, ir.PointerType):
            return self._call_helper(
                context, "__hyp_va_ptr", ir.PointerType(), [ap]
            )
        value = self._call_helper(context, "__hyp_va_i64", ir.IntType(64), [ap])
        if isinstance(target_type, ir.IntType) and target_type.width < 64:
            return context.builder.trunc(value, target_type, name="va_arg")
        return self._cast_value(
            value,
            target_type,
            self._is_unsigned_type(type_name),
            context.builder,
            self._is_unsigned_type(type_name),
        )

    def _lower_dynam_method(self, node, callee, context):
        obj = callee.obj
        source_type = self._expression_source_type(obj, context)
        if not source_type.startswith("dynam "):
            raise MidLevelLoweringError(
                f"method '{callee.field_name}' requires a dynamic array"
            )
        elem_type = source_type[6:].strip()
        vec_pointer, _, _ = self._lvalue(obj, context)
        method = callee.field_name
        if method == "push":
            if len(node.args) != 1:
                raise MidLevelLoweringError("push() expects one argument")
            self._dynam_push_element(vec_pointer, elem_type, node.args[0], context)
            return ir.Constant(ir.IntType(32), 0)
        if method == "pop":
            elem_llvm = self._llvm_type(elem_type)
            temp = self._allocate_local(
                context.function, elem_llvm, "dynam.pop", context.builder
            )
            self._call_helper(
                context, "__hyp_dynam_pop", ir.VoidType(), [vec_pointer, temp]
            )
            return context.builder.load(temp, name="pop", typ=elem_llvm)
        if method == "remove":
            if len(node.args) != 1:
                raise MidLevelLoweringError("remove() expects one argument")
            index = self._lower_expression(node.args[0], context)
            index = self._cast_value(
                index,
                ir.IntType(64),
                self._expression_is_unsigned(node.args[0], context),
                context.builder,
            )
            self._call_helper(
                context, "__hyp_dynam_remove", ir.VoidType(), [vec_pointer, index]
            )
            return ir.Constant(ir.IntType(32), 0)
        pointer = self._call_helper(
            context, "__hyp_dynam_len", ir.IntType(64), [vec_pointer]
        )
        return context.builder.trunc(pointer, ir.IntType(32), name="len")

    def _resolve_function(self, name):
        function = self.ir_module.functions.get(name)
        if function is not None:
            return function
        if name.startswith(("lib~", "lib:")):
            return self.ir_module.functions.get(name[4:])
        return None

    def _function_declaration(self, name):
        return next(
            (
                declaration
                for declaration in self.ir_module.globals
                if isinstance(declaration, dict)
                and declaration.get("kind") == "function"
                and declaration.get("name") == name
            ),
            None,
        )

    # --------------------------------------------------------- expression info

    def _expression_source_type(self, node, context):
        if isinstance(node, parser.Literal) and isinstance(node.value, str):
            value = node.value
            if value.startswith('"'):
                return "string"
            if value.startswith("'"):
                return "char"
            if "." in value or "e" in value.lower():
                return "float" if value.lower().endswith("f") else "double"
            if "ll" in value.lower():
                return "unsigned long long" if "u" in value.lower() else "long long"
            if "l" in value.lower():
                return "unsigned long" if "u" in value.lower() else "long"
            if "u" in value.lower():
                return "unsigned int"
            return "int"
        if isinstance(node, parser.Var):
            if node.name in context.local_types:
                return context.local_types[node.name]
            global_types = getattr(self.ir_module, "global_types", {})
            if node.name in global_types:
                return global_types[node.name]
            if node.name in getattr(self.ir_module, "enum_constants", {}):
                return "int"
            function = self._resolve_function(node.name)
            if function is not None:
                return self._source_type_from_llvm(function.function_type.return_type)
            return "int"
        if isinstance(node, parser.Cast):
            return self._resolve_source_type(node.cast_type)
        if isinstance(node, parser.Unary):
            if node.op == "sizeof":
                return "unsigned long"
            if node.op == "&":
                return self._expression_source_type(node.operand, context) + "*"
            if node.op == "*":
                operand_type = self._expression_source_type(node.operand, context)
                if operand_type.endswith("*"):
                    return operand_type[:-1].strip()
                if operand_type == "string":
                    return "char"
                return "int"
            if node.op == "!":
                return "int"
            return self._expression_source_type(node.operand, context)
        if isinstance(node, parser.Assignment):
            return self._expression_source_type(node.target, context)
        if isinstance(node, parser.Comma):
            return self._expression_source_type(node.right, context)
        if isinstance(node, parser.Binary):
            if node.op in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
                return "int"
            if node.op == "?:":
                if isinstance(node.right, parser.Binary) and node.right.op == "branch":
                    left_type = self._expression_source_type(node.right.left, context)
                    right_type = self._expression_source_type(node.right.right, context)
                    return left_type if left_type == right_type else "int"
                return "int"
            left_type = self._expression_source_type(node.left, context)
            right_type = self._expression_source_type(node.right, context)
            if node.op == "+" and (left_type == "string" or right_type == "string"):
                return "string"
            if node.op in ("+", "-") and (
                left_type.endswith("*") or right_type.endswith("*")
            ):
                return left_type if left_type.endswith("*") else right_type
            if "double" in (left_type, right_type):
                return "double"
            if "float" in (left_type, right_type):
                return "float"
            if "long" in left_type or "long" in right_type:
                if "unsigned" in left_type or "unsigned" in right_type:
                    return "unsigned long"
                return "long"
            if "unsigned" in left_type or "unsigned" in right_type:
                return "unsigned int"
            return "int"
        if isinstance(node, parser.Call):
            callee = node.callee
            if isinstance(callee, parser.FieldAccess):
                obj_type = self._expression_source_type(callee.obj, context)
                if callee.field_name == "len":
                    return "int"
                if obj_type.startswith("dynam "):
                    elem = obj_type[6:].strip()
                    if callee.field_name == "pop":
                        return elem
                return "int"
            name = None
            if isinstance(callee, parser.Var):
                name = callee.name
            elif isinstance(callee, parser.LibAccess):
                name = callee.symbol
            resolved_call = getattr(node, "resolved_call", None)
            if resolved_call is not None:
                if resolved_call.symbol:
                    name = resolved_call.symbol
                if resolved_call.result_type:
                    return self._resolve_source_type(resolved_call.result_type)
            if name == "len":
                return "int"
            if name == "va_arg" and len(node.args) == 2 and isinstance(
                node.args[1], parser.TypeExpr
            ):
                return self._resolve_source_type(node.args[1].type_name)
            function = self._resolve_function(name) if name is not None else None
            if function is not None:
                declaration = self._function_declaration(function.name)
                if declaration is not None and declaration.get("ret_type"):
                    return self._resolve_source_type(declaration["ret_type"])
                return self._source_type_from_llvm(
                    function.function_type.return_type
                )
            return "int"
        if isinstance(node, parser.ArrayAccess):
            base_node = node.array
            if isinstance(base_node, parser.Var):
                if base_node.name in context.local_arrays:
                    return self._resolve_source_type(
                        context.local_types.get(base_node.name, "int")
                    )
                global_value = getattr(self.ir_module, "global_variables", {}).get(
                    base_node.name
                )
                if global_value is not None and isinstance(
                    global_value.value_type, ir.ArrayType
                ):
                    return self._resolve_source_type(
                        getattr(self.ir_module, "global_types", {}).get(
                            base_node.name, "int"
                        )
                    )
            base_type = self._expression_source_type(base_node, context)
            if base_type == "string":
                return "char"
            if base_type.startswith("dynam "):
                return base_type[6:].strip()
            if base_type.endswith("*"):
                return base_type[:-1].strip()
            return base_type
        if isinstance(node, parser.FieldAccess):
            base_type = self._expression_source_type(node.obj, context)
            if base_type.endswith("*"):
                base_type = base_type[:-1].strip()
            try:
                _, field_type, _ = self._field_info(base_type, node.field_name)
                return field_type
            except (MidLevelLoweringError, UnsupportedMidLevelLoweringError):
                return "int"
        if isinstance(node, parser.CompoundLiteral):
            return self._resolve_source_type(node.lit_type)
        if isinstance(node, parser.Generic):
            return self._expression_source_type(
                self._select_generic_value(node, context), context
            )
        if isinstance(node, parser.Var):
            return "int"
        return "int"

    @staticmethod
    def _source_type_from_llvm(llvm_value_type):
        if isinstance(llvm_value_type, ir.VoidType):
            return "void"
        if isinstance(llvm_value_type, ir.PointerType):
            return "string"
        if isinstance(llvm_value_type, ir.DoubleType):
            return "double"
        if isinstance(llvm_value_type, ir.FloatType):
            return "float"
        if isinstance(llvm_value_type, ir.IntType):
            if llvm_value_type.width == 64:
                return "long"
            if llvm_value_type.width == 32:
                return "int"
            if llvm_value_type.width == 16:
                return "short"
            if llvm_value_type.width == 8:
                return "char"
            return "int"
        return "int"

    # ----------------------------------------------------------------- lvalues

    def _lvalue(self, node, context):
        """Return (pointer, source_type, llvm_type) for an assignable node."""
        if isinstance(node, parser.Var):
            slot = context.locals.get(node.name)
            if slot is not None:
                source_type = context.local_types.get(
                    node.name, self._source_type_from_llvm(slot.allocated_type)
                )
                return slot, source_type, slot.allocated_type
            global_value = getattr(self.ir_module, "global_variables", {}).get(node.name)
            if global_value is not None:
                source_type = getattr(self.ir_module, "global_types", {}).get(
                    node.name,
                    self._source_type_from_llvm(global_value.value_type),
                )
                return global_value, source_type, global_value.value_type
            raise MidLevelLoweringError(f"unresolved local variable '{node.name}'")
        if isinstance(node, parser.Unary) and node.op == "*":
            pointer = self._lower_expression(node.operand, context)
            source_type = self._expression_source_type(node.operand, context)
            if source_type.endswith("*"):
                source_type = source_type[:-1].strip()
            elif source_type == "string":
                source_type = "char"
            target_type = self._pointer_target_type(node.operand, context)
            if target_type is None:
                try:
                    target_type = self._llvm_type(source_type)
                except ValueError:
                    target_type = ir.PointerType()
            return pointer, source_type, target_type
        if isinstance(node, parser.ArrayAccess):
            base = node.array
            base_type = self._expression_source_type(base, context)
            index = self._lower_expression(node.index, context)
            index = self._cast_value(index, ir.IntType(64), False, context.builder)
            if isinstance(base, parser.Var) and base.name in context.local_arrays:
                slot = self._require_local(base.name, context)
                indices = [ir.Constant(ir.IntType(32), 0), index]
                array_type = slot.allocated_type
                pointer = self._gep(
                    context.builder,
                    slot,
                    indices,
                    array_type,
                    array_type.element,
                    name="elem.addr",
                )
                elem_source = self._resolve_source_type(base_type)
                return pointer, elem_source, array_type.element
            if isinstance(base, parser.Var):
                global_value = getattr(self.ir_module, "global_variables", {}).get(
                    base.name
                )
                if global_value is not None and isinstance(
                    global_value.value_type, ir.ArrayType
                ):
                    array_type = global_value.value_type
                    pointer = self._gep(
                        context.builder,
                        global_value,
                        [ir.Constant(ir.IntType(32), 0), index],
                        array_type,
                        array_type.element,
                        name="elem.addr",
                    )
                    return (
                        pointer,
                        self._resolve_source_type(base_type),
                        array_type.element,
                    )
            if isinstance(base, parser.ArrayAccess):
                base_pointer, base_source, base_llvm = self._lvalue(base, context)
                if isinstance(base_llvm, ir.ArrayType):
                    pointer = self._gep(
                        context.builder,
                        base_pointer,
                        [ir.Constant(ir.IntType(32), 0), index],
                        base_llvm,
                        base_llvm.element,
                        name="elem.addr",
                    )
                    return pointer, base_source, base_llvm.element
            if base_type.startswith("dynam "):
                vec_pointer, _, _ = self._lvalue(base, context)
                elem_source = base_type[6:].strip()
                pointer = self._call_helper(
                    context, "__hyp_dynam_at", ir.PointerType(), [vec_pointer, index]
                )
                return pointer, elem_source, self._llvm_type(elem_source)
            pointer = self._lower_expression(base, context)
            if base_type in ("string",):
                pointer = self._gep(
                    context.builder,
                    pointer,
                    [index],
                    ir.IntType(8),
                    ir.IntType(8),
                    name="elem.addr",
                )
                return pointer, "char", ir.IntType(8)
            if base_type.endswith("*"):
                elem_source = base_type[:-1].strip()
                element = self._llvm_type(elem_source)
                pointer = self._gep(
                    context.builder,
                    pointer,
                    [index],
                    element,
                    element,
                    name="elem.addr",
                )
                return pointer, elem_source, element
            if isinstance(base, parser.Var):
                # Pointer variable holding array memory.
                source_type = self._expression_source_type(base, context)
                elem_source = source_type[:-1].strip() if source_type.endswith("*") else "int"
                element = self._llvm_type(elem_source)
                pointer = self._gep(
                    context.builder,
                    pointer,
                    [index],
                    element,
                    element,
                    name="elem.addr",
                )
                return pointer, elem_source, element
            raise UnsupportedMidLevelLoweringError(
                f"cannot index into '{base_type}'"
            )
        if isinstance(node, parser.FieldAccess):
            base_source = self._expression_source_type(node.obj, context)
            if isinstance(node.obj, parser.Unary) and node.obj.op == "*":
                base_pointer = self._lower_expression(node.obj.operand, context)
                struct_source = base_source[:-1].strip() if base_source.endswith("*") else base_source
                if base_source == "string":
                    struct_source = "char"
                if base_source.endswith("*") and self._struct_name_for(base_source) is not None:
                    struct_source = base_source
            elif isinstance(node.obj, parser.Call):
                value = self._lower_expression(node.obj, context)
                temp = self._allocate_local(
                    context.function, self._llvm_type(base_source), "field.base", context.builder
                )
                context.builder.store(value, temp)
                base_pointer = temp
                struct_source = base_source
            else:
                base_pointer, base_lvalue_source, _ = self._lvalue(node.obj, context)
                struct_source = base_lvalue_source
            if base_source.startswith("dynam "):
                index = _DYNAM_FIELDS.index(node.field_name)
                field_types = ("string", "long", "long", "long")
                field_type = field_types[index]
                field_llvm = self._llvm_type(field_type)
                pointer = self._gep(
                    context.builder,
                    base_pointer,
                    [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), index)],
                    DYNAM_TYPE,
                    field_llvm,
                    name="dynam.field",
                )
                return pointer, field_type, field_llvm
            index, field_source, struct_type = self._field_info(
                struct_source, node.field_name
            )
            if struct_type is None:
                raise UnsupportedMidLevelLoweringError(
                    f"unknown struct type '{struct_source}'"
                )
            field_llvm = self._llvm_type(field_source)
            pointer = self._gep(
                context.builder,
                base_pointer,
                [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), index)],
                struct_type,
                field_llvm,
                name=node.field_name,
            )
            return pointer, field_source, field_llvm
        raise UnsupportedMidLevelLoweringError(
            f"unsupported assignment target '{type(node).__name__}'"
        )

    def _lower_assignment(self, node, context):
        pointer, target_source, target_type = self._lvalue(node.target, context)
        builder = context.builder
        if target_source.startswith("dynam "):
            elem_type = target_source[6:].strip()
            if isinstance(node.value, parser.InitList):
                self._emit_dynam_initializer(
                    pointer, pointer, elem_type, node.value, context
                )
                return ir.Constant(ir.IntType(32), 0)
            self._dynam_push_element(pointer, elem_type, node.value, context)
            return ir.Constant(ir.IntType(32), 0)
        if target_source == "string":
            value = self._lower_expression(node.value, context)
            value = self._cast_value(value, ir.PointerType(), False, builder)
            value = self._call_helper(
                context, "__hyp_strdup", ir.PointerType(), [value]
            )
            builder.store(value, pointer)
            return value
        value = self._lower_expression(node.value, context)
        value = self._cast_value(
            value,
            target_type,
            self._expression_is_unsigned(node.value, context),
            builder,
            self._is_unsigned_type(target_source),
        )
        builder.store(value, pointer)
        return value

    def _lower_compound_literal(self, node, context):
        source_type = self._resolve_source_type(node.lit_type)
        value_type = self._llvm_type(source_type)
        temp = self._allocate_local(
            context.function, value_type, "compound.tmp", context.builder
        )
        self._initialize_aggregate(
            temp,
            value_type,
            source_type,
            parser.InitList(elements=list(node.elements)),
            context,
        )
        return context.builder.load(temp, typ=value_type)

    def _select_generic_value(self, node, context):
        expression_type = self._expression_source_type(node.expr, context)
        default_value = None
        for type_name, value in node.associations:
            normalized = self._resolve_source_type(type_name) if type_name != "default" else "default"
            if normalized == "default":
                default_value = value
                continue
            if normalized == expression_type:
                return value
        if default_value is not None:
            return default_value
        raise MidLevelLoweringError(
            f"_Generic has no association for '{expression_type}'"
        )

    def _lower_generic(self, node, context):
        return self._lower_expression(self._select_generic_value(node, context), context)

    def _pointer_target_type(self, expression, context):
        if isinstance(expression, parser.Var):
            target = context.pointer_targets.get(expression.name)
            if target is not None:
                return target
            source_type = self._expression_source_type(expression, context)
            return self._pointee_llvm_type(source_type)
        if isinstance(expression, parser.Binary) and expression.op in ("+", "-"):
            return self._pointer_target_type(expression.left, context) or (
                self._pointer_target_type(expression.right, context)
            )
        if (
            isinstance(expression, parser.Binary)
            and expression.op == "?:"
            and isinstance(expression.right, parser.Binary)
            and expression.right.op == "branch"
        ):
            true_target = self._pointer_target_type(expression.right.left, context)
            false_target = self._pointer_target_type(expression.right.right, context)
            return true_target if true_target == false_target else None
        if isinstance(expression, parser.Unary) and expression.op == "&":
            if isinstance(expression.operand, parser.Var):
                slot = context.locals.get(expression.operand.name)
                if slot is not None:
                    return slot.allocated_type
                global_value = getattr(self.ir_module, "global_variables", {}).get(
                    expression.operand.name
                )
                if global_value is not None:
                    return global_value.value_type
            try:
                _, _, target_type = self._lvalue(expression.operand, context)
                return target_type
            except UnsupportedMidLevelLoweringError:
                return None
        if isinstance(expression, parser.Unary) and expression.op == "*":
            source_type = self._expression_source_type(expression, context)
            if source_type == "string":
                return ir.IntType(8)
            if source_type.endswith("*"):
                try:
                    return self._llvm_type(source_type[:-1].strip())
                except ValueError:
                    return None
            return None
        if isinstance(expression, parser.Cast):
            return self._pointee_llvm_type(expression.cast_type)
        if isinstance(expression, parser.Literal) and isinstance(expression.value, str):
            if expression.value.startswith('"'):
                return ir.IntType(8)
        if isinstance(expression, parser.ArrayAccess):
            source_type = self._expression_source_type(expression, context)
            if source_type == "string":
                return ir.IntType(8)
            if source_type.endswith("*"):
                try:
                    return self._llvm_type(source_type[:-1].strip())
                except ValueError:
                    return None
            return None
        if isinstance(expression, parser.Call):
            name = None
            if isinstance(expression.callee, parser.Var):
                name = expression.callee.name
            elif isinstance(expression.callee, parser.LibAccess):
                name = expression.callee.symbol
            function = self._resolve_function(name) if name else None
            if function is not None and isinstance(
                function.function_type.return_type, ir.PointerType
            ):
                return ir.IntType(8)
        return None

    def _coerce_pair(self, left, right, left_unsigned, right_unsigned, builder):
        try:
            return type_lowering.coerce_pair(
                left, right, left_unsigned, right_unsigned, builder
            )
        except ValueError as exc:
            raise MidLevelLoweringError(str(exc)) from exc

    def _common_value_type(self, left_type, right_type):
        try:
            return type_lowering.common_value_type(left_type, right_type)
        except ValueError as exc:
            raise MidLevelLoweringError(str(exc)) from exc

    @staticmethod
    def _cast_value(value, target_type, unsigned, builder, target_unsigned=None):
        try:
            return type_lowering.cast_value(
                value, target_type, unsigned, builder, target_unsigned
            )
        except ValueError as exc:
            raise MidLevelLoweringError(str(exc)) from exc

    def _expression_is_unsigned(self, node, context):
        if isinstance(node, parser.Literal) and isinstance(node.value, str):
            try:
                _, integer_value, suffix, non_decimal = _parse_integer_literal(node.value)
            except ValueError:
                return False
            if "u" in suffix:
                return True
            return (
                non_decimal
                and integer_value > 0x7FFFFFFF
                and integer_value <= 0xFFFFFFFF
            )
        if isinstance(node, parser.Var):
            if node.name in context.unsigned_locals:
                return context.unsigned_locals[node.name]
            source_type = self._expression_source_type(node, context)
            return self._is_unsigned_type(source_type)
        if isinstance(node, parser.Cast):
            return self._is_unsigned_type(node.cast_type)
        if isinstance(node, parser.Unary):
            return node.op not in ("!", "sizeof") and self._expression_is_unsigned(
                node.operand, context
            )
        if isinstance(node, parser.Assignment):
            return self._expression_is_unsigned(node.target, context)
        if isinstance(node, parser.Comma):
            return self._expression_is_unsigned(node.right, context)
        if isinstance(node, parser.Call):
            callee = node.callee
            if isinstance(callee, parser.LibAccess):
                name = callee.symbol
            elif isinstance(callee, parser.Var):
                name = callee.name
            else:
                name = None
            function = self._resolve_function(name) if name is not None else None
            if function is not None:
                declaration = self._function_declaration(function.name)
                return bool(
                    declaration
                    and self._is_unsigned_type(declaration.get("ret_type", ""))
                )
            return False
        if isinstance(node, parser.Binary):
            if (
                node.op == "?:"
                and isinstance(node.right, parser.Binary)
                and node.right.op == "branch"
            ):
                return self._expression_is_unsigned(
                    node.right.left, context
                ) or self._expression_is_unsigned(node.right.right, context)
            if node.op in ("==", "!=", "<", "<=", ">", ">=", "&&", "||"):
                return False
            left_unsigned = self._expression_is_unsigned(node.left, context)
            right_unsigned = self._expression_is_unsigned(node.right, context)
            if node.op in ("<<", ">>"):
                return left_unsigned
            left_type = self._expression_llvm_type(node.left, context)
            right_type = self._expression_llvm_type(node.right, context)
            return type_lowering.usual_arithmetic_unsigned(
                left_type, right_type, left_unsigned, right_unsigned
            )
        return False

    def _expression_llvm_type(self, node, context):
        if isinstance(node, parser.Literal) and isinstance(node.value, str):
            value = node.value
            if value.startswith('"'):
                return ir.PointerType()
            if value.startswith("'"):
                return ir.IntType(8)
            if "." in value or "e" in value.lower():
                return ir.FloatType() if value.lower().endswith("f") else ir.DoubleType()
            try:
                return self._integer_literal_type(value)
            except ValueError:
                return ir.IntType(32)
        if isinstance(node, parser.Var):
            slot = context.locals.get(node.name)
            if slot is not None:
                return slot.allocated_type
            global_value = getattr(self.ir_module, "global_variables", {}).get(node.name)
            if global_value is not None:
                return global_value.value_type
            function = self._resolve_function(node.name)
            if function is not None:
                return function.function_type.return_type
        if isinstance(node, parser.Cast):
            try:
                return self._llvm_type(node.cast_type)
            except ValueError:
                return ir.IntType(32)
        if isinstance(node, parser.Unary):
            if node.op == "sizeof":
                return ir.IntType(64)
            if node.op in ("*", "&"):
                source_type = self._expression_source_type(node, context)
                try:
                    return self._llvm_type(source_type)
                except ValueError:
                    return ir.PointerType() if node.op == "&" else ir.IntType(32)
            return self._expression_llvm_type(node.operand, context)
        if isinstance(node, parser.Assignment):
            return self._expression_llvm_type(node.target, context)
        if isinstance(node, parser.Comma):
            return self._expression_llvm_type(node.right, context)
        if isinstance(node, parser.Binary):
            left_type = self._expression_llvm_type(node.left, context)
            right_type = self._expression_llvm_type(node.right, context)
            if isinstance(left_type, ir.PointerType) or isinstance(
                right_type, ir.PointerType
            ):
                return left_type if isinstance(left_type, ir.PointerType) else right_type
            try:
                return type_lowering.common_value_type(left_type, right_type)
            except ValueError:
                return ir.IntType(32)
        source_type = self._expression_source_type(node, context)
        try:
            return self._llvm_type(source_type)
        except ValueError:
            return ir.IntType(32)

    @staticmethod
    def _to_bool(value, builder):
        if isinstance(value.type, ir.IntType):
            if value.type.width == 1:
                return value
            return builder.icmp_unsigned(
                "!=", value, ir.Constant(value.type, 0), name="truth"
            )
        if isinstance(value.type, (ir.FloatType, ir.DoubleType)):
            return builder.fcmp_unordered(
                "!=", value, ir.Constant(value.type, 0.0), name="truth"
            )
        if isinstance(value.type, ir.PointerType):
            return builder.icmp_unsigned(
                "!=", value, ir.Constant(value.type, None), name="truth"
            )
        raise MidLevelLoweringError(
            f"value of type '{value.type}' cannot be used as a condition"
        )

    def lower_expression(self, node, context):
        """Lower a scalar expression to an LLVM value."""
        if not isinstance(context, FunctionLoweringContext):
            raise TypeError("context must be a FunctionLoweringContext")
        if context.builder.block.is_terminated:
            raise MidLevelLoweringError(
                "cannot lower an expression after a block terminator"
            )
        return self._lower_expression(node, context)

    # --------------------------------------------------------------- statements

    def _lower_statement(self, node, context):
        if context.builder.block.is_terminated and not isinstance(node, parser.Label):
            return
        if isinstance(node, parser.Compound):
            self._push_scope(context)
            try:
                self._lower_statement_sequence(node, context)
            finally:
                self._pop_scope(context)
            return
        if isinstance(node, parser.Declaration):
            self._lower_declaration(node, context)
            return
        if isinstance(node, parser.Return):
            self._lower_return(node, context)
            return
        if isinstance(node, parser.If):
            self._lower_if(node, context)
            return
        if isinstance(node, parser.While):
            self._lower_while(node, context)
            return
        if isinstance(node, parser.Do):
            self._lower_do(node, context)
            return
        if isinstance(node, parser.For):
            self._lower_for(node, context)
            return
        if isinstance(node, parser.Switch):
            self._lower_switch(node, context)
            return
        if isinstance(node, parser.Break):
            if not context.break_targets:
                raise MidLevelLoweringError("'break' is not inside a loop or switch")
            context.builder.branch(context.break_targets[-1])
            return
        if isinstance(node, parser.Continue):
            if not context.continue_targets:
                raise MidLevelLoweringError("'continue' is not inside a loop")
            context.builder.branch(context.continue_targets[-1])
            return
        if isinstance(node, parser.Goto):
            target = self._label_block(node.label, context)
            context.builder.branch(target)
            return
        if isinstance(node, parser.Label):
            target = self._label_block(node.name, context)
            if not context.builder.block.is_terminated:
                context.builder.branch(target)
            context.builder.position_at_end(target)
            return
        if isinstance(node, parser.Alloc):
            self._lower_alloc(node, context)
            return
        if isinstance(node, parser.Free):
            pointer = self._lower_expression(node.expr, context)
            if isinstance(pointer.type, ir.PointerType):
                self._call_helper(
                    context, "__hyp_free", ir.VoidType(),
                    [self._cast_value(pointer, ir.PointerType(), False, context.builder)],
                )
            return
        if isinstance(node, parser.ExprStmt):
            if node.expr is not None:
                self._lower_expression(node.expr, context)
            return
        if isinstance(node, (parser.Assignment, parser.Binary, parser.Unary, parser.Call)):
            self._lower_expression(node, context)
            return
        if isinstance(node, (parser.Include, parser.Define, parser.UsingDecl, parser.ExposeDecl)):
            return
        raise UnsupportedMidLevelLoweringError(
            f"unsupported statement node '{type(node).__name__}'"
        )

    def _label_block(self, name, context):
        block = context.label_blocks.get(name)
        if block is None:
            block = context.function.append_basic_block(f"label.{name}")
            context.label_blocks[name] = block
        return block

    def _lower_statement_sequence(self, node, context):
        statements = node.stmts if isinstance(node, parser.Compound) else [node]
        for statement in statements:
            if context.builder.block.is_terminated and not isinstance(statement, parser.Label):
                continue
            self._lower_statement(statement, context)

    def _lower_return(self, node, context):
        builder = context.builder
        if isinstance(context.return_type, ir.VoidType):
            if node.expr is not None:
                raise MidLevelLoweringError("void function cannot return a value")
            builder.ret_void()
            return
        if node.expr is None:
            raise MidLevelLoweringError("non-void function must return a value")
        value = self._lower_expression(node.expr, context)
        value = self._cast_value(
            value,
            context.return_type,
            self._expression_is_unsigned(node.expr, context),
            builder,
            context.return_unsigned,
        )
        builder.ret(value)

    def _lower_if(self, node, context):
        builder = context.builder
        condition = self._to_bool(self._lower_expression(node.cond, context), builder)
        then_block = context.function.append_basic_block("if.then")
        else_block = context.function.append_basic_block("if.else")
        end_block = context.function.append_basic_block("if.end")
        builder.cbranch(condition, then_block, else_block)

        builder.position_at_end(then_block)
        self._lower_statement(node.then_branch, context)
        then_terminated = builder.block.is_terminated
        if not then_terminated:
            builder.branch(end_block)

        builder.position_at_end(else_block)
        if node.else_branch is not None:
            self._lower_statement(node.else_branch, context)
        else_terminated = builder.block.is_terminated
        if not else_terminated:
            builder.branch(end_block)

        builder.position_at_end(end_block)
        if then_terminated and else_terminated:
            builder.unreachable()

    def _lower_while(self, node, context):
        builder = context.builder
        condition_block = context.function.append_basic_block("while.cond")
        body_block = context.function.append_basic_block("while.body")
        end_block = context.function.append_basic_block("while.end")
        builder.branch(condition_block)

        builder.position_at_end(condition_block)
        condition = self._to_bool(self._lower_expression(node.cond, context), builder)
        builder.cbranch(condition, body_block, end_block)

        context.break_targets.append(end_block)
        context.continue_targets.append(condition_block)
        try:
            builder.position_at_end(body_block)
            self._lower_statement(node.body, context)
            if not builder.block.is_terminated:
                builder.branch(condition_block)
        finally:
            context.continue_targets.pop()
            context.break_targets.pop()
        builder.position_at_end(end_block)

    def _lower_do(self, node, context):
        builder = context.builder
        body_block = context.function.append_basic_block("do.body")
        condition_block = context.function.append_basic_block("do.cond")
        end_block = context.function.append_basic_block("do.end")
        builder.branch(body_block)

        context.break_targets.append(end_block)
        context.continue_targets.append(condition_block)
        try:
            builder.position_at_end(body_block)
            self._lower_statement(node.body, context)
            if not builder.block.is_terminated:
                builder.branch(condition_block)

            builder.position_at_end(condition_block)
            condition = self._to_bool(self._lower_expression(node.cond, context), builder)
            builder.cbranch(condition, body_block, end_block)
        finally:
            context.continue_targets.pop()
            context.break_targets.pop()
        builder.position_at_end(end_block)

    def _lower_for(self, node, context):
        self._push_scope(context)
        try:
            if node.init is not None:
                self._lower_statement_sequence(node.init, context)
            if context.builder.block.is_terminated:
                return

            builder = context.builder
            condition_block = context.function.append_basic_block("for.cond")
            body_block = context.function.append_basic_block("for.body")
            increment_block = context.function.append_basic_block("for.inc")
            end_block = context.function.append_basic_block("for.end")
            builder.branch(condition_block)

            builder.position_at_end(condition_block)
            if node.cond is None:
                builder.branch(body_block)
            else:
                condition = self._to_bool(
                    self._lower_expression(node.cond, context), builder
                )
                builder.cbranch(condition, body_block, end_block)

            context.break_targets.append(end_block)
            context.continue_targets.append(increment_block)
            try:
                builder.position_at_end(body_block)
                self._lower_statement(node.body, context)
                if not builder.block.is_terminated:
                    builder.branch(increment_block)

                builder.position_at_end(increment_block)
                if node.post is not None:
                    self._lower_statement_sequence(node.post, context)
                if not builder.block.is_terminated:
                    builder.branch(condition_block)
            finally:
                context.continue_targets.pop()
                context.break_targets.pop()
            builder.position_at_end(end_block)
        finally:
            self._pop_scope(context)

    @staticmethod
    def _allocate_local(function, value_type, name, builder):
        entry = function.entry_basic_block
        current_block = builder.block
        entry_builder = ir.IRBuilder(entry)
        entry_builder.position_at_start(entry)
        slot = entry_builder.alloca(value_type, name=name)
        builder.position_at_end(current_block)
        return slot

    def _lower_switch(self, node, context):
        builder = context.builder
        switch_value = self._lower_expression(node.expr, context)
        if not isinstance(switch_value.type, ir.IntType):
            raise MidLevelLoweringError("switch expression must have integer type")
        end_block = context.function.append_basic_block("switch.end")
        case_blocks = [
            context.function.append_basic_block(f"switch.case.{index}")
            for index in range(len(node.cases))
        ]
        default_block = end_block
        switch_instruction = builder.switch(switch_value, end_block)
        seen_values = set()
        seen_default = False

        for (case_value, _), block in zip(node.cases, case_blocks):
            if case_value is None:
                if seen_default:
                    raise MidLevelLoweringError("switch has more than one default case")
                seen_default = True
                default_block = block
                continue
            value = self._lower_expression(case_value, context)
            if not isinstance(value, ir.Constant) or not isinstance(value.type, ir.IntType):
                raise MidLevelLoweringError("switch case value must be an integer constant")
            value = self._cast_value(
                value,
                switch_value.type,
                self._expression_is_unsigned(case_value, context),
                builder,
            )
            if value.constant in seen_values:
                raise MidLevelLoweringError(
                    f"duplicate switch case value '{value.constant}'"
                )
            seen_values.add(value.constant)
            switch_instruction.add_case(value, block)
        switch_instruction.default = default_block

        context.break_targets.append(end_block)
        try:
            for index, ((_, body), block) in enumerate(zip(node.cases, case_blocks)):
                builder.position_at_end(block)
                self._lower_statement(body, context)
                if not builder.block.is_terminated:
                    next_block = (
                        case_blocks[index + 1]
                        if index + 1 < len(case_blocks)
                        else end_block
                    )
                    builder.branch(next_block)
        finally:
            context.break_targets.pop()
        builder.position_at_end(end_block)

    # ----------------------------------------------------------- allocations

    def _lower_alloc(self, node, context):
        try:
            elem_type = self._llvm_type(node.alloc_type)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported allocation type '{node.alloc_type}'"
            ) from exc
        self._validate_alloc(node)
        builder = context.builder
        if node.count is not None:
            count = self._lower_expression(node.count, context)
            count = self._cast_value(count, ir.IntType(64), False, builder)
            size = builder.mul(
                count,
                ir.Constant(ir.IntType(64), self._llvm_size(elem_type)),
                name="alloc.size",
            )
        elif node.byte_size is not None:
            size_value = self._lower_expression(node.byte_size, context)
            size = self._cast_value(size_value, ir.IntType(64), False, builder)
        else:
            size = ir.Constant(ir.IntType(64), self._llvm_size(elem_type))
        raw = self._call_helper(context, "__hyp_malloc", ir.PointerType(), [size])
        pointer_type = ir.PointerType()
        slot = self._allocate_local(
            context.function, pointer_type, f"{node.name}.addr", builder
        )
        previous = self._current_binding(node.name, context)
        context.scope_stack[-1][node.name] = previous
        context.locals[node.name] = slot
        source_type = self._resolve_source_type(node.alloc_type) + "*"
        context.local_types[node.name] = source_type
        context.unsigned_locals[node.name] = False
        context.pointer_targets[node.name] = elem_type
        builder.store(raw, slot)
        if node.initializer is not None:
            value = self._lower_expression(node.initializer, context)
            value = self._cast_value(
                value,
                elem_type,
                self._expression_is_unsigned(node.initializer, context),
                builder,
                self._is_unsigned_type(node.alloc_type),
            )
            builder.store(value, raw)

    def _validate_alloc(self, node):
        scalar_types = {
            "char", "short", "int", "long", "signed", "unsigned", "float", "double",
        }
        if node.alloc_type not in scalar_types or node.initializer is None:
            return
        if not isinstance(node.byte_size, parser.Literal) or not isinstance(
            node.initializer, parser.Literal
        ):
            return
        try:
            byte_size = int(node.byte_size.value)
        except (TypeError, ValueError):
            return
        if byte_size <= 0:
            raise SyntaxError(
                f"allocate {node.alloc_type} {node.name} byte size must be positive"
            )
        if node.alloc_type in ("float", "double"):
            native_size = 4 if node.alloc_type == "float" else 8
            if byte_size < native_size:
                raise SyntaxError(
                    f"allocate {node.alloc_type} {node.name} byte size {byte_size} is smaller "
                    f"than native C {node.alloc_type} size {native_size}"
                )
            return
        raw = str(node.initializer.value)
        if raw.startswith("'") and raw.endswith("'") and len(raw) == 3:
            value = ord(raw[1])
        else:
            try:
                value = int(raw.rstrip("uUlL"), 0)
            except ValueError:
                return
        sizes = {
            "char": (1, -(2**7), 2**7 - 1),
            "short": (2, -(2**15), 2**15 - 1),
            "int": (4, -(2**31), 2**31 - 1),
            "signed": (4, -(2**31), 2**31 - 1),
            "unsigned": (4, 0, 2**32 - 1),
            "long": (8, -(2**63), 2**63 - 1),
        }
        native_size, native_min, native_max = sizes[node.alloc_type]
        if byte_size <= native_size:
            if value < native_min or value > native_max:
                raise SyntaxError(
                    f"initializer {value} for allocate {node.alloc_type} {node.name} exceeds "
                    f"native C {node.alloc_type} range ({native_min}..{native_max})"
                )
        bit_count = byte_size * 8
        if node.alloc_type == "unsigned":
            byte_min, byte_max = 0, (2**bit_count) - 1
        else:
            byte_min = -(2 ** (bit_count - 1))
            byte_max = (2 ** (bit_count - 1)) - 1
        if value < byte_min or value > byte_max:
            raise SyntaxError(
                f"initializer {value} for allocate {node.alloc_type} {node.name} exceeds "
                f"{byte_size}-byte {node.alloc_type} range ({byte_min}..{byte_max})"
            )

    # --------------------------------------------------------------- scopes

    @staticmethod
    def _push_scope(context):
        context.scope_stack.append({})

    @staticmethod
    def _current_binding(name, context):
        if name not in context.locals:
            return None
        return (
            context.locals[name],
            context.unsigned_locals.get(name, False),
            context.pointer_targets.get(name),
            context.local_types.get(name),
            context.local_arrays.get(name),
        )

    @staticmethod
    def _pop_scope(context):
        scope = context.scope_stack.pop()
        for name, previous in reversed(list(scope.items())):
            if previous is None:
                context.locals.pop(name, None)
                context.unsigned_locals.pop(name, None)
                context.pointer_targets.pop(name, None)
                context.local_types.pop(name, None)
                context.local_arrays.pop(name, None)
            else:
                (
                    context.locals[name],
                    context.unsigned_locals[name],
                    pointer_target,
                    source_type,
                    shape,
                ) = previous
                if pointer_target is None:
                    context.pointer_targets.pop(name, None)
                else:
                    context.pointer_targets[name] = pointer_target
                if source_type is None:
                    context.local_types.pop(name, None)
                else:
                    context.local_types[name] = source_type
                if shape is None:
                    context.local_arrays.pop(name, None)
                else:
                    context.local_arrays[name] = shape

    def verify_module(self):
        """Parse and verify the current LLVM module, reporting verifier diagnostics."""
        try:
            binding.parse_assembly(str(self.ir_module.module)).verify()
        except (RuntimeError, ValueError) as exc:
            raise MidLevelLoweringError(
                f"LLVM module verification failed: {exc}"
            ) from exc
