"""Compile-time evaluator for i++ constexpr and fexpr constructs."""

from parser import (
    Assignment,
    Binary,
    Break,
    Call,
    Cast,
    Comma,
    Compound,
    Continue,
    Declaration,
    ExprStmt,
    Fexpr,
    For,
    Function,
    If,
    Literal,
    Return,
    SpaceDecl,
    TypeExpr,
    Unary,
    Var,
    While,
)


class ConstEvalError(Exception):
    """Raised when an expression is not compile-time evaluable."""


# Sentinel for a local variable that shadows a compile-time constant.
SHADOWED = object()


class _ReturnSignal(Exception):
    def __init__(self, value):
        super().__init__()
        self.value = value


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


_SIZE_MAP = {
    "char": 1,
    "short": 2,
    "int": 4,
    "signed": 4,
    "unsigned": 4,
    "long": 8,
    "long long": 8,
    "float": 4,
    "double": 8,
    "void": 0,
}

_ESCAPES = {
    "\\n": 10,
    "\\t": 9,
    "\\r": 13,
    "\\0": 0,
    "\\\\": 92,
    "\\'": 39,
    '\\"': 34,
}


def _literal_value(raw):
    """Convert a literal lexeme (or Python literal) to a Python value."""
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, (int, float)):
        return raw
    if not isinstance(raw, str):
        raise ConstEvalError(f"unsupported literal '{raw}'")
    text = raw.strip()
    if text.startswith('"') and text.endswith('"'):
        return text
    if text.startswith("'") and text.endswith("'"):
        inner = text[1:-1]
        if inner in _ESCAPES:
            return _ESCAPES[inner]
        if len(inner) == 1:
            return ord(inner)
        raise ConstEvalError(f"unsupported character literal {text}")
    if "." in text and not text.startswith(("0x", "0X", "0b", "0B")):
        return float(text.rstrip("fFlL"))
    stripped = text
    while stripped and stripped[-1] in "uUlL":
        stripped = stripped[:-1]
    try:
        return int(stripped, 0)
    except ValueError as exc:
        raise ConstEvalError(f"unsupported literal '{raw}'") from exc


def _c_div(left, right):
    if right == 0:
        raise ConstEvalError("division by zero in constant expression")
    if isinstance(left, int) and isinstance(right, int):
        quotient = abs(left) // abs(right)
        return -quotient if (left < 0) != (right < 0) else quotient
    return left / right


def _apply_binary(op, left, right):
    if op == "+":
        if isinstance(left, str) and isinstance(right, str):
            if left.startswith('"') and right.startswith('"'):
                return '"' + left[1:-1] + right[1:-1] + '"'
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        return _c_div(left, right)
    if op == "%":
        return left - _c_div(left, right) * right
    if op == "**":
        return left**right
    if op == "==":
        return int(left == right)
    if op == "!=":
        return int(left != right)
    if op == "<":
        return int(left < right)
    if op == ">":
        return int(left > right)
    if op == "<=":
        return int(left <= right)
    if op == ">=":
        return int(left >= right)
    if op == "&":
        return int(left) & int(right)
    if op == "|":
        return int(left) | int(right)
    if op == "^":
        return int(left) ^ int(right)
    if op == "<<":
        return int(left) << int(right)
    if op == ">>":
        return int(left) >> int(right)
    raise ConstEvalError(f"operator '{op}' is not allowed in a constant expression")


def _cast_value(value, cast_type):
    base = cast_type.replace("*", "").strip()
    if base in ("float", "double"):
        return float(value)
    if base in ("char", "short", "int", "long", "signed", "unsigned", "size_t"):
        return int(value)
    if base in ("bool", "_Bool"):
        return int(bool(value))
    raise ConstEvalError(f"cast to '{cast_type}' is not supported in a constant expression")


