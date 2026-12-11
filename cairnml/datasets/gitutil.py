"""The git command line, for the few things the dataset tool needs from it."""

import base64
import io
import os
import subprocess
import tarfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

from . import process
from .errors import DatasetError


class GitError(DatasetError):
    pass


DEFAULT_USERNAME = "x-access-token"
""" the user name GitHub expects with an installation token, used when the server names none """


def _add_config(env: Dict[str, str], key: str, value: str) -> None:
    index = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    env["GIT_CONFIG_COUNT"] = str(index + 1)
    env[f"GIT_CONFIG_KEY_{index}"] = key
    env[f"GIT_CONFIG_VALUE_{index}"] = value


def _env(token: Optional[str] = None, username: Optional[str] = None, own_login: bool = True) -> Dict[str, str]:
    """The environment of one git command.

    The token travels as git configuration in the environment (GIT_CONFIG_COUNT and its keys), not as a ``-c`` option,
    so it does not show up in the command line that other users of the machine can read with ``ps``. It is sent with the
    user name the server gave for it (``x-access-token`` when it gave none). Without a token and with ``own_login`` False,
    the person's own git credential helpers are switched off for the command: it reads anonymously or fails, and never
    uses a login of the person that nobody assigned.
    """
    env = dict(os.environ)
    # Never block on a prompt: a missing credential is an error to report, not a question to ask.
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        basic = base64.b64encode(f"{username or DEFAULT_USERNAME}:{token}".encode()).decode()
        _add_config(env, "http.extraheader", f"Authorization: Basic {basic}")
    elif not own_login:
        _add_config(env, "credential.helper", "")
    return env


