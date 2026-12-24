# Forge operator workspace

Run `forge serve` from the repository environment and `make gui` from the root.
Open the loopback URL printed by Vite. The development proxy reads the installation
token server-side. Keep it out of browser storage and frontend environment variables.

## Workflows

- **Goals & tasks** saves a project session title. Save draft for later, or use
  Review scope to request a single Git check or pinned Docker test. Ctrl/⌘ + Enter
  previews the scope. You must approve and launch separately. The title never
  becomes a shell command or a model prompt.
- **Projects** lists registered runtime checkouts. Runtime goal and task totals
  are separate from saved inbox sessions.
- **Approvals** lists pending and revocable tasks alongside separate runtime requests.
  Review the full digest, checkout, expiry and pinned inputs before deciding.
- **Runs & activity** links to persisted task receipts and displays runtime snapshots
  and the log tail. A Git receipt records metadata. A pytest receipt records the
  process result. Neither establishes independent goal verification. The separate
  legacy PGE control requires confirmation and can invoke configured providers.
  General coding and diff export are unavailable in the goal workspace.
- **Repo Watch** manages direct and daily Git checks. Only Repo Watch receipts can
  be explained by local Unsloth. The key stays in memory on the Local model tab.
  The request budget never resizes the loaded model.
- **Settings** manages provider profiles and shows the resolved runtime configuration.
  A provider test checks the model list. It does not establish inference readiness.

## Checks

From `web/` run `npm ci`, `npm run lint`, `npm run test:proxy`, `npm run build`
and `npm run test:ui`. Set `CHROME_BIN` to an installed Chromium executable if
it is outside `/usr/bin/google-chrome`. Set `FORGE_UI_SCREENSHOTS` to a temporary
directory for viewport captures. The UI test runs real Vite and a fresh browser
with intercepted synthetic API data. It requires no installation token, project,
model, Docker service or database.
