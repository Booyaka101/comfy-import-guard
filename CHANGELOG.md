# Changelog

## 1.6.2 - 2026-12-26

- Normalize author and copyright metadata to `Christo Bosch <cbosch101@gmail.com>` in
  `pyproject.toml` and `LICENSE` (#14).
- Update `.github/workflows/publish-registry.yml` to skip duplicate Comfy Registry uploads
  when the exact `project.version` already exists unless `force` is passed via
  `workflow_dispatch` (#15).

## 1.6.1 - 2026-12-26

- Exclude `tests/` from the PyPI sdist (`pyproject.toml` `[tool.hatch.build.targets.sdist]`)
  so test-only fixtures and helpers no longer ship inside source distributions.
- Add `.comfyignore` to exclude `tests/`, `.github/`, `.gitattributes`, and
  `.gitignore` from Comfy Registry `node.zip` archives packaged by `comfy-cli` /
  `publish-node-action`.
- Ship the test-suite cleanup from #12 (replace `exec(compile(...))` with
  `importlib.util.spec_from_file_location` in `tests/test_collisions_and_shims.py`).

## 1.6.0 - 2026-12-20

- Add cross-pack monkeypatch collision graph over tracked ComfyUI core targets
  (`comfy.*` and active core roots) in `scopes.py`, `extract.py`, `report.py`,
  and `cli.py`, capturing `Assign`, `AnnAssign`, `AugAssign`, and literal
  builtin `setattr` writes (including decorated functions, `functools.partial`,
  and imported callables) while respecting lexical shadowing, wildcards, and
  shadowed builtins. Surface multi-pack collisions in `check` JSON output
  (`monkeypatch_collisions`, per-pack `collisions`, `totals.monkeypatch_collisions`),
  promote colliding `SAFE` packs to `WARN`, and print `COLLIDE` entries plus the
  collision graph summary in CLI output.
- Add minimal `inspect.signature` and `hasattr` AST compatibility shim synthesis
  for proven `BADCALL` and `SIGDRIFT` findings in `signature.py` and `blame.py`
  (`CompatibilityShim`, `synthesize_badcall_shim()`, `synthesize_sigdrift_shim()`,
  `synthesize_blame_shim()`), verified via closed-loop `verify_shim()` re-check
  (parsing and re-analyzing the generated shim to confirm zero syntax errors and
  zero remaining hard `BADCALL`/`SIGDRIFT` findings). Expose verified shims in
  `check` and `blame --param` JSON output and via `--shims` / `--shim` CLI flags.

## 1.5.0 - 2026-12-07

- Expand AST extraction, symbol resolution, signature checks, `blame`,
  `derive-requires`, and `crawl` from `comfy.*` to all ComfyUI core roots:
  `comfy`, `comfy_api`, `comfy_execution`, `comfy_extras`, `folder_paths`,
  `execution`, `server`, and `nodes`.
- Disambiguate pack-local shadows (`server.py`/`server/`, `nodes.py`/`nodes/`,
  `execution.py`/`execution/`, `folder_paths.py`/`folder_paths/`) and ignore
  relative imports (`from . import server`) so local helper modules do not
  trigger false positives. Skip packs that vendor `comfy/` or `comfy_api/`
  independently.
- Follow explicit re-exports (`from .sub import ...`, `from pkg import ...`,
  and internal `*` re-exports honoring static `__all__`) conservatively across
  core modules and `__init__.py`, including `comfy_api.v0_0_2` aliases
  (`ComfyExtension`, `io.Schema`, `io.NodeOutput`) across tags since `v0.3.48`.
  Missing core re-export targets fail with `MODULE_MISSING`, while modules
  exposing `def __getattr__` resolve unknown attributes as `UNRESOLVABLE`.
- Extend signature checking and `blame --param` through re-exports (including
  matching conditional branches and nested class aliases) and plain base-less
  `@dataclass` definitions (supporting `io.Schema(...)` parameter binding).
- Add non-fatal `V3_LATEST_API` (`WARN`) diagnostics in terminal summaries and
  JSON output (`warnings`, `v3_latest_warnings`, crawl `warningsAtRef`,
  `v3LatestWarnings`, and `board.md`) when non-test pack files import
  `comfy_api.latest` directly instead of versioned `comfy_api.v0_0_2`.
- Add `--roots` on `check`, `derive-requires`, and `crawl`, add per-root counts
  (`references_by_root`, crawl `referencesByRoot`) and `local_modules` metadata,
  and derive `requires-comfyui` floors for `comfy_api` and `comfy_execution`.

## 1.4.0 - 2026-11-02

- Harden scope tracking against wildcard imports and resolve `global`/`nonlocal`
  reads and writes to the correct owner without invalidating unrelated locals.
- Preserve annotated callable aliases and module/class annotation-only values.
  Exclude postponed annotations, function-local variable annotations and lazy
  generic bounds from eager call extraction. Add 17 adversarial review cases.

- Track ComfyUI imports, saved callable aliases and replacement functions by
  lexical scope instead of file-wide maps. A parameter or local assignment no
  longer hides real calls elsewhere, and function-local imports no longer create
  false references in sibling functions or module code.
- Apply the same bindings to attribute references, literal `getattr`, calls,
  assignment monkeypatches and literal `setattr`. Respect function and lambda
  parameters, closure bindings, class/method boundaries, comprehension targets,
  pattern captures and shadowed reflection builtins.
- Keep conflicting writes and external rebinding conservative, without importing
  pack code or adding runtime dependencies. Add scope regressions including
  saved aliases, replacement signatures, source locations and guarded calls.

## 1.3.0 - 2026-10-04

Speed and honesty. The analysis was right but paid one git process per
existence question, and a few failure paths were silent when they should have
said something.

- **One tree listing per ref.** Resolution probes module prefixes in bursts -
  every dotted reference walks longest-prefix-first and asks "is there a file
  here" once per step - and each of those used to spawn its own `git show`
  (or `git cat-file` for a directory). `Repo` now holds one cached
  `git ls-tree -r` listing per ref: the first miss loads it, every later
  existence question for that ref is a set lookup. On a pack referencing 30
  distinct `comfy.*` modules, the spawn count for a full check drops from 71
  git processes to 25 with identical verdicts, and the saving grows with how
  many distinct modules an install touches. `crawl` benefits most, since its
  resolver is shared across every pack in the run. Refs that only ever hit -
  blame walking candidate commits - never load the listing and pay nothing.
- **`check` shows progress.** Each pack prints one line to stderr
  (`[3/12] ComfyUI-TeaCache  SAFE`) as it finishes, the same shape `crawl`
  already uses, so a big install no longer sits silent until the end. stdout
  and `--json` are unchanged and `--quiet` suppresses it.
- **A `--pack` filter that matches nothing is an error, not a quiet success.**
  `check --pack typo` used to print "no custom-node packs found", exit 0, and
  look like a pass in CI. It now exits 2 and names the packs that are
  actually installed. A typo alongside a real match is a warning on stderr;
  the real match is still checked and still sets the exit code.
- **A failed refresh says so.** `git fetch` failing during `update()` used to
  be swallowed (deliberately: answer from the clone that exists), which
  presented last week's `origin/master` as today's. It still answers, but now
  warns on stderr that it is answering from the refs already fetched, with
  git's reason. `--quiet` keeps it silent.
- **The HTTP route no longer calls a deprecated asyncio API.** The report
  handler ran its synchronous check through `asyncio.get_event_loop()`;
  inside a coroutine that is `asyncio.get_running_loop()`, which is what it
  now uses.
- **Output cannot die on a pack name.** A redirected stdout on Windows
  encodes with the locale codec, and one non-ASCII custom-node or registry
  name would end a run with `UnicodeEncodeError`. The CLI now reconfigures
  stdout and stderr with `errors="replace"`: an unprintable name renders with
  a replacement character instead of killing the report.
- **`except* ImportError` now softens an import.** Exception-group handlers
  (`ast.TryStar`, Python 3.11+) guard an import exactly like `except`
  does, but the softness walk only looked at `ast.Try`, so a pack written
  with `except*` got a false WILL BREAK from a guard its author wrote on
  purpose. The exported-name collector had the same blind spot and now
  descends `except*` blocks too.
- **The two halves of the engine agree on what "module scope" means.**
  Presence checking (`exported_names`) descends top-level
  `with`/`for`/`while` blocks because names bound there still bind at module
  scope; the signature lookup (`_find_def`) only descended `if`/`try`. A
  `def` under a top-level `with` was PRESENT to the import check and
  UNRESOLVED to the signature check, so calls to it silently escaped binding
  checks. Both now walk the same set of blocks.
- **A pack that crashes the analyser is skipped, not fatal, in `crawl`.** An
  unexpected exception during one pack's analysis is recorded as that pack's
  skip reason and the crawl continues; a multi-hour registry run no longer
  dies on pack 4,000 of 5,667 because of a bug in this tool. Deliberate
  `GuardError`s still stop the run - a network that stays down through the
  backoff ends the crawl so the checkpoint can resume it, rather than
  skipping every remaining pack.
- **`check --strict` fails on WARN as well as WILL BREAK.** Exit code 1 is
  normally reserved for a guaranteed break; `--strict` makes a pack that only
  fails guarded, or that could not be fully resolved statically, fail CI too.

## 1.2.0 - 2026-09-21

A `crawl` subcommand, for the question this tool could answer but could not
reach: not "will my install survive" but "which packs in the registry are
already broken, and do their declared ComfyUI ranges match what they actually
use". It walks the public Comfy Registry listing, pulls each pack's latest
`node.zip` from the CDN, and puts it through the same extract, resolve,
signature and derive path `check` and `derive-requires` already use, pinned to
one ComfyUI ref.

From the first real run, 20 packs at `origin/master` (`b0f4b7b29`, registry
total 5667 packs): 11 analysed, 9 skipped, 0 breaking at that ref. 2 declared a
`supported_comfyui_version`, 5 had a range derived here, and of the packs where
both exist, 0 agreed and 1 disagreed. The disagreement is
`contextanchoredtilerefine` 1.6.1, which declares `>=0.3.45` while its use of
`comfy.model_management.intermediate_dtype` implies `>=0.18.0`. 8 of the 9
skips are packs with no published version in the registry, and 1 is an archive
holding no Python files.

- `crawl --out DIR` writes `board.json` and `board.md`. The JSON carries a
  `schemaVersion`, the run timestamp, the exact ref and sha, and one record per
  pack: publisher, name, version, the registry's `supported_comfyui_version`
  verbatim, the derived range and what determined it, the hard `comfy.*`
  reference count, and every already-removed symbol with its file and line. The
  markdown puts packs that break at the ref first, and links each pack to the
  repository the registry has on file for it.
- Where the registry's declared range and the derived one disagree, the record
  says so and names both. It does not pick a winner. The declared range is what
  the publisher committed to and the derived one is what the pack's usage
  needs, and which is wrong is a fact about the pack.
- `--limit`, `--min-downloads`, `--max-zip-mb` and `--fresh` shape the run.
  `--limit 0` takes the whole registry.
- Archives are cached beside the ComfyUI clone, keyed by publisher, pack and
  version. A checkpoint in `--out` holds the pinned ref, the pack selection and
  every finished record, so an interrupted or rate-limited run resumes instead
  of restarting. 429 and 5xx back off, honouring `Retry-After`.
- Because the ref, the selection and the timestamp are pinned when a run
  starts, re-running a finished crawl into the same `--out` reproduces
  `board.json` byte for byte. That is one mechanism serving both the resume
  requirement and the reproducibility one.
- A pack that cannot be analysed is skipped and counted, never fatal: a 404
  download, a 404 version record, an empty `downloadUrl`, an unpublished or
  deprecated latest version, a corrupt archive, a transfer that stops half way,
  an archive over the size cap, or an archive with no Python files in it. A pack with zero `comfy.*`
  references is analysed and recorded as having no range derived.

**Where the seam line was drawn.** A zip enters through the same file walk the
directory case uses, not a parallel one. `extract.py` grew a `PackSource`
protocol with a `DirectorySource` and a `ZipSource`; `iter_python_files` now
walks a source's member list and `scan_pack` takes either a directory path or a
source. Everything downstream (`resolve`, `signature`, `derive`, `report`) was
left alone, because none of it ever knew where the bytes came from.
`report._check_pack` was renamed to `check_pack` and made source-aware so
`crawl` calls the same function `check` does. The one thing deliberately not
merged is the pack selection loop: `registry.nodes_page` stays an HTTP
primitive and the limit, the download floor and the stopping rule live in
`crawl`, which is why `registry.iter_nodes` and `registry.total_nodes` were
deleted rather than left as a second pagination loop next to it.

Still stdlib plus `git`. The registry listing and the CDN are both public, so
`crawl` needs no account, token or key. It does need the network, and refuses
`--offline` rather than producing a board from whatever happens to be cached.

This release also carries 1.1.1 out to PyPI, which still showed 1.1.0. The
route hardening below ships with it.

## 1.1.1 - 2026-09-09

Hardening for the HTTP route. The `target` query parameter is the only
attacker-controlled input on it, and it reaches git only as a positional argv
token in a list, never through a shell. It is now validated at the route
boundary as well: a ref must start with an alphanumeric, so it can never be
read as a `-` option, and may hold only ref-safe characters with no whitespace
or shell metacharacters. Anything else returns 400 before git is invoked.

## 1.1.0 - 2026-08-29

Import success is necessary but not sufficient. The loudest custom-node
failure on the 2026 ComfyUI tracker is a TypeError, not an ImportError:
[#5355](https://github.com/Comfy-Org/ComfyUI/issues/5355) (a pack shipping an
outdated `calculate_weight` while core added `intermediate_dtype`),
[#12134](https://github.com/Comfy-Org/ComfyUI/issues/12134)
(`WanAttentionBlock.forward() got an unexpected keyword argument
'context_img_len'`) and [#13136](https://github.com/Comfy-Org/ComfyUI/issues/13136)
(`patched_forward_orig()` and `timestep_zero_index`, same shape again). This
release checks for that class statically.

- `check` now binds every direct `comfy.*` call site against the real
  parameter list at the target ref. A call that cannot bind (unknown keyword,
  too many positionals, a now-required parameter missing) is reported as
  `BADCALL` and counts toward WILL BREAK, because it raises TypeError the
  moment it runs.
- `check` also compares monkeypatch replacements (`comfy.x.f = my_f`,
  `setattr(comfy.x, "f", my_f)`, lambdas included) against the upstream
  parameter list. A replacement that no longer accepts a parameter the
  upstream original has is reported as `SIGDRIFT` and grades WARN, because
  whether core passes that argument on your path is not statically decidable.
- Both verdicts run through the same blame machinery as removals: the report
  names the commit that moved the signature, its PR, and the release boundary.
- Calls or replacements involving `*args`/`**kwargs`, decorated targets or
  replacements, `functools.partial`, and anything the alias machinery cannot
  resolve stay silent by design. A target module that fails to parse at the
  ref is counted, never silently passed.
- A call whose sibling in the same file binds is treated as a version shim and
  reported as `SHIM` under WARN, not as a break. Packs that support several
  ComfyUI versions probe with `hasattr` and call one arity per branch, so the
  branch that does not bind is dead code at that ref. Failing their build for
  it would punish exactly the packs handling compatibility properly.
- `except TypeError` around a call softens it, the same way `except
  ImportError` already softens an import. It does not soften imports.
- Names the file rebinds (a local `def`, a parameter, a loop target, a later
  import of the same name) are dropped from call checking. Presence checks can
  afford to be loose about shadowing and grade the result WARN; a call site
  cannot, because a bad bind is a hard failure.
- `derive-requires` now derives its range from signatures too. A release
  satisfies a pack only when every symbol resolves *and* every call binds, so
  passing a keyword that upstream added in v0.3.20 sets the floor there
  instead of at the symbol's much older birthday, and passing one upstream has
  since dropped produces a ceiling with no removed symbol involved. Across the
  20-pack corpus this changed no derived range, which is the point: it closes
  a hole without inflating anybody's floor.
- When no release can satisfy a pack, `derive-requires` now lists the
  conflicting requirements instead of only saying that none does.
- New `--no-signatures` flag on `check` and `derive-requires` turns the pass
  off, and `blame <symbol> --param <name>` attributes a parameter rather than
  a symbol.
- Measured before shipping on 20 real popular packs (1,273 Python files,
  1,116 checkable `comfy.*` call sites, 10 monkeypatches): 2 findings, both
  true on hand-verification against pack and ComfyUI source, 18 of 20 packs
  silent. One is a live TypeError in ComfyUI-Easy-Use's BrushNet path
  (`pick_operations` lost `scaled_fp8` in PR #11000).
- The check summary line now says "breaking reference(s)" instead of
  "missing symbol(s)", since a breaking row can now be a call, not a symbol.

## 1.0.0 - 2026-08-12

First release: `check`, `blame`, `derive-requires`, the shipped removal
ledger, and the read-only HTTP report route.
