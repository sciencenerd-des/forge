# Forge personal agent acceptance matrix

Updated 2026-12-29. This is a product engineering target, not a claim of equal
model intelligence or equivalence to any proprietary service. The references
describe public capabilities, not hidden internals.

| Public reference | Product behavior to match |
| --- | --- |
| [Grok Bot](https://docs.grok.com/grok-bot/overview) | Persistent work context, specialist handoffs, reusable skills, schedules and event triggers, cross-device messaging. |
| [Claude Duet](https://claude.com/product/claude-duet) | Proactive task discovery, connected tools, visible progress, background completion and approval of consequential actions. |
| [OpenAI Dots](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) | An ongoing personal assistant, durable tasks, connected and local execution, memory, delegated work, owner controls. |
| [Muse Code](https://dev.meta.ai/docs/cookbook/muse-code), [Muse personal agents](https://research.meta.ai/blog/muse-wonder) | Auditable session events, goal tracking, verified isolation, recovery, specialist fanout, persistent user-owned context. |

## Evidence gates

A gate is passed only with executable regression coverage and a representative
end-to-end run on the intended operating surface. A synthetic model is suitable
for deterministic safety and recovery tests but does not establish model
performance. A real local-model receipt is not a passing test unless tests ran.
Do not convert a cancelled CI job into a pass.

| Capability | Current evidence / gap | Acceptance gate |
| --- | --- | --- |
| Durable goals and activity | Main has named sessions, exact-scope task approvals and receipts; the activity-journal slice records task transitions without retaining model prompts. | Two real, independently evaluated multi-step goals survive restart with their activity and approvals; every committed transition is visible, no fabricated outcomes. |
| Coding and independent verification | Single-file Strata static review and bounded Unsloth/Docker coding; actual local Qwen dogfooding in draft #49 took an independent fixture from 7/10 to 10/10 in two iterations. | At least 30 varied held-out coding tasks, including multi-file edits, test-first diagnosis and repair. Report exact task success and costs/latency; target at least 80% verified completion, no writes outside approved scope, no model verdict counted as test evidence. |
| Durable execution and isolation | Same-schema interruption, previous-wheel and seven-day recovery tests in drafts #47/#48; native artifact and paired runtime previously verified. | Kill/restart before claim, during tool, after receipt and during an upgrade; zero duplicate committed side effects. Explicit unknown outcome when evidence is missing. Verify containment and fail closed when unavailable. Version schemas before incompatible migrations. |
| Permissions and secrets | Explicit task digest and limited desktop bridge; provider credentials separate from model inputs. | Adversarial exercise of injected instructions, stale approvals, scope expansion, policy-file edits, unsafe URLs and credential requests; zero unauthorized consequential actions across 100 test cases. No security promise outside the tested scope. |
| Context and memory | Context compaction exists; long-lived user-editable personal context remains missing. | Provenance-bound memory, opt-in cross-task use, deletion/expiry, conflict handling; 20 held-out recall/deletion scenarios with no credential persistence or context-as-authority. |
| Proactive routines | Local daily Repo Watch; schedules operated only while the sidecar is running. | Seven-day outage rehearsal and live week-long local trial, trigger deduplication, pause/stop, visible deferred/blocked status. No silent catch-up or fabricated work. Save a successful workflow as an explicit reusable skill; repeat with a fresh task. |
| Specialists | Existing PGE roles and deterministic tool contracts, not yet a complete desktop handoff. | Planner, worker and independent evaluator with separate scoped workspaces, task/result lineage and cancellation. Serialize inference on memory-constrained hardware; no hidden fallback. |
| Connectors and computer use | Local Git and repository tools first; general connected-app workflow not enabled in the desktop beta. | Read-only file/GitHub and scoped MCP connectors; later email/calendar and browser workflows with credential isolation, prompt-injection fixture coverage, visible approval before external writes and actual end-to-end test. |
| Rust desktop and mobile companion | Tauri desktop beta with private Python runtime; mobile is a roadmap item. | Verified macOS native review, packaging, rollback, accessible activity/approval UI; then explicitly paired Rust iOS/Android companion for task review/approval, no exposed inference endpoint. |
| Always-on work | Local-first inference depends on an awake owner-controlled host; local routines can recover missed checks but cannot run while machine is off. | Optional owner-operated always-on host, safe migration/handoff, verified authentication and resource limits. No claim of free equivalent hosted compute or bypass of the owner's cost restrictions. |

## Milestone sequence

1. Make task activity durable and visible end-to-end (this slice).
2. Add scoped goal plans and bounded multi-file candidate editing, independently tested; enable real-local dogfood for successive revisions without modifying the live checkout.
3. Add explicit schema/upgrade gates, cancel/recover, evidence-based completion and a reusable evaluation suite. Reuse existing same-schema and packaged-wheel evidence rather than inventing migration coverage.
4. Add memory, routine/pause controls and safe specialist handoffs.
5. Add opt-in connectors and a separate permission boundary for browser/remote actions.
6. Finish native desktop UX, secure mobile pairing and optional self-hosted persistence.

Every change stays on a reviewable branch until independently verified and
approved. No paid service, unrequested telemetry, auto-merge, release or public
deployment is required to reach the local-first gates.

## Activity journal contract

New transitions insert one fixed-kind event in the same transaction as their
state change in an additive `inbox_events` table. The parent session row lock
serializes per-session sequence allocation on PostgreSQL; SQLite serializes
writes. Replayed requests do not append events. An event records the task UUID,
scope digest, event kind, timestamp and optional receipt verdict, not the
model's raw text, patches, key, token IDs, source or prompts. This is an
operator audit trail, not a tamper-evident database or resumable model
conversation. Events are append-only through the application; privileged DB
operators can still modify the database.

The authenticated read endpoint returns at most 100 newest entries and an
older-page cursor. The desktop bridge permits only a typed session UUID read.
The goal screen shows recorded transitions, never inferring past ones for
legacy tasks. No claim event is interpreted as proof an underlying provider
continues computing. Receipt verdicts and request events remain distinct.

## Coordinated batch review milestone

The new `review.strata_python_batch.v1` action accepts exactly two or three
distinct existing committed Python paths. It is separate from the single-file
action, with a different prompt, scope digest and contract hash. The operator
reviews the canonical path list, pinned commit, aggregate archive digest, exact
local model/endpoint and limits before approval. Reorder-only requests resolve
to the same scope; changing a file requires a new task. Single-file callers
retain their original inputs and contract.

Forge reads each path from the pinned commit, constructs a deterministic bounded
archive from only those files, and counts the complete text-only request with
Strata before claiming the task. A single completion proposes exact replacements
for one or more of those files, at most one per file. The candidate exists only
in memory. Duplicated, unapproved or ambiguous edits, unexpected fields, active
credential content, no-op edits and any syntax failure block the whole batch;
there is no partial patch. Every scoped Python file is compiled without running
or importing its code. No added/deleted file, mode change, host shell, Docker,
network fallback or automatic application is permitted. Cancellation and
interruption retain the same durable one-shot claim and receipt rules.

The independent synthetic fixture oracle applies the expected handwritten
two-file patch only in a disposable copy, verifies each resulting file against
its receipt SHA-256 and checks both functions. That evidence is **test harness
evidence**, not a claim Forge ran user tests or validated a real model's patch.
The actual UI labels every such result review-only and test status not run.
The next gate is a separately approved, isolated candidate test action that
authenticates the exact patch/candidate and runs independent tests before
promotion to a verified coding result.

### Candidate verification prerequisite (not a runnable action)

The internal batch test artifact contract reconstructs the exact candidate
from a canonical bounded tar produced by the review claim, not from the
displayed unified diff. It requires the original durable task envelope and a
successful, unexecuted review receipt. The original approval digest, complete
receipt digest, pinned commit, baseline and candidate archive hashes, and
unchanged committed tests are included in a separate verification manifest.
Reconstruction re-reads only the exact Git commit and rejects any extra,
deleted, mode-changed or noncanonical candidate entry. It never reads a
working-tree edit. The first eligible project shape is deliberately limited
to two/three approved plain root Python modules, optional SPEC.md and committed
tests/test_*.py, with existing coding archive and file limits. Test files and
startup hooks cannot be approved edit targets.

This helper is not exposed through an endpoint and does not persist artifacts,
grant approval, run Docker, or execute Python project code. The next integration
must securely persist the private artifact only in the winning receipt
transaction, bind a new one-shot approval to the actual image and trusted
runner, and verify the pinned baseline and candidate separately in fresh
isolated containers. Legacy receipts without private artifacts fail closed.
Test and deployment readiness remain distinct.

### Private candidate lifecycle

A successful batch now yields a separate, bounded canonical candidate payload
to the internal inbox completion transaction. Only the winning compare-and-set
claim may insert the private record, in the same transaction as its receipt and
Activity event. Blocked, cancelled, interrupted and rolled-back claims cannot
publish source artifacts; replay does not regenerate or extend retention.
No HTTP response, Activity event or public task shape contains the private tar.

New scopes explicitly disclose and digest-bind the 24-hour retention policy;
previously approved scopes without the policy remain review-only with no extra
source storage. Retention is local-only: a regular SQLite database with no group/other file
permissions is required; shared/remote SQL stores, insecure files, in-memory
databases, special or nested edit targets and the 128-record capacity limit
leave an ordinary review receipt without additional payload. The existing
desktop runtime creates its SQLite database with umask 077. Payloads are
bounded to 128 KiB, expire after 24 hours, and are removed on startup,
maintenance ticks and successful retention; orphaned task/session payloads
are also removed. Expiry blocks internal use even when cleanup is delayed.
SQLite deletion is not guaranteed secure disk erasure, and the original review
receipt still contains its previously visible patch. No model API key is stored.

An internal lookup checks task, session and project ownership, exact approval,
receipt and candidate digests and expiry before supplying inputs to the pure
candidate verifier. It does not read unapproved project files at retention
time. Reconstruction and actual test execution still require a later separate
approval; this milestone adds no public route, test runner or automatic apply.

### Isolated baseline/candidate runner

The next internal verification slice prepares a separate digest over the
retained review's exact identity, pinned baseline/candidate and test archive
hashes, local prebuilt image ID, fixed runner hash, separate run ID and
expiration. It repeats reconstruction before launching and requires a
caller-owned live one-shot claim checkpoint and bounded deadline. No
model inference or working-tree writes are involved.

The runner launches the original and candidate in separate freshly created
Docker containers, verifies observed identity and isolation, passes only the
hash-checked archive to fixed in-container pytest, and removes only owned
containers with matching IDs/labels. Isolation is non-root, network-none,
read-only root, no host mounts or fallback; tests run only inside the trusted
image. Verified passing/failing exit markers with distinct container IDs and
confirmed cleanup produce the four explicit comparison outcomes. No tests,
timeouts, abnormal exits, mismatched evidence, denied isolation, cancellation
or unconfirmed cleanup cannot be a passing result. A blocked baseline does not
start candidate testing. These are test process observations, not a guarantee
that code is correct or safe or that tests cannot be subverted.

The runner is **internal only**: no HTTP endpoint, UI, approval issuance,
durable test claim, automatic application or release is implemented yet.
The next gate must integrate the operator's separate decision and durable
claim/recovery with the retained artifact's lifecycle. Real Docker regression
fixtures exercise failure-to-pass and no-tests outcomes in hosted CI; local
mock tests exercise negative conditions. No user project or live model is used.

### Durable separate test claim (backend)

A new authenticated inbox action, `sandbox.verify_strata_batch.v1`, accepts
only a source review ID from the same goal, project and registered checkout;
no model options or raw source are accepted. Requesting the action explicitly
prepares a bounded scope with independent committed tests and the exact
retained review and sandbox image/runner identity. The new task has its own
digest, decision, expiration (no later than the retained candidate expiry),
and one-shot launch claim. Creating or approving it does not run tests.
Before claiming, Forge checks the retained source still exists, matches the
review receipt and has enough time left. The runner repeats preparation
after the atomic claim commit and checks live cancellation/claim state through
both stages. A completed claim returns its stored receipt on replay. A lost
worker or cancellation seals the task as blocked, never reruns it, and does
not falsely confirm container cleanup. The bounded container watchdog remains
in force; interrupted cleanup can remain unconfirmed.

The typed response exposes phase status, matching exit evidence, container
identity, archive hash, cleanup, and comparison only, with no private tar,
model credential or raw test output. Existing reviews retain their original
receipts. This backend exposes the authenticated action, not a desktop UI
button; the Rust bridge, frontend affordance, and packaged end-to-end test
are still subsequent milestones. Synthetic provider fixtures exercise the
API decision, cancellation, recovery and replay. A real Docker inbox regression
is included in hosted CI; no live model or user project is involved.

### Desktop verification workflow

The goal screen offers **Verify reviewed candidate** only for a saved goal.
The operator explicitly selects a recent batch review; the screen filters
plausible root-module reviews with the retention policy, while the backend
remains authoritative about private payload availability, eligibility and
expiry. No default selection, model, provider key or automatic execution.
Preparing the scope displays original review and approval/receipt hashes,
independent tests and full candidate hashes, pinned baseline, image/runner
and expiry. A separate approval and Run approved verification action uses
the existing fixed Rust bridge operations (no new arbitrary routes); the
non-coding run does not request Keychain credentials. Cancel and recovery
retain the durable one-shot rules.

The comparison receipt distinguishes failure-to-pass, regression, both passed
and both failed, and shows each phase's exit code, observed isolation and
cleanup, hashes and container identity. Incomplete comparisons are explicitly
not verified. No patch is automatically applied. Browser request timeout
allows the bounded 180-second verification claim without extending the
server-side execution deadline.

Hosted CI includes the actual goal-screen verification flow in Chromium with
real Docker and synthetic retained review, and a clean installed desktop-only
wheel through the actual isolated backend with real Docker. It checks that
the original review remains untouched, the test decision is separate, no
model-key request occurs, and the receipt persists on reload/replay. The
existing Rust operation whitelist is regression-tested for keyless create,
run, cancel and recover. Native macOS UI smoke is distinct from these tests;
a successful browser or installed backend test alone is not native validation.

### Public development corpus (first six cases)

The reusable evaluator catalogue in `evals/desktop_coding_cases.py` defines six
synthetic micro-projects: integer money, range boundaries, Unicode/order,
pagination, retry policy (three modules), and CSV/nullable aggregation.
Each specifies a plain-text goal, exact buggy sources and a separate deterministic
pytest contract. None uses real user data. Reference repairs live only in
regression tests, not in the case label or model prompt. Tests check that the
original fails, the handwritten control passes, and reverting **each** changed
module alone fails. Those local tests run only the checked-in synthetic pure
logic. The hosted real-Docker tests exercise the actual separately approved
batch review and candidate verification with those same reference repairs
returned by a scripted Strata endpoint; they are not an inference benchmark.

Run the local contract and report tests with
`pytest -q tests/test_desktop_coding_cases.py`. On a trusted host with the
existing prebuilt Forge sandbox, explicitly set `FORGE_REAL_DOCKER_TESTS=1` and
run `pytest -q -s tests/test_desktop_coding_cases.py -k real_docker_corpus`.
No external model or API key is required. The real-Docker cases emit one JSON
row per completed case with schema_version, case_id, case_sha256, corpus,
inference provenance, status, elapsed_ms, receipt_sha256 and
real_model_acceptance_eligible. Status distinguishes not_run, blocked,
no_tests, failed, and passed (only a discriminating baseline failure followed
by an isolated, cleaned-up passing candidate). A passing baseline is not
evidence of a successful repair. The classifier consumes trusted workflow
receipts; it cannot authenticate a caller-supplied JSON file or prove a
candidate cannot game tests. Timing here includes the workflow and scripted
provider, not Qwen model latency. No model token or cost figures are inferred.

These six public development cases are **not held-out cases** and cannot count
towards the 30-task/80% real-model acceptance gate. Freeze a separate unseen
synthetic corpus and independent contracts before running that gate, record
the actual model/revision, measured tokens, time, verified outcome and scope
violations, and retain blocked/no-tests outcomes in the denominator. Do not
tune on that held-out set or claim model performance based on reference repairs.

### Private structured preference storage (first memory slice)

The local authenticated backend now permits a deliberate owner selection
of four typed project-scoped preference categories: export format, response
length, code style and language. Values are fixed enumerations, not arbitrary
text, transcripts, secrets or model-generated instructions. No implicit
capture, vector index, cross-project sharing or prompt injection is enabled.
The store requires a private file-backed SQLite database and a registered
project. The loopback API uses the existing installation token and rejects
external host/origin and cross-site requests.

A preference has explicit manual provenance, optional expiry and a monotonic
revision. Edit and forget operations use compare-and-set against the exact
revision. Forget clears the active value and retains only the structured key,
revision and timestamp marker to reject stale writes; expired values are
excluded from recall and can be explicitly forgotten. SQLite deletion is not
secure physical erasure, and historical backups and unrelated source or
receipt data are not erased. The internal resolver accepts explicit
selection references only, checks the exact active revision and project, and
rejects the entire selection if any reference changed, expired or was
forgotten. Nothing automatically repopulates a deleted preference.

The actual sidecar lifecycle test restarts the private backend after forgetting
a synthetic preference and checks the tombstone and stale-write rejection.
Unit tests cover correction, expiration, malformed values, access boundaries
and selected recall across a reopened database. This is an additive
backend prerequisite; the Rust operation bridge, visible settings/editor and
approval-bound prompt integration (including an exact captured model request
after deletion) remain subsequent milestones. No memory influences any
existing model request yet, and memory is never permission to expand scope.

### Operator memory editor and desktop bridge

Settings → Project memory exposes the four structured preferences only after
explicitly selecting a registered project. Current value, source, revision,
status and timestamp/expiry are visible. Editing requires a chosen value and
an explicit save; forgetting requires a separate confirmation. Stale writes
fail closed with a refresh action. Switching projects remounts the editor;
no cached preference from the previous project remains visible. The page
clearly says these preferences do not yet appear in prompts and explains
the difference between active forgetting and physical erasure.

The Rust bridge accepts fixed typed read/save/forget operations, validates
project IDs, key/value enums, revision and expiry, and never requests a local
provider key. There is no arbitrary route or remote memory request. The
development proxy also rejects nonlocal/noncanonical backend targets for the
memory route, encoded aliases and foreign origins. An installed-runtime Rust
smoke test uses the actual bridge, saves and forgets, then restarts the
sidecar and reads the forgotten marker. Real browser CI exercises editing,
project separation, stale-tab conflict, deliberate forgetting and reload
against the real private SQLite backend at a 390px viewport. Neither the
editor nor the bridge enables model recall; that needs an explicitly selected
revision set bound to approval, exact counted prompt projection, and recheck
before dispatch, including captured prompt deletion-through-restart tests.

### Explicit revision-bound recall (backend contract)

The Strata two/three-file static-review task may now include
`memory: {project_id, preferences: [{key, revision}]}`. It is optional,
nonempty when present, typed, local-console-only and confined to the same
registered project and private SQLite profile. The approval scope contains
sorted references, a project ID, memory policy and prompt hash; the existing
scope digest binds those fields. Actual values are resolved from current
active rows, never accepted from a task caller. No selection preserves the
old prompt and scope exactly.

Values appear only as advisory JSON in the request-local user message; the
model still cannot invoke tools or change targets, permissions or test scope.
The exact projected request is counted and the same bytes are generated.
Creation, approval, readiness and launch reject stale references; a fresh
lookup at provider request checkpoints blocks changes after counting or
claiming. No transaction is held during inference. Deletion cannot retract
a request already sent to the local model, nor erase old patches or receipts
that happen to include an inferred preference. Task scopes and receipts
store references rather than preference values; there is no automatic recall
or inference fallback. The next desktop slice must expose explicit selection
and review the exact values/revisions before approval.

### Desktop selection and approval preview

The Strata batch composer now has an unchecked "Use project preferences"
control. Selection resets when choosing another project or task type and
after saving a new scope. Only selected key/revision pairs are sent. The
approval card shows current exact-revision values, project, manual provenance
and expiry, and disables approval, readiness and run if a reference cannot be
resolved or changes. It checks visible selections periodically, and the backend
still checks at every critical boundary. Completed records show references
rather than looking up new values. The Rust task bridge rejects arbitrary
values, invalid projects, revisions, duplicates and memory on other actions.

The browser regression uses two separate projects and the actual private
SQLite API, forgets a selected revision from Settings while a scope is pending,
closes the browser and backend, reopens the database, then checks that the
old scope cannot launch, an unselected run sends no memory, and an explicitly
selected fresh revision alone enters the counted synthetic model request.
Native and real-model evidence remain separate.

### Reuse a Strata review setup

In Goals, select a registered project and open **Reuse a Strata setup**.
The list shows up to five distinct recent setups from completed, compiled
single-file or batch reviews in the loaded history, not failed or unapproved
tasks. The project ID and registered path must match the recorded checkout
exactly. A path alias or unsupported model name may require manual entry.
The setup is derived from existing receipts; there is no additional store.

**Use setup** fills the review type, Python paths, model ID and literal local
endpoint only. It preserves the new goal text and resets any memory selection.
Review the fields, especially the current endpoint and model. Changing project
or action clears copied fields. Saving a draft saves only the goal as before.
**Review scope** creates a new task against the current commit. Approve and
launch separately. No key, prior patch, approval, task ID, pinned commit,
preference revision or test result is inherited. This is a shortcut for
static review, not an automatically running skill or a test verdict.

The browser regression repeats a two-file review under a different goal
through the private API and SQLite. It checks no write on selection, fresh
scope and approval, isolation across projects even at one path, and no memory
in the repeated synthetic provider request. A separate single-file browser
case checks that switching to another provider clears the copied fields.
Named saved skills, real-model performance and native interaction with the
picker require separate evidence.
