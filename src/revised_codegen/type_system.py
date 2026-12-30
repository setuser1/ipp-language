"""Shared type normalization and LLVM type mapping."""

from llvmlite import ir

_LLVM_TYPES = {
    "void": ir.VoidType(),
    "char": ir.IntType(8),
    "signed char": ir.IntType(8),
    "unsigned char": ir.IntType(8),
    "short": ir.IntType(16),
    "short int": ir.IntType(16),
    "unsigned short": ir.IntType(16),
    "unsigned short int": ir.IntType(16),
    "int": ir.IntType(32),
    "signed": ir.IntType(32),
    "signed int": ir.IntType(32),
    "unsigned": ir.IntType(32),
    "unsigned int": ir.IntType(32),
    "long": ir.IntType(64),
    "long int": ir.IntType(64),
    "signed long": ir.IntType(64),
    "signed long int": ir.IntType(64),
    "unsigned long": ir.IntType(64),
    "unsigned long int": ir.IntType(64),
    "long long": ir.IntType(64),
    "long long int": ir.IntType(64),
    "signed long long": ir.IntType(64),
    "unsigned long long": ir.IntType(64),
    "unsigned long long int": ir.IntType(64),
    "size_t": ir.IntType(64),
    "float": ir.FloatType(),
    "double": ir.DoubleType(),
    "long double": ir.DoubleType(),
    "string": ir.PointerType(),
    "va_list": ir.PointerType(),
}

_QUALIFIERS = {"const", "volatile", "static", "extern", "inline", "register"}


def normalize_parameter(parameter):
    """Return a parser parameter as a validated (type, name) pair."""
    if not isinstance(parameter, (tuple, list)) or len(parameter) not in (2, 3):
        raise ValueError(f"invalid parser parameter: {parameter!r}")
    parameter_type, parameter_name = parameter[0], parameter[1]
    if not isinstance(parameter_type, str) or not isinstance(parameter_name, str):
        raise ValueError(f"invalid parser parameter: {parameter!r}")
    return parameter_type, parameter_name


def normalize_type_name(type_name: str) -> str:
    """Collapse whitespace, drop qualifiers, and normalize pointer stars."""
    text = " ".join(str(type_name).replace("*", " * ").split())
    if not text:
        return text
    parts = [part for part in text.split() if part not in _QUALIFIERS]
    stars = 0
    while parts and parts[-1] == "*":
        parts.pop()
        stars += 1
    base = " ".join(parts)
    if " *" in base:
        # Keep embedded stars orderly; base types normally have none.
        base = " ".join(base.replace(" *", " * ").split())
    while base.endswith(" *"):
        base = base[:-2].rstrip()
        stars += 1
    if stars:
        return f"{base}{' ' if base else ''}{'*' * stars}"
    return base


def resolve_typedef_name(type_name: str, typedefs) -> str:
    """Resolve typedef aliases, including pointer and chain forms."""
    current = normalize_type_name(type_name)
    seen = set()
    while current not in seen:
        seen.add(current)
        stars = 0
        base = current
        while base.endswith("*"):
            stars += 1
            base = base[:-1].rstrip()
        if base in typedefs:
            resolved = resolve_typedef_name(typedefs[base], typedefs)
            if stars:
                resolved = normalize_type_name(
                    f"{resolved} {'*' * stars}"
                )
            current = resolved
            continue
        if current in typedefs:
            current = resolve_typedef_name(typedefs[current], typedefs)
            continue
        break
    return current


def llvm_type(type_name: str) -> ir.Type:
    """Map a supported C scalar or pointer type to its LLVM representation."""
    type_name = " ".join(type_name.split())
    if type_name.endswith("*"):
        return ir.PointerType()
    if type_name.startswith("enum "):
        return ir.IntType(32)
    if type_name not in _LLVM_TYPES:
        raise ValueError(f"unsupported LLVM type: {type_name}")
    return _LLVM_TYPES[type_name]
