# Task A — decompile_and_filter: reasoning log

## Scope

Implement `decompile_and_filter(apk_path, out_dir) -> str` per the contract in
`docs/02_contracts.md`:

- Run `jadx --no-replace-consts` on `apk_path` into `out_dir`.
- Delete known library packages from `out_dir/sources`.
- Return `out_dir/sources`.
- Raise `DecompileError` if jadx fails or produces no `.java`/`.kt` files.

Pure file processing, no AI calls. The only network access anywhere in this
task is the one-time install of the `jadx` binary itself (done once, below,
not performed by the library code at runtime).

## Installing jadx

This environment has no Android SDK and no package manager entry for jadx, but
GitHub releases are reachable directly (the GitHub *API*, e.g.
`api.github.com`, is NOT reachable from this shell session's proxy — a direct
`releases/download/...` asset URL is). Reproduction steps used:

```bash
# 1. Download a specific, pinned jadx release asset directly from GitHub
#    (skip api.github.com/releases/latest -- that host is blocked; the
#    release-asset download host is not).
curl -sL -o /tmp/jadx-1.5.1.zip \
  https://github.com/skylot/jadx/releases/download/v1.5.1/jadx-1.5.1.zip

# 2. Unzip to a fixed, non-repo location (not committed -- this is a tool
#    install, not project source).
mkdir -p /opt/jadx
cd /opt/jadx && unzip -q /tmp/jadx-1.5.1.zip
chmod +x bin/jadx bin/jadx-gui

# 3. Put it on PATH for this machine.
ln -sf /opt/jadx/bin/jadx /usr/local/bin/jadx

# 4. Verify.
jadx --version   # -> 1.5.1
```

Requirements: a JDK (OpenJDK 21 was already present in this image; jadx
itself just needs a modern JRE, 11+).

