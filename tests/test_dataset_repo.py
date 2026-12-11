"""The dataset workflow end to end on local git and DVC storage: init, add, commit, push, get, cache."""

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cairnml.backend_api.session.callresult import CallResult
from cairnml.backend_api.session.response import ResponseMeta
from cairnml.cli.dataset import __main__ as dataset_cli
from cairnml.datasets.credentials import GitToken
from cairnml.datasets import Dataset, DatasetCache, DatasetError, DatasetRepo, SampleWriter, footprint
from cairnml.backend_api.session.defs import MissingConfigError
from cairnml.backend_api.session.session import LoginError, NotSignedInError
from cairnml.datasets.dvcutil import Dvc
from cairnml.datasets import credentials
from cairnml.datasets.repo import protection_problems


@pytest.fixture(autouse=True)
def reachable_by_default(monkeypatch):
    """The reachability check of remote add asks the server; the tests say the repository is reachable."""
    monkeypatch.setattr("cairnml.datasets.repo.fetch_person_git_token", lambda url, level: None)

@pytest.fixture(autouse=True)
def git_identity(monkeypatch):
    for name, value in (("NAME", "Tester"), ("EMAIL", "tester@example.com")):
        monkeypatch.setenv(f"GIT_AUTHOR_{name}", value)
        monkeypatch.setenv(f"GIT_COMMITTER_{name}", value)


@pytest.fixture
def origin(tmp_path):
    path = tmp_path / "server" / "acme" / "cars.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


@pytest.fixture
def work(tmp_path, origin):
    """A new local repository with no remote: the state init leaves a dataset in, before remote add."""
    path = tmp_path / "cars"
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    return path


@pytest.fixture
def storage(tmp_path):
    return tmp_path / "storage"


@pytest.fixture
def cache(tmp_path):
    return DatasetCache(tmp_path / "cache", max_bytes=10**9)


def write(path: Path, name: str, data: bytes) -> None:
    target = path / "data" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def native(work: Path) -> None:
    """Describe the files now in data/ as a native dataset: one sample per file, in the standard table."""
    data = work / "data"
    files = sorted(
        p.relative_to(data).as_posix() for p in data.rglob("*")
        if p.is_file() and p.name not in ("samples.parquet", "manifest.json")
    )
    writer = SampleWriter(data, {"file": "file"}, {}, source_root=data)
    for name in files:
        writer.add(name, "train", {"file": name}, {})
    writer.close()


def publish(repo: DatasetRepo, message: str) -> str:
    native(repo.path)
    repo.add()
    sha = repo.commit(message)
    repo.push()
    return sha


@pytest.fixture
def linked(work, origin):
    """The work repository with its origin set, and no dataset set up in it yet."""
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(origin)], check=True)
    return work


GITHUB_ORIGIN = "https://github.com/acme/cars.git"


