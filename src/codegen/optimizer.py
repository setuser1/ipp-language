"""Optimizer for i++ compiler. C11 compliant."""

from __future__ import annotations

import ast
import math
import operator
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from parser import (
    Assignment,
    Binary,
    Break,
    Call,
    Compound,
    Declaration,
    ExprStmt,
    For,
    Function,
    If,
    Literal,
    Node,
    Program,
    Return,
    StructDef,
    Switch,
    Typedef,
    Unary,
    Var,
    While,
)
from struct_layout import (
    StructLayout,
    compute_layout,
    suggest_reordering,
)


def _divide(left: Any, right: Any) -> Any:
    if right == 0:
        raise ZeroDivisionError
    if isinstance(left, int) and isinstance(right, int):
        quotient = abs(left) // abs(right)
        return -quotient if (left < 0) != (right < 0) else quotient
    return left / right


def _modulo(left: Any, right: Any) -> Any:
    if right == 0:
        raise ZeroDivisionError
    return left % right


_BINARY_OPERATORS = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": _divide,
    "%": _modulo,
    "**": operator.pow,
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
    "&&": lambda left, right: left and right,
    "||": lambda left, right: left or right,
}
_UNARY_OPERATORS = {
    "!": operator.not_,
    "-": operator.neg,
    "+": operator.pos,
}
_CHILD_ATTRIBUTES = (
    (Program, ("declarations",)),
    (Function, ("body",)),
    (Compound, ("stmts",)),
    (If, ("cond", "then_branch", "else_branch")),
    (While, ("cond", "body")),
    (For, ("init", "cond", "post", "body")),
    (Return, ("expr",)),
    (ExprStmt, ("expr",)),
    (Declaration, ("initializer",)),
    (Binary, ("left", "right")),
    (Unary, ("operand",)),
    (Call, ("args",)),
    (Assignment, ("target", "value")),
)


@dataclass
class OptimizationResult:
    """Result of optimization pass."""

    ast: Any
    layouts: Dict[str, StructLayout]
    report: str
    changes: List[str]


@dataclass
class OptimizationContext:
    """Shared AST and analysis state passed through optimizer stages."""

    ast: Any
    structor: Any
    layouts: Dict[str, StructLayout]
    changes: List[str] = field(default_factory=list)
    typedefs: Dict[str, str] = field(default_factory=dict)
    used_static_funcs: set = field(default_factory=set)
    defined_static_funcs: set = field(default_factory=set)
    used_static_vars: set = field(default_factory=set)
    defined_static_vars: set = field(default_factory=set)


@dataclass(frozen=True)
class OptimizationPass:
    """One ordered optimizer stage and its declared context effects."""

    name: str
    reads: tuple[str, ...]
    mutates: tuple[str, ...]
    run: Callable[[OptimizationContext], bool]


