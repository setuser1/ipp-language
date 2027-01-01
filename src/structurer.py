"""Structurer stage for the i++ compiler.

The parser produces a partial AST. This stage resolves it through a flat
caller/callee relationship graph and rebuilds a self-contained core output for
code generation. Codegen consumes only the core output and does not read the
graph. See docs/superpowers/specs/2026-12-31-structurer-model-design.md.
"""

from __future__ import annotations

import copy
import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional

import parser as ast_nodes
from const_eval import ConstEvalError, ConstEvaluator, SHADOWED, format_value


PROGRAM_ID = 0
MAIN_ID = 1

_METHOD_HELPERS = {"push", "pop", "remove", "len"}
_ASM_TEXT_SECTIONS = ("section .text", ".section .text")


class StructurerError(SyntaxError):
    """Raised when structurer resolution fails."""


@dataclass(frozen=True)
class SourceLocation:
    """Source position attached to a relationship line."""

    path: Optional[str] = None
    line: int = 0
    column: int = 0


@dataclass(frozen=True)
class Point:
    """One point of a line target.

    A point normally names an item in the line's scope context. ``scope`` is
    set for the ``&`` scoped form: ``scope & item``.
    """

    name: str
    scope: Optional[str] = None

    def __str__(self):
        if self.scope:
            return f"{self.scope} & {self.name}"
        return self.name


@dataclass(frozen=True)
class LineTarget:
    """Target of a relationship line.

    ``operator`` is ``"->"`` for a single point, ``"&&"`` for a chain where
    every point must resolve, and ``"&"`` for a scoped point.
    """

    operator: str
    points: tuple[Point, ...]

    @classmethod
    def point(cls, name: str) -> "LineTarget":
        return cls("->", (Point(name),))

    @classmethod
    def chain(cls, points) -> "LineTarget":
        normalized = tuple(
            point if isinstance(point, Point) else Point(str(point))
            for point in points
        )
        if len(normalized) == 1:
            only = normalized[0]
            if only.scope:
                return cls("&", normalized)
            return cls("->", normalized)
        return cls("&&", normalized)

    @classmethod
    def scoped(cls, scope: str, item: str) -> "LineTarget":
        return cls("&", (Point(item, scope),))

    def __str__(self):
        if self.operator == "&":
            point = self.points[0]
            return f"{point.scope} & {point.name}"
        if self.operator == "&&":
            parts = []
            for point in self.points:
                if point.scope:
                    parts.append(f"({point.scope} & {point.name})")
                else:
                    parts.append(point.name)
            return " && ".join(parts)
        return str(self.points[0]) if self.points else ""


@dataclass
class Line:
    """A directed relationship from a caller to its callee target(s)."""

    caller_id: int
    target: LineTarget
    location: SourceLocation = field(default_factory=SourceLocation)
    scope: str = "program"
    scope_path: tuple[str, ...] = ("program",)
    kind: str = "reference"
    resolved_ids: list[int] = field(default_factory=list)
    boundary: Optional[str] = None


class GraphNode:
    """Base for Caller and Callee graph nodes. Identity is the numeric ID."""

    def __init__(self, node_id: int, name: str, kind: str = "symbol"):
        self.id = node_id
        self.name = name
        self.kind = kind

    def __repr__(self):
        return f"{type(self).__name__}(id={self.id}, name={self.name!r})"


class Caller(GraphNode):
    """A node that depends on and calls other nodes."""

    def __init__(self, node_id: int, name: str, scope: str = "program",
                 scope_path: tuple[str, ...] = ("program",)):
        super().__init__(node_id, name, "caller")
        self.scope = scope
        self.scope_path = tuple(scope_path)
        self.lines: list[Line] = []

    def add_line(self, target: LineTarget, location: Optional[SourceLocation] = None,
                 scope: str = "program", scope_path: tuple[str, ...] = ("program",),
                 kind: str = "reference") -> Line:
        line = Line(
            caller_id=self.id,
            target=target,
            location=location or SourceLocation(),
            scope=scope,
            scope_path=tuple(scope_path),
            kind=kind,
        )
        self.lines.append(line)
        return line


class Callee(GraphNode):
    """A value provider or function target referenced by a caller."""

    def __init__(self, node_id: int, name: str, kind: str = "symbol",
                 var_type: Optional[str] = None,
                 signature: Optional[str] = None,
                 result_type: Optional[str] = None,
                 is_variable: bool = False, is_runtime: bool = False,
                 is_library: bool = False, is_external: bool = False,
                 is_asm: bool = False, is_constexpr: bool = False,
                 is_fexpr: bool = False, value: Any = None,
                 has_value: bool = False):
        super().__init__(node_id, name, kind)
        self.var_type = var_type
        self.signature = signature
        self.result_type = result_type
        self.is_variable = is_variable
        self.is_runtime = is_runtime
        self.is_library = is_library
        self.is_external = is_external
        self.is_asm = is_asm
        self.is_constexpr = is_constexpr
        self.is_fexpr = is_fexpr
        self.value = value
        self.has_value = has_value

    def __repr__(self):
        return (
            f"Callee(id={self.id}, name={self.name!r}, kind={self.kind!r}, "
            f"signature={self.signature!r})"
        )


class RelationshipGraph:
    """Flat caller/callee graph. Nodes are shared and reused by numeric ID.

    Caller 0 is the program. Caller/Callee 1 is ``main``.
    """

    def __init__(self):
        self.callers: dict[int, Caller] = {}
        self.callees: dict[int, Callee] = {}
        self._next_id = MAIN_ID + 1

    def new_id(self) -> int:
        node_id = self._next_id
        self._next_id += 1
        return node_id

    def add_caller(self, node_id: int, name: str, scope: str = "program",
                   scope_path: tuple[str, ...] = ("program",)) -> Caller:
        self._next_id = max(self._next_id, node_id + 1)
        caller = self.callers.get(node_id)
        if caller is None:
            caller = Caller(node_id, name, scope, scope_path)
            self.callers[node_id] = caller
        return caller

    def add_callee(self, node_id: int, name: str, **attributes) -> Callee:
        self._next_id = max(self._next_id, node_id + 1)
        callee = self.callees.get(node_id)
        if callee is None:
            callee = Callee(node_id, name, **attributes)
            self.callees[node_id] = callee
        else:
            for key, value in attributes.items():
                if value is not None:
                    setattr(callee, key, value)
        return callee

    def add_line(self, caller_id: int, target: LineTarget,
                 location: Optional[SourceLocation] = None,
                 scope: str = "program",
                 scope_path: tuple[str, ...] = ("program",),
                 kind: str = "reference") -> Line:
        caller = self.callers.get(caller_id)
        if caller is None:
            raise KeyError(f"unknown caller id: {caller_id}")
        return caller.add_line(target, location, scope, scope_path, kind)

    def node_ids(self) -> list[int]:
        return sorted(set(self.callers) | set(self.callees))

    def nodes(self) -> list[GraphNode]:
        result: list[GraphNode] = []
        for node_id in self.node_ids():
            callee = self.callees.get(node_id)
            if callee is not None:
                result.append(callee)
            caller = self.callers.get(node_id)
            if caller is not None:
                result.append(caller)
        return result


