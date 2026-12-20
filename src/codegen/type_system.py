"""Shared type normalization and LLVM type mapping."""

from llvmlite import ir


def normalize_parameter(parameter):
    """Return a parser parameter as a validated (type, name) pair."""
    if not isinstance(parameter, (tuple, list)) or len(parameter) not in (2, 3):
        raise ValueError(f"invalid parser parameter: {parameter!r}")
    parameter_type, parameter_name = parameter[0], parameter[1]
    if not isinstance(parameter_type, str) or not isinstance(parameter_name, str):
        raise ValueError(f"invalid parser parameter: {parameter!r}")
    return parameter_type, parameter_name


def llvm_type(type_name: str) -> ir.Type:
    """Map a supported C scalar or pointer type to its LLVM representation."""
    type_name = " ".join(type_name.split())
    if type_name.endswith("*"):
        return ir.PointerType()

    llvm_types = {
        "void": ir.VoidType(),
        "char": ir.IntType(8),
        "short": ir.IntType(16),
        "int": ir.IntType(32),
        "unsigned": ir.IntType(32),
        "unsigned int": ir.IntType(32),
        "long": ir.IntType(64),
        "unsigned long": ir.IntType(64),
        "float": ir.FloatType(),
        "double": ir.DoubleType(),
        "string": ir.PointerType(),
    }
    try:
        return llvm_types[type_name]
    except KeyError as exc:
        raise ValueError(f"unsupported LLVM type: {type_name}") from exc
