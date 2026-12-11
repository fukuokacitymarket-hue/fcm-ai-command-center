"""launchd jobs (macOS built-in scheduler, no extra install or cost).

Jobs run `sh bin/fcmacc ...` from this repo, so they need no exec bit and no
PATH setup. Install, remove and inspect with `bin/fcmacc schedule ...`.
Removing a job is `bin/fcmacc schedule uninstall` (unloads and deletes its plist).
"""

import os
import plistlib
import subprocess
from pathlib import Path

from . import paths

LABEL_PREFIX = "local.fcmacc."
LAUNCH_AGENTS_DIR = Path(os.environ.get("FCMACC_LAUNCH_AGENTS", Path.home() / "Library" / "LaunchAgents"))

JOBS = {
    # hourly quota watch with deduplicated macOS notifications
    "usage-watch": {"args": ["--actor", "scheduler", "usage", "watch"],
                    "StartInterval": 3600, "RunAtLoad": True},
    # daily online backup of the runtime DB (14 generations kept)
    "backup": {"args": ["--actor", "scheduler", "backup", "now"],
               "StartCalendarInterval": {"Hour": 3, "Minute": 30}},
    # nightly import of past AI conversations into shared memory (docs/07)
    "ingest": {"args": ["--actor", "scheduler", "ingest", "nightly"],
               "StartCalendarInterval": {"Hour": 2, "Minute": 15}},
    # unattended worker (docs/08): reviews, then up to max_tasks_per_run queued L0/L1 tasks
    "worker": {"args": ["--actor", "worker", "worker", "run"],
               "StartCalendarInterval": [{"Hour": 0, "Minute": 30}, {"Hour": 4, "Minute": 0}]},
    # receipt inbox: OCR + suggestion every 30 minutes (does nothing when the inbox is empty)
    "receipts": {"args": ["--actor", "claude:receipts", "receipt", "scan"], "StartInterval": 1800},
    # mail triage + reply drafts (never sends) before the morning report and in the evening
    "mail": {"args": ["--actor", "claude:mail", "mail", "triage"],
             "StartCalendarInterval": [{"Hour": 7, "Minute": 0}, {"Hour": 17, "Minute": 30}]},
    # morning report to the owner (macOS notification + data/reports/<date>.md)
    "report": {"args": ["--actor", "scheduler", "report", "--notify", "--brief"],
               "StartCalendarInterval": {"Hour": 7, "Minute": 30}},
    # evening secretary brief, after the 17:30 mail triage
    "evening": {"args": ["--actor", "scheduler", "report", "--notify", "--brief", "--evening"],
                "StartCalendarInterval": {"Hour": 18, "Minute": 0}},
}


def label(job):
    return LABEL_PREFIX + job


def plist_path(job):
    return LAUNCH_AGENTS_DIR / (label(job) + ".plist")


def build_plist(job):
    spec = JOBS[job]
    logs = paths.DATA_DIR / "logs"
    d = {
        "Label": label(job),
        "ProgramArguments": ["/bin/sh", str(paths.ROOT / "bin" / "fcmacc")] + spec["args"],
        "WorkingDirectory": str(paths.ROOT),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(logs / (job + ".log")),
        "StandardErrorPath": str(logs / (job + ".log")),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    for k in ("StartInterval", "StartCalendarInterval", "RunAtLoad"):
        if k in spec:
            d[k] = spec[k]
    return d


def _domain():
    return "gui/%d" % os.getuid()


def _launchctl(*args):
    return subprocess.run(["/bin/launchctl"] + list(args), capture_output=True, text=True)


def install(job):
    (paths.DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    p = plist_path(job)
    with open(p, "wb") as f:
        plistlib.dump(build_plist(job), f)
    _launchctl("bootout", _domain() + "/" + label(job))  # replace an older copy if loaded; error ignored
    r = _launchctl("bootstrap", _domain(), str(p))
    if r.returncode != 0:
        raise RuntimeError("launchctl bootstrap failed: %s" % (r.stderr.strip() or r.returncode))
    return p


def uninstall(job):
    _launchctl("bootout", _domain() + "/" + label(job))
    p = plist_path(job)
    if p.exists():
        p.unlink()
    return p


def status(job):
    r = _launchctl("print", _domain() + "/" + label(job))
    if r.returncode != 0:
        return {"job": job, "loaded": False, "plist": plist_path(job).exists()}
    info = {"job": job, "loaded": True, "plist": plist_path(job).exists()}
    for line in r.stdout.splitlines():
        line = line.strip()
        for key in ("state", "runs", "last exit code"):
            if line.startswith(key + " ="):
                info[key] = line.split("=", 1)[1].strip()
    return info