def reach_through(monkeypatch, tmp_path: Path, host: str = "github.com") -> None:
    """Git reaches ``https://<host>/...`` through the local server folder (insteadOf), so an origin can carry the address
    of a hosted repository and the test still runs offline."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path / 'server'}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"https://{host}/")


@pytest.fixture
def hosted(tmp_path, linked, monkeypatch):
    """The work repository whose origin is the address of acme/cars on github.com, reached through the local bare one."""
    reach_through(monkeypatch, tmp_path)
    subprocess.run(["git", "-C", str(linked), "remote", "set-url", "origin", GITHUB_ORIGIN], check=True)
    return linked


def connect(repo: DatasetRepo, origin: Path, storage: Path, **init_kwargs) -> None:
    """Set the dataset up as the commands do: init, then remote add to the (bare) origin with the storage folder as the
    DVC remote, so no server is reached."""
    repo.init(**init_kwargs)
    repo.remote_add(str(origin), storage_url=str(storage), register=lambda url, credential=None: None)


@pytest.fixture
def first(work, origin, storage):
    repo = DatasetRepo(work)
    connect(repo, origin, storage)
    write(work, "a.txt", b"alpha")
    write(work, "sub/b.txt", b"bravo")
    return repo, publish(repo, "first")


def test_init_makes_a_local_repository_with_no_remote_and_no_storage(tmp_path):
    repo = DatasetRepo(tmp_path / "x")
    repo.init()
    assert (tmp_path / "x" / ".git").is_dir()
    assert repo.git.remote_url() is None
    assert repo.storage() is None
    assert not (tmp_path / "x" / ".dvc").exists()
    assert "storage:" not in (tmp_path / "x" / "dataset.yaml").read_text()


def test_remote_add_needs_an_initialised_dataset_and_runs_once(tmp_path, origin, storage):
    with pytest.raises(DatasetError, match="run init first"):
        DatasetRepo(tmp_path / "none").remote_add(str(origin), register=lambda url, credential=None: None)
    repo = DatasetRepo(tmp_path / "x")
    repo.init()
    repo.remote_add(str(origin), storage_url=str(storage), register=lambda url, credential=None: None)
    assert repo.storage() == "s3" and repo.git.remote_url() == str(origin)
    with pytest.raises(DatasetError, match="runs once"):
        repo.remote_add(str(origin), storage_url=str(storage), register=lambda url, credential=None: None)


def test_add_and_commit_wait_for_the_storage(work, origin):
    repo = DatasetRepo(work)
    repo.init()
    write(work, "a.txt", b"alpha")
    with pytest.raises(DatasetError, match="remote add"):
        repo.add()


def test_a_server_refusal_stops_remote_add_before_anything_changes(work, origin, storage):
    repo = DatasetRepo(work)
    repo.init()

    def refused(url, credential=None):
        raise DatasetError("the server did not add it")

    with pytest.raises(DatasetError, match="did not add"):
        repo.remote_add(str(origin), storage_url=str(storage), register=refused)
    assert repo.git.remote_url() is None and repo.storage() is None


def test_new_files_are_untracked_until_added(work, origin, storage):
    repo = DatasetRepo(work)
    connect(repo, origin, storage)
    write(work, "a.txt", b"alpha")
    status = repo.status()
    assert status["untracked"] == ["data/a.txt"]
    after = repo.add()
    assert after["added"]["added"] == ["data/a.txt"]
    assert after["untracked"] == []


def test_commit_without_add_is_refused(work, origin, storage):
    repo = DatasetRepo(work)
    connect(repo, origin, storage)
    write(work, "a.txt", b"alpha")
    native(work)
    repo.add()
    repo.commit("one")
    with pytest.raises(DatasetError, match="nothing to commit"):
        repo.commit("two")


def test_a_pushed_version_can_be_fetched_with_the_same_files(first, origin, cache):
    _repo, sha = first
    dataset = Dataset.get(str(origin), sha, cache=cache)
    assert dataset.commit == sha
    assert (dataset.path / "a.txt").read_bytes() == b"alpha"
    assert (dataset.path / "sub" / "b.txt").read_bytes() == b"bravo"
    assert dataset.content_hash.endswith(".dir")


def test_a_deleted_file_is_recorded_and_the_old_version_stays_intact(first, work, origin, cache):
    repo, old = first
    (work / "data" / "a.txt").unlink()
    write(work, "c.txt", b"charlie")
    assert repo.status()["not_added"]["deleted"] == ["data/a.txt"]
    new = publish(repo, "swap a for c")
    fresh = Dataset.get(str(origin), new, cache=cache)
    assert not (fresh.path / "a.txt").exists()
    assert (fresh.path / "c.txt").read_bytes() == b"charlie"
    previous = Dataset.get(str(origin), old, cache=cache)
    assert (previous.path / "a.txt").read_bytes() == b"alpha"
    assert previous.content_hash != fresh.content_hash


def test_a_commit_that_was_not_pushed_is_refused(first, work, origin, cache):
    repo, _sha = first
    write(work, "late.txt", b"late")
    native(work)
    repo.add()
    local = repo.commit("not pushed")
    with pytest.raises(DatasetError, match="is not on"):
        Dataset.get(str(origin), local, cache=cache)


def test_files_that_were_not_pushed_are_refused(first, work, origin, cache):
    repo, _sha = first
    write(work, "late.txt", b"late")
    native(work)
    repo.add()
    local = repo.commit("files not pushed")
    repo.git.push()  # the commit is on the remote, its files are not in storage
    with pytest.raises(DatasetError, match="not in storage"):
        Dataset.get(str(origin), local, cache=cache)


def test_a_cached_version_is_not_downloaded_again(first, origin, cache, monkeypatch):
    _repo, sha = first
    Dataset.get(str(origin), sha, cache=cache)

    def fail(*_args, **_kwargs):
        raise AssertionError("downloaded again")

    monkeypatch.setattr(Dvc, "pull", fail)
    assert (Dataset.get(str(origin), sha, cache=cache).path / "a.txt").exists()


def test_the_oldest_version_is_evicted_when_the_cache_is_over_its_limit(first, work, origin, tmp_path):
    repo, old = first
    write(work, "big.bin", b"x" * 200_000)
    new = publish(repo, "big")
    cache = DatasetCache(tmp_path / "small", max_bytes=10**9)
    first_version = Dataset.get(str(origin), old, cache=cache)
    Dataset.get(str(origin), new, cache=cache)
    cache.max_bytes = cache.usage() - 1
    assert cache.evict() >= 1
    assert not first_version.path.exists()
    assert (cache.checkout_dir(str(origin), new) / "data" / "big.bin").exists()


def test_a_version_in_use_is_not_evicted(first, origin, cache):
    _repo, sha = first
    dataset = Dataset.get(str(origin), sha, cache=cache)
    cache.max_bytes = 0
    with dataset.use(cache):
        assert cache.evict() == 0
        assert dataset.path.exists()
    assert cache.evict() == 1
    assert not dataset.path.exists()


# The footprint, check and push


def test_data_that_is_neither_native_nor_read_by_an_adapter_cannot_be_checked(work, origin, storage):
    repo = DatasetRepo(work)
    connect(repo, origin, storage)
    write(work, "a.txt", b"alpha")
    repo.add()
    with pytest.raises(DatasetError, match="samples.parquet"):
        repo.check()
    with pytest.raises(DatasetError, match="samples.parquet"):
        repo.commit("not native")


def test_check_wants_the_data_added_first(work, origin, storage):
    repo = DatasetRepo(work)
    connect(repo, origin, storage)
    write(work, "a.txt", b"alpha")
    native(work)
    with pytest.raises(DatasetError, match="not added"):
        repo.check()


def test_a_commit_carries_a_footprint_that_verifies_from_git_alone(first):
    from cairnml.datasets import footprint

    repo, _sha = first
    assert footprint.verify(str(repo.path)) == []
    assert repo.problems() == []
    assert (repo.path / ".cairnml" / "verify.py").is_file()
    assert (repo.path / ".github" / "workflows" / "dataset.yml").is_file()
    lock = json.loads((repo.path / "dataset.lock.json").read_text())
    assert lock["format"] == {"kind": "native"} and lock["samples"] == 2


def test_the_default_branch_is_published_through_a_branch_after_the_first_push(first, work):
    repo, _sha = first
    write(work, "c.txt", b"charlie")
    native(work)
    repo.add()
    repo.commit("add c")
    result = repo.push()
    assert result["branch"].startswith("incoming/") and result["commit"] == repo.git.head()
    assert result["branch"] in repo.git.remote_heads()


def test_push_refuses_a_lock_that_does_not_match_the_data(first, work):
    repo, _sha = first
    lock = work / "dataset.lock.json"
    body = json.loads(lock.read_text())
    body["samples"] = 99
    lock.write_text(json.dumps(body))
    subprocess.run(["git", "-C", str(work), "commit", "-qam", "edit the lock by hand"], check=True)
    with pytest.raises(DatasetError, match="checksum"):
        repo.push()


def test_push_refuses_an_uncommitted_lock(first, work):
    repo, _sha = first
    (work / "dataset.yaml").write_text("format: native\n# changed\n")
    with pytest.raises(DatasetError, match="uncommitted"):
        repo.push()


def test_a_dataset_with_an_adapter_is_checked_through_it(tmp_path, work, origin, storage, cache):
    registry = tmp_path / "server" / "acme" / "registry.git"
    subprocess.run(["git", "init", "-q", "--bare", str(registry)], check=True)
    clone = tmp_path / "registry-work"
    subprocess.run(["git", "clone", "-q", str(registry), str(clone)], check=True, capture_output=True)
    (clone / "adapters").mkdir()
    (clone / "adapters" / "text_files.py").write_text(
        "from cairnml.datasets import Adapter\n"
        "class TextFiles(Adapter):\n"
        "    modalities = {'file': 'file'}\n"
        "    labels = {}\n"
        "    def run(self, source, writer):\n"
        "        for p in sorted(source.glob('*.txt')):\n"
        "            writer.add(p.name, 'train', {'file': p.name}, {})\n"
    )
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-qm", "adapter"], check=True)
    subprocess.run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD"], check=True, capture_output=True)

    repo = DatasetRepo(work, cache=cache)
    connect(repo, origin, storage, adapter="text_files", registry=str(registry))
    write(work, "a.txt", b"alpha")
    repo.add()
    lock = repo.check()
    assert lock["format"]["kind"] == "adapter" and lock["format"]["name"] == "text_files"
    assert lock["samples"] == 1 and len(lock["format"]["registry_commit"]) == 40
    repo.commit("with an adapter")
    assert repo.problems() == []


def test_an_adapter_that_finds_nothing_blocks_the_check(tmp_path, work, origin, storage, cache):
    registry = tmp_path / "server" / "acme" / "registry.git"
    subprocess.run(["git", "init", "-q", "--bare", str(registry)], check=True)
    clone = tmp_path / "registry-work"
    subprocess.run(["git", "clone", "-q", str(registry), str(clone)], check=True, capture_output=True)
    (clone / "adapters").mkdir()
    (clone / "adapters" / "text_files.py").write_text(
        "from cairnml.datasets import Adapter\n"
        "class TextFiles(Adapter):\n"
        "    modalities = {'file': 'file'}\n"
        "    labels = {}\n"
        "    def run(self, source, writer):\n"
        "        for p in sorted(source.glob('*.txt')):\n"
        "            writer.add(p.name, 'train', {'file': p.name}, {})\n"
    )
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-qm", "adapter"], check=True)
    subprocess.run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD"], check=True, capture_output=True)
    repo = DatasetRepo(work, cache=cache)
    connect(repo, origin, storage, adapter="text_files", registry=str(registry))
    write(work, "picture.png", b"x")  # the adapter reads *.txt only
    repo.add()
    with pytest.raises(DatasetError, match="empty|no samples|adapter"):
        repo.check()


def _registry_with_entry(tmp_path, entry: str):
    registry = tmp_path / "server" / "acme" / "registry.git"
    subprocess.run(["git", "init", "-q", "--bare", str(registry)], check=True)
    clone = tmp_path / "registry-work"
    subprocess.run(["git", "clone", "-q", str(registry), str(clone)], check=True, capture_output=True)
    (clone / "datasets").mkdir()
    (clone / "datasets" / "mine.yaml").write_text(entry)
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-qm", "entry"], check=True)
    subprocess.run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD"], check=True, capture_output=True)
    return registry


def test_a_registry_entry_of_our_own_is_refused_with_the_way_to_read_it(origin, tmp_path, cache):
    registry = _registry_with_entry(tmp_path, f"source: repo\nlink: {origin}\n")
    with pytest.raises(DatasetError) as refused:
        Dataset.get_external("mine", repo=str(registry), cache=cache)
    message = str(refused.value)
    assert "source: repo" in message and "not in the registry" in message
    assert f'Dataset.get("{origin}", "<commit>")' in message


def test_a_registry_entry_of_our_own_does_not_run_a_local_adapter(first_local_work, origin, tmp_path, cache, monkeypatch):
    registry = _registry_with_entry(tmp_path, f"source: repo\nlink: {origin}\n")
    mark = tmp_path / "ran"
    monkeypatch.setenv("CAIRNML_TEST_MARK", str(mark))
    with pytest.raises(DatasetError, match="source: repo"):
        Dataset.get_external("mine", repo=str(registry), cache=cache)
    assert not mark.exists()


def test_the_register_command_is_gone(capsys):
    assert not hasattr(DatasetRepo, "register")
    with pytest.raises(SystemExit) as exited:
        dataset_cli.cli(["register", "--path", "."])
    assert exited.value.code == 2
    assert "invalid choice: 'register'" in capsys.readouterr().err


def test_a_repository_without_dataset_yaml_is_not_a_dataset(tmp_path, cache, monkeypatch):
    origin = tmp_path / "plain.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    clone = tmp_path / "plain"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    (clone / "README.md").write_text("not a dataset\n")
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(clone), "commit", "-qm", "readme"], check=True)
    subprocess.run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def no_download(*_args, **_kwargs):
        raise AssertionError("the data was downloaded")

    monkeypatch.setattr(Dataset, "_download", no_download)
    with pytest.raises(DatasetError, match=rf"{re.escape(str(origin))} is not a CairnML dataset: dataset.yaml is missing at {sha[:10]}"):
        Dataset.get(str(origin), sha, cache=cache)


def test_a_public_repository_is_read_without_any_credential(first, origin, tmp_path, cache, monkeypatch):
    """A public repository is cloned over https with no token. On a person's machine the server is asked for a read
    token, and for a public repository it answers with none (repositories.git_token).

    The public address is rewritten to the local origin through git's insteadOf setting, so git runs for real and no
    network is used. Every git command is recorded: none may carry a token."""
    from cairnml import Task
    from cairnml.datasets import gitutil

    _repo, sha = first
    public = "https://github.com/acme/cars-data.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", public)
    for name in ("CAIRNML_JOB_TOKEN", "CAIRNML_JOB_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    seen = []
    asked = []
    real_env = gitutil._env

    def recording_env(token=None, *args, **kwargs):
        seen.append(token)
        return real_env(token, *args, **kwargs)

    class Session:
        def send(self, req_obj, headers=None):
            asked.append((req_obj._service, req_obj._action, req_obj.to_dict()))
            return _answer({"token": None})

    monkeypatch.setattr(gitutil, "_env", recording_env)
    monkeypatch.setattr(Task, "_get_default_session", staticmethod(lambda: Session()))
    dataset = Dataset.get(public, sha, cache=cache, record=False)
    assert (dataset.path / "a.txt").read_bytes() == b"alpha"
    assert [call for call in asked if call[1] != "find"] == [("repositories", "git_token", {"ref": public, "level": "read"})]
    assert seen and all(token is None for token in seen)


def test_a_job_gets_no_token_for_a_public_repository_and_reads_it_anonymously(first, origin, cache, monkeypatch, capsys):
    """In a job the server answers the token request for a public repository with no token: the read is anonymous,
    and nothing is printed about a missing credential."""
    from cairnml import Task

    _repo, sha = first
    public = "https://github.com/acme/cars-data.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", public)
    monkeypatch.setenv("CAIRNML_JOB_TOKEN", "job")
    monkeypatch.setenv("CAIRNML_TASK_ID", "task-1")
    asked = []

    class Session:
        def send(self, req_obj, headers=None):
            asked.append((req_obj._service, req_obj._action, req_obj.to_dict()))
            return _answer({"token": None})

    monkeypatch.setattr(Task, "_get_default_session", staticmethod(lambda: Session()))
    dataset = Dataset.get(public, sha, cache=cache, record=False)
    assert (dataset.path / "a.txt").exists()
    assert [call for call in asked if call[1] != "find"] == [("devices", "git_token", {"task": "task-1", "repository": public})]
    assert capsys.readouterr().out == ""


def unreachable_server():
    raise DatasetError("the server could not be asked for the dataset list")


def served(datasets):
    """A stub for the server's repositories.get_all answer, so the doctor makes no network call."""
    return lambda: datasets


