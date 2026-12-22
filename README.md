<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/banner-light.svg">
  <img alt="comfy-import-guard: predicts and attributes ComfyUI custom-node import breakage, signature drift, and V3 latest usage" src=".github/assets/banner-dark.svg" width="100%">
</picture>

<p align="center">
  <a href="https://pypi.org/project/comfy-import-guard/"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-1-dark.svg"><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-1-light.svg"><img alt="Install from PyPI" src=".github/assets/btn-1-dark.svg" height="34"></picture></a>&nbsp;&nbsp;
  <a href="#quick-start"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-2-dark.svg"><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-2-light.svg"><img alt="Quick Start" src=".github/assets/btn-2-dark.svg" height="34"></picture></a>&nbsp;&nbsp;
  <a href="https://github.com/Booyaka101/comfy-import-guard/releases/tag/v1.6.0"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-3-dark.svg"><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-3-light.svg"><img alt="Release v1.6.0" src=".github/assets/btn-3-dark.svg" height="34"></picture></a>
</p>

<p align="center">
  <a href="https://github.com/Booyaka101/comfy-import-guard/actions/workflows/test.yml"><img alt="tests" src="https://img.shields.io/github/actions/workflow/status/Booyaka101/comfy-import-guard/test.yml?branch=main&style=flat-square&label=tests&labelColor=181816&color=1f6f4a"></a>
  <a href="https://pypi.org/project/comfy-import-guard/"><img alt="PyPI" src="https://img.shields.io/pypi/v/comfy-import-guard?style=flat-square&label=pypi&labelColor=181816&color=c24d2c"></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-5c5a54?style=flat-square&labelColor=181816">
  <a href="LICENSE"><img alt="License MIT" src="https://img.shields.io/badge/license-MIT-5c5a54?style=flat-square&labelColor=181816"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a>&nbsp;&middot;&nbsp;<a href="#the-problem">The Problem</a>&nbsp;&middot;&nbsp;<a href="#pipeline">Pipeline</a>&nbsp;&middot;&nbsp;<a href="#telemetry">Telemetry</a>&nbsp;&middot;&nbsp;<a href="#reference">Reference</a>&nbsp;&middot;&nbsp;<a href="#license">License</a>
</p>

Predicts which of your ComfyUI custom-node packs will die on the next `git pull`, and names the commit and PR that killed them. Catches both failure shapes: the `ImportError` from a removed ComfyUI core symbol (`comfy.*`, `comfy_api.*`, `comfy_execution.*`, `comfy_extras.*`, `folder_paths`, `execution`, `server`, `nodes`), and the `TypeError` from a call or monkeypatch whose parameter list no longer matches upstream. Also warns when a V3 pack imports `comfy_api.latest` directly outside tests instead of pinning a versioned `comfy_api.v0_0_2` contract.

Zero third-party dependencies. It has to load inside a ComfyUI whose other packs are already broken, so it uses nothing but the standard library and `git`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/demo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/demo-light.svg">
  <img alt="comfy-import-guard terminal replay" src=".github/assets/demo-dark.svg" width="100%">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## Quick Start

```bash
pip install comfy-import-guard
```

Or install it as a ComfyUI node pack (registers zero nodes, adds one read-only report route):

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/Booyaka101/comfy-import-guard
```

Needs Python 3.10+ and `git` on PATH. On first use it clones ComfyUI (~1 min, anonymous, no token) into a cache directory (override with `--cache-dir` or `COMFY_IMPORT_GUARD_CACHE`):

| platform | default cache |
| --- | --- |
| Windows | `%LOCALAPPDATA%\comfy-import-guard\cache` |
| Linux / macOS | `$XDG_CACHE_HOME/comfy-import-guard` or `~/.cache/comfy-import-guard` |

Run `check` against your install before updating:

```bash
comfy-import-guard check --comfy-dir D:/ComfyUI_windows_portable/ComfyUI
```

```text
comfy-import-guard check
  install : D:\ComfyUI_windows_portable\ComfyUI\custom_nodes
  target  : origin/master (bd34f338a)

