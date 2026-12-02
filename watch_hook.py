"""Hook script: records each agent session's state for the Agent Watch widget.

Usage (registered by install.py):  python watch_hook.py <claude|codex>

Works for Claude Code and OpenAI Codex hooks (same event names and stdin fields).
For PermissionRequest it blocks until the widget answers (or times out, in which
case the app falls back to its normal permission dialog).
"""
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

HOME = Path(os.environ.get("AGENT_WATCH_DIR", Path.home() / ".agent-watch"))
SESSIONS = HOME / "sessions"
REQUESTS = HOME / "requests"
WAIT_SECONDS = 100  # hook timeout in settings is 110


def summarize_tool(name, tool_input):
    tool_input = tool_input or {}
    if not isinstance(tool_input, dict):
        tool_input = {"command": tool_input}
    detail = (
        tool_input.get("command")
        or tool_input.get("file_path")
        or tool_input.get("pattern")
        or tool_input.get("url")
        or tool_input.get("description")
        or ""
    )
    detail = " ".join(str(detail).split())
    return f"{name}: {detail}"[:140]


CURSOR_EVENTS = {
    "sessionStart": "SessionStart",
    "beforeSubmitPrompt": "UserPromptSubmit",
    "postToolUse": "PostToolUse",
    "stop": "Stop",
    "afterAgentResponse": "AgentResponse",
    "sessionEnd": "SessionEnd",
    "beforeShellExecution": "PermissionRequest",  # only registered with --cursor-approvals
}


def normalize_cursor(e):
    """Map a Cursor hook payload onto the Claude Code / Codex shape used below."""
    name = CURSOR_EVENTS.get(e.get("hook_event_name"))
    if not name:
        return None
    roots = e.get("workspace_roots") or []
    has_cmd = "command" in e and "tool_input" not in e
    out = {
        "hook_event_name": name,
        "session_id": e.get("conversation_id") or e.get("session_id"),
        "cwd": roots[0] if roots else e.get("cwd", ""),
        "transcript_path": e.get("transcript_path"),
        "prompt": e.get("prompt", ""),
        "text": e.get("text", ""),
        "tool_name": e.get("tool_name") or ("Shell" if has_cmd else ""),
        "tool_input": {"command": e["command"]} if has_cmd else e.get("tool_input") or {},
    }
    if name == "Stop" and e.get("status") not in (None, "completed"):
        out["hook_event_name"] = "Interrupt"  # aborted / error: not a clean finish
    return out


def clean_text(text, limit=320):
    """Flatten an assistant message into a short plain-text blurb."""
    text = str(text or "")
    for mark in ("**", "__", "`", "```"):
        text = text.replace(mark, "")
    lines = [ln.strip().lstrip("#>-* ").strip() for ln in text.splitlines()]
    text = " ".join(ln for ln in lines if ln)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def last_assistant_text(transcript_path):
    """Final assistant message from a Claude Code transcript (JSONL), or ''."""
    return last_assistant_entry(transcript_path)[0]


