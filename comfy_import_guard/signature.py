"""Parameter-level resolution: does this call still bind at the target ref?

Presence checking (resolve.py) answers "does the name exist". This module
answers the next failure mode up: the name exists but its parameter list
moved, so the call raises TypeError the moment it runs. ComfyUI #5355
(``calculate_weight`` gained ``intermediate_dtype`` under a pack's outdated
monkeypatch) and #12134 (``WanAttentionBlock.forward`` gained
``context_img_len``) are both this shape.

A dotted path resolves through the longest module prefix that has source at
the ref, then at most one class level, so
``comfy.ldm.wan.model.WanAttentionBlock.forward`` reaches the method. A bare
class binds against its own ``__init__`` with ``self`` dropped, because the
caller never passes it. Anything deeper, decorated, re-exported or dynamic is
UNRESOLVED and stays silent: a wrong TypeError prediction is worse than a
missed one.
"""

import ast
from dataclasses import dataclass

FOUND = "FOUND"
UNRESOLVED = "UNRESOLVED"
PARSE_FAILED = "PARSE_FAILED"

_METHOD_DECORATORS = {"staticmethod", "classmethod"}


@dataclass(frozen=True)
class ParamSpec:
    """One callable's parameter list, as far as ``ast.arguments`` can say."""

    posonly: tuple = ()
    args: tuple = ()            # positional-or-keyword
    defaults: int = 0           # trailing positional parameters with defaults
    kwonly: tuple = ()
    kwonly_required: tuple = ()
    vararg: bool = False
    kwarg: bool = False

    @classmethod
    def from_arguments(cls, a, drop_first=False):
        posonly = [x.arg for x in a.posonlyargs]
        args = [x.arg for x in a.args]
        defaults = len(a.defaults)
        if drop_first:
            if posonly:
                posonly = posonly[1:]
            elif args:
                args = args[1:]
            defaults = min(defaults, len(posonly) + len(args))
        kwonly = tuple(x.arg for x in a.kwonlyargs)
        required = tuple(x.arg for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is None)
        return cls(tuple(posonly), tuple(args), defaults, kwonly, required,
                   a.vararg is not None, a.kwarg is not None)

    @property
    def positional(self):
        return self.posonly + self.args

    @property
    def names(self):
        return self.posonly + self.args + self.kwonly

    def render(self):
        cap = len(self.positional)
        out = []
        for i, name in enumerate(self.positional):
            out.append(name + ("=..." if i >= cap - self.defaults else ""))
        if self.vararg:
            out.append("*args")
        elif self.kwonly:
            out.append("*")
        for name in self.kwonly:
            out.append(name + ("" if name in self.kwonly_required else "=..."))
        if self.kwarg:
            out.append("**kwargs")
        return "(%s)" % ", ".join(out)


@dataclass
class SignatureLookup:
    status: str
    module: str = ""
    qualname: str = ""
    spec: ParamSpec = None
    detail: str = ""


_MAX_REEXPORT_DEPTH = 32


