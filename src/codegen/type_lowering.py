"""Shared LLVM value conversion and type-coercion operations."""

from llvmlite import ir

import type_system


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
    if is_numeric_type(left.type) and is_numeric_type(right.type):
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
            cast_value(left, target_type, left_unsigned, builder),
            cast_value(right, target_type, right_unsigned, builder),
        )
    raise ValueError(f"incompatible expression types '{left.type}' and '{right.type}'")


def common_value_type(left_type, right_type):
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
    raise ValueError(
        f"incompatible conditional expression types '{left_type}' "
        f"and '{right_type}'"
    )


def is_numeric_type(value_type):
    return isinstance(value_type, (ir.IntType, ir.FloatType, ir.DoubleType))


def is_unsigned_type(type_name):
    normalized = " ".join(type_name.split())
    return normalized.startswith("unsigned")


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
