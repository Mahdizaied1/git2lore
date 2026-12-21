# Contributing to git2lore

Thank you for your interest in improving `git2lore`.

## Development setup

Use a dedicated Python 3.12 virtual environment and install the package with the pinned Lore SDK extra:

```bash
python3.12 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[lore]" build twine
git2lore fetch-lore --output ./tools/lore          # Windows: .\tools\lore.exe
git2lore fetch-lore --server --output ./tools/loreserver
```

## Running the test suite

```bash
GIT2LORE_LORE_CLI=./tools/lore GIT2LORE_LORE_SERVER=./tools/loreserver \
  python -B -m unittest discover -s tests -v
python -B experiments/phase0/test_phase0.py --lore ./tools/lore
```

Set `GIT2LORE_STRESS=1` to run the large-payload stress test (64 MiB Git blob, 48 MiB LFS payload, 1,000+ paths).

## Engineering standards

- **Preserve source repositories.** Never mutate a source Git repository during preflight, migration, or verification. All tests must use disposable synthetic repositories in temporary directories.
- **Refuse unsupported features explicitly.** Do not silently flatten history, drop metadata, or fake unsupported Git features.
- **Never edit Lore's private storage files.** Use documented Lore SDK and CLI interfaces only.
- **Never weaken security checks.** Do not disable TLS verification, embed credentials in URLs or argv, or commit tokens/secrets/local absolute paths.
- **Verify claims with actual output.** Add focused regression tests for every bug fix and report the exact commands and results.
- **Scope discipline.** Keep pull requests focused, small, and easy to review. Zero third-party runtime dependencies in the core `git2lore` package (`lore-vcs` remains an optional extra).

## License

By contributing, you agree that your contributions will be licensed under the MIT License (`LICENSE`).
