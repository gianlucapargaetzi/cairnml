"""The commands the examples and the documentation use must exist: a command dropped by accident fails here, not for a reader."""
import pytest

from cairnml.cli.dataset.__main__ import cli

COMMANDS = ["init", "remote add", "clone", "status", "add", "check", "commit", "doctor", "push", "get", "create", "list", "cache"]


@pytest.mark.parametrize("command", COMMANDS)
def test_the_dataset_command_exists(command, capsys):
    with pytest.raises(SystemExit) as exit_:
        cli(command.split() + ["--help"])
    assert exit_.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_create_on_another_host_makes_its_local_folder_from_the_repository_name_only(tmp_path, monkeypatch, capsys):
    """The name HOST/OWNER/NAME goes to create as it is; the local folder is called after the repository alone."""
    from cairnml.cli.dataset import __main__ as dataset_cli

    seen = {}

    def fake_create(path, name, source, **kwargs):
        seen.update(path=path, name=name)
        return {
            "url": "https://github.zhaw.ch/waep/cars.git", "where": "s3://x", "commit": "c" * 40, "branch": "main",
            "warnings": [], "protection": None,
        }

    monkeypatch.setattr(dataset_cli.DatasetRepo, "create", staticmethod(fake_create))

    dataset_cli.cli(["create", "github.zhaw.ch/waep/cars", "--from", str(tmp_path)])

    assert seen == {"path": "cars", "name": "github.zhaw.ch/waep/cars"}
