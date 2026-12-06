"""Tests for V3 API namespaces, top-level core roots, re-exports, and local shadowing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from comfy_import_guard import blame, cli, crawl, derive, extract, report, resolve, scopes, signature
from comfy_import_guard.errors import BadInputError
from comfy_import_guard.repo import Repo, default_cache_dir


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_comfy_cache(tmp_path: Path) -> Path:
    cache_dir = tmp_path / "cache"
    comfy = cache_dir / "ComfyUI"
    comfy.mkdir(parents=True)
    _git(comfy, "init")
    _git(comfy, "config", "user.name", "Test")
    _git(comfy, "config", "user.email", "test@example.com")
    return cache_dir


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _commit_release(comfy: Path, files: dict[str, str], msg: str, tag: str) -> str:
    _write_tree(comfy, files)
    _git(comfy, "add", "-A")
    _git(comfy, "commit", "-m", msg)
    _git(comfy, "tag", tag)
    sha = _git(comfy, "rev-parse", "HEAD")
    _git(comfy, "update-ref", "refs/remotes/origin/master", sha)
    return sha


def _make_synthetic_repo(tmp_path: Path) -> Path:
    """Create a multi-tag ComfyUI git repo modeling V1 + V3 namespaces and re-exports."""
    cache_dir = _init_comfy_cache(tmp_path)
    comfy = cache_dir / "ComfyUI"

    _commit_release(
        comfy,
        {
            "comfy/__init__.py": "",
            "comfy/utils.py": "def load_torch_file(ckpt, safe_load=False):\n    return ckpt\n",
            "folder_paths.py": (
                "def get_filename_list(folder_name):\n"
                "    return [folder_name]\n"
            ),
            "execution.py": "class PromptExecutor:\n    pass\n",
            "nodes.py": "LOADED_MODULE_DIRS = {}\n",
            "server.py": (
                "class PromptServer:\n"
                "    instance = None\n"
                "    def send_sync(self, event, data, sid=None):\n"
                "        pass\n"
                "class OldHandler:\n"
                "    pass\n"
            ),
        },
        "Initial V1 layout",
        "v0.0.1",
    )

    _commit_release(
        comfy,
        {
            "comfy_execution/utils.py": (
                "class ExecutingContext:\n"
                "    pass\n"
                "def get_executing_context():\n"
                "    return None\n"
            ),
            "comfy_extras/__init__.py": "",
            "comfy_extras/nodes_custom.py": "def extra_helper(x):\n    return x\n",
            "server.py": (
                "class PromptServer:\n"
                "    instance = None\n"
                "    def send_sync(self, event, data, sid=None):\n"
                "        pass\n"
            ),
        },
        "Add comfy_execution.utils and remove server.OldHandler",
        "v0.3.45",
    )

    _commit_release(
        comfy,
        {
            "comfy_api/__init__.py": "",
            "comfy_api/latest/_io.py": (
                "__all__ = ['Schema', 'NodeOutput', 'ComfyNode']\n"
                "class Schema:\n"
                "    def __init__(self, node_id, display_name=''):\n"
                "        self.node_id = node_id\n"
                "class NodeOutput:\n"
                "    def __init__(self, *args, ui=None, expand=None):\n"
                "        self.args = args\n"
                "class ComfyNode:\n"
                "    pass\n"
            ),
            "comfy_api/latest/_io_public.py": "from ._io import *\n",
            "comfy_api/latest/__init__.py": (
                "from . import _io_public as io\n"
                "class ComfyExtension:\n"
                "    pass\n"
            ),
            "comfy_api/v0_0_2/__init__.py": (
                "from comfy_api.latest import ComfyExtension, io\n"
            ),
            "comfy_api/dynamic.py": (
                "def __getattr__(name):\n"
                "    return None\n"
            ),
        },
        "Add V3 comfy_api namespaces and re-exports",
        "v0.3.48",
    )
    return cache_dir


def test_is_core_module_all_roots_and_filtering():
    assert scopes.CORE_ROOTS == (
        "comfy",
        "comfy_api",
        "comfy_execution",
        "comfy_extras",
        "folder_paths",
        "execution",
        "server",
        "nodes",
    )
    for mod in (
        "comfy",
        "comfy.model_management",
        "comfy_api",
        "comfy_api.v0_0_2.io",
        "comfy_execution.utils",
        "comfy_extras.nodes_flux",
        "folder_paths",
        "execution",
        "server",
        "nodes",
    ):
        assert scopes._is_core_module(mod) is True

    for non_core in (
        "",
        "torch",
        "comfyui_helpers",
        "server_utils",
        "nodes_custom",
        "folder_paths_ext",
        "my_pack.server",
    ):
        assert scopes._is_core_module(non_core) is False

    assert scopes._is_core_module("comfy_api.v0_0_2", roots=("comfy_api",)) is True
    assert scopes._is_core_module("comfy.utils", roots=("comfy_api",)) is False


def test_local_module_disambiguation_and_relative_imports(tmp_path):
    cache_dir = _make_synthetic_repo(tmp_path)
    comfy_dir = tmp_path / "install"
    pack_dir = comfy_dir / "custom_nodes" / "local_shadow_pack"
    _write_tree(
        pack_dir,
        {
            "__init__.py": (
                "from . import server\n"
                "from .server import local_route\n"
                "from server import local_route as direct_local\n"
                "from nodes.local_nodes import MyNode\n"
                "import execution\n"
                "import folder_paths\n"
                "def use():\n"
                "    execution.local_helper()\n"
                "    return folder_paths.get_filename_list('checkpoints')\n"
            ),
            "server.py": "def local_route():\n    return None\n",
            "nodes/__init__.py": "",
            "nodes/local_nodes.py": "class MyNode:\n    pass\n",
            "execution.py": "def local_helper():\n    return None\n",
        },
    )

    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    rep = report.check(repo, comfy_dir, target="origin/master")
    pack_rep = rep["packs"][0]
    assert pack_rep["verdict"] == report.SAFE
    assert pack_rep["breaking"] == []
    assert pack_rep["local_modules"] == ["execution", "server", "nodes"]
    assert pack_rep["references_by_root"] == {"folder_paths": 2}
    assert pack_rep["references"] == 2

    zip_path = tmp_path / "local_shadow_pack.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for file_path in pack_dir.rglob("*.py"):
            zf.write(file_path, file_path.relative_to(pack_dir).as_posix())

    resolver = resolve.Resolver(repo, "origin/master")
    with extract.ZipSource(zip_path, name="local_shadow_pack") as zpack:
        zrep = report.check_pack(resolver, "local_shadow_pack", zpack)
    assert zrep["verdict"] == report.SAFE
    assert zrep["local_modules"] == ["execution", "server", "nodes"]
    assert zrep["references_by_root"] == {"folder_paths": 2}


def test_vendored_comfy_api_skipped_separately(tmp_path):
    cache_dir = _make_synthetic_repo(tmp_path)
    comfy_dir = tmp_path / "install"
    pack_dir = comfy_dir / "custom_nodes" / "vendored_v3_pack"
    _write_tree(
        pack_dir,
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import ComfyExtension, io\n"
                "from comfy.utils import load_torch_file\n"
            ),
            "comfy_api/v0_0_2/__init__.py": "class ComfyExtension:\n    pass\nio = object()\n",
        },
    )

    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    rep = report.check(repo, comfy_dir, target="origin/master")
    pack_rep = rep["packs"][0]
    assert pack_rep["verdict"] == report.SKIPPED
    assert pack_rep["vendored_comfy"] is True
    assert "comfy_api/" in pack_rep["note"]

    # Checking only non-vendored roots should still inspect those roots.
    rep_comfy_only = report.check(repo, comfy_dir, target="origin/master", roots=("comfy",))
    only_pack = rep_comfy_only["packs"][0]
    assert only_pack["verdict"] == report.SAFE
    assert only_pack["references_by_root"] == {"comfy": 1}


def test_reexport_resolution_calls_and_dynamic_getattr(tmp_path):
    cache_dir = _make_synthetic_repo(tmp_path)
    comfy_dir = tmp_path / "install"
    _write_tree(
        comfy_dir / "custom_nodes" / "v3_valid",
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import ComfyExtension, io\n"
                "from comfy_execution.utils import get_executing_context\n"
                "from comfy_extras.nodes_custom import extra_helper\n"
                "import folder_paths\n"
                "import server\n"
                "def run():\n"
                "    s = io.Schema(node_id='n1', display_name='N1')\n"
                "    out = io.NodeOutput(ui={'ok': [1]})\n"
                "    files = folder_paths.get_filename_list('loras')\n"
                "    return (s, out, files, server.PromptServer, get_executing_context, extra_helper)\n"
            ),
        },
    )
    _write_tree(
        comfy_dir / "custom_nodes" / "v3_broken",
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import io\n"
                "import comfy_api.dynamic\n"
                "from server import OldHandler\n"
                "def bad():\n"
                "    io.DoesNotExist()\n"
                "    io.NodeOutput(bogus_kw=1)\n"
                "    return comfy_api.dynamic.RuntimeOnly\n"
            ),
        },
    )

    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    rep = report.check(repo, comfy_dir, target="origin/master")
    by_name = {p["pack"]: p for p in rep["packs"]}

    valid = by_name["v3_valid"]
    assert valid["verdict"] == report.SAFE
    assert valid["warnings"] == []
    assert valid["breaking"] == []
    assert valid["unresolvable"] == []
    assert set(valid["references_by_root"]) == {
        "comfy_api",
        "comfy_execution",
        "comfy_extras",
        "folder_paths",
        "server",
    }

    broken = by_name["v3_broken"]
    assert broken["verdict"] == report.WILL_BREAK
    statuses = {(row["dotted"], row["status"]) for row in broken["breaking"]}
    assert any(
        row["status"] == resolve.MISSING and row["dotted"].endswith(".DoesNotExist")
        for row in broken["breaking"]
    )
    assert ("server.OldHandler", resolve.MISSING) in statuses
    assert any(
        row["status"] == "SIGNATURE" and row["dotted"].endswith("NodeOutput")
        for row in broken["breaking"]
    )
    assert any(
        row["status"] == resolve.UNRESOLVABLE and row["dotted"] == "comfy_api.dynamic.RuntimeOnly"
        for row in broken["unresolvable"]
    )


def test_v3_latest_api_warning_terminal_and_json(tmp_path, capsys):
    cache_dir = _make_synthetic_repo(tmp_path)
    comfy_dir = tmp_path / "install"
    _write_tree(
        comfy_dir / "custom_nodes" / "uses_latest",
        {
            "__init__.py": (
                "from comfy_api.latest import ComfyExtension, io\n"
                "from comfy_api import latest\n"
            ),
            "tests/test_latest.py": "from comfy_api.latest import io\n",
            "conftest.py": "from comfy_api.latest import io\n",
        },
    )
    _write_tree(
        comfy_dir / "custom_nodes" / "latest_in_tests_only",
        {
            "__init__.py": "from comfy_api.v0_0_2 import ComfyExtension, io\n",
            "tests/test_extension.py": "from comfy_api.latest import io\n",
            "test_helper.py": "from comfy_api.latest import io\n",
            "helper_test.py": "from comfy_api.latest import io\n",
        },
    )

    rc = cli.main([
        "check",
        "--comfy-dir", str(comfy_dir),
        "--cache-dir", str(cache_dir),
        "--offline",
        "--pack", "uses_latest",
    ])
    assert rc == 0
    text_out = capsys.readouterr().out
    assert "WARN" in text_out
    assert "LATEST" in text_out
    assert "V3_LATEST_API" in text_out
    assert "breaking changes without warning" in text_out
    assert "2 comfy_api.latest warning(s)" in text_out

    rc_strict = cli.main([
        "check",
        "--comfy-dir", str(comfy_dir),
        "--cache-dir", str(cache_dir),
        "--offline",
        "--strict",
        "--json",
    ])
    assert rc_strict == 1
    payload = json.loads(capsys.readouterr().out)
    packs = {p["pack"]: p for p in payload["packs"]}

    assert packs["uses_latest"]["verdict"] == report.WARN
    warn_lines = {(w["file"], w["line"], w["status"]) for w in packs["uses_latest"]["warnings"]}
    assert warn_lines == {
        ("__init__.py", 1, report.V3_LATEST_API),
        ("__init__.py", 2, report.V3_LATEST_API),
    }

    assert packs["latest_in_tests_only"]["verdict"] == report.SAFE
    assert packs["latest_in_tests_only"]["warnings"] == []


def test_cli_roots_filter_and_validation(tmp_path, capsys):
    cache_dir = _make_synthetic_repo(tmp_path)
    comfy_dir = tmp_path / "install"
    pack_dir = comfy_dir / "custom_nodes" / "mixed_pack"
    _write_tree(
        pack_dir,
        {
            "__init__.py": (
                "from comfy.missing_mod import gone\n"
                "from comfy_api.v0_0_2 import ComfyExtension\n"
                "import server\n"
            ),
        },
    )

    rc = cli.main([
        "check",
        "--comfy-dir", str(comfy_dir),
        "--cache-dir", str(cache_dir),
        "--offline",
        "--roots", "comfy_api,server",
        "--json",
    ])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["roots"] == ["comfy_api", "server"]
    assert rep["packs"][0]["verdict"] == report.SAFE
    assert rep["packs"][0]["references_by_root"] == {"comfy_api": 1, "server": 1}

    rc_derive = cli.main([
        "derive-requires", str(pack_dir),
        "--cache-dir", str(cache_dir),
        "--offline",
        "--roots", "comfy_api",
        "--json",
    ])
    assert rc_derive == 0
    drep = json.loads(capsys.readouterr().out)
    assert drep["floor_tag"] == "v0.3.48"
    assert drep["line"] == 'requires-comfyui = ">=0.3.48"'

    rc_bad = cli.main([
        "check",
        "--comfy-dir", str(comfy_dir),
        "--cache-dir", str(cache_dir),
        "--offline",
        "--roots", "not_a_core_root",
    ])
    assert rc_bad == 2
    err = capsys.readouterr().err
    assert "not_a_core_root" in err
    assert "comfy_api" in err


def test_derive_and_blame_on_non_comfy_roots(tmp_path, capsys):
    cache_dir = _make_synthetic_repo(tmp_path)
    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)

    pack_exec = tmp_path / "exec_pack"
    _write_tree(
        pack_exec,
        {"__init__.py": "from comfy_execution.utils import get_executing_context\n"},
    )
    drep = derive.derive_requires(repo, pack_exec)
    assert drep["floor_tag"] == "v0.3.45"
    assert drep["line"] == 'requires-comfyui = ">=0.3.45"'

    res = blame.blame_symbol(repo, "server.OldHandler", use_ledger=False)
    assert res["module"] == "server"
    assert res["symbol"] == "OldHandler"
    assert res["present_at_head"] is False
    assert res["last_good_tag"] == "v0.0.1"
    assert res["first_bad_tag"] == "v0.3.45"

    rc = cli.main([
        "blame", "comfy_api.v0_0_2.io.NodeOutput",
        "--param", "ui",
        "--cache-dir", str(cache_dir),
        "--offline",
        "--json",
    ])
    assert rc == 0
    sig_blame = json.loads(capsys.readouterr().out)
    assert sig_blame["module"] == "comfy_api.latest._io"
    assert sig_blame["qualname"] == "NodeOutput"
    assert sig_blame["direction"] == "added"
    assert sig_blame["first_bad_tag"] == "v0.3.48"


_REAL_CACHE = default_cache_dir()
_REAL_COMFY = _REAL_CACHE / "ComfyUI"
_HAS_REAL_CLONE = (_REAL_COMFY / ".git").is_dir()


@pytest.mark.skipif(not _HAS_REAL_CLONE, reason="requires local cached ComfyUI clone")
@pytest.mark.parametrize("ref", ["origin/master", "v0.3.48"])
def test_real_comfyui_v3_and_core_modules_at_tags(tmp_path, ref):
    repo = Repo(cache_dir=_REAL_CACHE, offline=True, quiet=True)
    comfy_dir = tmp_path / "install"
    _write_tree(
        comfy_dir / "custom_nodes" / "v3_real_valid",
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import ComfyExtension, io\n"
                "from comfy_execution.utils import get_executing_context\n"
                "import folder_paths\n"
                "import server\n"
                "def ok():\n"
                "    s = io.Schema(node_id='demo', display_name='Demo', inputs=[], outputs=[])\n"
                "    out = io.NodeOutput('x', ui={'images': []})\n"
                "    names = folder_paths.get_filename_list('checkpoints')\n"
                "    return (s, out, names, server.PromptServer, ComfyExtension, get_executing_context)\n"
            ),
        },
    )
    _write_tree(
        comfy_dir / "custom_nodes" / "v3_real_badcall",
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import io\n"
                "import folder_paths\n"
                "def bad():\n"
                "    io.NodeOutput(nonexistent_param=1)\n"
                "    folder_paths.get_filename_list(nonexistent_folder_arg='checkpoints')\n"
            ),
        },
    )

    rep = report.check(repo, comfy_dir, target=ref)
    packs = {p["pack"]: p for p in rep["packs"]}

    valid = packs["v3_real_valid"]
    assert valid["verdict"] == report.SAFE
    assert valid["warnings"] == []
    assert valid["breaking"] == []
    assert valid["unresolvable"] == []

    bad = packs["v3_real_badcall"]
    assert bad["verdict"] == report.WILL_BREAK
    bad_dots = {row["dotted"] for row in bad["breaking"]}
    assert any(d.endswith("NodeOutput") for d in bad_dots)
    assert "folder_paths.get_filename_list" in bad_dots


@pytest.mark.skipif(not _HAS_REAL_CLONE, reason="requires local cached ComfyUI clone")
def test_real_comfyui_derive_floors_and_blame(tmp_path):
    repo = Repo(cache_dir=_REAL_CACHE, offline=True, quiet=True)

    v3_pack = tmp_path / "v3_floor_pack"
    _write_tree(
        v3_pack,
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import ComfyExtension, io\n"
                "def f():\n"
                "    return io.NodeOutput(ui={'a': 1})\n"
            ),
        },
    )
    v3_res = derive.derive_requires(repo, v3_pack)
    assert v3_res["floor_tag"] == "v0.3.48"
    assert v3_res["line"] == 'requires-comfyui = ">=0.3.48"'

    exec_pack = tmp_path / "exec_floor_pack"
    _write_tree(
        exec_pack,
        {"__init__.py": "from comfy_execution.utils import get_executing_context\n"},
    )
    exec_res = derive.derive_requires(repo, exec_pack)
    assert exec_res["floor_tag"] == "v0.3.45"
    assert exec_res["line"] == 'requires-comfyui = ">=0.3.45"'

    mod, qn = blame.split_signature_target(repo, "comfy_api.v0_0_2.io.NodeOutput")
    sig_rep = blame.blame_signature(repo, mod, qn, "ui")
    assert sig_rep["first_bad_tag"] == "v0.3.48"
    assert sig_rep["pr"] == 8656


def test_crawl_analyser_warnings_and_roots(tmp_path):
    cache_dir = _make_synthetic_repo(tmp_path)
    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    sha = _git(cache_dir / "ComfyUI", "rev-parse", "origin/master")

    pack_cache = tmp_path / "pack_cache"
    entry = {
        "id": "v3-crawl-pack",
        "publisher": "pub",
        "name": "V3 Crawl Pack",
        "version": "1.0.0",
        "repository": "",
        "downloads": 10,
        "declared": "",
        "declaredFrom": "",
    }
    archive = crawl._cache_path(pack_cache, entry)
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(
            "__init__.py",
            "from comfy_api.latest import ComfyExtension, io\nimport server\n",
        )

    class _FakeClient:
        def version_record(self, pack_id, version):
            return {"downloadUrl": "https://example.invalid/node.zip"}

    analyser = crawl._Analyser(
        repo, _FakeClient(), sha, pack_cache, 1024 * 1024, roots=("comfy_api", "server")
    )
    record = analyser.run(entry)
    assert record["status"] == crawl.ANALYSED
    assert record["verdictAtRef"] == report.WARN
    assert record["referencesByRoot"] == {"comfy_api": 2, "server": 1}
    assert len(record["warningsAtRef"]) == 1
    assert record["warningsAtRef"][0]["status"] == report.V3_LATEST_API

    state = {
        "schemaVersion": crawl.SCHEMA_VERSION,
        "generatedAt": "2026-12-07T00:00:00Z",
        "tool": "comfy-import-guard test",
        "comfyRef": "origin/master",
        "comfySha": sha,
        "registrySource": "https://example.invalid/nodes",
        "registryTotal": 1,
        "selection": [entry],
        "packs": [record],
    }
    board = crawl._board(state)
    assert board["totals"]["v3LatestWarnings"] == 1
    md = crawl.render_markdown(board)
    assert "## V3 `comfy_api.latest` warnings" in md
    assert "`__init__.py:1`" in md


def test_reexport_missing_core_target_fails_loud(tmp_path):
    cache_dir = _init_comfy_cache(tmp_path)
    comfy = cache_dir / "ComfyUI"
    _commit_release(
        comfy,
        {
            "comfy/__init__.py": "",
            "comfy_api/__init__.py": "",
            "comfy_api/wrapper.py": (
                "from comfy_api.deleted_sub import MissingThing\n"
                "import comfy.removed_mod as dead_mod\n"
                "from PIL import Image\n"
            ),
        },
        "Broken core re-exports + external re-export",
        "v0.3.48",
    )

    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    resolver = resolve.Resolver(repo, "origin/master")

    res_from = resolver.resolve(extract.Reference("comfy_api.wrapper", "MissingThing", "a.py", 1))
    assert res_from.breaking
    assert res_from.status == resolve.MODULE_MISSING

    res_mod = resolver.resolve(extract.Reference("comfy_api.wrapper", "dead_mod", "a.py", 2))
    assert res_mod.breaking
    assert res_mod.status == resolve.MODULE_MISSING

    res_ext = resolver.resolve(extract.Reference("comfy_api.wrapper", "Image", "a.py", 3))
    assert res_ext.status == resolve.PRESENT


def test_dataclass_signature_checking_synthetic():
    src = (
        "from dataclasses import dataclass, field\n"
        "from typing import ClassVar\n"
        "@dataclass\n"
        "class Schema:\n"
        "    TAG: ClassVar[str] = 'v3'\n"
        "    node_id: str\n"
        "    display_name: str = None\n"
        "    inputs: list = field(default_factory=list)\n"
        "    secret: str = field(init=False, default='')\n"
        "    strict_flag: bool = field(default=False, kw_only=True)\n"
        "@dataclass(init=False)\n"
        "class NoInit:\n"
        "    x: int\n"
        "class Base:\n"
        "    a: int\n"
        "@dataclass\n"
        "class Inherited(Base):\n"
        "    b: int = 1\n"
    )
    spec = signature.spec_from_source(src, "Schema")
    assert spec is not None
    assert spec.args == ("node_id", "display_name", "inputs")
    assert spec.defaults == 2
    assert spec.kwonly == ("strict_flag",)
    assert spec.kwonly_required == ()
    assert signature.bind_call(spec, 1, ("strict_flag",)) == []
    assert signature.bind_call(spec, 0, ()) != []
    assert signature.bind_call(spec, 1, ("secret",)) != []
    assert signature.bind_call(spec, 1, ("TAG",)) != []
    assert signature.bind_call(spec, 1, ("bogus",)) != []

    assert signature.spec_from_source(src, "NoInit") is None
    assert signature.spec_from_source(src, "Inherited") is None


def test_conditional_reexport_and_nested_class_alias_signatures(tmp_path):
    cache_dir = _init_comfy_cache(tmp_path)
    comfy = cache_dir / "ComfyUI"
    _commit_release(
        comfy,
        {
            "comfy_api/__init__.py": "",
            "comfy_api/a.py": (
                "def stable(x, y=1): pass\n"
                "def drift(a): pass\n"
            ),
            "comfy_api/b.py": (
                "def stable(x, y=1): pass\n"
                "def drift(a, b=2): pass\n"
            ),
            "comfy_api/proxy.py": (
                "import sys\n"
                "if sys.platform == 'win32':\n"
                "    from .a import stable, drift\n"
                "else:\n"
                "    from .b import stable, drift\n"
            ),
            "comfy_api/io_v1.py": (
                "class Helper:\n"
                "    @classmethod\n"
                "    def make(cls, name):\n"
                "        return name\n"
            ),
            "comfy_api/bundle.py": (
                "from .io_v1 import Helper\n"
                "class Container:\n"
                "    H = Helper\n"
            ),
        },
        "Conditional reexports and class attr aliases",
        "v0.3.48",
    )

    repo = Repo(cache_dir=cache_dir, offline=True, quiet=True)
    sig = signature.SignatureResolver(resolve.Resolver(repo, "origin/master"))

    lk_stable = sig.lookup("comfy_api.proxy.stable")
    assert lk_stable.status == signature.FOUND
    assert signature.bind_call(lk_stable.spec, 1, ("bad_kw",)) != []

    # Diverging conditional signatures remain conservatively UNRESOLVED.
    lk_drift = sig.lookup("comfy_api.proxy.drift")
    assert lk_drift.status == signature.UNRESOLVED

    lk_nested = sig.lookup("comfy_api.bundle.Container.H.make")
    assert lk_nested.status == signature.FOUND
    assert lk_nested.spec.args == ("name",)


@pytest.mark.skipif(not _HAS_REAL_CLONE, reason="requires local cached ComfyUI clone")
def test_real_comfyui_dataclass_schema_signature_and_blame(tmp_path):
    repo = Repo(cache_dir=_REAL_CACHE, offline=True, quiet=True)
    comfy_dir = tmp_path / "install"
    _write_tree(
        comfy_dir / "custom_nodes" / "schema_badcall",
        {
            "__init__.py": (
                "from comfy_api.v0_0_2 import io\n"
                "def make():\n"
                "    return io.Schema(node_id='ok', bogus_schema_kw=1)\n"
            ),
        },
    )
    rep = report.check(repo, comfy_dir, target="origin/master")
    pack = rep["packs"][0]
    assert pack["verdict"] == report.WILL_BREAK
    assert any(
        row["status"] == "SIGNATURE" and row["dotted"].endswith(".Schema")
        for row in pack["breaking"]
    )

    mod, qn = blame.split_signature_target(repo, "comfy_api.v0_0_2.io.Schema")
    assert mod == "comfy_api.latest._io"
    assert qn == "Schema"
    param_rep = blame.blame_signature(repo, mod, qn, "essentials_category")
    assert param_rep["direction"] == "added"
    assert param_rep["changed_in_commit"] is not None
