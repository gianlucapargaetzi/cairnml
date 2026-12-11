"""cairnml credential add-token: the admin creates a company Git token; the secret comes from standard input and is never
printed."""

import io
import sys

import pytest

from cairnml.backend_api.session.callresult import CallResult
from cairnml.backend_api.session.response import ResponseMeta
from cairnml.cli.credential import __main__ as cli
from cairnml.datasets import credentials

SECRET = "ghp_SECRET_VALUE_1234"


class Session:
    def __init__(self, ok=True, text="OK"):
        self.sent, self.ok, self.text = [], ok, text

    def send(self, request, headers=None):
        self.sent.append(request)
        meta = ResponseMeta.from_raw_data(status_code=200 if self.ok else 403, text=self.text, endpoint="git_credentials.set")
        return CallResult(meta=meta, response_data={})


@pytest.fixture
def session(monkeypatch):
    fake = Session()
    monkeypatch.setattr(credentials, "_session", lambda session=None: fake)
    return fake


def run(monkeypatch, *argv, stdin=SECRET + "\n"):
    monkeypatch.setattr(sys, "argv", ["cairnml credential", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return cli.main()


def test_add_token_sends_the_host_path_username_and_secret_from_standard_input(session, monkeypatch, capsys):
    code = run(monkeypatch, "add-token", "--host", "git.example.org", "--path", "team", "--username", "svc")

    assert code == 0
    (request,) = session.sent
    assert (request._service, request._action) == ("git_credentials", "set")
    assert request.to_dict() == {"host": "git.example.org", "path": "team", "username": "svc", "secret": SECRET}
    out = capsys.readouterr()
    assert SECRET not in out.out and SECRET not in out.err
    assert "git.example.org/team" in out.out and "cairnml repository assign" in out.out


def test_the_path_is_optional(session, monkeypatch):
    assert run(monkeypatch, "add-token", "--host", "git.example.org", "--username", "svc") == 0
    assert "path" not in session.sent[0].to_dict()


def test_a_refusal_is_printed_with_its_reason_and_never_with_the_secret(monkeypatch, capsys):
    refused = Session(ok=False, text="Forbidden (not allowed for role): role=user")
    monkeypatch.setattr(credentials, "_session", lambda session=None: refused)

    code = run(monkeypatch, "add-token", "--host", "git.example.org", "--username", "svc")

    out = capsys.readouterr()
    assert code == 1
    assert "not allowed for role" in out.err
    assert SECRET not in out.out and SECRET not in out.err


def test_an_empty_standard_input_sends_nothing(session, monkeypatch, capsys):
    assert run(monkeypatch, "add-token", "--host", "git.example.org", "--username", "svc", stdin="\n") == 1
    assert session.sent == [] and "no token" in capsys.readouterr().err


def test_on_a_terminal_the_token_is_prompted_without_echo(session, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "argv", ["cairnml credential", "add-token", "--host", "h.example.org", "--username", "u"])
    monkeypatch.setattr(sys, "stdin", Terminal(""))
    prompts = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: prompts.append(prompt) or SECRET)

    assert cli.main() == 0
    assert prompts and session.sent[0].to_dict()["secret"] == SECRET


def test_the_secret_is_not_an_argument_of_the_command(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cairnml credential", "add-token", "--host", "h.example.org", "--username", "u", "--secret", "x"])
    with pytest.raises(SystemExit):
        cli.main()
