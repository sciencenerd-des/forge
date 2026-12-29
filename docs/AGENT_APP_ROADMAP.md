# Forge: local-first personal coding agent

## Product direction

Forge already has a PGE execution and independent verification engine, durable
checkpoints, role-aware providers, project sandboxes, and a React/FastAPI console.
Repo Watch (draft #23) adds scheduled read-only Git receipts and a bounded local
explanation UI. Build on those mechanisms rather than adding a second agent
runtime or importing unrelated app stacks. The first user journey is:

> Ask Forge to watch a repository → identify an issue → investigate → prepare a
> tested isolated fix → inspect its evidence and proposed diff → approve release.

The first slice must stay local, with no automatic fallback to a cloud model.
Muse Glimmer 1.5 through Unsloth remains a user-selected local backend. The
server-loaded context window and Forge's per-request budget are distinct. If the
server, device, independent verifier or sandbox is unavailable, the task should
report a deferred or blocked state rather than a fabricated completion.

## Lessons from comparable products (official sources, reviewed 2026-12-23)

| Source | Mechanism worth adapting | Forge approach |
| --- | --- | --- |
| [DeepSeek Harness architecture](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md) / [product](https://www.deepseek.com/en/harness/) | Composable services, typed events, plugins and visible execution trajectories. | Start with an explicit typed built-in capability contract; then scoped extension manifests, auditable lifecycle hooks, replayable events. Do not permit arbitrary package execution by default. |
| [Pi agent harness](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/README.md), [session format](https://docs.pi.dev/latest/session-format), [compaction reference](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/compaction.md) | Small coherent coding-tool set, extensibility, durable branchable sessions, compact projections instead of rewriting history. | Use the existing executor/verification engine; separate exact read/write/edit from shell; unify tool contracts; then add append-only session events and a reconstructable context projection. |
| [Grok Bot](https://grok.com/news/introducing-grok-bot) | Role-oriented assistants and teachable routines. | Independent task roles, user-owned routines, separately scoped permissions. |
| [Claude Duet](https://claude.com/resources/articles/claude-duet-waitlist-lifted) | Task-centric interface, cross-channel continuity and user control of delegated work. | Persistent task inbox, approvals and explicit user handoff. |
| [OpenAI Dots](https://openai.com/index/introducing-dots/) | Personal context and delegated execution. | Provenance-linked editable memory, bounded background tasks and distinct execution devices. |
| [Anthropic long-running agent harness research](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) | Durable handoffs, resumable progress and testing. | Continue to anchor completion in independent tests instead of model narration. |

These are design patterns, not upstream code imports or feature-parity claims.

## Milestones (engineering estimates, not release promises)

1. **Week 1: trustworthy harness.** Consolidate the coding tool contract. Validate
   before invoking tools. Keep core provider schemas compatible and retain a
   small tool menu. Add durable session lineage; persist original events and
   compute compact context separately. Prove interrupted/resumed task evidence.
2. **Week 2: operator experience.** Chat-first tasks inbox, cancellation, live
   evidence timeline and approval decisions bound to exact action previews.
3. **Weeks 3–4: personal context.** User-editable memory with provenance and
   expiry. Read-only scheduled work and digest receipts; no silent schedule or
   external notification without explicit settings. Separate policy from memory.
4. **Week 5: specialists.** Session-scoped planner, coding worker and evaluator;
   separate workspaces and serialized access to one local model on constrained
   hardware. Enforce resource budgets and explicit handoff with receipts.
5. **Weeks 6–7: connectors and channels.** GitHub and local files first, then
   explicitly scoped read-only email/calendar, MCP and browser handoff. No blanket
   credentials or plugin installation. Remote access is off by default.
6. **Week 8: Rust desktop beta (macOS first).** Package the verified local runtime
   and operator console with a Rust desktop host. Run a seven-day synthetic repo
   trial: no duplicate scheduled jobs after restart, unauthorized writes or claims
   without independent evidence. Measure cancellation, resource usage, latency,
   offline recovery and approvals.
7. **Weeks 9–10: Rust mobile companion (iOS and Android).** Pair explicitly with
   the desktop runtime, view task/event/receipt state, submit narrowly scoped tasks
   and confirm or revoke exact approvals. Never expose the local model endpoint or
   automatically make the desktop remotely reachable. Ship simulator/device-debug
   builds first; distribution and signing are a separate release gate.

## Implemented first coding-tool contract slice

The executor's old response schema listed four tool names even though its prompt
and dispatcher contained more. `forge tools --json` now exports a versioned
machine-readable built-in manifest without loading the model, database or tools.
The same typed model menu feeds the structured-response grammar and prompt.
Parameter validation happens before alignment checks or sandbox setup, including
strict boolean handling, bounded timeouts and ordered exact-edit inputs. The
provider envelope is unchanged (`strict: false` with a tool-name enum); the
runtime validates tool-specific parameters. Existing local JSON compatibility
aliases remain supported. The network/dependency, standalone bash alias, scratch notebook and memory helpers are listed
separately as legacy dispatch operations, not promoted into the constrained
model menu. This inventory is **not a permission grant**; runtime access policy
is still enforced by existing handlers and the selected workspace. A permitted
shell command remains arbitrary code inside its sandbox; this change does not
make container networking offline or make explicitly opted-in host execution safe.

Exact-edit guards now refuse incomplete or lossy reads rather than replacing a
large file with a truncated prefix. Lossy/binary reads also block the overwrite precondition. Batch edits remain all-or-none on validation
failure. The write guard inspects the actual selected workspace instead of its
potentially stale host mirror. Legacy grep/glob inspect the selected workspace
and reject absolute/parent paths; searches resolve explicit paths in the selected workspace. Model-driven shell commands and shell-shaped
`run_command` now require the same explicit host opt-in as argv execution. No third-party dynamic plugins, session tree,
new network permissions, or live model compatibility claims are included in the
first change. The next context-projection milestone below is an independent
stacked change. The next typed plugin
work should add runtime capability decisions and action-bound approval receipts,
not automatically enable the rest of the manifest for a model.

Verify offline (no API key, paid model or Docker required for the CLI inventory):

```sh
forge tools
forge tools --json
pytest tests/regression/test_coding_tool_contract.py -q
```

An actual Unsloth/Muse coding run and real container edit test remain separate
acceptance gates. The previous Repo Watch live UI result verified explanation
budget/reasoning controls, not a general coding-agent or model-tool trial.

## Context projection milestone

Forge already had a deterministic compactor, but the executor never called it
on its working transcript. This change wires it into both the reasoning and
acting model requests. The original transcript remains in memory for the current
executor invocation. Only an older contiguous prefix of complete assistant
call/harness feedback pairs is projected. The first instruction pack, recent
complete pairs, unexpected user/system messages, and all later messages remain
verbatim in their original order. The historical note uses the assistant role
and prioritizes recent failure observations before ordinary successful details.
It is explicitly untrusted context, not authority or independent completion
evidence. A short fixed harness delimiter (no raw tool data) follows the note to
preserve assistant/user alternation expected by local chat templates.

`PGE_CONTEXT_COMPACT_THRESHOLD` is an approximate chars/4 trigger, not the model's
context window. `PGE_CONTEXT_COMPACT_KEEP` is a minimum recent message count
rounded up to complete pairs (default four messages, allowing one old pair to
project on step four of the normal four-decision executor when pressure exceeds
the estimate trigger). If protected instructions and working messages
alone exceed the threshold, Forge preserves them and reports the projection is
still above the estimate trigger; it does not invent a real token count. Only the
older-history **summary** is bounded, not the complete request including the
protected working set and added reasoning instructions. The summary is bounded to 6,000 characters, accepted only if it reduces the estimate,
and omits old raw model reasoning, complete file bodies and common secret-shaped
lines when identifiable. This is not a comprehensive redaction mechanism; raw
recent messages still go to the same configured model. Nothing new is sent to
another model, network service or plugin.

A best-effort durable `executor_context_projection` event records only project/task
scope, iteration, estimate/report fields and whether the estimate remains above
the trigger. It contains no raw transcript or summary; a logging failure does not
block the executor or imply that an event was written. Existing file/test verdicts
are unchanged. These events are not a resumable transcript. A durable append-only
session tree with explicit parent links, real context-token telemetry and user
branching remains a future milestone. The configured provider adapters pass the
message list through; no live Muse chat-template acceptance has been run.


## Session inbox milestone

Tasks now has a session inbox that persists named, project-bound sessions and
fixed read-only Git check requests in the existing control-plane database.
Create a session, request a check, explicitly approve or deny it, and separately
run the approved check (or revoke approval before it runs). Reopen a saved session after reload/restart. Approval
shows the registered canonical checkout, action, project, digest and expiry.
The sole permitted action resolves HEAD at execution and reads its pinned root
tree; it does not run PGE, a project test, a model or arbitrary shell, and it
does not schedule background work.

The existing authenticated installation is the single operator boundary (not
multi-user accounts). The approval is tied to session/task/project/path/action,
expires in 24 hours, and cannot be reused for a different action. The server
checks the registered checkout again before running. Duplicate create requests
with the same UUID return the existing item; decisions, revocation and execution use atomic
compare-and-set state transitions. A check and its completed inbox receipt
commit together. An interrupted transaction may repeat a read-only check on
retry, but cannot leave a second committed receipt. The receipt's verdict
remains separate from the task's completion: blocked/failed Git checks still
produce an honest receipt. The inbox and scheduled Repo Watch history are
separate, and the saved receipt is not a project-test result.

The dev console validates the entire bearer-injecting Vite /api path prefix before proxy decoding, requiring loopback access and same-origin writes. Programmatic callers should use the authenticated FastAPI API directly. Inbox and ambiguous proxy paths also require a loopback control target.
Existing token authentication also protects the new HTTP routes. This is not
yet a multi-account authorization layer, raw conversation tree, automated
agent launch or a general external action approval system. The latter must
wait for scoped PGE execution and permission enforcement.

## Pinned sandbox test milestone

The session inbox now supports a second explicit action, **offline pinned
pytest**. Requesting the task reads the registered standalone checkout's
HEAD, builds a bounded Git archive from that exact commit, validates entries
without extracting on the host, and resolves the existing local
`forge-sandbox:latest` image tag to its immutable image ID. The user reviews
the commit, archive SHA-256 and size, image ID, fixed command, runner SHA-256 and resource
limits before approval. If Git, Docker or the existing local image is not
available, Forge cannot form a meaningful approval scope and reports a
blocked request; it never pulls/builds an image automatically.

After approval (which can be revoked before execution), the run endpoint
atomically commits a one-shot claim before calling Docker. Duplicate requests
return the in-progress task or its final receipt; they do not start a second
container. The approved Git archive is reconstructed, checked byte-for-byte
by SHA-256 and size, and the immutable image ID is rechecked. A later HEAD
change does not change the approved snapshot. A changed checkout, archive or
image never silently substitutes new inputs. If a process disappears after
claim, the operator can resolve the expired claim to an honest blocked
receipt after 120 seconds; the original task is never automatically rerun.
An interrupted claim does not prove whether a container started or tests ran.
A fresh task and fresh approval are needed for another attempt. On runner failure or explicit expired-claim recovery, bounded best-effort cleanup inspects the exact task name, image and task/scope labels and removes only the matching immutable container ID. `removed` means that exact container was removed; `unconfirmed` includes unavailable daemon, missing/mismatched container or cleanup failure. The watchdog begins only when the container starts; delayed daemon work after an interrupted client cannot be ruled out, and Forge never claims that an unknown attempt is certainly stopped.

The fixed command is `/usr/bin/python3 -I -B -m pytest -q -c /dev/null -p
no:cacheprovider tests`, in a new non-root container using an already-present
trusted image. Git archive input is limited to 16 MiB and 3,000 regular-file or
directory entries. There is no host extraction, host bind mount, Docker
socket mount, host shell fallback, image pull, network, dependency install,
model call, or source export. The container has a read-only root, small
ephemeral tmpfs workspaces, dropped capabilities, no new privileges, 1 CPU,
512 MiB memory, 64 pids, an in-container 30-second watchdog and bounded client
wait/output. The test subprocess has a scrubbed environment and suppresses
test logs. Only the fixed wrapper's exit evidence is persisted: 0 passed,
1 failed; missing tests, timeout, runner errors or unexpected output are
blocked, not passed. This records process evidence, not an independent
verification of adversarial or weak project tests. Repository-supplied tests and conftest hooks can deliberately force exit 0, falsify outcomes, or manipulate collection; the receipt attests only to wrapper-observed subprocess status, not code quality or guaranteed genuine test execution. The isolated interpreter deliberately does not automatically add arbitrary repository-root packages to its module search path; projects requiring installation or custom pytest configuration may not pass this initial fixed command. The locally tagged image
must be a trusted operator-built Forge sandbox.

This is an actual bounded repository test action, not a full PGE coding run.

### Milestone: exact PGE goal and durable local launch identity

The existing operator CLI now accepts an explicit existing goal ID, rather
than selecting whatever goal was created most recently. This is deliberately
**not** a new inbox action and not an approval to launch coding. For an
operator-managed, trusted development project only:

```sh
forge run --project PROJECT_ID --goal-id GOAL_ID
forge run --project PROJECT_ID --goal-id GOAL_ID --detached --run-id RUN_UUID
forge abandon-run --project PROJECT_ID --run-id RUN_UUID
```

An explicit bound run never resolves a default project or creates a goal,
and rejects missing, cross-project, blocked, or otherwise non-actionable
goals. An already completed goal ends with no model work in attached mode.
The explicit goal is carried into the real graph, planner proposed-task
activation, context packing and tool alignment, auditor contract,
evaluator repair-task creation and completion, steward state, checkpoints
and runtime snapshots. Project-global constraints remain available by
design. The original database goal ID is immutable for the run; goal
description, project checkout, source commit and provider configuration are
**not** yet immutable approved inputs. Explicit bound runs skip global
gateway mirror, batch-wide memory hygiene and Ollama cache pruning, and
stop after at most eight supervisor batches (the existing per-graph turn
and retry limits also apply). This is not a wall-clock deadline.

The POSIX detached launcher serializes local manifest mutations with a file
lock, fsyncs the atomic manifest and an exact run UUID/project/goal claim
before spawn, and passes that exact identity to the actual child entrypoint.
The child verifies it against the claim, manifest and recorded PID before
work. The runner also holds a nonblocking project lock for its invocation
lifetime, including attached runs. The control-plane lifecycle mirror uses
the explicit goal ID, not the newest project goal, and active explicit
detached statuses cannot be claimed by the generic lease-worker queue.
Provider identity is left unknown rather than labeled LM Studio without proof.
Replay with the same run UUID cannot spawn a second child, including after
a launcher restart. A different UUID is not accepted for an unresolved
bound project; corrupted state fails closed. A crash between reservation
and Popen is represented as uncertain, not an automatic retry or a proof
of non-execution. The runtime snapshot preserves the claimed identity
even if the row is unavailable, and missing process liveness is reported
as unknown rather than stopped.

A stop request for an explicit detached run persists a cancellation
request, acknowledged cooperatively before the next supervisor batch.
It is not an immediate kill and cannot interrupt an in-flight model call,
tool, subprocess, or sleep. Forge does not signal an unverified or reused
PID for this path. An operator can explicitly abandon the exact unresolved
run once the project runner lock is free; this seals an interrupted claim
even if the claim-file write was interrupted, prevents a delayed child
from passing identity verification, and makes the old UUID non-replayable
as a new execution. Abandonment records unknown effects and does not
automatically restart, remove files or prove that descendants are stopped.
This is single-host, single-Forge-home locking, not a distributed lease or
proof of workspace isolation across separately registered projects.

The legacy web/A2A goal-creation→spawn path is still not transactional and
is not connected to inbox approval. Legacy explicit operator CLI runs
still use the configured PGE execution environment, including its existing
provider resolver and workspace/export behavior; they are not guaranteed
loopback-only, isolated, or free of host effects. Do not run the new CLI
on untrusted/private repositories, and do not expose it as an approved
agent action yet. Next: bind approved goal content and immutable repository
snapshot to an all-role explicit local model endpoint/configuration (no
credential inheritance, proxy/redirect or cloud fallback), execute only
in an appropriately bounded fresh sandbox with no host sync, and return
a bounded review-only patch artifact and provenance receipt. The launch
identity is a prerequisite, not a substitute for that isolation.

The stacked CI additionally includes an explicitly opt-in Ubuntu 24.04
hosted Docker validation job. It builds the existing Forge sandbox image
from the repository Dockerfile, records its actual local image ID, and
runs the three real pinned inbox test cases (pass, fail, no tests) against
trusted synthetic Git fixtures with a changed HEAD and receipt replay.
Ordinary tests remain offline and skip this Docker-only suite unless the
explicit CI flag is set; the hosted job fails if Docker/image is unavailable.
This validates the fixed pinned-test action, not PGE coding or the user's
Mac/Unsloth runtime.

### Milestone: strict explicit Unsloth model transport

The exact-goal ledger now has a separately reviewable provider prerequisite.
The explicit operator diagnostic targets only the literal local Unsloth
endpoint `http://127.0.0.1:8888/v1`. It does not infer the ID from a
default, alternate model or profile. Start Unsloth Desktop, load the model,
leave automatic model switching off, and use the exact model ID advertised
by its `GET /v1/models` endpoint. [Unsloth](https://unsloth.ai/) documents
the OpenAI-compatible surface; [upstream model-list discussion](https://github.com/unslothai/unsloth/issues/9340)
explains that downloaded quants can also be advertised:

```sh
forge local-provider-check --model-id EXACT_ADVERTISED_ID
forge local-provider-check --model-id EXACT_ADVERTISED_ID --key-prompt
forge local-provider-check --model-id EXACT_ADVERTISED_ID --probe-roles --reasoning low --probe-output-tokens 512
```

The default command sends only the GET advertisement request, no
inference, and reports whether the selected entry explicitly says it is
loaded (unknown if the endpoint omitted the flag). Its result explicitly
labels the check `advertisement_only` and never claims inference verified. `--probe-roles` explicitly sends up to seven small **synthetic**
diagnostic prompts through Forge's real general, planner, executor,
evaluator, auditor, steward and escalation adapters. Four structured
probes use the actual shipped plan, executor, evaluator and contract
schemas, but neither execute code nor create a goal or approval. Real
reply/structured response is required; each failed role halts remaining
probes, and an unexpected response is not a pass. Socket timeout defaults
to 120 seconds (configurable 1–300), request and response bodies are capped
at 2 MiB, and output tokens default to a maximum of 256 per probe (operator-selectable
32–1024 with `--probe-output-tokens`). The socket
timeout is not a total wall-clock deadline.

Local bearer is optional. Prefer the masked prompt if the server requires
it; alternatively the dedicated `FORGE_UNSLOTH_API_KEY` process environment
can be provided by the operator's secure configuration. The CLI consumes
it into memory and never persists or prints it, nor reads an ambient
provider API key for authentication. Do not put the key in shell arguments,
commit it, or paste it into the model prompt.

Within the explicit process-scoped binding, all seven model call paths
use one exact ID and a direct HTTP connection to literal IPv4 loopback.
Only GET models and POST chat completions are allowed, without DNS
hostname selection, proxy environment, redirect following, retry,
automatic detection, configured SDK client, cloud/Codex escalation or
reviewer fallback. The server must advertise exactly one matching ID, explicitly report it
loaded before binding and immediately before every inference request, and
include the same ID in its chat response. Missing or different IDs and
false/unknown loaded flags fail closed for inference; Forge does not
request model loading or switching. Server state can still change between
checks, so automatic switching should remain disabled. Each chat request disables
Unsloth server tools and requests context-overflow errors rather than
silent truncation. Forge rejects tool/function calls, truncated output,
and non-normal finish status; it never dispatches diagnostic tool calls.
The diagnostic does not prove token budgets for real PGE context; that
requires the existing exact Unsloth token-counter path to be integrated
with the approved coding runtime. For the exact known Muse Glimmer 1.5 GGUF ID (including its quant aliases),
Forge applies [Meta’s recommended sampling](https://dev.meta.ai/docs/muse-glimmer/settings)
(temperature 1.0/top_p 0.95, checkpoint-managed top_k), defaults diagnostic reasoning to
low, and rejects the unsupported `none` value. Other model IDs retain
their server sampling defaults. Inherited role-specific models, endpoints, dialects, API
keys and retry configuration are ignored. Optional embedding generation,
reranker, Headroom, automatic documentation research, external web search
helper and Ollama cache pruning are disabled within the binding. The
binding is not activated by env configuration and rejects concurrent
bindings rather than switching models. The diagnostic avoids recording
tokens against any inherited detached run identity; results contain role
status and exact ID, not model reply text or provider error bodies. It is
not proof of local model weights or of the local server's own upstream
behavior, just the exact transport and advertised response identity.

**Do not wire the diagnostic into general PGE execution yet.** Existing
project tools, sandbox networking, evaluator commands, subprocesses,
worktree sync and artifact egress have not been converted into an
approved offline/isolated coding boundary. The role probe invokes no such
tools and contains no project/workspace data. Existing adapter imports
may initialize local metadata storage; no PGE goal, task, or credential
record is created by this diagnostic. Strict local transport is not a
process-wide firewall. Synthetic loopback HTTP fixtures verify real wire
requests and adapter routing, not Muse capability, actual local latency,
or the user's Mac. The final approved PGE milestone must bind the exact
credential-free endpoint/model/input digest to the durable claim, acquire
separate ephemeral auth only for that run, execute on a pinned isolated
snapshot, and present a bounded review-only diff without host mutation.

### Milestone: bounded review-only artifact from a fresh sandbox

There is now a separate **internal** text-review primitive, not a public
inbox action or a general coding run. A trusted future caller uses
`prepare_text_review(checkout, commit, path, replacement_bytes, run_id)`
to bind exact commit and archive hash/size, real local image ID, one
portable relative regular-file path, old and proposed content hashes,
runner hash and limits to a distinct review scope. After specific operator
approval, the caller supplies the scope digest and replacement bytes to
`run_text_review`. It reconstructs the approved commit (even if HEAD has
changed), checks the exact digest and replacement, and refuses substituted
inputs before creating a container. The digest is a scope integrity check,
not an authentication or durable one-shot approval token. This internal
primitive must be connected to the existing inbox claim/approval ledger
before it is exposed to an agent or general user; retries are not managed
by this code.

The review harness performs one trusted text replacement only, with no
repository code execution or model calls. It creates a uniquely named
fresh local Docker container by immutable image ID, with no pull, network,
host bind, Docker socket mount, host shell fallback, new privileges or
capabilities. Before starting, inspect verifies the actual container ID,
image/claim labels and observed isolation configuration (non-root, no
network, read-only root, two limited non-executable tmpfs locations, no
host mounts, dropped capabilities, no privilege escalation, CPU/memory/
PID limits). The input is the approved archive plus bounded replacement
bytes via stdin, not a shell argument or persistent environment. The
trusted container script verifies the edit hashes, changes the isolated
file, and streams a bounded candidate archive. No host checkout extraction,
writes, sync, apply, commit or merge occur. The runner has a 30-second
container watchdog, bounded client I/O and exact-ID best-effort cleanup;
if cleanup cannot be confirmed, the result is blocked and no patch is
issued. A timed-out creation cannot guarantee that daemon work never began.

The pure archive comparator refuses noncanonical, nonportable, duplicate
or case-colliding paths; traversal, links, special entries, unsafe mode
changes, changed binary, invalid UTF-8, control characters, over-limit
files/lines/patch or trailing archive junk produce a blocked result.
Unchanged binary data is never rendered. Limits are 4 MiB per archive,
512 entries, 128 KiB and 2,000 lines per changed file, 16 changed files,
256 KiB and 4,000 lines of patch. The deterministic review-only JSON
contains commit, scope hash, run ID, observed container and image IDs,
baseline/candidate/patch hashes, mode/content hash change manifest and a
bounded unified text patch. It records `applied: false`. Pure comparator
provenance is explicitly marked caller-observed, not independent
attestation. Only the fixed fresh-container runner can issue the
fresh-container-observed receipt, and only when its single intended
replacement is the sole changed file. A generic untrusted candidate must
not be treated as verified sandbox output simply because its hash matches.

The existing long-lived PGE sandbox still has a different launch/network/
sync lifecycle. This primitive deliberately does not import its workspace
mirror or expose a general user action. The approved Python loop below uses the archive
comparator and observed isolation checks. The fixed replacement harness remains
available for its original trusted caller.

### Milestone: approved single-file Python coding goal

The task inbox supports a bounded Python action for a small registered standalone
Git checkout. Commit an optional SPEC.md, at least one tests/test_*.py file and
optionally the Python module to edit. In Goals & tasks choose Python coding,
enter the module path and exact loaded Unsloth model ID, review the pinned scope,
approve it, then launch with a transient local key. The key is sent only to the
installation bearer-protected loopback API and the explicit loopback model
server. The approved scope includes the goal and run IDs, goal text, project,
commit, archive, image, runner, model, reasoning, expiry and limits.

The model plans and uses typed list, literal search, read, create, exact edit
and fixed pytest calls. Only the approved module can change. Each test attempt
receives the exact candidate archive through stdin in a fresh non-root,
network-disabled Docker container. The fixed runner checks the candidate digest
before extraction. There are no host mounts or checkout writes. Tests and
SPEC.md remain immutable across attempts. A failed test exit can inform one
more attempt. Tool calls, edits, tests, request tokens and wall time have fixed
limits. The active model must supply an exact count and context length before
each generation. The process never loads another model or falls back to a cloud
provider.

The task stores one receipt atomically. An interrupted claim can be resolved
after its deadline. Cancellation and interruption record a blocked result when
the outcome or cleanup is unconfirmed. No interrupted claim is replayed.
The inline patch records the exact candidate sent to the test container and
the observed process exit. It does not establish independent goal acceptance.
There is no apply, push, file export or legacy PGE launch. If a worker disappears
during creation or cleanup, the container watchdog bounds a running test but
an orphan container may need operator cleanup.

The Snake exercise in tests/fixtures/snake uses a handwritten first candidate
from a scripted loopback HTTP model. It deliberately awards two points, observes
pytest exit 1, repairs the score with a typed exact edit, and expects exit 0.
The hosted Docker/Chromium test drives the same workflow through the UI and
checks the persisted receipt after reload. It covers headless movement, food,
growth, wall and self collision, restart and score. Live Muse generation, GUI
play and the user's Mac are separate validation. Multi-file changes, richer
repair diagnostics and independent verification are still planned.

### Coding readiness before the one-shot claim

After approval, enter the local Unsloth key and choose **Check coding readiness**.
Forge verifies the registered checkout, pinned commit archive, local Docker
daemon and exact image, then queries the exact loaded model and counts the
rendered first coding request. The count includes the same sampling and
reasoning settings used for generation. The request reserves 4,096 output
tokens and must fit within both the reported effective context and the
12,288-token request limit. The check sends no generation. It leaves approval
and the run receipt untouched, including on bad auth, missing count, stale
scope, unavailable Docker or timeout.

The preview is request-local and never grants launch authority. Launch
repeats the checks, reuses the exact counted body and snapshot, and atomically
claims only a current approval for the matching goal, project and digest.
Revocation, expiry and a competing claim can prevent generation after the
count. The local daemon and model can still become unavailable after the
checks. In that case an already committed claim records a blocked result
rather than replaying. The browser discards the preview on reload or a key
change. The key is transient and travels only in the same-origin console
header and the loopback model authorization header.

### Repair verified Python syntax failures

The coding test container compiles only the approved Python module from the
digest-checked candidate before extracting the archive or running any tests.
A dedicated runner exit and exact syntax marker record only the target, line
and column. Forge can give that structured feedback to the model within the
existing edit, turn and two-attempt limits. The next attempt receives a fresh
container and must complete real pytest before Forge emits a tested patch.
No source excerpt, exception text or test log enters the syntax feedback.

Raw pytest exit 2 is still blocked, including test collection failure. It
also covers interruption and is insufficient evidence of a module syntax
error. Timeout, no-tests and unknown evidence are likewise blocked. Existing
approvals pinned to an older prompt or candidate runner require a new scope.
The synthetic hosted checks cover a broken module repaired before pytest,
an ordinary failing test repaired after pytest and a collection failure
without repair. Stage timings without raw prompt or output remain planned.

### Docker-free Strata review

Strata review is a separate task from Unsloth coding with Docker tests.
Choose a registered Git checkout, one existing committed Python file, its goal,
the exact canonical loaded Strata model ID, and the configured loopback
endpoint. The default is http://127.0.0.1:8080/v1. A mistaken endpoint, a keyless
server, an alias, an unloaded model, and missing or inconsistent counts block
the task before the approval is spent. The API key is collected at readiness
check and launch and is kept only for the current request.

The [Strata reference](https://github.com/Niko1221/Strata/blob/b931c30634583e5db46bb8ef95433b13d588c249/docs/AI_REFERENCE.md)
documents OpenAI-compatible chat. The pinned server source defines
[loaded model metadata](https://github.com/Niko1221/Strata/blob/b931c30634583e5db46bb8ef95433b13d588c249/terminal/serve/server.py#L9799-L9826)
and [count-only chat rendering](https://github.com/Niko1221/Strata/blob/b931c30634583e5db46bb8ef95433b13d588c249/terminal/serve/server.py#L10882-L10935).
Forge uses that exact text-only OpenAI dialect with POST /tokenize and the
same body sent to POST /v1/chat/completions. There are no images, tools,
native tool calls, retained assistant turns or MCP. The reported count and
context, loaded canonical identity, and completion usage must agree. The
request ceiling is 12,288 tokens or the context less Strata's eight-token
margin, whichever is smaller. Forge reserves 4,096 output tokens.

A one-shot approved launch reads the sole pinned file deterministically during
preflight and sends the exact full counted prompt for one edit generation. It
does not ask the model to request the already-approved read. The new prompt
and contract invalidate older unspent scopes; existing receipts are retained.
The approved generation has a bounded 240-second request timeout and a
330-second claim deadline. The read, edit, compilation and diff constraints
are unchanged; failed stages report fixed diagnostic labels without raw output.
Forge compiles the proposed text and compares it in memory. No
module is imported or executed, no tests run, and no changes are written or
applied. The durable receipt shows review ready and test status not run.
Review the patch and run a separate trusted test workflow before applying.
Other files in the checkout are outside scope. A cancelled or interrupted
claim cannot publish a patch later or replay. Provider readiness can change
after a successful check.

The protocol tests use a scripted loopback Strata fixture and synthetic
Git repository. They cover the normal browser entry point and failures
without Docker. Compatibility with the actual installed Strata build and
live Qwen output requires separate verification. This action does not
support unknown count dialects or Strata in the Docker-tested workflow.

## Rust desktop and mobile application track (planned)

**Decision:** build the application host and shared client core in Rust, retaining
Forge's proven Python/FastAPI execution engine behind a versioned local API until
a replacement can pass the same integration tests. Avoid rewriting agent logic
as part of packaging. [Tauri 2](https://v2.tauri.app/blog/tauri-20/) supports
macOS, Windows, Linux, iOS and Android with a Rust host and a system WebView, so
reuse the current React/TypeScript console initially rather than maintain two UIs.
The frontend remains web UI code; this is a Rust-powered app, not a claim that
every UI component is Rust. If a fully Rust-written UI is required, prototype
[Dioxus](https://dioxuslabs.com/learn/0.7/guides/platforms/mobile/) against the
same Rust client core and compare accessibility, reliability, and packaging
before migrating. Swift/Kotlin platform glue is permitted for OS APIs where needed.

### Desktop app (macOS first, Windows/Linux follow)

- Proposed Cargo workspace: `crates/forge-client` for typed/versioned API models,
  event cursors, idempotency and process-independent session state;
  `apps/forge-desktop/src-tauri` for Rust shell, lifecycle, secure credentials and
  scoped IPC. Assess the existing experimental Rust operator CLI before factoring
  reusable code; do not duplicate the control-plane contract.
- Bundle the current UI and provide explicit start/stop/status for the local Forge
  service, one authenticated instance, model provider health, loaded context and
  task approval/receipt views. The desktop app must not install dependencies,
  start Docker/model services or run a shell without the operator's explicit action.
- Use loopback-only IPC/API, OS credential storage, scoped Tauri capabilities
  ([security docs](https://v2.tauri.app/security/capabilities/)), restricted navigation,
  no privileged WebView functions for remote content, no blanket filesystem or
  shell permission. Never pass raw model keys to JavaScript or include them in logs.
- Acceptance: actual macOS launch/quit/restart, persistent task and cancellation
  recovery, replay-safe approval, keyboard/screen-reader access, local inference
  and Docker smoke, signed build integrity and reproducible release instructions.
  Verify Windows/Linux separately; platform support is a target, not a current claim.

#### Desktop host implementation and verification

The macOS ARM64 beta candidate is under apps/forge-desktop. Tauri packages the
React console and uses a trusted, explicitly configured Forge Python runtime.
It uses its own app data directory and SQLite database. The Rust host owns
startup, authenticated readiness and shutdown of its child. The console uses
typed IPC operations scoped to the embedded window. The sidecar also limits its
HTTP routes to the desktop workflow. Model credentials are read from macOS
Keychain in Rust. The console never receives their values.

The macOS workflow builds a production application bundle and a separate
disposable test bundle. The native smoke exercises an approved synthetic
Strata goal through the actual WebView, a saved review-only receipt, reload,
relaunch and shutdown. Live model compatibility and the seven-day dogfood
window are separate requirements. See the [desktop setup guide](../apps/forge-desktop/README.md).

### Mobile companion (iOS and Android)

- Reuse Rust client/contract code and the shared UI with a mobile-appropriate
  task inbox, goal submission, live receipts/events, preview diffs, approval,
  cancellation, status and private notifications. Mobile acts as a companion;
  execution and model inference remain on the user's authorized desktop/worker.
- Desktop remains loopback-only by default. Introduce explicit opt-in pairing
  with per-device identity, short-lived single-use codes, authenticated encrypted
  transport, narrowly scoped revocable device credentials and exact action previews.
  Do not forward a control-plane admin bearer or expose Unsloth directly over LAN
  or internet. No unauthenticated tunnel, unsolicited cloud relay or background
  action; offline UI clearly marks stale state. Desktop asleep means work is
  deferred, rather than simulated on the phone or sent to a cloud model.
- Acceptance: simulator and physical test-device pairing, reconnect/event cursor
  recovery, malformed and stale approvals denied, duplicate message idempotency,
  revoke a lost device, no sensitive data in notification preview, and desktop
  unavailable state correctly reported. Accessibility, narrow-screen layout and
  mobile battery behavior are separately tested.
- Build local debug and simulator targets first. Public Apple/Google store
  distribution, signing/notarization, paid developer enrollment and optional
  relay hosting require explicit later approval; no fees or accounts activated.

These are planned milestones. Neither native app is implemented or released yet.
The immediate gate remains the approval-controlled PGE integration and local
end-to-end qualification above. Desktop/mobile clients must consume that same
verified runtime, not create a second execution path that bypasses controls.
