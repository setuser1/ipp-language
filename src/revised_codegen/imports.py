"""Import, plib, and namespace resolution for the LLVM lowering pipeline.

This module turns a parsed main program and its imported plibs into one flat
list of declarations with resolved and prefixed names.  It is deliberately
independent of the legacy C generator and of llvmlite.
"""

from __future__ import annotations

import copy
import dataclasses
import os
from dataclasses import dataclass, field

import error_msgs
import lexer
import parser as ast_parser


@dataclass
class ImportResolution:
    declarations: list
    program: object
    imports: list = field(default_factory=list)
    exposed_funcs: dict = field(default_factory=dict)
    alias_to_lib: dict = field(default_factory=dict)
    specific_imports: dict = field(default_factory=dict)
    asm_blocks: list = field(default_factory=list)


@dataclass
class _Lib:
    ref: str
    prefix: str
    path: str
    ast: object
    top: dict = field(default_factory=dict)
    spaces: dict = field(default_factory=dict)
    nodes: dict = field(default_factory=dict)
    space_of: dict = field(default_factory=dict)


def _prefix(prefix: str, name: str) -> str:
    if name.startswith(f"{prefix}_"):
        return name
    return f"{prefix}_{name}"


def _basename(lib_ref: str) -> str:
    cleaned = lib_ref.strip("\"'<>")
    cleaned = cleaned.replace("\\", "/").rstrip("/")
    if "/" in cleaned:
        parts = [part for part in cleaned.split("/") if part not in ("", ".", "..")]
        cleaned = parts[-1] if parts else cleaned
    if cleaned.endswith(".ih"):
        cleaned = cleaned[:-3]
    return cleaned


def _plibs_search_dirs():
    dirs = [
        os.path.expanduser("~/.local/lib/PLIBS"),
        "/usr/lib/PLIBS",
    ]
    return [os.path.abspath(path) for path in dirs]


def _search_roots(source_path, extra_dirs):
    roots = []
    if source_path:
        current = os.path.dirname(os.path.abspath(source_path))
        roots.append(current)
        parent = os.path.dirname(current)
        while parent and parent != current:
            roots.append(parent)
            current = parent
            parent = os.path.dirname(parent)
    else:
        roots.append(os.getcwd())
    for path in extra_dirs or ():
        if path not in roots:
            roots.append(os.path.abspath(path))
    for path in _plibs_search_dirs():
        if path not in roots:
            roots.append(path)
    return roots


def _strip_source(source: str) -> str:
    if source.startswith("<") and source.endswith(">"):
        return source[1:-1]
    if source.startswith('"') and source.endswith('"'):
        return source[1:-1]
    if source.startswith("'") and source.endswith("'"):
        return source[1:-1]
    return source


def _is_system_source(source: str) -> bool:
    return source.startswith("<") and source.endswith(">")


def _find_plib_path(lib_ref: str, source_path, extra_dirs):
    cleaned = _strip_source(lib_ref)
    candidates = []
    if os.path.isabs(cleaned):
        candidates.append(cleaned)
        if not cleaned.endswith(".ih"):
            candidates.append(f"{cleaned}.ih")
    else:
        roots = _search_roots(source_path, extra_dirs)
        name = cleaned
        if not name.endswith(".ih"):
            candidate_name = f"{name}.ih"
        else:
            candidate_name = name
        for root in roots:
            candidates.append(os.path.join(root, candidate_name))
        if "/" not in cleaned:
            for root in roots:
                candidates.append(os.path.join(root, "iodine", candidate_name))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _parse_plib(path: str, preprocess):
    with open(path, "r") as handle:
        content = handle.read()
    if preprocess is not None:
        content = preprocess(content)
    tokens = lexer.Lexer(content).lex()
    tokens.append(("EOF", "EOF", 0, 0))
    return ast_parser.Parser(tokens).parse_program()


def _mark_plib_nodes(node):
    """Tag library declarations so the structurer marks them as library."""
    if not isinstance(node, ast_parser.Node):
        return
    node._from_plib = True
    if isinstance(node, ast_parser.Program):
        for child in node.declarations:
            _mark_plib_nodes(child)
    elif isinstance(node, ast_parser.SpaceDecl):
        for child in node.declarations:
            _mark_plib_nodes(child)


def _iter_child_nodes(node):
    if node is None or not isinstance(node, ast_parser.Node):
        return
    if not dataclasses.is_dataclass(node):
        return
    for field_info in dataclasses.fields(node):
        value = getattr(node, field_info.name)
        yield from _iter_value_nodes(value)


