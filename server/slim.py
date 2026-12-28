# SPDX-License-Identifier: GPL-3.0-or-later
"""Keeps the repository copy on the server small.

The server only needs the program and metadata (server/, tools/, meta/). Themes and preview images
are hosted on GitHub. `slim()` restructures the folder so that Git neither stores them nor downloads
them again on future `git pull` runs. It changes nothing if there are your own modifications to files
in the repository, and it never touches files not managed by Git (server.env, data/).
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
    """Delete folder, including read-only Git files. Leftovers don't matter."""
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
    """Switches over. Outputs a sentence for the log. On an error, everything stays as it was."""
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
        # Build the directory structure to match the existing folder, without changing any files.
        git(root, "read-tree", "HEAD", git_dir=new)
        # Take the contents of the remaining files from the old copy; otherwise Git fetches them
        # individually.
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
    # Only these two folders; their contents were still unchanged from GitHub just now.
    for d in ("themes", "previews"):
        remove(os.path.join(root, d))
    # Mark them only now: as long as the files are present, Git removes the marking again.
    names = git(root, "ls-files", "-z", "themes", "previews")
    if names:
        subprocess.run(["git", "-C", root, "update-index", "-z", "--skip-worktree", "--stdin"],
                       input=names.encode(), check=True, capture_output=True, timeout=120, cwd=root)
    subprocess.run(["git", "-C", root, "update-index", "-q", "--refresh"], capture_output=True, timeout=120, cwd=root)
    return "Themes und Vorschaubilder entfernt, sie bleiben auf GitHub"
