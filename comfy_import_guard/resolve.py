"""Resolve a reference against ComfyUI's source at a given ref.

A name is importable only if it is bound at module scope. That is why the
exported-name set is built from top-level ``FunctionDef`` / ``AsyncFunctionDef``
/ ``ClassDef`` / ``Assign`` / ``AnnAssign`` / ``Import*`` nodes and never from a
text search: ComfyUI #11632 deleted ``def precompute_freqs_cis`` and added a
private ``_precompute_freqs_cis`` method on the model class, so the string
is still in the file twice while the import is dead.

Explicit re-exports in ``__init__.py`` and core modules (``from .sub import x``,
``from comfy_api.latest import io`` and internal star re-exports) are followed
conservatively so V3 aliases resolve to their underlying definitions. Modules
defining ``def __getattr__`` resolve unknown attributes as ``UNRESOLVABLE``.
"""

import ast
from dataclasses import dataclass, field

from .extract import FROM, GETATTR, MODULE, STAR
from .scopes import _is_core_module, attr_parts

PRESENT = "PRESENT"
MISSING = "MISSING"
MODULE_MISSING = "MODULE_MISSING"
UNRESOLVABLE = "UNRESOLVABLE"

BREAKING = (MISSING, MODULE_MISSING)

_MAX_REEXPORT_DEPTH = 32


@dataclass
class Resolution:
    reference: object
    status: str
    module: str          # module the symbol was actually looked up in
    symbol: str
    detail: str = ""

    @property
    def breaking(self):
        return self.status in BREAKING


@dataclass
class ModuleInfo:
    """Parsed module-scope bindings, re-exports, and dynamic hooks for one file."""

    module: str
    path: str
    tree: object = None
    parse_failed: bool = False
    exports: set = field(default_factory=set)
    reexports: dict = field(default_factory=dict)
    star_imports: list = field(default_factory=list)
    has_getattr: bool = False
    all_names: object = None


