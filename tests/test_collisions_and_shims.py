"""Cross-pack monkeypatch collision graph and verified compatibility shim synthesis."""

import ast
import importlib.util
import json
import sys
import types

from comfy_import_guard.blame import blame_signature, synthesize_blame_shim
from comfy_import_guard.cli import main
from comfy_import_guard.extract import (
    CallSite,
    build_collision_graph,
    extract_writes,
    scan_pack,
)
from comfy_import_guard.ledger import Ledger
from comfy_import_guard.report import WARN, WILL_BREAK, check
from comfy_import_guard.signature import (
    spec_from_source,
    synthesize_badcall_shim,
    synthesize_sigdrift_shim,
    verify_shim,
)


class _StubRepo:
    def __init__(self, files, commits=None, tags=None):
        self.files = files
        self._commits = commits or {}
        self._tags = tags or []

    def resolve_ref(self, ref):
        return "a" * 40

    def read_file(self, ref, path):
        if (ref, path) in self._commits:
            return self._commits[(ref, path)]
        return self.files.get(path)

    def is_dir(self, ref, path):
        return any(k.startswith(path + "/") for k in self.files)

    def pickaxe(self, word, path):
        return list(self._commits.get(("__pickaxe__", path), []))

    def all_tags(self):
        return list(self._tags)

    def tags_containing(self, sha):
        return list(self._commits.get(("__tags_containing__", sha), []))


def _make_pack(root, name, files):
    pack_dir = root / "custom_nodes" / name
    pack_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = pack_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return pack_dir


