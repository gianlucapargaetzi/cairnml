"""How the dataset code gets git access on any host: the server's token with the server's user name, no gate on
github.com, and never the person's own login."""

import base64
from pathlib import Path

import pytest

from cairnml.backend_api.session.callresult import CallResult
from cairnml.backend_api.session.defs import MissingConfigError
from cairnml.backend_api.session.response import ResponseMeta
from cairnml.datasets import _shared, credentials, process
from cairnml.datasets.credentials import GitToken
from cairnml.datasets.errors import DatasetError
from cairnml.datasets.gitutil import Git, _env


def _answer(data, ok=True, text="OK"):
    meta = ResponseMeta.from_raw_data(status_code=200 if ok else 400, text=text, endpoint="x.y")
    return CallResult(meta=meta, response_data=data)


class Session:
    """Answers the generated requests it is sent, and keeps them."""

    def __init__(self, answer):
        self.answer, self.sent = answer, []

    def send(self, request, headers=None):
        self.sent.append(request)
        return self.answer


def _basic(env):
    value = [v for k, v in env.items() if k.startswith("GIT_CONFIG_VALUE_") and v.startswith("Authorization: Basic ")]
    return base64.b64decode(value[0].rsplit(" ", 1)[1]).decode()


def test_git_sends_the_user_name_the_server_gave_with_the_token():
    assert _basic(_env("tok", "svc-account")) == "svc-account:tok"


def test_git_sends_x_access_token_when_the_server_names_no_user():
    assert _basic(_env("tok")) == "x-access-token:tok"
    assert _basic(_env("tok", None)) == "x-access-token:tok"


def _helper_off(env):
    """True when the command's environment resets credential.helper (an empty value)."""
    count = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    return any(env[f"GIT_CONFIG_KEY_{i}"] == "credential.helper" and env[f"GIT_CONFIG_VALUE_{i}"] == "" for i in range(count))


def test_the_person_s_git_helpers_are_off_when_no_token_is_given_and_left_alone_when_one_is():
    assert _helper_off(_env(None))
    assert _helper_off(_env(None, "svc"))
    assert not _helper_off(_env("tok", "svc"))


def test_the_server_s_answer_gives_the_token_and_its_user_name():
    answer = _answer({"token": "T", "username": "svc", "expires_at": "x"})
    session = Session(answer)

    token = credentials.fetch_person_git_token("https://github.zhaw.ch/waep/cars", "read_write", session)

    assert token == GitToken("T", "svc")
    assert session.sent[0].to_dict() == {"level": "read_write", "ref": "https://github.zhaw.ch/waep/cars"}


def test_an_answer_without_a_token_is_no_token():
    assert credentials.fetch_person_git_token("https://git.example.org/o/n", "read", Session(_answer({"token": None}))) is None


@pytest.mark.parametrize("level", ["read", "read_write"])
def test_the_server_is_asked_for_a_host_other_than_github_com(monkeypatch, level):
    monkeypatch.delenv("CAIRNML_JOB_TOKEN", raising=False)
    monkeypatch.delenv("CAIRNML_JOB_TOKEN_FILE", raising=False)
    asked = []

    def fake(repository, level_, session=None):
        asked.append((repository, level_))
        return GitToken("T", "svc")

    monkeypatch.setattr(_shared, "fetch_person_git_token", fake)

    assert _shared.git_token("git@github.zhaw.ch:waep/cars.git", level) == GitToken("T", "svc")
    assert asked == [("git@github.zhaw.ch:waep/cars.git", level)]


def test_a_refusal_by_the_server_is_raised_with_its_reason_and_nothing_replaces_it(monkeypatch):
    monkeypatch.delenv("CAIRNML_JOB_TOKEN", raising=False)
    monkeypatch.delenv("CAIRNML_JOB_TOKEN_FILE", raising=False)
    refused = Session(_answer({}, ok=False, text="Validation error (no such repository: assign a credential)"))
    monkeypatch.setattr(
        credentials, "_session", lambda session=None: refused
    )
    monkeypatch.setattr(process, "run", lambda *a, **k: pytest.fail("a command was run to find another login"))

    with pytest.raises(DatasetError, match="no such repository: assign a credential"):
        _shared.git_token("https://github.zhaw.ch/waep/cars", "read")


class NoLogin:
    def send(self, request, headers=None):
        raise MissingConfigError("CairnML host was not set")


def test_without_a_cairnml_login_a_read_goes_on_without_a_token_and_a_write_raises(monkeypatch):
    monkeypatch.delenv("CAIRNML_JOB_TOKEN", raising=False)
    monkeypatch.delenv("CAIRNML_JOB_TOKEN_FILE", raising=False)
    monkeypatch.setattr(credentials, "_session", lambda session=None: NoLogin())

    assert _shared.git_token("https://github.zhaw.ch/waep/cars", "read") is None
    with pytest.raises(DatasetError, match="datasets need a CairnML login"):
        _shared.git_token("https://github.zhaw.ch/waep/cars", "read_write")


def test_a_connection_error_is_not_taken_for_a_missing_login(monkeypatch):
    monkeypatch.delenv("CAIRNML_JOB_TOKEN", raising=False)
    monkeypatch.delenv("CAIRNML_JOB_TOKEN_FILE", raising=False)

    class Down:
        def send(self, request, headers=None):
            raise ConnectionError("connection refused")

    monkeypatch.setattr(credentials, "_session", lambda session=None: Down())

    with pytest.raises(DatasetError, match="connection refused"):
        _shared.git_token("https://github.zhaw.ch/waep/cars", "read")


def test_an_address_that_is_not_a_hosted_repository_asks_nobody(monkeypatch):
    monkeypatch.delenv("CAIRNML_JOB_TOKEN", raising=False)
    monkeypatch.delenv("CAIRNML_JOB_TOKEN_FILE", raising=False)
    monkeypatch.setattr(credentials, "_session", lambda session=None: pytest.fail("the server was asked"))

    assert _shared.git_token("/home/me/cars-data", "read") is None


def test_a_mirror_sends_the_user_name_and_keeps_the_person_s_login_out(tmp_path, monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen["env"] = kwargs["env"]

        class Done:
            returncode, stdout, stderr = 0, "", ""

        return Done()

    monkeypatch.setattr(process, "run", fake_run)
    from cairnml.datasets.cache import DatasetCache

    git = _shared.mirror(DatasetCache(tmp_path / "cache", 10**9), "https://github.zhaw.ch/waep/cars", GitToken("T", "svc"))

    assert _basic(seen["env"]) == "svc:T" and git.username == "svc"

    _shared.mirror(DatasetCache(tmp_path / "cache2", 10**9), "https://github.zhaw.ch/waep/cars", None)
    assert _helper_off(seen["env"])


def test_nothing_in_the_dataset_code_reads_another_login():
    """The SDK never asks gh for its token and never reads gh's host file: a token comes from the server only."""
    text = "\n".join(path.read_text() for path in Path(_shared.__file__).parent.glob("*.py"))
    assert "auth token" not in text and "hosts.yml" not in text and ".config/gh" not in text
