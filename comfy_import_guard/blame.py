"""Attribute a missing ComfyUI core symbol to the commit and PR that removed it."""

import re

from .errors import BadInputError
from .extract import ATTR, CallSite, Reference
from .resolve import Resolver, exported_names
from .scopes import CORE_ROOTS, _is_core_module
from .signature import (
    FOUND,
    SignatureResolver,
    bind_call,
    replacement_drops,
    spec_from_source,
    synthesize_badcall_shim,
    synthesize_sigdrift_shim,
)
from .version import sort_tags

PR_RE = re.compile(r"\(#(\d+)\)\s*$")


def split_dotted(repo, dotted, ref="origin/master"):
    """Split ``<core>.a.b.Symbol`` into (module, symbol) using the real tree.

    Tries the longest module prefix that exists at ``ref`` (following
    package re-exports when the dotted path crosses an alias such as
    ``comfy_api.v0_0_2.io.Schema``); falls back to the longest prefix that has
    ever existed, because the whole point of ``blame`` is that things get
    deleted.
    """
    if not _is_core_module(dotted):
        raise BadInputError(
            "Expected a dotted path into ComfyUI core (%s), e.g. "
            "comfy.ldm.minimax.model.time_shift_slope or server.PromptServer (got %r)."
            % (", ".join(CORE_ROOTS), dotted)
        )
    parts = dotted.split(".")
    if len(parts) < 2:
        raise BadInputError("%r has no symbol part." % dotted)

    resolver = Resolver(repo, ref)
    if len(parts) > 2:
        res = resolver.resolve(Reference(".".join(parts[:-1]), parts[-1], "<blame>", 1, ATTR))
        if res.module and resolver.module_source(res.module)[0] is not None and res.symbol:
            return res.module, res.symbol, resolver

    for i in range(len(parts) - 1, 0, -1):
        # A bare directory is not blameable; require a real .py to attribute to.
        if resolver.module_source(".".join(parts[:i]))[0] is not None:
            return ".".join(parts[:i]), parts[i], resolver

    for i in range(len(parts) - 1, 0, -1):
        module = ".".join(parts[:i])
        for path in resolver.module_paths(module):
            proc = repo._git(["log", "--all", "-1", "--format=%H", "--", path], check=False)
            if proc.stdout.strip():
                return module, parts[i], resolver

    raise BadInputError(
        "No module in %r has ever existed in ComfyUI. Check the spelling; the "
        "path must be a real module such as comfy.ldm.lightricks.model." % dotted
    )


def split_signature_target(repo, dotted, ref="origin/master"):
    """Split ``<core>.a.b.Class.method`` into (module, qualname) using the tree.

    Unlike ``split_dotted`` this keeps every part after the module, because a
    signature lookup needs ``Class.method``, not just ``Class``.
    """
    if not _is_core_module(dotted):
        raise BadInputError(
            "Expected a dotted path into ComfyUI core (%s), e.g. "
            "comfy.lora.calculate_weight or folder_paths.get_filename_list (got %r)."
            % (", ".join(CORE_ROOTS), dotted)
        )
    parts = dotted.split(".")
    resolver = Resolver(repo, ref)
    lk = SignatureResolver(resolver).lookup(dotted)
    if lk.status == FOUND and lk.module and lk.qualname:
        return lk.module, lk.qualname
    for i in range(len(parts) - 1, 0, -1):
        if resolver.module_source(".".join(parts[:i]))[0] is not None:
            return ".".join(parts[:i]), ".".join(parts[i:])
    raise BadInputError(
        "No module in %r has source at %s. --param needs a symbol that still "
        "exists; for a removed symbol use plain blame." % (dotted, ref)
    )


def module_path_at(repo, module, ref):
    """Repo path of ``module`` at ``ref``, preferring whichever form exists."""
    base = module.replace(".", "/")
    for path in (base + ".py", base + "/__init__.py"):
        if repo.read_file(ref, path) is not None:
            return path
    for path in (base + ".py", base + "/__init__.py"):
        proc = repo._git(["log", "--all", "-1", "--format=%H", "--", path], check=False)
        if proc.stdout.strip():
            return path
    return base + ".py"


def _defined_at(repo, ref, path, symbol):
    src = repo.read_file(ref, path)
    if src is None:
        return False
    return symbol in exported_names(src)


def ledger_hit(ledger, dotted):
    """Find a ledger row for any module/symbol split of ``dotted``. No git."""
    if ledger is None:
        return None
    parts = dotted.split(".")
    for i in range(len(parts) - 1, 0, -1):
        hit = ledger.lookup(".".join(parts[:i]), parts[i])
        if hit and hit.get("removed_in_commit"):
            return hit
    return None


