"""AI connection adapters: one interface over the vendor CLIs.

Both CLIs run on the existing subscriptions (ChatGPT / Claude login), so no
API keys and no pay-as-you-go spend are involved. Adapters are dry-run by
default; `live=True` actually executes. Policy (config/policy.json) is
enforced here: dangerous flags are refused regardless of caller.
"""

import glob
import json
import os
import subprocess
import time
from pathlib import Path

from . import audit, paths
from .redact import redact


def load_policy():
    with open(paths.CONFIG_DIR / "policy.json", encoding="utf-8") as f:
        return json.load(f)


def resolve_claude_cli():
    if paths.CLAUDE_CLI:
        return paths.CLAUDE_CLI
    base = Path.home() / "Library/Application Support/Claude/claude-code"
    cands = sorted(glob.glob(str(base / "*" / "*" / "claude.app/Contents/MacOS/claude")),
                   key=os.path.getmtime, reverse=True)
    return cands[0] if cands else "claude"


class PolicyError(Exception):
    pass


# Never let a child CLI fall back to pay-as-you-go API billing or to a host's proxy:
# subscription login only (ADR-0003).
_STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY")


def child_env():
    return {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}


def claude_auth():
    """Login state of the standalone Claude CLI: (logged_in_with_subscription, auth_method)."""
    try:
        p = subprocess.run([resolve_claude_cli(), "auth", "status", "--json"], capture_output=True, text=True,
                           timeout=60, env=child_env())
        st = json.loads(p.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False, "unknown"
    method = str(st.get("authMethod") or "none")
    return bool(st.get("loggedIn")) and "api" not in method.lower(), method


def _check(argv, policy):
    joined = " ".join(argv)
    for bad in policy["forbidden_cli_flags"]:
        if bad in joined:
            raise PolicyError("forbidden flag by policy: %s" % bad)


def build_codex(prompt, model=None, effort=None, cwd=None, sandbox="workspace-write", out_file=None):
    argv = [paths.CODEX_CLI, "exec", "--json", "--sandbox", sandbox, "--skip-git-repo-check"]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["-c", 'model_reasoning_effort="%s"' % effort]
    if cwd:
        argv += ["--cd", str(cwd)]
    if out_file:
        argv += ["--output-last-message", str(out_file)]
    argv.append(prompt)
    return argv


def build_claude(prompt, model=None, effort=None, allowed_tools=None, permission_mode="default", extra_args=None):
    argv = [resolve_claude_cli(), "-p", "--output-format", "json", "--permission-mode", permission_mode]
    argv += list(extra_args or [])
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if allowed_tools:
        argv += ["--allowedTools", ",".join(allowed_tools)]
    argv.append(prompt)
    return argv


def run(conn, agent, prompt, model=None, effort=None, cwd=None, task_id=None, live=False,
        timeout=3600, actor="orchestrator", extra_args=None, sandbox=None, permission_mode=None,
        codex_out=None):
    """sandbox / permission_mode may only narrow or keep the policy defaults; forbidden values are refused."""
    policy = load_policy()
    if agent == "codex":
        argv = build_codex(prompt, model, effort, cwd, sandbox=sandbox or policy["codex"]["default_sandbox"],
                           out_file=codex_out)
    elif agent == "claude":
        argv = build_claude(prompt, model, effort,
                            permission_mode=permission_mode or policy["claude"]["default_permission_mode"],
                            extra_args=extra_args)
    else:
        raise ValueError("unknown agent %s (supported: codex, claude)" % agent)
    _check(argv, policy)
    if len(prompt) > policy["max_prompt_chars"]:
        raise PolicyError("prompt too large (%d chars). Send a handoff packet, not a transcript." % len(prompt))
    shown = argv[:-1] + ["<prompt %d chars>" % len(prompt)]
    audit.log(conn, actor, "adapter.run" if live else "adapter.dry_run",
              "%s %s/%s %s" % (agent, model, effort, "LIVE" if live else "dry-run"), task_id=task_id,
              detail={"argv": shown, "cwd": str(cwd) if cwd else None})
    if not live:
        return {"dry_run": True, "argv": shown}
    t0 = time.time()
    p = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout,
                       env=child_env())
    res = {"returncode": p.returncode, "seconds": round(time.time() - t0, 1), "stderr": redact(p.stderr),
           "stdout": redact(p.stdout), "stdout_tail": redact(p.stdout[-4000:]), "stderr_tail": redact(p.stderr[-2000:])}
    audit.log(conn, actor, "adapter.result", "%s exit=%d in %.0fs" % (agent, p.returncode, res["seconds"]),
              task_id=task_id, detail={"stderr_tail": res["stderr_tail"][-500:]})
    return res
