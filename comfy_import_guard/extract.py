"""Static extraction of every reference a custom-node pack makes into ComfyUI core.

Covers ``comfy.*``, ``comfy_api.*``, ``comfy_execution.*``, ``comfy_extras.*``
and top-level core modules ``folder_paths``, ``execution``, ``server``, ``nodes``.
Everything here is pure ``ast``. A text search would be wrong in both
directions: it misses aliased attribute access and it reports a name as present
when the only remaining occurrence is a private class method.
"""

import ast
import functools
import os
import zipfile
from dataclasses import dataclass, field

from .errors import BadInputError
from .scopes import (
    CORE_ROOTS,
    CORE_TOP_MODULES,
    VENDORED_CORE_ROOTS,
    ScopeIndex,
    _is_core_module,
    resolve_core_chain,
)
from .signature import ParamSpec, name_of

SKIP_DIRS = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "site-packages",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    ".egg-info",
}

# Names that, when caught, mean the author already tolerates the import failing.
SOFT_EXCEPTIONS = {
    "ImportError",
    "ModuleNotFoundError",
    "AttributeError",
    "Exception",
    "BaseException",
}

# Catching TypeError around a call is the explicit "I know the signature moved"
# idiom, so it softens a call site even though it says nothing about an import.
CALL_SOFT_EXCEPTIONS = SOFT_EXCEPTIONS | {"TypeError"}

# `try/except*` guards an import exactly like `try/except` does. TryStar only
# exists on Python 3.11+, so it joins the tuple lazily and 3.10 keeps working.
TRY_NODES = tuple(n for n in (getattr(ast, "Try", None), getattr(ast, "TryStar", None))
                  if n is not None)

# kind values
FROM = "from"          # from comfy.x import y
ATTR = "attr"          # comfy.x.y  /  alias.y
GETATTR = "getattr"     # getattr(comfy.x, "y")
STAR = "star"          # from comfy.x import *
MODULE = "module"      # import comfy.x  (no symbol touched)


@dataclass(frozen=True)
class Reference:
    module: str
    symbol: str          # "" for MODULE, "*" for STAR
    file: str
    lineno: int
    kind: str = FROM
    soft: bool = False   # guarded by try/except ImportError

    @property
    def dotted(self):
        return self.module if not self.symbol else "%s.%s" % (self.module, self.symbol)

    @property
    def root(self):
        return self.module.split(".", 1)[0]


@dataclass(frozen=True)
class CallSite:
    """A direct call into ComfyUI core: enough shape to try binding it upstream."""

    dotted: str
    file: str
    lineno: int
    nargs: int              # positional arguments at the call
    keywords: tuple         # keyword names, in order
    star_args: bool         # *xs spread at the call
    star_kwargs: bool       # **kw spread at the call
    soft: bool = False

    @property
    def root(self):
        return self.dotted.split(".", 1)[0]


@dataclass(frozen=True)
class Monkeypatch:
    """An assignment that replaces a ComfyUI core callable with a local function."""

    dotted: str             # the core target being replaced
    file: str
    lineno: int
    replacement: ParamSpec  # the replacement's own parameter list
    soft: bool = False

    @property
    def root(self):
        return self.dotted.split(".", 1)[0]


@dataclass(frozen=True)
class PatchWrite:
    """Any static write or monkeypatch targeting a ComfyUI core attribute."""

    dotted: str
    file: str
    lineno: int
    kind: str = "assign"    # assign | annassign | augassign | setattr
    soft: bool = False
    preserves_original: bool = False
    has_signature: bool = False

    @property
    def root(self):
        return self.dotted.split(".", 1)[0]


@dataclass
class PackScan:
    name: str
    path: str
    references: list = field(default_factory=list)
    call_sites: list = field(default_factory=list)
    monkeypatches: list = field(default_factory=list)
    writes: list = field(default_factory=list)
    unparseable: list = field(default_factory=list)   # (relpath, message)
    vendored_comfy: bool = False
    vendored_roots: tuple = ()
    local_modules: tuple = ()
    roots: tuple = CORE_ROOTS
    python_files: int = 0


def skipped_dir(name):
    """A directory component no pack source descends into."""
    return name in SKIP_DIRS or name.endswith(".egg-info") or name.startswith(".")