def blame_symbol(repo, dotted, ledger=None, use_ledger=True, head="origin/master"):
    """Return a report dict describing when and by whom a symbol vanished.

    The ledger is consulted first and answers without touching git at all, so
    ``blame`` still works on a machine with no clone and no network.
    """
    if use_ledger:
        cached = ledger_hit(ledger, dotted)
        if cached:
            out = dict(cached)
            out.update({
                "dotted": "%s.%s" % (cached["module"], cached["symbol"]),
                "source": "ledger",
                "present_at_head": False,
            })
            return out

    module, symbol, _ = split_dotted(repo, dotted, head)
    path = module_path_at(repo, module, head)
    present_now = _defined_at(repo, head, path, symbol)
    commits = repo.pickaxe(symbol, path)

    removal = None
    introduction = None
    for c in commits:  # newest first
        try:
            in_commit = _defined_at(repo, c["sha"], path, symbol)
            in_parent = _defined_at(repo, c["sha"] + "^", path, symbol)
        except Exception:
            continue
        if in_parent and not in_commit and removal is None:
            removal = c
        if in_commit and not in_parent:
            introduction = c  # keeps walking; ends on the oldest introduction

    report = {
        "dotted": "%s.%s" % (module, symbol),
        "module": module,
        "symbol": symbol,
        "module_path": path,
        "source": "git",
        "present_at_head": present_now,
        "head": head,
        "candidates": len(commits),
        "introduced_in_commit": introduction["sha"] if introduction else None,
        "introduced_on": introduction["date"] if introduction else None,
        "introduced_subject": introduction["subject"] if introduction else None,
        "removed_in_commit": None,
        "pr": None,
        "subject": None,
        "removed_on": None,
        "last_good_tag": None,
        "first_bad_tag": None,
        "packs": [],
    }

    if removal is None:
        report["note"] = (
            "still defined at %s" % head if present_now
            else "never defined at module scope in %s" % path
        )
        return report

    report["removed_in_commit"] = removal["sha"]
    report["subject"] = removal["subject"]
    report["removed_on"] = removal["date"]
    m = PR_RE.search(removal["subject"])
    if m:
        report["pr"] = int(m.group(1))

    last_good, first_bad = _tag_boundary(
        repo, removal["sha"], lambda t: _defined_at(repo, t, path, symbol))
    report["last_good_tag"] = last_good
    report["first_bad_tag"] = first_bad
    if first_bad is None:
        report["note"] = "removal is not in any release tag yet"

    return report


def _tag_boundary(repo, sha, good_at):
    """(last_good_tag, first_bad_tag) for the release boundary around ``sha``.

    ``good_at(tag)`` says whether a tag is on the good side of the change.
    When ``sha`` is not in any tag yet there is no first bad, but the last
    good tag is still found by walking every release.
    """
    tags = sort_tags(repo.all_tags())
    containing = set(repo.tags_containing(sha))
    bad = [t for t in tags if t in containing]
    first_bad = bad[0] if bad else None
    search = tags[:tags.index(bad[0])] if bad else tags
    for t in reversed(search):
        if good_at(t):
            return t, first_bad
    return None, first_bad


def blame_signature(repo, module, qualname, param, head="origin/master"):
    """Commit where the signature of ``module.qualname`` gained or lost ``param``.

    Same machinery as ``blame_symbol``: a word-anchored pickaxe over the
    module's history, presence probed at each candidate and its parent. Here
    presence means "is a parameter of that def", not "is bound at module
    scope", so the commit found is the one that moved the signature.
    """
    path = module_path_at(repo, module, head)
    commits = repo.pickaxe(param, path)

    event = None
    direction = None
    for c in commits:  # newest first
        try:
            now = _param_at(repo, c["sha"], path, qualname, param)
            before = _param_at(repo, c["sha"] + "^", path, qualname, param)
        except Exception:
            continue
        if now != before:
            event = c
            direction = "added" if now else "removed"
            break

    report = {
        "module": module,
        "qualname": qualname,
        "param": param,
        "module_path": path,
        "head": head,
        "candidates": len(commits),
        "changed_in_commit": None,
        "direction": None,
        "pr": None,
        "subject": None,
        "changed_on": None,
        "last_good_tag": None,
        "first_bad_tag": None,
        "before_params": None,
        "after_params": None,
        "shim": None,
    }
    if event is None:
        return report

    report["changed_in_commit"] = event["sha"]
    report["direction"] = direction
    report["subject"] = event["subject"]
    report["changed_on"] = event["date"]
    m = PR_RE.search(event["subject"])
    if m:
        report["pr"] = int(m.group(1))

    last_good, first_bad = _tag_boundary(
        repo, event["sha"],
        lambda t: _param_at(repo, t, path, qualname, param) != (direction == "added"))
    report["last_good_tag"] = last_good
    report["first_bad_tag"] = first_bad

    before_spec = _spec_at(repo, event["sha"] + "^", path, qualname)
    after_spec = _spec_at(repo, event["sha"], path, qualname)
    head_spec = _spec_at(repo, head, path, qualname)
    report["before_params"] = before_spec.render() if before_spec else None
    report["after_params"] = after_spec.render() if after_spec else None
    shim = _shim_from_blame_specs(
        module, qualname, param, direction, before_spec, head_spec or after_spec, report
    )
    if shim is not None and shim.verified:
        report["shim"] = shim.to_dict()
    return report


