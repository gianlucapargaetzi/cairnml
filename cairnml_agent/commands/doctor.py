"""cairnml-agent doctor: check this agent machine's setup and print one line per check.

    cairnml-agent doctor [--file FILE]

The checks run in this order; each failure names the next step:

    config   the configuration file names a server (a warning when it repeats the packaged defaults)
    server   the server answers at that address
    docker   Docker is installed (the docker command is on the PATH)
    daemon   the Docker daemon runs and answers to this user
    github   the server has a company GitHub App that users can assign (a warning when not; a private repository
             needs an assigned credential either way)

A warning prints as "warn" and does not change the exit status. The checks change nothing. The exit status is 0 when
no check fails, 1 otherwise.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple

import requests
from cairnml.idp import enrol as idp_enrol
from pyhocon import ConfigFactory, ConfigTree

from cairnml_agent.commands.config import default_config_file

DOCKER_DOCS = "https://docs.docker.com/engine/install/"
DOCKER_TIMEOUT_SEC = 30


@dataclass
class Check:
    name: str
    ok: Optional[bool]  # None when the check was skipped because an earlier check failed
    message: str
    warning: bool = False  # a passing check that needs the person's attention

    def line(self) -> str:
        status = "skip" if self.ok is None else ("FAIL" if not self.ok else ("warn" if self.warning else "ok"))
        return f"{status:<5}{self.name:<8}{self.message}"


def _fail(name: str, message: str, next_step: str) -> Check:
    return Check(name, False, f"{message} - next: {next_step}")


def read_server(conf: Path) -> Optional[str]:
    if not conf.is_file():
        return None
    try:
        return ConfigFactory.parse_file(str(conf)).get("api.api_server", None) or None
    except Exception:
        return None


def check_config(conf: Path, server: Optional[str]) -> Check:
    if not conf.is_file():
        return _fail("config", f"no configuration file at {conf}", "cairnml-agent init <server address>")
    if not server:
        return _fail("config", f"{conf} names no server", "cairnml-agent init <server address>")
    repeated, differing = _copied_defaults(conf)
    if repeated:
        return Check("config", True, _copy_message(conf, server, repeated, differing), warning=True)
    return Check("config", True, f"{conf} names {server}")


def _leaves(tree: ConfigTree, prefix: str = "") -> dict:
    out = {}
    for key, value in tree.items():
        if isinstance(value, ConfigTree):
            out.update(_leaves(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def _packaged_defaults() -> dict:
    """The default agent.* and sdk.* settings of this version, as the file names them."""
    folder = Path(__file__).resolve().parent.parent / "backend_api" / "config" / "default"
    defaults = {}
    for name in ("agent", "sdk"):
        for key, value in _leaves(ConfigFactory.parse_file(str(folder / f"{name}.conf"))).items():
            defaults[f"{name}.{key}"] = value
    return defaults


def _copied_defaults(conf: Path) -> Tuple[int, List[Tuple[str, Any, Any]]]:
    """How many packaged defaults the file repeats (when at least half of them), and those whose value differs from
    this version's default. An init that copied the defaults wrote the whole packaged files, so the count is high; a
    file written by this version or edited by hand has few or none of them."""
    try:
        user = _leaves(ConfigFactory.parse_file(str(conf)))
        defaults = _packaged_defaults()
    except Exception:
        return 0, []
    repeated = sorted(key for key in user if key in defaults)
    if len(repeated) * 2 < len(defaults):
        return 0, []
    differing = [(key, user[key], defaults[key]) for key in repeated if user[key] != defaults[key]]
    differing.sort(key=lambda item: item[0] != "agent.default_docker.image")  # the image is the one people hit first
    return len(repeated), differing


def _copy_message(conf: Path, server: str, repeated: int, differing: List[Tuple[str, Any, Any]]) -> str:
    message = (
        f"{conf} names {server}; it repeats {repeated} default settings that an older cairnml-agent init copied "
        "into it, so they do not follow upgrades"
    )
    if differing:
        shown = "; ".join(
            f'{key} is "{pinned}" (this version\'s default is "{default}")' for key, pinned, default in differing[:3]
        )
        if len(differing) > 3:
            shown += f" and {len(differing) - 3} more"
        message += f"; {shown}"
    return message + (
        " - next: delete everything from the line 'agent {' to the end of the file and keep any setting you changed "
        "on purpose"
    )


def check_server(server: Optional[str], http=None) -> Tuple[Check, dict]:
    """The server's sign-in settings, which also say whether a GitHub App is configured."""
    if not server:
        return Check("server", None, "skipped: the configuration names no server"), {}
    try:
        settings = idp_enrol._settings(http or requests.Session(), server)
    except idp_enrol.EnrolmentFailed as exc:
        return _fail(
            "server",
            f"{server} refused the check ({exc})",
            "give the server address that cairnml-agent init used, e.g. http://cairnml",
        ), {}
    except requests.RequestException as exc:
        return _fail(
            "server",
            f"cannot reach {server} ({exc.__class__.__name__})",
            "check the address, that the server is running, and the port",
        ), {}
    return Check("server", True, f"reachable at {server}"), settings


