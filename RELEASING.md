# Local release preparation

The alpha version is `0.1.0a1`. Build the wheel and source distribution locally and test an installed copy before considering publication.

```text
python -m pip install build twine
python -m build
python -m twine check --strict dist/git2lore-0.1.0a1-py3-none-any.whl dist/git2lore-0.1.0a1.tar.gz
```

In a separate environment, install `dist/git2lore-0.1.0a1-py3-none-any.whl[lore]`. From outside the checkout, run `git2lore preflight`, `git2lore migrate` and `git2lore verify` against a disposable fixture. Verify one interrupted run and one negative readback as part of the integration suite. The package includes project code and metadata. The optional Lore SDK and its dependencies come from their own distributions, and the standalone executable comes from Epic Games' release assets.

The hosted test matrix targets Windows x64, Ubuntu 24.04 x64 and macOS arm64. Linux needs glibc 2.39 or newer for the pinned SDK. The workflow installs the optional SDK, downloads the matching CLI with its pinned hash, runs the product and Phase 0 tests, and builds local distributions. [PyPI platform wheels](https://pypi.org/project/lore-vcs/0.16.0/#files) · [Runner labels](https://docs.github.com/en/actions/reference/runners/github-hosted-runners#standard-github-hosted-runners-for-public-repositories)

For a larger local workload, set `GIT2LORE_STRESS=1` alongside `GIT2LORE_LORE_CLI` and run `python -B -m unittest discover -s tests -v -k streams_large`. The stress case includes a 64 MiB Git blob, a 48 MiB LFS payload and over a thousand paths. Reserve temporary disk space for the fixture, Lore store and readback.

Before public release, review the actual matrix results, confirm the package name and license with the owner, and inventory the tested limitations. The owner's explicit approval is required for public pushes, publication and announcements.