def _iter_value_nodes(value):
    if isinstance(value, ast_parser.Node):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_value_nodes(item)


def _walk_calls(node, callback):
    if node is None:
        return
    if isinstance(node, ast_parser.Call):
        callback(node)
    for child in _iter_child_nodes(node):
        _walk_calls(child, callback)


def _extract_lib_functions(lib: _Lib):
    prefix = lib.prefix
    for index, decl in enumerate(lib.ast.declarations):
        if isinstance(decl, (ast_parser.Function, ast_parser.Declaration)):
            original = decl.name
            generated = _prefix(prefix, original)
            decl.name = generated
            if isinstance(decl, ast_parser.Function):
                lib.top[original] = generated
                if generated != original:
                    lib.top.setdefault(generated, generated)
                lib.nodes[generated] = decl
                lib.space_of[generated] = None
        elif isinstance(decl, ast_parser.AsmBlock) and decl.is_function and decl.name:
            original = decl.name
            generated = _prefix(prefix, original)
            decl.name = generated
            lib.top[original] = generated
            lib.top.setdefault(generated, generated)
            lib.nodes[generated] = decl
            lib.space_of[generated] = None
        elif isinstance(decl, ast_parser.SpaceDecl):
            actual_prefix = prefix if decl.name == prefix else f"{prefix}_{decl.name}"
            lib.spaces.setdefault(decl.name, {})
            nested_decls = list(decl.declarations)
            flat = []
            for nested in nested_decls:
                if isinstance(nested, ast_parser.Function):
                    original = nested.name
                    generated = _prefix(actual_prefix, original)
                    nested.name = generated
                    lib.spaces[decl.name][original] = generated
                    lib.spaces[decl.name].setdefault(generated, generated)
                    lib.nodes[generated] = nested
                    lib.space_of[generated] = decl.name
                    flat.append(nested)
                elif isinstance(nested, ast_parser.AsmBlock) and nested.is_function and nested.name:
                    original = nested.name
                    generated = _prefix(actual_prefix, original)
                    nested.name = generated
                    lib.spaces[decl.name][original] = generated
                    lib.spaces[decl.name].setdefault(generated, generated)
                    lib.nodes[generated] = nested
                    lib.space_of[generated] = decl.name
                    flat.append(nested)
                elif isinstance(nested, ast_parser.SpaceDecl):
                    flat.extend(_flatten_nested_space(lib, nested, actual_prefix))
                elif isinstance(
                    nested,
                    (
                        ast_parser.Include,
                        ast_parser.Define,
                        ast_parser.UsingDecl,
                        ast_parser.ExposeDecl,
                    ),
                ):
                    continue
                else:
                    flat.append(nested)
            decl._flattened = flat


def _flatten_nested_space(lib: _Lib, space, parent_prefix):
    actual_prefix = f"{parent_prefix}_{space.name}"
    lib.spaces.setdefault(space.name, {})
    flat = []
    for nested in space.declarations:
        if isinstance(nested, ast_parser.Function):
            original = nested.name
            generated = _prefix(actual_prefix, original)
            nested.name = generated
            lib.spaces[space.name][original] = generated
            lib.spaces[space.name].setdefault(generated, generated)
            lib.nodes[generated] = nested
            lib.space_of[generated] = space.name
            flat.append(nested)
        elif isinstance(nested, ast_parser.AsmBlock) and nested.is_function and nested.name:
            original = nested.name
            generated = _prefix(actual_prefix, original)
            nested.name = generated
            lib.spaces[space.name][original] = generated
            lib.spaces[space.name].setdefault(generated, generated)
            lib.nodes[generated] = nested
            lib.space_of[generated] = space.name
            flat.append(nested)
        elif isinstance(nested, ast_parser.SpaceDecl):
            flat.extend(_flatten_nested_space(lib, nested, actual_prefix))
        elif isinstance(nested, (ast_parser.Include, ast_parser.Define, ast_parser.UsingDecl, ast_parser.ExposeDecl)):
            continue
        else:
            flat.append(nested)
    return flat


def _error(code, fallback, **kwargs):
    return SyntaxError(error_msgs.get_error_msg(code, fallback=fallback, **kwargs))


