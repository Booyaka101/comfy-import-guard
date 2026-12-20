"""Conservative lexical bindings, without importing or executing pack code.

Conflicting writes invalidate a name within its scope, regardless of order.
This is not control-flow analysis: uncertainty must not become a hard verdict.
"""

import ast

from .signature import ParamSpec


CORE_PACKAGE_PREFIXES = ("comfy", "comfy_api", "comfy_execution", "comfy_extras")
CORE_TOP_MODULES = ("folder_paths", "execution", "server", "nodes")
CORE_ROOTS = CORE_PACKAGE_PREFIXES + CORE_TOP_MODULES
VENDORED_CORE_ROOTS = ("comfy", "comfy_api")


class _Scope:
    def __init__(self, parent=None, kind="module"):
        self.parent = parent
        self.kind = kind
        self.bindings = {}
        self.external = {}
        self.wildcard = False
        self.saved_exprs = []

    def bind(self, name, value=None):
        if name in self.bindings and self.bindings[name] != value:
            value = None
        self.bindings[name] = value


class ScopeIndex(ast.NodeVisitor):
    def __init__(self, tree, roots=CORE_ROOTS):
        self.roots = CORE_ROOTS if roots is None else tuple(roots)
        self.scope = _Scope()
        self.scopes = [self.scope]
        self.by_node = {}
        self._maps = {}
        self.deferred_annotations = any(
            isinstance(node, ast.ImportFrom) and node.module == "__future__" and
            any(alias.name == "annotations" for alias in node.names)
            for node in getattr(tree, "body", ())
        )
        self.visit(tree)
        # Writes through global/nonlocal can affect callers in other scopes.
        # Do not guess when those functions run, or which write wins.
        for scope in self.scopes:
            for name in scope.external:
                if name in scope.bindings:
                    owner = self._external_owner(scope, name)
                    if owner is not None:
                        owner.bindings[name] = None
                    del scope.bindings[name]

    def visit(self, node):
        self.by_node[node] = self.scope
        return super().visit(node)

    def _external_owner(self, scope, name):
        if scope.external[name] == "global":
            return self.scopes[0]
        parent = scope.parent
        while parent is not None and parent.kind != "module":
            if parent.kind != "class" and name in parent.bindings and name not in parent.external:
                return parent
            parent = parent.parent
        return None

    def _lookup(self, scope, name):
        while scope is not None:
            if name in scope.external:
                owner = self._external_owner(scope, name)
                if owner is None:
                    return scope, None
                scope = owner
            # A wildcard may replace any name, including getattr/setattr. Keep
            # explicit import references, but do not guess its unknown exports.
            if scope.wildcard:
                return scope, None
            if name in scope.bindings:
                return scope, scope.bindings[name]
            scope = scope.parent
        return None, None

    def _resolve(self, scope, name, active):
        owner, binding = self._lookup(scope, name)
        key = (owner, name)
        # Bound alias expansion even for a hostile pack with a very long chain.
        if binding is None or key in active or len(active) >= 64:
            return None
        kind, value = binding
        if kind != "alias":
            return binding
        return self._expression(owner, value, active | {key})

    def _expression(self, scope, node, active):
        if isinstance(node, ast.Name):
            return self._resolve(scope, node.id, active)
        if isinstance(node, ast.Attribute):
            base = self._expression(scope, node.value, active)
            if base and base[0] == "path":
                return "path", "%s.%s" % (base[1], node.attr)
        return None

    def maps(self, node):
        scope = self.by_node[node]
        if scope not in self._maps:
            names = set()
            parent = scope
            while parent is not None:
                names.update(parent.bindings)
                parent = parent.parent
            aliases, definitions = {}, {}
            for name in names:
                binding = self._resolve(scope, name, set())
                if binding:
                    (aliases if binding[0] == "path" else definitions)[name] = binding[1]
            self._maps[scope] = aliases, definitions
        return self._maps[scope]

    def is_builtin(self, node, name):
        owner, _ = self._lookup(self.by_node[node], name)
        return owner is None

    def saved_targets(self, node, roots=None):
        """Core dotted paths saved to variables in scopes visible to ``node``."""
        active_roots = self.roots if roots is None else tuple(roots)
        saved = set()
        scope = self.by_node[node]
        while scope is not None:
            for expr in scope.saved_exprs:
                if expr not in self.by_node:
                    continue
                aliases, _ = self.maps(expr)
                if isinstance(expr, ast.Attribute):
                    dotted = resolve_core_chain(expr, aliases, roots=active_roots)
                elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
                      and expr.func.id == "getattr" and self.is_builtin(expr, "getattr")
                      and len(expr.args) >= 2):
                    dotted = resolve_attr_call_target(expr, aliases, roots=active_roots)
                else:
                    dotted = None
                if dotted and "." in dotted:
                    saved.add(dotted)
            scope = scope.parent
        return frozenset(saved)

    def write_targets(self, node, roots=None):
        """Core attribute write targets for Assign, AnnAssign, AugAssign or setattr.

        Returns ``[(dotted, kind, value_node_or_none), ...]`` for every statically
        resolved core attribute write in ``node``.
        """
        if node not in self.by_node:
            return []
        active_roots = self.roots if roots is None else tuple(roots)
        aliases, _ = self.maps(node)
        out = []
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for attr, val in _iter_assign_attr_targets(target, node.value):
                    dotted = resolve_core_chain(attr, aliases, roots=active_roots)
                    if dotted and "." in dotted:
                        out.append((dotted, "assign", val))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and isinstance(node.target, ast.Attribute):
                dotted = resolve_core_chain(node.target, aliases, roots=active_roots)
                if dotted and "." in dotted:
                    out.append((dotted, "annassign", node.value))
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Attribute):
                dotted = resolve_core_chain(node.target, aliases, roots=active_roots)
                if dotted and "." in dotted:
                    out.append((dotted, "augassign", node.value))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "setattr" and self.is_builtin(node, "setattr")
              and len(node.args) == 3):
            dotted = resolve_attr_call_target(node, aliases, roots=active_roots)
            if dotted and "." in dotted:
                out.append((dotted, "setattr", node.args[2]))
        return out

    def _target(self, node, binding=None):
        if isinstance(node, ast.Name):
            self.by_node[node] = self.scope
            self.scope.bind(node.id, binding)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                self._target(item)
        elif isinstance(node, ast.Starred):
            self._target(node.value)
        else:
            self.visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.scope.bind(node.id)

    def visit_Import(self, node):
        for alias in node.names:
            path = alias.name if alias.asname else alias.name.split(".")[0]
            binding = ("path", path) if _is_core_module(alias.name, self.roots) else None
            self.scope.bind(alias.asname or path, binding)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == "*":
                self.scope.wildcard = True
                continue
            path = "%s.%s" % (node.module, alias.name)
            binding = (
                ("path", path)
                if not node.level and node.module and _is_core_module(node.module, self.roots)
                else None
            )
            self.scope.bind(alias.asname or alias.name, binding)

    def visit_Assign(self, node):
        self.visit(node.value)
        if isinstance(node.value, (ast.Attribute, ast.Call)):
            self.scope.saved_exprs.append(node.value)
        binding = ("alias", node.value) if isinstance(node.value, (ast.Name, ast.Attribute)) else None
        for target in node.targets:
            self._target(target, binding)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            if isinstance(node.value, (ast.Attribute, ast.Call)):
                self.scope.saved_exprs.append(node.value)
            binding = ("alias", node.value) if isinstance(node.value, (ast.Name, ast.Attribute)) else None
            self._target(node.target, binding)
        elif isinstance(node.target, ast.Name) and self.scope.kind != "function":
            # At module/class scope this records an annotation, not a value.
            self.by_node[node.target] = self.scope
        else:
            self._target(node.target)
        if not self.deferred_annotations and self.scope.kind != "function":
            self.visit(node.annotation)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        scope = self.scope
        while scope.kind == "comprehension":
            scope = scope.parent
        if isinstance(node.target, ast.Name):
            scope.bind(node.target.id)
        self.by_node[node.target] = scope

    def visit_ExceptHandler(self, node):
        if node.name:
            self.scope.bind(node.name)
        self.generic_visit(node)

    def visit_Global(self, node):
        if self.scope.kind != "module":
            self.scope.external.update((name, "global") for name in node.names)

    def visit_Nonlocal(self, node):
        self.scope.external.update((name, "nonlocal") for name in node.names)

    def visit_MatchAs(self, node):
        if node.name:
            self.scope.bind(node.name)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.scope.bind(node.rest)
        self.generic_visit(node)

    def _enter(self, kind):
        parent = self.scope
        while parent.kind == "class":
            parent = parent.parent
        self.scope = _Scope(parent, kind)
        self.scopes.append(self.scope)

    def _arguments(self, args):
        for arg in args.posonlyargs + args.args + args.kwonlyargs:
            if arg.annotation and not self.deferred_annotations:
                self.visit(arg.annotation)
        for arg in (args.vararg, args.kwarg):
            if arg is not None and arg.annotation and not self.deferred_annotations:
                self.visit(arg.annotation)
        for default in args.defaults + args.kw_defaults:
            if default is not None:
                self.visit(default)

    def _parameters(self, args):
        for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
            if arg is not None:
                self.scope.bind(arg.arg)

    def _type_parameters(self, node):
        for parameter in getattr(node, "type_params", ()):
            self.scope.bind(parameter.name)

    def _header(self, node):
        outer = self.scope
        if getattr(node, "type_params", ()):
            self.scope = _Scope(outer, "annotation")
            self.scopes.append(self.scope)
            self._type_parameters(node)
            # Bounds, constraints and defaults of type parameters are lazy.
        return outer

    def visit_FunctionDef(self, node):
        spec = None if node.decorator_list else ("def", ParamSpec.from_arguments(node.args))
        self.scope.bind(node.name, spec)
        for decorator in node.decorator_list:
            self.visit(decorator)
        outer = self._header(node)
        self._arguments(node.args)
        if node.returns and not self.deferred_annotations:
            self.visit(node.returns)
        self.scope = outer
        self._enter("function")
        self._type_parameters(node)
        self._parameters(node.args)
        for statement in node.body:
            self.visit(statement)
        self.scope = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self._arguments(node.args)
        outer = self.scope
        self._enter("function")
        self._parameters(node.args)
        self.visit(node.body)
        self.scope = outer

    def visit_ClassDef(self, node):
        self.scope.bind(node.name)
        for expression in node.decorator_list:
            self.visit(expression)
        outer = self._header(node)
        for expression in node.bases + node.keywords:
            self.visit(expression)
        self.scope = outer
        self._enter("class")
        if getattr(node, "type_params", ()):
            # Methods skip class locals but still close over class type parameters.
            parameters = _Scope(self.scope.parent, "annotation")
            self.scopes.append(parameters)
            for parameter in node.type_params:
                parameters.bind(parameter.name)
            self.scope.parent = parameters
        for statement in node.body:
            self.visit(statement)
        self.scope = outer

    def visit_TypeAlias(self, node):
        # PEP 695 alias values are lazy annotation expressions, not call sites.
        self._target(node.name)

    def visit_ListComp(self, node):
        first, *rest = node.generators
        self.visit(first.iter)
        outer = self.scope
        self._enter("comprehension")
        self._target(first.target)
        for condition in first.ifs:
            self.visit(condition)
        for generator in rest:
            self.visit(generator.iter)
            self._target(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for expression in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
            self.visit(expression)
        self.scope = outer

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp


def _is_core_module(dotted, roots=CORE_ROOTS):
    """True when ``dotted`` falls under one of the tracked ComfyUI core roots."""
    if not dotted:
        return False
    return dotted.split(".", 1)[0] in roots


def attr_parts(node):
    """Unwind ``a.b.c`` into ``("a", ("b", "c"))``, or None for non-Name roots."""
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.reverse()
    return cur.id, tuple(parts)


def resolve_core_chain(node, aliases, roots=CORE_ROOTS):
    """Expand an attribute chain to a ComfyUI core dotted path, or None."""
    parsed = attr_parts(node)
    if parsed is None:
        return None
    root = aliases.get(parsed[0])
    if root is None:
        return None
    dotted = ".".join((root,) + parsed[1])
    return dotted if _is_core_module(dotted, roots) else None


def resolve_attr_call_target(call, aliases, roots=CORE_ROOTS):
    """Resolve ``getattr(core_obj, 'attr', ...)`` / ``setattr(core_obj, 'attr', v)``."""
    if len(call.args) < 2:
        return None
    base = resolve_core_chain(call.args[0], aliases, roots=roots)
    name = call.args[1]
    if not base:
        return None
    if not (isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value):
        return None
    return "%s.%s" % (base, name.value)


def _iter_assign_attr_targets(target, value):
    """Yield ``(ast.Attribute, paired_value_or_none)`` from an assignment target."""
    if isinstance(target, ast.Attribute):
        yield target, value
    elif isinstance(target, (ast.Tuple, ast.List)):
        paired = (
            value.elts
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts)
            else None
        )
        for idx, item in enumerate(target.elts):
            item_val = paired[idx] if paired is not None else None
            yield from _iter_assign_attr_targets(item, item_val)
