from forge_pge import forge_config
import os
import json
import re
import shlex
import subprocess
import sqlite3
import time
from pathlib import Path
from typing import Dict, Optional
from forge_pge.engine.state.schema import AgentState, Heartbeat
from forge_pge.forge_runtime.llm import executor_llm, EXECUTOR_SCHEMA, extract_json
from forge_pge.app.database import SessionLocal
from forge_pge.app.services import MemoryService
from forge_pge.engine.runtime import project_workspace
from forge_pge.forge_runtime.tools import ToolContext, ToolRequest, default_registry, host_execution_allowed
from forge_pge.forge_runtime.sandbox import ContainerSandbox, get_workspace
from forge_pge.forge_runtime.tool_catalog import tool_prompt, validate_tool_call
from forge_pge.forge_runtime.context_compactor import compact_messages

_SAFE_GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@{}^~:+-]*$")


def _git_diff(sandbox, ref: str, path: str) -> dict:
    """Inspect changes inside the active workspace without invoking a shell."""
    if not _SAFE_GIT_REF.fullmatch(ref):
        return {"status": "error", "message": "git_diff: invalid revision"}
    diff_cmd = ["git", "diff", "--no-ext-diff", "--end-of-options", ref]
    if path:
        diff_cmd.extend(["--", path])
    diff = sandbox.run(diff_cmd, timeout=20)
    recent = sandbox.run(["git", "log", "--oneline", "-8"], timeout=20)
    output = (diff.stdout or diff.stderr or "(no diff)")[:6000]
    if recent.returncode == 0 and recent.stdout:
        output += "\n--- recent checkpoints ---\n" + recent.stdout[:1000]
    return {"status": "success" if diff.returncode in {0, 1} else "error", "diff": output}

def record_tool_msg(tool_name: str, content: str, session_id: str | None = None):
    """Mirror a tool result only when the caller owns an explicit session.

    PGE runs are project-scoped, while Forge gateway sessions are user
    conversations. Selecting the newest global session conflates unrelated
    projects and injects autonomous tool output into an active chat.
    """
    session_id = session_id or os.getenv("FORGE_SESSION_ID")
    if not session_id:
        return
    db_path = forge_config.state_db_path()
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,))
        if cursor.fetchone() is None:
            conn.close()
            return
        
        cursor.execute("""
            INSERT INTO messages (session_id, role, tool_name, content, timestamp, active)
            VALUES (?, 'tool', ?, ?, ?, 1)
        """, (session_id, tool_name, content, time.time()))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Failed to insert tool msg to state.db: {e}")


def _is_placeholder_content(content: str) -> bool:
    lowered = (content or "").lower()
    markers = ("placeholder", "to be populated", "todo", "tbd")
    non_heading_lines = [line.strip() for line in (content or "").splitlines()
                         if line.strip() and not line.lstrip().startswith("#")]
    return any(marker in lowered for marker in markers) or not non_heading_lines

_WEB_DOCS_DB = forge_config.tooldocs_db_path()


def _venv_env(workspace: str) -> dict:
    """Environment with the project's .venv/bin and common toolchains
    prepended to PATH, so `pip`/`python`/`python3` always resolve to the
    project venv (fixes: host has no `pip`, only pip3; and installed packages
    being invisible to the test runner)."""
    env = dict(os.environ)
    extra = [os.path.join(workspace, ".venv", "bin"),
             os.path.join(workspace, "node_modules", ".bin"),
             "/opt/homebrew/bin", os.path.expanduser("~/.local/bin"),
             os.path.expanduser("~/.cargo/bin")]
    env["PATH"] = ":".join([p for p in extra if p]) + ":" + env.get("PATH", "")
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


# Argv vs shell is decided structurally, not by scanning for metacharacters.
# A run_command LIST is argv; it is only a malformed *shell-packed* list when it
# contains a token that is itself a shell OPERATOR (a standalone `&&`, `|`, `;`,
# or a redirect like `>/dev/null`). A metacharacter INSIDE a single argument —
# e.g. the `;` and `(` in `python3 -c "import sklearn; print(clf)"` — is data,
# not an operator, and must survive intact. (Observed failure: that semicolon
# used to trigger shell routing, and the unquoted join then split the -c code.)
_SHELL_OPERATORS = frozenset({
    "&&", "||", "|", ";", "&", ">", ">>", "<", "<<", "2>", "2>>", "2>&1",
    "&>", "1>", "1>&2",
})
_REDIRECT_PREFIXES = (">", "<", "2>", "1>", "&>")

# Paths whose write_file was blocked once as "looks like an edit". A second
# attempt on the same path is honored as an intentional overwrite — small models
# (omnicoder) only ever emit write_file and will deadlock forever otherwise.
_WRITE_BLOCK_SEEN: set = set()

# These operations are the minimum safe feedback loop for any coding task:
# inspect, verify, and run a sandbox-confined command. The semantic alignment
# classifier is deliberately not authoritative for them; otherwise it can
# reject `ls` or a test command merely because their argv lacks goal words.
_ALWAYS_RELEVANT_TOOLS = frozenset({
    "read_file", "list_files", "search_text", "grep", "glob", "git_diff",
    "run_command", "bash",
})


def _alignment_blocks_tool(tool_name: str, alignment: str) -> bool:
    return alignment == "distraction" and tool_name not in _ALWAYS_RELEVANT_TOOLS


def _normalize_tool_arguments(tool_name: str, arguments: dict) -> dict:
    """Accept the documented ``argv`` spelling for model-produced commands.

    The prompt advertises ``run_command(argv-array, ...)`` while the typed
    registry boundary expects ``command``. Normalize once here so both the
    prompt contract and the registry remain explicit and testable.
    """
    normalized = dict(arguments or {})
    if tool_name == "run_command" and "command" not in normalized and "argv" in normalized:
        normalized["command"] = normalized["argv"]
    return normalized


