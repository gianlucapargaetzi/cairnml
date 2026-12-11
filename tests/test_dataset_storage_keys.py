"""The storage keys are asked for one dataset and one level, and the answer names the prefix the remote is built from."""

import pytest

from cairnml.backend_api.services import datachunks
from cairnml.backend_api.session.callresult import CallResult
from cairnml.backend_api.session.response import ResponseMeta
from cairnml.datasets import DatasetError
from cairnml.datasets.credentials import StorageKeys, fetch_storage_keys

ANSWER = {
    "endpoint": "http://store:9000",
    "region": "us-east-1",
    "bucket": "dataset",
    "prefix": "dataset/c1/acme/cars",
    "access_key": "AK",
    "secret_key": "SK",
    "session_token": "ST",
    "expires_at": "2026-11-05T12:00:00+00:00",
}


class FakeSession:
    def __init__(self, data=None, ok=True):
        self.sent = []
        self.data = data
        self.ok = ok

    def send(self, req_obj, headers=None):
        self.sent.append(req_obj)
        meta = ResponseMeta.from_raw_data(status_code=200 if self.ok else 400, text="refused", endpoint="x.y")
        return CallResult(meta=meta, response_data=self.data)


def test_the_request_names_the_repository_and_the_level():
    session = FakeSession(ANSWER)

    keys = fetch_storage_keys(repository="acme/cars", level="read", session=session)

    (request,) = session.sent
    assert type(request) is datachunks.DatasetCredentialsRequest
    assert request.to_dict() == {"repository": "acme/cars", "level": "read"}
    assert keys.prefix == "dataset/c1/acme/cars"


def test_the_request_carries_the_full_address_next_to_the_owner_and_name():
    session = FakeSession(ANSWER)

    fetch_storage_keys(repository="waep/cars", level="read_write", session=session, address="https://github.zhaw.ch/waep/cars.git")

    assert session.sent[0].to_dict() == {
        "level": "read_write",
        "repository": "waep/cars",
        "address": "https://github.zhaw.ch/waep/cars.git",
    }


def test_the_request_can_name_the_address_alone():
    session = FakeSession(ANSWER)

    fetch_storage_keys(repository=None, level="read", session=session, address="https://gitlab.example.org/g/sub/cars")

    assert session.sent[0].to_dict() == {"level": "read", "address": "https://gitlab.example.org/g/sub/cars"}


def test_an_answer_without_the_prefix_is_refused():
    data = {name: value for name, value in ANSWER.items() if name != "prefix"}

    with pytest.raises(DatasetError, match="prefix"):
        fetch_storage_keys(repository="acme/cars", level="read_write", session=FakeSession(data))


def test_the_secret_and_the_session_token_do_not_appear_in_the_repr():
    keys = StorageKeys(**{**ANSWER, "secret_key": "sekret-value-123", "session_token": "token-value-456"})

    text = repr(keys)

    assert "sekret-value-123" not in text
    assert "token-value-456" not in text
    assert ANSWER["access_key"] in text


def test_a_download_asks_for_read_keys_with_the_address_of_the_repository(tmp_path, monkeypatch):
    """The dataset's files are fetched with keys requested for its own address: the host is part of them."""
    from contextlib import contextmanager
    from pathlib import Path
    from types import SimpleNamespace

    from cairnml.datasets import dataset as dataset_module

    asked, credentials_set = [], []

    class FakeDvc:
        def __init__(self, path):
            pass

        def config(self, *args, **kwargs):
            pass

        def set_cache(self, path):
            pass

        def remote_url(self):
            return "s3://dataset/c1/acme/cars"  # the address the commit names is used as it is

        def set_credentials(self, *keys):
            credentials_set.append(keys)

    def fake_keys(**kwargs):
        asked.append(kwargs)
        return StorageKeys(**ANSWER)

    @contextmanager
    def downloading():
        yield

    monkeypatch.setattr(dataset_module, "Dvc", FakeDvc)
    monkeypatch.setattr(dataset_module, "fetch_storage_keys", fake_keys)
    monkeypatch.setattr(dataset_module, "_storage_of", lambda checkout: "s3")
    cache = SimpleNamespace(downloading=downloading, dvc_dir=tmp_path / "dvc", mark_ready=lambda checkout: None)
    git = SimpleNamespace(archive_to=lambda sha, dest: Path(dest).mkdir(parents=True, exist_ok=True))

    dataset_module.Dataset._download(cache, git, tmp_path / "checkout", "a" * 40, "https://github.zhaw.ch/waep/cars.git")

    assert asked == [{"repository": "waep/cars", "address": "https://github.zhaw.ch/waep/cars.git", "level": "read"}]
    assert credentials_set == [("AK", "SK", "ST")]


def test_a_push_asks_for_write_keys_with_the_address_of_origin(tmp_path, monkeypatch):
    import subprocess

    from cairnml.datasets import DatasetRepo

    work = tmp_path / "cars"
    subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "remote", "add", "origin", "https://github.zhaw.ch/waep/cars.git"], check=True
    )
    asked, credentials_set = [], []

    def fake_keys(**kwargs):
        asked.append(kwargs)
        return StorageKeys(**ANSWER)

    repo = DatasetRepo(work, keys=fake_keys)
    monkeypatch.setattr(repo.dvc, "remote_url", lambda: "s3://dataset/c1/acme/cars")
    monkeypatch.setattr(repo.dvc, "set_credentials", lambda *keys: credentials_set.append(keys))

    repo._apply_keys()

    assert asked == [{"repository": "waep/cars", "address": "https://github.zhaw.ch/waep/cars.git", "level": "read_write"}]
    assert credentials_set == [("AK", "SK", "ST")]
