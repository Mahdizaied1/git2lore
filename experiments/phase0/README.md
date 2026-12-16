# Phase 0 feasibility experiment

The smoke test creates a disposable offline Lore repository, writes a revision using Epic's Python SDK, shuts down the SDK, then verifies the revision using the standalone Lore CLI. It checks a binary payload containing CRLF, NUL and a non-UTF-8 byte, along with the message, timestamp, author, committer and a custom metadata key.

## Windows x64 setup

Run from the git2lore checkout in PowerShell. These commands put the environment and CLI under the system temporary directory. Each smoke test uses a fresh temporary repository.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$probeTools = Join-Path ([IO.Path]::GetTempPath()) 'git2lore-phase0-tools'
New-Item -ItemType Directory -Path $probeTools -Force | Out-Null
py -3.12 -m venv (Join-Path $probeTools 'venv')
$probePy = Join-Path $probeTools 'venv/Scripts/python.exe'
& $probePy -m pip --isolated install --index-url https://pypi.org/simple --only-binary=:all: `
    lore-vcs==0.16.0 cffi==2.1.1 pycparser==3.12
& $probePy -m pip check

$asset = 'lore-v0.16.0-x86_64-pc-windows-msvc.zip'
$archive = Join-Path $probeTools $asset
Invoke-WebRequest -Uri "https://github.com/EpicGames/lore/releases/download/v0.16.0/$asset" -OutFile $archive
if ((Get-FileHash -LiteralPath $archive).Hash -ne 'ec89e5a9112924f9c0c0add8b68f7121b6d093e6fbe30d778b8ab145b7664324') {
    throw 'Lore CLI ZIP checksum mismatch'
}
Expand-Archive -LiteralPath $archive -DestinationPath (Join-Path $probeTools 'cli') -Force
$probeLore = Join-Path $probeTools 'cli/lore.exe'
& $probePy -B experiments/phase0/smoke.py --lore $probeLore
```

Verified with Windows x64 build 26300, PowerShell 7.7.0, Git 2.44.0.windows.1, CPython 3.12.3 and pip 24.0. The shell's bare `python` resolved to Python 2.7, so setup explicitly uses `py -3.12`. The installed SDK distribution was `lore-vcs` 0.16.0 and both its bundled library and the standalone CLI reported `0.16.0+3224`. [PyPI release](https://pypi.org/project/lore-vcs/0.16.0/) · [Lore release](https://github.com/EpicGames/lore/releases/tag/v0.16.0)

## Verified API path

1. `Lore.repository_create` with `offline=True` creates an instance and a `main` branch. `Lore.branch_info` supplies the branch ID and the create event supplies the repository ID.
2. `Lore.storage_open` opens the instance's disk store. `Lore.storage_put` stores bytes under the repository ID and returns a content address.
3. `Lore.revision_tree_load` opens an empty tree at the zero hash. Resolve the root, then add the file node by address with `Lore.revision_tree_add`.
4. `Lore.revision_tree_metadata_set` sets typed values. The first revision requires the `branch` key with the branch ID as a context. `Lore.revision_tree_commit` takes the tree handle and commits to the branch encoded in the revision.
5. After close and shutdown, run `lore --offline --json revision info <hash>` to read metadata and `lore --offline --json revision sync <hash>` to materialize bytes. The smoke test checks that the file did not exist before sync.

The installed wheel exposes these methods on `lore.Lore` and equivalent wrappers under `lore.native`. It also exposes batch tree modify and delete methods. The tagged C header and implementation describe the released commit contract, including typed metadata, the branch key and timestamp stamping. The May proposal's signature still shows a branch argument. [Python SDK](https://github.com/EpicGames/lore-python) · [Tagged C header](https://github.com/EpicGames/lore/blob/v0.16.0/lore-capi/lore.h) · [Tagged commit implementation](https://github.com/EpicGames/lore/blob/v0.16.0/lore/src/revision_tree/commit.rs) · [Revision API proposal](https://github.com/EpicGames/lore/blob/v0.16.0/docs/proposals/2026-05-14-low-level-revision-api.md)

## Three-commit fixture

```powershell
$phaseRun = Join-Path ([IO.Path]::GetTempPath()) ('git2lore-linear-' + [guid]::NewGuid().ToString('N'))
& $probePy -B experiments/phase0/migrate_fixture.py --output $phaseRun
```

`migrate_fixture.py` requires a new directory and creates both `git` and `lore` inside it. It reads committed Git objects using `rev-list`, `ls-tree` and `cat-file`. The synthetic history adds files, edits a binary file, adds and edits a UTF-8 path, keeps a CRLF file unchanged and removes a file. The three Git commit IDs repeat across runs. The output `mapping.json` maps them to this run's Lore hashes and records a per-run fingerprint of the source Git directory, including its worktree and `.git` contents, checked before and after migration.

The writer stores the complete UTF-8 message in `message`, the Git committer's epoch milliseconds in `timestamp`, and `Name <email>` identities in `created-by` and `committed-by`. It stores the original commit ID and complete UTF-8 Git author/committer headers in `git-commit`, `git-author` and `git-committer`. The original author date and both UTC offsets are in those custom metadata fields.

## Independent verification

```powershell
$report = Join-Path $phaseRun 'verification.json'
& $probePy -B experiments/phase0/verify_fixture.py --lore $probeLore --run $phaseRun --report $report
& $probePy -B experiments/phase0/test_phase0.py --lore $probeLore
```

The verifier works on a temporary copy of the closed Lore instance. It uses `lore revision history 4 --branch main` to discover the persisted chain and checks it against the branch tip. It then uses `revision info` to check parent IDs and typed metadata, `revision sync` to materialize each snapshot, and `file info --revision` to check the stored regular-file kind and mode. It derives expected content from Git blobs and expected metadata via Git's pretty printer. It cross-checks the mapping after discovering the revisions and compares fingerprints to confirm both original repositories stayed unchanged during readback.

The JSON report records parent IDs, metadata comparisons, missing and extra paths, and the Git and Lore SHA-256 digest and mode for each compared file. The verifier exits with status 0 for a match and status 1 for a failed comparison, and requires a fresh report path. The positive test exercises the complete pipeline. The negative test builds a separate Lore instance with incorrect committed bytes and a different message, then supplies a wrong mapping entry and checks that the verifier detects all three mismatches.

**Result: GO for owner review of a linear-history MVP.** On the pinned Windows x64 toolchain, all three synthetic revisions matched. The snapshots contained 3, 4 and 3 regular files, respectively. Each revision matched all eight checked metadata entries, including its origin branch, and the parent chain and commit ID mapping matched. Both integration tests passed.

The evidence covers local offline revisions, ordinary Git `100644` files, one nested directory, a UTF-8 filename, UTF-8 metadata and exact binary payloads. Executable files, symlinks, submodules, Git LFS, merges, empty commits, arbitrary filename or message encodings, authenticated remotes, and other platforms still need their own investigations. Lore's native timestamp represents the Git committer instant. The author instant and both original offsets are retrievable from the custom Git metadata. Lore revision hashes vary across independently generated repositories and are recorded per run.