def _spec_at(repo, ref, path, qualname):
    src = repo.read_file(ref, path)
    if src is None:
        return None
    return spec_from_source(src, qualname)


def _param_at(repo, ref, path, qualname, param):
    spec = _spec_at(repo, ref, path, qualname)
    return spec is not None and param in spec.names


def _blame_attribution(report):
    return {
        "param": report.get("param"),
        "direction": report.get("direction"),
        "changed_in_commit": report.get("changed_in_commit"),
        "pr": report.get("pr"),
        "changed_on": report.get("changed_on"),
        "last_good_tag": report.get("last_good_tag"),
        "first_bad_tag": report.get("first_bad_tag"),
        "source": "git",
    }


def _shim_from_blame_specs(module, qualname, param, direction, before_spec, target_spec, report,
                           kind="auto"):
    """Synthesize and verify a minimal compatibility shim from a proven git signature diff."""
    if before_spec is None or target_spec is None:
        return None
    dotted = "%s.%s" % (module, qualname)
    att = _blame_attribution(report)

    if direction == "added":
        if kind in ("auto", "SIGDRIFT"):
            dropped = replacement_drops(target_spec, before_spec)
            if dropped:
                return synthesize_sigdrift_shim(
                    dotted, target_spec, before_spec, dropped, module=module, attribution=att
                )
        if kind in ("auto", "BADCALL"):
            req_pos = len(before_spec.positional) - before_spec.defaults
            call = CallSite(
                dotted=dotted,
                file="<blame>",
                lineno=1,
                nargs=req_pos,
                keywords=tuple(before_spec.kwonly_required),
                star_args=False,
                star_kwargs=False,
            )
            problems = bind_call(target_spec, call.nargs, call.keywords)
            if problems:
                return synthesize_badcall_shim(
                    dotted, target_spec, call, problems, module=module, attribution=att
                )
        return None

    if direction == "removed" and kind in ("auto", "BADCALL"):
        req_pos = len(target_spec.positional) - target_spec.defaults
        keywords = list(target_spec.kwonly_required)
        if param in before_spec.posonly:
            nargs = max(req_pos, len(target_spec.positional) + 1)
        else:
            nargs = req_pos
            if param not in keywords:
                keywords.append(param)
        call = CallSite(
            dotted=dotted,
            file="<blame>",
            lineno=1,
            nargs=nargs,
            keywords=tuple(keywords),
            star_args=False,
            star_kwargs=False,
        )
        problems = bind_call(target_spec, call.nargs, call.keywords)
        if problems:
            return synthesize_badcall_shim(
                dotted, target_spec, call, problems, module=module, attribution=att
            )
    return None


def synthesize_blame_shim(repo, module, qualname, param, head="origin/master", kind="auto"):
    """Blame a parameter diff and return a verified CompatibilityShim, or None."""
    rep = blame_signature(repo, module, qualname, param, head=head)
    if not rep.get("changed_in_commit"):
        return None
    path = rep["module_path"]
    before_spec = _spec_at(repo, rep["changed_in_commit"] + "^", path, qualname)
    after_spec = _spec_at(repo, rep["changed_in_commit"], path, qualname)
    head_spec = _spec_at(repo, head, path, qualname)
    return _shim_from_blame_specs(
        module, qualname, param, rep["direction"], before_spec, head_spec or after_spec, rep,
        kind=kind,
    )


def record(ledger, report, packs=()):
    """Persist a git-derived blame result into the ledger."""
    if not report.get("removed_in_commit"):
        return None
    return ledger.upsert({
        "symbol": report["symbol"],
        "module": report["module"],
        "removed_in_commit": report["removed_in_commit"],
        "pr": report.get("pr"),
        "removed_on": report.get("removed_on"),
        "subject": report.get("subject"),
        "last_good_tag": report.get("last_good_tag"),
        "first_bad_tag": report.get("first_bad_tag"),
        "packs": list(packs) + list(report.get("packs") or []),
    })
