# Forge desktop beta candidate

Forge uses a Rust and Tauri 2 host, the existing React console, and a configured
local Forge Python installation. This build targets macOS ARM64. The app package
contains the console and Rust host. It uses an existing Python installation with
Forge available and never installs software or starts Docker or a model server.

## Configure the local runtime

Launch the app and open Desktop runtime in Settings. The panel displays the
location of its trusted `runtime.json`. On macOS this is normally in
`~/Library/Application Support/io.forgepge.desktop/`. Create that file with mode
0600. Provide an absolute Python executable from a local environment where the
same Forge revision is installed. Register each checkout with a distinct
project ID. For example:

```json
{
  "python": "/Users/example/forge-env/bin/python3",
  "projects": [
    {"id": "sandbox", "name": "Synthetic workspace", "checkout": "/Users/example/sandbox"}
  ]
}
```

Start the local runtime from Settings. The desktop uses a private SQLite
database under its app data directory. An existing Forge installation and its
running processes remain independent. Editing registration requires restarting
the desktop runtime. Checkout files stay in place.

### Recover a blocked startup

The desktop panel separates configuration, isolated Python import, protected
runtime startup, and model readiness. If configuration is invalid, correct
the displayed regular `runtime.json` file without deleting state. If the
isolated import fails, install this exact Forge revision and its dependencies
into that interpreter, and test:

```sh
"/absolute/path/to/configured/python" -I -B -c 'import forge_pge.control_plane.desktop'
```

The host runs a bounded compatibility probe with a cleared environment before
it opens the database or supplies a bearer. The desktop-only wheel must match
the Rust app's Git build revision and protocol. A successful probe is not
proof of valid projects, healthy database, or protected readiness; the host
also verifies the authenticated runtime profile after startup. Raw subprocess diagnostics are not shown. If startup
still fails, verify registered project fields and private state, then click
Start local runtime in the same window. Never delete saved state as a routine
fix. Credentials are not needed for Python diagnostics; check Keychain and the
exact local model only after readiness.

## Review with Strata

In macOS Keychain Access, create a generic password named
`io.forgepge.desktop.strata` with account `forge` and the local Strata API key.
Keychain may ask whether Forge can access that item. Choose Strata review in
Goals & tasks, enter the configured IPv4 loopback endpoint and exact loaded
model ID, choose one committed Python file, and approve its pinned scope.
Check readiness and launch. The review receipt records syntax and a proposed
patch. It records tests as not run. Review the patch and test it separately.
Unsloth uses `io.forgepge.desktop.unsloth` with the same account name. The existing
Docker-tested actions still require a running supported local Docker runtime
and pinned image.

## Build and verify

Use the Apple command-line build tools, Rust 1.101.0, Node 22, and the checked-in
Rust and npm lockfiles. Build the paired wheel from the same clean Git revision;
set `FORGE_DESKTOP_BUILD_REVISION=$(git rev-parse HEAD)` in the build environment
so incremental Rust builds cannot retain a previous revision. [Tauri prerequisites](https://v2.tauri.app/start/prerequisites/)

```sh
npm --prefix web ci
npm --prefix web run build
cd apps/forge-desktop
../../web/node_modules/.bin/tauri icon ../../web/public/favicon.svg
../../web/node_modules/.bin/tauri build --target aarch64-apple-darwin --bundles app --no-sign -- --locked
```

The host starts a trusted Python executable with fixed module arguments and
a cleared environment. It proves readiness against a protected loopback route,
keeps its process handle, stops through a private pipe, and reaps only its own
child. The control token stays in Rust and the child. Routes are enumerated in the
capability and bridge. Native credentials never enter the WebView. Legacy
launchers and arbitrary process control are outside the bridge. [Tauri
capabilities](https://v2.tauri.app/security/capabilities/) · [Sidecar
guidance](https://v2.tauri.app/develop/sidecar/)

The same Rust supervisor and route bridge also have an SDK-free process test.
It starts the configured Python runtime, checks ownership and authentication,
runs an approved synthetic Git check, stops the child, and restores the saved
receipt after restart.

\`\`\`sh
FORGE_DESKTOP_TEST_PYTHON="$(command -v python3)" cargo test --locked --no-default-features --lib \
  --manifest-path apps/forge-desktop/src-tauri/Cargo.toml
\`\`\`

Hosted macOS CI creates an ad-hoc-signed development bundle and a separate
disposable smoke bundle with a native WebView test driver. The distributed
build artifact contains no test driver. The suite checks packaged startup,
authentication, a synthetic Strata review, reload, relaunch, and shutdown.
The app artifact is for developer evaluation and carries no Developer ID
signature or notarization. [macOS application bundling](https://v2.tauri.app/distribute/macos-application-bundle/)

Live inference, downloaded package Gatekeeper behavior, seven-day reliability,
and Windows, Linux and mobile packages require separate validation.

## Isolated desktop-only runtime (recommended for local review)

The full Forge package remains the existing engine/CLI distribution. It depends
on the graph and tracing stack, including orjson, which currently has unresolved
upstream advisories. The desktop's bounded local review routes do not need those
dependencies. Build and install the separate desktop-only wheel from a trusted
checkout into a **new** virtual environment:

```sh
python3 -m venv .desktop-build
.desktop-build/bin/python -m pip install build
.desktop-build/bin/python scripts/build_desktop_runtime.py --outdir desktop-dist
python3 -m venv .desktop-runtime
.desktop-runtime/bin/python -m pip install desktop-dist/forge_pge_desktop_runtime-*.whl
.desktop-runtime/bin/python -m pip check
.desktop-runtime/bin/python -I -B -c 'from forge_pge.control_plane.desktop import runtime_profile; print(runtime_profile())'
```

For a downloaded app pair, use the **included** wheel rather than building
an unrelated revision. The CI artifact contains the app ZIP, wheel and
`Forge-desktop-pair.json` with SHA-256 checksums, Git revision and protocol.
Verify these through the trusted artifact download; hashes detect accidental
changes, not a signature or independent proof of provenance.

Use the absolute `.desktop-runtime/bin/python` path in the desktop configuration.
Do not install the full Forge package in that environment. The sidecar refuses
to start if the desktop-only distribution shares an environment with the full
package or importable orjson. The Runtime config panel reports the profile,
version and whether orjson is importable. The existing saved SQLite state is
unchanged; no package is uploaded or installed by the desktop host.

This profile excludes the legacy graph engine dependencies, not all security
risks. It is not the full Forge CLI or a fix for orjson in the full package.
Use a separate environment for the original CLI and graph workflows. The
native app still needs its usual trusted checkout registration, exact model
approval and optional Docker prerequisites.