class Resolver:
    """Answers "does this name exist at this ref" with a per-ref cache."""

    def __init__(self, repo, ref):
        self.repo = repo
        self.ref = ref
        self._exports = {}     # module -> set | None
        self._is_module = {}   # module -> bool
        self._info = {}        # module -> ModuleInfo | None

    # ------------------------------------------------------------- module I/O

    def module_paths(self, module):
        base = module.replace(".", "/")
        return [base + ".py", base + "/__init__.py"]

    def module_source(self, module):
        for path in self.module_paths(module):
            src = self.repo.read_file(self.ref, path)
            if src is not None:
                return src, path
        return None, None

    def module_info(self, module):
        """Cached ``ModuleInfo`` for a source-backed module, or None for dirs/missing."""
        if module not in self._info:
            self.module_exists(module)
        return self._info.get(module)

    def module_exists(self, module):
        """A module exists if it has a .py, an __init__.py, or is a plain dir."""
        if module not in self._is_module:
            src, path = self.module_source(module)
            if src is not None:
                self._is_module[module] = True
                info = analyze_module(src, module, path)
                self._info[module] = info
                self._exports.setdefault(module, info.exports)
            else:
                self._info[module] = None
                is_ns = self.repo.is_dir(self.ref, module.replace(".", "/"))
                self._is_module[module] = is_ns
                if is_ns:
                    self._exports.setdefault(module, set())
        return self._is_module[module]

    def exports(self, module):
        """Set of module-scope names at ``ref``, or None when the module is gone."""
        if module in self._exports:
            return self._exports[module]
        if not self.module_exists(module):
            self._exports[module] = None
        return self._exports.get(module)

    # -------------------------------------------------------------- resolving

    def resolve(self, ref):
        if ref.kind == MODULE:
            if self.module_exists(ref.module):
                return Resolution(ref, PRESENT, ref.module, "", "module present")
            return Resolution(ref, MODULE_MISSING, ref.module, "",
                              "module %s does not exist at %s" % (ref.module, self.ref))

        if ref.kind == STAR:
            if not self.module_exists(ref.module):
                return Resolution(ref, MODULE_MISSING, ref.module, "*",
                                  "module %s does not exist at %s" % (ref.module, self.ref))
            return Resolution(ref, UNRESOLVABLE, ref.module, "*",
                              "star import: names cannot be checked statically")

        if ref.kind == FROM:
            # `from a.b import c` names its module unambiguously - no guessing.
            if not self.module_exists(ref.module):
                return Resolution(ref, MODULE_MISSING, ref.module, ref.symbol,
                                  "module %s does not exist at %s" % (ref.module, self.ref))
            return self._resolve_chain(ref, ref.module, [ref.symbol], set())

        parts = (ref.module + "." + ref.symbol).split(".")
        # Longest module prefix wins: comfy.samplers.KSampler.SAMPLERS resolves
        # against comfy.samplers with symbol KSampler, while re-exported package
        # aliases like comfy_api.v0_0_2.io.Schema walk through the re-export.
        for i in range(len(parts) - 1, 0, -1):
            module = ".".join(parts[:i])
            if not self.module_exists(module):
                continue
            return self._resolve_chain(ref, module, parts[i:], set())

        return Resolution(ref, MODULE_MISSING, ref.module, ref.symbol,
                          "no module in %s exists at %s" % (ref.dotted, self.ref))

    def _missing(self, ref, module, symbol):
        if ref.kind == GETATTR:
            return Resolution(ref, MISSING, module, symbol,
                              "dynamic getattr target not defined at module scope")
        return Resolution(ref, MISSING, module, symbol)

    def _resolve_chain(self, ref, module, rest, seen):
        key = (module, tuple(rest))
        if key in seen or len(seen) >= _MAX_REEXPORT_DEPTH:
            return Resolution(ref, UNRESOLVABLE, module, rest[0],
                              "cyclic or deep re-export chain")
        seen = seen | {key}
        sym = rest[0]
        info = self.module_info(module)

        if info is None:
            sub = "%s.%s" % (module, sym)
            if self.module_exists(sub):
                if len(rest) == 1:
                    return Resolution(ref, PRESENT, module, sym, "resolved as submodule")
                return self._resolve_chain(ref, sub, rest[1:], seen)
            return self._missing(ref, module, sym)

        if info.parse_failed:
            return Resolution(ref, UNRESOLVABLE, module, sym,
                              "module %s could not be parsed at %s" % (module, self.ref))

        entries = info.reexports.get(sym)
        if entries:
            first_bad = None
            first_unresolvable = None
            for entry in entries:
                res = self._eval_reexport(ref, module, rest, entry, seen)
                if res.status == PRESENT:
                    return res
                if res.status == UNRESOLVABLE and first_unresolvable is None:
                    first_unresolvable = res
                elif res.breaking and first_bad is None:
                    first_bad = res
            if first_unresolvable is not None and not info.has_getattr:
                return first_unresolvable
            if first_bad is not None and not info.has_getattr:
                return first_bad

        if sym in info.exports and not entries:
            return Resolution(ref, PRESENT, module, sym)

        saw_external_star = False
        for star_mod in info.star_imports:
            if not self.module_exists(star_mod):
                saw_external_star = True
                continue
            star_info = self.module_info(star_mod)
            if star_info is None or star_info.parse_failed:
                saw_external_star = True
                continue
            if star_info.all_names is not None:
                if sym in star_info.all_names:
                    return self._resolve_chain(ref, star_mod, rest, seen)
                continue
            if not sym.startswith("_"):
                res = self._resolve_chain(ref, star_mod, rest, seen)
                if res.status == PRESENT:
                    return res

        sub = "%s.%s" % (module, sym)
        if self.module_exists(sub):
            if len(rest) == 1:
                return Resolution(ref, PRESENT, module, sym, "resolved as submodule")
            return self._resolve_chain(ref, sub, rest[1:], seen)

        if info.has_getattr or saw_external_star:
            return Resolution(ref, UNRESOLVABLE, module, sym,
                              "dynamic __getattr__ or star re-export cannot be verified statically")
        return self._missing(ref, module, sym)

    def _eval_reexport(self, ref, module, rest, entry, seen):
        sym = rest[0]
        outcome, target_mod, next_rest = follow_reexport(self, module, rest, entry)
        if outcome == "step":
            return self._resolve_chain(ref, target_mod, next_rest, seen)
        if outcome in ("terminal", "terminal_mod"):
            return Resolution(ref, PRESENT, module, sym)
        if outcome == "module_missing":
            return Resolution(ref, MODULE_MISSING, target_mod, sym,
                              "module %s does not exist at %s" % (target_mod, self.ref))
        return self._missing(ref, module, sym)


def _missing_or_external(target_mod, sym, terminal_kind, rest):
    if target_mod and _is_core_module(target_mod):
        return "module_missing", target_mod, [sym]
    return terminal_kind, target_mod, rest


def follow_reexport(resolver, module, rest, entry):
    """Advance one explicit re-export step, returning ``(kind, module, rest)``."""
    kind = entry[0]
    if kind in ("local_def", "local_value"):
        return "terminal", module, rest
    if kind == "mod":
        target_mod = entry[1]
        if resolver.module_exists(target_mod):
            if len(rest) > 1:
                return "step", target_mod, rest[1:]
            return "terminal_mod", target_mod, rest
        return _missing_or_external(target_mod, rest[0], "terminal_mod", rest)
    if kind == "from_pkg":
        base_pkg, orig = entry[1], entry[2]
        sub = "%s.%s" % (base_pkg, orig) if base_pkg else orig
        if resolver.module_exists(sub):
            if len(rest) > 1:
                return "step", sub, rest[1:]
            return "terminal_mod", sub, rest
        if base_pkg and resolver.module_exists(base_pkg):
            return "step", base_pkg, [orig] + rest[1:]
        return _missing_or_external(base_pkg or sub, orig, "terminal", rest)
    if kind == "from":
        target_mod, orig = entry[1], entry[2]
        if resolver.module_exists(target_mod):
            return "step", target_mod, [orig] + rest[1:]
        return _missing_or_external(target_mod, orig, "terminal", rest)
    if kind == "local":
        return "step", module, [entry[1]] + rest[1:]
    if kind == "attr":
        return "step", module, [entry[1]] + list(entry[2]) + rest[1:]
    return "missing", module, rest


