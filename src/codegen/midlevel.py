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
from typing import Dict, List

from llvmlite import binding, ir

import parser
import type_lowering
import type_system

__all__ = [
    'FunctionLoweringContext',
    'MidLevelLowerer',
    'MidLevelLoweringError',
    'UnsupportedMidLevelLoweringError',
]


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


class MidLevelLowerer:
    """Set up LLVM function bodies using declarations from higher.IRModule."""

    def __init__(self, ir_module):
        if not hasattr(ir_module, "module") or not hasattr(ir_module, "functions"):
            raise TypeError("ir_module must provide module and functions")
        self.ir_module = ir_module
        self.contexts = {}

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

        normalized_params = [
            type_system.normalize_parameter(parameter)
            for parameter in function_node.params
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
        if len(function_node.params) != len(function.args):
            raise MidLevelLoweringError(
                f"parameter count mismatch for function '{function_node.name}'"
            )
        if [argument.name for argument in function.args] != parameter_names:
            raise MidLevelLoweringError(
                f"parameter name mismatch for function '{function_node.name}'"
            )

        return_type = " ".join(function_node.ret_type.split())
        try:
            expected_return_type = type_system.llvm_type(return_type)
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"unsupported return type '{return_type}' for function "
                f"'{function_node.name}'"
            ) from exc
        if str(function.function_type.return_type) != str(expected_return_type):
            raise MidLevelLoweringError(
                f"return type mismatch for function '{function_node.name}'"
            )

        for (parameter_type, parameter_name), argument in zip(
            normalized_params, function.args
        ):
            try:
                expected_parameter_type = type_system.llvm_type(parameter_type)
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
        if function.blocks:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' already has an entry block"
            )

        builder = ir.IRBuilder(function.append_basic_block("entry"))
        context = FunctionLoweringContext(
            module=self.ir_module.module,
            function=function,
            builder=builder,
            return_type=expected_return_type,
            return_unsigned=self._is_unsigned_type(return_type),
            scope_stack=[{}],
        )

        for argument, (_, parameter_name) in zip(function.args, normalized_params):
            slot = self._allocate_local(
                function, argument.type, f"{parameter_name}.addr", builder
            )
            builder.store(argument, slot)
            context.locals[parameter_name] = slot
            context.scope_stack[0][parameter_name] = None

        context.unsigned_locals = {
            name: self._is_unsigned_type(parameter_type)
            for parameter_type, name in normalized_params
        }
        context.pointer_targets = {
            name: self._pointee_type(parameter_type)
            for parameter_type, name in normalized_params
            if self._pointee_type(parameter_type) is not None
        }

        for statement in function_node.body.stmts:
            if builder.block.is_terminated:
                break
            self._lower_statement(statement, context)

        if not builder.block.is_terminated:
            if isinstance(expected_return_type, ir.VoidType):
                builder.ret_void()
            else:
                raise MidLevelLoweringError(
                    f"function '{function_node.name}' can reach its end without "
                    "returning a value"
                )

        self.verify_module()
        self.contexts[function_node.name] = context
        return context

    # ---------------------------------------------------------------- expressions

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
            if not isinstance(node.target, parser.Var):
                raise UnsupportedMidLevelLoweringError(
                    "assignment is currently supported only for local variables"
                )
            slot = self._require_local(node.target.name, context)
            value = self._lower_expression(node.value, context)
            value = self._cast_value(
                value,
                slot.allocated_type,
                self._expression_is_unsigned(node.value, context),
                context.builder,
                context.unsigned_locals.get(node.target.name, False),
            )
            context.builder.store(value, slot)
            return value
        if isinstance(node, parser.Var):
            slot = self._require_local(node.name, context)
            return context.builder.load(slot, name=node.name)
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
                target_type = type_system.llvm_type(node.cast_type)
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
        raise UnsupportedMidLevelLoweringError(
            f"unsupported expression node '{type(node).__name__}'"
        )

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
            return context.builder.gep(
                global_string,
                [ir.Constant(ir.IntType(32), 0), ir.Constant(ir.IntType(32), 0)],
                inbounds=True,
                name="string",
                source_etype=array_type,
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
            raise UnsupportedMidLevelLoweringError(
                "sizeof expression lowering requires target data layout"
            )
        if node.op == "&":
            if not isinstance(node.operand, parser.Var):
                raise UnsupportedMidLevelLoweringError(
                    "address-of is currently supported only for local variables"
                )
            return self._require_local(node.operand.name, context)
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
        if node.op in ("++", "--"):
            if not isinstance(node.operand, parser.Var):
                raise UnsupportedMidLevelLoweringError(
                    f"'{node.op}' requires a local variable"
                )
            slot = self._require_local(node.operand.name, context)
            old_value = builder.load(slot, name=node.operand.name)
            if isinstance(old_value.type, ir.IntType):
                one = ir.Constant(old_value.type, 1)
                operation, name = (
                    (builder.add, "inc") if node.op == "++" else (builder.sub, "dec")
                )
            elif isinstance(old_value.type, (ir.FloatType, ir.DoubleType)):
                one = ir.Constant(old_value.type, 1.0)
                operation, name = (
                    (builder.fadd, "finc") if node.op == "++" else (builder.fsub, "fdec")
                )
            else:
                raise MidLevelLoweringError(
                    f"'{node.op}' requires an arithmetic local variable"
                )
            new_value = operation(old_value, one, name=name)
            builder.store(new_value, slot)
            return new_value if node.prefix else old_value
        raise UnsupportedMidLevelLoweringError(
            f"unsupported unary operator '{node.op}'"
        )

    def _lower_binary(self, node, context):
        if node.op in ("&&", "||"):
            return self._lower_logical_binary(node, context)
        if node.op == "?:":
            return self._lower_conditional_binary(node, context)
        if node.op in ("+", "-"):
            offset = self._lower_pointer_offset(node, context)
            if offset is not None:
                return offset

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
        if isinstance(node.callee, parser.LibAccess):
            function = self._lower_expression(node.callee, context)
        elif isinstance(node.callee, parser.Var):
            function = self._resolve_function(node.callee.name)
            if function is None:
                raise MidLevelLoweringError(
                    f"unresolved function '{node.callee.name}'"
                )
        else:
            raise UnsupportedMidLevelLoweringError(
                f"unsupported call target '{type(node.callee).__name__}'"
            )
        if len(node.args) != len(function.args):
            raise MidLevelLoweringError(
                f"argument count mismatch calling '{function.name}'"
            )
        declaration = self._function_declaration(function.name)
        parameter_types = (
            [
                type_system.normalize_parameter(parameter)[0]
                for parameter in declaration["params"]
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
        call_name = (
            "" if isinstance(function.function_type.return_type, ir.VoidType) else "call"
        )
        return context.builder.call(function, arguments, name=call_name)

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

    @staticmethod
    def _pointee_type(type_name):
        return type_lowering.pointee_type(type_name)

    def _pointer_target_type(self, expression, context):
        if isinstance(expression, parser.Var):
            return context.pointer_targets.get(expression.name)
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
                return slot.allocated_type if slot is not None else None
        if isinstance(expression, parser.Cast):
            return self._pointee_type(expression.cast_type)
        if isinstance(expression, parser.Literal) and isinstance(expression.value, str):
            if expression.value.startswith('"'):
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

    @staticmethod
    def _is_unsigned_type(type_name):
        return type_lowering.is_unsigned_type(type_name)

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
            return context.unsigned_locals.get(node.name, False)
        if isinstance(node, parser.Cast):
            return self._is_unsigned_type(node.cast_type)
        if isinstance(node, parser.Unary):
            return node.op not in ("!", "sizeof") and self._expression_is_unsigned(
                node.operand, context
            )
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
            try:
                return self._integer_literal_type(node.value)
            except ValueError:
                return ir.DoubleType()
        if isinstance(node, parser.Var):
            slot = context.locals.get(node.name)
            return slot.allocated_type if slot is not None else ir.IntType(32)
        if isinstance(node, parser.Cast):
            try:
                return type_system.llvm_type(node.cast_type)
            except ValueError:
                return ir.IntType(32)
        if isinstance(node, parser.Unary):
            return self._expression_llvm_type(node.operand, context)
        if isinstance(node, parser.Binary):
            left_type = self._expression_llvm_type(node.left, context)
            right_type = self._expression_llvm_type(node.right, context)
            return type_lowering.common_value_type(left_type, right_type)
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
        if context.builder.block.is_terminated:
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
        if isinstance(node, parser.ExprStmt):
            if node.expr is not None:
                self._lower_expression(node.expr, context)
            return
        if isinstance(node, (parser.Assignment, parser.Binary, parser.Unary, parser.Call)):
            self._lower_expression(node, context)
            return
        raise UnsupportedMidLevelLoweringError(
            f"unsupported statement node '{type(node).__name__}'"
        )

    def _lower_statement_sequence(self, node, context):
        statements = node.stmts if isinstance(node, parser.Compound) else [node]
        for statement in statements:
            if context.builder.block.is_terminated:
                break
            self._lower_statement(statement, context)

    def _lower_declaration(self, node, context):
        if "(func prototype)" in node.var_type:
            raise UnsupportedMidLevelLoweringError(
                f"local function prototype '{node.name}' is not supported"
            )
        if node.array_size is not None or node.dimensions:
            raise UnsupportedMidLevelLoweringError(
                f"array declaration '{node.name}' is not supported"
            )
        if node.name in context.scope_stack[-1]:
            raise MidLevelLoweringError(
                f"duplicate local declaration '{node.name}' in the same scope"
            )
        try:
            value_type = type_system.llvm_type(node.var_type)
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
        context.unsigned_locals[node.name] = self._is_unsigned_type(node.var_type)
        pointee_type = self._pointee_type(node.var_type)
        if pointee_type is None:
            context.pointer_targets.pop(node.name, None)
        else:
            context.pointer_targets[node.name] = pointee_type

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
        )

    @staticmethod
    def _pop_scope(context):
        scope = context.scope_stack.pop()
        for name, previous in reversed(list(scope.items())):
            if previous is None:
                context.locals.pop(name, None)
                context.unsigned_locals.pop(name, None)
                context.pointer_targets.pop(name, None)
            else:
                (
                    context.locals[name],
                    context.unsigned_locals[name],
                    pointer_target,
                ) = previous
                if pointer_target is None:
                    context.pointer_targets.pop(name, None)
                else:
                    context.pointer_targets[name] = pointer_target

    def verify_module(self):
        """Parse and verify the current LLVM module, reporting verifier diagnostics."""
        try:
            binding.parse_assembly(str(self.ir_module.module)).verify()
        except (RuntimeError, ValueError) as exc:
            raise MidLevelLoweringError(
                f"LLVM module verification failed: {exc}"
            ) from exc


# TODO(midlevel): Add aggregate/string operations, sizeof with target layout,
# indexed access, indirect/variadic calls, and remaining C conversion rules.