def checks_by_name(repo, list_datasets=unreachable_server):
    return {item['check']: item for item in repo.doctor(list_datasets=list_datasets)}


def test_doctor_lists_what_is_missing_before_the_set_up(hosted):
    checks = checks_by_name(DatasetRepo(hosted))
    assert checks['origin']['ok'] is True
    assert checks['set-up']['ok'] is False and 'init' in checks['set-up']['message']
    assert checks['verify script']['ok'] is False


def test_doctor_says_when_the_repository_has_no_origin(tmp_path):
    local = tmp_path / 'local'
    subprocess.run(['git', 'init', '-q', str(local)], check=True)
    checks = checks_by_name(DatasetRepo(local))
    assert checks['origin']['ok'] is False


def unreadable_origin(work, monkeypatch, tmp_path):
    """An origin on github.com that git cannot read: the address is rewritten to a missing local path, so git fails
    as it does without a login, and no network is used."""
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", "https://github.com/acme/cars.git"], check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path / 'missing.git'}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/acme/cars.git")


def test_doctor_says_a_repository_it_cannot_read(work, tmp_path, monkeypatch):
    unreadable_origin(work, monkeypatch, tmp_path)
    default = checks_by_name(DatasetRepo(work))["default branch"]
    assert default["ok"] is False
    assert "cannot read origin" in default["message"]
    assert "assign a credential" in default["message"] and "cairnml repository assign" in default["message"]
    assert "the repository is empty" not in default["message"]


