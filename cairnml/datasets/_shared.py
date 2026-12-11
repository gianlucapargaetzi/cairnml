"""What local and external datasets both need: git access, the repository mirror, and the record on the task."""

import os
import re
from typing import Dict, Optional

from .address import parse
from .cache import DatasetCache
from .credentials import GitToken, NoLoginError, fetch_git_token, fetch_person_git_token, running_as_job
from .errors import DatasetError
from .gitutil import Git

SECTION = "Datasets"


def git_token(repo: str, level: str = "read") -> Optional[GitToken]:
    """A Git token for a dataset repository on any host, with the user name the server names for it. A job gets a
    read-only one for its task. A person's machine gets one at ``level`` (``read`` or ``read_write``) that the server issues
    for the credential assigned to the repository, at the level the person holds on the dataset; the server answers no token
    for a public repository. ``repo`` is the repository URL.

    There is no other source: the person's own git login is never taken as a stand-in. Without a CairnML login a ``read``
    goes on with no token (a public repository can still be read; a private one fails); a ``read_write`` raises. A refusal
    by the server raises with its reason."""
    if running_as_job():
        return fetch_git_token(repo, os.environ.get("CAIRNML_TASK_ID", ""))
    if parse(repo) is None:
        return None  # not an address of a hosted repository (a local folder, a file:// remote): no credential applies
    try:
        return fetch_person_git_token(repo, level)
    except NoLoginError:
        if level == "read":
            return None
        raise


def mirror(cache: DatasetCache, repo: str, token: Optional[GitToken]) -> Git:
    """The bare copy of a repository kept in the cache (metadata only). Without a token the person's own git login is not
    used: the repository is read anonymously."""
    directory = cache.repo_dir(repo)
    secret, username = (token.token, token.username) if token else (None, None)
    if directory.exists():
        return Git(directory, token=secret, username=username, bare=True, own_login=False)
    return Git.clone_bare(repo, directory, token=secret, username=username, own_login=False)


def resolve_commit(git: Git, repo: str, commit: str) -> str:
    """The full sha of a commit, branch or tag, fetching once if it is not known yet."""
    if not git.has_commit(commit):
        git.fetch_all()
    if not git.has_commit(commit):
        raise DatasetError(f"commit {commit} is not on {repo}: push it first")
    return git.resolve(commit)


def default_alias(repo_or_name: str) -> str:
    return re.sub(r"\.git$", "", repo_or_name.rstrip("/")).rsplit("/", 1)[-1]


def record(alias: str, values: Dict[str, str]) -> None:
    """Write the dataset onto the current task, if there is one."""
    from .. import Task

    task = Task.current_task()
    if task is None:
        return
    # set_parameters replaces the whole parameter set; set_parameter adds one.
    for key, value in values.items():
        task.set_parameter(f"{SECTION}/{alias}/{key}", value)
