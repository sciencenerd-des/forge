# Repo Watch alpha

In the local console, open Tasks, choose a Forge project with a registered, standalone Git checkout, and select Run now. Each Git check verifies that the checkout resolves HEAD to a commit and can read that commit's root tree. It records the commit and both exit codes. Running a check does not run the repository's tests, fetch, modify files, or call a model.

Receipts live in the existing control-plane database. A retry that sends the same occurrence ID for the same project returns the existing receipt. This is not the PGE launcher: there is no model-generated shell, detached agent, or sandbox-to-host synchronization.

Daily schedule: choose a local time and an IANA time zone. Forge polls every 15 seconds while the control plane is running. At startup or wake, the latest due occurrence since enabling is eligible; older missed days are not replayed. A check more than a minute late is marked deferred, with its scheduled time retained. Daylight-saving repeats use the first occurrence; skipped times shift forward by the gap. Disabling prevents future selections but cannot recall an occurrence already being processed. Identical saves preserve the same schedule revision.

Optional local explanation is available in [Tasks](REPO_WATCH_UNSLOTH.md#tasks--local-explanation). It cannot change the Git verdict. No provider is required for scheduled or manual Git checks.
