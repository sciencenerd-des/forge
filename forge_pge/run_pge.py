"""Planner -> Generator(Executor) -> Evaluator autonomous loop runner.

Persistence model: the Postgres DB *is* the durable state. Goals, tasks and
their statuses live in `forge_*` tables, so re-running this script resumes
the work in progress — the planner reloads the open tasks and continues. The
graph itself terminates cleanly (turn ceiling / no actionable tasks / blocked)
instead of spinning, so you do not have to babysit it.

Usage:
    python run_pge.py                         # resume default project
    python run_pge.py --project <uuid> --goal "Build X" --desc "..."
    PGE_MAX_TURNS=20 python run_pge.py
"""
import argparse
import os
import time
import traceback
import uuid
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

from forge_pge import forge_config  # noqa: E402
from forge_pge.app.database import SessionLocal  # noqa: E402
from forge_pge.app.models import (
    ForgeFileChange,
    ForgeGoal,
    ForgeMemoryItem,
    ForgeTask,
    ForgeTestRun,  # noqa: E402
)
from forge_pge.app.services import MemoryService  # noqa: E402
from forge_pge.engine.graph import MAX_TURNS
from forge_pge.engine.graph import app as pge_graph  # noqa: E402
from forge_pge.engine.runtime import GoalBindingError, active_goal_query  # noqa: E402
from forge_pge.engine.state.schema import Goal  # noqa: E402
from forge_pge.pge_launcher import (  # noqa: E402
    exclusive_project_runner,
    load_run_state,
    update_run,
    verify_bound_runner,
)


def _utcnow() -> datetime:
    """Naive UTC now. DB columns are TIMESTAMP WITHOUT TIME ZONE, so we keep
    timestamps naive while avoiding the deprecated ``datetime.utcnow()``."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


_hygiene_consolidated = False  # consolidate at most once per run


def run_batch_hygiene(project_id: str, batch: int) -> None:
    """Best-effort memory maintenance at a batch boundary: heal NULL
    embeddings, consolidate old fine-grained logs (once per run), and decay
    stale durable lessons. A failure here is logged and swallowed — hygiene
    must never cost a batch. Skipped entirely when pg_cron owns hygiene
    in-database (durable substrate profile)."""
    global _hygiene_consolidated
    try:
        db = SessionLocal()
    except Exception as exc:
        print(f"Batch hygiene skipped (no session): {exc}")
        return
    try:
        try:  # pg_cron ownership check (durable substrate, Phase 6)
            from sqlalchemy import text
            if db.bind.dialect.name == "postgresql":
                owned = db.execute(text(
                    "SELECT count(*) FROM cron.job WHERE jobname LIKE 'forge_%'"
                )).scalar()
                if owned:
                    return
        except Exception:
            db.rollback()  # cron schema absent — app-side hygiene proceeds

        service = MemoryService(db)
        try:
            healed = service.backfill_embeddings(project_id)
            if healed:
                print(f"🧠 Backfilled {healed} memory embeddings.")
        except Exception as exc:
            print(f"Embedding backfill skipped: {exc}")

        if not _hygiene_consolidated:
            try:
                service.consolidate_old_logs(project_id)
                _hygiene_consolidated = True
            except Exception as exc:
                print(f"Log consolidation skipped: {exc}")

        try:
            from datetime import timedelta

            from forge_pge.forge_runtime.lesson_store_db import FP_TAG_PREFIX, DbLessonStore
            store = DbLessonStore(db, project_id)
            stale_cutoff = _utcnow() - timedelta(days=1)
            stale = [
                tag[len(FP_TAG_PREFIX):]
                for row in store._active_rows()
                if (row.updated_at or row.created_at) and
                   (row.updated_at or row.created_at) < stale_cutoff
                for tag in (row.tags or []) if tag.startswith(FP_TAG_PREFIX)
            ]
            if stale:
                store.mark_unmatched(stale)
        except Exception as exc:
            print(f"Lesson decay skipped: {exc}")

        try:
            from forge_pge.app.models import HermesCheckpoint
            from forge_pge.app.services.memory_links import evolve_memories
            evolve_memories(db, project_id)
            checkpoint = (db.query(HermesCheckpoint)
                          .filter(HermesCheckpoint.project_id == project_id)
                          .order_by(HermesCheckpoint.created_at.desc())
                          .first())
            if checkpoint:
                from forge_pge.forge_runtime.replay import diff_checkpoint, replay_state
                divergences = diff_checkpoint(
                    replay_state(db, project_id, checkpoint.goal_id), checkpoint)
                for divergence in divergences[:8]:
                    content = f"REPLAY DIVERGENCE: {divergence}"
                    exists = db.query(ForgeMemoryItem).filter(
                        ForgeMemoryItem.project_id == project_id,
                        ForgeMemoryItem.memory_type == "mistake",
                        ForgeMemoryItem.content == content,
                        ForgeMemoryItem.status == "active",
                    ).first()
                    if not exists:
                        service.record_memory_item(
                            project_id=project_id,
                            memory_type="mistake",
                            content=content,
                            importance=5,
                            tags=["replay-divergence"],
                        )
        except Exception as exc:
            print(f"Replay audit skipped: {exc}")
    except Exception as exc:
        print(f"Batch hygiene skipped: {exc}")
    finally:
        db.close()


def resolve_default_project() -> str:
    """Resolve (or create) the default project id — never a hardcoded UUID.
    Honors FORGE_DEFAULT_PROJECT; otherwise resolve-or-create a 'default'
    project so the loop runs out of the box on any machine."""
    db = SessionLocal()
    try:
        return forge_config.ensure_default_project(db)
    finally:
        db.close()


def create_new_project(name: str) -> str:
    """Create an isolated project/workspace for a one-shot goal run."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("project name must not be empty")
    workspace = forge_config.workspaces_root() / clean_name
    workspace.mkdir(parents=True, exist_ok=True)
    db = SessionLocal()
    try:
        project = MemoryService(db).create_project(
            name=clean_name,
            repo_path=str(workspace),
            description="Fresh isolated project created for a Forge goal run.",
        )
        return project.id
    finally:
        db.close()