def check_docker(which=None) -> Check:
    path = (which or shutil.which)("docker")
    if not path:
        return _fail(
            "docker",
            "the docker command is not installed or not on the PATH",
            f"install Docker Engine ({DOCKER_DOCS}) and run this check again",
        )
    return Check("docker", True, f"docker found at {path}")


def check_daemon(docker_check: Check, run=None) -> Check:
    """`docker info` answers only when the daemon runs and this user may talk to it."""
    if docker_check.ok is not True:
        return Check("daemon", None, "skipped: docker is not installed")
    try:
        result = (run or subprocess.run)(["docker", "info"], capture_output=True, text=True, timeout=DOCKER_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail("daemon", f"docker info did not answer ({exc.__class__.__name__})", _daemon_step())
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[0] if detail else f"exit status {result.returncode}"
        return _fail("daemon", f"the Docker daemon does not answer to this user ({reason})", _daemon_step())
    return Check("daemon", True, "the Docker daemon runs and answers to this user")


def _daemon_step() -> str:
    return (
        "start the daemon with 'sudo systemctl start docker', add this user to the docker group with "
        "'sudo usermod -aG docker $USER' and log in again"
    )


def check_github(settings: dict, server_check: Check) -> Check:
    """
    A company GitHub App is a credential like any other: users assign it to a repository. Without one they assign a
    token or an App of their own; either way a private repository needs a credential assigned to it.
    """
    if server_check.ok is not True:
        return Check("github", None, "skipped: the server did not answer")
    if settings.get("github_app") is True:
        return Check(
            "github",
            True,
            "the server has a company GitHub App that users can assign to a repository; a private repository still "
            "needs a credential assigned to it (the web app, Repositories & Datasets)",
        )
    return Check(
        "github",
        True,
        "the server has no company GitHub App: a private repository still needs a credential assigned to it "
        "(the web app, Repositories & Datasets), a token or an App of your own; an admin can set up the company "
        "GitHub App so that everyone can assign it (see the server README, section GitHub App)",
        warning=True,
    )


def run_checks(conf: Path, http=None, which=None, run=None) -> List[Check]:
    """Run every check and return them in the order they are printed."""
    server = read_server(conf)
    config = check_config(conf, server)
    server_check, settings = check_server(server, http=http)
    docker = check_docker(which=which)
    daemon = check_daemon(docker, run=run)
    return [config, server_check, docker, daemon, check_github(settings, server_check)]


def doctor_main(file=None, http=None, which=None, run=None) -> int:
    conf = Path(os.path.expanduser(file or default_config_file())).absolute()
    checks = run_checks(conf, http=http, which=which, run=run)
    for check in checks:
        print(check.line())
    failed = [check for check in checks if check.ok is not True]
    if failed:
        print(f"{len(failed)} of {len(checks)} checks did not pass", file=sys.stderr)
        return 1
    return 0