def _load_shim(tmp_path, code, module_tree, name="synthesized_shim"):
    """Load a verified shim module against an in-memory stub module tree."""
    shim_path = tmp_path / f"{name}.py"
    shim_path.write_text(code, encoding="utf-8")

    saved = {}
    for mod_name, mod_obj in module_tree.items():
        saved[mod_name] = sys.modules.get(mod_name)
        sys.modules[mod_name] = mod_obj
    try:
        spec = importlib.util.spec_from_file_location(name, shim_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return vars(module)
    finally:
        for mod_name, prev in saved.items():
            if prev is None:
                sys.modules.pop(mod_name, None)
            else:
                sys.modules[mod_name] = prev


# ------------------------------------------------ cross-pack collision graph


def test_extract_writes_captures_non_signature_and_aliased_patches():
    src = (
        "import functools\n"
        "import comfy.lora as lora_api\n"
        "from comfy.ldm.wan.model import WanAttentionBlock\n"
        "from elsewhere import imported_fn\n"
        "\n"
        "orig = lora_api.calculate_weight\n"
        "lora_api.calculate_weight = functools.partial(imported_fn, x=1)\n"
        "setattr(WanAttentionBlock, 'forward', imported_fn)\n"
        "lora_api.flag: bool = True\n"
    )
    writes = extract_writes(ast.parse(src), "patch.py")
    by_target = {w.dotted: w for w in writes}
    assert set(by_target) == {
        "comfy.lora.calculate_weight",
        "comfy.ldm.wan.model.WanAttentionBlock.forward",
        "comfy.lora.flag",
    }
    assert by_target["comfy.lora.calculate_weight"].kind == "assign"
    assert by_target["comfy.lora.calculate_weight"].preserves_original is True
    assert by_target["comfy.lora.calculate_weight"].has_signature is False
    assert by_target["comfy.ldm.wan.model.WanAttentionBlock.forward"].kind == "setattr"
    assert by_target["comfy.ldm.wan.model.WanAttentionBlock.forward"].preserves_original is False
    assert by_target["comfy.lora.flag"].kind == "annassign"


def test_extract_writes_respects_scope_shadowing_and_wildcards():
    src = (
        "import comfy.lora as api\n"
        "def shadowed_target(api):\n"
        "    api.calculate_weight = lambda x: x\n"
        "def shadowed_setattr(setattr):\n"
        "    setattr(api, 'calculate_weight', lambda x: x)\n"
        "def wildcard_scope():\n"
        "    from other import *\n"
        "    api.calculate_weight = lambda x: x\n"
    )
    assert extract_writes(ast.parse(src), "safe.py") == []


def test_collision_graph_ignores_single_pack_multi_file_writes(tmp_path):
    _make_pack(tmp_path, "solo", {
        "a.py": "import comfy.lora\ncomfy.lora.calculate_weight = lambda a: a\n",
        "b.py": "import comfy.lora\nsetattr(comfy.lora, 'calculate_weight', lambda a: a)\n",
    })
    scan = scan_pack(str(tmp_path / "custom_nodes" / "solo"))
    graph = build_collision_graph([scan])
    assert graph["colliding_targets"] == 0
    assert graph["targets"] == []
    assert graph["edges"] == []


def test_collision_graph_reports_multi_pack_writes_edges_and_roots(tmp_path):
    _make_pack(tmp_path, "pack_alpha", {
        "plugin.py": (
            "import comfy.lora\n"
            "import nodes\n"
            "orig = comfy.lora.calculate_weight\n"
            "comfy.lora.calculate_weight = lambda *a, **kw: orig(*a, **kw)\n"
            "nodes.KSampler.sample = lambda *a, **kw: None\n"
        ),
    })
    _make_pack(tmp_path, "pack_beta", {
        "patch.py": (
            "import comfy.lora as lora\n"
            "import comfy.samplers\n"
            "setattr(lora, 'calculate_weight', object())\n"
            "comfy.samplers.sample = object()\n"
        ),
    })
    _make_pack(tmp_path, "pack_gamma", {
        "hook.py": (
            "import comfy.lora\n"
            "import comfy.samplers\n"
            "import nodes\n"
            "comfy.lora.calculate_weight = object()\n"
            "comfy.samplers.sample = object()\n"
            "nodes.KSampler.sample = object()\n"
        ),
    })

    scans = [
        scan_pack(str(tmp_path / "custom_nodes" / name))
        for name in ("pack_alpha", "pack_beta", "pack_gamma")
    ]
    full_graph = build_collision_graph(scans)
    assert full_graph["colliding_targets"] == 3
    assert full_graph["colliding_packs"] == 3
    target_map = {t["dotted"]: t for t in full_graph["targets"]}
    assert target_map["comfy.lora.calculate_weight"]["packs"] == [
        "pack_alpha", "pack_beta", "pack_gamma"
    ]
    assert target_map["comfy.lora.calculate_weight"]["hard"] is True
    alpha_write = next(
        w for w in target_map["comfy.lora.calculate_weight"]["writes"]
        if w["pack"] == "pack_alpha"
    )
    assert alpha_write["preserves_original"] is True

    edge_map = {(e["source"], e["target"]): e["targets"] for e in full_graph["edges"]}
    assert edge_map[("pack_beta", "pack_gamma")] == [
        "comfy.lora.calculate_weight",
        "comfy.samplers.sample",
    ]
    assert edge_map[("pack_alpha", "pack_gamma")] == [
        "comfy.lora.calculate_weight",
        "nodes.KSampler.sample",
    ]

    comfy_only = build_collision_graph(scans, roots=("comfy",))
    assert comfy_only["colliding_targets"] == 2
    assert all(t["root"] == "comfy" for t in comfy_only["targets"])


def test_check_and_cli_surface_monkeypatch_collisions(tmp_path, capsys):
    _make_pack(tmp_path, "pack_a", {
        "nodes.py": (
            "import comfy.lora\n"
            "def f(*a, **kw): return None\n"
            "comfy.lora.calculate_weight = f\n"
        ),
    })
    _make_pack(tmp_path, "pack_b", {
        "nodes.py": (
            "import comfy.lora\n"
            "def g(*a, **kw): return None\n"
            "setattr(comfy.lora, 'calculate_weight', g)\n"
        ),
    })
    stub_repo = _StubRepo({
        "comfy/__init__.py": "",
        "comfy/lora.py": "def calculate_weight(patches, weight, key):\n    return weight\n",
    })
    rep = check(stub_repo, str(tmp_path), "origin/master", Ledger(tmp_path / "empty.json"))
    assert rep["totals"]["monkeypatch_collisions"] == 1
    assert rep["totals"]["warn"] == 2
    assert rep["monkeypatch_collisions"]["colliding_targets"] == 1
    for pack_rep in rep["packs"]:
        assert pack_rep["verdict"] == WARN
        assert len(pack_rep["collisions"]) == 1
        assert pack_rep["collisions"][0]["dotted"] == "comfy.lora.calculate_weight"

    from comfy_import_guard.cli import _print_check

    _print_check(rep)
    out = capsys.readouterr().out
    assert "COLLIDE  comfy.lora.calculate_weight" in out
    assert "Monkeypatch collision graph (1 target(s), 2 pack(s)):" in out
    assert "1 monkeypatch collision(s)" in out


# -------------------------------------------- verified compatibility shims


def test_synthesize_badcall_unexpected_kw_verified_and_executable(tmp_path):
    upstream = spec_from_source(
        "def calculate_weight(patches, weight, key, intermediate_dtype=None): pass",
        "calculate_weight",
    )
    call = CallSite("comfy.lora.calculate_weight", "nodes.py", 10, 3, ("old_kw",), False, False)
    shim = synthesize_badcall_shim(
        "comfy.lora.calculate_weight",
        upstream,
        call,
        [("old_kw", "unexpected keyword argument 'old_kw'")],
        module="comfy.lora",
    )
    assert shim is not None
    assert shim.verified is True
    assert "hasattr" in shim.code
    assert "inspect.signature" in shim.code

    comfy_mod = types.ModuleType("comfy")
    lora_mod = types.ModuleType("comfy.lora")
    comfy_mod.lora = lora_mod

    # New upstream (no old_kw)
    lora_mod.calculate_weight = lambda p, w, k, intermediate_dtype=None: ("new", p, w, k)
    ns = _load_shim(tmp_path, shim.code, {"comfy": comfy_mod, "comfy.lora": lora_mod}, name="badcall_shim")
    assert ns["_compat_calculate_weight"](1, 2, 3, old_kw=99) == ("new", 1, 2, 3)

    # Old upstream (accepts old_kw)
    lora_mod.calculate_weight = lambda p, w, k, old_kw=None: ("old", p, w, k, old_kw)
    assert ns["_compat_calculate_weight"](1, 2, 3, old_kw=99) == ("old", 1, 2, 3, 99)


def test_synthesize_badcall_missing_required_and_too_many_pos_and_posonly():
    # Missing required parameter
    req_spec = spec_from_source("def forward(self, x, context_img_len): pass", "forward")
    call_req = CallSite("comfy.wan.forward", "nodes.py", 5, 2, (), False, False)
    shim_req = synthesize_badcall_shim(
        "comfy.wan.forward",
        req_spec,
        call_req,
        [("context_img_len", "missing required argument 'context_img_len'")],
        module="comfy.wan",
    )
    assert shim_req is not None and shim_req.verified is True

    # Too many positional arguments
    pos_spec = spec_from_source("def sample(a, b): pass", "sample")
    call_pos = CallSite("comfy.samplers.sample", "nodes.py", 8, 3, (), False, False)
    shim_pos = synthesize_badcall_shim(
        "comfy.samplers.sample",
        pos_spec,
        call_pos,
        [(None, "takes 2 positional argument(s) but 3 given")],
        module="comfy.samplers",
    )
    assert shim_pos is not None and shim_pos.verified is True

    # Positional-only keyword argument
    po_spec = spec_from_source("def load(a, /, b): pass", "load")
    call_po = CallSite("comfy.utils.load", "nodes.py", 12, 0, ("a", "b"), False, False)
    shim_po = synthesize_badcall_shim(
        "comfy.utils.load",
        po_spec,
        call_po,
        [("a", "parameter 'a' is positional-only"), ("a", "missing required argument 'a'")],
        module="comfy.utils",
    )
    assert shim_po is not None and shim_po.verified is True
    assert "POSITIONAL_ONLY" in shim_po.code


def test_synthesize_sigdrift_shim_verified_and_executable(tmp_path):
    upstream = spec_from_source(
        "def calculate_weight(patches, weight, key, intermediate_dtype=None, *, original_weights=None): pass",
        "calculate_weight",
    )
    repl = spec_from_source("def mine(patches, weight, key): pass", "mine")
    shim = synthesize_sigdrift_shim(
        "comfy.lora.calculate_weight",
        upstream,
        repl,
        ["intermediate_dtype", "original_weights"],
        func_name="mine",
        module="comfy.lora",
    )
    assert shim is not None
    assert shim.verified is True
    assert "hasattr" in shim.code
    assert "inspect.signature" in shim.code

    # Execute against new upstream (accepts both added params)
    comfy_mod = types.ModuleType("comfy")
    lora_mod = types.ModuleType("comfy.lora")
    comfy_mod.lora = lora_mod
    lora_mod.calculate_weight = (
        lambda patches, weight, key, intermediate_dtype=None, *, original_weights=None: (
            patches, weight, key, intermediate_dtype, original_weights
        )
    )
    _load_shim(tmp_path, shim.code, {"comfy": comfy_mod, "comfy.lora": lora_mod}, name="sigdrift_new")
    assert lora_mod.calculate_weight(1, 2, 3, "fp16", original_weights="orig") == (
        1, 2, 3, "fp16", "orig"
    )

    # Execute against old upstream (only accepts 3 params)
    lora_old = types.ModuleType("comfy.lora")
    comfy_mod.lora = lora_old
    lora_old.calculate_weight = lambda patches, weight, key: (patches, weight, key)
    _load_shim(tmp_path, shim.code, {"comfy": comfy_mod, "comfy.lora": lora_old}, name="sigdrift_old")
    assert lora_old.calculate_weight(1, 2, 3, "fp16", original_weights="orig") == (1, 2, 3)


def test_verify_shim_rejects_broken_and_unguarded_code():
    upstream = spec_from_source("def f(a, b=1): pass", "f")
    ok, msg = verify_shim("def broken(:", "comfy.x.f", upstream, "BADCALL")
    assert ok is False and "syntax error" in msg

    ok, msg = verify_shim("import comfy.x\ncomfy.x.f(1)\n", "comfy.x.f", upstream, "BADCALL")
    assert ok is False and "guard" in msg

    bad_call_shim = (
        "import inspect\nimport comfy.x\n"
        "if hasattr(comfy.x, 'f'):\n"
        "    comfy.x.f(1, nope=2)\n"
    )
    ok, msg = verify_shim(bad_call_shim, "comfy.x.f", upstream, "BADCALL")
    assert ok is False

    bad_drift_shim = (
        "import inspect\nimport comfy.x\n"
        "def repl(a): return a\n"
        "if hasattr(comfy.x, 'f'):\n"
        "    comfy.x.f = repl\n"
    )
    ok, msg = verify_shim(bad_drift_shim, "comfy.x.f", upstream, "SIGDRIFT")
    assert ok is False and "drops" in msg


def test_blame_signature_and_synthesize_blame_shim_for_removed_param():
    sha = "1" * 40
    stub = _StubRepo(
        files={"comfy/lora.py": "def calculate_weight(patches, weight, key):\n    return weight\n"},
        commits={
            ("__pickaxe__", "comfy/lora.py"): [
                {"sha": sha, "date": "2026-06-01", "subject": "Remove old_flag (#9999)"}
            ],
            (sha, "comfy/lora.py"): "def calculate_weight(patches, weight, key):\n    return weight\n",
            (sha + "^", "comfy/lora.py"): (
                "def calculate_weight(patches, weight, key, old_flag=False):\n    return weight\n"
            ),
            ("v0.3.1", "comfy/lora.py"): (
                "def calculate_weight(patches, weight, key, old_flag=False):\n    return weight\n"
            ),
            ("v0.3.2", "comfy/lora.py"): "def calculate_weight(patches, weight, key):\n    return weight\n",
            ("__tags_containing__", sha): ["v0.3.2"],
        },
        tags=["v0.3.1", "v0.3.2"],
    )
    rep = blame_signature(stub, "comfy.lora", "calculate_weight", "old_flag")
    assert rep["direction"] == "removed"
    assert rep["before_params"] == "(patches, weight, key, old_flag=...)"
    assert rep["after_params"] == "(patches, weight, key)"
    assert rep["shim"] is not None
    assert rep["shim"]["kind"] == "BADCALL"
    assert rep["shim"]["verified"] is True

    shim = synthesize_blame_shim(stub, "comfy.lora", "calculate_weight", "old_flag")
    assert shim is not None and shim.verified is True


def test_live_check_and_blame_cli_emit_verified_shims(repo, tmp_path, capsys):
    _make_pack(tmp_path, "bad-and-drift", {
        "nodes.py": (
            "import comfy.lora\n"
            "comfy.lora.calculate_weight(1, 2, 3, wrong_kw=True)\n"
            "def my_calc(patches, weight, key):\n"
            "    return None\n"
            "comfy.lora.calculate_weight = my_calc\n"
        ),
    })
    code = main([
        "check", "--comfy-dir", str(tmp_path), "--offline", "--no-update", "--json", "-q"
    ])
    assert code == 1
    rep = json.loads(capsys.readouterr().out)
    pack = rep["packs"][0]
    assert pack["verdict"] == WILL_BREAK
    assert pack["breaking"][0]["shim"]["verified"] is True
    assert pack["breaking"][0]["shim"]["kind"] == "BADCALL"
    assert pack["signature_drift"][0]["shim"]["verified"] is True
    assert pack["signature_drift"][0]["shim"]["kind"] == "SIGDRIFT"

    code = main([
        "check", "--comfy-dir", str(tmp_path), "--offline", "--no-update", "--shims", "-q"
    ])
    assert code == 1
    text = capsys.readouterr().out
    assert "verified BADCALL shim" in text
    assert "verified SIGDRIFT shim" in text
    assert "inspect.signature" in text

    code = main([
        "blame", "comfy.ldm.wan.model.WanAttentionBlock.forward",
        "--param", "context_img_len", "--shim", "-q",
    ])
    assert code == 0
    blame_out = capsys.readouterr().out
    assert "verified SIGDRIFT shim" in blame_out
    assert "context_img_len" in blame_out