[ok] comfyui_controlnet_aux  SAFE
     667 python file(s), 86 core reference(s)

1 pack(s): 0 will break, 1 safe, 0 warn, 0 skipped; 0 breaking reference(s)
```

Exit code is 1 when anything will break, so it drops straight into CI. Pass `--strict` to also fail on `WARN`, or `--target v0.31.0` to test a specific release before you pull it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## The Problem

ComfyUI's core modules (`comfy.*` and the unversioned host modules) have no deprecation policy, no `__all__`, and no shim. Packs import from them anyway because there is no other way to hook the sampler, register server routes, or patch a model.

```diff
# comfy.ldm.lightricks.model (PR #11632, v0.7.0 -> v0.8.0)
- def precompute_freqs_cis(...)       # broke ComfyUI-TeaCache & ComfyUI-MagCache (#11660)
+ def _precompute_freqs_cis(self, ..) # grep still finds the string, AST knows it is gone

# comfy.ops.pick_operations (PR #11000, v0.3.77 -> v0.4.0)
- pick_operations(..., scaled_fp8=...)
+ pick_operations(weight_dtype, compute_dtype, load_device=..., disable_fast_fp8=..., fp8_optimizations=..., model_config=...)
```

- **Removed symbols (`ImportError`).** `comfy.ldm.lightricks.model.precompute_freqs_cis` broke ComfyUI-TeaCache and ComfyUI-MagCache on 2026-01-05 ([Comfy-Org/ComfyUI#11660](https://github.com/Comfy-Org/ComfyUI/issues/11660), still open). The same shape hit `comfy.ldm.minimax.model.time_shift_slope` on 2026-08-06 ([T8mars/comfyui-minimax-h3-blockcache-T8#1](https://github.com/T8mars/comfyui-minimax-h3-blockcache-T8/issues/1)).
- **Signature drift (`TypeError`).** Core adds or drops a parameter, a pack keeps calling with the old shape or shipping its own replacement, and the workflow dies mid-run: `calculate_weight() got an unexpected keyword argument 'intermediate_dtype'` ([Comfy-Org/ComfyUI#5355](https://github.com/Comfy-Org/ComfyUI/issues/5355)), `WanAttentionBlock.forward` / `context_img_len` ([#12134](https://github.com/Comfy-Org/ComfyUI/issues/12134)), and `patched_forward_orig` / `timestep_zero_index` ([#13136](https://github.com/Comfy-Org/ComfyUI/issues/13136)).
- **Why grep does not work here.** PR #11632 deleted the module-level `def precompute_freqs_cis(...)` and added a private `_precompute_freqs_cis` *method* on the model class. The substring still appears twice in that file on master today, so grep reports SAFE and is wrong. `comfy-import-guard` builds the importable-name set from top-level `ast.FunctionDef` / `AsyncFunctionDef` / `ClassDef` / `Assign` / `AnnAssign` / `ImportFrom` nodes only.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## Pipeline

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/pipeline-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/pipeline-light.svg">
  <img alt="comfy-import-guard 5-stage analysis pipeline" src=".github/assets/pipeline-dark.svg" width="100%">
</picture>

1. Check each pack for vendored `comfy/` or `comfy_api/` packages (`SKIPPED`) and pack-local modules (`server`, `nodes`, `execution`, `folder_paths`) that shadow core top-level names.
2. `ast.walk` every `.py` in each pack. Collect `from <core> import x`, plain `import <core>.x as z` plus attribute chains rooted at those aliases, and `getattr(<core>, "literal")` across `comfy`, `comfy_api`, `comfy_execution`, `comfy_extras`, `folder_paths`, `execution`, `server`, and `nodes`, while ignoring relative imports (`from . import server`). Also collect every direct call into those chains (positional count, keyword names, `*`/`**` spreads) and every monkeypatch assignment whose replacement is a function or lambda defined in the same file.
3. `git show <ref>:<module>` for each referenced module, parse it, and build the set of names bound at module scope, conservatively following explicit static re-exports (`from .sub import ...`, `from pkg import ...`, and internal `*` re-exports) while treating dynamic `def __getattr__` modules as `UNRESOLVABLE`. Existence probing uses one cached `git ls-tree -r` listing per ref, so a check costs one listing plus one read per module it actually opens.
4. Anything referenced but not bound is a break. `git log -S'\bsymbol\b' --pickaxe-regex` finds the commit that changed it; `git tag --contains` turns that into a release boundary.
5. For call sites and monkeypatches, resolve the real parameter list at the ref (following re-exports, through one class level, and against `__init__` or plain base-less `@dataclass` fields when the target is a class), try to bind the call against it, and diff the replacement's parameters against it. The same pickaxe walk then names the commit where the signature changed.

Only the public ComfyUI git repository is used. No API, no token, no account.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## Telemetry

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/metrics-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/metrics-light.svg">
  <img alt="comfy-import-guard measured telemetry" src=".github/assets/metrics-dark.svg" width="100%">
</picture>

Measured before shipping signature checks on 20 real popular packs (Impact-Pack, KJNodes, Manager, WAS suite, IPAdapter_plus, VideoHelperSuite and friends: 1,273 Python files, 1,116 checkable `comfy.*` call sites, 10 monkeypatches): 2 findings, both true on hand-verification against the pack and ComfyUI source, 18 of 20 packs silent. The `pick_operations` finding is a live `TypeError` in Easy-Use's BrushNet path. Across the same 20-pack corpus, signature constraints changed no derived range while closing the kwarg hole.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## Reference

<details>
<summary><strong>Commands: check &amp; signature checks</strong></summary>

Against a set of packs with real breakage:

```text
$ comfy-import-guard check --comfy-dir /scratch/comfy
comfy-import-guard check
  install : /scratch/comfy/custom_nodes
  target  : origin/master (bd34f338a)

