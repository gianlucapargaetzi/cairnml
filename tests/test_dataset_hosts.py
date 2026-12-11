"""The dataset commands work against the host of the repository, not against github.com: gh is told the host, the links
and messages carry it, and the name given to create may name it."""

import json
import subprocess

import pytest

from cairnml.datasets import DatasetError, DatasetRepo, process
from cairnml.datasets import repo as repo_module
from cairnml.datasets.gitutil import Git
from cairnml.datasets.repo import create_repository

ENTERPRISE = "https://github.zhaw.ch/waep/cars.git"


class Done:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


@pytest.fixture
def gh(monkeypatch):
    """A gh that is installed; every command run through process.run is recorded with its environment."""
    class Calls(list):
        answers = {"stdout": "https://github.zhaw.ch/waep/cars\n"}

    calls = Calls()
    answers = calls.answers

    real_run = process.run

    def fake_run(args, **kwargs):
        if args[0] != "gh":
            return real_run(args, **kwargs)  # git runs for real, only gh is replaced
        calls.append({"args": list(args), "env": kwargs.get("env"), "cwd": kwargs.get("cwd")})
        return Done(answers["stdout"])

    monkeypatch.setattr(repo_module.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(process, "run", fake_run)
    return calls


def origin_repo(tmp_path, url):
    path = tmp_path / "cars"
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)
    return DatasetRepo(path)


def test_create_on_another_host_runs_gh_with_gh_host_and_accepts_that_hosts_answer(gh):
    url = create_repository("github.zhaw.ch/waep/cars")

    assert gh[0]["args"] == ["gh", "repo", "create", "waep/cars", "--private"]
    assert gh[0]["env"]["GH_HOST"] == "github.zhaw.ch"
    assert url == "https://github.zhaw.ch/waep/cars.git"


def test_create_refuses_an_answer_from_another_host_or_another_name(gh):
    gh.answers["stdout"] = "https://github.com/waep/cars\n"
    with pytest.raises(DatasetError, match="did not print the address"):
        create_repository("github.zhaw.ch/waep/cars")
    gh.answers["stdout"] = "https://github.zhaw.ch/waep/other\n"
    with pytest.raises(DatasetError, match="did not print the address"):
        create_repository("github.zhaw.ch/waep/cars")
    gh.answers["stdout"] = "created\n"
    with pytest.raises(DatasetError, match="did not print the address"):
        create_repository("github.zhaw.ch/waep/cars")


def test_create_with_owner_and_name_leaves_the_host_to_gh(gh):
    gh.answers["stdout"] = "https://github.com/acme/cars\n"

    assert create_repository("acme/cars", private=False) == "https://github.com/acme/cars.git"
    assert gh[0]["args"] == ["gh", "repo", "create", "acme/cars", "--public"]
    assert gh[0]["env"] is None


def test_a_failing_create_on_another_host_names_how_to_log_in_to_it(gh, monkeypatch):
    monkeypatch.setattr(process, "run", lambda args, **kw: Done("", 1, "not logged in"))  # nothing but gh runs here
    with pytest.raises(DatasetError, match=r"gh auth login --hostname github.zhaw.ch"):
        create_repository("github.zhaw.ch/waep/cars")


def test_the_branch_protection_call_names_the_host_of_origin(gh, tmp_path):
    repo = origin_repo(tmp_path, ENTERPRISE)

    assert repo.protect() == {"ok": True, "problem": None}
    args = gh[0]["args"]
    assert args[:6] == ["gh", "api", "--hostname", "github.zhaw.ch", "-X", "PUT"]
    assert args[6] == "repos/waep/cars/branches/main/protection"


def test_a_settings_call_names_the_host_of_origin(gh, tmp_path):
    gh.answers["stdout"] = json.dumps({"allow_auto_merge": True})
    repo = origin_repo(tmp_path, ENTERPRISE)

    settings, why = repo._gh_api("github.zhaw.ch", "repos/waep/cars")

    assert settings == {"allow_auto_merge": True} and why == ""
    assert gh[0]["args"] == ["gh", "api", "--hostname", "github.zhaw.ch", "repos/waep/cars"]


