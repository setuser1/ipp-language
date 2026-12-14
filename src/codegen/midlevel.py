"""
Mid-level LLVM IR lowering.

This stage follows higher.front.lower_to_ir(). higher.py owns the semantic
prepass, library/import metadata, dependency scanning, LLVM module/symbol
creation, and the AST-to-description handoff.

midlevel.py will consume the handoff dictionary and add executable LLVM IR:
  * Materialize basic blocks and local allocas for functions.
  * Lower declarations and initializers into loads, stores, and constants.
  * Lower expressions into LLVM arithmetic, comparisons, casts, and calls.
  * Lower control flow into conditionals, branches, labels, and loops.
  * Reuse the module and function symbols already created by higher.py.
  * Preserve import, declaration, global, and main-dependency metadata.

The lowering boundary is deliberately explicit:
  1. higher.front returns parser AST metadata plus an IRModule payload.
  2. midlevel consumes the function/declaration/globals payload from that pass.
  3. midlevel emits instruction bodies before any target/backend finalization.
  4. backend-specific assembly/code generation may then consume the LLVM module.

Implementation order:
  1. Resolve each function in ir_module.functions and create an entry block.
  2. Build a symbol table for parameters and local declarations.
  3. Allocate stack slots for local variables, then initialize their contents.
  4. Lower parser.Compound bodies one statement at a time.
  5. Lower parser.Declaration and assignment expressions before control flow.
  6. Lower parser.Call and parser.LibAccess expressions with typed arguments.
  7. Add if/else, while, for, do, and switch lowering after expression lowering.
  8. Insert explicit returns and LLVM verify/diagnostic checks.
  9. Keep unsupported nodes explicit rather than silently dropping statements.

LLVM value rules:
  * LLVM scalars are values; C-style variables use an alloca plus load/store.
  * Parameters are SSA values while a function body is lowering.
  * String values remain pointer-backed until a dedicated string lowering exists.
  * unsigned and signed scalar types share LLVM integer widths; signedness
    must be retained separately where comparisons or promotions require it.
  * Pointer types should be lowered with the existing ir.PointerType() representation.
  * Unsupported types must raise through the high-level type-mapping contract.

Control-flow rules:
  * Every emitted branch target must belong to the function being lowered.
  * Each loop must have separate condition, body, increment, and end blocks.
  * break and continue must resolve to the innermost loop or switch context.
  * switch lowering should emit one default case and explicit fall-through edges.
  * Return paths must provide a typed return value or void terminator.

Library and import rules:
  * imports are metadata during the mid-level pass, not implicit LLVM symbols.
  * parser.LibAccess and parser.Include nodes must resolve before call lowering.
  * unresolved functions or symbols must fail explicitly at the lowering boundary.
  * namespace, scoped, specific, and exposed import metadata must remain intact.

Expressions not yet lowered should retain their parser node kind rather than
being reconstructed from lossy text. Comments and placeholder APIs in this file
must not hide missing lowering work or return success-shaped output.
"""

from dataclasses import dataclass, field
from typing import Dict, List

from llvmlite import ir

import parser
import higher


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
    break_targets: List[ir.Block] = field(default_factory=list)
    continue_targets: List[ir.Block] = field(default_factory=list)


LoweringContext = FunctionLoweringContext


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
            higher.front._normalize_parameter(parameter)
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

        registered_names = [argument.name for argument in function.args]
        if registered_names != parameter_names:
            raise MidLevelLoweringError(
                f"parameter name mismatch for function '{function_node.name}'"
            )

        return_type = " ".join(function_node.ret_type.split())
        try:
            expected_return_type = higher.front._llvm_type(return_type)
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
            normalized_params,
            function.args,
        ):
            try:
                expected_parameter_type = higher.front._llvm_type(parameter_type)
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

        if function_node.body.stmts:
            raise UnsupportedMidLevelLoweringError(
                f"function '{function_node.name}' has a non-empty body; "
                "statement lowering is not implemented"
            )

        if return_type != "void":
            raise MidLevelLoweringError(
                f"function '{function_node.name}' has an empty non-void body"
            )

        if function.blocks:
            raise MidLevelLoweringError(
                f"function '{function_node.name}' already has an entry block"
            )

        entry = function.append_basic_block("entry")
        builder = ir.IRBuilder(entry)
        context = FunctionLoweringContext(
            module=self.ir_module.module,
            function=function,
            builder=builder,
        )

        for argument, (_, parameter_name) in zip(function.args, normalized_params):
            slot = builder.alloca(argument.type, name=f"{parameter_name}.addr")
            builder.store(argument, slot)
            context.locals[parameter_name] = slot

        builder.ret_void()
        self.contexts[function_node.name] = context
        return context


# TODO(midlevel): Add expression lowering for literals, variables, unary operators,
# binary operators, casts, function calls, and library accesses.
#
# TODO(midlevel): Add statement lowering for declarations, assignments, compound
# blocks, returns, and explicit control-flow terminators.
#
# TODO(midlevel): Add LLVM module verification and targeted lowering diagnostics
# after all IR instructions have been emitted.
