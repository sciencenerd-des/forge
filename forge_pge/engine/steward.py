"""Context Steward — the local-first small brain (gemma-4-e2b on LM Studio MLX).

Responsibilities:
1. compact_context(project_id): query Postgres, filter stale context, and
   return a COMPACT context pack string for the executor — instead of dumping
   raw decisions/runtime state that bloats prompts and confuses the 12B.
2. steering(...): at the END of each loop cycle, look at the DB + fresh test
   results and emit a 2-3 sentence directive that steers the next cycle
   toward the contract and the project goal.

Every call is best-effort: on any failure the loop continues with a
deterministic fallback (empty string / raw truncation), never blocks.
"""
import json
import urllib.request

# Base URL is env-driven like every other node — the hardcoded LM Studio
# address (127.0.0.1:1234) kept answering HTTP 400 ("No models loaded") after
# the stack moved to Ollama, silently degrading every briefing to the raw
# fallback. PGE_STEWARD_BASE_URL lets a split-brain setup keep a second server.
import os
STEWARD_URL = (os.getenv("PGE_STEWARD_BASE_URL")
               or os.getenv("LLM_BASE_URL")
               or "http://127.0.0.1:1234/v1").rstrip("/")
STEWARD_MODEL = (os.getenv("PGE_STEWARD_MODEL")
                 or os.getenv("LLM_MODEL")
                 or "google/gemma-4-12b-qat")