def _is_operator_token(token: str) -> bool:
    """A token that is a shell control/redirect operator in its own right.

    Exact operators (``&&``, ``|``, ``;`` …) or a redirect glued to its target
    (``>/dev/null``, ``2>&1``, ``>>log``). A token that merely *contains* a
    metacharacter inside a larger argument is not an operator.
    """
    if token in _SHELL_OPERATORS:
        return True
    return any(token.startswith(p) for p in _REDIRECT_PREFIXES)


def _command_tokens(args: dict) -> list[str] | None:
    """The argv token list from a payload (`command` or `argv`), or None."""
    for key in ("command", "argv"):
        seq = args.get(key)
        if isinstance(seq, list) and seq:
            return [str(t) for t in seq if str(t) != "timeout_seconds"]
    return None


def _shellish_run_command(args: dict) -> bool:
    """True when run_command must be routed through a real shell: a `command`
    STRING is always a shell line; a LIST is shell-packed only when it contains a
    standalone shell operator token. A list with metacharacters merely *inside*
    an argument (a `-c` code string) stays argv and is NOT shellish."""
    cmd = args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return True
    tokens = _command_tokens(args)
    if tokens is None:
        return False
    return any(_is_operator_token(tok) for tok in tokens)


def _run_command_string(args: dict) -> str:
    """Shell string from a shell-packed run_command payload.

    A `command` string is returned verbatim. For a shell-packed list, operator
    tokens are emitted raw while every non-operator token is shell-quoted, so an
    embedded metacharacter (e.g. inside `-c "...; ..."`) remains a single datum
    instead of a new shell statement."""
    cmd = args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return cmd
    tokens = _command_tokens(args)
    if not tokens:
        return ""
    return " ".join(tok if _is_operator_token(tok) else shlex.quote(tok) for tok in tokens)


def _detect_project_stack(sandbox) -> str:
    """Detect the project stack from workspace marker files."""
    if sandbox.exists("Cargo.toml"):
        return "rust"
    if sandbox.exists("CMakeLists.txt"):
        return "cpp"
    if sandbox.exists("package.json"):
        return "node"
    return "python"


_RUN_TESTS_CMD = {
    "rust": "cargo test 2>&1",
    "cpp": "cmake -S . -B build >/dev/null 2>&1 && cmake --build build >/dev/null 2>&1 && cd build && ctest --output-on-failure 2>&1",
    "node": "npm test 2>&1",
    "python": 'if python3 -c "import pytest" >/dev/null 2>&1; then python3 -m pytest -q 2>&1; else python3 -m unittest discover -v 2>&1; fi',
}
_BUILD_CMD = {
    "rust": "cargo build 2>&1", "cpp": "cmake -S . -B build 2>&1 && cmake --build build 2>&1",
    "node": "npm run build --if-present 2>&1", "python": "python3 -m compileall -q .",
}
_AUDIT_DEPS_CMD = {
    "rust": "cargo audit 2>&1", "cpp": "echo 'dependency audit skipped for C++'",
    "node": "npm audit --audit-level=high 2>&1", "python": "pip-audit 2>&1",
}


def _lint_cmd(stack: str, fix: bool) -> str:
    if stack == "rust":
        return f"cargo clippy {'--fix --allow-dirty --allow-staged' if fix else ''} 2>&1"
    if stack == "cpp":
        mode = "-i" if fix else "--dry-run --Werror"
        return f"if command -v clang-format >/dev/null 2>&1; then find . -type f -print0 | xargs -0 -r clang-format {mode}; else false; fi"
    if stack == "node":
        return f"npx --yes eslint . {'--fix' if fix else ''} 2>&1"
    return ("(command -v ruff >/dev/null 2>&1 || pip install --quiet ruff) "
            f"&& ruff check . {'--fix' if fix else ''} 2>&1")


def _ensure_venv(workspace: str) -> str:
    """Create <workspace>/.venv once; return its python path."""
    import subprocess as _vsp
    vpy = os.path.join(workspace, ".venv", "bin", "python")
    if not os.path.exists(vpy):
        _vsp.run(["python3", "-m", "venv", os.path.join(workspace, ".venv")],
                 capture_output=True, timeout=120)
    return vpy if os.path.exists(vpy) else "python3"


def _fetch_doc(url: str) -> str:
    """curl a documentation URL ONCE; cache the text in tools_db forever.
    Subsequent fetches of the same URL are served from the cache."""
    import sqlite3, subprocess as _sp
    if not url.startswith(("http://", "https://")):
        return json.dumps({"status": "error", "message": "url must be http(s)"})
    con = sqlite3.connect(_WEB_DOCS_DB, timeout=3)
    con.execute("""CREATE TABLE IF NOT EXISTS web_docs (
        url TEXT PRIMARY KEY, content TEXT NOT NULL, fetched_at TEXT NOT NULL)""")
    row = con.execute("SELECT content FROM web_docs WHERE url=?", (url,)).fetchone()
    if row:
        con.close()
        return json.dumps({"status": "success", "cached": True, "content": row[0][:8000]})
    r = _sp.run(["curl", "-sL", "--max-time", "30", "--max-filesize", "2000000", url],
                capture_output=True, text=True, timeout=40)
    if r.returncode != 0 or not r.stdout:
        con.close()
        return json.dumps({"status": "error", "message": f"fetch failed (curl exit {r.returncode})"})
    text = r.stdout
    if "<html" in text[:1000].lower():
        import re as _re
        text = _re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=_re.S | _re.I)
        text = _re.sub(r"<[^>]+>", " ", text)
        text = _re.sub(r"\s+", " ", text)
    from datetime import datetime, timezone
    con.execute("INSERT OR REPLACE INTO web_docs(url,content,fetched_at) VALUES (?,?,?)",
                (url, text[:60000], datetime.now(timezone.utc).isoformat()))
    con.commit(); con.close()
    return json.dumps({"status": "success", "cached": False, "content": text[:8000]})


