# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The Windows app runs the same code on a Python with no POSIX-only calls.

The desktop app bundles Python 3.12, where os.fchmod, os.getuid, fcntl, pwd and the
like do not exist: an unguarded call raises AttributeError or ImportError on the
first user who reaches it. Every such call in the shipped code sits behind a
Windows check (``os.name``, ``sys.platform``, ``platform.system``) or a ``hasattr``
guard, on the branch that does not run on Windows.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Absent from the Windows build of Python 3.12.
_POSIX_OS = {
    "fchmod", "lchmod", "fchown", "chown", "lchown", "getuid", "geteuid", "getgid", "getegid",
    "setuid", "setgid", "seteuid", "setegid", "getgroups", "setsid", "getsid", "getpgid",
    "setpgid", "getpgrp", "killpg", "fork", "forkpty", "mkfifo", "mknod", "statvfs", "fstatvfs",
    "uname", "wait3", "wait4", "getloadavg", "sched_getaffinity", "pipe2", "sync", "WNOHANG",
}
_POSIX_SIGNAL = {"SIGKILL", "SIGHUP", "SIGQUIT", "SIGUSR1", "SIGUSR2", "SIGALRM", "SIGCHLD",
                 "SIGSTOP", "SIGCONT", "SIGPIPE", "alarm", "setitimer", "pause", "killpg"}
_POSIX_MODULES = {"fcntl", "pwd", "grp", "resource", "termios", "tty", "pty"}


def _shipped() -> list[Path]:
    files = [p for p in (ROOT / "celerp").rglob("*.py")]
    files += [p for p in (ROOT / "default_modules").glob("*/*/**/*.py") if "/tests/" not in p.as_posix()]
    files += list((ROOT / "ui").rglob("*.py"))
    return sorted(files)


def _is_guard(test: ast.AST) -> bool:
    """A test that tells Windows from POSIX: os.name, sys.platform, platform.system(), hasattr()."""
    for node in ast.walk(test):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (
                (node.value.id, node.attr) in {("os", "name"), ("sys", "platform"), ("platform", "system")}):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "hasattr":
            return True
    return False


def _posix_use(node: ast.AST, imported: set[str]) -> str | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in imported:
        mod, name = node.value.id, node.attr
        if (mod == "os" and name in _POSIX_OS) or (mod == "signal" and name in _POSIX_SIGNAL) \
                or mod in _POSIX_MODULES:
            return f"{mod}.{name}"
    if isinstance(node, ast.Import):
        hit = [a.name for a in node.names if a.name.split(".")[0] in _POSIX_MODULES]
        return f"import {hit[0]}" if hit else None
    if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in _POSIX_MODULES and not node.level:
        return f"from {node.module} import"
    return None


def unguarded(source: str) -> list[tuple[int, str]]:
    """``(line, call)`` of every POSIX-only use in ``source`` that no Windows check guards."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def guarded(node: ast.AST) -> bool:
        child, parent = node, parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.If, ast.IfExp, ast.While)) and child is not parent.test \
                    and _is_guard(parent.test):
                return True
            if isinstance(parent, ast.BoolOp) and any(
                    _is_guard(v) for v in parent.values[:parent.values.index(child)]):
                return True
            child, parent = parent, parents.get(parent)
        return False

    # a module's attributes count only where the file imports it (a local named resource is not the module)
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    found = []
    for node in ast.walk(tree):
        use = _posix_use(node, imported)
        if use and not guarded(node):
            found.append((node.lineno, use))
    return sorted(set(found))


def test_no_posix_only_call_reaches_the_windows_app_unguarded():
    problems = []
    for path in _shipped():
        for line, use in unguarded(path.read_text(encoding="utf-8")):
            problems.append(f"{path.relative_to(ROOT)}:{line} {use}")
    assert problems == [], "POSIX-only calls with no Windows check:\n" + "\n".join(problems)


def test_the_guard_sees_an_unguarded_call_and_accepts_a_guarded_one():
    assert unguarded("import os\ndef w(fd):\n    os.fchmod(fd, 0o600)\n") == [(3, "os.fchmod")]
    assert unguarded("import fcntl\n") == [(1, "import fcntl")]
    assert unguarded("def f(resource):\n    resource.replace('a')\n") == []
    assert unguarded("import os\nif os.name == 'nt':\n    pass\nelse:\n    import fcntl\n") == []
    assert unguarded("import os\nx = hasattr(os, 'getuid') and os.getuid() == 0\n") == []
    assert unguarded("import os, sys\nif sys.platform != 'win32':\n    os.killpg(1, 9)\n") == []
