# Repo Watch alpha

In the local console, open Tasks, choose a Forge project with a registered, standalone Git checkout, and select Run now. Each Git check verifies that the checkout resolves HEAD to a commit and can read that commit's root tree. It records the commit and both exit codes. Running a check does not run the repository's tests, fetch, modify files, or call a model.

Receipts live in the existing control-plane database. A retry that sends the same occurrence ID for the same project returns the existing receipt. This is not the PGE launcher: there is no model-generated shell, detached agent, or sandbox-to-host synchronization.

Daily schedule: choose a local time and an IANA time zone. Forge polls every 15 seconds while the control plane is running. At startup or wake, the latest due occurrence since enabling is eligible; older missed days are not replayed. A check more than a minute late is marked deferred, with its scheduled time retained. Daylight-saving repeats use the first occurrence; skipped times shift forward by the gap. Disabling prevents future selections but cannot recall an occurrence already being processed. Identical saves preserve the same schedule revision.

Optional local explanation is available in [Tasks](REPO_WATCH_UNSLOTH.md#tasks--local-explanation). It cannot change the Git verdict. No provider is required for scheduled or manual Git checks.

## Reading routine activity

Repo Watch shows one card per active schedule in its configured time zone.
**Scheduled** means nothing is due yet for this version of the schedule.
**Pending** means the latest due slot has no receipt; Forge cannot confirm
whether execution started. **Git checked** means both Git reads passed, not
that the project's tests passed. **Blocked** and **failed** are distinct
outcomes. **Deferred** describes timing, not success: even a blocked check
can be deferred. No poll time is inferred for older receipts.

The card uses the schedule revision and due instant, independently of the
latest 100 saved receipts. A manual check cannot replace a scheduled outcome.
Disable a schedule to stop future selections, even if the project is gone.
Saving again starts a new schedule without backfilling the disabled interval.
An edit or disable committed during checkout lookup is checked before handoff.
Already dispatched Git reads can finish, and concurrent polls can perform
duplicate reads but persist one receipt per occurrence. This is not an
exactly-once guarantee for actions or inference. No push notifications or
operating-system wake timers are installed.

## Pause, resume or disable

Select a project in Repo Watch. **Pause daily check** keeps its time and zone,
even after quitting Forge. **Resume daily check** starts a fresh schedule at
the moment of resumption. A check missed while paused is never caught up.
**Disable daily check** removes the schedule entirely. All three preserve old
receipts. Neither pausing nor disabling interrupts an already dispatched read.
You can still request a one-time check while paused. Save or discard unsaved
edits before changing state. A removed project can be paused or disabled but
must be registered again before resumption.

The authenticated schedule endpoint now returns a revision. PUT without a
revision creates a schedule or repeats an identical save; edits require
expected_revision. POST takes only the revision (expected_revision) and a
strict paused boolean. DELETE requires the expected_revision query parameter.
A stale change returns 409: reload, review the current schedule and retry
explicitly. Manual occurrence IDs are UUIDv4, distinct from scheduled UUIDv5
IDs. Update paired clients before editing. Do not mix old and new writers on
one database. Paused records live in an additive table outside the poller's
runnable set; rollback should use the untouched pre-upgrade backup.