def test_doctor_says_an_empty_repository_is_empty(hosted):
    default = checks_by_name(DatasetRepo(hosted))["default branch"]
    assert default["ok"] is None
    assert default["message"].startswith("the repository is empty: the first push creates its default branch")


def test_doctor_command_fails_on_an_unreadable_repository(work, tmp_path, monkeypatch, capsys):
    unreadable_origin(work, monkeypatch, tmp_path)
    with pytest.raises(DatasetError, match=r"\d+ check\(s\) failed"):
        dataset_cli.do_doctor(SimpleNamespace(path=str(work)))
    out = capsys.readouterr().out
    assert "FAIL default branch: cannot read origin" in out
    assert "Nothing failed." not in out


def test_doctor_finds_a_set_up_repository_and_names_a_missing_gh(first, work, tmp_path, monkeypatch):
    reach_through(monkeypatch, tmp_path)
    subprocess.run(["git", "-C", str(work), "remote", "set-url", "origin", GITHUB_ORIGIN], check=True)
    monkeypatch.setattr('cairnml.datasets.repo.shutil.which', lambda name: None)
    checks = checks_by_name(DatasetRepo(work))
    assert checks['set-up']['ok'] is True
    assert checks['workflow']['ok'] is True
    assert checks['verify script']['ok'] is True
    assert checks['GitHub command line']['ok'] is False
    assert 'Install it from' in checks['GitHub command line']['message']