[!!] ComfyUI-MagCache  WILL BREAK
     3 python file(s), 21 comfy.* reference(s)
       MISSING  comfy.ldm.lightricks.model.precompute_freqs_cis
                nodes.py:13  (from)
                removed by f2b002372 in PR #11632 on 2026-01-05
                last good v0.7.0, first bad v0.8.0
       MISSING  comfy.ldm.lightricks.model.precompute_freqs_cis
                nodes_calibration.py:13  (from)
                removed by f2b002372 in PR #11632 on 2026-01-05
                last good v0.7.0, first bad v0.8.0

[!!] ComfyUI-TeaCache  WILL BREAK
     8 python file(s), 12 comfy.* reference(s)
       MISSING  comfy.ldm.lightricks.model.precompute_freqs_cis
                nodes.py:12  (from)
                removed by f2b002372 in PR #11632 on 2026-01-05
                last good v0.7.0, first bad v0.8.0

[??] comfyui-minimax-h3-blockcache-T8  WARN
     5 python file(s), 34 comfy.* reference(s)
       SOFT     comfy.ldm.minimax.model.time_shift_slope  nodes.py:15 (guarded by try/except)
       SHIM     comfy.model_prefetch.cleanup_prefetched_modules  nodes.py:96
                missing required argument 'comfy_modules'; another call to it in this file binds, so this looks like a version shim
     note: 1 guarded reference(s) that would fail; 1 version-shim call(s) that do not bind here

