"""A dataset repository on the user's machine: the workflow behind ``cairnml dataset``.

A dataset is a git repository with a ``data/`` folder. Git holds the metadata. The files are held either by DVC in an
S3 bucket of the server (``storage: s3``, the default) or by the GitHub LFS of the dataset repository (``storage: lfs``,
which needs no DVC and no storage keys). The storage is chosen at ``init`` and recorded in ``dataset.yaml``. The commit
of the repository is the version of the dataset.

Every commit carries a footprint (``dataset.lock.json``, see :mod:`cairnml.datasets.footprint`): the record that the
data was checked, in the format ``dataset.yaml`` declares. ``push`` refuses a commit whose footprint does not hold, and
publishes through a branch, because the default branch of a dataset repository accepts only pull requests that pass the
footprint check.
"""

import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from ..version import __version__
from . import footprint, process
from .cache import DatasetCache
from .check import run_check
from ._shared import git_token
from .address import RepoAddress, parse
from .credentials import (
    StorageKeys,
    fetch_person_git_token,
    fetch_repository_list,
    fetch_storage_keys,
    register_dataset,
)
from .dvcutil import Dvc
from .errors import DatasetError
from .gitutil import Git

DATA_DIR = "data"
DEFAULT_BRANCH = "main"
DVC_FILE = footprint.DVC_FILE
WORKFLOW_FILE = ".github/workflows/dataset.yml"
IGNORED = (
    "__pycache__/",
)  # bytecode is never part of a dataset: init puts these in the ignore lists of the repository

WORKFLOW = """name: dataset

# The default branch accepts a change only through a pull request that passes this job (set it as a required check).
# The job reads the files in git only: it needs no data and no access to the server.
on:
  pull_request:
  push:
    branches: [main, master]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: python .cairnml/verify.py
"""


def _gh_host_and_name(name: str) -> Tuple[Optional[str], str]:
    """(host, owner/name) of the name given to create: ``HOST/OWNER/NAME`` names the host (its first part has a dot),
    ``OWNER/NAME`` (or a bare name) leaves the host to the GitHub command line's default."""
    parts = name.strip().split("/")
    if len(parts) == 3 and "." in parts[0]:
        return parts[0].lower(), "/".join(parts[1:])
    return None, name.strip()


def create_repository(name: str, private: bool = True) -> str:
    """Create an empty repository through the GitHub command line, and return its address for git.

    ``name`` is ``OWNER/NAME`` on the host the command line uses by default, or ``HOST/OWNER/NAME`` for another host
    (for example a GitHub Enterprise server): ``gh`` then runs with ``GH_HOST=HOST``. The login of the command line is
    used for the creation itself; nothing is stored by this tool.
    """
    if shutil.which("gh") is None:
        raise DatasetError(
            "the GitHub command line (gh) is not installed: install it from https://cli.github.com and run gh auth login"
        )
    host, short = _gh_host_and_name(name)
    env = {**os.environ, "GH_HOST": host} if host else None
    try:
        made = process.run(["gh", "repo", "create", short, "--private" if private else "--public"], env=env)
    except process.CommandTimeout as exc:
        raise DatasetError(str(exc)) from None
    if made.returncode != 0:
        login = f" (gh auth login --hostname {host})" if host else ""
        raise DatasetError(f"gh repo create {short} failed{login}: {(made.stderr or made.stdout).strip()}")
    lines = made.stdout.strip().splitlines()
    url = lines[-1].strip() if lines else ""
    made_at = parse(url) if url.startswith("https://") else None
    wanted = short.lower()
    if (
        made_at is None
        or (host and made_at.host != host)
        or not (made_at.path.lower() == wanted or made_at.path.lower().endswith("/" + wanted))
    ):
        raise DatasetError(f"gh repo create {short} did not print the address of the repository: {url!r}")
    return url + ".git"


