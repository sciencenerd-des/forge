# Forge Python distribution release

This repository's proposed distribution is `forge-pge`; its command is still
`forge`. The existing [`forge-harness` on PyPI](https://pypi.org/project/forge-harness/)
belongs to another project. Do not install it as a substitute or try to publish
under that name. No public install is claimed here before a verified release.

## Build and test locally (no upload)

From a clean checkout, with Python 3.11+ and `uv`:

```sh
uv build --out-dir dist
uvx twine check --strict dist/*
sh scripts/check_dist.sh dist
```

The smoke test runs from a clean directory outside the checkout with a fresh
virtual environment and temporary `FORGE_HOME`. It verifies the installed
entry point, engine imports, dependency consistency and the fixed-command
offline demo. It does not run any model calls, start a database, or configure
a sandbox. Repeat the smoke test from the exact Git commit to be released.

All installed Python code lives under `forge_pge`. The wheel smoke checks its
file inventory and imports the engine alongside unrelated `src`, `models`,
`repository` and `app` modules. Both the checkout and wheel retain the `forge` CLI.

The distribution includes the Python CLI, engine and control plane. PostgreSQL,
Docker images, the web console and model services are not installed by pip.
Use the checkout [quickstart](../README.md#quickstart) for the full stack.

## First release (maintainer approval required)

1. Recheck both [PyPI](https://pypi.org/project/forge-pge/) and
   [TestPyPI](https://test.pypi.org/project/forge-pge/) before claiming the name.
   A missing project page does not reserve a name or guarantee eligibility.
2. Review the [release checklist](marketing/RELEASE_CHECKLIST.md) and match the
   tested commit, version, changelog and tag. Keep launch copy in draft while
   there is no verified public artifact.
3. Prefer [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).
   Before publishing, a maintainer must configure separate pending publishers
   for TestPyPI and PyPI using the exact GitHub repository owner
   `sciencenerd-des`, repository `forge`, workflow filename and protected
   environment selected for the release. This branch does not add a workflow
   that can publish. For a one-off upload instead, follow the
   [PyPA upload guide](https://packaging.python.org/en/latest/tutorials/packaging-projects/#uploading-the-distribution-archives)
   from a maintainer-controlled terminal. Do not commit, paste into chat, or
   print tokens in logs.
4. Publish to TestPyPI first, verify the project metadata points to this
   repository, and test the downloaded artifact from a clean environment.
   If using TestPyPI with dependencies, obtain dependencies independently
   from PyPI rather than combining indexes.
5. After explicit release approval, publish to production PyPI, verify the
   version and hashes against the tested artifacts and do a clean install.
   Only then link the verified install in the README and launch materials.