def _chat(prompt: str, max_tokens: int = 400, timeout: int = 90) -> str:
    from forge_pge.forge_runtime.local_provider import active_local_provider, strict_chat
    if active_local_provider() is not None:
        return strict_chat([{"role": "user", "content": prompt}], max_tokens=max_tokens)
    body = {"model": STEWARD_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1, "max_tokens": max_tokens,
            "reasoning_effort": "none"}
    req = urllib.request.Request(f"{STEWARD_URL}/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    from forge_pge.forge_runtime.usage import record_response_usage
    record_response_usage(data)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    return (msg.get("content") or "").strip()


def _db_snapshot(project_id: str, goal_id: str | None = None) -> dict:
    """Fresh, minimal DB state — queried live, never cached."""
    from forge_pge.app.database import SessionLocal
    from forge_pge.app.models import ForgeGoal, ForgeTask, ForgeFileChange, ForgeTestRun
    db = SessionLocal()
    try:
        if goal_id:
            from forge_pge.engine.runtime import active_goal_query
            g = active_goal_query(db, project_id, goal_id)
        else:
            g = db.query(ForgeGoal).filter(ForgeGoal.project_id == project_id).first()
        query = db.query(ForgeTask).filter(ForgeTask.project_id == project_id)
        if goal_id:
            query = query.filter(ForgeTask.goal_id == goal_id)
        tasks = query.all()
        file_query = db.query(ForgeFileChange).filter(ForgeFileChange.project_id == project_id)
        test_query = db.query(ForgeTestRun).filter(ForgeTestRun.project_id == project_id)
        if goal_id:
            ids = [t.id for t in tasks]
            if ids:
                fcs = (file_query.filter(ForgeFileChange.task_id.in_(ids))
                       .order_by(ForgeFileChange.created_at.desc()).limit(5).all())
                trs = (test_query.filter(ForgeTestRun.task_id.in_(ids))
                       .order_by(ForgeTestRun.created_at.desc()).limit(5).all())
            else:
                fcs, trs = [], []
        else:
            fcs = (file_query
                   .order_by(ForgeFileChange.created_at.desc()).limit(5).all())
            trs = (test_query
                   .order_by(ForgeTestRun.created_at.desc()).limit(5).all())
        return {
            "goal": {"title": g.title, "status": g.status,
                     "criteria": g.success_criteria or []} if g else None,
            "tasks": [{"title": t.title, "status": t.status} for t in tasks][:20],
            "recent_files": [f"{f.file_path}: {f.change_summary}" for f in fcs],
            "recent_tests": [f"{t.command} -> {t.status}" for t in trs],
        }
    finally:
        db.close()


def _cached_docs_for(task_title: str, limit: int = 2) -> str:
    """Knowledge reuse: snippets from web docs previously fetched via fetch_doc
    (tools_db/web_docs) that match the current task — fetched once from the
    internet, used for every future task."""
    try:
        import sqlite3
        from forge_pge import forge_config
        con = sqlite3.connect(forge_config.tooldocs_db_path(), timeout=2)
        words = [w for w in task_title.lower().split() if len(w) > 4][:3]
        snippets = []
        for w in words:
            row = con.execute("SELECT url, substr(content,1,400) FROM web_docs "
                              "WHERE content LIKE ? LIMIT 1", (f"%{w}%",)).fetchone()
            if row:
                snippets.append(f"[cached doc {row[0]}] {row[1]}")
            if len(snippets) >= limit:
                break
        con.close()
        return "\n".join(snippets)
    except Exception:
        return ""


from collections import OrderedDict

_BRIEF_CACHE_MAX = 32  # bounded LRU — the old plain dict grew for the life of the process
_BRIEF_CACHE = OrderedDict()  # (project_id, task_title) -> (fingerprint, briefing)


def _brief_cache_put(key, value):
    _BRIEF_CACHE[key] = value
    _BRIEF_CACHE.move_to_end(key)
    while len(_BRIEF_CACHE) > _BRIEF_CACHE_MAX:
        _BRIEF_CACHE.popitem(last=False)


def _state_fingerprint(snap: dict) -> str:
    """Cheap signature of the project state — changes only when tasks, files,
    or test runs actually change."""
    import hashlib
    sig = json.dumps({"t": snap.get("tasks"), "f": snap.get("recent_files"),
                      "r": snap.get("recent_tests")}, sort_keys=True, default=str)
    return hashlib.md5(sig.encode()).hexdigest()


def snapshot_from_pack(context_pack: dict) -> dict:
    """Derive the steward's snapshot shape from an already-built context pack
    so the executor turn does ONE state fetch, not two. Recent tests aren't in
    the pack; the briefing degrades gracefully without them."""
    project = context_pack.get("PROJECT", {}) or {}
    task = context_pack.get("ACTIVE_TASK", {}) or {}
    files = context_pack.get("RELEVANT_FILES", []) or []
    return {
        "goal": {"title": project.get("goal", ""),
                 "status": project.get("status", ""),
                 "criteria": task.get("acceptance_criteria", [])},
        "tasks": [{"title": task.get("title", ""), "status": task.get("status", "")}],
        "recent_files": [f"{f.get('file_path')}: {f.get('summary')}" for f in files[:5]],
        "recent_tests": [],
    }


def compact_context(project_id: str, task_title: str = "", budget_words: int = 180,
                    snapshot: dict = None) -> str:
    """Compact, stale-filtered context for the executor prompt.
    Cached: the e2b briefing is regenerated ONLY when the project state
    fingerprint changes — identical successive turns reuse it for free.
    ``snapshot`` lets the caller reuse an already-fetched state dict (the
    executor derives one from its context pack) instead of re-querying."""
    try:
        snap = snapshot if snapshot is not None else _db_snapshot(project_id)
        fp = _state_fingerprint(snap)
        ck = (project_id, task_title)
        cached = _BRIEF_CACHE.get(ck)
        if cached and cached[0] == fp:
            _BRIEF_CACHE.move_to_end(ck)
            return cached[1]
        docs = _cached_docs_for(task_title)
        if docs:
            snap["cached_documentation"] = docs[:900]
        raw = json.dumps(snap, default=str)[:6000]
        out = _chat(
            f"You are a context steward for a coding agent. Current task: {task_title or '(unknown)'}.\n"
            f"Raw project state (JSON):\n{raw}\n\n"
            f"Write a compact briefing (max {budget_words} words) containing ONLY what the agent "
            "needs for the CURRENT task: the goal in one line, which contract criteria are unmet, "
            "what was recently done (files/tests), and what to avoid repeating. Drop everything "
            "stale or irrelevant. Plain text, no preamble.")
        if "BRIEFING:" in out:
            out = out.split("BRIEFING:", 1)[1].strip()
        out = out[:2000]
        _brief_cache_put(ck, (fp, out))
        return out
    except Exception as e:
        print(f"🧑‍✈️ Steward compact_context unavailable ({str(e)[:60]}) — using raw fallback.")
        try:
            snap = snapshot if snapshot is not None else _db_snapshot(project_id)
            return json.dumps(snap, default=str)[:1500]
        except Exception:
            return ""


def steering(project_id: str, test_results: list, last_reason: str = "",
             snapshot: dict = None) -> str:
    """End-of-cycle directive: where should the loop go next."""
    try:
        snap = snapshot if snapshot is not None else _db_snapshot(project_id)
        tests = "; ".join(f"{t['id']}:{'PASS' if t['passed'] else 'FAIL ' + t['output'][-120:]}"
                          for t in (test_results or []))
        out = _chat(
            "You steer an autonomous coding loop. Fresh independent test results this cycle: "
            f"{tests or '(none)'}\nEvaluator reason: {last_reason[:300]}\n"
            f"Project state: {json.dumps(snap, default=str)[:3000]}\n\n"
            "In 2-3 short sentences, direct the next cycle: the single most important thing to do, "
            "what NOT to touch (passing tests / working files), and whether any task is a dead end. "
            "Output EXACTLY one paragraph starting with 'DIRECTIVE:' and nothing else — "
            "no analysis, no headings, no restating the input.")
        if "DIRECTIVE:" in out:
            out = out.split("DIRECTIVE:", 1)[1].strip()
        return out[:600]
    except Exception as e:
        print(f"🧑‍✈️ Steward steering unavailable ({str(e)[:60]}).")
        return ""