The code does **not** assume `jadx` is at `/opt/jadx/bin/jadx`. It resolves
the executable via (in order): a `JADX_PATH` environment variable if set,
then `shutil.which("jadx")` (PATH lookup — satisfied by the symlink above).
This keeps the library decoupled from exactly how/where jadx got installed,
so another environment (e.g. CI, or a teammate's machine) can install it
differently and just make sure `jadx` is on PATH or point `JADX_PATH` at it.

## Filtering approach

- `jadx` is invoked with `-d <out_dir>` (so it creates `out_dir/sources` and
  `out_dir/resources`) and `--no-replace-consts`, as the contract specifies.
- After jadx finishes, we walk `out_dir/sources` and delete any directory
  whose path (relative to `sources`) starts with one of a configurable list
  of "noise" package path prefixes — e.g. `androidx`, `kotlin`, `kotlinx`,
  `com/google`, `org/jetbrains`, `_COROUTINE`, `jspecify`, etc.
- The list (`DEFAULT_NOISE_PACKAGES`) is a plain, importable Python
  constant — a tuple of forward-slash package-path prefixes — defined at
  module level in `noise_packages.py`, separate from the core logic in
  `core.py`. `decompile_and_filter` accepts an optional `noise_packages`
  argument that defaults to `DEFAULT_NOISE_PACKAGES`, so a later task can:
  - extend the default list in place (edit `noise_packages.py`), or
  - pass its own list/set at the call site without touching `core.py` at all.
- Deletion is done by directory-prefix match on the path *relative to*
  `sources` (not substring match anywhere in the path), so e.g. a package
  genuinely named `com/google_analytics_clone` belonging to the app itself
  would NOT be deleted by a `com/google` prefix rule, because prefix
  matching is done on whole path segments, not raw string prefixes.
- Empty directories left behind after filtering are *not* specially pruned
  beyond what deleting matched subtrees naturally does — this keeps the
  function narrowly scoped to "delete known noise", not "prettify the tree".

## Error handling

`DecompileError` (defined in this package) is raised when:
- jadx is not found on PATH / via `JADX_PATH` (fails fast, clear message).
- jadx exits with a non-zero return code (stderr/stdout captured in the
  exception message, truncated to a reasonable length).
- jadx exits 0 but `out_dir/sources` does not exist, or exists but contains
  zero `.java`/`.kt` files after filtering noise packages is applied. (We
  check *after* filtering so that an APK that is 100% library code —
  nothing of the app's own — is correctly treated as "nothing useful
  produced", matching the contract's intent of returning app-only code.)

## Testing strategy — what's real vs. what's a fixture

This environment has no Android SDK (no `aapt`/`d8`/`dx`, no emulator, no way
to build a conventional signed release APK). Being honest about what that
means for test coverage:

1. **Filtering logic (pure, no jadx needed) — fully and genuinely unit
   tested.** `tests/decompile_filter/test_filtering.py` builds a fake
   "already decompiled" directory tree by hand (`.java`/`.kt` files under
   both noise packages like `androidx/...`, `kotlin/...`, `com/google/...`,
   `_COROUTINE/...` and app packages like `com/example/app/...`), calls the
   internal filtering function directly, and asserts exactly the noise
   subtrees are gone and the app subtree survives untouched. Also covers:
   custom/extended noise-package lists, a path that looks like noise as a
   substring but isn't at a path-segment boundary, and the "all files were
   noise -> zero app files remain" case.

2. **Real jadx invocation — genuinely tested, but against a minimal
   hand-built artifact, not a full signed release APK.** Building a real
   Android APK needs `aapt`/`d8` and an Android SDK, unavailable here.
   `jadx` itself, however, accepts `.jar`/`.class`/`.zip` content and will
   also happily process a `.apk`-named file whose contents are just a zip
   with `.class` files in it (jadx inspects contents, not the extension
   meaningfully beyond "treat as zip-like container"). So the integration
   test:
   - compiles a tiny real `.java` file with `javac`,
   - jars the resulting `.class` file with the standard `jar` tool,
   - copies/renames it to `<name>.apk`,
   - runs `decompile_and_filter()` against that file for real, invoking the
     real `jadx` binary as a subprocess, with no shortcuts/mocking,
   - asserts the returned path exists, contains the expected decompiled
     `.java` source with recognizable content, and that the function's
     jadx-failure path (`DecompileError`) is also exercised for real against
     a genuinely corrupt/non-zip input file.

   This exercises the real `jadx --no-replace-consts` subprocess, real
   stdout/stderr handling, and the real post-processing/filtering pipeline
   end-to-end. What it does **not** exercise: real Android-specific
   decompilation quirks (resources.arsc, AndroidManifest.xml binary XML,
   multidex, R8/ProGuard-obfuscated names, Android framework stub classes)
   since the fixture has none of that — only JVM bytecode decompilation.
   That gap can only be closed with a real built-and-signed APK, which
   needs the Android SDK/Gradle toolchain this sandbox does not have. If a
   real sample APK is available later (e.g. the project's own sample app
   from `docs/`), re-running the same integration test against it is a
   drop-in swap (same public function, same assertions).

3. Both test modules are run for real in this environment (not skipped) —
   see the "Test run" note appended after the self-review section below.

## Trade-offs / things intentionally left out

- No retries/timeouts tuning beyond a generous default subprocess timeout
  (jadx on a small input finishes in a couple of seconds; a real large APK
  could take minutes — the timeout is a constructor-ish parameter with a
  high default, not hardcoded unreachably low).
- No attempt to also filter `out_dir/resources` — the contract only
  mentions `out_dir/sources`, and `investigate()` (Task C) only reads the
  returned sources path.
- No special-casing of jadx warnings-as-errors; jadx frequently prints
  non-fatal `WARN`/`ERROR` lines to stdout for individual classes it
  partially fails to decompile while still exiting 0 and producing most of
  the tree. We treat jadx's own exit code, plus "did sources/ end up with
  at least one app `.java`/`.kt` file after filtering", as the correctness
  signal, rather than parsing jadx's log text.

## Self-review (against the task's checklist)

- **Does the function signature match exactly?** Yes:
  `decompile_and_filter(apk_path: str, out_dir: str) -> str` matches the
  contract. Extra keyword-only-by-convention parameters
  (`noise_packages`, `jadx_timeout_seconds`, `jadx_executable`) were added
  with defaults so the two-positional-argument call shape from the
  contract and from `docs/02_contracts.md` still works unchanged; nothing
  about the required signature changed.

- **Any unexpected network reachability from inside the filtering logic
  itself?** No. `core.py` only ever (a) checks the filesystem, (b) spawns
  the local `jadx` subprocess, and (c) deletes/walks local files. There is
  no `urllib`/`requests`/socket usage anywhere in `src/decompile_filter/`.
  The one and only network access for this whole task was the one-time,
  manual `jadx` zip download documented above, executed directly in this
  shell, not from within any committed code path. Confirmed by grep:
  `grep -rniE "http://|https://|socket|urllib|requests" src/decompile_filter/`
  returns no matches outside this REASONING.md's own install instructions.

- **Does it stay strictly inside `src/decompile_filter/` and a matching
  tests folder -- no edits anywhere else, especially not under `docs/`?**
  Confirmed via `git status --porcelain`: only `src/` and `tests/` show as
  untracked/changed; `docs/` and everything else is untouched.

- **Is the noise-filter list easily extensible by someone else later?**
  Yes: `DEFAULT_NOISE_PACKAGES` lives in its own module
  (`noise_packages.py`), is a plain tuple of strings, and
  `decompile_and_filter`/`filter_noise_packages` both accept an optional
  `noise_packages` override, so a caller can extend/replace the list
  without editing `core.py`.

No real problems were found in self-review, so no rewrite pass was needed
and no `ISSUE.md` was written.

## Test run (real, not claimed)

```
$ python3 -m pytest tests/decompile_filter -v
...
12 passed in 8.10s
```

All 12 tests passed for real in this environment, including the 3
integration tests in `test_jadx_integration.py` that invoke the actual
installed `jadx` 1.5.1 binary as a subprocess (no mocking of jadx itself).
Nothing is claimed to pass that wasn't actually run.