def test_every_gh_api_call_of_the_repository_code_goes_through_the_host_aware_helpers():
    """gh does not take the host from the working folder: a call that forgets the host asks github.com."""
    import re
    from pathlib import Path

    text = Path(repo_module.__file__).read_text()
    for match in re.finditer(r'"gh",\s*"api"', text):
        assert text[match.end() : match.end() + 40].lstrip(' ,\n').startswith('"--hostname"'), text[match.start() :][:90]


def test_the_compare_link_carries_the_host_of_origin(tmp_path, monkeypatch):
    monkeypatch.setattr(Git, "default_branch", lambda self: "main")
    repo = origin_repo(tmp_path, "git@github.zhaw.ch:waep/cars.git")

    assert repo.compare_url("incoming/abc") == "https://github.zhaw.ch/waep/cars/compare/main...incoming/abc?expand=1"


def doctor_checks(tmp_path, monkeypatch, url):
    monkeypatch.setattr(Git, "remote_heads_or_error", lambda self: (["main"], None))
    monkeypatch.setattr(Git, "default_branch", lambda self: "main")
    monkeypatch.setattr(repo_module, "git_token", lambda *_a: None)
    repo = origin_repo(tmp_path, url)
    return {item["check"]: item for item in repo.doctor(list_datasets=lambda: [])}


def test_the_doctor_checks_gh_on_the_host_of_origin_and_links_to_that_host(gh, tmp_path, monkeypatch):
    gh.answers["stdout"] = json.dumps({"allow_auto_merge": False})
    checks = doctor_checks(tmp_path, monkeypatch, ENTERPRISE)

    assert ["gh", "auth", "status", "--hostname", "github.zhaw.ch"] in [call["args"] for call in gh]
    assert "github.zhaw.ch" in checks["origin"]["message"]
    assert checks["auto-merge"]["message"].endswith("at https://github.zhaw.ch/waep/cars/settings")
    assert "github.com" not in json.dumps(checks)


def test_the_doctor_tells_how_to_log_in_to_the_host_when_gh_is_not(gh, tmp_path, monkeypatch):
    real_run = process.run
    monkeypatch.setattr(process, "run", lambda args, **kw: Done("", 1, "no") if args[0] == "gh" else real_run(args, **kw))
    checks = doctor_checks(tmp_path, monkeypatch, ENTERPRISE)

    assert checks["GitHub login"]["message"] == (
        "gh is not logged in to github.zhaw.ch: run gh auth login --hostname github.zhaw.ch"
    )


def test_a_pull_request_is_opened_on_the_host_of_origin(gh, tmp_path):
    repo = origin_repo(tmp_path, ENTERPRISE)
    gh.answers["stdout"] = "https://github.zhaw.ch/waep/cars/pull/1\n"

    result = repo._open_pull_request("incoming/abc", "main")

    assert result["pull_request"] == "https://github.zhaw.ch/waep/cars/pull/1"
    assert all(call["env"]["GH_HOST"] == "github.zhaw.ch" for call in gh)


def test_the_doctor_gives_the_servers_reason_when_it_refuses_a_token_for_origin(gh, tmp_path, monkeypatch):
    def refused(url, level="read"):
        raise DatasetError("the server refused a token for " + url + ": assign a credential first")

    monkeypatch.setattr(repo_module, "git_token", refused)
    repo = origin_repo(tmp_path, ENTERPRISE)

    checks = {item["check"]: item for item in repo.doctor(list_datasets=lambda: [])}

    assert checks["default branch"]["ok"] is False
    assert "assign a credential first" in checks["default branch"]["message"]


def test_the_compare_link_reads_the_default_branch_with_the_servers_token_and_never_the_persons_login(tmp_path, monkeypatch):
    from cairnml.datasets.credentials import GitToken

    monkeypatch.setattr(repo_module, "git_token", lambda url, level="read": GitToken("T", "svc"))
    seen = []
    monkeypatch.setattr(Git, "default_branch", lambda self: seen.append((self.token, self.username)) or "main")
    repo = origin_repo(tmp_path, ENTERPRISE)

    assert repo.compare_url("b").startswith("https://github.zhaw.ch/waep/cars/compare/main...b")
    assert seen == [("T", "svc")]
