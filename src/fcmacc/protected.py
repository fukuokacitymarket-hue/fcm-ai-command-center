"""Files whose change is not merged into main without a human (#38, independent audit).

A task branch that changes settings or what runs (permissions, the sandbox, the CLI flags given to the AIs,
the jobs launchd starts, the instructions every AI reads) would become the live configuration right after
an AI review. Such a branch waits for a human approval instead (`approval approve <id>`).

This file is itself in the list, so the list cannot be shortened by an unattended merge.
The check is in merge_one, so `task merge` from a session waits for the approval too (no flag skips it).
A rejected approval is final for that commit: a new commit (and review) asks again.
Limit: the merge logic (worker.py) and the approval logic (tasks.py) are not in the list; a change that
weakens them relies on the review. Whether all merges into main should need a human is open-issues #29.
"""

PREFIXES = (
    ".claude/",
    ".github/",
    "bin/",
    "config/",
)
FILES = (
    ".gitattributes",              # filters and diff drivers run commands
    ".gitmodules",
    ".mcp.json",
    "AGENTS.md",
    "CLAUDE.md",
    "docs/05-permission-policy.md",
    "src/fcmacc/adapters.py",      # CLI flags and sandbox modes given to the AIs
    "src/fcmacc/confine.py",       # the macOS sandbox around unreviewed tests
    "src/fcmacc/schedule.py",      # the launchd jobs
    "src/fcmacc/protected.py",
)


def hits(paths):
    """The given repository paths that need a human before they reach main."""
    return [p for p in paths if p in FILES or p.startswith(PREFIXES)]