3 pack(s): 2 will break, 0 safe, 1 warn, 0 skipped; 3 breaking reference(s)
Run `comfy-import-guard blame <module.Symbol>` for the commit that removed it.
```

`--target` takes any ref: a tag (`v0.31.0`), a sha, or `origin/master` (default). Pass `--roots` to narrow checks to a comma-separated subset of ComfyUI core roots (`comfy`, `comfy_api`, `comfy_execution`, `comfy_extras`, `folder_paths`, `execution`, `server`, `nodes`).

Packs that import `comfy_api.latest` in non-test files emit a `LATEST` (`V3_LATEST_API`) warning under `WARN`, citing ComfyUI's V3 migration warning that `latest` receives breaking changes without notice (use a versioned module such as `comfy_api.v0_0_2` instead). Packs that define their own top-level `server.py`, `nodes.py`, `execution.py`, or `folder_paths.py` (or package directories), or use relative imports like `from . import server`, keep those local imports separate from ComfyUI core.

Real signature-check output against ComfyUI-Easy-Use at master (import rows elided):

```text
[!!] ComfyUI-Easy-Use  WILL BREAK
     99 python file(s), 449 comfy.* reference(s)
       ...
       BADCALL  comfy.ops.pick_operations
                py/modules/brushnet/__init__.py:676  (call)
                unexpected keyword argument 'scaled_fp8'
                upstream accepts (weight_dtype, compute_dtype, load_device=..., disable_fast_fp8=..., fp8_optimizations=..., model_config=...)
                parameter 'scaled_fp8' removed by 43071e3de in PR #11000 on 2025-12-05
                last good v0.3.77, first bad v0.4.0
       SIGDRIFT comfy.clip_vision.load_clipvision_from_sd  py/modules/kolors/loader.py:282
                replacement drops 'sd', 'prefix', 'convert_keys' present upstream
```

`BADCALL` is a call that cannot bind at the target ref: an unknown keyword with no `**kwargs`, too many positionals with no `*args`, or a now-required parameter missing. It raises `TypeError` the moment it runs, so it counts toward `WILL BREAK`. `SIGDRIFT` is a monkeypatch replacement that no longer accepts a parameter the upstream original has. Whether core passes that argument on your path is not statically decidable, so it grades `WARN`, not a break. Both name the commit that moved the signature, same as removals do.

A pack that supports several ComfyUI versions calls the same function with one arity per branch behind a `hasattr` probe. Exactly one branch binds at any given ref, so the other is dead code there, not a bug. Those are reported as `SHIM` under `WARN` rather than failing the build.

Silent by design: calls spreading `*args`/`**kwargs`, decorated targets or replacements, `functools.partial`, names the file rebinds to something else, calls guarded by `except TypeError`, and anything the alias machinery cannot resolve. `--no-signatures` turns the whole pass off.

</details>

<details>
<summary><strong>Commands: blame &amp; blame --param</strong></summary>

Who moved a parameter:

```text
$ comfy-import-guard blame comfy.lora.calculate_weight --param intermediate_dtype
comfy.lora.calculate_weight  parameter 'intermediate_dtype'
  added         : c26ca2720
  commit        : Move calculate function to comfy.lora
  changed on    : 2024-08-22T17:12:00-04:00
  last good tag : v0.1.0
  first bad tag : v0.1.1
