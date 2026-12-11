"""Keys and tokens the server hands out for datasets, so no one copies an access key to a machine."""

import os
from dataclasses import dataclass, field
import re
from typing import NamedTuple, Optional

from .errors import DatasetError
from ..backend_api.services import datachunks, devices, git_credentials, repositories, user_access
from ..backend_api.session.defs import MissingConfigError
from ..backend_api.session.session import NotSignedInError
from ..backend_config.errors import ConfigurationError


@dataclass
class StorageKeys:
    endpoint: str
    region: str
    bucket: str
    prefix: str
    """ the bucket path of the dataset, bucket name first (dataset/<company>/@<host>/<owner>/<name>): the remote is s3:// + this """
    access_key: str
    secret_key: str = field(repr=False)
    session_token: str = field(repr=False)
    expires_at: str


class GitToken(NamedTuple):
    """A Git token the server issued, with the user name it names for it (None when it names none)."""

    token: str
    username: Optional[str] = None


class NoLoginError(DatasetError):
    """The person is not signed in to CairnML (or this machine is not set up to sign in), so the server cannot be asked."""


def _git_token_of(data: Optional[dict]) -> Optional[GitToken]:
    """The token and user name of a server answer; None when the answer holds no token (a repository that needs none)."""
    data = data or {}
    return GitToken(data["token"], data.get("username") or None) if data.get("token") else None


def _reason(result) -> str:
    """Why the server refused: its message, without the "Validation error (...)" wrapper."""
    message = (result.meta.result_msg or "").strip()
    wrapped = re.fullmatch(r"Validation error \((.*)\)", message, re.S)
    return wrapped.group(1) if wrapped else message


def _session(session=None):
    if session is not None:
        return session
    from .. import Task

    return Task._get_default_session()


def fetch_storage_keys(
    repository: Optional[str], level: str, session=None, address: Optional[str] = None
) -> StorageKeys:
    """Short-lived keys for one dataset's prefix in the bucket, at ``level`` (``read`` or ``read_write``). They work
    for DVC on that prefix only, and expire on their own. ``address`` is the full address of the dataset repository, on
    any host and in any spelling (the prefix of the keys has its host in it); ``repository`` is its ``owner/name``, which
    the server uses only when it gets no address."""
    request = datachunks.DatasetCredentialsRequest(level=level, repository=repository or None, address=address or None)
    result = _session(session).send(request)
    if not result.ok():
        raise DatasetError(f"the server refused the storage keys for datasets: {_reason(result)}")
    data = result.response_data or {}
    try:
        return StorageKeys(**{name: data[name] for name in StorageKeys.__dataclass_fields__})
    except KeyError as exc:
        raise DatasetError(f"the server's answer for the storage keys is missing {exc}") from None


def running_as_job() -> bool:
    """True inside a job started by an agent, where git access comes from the server, not from the user."""
    return bool(os.environ.get("CAIRNML_JOB_TOKEN") or os.environ.get("CAIRNML_JOB_TOKEN_FILE"))


def fetch_git_token(repository: str, task_id: str, session=None) -> Optional[GitToken]:
    """A read-only Git token (with its user name) for one dataset repository, for a job. None when this is not a job, or
    when the repository needs no token."""
    if not running_as_job():
        return None
    result = _session(session).send(devices.GitTokenRequest(task=task_id, repository=repository))
    if not result.ok():
        raise DatasetError(f"the server refused a token for {repository}: {_reason(result)}")
    return _git_token_of(result.response_data)


LOGIN_HINT_FOR_TOKENS = (
    "datasets need a CairnML login, because the server issues the Git tokens of a dataset to the person signed in"
)
LOGIN_HINT_FOR_LIST = "datasets need a CairnML login"


def _not_signed_in(exc: Exception) -> bool:
    """True when the failure means the person is not signed in, or the machine is not set up to sign in. A connection
    error or a bug in the transport is not one of them."""
    return isinstance(exc, (NotSignedInError, MissingConfigError, ConfigurationError))


def _could_not_ask(exc: Exception, what: str, login_hint: str) -> str:
    """The message for a request that failed. The login hint is added only when the person is not signed in."""
    message = f"the server could not be asked{what} ({exc})"
    return f"{message}: {login_hint}" if _not_signed_in(exc) else message


def _person_request(session, request):
    """A generated request made for a person, with the login. Without a login the reason is said in the error."""
    try:
        return _session(session).send(request)
    except Exception as exc:
        error = NoLoginError if _not_signed_in(exc) else DatasetError
        raise error(_could_not_ask(exc, "", LOGIN_HINT_FOR_TOKENS)) from exc


def fetch_person_git_token(repository: str, level: str, session=None) -> Optional[GitToken]:
    """A token (with its user name) for one repository, for a person's machine, at ``level`` (``read`` or ``read_write``),
    from the server (repositories.git_token), on any host. The server gives read to anyone who sees the repository and
    write to its owner. None for a repository the host clones without a credential. ``repository`` is the repository URL.
    Raises NoLoginError when the person is not signed in, and DatasetError with the server's reason when it refuses."""
    result = _person_request(session, repositories.GitTokenRequest(level=level, ref=repository))
    if not result.ok():
        raise DatasetError(f"the server refused a token for {repository}: {_reason(result)}")
    return _git_token_of(result.response_data)


def _row(result, what: str) -> dict:
    if not result.ok():
        raise DatasetError(f"the server refused {what}: {_reason(result)}")
    return (result.response_data or {}).get("repository") or {}


