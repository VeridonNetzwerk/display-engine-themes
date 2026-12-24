# SPDX-License-Identifier: GPL-3.0-or-later
"""Hält die Kopie des Repositorys auf dem Server klein.

Der Server braucht nur Programm und Angaben (server/, tools/, meta/). Themes und Vorschaubilder
liegen auf GitHub. `slim()` stellt den Ordner so um, dass Git sie weder ablegt noch künftig beim
`git pull` herunterlädt. Es ändert nichts, wenn eigene Änderungen an Dateien des Repositorys da
sind, und fasst nicht von Git verwaltete Dateien (server.env, data/) nie an.
"""

import os
import shutil
import subprocess

PATTERNS = "/*\n!/themes/\n!/previews/\n"


def git(root, *args, git_dir=None, timeout=600):
    cmd = ["git"] + (["--git-dir", git_dir, "--work-tree", root] if git_dir else ["-C", root]) + list(args)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, cwd=root)
    if r.returncode:
        raise RuntimeError(f"git {args[0]}: {r.stderr.strip()[-300:]}")
    return r.stdout.strip()


def remove(path):
    """Ordner löschen, auch schreibgeschützte Git-Dateien. Reste stören nicht."""
    for d, _, files in os.walk(path):
        for f in files:
            try:
                os.chmod(os.path.join(d, f), 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def is_slim(root):
    try:
        return git(root, "config", "--get", "displayengine.slim") == "1"
    except RuntimeError:
        return False


def slim(root, branch):
    """Stellt um. Gibt einen Satz fürs Protokoll. Bei einem Fehler bleibt alles, wie es war."""
    old, new, bak = (os.path.join(root, n) for n in (".git", ".git-neu", ".git-alt"))
    if not os.path.isdir(old):
        if not (os.path.exists(old) or not os.path.isdir(bak)):
            os.rename(bak, old)  # beim letzten Mal mitten im Tausch beendet
        else:
            return "kein Git-Ordner, nichts zu tun"
    for d in (new, bak):
        if os.path.isdir(d):
            remove(d)
    if is_slim(root):
        return "schon schlank"
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        return "eigene Änderungen an Dateien des Repositorys, bleibt wie es ist"
    if git(root, "ls-files", "--others", "themes", "previews"):
        return "eigene Dateien in themes/ oder previews/, bleibt wie es ist"
    url = git(root, "remote", "get-url", "origin")
    head = git(root, "rev-parse", "HEAD")
    try:
        git(root, "clone", "--quiet", "--bare", "--filter=blob:none", "--depth", "1", "--branch", branch, url, new)
        for k, v in (("core.bare", "false"), ("core.sparseCheckout", "true"), ("displayengine.slim", "1"),
                     ("remote.origin.fetch", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"),
                     ("remote.origin.promisor", "true"), ("remote.origin.partialclonefilter", "blob:none"),
                     (f"branch.{branch}.remote", "origin"), (f"branch.{branch}.merge", f"refs/heads/{branch}")):
            git(root, "config", k, v, git_dir=new)
        os.makedirs(os.path.join(new, "info"), exist_ok=True)
        with open(os.path.join(new, "info", "sparse-checkout"), "w", encoding="utf-8", newline="\n") as f:
            f.write(PATTERNS)
        if git(root, "rev-parse", "HEAD", git_dir=new) != head:
            remove(new)
            return "GitHub ist schon weiter, Umstellung beim nächsten Start"
        # Verzeichnis passend zum vorhandenen Ordner aufbauen, ohne Dateien zu ändern.
        git(root, "read-tree", "HEAD", git_dir=new)
        # Inhalte der übrigen Dateien aus der alten Kopie mitnehmen, sonst holt Git sie einzeln nach.
        keep = [x.split()[1] for x in git(root, "ls-files", "-s", "--", ":!themes", ":!previews").splitlines()]
        subprocess.run(["git", "-C", root, "pack-objects", "-q", os.path.join(new, "objects", "pack", "pack")],
                       input="\n".join(keep).encode() + b"\n", check=True, capture_output=True, timeout=300, cwd=root)
        try:
            git(root, "config", "core.autocrlf", git(root, "config", "--get", "core.autocrlf"), git_dir=new)
        except RuntimeError:
            pass  # nicht gesetzt
    except (RuntimeError, OSError, subprocess.SubprocessError):
        remove(new)
        raise
    os.rename(old, bak)
    try:
        os.rename(new, old)
        git(root, "rev-parse", "HEAD")
    except (RuntimeError, OSError):
        if os.path.isdir(old):
            remove(old)
        os.rename(bak, old)
        raise
    remove(bak)
    # Nur diese beiden Ordner; ihr Inhalt war eben noch unverändert der von GitHub.
    for d in ("themes", "previews"):
        remove(os.path.join(root, d))
    # Erst jetzt markieren: Solange die Dateien da sind, nimmt Git die Markierung wieder weg.
    names = git(root, "ls-files", "-z", "themes", "previews")
    if names:
        subprocess.run(["git", "-C", root, "update-index", "-z", "--skip-worktree", "--stdin"],
                       input=names.encode(), check=True, capture_output=True, timeout=120, cwd=root)
    subprocess.run(["git", "-C", root, "update-index", "-q", "--refresh"], capture_output=True, timeout=120, cwd=root)
    return "Themes und Vorschaubilder entfernt, sie bleiben auf GitHub"