def iter_python_files(root):
    """Yield .py files under ``root``, skipping caches, vendored trees and venvs."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not skipped_dir(d)]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def _dir_has_module(pack_dir, name):
    """True when ``pack_dir`` defines a top-level ``name.py`` or ``name/`` Python tree."""
    if os.path.isfile(os.path.join(pack_dir, name + ".py")):
        return True
    sub = os.path.join(pack_dir, name)
    if not os.path.isdir(sub):
        return False
    if os.path.exists(os.path.join(sub, "__init__.py")):
        return True
    return any(True for _ in iter_python_files(sub))


def has_vendored_comfy(pack_dir):
    """A pack shipping its own ``comfy/`` or ``comfy_api/`` resolves pack-locally."""
    return any(_dir_has_module(pack_dir, root) for root in VENDORED_CORE_ROOTS)


class PackSource:
    """Where ``scan_pack`` gets one pack's Python files.

    Two of these exist: a directory, which is what ``check`` walks under
    ``custom_nodes``, and a registry ``node.zip``, which is what ``crawl``
    downloads. They differ in traversal only. Decoding, parsing, the counts and
    every verdict downstream stay in ``scan_pack``, so a crawled pack and an
    installed one produce the same ``PackScan``.
    """

    def __init__(self, name, path):
        self.name = name
        self.path = path

    def iter_sources(self):
        """Yield ``(posix relpath, read)``; ``read()`` gives bytes or raises OSError."""
        raise NotImplementedError

    def vendored_core(self):
        """Tuple of vendored core root names shipped inside this pack."""
        return ()

    def local_modules(self):
        """Tuple of top-level module names shadowed by pack-local files/packages."""
        return ()

    def has_vendored_comfy(self):
        return bool(self.vendored_core())

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class DirectorySource(PackSource):
    """A pack unpacked on disk, as ComfyUI itself loads it."""

    def __init__(self, pack_dir, name=None):
        pack_dir = os.path.abspath(os.path.expanduser(str(pack_dir)))
        if not os.path.isdir(pack_dir):
            raise BadInputError(
                "No such custom-node pack directory: %s\n"
                "Pass the folder that holds the pack's __init__.py." % pack_dir
            )
        super().__init__(name or os.path.basename(pack_dir.rstrip(os.sep)), pack_dir)

    def iter_sources(self):
        for path in iter_python_files(self.path):
            rel = os.path.relpath(path, self.path).replace(os.sep, "/")
            yield rel, functools.partial(_read_bytes, path)

    def vendored_core(self):
        return tuple(r for r in VENDORED_CORE_ROOTS if _dir_has_module(self.path, r))

    def local_modules(self):
        return tuple(m for m in CORE_TOP_MODULES if _dir_has_module(self.path, m))


def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


# A hand-written .py never gets near this. Past it the member is generated data
# or a decompression bomb, and either way ast.parse cannot repay the memory.
MAX_MEMBER_BYTES = 4 * 1024 * 1024


def is_pack_python(name):
    """Whether a zip member is a .py the directory walker would also have read."""
    if not name.endswith(".py"):
        return False
    parts = name.split("/")
    if "" in parts or "." in parts or ".." in parts or ":" in parts[0]:
        return False
    return not any(skipped_dir(p) for p in parts[:-1])


class ZipSource(PackSource):
    """A registry ``node.zip``, read in place.

    Members are decompressed one at a time into memory and never written out.
    A whole-registry crawl touches thousands of packs, and nothing downstream
    of ``scan_pack`` needs the files on disk.
    """

    def __init__(self, zip_path, name=None, max_member_bytes=MAX_MEMBER_BYTES):
        zip_path = os.path.abspath(os.path.expanduser(str(zip_path)))
        try:
            self._zip = zipfile.ZipFile(zip_path)
        except FileNotFoundError:
            raise BadInputError("No such pack archive: %s" % zip_path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise BadInputError("%s is not a readable zip archive: %s" % (zip_path, exc))
        super().__init__(name or os.path.basename(zip_path), zip_path)
        self.max_member_bytes = max_member_bytes
        self._members = {}
        for info in self._zip.infolist():
            rel = info.filename.replace("\\", "/")
            if is_pack_python(rel):
                self._members[rel] = info

    def iter_sources(self):
        for rel in sorted(self._members):
            yield rel, functools.partial(self._read_member, rel)

    def _zip_has_module(self, name):
        return name + ".py" in self._members or any(
            rel.startswith(name + "/") for rel in self._members
        )

    def vendored_core(self):
        return tuple(r for r in VENDORED_CORE_ROOTS if self._zip_has_module(r))

    def local_modules(self):
        return tuple(m for m in CORE_TOP_MODULES if self._zip_has_module(m))

    def close(self):
        self._zip.close()

    def _read_member(self, rel):
        info = self._members[rel]
        if info.file_size > self.max_member_bytes:
            raise OSError("%.1f MB uncompressed, over the %.0f MB per-file cap"
                          % (info.file_size / 1e6, self.max_member_bytes / 1e6))
        try:
            return self._zip.read(info)
        except (zipfile.BadZipFile, RuntimeError, EOFError, ValueError) as exc:
            # RuntimeError is what zipfile raises for an encrypted member.
            raise OSError("corrupt or unreadable zip member: %s" % exc)


def scan_pack(pack, name=None, roots=None):
    """Extract every ComfyUI core reference in one custom-node pack.

    ``pack`` is a directory path, or a ``PackSource`` when the caller holds the
    pack in another shape. ``name`` is ignored for a source, which names itself.
    """
    source = pack if isinstance(pack, PackSource) else DirectorySource(pack, name)
    requested_roots = CORE_ROOTS if roots is None else tuple(roots)
    scan = PackScan(name=source.name, path=source.path, roots=requested_roots)
    vendored = tuple(r for r in source.vendored_core() if r in requested_roots)
    if not vendored and roots is None and source.has_vendored_comfy():
        vendored = ("comfy",)
    if vendored:
        scan.vendored_comfy = True
        scan.vendored_roots = vendored
        return scan
    local_mods = tuple(m for m in source.local_modules() if m in requested_roots)
    effective_roots = tuple(r for r in requested_roots if r not in local_mods)
    scan.local_modules = local_mods
    scan.roots = effective_roots
    for rel, read in source.iter_sources():
        scan.python_files += 1
        try:
            source_bytes = read()
        except OSError as exc:
            scan.unparseable.append((rel, "unreadable: %s" % exc))
            continue
        try:
            tree = ast.parse(source_bytes, filename=rel)
        except SyntaxError as exc:
            scan.unparseable.append((rel, "SyntaxError line %s: %s" % (exc.lineno, exc.msg)))
            continue
        except ValueError as exc:  # null bytes, absurd nesting
            scan.unparseable.append((rel, str(exc)))
            continue
        scan.references.extend(extract_references(tree, rel, roots=effective_roots))
        calls, patches, writes = _extract_calls_and_writes(tree, rel, roots=effective_roots)
        scan.call_sites.extend(calls)
        scan.monkeypatches.extend(patches)
        scan.writes.extend(writes)
    scan.references = _dedupe(scan.references)
    scan.writes = _dedupe_writes(scan.writes)
    return scan


def extract_references(tree, filename, roots=CORE_ROOTS):
    """All ComfyUI core references in one parsed module."""
    soft = _soft_line_ranges(tree)
    scopes = ScopeIndex(tree, roots=roots)
    refs = []
    refs.extend(_import_refs(tree, filename, soft, roots=roots))
    refs.extend(_attribute_refs(tree, filename, scopes, soft, roots=roots))
    return refs


def extract_calls(tree, filename, roots=CORE_ROOTS):
    """Call sites into ComfyUI core and monkeypatches over it in one module.

    Kept apart from ``extract_references``: a call site needs the argument
    shape and a monkeypatch needs the replacement's parameter list, neither of
    which fits the Reference model.
    """
    calls, patches, _writes = _extract_calls_and_writes(tree, filename, roots=roots)
    return calls, patches


def extract_writes(tree, filename, roots=CORE_ROOTS):
    """All static writes/monkeypatches targeting ComfyUI core attributes."""
    _calls, _patches, writes = _extract_calls_and_writes(tree, filename, roots=roots)
    return _dedupe_writes(writes)


def _record_writes(node, scopes, defs, filename, soft, roots, patches, writes):
    node_soft = _is_soft(node.lineno, soft)
    saved = scopes.saved_targets(node, roots=roots)
    for dotted, kind, value_node in scopes.write_targets(node, roots=roots):
        spec = (
            _replacement_spec(value_node, defs)
            if kind in ("assign", "setattr") and value_node is not None
            else None
        )
        if spec is not None:
            patches.append(Monkeypatch(dotted, filename, node.lineno, spec, node_soft))
        writes.append(PatchWrite(
            dotted=dotted,
            file=filename,
            lineno=node.lineno,
            kind=kind,
            soft=node_soft,
            preserves_original=dotted in saved,
            has_signature=spec is not None,
        ))


def _extract_calls_and_writes(tree, filename, roots=CORE_ROOTS):
    soft = _soft_line_ranges(tree, CALL_SOFT_EXCEPTIONS)
    scopes = ScopeIndex(tree, roots=roots)
    calls = []
    patches = []
    writes = []
    for node in ast.walk(tree):
        if node not in scopes.by_node:
            continue
        aliases, defs = scopes.maps(node)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            _record_writes(node, scopes, defs, filename, soft, roots, patches, writes)
        elif isinstance(node, ast.Call):
            if _is_getattr(node) and scopes.is_builtin(node, "getattr"):
                continue
            if _is_setattr(node) and scopes.is_builtin(node, "setattr"):
                _record_writes(node, scopes, defs, filename, soft, roots, patches, writes)
                continue
            dotted = resolve_core_chain(node.func, aliases, roots=roots)
            if not dotted or len(dotted.split(".")) < 2:
                continue
            calls.append(CallSite(
                dotted, filename, node.lineno,
                nargs=sum(1 for a in node.args if not isinstance(a, ast.Starred)),
                keywords=tuple(k.arg for k in node.keywords if k.arg is not None),
                star_args=any(isinstance(a, ast.Starred) for a in node.args),
                star_kwargs=any(k.arg is None for k in node.keywords),
                soft=_is_soft(node.lineno, soft),
            ))
    return calls, patches, writes


def build_collision_graph(pack_writes, roots=None):
    """Build a cross-pack monkeypatch collision graph over tracked core targets.

    ``pack_writes`` maps ``pack_name -> iterable[PatchWrite]`` (or an iterable
    of ``PackScan`` objects). Only targets written by two or more distinct packs
    are reported as collisions.
    """
    if isinstance(pack_writes, dict):
        items = pack_writes.items()
    else:
        items = ((scan.name, scan.writes) for scan in pack_writes)

    allowed_roots = None if roots is None else set(roots)
    by_target = {}
    for pack_name, writes in items:
        for w in writes:
            if allowed_roots is not None and w.root not in allowed_roots:
                continue
            by_target.setdefault(w.dotted, []).append((pack_name, w))

    targets = []
    pair_targets = {}
    packs_map = {}

    for dotted in sorted(by_target):
        entries = by_target[dotted]
        distinct_packs = sorted({pack_name for pack_name, _ in entries})
        if len(distinct_packs) < 2:
            continue
        hard_packs = {pack_name for pack_name, w in entries if not w.soft}
        sorted_entries = sorted(
            entries,
            key=lambda item: (item[0], item[1].file, item[1].lineno, item[1].kind),
        )
        targets.append({
            "dotted": dotted,
            "root": dotted.split(".", 1)[0],
            "packs": distinct_packs,
            "pack_count": len(distinct_packs),
            "hard": len(hard_packs) >= 2,
            "writes": [
                {
                    "pack": pack_name,
                    "file": w.file,
                    "line": w.lineno,
                    "kind": w.kind,
                    "soft": w.soft,
                    "preserves_original": w.preserves_original,
                    "has_signature": w.has_signature,
                }
                for pack_name, w in sorted_entries
            ],
        })
        for pack_name in distinct_packs:
            packs_map.setdefault(pack_name, []).append(dotted)
        for i, pack_a in enumerate(distinct_packs):
            for pack_b in distinct_packs[i + 1:]:
                pair_targets.setdefault((pack_a, pack_b), []).append(dotted)

    edges = [
        {
            "source": pair[0],
            "target": pair[1],
            "targets": sorted(shared),
            "weight": len(shared),
        }
        for pair, shared in sorted(pair_targets.items())
    ]
    packs_sorted = {pack: sorted(tlist) for pack, tlist in sorted(packs_map.items())}
    return {
        "targets": targets,
        "edges": edges,
        "packs": packs_sorted,
        "colliding_targets": len(targets),
        "colliding_packs": len(packs_sorted),
    }


# ------------------------------------------------------------------ internals


def _is_soft(lineno, soft_ranges):
    return any(lo <= lineno <= hi for lo, hi in soft_ranges)


def _soft_line_ranges(tree, exceptions=SOFT_EXCEPTIONS):
    """Line spans of try-bodies whose handlers swallow the relevant failure."""
    ranges = []
    for node in ast.walk(tree):
        if not isinstance(node, TRY_NODES):
            continue
        if not any(_handler_is_soft(h, exceptions) for h in node.handlers):
            continue
        for stmt in node.body:
            lo = stmt.lineno
            hi = getattr(stmt, "end_lineno", None) or lo
            ranges.append((lo, hi))
    return ranges


def _handler_is_soft(handler, exceptions=SOFT_EXCEPTIONS):
    t = handler.type
    if t is None:
        return True
    names = []
    if isinstance(t, ast.Tuple):
        names = [name_of(e) for e in t.elts]
    else:
        names = [name_of(t)]
    return any(n in exceptions for n in names if n)


def _import_refs(tree, filename, soft, roots=CORE_ROOTS):
    refs = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level or not node.module or not _is_core_module(node.module, roots):
                continue
            s = _is_soft(node.lineno, soft)
            for a in node.names:
                if a.name == "*":
                    refs.append(Reference(node.module, "*", filename, node.lineno, STAR, s))
                else:
                    refs.append(Reference(node.module, a.name, filename, node.lineno, FROM, s))
        elif isinstance(node, ast.Import):
            s = _is_soft(node.lineno, soft)
            for a in node.names:
                if _is_core_module(a.name, roots):
                    refs.append(Reference(a.name, "", filename, node.lineno, MODULE, s))
    return refs


def _attribute_refs(tree, filename, scopes, soft, roots=CORE_ROOTS):
    """Outermost attribute chains rooted at a core alias, plus getattr()."""
    inner = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            inner.add(id(node.value))

    refs = []
    for node in ast.walk(tree):
        if node not in scopes.by_node:
            continue
        aliases, _ = scopes.maps(node)
        if (isinstance(node, ast.Call) and _is_getattr(node) and
                scopes.is_builtin(node, "getattr") and len(node.args) >= 2):
            dotted = resolve_core_chain(node.args[0], aliases, roots=roots)
            target = node.args[1]
            if dotted and isinstance(target, ast.Constant) and isinstance(target.value, str):
                refs.append(
                    Reference(dotted, target.value, filename, node.lineno, GETATTR,
                              _is_soft(node.lineno, soft))
                )
            continue
        if not isinstance(node, ast.Attribute) or id(node) in inner:
            continue
        dotted = resolve_core_chain(node, aliases, roots=roots)
        if not dotted:
            continue
        parts = dotted.split(".")
        if len(parts) < 2:
            continue
        refs.append(
            Reference(".".join(parts[:-1]), parts[-1], filename, node.lineno, ATTR,
                      _is_soft(node.lineno, soft))
        )
    return refs


def _is_getattr(call):
    return isinstance(call.func, ast.Name) and call.func.id == "getattr"


def _is_setattr(call):
    return isinstance(call.func, ast.Name) and call.func.id == "setattr"


def _replacement_spec(value, defs):
    """Parameter spec of the replacement expression, or None when unknowable.

    A lambda carries its own arguments; a bare name must be a plain FunctionDef
    in the same file. functools.partial, decorated defs and anything imported
    stay None - the brief for all of them is silence, not a guess.
    """
    if isinstance(value, ast.Lambda):
        return ParamSpec.from_arguments(value.args)
    if isinstance(value, ast.Name):
        return defs.get(value.id)
    return None


def _dedupe(refs):
    seen = set()
    out = []
    for r in sorted(refs, key=lambda r: (r.file, r.lineno, r.module, r.symbol)):
        key = (r.module, r.symbol, r.file, r.lineno, r.kind)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _dedupe_writes(writes):
    seen = set()
    out = []
    for w in sorted(writes, key=lambda w: (w.file, w.lineno, w.dotted, w.kind)):
        key = (w.dotted, w.file, w.lineno, w.kind)
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
    return out