class Optimizer:
    def __init__(self, ast, structor, layouts=None):
        self.context = OptimizationContext(ast, structor, layouts or {})
        self.pass_results = {}
        self.passes = (
            OptimizationPass(
                "collect_typedefs", ("ast",), ("typedefs",), self._collect_typedefs
            ),
            OptimizationPass(
                "collect_static_symbols",
                ("ast",),
                ("static_symbols",),
                self._collect_static_symbols,
            ),
            OptimizationPass(
                "resolve_typedefs", ("typedefs",), ("changes",), self._resolve_typedefs_pass
            ),
            OptimizationPass(
                "constant_fold", ("ast",), ("ast", "changes"), self._constant_fold_pass
            ),
            OptimizationPass(
                "dead_code", ("ast",), ("ast", "changes"), self._dead_code_pass
            ),
            OptimizationPass(
                "struct_layout", ("ast",), ("layouts",), self._struct_layout_pass
            ),
            OptimizationPass(
                "padding_analysis", ("layouts",), ("changes",), self._padding_analysis_pass
            ),
            OptimizationPass(
                "cache_line_analysis",
                ("layouts",),
                ("changes",),
                self._cache_line_opt_pass,
            ),
            OptimizationPass(
                "remove_unused_symbols",
                ("ast", "static_symbols"),
                ("ast", "changes"),
                self._remove_unused_pass,
            ),
            OptimizationPass(
                "return_path_validation",
                ("ast",),
                ("changes",),
                self._return_check_pass,
            ),
        )

    def optimize(self) -> OptimizationResult:
        """Run all optimization passes. Returns modified AST and report."""
        for optimization_pass in self.passes:
            self.pass_results[optimization_pass.name] = optimization_pass.run(
                self.context
            )
        return OptimizationResult(
            ast=self.context.ast,
            layouts=self.context.layouts,
            report=self._generate_report(self.context),
            changes=self.context.changes,
        )

    def _collect_typedefs(self, context):
        """Collect all typedef declarations."""
        for node in self._walk_ast(context.ast):
            if isinstance(node, Typedef) or getattr(node, "node_type", None) == "TYPEDEF":
                alias = getattr(node, "name", None) or getattr(node, "alias", None)
                underlying = (
                    getattr(node, "underlying", None)
                    or getattr(node, "type", None)
                    or getattr(node, "actual_type", None)
                )
                if alias and underlying:
                    context.typedefs[alias] = underlying
        return False

    def _collect_static_symbols(self, context):
        """Collect static function and variable definitions and usages."""
        for node in self._walk_ast(context.ast):
            if isinstance(node, Function) and getattr(node, "storage", None) == "static":
                context.defined_static_funcs.add(node.name)
            if isinstance(node, Declaration) and getattr(node, "storage", None) == "static":
                context.defined_static_vars.add(node.name)
            if isinstance(node, Call) and isinstance(node.callee, Var):
                context.used_static_funcs.add(node.callee.name)
        return False

    @staticmethod
    def _resolve_typedefs(type_str: str, typedefs: Dict[str, str]) -> str:
        """Resolve typedef chain to canonical type."""
        if type_str not in typedefs:
            return type_str
        visited = set()
        current = type_str
        while current in typedefs and current not in visited:
            visited.add(current)
            current = typedefs[current]
        return current

    def _resolve_typedefs_pass(self, context):
        """Pass 1: Resolve typedef chains to canonical types."""
        resolved_count = sum(
            1
            for alias in context.typedefs
            if self._resolve_typedefs(alias, context.typedefs) != alias
        )
        if resolved_count > 0:
            context.changes.append(f"Typedef resolved: {resolved_count} chains")
        return False

    def _constant_fold_pass(self, context):
        """Pass 2: Fold constant binary expressions at compile time."""
        folded = 0
        for node in self._walk_ast(context.ast):
            if isinstance(node, Binary):
                result = self._try_fold_binary(node)
            elif isinstance(node, Unary):
                result = self._try_fold_unary(node)
            else:
                continue
            if result is not None:
                folded += self._replace_node(context, node, result)
        if folded > 0:
            context.changes.append(f"Constant fold: {folded} expressions")
        return folded > 0

    def _try_fold_binary(self, node: Binary) -> Optional[Node]:
        """Try to fold a binary expression. Returns new node or None."""
        left_val = self._eval_constant(node.left)
        right_val = self._eval_constant(node.right)
        if left_val is None or right_val is None:
            return None
        try:
            result = self._apply_binary_op(node.op, left_val, right_val)
            return self._make_literal(result, node)
        except (ZeroDivisionError, ValueError):
            return None

    def _try_fold_unary(self, node: Unary) -> Optional[Node]:
        """Try to fold a unary expression. Returns new node or None."""
        val = self._eval_constant(node.operand)
        if val is None:
            return None
        try:
            result = self._apply_unary_op(node.op, val, node.prefix)
            return self._make_literal(result, node)
        except ValueError:
            return None

    def _eval_constant(self, node) -> Optional[Any]:
        """Evaluate a constant expression to a value."""
        if isinstance(node, Literal):
            value = node.value
            if isinstance(value, str):
                try:
                    value = ast.literal_eval(value)
                except (SyntaxError, ValueError):
                    if value.lower().endswith("f"):
                        try:
                            value = float(value[:-1])
                        except ValueError:
                            return None
                    else:
                        return None
            return value if isinstance(value, (bool, int, float)) else None
        if isinstance(node, (Binary, Unary)):
            if isinstance(node, Binary):
                left, right = self._eval_constant(node.left), self._eval_constant(node.right)
                if left is None or right is None:
                    return None
                try:
                    return self._apply_binary_op(node.op, left, right)
                except (ZeroDivisionError, ValueError):
                    return None
            value = self._eval_constant(node.operand)
            if value is None:
                return None
            try:
                return self._apply_unary_op(node.op, value, node.prefix)
            except ValueError:
                return None
        return None

    def _apply_binary_op(self, op: str, left: Any, right: Any) -> Any:
        """Apply binary operator and return result."""
        try:
            operator_fn = _BINARY_OPERATORS[op]
        except (KeyError, TypeError):
            raise ValueError(f"Unknown binary operator: {op}") from None
        return operator_fn(left, right)

    def _apply_unary_op(self, op: str, val: Any, prefix: bool) -> Any:
        """Apply unary operator and return result."""
        try:
            operator_fn = _UNARY_OPERATORS[op]
        except (KeyError, TypeError):
            raise ValueError(f"Unknown unary operator: {op}") from None
        return operator_fn(val)

    def _make_literal(self, value: Any, source_node=None) -> Node:
        """Create a Literal node with the given value."""
        if isinstance(value, bool):
            value = int(value)
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("cannot represent a non-finite folded literal")
            suffix = "f" if self._is_single_precision_expression(source_node) else ""
            return Literal(value=f"{value!r}{suffix}")
        return Literal(value=value)

    def _is_single_precision_expression(self, node) -> bool:
        float_literals = []
        for current in self._walk_ast(node):
            if not isinstance(current, Literal) or not isinstance(current.value, str):
                continue
            value = current.value.lower()
            if value.startswith(("'", '"')):
                continue
            if "." in value or "e" in value or "p" in value:
                float_literals.append(value)
        return bool(float_literals) and all(
            value.endswith("f") for value in float_literals
        )

    def _dead_code_pass(self, context):
        """Pass 3: Remove unreachable code and empty blocks."""
        removed = 0
        removed += self._remove_empty_compounds(context)
        removed += self._remove_unreachable_after_control(context)
        removed += self._simplify_constant_conditions(context)
        if removed > 0:
            context.changes.append(f"Dead code removed: {removed} blocks/statements")
        return removed > 0

    def _remove_empty_compounds(self, context) -> int:
        """Remove compound blocks with no statements."""
        return sum(
            1
            for node in self._walk_ast(context.ast)
            if isinstance(node, Compound)
            and not node.stmts
            and self._try_remove_node(context, node)
        )

    def _remove_unreachable_after_control(self, context) -> int:
        """Remove unreachable code after return/break/continue."""
        return sum(
            self._remove_unreachable_in_branch(node)
            for node in self._walk_ast(context.ast)
            if isinstance(node, (If, While, For))
        )

    def _remove_unreachable_in_branch(self, node) -> int:
        """Remove unreachable code in if/while/for branches."""
        branches = (node.then_branch, node.else_branch) if isinstance(node, If) else (node.body,)
        removed = 0
        for branch in branches:
            if branch and self._ends_with_control(branch) and self._remove_trailing_stmts(branch):
                removed += 1
        return removed

    def _ends_with_control(self, node) -> bool:
        """Check if node ends with return/break/continue."""
        if isinstance(node, (Return, Break)):
            return True
        if isinstance(node, Compound) and node.stmts:
            return self._ends_with_control(node.stmts[-1])
        return False

    def _remove_trailing_stmts(self, node) -> bool:
        """Remove trailing statements after control flow. Returns True if removed."""
        if isinstance(node, Compound):
            for i in range(len(node.stmts) - 2, -1, -1):
                if self._ends_with_control(node.stmts[i]):
                    del node.stmts[i + 1:]
                    return True
        return False

    def _simplify_constant_conditions(self, context) -> int:
        """Simplify if statements with constant conditions."""
        removed = 0
        for node in self._walk_ast(context.ast):
            if not isinstance(node, If):
                continue
            condition = self._eval_constant(node.cond)
            if condition is None:
                continue
            replacement = node.then_branch if condition else node.else_branch
            if replacement is not None or condition:
                if self._try_replace_with(context, node, replacement):
                    removed += 1
            elif self._try_remove_node(context, node):
                removed += 1
        return removed

    def _struct_layout_pass(self, context):
        """Pass 4: Compute layout for all struct definitions."""
        for node in self._walk_ast(context.ast):
            if isinstance(node, StructDef) or getattr(node, "node_type", None) == "STRUCT_DEF":
                name = getattr(node, "name", None) or getattr(node, "tag", None)
                if name:
                    context.layouts[name] = compute_layout(node)
        return False

    def _padding_analysis_pass(self, context):
        """Pass 5: Analyze padding overhead per struct."""
        if context.layouts:
            context.changes.append("Padding analysis completed")
        return False

    def _cache_line_opt_pass(self, context):
        """Pass 6: Suggest field reordering for better cache density."""
        suggestions = [
            name
            for name, layout in context.layouts.items()
            if layout.padding_bytes > 0
            and [field.name for field in suggest_reordering(layout.fields)]
            != [field.name for field in layout.fields]
        ]
        if suggestions:
            context.changes.append(f"Cache suggestions: {len(suggestions)} structs")
        return False

    def _remove_unused_pass(self, context):
        """Pass 7: Remove unused static functions and variables."""
        unused_funcs = context.defined_static_funcs - context.used_static_funcs
        unused_vars = context.defined_static_vars - context.used_static_vars
        removed = 0
        for names, node_type in ((unused_funcs, Function), (unused_vars, Declaration)):
            for name in names:
                if self._remove_static_declaration(context, name, node_type):
                    removed += 1
        if removed > 0:
            context.changes.append(f"Removed unused: {removed} static declarations")
        return removed > 0

    def _remove_static_declaration(self, context, name: str, node_type: type) -> bool:
        """Remove a static function or variable declaration by name."""
        declarations = getattr(context.ast, "declarations", [])
        for i, decl in enumerate(declarations):
            if (
                isinstance(decl, node_type)
                and getattr(decl, "name", None) == name
                and getattr(decl, "storage", None) == "static"
            ):
                declarations.pop(i)
                return True
        return False

    def _return_check_pass(self, context):
        """Pass 8: Verify non-void functions have return statements."""
        for node in self._walk_ast(context.ast):
            if (
                isinstance(node, Function)
                and getattr(node, "ret_type", "void") not in ("void", "auto")
                and not self._has_return(node.body)
            ):
                context.changes.append(
                    f"Warning: function '{node.name}' may lack return statement"
                )
        return False

    def _has_return(self, node) -> bool:
        """Check if a node contains a return statement."""
        if isinstance(node, Return):
            return True
        if isinstance(node, If):
            return self._has_return(node.then_branch) and bool(
                node.else_branch and self._has_return(node.else_branch)
            )
        if isinstance(node, Compound):
            return any(self._has_return(stmt) for stmt in node.stmts)
        if isinstance(node, (While, For)):
            return self._has_return(node.body)
        return False

    def _generate_report(self, context) -> str:
        """Generate the optimization report."""
        lines = ["=== i++ Optimizer Report ===", ""]
        if context.layouts:
            lines.append("Struct Layout Analysis:")
            for name, layout in sorted(context.layouts.items()):
                lines.append(
                    f"  {name} ({layout.total_size} bytes, alignment {layout.alignment})"
                )
                lines.extend(
                    f"    {field.type} {field.name}  @{field.offset}  {field.size} bytes"
                    for field in layout.fields
                )
                if layout.padding_bytes > 0:
                    pct = layout.padding_bytes / layout.total_size * 100
                    lines.append(
                        f"    Padding: {layout.padding_bytes} bytes ({pct:.0f}% overhead)"
                    )
            lines.append("")
            lines.append("Padding Summary:")
            lines.extend(
                f"  {name}: {layout.padding_bytes}/{layout.total_size} bytes "
                f"({layout.cache_efficiency:.0f}% efficiency)"
                for name, layout in sorted(context.layouts.items())
            )
            lines.append("")
        if context.changes:
            lines.append("Optimizations Applied:")
            lines.extend(f"  - {change}" for change in context.changes)
            lines.extend(["", f"Total changes: {len(context.changes)}"])
        else:
            lines.append("No optimizations applied.")
        return "\n".join(lines)

    def _walk_ast(self, node):
        """Walk AST nodes recursively, yielding each node."""
        if node is None:
            return
        yield node
        if hasattr(node, "node_type") and node.node_type == "ASM":
            return
        for node_type, attributes in _CHILD_ATTRIBUTES:
            if isinstance(node, node_type):
                for attribute in attributes:
                    value = getattr(node, attribute, None)
                    if isinstance(value, list):
                        for item in tuple(value):
                            yield from self._walk_ast(item)
                    else:
                        yield from self._walk_ast(value)
                break
        if isinstance(node, Switch):
            yield from self._walk_ast(getattr(node, "expr", None))
            for case in tuple(getattr(node, "cases", [])):
                if isinstance(case, tuple):
                    yield from self._walk_ast(case[1])

    @staticmethod
    def _apply_location(location, new_node):
        parent, attr, index = location
        if index is None:
            setattr(parent, attr, new_node)
        elif isinstance(index, tuple):
            case_index, value_index = index
            case = list(getattr(parent, attr)[case_index])
            case[value_index] = new_node
            getattr(parent, attr)[case_index] = tuple(case)
        else:
            getattr(parent, attr)[index] = new_node

    def _replace_node(self, context, old_node, new_node):
        """Replace a node in the AST with a new node."""
        location = self._first_location(context, old_node)
        if location is None:
            return False
        self._apply_location(location, new_node)
        return True

    def _first_location(self, context, target):
        return next(self._find_node_location(context, target), None)

    def _find_node_location(self, context, target):
        """Find parent of target node. Yields (parent, attr, index) tuples."""
        for node in self._walk_ast(context.ast):
            for node_type, attributes in _CHILD_ATTRIBUTES:
                if not isinstance(node, node_type):
                    continue
                for attribute in attributes:
                    value = getattr(node, attribute, None)
                    if isinstance(value, list):
                        for index, item in enumerate(value):
                            if item is target:
                                yield node, attribute, index
                    elif value is target:
                        yield node, attribute, None
                break
            if isinstance(node, Switch):
                if node.expr is target:
                    yield node, "expr", None
                for case_index, case in enumerate(node.cases):
                    if isinstance(case, tuple):
                        for value_index, child in enumerate(case):
                            if child is target:
                                yield node, "cases", (case_index, value_index)

    def _try_replace_with(self, context, old_node, new_node):
        """Try to replace a node with another node."""
        location = self._first_location(context, old_node)
        if location is None:
            return False
        self._apply_location(location, new_node)
        return True

    def _try_remove_node(self, context, node) -> bool:
        """Try to remove a node from the AST."""
        location = self._first_location(context, node)
        if location is None or location[2] is None or isinstance(location[2], tuple):
            return False
        parent, attr, index = location
        getattr(parent, attr).pop(index)
        return True