def _epoch(stamp):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def last_assistant_entry(transcript_path):
    """(text, epoch seconds) of the latest assistant message or wrap_up recap, or ('', 0)."""
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 400_000))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except Exception:
        return "", 0.0
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except Exception:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        if entry.get("type") != "assistant" or not isinstance(msg, dict):
            continue
        when = _epoch(entry.get("timestamp"))
        content = msg.get("content")
        if isinstance(content, str):
            return content, when
        # Walk the blocks backwards so the latest wins. Besides plain text, the Claude desktop
        # app ends a turn with a wrap_up tool call whose recap is the real summary.
        for block in reversed(content or []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text", "").strip():
                return block["text"], when
            if block.get("type") == "tool_use" and str(block.get("name", "")).endswith("wrap_up"):
                recap = (block.get("input") or {}).get("recap")
                if recap:
                    return recap, when
    return "", 0.0


def _tail_entries(transcript_path, size=600_000):
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except Exception:
        return []
    out = []
    for line in lines:
        if '"tool_use' not in line:  # tool_use and tool_result entries only
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _blocks(entry):
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def clean_questions(questions):
    """The multiple-choice questions of an AskUserQuestion call, trimmed for the widget."""
    out = []
    for q in (questions or [])[:4]:
        if not isinstance(q, dict):
            continue
        out.append({
            "question": str(q.get("question", ""))[:400],
            "header": str(q.get("header", ""))[:40],
            "multi": bool(q.get("multiSelect")),
            "options": [{"label": str(o.get("label", ""))[:80],
                         "description": str(o.get("description", ""))[:200]}
                        for o in (q.get("options") or [])[:6] if isinstance(o, dict)],
        })
    return out


def open_question(transcript_path):
    """(tool_use id, questions) of the latest AskUserQuestion still waiting for an answer, else
    (None, None). The answer shows up in the transcript as a tool_result for that id."""
    entries = _tail_entries(transcript_path)
    answered = set()
    for entry in reversed(entries):
        for b in _blocks(entry):
            if b.get("type") == "tool_result":
                answered.add(b.get("tool_use_id"))
            elif b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                if b.get("id") in answered:
                    return None, None
                return b.get("id"), clean_questions((b.get("input") or {}).get("questions"))
    return None, None


def question_answered(transcript_path, tool_use_id):
    """Has the user answered this question (in the app, not through us)?"""
    if not tool_use_id:
        return False
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 400_000))
            text = fh.read().decode("utf-8", "ignore")
    except Exception:
        return False
    return f'"tool_use_id":"{tool_use_id}"' in text.replace('": "', '":"')


def clear_request(s):
    """The agent has moved on: drop any question or note left from waiting on the user."""
    s.pop("question", None)
    s.pop("note", None)


def background_tasks(transcript_path):
    """How many background jobs (renders, watchers, monitors) the session started and has not
    been told have finished. Their completion arrives later as a <task-notification>."""
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 3_000_000))
            text = fh.read().decode("utf-8", "ignore")
    except Exception:
        return 0
    started = set(re.findall(r"(?:running in background|[Mm]onitor started)[^\\\"]{0,40}?ID: ([A-Za-z0-9_-]+)", text))
    done = set(re.findall(r"<task-id>([A-Za-z0-9_-]+)</task-id>", text))
    return len(started - done)