@dataclass
class CoreCall:
    """Resolved runtime call stored on a core tree Call node.

    It stores the final symbol, signature, and result type. It has no graph
    edge, Callee pointer, or scope link.
    """

    symbol: str
    signature: str = ""
    result_type: Optional[str] = None
    boundary: Optional[str] = None
    is_helper: bool = False
    is_library: bool = False


@dataclass
class ScopedSymbol:
    """Lookup metadata for an owner&symbol import."""

    name: str
    var_type: Optional[str] = None
    value: Any = None
    is_variable: bool = True
    kind: str = "variable"


@dataclass
class CoreProgram:
    """Clean core output consumed by code generation and assembly emission."""

    program: ast_nodes.Program
    source_program: ast_nodes.Program
    resolution: Any = None
    asm_blocks: list = field(default_factory=list)
    imports: list = field(default_factory=list)
    exposes: list = field(default_factory=list)
    scoped_symbols: dict = field(default_factory=dict)
    calls: list[CoreCall] = field(default_factory=list)
    constants: dict = field(default_factory=dict)

    def to_ast(self) -> ast_nodes.Program:
        return self.program


@dataclass
class Symbol:
    """Resolver lookup metadata for a declared name."""

    name: str
    kind: str
    scope_id: str
    var_type: Optional[str] = None
    value: Any = None
    has_value: bool = False
    params: tuple = ()
    return_type: Optional[str] = None
    is_constexpr: bool = False
    is_fexpr: bool = False
    is_external: bool = False
    is_asm: bool = False
    is_library: bool = False
    node: Any = None
    array_size: Any = None
    dimensions: Any = None
    node_id: Optional[int] = None


class ScopeInfo:
    """Lookup metadata for one named or anonymous scope."""

    def __init__(self, scope_id: str, display_name: str,
                 parent_id: Optional[str] = None):
        self.id = scope_id
        self.display_name = display_name
        self.parent_id = parent_id
        self.symbols: dict[str, Symbol] = {}


class ScopeTable:
    """Scope lookup metadata. It is not part of the caller/callee hierarchy."""

    def __init__(self):
        self.scopes: dict[str, ScopeInfo] = {
            "program": ScopeInfo("program", "program", None)
        }
        self.named: dict[str, str] = {"program": "program"}
        self._counter = 0

    def add_scope(self, display_name: str, parent_id: str) -> str:
        self._counter += 1
        if display_name not in self.named:
            scope_id = display_name
            self.named[display_name] = scope_id
        else:
            scope_id = f"{display_name}#{self._counter}"
        self.scopes[scope_id] = ScopeInfo(scope_id, display_name, parent_id)
        return scope_id

    def add_symbol(self, scope_id: str, symbol: Symbol) -> Symbol:
        self.scopes[scope_id].symbols[symbol.name] = symbol
        return symbol

    def lookup(self, name: str, scope_id: str) -> Optional[Symbol]:
        current = scope_id
        while current is not None:
            scope = self.scopes.get(current)
            if scope is None:
                return None
            if name in scope.symbols:
                return scope.symbols[name]
            current = scope.parent_id
        return None

    def lookup_scoped(self, scope_name: str, item: str) -> Optional[Symbol]:
        scope_id = self.named.get(scope_name)
        if scope_id is None:
            for candidate_id, scope in self.scopes.items():
                if scope.display_name == scope_name:
                    scope_id = candidate_id
                    break
        if scope_id is None:
            return None
        return self.scopes[scope_id].symbols.get(item)

    def path(self, scope_id: str) -> tuple[str, ...]:
        names = []
        current = scope_id
        while current is not None:
            scope = self.scopes.get(current)
            if scope is None:
                break
            names.append(scope.display_name)
            current = scope.parent_id
        names.reverse()
        return tuple(names)


class _ConstEnv:
    """Lexical compile-time environment used while walking and rebuilding."""

    def __init__(self, globals_constants: dict):
        self.globals = dict(globals_constants)
        self.stack: list[dict] = []

    def push(self):
        self.stack.append({})

    def pop(self):
        if self.stack:
            self.stack.pop()

    def define(self, name: str, value):
        if self.stack:
            self.stack[-1][name] = value
        else:
            self.globals[name] = value

    def shadow(self, name: str):
        if self.stack:
            self.stack[-1][name] = SHADOWED

    def lookup(self, name: str):
        for scope in reversed(self.stack):
            if name in scope:
                return scope[name]
        return self.globals.get(name, SHADOWED)

    def env(self) -> dict:
        env = dict(self.globals)
        for scope in self.stack:
            env.update(scope)
        return env


class _GraphContext:
    def __init__(self, caller_id: int, scope_id: str, const_env: _ConstEnv):
        self.caller_id = caller_id
        self.scope_id = scope_id
        self.const_env = const_env


class _CoreContext:
    def __init__(self, const_env: _ConstEnv, record_calls: bool = True):
        self.const_env = const_env
        self.current_function: Optional[str] = None
        self.record_calls = record_calls