def format_value(value):
    """Format an evaluated Python value as C source text."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        if value.startswith(('"', "'")):
            return value
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    raise ConstEvalError(f"cannot format value {value!r}")


class ConstEvaluator:
    """Evaluates constexpr/fexpr expressions against the parsed program."""

    def __init__(self, max_depth=200, max_loop_iterations=100000):
        self.constants = {}
        self.functions = {}
        self.constexpr_functions = set()
        self.fexpr_functions = set()
        self.max_depth = max_depth
        self.max_loop_iterations = max_loop_iterations

    # ------------------------------------------------------------------
    # Program registration and validation
    # ------------------------------------------------------------------

    def register_program(self, declarations):
        for decl in declarations:
            self._register_decl(decl)

    def _register_decl(self, decl):
        if isinstance(decl, Function):
            self.functions[decl.name] = decl
            if getattr(decl, "is_constexpr", False):
                self.constexpr_functions.add(decl.name)
            if getattr(decl, "is_fexpr", False):
                self.fexpr_functions.add(decl.name)
        elif isinstance(decl, SpaceDecl):
            for nested in decl.declarations:
                self._register_decl(nested)

    def validate_program(self):
        for name in self.constexpr_functions | self.fexpr_functions:
            fn = self.functions.get(name)
            if fn is not None:
                kind = "fexpr" if name in self.fexpr_functions else "constexpr"
                try:
                    self._validate_stmt(fn.body, fn)
                except ConstEvalError as exc:
                    raise ConstEvalError(
                        f"{kind} function '{name}' is not compile-time evaluable: {exc}"
                    ) from exc

    def _validate_expr(self, node, fn):
        if node is None or isinstance(node, (Literal, Var)):
            return
        if isinstance(node, Binary):
            self._validate_expr(node.left, fn)
            self._validate_expr(node.right, fn)
            return
        if isinstance(node, Unary):
            if node.op == "sizeof":
                return
            if node.op in ("++", "--"):
                self._validate_expr(node.operand, fn)
                return
            if node.op in ("*", "&"):
                raise ConstEvalError(f"unary '{node.op}' is not allowed")
            self._validate_expr(node.operand, fn)
            return
        if isinstance(node, Cast):
            self._validate_expr(node.operand, fn)
            return
        if isinstance(node, Fexpr):
            self._validate_expr(node.expr, fn)
            return
        if isinstance(node, Comma):
            self._validate_expr(node.left, fn)
            self._validate_expr(node.right, fn)
            return
        if isinstance(node, Assignment):
            if not isinstance(node.target, Var):
                raise ConstEvalError("assignment target must be a local variable")
            self._validate_expr(node.value, fn)
            return
        if isinstance(node, Call):
            if not isinstance(node.callee, Var):
                raise ConstEvalError("only direct calls to constexpr functions are allowed")
            name = node.callee.name
            if name not in self.constexpr_functions and name not in self.fexpr_functions:
                raise ConstEvalError(
                    f"call to non-constexpr function '{name}' is not allowed"
                )
            for arg in node.args:
                self._validate_expr(arg, fn)
            return
        if isinstance(node, TypeExpr):
            return
        raise ConstEvalError(
            f"expression '{type(node).__name__}' is not allowed in a constexpr function"
        )

    def _validate_stmt(self, node, fn):
        if isinstance(node, Compound):
            for stmt in node.stmts:
                self._validate_stmt(stmt, fn)
            return
        if isinstance(node, Declaration):
            if node.initializer is None:
                raise ConstEvalError(f"variable '{node.name}' needs an initializer")
            self._validate_expr(node.initializer, fn)
            return
        if isinstance(node, ExprStmt):
            if node.expr is not None:
                self._validate_expr(node.expr, fn)
            return
        if isinstance(node, Return):
            if node.expr is not None:
                self._validate_expr(node.expr, fn)
            return
        if isinstance(node, If):
            self._validate_expr(node.cond, fn)
            self._validate_stmt(node.then_branch, fn)
            if node.else_branch is not None:
                self._validate_stmt(node.else_branch, fn)
            return
        if isinstance(node, While):
            self._validate_expr(node.cond, fn)
            self._validate_stmt(node.body, fn)
            return
        if isinstance(node, For):
            if node.init is not None:
                if isinstance(node.init, Declaration):
                    self._validate_stmt(node.init, fn)
                elif isinstance(node.init, Compound):
                    self._validate_stmt(node.init, fn)
                else:
                    self._validate_expr(node.init, fn)
            if node.cond is not None:
                self._validate_expr(node.cond, fn)
            if node.post is not None:
                if isinstance(node.post, Compound):
                    self._validate_stmt(node.post, fn)
                else:
                    self._validate_expr(node.post, fn)
            self._validate_stmt(node.body, fn)
            return
        if isinstance(node, (Break, Continue)):
            return
        raise ConstEvalError(
            f"statement '{type(node).__name__}' is not allowed in a constexpr function"
        )

    # ------------------------------------------------------------------
    # Expression evaluation
    # ------------------------------------------------------------------

    def evaluate(self, node, env=None, depth=0):
        if depth > self.max_depth:
            raise ConstEvalError("compile-time evaluation depth limit exceeded")
        if isinstance(node, Literal):
            return _literal_value(node.value)
        if isinstance(node, Var):
            if env is not None and node.name in env:
                value = env[node.name]
                if value is SHADOWED:
                    raise ConstEvalError(f"'{node.name}' is not a compile-time constant")
                return value
            if node.name in self.constants:
                return self.constants[node.name]
            raise ConstEvalError(f"'{node.name}' is not a compile-time constant")
        if isinstance(node, Fexpr):
            return self.evaluate(node.expr, env, depth + 1)
        if isinstance(node, Binary):
            if node.op == "?:":
                cond = self.evaluate(node.left, env, depth + 1)
                branch = node.right
                if isinstance(branch, Binary) and branch.op == "branch":
                    target = branch.left if cond else branch.right
                else:
                    target = branch
                return self.evaluate(target, env, depth + 1)
            if node.op == "&&":
                left = self.evaluate(node.left, env, depth + 1)
                if not left:
                    return 0
                return int(bool(self.evaluate(node.right, env, depth + 1)))
            if node.op == "||":
                left = self.evaluate(node.left, env, depth + 1)
                if left:
                    return 1
                return int(bool(self.evaluate(node.right, env, depth + 1)))
            left = self.evaluate(node.left, env, depth + 1)
            right = self.evaluate(node.right, env, depth + 1)
            return _apply_binary(node.op, left, right)
        if isinstance(node, Unary):
            if node.op == "sizeof":
                if isinstance(node.operand, TypeExpr):
                    type_name = node.operand.type_name
                    if type_name.endswith("*"):
                        return 8
                    if type_name in _SIZE_MAP:
                        return _SIZE_MAP[type_name]
                raise ConstEvalError("unsupported sizeof operand")
            if node.op in ("++", "--"):
                raise ConstEvalError(f"'{node.op}' needs a mutable local variable")
            if node.op in ("*", "&"):
                raise ConstEvalError(f"unary '{node.op}' is not allowed")
            value = self.evaluate(node.operand, env, depth + 1)
            if node.op == "-":
                return -value
            if node.op == "+":
                return +value
            if node.op == "!":
                return int(not value)
            if node.op == "~":
                return ~int(value)
            raise ConstEvalError(f"operator '{node.op}' is not allowed in a constant expression")
        if isinstance(node, Cast):
            value = self.evaluate(node.operand, env, depth + 1)
            return _cast_value(value, node.cast_type)
        if isinstance(node, Comma):
            self._exec_expr_effect(node.left, env or {}, depth + 1)
            return self.evaluate(node.right, env, depth + 1)
        if isinstance(node, Call):
            if not isinstance(node.callee, Var):
                raise ConstEvalError("only direct calls to constexpr functions are allowed")
            name = node.callee.name
            if name not in self.constexpr_functions and name not in self.fexpr_functions:
                raise ConstEvalError(
                    f"call to non-constexpr function '{name}' is not compile-time evaluable"
                )
            args = [self.evaluate(arg, env, depth + 1) for arg in node.args]
            return self._call_function(name, args, depth + 1)
        if isinstance(node, Assignment):
            raise ConstEvalError("assignment is not allowed inside a constant expression")
        if isinstance(node, TypeExpr):
            raise ConstEvalError("a type is not a value")
        raise ConstEvalError(
            f"expression '{type(node).__name__}' is not compile-time evaluable"
        )

    def _call_function(self, name, args, depth):
        fn = self.functions.get(name)
        if fn is None:
            raise ConstEvalError(f"function '{name}' is not defined")
        param_names = [param[1] for param in fn.params]
        if len(args) != len(param_names):
            raise ConstEvalError(
                f"function '{name}' expects {len(param_names)} argument(s), got {len(args)}"
            )
        local_env = dict(zip(param_names, args))
        try:
            self._exec_stmt(fn.body, local_env, depth + 1)
        except _ReturnSignal as ret:
            return ret.value
        except ConstEvalError:
            raise
        return 0

    # ------------------------------------------------------------------
    # Statement execution for constexpr functions
    # ------------------------------------------------------------------

    def _exec_stmt(self, node, env, depth):
        if depth > self.max_depth:
            raise ConstEvalError("compile-time evaluation depth limit exceeded")
        if isinstance(node, Compound):
            for stmt in node.stmts:
                self._exec_stmt(stmt, env, depth + 1)
            return
        if isinstance(node, Declaration):
            if node.initializer is None:
                raise ConstEvalError(f"local variable '{node.name}' needs an initializer")
            env[node.name] = self.evaluate(node.initializer, env, depth + 1)
            return
        if isinstance(node, ExprStmt):
            if node.expr is not None:
                self._exec_expr_effect(node.expr, env, depth + 1)
            return
        if isinstance(node, Return):
            value = self.evaluate(node.expr, env, depth + 1) if node.expr is not None else None
            raise _ReturnSignal(value)
        if isinstance(node, If):
            cond = self.evaluate(node.cond, env, depth + 1)
            if cond:
                self._exec_stmt(node.then_branch, env, depth + 1)
            elif node.else_branch is not None:
                self._exec_stmt(node.else_branch, env, depth + 1)
            return
        if isinstance(node, While):
            iterations = 0
            while self.evaluate(node.cond, env, depth + 1):
                iterations += 1
                if iterations > self.max_loop_iterations:
                    raise ConstEvalError("loop iteration limit exceeded")
                try:
                    self._exec_stmt(node.body, env, depth + 1)
                except _BreakSignal:
                    break
                except _ContinueSignal:
                    continue
            return
        if isinstance(node, For):
            init = node.init
            if isinstance(init, Declaration):
                self._exec_stmt(init, env, depth + 1)
            elif isinstance(init, Compound):
                for stmt in init.stmts:
                    if isinstance(stmt, Declaration):
                        self._exec_stmt(stmt, env, depth + 1)
                    else:
                        self._exec_expr_effect(stmt, env, depth + 1)
            elif init is not None:
                self._exec_expr_effect(init, env, depth + 1)
            iterations = 0
            while node.cond is None or self.evaluate(node.cond, env, depth + 1):
                iterations += 1
                if iterations > self.max_loop_iterations:
                    raise ConstEvalError("loop iteration limit exceeded")
                try:
                    self._exec_stmt(node.body, env, depth + 1)
                except _BreakSignal:
                    break
                except _ContinueSignal:
                    pass
                post = node.post
                if isinstance(post, Compound):
                    for stmt in post.stmts:
                        self._exec_expr_effect(stmt, env, depth + 1)
                elif post is not None:
                    self._exec_expr_effect(post, env, depth + 1)
            return
        if isinstance(node, Break):
            raise _BreakSignal()
        if isinstance(node, Continue):
            raise _ContinueSignal()
        raise ConstEvalError(
            f"statement '{type(node).__name__}' is not allowed in a constexpr function"
        )

    def _exec_expr_effect(self, node, env, depth):
        if isinstance(node, Assignment):
            if not isinstance(node.target, Var) or node.target.name not in env:
                raise ConstEvalError("can only assign to local variables during evaluation")
            env[node.target.name] = self.evaluate(node.value, env, depth + 1)
            return
        if isinstance(node, Unary) and node.op in ("++", "--"):
            if not isinstance(node.operand, Var) or node.operand.name not in env:
                raise ConstEvalError("can only increment or decrement local variables")
            delta = 1 if node.op == "++" else -1
            env[node.operand.name] += delta
            return
        if isinstance(node, Comma):
            self._exec_expr_effect(node.left, env, depth + 1)
            self._exec_expr_effect(node.right, env, depth + 1)
            return
        if node is not None:
            self.evaluate(node, env, depth + 1)