class SignatureResolver:
    """Signature lookups against one ref, sharing the Resolver's file cache."""

    def __init__(self, resolver):
        self.resolver = resolver
        self._trees = {}    # module -> ast.Module | PARSE_FAILED | None
        self._cache = {}    # dotted -> SignatureLookup

    @property
    def ref(self):
        return self.resolver.ref

    def lookup(self, dotted):
        if dotted in self._cache:
            return self._cache[dotted]
        out = self._lookup(dotted)
        self._cache[dotted] = out
        return out

    def _lookup(self, dotted):
        parts = dotted.split(".")
        for i in range(len(parts) - 1, 0, -1):
            module = ".".join(parts[:i])
            tree = self._module_tree(module)
            if tree is None:
                continue
            rest = parts[i:]
            if tree == PARSE_FAILED:
                return SignatureLookup(
                    PARSE_FAILED, module, ".".join(rest),
                    detail="module %s could not be parsed at %s" % (module, self.ref))
            return self._resolve_in_module(module, rest, set())
        return SignatureLookup(UNRESOLVED, qualname=dotted,
                               detail="no module prefix of %s has source" % dotted)

    def _info(self, module):
        getter = getattr(self.resolver, "module_info", None)
        if getter is not None:
            return getter(module)
        return None

    def _resolve_in_module(self, module, rest, seen):
        key = (module, tuple(rest))
        if key in seen or len(seen) >= _MAX_REEXPORT_DEPTH:
            return SignatureLookup(UNRESOLVED, module, ".".join(rest),
                                   detail="cyclic or deep re-export chain")
        seen = seen | {key}
        info = self._info(module)
        if info is None:
            tree = self._module_tree(module)
            if tree is None:
                return SignatureLookup(UNRESOLVED, module, ".".join(rest),
                                       detail="no module prefix has source")
            if tree == PARSE_FAILED:
                return SignatureLookup(
                    PARSE_FAILED, module, ".".join(rest),
                    detail="module %s could not be parsed at %s" % (module, self.ref))
            return lookup_in_tree(tree, module, rest)
        if info.parse_failed:
            return SignatureLookup(
                PARSE_FAILED, module, ".".join(rest),
                detail="module %s could not be parsed at %s" % (module, self.ref))

        entries = info.reexports.get(rest[0]) or ()
        if entries:
            from .resolve import follow_reexport
            resolved = []
            for entry in entries:
                outcome, target_mod, next_rest = follow_reexport(
                    self.resolver, module, rest, entry
                )
                if outcome == "step":
                    sub_lk = self._resolve_in_module(target_mod, next_rest, seen)
                    if sub_lk.status == PARSE_FAILED:
                        return sub_lk
                    if sub_lk.status == FOUND:
                        resolved.append(sub_lk)
                elif outcome == "terminal_mod" and len(rest) == 1 and len(entries) == 1:
                    return SignatureLookup(UNRESOLVED, module, rest[0],
                                           detail="%s is a module" % rest[0])
            if resolved and all(r.spec == resolved[0].spec for r in resolved):
                return resolved[0]
            if len(entries) > 1 and resolved:
                return SignatureLookup(UNRESOLVED, module, ".".join(rest),
                                       detail="conditional re-exports have differing signatures")

        lookup = lookup_in_tree(info.tree, module, rest)
        if lookup.status == FOUND:
            return lookup

        node = _find_def(info.tree.body, rest[0])
        if isinstance(node, ast.ClassDef) and len(rest) >= 2:
            alias = _class_attr_alias(node.body, rest[1])
            if alias is not None:
                return self._resolve_in_module(module, [alias] + rest[2:], seen)

        if node is None:
            for star_mod in info.star_imports:
                if not self.resolver.module_exists(star_mod):
                    continue
                star_info = self._info(star_mod)
                if star_info:
                    if star_info.all_names is not None:
                        if rest[0] not in star_info.all_names:
                            continue
                    elif rest[0].startswith("_"):
                        continue
                sub_lk = self._resolve_in_module(star_mod, rest, seen)
                if sub_lk.status != UNRESOLVED:
                    return sub_lk

        return lookup

    def _module_tree(self, module):
        if module in self._trees:
            return self._trees[module]
        info = self._info(module)
        if info is not None:
            tree = PARSE_FAILED if info.parse_failed else info.tree
            self._trees[module] = tree
            return tree
        src, _ = self.resolver.module_source(module)
        if src is None:
            tree = None
        else:
            try:
                tree = ast.parse(src.lstrip("\ufeff"))
            except (SyntaxError, ValueError):
                tree = PARSE_FAILED
        self._trees[module] = tree
        return tree


def _class_attr_alias(body, name):
    """Target name when a class body aliases ``name = other_name``."""
    found = None
    for node in body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                found = node.value.id
    return found


_DATACLASS_FLAGS = frozenset({
    "init", "repr", "eq", "order", "unsafe_hash", "frozen",
    "match_args", "kw_only", "slots", "weakref_slot",
})


def _dataclass_kw_only(node):
    """Return default ``kw_only`` bool for a plain ``@dataclass``, or None to bail."""
    if node.bases or len(node.decorator_list) != 1:
        return None
    dec = node.decorator_list[0]
    call = dec if isinstance(dec, ast.Call) else None
    target = call.func if call is not None else dec
    is_dc = (
        (isinstance(target, ast.Name) and target.id == "dataclass")
        or (isinstance(target, ast.Attribute) and target.attr == "dataclass"
            and isinstance(target.value, ast.Name) and target.value.id == "dataclasses")
    )
    if not is_dc:
        return None
    kw_only = False
    if call is not None:
        if call.args:
            return None
        for kw in call.keywords:
            if (kw.arg not in _DATACLASS_FLAGS
                    or not isinstance(kw.value, ast.Constant)
                    or not isinstance(kw.value.value, bool)):
                return None
            if kw.arg == "init" and not kw.value.value:
                return None
            if kw.arg == "kw_only":
                kw_only = kw.value.value
    return kw_only


def _is_classvar(ann):
    base = ann.value if isinstance(ann, ast.Subscript) else ann
    return name_of(base) == "ClassVar"