def _simple_literal_value(expr):
    """Return a Python value for a simple literal initializer, or None."""
    if isinstance(expr, ast_nodes.Literal):
        raw = expr.value
        if isinstance(raw, (int, float)):
            return raw
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped.startswith(('"', "'")):
                return stripped
            try:
                return int(stripped.rstrip("uUlL"), 0)
            except ValueError:
                try:
                    return float(stripped.rstrip("fFlL"))
                except ValueError:
                    return stripped
        return raw
    if isinstance(expr, ast_nodes.Unary) and expr.prefix and expr.op in ("-", "+"):
        inner = _simple_literal_value(expr.operand)
        if isinstance(inner, (int, float)):
            return -inner if expr.op == "-" else inner
    return None


class Structurer:
    """Resolves a partial AST into a clean core output.

    The structurer builds a flat caller/callee graph by numeric ID, resolves a
    worklist starting at Caller 0 (the program), evaluates constexpr/fexpr
    values, and rebuilds the resolved tree as a CoreProgram. The graph stays on
    the Structurer; codegen receives only the CoreProgram.
    """

    def __init__(self, ast: ast_nodes.Program, source_path: Optional[str] = None,
                 preprocess=None):
        self.ast = ast
        self.source_path = source_path
        self._preprocess = preprocess
        self._init_state()

    def _init_state(self):
        self.graph = RelationshipGraph()
        self.scopes = ScopeTable()
        self._resolution = None
        self._program = None
        self._function_scopes: dict[int, str] = {}
        self._function_symbols: dict[str, Symbol] = {}
        self._external_symbols: dict[str, Symbol] = {}
        self._enum_constants: dict[str, int] = {}
        self._paths: dict[int, tuple[int, ...]] = {}
        self._edges: dict[int, set[int]] = {}
        self._recursive_symbols: set[str] = set()
        self._global_constants: dict[str, Any] = {}
        self._const_eval = ConstEvaluator()
        self._core_calls: list[CoreCall] = []
        self._imports: list = []
        self._exposes: list = []

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def structure(self) -> CoreProgram:
        """Resolve the partial AST and return the clean core output."""
        self._init_state()
        self._resolve_imports()
        self._register_program_symbols()
        self._pre_evaluate_global_constants()
        self._record_source_metadata()
        self._build_program_caller()
        self._resolve_worklist()
        return self._build_core_output()

    def build_from_ast(self) -> list[GraphNode]:
        """Build the graph and return its nodes (compatibility helper)."""
        self.structure()
        return self.graph_nodes()

    def graph_nodes(self) -> list[GraphNode]:
        return self.graph.nodes()

    # ------------------------------------------------------------------
    # Setup and lookup metadata
    # ------------------------------------------------------------------

    def _resolve_imports(self):
        from revised_codegen import imports as import_resolver

        self._resolution = import_resolver.resolve_ast(
            self.ast,
            source_path=self.source_path,
            preprocess=self._preprocess,
        )
        self._program = self._resolution.program

    def _record_source_metadata(self):
        declarations = getattr(self.ast, "declarations", ()) or ()
        self._imports = [
            decl for decl in declarations
            if isinstance(decl, ast_nodes.UsingDecl)
        ]
        self._exposes = [
            decl for decl in declarations
            if isinstance(decl, ast_nodes.ExposeDecl)
        ]

    def _register_program_symbols(self):
        program_scope = self.scopes.scopes["program"]
        for decl in getattr(self._program, "declarations", ()) or ():
            self._register_declaration(decl, "program")
        if "main" not in program_scope.symbols:
            self.scopes.add_symbol(
                "program",
                Symbol(
                    "main",
                    "function",
                    "program",
                    return_type="int",
                    is_external=True,
                    is_asm=False,
                ),
            )
        self._refresh_function_map()

    def _refresh_function_map(self):
        self._function_symbols = {}
        for scope in self.scopes.scopes.values():
            for symbol in scope.symbols.values():
                if symbol.kind in ("function", "asm", "external"):
                    self._function_symbols.setdefault(symbol.name, symbol)

    def _register_declaration(self, decl, scope_id: str):
        if isinstance(decl, ast_nodes.Function):
            self._register_function(decl, scope_id)
        elif isinstance(decl, ast_nodes.AsmBlock):
            self._register_asm(decl, scope_id)
        elif isinstance(decl, ast_nodes.Declaration):
            self._register_variable_declaration(decl, scope_id)
        elif isinstance(decl, (ast_nodes.StructDef, ast_nodes.UnionDef,
                               ast_nodes.Typedef)):
            kind = type(decl).__name__.lower().replace("def", "")
            name = getattr(decl, "name", None) or getattr(decl, "alias", None)
            if name:
                self.scopes.add_symbol(
                    scope_id,
                    Symbol(name, kind, scope_id, node=decl),
                )
        elif isinstance(decl, ast_nodes.EnumDef):
            self._register_enum(decl, scope_id)
        elif isinstance(decl, ast_nodes.SpaceDecl):
            for nested in decl.declarations:
                self._register_declaration(nested, scope_id)

    def _register_function(self, node, scope_id: str):
        symbol = Symbol(
            node.name,
            "function",
            scope_id,
            params=tuple(tuple(param) for param in node.params),
            return_type=node.ret_type,
            is_constexpr=bool(getattr(node, "is_constexpr", False)),
            is_fexpr=bool(getattr(node, "is_fexpr", False)),
            is_library=bool(getattr(node, "_from_plib", False)),
            node=node,
        )
        self.scopes.add_symbol(scope_id, symbol)
        func_scope = self.scopes.add_scope(node.name, scope_id)
        self._function_scopes[id(node)] = func_scope
        for parameter in node.params:
            if len(parameter) < 2:
                continue
            ptype, pname = parameter[0], parameter[1]
            if ptype == "..." or not pname:
                continue
            self.scopes.add_symbol(
                func_scope,
                Symbol(pname, "param", func_scope, var_type=ptype),
            )

    def _register_asm(self, node, scope_id: str):
        if node.is_function and node.name:
            symbol = Symbol(
                node.name,
                "asm",
                scope_id,
                params=tuple(tuple(param) for param in node.params),
                return_type=node.ret_type,
                is_asm=True,
                is_external=True,
                node=node,
            )
            self.scopes.add_symbol(scope_id, symbol)
            return
        for var_info in node.variables:
            name = var_info.get("name")
            if not name:
                continue
            self.scopes.add_symbol(
                scope_id,
                Symbol(
                    name,
                    "variable",
                    scope_id,
                    var_type=var_info.get("type"),
                    value=var_info.get("initializer"),
                    has_value=var_info.get("initializer") is not None,
                ),
            )

    def _register_variable_declaration(self, node, scope_id: str):
        var_type = node.var_type or ""
        if "(prototype)" in var_type or "(func prototype)" in var_type:
            existing = self.scopes.scopes[scope_id].symbols.get(node.name)
            if existing is not None and existing.kind == "function" and not existing.is_external:
                return
            self.scopes.add_symbol(
                scope_id,
                Symbol(
                    node.name,
                    "function",
                    scope_id,
                    return_type=var_type.split(" ")[0],
                    is_external=True,
                    node=node,
                ),
            )
            return
        value = None
        if not getattr(node, "is_constexpr", False) and not getattr(node, "is_fexpr", False):
            value = _simple_literal_value(getattr(node, "initializer", None))
        symbol = Symbol(
            node.name,
            "variable",
            scope_id,
            var_type=node.var_type,
            value=value,
            has_value=False,
            is_constexpr=bool(getattr(node, "is_constexpr", False)),
            is_fexpr=bool(getattr(node, "is_fexpr", False)),
            node=node,
            array_size=getattr(node, "array_size", None),
            dimensions=getattr(node, "dimensions", None),
        )
        self.scopes.add_symbol(scope_id, symbol)

    def _register_enum(self, node, scope_id: str):
        counter = 0
        for item in getattr(node, "values", ()) or ():
            if len(item) == 2:
                name, value = item
            else:
                name, value = item[0], None
            if value is not None:
                if isinstance(value, int):
                    counter = value
                elif isinstance(value, str):
                    try:
                        counter = int(value, 0)
                    except ValueError:
                        counter = self._enum_constants.get(value, counter)
            self._enum_constants[name] = counter
            self.scopes.add_symbol(
                scope_id,
                Symbol(
                    name,
                    "constant",
                    scope_id,
                    value=counter,
                    has_value=True,
                    node=node,
                ),
            )
            counter += 1

    def _pre_evaluate_global_constants(self):
        self._const_eval = ConstEvaluator()
        self._const_eval.register_program(
            getattr(self._program, "declarations", ()) or ()
        )
        try:
            self._const_eval.validate_program()
        except ConstEvalError as exc:
            raise RuntimeError(f"Compile-time evaluation failed: {exc}") from exc
        self._global_constants = {}
        for decl in getattr(self._program, "declarations", ()) or ():
            if isinstance(decl, ast_nodes.Declaration) and (
                getattr(decl, "is_constexpr", False)
                or getattr(decl, "is_fexpr", False)
            ):
                value = self._evaluate_constexpr_variable(decl, None)
                self._global_constants[decl.name] = value
                self._const_eval.constants[decl.name] = value

    def _evaluate_constexpr_variable(self, node, context):
        kind = "fexpr" if getattr(node, "is_fexpr", False) else "constexpr"
        var_type = node.var_type or ""
        if (
            var_type.startswith("dynam ")
            or var_type == "string"
            or getattr(node, "array_size", None) is not None
            or getattr(node, "dimensions", None)
        ):
            raise RuntimeError(
                f"{kind} variable '{node.name}' must have a scalar type, "
                f"not '{node.var_type}'"
            )
        if node.initializer is None:
            raise RuntimeError(
                f"{kind} variable '{node.name}' requires an initializer"
            )
        env = context.const_env.env() if context is not None else None
        try:
            return self._const_eval.evaluate(node.initializer, env)
        except ConstEvalError as exc:
            raise RuntimeError(
                f"{kind} variable '{node.name}' is not compile-time evaluable: {exc}"
            ) from exc

    # ------------------------------------------------------------------
    # Graph construction and resolution
    # ------------------------------------------------------------------

    def _location(self) -> SourceLocation:
        return SourceLocation(path=self.source_path)

    def _build_program_caller(self):
        self.graph.add_callee(MAIN_ID, "main", kind="function")
        self.graph.add_caller(PROGRAM_ID, "program", "program", ("program",))
        self._paths[PROGRAM_ID] = (PROGRAM_ID,)
        self.graph.add_line(
            PROGRAM_ID,
            LineTarget.point("main"),
            self._location(),
            "program",
            ("program",),
            kind="entry",
        )
        program_context = _GraphContext(
            PROGRAM_ID,
            "program",
            _ConstEnv(self._global_constants),
        )
        for decl in getattr(self._program, "declarations", ()) or ():
            if isinstance(decl, ast_nodes.Declaration):
                if getattr(decl, "is_constexpr", False) or getattr(decl, "is_fexpr", False):
                    continue
                if decl.initializer is not None:
                    self._walk_expr(decl.initializer, program_context)

    def _resolve_worklist(self):
        worklist = [PROGRAM_ID]
        queued = {PROGRAM_ID}
        while worklist:
            caller_id = worklist.pop(0)
            caller = self.graph.callers.get(caller_id)
            if caller is None:
                continue
            for line in caller.lines:
                line.boundary = self._resolve_line(caller, line, worklist, queued)

    def _resolve_line(self, caller: Caller, line: Line, worklist: list,
                      queued: set) -> Optional[str]:
        resolved_ids = []
        boundary = None
        for point in line.target.points:
            symbol = self._resolve_point(point, line)
            if symbol is None:
                raise StructurerError(
                    f"unresolved line target '{point}' in caller "
                    f"{caller.id} ({caller.name})"
                )
            callee = self._ensure_callee(symbol)
            resolved_ids.append(callee.id)
            kind = self._resolve_target_boundary(
                caller.id, callee, symbol, worklist, queued
            )
            if kind is not None and (boundary is None or kind == "recursive"):
                boundary = kind
        line.resolved_ids = resolved_ids
        return boundary

    def _resolve_point(self, point: Point, line: Line) -> Optional[Symbol]:
        if point.scope is not None:
            return self.scopes.lookup_scoped(point.scope, point.name)
        symbol = self.scopes.lookup(point.name, line.scope)
        if symbol is not None:
            return symbol
        return self._external_symbols.get(point.name)

    def _ensure_callee(self, symbol: Symbol) -> Callee:
        if symbol.node_id is None:
            if symbol.name == "main" and symbol.scope_id == "program":
                node_id = MAIN_ID
            else:
                node_id = self.graph.new_id()
            symbol.node_id = node_id
        else:
            node_id = symbol.node_id
        is_variable = symbol.kind in ("variable", "param")
        attributes = {
            "kind": symbol.kind,
            "var_type": symbol.var_type,
            "result_type": symbol.return_type,
            "is_variable": is_variable,
            "is_external": symbol.is_external,
            "is_asm": symbol.is_asm,
            "is_library": symbol.is_library,
            "is_constexpr": symbol.is_constexpr,
            "is_fexpr": symbol.is_fexpr,
            "value": symbol.value,
            "has_value": symbol.has_value,
        }
        callee = self.graph.add_callee(node_id, symbol.name, **attributes)
        if symbol.kind in ("function", "asm", "external"):
            callee.signature = self._signature_for_symbol(symbol)
        return callee

    def _signature_for_symbol(self, symbol: Symbol) -> str:
        if symbol.kind not in ("function", "asm", "external"):
            return ""
        if (
            symbol.kind == "external"
            and symbol.return_type is None
            and not symbol.params
        ):
            return ""
        return_type = symbol.return_type or "void"
        params = []
        for parameter in symbol.params or ():
            if isinstance(parameter, (tuple, list)):
                if not parameter:
                    continue
                ptype = parameter[0]
                pname = parameter[1] if len(parameter) > 1 else ""
            else:
                ptype, pname = str(parameter), ""
            if ptype == "...":
                params.append("...")
            elif pname:
                params.append(f"{ptype} {pname}")
            else:
                params.append(str(ptype))
        return f"{return_type} ({', '.join(params)})"

    def _resolve_target_boundary(self, caller_id: int, callee: Callee,
                                 symbol: Symbol, worklist: list,
                                 queued: set) -> Optional[str]:
        if symbol.kind == "function" and symbol.node is not None and (
            isinstance(symbol.node, ast_nodes.Function)
            and not symbol.is_external
        ):
            if symbol.is_library:
                callee.is_library = True
                callee.is_runtime = True
                return "runtime"
            self._edges.setdefault(caller_id, set()).add(callee.id)
            path = self._paths.get(caller_id, (caller_id,))
            if callee.id in path:
                if callee.id == caller_id or self._depends_on(callee.id, caller_id):
                    index = path.index(callee.id)
                    for path_id in path[index:]:
                        path_caller = self.graph.callers.get(path_id)
                        if path_caller is not None:
                            self._recursive_symbols.add(path_caller.name)
                    self._recursive_symbols.add(symbol.name)
                    return "recursive"
                return "cycle"
            self._schedule_function(caller_id, callee.id, symbol, worklist, queued)
            return None
        if symbol.kind in ("asm", "external") or symbol.is_external or symbol.is_asm:
            callee.is_runtime = True
            return "runtime"
        return None

    def _depends_on(self, start_id: int, target_id: int) -> bool:
        pending = [start_id]
        seen = set()
        while pending:
            current = pending.pop()
            if current == target_id:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(self._edges.get(current, ()))
        return False

    def _schedule_function(self, caller_id: int, target_id: int, symbol: Symbol,
                           worklist: list, queued: set):
        if target_id in self.graph.callers:
            return
        path = self._paths.get(caller_id, (caller_id,))
        self._paths[target_id] = path + (target_id,)
        func_scope = self._function_scopes.get(id(symbol.node), "program")
        scope_path = self.scopes.path(func_scope)
        self.graph.add_caller(target_id, symbol.name, func_scope, scope_path)
        const_env = _ConstEnv(self._global_constants)
        const_env.push()
        for parameter in symbol.params or ():
            if isinstance(parameter, (tuple, list)) and len(parameter) >= 2:
                ptype, pname = parameter[0], parameter[1]
                if ptype != "..." and pname:
                    const_env.shadow(pname)
        context = _GraphContext(target_id, func_scope, const_env)
        self._walk_stmt(symbol.node.body, context)
        callee = self.graph.callees.get(target_id)
        if callee is not None:
            callee.signature = self._signature_for_symbol(symbol)
        if target_id not in queued:
            worklist.append(target_id)
            queued.add(target_id)

    # ------------------------------------------------------------------
    # Graph line building (partial AST -> lines)
    # ------------------------------------------------------------------

    def _add_line(self, context: _GraphContext, points: list, kind: str):
        unique = []
        seen = set()
        for point in points:
            if point is None or point in seen:
                continue
            seen.add(point)
            unique.append(point)
        if not unique:
            return None
        target = LineTarget.chain(unique)
        return self.graph.add_line(
            context.caller_id,
            target,
            self._location(),
            context.scope_id,
            self.scopes.path(context.scope_id),
            kind,
        )

    def _point_for_target(self, name: str, context: _GraphContext,
                          is_call: bool = False) -> Point:
        symbol = self.scopes.lookup(name, context.scope_id)
        if symbol is not None:
            if symbol.scope_id == "program" and context.scope_id != "program":
                return Point(name, scope="program")
            return Point(name)
        if is_call:
            external = self._external_symbols.get(name)
            if external is None:
                external = Symbol(
                    name,
                    "external",
                    "program",
                    is_external=True,
                    node=None,
                )
                self._external_symbols[name] = external
            return Point(name)
        return Point(name)

    def _walk_stmt(self, stmt, context: _GraphContext):
        if stmt is None:
            return
        if isinstance(stmt, ast_nodes.Compound):
            parent_scope = context.scope_id
            context.scope_id = self.scopes.add_scope("block", parent_scope)
            context.const_env.push()
            try:
                for nested in stmt.stmts:
                    self._walk_stmt(nested, context)
            finally:
                context.const_env.pop()
                context.scope_id = parent_scope
            return
        if isinstance(stmt, ast_nodes.Declaration):
            self._walk_local_declaration(stmt, context)
            return
        if isinstance(stmt, ast_nodes.If):
            self._walk_expr(stmt.cond, context)
            self._walk_stmt(stmt.then_branch, context)
            if stmt.else_branch is not None:
                self._walk_stmt(stmt.else_branch, context)
            return
        if isinstance(stmt, ast_nodes.While):
            self._walk_expr(stmt.cond, context)
            self._walk_stmt(stmt.body, context)
            return
        if isinstance(stmt, ast_nodes.Do):
            self._walk_stmt(stmt.body, context)
            self._walk_expr(stmt.cond, context)
            return
        if isinstance(stmt, ast_nodes.For):
            parent_scope = context.scope_id
            context.scope_id = self.scopes.add_scope("for", parent_scope)
            context.const_env.push()
            try:
                if isinstance(stmt.init, ast_nodes.Compound):
                    for nested in stmt.init.stmts:
                        self._walk_stmt(nested, context)
                elif stmt.init is not None:
                    self._walk_stmt(stmt.init, context)
                if stmt.cond is not None:
                    self._walk_expr(stmt.cond, context)
                if isinstance(stmt.post, ast_nodes.Compound):
                    for nested in stmt.post.stmts:
                        self._walk_stmt(nested, context)
                elif stmt.post is not None:
                    self._walk_stmt(stmt.post, context)
                self._walk_stmt(stmt.body, context)
            finally:
                context.const_env.pop()
                context.scope_id = parent_scope
            return
        if isinstance(stmt, ast_nodes.Switch):
            self._walk_expr(stmt.expr, context)
            for case_value, body in stmt.cases:
                if case_value is not None:
                    self._walk_expr(case_value, context)
                self._walk_stmt(body, context)
            return
        if isinstance(stmt, ast_nodes.Case):
            if stmt.value is not None:
                self._walk_expr(stmt.value, context)
            self._walk_stmt(stmt.body, context)
            return
        if isinstance(stmt, ast_nodes.Return):
            if stmt.expr is not None:
                self._walk_expr(stmt.expr, context)
            return
        if isinstance(stmt, ast_nodes.ExprStmt):
            if stmt.expr is not None:
                self._walk_expr(stmt.expr, context)
            return
        if isinstance(stmt, ast_nodes.Alloc):
            context.const_env.shadow(stmt.name)
            self.scopes.add_symbol(
                context.scope_id,
                Symbol(
                    stmt.name,
                    "variable",
                    context.scope_id,
                    var_type=stmt.alloc_type,
                    node=stmt,
                ),
            )
            for part in (stmt.count, stmt.byte_size, stmt.initializer):
                if part is not None:
                    self._walk_expr(part, context)
            return
        if isinstance(stmt, ast_nodes.Free):
            self._walk_expr(stmt.expr, context)
            return
        if isinstance(stmt, ast_nodes.AsmBlock):
            for var_info in stmt.variables:
                name = var_info.get("name")
                if not name:
                    continue
                self.scopes.add_symbol(
                    context.scope_id,
                    Symbol(
                        name,
                        "variable",
                        context.scope_id,
                        var_type=var_info.get("type"),
                        value=var_info.get("initializer"),
                        has_value=var_info.get("initializer") is not None,
                    ),
                )
            return
        if isinstance(stmt, ast_nodes.SpaceDecl):
            for nested in stmt.declarations:
                self._walk_stmt(nested, context)
            return
        if isinstance(stmt, (ast_nodes.Break, ast_nodes.Continue,
                             ast_nodes.Goto, ast_nodes.Label,
                             ast_nodes.UsingDecl, ast_nodes.ExposeDecl,
                             ast_nodes.Include, ast_nodes.Define)):
            return
        if isinstance(stmt, ast_nodes.Node):
            self._walk_expr(stmt, context)

    def _walk_local_declaration(self, node, context: _GraphContext):
        is_constant = bool(
            getattr(node, "is_constexpr", False) or getattr(node, "is_fexpr", False)
        )
        if is_constant:
            value = self._evaluate_constexpr_variable(node, context)
            context.const_env.define(node.name, value)
            symbol = Symbol(
                node.name,
                "constant",
                context.scope_id,
                var_type=node.var_type,
                value=value,
                has_value=True,
                is_constexpr=bool(getattr(node, "is_constexpr", False)),
                is_fexpr=bool(getattr(node, "is_fexpr", False)),
                node=node,
            )
            self.scopes.add_symbol(context.scope_id, symbol)
            return
        context.const_env.shadow(node.name)
        value = _simple_literal_value(node.initializer)
        symbol = Symbol(
            node.name,
            "variable",
            context.scope_id,
            var_type=node.var_type,
            value=value,
            node=node,
            array_size=getattr(node, "array_size", None),
            dimensions=getattr(node, "dimensions", None),
        )
        self.scopes.add_symbol(context.scope_id, symbol)
        if node.initializer is not None:
            self._walk_expr(node.initializer, context)

    def _walk_expr(self, node, context: _GraphContext):
        points = self._expr_points(node, context)
        self._add_line(context, points, "expression")

    def _expr_points(self, node, context: _GraphContext) -> list:
        if node is None:
            return []
        if isinstance(node, (ast_nodes.Literal, ast_nodes.TypeExpr)):
            return []
        if isinstance(node, ast_nodes.Fexpr):
            return []
        if isinstance(node, ast_nodes.Var):
            return [self._point_for_target(node.name, context, is_call=False)]
        if isinstance(node, ast_nodes.LibAccess):
            return [self._point_for_target(node.symbol, context, is_call=True)]
        if isinstance(node, ast_nodes.Call):
            return self._call_points(node, context)
        if isinstance(node, ast_nodes.Assignment):
            return self._expr_points(node.target, context) + self._expr_points(
                node.value, context
            )
        if isinstance(node, ast_nodes.Binary):
            return self._expr_points(node.left, context) + self._expr_points(
                node.right, context
            )
        if isinstance(node, ast_nodes.Unary):
            if node.op == "sizeof":
                return []
            return self._expr_points(node.operand, context)
        if isinstance(node, ast_nodes.Cast):
            return self._expr_points(node.operand, context)
        if isinstance(node, ast_nodes.ArrayAccess):
            return self._expr_points(node.array, context) + self._expr_points(
                node.index, context
            )
        if isinstance(node, ast_nodes.FieldAccess):
            return self._expr_points(node.obj, context)
        if isinstance(node, ast_nodes.Comma):
            return self._expr_points(node.left, context) + self._expr_points(
                node.right, context
            )
        if isinstance(node, (ast_nodes.InitList, ast_nodes.CompoundLiteral)):
            points = []
            for element in node.elements:
                points.extend(self._expr_points(element, context))
            return points
        if isinstance(node, ast_nodes.DesignatedInit):
            return self._expr_points(node.value, context)
        if isinstance(node, ast_nodes.ArrayDesignation):
            points = self._expr_points(node.index, context)
            points.extend(self._expr_points(node.value, context))
            if node.end_index is not None:
                points.extend(self._expr_points(node.end_index, context))
            return points
        if isinstance(node, ast_nodes.Generic):
            points = self._expr_points(node.expr, context)
            for _, value in node.associations:
                points.extend(self._expr_points(value, context))
            return points
        if dataclasses.is_dataclass(node):
            points = []
            for field_info in dataclasses.fields(node):
                value = getattr(node, field_info.name)
                points.extend(self._value_points(value, context))
            return points
        return []

    def _value_points(self, value, context: _GraphContext) -> list:
        if isinstance(value, ast_nodes.Node):
            return self._expr_points(value, context)
        if isinstance(value, (list, tuple)):
            points = []
            for item in value:
                points.extend(self._value_points(item, context))
            return points
        return []

    def _call_points(self, node, context: _GraphContext) -> list:
        callee = node.callee
        if isinstance(callee, ast_nodes.Var) and (
            callee.name in self._const_eval.constexpr_functions
            or callee.name in self._const_eval.fexpr_functions
        ):
            try:
                self._const_eval.evaluate(node, context.const_env.env())
                return []
            except ConstEvalError:
                if callee.name in self._const_eval.fexpr_functions:
                    return []
        points = []
        if isinstance(callee, ast_nodes.Var):
            points.append(
                self._point_for_target(callee.name, context, is_call=True)
            )
        elif isinstance(callee, ast_nodes.LibAccess):
            points.append(
                self._point_for_target(callee.symbol, context, is_call=True)
            )
        elif isinstance(callee, ast_nodes.FieldAccess):
            points.extend(self._expr_points(callee.obj, context))
        else:
            points.extend(self._expr_points(callee, context))
        for argument in node.args:
            points.extend(self._expr_points(argument, context))
        return points

    # ------------------------------------------------------------------
    # Core output rebuild
    # ------------------------------------------------------------------

    def _build_core_output(self) -> CoreProgram:
        self._core_calls = []
        resolved_const_env = _ConstEnv(self._global_constants)
        resolved_context = _CoreContext(resolved_const_env, record_calls=True)
        core_ast = self._transform_program(self._program, resolved_context)

        source_const_env = _ConstEnv(self._global_constants)
        source_context = _CoreContext(source_const_env, record_calls=False)
        source_ast = self._transform_program(self.ast, source_context)

        asm_blocks = []
        for decl in core_ast.declarations:
            if isinstance(decl, ast_nodes.AsmBlock):
                self._validate_asm_block(decl)
                asm_blocks.append(decl)
        for decl in source_ast.declarations:
            if isinstance(decl, ast_nodes.AsmBlock):
                self._validate_asm_block(decl)

        if self._resolution is not None:
            self._resolution.program = core_ast
            self._resolution.declarations = core_ast.declarations
            self._resolution.asm_blocks = list(asm_blocks)

        core = CoreProgram(
            program=core_ast,
            source_program=source_ast,
            resolution=self._resolution,
            asm_blocks=asm_blocks,
            imports=list(self._imports),
            exposes=list(self._exposes),
            scoped_symbols=self._build_scoped_symbols(),
            calls=list(self._core_calls),
            constants=dict(self._global_constants),
        )
        return core

    def _validate_asm_block(self, block):
        syntax = block.syntax or ""
        syntax_name = syntax.lower()
        block_name = block.name or "<asm>"
        if syntax_name and (
            "arm64" in syntax_name
            or "macho" in syntax_name
            or "x86_64" not in syntax_name
        ):
            raise SyntaxError(
                f"asm block '{block_name}' uses unsupported syntax {syntax}; "
                "use 'syntax x86_64_linux' with 'section .text' instead"
            )
        lines = [line.strip().lower() for line in block.lines]
        if not any(line in _ASM_TEXT_SECTIONS for line in lines):
            raise SyntaxError(
                f"asm block '{block_name}' must declare an explicit text "
                "section: section .text"
            )

    def _build_scoped_symbols(self) -> dict:
        result = {}
        for scope in self.scopes.scopes.values():
            for symbol in scope.symbols.values():
                info = ScopedSymbol(
                    name=symbol.name,
                    var_type=symbol.var_type,
                    value=symbol.value,
                    is_variable=symbol.kind in ("variable", "param"),
                    kind=symbol.kind,
                )
                result.setdefault(f"{scope.display_name}::{symbol.name}", info)
                if scope.id == "program":
                    result[f"program::{symbol.name}"] = info
        return result

    def _transform_program(self, program, context: _CoreContext) -> ast_nodes.Program:
        declarations = [
            self._transform_node(decl, context)
            for decl in getattr(program, "declarations", ()) or ()
        ]
        return ast_nodes.Program(declarations=declarations)

    def _transform_value(self, value, context: _CoreContext):
        if isinstance(value, ast_nodes.Node):
            return self._transform_node(value, context)
        if isinstance(value, list):
            return [self._transform_value(item, context) for item in value]
        if isinstance(value, tuple):
            return tuple(self._transform_value(item, context) for item in value)
        return copy.deepcopy(value) if isinstance(value, dict) else value

    def _rebuild_dataclass(self, node, context: _CoreContext, **overrides):
        kwargs = {}
        for field_info in dataclasses.fields(node):
            if field_info.name in overrides:
                kwargs[field_info.name] = overrides[field_info.name]
            else:
                kwargs[field_info.name] = self._transform_value(
                    getattr(node, field_info.name), context
                )
        return type(node)(**kwargs)

    def _transform_node(self, node, context: _CoreContext, lvalue: bool = False):
        if node is None:
            return None
        if isinstance(node, ast_nodes.Fexpr):
            try:
                value = self._const_eval.evaluate(
                    node.expr, context.const_env.env()
                )
            except ConstEvalError as exc:
                raise RuntimeError(
                    f"fexpr expression is not compile-time evaluable: {exc}"
                ) from exc
            return ast_nodes.Literal(format_value(value))
        if isinstance(node, ast_nodes.Var):
            if not lvalue:
                value = context.const_env.lookup(node.name)
                if value is not SHADOWED:
                    return ast_nodes.Literal(format_value(value))
            return ast_nodes.Var(node.name)
        if isinstance(node, ast_nodes.Call):
            return self._transform_call(node, context)
        if isinstance(node, ast_nodes.Assignment):
            target = self._transform_node(node.target, context, lvalue=True)
            value = self._transform_node(node.value, context)
            return ast_nodes.Assignment(target=target, value=value)
        if isinstance(node, ast_nodes.Unary):
            if node.op == "sizeof":
                return ast_nodes.Unary(
                    op=node.op, operand=copy.deepcopy(node.operand),
                    prefix=node.prefix,
                )
            operand = self._transform_node(
                node.operand, context, lvalue=(node.op in ("&", "++", "--"))
            )
            return ast_nodes.Unary(op=node.op, operand=operand, prefix=node.prefix)
        if isinstance(node, ast_nodes.Declaration):
            return self._transform_declaration(node, context)
        if isinstance(node, ast_nodes.Function):
            return self._transform_function(node, context)
        if isinstance(node, ast_nodes.Compound):
            context.const_env.push()
            try:
                stmts = [
                    self._transform_node(stmt, context) for stmt in node.stmts
                ]
            finally:
                context.const_env.pop()
            return ast_nodes.Compound(stmts=stmts)
        if isinstance(node, ast_nodes.For):
            context.const_env.push()
            try:
                return self._rebuild_dataclass(node, context)
            finally:
                context.const_env.pop()
        if isinstance(node, ast_nodes.Switch):
            context.const_env.push()
            try:
                return self._rebuild_dataclass(node, context)
            finally:
                context.const_env.pop()
        if isinstance(node, ast_nodes.Alloc):
            if context.current_function is not None:
                context.const_env.shadow(node.name)
            return self._rebuild_dataclass(
                node,
                context,
                count=self._transform_node(node.count, context),
                byte_size=self._transform_node(node.byte_size, context),
                initializer=self._transform_node(node.initializer, context),
            )
        if isinstance(node, ast_nodes.Literal):
            return ast_nodes.Literal(node.value)
        if isinstance(node, ast_nodes.TypeExpr):
            return ast_nodes.TypeExpr(node.type_name)
        if dataclasses.is_dataclass(node):
            return self._rebuild_dataclass(node, context)
        return copy.deepcopy(node)

    def _transform_function(self, node, context: _CoreContext):
        previous_function = context.current_function
        context.current_function = node.name
        context.const_env.push()
        try:
            for parameter in node.params:
                if len(parameter) >= 2 and parameter[0] != "..." and parameter[1]:
                    context.const_env.shadow(parameter[1])
            body = self._transform_node(node.body, context)
        finally:
            context.const_env.pop()
            context.current_function = previous_function
        return ast_nodes.Function(
            ret_type=node.ret_type,
            name=node.name,
            params=list(node.params),
            body=body,
            is_constexpr=node.is_constexpr,
            is_fexpr=node.is_fexpr,
        )

    def _transform_declaration(self, node, context: _CoreContext):
        is_constant = bool(
            getattr(node, "is_constexpr", False) or getattr(node, "is_fexpr", False)
        )
        initializer = getattr(node, "initializer", None)
        if is_constant:
            value = self._evaluate_constexpr_variable(node, context)
            initializer = ast_nodes.Literal(format_value(value))
            context.const_env.define(node.name, value)
        else:
            if context.current_function is not None:
                context.const_env.shadow(node.name)
            initializer = self._transform_node(initializer, context)
        return self._rebuild_dataclass(
            node,
            context,
            initializer=initializer,
        )

    def _transform_call(self, node, context: _CoreContext):
        callee = node.callee
        callee_name = None
        if isinstance(callee, ast_nodes.Var):
            callee_name = callee.name
        elif isinstance(callee, ast_nodes.LibAccess):
            callee_name = callee.symbol
        if callee_name and (
            callee_name in self._const_eval.constexpr_functions
            or callee_name in self._const_eval.fexpr_functions
        ):
            try:
                value = self._const_eval.evaluate(node, context.const_env.env())
                return ast_nodes.Literal(format_value(value))
            except ConstEvalError as exc:
                if callee_name in self._const_eval.fexpr_functions:
                    raise RuntimeError(
                        f"call to fexpr function '{callee_name}' is not "
                        f"compile-time evaluable: {exc}"
                    ) from exc
        transformed_callee = self._transform_node(callee, context, lvalue=True)
        transformed_args = [
            self._transform_node(argument, context) for argument in node.args
        ]
        call = ast_nodes.Call(callee=transformed_callee, args=transformed_args)
        resolved = self._resolved_call_metadata(node, context)
        call.resolved_call = resolved
        if context.record_calls:
            self._core_calls.append(resolved)
        return call

    def _resolved_call_metadata(self, node, context: _CoreContext) -> CoreCall:
        callee = node.callee
        symbol = None
        name = None
        is_helper = False
        if isinstance(callee, ast_nodes.Var):
            name = callee.name
            symbol = self._function_symbols.get(name) or self._external_symbols.get(name)
        elif isinstance(callee, ast_nodes.LibAccess):
            name = callee.symbol
            symbol = self._function_symbols.get(name) or self._external_symbols.get(name)
        elif isinstance(callee, ast_nodes.FieldAccess):
            name = callee.field_name
            if name in _METHOD_HELPERS:
                is_helper = True
        else:
            name = (
                getattr(callee, "name", None)
                or getattr(callee, "symbol", None)
                or "<call>"
            )
            symbol = self._function_symbols.get(name)
        if symbol is not None:
            signature = self._signature_for_symbol(symbol)
            result_type = symbol.return_type
            if name in self._recursive_symbols:
                boundary = "recursive"
            elif (
                symbol.is_external
                or symbol.is_asm
                or symbol.is_library
                or symbol.kind in ("external", "asm")
            ):
                boundary = "runtime"
            else:
                boundary = None
        else:
            signature = ""
            result_type = None
            if is_helper:
                boundary = "helper"
            elif name in self._recursive_symbols:
                boundary = "recursive"
            else:
                boundary = "runtime"
        return CoreCall(
            symbol=name or "<call>",
            signature=signature,
            result_type=result_type,
            boundary=boundary,
            is_helper=is_helper,
            is_library=bool(symbol is not None and symbol.is_library),
        )