```

Same walk as plain `blame`, but presence means "is a parameter of that def" rather than "is bound at module scope". It takes a class path too, so `blame comfy.ldm.wan.model.WanAttentionBlock.forward --param context_img_len` answers the #12134 question directly.

Who removed a symbol:

```text
$ comfy-import-guard blame comfy.ldm.minimax.model.time_shift_slope
comfy.ldm.minimax.model.time_shift_slope
  (from ledger; pass --no-ledger to re-derive from git)
  removed in    : bdcb886a4
  commit        : Fix sampler issues for audio with minimax, support more samplers. (#15243)
  pull request  : Comfy-Org/ComfyUI#15243
                  https://github.com/comfyanonymous/ComfyUI/pull/15243
  removed on    : 2026-08-06T13:36:34-07:00
  last good tag : v0.30.2
  first bad tag : v0.31.0
  known packs   : comfyui-minimax-h3-blockcache-T8
```

The shipped `ledger.json` answers instantly and offline for known removals. Anything not in it is derived from git and can be written back with `--record`:

```text
$ comfy-import-guard blame comfy.ldm.lightricks.model.precompute_freqs_cis --no-ledger
comfy.ldm.lightricks.model.precompute_freqs_cis
  removed in    : f2b002372
  commit        : Support the LTXV 2 model. (#11632)
  pull request  : Comfy-Org/ComfyUI#11632
                  https://github.com/comfyanonymous/ComfyUI/pull/11632
  removed on    : 2026-01-05T01:58:59-05:00
  last good tag : v0.7.0
  first bad tag : v0.8.0
  introduced in : 5e16f1d24  (2024-11-22)
```

</details>

<details>
<summary><strong>Commands: derive-requires</strong></summary>

For pack authors. Finds the oldest ComfyUI release that satisfies your pack, and the first release that stops satisfying it. A release satisfies the pack when every symbol it references exists **and** every call it makes still binds, so a floor is never lower than the ComfyUI that first accepted your call.

```text
$ comfy-import-guard derive-requires ./ComfyUI-TeaCache
derive-requires: ComfyUI-TeaCache
  8 python file(s), 11 hard comfy.* reference(s)
  already removed at head:
    comfy.ldm.lightricks.model.precompute_freqs_cis  (nodes.py:12)
  floor set by  : comfy.ldm.flux.layers.apply_mod
  probed 8 release tag(s)

Paste under [tool.comfy] in the pack's pyproject.toml:

  requires-comfyui = ">=0.3.25,<0.8.0"
```

The upper bound only appears when the pack references something that is already gone. A healthy pack gets a plain floor:

```text
$ comfy-import-guard derive-requires ./tests/packs/recent_pack
derive-requires: recent_pack
  1 python file(s), 2 hard comfy.* reference(s)
  floor set by  : comfy.ldm.minimax, comfy.ldm.minimax.model
  probed 8 release tag(s)

Paste under [tool.comfy] in the pack's pyproject.toml:

  requires-comfyui = ">=0.30.0"
```

A keyword argument alone can set the floor. `comfy.utils.load_torch_file` has existed since the beginning, but its `return_metadata` parameter only landed in v0.3.20, so a pack passing it does not work on anything older:

```text
$ comfy-import-guard derive-requires ./uses-new-kwarg
derive-requires: uses-new-kwarg
  1 python file(s), 2 hard comfy.* reference(s), 1 call site(s)
  floor set by  : comfy.utils.load_torch_file (call)
  probed 8 release tag(s)

Paste under [tool.comfy] in the pack's pyproject.toml:

  requires-comfyui = ">=0.3.20"
```

Presence alone would have said `>=0.0.1` there, which installs onto a ComfyUI where that call raises `TypeError`. The reverse works too: passing a parameter that upstream has since dropped produces a ceiling, so a pack calling `pick_operations(..., scaled_fp8=...)` derives `>=0.2.4,<0.4.0` with no removed symbol involved at all.

Pass `--no-signatures` to derive from imports alone. Signature checks cost roughly 60% more time on the largest pack measured (21s to 34s), and nothing noticeable on small ones.

`requires-comfyui` is the [Comfy Registry field](https://docs.comfy.org/registry/specifications) that tells ComfyUI-Manager which ComfyUI versions your node supports.

</details>

<details>
<summary><strong>Commands: crawl &amp; board output</strong></summary>

For anyone who needs the picture past their own install. Walks the public [Comfy Registry](https://docs.comfy.org/registry/specifications) node listing, pulls each pack's latest `node.zip` from the CDN, and puts it through the same pipeline `check` and `derive-requires` use, pinned to one ComfyUI ref. No account, no token, no key.

```text
$ comfy-import-guard crawl --limit 20 --out .tmp-board
comfy-import-guard: listing packs from https://api.comfy.org ...
  [1/20] uiiiaiii-toolkit  skipped: no published version in the registry
  [2/20] comfyui_fill-nodes 2.28.6  >=0.18.0  (271 file(s), 55 ref(s))
  [3/20] crypswolfy69-nodes  skipped: no published version in the registry
  [4/20] ComfyUI-DashscopeImage  skipped: no published version in the registry
  [5/20] muse-minimax-h3-unified-loader 1.2.0  no range derived  (6 file(s), 0 ref(s))
  [6/20] ComfyUI-Geeky-Kokoro-TTS  skipped: no published version in the registry
  [7/20] fastloramaster  skipped: no published version in the registry
  [8/20] comfygit-manager 0.3.0  no range derived  (99 file(s), 0 ref(s))
  [9/20] msch-slideshow-forge 0.1.0  >=0.0.1  (16 file(s), 2 ref(s))
  [10/20] voxcpm_sm  skipped: archive holds no Python files
  [11/20] comfyui-modelrouter  skipped: no published version in the registry
  [12/20] comfyui-teskors-utils 1.1.0  no range derived  (16 file(s), 0 ref(s))
  [13/20] ComfyUI-988 1.2.1  >=0.0.1  (25 file(s), 17 ref(s))
  [14/20] contextanchoredtilerefine 1.6.1  >=0.18.0  (12 file(s), 27 ref(s))
  [15/20] CharacterFaceSwap  skipped: no published version in the registry
  [16/20] comfyui-sceneweaver 0.4.0  no range derived  (17 file(s), 0 ref(s))
  [17/20] rgthree-comfy 1.0.2608210019  >=0.0.1  (45 file(s), 8 ref(s))
  [18/20] cinespatial 0.1.4  no range derived  (3 file(s), 0 ref(s))
  [19/20] ComfyUI-llamacpp-helper  skipped: no published version in the registry
  [20/20] comfyui-fal-gateway 0.5.0  no range derived  (77 file(s), 0 ref(s))
crawl: 20 pack(s) from api.comfy.org, ComfyUI @ origin/master (b0f4b7b29)
  analysed 11, skipped 9
  breaks at origin/master: 0
  registry declares a range: 2   derived by us: 5
  of those, 0 agree, 1 disagree, 0 not comparable
wrote .tmp-board\board.json, .tmp-board\board.md
```

`board.md` is the human summary. Packs that break at the pinned ref come first, with the gone symbol and its file and line, then packs whose declared range is disputed, then the rest by how much `comfy.*` they touch:

| pack | version | refs | registry declares | derived here | agreement |
| --- | --- | ---: | --- | --- | --- |
| [contextanchoredtilerefine](https://github.com/Blakeem/ComfyUI-ContextAnchoredTileRefine) | 1.6.1 | 27 | `>=0.3.45` | `>=0.18.0` | disagree |
| [comfyui_fill-nodes](https://github.com/filliptm/ComfyUI_Fill-Nodes) | 2.28.6 | 55 | - | `>=0.18.0` | registry-silent |
| [ComfyUI-988](https://github.com/kajan988/ComfyUI-988) | 1.2.1 | 17 | - | `>=0.0.1` | registry-silent |
| [comfyui-sceneweaver](https://github.com/EnragedAntelope/comfyui-sceneweaver) | 0.4.0 | 0 | `>=0.25.0` | - | not-derived |

`board.json` is the same run for machines, with the registry's own `supported_comfyui_version` recorded verbatim:

```json
{
  "id": "contextanchoredtilerefine",
  "publisher": "blake",
  "name": "Context-Anchored Tile Refine",
  "version": "1.6.1",
  "repository": "https://github.com/Blakeem/ComfyUI-ContextAnchoredTileRefine",
  "downloads": 78,
  "status": "analysed",
  "skipReason": null,
  "registry": {
    "supportedComfyuiVersion": ">=0.3.45",
    "declaredIn": "version"
  },
  "pythonFiles": 12,
  "unparseable": [],
  "hardReferences": 27,
  "callSites": 23,
  "derived": {
    "range": ">=0.18.0",
    "line": "requires-comfyui = \">=0.18.0\"",
    "floorTag": "v0.18.0",
    "ceilingTag": null,
    "determinedBy": [
      "comfy.model_management.intermediate_dtype"
    ]
  },
  "verdictAtRef": "SAFE",
  "removedAtRef": [],
  "unbindableAtRef": [],
  "breaksAtRef": false,
  "agreement": "disagree",
  "disagreement": "floor: registry says >=0.3.45, usage implies >=0.18.0",
  "note": null
}
```

When the two disagree the board says so and stops there. It does not pick a winner: the declared range is what the publisher committed to, the derived one is what the pack's `comfy.*` usage actually needs, and which is wrong is a judgement call about the pack.

Archives are cached under the same cache directory as the ComfyUI clone, keyed by publisher, pack, and version. A checkpoint in `--out` holds the pinned ref, the pack selection, and every finished record, so an interrupted, rate-limited, or killed run resumes where it stopped. 429 and 5xx back off (honouring `Retry-After`) before giving up on a pack. Budget disk for it: 20 packs came to 13 MB, so the whole registry is several gigabytes of archives. Delete `packs/` under the cache directory to reclaim it.

Because the ref, the selection, and the timestamp are pinned at the start of a run, re-running a finished crawl into the same `--out` rewrites the same `board.json` byte for byte. Pass `--fresh` to discard the checkpoint and redo the work. Exit code is 1 when any pack breaks at the ref, 0 otherwise.

</details>

<details>
<summary><strong>HTTP route</strong></summary>

Installed as a node pack, it adds one read-only route:

```text
GET /comfy_import_guard/report?target=origin/master
```

It returns the same JSON as `check --json` for the running install. It is deliberately offline: it uses whatever clone the CLI already made and never downloads anything from inside the server process. If no clone exists yet it returns `{"ok": false, "hint": "..."}` telling you which command to run once.

</details>

<details>
<summary><strong>Configuration flags &amp; verdicts</strong></summary>

| flag | effect |
| --- | --- |
| `--comfy-dir` | ComfyUI install root, or a `custom_nodes` directory directly |
| `--target` | ref to resolve against (tag, sha, `origin/master`) |
| `--pack NAME` | check only these packs (repeatable) |
| `--roots ROOTS` | limit tracking on `check`, `derive-requires`, and `crawl` to comma-separated core roots |
| `--param NAME` | on `blame`: attribute a parameter of the symbol instead of the symbol |
| `--cache-dir` | where the ComfyUI clone lives |
| `--ledger` | alternate `ledger.json` |
| `--no-signatures` | on `check`: skip the signature pass. On `derive-requires`: derive from symbol presence only |
| `--strict` | on `check`: exit 1 when any pack warns as well, not only when one will break |
| `--offline` | never touch the network; answer from the existing clone and the ledger |
| `--no-update` | skip the `git fetch` before checking |
| `--out DIR` | on `crawl`: where `board.json` and `board.md` go. Required |
| `--limit N` | on `crawl`: how many packs to take, in registry order. `0` means all of them |
| `--min-downloads N` | on `crawl`: ignore packs below a download count |
| `--max-zip-mb N` | on `crawl`: refuse an archive bigger than this rather than expanding it |
| `--fresh` | on `crawl`: ignore the checkpoint in `--out` and start the run over |
| `--json` | machine-readable output for every command |
| `--quiet` | suppress progress notes on stderr |

Global flags work before or after the subcommand.

| verdict | meaning |
| --- | --- |
| `SAFE` | every reference resolves and every checkable call binds at the target ref |
| `WILL BREAK` | an unguarded reference is gone (`MISSING`), or a call cannot bind (`BADCALL`); exit code 1 |
| `WARN` | only guarded (`try/except`) references fail, a monkeypatch is behind the upstream signature (`SIGDRIFT`), a call is a version shim (`SHIM`), a non-test file imports `comfy_api.latest` (`V3_LATEST_API`), or something could not be resolved statically |
| `SKIPPED` | the pack vendors its own `comfy/` or `comfy_api/` package, so it resolves pack-locally |

</details>

<details>
<summary><strong>Limitations</strong></summary>

- **Static only.** It never imports a pack and never runs one. A pack that builds an import name at runtime out of non-literal strings is invisible to it.
- **`from <core>.x import *`** is reported as unresolvable, not guessed, except internal star re-exports resolved across ComfyUI's own source.
- **Attribute chains are best-effort.** `comfy.samplers.KSampler.SAMPLERS` is checked as far as `KSampler`; class internals are not tracked.
- **Bindings are lexical, not execution-flow analysis.** References, calls and monkeypatches share scope-aware import and alias tracking. Parameters, local imports and assignments do not leak into sibling functions. Lambdas, comprehensions and class bodies have separate bindings; methods do not inherit bare names from the class namespace. Defaults and decorators use the enclosing scope. Conflicting writes invalidate a name throughout its own scope, regardless of statement order. Branch-dependent bindings and `global`/`nonlocal` rebinding stay conservative and can hide real findings rather than invent hard failures. Read-only `global`/`nonlocal` declarations resolve to their owning scope; writes invalidate only that owner. Wildcard imports make their scope's aliases and reflection builtins uncertain. Annotation-only declarations do not replace module/class values, and annotated assignments can preserve saved aliases. Deferred annotations, function-local variable annotations and lazy type alias expressions or type-parameter bounds are not treated as eager call sites.
- **Signature checks cover parameter lists, not behaviour.** A changed return type, a changed default value, or changed semantics behind an unchanged parameter list are all still invisible. Calls that spread `*args`/`**kwargs`, decorated targets or replacements (except plain base-less `@dataclass` classes), `functools.partial`, dynamic `__getattr__` targets, and calls on instances (rather than through the module or class) are deliberately silent: a wrong `TypeError` prediction is worse than a missed one.
- **Files this interpreter cannot parse are counted and printed**, never silently skipped. If you see `UNPARSED`, the pack uses syntax newer than your Python and that file was not analysed.
- **A board is one ref and one moment.** `crawl` records the ComfyUI sha it pinned and the registry's pack list as it stood. Comparing two boards means comparing two runs at the same ref, not re-reading an old one.
- **`~=` is not compared.** The registry's specification page describes `~=` as a plain minimum, PEP 440 makes it a bounded range, and packs in the wild use both readings. A declared `~=` is recorded verbatim and marked `not-comparable` rather than resolved one way.
- **`crawl` needs the network.** `--offline` is refused rather than quietly producing a board from whatever happens to be cached.
- **Not a dependency checker.** pip conflicts belong to ComfyUI-Manager. No auto-fixing, no runtime import hooks, no model downloads.

</details>

<details>
<summary><strong>Tests &amp; publishing</strong></summary>

```bash
pip install pytest
python -m pytest tests -q
```

308 tests (on Python 3.11: 304 passed, 4 Python 3.12+ syntax tests skipped). They assert against live public ComfyUI history rather than recorded fixtures: the real commits `f2b002372` and `bdcb886a4`, the real tags `v0.7.0`/`v0.8.0` and `v0.30.2`/`v0.31.0`, the real parameter additions behind issues #5355 and #12134 (`c26ca2720` and `0d720e436`), and the real `return_metadata` boundary at v0.3.20 that the derived floor must respect. They need `git` and a one-time clone, and skip cleanly if neither is available.

The `crawl` tests are the exception and are fully offline: a fixture server on localhost serves the node listing, the version records, and the `node.zip` archives, and can be told to return 429s, 503s, 404s, an archive with no length header, or a dropped connection, so the backoff, the size cap, the checkpoint, and the resume are all exercised without touching api.comfy.org.

`pyproject.toml` is already registry-shaped. Before `comfy node publish`, set `[tool.comfy] PublisherId` to your Comfy Registry publisher ID (the placeholder is a GitHub handle, not a verified publisher ID) and confirm the `Icon` URL resolves once the repo is public.

</details>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg">
  <img alt="" src=".github/assets/divider-dark.svg" width="100%">
</picture>

## License

MIT