def _load_progress(project_id: str, goal_id: str | None = None):
    db = SessionLocal()
    try:
        goal = active_goal_query(db, project_id, goal_id)
        if not goal:
            return None, ()
        tasks = db.query(ForgeTask).filter(
            ForgeTask.project_id == project_id,
            ForgeTask.goal_id == goal.id,
        ).order_by(ForgeTask.created_at.asc()).all()
        task_ids = [t.id for t in tasks]
        evidence = (0, None, 0, None, 0, None)
        if task_ids:
            file_count = db.query(ForgeFileChange).filter(
                ForgeFileChange.task_id.in_(task_ids)).count()
            latest_file = db.query(ForgeFileChange.created_at).filter(
                ForgeFileChange.task_id.in_(task_ids)).order_by(
                    ForgeFileChange.created_at.desc()).first()
            test_count = db.query(ForgeTestRun).filter(
                ForgeTestRun.task_id.in_(task_ids)).count()
            latest_test = db.query(ForgeTestRun.created_at).filter(
                ForgeTestRun.task_id.in_(task_ids)).order_by(
                    ForgeTestRun.created_at.desc()).first()
            memory_count = db.query(ForgeMemoryItem).filter(
                ForgeMemoryItem.task_id.in_(task_ids),
                ForgeMemoryItem.status == "active").count()
            latest_memory = db.query(ForgeMemoryItem.updated_at).filter(
                ForgeMemoryItem.task_id.in_(task_ids),
                ForgeMemoryItem.status == "active").order_by(
                    ForgeMemoryItem.updated_at.desc()).first()
            evidence = (
                file_count, latest_file[0] if latest_file else None,
                test_count, latest_test[0] if latest_test else None,
                memory_count, latest_memory[0] if latest_memory else None,
            )
        fingerprint = (
            goal.id,
            goal.status,
            tuple((t.id, t.status, t.description or "") for t in tasks),
            evidence,
        )
        return goal, fingerprint
    finally:
        db.close()


