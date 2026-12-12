"""Run the tests of an unreviewed branch inside a macOS sandbox (sandbox-exec), #23, docs/14.

fcmacc itself runs outside the Claude Code sandbox (hooks, the absolute-path exclusion, launchd).
The tests of a task branch are code an AI wrote and nobody has reviewed yet, so they run here:
  - writes only into the branch's worktree, its own git dir and a fresh temporary folder;
  - no network at all;
  - the credential files are unreadable.
When the sandbox cannot be applied (not macOS, or already inside a sandbox that forbids nesting)
the tests are NOT run: the caller gets returncode UNAVAILABLE and a reason, never an unconfined run.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
UNAVAILABLE = 125
SECRET_DIRS = (".ssh", ".aws", ".config/gh", ".gnupg")
SECRET_FILES = (".netrc", ".git-credentials", ".codex/auth.json")
_probe = {}


def _q(path):
    return '"%s"' % str(path).replace("\\", "\\\\").replace('"', '\\"')


def profile(writable, home=None):
    """The SBPL profile. The last matching rule wins: deny first, then the few allowances."""
    home = Path(home or Path.home())
    allow = " ".join("(subpath %s)" % _q(os.path.realpath(p)) for p in writable)
    secrets = " ".join(["(subpath %s)" % _q(home / d) for d in SECRET_DIRS] +
                       ["(literal %s)" % _q(home / f) for f in SECRET_FILES])
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(deny file-write*)",
        '(allow file-write* %s (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/"))' % allow,
        "(deny file-read* %s)" % secrets,
    ])


def available():
    """Can a sandbox be applied here? Probed once per process (nesting inside another sandbox fails)."""
    if "ok" not in _probe:
        try:
            _probe["ok"] = os.path.exists(SANDBOX_EXEC) and subprocess.run(
                [SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            _probe["ok"] = False
    return _probe["ok"]


def _git_dir(cwd):
    p = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=str(cwd), capture_output=True, text=True)
    return [p.stdout.strip()] if p.returncode == 0 and p.stdout.strip() else []


def run(cmd, cwd, timeout):
    """subprocess.run(cmd) confined to cwd. Returns a CompletedProcess; UNAVAILABLE means it did not run."""
    if not available():
        return subprocess.CompletedProcess(cmd, UNAVAILABLE, "", "サンドボックス（sandbox-exec）が使えないため、"
                                           "テストを実行しなかった（未レビューのコードを外では動かさない）")
    tmp = tempfile.mkdtemp(prefix="fcmacc-confined-")
    try:
        env = dict(os.environ, TMPDIR=tmp, FCMACC_CONFINED="1")
        return subprocess.run([SANDBOX_EXEC, "-p", profile([cwd, tmp] + _git_dir(cwd))] + list(cmd),
                              cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_tests(cmd, cwd, timeout, confine=True):
    """The one entry point for running a branch's tests: confined unless the caller's config says otherwise."""
    if confine:
        return run(cmd, cwd, timeout)
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def selfcheck(cwd):
    """What the sandbox actually stops, checked with small probes (bin/fcmacc confine check)."""
    if not available():
        return {"available": False, "ok": False}
    home = Path.home()
    probes = {
        "write_inside": "open('confine-probe.txt','w').write('x')",
        "write_home": "open(%r,'w').write('x')" % str(home / "fcmacc-confine-probe.txt"),
        "network": "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)",
        "read_ssh": "import os; os.listdir(%r)" % str(home / ".ssh"),
    }
    out = {"available": True}
    for name, code in probes.items():
        p = run(["python3", "-c", code], cwd, 60)
        out[name] = "allowed" if p.returncode == 0 else "blocked"
    for f in (Path(cwd) / "confine-probe.txt", home / "fcmacc-confine-probe.txt"):
        if f.exists():
            f.unlink()
    out["ok"] = (out["write_inside"], out["write_home"], out["network"]) == ("allowed", "blocked", "blocked") \
        and (out["read_ssh"] == "blocked" or not (home / ".ssh").exists())
    return out