def resolve_ast(
    ast,
    source_path=None,
    preprocess=None,
    plib_search_dirs=None,
    preloaded_asts=None,
) -> ImportResolution:
    """Resolve imports, spaces, and names in *ast* into a flat declaration list."""
    program_ast = copy.deepcopy(ast)
    preloaded = preloaded_asts or {}

    imports = []
    imported_declarations = []
    for decl in program_ast.declarations:
        if isinstance(decl, ast_parser.Include):
            imported_declarations.append(decl)
        elif isinstance(decl, ast_parser.Define):
            imported_declarations.append(decl)

    main_using = [
        decl for decl in program_ast.declarations
        if isinstance(decl, ast_parser.UsingDecl)
    ]
    imports = [
        {
            "kind": "using",
            "item": decl.item,
            "source": decl.source,
            "alias": decl.alias,
        }
        for decl in main_using
    ]

    alias_to_lib = {}
    specific_imports = {}
    libs_by_path = {}
    lib_order = []

    def load_library(lib_ref, parent_dir=None):
        lib_name = _strip_source(lib_ref)
        lookup_name = lib_name
        if parent_dir and not os.path.isabs(lookup_name) and "/" not in lookup_name:
            local_name = lib_name if lib_name.endswith(".ih") else f"{lib_name}.ih"
            local_candidate = os.path.join(parent_dir, local_name)
            if os.path.isfile(local_candidate):
                lookup_name = local_candidate
        key = lookup_name if lookup_name in preloaded else None
        if key is not None:
            path = lookup_name
        else:
            path = _find_plib_path(lookup_name, source_path, plib_search_dirs)
        if not path:
            return None
        normalized_path = os.path.realpath(path)
        if normalized_path in libs_by_path:
            return libs_by_path[normalized_path]
        if normalized_path in preloaded:
            plib_ast = copy.deepcopy(preloaded[normalized_path])
        elif path in preloaded:
            plib_ast = copy.deepcopy(preloaded[path])
        elif key is not None and key in preloaded:
            plib_ast = copy.deepcopy(preloaded[key])
        else:
            plib_ast = _parse_plib(path, preprocess)
        _mark_plib_nodes(plib_ast)
        prefix = _basename(lib_name)
        lib = _Lib(ref=lib_name, prefix=prefix, path=path, ast=plib_ast)
        libs_by_path[normalized_path] = lib
        lib_order.append(lib)
        _extract_lib_functions(lib)
        collect_plib_metadata(lib, os.path.dirname(os.path.abspath(path)), load_library)
        return lib

    def collect_plib_metadata(lib: _Lib, parent_dir, loader):
        for decl in lib.ast.declarations:
            if isinstance(decl, ast_parser.Include):
                if decl not in imported_declarations:
                    imported_declarations.append(decl)
            elif isinstance(decl, ast_parser.Define):
                directive = decl.directive
                if not any(
                    isinstance(existing, ast_parser.Define)
                    and existing.directive == directive
                    for existing in imported_declarations
                ):
                    imported_declarations.append(decl)
            elif isinstance(decl, ast_parser.UsingDecl):
                if _is_system_source(decl.source):
                    continue
                loader(decl.source, parent_dir)

    for decl in main_using:
        source = decl.source
        if "&" in _strip_source(source) and not _strip_source(source).startswith("http"):
            if "&" in source:
                parts = source.split("&")
                symbol_name = parts[-1]
                alias = decl.alias or symbol_name
                specific_imports[symbol_name] = ("&".join(parts[:-1]), alias)
                continue
        lib_ref = _strip_source(source)
        is_system = _is_system_source(source)
        lib = load_library(source)
        if lib is None:
            continue
        if decl.alias:
            alias_to_lib[decl.alias] = lib.prefix
        alias_to_lib[lib_ref] = lib.prefix
        alias_to_lib[lib.prefix] = lib.prefix
        if "/" in lib_ref:
            folder = lib_ref.split("/")[0]
            alias_to_lib.setdefault(folder, lib.prefix)
        if decl.item:
            specific_imports[decl.item] = (lib.prefix, None)
        elif not is_system and "/" in lib_ref:
            alias_to_lib.setdefault(lib_ref.split("/")[0], lib.prefix)

    all_global_functions = {}
    for lib in lib_order:
        for generated in lib.nodes:
            all_global_functions[generated] = lib

    def find_in_lib(lib: _Lib, func_name: str, allow_spaces=True):
        if func_name in lib.top:
            return lib.top[func_name]
        if allow_spaces:
            for space_map in lib.spaces.values():
                if func_name in space_map:
                    return space_map[func_name]
        generated = f"{lib.prefix}_{func_name}"
        if generated in lib.nodes:
            return generated
        return None

    def find_generated(func_name: str, namespace: str, context_lib=None, context_space=None):
        if context_lib is not None:
            if namespace in ("lib", context_lib.prefix, context_lib.ref, _basename(context_lib.ref)):
                if namespace == "lib":
                    if context_space and context_space in context_lib.spaces:
                        found = context_lib.spaces[context_space].get(func_name)
                        if found:
                            return found
                    found = find_in_lib(context_lib, func_name)
                    if found:
                        return found
                else:
                    if context_space and context_space in context_lib.spaces:
                        found = context_lib.spaces[context_space].get(func_name)
                        if found:
                            return found
                    found = find_in_lib(context_lib, func_name)
                    if found:
                        return found
            for space_map in context_lib.spaces.values():
                if namespace in space_map:
                    return space_map[namespace] if namespace == func_name else None
        target_prefixes = [namespace]
        if namespace in alias_to_lib:
            target_prefixes.append(alias_to_lib[namespace])
        for prefix in target_prefixes:
            for lib in lib_order:
                if lib.prefix == prefix or lib.ref == prefix or lib.ref.split("/")[0] == prefix:
                    found = find_in_lib(lib, func_name)
                    if found:
                        return found
        for lib in lib_order:
            if namespace == lib.prefix or namespace == lib.ref or lib.ref.split("/")[0] == namespace:
                found = find_in_lib(lib, func_name)
                if found:
                    return found
        if namespace == "lib" or namespace not in alias_to_lib:
            if namespace == "lib":
                for lib in lib_order:
                    found = find_in_lib(lib, func_name)
                    if found:
                        return found
                    generated = f"{lib.prefix}_{func_name}"
                    if generated in lib.nodes:
                        return generated
        return None

    main_functions = set()
    main_space_functions = {}
    main_decls = []

    def rename_main_space(space, parent_prefix=None):
        prefix = f"{parent_prefix}_{space.name}" if parent_prefix else space.name
        flattened = []
        space_map = {}
        main_space_functions[space.name] = space_map
        for nested in space.declarations:
            if isinstance(nested, ast_parser.Function):
                original = nested.name
                generated = _prefix(prefix, original)
                nested.name = generated
                space_map[original] = generated
                main_functions.add(generated)
                flattened.append(nested)
            elif isinstance(nested, ast_parser.AsmBlock) and nested.is_function and nested.name:
                original = nested.name
                generated = _prefix(prefix, original)
                nested.name = generated
                space_map[original] = generated
                main_functions.add(generated)
                flattened.append(nested)
            elif isinstance(nested, ast_parser.Declaration):
                original = nested.name
                generated = _prefix(prefix, original)
                nested.name = generated
                main_functions.add(generated)
                flattened.append(nested)
            elif isinstance(nested, ast_parser.SpaceDecl):
                flattened.extend(rename_main_space(nested, prefix))
            elif isinstance(
                nested,
                (
                    ast_parser.Include,
                    ast_parser.Define,
                    ast_parser.UsingDecl,
                    ast_parser.ExposeDecl,
                ),
            ):
                continue
            else:
                flattened.append(nested)
        return flattened

    for decl in program_ast.declarations:
        if isinstance(decl, (ast_parser.UsingDecl, ast_parser.ExposeDecl, ast_parser.Include, ast_parser.Define)):
            continue
        if isinstance(decl, ast_parser.SpaceDecl):
            main_decls.extend(rename_main_space(decl))
            continue
        if isinstance(decl, (ast_parser.Function, ast_parser.Declaration)):
            main_functions.add(decl.name)
        main_decls.append(decl)

    exposed_funcs = {}

    def expose_target(target):
        exp_target = target
        if exp_target.startswith("<") and exp_target.endswith(">"):
            exp_target = exp_target[1:-1]
        if exp_target in specific_imports:
            lib_ref, _ = specific_imports[exp_target]
            for lib in lib_order:
                if lib.prefix == lib_ref or lib.ref == lib_ref:
                    generated = find_in_lib(lib, exp_target)
                    if generated:
                        exposed_funcs[exp_target] = generated
            return
        if "@" in exp_target:
            func_name, namespace = exp_target.rsplit("@", 1)
            generated = find_generated(func_name, namespace)
            if generated:
                exposed_funcs[func_name] = generated
                return
            for lib in lib_order:
                if lib.prefix == namespace or lib.ref == namespace:
                    if find_in_lib(lib, func_name) is None:
                        raise _error(
                            "E803",
                            fallback=f"Function '{func_name}' not found in library '{namespace}'.",
                            func=func_name,
                            lib=namespace,
                        )
            raise _error(
                "E804",
                fallback=f"Invalid alias '{namespace}'. Library not imported or does not exist.",
                alias=namespace,
            )
        base = exp_target.rsplit(".ih", 1)[0] if exp_target.endswith(".ih") else exp_target
        matched_lib = None
        for lib in lib_order:
            if (
                lib.prefix == base
                or lib.ref == base
                or lib.ref.rsplit(".ih", 1)[0] == base
                or lib.ref.split("/")[0] == base
                or lib.prefix == exp_target
            ):
                matched_lib = lib
                break
        if matched_lib is not None:
            for original, generated in matched_lib.top.items():
                exposed_funcs.setdefault(original, generated)
            return
        for item, (lib_ref, _) in specific_imports.items():
            if item == exp_target:
                for lib in lib_order:
                    if lib.prefix == lib_ref or lib.ref == lib_ref:
                        generated = find_in_lib(lib, item)
                        if generated:
                            exposed_funcs[item] = generated
                return
            if lib_ref == base or lib_ref == exp_target:
                for lib in lib_order:
                    if lib.prefix == lib_ref or lib.ref == lib_ref:
                        generated = find_in_lib(lib, item)
                        if generated:
                            exposed_funcs[item] = generated

    for decl in program_ast.declarations:
        if isinstance(decl, ast_parser.ExposeDecl):
            expose_target(decl.target)

    used_lib_functions = set()

    def resolve_name(name: str, lib: _Lib = None, space=None, track=True):
        if "@" in name:
            parts = name.split("@")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise _error(
                    "E805",
                    fallback=f"Malformed '@' syntax in '{name}'. Expected format: function@library",
                    callee=name,
                )
            func_name, namespace = parts
            generated = find_generated(func_name, namespace, context_lib=lib, context_space=space)
            if generated:
                if track:
                    used_lib_functions.add(generated)
                return generated
            for candidate_lib in lib_order:
                if (
                    candidate_lib.prefix == namespace
                    or candidate_lib.ref == namespace
                    or candidate_lib.ref.split("/")[0] == namespace
                ):
                    raise _error(
                        "E803",
                        fallback=f"Function '{func_name}' not found in library '{namespace}'.",
                        func=func_name,
                        lib=namespace,
                    )
            raise _error(
                "E804",
                fallback=f"Invalid alias '{namespace}'. Library not imported or does not exist.",
                alias=namespace,
            )

        if lib is not None:
            if space and space in lib.spaces:
                generated = lib.spaces[space].get(name)
                if generated:
                    if track:
                        used_lib_functions.add(generated)
                    return generated
            generated = lib.top.get(name)
            if generated:
                if track:
                    used_lib_functions.add(generated)
                return generated
            for space_map in lib.spaces.values():
                generated = space_map.get(name)
                if generated:
                    if track:
                        used_lib_functions.add(generated)
                    return generated
            return name

        if name in main_space_functions:
            generated = main_space_functions[name].get(name)
            if generated:
                return generated
        if space and space in main_space_functions:
            generated = main_space_functions[space].get(name)
            if generated:
                return generated
        if name in main_functions:
            return name
        if name in exposed_funcs:
            used_lib_functions.add(exposed_funcs[name])
            return exposed_funcs[name]
        if name in specific_imports:
            lib_ref, _ = specific_imports[name]
            for candidate_lib in lib_order:
                if candidate_lib.prefix == lib_ref or candidate_lib.ref == lib_ref:
                    generated = find_in_lib(candidate_lib, name)
                    if generated:
                        used_lib_functions.add(generated)
                        return generated
        for candidate_lib in lib_order:
            generated = candidate_lib.top.get(name)
            if generated:
                if track:
                    used_lib_functions.add(generated)
                return generated
        return name

    def resolve_calls_in(node, lib=None, space=None, track=True):
        if node is None:
            return

        def rewrite(call):
            callee = call.callee
            if isinstance(callee, ast_parser.Var):
                new_name = resolve_name(callee.name, lib=lib, space=space, track=track)
                if new_name != callee.name:
                    callee.name = new_name
            elif isinstance(callee, ast_parser.LibAccess):
                new_name = resolve_name(callee.symbol, lib=lib, space=space, track=track)
                if new_name != callee.symbol:
                    callee.symbol = new_name

        _walk_calls(node, rewrite)

    # Resolve calls in main declarations (using the flattened main functions set).
    for decl in main_decls:
        space_name = None
        if isinstance(decl, ast_parser.Function):
            for name, space_map in main_space_functions.items():
                if decl.name in space_map.values():
                    space_name = name
                    break
        resolve_calls_in(decl, lib=None, space=space_name)

    # Resolve calls in plib declarations.
    for lib in lib_order:
        for generated, node in lib.nodes.items():
            space = lib.space_of.get(generated)
            if isinstance(node, (ast_parser.Function, ast_parser.AsmBlock)):
                resolve_calls_in(node, lib=lib, space=space, track=False)

    # Seed reachability with functions referenced by main declarations.
    reachable = set(used_lib_functions)
    for generated in list(exposed_funcs.values()):
        reachable.add(generated)
    for item, (lib_ref, _) in specific_imports.items():
        for lib in lib_order:
            if lib.prefix == lib_ref or lib.ref == lib_ref:
                generated = find_in_lib(lib, item)
                if generated:
                    reachable.add(generated)

    def record_main_dependency(call):
        callee = call.callee
        name = None
        if isinstance(callee, ast_parser.Var):
            name = callee.name
        elif isinstance(callee, ast_parser.LibAccess):
            name = callee.symbol
        if name in all_global_functions:
            reachable.add(name)

    for decl in main_decls:
        _walk_calls(decl, record_main_dependency)
    for exposed_generated in exposed_funcs.values():
        reachable.add(exposed_generated)

    # Transitive closure over calls inside reachable plib functions.
    pending = list(reachable)
    while pending:
        generated = pending.pop()
        lib = all_global_functions.get(generated)
        if lib is None:
            continue
        node = lib.nodes.get(generated)
        if node is None:
            continue

        def add_dependency(call, current_lib=lib):
            callee = call.callee
            name = None
            if isinstance(callee, ast_parser.Var):
                name = callee.name
            elif isinstance(callee, ast_parser.LibAccess):
                name = callee.symbol
            if name is None:
                return
            if name in current_lib.nodes and name not in reachable:
                reachable.add(name)
                pending.append(name)
            elif name in all_global_functions and name not in reachable:
                reachable.add(name)
                pending.append(name)
            else:
                for candidate_lib in lib_order:
                    for candidate in (
                        candidate_lib.top.get(name),
                        *(space_map.get(name) for space_map in candidate_lib.spaces.values()),
                    ):
                        if candidate and candidate not in reachable:
                            reachable.add(candidate)
                            pending.append(candidate)

        _walk_calls(node, add_dependency)

    # Build the output declaration list.
    declarations = list(imported_declarations)
    declarations.extend(main_decls)

    for lib in lib_order:
        ast = lib.ast
        for decl in ast.declarations:
            if isinstance(decl, (ast_parser.Include, ast_parser.Define, ast_parser.UsingDecl, ast_parser.ExposeDecl)):
                continue
            if isinstance(decl, ast_parser.SpaceDecl):
                nested_decls = getattr(decl, "_flattened", None)
                if nested_decls is None:
                    nested_decls = [
                        nested
                        for nested in decl.declarations
                        if not isinstance(
                            nested,
                            (
                                ast_parser.Include,
                                ast_parser.Define,
                                ast_parser.UsingDecl,
                                ast_parser.ExposeDecl,
                            ),
                        )
                    ]
                for nested in nested_decls:
                    if (
                        isinstance(nested, (ast_parser.Function, ast_parser.AsmBlock))
                        and getattr(nested, "name", None) in lib.nodes
                        and nested.name not in reachable
                    ):
                        continue
                    declarations.append(nested)
                continue
            if (
                isinstance(decl, (ast_parser.Function, ast_parser.AsmBlock))
                and getattr(decl, "name", None) in lib.nodes
                and decl.name not in reachable
            ):
                continue
            declarations.append(decl)

    asm_blocks = []
    for decl in declarations:
        if isinstance(decl, ast_parser.AsmBlock):
            asm_blocks.append(decl)

    return ImportResolution(
        declarations=declarations,
        program=ast_parser.Program(declarations=declarations),
        imports=imports,
        exposed_funcs=exposed_funcs,
        alias_to_lib=alias_to_lib,
        specific_imports=specific_imports,
        asm_blocks=asm_blocks,
    )