def _initial_state(project_id: str, goal=None):
    runtime_goal = None
    if goal:
        runtime_goal = Goal(
            id=goal.id, title=goal.title, description=goal.description or "",
            status=goal.status, success_criteria=goal.success_criteria or [],
            priority=goal.priority,
        )
    return {
        "project_id": project_id,
        "goal": runtime_goal,
        "task_queue": [],
        "active_task": None,
        "heartbeat": None,
        "history": [],
        "decision": "continue",
        "last_eval": None,
        "task_attempts": {},
        "recent_action_signatures": [],
        "selected_lesson_ids": [],
        "steering_reason": None,
        "goal_verified": False,
        "turn_count": 0,
        "current_run_id": str(uuid.uuid4()),
        "timestamp": _utcnow(),
    }


def _is_semantic_block(last_eval: dict | None) -> bool:
    """True when the batch ended in a semantic completion block.

    Byte-fingerprint stagnation cannot see this failure mode: a model that
    oscillates between weakening a test and reverting it changes the
    workspace every batch, so `stagnant_batches` never advances while the
    scope gate blocks completion forever. No attempt is made to compare
    verdict TEXT across batches — the reviewer is an LLM and rewords the
    same verdict every cycle (observed live: 'ensuring that an empty title
    results in a 422' vs 'validating that an empty title results in a 422'),
    so an exact-match signature never fires. Reaching the completion gate
    and being semantically blocked N batches in a row is non-convergence
    regardless of wording."""
    return bool(last_eval and last_eval.get("semantic_block"))


def _distance_from_state(state: dict | None) -> float | None:
    """Return the measured fraction of current contract checks still failing."""
    if not state:
        return None
    passed = {str(value) for value in (state.get("last_pass_ids") or [])}
    last_eval = state.get("last_eval") or {}
    missing = {str(value) for value in (last_eval.get("missing_items") or [])}
    if state.get("decision") == "complete":
        return 0.0
    universe = passed | missing
    if not universe:
        return None
    return len(missing) / len(universe)


def _append_distance_sample(manifest: dict, distance: float) -> tuple[list[float], float]:
    """Append one convergence sample and compute trapezoidal distance AUC."""
    trace = [float(value) for value in (manifest.get("distance_trace") or [])]
    if trace:
        auc = float(manifest.get("distance_auc") or 0.0) + (trace[-1] + distance) / 2.0
    else:
        auc = distance
    trace.append(distance)
    return trace, auc


def _validate_run_selection(project_id: str, goal_id: str | None, run_id: str | None):
    """A supplied lifecycle UUID is never permission to reinterpret its goal."""
    current = load_run_state().get(project_id, {})
    bound = current.get("goal_id")
    if run_id:
        if current.get("run_id") != run_id or bound != goal_id:
            raise GoalBindingError("Run ID and goal ID must match the recorded launch")
    elif bound and current.get("status") not in (
        "completed", "failed", "blocked", "stopped", "abandoned"
    ):
        raise GoalBindingError("Existing explicit run is unresolved; recover it before resuming")