def _field_flags(value, default_kw_only):
    """Return ``(include, has_default, is_kw_only)``, or None if non-static."""
    if value is None:
        return True, False, default_kw_only
    if isinstance(value, ast.Call):
        fn = value.func
        is_field = (
            (isinstance(fn, ast.Name) and fn.id == "field")
            or (isinstance(fn, ast.Attribute) and fn.attr == "field"
                and isinstance(fn.value, ast.Name) and fn.value.id == "dataclasses")
        )
        if is_field:
            if value.args or any(kw.arg is None for kw in value.keywords):
                return None
            kw_map = {kw.arg: kw.value for kw in value.keywords}
            if "init" in kw_map:
                node = kw_map["init"]
                if not isinstance(node, ast.Constant) or not isinstance(node.value, bool):
                    return None
                if not node.value:
                    return False, False, default_kw_only
            kw_only = default_kw_only
            if "kw_only" in kw_map:
                node = kw_map["kw_only"]
                if not isinstance(node, ast.Constant) or not isinstance(node.value, bool):
                    return None
                kw_only = node.value
            has_default = "default" in kw_map or "default_factory" in kw_map
            return True, has_default, kw_only
    return True, True, default_kw_only


def _dataclass_spec(node):
    """Synthesize ``__init__`` ``ParamSpec`` for a plain base-less ``@dataclass``."""
    default_kw_only = _dataclass_kw_only(node)
    if default_kw_only is None:
        return None
    args = []
    defaults = 0
    kwonly = []
    kwonly_req = []
    for stmt in node.body:
        if isinstance(stmt, _DEF_BLOCKS):
            # Conditional fields inside a class body cannot be typed statically.
            return None
        if not isinstance(stmt, ast.AnnAssign):
            continue
        if not isinstance(stmt.target, ast.Name) or not stmt.simple:
            return None
        if _is_classvar(stmt.annotation):
            continue
        parsed = _field_flags(stmt.value, default_kw_only)
        if parsed is None:
            return None
        include, has_default, is_kw_only = parsed
        if not include:
            continue
        if is_kw_only:
            kwonly.append(stmt.target.id)
            if not has_default:
                kwonly_req.append(stmt.target.id)
        else:
            if defaults and not has_default:
                return None
            args.append(stmt.target.id)
            if has_default:
                defaults += 1
    return ParamSpec(
        posonly=(),
        args=tuple(args),
        defaults=defaults,
        kwonly=tuple(kwonly),
        kwonly_required=tuple(kwonly_req),
        vararg=False,
        kwarg=False,
    )


