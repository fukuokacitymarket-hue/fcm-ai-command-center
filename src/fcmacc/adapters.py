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


_STRIP_ENV += ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI")


def child_env():
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env["FCMACC_NO_AUTOPILOT"] = "1"  # unattended runs never get the interactive autopilot hooks (docs/14)
    if paths.NODE_BIN.exists():  # Gemini CLI is a Node script; launchd's PATH has no node
        env["PATH"] = str(paths.NODE_BIN) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
    return env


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


def redact_output(text):
    """Mask secrets in CLI output without breaking JSON.

    Plain-text redaction would also hit numbers inside JSON (a long cost decimal
    looks like a card number) and corrupt it. JSON documents and JSON lines are
    redacted value by value; only string values are masked.
    """
    def walk(v):
        if isinstance(v, str):
            return redact(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v
    try:
        return json.dumps(walk(json.loads(text)), ensure_ascii=False)
    except ValueError:
        pass
    lines = text.splitlines()
    if lines and all(l.strip().startswith(("{", "[")) for l in lines if l.strip()):
        try:
            return "\n".join(json.dumps(walk(json.loads(l)), ensure_ascii=False) if l.strip() else l for l in lines)
        except ValueError:
            pass
    return redact(text)


def _check(argv, policy):
    """Refuse forbidden flags. The prompt (last argv element) is text, not a flag, and is not checked."""
    flags = argv[:-1]
    joined = " ".join(flags)
    for bad in policy["forbidden_cli_flags"]:
        if bad in joined:
            raise PolicyError("forbidden flag by policy: %s" % bad)
    for bad in policy.get("forbidden_exact_args", []):
        if bad in flags:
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


def resolve_gemini_cli():
    import shutil
    if paths.GEMINI_CLI and os.path.exists(paths.GEMINI_CLI):
        return paths.GEMINI_CLI
    return shutil.which("gemini") or ""


def build_gemini(prompt, model=None, sandbox=True, approval="plan"):
    """approval: plan (read-only, default), default, or auto_edit (edits only). yolo is forbidden by policy."""
    argv = [resolve_gemini_cli() or "gemini", "--output-format", "json", "--approval-mode", approval]
    if sandbox:
        argv.append("--sandbox")
    if model:
        argv += ["--model", model]
    argv += ["--prompt", prompt]
    return argv


def call_local(prompt, model, base_url, timeout):
    """OpenAI-compatible local server (Ollama, mlx_lm.server, LM Studio). Loopback addresses only."""
    import urllib.parse
    import urllib.request
    host = urllib.parse.urlparse(base_url).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise PolicyError("local adapter may only call a loopback address, not %s" % host)
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", method="POST",
                                 headers={"Content-Type": "application/json"},
                                 data=json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                                                  "stream": False}).encode("utf-8"))
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec: loopback only (checked above)
        d = json.loads(r.read().decode("utf-8"))
    return d["choices"][0]["message"]["content"]


def agent_config(agent):
    with open(paths.CONFIG_DIR / "models.json", encoding="utf-8") as f:
        return json.load(f).get("agents", {}).get(agent, {})


def available_agents():
    """Which agents are installed and enabled on this machine (for humans and the router)."""
    import shutil
    out = {}
    for name, path in (("claude", resolve_claude_cli()), ("codex", paths.CODEX_CLI), ("gemini", resolve_gemini_cli())):
        installed = bool(path) and (os.path.exists(path) or bool(shutil.which(path)))
        out[name] = {"installed": installed, "enabled": agent_config(name).get("enabled", name in ("claude", "codex"))}
    loc = agent_config("local")
    out["local"] = {"installed": None, "enabled": loc.get("enabled", False), "base_url": loc.get("base_url")}
    return out


def run(conn, agent, prompt, model=None, effort=None, cwd=None, task_id=None, live=False,
        timeout=3600, actor="orchestrator", extra_args=None, sandbox=None, permission_mode=None,
        codex_out=None):
    """sandbox / permission_mode may only narrow or keep the policy defaults; forbidden values are refused."""
    policy = load_policy()
    if agent == "codex":
        argv = build_codex(prompt, model, effort, cwd, sandbox=sandbox or policy["codex"]["default_sandbox"],
                           out_file=codex_out)
    elif agent == "gemini":
        argv = build_gemini(prompt, model, sandbox=sandbox != "off",
                            approval=permission_mode if permission_mode in ("plan", "default", "auto_edit") else "plan")
    elif agent == "local":
        argv = ["local-http", "--model", str(model or agent_config("local").get("model")), prompt]
    elif agent == "claude":
        argv = build_claude(prompt, model, effort,
                            permission_mode=permission_mode or policy["claude"]["default_permission_mode"],
                            extra_args=extra_args)
    else:
        raise ValueError("unknown agent %s (supported: codex, claude, gemini, local)" % agent)
    if agent in ("gemini", "local") and not agent_config(agent).get("enabled", False):
        raise PolicyError("%s is disabled in config/models.json" % agent)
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
    if agent == "local":
        cfg = agent_config("local")
        try:
            text = call_local(prompt, model or cfg.get("model"), cfg.get("base_url", "http://127.0.0.1:11434/v1"), timeout)
            res = {"returncode": 0, "stdout": json.dumps({"result": redact(text)}, ensure_ascii=False), "stderr": ""}
        except (OSError, ValueError, KeyError) as e:
            res = {"returncode": 1, "stdout": "", "stderr": redact(str(e))}
        res.update({"seconds": round(time.time() - t0, 1), "stdout_tail": res["stdout"][-4000:],
                    "stderr_tail": res["stderr"][-2000:]})
        audit.log(conn, actor, "adapter.result", "local exit=%d in %.0fs" % (res["returncode"], res["seconds"]),
                  task_id=task_id)
        return res
    try:
        p = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout,
                           env=child_env())
    except OSError as e:  # CLI not installed / not executable
        p = subprocess.CompletedProcess(argv, 127, "", "cannot start %s: %s" % (agent, e))
    except subprocess.TimeoutExpired as e:  # #36: a failed run, not an exception that stops the worker
        def _s(x):
            return x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "")
        p = subprocess.CompletedProcess(argv, 124, _s(e.stdout),
                                        _s(e.stderr) + "\n%s timed out after %ss" % (agent, timeout))
    out = redact_output(p.stdout)
    res = {"returncode": p.returncode, "seconds": round(time.time() - t0, 1), "stderr": redact(p.stderr),
           "stdout": out, "stdout_tail": out[-4000:], "stderr_tail": redact(p.stderr[-2000:])}
    audit.log(conn, actor, "adapter.result", "%s exit=%d in %.0fs" % (agent, p.returncode, res["seconds"]),
              task_id=task_id, detail={"stderr_tail": res["stderr_tail"][-500:]})
    return res