def exported_names(source):
    """Module-scope names bound by ``source``.

    Descends into top-level ``if`` / ``try`` / ``with`` / ``for`` bodies because
    those still bind at module scope, but never into a class or function body.
    """
    return analyze_module(source).exports


def analyze_module(source, module="", path=""):
    """Extract module-scope exports, explicit re-exports, and ``__getattr__``."""
    info = ModuleInfo(module=module, path=path)
    try:
        tree = ast.parse(source.lstrip("\ufeff"))
    except (SyntaxError, ValueError):
        info.parse_failed = True
        return info
    info.tree = tree
    is_pkg = path.endswith("/__init__.py") or path == "__init__.py"
    all_state = [False, set()]  # [seen_all, static_names | None]
    _collect_body(tree.body, module, is_pkg, info, all_state, conditional=False)
    if all_state[0] and all_state[1] is not None:
        info.all_names = frozenset(all_state[1])
    return info


_BLOCKS = tuple(
    n for n in (
        ast.If, getattr(ast, "Try", None), getattr(ast, "TryStar", None),
        ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While,
    ) if n is not None
)


def _is_type_checking(test):
    return (
        (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
        or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
    )


def _resolve_relative(module_name, is_pkg, level, target_module):
    if level == 0:
        return target_module
    parts = module_name.split(".") if module_name else []
    pkg_parts = parts if is_pkg else parts[:-1]
    drop = level - 1
    if drop > len(pkg_parts):
        return None
    base = pkg_parts[:len(pkg_parts) - drop]
    if target_module:
        return ".".join(base + target_module.split(".")) if base else target_module
    return ".".join(base) if base else ""


def _record(info, name, entry, conditional):
    if conditional:
        bucket = info.reexports.setdefault(name, [])
        if entry not in bucket:
            bucket.append(entry)
    else:
        info.reexports[name] = [entry]


def _literal_str_seq(node):
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    out = []
    for el in node.elts:
        if not (isinstance(el, ast.Constant) and isinstance(el.value, str)):
            return None
        out.append(el.value)
    return out


def _value_entry(value, target_name):
    if isinstance(value, ast.Name):
        return ("local", value.id)
    if isinstance(value, ast.Attribute):
        parsed = attr_parts(value)
        if parsed is not None:
            return ("attr", parsed[0], parsed[1])
    return ("local_value", target_name)


def _collect_body(body, module, is_pkg, info, all_state, conditional):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            info.exports.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__getattr__":
                info.has_getattr = True
            _record(info, node.name, ("local_def", node.name), conditional)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _bind(target, info.exports)
                if isinstance(target, ast.Name):
                    if target.id == "__all__" and not conditional:
                        seq = _literal_str_seq(node.value)
                        all_state[0] = True
                        all_state[1] = set(seq) if seq is not None else None
                    _record(info, target.id, _value_entry(node.value, target.id), conditional)
        elif isinstance(node, ast.AnnAssign):
            _bind(node.target, info.exports)
            if isinstance(node.target, ast.Name) and node.value is not None:
                _record(info, node.target.id, _value_entry(node.value, node.target.id), conditional)
        elif isinstance(node, ast.AugAssign):
            _bind(node.target, info.exports)
            if isinstance(node.target, ast.Name) and node.target.id == "__all__" and all_state[0]:
                seq = _literal_str_seq(node.value) if isinstance(node.op, ast.Add) else None
                if seq is not None and all_state[1] is not None:
                    all_state[1].update(seq)
                else:
                    all_state[1] = None
        elif isinstance(node, ast.ImportFrom):
            target_mod = _resolve_relative(module, is_pkg, node.level, node.module)
            for a in node.names:
                if a.name == "*":
                    if target_mod and target_mod != module and target_mod not in info.star_imports:
                        info.star_imports.append(target_mod)
                else:
                    local = a.asname or a.name
                    info.exports.add(local)
                    if target_mod is not None:
                        kind = "from" if node.module else "from_pkg"
                        _record(info, local, (kind, target_mod, a.name), conditional)
        elif isinstance(node, ast.Import):
            for a in node.names:
                local = a.asname or a.name.split(".")[0]
                info.exports.add(local)
                target_mod = a.name if a.asname else a.name.split(".")[0]
                _record(info, local, ("mod", target_mod), conditional)
        elif isinstance(node, ast.If):
            if not _is_type_checking(node.test):
                _collect_body(node.body, module, is_pkg, info, all_state, True)
            _collect_body(getattr(node, "orelse", []) or [], module, is_pkg, info, all_state, True)
        elif isinstance(node, _BLOCKS):
            _collect_body(node.body, module, is_pkg, info, all_state, True)
            _collect_body(getattr(node, "orelse", []) or [], module, is_pkg, info, all_state, True)
            _collect_body(getattr(node, "finalbody", []) or [], module, is_pkg, info, all_state, True)
            for handler in getattr(node, "handlers", []) or []:
                _collect_body(handler.body, module, is_pkg, info, all_state, True)


def _bind(target, names):
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for el in target.elts:
            _bind(el, names)