@exclusive_project_runner
def run_pge(project_id: str, goal_title: str = None, goal_desc: str = None,
            run_id: str | None = None, *, goal_id: str | None = None):
    _validate_run_selection(project_id, goal_id, run_id)
    if goal_id and (goal_title or goal_desc):
        raise GoalBindingError("Use an existing goal ID or a title/description, not both")
    if goal_id:
        selected, _ = _load_progress(project_id, goal_id)
        if selected.status not in ("active", "proposed", "completed"):
            raise GoalBindingError("Bound goal is not actionable")
    if goal_id and run_id:
        verify_bound_runner(project_id, goal_id, run_id)
    if run_id:
        update_run(project_id, run_id, status="running", runner_pid=os.getpid(),
                   heartbeat_at=_utcnow().isoformat())
    print(f"--- PGE loop start | project={project_id} | max_turns={MAX_TURNS} ---")
    if not goal_id:
        sync_db = SessionLocal()
        try:
            sync_result = MemoryService(sync_db).sync_sqlite_to_postgres()
            print(f"--- Gateway state mirror | {sync_result} ---")
        finally:
            sync_db.close()

    goal = None
    if goal_title:
        db = SessionLocal()
        try:
            goal_row = (db.query(ForgeGoal)
                        .filter(ForgeGoal.project_id == project_id,
                                ForgeGoal.title == goal_title,
                                ForgeGoal.status != "completed")
                        .order_by(ForgeGoal.created_at.desc()).first())
            if goal_row is None:
                goal_row = MemoryService(db).create_goal(
                    project_id=project_id,
                    title=goal_title,
                    description=goal_desc or goal_title,
                    success_criteria=["Task produces a verifiable file change or successful test run"],
                    priority=1,
                )
            goal = Goal(
                id=goal_row.id,
                title=goal_row.title,
                description=goal_row.description or goal_row.title,
                status=goal_row.status,
                success_criteria=goal_row.success_criteria or [],
                priority=goal_row.priority,
            )
        finally:
            db.close()

    config = {"recursion_limit": MAX_TURNS * 3 + 10}
    stagnant_batches = 0
    max_stagnant_batches = int(os.getenv("PGE_MAX_STAGNANT_BATCHES", "2"))
    semantic_block_streak = 0
    max_semantic_blocks = int(os.getenv("PGE_MAX_SEMANTIC_BLOCKS", "4"))
    previous_fingerprint = None
    batch = 0
    final_state = None
    consecutive_failures = 0
    # AUTONOMY budget: a detached loop must survive BOTH model timeouts AND
    # node-level bugs — durable Postgres state means the next batch resumes
    # safely, so one bad batch must never kill the process. Only a SUSTAINED
    # streak ends the run. (Was 3 transient-only; a non-transient error used to
    # `raise` and crash instantly — the root cause of "the loop keeps dying
    # after every fix": each new node bug was a fresh fatal crash.)
    max_consecutive_failures = int(os.getenv("PGE_MAX_CONSECUTIVE_FAILURES",
                                             os.getenv("PGE_MAX_TRANSIENT_FAILURES", "6")))

    while True:
        if goal_id and run_id:
            current = load_run_state().get(project_id, {})
            if current.get("run_id") != run_id or current.get("goal_id") != goal_id:
                raise GoalBindingError("Bound run lost its durable claim")
            if current.get("cancel_requested_at"):
                update_run(project_id, run_id, status="stopped", terminal_reason="cancel_acknowledged",
                           finished_at=_utcnow().isoformat())
                return {"decision": "blocked", "cancelled": True}
        if goal_id and batch >= 8:
            if run_id:
                update_run(project_id, run_id, status="blocked", terminal_reason="bound_batch_limit")
            return {"decision": "blocked", "reason": "bound_batch_limit"}
        batch += 1
        if run_id:
            update_run(project_id, run_id, status="running", batch=batch,
                       heartbeat_at=_utcnow().isoformat())
        db_goal, before = _load_progress(project_id, goal_id) if goal_id else _load_progress(project_id)
        if db_goal and db_goal.status == "completed":
            print("🏁 Persisted goal is verified complete.")
            break
        if goal_id and db_goal.status not in ("active", "proposed"):
            raise GoalBindingError("Bound goal stopped being actionable")
        state_goal = db_goal or goal
        print(f"\n--- PGE batch {batch} | durable Postgres resume ---")
        try:
            initial = _initial_state(project_id, state_goal)
            if goal_id:
                initial["bound_goal_id"] = goal_id
            if run_id:
                initial["current_run_id"] = run_id
                initial["run_batch"] = batch
            final_state = pge_graph.invoke(initial, config=config)
            consecutive_failures = 0
            if run_id:
                # ``turn_count`` is batch-local because each graph invocation
                # starts from a fresh in-memory state. Accumulate it in the
                # durable launcher manifest so the suite reports the real
                # total across resumes instead of resetting to zero each batch.
                previous = load_run_state().get(project_id, {})
                batch_turns = int((final_state or {}).get("turn_count") or 0)
                metrics = {
                    "turns_used": int(previous.get("turns_used") or 0) + batch_turns,
                    "batches_used": batch,
                }
                distance = _distance_from_state(final_state)
                if distance is not None:
                    trace, auc = _append_distance_sample(previous, distance)
                    metrics.update(distance=distance, distance_trace=trace, distance_auc=auc)
                update_run(project_id, run_id, **metrics)
        except (KeyboardInterrupt, GoalBindingError):
            raise
        except Exception as exc:
            import traceback as _tb
            failure_name = type(exc).__name__
            failure_text = str(exc)
            tb_text = _tb.format_exc()
            transient = any(marker in f"{failure_name}: {failure_text}".lower() for marker in (
                "timeout", "connection", "temporarily unavailable", "rate limit",
                "server error", "service unavailable", "model not loaded",
                "no models loaded", "connection refused", "remotedisconnected",
                "read timed out", "bad gateway",
            ))
            db = SessionLocal()
            try:
                MemoryService(db).record_event(
                    project_id=project_id,
                    event_type="pge_transient_failure" if transient else "pge_node_failure",
                    actor="pge-supervisor",
                    content=f"{failure_name}: {failure_text}"[:4000],
                    metadata={"batch": batch, "run_id": run_id, "goal_id": goal_id, "transient": transient,
                              "traceback": tb_text[-2000:]},
                )
            finally:
                db.close()
            # A single batch exception — transient model error OR a node-level
            # bug — must NOT kill the detached loop. The durable Postgres
            # checkpoint from the last good cycle is intact, so the next batch
            # resumes cleanly. Log it, back off, retry; only a SUSTAINED streak
            # (budget) ends the run. This is what lets the loop ride over the
            # node bugs that used to crash it outright.
            consecutive_failures += 1
            kind = "transient model" if transient else "node-level"
            print(f"⚠️  Batch {batch} hit a {kind} failure "
                  f"({consecutive_failures}/{max_consecutive_failures}): "
                  f"{failure_name}: {failure_text}")
            if not transient:
                print(tb_text)
            if consecutive_failures > max_consecutive_failures:
                if run_id:
                    update_run(project_id, run_id, status="blocked",
                               terminal_reason=f"failure_budget_exhausted:{failure_name}",
                               last_failure=f"{failure_name}: {failure_text}"[:2000],
                               heartbeat_at=_utcnow().isoformat())
                raise RuntimeError(
                    f"PGE failure budget exhausted after {consecutive_failures} "
                    f"consecutive failures (last: {failure_name}: {failure_text})"
                ) from exc
            delay = min(120, 5 * (2 ** (consecutive_failures - 1)))
            print(f"   durable state preserved; retrying from PostgreSQL in {delay}s.")
            if run_id:
                update_run(
                    project_id, run_id, status="recovering",
                    consecutive_failures=consecutive_failures,
                    last_failure=f"{failure_name}: {failure_text}"[:2000],
                    heartbeat_at=_utcnow().isoformat(),
                )
            time.sleep(delay)
            continue

        db_goal, after = _load_progress(project_id, goal_id) if goal_id else _load_progress(project_id)
        if db_goal and db_goal.status == "completed":
            print("🏁 Goal completed and persisted by evaluator.")
            break

        if after == before or after == previous_fingerprint:
            stagnant_batches += 1
        else:
            stagnant_batches = 0
        previous_fingerprint = after

        decision = (final_state.get("decision") or "continue").lower()
        actionable = any(status in ("active", "proposed")
                         for _, status, _ in (after[2] if after else ()))
        if "blocked" in decision and not actionable:
            print("🚧 Durable state is blocked with no actionable task; human input required.")
            if run_id:
                update_run(project_id, run_id, status="blocked",
                           terminal_reason="blocked_no_actionable_task")
            break
        if _is_semantic_block(final_state.get("last_eval") if final_state else None):
            semantic_block_streak += 1
            if semantic_block_streak >= max_semantic_blocks:
                print(f"🛑 Semantic gate blocked completion "
                      f"{semantic_block_streak} batches in a row; the executor is not "
                      "converging on it (e.g. weakening tests instead of fixing the "
                      "source). Stopping honestly incomplete instead of thrashing.")
                if run_id:
                    update_run(project_id, run_id, status="blocked",
                               terminal_reason="semantic_block_thrash")
                break
        else:
            semantic_block_streak = 0
        if stagnant_batches >= max_stagnant_batches:
            print(f"🛑 No durable task or evidence progress across "
                  f"{max_stagnant_batches + 1} graph batches; stopping to avoid a busy-loop.")
            if run_id:
                update_run(project_id, run_id, status="blocked",
                           terminal_reason="stagnant_durable_state")
            break
        print("↻ Batch ended before goal completion; reloading filtered Postgres state.")

        # KV-cache pruning: at 200k num_ctx the Ollama KV cache grows with the
        # longest prompt seen and never shrinks (observed 7.7GB -> 17GB ->
        # host swap exhaustion). Unloading the model at regular batch
        # boundaries releases it; the next call reloads with a fresh, small
        # allocation. num_ctx is untouched.
        from forge_pge.forge_runtime.context_compactor import kv_prune_interval, prune_ollama_kv
        interval = kv_prune_interval()
        if not goal_id and interval and batch % interval == 0:
            if prune_ollama_kv():
                print(f"🧹 Ollama KV cache pruned (batch {batch}, every {interval}).")

        # Memory hygiene at the batch boundary: embedding backfill, old-log
        # consolidation (at most once per run), and durable-lesson decay.
        # All best-effort — hygiene can never take a batch down with it.
        if not goal_id:
            run_batch_hygiene(project_id, batch)

    # Always release the KV cache when a run ends — sequential goal runs were
    # the exact pattern that accumulated memory pressure across the session.
    from forge_pge.forge_runtime.context_compactor import kv_prune_interval, prune_ollama_kv
    if not goal_id and kv_prune_interval():
        prune_ollama_kv()

    print("\n--- PGE loop finished ---")
    print(f"Turns in batch : {final_state.get('turn_count') if final_state else 0}")
    print(f"Final decision : {final_state.get('decision') if final_state else 'complete'}")
    active = final_state.get("active_task") if final_state else None
    print(f"Last task      : {getattr(active, 'title', None)} "
          f"({getattr(active, 'status', None)})")
    if goal_id:
        persisted, _ = _load_progress(project_id, goal_id)
        if persisted.status != "completed":
            final_state = {**(final_state or {}), "decision": "blocked"}
    return final_state


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the PGE autonomy loop")
    ap.add_argument("--project", default=None,
                    help="Project UUID (omit to use/create FORGE_DEFAULT_PROJECT)")
    ap.add_argument("--new-project", default=None, metavar="NAME",
                    help="Create a fresh isolated project/workspace with this name")
    ap.add_argument("--goal", default=None, help="Goal title (omit to resume DB goal)")
    ap.add_argument("--desc", default=None, help="Goal description")
    ap.add_argument("--goal-id", default=None, help="Resume exactly this existing goal (requires --project)")
    ap.add_argument("--run-id", default=None, help="Lifecycle manifest run UUID")
    args = ap.parse_args()
    if args.goal_id and (not args.project or args.new_project or args.goal or args.desc):
        ap.error("--goal-id requires --project and conflicts with --new-project/--goal/--desc")
    if args.new_project and args.project:
        ap.error("--project and --new-project are mutually exclusive")
    if args.new_project:
        args.project = create_new_project(args.new_project)
    elif not args.project:
        args.project = resolve_default_project()
    _validate_run_selection(args.project, args.goal_id, args.run_id)
    if args.goal_id and args.run_id:
        verify_bound_runner(args.project, args.goal_id, args.run_id)
    try:
        result = run_pge(args.project, args.goal, args.desc, args.run_id, goal_id=args.goal_id)
        if args.run_id:
            current_decision = (result or {}).get("decision", "complete")
            current = load_run_state().get(args.project, {})
            if current.get("run_id") == args.run_id and current.get("status") not in ("blocked", "stopped", "unknown", "failed"):
                update_run(args.project, args.run_id, status="blocked" if current_decision == "blocked" else "completed",
                           final_decision=current_decision,
                           cycles_to_done=current.get("batches_used"),
                           finished_at=_utcnow().isoformat(), exit_code=0)
    except BaseException as exc:
        if args.run_id:
            update_run(args.project, args.run_id, status="failed",
                       failure=f"{type(exc).__name__}: {exc}",
                       traceback=traceback.format_exc()[-12000:],
                       finished_at=_utcnow().isoformat(), exit_code=1)
        raise


if __name__ == "__main__":
    main()
