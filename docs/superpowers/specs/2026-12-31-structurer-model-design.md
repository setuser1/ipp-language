# Structurer Model Design

## Intent

Separate language resolution from code emission. The parser produces a partial
AST. The structurer resolves it through a flat caller/callee relationship graph
and rebuilds a self-contained core output for codegen. Codegen emits code from
that core output and has no dependency on the graph.

## Partial AST

The parser records syntax only: declarations, expressions, literals, control
flow, scopes, and assembly blocks. It does not resolve names, types, imports,
operators, or compile-time values. Node identity comes from the parser, but
names and meanings remain unresolved.

## Flat Caller/Callee Graph

The graph has Caller and Callee nodes only. Nodes are identified by ID, not by a
tree path. A node can be both a Callee of one caller and a Caller of its own
dependencies.

- **Caller 0 is the program.** Resolution starts here.
- **Caller/Callee 1 is `main`.** The program line points to `main`, and `main`
  becomes a caller for its body dependencies.
- Other nodes join the graph as resolution reaches them.

A line is a directed relationship from a caller to a callee. Each line keeps
the source location and the scope context needed to resolve its target. Flow is
flat: there is no parent/child ownership of callers or callees. Shared nodes
resolve once and are reused by ID.

## Line Targets

Two target forms extend a line:

- **`&&` chain:** `Var A -> Var B && Var C`. All points must resolve. This is
  logical AND, not a fallback. The caller depends on every point in the chain.
- **`&` scoped point:** `Var A -> program & Var B`. This points to a named scope
  and narrows to one item in that scope. `&` means "scope & item".

Scope links are retained only to resolve chained points and scoped points. They
are lookup metadata, not a caller/callee hierarchy. These tokens belong to the
structurer's relationship notation; they do not change source syntax.

## Resolution

Resolve with a worklist starting at Caller 0:

1. Resolve the caller's lines against the current scope context.
2. For `&&`, resolve every point. Any unresolved point fails the line.
3. For `&`, resolve the scope and then the single named item in it.
4. Record each resolved target by ID. If the target is itself a caller, expand
   its lines.
5. Repeat until every branch reaches a core component.

A core component is a literal or compile-time value, a primitive operation, a
load/store, control flow, an explicit helper operation, or a resolved runtime
call. These components are evaluated and rebuilt into the final core output.

## Cycles and Runtime Boundaries

Stop expansion and leave one core call node when any of these occurs:

- **Cycle:** the target is already on the active resolution path. Emit a
  resolved runtime call boundary instead of walking the cycle again.
- **Runtime call:** the call needs runtime values, has side effects, or targets
  an external or library function.
- **Recursive call:** the callee depends on the current caller directly or
  indirectly.

The core call node stores the final symbol, signature, and type. It does not
store a Callee pointer, scope link, or graph edge. `constexpr` and `fexpr`
values are evaluated during structuring and become literals. An expression that
cannot be evaluated is an error.

## Core Output

The structurer rebuilds a clean core tree from the resolved partial AST. It
contains only core components and resolved runtime calls. No Caller, Callee,
scope parent, `&&` chain, `&` point, or dependency edge remains.

Codegen consumes only this core output. Assembly emission consumes validated
assembly blocks from the same output and only serializes them. Neither emitter
resolves names or reads the relationship graph.
