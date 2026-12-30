"""Shared LLVM value conversion and type-coercion operations."""

from llvmlite import ir

from revised_codegen import type_system


def cast_value(value, target_type, unsigned, builder, target_unsigned=None):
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
    raise ValueError(f"cannot cast '{value.type}' to '{target_type}'")


def coerce_pair(left, right, left_unsigned, right_unsigned, builder):
    if left.type == right.type:
        return left, right
    if not (is_numeric_type(left.type) and is_numeric_type(right.type)):
        raise ValueError(f"incompatible expression types '{left.type}' and '{right.type}'")
    if isinstance(left.type, ir.IntType) and isinstance(right.type, ir.IntType):
        target_unsigned = usual_arithmetic_unsigned(
            left.type,
            right.type,
            left_unsigned,
            right_unsigned,
        )
        target_type = ir.IntType(max(left.type.width, right.type.width))
        return (
            cast_value(left, target_type, left_unsigned, builder, target_unsigned),
            cast_value(right, target_type, right_unsigned, builder, target_unsigned),
        )
    target_type = _common_numeric_type(left.type, right.type)
    return (
        cast_value(left, target_type, left_unsigned, builder),
        cast_value(right, target_type, right_unsigned, builder),
    )


def usual_arithmetic_unsigned(left_type, right_type, left_unsigned, right_unsigned):
    if isinstance(left_type, ir.IntType) and isinstance(right_type, ir.IntType):
        if left_type.width == right_type.width:
            return left_unsigned or right_unsigned
        if left_unsigned and not right_unsigned:
            return left_type.width >= right_type.width
        if right_unsigned and not left_unsigned:
            return right_type.width >= left_type.width
    return False


def _common_numeric_type(left_type, right_type):
    if isinstance(left_type, ir.IntType) and isinstance(right_type, ir.IntType):
        return ir.IntType(max(left_type.width, right_type.width))
    if isinstance(left_type, ir.DoubleType) or isinstance(right_type, ir.DoubleType):
        return ir.DoubleType()
    return ir.FloatType()


def common_value_type(left_type, right_type):
    if left_type == right_type:
        return left_type
    if is_numeric_type(left_type) and is_numeric_type(right_type):
        return _common_numeric_type(left_type, right_type)
    raise ValueError(f"incompatible conditional expression types '{left_type}' and '{right_type}'")


def is_numeric_type(value_type):
    return isinstance(value_type, (ir.IntType, ir.FloatType, ir.DoubleType))


def is_unsigned_type(type_name):
    return " ".join(type_name.split()).startswith("unsigned")


def pointee_type(type_name):
    normalized = " ".join(type_name.split())
    if normalized == "string":
        return ir.IntType(8)
    if normalized.endswith("*"):
        try:
            return type_system.llvm_type(normalized[:-1].strip())
        except ValueError:
            return None
    return None