def add_repository(
    url: str,
    role: str = "dataset",
    credential: Optional[str] = None,
    none_needed: bool = False,
    shared: bool = False,
    project: Optional[str] = None,
    session=None,
) -> dict:
    """Lists a repository (repositories.add) as code, a dataset or a registry. Your entry is non-shared: only you and the
    projects it is listed in see it. ``shared`` (the admin only) makes it visible to everyone. With ``credential`` (one of
    yours, or the company's) or ``none_needed`` your assignment is set too. Returns the repository as the server lists it."""
    request = repositories.AddRequest(
        url=url,
        role=role,
        credential=credential or None,
        none_needed=none_needed or None,
        shared=shared or None,
        project=project or None,
    )
    return _row(_person_request(session, request), f"to list {url}")


def register_dataset(url: str, credential: Optional[str] = None, session=None) -> dict:
    """Lists a GitHub repository as a dataset of the person signed in, with their credential when given."""
    return add_repository(url, "dataset", credential, session=session)


def assign_credential(
    repository: str, credential: Optional[str] = None, none_needed: bool = False, role: str = "dataset", session=None
) -> dict:
    """Sets your own assignment on a repository (repositories.assign): one of your credentials, or the company's, or
    ``none_needed`` (the host clones it without one). With neither it is cleared. The credential must read the repository.
    On a shared repository only a company credential is accepted. An address nobody has listed is listed first, with ``role``."""
    request = repositories.AssignRequest(
        ref=repository, role=role, credential=credential or None, none_needed=True if none_needed else None
    )
    return _row(_person_request(session, request), f"the credential for {repository}")


def unassign_credential(repository: str, session=None) -> dict:
    """Clears your own assignment on a repository (repositories.unassign)."""
    return _row(
        _person_request(session, repositories.UnassignRequest(ref=repository)),
        f"to clear the credential of {repository}",
    )


def check_repository(repository: str, session=None) -> dict:
    """Looks at a repository again (repositories.check) and returns it with what was found."""
    return _row(_person_request(session, repositories.CheckRequest(ref=repository)), f"to check {repository}")


def delete_repository(repository: str, session=None) -> None:
    """Removes a repository you own, with its assignments and links (repositories.delete)."""
    result = _person_request(session, repositories.DeleteRequest(ref=repository))
    if not result.ok():
        raise DatasetError(f"the server refused to delete {repository}: {_reason(result)}")


def set_repository_shared(
    repository: str, shared: bool, credential: Optional[str] = None, none_needed: bool = False, session=None
) -> dict:
    """Makes a repository shared (the owner or the admin; ownership moves to the admin) or non-shared (the admin). To share, the
    company credential that reads it, or ``none_needed`` for a public repository, is required; the server verifies it first."""
    request = repositories.SetSharedRequest(
        ref=repository, shared=shared, credential=credential or None, none_needed=True if none_needed else None
    )
    return _row(_person_request(session, request), f"to change the sharing of {repository}")


def link_repository(repository: str, project: str, session=None) -> dict:
    """Lists a repository in a project you are a member of (repositories.link)."""
    return _row(
        _person_request(session, repositories.LinkRequest(ref=repository, project=project)),
        f"to list {repository} in the project",
    )


def unlink_repository(repository: str, project: str, session=None) -> dict:
    """Takes a repository out of a project's list (repositories.unlink); the repository and its assignments stay."""
    return _row(
        _person_request(session, repositories.UnlinkRequest(ref=repository, project=project)),
        f"to take {repository} out of the project",
    )


def resolve_dataset(reference: str, task: Optional[str] = None, session=None) -> dict:
    """The repository a reference names on the server: its id, its name, or the address of its repository
    (repositories.find). Empty when the server has none that you may see. A job is known to the server by its token."""
    result = _person_request(session, repositories.FindRequest(ref=reference))
    if not result.ok():
        raise DatasetError(f"the server could not resolve {reference}: {_reason(result)}")
    return (result.response_data or {}).get("repository") or {}


def list_credentials(session=None) -> list:
    """The credentials the person signed in may use for repositories: their own GitHub Apps and tokens, and the company's.
    Each has an id (what ``cairnml repository assign`` takes), its type, name, scope, owner and state. No secret is returned."""
    result = _person_request(session, user_access.GetAllRequest())
    if not result.ok():
        raise DatasetError(f"the server did not list the credentials: {_reason(result)}")
    return (result.response_data or {}).get("credentials") or []


def add_company_token(host: str, username: str, secret: str, path: Optional[str] = None, session=None) -> None:
    """Creates a company Git token credential (git_credentials.set; the admin only): a user name and a secret for ``host``,
    and optionally a ``path`` prefix on it. Host and path only label what the token is for: every user may then assign it to
    their own repositories, and nothing picks it by host. The secret is stored encrypted and never returned."""
    result = _person_request(
        session, git_credentials.SetRequest(host=host, username=username, secret=secret, path=path or None)
    )
    if not result.ok():
        raise DatasetError(f"the server refused to store the Git token for {host}: {_reason(result)}")


def fetch_repository_list(session=None) -> list:
    """The repositories the signed-in user sees (repositories.get_all): code, datasets and registries. Each has its ``roles``, its
    owner, whether it is ``shared``, the projects it is listed in, every ``assignment`` on it (yours are editable, the others'
    read-only) and ``access``: how you read it now. The server answers from its own records. Raises DatasetError when the server
    cannot be asked, for instance when there is no CairnML login."""
    try:
        result = _session(session).send(repositories.GetAllRequest())
        if not result.ok():
            raise DatasetError(f"the server refused the repository list: {_reason(result)}")
        return (result.response_data or {}).get("repositories") or []
    except DatasetError:
        raise
    except Exception as exc:  # no login, no network, a malformed answer: all mean the server cannot answer
        raise DatasetError(_could_not_ask(exc, " for the repository list", LOGIN_HINT_FOR_LIST)) from exc