def protection_body() -> Dict[str, Any]:
    """The branch protection that create sets on the default branch (the body of the GitHub API call)."""
    return {
        "required_status_checks": None,  # no check is required: a required check that never reports blocks merges
        "enforce_admins": False,  # administrators are not held to the review either
        "required_pull_request_reviews": {
            "required_approving_review_count": 0,  # pull requests are required, no approval is
            "dismiss_stale_reviews": False,
            "require_code_owner_reviews": False,
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }


def protection_problems(protection: Dict[str, Any]) -> List[str]:
    """What is missing from the branch protection of a dataset repository, as sentences. Empty when it is right."""
    problems = []
    if protection.get("required_pull_request_reviews") is None:  # present, even with no approvals asked
        problems.append("pull requests are not required before merging")
    if (protection.get("allow_force_pushes") or {}).get("enabled"):
        problems.append("force pushes are allowed")
    if (protection.get("allow_deletions") or {}).get("enabled"):
        problems.append("deleting the branch is allowed")
    return problems


class DatasetRepo:
    def __init__(
        self,
        path: Union[str, Path] = ".",
        keys: Optional[Callable[..., StorageKeys]] = None,
        cache: Optional[DatasetCache] = None,
    ) -> None:
        self.path = Path(path).resolve()
        self._cache = cache
        self.git = Git(self.path)
        self.dvc = Dvc(self.path)
        self._keys = keys or fetch_storage_keys
        self.warnings: List[str] = []

    def storage(self) -> Optional[str]:
        """``s3`` or ``lfs``, as ``dataset.yaml`` says, or None before :meth:`remote_add` chose it. A repository that has
        a ``.dvc`` folder but no storage line was set up before the choice was recorded, and is ``s3``."""
        config_file = self.path / footprint.CONFIG_FILE
        if not config_file.is_file():
            return None
        try:
            config = footprint.parse_config(config_file.read_text())
            if "storage" not in config and (self.path / ".dvc").is_dir():
                return "s3"
            return footprint.storage_kind(config) if "storage" in config else None
        except ValueError as exc:
            raise DatasetError(str(exc)) from None

    def _require_storage(self) -> str:
        storage = self.storage()
        if storage is None:
            raise DatasetError("no storage is chosen yet: run 'cairnml dataset remote add <url>' first")
        return storage

    def _require_remote(self) -> str:
        """The dataset is connected: it has an origin and its storage is chosen. Only ``remote add`` does this, so
        add, commit and push wait for it. Returns the storage."""
        storage = self._require_storage()
        if not self.git.remote_url():
            raise DatasetError("no remote is configured: run 'cairnml dataset remote add <url>' first")
        return storage

    # init

    def init(self, adapter: Optional[str] = None, registry: Optional[str] = None) -> None:
        """Set up a dataset in a folder of this machine, with no remote: a git repository (created if the folder is not
        one) and the format or adapter that reads ``data/``. Nothing is sent anywhere and no storage is chosen; that is
        what :meth:`remote_add` does. ``adapter="local"`` takes ``adapter.py`` at the top of the repository, which needs no
        ``registry``.
        """
        if adapter == footprint.LOCAL_ADAPTER and registry:
            raise DatasetError(
                f"adapter {footprint.LOCAL_ADAPTER} reads {footprint.ADAPTER_FILE} in this repository, so a registry does "
                f"not apply to it: leave out --registry"
            )
        if (self.path / ".dvc").exists() or (self.path / footprint.CONFIG_FILE).exists():
            raise DatasetError("this repository is already set up for datasets")
        self.path.mkdir(parents=True, exist_ok=True)
        if not self.git.is_repo():
            self.git.run("init", "-q")
            self.git.run("symbolic-ref", "HEAD", f"refs/heads/{DEFAULT_BRANCH}")
        (self.path / DATA_DIR).mkdir(exist_ok=True)

        lines = [
            "# How the files in data/ are read into the standard format. The storage is added by remote add.\n",
        ]
        if adapter:
            lines.append(f"adapter: {adapter}\n")
            if registry:
                lines.append(f"registry: {registry}\n")
        else:
            lines.append("format: native\n")
        (self.path / footprint.CONFIG_FILE).write_text("".join(lines))
        self._ignore(".gitignore")
        self._write_tooling()
        self.git.add([footprint.CONFIG_FILE, ".cairnml", ".github", ".gitignore"])

    def remote_add(
        self,
        url: str,
        lfs: bool = False,
        *,
        credential: Optional[str] = None,
        storage_url: Optional[str] = None,
        register: Callable[[str, Optional[str]], dict] = register_dataset,
        check_access: Optional[Callable[[str, str], Optional[str]]] = None,
    ) -> str:
        """Make the GitHub repository ``url`` the origin of this dataset, choose its storage, and register it with the
        server, so that its owner can push to it. Returns where the files are stored.

        Then the repository is checked for reachability with the login of the person signed in (a read token from the
        server). When it cannot be reached, nothing fails: the warning is in ``self.warnings``, with the advice to add
        credentials for the dataset, and to install the organisation's GitHub App on the repository.

        The storage is DVC in the server's dataset bucket by default, or the GitHub LFS of the repository with
        ``lfs=True``. It is written to ``dataset.yaml`` and cannot be changed afterwards. ``storage_url`` replaces the
        server's bucket for DVC (for tests and private setups). The server refusing the registration stops this before
        anything is changed here.

        ``credential`` is your own credential, or the company's, that reads the repository (see credentials.list_credentials).
        Without one the repository is taken as public: a private one then cannot be read until you assign a credential
        (``cairnml repository assign``), and the warning in ``self.warnings`` says so.
        """
        self._require_setup()
        if self.storage() is not None:
            raise DatasetError(f"this dataset already has its storage ({self.storage()}): remote add runs once")
        if self.git.remote_url():
            raise DatasetError("the repository already has an origin: remote add runs once")
        if lfs and storage_url is not None:
            raise DatasetError(
                "storage_url applies to s3 storage only: an lfs dataset keeps its files in the GitHub LFS"
            )
        if lfs and not self.git.lfs_available():
            raise DatasetError("git lfs is not installed: install it from https://git-lfs.com and run remote add again")
        address = parse(url)
        storage = "lfs" if lfs else "s3"
        keys = None
        if storage == "s3" and storage_url is None:
            if address is None:
                raise DatasetError(f"cannot read the repository address from {url}")
        register(url, credential)
        if storage == "s3" and storage_url is None:
            keys = self._keys(repository=address.owner_and_name, address=url, level="read_write")

        self.git.run("remote", "add", "origin", url)
        if lfs:
            self.git.lfs("install", "--local")
            self._write_attributes()
            where = f"the GitHub LFS of {address.path if address else url}"
            added = [footprint.ATTRIBUTES_FILE]
        else:
            endpoint = region = None
            if keys is not None:
                storage_url, endpoint, region = f"s3://{keys.prefix}", keys.endpoint, keys.region
            self.dvc.init()
            self.dvc.config("core.analytics", "false", local=False)
            self.dvc.set_remote(storage_url, endpoint=endpoint, region=region)
            where = storage_url
            added = [".dvc", ".dvcignore"]
            self._ignore(".dvcignore")
        with (self.path / footprint.CONFIG_FILE).open("a") as config:
            config.write(f"storage: {storage}\n")
        self.git.add([footprint.CONFIG_FILE, *added])
        self.warnings = self._access_warnings(url, credential, check_access)
        return where

    @staticmethod
    def _access_warnings(
        url: str, credential: Optional[str], check_access: Optional[Callable[[str, str], Optional[str]]]
    ) -> List[str]:
        """What the person must do about access, as warnings: nothing fails, the set-up is kept. Without a credential the
        dataset is public, unless the repository is private, which the credential is for. With one, the repository must be
        reachable with the person's login."""
        if not credential:
            return [
                f"no credential was given for {url}. If the repository is not public, it cannot be read until you assign a "
                "credential to it: cairnml repository assign <repository> <credential>, or in the web app under "
                "Repositories and Datasets. List the credentials you can use with cairnml credential list."
            ]
        try:
            (check_access or fetch_person_git_token)(url, "read")
        except DatasetError as exc:
            return [
                f"{url} is not reachable with the credential {credential}: {exc}. Check that the credential can read the "
                "repository (a GitHub App must be installed on it), or choose another one with cairnml repository assign."
            ]
        return []

    def _ignore(self, name: str) -> None:
        """Add the IGNORED patterns to an ignore file of the repository, keeping its other lines."""
        target = self.path / name
        existing = target.read_text() if target.is_file() else ""
        missing = [pattern for pattern in IGNORED if pattern not in existing.splitlines()]
        if missing:
            separator = "" if not existing or existing.endswith("\n") else "\n"
            target.write_text(existing + separator + "".join(pattern + "\n" for pattern in missing))

    def _write_attributes(self) -> None:
        """Keep every file of data/ in LFS: the pattern is added to .gitattributes, which is tracked."""
        target = self.path / footprint.ATTRIBUTES_FILE
        existing = target.read_text() if target.is_file() else ""
        if footprint.LFS_PATTERN not in existing.splitlines():
            target.write_text(
                existing + ("" if not existing or existing.endswith("\n") else "\n") + footprint.LFS_PATTERN + "\n"
            )

    def _write_tooling(self) -> None:
        """The footprint script and the workflow that runs it, kept at this tool's version."""
        (self.path / ".cairnml").mkdir(exist_ok=True)
        shutil.copyfile(footprint.__file__, self.path / footprint.VERIFY_SCRIPT)
        workflow = self.path / WORKFLOW_FILE
        workflow.parent.mkdir(parents=True, exist_ok=True)
        workflow.write_text(WORKFLOW)

    # status

    def status(self) -> Dict[str, object]:
        """The branch, and the data changes in three groups, like git: not added, added, and untracked."""
        self._require_setup()
        dvc = self._changes()

        def files(group: Dict[str, List[str]]) -> Dict[str, List[str]]:
            return {
                kind: [p for p in group.get(kind, []) if not p.endswith("/")]
                for kind in ("added", "modified", "deleted")
            }

        ours = (DVC_FILE, ".gitignore", footprint.CONFIG_FILE, footprint.LOCK_FILE)
        other = [
            path
            for _i, _w, path in self.git.porcelain()
            if path not in ours and not path.startswith((".dvc", ".cairnml", ".github"))
        ]
        return {
            "branch": self.git.branch(),
            "commit": self.git.head(),
            "untracked": [p for p in dvc.get("untracked", []) if p.startswith(f"{DATA_DIR}/")],
            "not_added": files(dvc.get("uncommitted", {})),
            "added": files(dvc.get("committed", {})),
            "other": [p for p in other if not p.startswith(f"{DATA_DIR}/")],
        }

    def _changes(self) -> Dict[str, Any]:
        """The state of ``data/``, in the shape of the DVC status: from DVC for s3, from git for lfs."""
        if self.storage() == "s3":
            return self.dvc.status()
        changes: Dict[str, Any] = {"untracked": [], "uncommitted": {}, "committed": {}}
        kinds = {"A": "added", "C": "added", "M": "modified", "R": "modified", "D": "deleted"}
        for group in ("uncommitted", "committed"):
            changes[group] = {kind: [] for kind in ("added", "modified", "deleted")}
        for index, worktree, path in self.git.porcelain():
            if not path.startswith(DATA_DIR + "/"):
                continue
            if index == "?":
                changes["untracked"].append(path)
                continue
            for column, group in ((index, "committed"), (worktree, "uncommitted")):
                if column in kinds:
                    changes[group][kinds[column]].append(path)
        return changes

    # add / check / commit

    def add(self) -> Dict[str, object]:
        """Record the current state of ``data/``: new and changed files are included, deleted files are removed."""
        self._require_setup()
        if not (self.path / DATA_DIR).is_dir():
            raise DatasetError(f"there is no {DATA_DIR}/ folder: copy your files into {DATA_DIR}/ first")
        if self._require_remote() == "lfs":
            self._add_lfs()
        else:
            self.dvc.add(DATA_DIR)
            self.git.add([DVC_FILE, ".gitignore"])
        return self.status()

    def _add_lfs(self) -> None:
        """Stage ``data/`` through the LFS filter. Refused unless every file is stored as an LFS pointer."""
        if not self.git.ok("config", "--get", "filter.lfs.clean"):
            raise DatasetError("git lfs is not set up in this repository: run 'git lfs install --local' and add again")
        self.git.run("add", "-A", "--", DATA_DIR)
        sizes = self.git.staged_sizes(DATA_DIR)
        raw = sorted(path for path, size in sizes.items() if size >= footprint.POINTER_MAX_BYTES)
        if raw:
            raise DatasetError(
                "these files would be stored in git, not in LFS: "
                + ", ".join(raw[:5])
                + ("" if len(raw) <= 5 else f" and {len(raw) - 5} more")
                + ". Run 'git rm -r --cached data', check that 'git lfs install --local' was run, then add again"
            )

    def check(self) -> Dict[str, Any]:
        """Read ``data/`` in the declared format, validate it, and write the footprint.

        The data must be added first, so ``data.dvc`` describes what is in ``data/``. The footprint, the script that
        verifies it and the workflow are staged, ready to be committed.
        """
        self._require_setup()
        storage = self._require_storage()
        dvc = self._changes()
        pending = [p for p in dvc.get("untracked", []) if p.startswith(f"{DATA_DIR}/")]
        pending += [p for kind in ("added", "modified", "deleted") for p in dvc.get("uncommitted", {}).get(kind, [])]
        if pending:
            raise DatasetError("data/ has changes that are not added; run 'cairnml dataset add' first")
        dvc_file = self.path / DVC_FILE
        config_file = self.path / footprint.CONFIG_FILE
        if storage == "s3" and not dvc_file.exists():
            raise DatasetError(f"{DVC_FILE} is missing; run 'cairnml dataset add' first")
        if not config_file.exists():
            raise DatasetError(
                f"{footprint.CONFIG_FILE} is missing; say how data/ is read ('format: native' or 'adapter: <name>')"
            )
        try:
            config = footprint.parse_config(config_file.read_text())
            dvc_info = footprint.parse_dvc_file(dvc_file.read_text()) if storage == "s3" else None
        except ValueError as exc:
            raise DatasetError(str(exc)) from None

        result = run_check(self.path / DATA_DIR, config, self._cache)
        lfs = footprint.lfs_record(str(self.path)) if storage == "lfs" else None
        lock = footprint.build_lock(
            dvc_info, result["format"], result["samples"], result["modalities"], result["labels"], __version__, lfs=lfs
        )
        (self.path / footprint.LOCK_FILE).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
        manifest = {
            "schema_version": 1,
            "modalities": result["modalities"],
            "labels": result["labels"],
            "samples": result["samples"],
            "splits": result["splits"],
        }
        (self.path / footprint.MANIFEST_FILE).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        self._write_tooling()
        added = [footprint.LOCK_FILE, footprint.MANIFEST_FILE, footprint.CONFIG_FILE, ".cairnml", ".github"]
        if storage == "lfs":
            added.append(footprint.ATTRIBUTES_FILE)
        if result["format"]["kind"] == "local":
            added.append(footprint.ADAPTER_FILE)  # the lock records its hash: the commit must hold this exact file
        self.git.add(added)
        return lock

    def commit(self, message: str) -> str:
        """Check the data, then commit it with its footprint."""
        self._require_setup()
        self._require_remote()
        self.check()
        if not self.git.has_staged():
            raise DatasetError("nothing to commit: run add first")
        return self.git.commit(message)

    # push

    def problems(self) -> List[str]:
        """What stops this repository from being published, as sentences. Empty when the footprint holds."""
        files = footprint.read_files(str(self.path))
        lfs = None
        if footprint.uses_lfs(files):
            try:
                lfs = footprint.lfs_record(str(self.path))
            except ValueError as exc:
                return [str(exc)]
        problems = footprint.verify_files(files, self.git.tracked_sizes(), lfs)
        dirty = self.git.run(
            "status", "--porcelain", "--", DVC_FILE, footprint.CONFIG_FILE, footprint.LOCK_FILE, footprint.ADAPTER_FILE
        )
        if dirty:
            problems.append(
                "data.dvc, dataset.yaml, dataset.lock.json or adapter.py has uncommitted changes; run 'cairnml dataset commit'"
            )
        changes = self._changes()
        if lfs is not None and (changes["untracked"] or any(changes["uncommitted"].values())):
            problems.append("data/ has changes that are not committed; run 'cairnml dataset commit'")
        return problems

    def push(self) -> Dict[str, Optional[str]]:
        """Upload the files, then publish the commit. A commit is never published before its files.

        The default branch of a dataset repository takes pull requests only, so a commit made there goes to a branch
        ``incoming/<commit>`` and a pull request is opened if the GitHub command line is installed. The first push to
        an empty repository goes straight to its first branch.
        """
        self._require_setup()
        storage = self._require_remote()
        head = self.git.head()
        if not head:
            raise DatasetError("nothing to push: commit first")
        problems = self.problems()
        if problems:
            raise DatasetError("this dataset does not pass its footprint check:\n  - " + "\n  - ".join(problems))
        pusher = self._push_git()
        if storage == "lfs":
            pusher.lfs("push", "origin", head, transfer=True)
        else:
            self._apply_keys()
            self.dvc.push()

        branch = self.git.branch()
        heads = pusher.remote_heads()
        default = pusher.default_branch() if heads else branch
        if heads and branch == default:
            target = f"incoming/{head[:10]}"
            pusher.push_to(target)
            return {"commit": head, "branch": target, **self._open_pull_request(target, default)}
        pusher.push_to(branch)
        return {"commit": head, "branch": branch, "pull_request": None, "problem": None, "auto_merge": None}

    def _push_git(self) -> Git:
        """The git that publishes the commit and its LFS objects to origin. The token is the server's, at read_write, for
        this repository only, on any host: the server gives it for the level the person holds on the dataset, and refuses
        otherwise. The person's own git login is never used."""
        token = git_token(self.git.remote_url() or "", "read_write")
        return Git(
            self.path,
            token=token.token if token else None,
            username=token.username if token else None,
        )

    def _open_pull_request(self, branch: str, base: str) -> Dict[str, Any]:
        """Open a pull request and ask for auto-merge, through the GitHub command line.

        Returns ``pull_request`` (its URL, or None), ``auto_merge`` (whether it was switched on, or None when there
        is no pull request) and ``problem`` (why a step did not work, in the tool's own words, or None).
        """
        none = {"pull_request": None, "auto_merge": None}
        if shutil.which("gh") is None:
            return {**none, "problem": "the GitHub command line (gh) is not installed"}
        env = self._gh_env()
        try:
            made = process.run(
                ["gh", "pr", "create", "--base", base, "--head", branch, "--fill"], cwd=str(self.path), env=env
            )
            if made.returncode != 0:
                return {**none, "problem": (made.stderr or made.stdout).strip() or "gh pr create failed"}
            url = (made.stdout.strip().splitlines() or [None])[-1]
            merge = process.run(["gh", "pr", "merge", "--auto", "--merge", branch], cwd=str(self.path), env=env)
        except process.CommandTimeout as exc:
            return {**none, "problem": str(exc)}
        if merge.returncode != 0:
            return {
                "pull_request": url,
                "auto_merge": False,
                "problem": (merge.stderr or merge.stdout).strip() or "gh pr merge failed",
            }
        return {"pull_request": url, "auto_merge": True, "problem": None}

    def _origin(self) -> Optional[RepoAddress]:
        """The address of origin, on whatever host it is."""
        return parse(self.git.remote_url() or "")

    def _gh_env(self) -> Optional[Dict[str, str]]:
        """The environment for a gh command about origin: the host of origin, since gh would use its default host."""
        origin = self._origin()
        return {**os.environ, "GH_HOST": origin.host} if origin else None

    def compare_url(self, branch: str) -> Optional[str]:
        origin = self._origin()
        if origin is None:
            return None
        try:
            default = self._reader(origin).default_branch()
        except DatasetError:  # the server refused a token: the usual name stands in, as when origin cannot be read
            default = "main"
        return f"{origin.url}/compare/{default}...{branch}?expand=1"

    # doctor

    def doctor(self, list_datasets: Optional[Callable[[], List[Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
        """Check what publishing needs, one entry per check: the set-up here and the GitHub settings that the footprint
        check relies on. ``ok`` is True, False (a problem, with what to do) or None (nothing to check yet).

        ``list_datasets`` answers the server's repository list (see credentials.fetch_repository_list); the App check uses it.
        It reads the settings only; it does not change them.
        """
        checks: List[Dict[str, Any]] = []

        def check(name: str, ok: Optional[bool], message: str) -> None:
            checks.append({"check": name, "ok": ok, "message": message})

        if not self.git.is_repo():
            check("repository", False, "not a git repository: run cairnml dataset init")
            return checks
        origin = self._origin()
        if origin is None:
            check("origin", False, "no GitHub origin: run cairnml dataset remote add <url>")
            return checks
        repo, host = origin.path, origin.host
        check("origin", True, f"origin is {repo} on {host}")
        ok, message = self._app_installed(origin, list_datasets or fetch_repository_list)
        check("App installed", ok, message)

        storage = self.storage()
        setup = storage is not None and ((self.path / ".dvc").is_dir() or storage == "lfs")
        if setup:
            check("set-up", True, "dataset storage and dataset.yaml are in place")
        elif (self.path / footprint.CONFIG_FILE).is_file():
            check("set-up", False, "no storage is chosen yet: run cairnml dataset remote add <url>")
        else:
            check("set-up", False, "run: cairnml dataset init")
        if setup and self.storage() == "lfs":
            lfs = self.git.lfs_available()
            check(
                "git lfs",
                lfs,
                "git lfs is installed" if lfs else "git lfs is not installed: install it from https://git-lfs.com",
            )
        workflow = self.path / WORKFLOW_FILE
        current = workflow.is_file() and workflow.read_text() == WORKFLOW
        check(
            "workflow",
            current,
            f"{WORKFLOW_FILE} is in place"
            if current
            else "missing or out of date: run cairnml dataset check, then commit the change",
        )
        script = self.path / footprint.VERIFY_SCRIPT
        current = script.is_file() and script.read_bytes() == Path(footprint.__file__).read_bytes()
        check(
            "verify script",
            current,
            f"{footprint.VERIFY_SCRIPT} matches this version"
            if current
            else "missing or from another version: run cairnml dataset check, then commit the change",
        )

        try:
            reader = self._reader(origin)
        except DatasetError as exc:
            check("default branch", False, f"cannot read origin: {exc}")
            return checks
        heads, unreadable = reader.remote_heads_or_error()
        if unreadable:
            check(
                "default branch",
                False,
                f"cannot read origin: {unreadable}. Next: assign a credential that can read it to the repository "
                f"(cairnml repository assign {origin.url} <credential>), then run doctor again",
            )
            return checks
        if not heads:
            check(
                "default branch",
                None,
                "the repository is empty: the first push creates its default branch, "
                "protect it after that and run doctor again",
            )
            return checks
        default = reader.default_branch()
        if shutil.which("gh") is None:
            check(
                "GitHub command line",
                False,
                "gh is not installed: push prints the link to open the pull request "
                "instead. Install it from https://cli.github.com to let push open it and switch on auto-merge",
            )
            check(
                "branch protection",
                None,
                f"cannot be read without gh: check {default} at {origin.url}/settings/branches",
            )
            return checks
        check("GitHub command line", True, "gh is installed")
        try:
            login = process.run(["gh", "auth", "status", "--hostname", host], cwd=str(self.path))
        except process.CommandTimeout as exc:
            check("GitHub login", None, str(exc))
            return checks
        if login.returncode != 0:
            check("GitHub login", False, f"gh is not logged in to {host}: run gh auth login --hostname {host}")
            return checks
        check("GitHub login", True, f"gh is logged in to {host}")

        settings, why = self._gh_api(host, f"repos/{repo}")
        if settings is None:
            check("auto-merge", None, f"could not read the repository settings: {why}")
        elif settings.get("allow_auto_merge"):
            check("auto-merge", True, "auto-merge is allowed, so push can switch it on")
        else:
            check(
                "auto-merge",
                False,
                f"auto-merge is off: switch on 'Allow auto-merge' at {origin.url}/settings",
            )

        protection, why = self._gh_api(host, f"repos/{repo}/branches/{default}/protection")
        if protection is None and "Branch not protected" in why:
            check(
                "branch protection",
                False,
                f"{default} is not protected. At {origin.url}/settings/"
                f"branches require pull requests, block force pushes and deletions. "
                "cairnml dataset create sets this up (it needs administration rights)",
            )
        elif protection is None:
            check("branch protection", None, f"could not read the protection of {default}: {why}")
        else:
            problems = protection_problems(protection)
            if problems:
                check(
                    "branch protection",
                    False,
                    f"{default}: " + "; ".join(problems) + f" (see {origin.url}/settings/branches)",
                )
            else:
                check(
                    "branch protection", True, f"{default} requires pull requests and blocks force pushes and deletions"
                )
        return checks

    def _app_installed(
        self, origin: RepoAddress, list_repositories: Callable[[], List[Dict[str, Any]]]
    ) -> Tuple[Optional[bool], str]:
        """Whether the server lists the repository as a dataset you can read (repositories.get_all): how you read it is not
        "not readable". The repository is matched by host and path: the same path on another host is another repository.
        The server's records are read, not changed."""
        repo = origin.path
        try:
            rows = list_repositories()
        except DatasetError:
            return None, "the server is not reachable or not logged in; nothing checked"
        found = [
            item
            for item in rows
            if "dataset" in (item.get("roles") or [])
            and RepoAddress(host=str(item.get("host", "")).lower(), path=str(item.get("path", ""))).key == origin.key
        ]
        if not found:
            return False, (
                f"the server does not list {repo} on {origin.host} as a dataset: list it with cairnml repository add, "
                "or in the web app under Repositories and Datasets"
            )
        access = found[0].get("access") or {}
        if access.get("state") in ("unreachable",):
            return False, f"the server lists {repo} but cannot read it: {access.get('message') or 'no access'}"
        return True, f"the server lists {repo} as a dataset you can read"

    def _reader(self, origin: RepoAddress) -> Git:
        """A git that reads origin with the token the server issues for it (none when it needs none or the person is not
        signed in), never with the person's own login. Raises DatasetError with the server's reason when it refuses."""
        token = git_token(origin.url, "read")
        return Git(
            self.path,
            token=token.token if token else None,
            username=token.username if token else None,
        )

    def _gh_api(self, host: str, path: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """The JSON answer of one GitHub API call through gh, on ``host`` (gh does not take the host from the working
        folder), or None and why it failed."""
        try:
            result = process.run(["gh", "api", "--hostname", host, path], cwd=str(self.path))
        except process.CommandTimeout as exc:
            return None, str(exc)
        if result.returncode != 0:
            return None, (result.stderr or result.stdout).strip() or f"gh api {path} failed"
        return json.loads(result.stdout or "{}"), ""

    # protect

    def protect(self) -> Dict[str, Any]:
        """Protect the default branch of a new repository, through gh. Needs administration rights on the repository.

        Pull requests are required, force pushes and deletions are blocked, and no status check is required.
        Returns ``ok`` and ``problem`` (why the protection was not set, or None). It never raises: create reports
        the problem and carries on.
        """
        origin = self._origin()
        if origin is None:
            return {"ok": False, "problem": "origin is not a GitHub repository, so there is no branch to protect"}
        name = origin.path
        if shutil.which("gh") is None:
            return {"ok": False, "problem": "the GitHub command line (gh) is not installed"}
        try:
            made = process.run(
                [
                    "gh",
                    "api",
                    "--hostname",
                    origin.host,
                    "-X",
                    "PUT",
                    f"repos/{name}/branches/{DEFAULT_BRANCH}/protection",
                    "--input",
                    "-",
                ],
                cwd=str(self.path),
                stdin=json.dumps(protection_body()),
            )
        except process.CommandTimeout as exc:
            return {"ok": False, "problem": str(exc)}
        if made.returncode != 0:
            text = (made.stderr or made.stdout).strip() or "gh api failed"
            if "403" in text:
                text = (
                    f"needs administration rights on {name} (the Administration permission for a token, or the "
                    f"admin role for a login); gh said: {text}"
                )
            return {"ok": False, "problem": text}
        return {"ok": True, "problem": None}

    def _apply_keys(self) -> None:
        url = self.dvc.remote_url()
        if url and url.startswith("s3://"):
            origin = self.git.remote_url() or ""
            address = parse(origin)
            if address is None:
                raise DatasetError(f"cannot read the repository address from {origin}")
            keys = self._keys(repository=address.owner_and_name, address=origin, level="read_write")
            self.dvc.set_credentials(keys.access_key, keys.secret_key, keys.session_token)

    def _require_setup(self) -> None:
        if not ((self.path / ".dvc").is_dir() or (self.path / footprint.CONFIG_FILE).is_file()):
            raise DatasetError("this repository is not set up for datasets: run init first")

    # create

    @staticmethod
    def create(
        path: Union[str, Path],
        name: str,
        source: Union[str, Path],
        *,
        private: bool = True,
        storage: str = "s3",
        adapter: Optional[str] = None,
        registry: Optional[str] = None,
        create_remote: Callable[[str, bool], str] = create_repository,
        protect: bool = True,
        credential: Optional[str] = None,
        register: Callable[[str, Optional[str]], dict] = register_dataset,
        check_access: Optional[Callable[[str, str], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        """Create the GitHub repository, then set it up as init and remote add do, copy the files of ``source`` into
        ``data/``, check, commit and push. The one call a new dataset needs; the steps are the same as the separate
        commands, which is what to use for a repository that already exists.

        ``create_remote`` makes the repository and returns its address for git. After the first push the default branch
        is protected (see :meth:`protect`), unless ``protect`` is False; a failure there is reported in ``protection`` and
        does not undo the create.
        """
        if storage not in footprint.STORAGES:
            raise DatasetError(f"storage must be s3 or lfs, not {storage!r}")
        source_dir, target = Path(source), Path(path)
        if not source_dir.is_dir():
            raise DatasetError(f"{source} is not a folder: give the folder that holds the dataset files")
        if target.exists() and any(target.iterdir()):
            raise DatasetError(f"{target} exists and is not empty: choose another --path")
        local = adapter == footprint.LOCAL_ADAPTER
        if local and not (source_dir / footprint.ADAPTER_FILE).is_file():
            raise DatasetError(
                f"{source} has no {footprint.ADAPTER_FILE}: with adapter: {footprint.LOCAL_ADAPTER} the adapter is that file, "
                f"which goes to the top of the repository and not into data/"
            )
        url = create_remote(name, private)
        repo = DatasetRepo(target)
        existed = target.exists()
        try:
            repo.init(adapter=adapter, registry=registry)
            where = repo.remote_add(
                url, lfs=storage == "lfs", credential=credential, register=register, check_access=check_access
            )
        except DatasetError as exc:
            if not existed:
                shutil.rmtree(target, ignore_errors=True)  # the folder this create made: nothing is left behind
            raise DatasetError(
                f"{url} was created on GitHub, but the set-up stopped before anything was pushed: {exc}"
            ) from None

        def skip_top_adapter(folder, names):
            # the adapter is taken out of the top folder only: a file of the same name below it is data
            return [footprint.ADAPTER_FILE] if Path(folder) == source_dir else []

        if local:
            shutil.copyfile(source_dir / footprint.ADAPTER_FILE, target / footprint.ADAPTER_FILE)
        shutil.copytree(source_dir, target / DATA_DIR, dirs_exist_ok=True, ignore=skip_top_adapter if local else None)
        repo.add()
        commit = repo.commit("Add dataset")
        pushed = repo.push()
        protection = repo.protect() if protect else None
        return {
            "url": url,
            "storage": storage,
            "where": where,
            "commit": commit,
            "branch": pushed["branch"],
            "protection": protection,
            "warnings": repo.warnings,
        }