def listed_row(path, state="assigned", message="", roles=("dataset",)):
    return {"path": path, "host": "github.com", "roles": list(roles), "access": {"state": state, "message": message}}


def test_the_app_is_found_on_a_listed_repository(hosted):
    # The origin is https://github.com/acme/cars.git; the server's spelling may differ in case
    check = checks_by_name(DatasetRepo(hosted), served([listed_row("Acme/Cars")]))["App installed"]
    assert check["ok"] is True
    assert check["message"] == "the server lists acme/cars as a dataset you can read"


def test_a_repository_the_server_does_not_list_as_a_dataset_fails_the_app_check(hosted):
    listed = [listed_row("acme/other"), listed_row("acme/cars", roles=("code",))]
    check = checks_by_name(DatasetRepo(hosted), served(listed))["App installed"]
    assert check["ok"] is False
    assert check["message"] == (
        "the server does not list acme/cars on github.com as a dataset: list it with cairnml repository add, or in "
        "the web app under Repositories and Datasets")


def test_the_same_path_on_another_host_is_not_the_repository(hosted):
    row = {**listed_row("acme/cars"), "host": "github.zhaw.ch"}
    check = checks_by_name(DatasetRepo(hosted), served([row]))["App installed"]
    assert check["ok"] is False
    assert check["message"].startswith("the server does not list acme/cars on github.com as a dataset")


def test_the_app_is_found_on_an_enterprise_host_by_host_and_path(tmp_path, linked, monkeypatch):
    reach_through(monkeypatch, tmp_path, "github.zhaw.ch")
    subprocess.run(
        ["git", "-C", str(linked), "remote", "set-url", "origin", "https://github.zhaw.ch/acme/cars.git"], check=True
    )
    rows = [{**listed_row("acme/cars"), "host": "github.zhaw.ch"}, listed_row("acme/cars", "unreachable", "no")]
    check = checks_by_name(DatasetRepo(linked), served(rows))["App installed"]
    assert check["ok"] is True


def test_a_listed_repository_the_server_cannot_read_says_why(hosted):
    listed = [listed_row("acme/cars", "unreachable", "The repository is private and no credential is assigned")]
    check = checks_by_name(DatasetRepo(hosted), served(listed))["App installed"]
    assert check["ok"] is False
    assert check["message"] == ("the server lists acme/cars but cannot read it: The repository is private and no "
                                "credential is assigned")


def test_the_app_check_says_nothing_was_checked_when_the_server_cannot_answer(hosted):
    check = checks_by_name(DatasetRepo(hosted))["App installed"]
    assert check["ok"] is None
    assert check["message"] == "the server is not reachable or not logged in; nothing checked"


def test_the_repository_list_is_asked_of_the_server_with_the_login(monkeypatch):
    asked = []
    listed = {"repositories": [{"path": "acme/cars", "roles": ["dataset"], "access": {"state": "assigned"}}]}

    class Session:
        def send(self, req_obj, headers=None):
            asked.append((req_obj._service, req_obj._action, req_obj.to_dict()))
            return _answer(listed)

    assert credentials.fetch_repository_list(Session()) == listed["repositories"]
    assert asked == [("repositories", "get_all", {})]


def test_the_repository_list_is_unavailable_without_a_login_or_when_refused(monkeypatch):
    class NoLogin:
        def send(self, req_obj, headers=None):
            raise MissingConfigError("CairnML host was not set")

    class Refused:
        def send(self, req_obj, headers=None):
            return _answer({}, ok=False, text="401 unauthorized")

    with pytest.raises(DatasetError, match="could not be asked"):
        credentials.fetch_repository_list(NoLogin())
    with pytest.raises(DatasetError, match="401 unauthorized"):
        credentials.fetch_repository_list(Refused())


def test_a_push_to_github_uses_the_servers_write_token_for_that_repository(linked, monkeypatch):
    from cairnml.datasets import repo as repo_module

    subprocess.run(["git", "-C", str(linked), "remote", "set-url", "origin", "https://github.com/acme/cars.git"], check=True)
    asked = []

    def server_token(repository, level):
        asked.append((repository, level))
        return GitToken("write-token", "app-user")

    monkeypatch.setattr(repo_module, "git_token", server_token)
    pusher = DatasetRepo(linked)._push_git()

    assert asked == [("https://github.com/acme/cars.git", "read_write")]
    assert pusher.token == "write-token"
    assert pusher.username == "app-user"
    assert "credential.helper" not in pusher._env().values()  # the server's token is sent, nothing else is involved


def test_a_push_to_an_enterprise_host_asks_the_server_for_its_token_too(linked, monkeypatch):
    from cairnml.datasets import repo as repo_module

    subprocess.run(
        ["git", "-C", str(linked), "remote", "set-url", "origin", "https://github.zhaw.ch/waep/cars.git"], check=True
    )
    asked = []

    def server_token(repository, level):
        asked.append((repository, level))
        return GitToken("write-token", "x-access-token")

    monkeypatch.setattr(repo_module, "git_token", server_token)

    assert DatasetRepo(linked)._push_git().token == "write-token"
    assert asked == [("https://github.zhaw.ch/waep/cars.git", "read_write")]


def test_a_push_to_a_remote_that_is_not_a_hosted_repository_asks_the_server_for_nothing(work, monkeypatch):
    """A local folder or file:// remote has no credential: the server is not asked, and the person's login is not used."""
    from cairnml.datasets import credentials as credentials_module

    monkeypatch.setattr(
        credentials_module, "_person_request", lambda *_args: pytest.fail("the server was asked for a token")
    )

    pusher = DatasetRepo(work)._push_git()

    assert pusher.token is None
    assert "credential.helper" in pusher._env().values()  # the person's own credential helpers are off


