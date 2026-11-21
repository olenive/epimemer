"""The settings file: `epimemer.toml` in the directory a command starts in.

The server and the `epimemer` CLI are separate processes that each read their
settings for themselves. A file both read is what lets a command typed in the
project directory reach the store the server writes to, with nothing repeated.
"""

from pathlib import Path

import pytest

from epimemer.cli import main
from epimemer.mcp.config import ConfigFileError, load_config


def _write(directory: Path, text: str) -> Path:
    path = directory / "epimemer.toml"
    path.write_text(text)
    return path


@pytest.fixture
def here(tmp_path, monkeypatch) -> Path:
    """An empty working directory, with nothing named in the environment."""
    for name in (
        "EPIMEMER_CONFIG",
        "EPIMEMER_STORAGE_BACKEND",
        "EPIMEMER_SURREALDB_URL",
        "EPIMEMER_SQLITE_DIR",
        "EPIMEMER_GRAPH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestWhatTheFileSupplies:
    def test_no_file_leaves_the_defaults(self, here):
        config = load_config()

        assert config.storage_backend == "memory"
        assert config.settings_file == ""

    def test_a_file_in_the_working_directory_names_where_the_graph_lives(self, here):
        path = _write(
            here,
            'storage_backend = "surrealdb"\n'
            'surrealdb_url = "ws://localhost:8123/rpc"\n'
            'surrealdb_namespace = "games"\n'
            'graph = "tactics"\n',
        )

        config = load_config()

        assert config.storage_backend == "surrealdb"
        assert config.surrealdb_url == "ws://localhost:8123/rpc"
        assert config.surrealdb_namespace == "games"
        assert config.graph == "tactics"
        assert config.settings_file == str(path)

    def test_the_environment_wins_over_the_file(self, here, monkeypatch):
        _write(here, 'storage_backend = "sqlite"\ngraph = "from-the-file"\n')
        monkeypatch.setenv("EPIMEMER_GRAPH", "from-the-environment")

        config = load_config()

        assert config.storage_backend == "sqlite"
        assert config.graph == "from-the-environment"

    def test_epimemer_config_names_a_file_somewhere_else(self, here, tmp_path, monkeypatch):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        named = elsewhere / "settings.toml"
        named.write_text('graph = "named"\n')
        # The file in the working directory is passed over once another is named.
        _write(here, 'graph = "found"\n')
        monkeypatch.setenv("EPIMEMER_CONFIG", str(named))

        config = load_config()

        assert config.graph == "named"
        assert config.settings_file == str(named)


class TestWhatTheFileRefuses:
    """A file found in a directory decides where a graph lives and nothing
    else. Credentials, approvals and policy stay in the environment, so a
    directory somebody else wrote cannot supply them."""

    def test_a_setting_that_belongs_in_the_environment(self, here):
        _write(here, 'surrealdb_pass = "hunter2"\napproved_agents = "critic"\n')

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        message = str(refused.value)
        assert "EPIMEMER_SURREALDB_PASS" in message
        assert "EPIMEMER_APPROVED_AGENTS" in message
        # Every problem at once, and never the value.
        assert "hunter2" not in message

    def test_a_key_that_is_no_setting_at_all(self, here):
        _write(here, 'grpah = "tactics"\n')

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        assert "grpah" in str(refused.value)
        assert "graph" in str(refused.value)

    def test_a_value_that_is_not_text(self, here):
        _write(here, "graph = 7\n")

        with pytest.raises(ConfigFileError, match="graph"):
            load_config()

    def test_a_file_that_is_not_toml(self, here):
        path = _write(here, "graph = \n")

        with pytest.raises(ConfigFileError, match=str(path)):
            load_config()

    def test_a_named_file_that_is_missing(self, here, monkeypatch):
        monkeypatch.setenv("EPIMEMER_CONFIG", str(here / "absent.toml"))

        with pytest.raises(ConfigFileError, match="absent.toml"):
            load_config()


class TestTheCommandLineReadsIt:
    def test_a_command_in_the_project_directory_reaches_the_servers_store(self, here, capsys):
        graphs = here / "graphs"
        _write(here, f'storage_backend = "sqlite"\nsqlite_dir = "{graphs}"\ngraph = "tactics"\n')

        code = main(["agents", "confirm", "Game Dev Judge"])

        captured = capsys.readouterr()
        assert code == 0, captured.err
        assert (graphs / "tactics.sqlite").exists()

        main(["agents", "list"])

        assert "Game Dev Judge" in capsys.readouterr().out

    def test_a_file_naming_the_in_memory_store_counts_as_naming_a_backend(self, here, capsys):
        _write(here, 'storage_backend = "memory"\n')

        code = main(["agents", "confirm", "critic"])

        err = capsys.readouterr().err
        assert code == 2
        assert "No storage backend is named" not in err

    def test_with_nothing_named_the_refusal_offers_the_file(self, here, capsys):
        code = main(["agents", "confirm", "critic"])

        err = capsys.readouterr().err
        assert code == 2
        assert "No storage backend is named" in err
        assert "epimemer.toml" in err

    def test_a_file_the_loader_refuses_is_reported_plainly(self, here, capsys):
        _write(here, 'grpah = "tactics"\n')

        code = main(["agents", "list"])

        captured = capsys.readouterr()
        assert code == 2
        assert "grpah" in captured.err
        assert "Traceback" not in captured.err
