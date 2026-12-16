"""Lowering optimizer for midlevel LLVM IR generation.

Owns expression and type lowering plus the shared lowering context and errors.
midlevel.py composes this mixin with function/statement lowering.
"""

import ast
import re
from dataclasses import dataclass, field
from typing import Dict, List

from llvmlite import ir

import higher
import parser


def _split_literal_suffix(value, non_decimal):
    pattern = r"[uUlL]+$" if non_decimal else r"[uUlLfF]+$"
    match = re.search(pattern, value)
    suffix = match.group(0).lower() if match else ""
    return value[:-len(suffix)] if suffix else value, suffix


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


LoweringContext = FunctionLoweringContext


class LoweringOptimizerMixin:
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
                target_type = higher.front._llvm_type(node.cast_type)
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
            return ir.Constant(ir.IntType(32), value)
        if not isinstance(value, str):
            raise MidLevelLoweringError(
                f"unsupported literal value {value!r}"
            )

        if value.startswith('"'):
            string_value = self._parse_quoted_literal(value, "string")
            if not isinstance(string_value, str):
                raise MidLevelLoweringError(
                    f"invalid string literal {value!r}"
                )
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
        if "." in number:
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
            number, integer_value, suffix, non_decimal = (
                self._parse_integer_literal(value)
            )
        except ValueError as exc:
            raise MidLevelLoweringError(
                f"invalid integer literal {value!r}"
            ) from exc
        needs_64_bits = "l" in suffix or integer_value > 0xFFFFFFFF
        if integer_value > 0x7FFFFFFF and "u" not in suffix and not non_decimal:
            needs_64_bits = True
        bit_width = 64 if needs_64_bits else 32
        integer_type = ir.IntType(bit_width)
        return ir.Constant(integer_type, integer_value)

    @staticmethod
    def _next_string_name(module):
        index = 0
        while f".str.{index}" in module.globals:
            index += 1
        return f".str.{index}"

    @staticmethod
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
            if not self._is_numeric_type(value.type):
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
            pointer_expression = None
            index_expression = None
            subtract_index = False
            left_target = self._pointer_target_type(node.left, context)
            right_target = self._pointer_target_type(node.right, context)
            if left_target is not None and right_target is None:
                pointer_expression = node.left
                index_expression = node.right
                subtract_index = node.op == "-"
            elif node.op == "+" and right_target is not None and left_target is None:
                pointer_expression = node.right
                index_expression = node.left
            if pointer_expression is not None:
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
                    source_etype=self._pointer_target_type(
                        pointer_expression,
                        context,
                    ),
                )

        left = self._lower_expression(node.left, context)
        right = self._lower_expression(node.right, context)
        left_unsigned = self._expression_is_unsigned(node.left, context)
        right_unsigned = self._expression_is_unsigned(node.right, context)
        unsigned = left_unsigned or right_unsigned
        left, right = self._coerce_pair(
            left, right, left_unsigned, right_unsigned, context.builder
        )

        comparison_ops = {"==", "!=", "<", "<=", ">", ">="}
        if node.op in comparison_ops:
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
                return context.builder.icmp_unsigned(
                    node.op, left, right, name="pcmp"
                )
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

    def _lower_conditional_binary(self, node, context):
        if not isinstance(node.right, parser.Binary) or node.right.op != "branch":
            raise MidLevelLoweringError("malformed ternary expression")

        builder = context.builder
        condition = self._to_bool(
            self._lower_expression(node.left, context),
            builder,
        )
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

    @staticmethod
    def _common_value_type(left_type, right_type):
        if left_type == right_type:
            return left_type
        if isinstance(left_type, ir.IntType) and isinstance(right_type, ir.IntType):
            return ir.IntType(max(left_type.width, right_type.width))
        numeric_types = (ir.IntType, ir.FloatType, ir.DoubleType)
        float_types = (ir.FloatType, ir.DoubleType)
        if (
            isinstance(left_type, numeric_types)
            and isinstance(right_type, numeric_types)
            and (
                isinstance(left_type, float_types)
                or isinstance(right_type, float_types)
            )
        ):
            return (
                ir.DoubleType()
                if isinstance(left_type, ir.DoubleType)
                or isinstance(right_type, ir.DoubleType)
                else ir.FloatType()
            )
        raise MidLevelLoweringError(
            f"incompatible conditional expression types '{left_type}' "
            f"and '{right_type}'"
        )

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
        arguments = []
        declaration = self._function_declaration(function.name)
        parameter_types = (
            [
                higher.front._normalize_parameter(parameter)[0]
                for parameter in declaration["params"]
            ]
            if declaration is not None
            else []
        )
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
        call_name = "" if isinstance(function.function_type.return_type, ir.VoidType) else "call"
        return context.builder.call(function, arguments, name=call_name)

    def _resolve_function(self, name):
        function = self.ir_module.functions.get(name)
        if function is not None:
            return function
        if name.startswith("lib~"):
            return self.ir_module.functions.get(name[4:])
        if name.startswith("lib:"):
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
        normalized = " ".join(type_name.split())
        if normalized == "string":
            return ir.IntType(8)
        if normalized.endswith("*"):
            try:
                return higher.front._llvm_type(normalized[:-1].strip())
            except ValueError:
                return None
        return None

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
        if left.type == right.type:
            return left, right
        if isinstance(left.type, (ir.IntType, ir.FloatType, ir.DoubleType)) and isinstance(
            right.type, (ir.IntType, ir.FloatType, ir.DoubleType)
        ):
            if isinstance(left.type, (ir.FloatType, ir.DoubleType)) or isinstance(
                right.type, (ir.FloatType, ir.DoubleType)
            ):
                target_type = (
                    ir.DoubleType()
                    if isinstance(left.type, ir.DoubleType)
                    or isinstance(right.type, ir.DoubleType)
                    else ir.FloatType()
                )
            else:
                target_type = ir.IntType(max(left.type.width, right.type.width))
            return (
                self._cast_value(left, target_type, left_unsigned, builder),
                self._cast_value(right, target_type, right_unsigned, builder),
            )
        raise MidLevelLoweringError(
            f"incompatible expression types '{left.type}' and '{right.type}'"
        )

    @staticmethod
    def _cast_value(value, target_type, unsigned, builder, target_unsigned=None):
        if target_unsigned is None:
            target_unsigned = unsigned
        if value.type == target_type:
            return value
        if isinstance(value.type, ir.IntType) and isinstance(target_type, ir.IntType):
            if value.type.width < target_type.width:
                operation = "zext" if value.type.width == 1 or unsigned else "sext"
                return getattr(builder, operation)(value, target_type, name=operation)
            if value.type.width > target_type.width:
                return builder.trunc(value, target_type, name="trunc")
        conversions = (
            (ir.IntType, (ir.FloatType, ir.DoubleType), "uitofp" if unsigned else "sitofp"),
            ((ir.FloatType, ir.DoubleType), ir.IntType, "fptoui" if target_unsigned else "fptosi"),
            (ir.FloatType, ir.DoubleType, "fpext"),
            (ir.DoubleType, ir.FloatType, "fptrunc"),
            (ir.PointerType, ir.PointerType, "bitcast"),
            (ir.PointerType, ir.IntType, "ptrtoint"),
            (ir.IntType, ir.PointerType, "inttoptr"),
        )
        for source_types, target_types, operation in conversions:
            if isinstance(value.type, source_types) and isinstance(target_type, target_types):
                return getattr(builder, operation)(value, target_type, name=operation)
        raise MidLevelLoweringError(
            f"cannot cast '{value.type}' to '{target_type}'"
        )

    @staticmethod
    def _is_numeric_type(value_type):
        return isinstance(value_type, (ir.IntType, ir.FloatType, ir.DoubleType))

    @staticmethod
    def _is_unsigned_type(type_name):
        normalized = " ".join(type_name.split())
        return normalized.startswith("unsigned")

    def _expression_is_unsigned(self, node, context):
        if isinstance(node, parser.Literal) and isinstance(node.value, str):
            try:
                _, integer_value, suffix, non_decimal = (
                    self._parse_integer_literal(node.value)
                )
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
                    node.right.left,
                    context,
                ) or self._expression_is_unsigned(node.right.right, context)
            if node.op in (
                "==",
                "!=",
                "<",
                "<=",
                ">",
                ">=",
                "&&",
                "||",
            ):
                return False
            return self._expression_is_unsigned(node.left, context) or (
                self._expression_is_unsigned(node.right, context)
            )
        return False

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