def test_a_refusal_to_add_the_new_repository_stops_the_create_with_the_reason(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_bytes(b"alpha")

    def refused(url, credential=None):
        raise DatasetError("the server did not add https://github.com/acme/cars.git as a dataset: no access")

    with pytest.raises(DatasetError, match="was created on GitHub, but the set-up stopped.*no access"):
        DatasetRepo.create(tmp_path / "new", "cars", source, create_remote=lambda name, private: "https://github.com/acme/cars.git",
                           register=refused, protect=False)
    assert not (tmp_path / "new").exists()


def test_adding_a_repository_asks_the_server_to_list_it_as_the_users_own_dataset(monkeypatch):
    asked = []

    class Session:
        def send(self, req_obj, headers=None):
            asked.append((req_obj._service, req_obj._action, req_obj.to_dict()))
            return _answer({"repository": {}})

    credentials.register_dataset("https://github.com/acme/cars.git", None, Session())

    assert asked == [("repositories", "add", {"url": "https://github.com/acme/cars.git", "role": "dataset"})]


def test_adding_a_repository_with_a_credential_sends_the_credential_it_is_read_with(monkeypatch):
    asked = []

    class Session:
        def send(self, req_obj, headers=None):
            asked.append(req_obj.to_dict())
            return _answer({"repository": {"id": "d1", "path": "acme/cars", "assignments": [{"credential": "cred-1"}]}})

    dataset = credentials.register_dataset("https://github.com/acme/cars.git", "cred-1", Session())
    assert asked == [{"url": "https://github.com/acme/cars.git", "role": "dataset", "credential": "cred-1"}]
    assert dataset["assignments"][0]["credential"] == "cred-1"


def test_the_credentials_of_the_person_are_listed_from_the_server(monkeypatch):
    class Session:
        def send(self, req_obj, headers=None):
            assert (req_obj._service, req_obj._action) == ("user_access", "get_all")
            return _answer({"credentials": [{"id": "c1", "name": "Team token", "type": "Token", "scope": "user"}]})

    assert credentials.list_credentials(Session()) == [{"id": "c1", "name": "Team token", "type": "Token", "scope": "user"}]


def test_a_remote_add_without_a_credential_warns_about_a_private_dataset(tmp_path, origin, storage):
    repo = DatasetRepo(tmp_path / "x")
    repo.init()
    repo.remote_add(str(origin), storage_url=str(storage), register=lambda url, credential=None: None)
    assert len(repo.warnings) == 1
    assert "cairnml repository assign" in repo.warnings[0] and "not public" in repo.warnings[0]


def test_a_remote_add_with_a_credential_passes_it_to_the_server(tmp_path, origin, storage):
    seen = []
    repo = DatasetRepo(tmp_path / "x")
    repo.init()
    repo.remote_add(str(origin), storage_url=str(storage), credential="c1",
                    register=lambda url, credential=None: seen.append((url, credential)),
                    check_access=lambda url, level: "token")
    assert seen == [(str(origin), "c1")]
    assert repo.warnings == []


def test_a_credential_that_cannot_read_the_repository_is_warned_about(tmp_path, origin, storage):
    repo = DatasetRepo(tmp_path / "x")
    repo.init()

    def unreadable(url, level):
        raise DatasetError("the server refused a token: no access")

    repo.remote_add(str(origin), storage_url=str(storage), credential="c1",
                    register=lambda url, credential=None: None, check_access=unreadable)
    assert len(repo.warnings) == 1 and "credential c1" in repo.warnings[0]


def test_a_person_without_a_login_is_told_why_datasets_need_one(monkeypatch):
    class NoLogin:
        def send(self, req_obj, headers=None):
            raise MissingConfigError("CairnML host was not set")

    with pytest.raises(DatasetError, match="datasets need a CairnML login"):
        credentials.fetch_person_git_token("https://github.com/acme/cars.git", "read", NoLogin())


def test_protection_problems_name_each_missing_setting():
    right = {
        'required_pull_request_reviews': {},
        'allow_force_pushes': {'enabled': False},
        'required_status_checks': {'contexts': ['verify']},
    }
    assert protection_problems(right) == []
    assert protection_problems({}) == [
        'pull requests are not required before merging',
    ]
    forced = dict(right, allow_force_pushes={'enabled': True}, required_status_checks={'checks': [{'context': 'lint'}]})
    assert protection_problems(forced) == ['force pushes are allowed']


def test_check_writes_a_manifest_with_modalities_labels_and_splits(first):
    from cairnml.datasets import footprint

    repo, _sha = first
    manifest = json.loads((repo.path / "manifest.json").read_text())
    assert manifest["schema_version"] == 1
    assert manifest["samples"] == 2
    assert manifest["splits"] == {"train": 2}
    assert manifest["modalities"] == {"file": "file"} and manifest["labels"] == {}
    assert footprint.verify(str(repo.path)) == []


# The local adapter: adapter.py at the top of the repository, no registry


CARS_CSV = b"id,split,file,class\n1,train,a.txt,sedan\n2,val,sub/b.txt,truck\n"

CSV_ADAPTER = (
    "import csv\n"
    "import os\n"
    "from cairnml.datasets import Adapter\n"
    "if os.environ.get('CAIRNML_TEST_MARK'):\n"  # proves whether the file was run (see the registry test)
    "    open(os.environ['CAIRNML_TEST_MARK'], 'w').close()\n"
    "class CarsCsv(Adapter):\n"
    "    modalities = {'file': 'file'}\n"
    "    labels = {'class': 'class'}\n"
    "    def run(self, source, writer):\n"
    "        with open(source / 'cars.csv', newline='') as handle:\n"
    "            for row in csv.DictReader(handle):\n"
    "                writer.add(row['id'], row['split'], {'file': row['file']}, {'class': row['class']})\n"
)


def local_dataset(work: Path, origin: Path, storage: Path, cache, adapter_source: str = CSV_ADAPTER) -> DatasetRepo:
    repo = DatasetRepo(work, cache=cache)
    connect(repo, origin, storage, adapter="local")
    write(work, "cars.csv", CARS_CSV)
    write(work, "a.txt", b"alpha")
    write(work, "sub/b.txt", b"bravo")
    (work / "adapter.py").write_text(adapter_source)
    return repo


def test_a_local_adapter_reads_a_csv_and_the_check_passes(work, origin, storage, cache):
    repo = local_dataset(work, origin, storage, cache)
    assert "adapter: local" in (work / "dataset.yaml").read_text()
    assert "registry" not in (work / "dataset.yaml").read_text()
    repo.add()
    lock = repo.check()
    digest = footprint.sha256_bytes((work / "adapter.py").read_bytes())
    assert lock["format"] == {"kind": "local", "name": "local", "adapter_sha256": digest}
    assert lock["samples"] == 2 and lock["labels"] == {"class": "class"}
    assert not [name for name in sys.modules if name.startswith("cairnml_local_adapter_")]  # nothing kept
    repo.commit("with a local adapter")
    assert repo.problems() == []
    tracked = subprocess.run(["git", "-C", str(work), "ls-files", "adapter.py"], capture_output=True, text=True)
    assert tracked.stdout.strip() == "adapter.py"


@pytest.mark.parametrize(
    "source, message",
    [
        ("def run(:\n", "local adapter 'adapter.py' cannot be loaded"),
        ("from cairnml.datasets import Adapter\nx = 1\n", "adapter.py must define exactly one Adapter class, found 0"),
        (
            CSV_ADAPTER.replace("row['class']", "row['colour']"),
            "local adapter 'adapter.py' could not read data/: KeyError",
        ),
        (
            CSV_ADAPTER.replace("{'file': row['file']}", "{'picture': row['file']}"),
            "local adapter 'adapter.py': .*modalities",
        ),
    ],
)
def test_a_broken_local_adapter_error_names_it(work, origin, storage, cache, source, message):
    repo = local_dataset(work, origin, storage, cache, adapter_source=source)
    repo.add()
    with pytest.raises(DatasetError, match=message):
        repo.check()


def test_checking_a_local_dataset_leaves_no_pycache_in_the_repository(work, origin, storage, cache):
    repo = local_dataset(work, origin, storage, cache)
    repo.add()
    repo.check()
    repo.commit("with a local adapter")
    assert not list(work.rglob("__pycache__"))
    assert "__pycache__" not in " ".join(repo.status()["untracked"])
    assert repo.problems() == []


def test_init_ignores_pycache_in_gitignore_and_dvcignore(work, origin, storage):
    connect(DatasetRepo(work), origin, storage)
    assert "__pycache__/" in (work / ".gitignore").read_text().splitlines()
    assert "__pycache__/" in (work / ".dvcignore").read_text().splitlines()


def test_a_local_adapter_writes_tabular_labels_without_json_text(work, origin, storage, cache):
    adapter = (
        "from cairnml.datasets import Adapter\n"
        "import csv\n"
        "class Greenhouse(Adapter):\n"
        "    modalities = {'table': 'table'}\n"
        "    labels = {'features': 'tabular', 'energy': 'number'}\n"
        "    def run(self, source, writer):\n"
        "        for row in csv.DictReader(open(source / 'cars.csv', newline='')):\n"
        "            features = {'temp': float(row['id']), 'plant': row['class']}\n"
        "            writer.add(row['id'], row['split'], {'table': row['file']}, {'features': features, 'energy': 12.5})\n"
    )
    repo = local_dataset(work, origin, storage, cache, adapter_source=adapter)
    repo.add()
    lock = repo.check()
    assert lock["labels"] == {"features": "tabular", "energy": "number"}
    manifest = json.loads((repo.path / "manifest.json").read_text())
    assert manifest["labels"] == {"features": "tabular", "energy": "number"}


def test_a_local_adapter_that_is_missing_is_named(work, origin, storage, cache):
    repo = local_dataset(work, origin, storage, cache)
    (work / "adapter.py").unlink()
    repo.add()
    with pytest.raises(DatasetError, match="local adapter 'adapter.py' is missing"):
        repo.check()


def test_an_edited_local_adapter_fails_the_footprint_check(work, origin, storage, cache):
    repo = local_dataset(work, origin, storage, cache)
    repo.add()
    repo.commit("first")
    (work / "adapter.py").write_text(CSV_ADAPTER + "# a later change\n")
    subprocess.run(["git", "-C", str(work), "commit", "-qam", "change the adapter by hand"], check=True)
    problems = repo.problems()
    assert any("was checked with another adapter.py" in p and "commit" in p for p in problems), problems
    with pytest.raises(DatasetError, match="another adapter.py"):
        repo.push()


def test_reading_a_local_dataset_with_get_does_not_run_its_adapter(first_local_work, origin, tmp_path, cache, monkeypatch):
    _repo, sha = first_local_work
    mark = tmp_path / "ran"
    monkeypatch.setenv("CAIRNML_TEST_MARK", str(mark))
    dataset = Dataset.get(str(origin), sha, cache=cache, record=False)
    assert (dataset.path / "a.txt").read_bytes() == b"alpha"
    assert not mark.exists()


@pytest.fixture
def first_local_work(work, origin, storage, cache):
    repo = local_dataset(work, origin, storage, cache)
    return repo, publish(repo, "first")


def test_init_with_the_local_adapter_writes_the_line_and_needs_no_registry(work, origin, storage):
    code = dataset_cli.cli(["init", "--path", str(work), "--adapter", "local"])
    assert code == 0
    config = (work / "dataset.yaml").read_text()
    assert "adapter: local\n" in config and "registry" not in config


def test_init_with_a_registry_and_the_local_adapter_is_refused(work, origin, storage):
    code = dataset_cli.cli(
        ["init", "--path", str(work), "--adapter", "local", "--registry", "https://x/y.git"]
    )
    assert code == 1
    assert not (work / "dataset.yaml").exists()


def test_init_with_a_registry_adapter_keeps_its_line_and_writes_no_registry(work, origin, storage):
    code = dataset_cli.cli(["init", "--path", str(work), "--adapter", "coco"])
    assert code == 0
    config = (work / "dataset.yaml").read_text()
    assert "adapter: coco\n" in config and "registry" not in config


def test_remote_add_asks_for_keys_at_read_write_and_builds_the_remote_from_the_prefix(work, origin):
    from cairnml.datasets.credentials import StorageKeys

    asked = []

    def keys(**kwargs):
        asked.append(kwargs)
        return StorageKeys(endpoint="http://store:9000", region="us-east-1", bucket="dataset",
                           prefix="dataset/c1/acme/cars", access_key="AK", secret_key="SK",
                           session_token="ST", expires_at="later")

    repo = DatasetRepo(work, keys=keys)
    repo.init()
    repo.remote_add(GITHUB_ORIGIN, register=lambda url, credential=None: None)

    assert asked == [{"repository": "acme/cars", "address": GITHUB_ORIGIN, "level": "read_write"}]
    assert repo.dvc.remote_url() == "s3://dataset/c1/acme/cars"


def test_remote_add_asks_for_the_keys_of_an_enterprise_address_with_its_full_address(work, tmp_path, monkeypatch):
    from cairnml.datasets.credentials import StorageKeys

    reach_through(monkeypatch, tmp_path, "github.zhaw.ch")
    asked = []

    def keys(**kwargs):
        asked.append(kwargs)
        return StorageKeys(endpoint="http://store:9000", region="us-east-1", bucket="dataset",
                           prefix="dataset/c1/@github.zhaw.ch/waep/cars", access_key="AK", secret_key="SK",
                           session_token="ST", expires_at="later")

    repo = DatasetRepo(work, keys=keys)
    repo.init()
    repo.remote_add("git@github.zhaw.ch:waep/cars.git", register=lambda url, credential=None: None)

    assert asked == [{"repository": "waep/cars", "address": "git@github.zhaw.ch:waep/cars.git", "level": "read_write"}]
    assert repo.dvc.remote_url() == "s3://dataset/c1/@github.zhaw.ch/waep/cars"


def test_remote_add_warns_when_the_signed_in_person_cannot_reach_the_repository(work, origin, storage, monkeypatch):
    from cairnml.datasets import repo as repo_module
    from cairnml.datasets.errors import DatasetError

    def refused(url, level):
        raise DatasetError("the server refused a token for " + url + ": no access")

    monkeypatch.setattr(repo_module, "fetch_person_git_token", refused)
    repo = DatasetRepo(work)
    repo.init()
    repo.remote_add(str(origin), storage_url=str(storage), credential="c1",
                    register=lambda url, credential=None: None)
    assert repo.storage() == "s3" and repo.git.remote_url() == str(origin)  # the set-up is kept; only a warning
    assert len(repo.warnings) == 1
    assert "not reachable with the credential c1" in repo.warnings[0]


def test_remote_add_has_no_warning_when_the_repository_is_reachable(work, origin, storage):
    repo = DatasetRepo(work)
    repo.init()
    repo.remote_add(str(origin), storage_url=str(storage), credential="c1", register=lambda url, credential=None: None,
                    check_access=lambda url, level: "token")
    assert repo.warnings == []


def test_commit_and_push_wait_for_the_remote(work, origin, storage):
    repo = DatasetRepo(work)
    repo.init()
    write(work, "a.txt", b"alpha")
    with pytest.raises(DatasetError, match="remote add"):
        repo.commit("too early")
    with pytest.raises(DatasetError, match="remote add"):
        repo.push()


def _answer(data=None, ok=True, text="OK"):
    """What Session.send returns: a CallResult with the data of the answer."""
    meta = ResponseMeta.from_raw_data(status_code=200 if ok else 400, text=text, endpoint="x.y")
    return CallResult(meta=meta, response_data=data or {})


def _failing_session(exc):
    class FailingSession:
        def send(self, req_obj, headers=None):
            raise exc

    return FailingSession()


LOGIN_HINT = "datasets need a CairnML login"


@pytest.mark.parametrize(
    "exc, hinted",
    [
        pytest.param(ConnectionError("Max retries exceeded: connection refused"), False, id="connection-refused"),
        pytest.param(ValueError("no JSON in the answer"), False, id="transport-bug"),
        pytest.param(
            LoginError("Device sign-in failed: no answer from https://example.org"), False, id="no-answer-from-host"
        ),
        pytest.param(
            NotSignedInError("This machine has no device key or token; run cairnml init to enrol it"), True, id="no-key"
        ),
        pytest.param(
            NotSignedInError("Device sign-in refused (error 401 from https://example.org): bad key"), True, id="refused"
        ),
        pytest.param(MissingConfigError("CairnML host was not set, check your configuration file"), True, id="host-not-set"),
    ],
)
def test_the_login_hint_only_for_a_person_who_is_not_signed_in(exc, hinted):
    failing = _failing_session(exc)

    with pytest.raises(DatasetError) as personal:
        credentials.fetch_person_git_token("https://github.com/acme/cars.git", "read", failing)
    assert (LOGIN_HINT in str(personal.value)) is hinted
    assert personal.value.__cause__ is exc

    with pytest.raises(DatasetError) as listing:
        credentials.fetch_repository_list(failing)
    assert (LOGIN_HINT in str(listing.value)) is hinted
    assert listing.value.__cause__ is exc