def load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def main():
    source = sys.argv[1] if len(sys.argv) > 1 else "claude"
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    except Exception:
        return
    if source == "cursor":
        if event.get("hook_event_name") == "beforeSubmitPrompt":
            print(json.dumps({"continue": True}))  # this hook must always answer
        event = normalize_cursor(event)
        if event is None:
            return
    SESSIONS.mkdir(parents=True, exist_ok=True)
    REQUESTS.mkdir(parents=True, exist_ok=True)

    raw_id = event.get("session_id")
    if not raw_id:
        return
    key = f"{source}-{raw_id}"
    name = event.get("hook_event_name", "")
    path = SESSIONS / f"{key}.json"

    if name == "SessionEnd":
        path.unlink(missing_ok=True)
        return

    s = load(path)
    s["id"] = key
    s["source"] = source
    s.setdefault("steps", [])
    s["cwd"] = event.get("cwd") or s.get("cwd", "")
    s["project"] = Path(s["cwd"]).name or s["cwd"] or "session"
    s["transcript"] = event.get("transcript_path") or s.get("transcript", "")
    s["updated"] = time.time()

    if name in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "Interrupt"):
        clear_request(s)  # whatever it was waiting on has been answered

    if name == "SessionStart":
        s["status"] = "idle"
    elif name == "UserPromptSubmit":
        s["status"] = "running"
        s["background"] = 0
        s.pop("pending", None)
        prompt = " ".join(str(event.get("prompt", "")).split())
        # Harness-injected turns (<task-notification>, <agent-message>, ...) are not user tasks.
        if prompt and not prompt.startswith("<"):
            s["task"] = prompt[:120]
            s["steps"] = []
            s["turn_started"] = time.time()  # lets the widget ignore narration from older turns
            s.pop("summary", None)
    elif name == "PreToolUse":
        s["status"] = "running"
        s["steps"].append(summarize_tool(event.get("tool_name", ""), event.get("tool_input")))
        s["steps"] = s["steps"][-30:]
    elif name == "PostToolUse":
        s["status"] = "running"
        step = summarize_tool(event.get("tool_name", ""), event.get("tool_input"))
        if (s.get("pending") or {}).get("tool") == step:  # allowed in the app's own dialog
            s.pop("pending", None)
        if source == "cursor":  # Cursor has no pre-tool hook here, so log the step afterwards
            s["steps"].append(step)
            s["steps"] = s["steps"][-30:]
    elif name == "Notification":
        s["status"] = "waiting"
        s["note"] = str(event.get("message", ""))[:160]
        if "AskUserQuestion" in s["note"] and not s.get("question"):
            qid, questions = open_question(s["transcript"])  # the note alone doesn't say what
            if questions:
                s["question"] = {"id": qid, "questions": questions}
    elif name == "Interrupt":
        s["status"] = "idle"
        s.pop("pending", None)
    elif name == "AgentResponse":  # Cursor: the reply text arrives just before stop
        s["summary"] = clean_text(event.get("text"))
    elif name == "Stop":
        s["status"] = "done"
        s.pop("pending", None)
        s["finished"] = time.time()
        text = event.get("last_assistant_message")
        if not text:
            time.sleep(0.5)  # the transcript can lag a moment behind the Stop event
            text = last_assistant_text(event.get("transcript_path"))
        if text:  # Codex hands it over directly; Claude Code needs the transcript
            s["summary"] = clean_text(text)
        # Not really finished if it is waiting on background work that will wake it up again.
        waiting = background_tasks(event.get("transcript_path")) if source == "claude" else 0
        s["background"] = waiting
        if waiting:
            s["status"] = "running"
    elif name == "PermissionRequest" and event.get("tool_name") == "AskUserQuestion":
        # A multiple-choice question, not a yes/no permission: show the question and its choices,
        # and let the app ask it as usual (no decision from us, no waiting).
        tool_input = event.get("tool_input") or {}
        qid = event.get("tool_use_id") or open_question(s["transcript"])[0]
        s["status"] = "waiting"
        s["question"] = {"id": qid, "questions": clean_questions(tool_input.get("questions"))}
        s.pop("note", None)
    elif name == "PermissionRequest":
        s["status"] = "waiting"
        req_id = uuid.uuid4().hex
        s["pending"] = {
            "id": req_id,
            "tool": summarize_tool(event.get("tool_name", ""), event.get("tool_input")),
        }
        save(path, s)
        answer = wait_for_answer(req_id)
        s = load(path)
        if (s.get("pending") or {}).get("id") == req_id:
            s.pop("pending", None)
            if answer:
                s["status"] = "running"
            # no answer from us: the app's dialog is still up, so it is still waiting
        # else: answered in the app and the agent moved on; leave the newer state alone
        s["updated"] = time.time()
        save(path, s)
        if source == "cursor":
            if answer == "allow":
                out = {"permission": "allow"}
            elif answer == "deny":
                out = {"permission": "deny", "user_message": "Denied from Agent Watch"}
            else:
                out = {"permission": "ask"}  # no answer: let Cursor decide
            print(json.dumps(out))
            return
        if answer == "allow":
            decision = {"behavior": "allow"}
        elif answer == "deny":
            decision = {"behavior": "deny", "message": "Denied from Agent Watch"}
        else:
            return  # no answer: fall through to the app's own dialog
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PermissionRequest", "decision": decision}}))
        return

    save(path, s)


def wait_for_answer(req_id):
    resp = REQUESTS / f"{req_id}.json"
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        if resp.exists():
            try:
                answer = json.loads(resp.read_text(encoding="utf-8")).get("answer")
            except Exception:
                answer = None
            resp.unlink(missing_ok=True)
            return answer
        time.sleep(0.25)
    return None


if __name__ == "__main__":
    main()
