# Local release preparation

The package version lives in `git2lore/__init__.py` (`__version__`) and is read by `pyproject.toml`. The current candidate is `0.1.0a1`. Build the wheel and source distribution from a clean export of the release commit, and test installed copies before considering publication.

```text
git archive --format=tar --prefix=git2lore/ <release-commit> | tar -x -C <empty-dir>
cd <empty-dir>/git2lore
python -m pip install build twine
python -m build
python -m twine check --strict dist/*
```

In a fresh virtual environment outside the checkout, install `dist/git2lore-<version>-py3-none-any.whl[lore]` and, in another, `dist/git2lore-<version>.tar.gz[lore]`. In each, run `pip check`, `git2lore --version`, and `git2lore preflight`, `migrate` and `verify` against a disposable fixture that has an executable file, a merge, an excluded tag, a signed commit, an excluded remote-tracking ref and a local LFS object. Run the unit tests from the extracted source distribution to confirm it is self-contained. The package ships only git2lore's own code and metadata. The optional Lore SDK and its dependencies come from their own distributions, and the standalone executable comes from Epic Games' release assets.

The checked-in workflow lists Windows x64, Ubuntu 24.04 x64 and macOS arm64, but it has not run on a hosted runner. Local validation covers Windows x64 and Ubuntu 24.04 x64 only. macOS remains unverified. Linux needs glibc 2.39 or newer for the pinned SDK. The workflow installs the optional SDK, downloads the matching CLI with its pinned hash, runs the product and Phase 0 tests, and builds the distributions. [PyPI platform wheels](https://pypi.org/project/lore-vcs/0.16.0/#files) · [Runner labels](https://docs.github.com/en/actions/reference/runners/github-hosted-runners#standard-github-hosted-runners-for-public-repositories)

For a larger local workload, set `GIT2LORE_STRESS=1` alongside `GIT2LORE_LORE_CLI` and run `python -B -m unittest discover -s tests -v -k streams_large`. The stress case includes a 64 MiB executable Git blob, a 48 MiB LFS payload and over a thousand paths. Reserve temporary disk space for the fixture, Lore store and readback.

The owner has confirmed the package name `git2lore`, the MIT license, the author `Mahdi Zaied` and the source URL `https://github.com/Mahdizaied1/git2lore`. Publication still needs a public repository and explicit approval for any push, upload or announcement. Recorded candidate artifacts, checksums and the GO/NO-GO decision are in `RELEASE_READINESS.md` in the source repository.
