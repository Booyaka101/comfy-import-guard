"""The ``check`` engine: walk custom_nodes, resolve everything, build a report.

Returns plain dicts so the CLI and the read-only HTTP route render the same data.
"""

import os

from .blame import blame_signature
from .errors import BadInputError
from .extract import FROM, MODULE, STAR, build_collision_graph, scan_pack
from .resolve import MODULE_MISSING, Resolver
from .scopes import CORE_ROOTS
from .signature import (
    FOUND,
    PARSE_FAILED,
    SignatureResolver,
    check_call_sites,
    replacement_drops,
    synthesize_badcall_shim,
    synthesize_sigdrift_shim,
)

SAFE = "SAFE"
WILL_BREAK = "WILL BREAK"
SKIPPED = "SKIPPED"
WARN = "WARN"
V3_LATEST_API = "V3_LATEST_API"

IGNORED_DIRS = {"__pycache__", ".git", ".ipynb_checkpoints"}
_TEST_DIRS = frozenset({"test", "tests", "testing"})
_V3_LATEST_DETAIL = (
    "imports comfy_api.latest directly; ComfyUI's V3 migration guide notes that "
    "comfy_api.latest receives breaking changes without warning "
    "(pin a versioned API such as comfy_api.v0_0_2 instead)"
)


def find_custom_nodes(comfy_dir):
    """Accept either a ComfyUI root or a custom_nodes directory."""
    comfy_dir = os.path.abspath(os.path.expanduser(str(comfy_dir)))
    if not os.path.isdir(comfy_dir):
        raise BadInputError(
            "No such directory: %s\n"
            "Pass --comfy-dir pointing at your ComfyUI install "
            "(the folder that contains custom_nodes)." % comfy_dir
        )
    candidate = os.path.join(comfy_dir, "custom_nodes")
    if os.path.isdir(candidate):
        return candidate
    if os.path.basename(comfy_dir.rstrip(os.sep)) == "custom_nodes":
        return comfy_dir
    raise BadInputError(
        "%s has no custom_nodes subdirectory.\n"
        "Point --comfy-dir at your ComfyUI install root, or directly at a "
        "custom_nodes folder." % comfy_dir
    )


def list_packs(custom_nodes):
    """Directories only. Loose .py files and __pycache__ are not packs."""
    out = []
    for name in sorted(os.listdir(custom_nodes)):
        path = os.path.join(custom_nodes, name)
        if not os.path.isdir(path):
            continue
        if name in IGNORED_DIRS or name.startswith("."):
            continue
        out.append((name, path))
    return out