def lookup_in_tree(tree, module, rest):
    """Resolve up to Class.method inside one parsed module."""
    qual = ".".join(rest)
    if not rest or len(rest) > 2:
        return SignatureLookup(UNRESOLVED, module, qual,
                               detail="only one class level is resolved")
    node = _find_def(tree.body, rest[0])
    if node is None:
        return SignatureLookup(UNRESOLVED, module, qual,
                               detail="not a top-level def or class")

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        if len(rest) == 2:
            return SignatureLookup(UNRESOLVED, module, qual,
                                   detail="%s is a function, not a class" % rest[0])
        if node.decorator_list:
            return SignatureLookup(UNRESOLVED, module, qual,
                                   detail="decorated; the wrapper may change the signature")
        return SignatureLookup(FOUND, module, qual, ParamSpec.from_arguments(node.args))

    # ClassDef
    if len(rest) == 1:
        init = _find_def(node.body, "__init__")
        if isinstance(init, (ast.FunctionDef, ast.AsyncFunctionDef)) and not init.decorator_list:
            if not node.decorator_list or _dataclass_kw_only(node) is not None:
                return SignatureLookup(FOUND, module, qual,
                                       ParamSpec.from_arguments(init.args, drop_first=True))
        elif init is None:
            dc_spec = _dataclass_spec(node)
            if dc_spec is not None:
                return SignatureLookup(FOUND, module, qual, dc_spec)
        return SignatureLookup(UNRESOLVED, module, qual,
                               detail="class without its own plain __init__")

    meth = _find_def(node.body, rest[1])
    if not isinstance(meth, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return SignatureLookup(UNRESOLVED, module, qual,
                               detail="no plain method %s on class %s" % (rest[1], rest[0]))
    deco = [name_of(d) for d in meth.decorator_list]
    if any(d not in _METHOD_DECORATORS for d in deco):
        return SignatureLookup(UNRESOLVED, module, qual,
                               detail="decorated; the wrapper may change the signature")
    # Access through the class yields the plain function: a call site passes
    # self explicitly and a replacement is written with self, so nothing is
    # dropped. classmethod is the exception - cls binds on access.
    drop = "classmethod" in deco
    return SignatureLookup(FOUND, module, qual,
                           ParamSpec.from_arguments(meth.args, drop_first=drop))


def spec_from_source(source, qualname):
    """ParamSpec of ``qualname`` in raw module source, or None."""
    try:
        tree = ast.parse(source.lstrip("\ufeff"))
    except (SyntaxError, ValueError):
        return None
    lk = lookup_in_tree(tree, "", qualname.split("."))
    return lk.spec if lk.status == FOUND else None


# The blocks whose bodies still bind at module scope. This is the same set
# resolve.py descends for exported names, kept in lockstep with it: a def the
# presence check can see, the signature check must be able to see too.
_DEF_BLOCKS = tuple(
    n for n in (
        ast.If, getattr(ast, "Try", None), getattr(ast, "TryStar", None),
        ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While,
    ) if n is not None
)


def _find_def(body, name):
    """Last def/class named ``name``, descending into top-level blocks."""
    found = None
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                found = node
        elif isinstance(node, _DEF_BLOCKS):
            for sub_body in ([node.body, getattr(node, "orelse", []) or []]
                             + [h.body for h in getattr(node, "handlers", []) or []]):
                found = _find_def(sub_body, name) or found
    return found


def name_of(node):
    """Trailing name of a Name or Attribute node, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


# ------------------------------------------------------------------- binding


@dataclass
class CallCheck:
    """One call site weighed against the target ref."""

    call: object
    lookup: SignatureLookup
    problems: tuple = None   # None when not statically checkable, () when it binds
    shim: bool = False

    @property
    def binds(self):
        return self.problems == ()

    @property
    def hard(self):
        """Fails here and is not explained away by a sibling branch."""
        return bool(self.problems) and not self.shim

    @property
    def first_param(self):
        return next((p for p, _ in self.problems or () if p), None)

    @property
    def detail(self):
        return "; ".join(m for _, m in self.problems or ())


def check_call_sites(sig, call_sites):
    """Bind every call site at one ref, marking the version shims.

    Shared by ``check`` and ``derive-requires`` so both judge a call the same
    way. A pack supporting several ComfyUI versions calls one arity per branch
    behind a ``hasattr`` probe, so at any given ref one branch binds and the
    others are dead code; a failing call whose sibling in the same file binds
    is a shim, not a break. Calls whose target cannot be resolved are dropped;
    a target module that will not parse is returned so the caller can count it.
    """
    checks = []
    for call in call_sites:
        lookup = sig.lookup(call.dotted)
        if lookup.status == PARSE_FAILED:
            checks.append(CallCheck(call, lookup))
            continue
        if lookup.status != FOUND:
            continue
        problems = bind_call(lookup.spec, call.nargs, call.keywords,
                             call.star_args, call.star_kwargs)
        if problems is None:
            continue
        checks.append(CallCheck(call, lookup, tuple(problems)))

    binding = {(c.call.file, c.call.dotted) for c in checks if c.binds}
    for c in checks:
        if c.problems and (c.call.file, c.call.dotted) in binding:
            c.shim = True
    return checks


def bind_call(spec, nargs, keywords, star_args=False, star_kwargs=False):
    """(param, message) pairs that make this call raise TypeError.

    Returns None when the call is not statically checkable (*args/**kwargs
    spread at the call), an empty list when it binds.
    """
    if star_args or star_kwargs:
        return None
    problems = []
    cap = len(spec.positional)
    if nargs > cap and not spec.vararg:
        problems.append((None, "takes %d positional argument(s) but %d given" % (cap, nargs)))
    filled = set(spec.positional[:nargs])
    named = set(spec.args) | set(spec.kwonly)
    for kw in keywords:
        if kw in named:
            if kw in filled:
                problems.append((kw, "got multiple values for argument '%s'" % kw))
        elif kw in spec.posonly:
            if not spec.kwarg:
                problems.append((kw, "parameter '%s' is positional-only" % kw))
        elif not spec.kwarg:
            problems.append((kw, "unexpected keyword argument '%s'" % kw))
    required = list(spec.positional[:cap - spec.defaults]) + list(spec.kwonly_required)
    provided = filled | (set(keywords) & named)
    for name in required:
        if name not in provided:
            problems.append((name, "missing required argument '%s'" % name))
    return problems


def replacement_drops(upstream, replacement):
    """Upstream parameter names the replacement cannot accept.

    None when the comparison is moot: either side unknown, or *args/**kwargs
    anywhere, because then whether the call path breaks is not statically
    decidable.
    """
    if upstream is None or replacement is None:
        return None
    if upstream.vararg or upstream.kwarg or replacement.vararg or replacement.kwarg:
        return None
    have = set(replacement.names)
    return [n for n in upstream.names if n not in have]