def executor_node(state: AgentState) -> Dict:
    """
    Generator (Executor) Node: Performs the actual work for the current task.
    This node acts as the 'Worker'.
    """
    active_task = state.get('active_task')
    if not active_task:
        return {"heartbeat": None}

    project_id = state.get("project_id")
    if not project_id:
        raise ValueError("executor_node requires 'project_id' in state")
    db_workspace = SessionLocal()
    try:
        from forge_pge.engine.runtime import assert_bound_task
        assert_bound_task(db_workspace, state)
        workspace = project_workspace(db_workspace, project_id)
    finally:
        db_workspace.close()
    
    # Fetch only project-scoped durable state. Interactive Forge history is
    # deliberately excluded from the autonomy prompt.
    db = SessionLocal()
    try:
        service = MemoryService(db)
        context_pack = service.build_context_pack(project_id, goal_id=state["bound_goal_id"]) if state.get("bound_goal_id") else service.build_context_pack(project_id)
    except Exception as e:
        if state.get("bound_goal_id"):
            raise
        print(f"Error fetching context pack: {e}")
        context_pack = {
            "PROJECT": {"goal": state["goal"].description if state.get("goal") else ""},
            "NON_NEGOTIABLE_CONSTRAINTS": [],
            "DECISIONS_ALREADY_MADE": [],
            "RELEVANT_FILES": [],
            "RUNTIME_TOOL_STATE": {"recent_tool_invocations": [], "active_sandbox_info": {}}
        }
    finally:
        db.close()

    runtime_tool_state = context_pack.get("RUNTIME_TOOL_STATE", {})
    repo_context = context_pack.get("REPO_CONTEXT", {})
    compression = context_pack.get("CONTEXT_COMPRESSION", {})
    if compression.get("snapshot_id"):
        print("Headroom context: "
              f"{compression.get('tokens_before', 0)} -> {compression.get('tokens_after', 0)} "
              f"tokens (saved {compression.get('tokens_saved', 0)}), "
              f"snapshot={compression['snapshot_id']}")
    elif compression.get("status") == "fallback_uncompressed":
        print(f"Headroom fallback: {compression.get('error')}")
    active_sandbox = runtime_tool_state.get("active_sandbox_info", {})
    tool_state_str = ""
    if active_sandbox:
        tool_state_str += f"Project workspace: {active_sandbox.get('workspace', workspace)}\n"

    # THE SINGLE SOURCE OF TRUTH: the verbatim audit tests. The executor must
    # satisfy these EXACT commands/strings — without them it satisfies its own
    # interpretation while the evaluator enforces the auditor's literals, and
    # the two never meet (observed: unit suite green for hours while audit
    # test T3 demanded an exact error sentence the executor never saw).
    acceptance = ""
    try:
        from forge_pge.engine.nodes.auditor_node import load_audit_tests
        db_t = SessionLocal()
        try:
            for t in (load_audit_tests(db_t, project_id, state["bound_goal_id"]) if state.get("bound_goal_id") else load_audit_tests(db_t, project_id)):
                acceptance += (f"- {t.get('id')}: run `{t.get('command')}` -> must exit "
                               f"{t.get('expect_exit', 0)}")
                if t.get("expect_substring"):
                    acceptance += f" and print text containing EXACTLY: {t['expect_substring']!r}"
                acceptance += "\n"
        finally:
            db_t.close()
    except Exception:
        if state.get("bound_goal_id"):
            raise
    acceptance = acceptance or "(no acceptance tests issued yet)"

    # Compact context from the steward (small local model filters DB state
    # down to what THIS task needs — raw dumps bloated prompts with stale data).
    try:
        from forge_pge.engine.steward import compact_context
        if state.get("bound_goal_id"):
            from forge_pge.engine.steward import snapshot_from_pack
            steward_brief = compact_context(project_id, active_task.title, snapshot=snapshot_from_pack(context_pack)) or "(no briefing)"
        else:
            steward_brief = compact_context(project_id, active_task.title) or "(no briefing)"
    except Exception:
        steward_brief = "(steward unavailable)"

    # Feedback from the previous evaluation — this is what makes each attempt
    # DIFFERENT from the last one instead of replaying it verbatim.
    last_eval = state.get("last_eval") or {}
    prev_hb = state.get("heartbeat")
    feedback_parts = []
    if last_eval.get("reason"):
        feedback_parts.append(f"EVALUATOR VERDICT ON YOUR LAST ATTEMPT: {last_eval['reason']}")
    if last_eval.get("missing_items"):
        feedback_parts.append(f"CONTRACT ITEMS STILL UNMET: {last_eval['missing_items']}")
    if prev_hb is not None and getattr(prev_hb, "progress_summary", ""):
        feedback_parts.append(f"YOUR PREVIOUS SELF-REPORT: {prev_hb.progress_summary[:400]}")
    feedback_str = ""
    if feedback_parts:
        feedback_str = ("PREVIOUS ATTEMPT FEEDBACK (do something DIFFERENT this time; "
                        "do not repeat the same actions or the same heartbeat):\n"
                        + "\n".join(feedback_parts) + "\n\n")

    # Construct the System Instruction / Prompt
    system_prompt = f"""You are a Persistent Task Executor.

PROJECT GOAL: {context_pack.get('PROJECT', {}).get('goal', '')}
CURRENT TASK: {active_task.title}
TASK DESCRIPTION: {active_task.description}

ACCEPTANCE TESTS (the evaluator runs these EXACT commands to decide completion —
satisfy them LITERALLY, including exact output strings and exit codes):
{acceptance}
TEST HIERARCHY RULE: acceptance tests OUTRANK your own unit tests. If the
program already satisfies an acceptance test but your unit tests disagree,
fix YOUR UNIT TESTS to match the acceptance behavior — never change working
program behavior to satisfy a unit test.

STEWARD BRIEFING (fresh from the DB, stale context filtered out):
{steward_brief}

DYNAMIC AUDITOR REPAIR PACK (fresh durable facts; follow next_action and avoid repeats):
{json.dumps(state.get('dynamic_audit_context') or {}, default=str)[:12000]}

REPO CONTEXT PACK (deterministic; use steering.next_actions and steering.completion_gate):
{json.dumps(repo_context, default=str)[:12000]}

LESSONS / PREVIOUS MISTAKES (do not repeat):
{json.dumps(context_pack.get('LESSONS_AND_MISTAKES', []))}

OPEN BUGS / BLOCKERS / RISKS:
{json.dumps(context_pack.get('OPEN_BUGS_BLOCKERS_RISKS', []))}

RELEVANT FILES:
{json.dumps(context_pack.get('RELEVANT_FILES', []))}

RUNTIME TOOL STATE:
{tool_state_str}

{feedback_str}Your goal:
Perform the specific 'Next Step' required to achieve this task. Use your tools to perform the work.
AGENTIC CODING TOOLKIT (arguments shown; call exactly one per JSON block):
{tool_prompt()}
Use the smallest matching tool and read before editing. Tool descriptions do not grant
permission to bypass sandbox, approval or network policy.
Verification evidence is recorded automatically from actual tool results. You
cannot create evidence records directly.

You MUST respond with a single, valid JSON block ONLY.

To call a tool, output a JSON block like:
{{
  "type": "tool_call",
  "name": "write_file",
  "arguments": {{
    "path": "hello.py",
    "content": "print('Hello, Autonomy!')"
  }}
}}

Once you have completed the task or if you are blocked, output a Heartbeat JSON block:
{{
  "type": "heartbeat",
  "progress_summary": "Details of the files written/commands run and verification results",
  "next_task_description": "What to do in the next task",
  "blocker": null or "detailed explanation if blocked",
  "resume_instruction": "How a human/agent can resume work"
}}

Do NOT wrap the JSON block in any other text. Output ONLY the JSON block.
"""

    messages = [
        {"role": "user", "content": system_prompt}
    ]

    # One graph step permits one model decision and at most one tool call.
    # LangGraph owns iteration and durable state; a nested agent loop hid
    # repeated writes inside one node and exhausted its private budget before
    # the planner/evaluator could advance the task queue.
    # ONE iteration per turn deadlocks the executor: with a fresh transcript
    # each graph turn it reads a file, the budget ends, and next turn it has
    # no memory of what it read — so it reads again forever and can never
    # write (observed live: 17 consecutive read_file-only turns). A
    # read->write->verify->heartbeat cycle needs 4.
    max_iterations = int(os.getenv("PGE_MAX_EXECUTOR_ITERATIONS", "4"))
    tools_executed = []
    turn_action_sigs = []
    for iteration in range(max_iterations):
        print(f"--- Executor Turn {iteration + 1} ---")
        try:
            # Project, rather than mutate, the earlier complete tool exchanges.
            # The estimator is approximate; it does not resize the local model's
            # context window or weaken acceptance/verification evidence.
            try:
                projected_messages, projection = compact_messages(messages)
            except Exception as projection_error:
                print(f"Context projection unavailable ({type(projection_error).__name__}); preserving history")
                projected_messages, projection = messages, None
            if projection and (projection["compacted"] or projection["still_over_threshold"]):
                print(f"Executor context estimate: {projection['tokens_before']} -> {projection['tokens_after']} "
                      f"(chars/4; folded={projection.get('folded_messages', 0)}; "
                      f"above trigger={projection['still_over_threshold']})")
                db_projection = None
                try:
                    db_projection = SessionLocal()
                    MemoryService(db_projection).record_event(
                        project_id=project_id, task_id=active_task.id,
                        event_type="executor_context_projection", actor="executor",
                        content="Estimated context projection (not verification evidence)",
                        metadata={**projection, "iteration": iteration + 1},
                    )
                except Exception as projection_error:
                    # Optional observability may fail; never log raw messages or
                    # claim that the durable event was written on failure.
                    print(f"Context projection event unavailable ({type(projection_error).__name__})")
                finally:
                    if db_projection is not None:
                        try:
                            db_projection.close()
                        except Exception:
                            pass
            # Fully local: the 12B executes; the e2b steward coaches it via
            # the steering directives (loop/regression/error detection).
            response_raw = None
            # PHASE 1 — REASON (conditional): the extra ~700-token reasoning
            # pass earns its cost only when the task is HARD — a repair task,
            # a task already attempted (carrying evaluator feedback), or a
            # later in-turn iteration recovering from a tool error. On a fresh
            # task's first action it is wasted tokens; skip it then.
            _attempts = (state.get("task_attempts") or {}).get(active_task.id, 0)
            _hard = (active_task.title.startswith("Make audit test")
                     or _attempts >= 1 or iteration >= 1
                     or bool((state.get("last_eval") or {}).get("reason")))
            analysis = ""
            if _hard:
                try:
                    analysis = executor_llm.reason(projected_messages + [{"role": "user", "content":
                        "Before acting: in at most 6 short lines, state (1) what the "
                        "failing acceptance/unit test actually requires, (2) what the "
                        "last tool outputs proved, (3) the MINIMAL next action and "
                        "which tool with what arguments. Plain text only."}])
                    if analysis:
                        print(f"🧠 Executor analysis: {analysis[:140]}")
                except Exception:
                    analysis = ""
            act_messages = list(projected_messages)
            if analysis:
                act_messages.append({"role": "user", "content":
                    f"YOUR ANALYSIS (follow it):\n{analysis}\n\nNow emit ONLY the "
                    "single JSON block (tool_call or heartbeat) that executes this plan."})
            try:
                if response_raw is None:
                    response_raw = executor_llm.generate_chat(act_messages, schema=EXECUTOR_SCHEMA)
            except Exception as llm_err:
                # Backend timeout/unreachable: report it as a failed turn
                # instead of crashing the whole LangGraph run.
                print(f"💥 Executor LLM call failed: {llm_err}")
                return {"heartbeat": Heartbeat(
                    progress_summary=f"FAILED: LLM backend error this turn ({str(llm_err)[:150]}). No work done.",
                    next_task_description="Retry the same task next cycle",
                    blocker=None,
                    resume_instruction="Backend was slow/unreachable; the loop continues next cycle.")}
        except Exception as model_error:
            error_name = type(model_error).__name__
            db_error = SessionLocal()
            try:
                MemoryService(db_error).record_learning_stage(
                    project_id, active_task.id, "fail",
                    f"Local model call failed: {error_name}",
                    {"error_type": error_name, "iteration": iteration + 1},
                )
            finally:
                db_error.close()
            return {"heartbeat": Heartbeat(
                progress_summary=f"NO-ACTION TURN: local model call failed ({error_name}).",
                next_task_description="Retry the same bounded task after the local model is healthy.",
                blocker=None,
                resume_instruction="Resume from durable task evidence; do not repeat completed tool calls.",
            )}
        print(f"LLM Raw Output:\n{response_raw}\n")
        
        # Clean JSON block — extract_json handles think-tags, fences, and the
        # junk-wrapped payloads small local models emit.
        try:
            data = json.loads(extract_json(response_raw))
            if "action" in data and "type" not in data:
                data["type"] = "tool_call"
            if "action_input" in data and "arguments" not in data:
                data["arguments"] = data.pop("action_input")
        except Exception as parse_err:
            print(f"Failed to parse LLM JSON output: {parse_err}")
            # Append error message to LLM and retry
            messages.append({"role": "assistant", "content": response_raw})
            messages.append({"role": "user", "content": "Error: Output was not valid JSON. Please return ONLY a valid JSON block as specified."})
            continue

        msg_type = data.get("type")
        if msg_type == "heartbeat":
            if not tools_executed:
                data["progress_summary"] = ("NO-ACTION TURN (no tool executed; treat as zero "
                                            "progress): ") + data.get("progress_summary", "")
            # Successfully finished execution
            try:
                # Hard caps: a stuck model writes longer and longer self-
                # summaries that get fed forward and balloon every prompt
                # ("summarisation getting longer, nothing else happening").
                heartbeat = Heartbeat(
                    progress_summary=(data.get("progress_summary", "") or "")[:500],
                    next_task_description=(data.get("next_task_description", "") or "")[:300],
                    blocker=(data.get("blocker") or None) and str(data.get("blocker"))[:300],
                    resume_instruction=(data.get("resume_instruction", "") or "")[:300]
                )
                return {"heartbeat": heartbeat,
                        "last_actions": list(turn_action_sigs)}
            except Exception as e:
                print(f"Error constructing heartbeat schema: {e}")
                return {"heartbeat": Heartbeat(
                    progress_summary=f"FAILED: heartbeat malformed ({e})",
                    next_task_description="Retry the task",
                    blocker=None,
                    resume_instruction="Emit a valid heartbeat JSON")}

        elif msg_type == "tool_call":
            tool_name = data.get("name")
            try:
                args = validate_tool_call(tool_name, data.get("arguments", {}))
            except ValueError as error:
                messages.append({"role": "assistant", "content": response_raw})
                messages.append({"role": "user", "content": f"Tool request rejected: {error}. Correct it and retry."})
                continue
            tools_executed.append(tool_name)
            try:
                import hashlib as _hl
                _sig = f"{tool_name}:{_hl.md5(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:8]}"
                turn_action_sigs.append(_sig)
            except Exception:
                pass
            print(f"🔧 Checking alignment and executing tool: {tool_name} with args: {args}")
            
            # Format action description to check against active task keywords
            action_desc = f"{tool_name}: " + ", ".join(f"{k}={v}" for k, v in args.items())
            db_alignment = SessionLocal()
            try:
                service_align = MemoryService(db_alignment)
                alignment = service_align.classify_task_alignment(project_id, action_desc, goal_id=state["bound_goal_id"]) if state.get("bound_goal_id") else service_align.classify_task_alignment(project_id, action_desc)
            except Exception as e:
                print(f"Alignment check failed: {e}")
                alignment = "distraction"
            finally:
                db_alignment.close()
                
            tool_result = ""
            # PRECONDITION CHECK (SDOF Algorithm 1 §5): structurally block a
            # write_file that is really an EDIT of an existing file — this is
            # the dispatch-layer enforcement of minimal-diff editing that the
            # prompt alone could not achieve (whole-file rewrites perturbed
            # working code 18x in one run). A genuine new file is allowed.
            _precond_block = None
            if tool_name == "write_file" and not _alignment_blocks_tool(tool_name, alignment):
                try:
                    precondition_sandbox = get_workspace(project_id, workspace)
                    _wp = args["path"]
                    if precondition_sandbox.is_file(_wp):
                        precondition_read = default_registry().execute(
                            ToolContext(workspace=Path(workspace), sandbox=precondition_sandbox,
                                        allow_write=False, allow_shell=False, allow_network=False),
                            ToolRequest("read_file", {"path": _wp}),
                        )
                        if (not precondition_read.ok or precondition_read.truncated
                                or "\ufffd" in precondition_read.data.get("content", "")
                                or "\x00" in precondition_read.data.get("content", "")):
                            _precond_block = "PRECONDITION_FAIL: existing file could not be read completely and losslessly; use a bounded patch in the sandbox."
                        else:
                            _old_lines = precondition_read.data.get("content", "").splitlines()
                            _new_lines = args["content"].splitlines()
                            _overlap = len(set(_old_lines) & set(_new_lines)) / max(len(_old_lines), 1)
                            _key = (project_id, _wp)
                            if _overlap > 0.4 and len(_old_lines) > 120 and _key not in _WRITE_BLOCK_SEEN:
                                _WRITE_BLOCK_SEEN.add(_key)
                                _precond_block = ("PRECONDITION_FAIL: write_file resembles an edit. "
                                                  "Use edit_file(path, old_string, new_string).")
                except Exception:
                    _precond_block = "PRECONDITION_FAIL: selected workspace unavailable or path invalid."
            if _precond_block is not None:
                tool_result = json.dumps({"status": "error", "message": _precond_block})
                print(f"🚧 {_precond_block[:90]}")
            elif _alignment_blocks_tool(tool_name, alignment):
                tool_result = json.dumps({
                    "status": "error",
                    "message": f"BLOCKED: The action '{action_desc}' was flagged as a distraction/drift from the active task. Please focus strictly on completing the active task: {active_task.title}."
                })
                print(f"⚠️ Guardrail Blocked Distraction Tool Call: {action_desc}")
            else:
                try:
                    # The auditor has normally initialized this cached
                    # project sandbox already. Resolve it here as the single
                    # authority for executor tools too; never fall back to
                    # host shell execution when Docker isolation is absent.
                    sandbox = get_workspace(project_id, workspace)
                    if tool_name == "edit_file":
                        # SURGICAL EDIT: exact unique-string replacement so the
                        # 12B changes only the lines that are wrong, instead of
                        # regenerating the whole file from memory (which
                        # perturbed working code 18x in one run -> regressions
                        # -> reverts). Routed through the sandboxed registry.
                        _ctx = ToolContext(workspace=Path(workspace), sandbox=sandbox, allow_write=True,
                                           allow_shell=False, allow_network=False,
                                           allowed_hosts=frozenset())
                        _path = str(args.get("path", "")); _old = args.get("old_string", "")
                        _new = args.get("new_string", "")
                        _rd = default_registry().execute(_ctx,
                            ToolRequest("read_file", {"path": _path}, call_id="edit-read"))
                        if not _rd.ok:
                            tool_result = json.dumps({"status": "error",
                                "message": f"edit_file: cannot read {_path}: {_rd.error}"})
                        elif (_rd.truncated or "\ufffd" in _rd.data.get("content", "")
                              or "\x00" in _rd.data.get("content", "")):
                            tool_result = json.dumps({"status": "error", "message":
                                "edit_file refused an incomplete or lossy read. NO changes applied; "
                                "use a bounded exact patch in the sandbox instead."})
                        else:
                            _content = _rd.data.get("content", "")
                            _cnt = _content.count(_old) if _old else 0
                            _all = bool(args.get("replace_all"))
                            if _cnt == 0:
                                tool_result = json.dumps({"status": "error",
                                    "message": f"edit_file: old_string NOT FOUND in {_path}. "
                                    "read_file first and copy an EXACT snippet (with whitespace)."})
                            elif _cnt > 1 and not _all:
                                tool_result = json.dumps({"status": "error",
                                    "message": f"edit_file: old_string appears {_cnt}x in {_path} — "
                                    "include surrounding lines to make it UNIQUE, or pass "
                                    "replace_all=true to change every occurrence (e.g. a rename)."})
                            else:
                                _patched = _content.replace(_old, _new) if _all else _content.replace(_old, _new, 1)
                                _wr = default_registry().execute(_ctx, ToolRequest("write_file",
                                    {"path": _path, "content": _patched},
                                    call_id="edit-write"))
                                tool_result = json.dumps(_wr.to_dict())
                                record_tool_msg("edit_file", tool_result[:200])
                                if _wr.ok:
                                    _dbx = SessionLocal()
                                    try:
                                        MemoryService(_dbx).record_file_change(
                                            project_id=project_id, task_id=active_task.id,
                                            file_path=_wr.data["path"],
                                            change_summary=f"Edited {Path(_wr.data['path']).name}",
                                            reason="surgical edit")
                                    finally:
                                        _dbx.close()
                    elif tool_name == "multi_edit":
                        # Atomic batch of exact edits to ONE file in a single
                        # tool call — cuts LLM round-trips (the 12B's dominant
                        # cost) when several lines need changing. All-or-nothing:
                        # if any edit's old_string is missing/ambiguous, NONE apply.
                        _ctx = ToolContext(workspace=Path(workspace), sandbox=sandbox, allow_write=True,
                                           allow_shell=False, allow_network=False, allowed_hosts=frozenset())
                        _path = str(args.get("path", "")); _edits = args.get("edits") or []
                        _rd = default_registry().execute(_ctx,
                            ToolRequest("read_file", {"path": _path}, call_id="me-read"))
                        if not _rd.ok:
                            tool_result = json.dumps({"status": "error",
                                "message": f"multi_edit: cannot read {_path}: {_rd.error}"})
                        elif (_rd.truncated or "\ufffd" in _rd.data.get("content", "")
                              or "\x00" in _rd.data.get("content", "")):
                            tool_result = json.dumps({"status": "error", "message":
                                "multi_edit refused an incomplete or lossy read. NO changes applied; "
                                "use a bounded exact patch in the sandbox instead."})
                        else:
                            _c = _rd.data.get("content", ""); _err = None
                            for _i, _e in enumerate(_edits):
                                _o = _e.get("old_string", ""); _n = _e.get("new_string", "")
                                _k = _c.count(_o) if _o else 0
                                if _k == 0:
                                    _err = f"edit #{_i+1}: old_string not found"; break
                                if _k > 1 and not _e.get("replace_all"):
                                    _err = f"edit #{_i+1}: old_string appears {_k}x — make it unique or replace_all"; break
                                _c = _c.replace(_o, _n) if _e.get("replace_all") else _c.replace(_o, _n, 1)
                            if _err:
                                tool_result = json.dumps({"status": "error",
                                    "message": f"multi_edit aborted ({_err}). NO changes applied — fix and resend all edits."})
                            else:
                                _wr = default_registry().execute(_ctx, ToolRequest("write_file",
                                    {"path": _path, "content": _c}, call_id="me-write"))
                                tool_result = json.dumps(_wr.to_dict())
                                record_tool_msg("multi_edit", tool_result[:200])
                                if _wr.ok:
                                    _dbx = SessionLocal()
                                    try:
                                        MemoryService(_dbx).record_file_change(
                                            project_id=project_id, task_id=active_task.id,
                                            file_path=_wr.data["path"],
                                            change_summary=f"Multi-edited {Path(_wr.data['path']).name} ({len(_edits)} edits)",
                                            reason="batch surgical edit")
                                    finally:
                                        _dbx.close()

                    elif tool_name == "git_diff":
                        # Let the model SEE what changed — its own last edit and
                        # the ratchet's reverts. Critical for self-correction:
                        # without it the 12B re-derives state blindly each turn.
                        _ref = str(args.get("ref", "HEAD"))
                        _gp = str(args.get("path", ""))
                        try:
                            tool_result = json.dumps(_git_diff(sandbox, _ref, _gp))
                        except Exception as _de:
                            tool_result = json.dumps({"status": "error", "message": f"git_diff: {_de}"})
                        record_tool_msg("git_diff", tool_result[:200])

                    elif tool_name == "install_deps":
                        # DETERMINISTIC dependency install — the model only
                        # names packages + manager; the harness gets the
                        # incantation right (venv for pip, etc.) so a small
                        # model can't fail on `pip` vs `pip3`, missing venv, or
                        # PATH. Full network.
                        from forge_pge.forge_runtime.tools import host_execution_allowed as _host_exec
                        import subprocess as _isp
                        import shlex as _shlex
                        _mgr = (args.get("manager") or "pip").lower()
                        _pkgs = args.get("packages") or []
                        if isinstance(_pkgs, str): _pkgs = _pkgs.split()
                        _envp = _venv_env(workspace)
                        try:
                            if type(sandbox).__name__ != "ContainerSandbox" and not _host_exec():
                                raise ValueError("dependency installation is disabled outside an isolated container")
                            if _mgr in ("pip", "python", "pip3"):
                                # The project path is only a host-side display
                                # path in container mode. Run the install via
                                # the same Workspace object as every later
                                # command; a host subprocess here creates the
                                # PEP 668 loop and leaves the container without
                                # the dependency it just reported installing.
                                _pkg_text = " ".join(_shlex.quote(str(p)) for p in _pkgs)
                                _cmd = ["/bin/bash", "-lc",
                                        f"python3 -m venv .venv && .venv/bin/python -m pip install {_pkg_text}"]
                            elif _mgr in ("npm", "node"):
                                _cmd = ["npm", "install", *[str(p) for p in _pkgs]]
                            elif _mgr == "brew":
                                _cmd = ["brew", "install", *_pkgs]
                            elif _mgr == "cargo":
                                _cmd = ["cargo", "add", *_pkgs]
                            else:
                                _cmd = [_mgr, "install", *_pkgs]
                            if type(sandbox).__name__ == "ContainerSandbox":
                                _ir = sandbox.run(_cmd, timeout=600)
                                _returncode, _stdout, _stderr = _ir.returncode, _ir.stdout, _ir.stderr
                            else:
                                _ir = _isp.run(_cmd, capture_output=True, text=True,
                                               timeout=600, cwd=workspace, env=_envp)
                                _returncode, _stdout, _stderr = _ir.returncode, _ir.stdout, _ir.stderr
                            tool_result = json.dumps({
                                "status": "success" if _returncode == 0 else "error",
                                "manager": _mgr, "packages": _pkgs,
                                "exit_code": _returncode,
                                "stdout": (_stdout or "")[-3000:],
                                "stderr": (_stderr or "")[-3000:],
                                "note": "pip packages installed into ./.venv — tests run with .venv on PATH automatically."})
                        except _isp.TimeoutExpired:
                            tool_result = json.dumps({"status": "error", "message": "install timed out (600s)"})
                        except Exception as _ie:
                            tool_result = json.dumps({"status": "error", "message": f"install_deps: {_ie}"})
                        record_tool_msg("install_deps", tool_result[:200])

                    elif tool_name == "bash":
                        if not isinstance(sandbox, ContainerSandbox) and not host_execution_allowed():
                            raise ValueError("host command execution is disabled; explicit opt-in is required")
                        # Real shell (pipes, redirects, &&, globs) — the
                        # registry run_command is argv-only. Sandboxed to the
                        # workspace; output recorded as test-run evidence.
                        _cmd = args.get("command", "")
                        _to = min(int(args.get("timeout_seconds", 120) or 120), 600)
                        try:
                            _r = sandbox.run(["/bin/bash", "-lc", _cmd], timeout=_to)
                            tool_result = json.dumps({"status": "success" if _r.returncode == 0 else "error",
                                "exit_code": _r.returncode, "stdout": (_r.stdout or "")[-6000:],
                                "stderr": (_r.stderr or "")[-3000:]})
                        except subprocess.TimeoutExpired:
                            tool_result = json.dumps({"status": "error", "message": f"bash timed out after {_to}s"})
                        except Exception as _be:
                            tool_result = json.dumps({"status": "error", "message": f"bash: {_be}"})
                        record_tool_msg("bash", tool_result[:200])
                        _dbb = SessionLocal()
                        try:
                            MemoryService(_dbb).record_test_run(project_id=project_id,
                                task_id=active_task.id, command=_cmd,
                                status="success" if '"status": "success"' in tool_result else "failure",
                                output_summary=tool_result[:300])
                        except Exception:
                            pass
                        finally:
                            _dbb.close()

                    elif tool_name == "grep":
                        context = ToolContext(workspace=Path(workspace), sandbox=sandbox,
                                              allow_write=False, allow_shell=False, allow_network=False)
                        result = default_registry().execute(context, ToolRequest("search_text", {
                            "query": args["pattern"], "path": args.get("path", "."),
                        }))
                        tool_result = json.dumps(result.to_dict())
                        record_tool_msg("grep", tool_result[:200])

                    elif tool_name == "glob":
                        from pathlib import PurePosixPath
                        pattern = args.get("pattern", "**/*")
                        if PurePosixPath(pattern).is_absolute() or ".." in PurePosixPath(pattern).parts:
                            raise ValueError("glob pattern must stay in the workspace")
                        entries = sandbox.list_files(".", limit=2000)
                        nested_pattern = pattern[3:] if pattern.startswith("**/") else None
                        hits = []
                        truncated = len(entries) == 2000
                        for entry in entries:
                            p = PurePosixPath(entry)
                            if not (p.match(pattern) or (nested_pattern and p.match(nested_pattern))):
                                continue
                            if not sandbox.is_file(entry):
                                continue
                            if len(hits) == 300:
                                truncated = True
                                break
                            hits.append(entry)
                        tool_result = json.dumps({"status": "success", "files": hits,
                                                  "truncated": truncated})
                        record_tool_msg("glob", tool_result[:200])

                    elif tool_name == "run_command" and _shellish_run_command(args):
                        if not isinstance(sandbox, ContainerSandbox) and not host_execution_allowed():
                            raise ValueError("host command execution is disabled; explicit opt-in is required")
                        # The model handed run_command a SHELL line (pipes, >,
                        # ;, $(), &&) — the argv-only registry tool would mangle
                        # it. Run it through a real shell, like the bash tool.
                        _cmd = _run_command_string(args)
                        _to = min(int(args.get("timeout_seconds", 120) or 120), 600)
                        try:
                            _r = sandbox.run(["/bin/bash", "-lc", _cmd], timeout=_to)
                            tool_result = json.dumps({"ok": _r.returncode == 0, "tool": "run_command",
                                "status": "success" if _r.returncode == 0 else "error",
                                "exit_code": _r.returncode, "stdout": (_r.stdout or "")[-6000:],
                                "stderr": (_r.stderr or "")[-3000:]})
                        except subprocess.TimeoutExpired:
                            tool_result = json.dumps({"ok": False, "status": "error",
                                "message": f"run_command timed out after {_to}s"})
                        except Exception as _re:
                            tool_result = json.dumps({"ok": False, "status": "error",
                                "message": f"run_command: {_re}"})
                        record_tool_msg("run_command", tool_result[:200])
                        _dbr = SessionLocal()
                        try:
                            MemoryService(_dbr).record_test_run(project_id=project_id,
                                task_id=active_task.id, command=_cmd,
                                status="success" if '"status": "success"' in tool_result else "failure",
                                output_summary=tool_result[:300])
                        except Exception:
                            pass
                        finally:
                            _dbr.close()

                    elif tool_name in default_registry().names:
                        allowed_hosts = frozenset(
                            host.strip().lower()
                            for host in os.getenv("FORGE_BROWSER_ALLOWED_HOSTS", "").split(",")
                            if host.strip()
                        )
                        context = ToolContext(
                            workspace=Path(workspace),
                            sandbox=sandbox,
                            allow_write=True,
                            allow_shell=True,
                            allow_network=bool(allowed_hosts),
                            allowed_hosts=allowed_hosts,
                        )
                        result = default_registry().execute(
                            context,
                            ToolRequest(tool_name, args, call_id=f"{state.get('current_run_id', '')}:{state.get('run_batch', 0)}:{state.get('turn_count', 0)}:{iteration}"),
                        )
                        tool_result = json.dumps(result.to_dict())
                        record_tool_msg(tool_name, tool_result[:200])

                        db_ev = SessionLocal()
                        try:
                            service = MemoryService(db_ev)
                            if tool_name == "write_file" and result.ok:
                                service.record_file_change(
                                    project_id=project_id,
                                    task_id=active_task.id,
                                    file_path=result.data["path"],
                                    change_summary=f"Wrote {Path(result.data['path']).name}",
                                    reason="Task execution",
                                )
                            elif tool_name == "run_command":
                                service.record_test_run(
                                    project_id=project_id,
                                    task_id=active_task.id,
                                    command=json.dumps(result.data.get("argv", [])),
                                    status="success" if result.ok else "failure",
                                    output_summary=(result.data.get("stdout") or result.data.get("stderr") or "")[:300],
                                    failure_summary=result.error or "",
                                )
                        finally:
                            db_ev.close()

                    elif tool_name == "fetch_doc":
                        tool_result = _fetch_doc(str(args.get("url", "")))
                        record_tool_msg("fetch_doc", tool_result[:200])

                    else:
                        tool_result = json.dumps({"status": "error", "message": f"Unknown tool: {tool_name}"})

                except Exception as tool_err:
                    print(f"Tool execution failed: {tool_err}")
                    tool_result = json.dumps({"status": "error", "message": str(tool_err)})

            print(f"Tool Result: {tool_result}\n")
            # Feed the result back into THIS turn's transcript and continue the
            # cycle. Returning after every single tool call deadlocked the
            # executor: the transcript resets between graph turns, so a model
            # that reads a file loses what it read before it can write — it
            # re-read the same file 17 turns straight doing zero work. A
            # read->modify->write->verify cycle needs in-turn memory.
            messages.append({"role": "assistant", "content": response_raw})
            messages.append({"role": "user", "content": f"Tool execution result:\n{tool_result[:4000]}\n\nContinue: take the next action toward the task, or emit a heartbeat if done."})
        else:
            # Not a tool call or heartbeat, or unknown type
            messages.append({"role": "assistant", "content": response_raw})
            messages.append({"role": "user", "content": "Error: Invalid response format. Please output a valid JSON block of type 'tool_call' or 'heartbeat'."})

    print("Executor produced no valid action in its single bounded decision.")
    return {"heartbeat": Heartbeat(
        progress_summary="NO-ACTION TURN: model produced no valid tool action.",
        next_task_description="Retry the same atomic task with one valid action.",
        blocker=None,
        resume_instruction="Inspect the structured-output failure; do not increase a tool budget.",
    )}