def _is_test_file(relpath):
    """True for pack test files so dev-only ``comfy_api.latest`` imports stay quiet."""
    parts = relpath.replace("\\", "/").lower().split("/")
    if any(p in _TEST_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py")


def _is_latest_api_import(ref):
    """True when ``ref`` directly imports ``comfy_api.latest`` (not via ``v0_0_2``)."""
    if ref.kind in (FROM, MODULE, STAR):
        return (
            ref.module == "comfy_api.latest"
            or ref.module.startswith("comfy_api.latest.")
            or (ref.module == "comfy_api" and ref.symbol == "latest")
        )
    return ref.module == "comfy_api" and ref.symbol == "latest"


def count_by_root(items):
    """Count references by core root name in deterministic sorted order."""
    counts = {}
    for item in items:
        counts[item.root] = counts.get(item.root, 0) + 1
    return dict(sorted(counts.items()))


def check(repo, comfy_dir, target="origin/master", ledger=None, packs=None, signatures=True,
          log=None, roots=None):
    custom_nodes = find_custom_nodes(comfy_dir)
    entries = [(n, p) for n, p in list_packs(custom_nodes) if not packs or n in set(packs)]
    filter_misses = sorted(set(packs) - {n for n, _ in entries}) if packs else []
    if filter_misses and not entries:
        installed = [n for n, _ in list_packs(custom_nodes)]
        named = ", ".join(installed[:5])
        extra = len(installed) - 5
        raise BadInputError(
            "--pack matched no installed pack: %s\n"
            "Installed packs include: %s%s. Leave --pack out to check all of them."
            % (", ".join(filter_misses), named or "(none)",
               " (and %d more)" % extra if extra > 0 else "")
        )
    log = log or (lambda msg: None)
    resolver = Resolver(repo, target)
    sig = SignatureResolver(resolver) if signatures else None
    blame_cache = {}
    active_roots = list(CORE_ROOTS if roots is None else roots)

    report = {
        "comfy_dir": os.path.abspath(str(comfy_dir)),
        "custom_nodes": custom_nodes,
        "target": target,
        "target_sha": repo.resolve_ref(target),
        "roots": active_roots,
        "packs": [],
        "monkeypatch_collisions": {
            "targets": [],
            "edges": [],
            "packs": {},
            "colliding_targets": 0,
            "colliding_packs": 0,
        },
        "filter_misses": filter_misses,
        "totals": {"packs": len(entries), "will_break": 0, "safe": 0,
                   "warn": 0, "skipped": 0, "breaking_symbols": 0,
                   "signature_drift": 0, "v3_latest_warnings": 0,
                   "monkeypatch_collisions": 0},
    }

    pack_writes = {}
    for i, (name, path) in enumerate(entries, 1):
        writes = []
        done = check_pack(
            resolver, name, path, ledger, sig, blame_cache, roots=roots, writes_out=writes
        )
        pack_writes[done["pack"]] = writes
        report["packs"].append(done)
        log("  [%d/%d] %s  %s" % (i, len(entries), name, done["verdict"]))

    collisions = build_collision_graph(pack_writes, roots=roots)
    report["monkeypatch_collisions"] = collisions
    _attach_pack_collisions(report["packs"], collisions)

    for p in report["packs"]:
        key = {SAFE: "safe", WILL_BREAK: "will_break", WARN: "warn", SKIPPED: "skipped"}[
            p["verdict"]
        ]
        report["totals"][key] += 1
        report["totals"]["breaking_symbols"] += len(p["breaking"])
        report["totals"]["signature_drift"] += len(p["signature_drift"])
        report["totals"]["v3_latest_warnings"] += len(p["warnings"])
    report["totals"]["monkeypatch_collisions"] = collisions["colliding_targets"]
    return report


def _attach_pack_collisions(pack_reports, collisions):
    """Attach per-pack cross-pack monkeypatch collisions and upgrade SAFE -> WARN."""
    by_pack = {}
    for target in collisions["targets"]:
        all_packs = target["packs"]
        for write in target["writes"]:
            pack = write["pack"]
            others = [other for other in all_packs if other != pack]
            by_pack.setdefault(pack, []).append({
                "dotted": target["dotted"],
                "root": target["root"],
                "others": others,
                "file": write["file"],
                "line": write["line"],
                "kind": write["kind"],
                "soft": write["soft"],
                "preserves_original": write["preserves_original"],
                "hard": target["hard"],
            })

    for pack_rep in pack_reports:
        rows = by_pack.get(pack_rep["pack"], [])
        pack_rep["collisions"] = rows
        if not rows or pack_rep["verdict"] == SKIPPED:
            continue
        distinct_targets = len({r["dotted"] for r in rows})
        note_bit = "%d cross-pack monkeypatch collision(s)" % distinct_targets
        if pack_rep["verdict"] == SAFE:
            pack_rep["verdict"] = WARN
            pack_rep["note"] = note_bit
        elif pack_rep["note"]:
            pack_rep["note"] += "; " + note_bit
        else:
            pack_rep["note"] = note_bit


def check_pack(resolver, name, pack, ledger=None, sig=None, blame_cache=None, roots=None,
               writes_out=None):
    """Check one pack against the resolver's ref.

    ``pack`` is whatever ``scan_pack`` takes: a directory for ``check``, a
    ``ZipSource`` for ``crawl``.
    """
    scan = scan_pack(pack, name, roots=roots)
    if writes_out is not None:
        writes_out.extend(scan.writes)
    out = {
        "pack": scan.name,
        "path": scan.path,
        "python_files": scan.python_files,
        "references": len(scan.references),
        "references_by_root": count_by_root(scan.references),
        "local_modules": list(scan.local_modules),
        "vendored_comfy": scan.vendored_comfy,
        "unparseable": [{"file": f, "error": e} for f, e in scan.unparseable],
        "breaking": [],
        "soft": [],
        "unresolvable": [],
        "signature_drift": [],
        "warnings": [],
        "collisions": [],
        "verdict": SAFE,
        "note": "",
    }
    if scan.vendored_comfy:
        vendored = "/, ".join(scan.vendored_roots) if scan.vendored_roots else "comfy"
        out["verdict"] = SKIPPED
        out["note"] = "vendors its own %s/ package; resolved pack-locally, not checked" % vendored
        return out
    if scan.python_files == 0:
        out["verdict"] = SAFE
        out["note"] = "no Python files"
        return out

    seen_latest = set()
    for ref in scan.references:
        if not _is_test_file(ref.file) and _is_latest_api_import(ref):
            latest_key = (ref.file, ref.lineno)
            if latest_key not in seen_latest:
                seen_latest.add(latest_key)
                out["warnings"].append({
                    "module": ref.module,
                    "symbol": ref.symbol,
                    "dotted": ref.dotted,
                    "root": ref.root,
                    "file": ref.file,
                    "line": ref.lineno,
                    "kind": ref.kind,
                    "status": V3_LATEST_API,
                    "soft": ref.soft,
                    "detail": _V3_LATEST_DETAIL,
                })
        res = resolver.resolve(ref)
        row = {
            "module": res.module,
            "symbol": res.symbol,
            "dotted": "%s.%s" % (res.module, res.symbol) if res.symbol else res.module,
            "root": ref.root,
            "file": ref.file,
            "line": ref.lineno,
            "kind": ref.kind,
            "status": res.status,
            "detail": res.detail,
        }
        if res.status == "UNRESOLVABLE" or (ref.kind == STAR and res.status != MODULE_MISSING):
            out["unresolvable"].append(row)
        elif res.breaking and ref.soft:
            row["soft"] = True
            out["soft"].append(row)
        elif res.breaking:
            if ledger is not None:
                hit = ledger.lookup(res.module, res.symbol)
                if hit:
                    row["attribution"] = {
                        "removed_in_commit": hit.get("removed_in_commit"),
                        "pr": hit.get("pr"),
                        "removed_on": hit.get("removed_on"),
                        "last_good_tag": hit.get("last_good_tag"),
                        "first_bad_tag": hit.get("first_bad_tag"),
                        "source": "ledger",
                    }
            out["breaking"].append(row)

    if sig is not None:
        _check_signatures(sig, scan, out, blame_cache if blame_cache is not None else {})

    if out["breaking"]:
        out["verdict"] = WILL_BREAK
    elif (out["unresolvable"] or out["soft"] or out["unparseable"]
          or out["signature_drift"] or out["warnings"]):
        out["verdict"] = WARN
        bits = []
        if out["unresolvable"]:
            bits.append("%d unresolvable reference(s)" % len(out["unresolvable"]))
        shims = [r for r in out["soft"] if r.get("status") == "SIGNATURE_SHIM"]
        if len(out["soft"]) > len(shims):
            bits.append("%d guarded reference(s) that would fail"
                        % (len(out["soft"]) - len(shims)))
        if shims:
            bits.append("%d version-shim call(s) that do not bind here" % len(shims))
        if out["signature_drift"]:
            bits.append("%d monkeypatch(es) behind the upstream signature" % len(out["signature_drift"]))
        if out["warnings"]:
            bits.append(
                "%d direct import(s) of comfy_api.latest (receives breaking changes without warning)"
                % len(out["warnings"])
            )
        if out["unparseable"]:
            bits.append("%d file(s) this interpreter could not parse" % len(out["unparseable"]))
        out["note"] = "; ".join(bits)
    return out


def _check_signatures(sig, scan, out, blame_cache):
    """Bind every ComfyUI core call site and monkeypatch against the target ref."""
    parse_failed = set()

    def target_unparsed(lk, file, line, root):
        if lk.module in parse_failed:
            return
        parse_failed.add(lk.module)
        out["unresolvable"].append({
            "module": lk.module, "symbol": lk.qualname,
            "dotted": "%s.%s" % (lk.module, lk.qualname),
            "root": root,
            "file": file, "line": line, "kind": "call",
            "status": "TARGET_UNPARSED", "detail": lk.detail,
        })

    for chk in check_call_sites(sig, scan.call_sites):
        call, lk = chk.call, chk.lookup
        if lk.status == PARSE_FAILED:
            target_unparsed(lk, call.file, call.lineno, call.root)
            continue
        if chk.binds:
            continue
        row = {
            "module": lk.module,
            "symbol": lk.qualname,
            "dotted": "%s.%s" % (lk.module, lk.qualname),
            "root": call.root,
            "file": call.file,
            "line": call.lineno,
            "kind": "call",
            "status": "SIGNATURE",
            "detail": chk.detail,
            "upstream_params": lk.spec.render(),
        }
        if chk.shim:
            row["status"] = "SIGNATURE_SHIM"
            row["detail"] += "; another call to it in this file binds, so this "\
                             "looks like a version shim"
            out["soft"].append(row)
            continue
        if call.soft:
            row["soft"] = True
            out["soft"].append(row)
            continue
        att = _signature_attribution(sig, lk, chk.first_param, blame_cache)
        if att:
            row["attribution"] = att
        shim = synthesize_badcall_shim(
            row["dotted"],
            lk.spec,
            call,
            chk.problems,
            module=lk.module,
            attribution=att,
            roots=scan.roots,
        )
        if shim is not None and shim.verified:
            row["shim"] = shim.to_dict()
        out["breaking"].append(row)

    for patch in scan.monkeypatches:
        lk = sig.lookup(patch.dotted)
        if lk.status == PARSE_FAILED:
            target_unparsed(lk, patch.file, patch.lineno, patch.root)
            continue
        if lk.status != FOUND:
            continue
        dropped = replacement_drops(lk.spec, patch.replacement)
        if not dropped:
            continue
        row = {
            "module": lk.module,
            "symbol": lk.qualname,
            "dotted": "%s.%s" % (lk.module, lk.qualname),
            "root": patch.root,
            "file": patch.file,
            "line": patch.lineno,
            "kind": "monkeypatch",
            "status": "SIGNATURE_DRIFT",
            "missing": dropped,
            "detail": "replacement drops %s present upstream" % (
                ", ".join("'%s'" % d for d in dropped)),
            "upstream_params": lk.spec.render(),
            "soft": patch.soft,
        }
        att = _signature_attribution(sig, lk, dropped[0], blame_cache)
        if att:
            row["attribution"] = att
        shim = synthesize_sigdrift_shim(
            row["dotted"],
            lk.spec,
            patch.replacement,
            dropped,
            module=lk.module,
            attribution=att,
            roots=scan.roots,
        )
        if shim is not None and shim.verified:
            row["shim"] = shim.to_dict()
        out["signature_drift"].append(row)


def _signature_attribution(sig, lk, param, blame_cache):
    """Name the commit that moved the signature, when git can still say."""
    if not param:
        return None
    key = (lk.module, lk.qualname, param)
    if key in blame_cache:
        return blame_cache[key]
    att = None
    try:
        rep = blame_signature(sig.resolver.repo, lk.module, lk.qualname, param,
                              head=sig.ref)
        if rep.get("changed_in_commit"):
            att = {
                "param": param,
                "direction": rep["direction"],
                "changed_in_commit": rep["changed_in_commit"],
                "pr": rep.get("pr"),
                "changed_on": rep.get("changed_on"),
                "last_good_tag": rep.get("last_good_tag"),
                "first_bad_tag": rep.get("first_bad_tag"),
                "source": "git",
            }
    except Exception:
        att = None   # offline shallow clone, or history the pickaxe cannot see
    blame_cache[key] = att
    return att