class Git:
    """One repository, or one bare repository when ``bare`` is True.

    ``token`` is the Git token the server issued, sent with ``username`` (the user name the server named for it). It is
    sent as an HTTP header for the one command (through the environment of that command), never stored in the
    repository's configuration, the remote URL or the command line. With ``own_login`` False and no token, the person's
    own credential helpers are not used (see ``_env``).
    """

    def __init__(
        self,
        path: Union[str, Path],
        token: Optional[str] = None,
        bare: bool = False,
        username: Optional[str] = None,
        own_login: bool = True,
    ) -> None:
        self.path = Path(path)
        self.token = token
        self.username = username
        self.own_login = own_login
        self.bare = bare

    def _env(self) -> Dict[str, str]:
        return _env(self.token, self.username, self.own_login)

    def _base(self) -> List[str]:
        return ["git"] + (["--git-dir", str(self.path)] if self.bare else ["-C", str(self.path)])

    def run(self, *args: str, check: bool = True, strip: bool = True) -> str:
        try:
            result = process.run(self._base() + list(args), env=self._env())
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if check and result.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout.strip() if strip else result.stdout

    def ok(self, *args: str) -> bool:
        """True when the git command exits with 0."""
        try:
            return process.run(self._base() + list(args), env=self._env(), text=False).returncode == 0
        except FileNotFoundError:
            raise GitError("git is not installed") from None

    @staticmethod
    def init(path: Union[str, Path]) -> "Git":
        Path(path).mkdir(parents=True, exist_ok=True)
        Git(path).run("init", "-q")
        return Git(path)

    def is_repo(self) -> bool:
        return self.path.is_dir() and self.ok("rev-parse", "--git-dir")

    def branch(self) -> str:
        return self.run("symbolic-ref", "--short", "-q", "HEAD", check=False) or "HEAD"

    def head(self) -> Optional[str]:
        return self.run("rev-parse", "--verify", "-q", "HEAD", check=False) or None

    def remote_url(self, name: str = "origin") -> Optional[str]:
        """The address of a remote as it was written (``git remote get-url`` would show it after the person's own
        ``insteadOf`` rewrites, which say how to reach the repository, not which one it is)."""
        return self.run("config", "--get", f"remote.{name}.url", check=False) or None

    def porcelain(self) -> List[tuple]:
        """(index status, worktree status, path) for every changed or untracked path."""
        out = self.run("status", "--porcelain", "-z", "--untracked-files=all", strip=False)
        entries = [e for e in out.split("\0") if e]
        rows = []
        skip = False
        for entry in entries:
            if skip:  # the old name of a rename follows the new one
                skip = False
                continue
            rows.append((entry[0], entry[1], entry[3:]))
            if entry[0] in "RC":
                skip = True
        return rows

    def tracked_sizes(self) -> dict:
        """Size in bytes of every file tracked by git (as in the working tree), by path."""
        out = self.run("ls-files", "-z")
        sizes = {}
        for path in [p for p in out.split("\0") if p]:
            full = self.path / path
            if full.is_file():
                sizes[path] = full.stat().st_size
        return sizes

    def add(self, paths: Sequence[str], force: bool = False) -> None:
        self.run("add", *(["-f"] if force else []), "--", *paths)

    def staged_sizes(self, prefix: str) -> Dict[str, int]:
        """Size in bytes of every file under ``prefix`` in the index, by path (the stored blob, so an LFS pointer is small)."""
        out = self.run("ls-files", "-s", "-z", "--", prefix)
        blobs = {}
        for entry in [e for e in out.split("\0") if e]:
            meta, _, path = entry.partition("\t")
            blobs[path] = meta.split()[1]
        if not blobs:
            return {}
        paths = list(blobs)
        try:
            proc = subprocess.run(
                self._base() + ["cat-file", "--batch-check=%(objectsize)"],
                input="".join(f"{blobs[p]}\n" for p in paths),
                capture_output=True,
                text=True,
                check=False,
                env=self._env(),
            )
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if proc.returncode != 0:
            raise GitError(f"git cat-file failed: {proc.stderr.strip()}")
        return {path: int(size) for path, size in zip(paths, proc.stdout.split())}

    def lfs(self, *args: str, transfer: bool = False) -> str:
        """``git lfs <args>``. ``transfer`` marks a command that moves objects (it is not limited by the short timeout)."""
        try:
            result = process.run(
                self._base() + ["lfs", *args],
                env=self._env(),
                timeout=process.transfer_timeout() if transfer else -1,
            )
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if result.returncode != 0:
            raise GitError(f"git lfs {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout.strip()

    def lfs_available(self) -> bool:
        try:
            return process.run(["git", "lfs", "version"], env=_env(None)).returncode == 0
        except FileNotFoundError:
            return False

    def commit(self, message: str) -> str:
        self.run("commit", "-q", "-m", message)
        return self.run("rev-parse", "HEAD")

    def has_staged(self) -> bool:
        return not self.ok("diff", "--cached", "--quiet")

    def push(self) -> None:
        branch = self.branch()
        if self.run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False):
            self.run("push", "-q")
        else:
            self.run("push", "-q", "--set-upstream", "origin", branch)

    def push_to(self, branch: str, source: str = "HEAD") -> None:
        """Push a commit to a branch of origin, creating it."""
        self.run("push", "-q", "origin", f"{source}:refs/heads/{branch}")

    def remote_heads(self) -> List[str]:
        """Branch names that exist on origin; none when origin cannot be read."""
        return self.remote_heads_or_error()[0]

    def remote_heads_or_error(self) -> Tuple[List[str], Optional[str]]:
        """Branch names on origin, and the first line git printed when origin cannot be read (None when it can)."""
        try:
            result = process.run(self._base() + ["ls-remote", "--heads", "origin"], env=self._env())
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if result.returncode != 0:
            lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
            return [], lines[0] if lines else f"git exited with code {result.returncode}"
        heads = [line.split("refs/heads/", 1)[1] for line in result.stdout.splitlines() if "refs/heads/" in line]
        return heads, None

    def default_branch(self) -> str:
        """The branch origin treats as its default; main if that cannot be told."""
        out = self.run("ls-remote", "--symref", "origin", "HEAD", check=False)
        for line in out.splitlines():
            if line.startswith("ref:"):
                return line.split("refs/heads/", 1)[1].split()[0]
        return "main"

    def is_pushed(self, commit: str = "HEAD") -> bool:
        return bool(self.run("branch", "-r", "--contains", commit, check=False))

    # The bare mirror of a remote repository, kept in the cache.

    @staticmethod
    def clone_bare(
        url: str,
        dest: Union[str, Path],
        token: Optional[str] = None,
        username: Optional[str] = None,
        own_login: bool = True,
    ) -> "Git":
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        git = Git(dest, token=token, bare=True, username=username, own_login=own_login)
        try:
            result = process.run(
                ["git", "clone", "-q", "--bare", url, str(dest)], env=git._env(), timeout=process.transfer_timeout()
            )
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if result.returncode != 0:
            raise GitError(f"could not clone {url}: {result.stderr.strip()}")
        return git

    def fetch_all(self) -> None:
        self.run("fetch", "-q", "origin", "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")

    def has_commit(self, commit: str) -> bool:
        return self.ok("cat-file", "-e", f"{commit}^{{commit}}")

    def resolve(self, commit: str) -> str:
        return self.run("rev-parse", "--verify", f"{commit}^{{commit}}")

    def archive_to(self, commit: str, dest: Union[str, Path]) -> None:
        """Extract the files of one commit into ``dest``. No history, no .git folder."""
        Path(dest).mkdir(parents=True, exist_ok=True)
        try:
            proc = process.run(self._base() + ["archive", "--format=tar", commit], env=self._env(), text=False)
        except FileNotFoundError:
            raise GitError("git is not installed") from None
        if proc.returncode != 0:
            raise GitError(f"git archive {commit} failed: {proc.stderr.decode(errors='replace').strip()}")
        # A dataset repository holds metadata only (the footprint check keeps every file small), so the archive is read
        # from memory; that lets the command have a time limit like every other one.
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
            if hasattr(tarfile, "data_filter"):  # Python 3.12+: refuse links and paths that leave dest
                archive.extractall(str(dest), filter="data")
            else:
                archive.extractall(str(dest))
