"""The settings files: `epimemer.toml` in the directory a command starts in,
and the user's own under their home directory.

The server and the `epimemer` CLI are separate processes that each read their
settings for themselves. A file both read is what lets a command typed in the
project directory reach the store the server writes to, with nothing repeated.
The user's file holds what is the same for every project on the machine.
"""

from pathlib import Path

import pytest

from epimemer.cli import main
from epimemer.mcp.config import (
    ConfigFileError,
    ServerConfig,
    load_config,
    resolve_backup_destination,
    resolve_log_file,
)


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
        "EPIMEMER_LOG_FILE",
        "EPIMEMER_BACKUP_DESTINATION",
        "EPIMEMER_BACKUP_KEEP",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def user_file(here, tmp_path_factory, monkeypatch) -> Path:
    """The user's own settings file, empty until a test writes to it."""
    path = tmp_path_factory.mktemp("home") / "config.toml"
    path.write_text("")
    monkeypatch.setenv("EPIMEMER_USER_CONFIG", str(path))
    return path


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


class TestTheUsersOwnFile:
    """What is the same for every project on a machine is written once."""

    def test_it_holds_settings_a_projects_file_is_refused(self, user_file):
        user_file.write_text(
            'backup_destination = "/var/backups/epimemer"\n'
            "backup_keep = 10\n"
            "viz_enabled = false\n"
            'approved_agents = ["critic", "editor"]\n'
        )

        config = load_config()

        assert config.backup_destination == "/var/backups/epimemer"
        assert config.backup_keep == 10
        assert config.viz_enabled is False
        assert config.approved_agents == ["critic", "editor"]
        assert config.user_settings_file == str(user_file)

    def test_the_projects_file_wins_over_it(self, here, user_file):
        user_file.write_text('storage_backend = "sqlite"\ngraph = "everything"\n')
        _write(here, 'graph = "tactics"\n')

        config = load_config()

        assert config.storage_backend == "sqlite"
        assert config.graph == "tactics"

    def test_the_environment_wins_over_it(self, user_file, monkeypatch):
        user_file.write_text("backup_keep = 10\n")
        monkeypatch.setenv("EPIMEMER_BACKUP_KEEP", "3")

        assert load_config().backup_keep == 3

    def test_it_is_found_under_the_home_directory(self, here, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".epimemer").mkdir(parents=True)
        found = home / ".epimemer" / "config.toml"
        found.write_text("backup_keep = 4\n")
        monkeypatch.delenv("EPIMEMER_USER_CONFIG")
        monkeypatch.setenv("HOME", str(home))

        config = load_config()

        assert config.backup_keep == 4
        assert config.user_settings_file == str(found)

    def test_with_no_file_under_the_home_directory_nothing_is_read(
        self, here, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("EPIMEMER_USER_CONFIG")
        monkeypatch.setenv("HOME", str(tmp_path))

        assert load_config().user_settings_file == ""

    def test_credentials_stay_in_the_environment(self, user_file):
        user_file.write_text(
            'surrealdb_user = "admin"\nsurrealdb_pass = "hunter2"\npostgres_dsn = "postgresql://x"\n'
        )

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        message = str(refused.value)
        assert "EPIMEMER_SURREALDB_USER" in message
        assert "EPIMEMER_SURREALDB_PASS" in message
        assert "EPIMEMER_POSTGRES_DSN" in message
        assert "hunter2" not in message

    def test_a_value_of_the_wrong_kind_is_named_without_its_value(self, user_file):
        user_file.write_text('backup_keep = "plenty"\nstorage_backend = "sqllite"\n')

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        message = str(refused.value)
        assert "`backup_keep` must be a whole number" in message
        assert '`storage_backend` must be one of "memory"' in message
        assert "plenty" not in message
        assert "sqllite" not in message

    def test_a_named_file_that_is_missing(self, here, monkeypatch):
        monkeypatch.setenv("EPIMEMER_USER_CONFIG", str(here / "absent.toml"))

        with pytest.raises(ConfigFileError, match="EPIMEMER_USER_CONFIG"):
            load_config()

    def test_a_projects_file_is_pointed_at_it(self, here):
        _write(here, 'backup_destination = "s3://somebody-elses-bucket"\n')

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        message = str(refused.value)
        assert "~/.epimemer/config.toml" in message
        assert "EPIMEMER_BACKUP_DESTINATION" in message


class TestTheLogFile:
    """One line in the user's file gives every project its own log."""

    def test_the_placeholder_becomes_the_graph_the_server_opens(self, here, user_file):
        user_file.write_text('log_file = "/tmp/epimemer-{graph}.log"\n')
        _write(here, 'storage_backend = "sqlite"\ngraph = "tactics"\n')

        assert resolve_log_file(load_config()) == "/tmp/epimemer-tactics.log"

    @pytest.mark.parametrize(
        ("settings", "opened"),
        [
            ({"storage_backend": "surrealdb", "surrealdb_database": "notes"}, "notes"),
            ({"storage_backend": "sqlite", "surrealdb_database": "notes"}, "default"),
            ({"storage_backend": "surrealdb", "graph": "tactics"}, "tactics"),
        ],
    )
    def test_with_no_graph_named_it_is_the_one_the_backend_falls_back_to(self, settings, opened):
        config = ServerConfig(log_file="/tmp/{graph}.log", **settings)

        assert resolve_log_file(config) == f"/tmp/{opened}.log"

    def test_a_graph_name_the_backend_would_refuse_shapes_no_path(self):
        config = ServerConfig(log_file="/tmp/{graph}.log", graph="../../etc/passwd")

        assert resolve_log_file(config) == "/tmp/{graph}.log"

    def test_a_leading_tilde_is_the_users_home(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/somebody")
        config = ServerConfig(log_file="~/logs/{graph}.log", graph="tactics")

        assert resolve_log_file(config) == "/home/somebody/logs/tactics.log"

    def test_no_log_file_stays_none(self):
        assert resolve_log_file(ServerConfig()) is None


class TestTheBackupDestination:
    def test_a_leading_tilde_is_the_users_home(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/somebody")
        config = ServerConfig(backup_destination="~/.epimemer-backups/")

        assert resolve_backup_destination(config) == "/home/somebody/.epimemer-backups/"

    def test_a_bucket_is_left_as_it_is(self):
        config = ServerConfig(backup_destination="s3://bucket/epimemer")

        assert resolve_backup_destination(config) == "s3://bucket/epimemer"

    def test_none_configured_stays_none(self):
        assert resolve_backup_destination(ServerConfig()) is None


async def test_a_server_started_by_the_suite_reads_no_file_of_the_developers(started_deps):
    """Both files it read are the empty ones the suite names.

    The developer's own may name a real graph and a real backup directory.
    """
    config = started_deps["config"]

    assert Path(config.settings_file).read_text() == ""
    assert Path(config.user_settings_file).read_text() == ""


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


class TestStrictFileValidation:
    @pytest.mark.parametrize(
        ("line", "key"),
        [
            ("read_budget_chars = true\n", "read_budget_chars"),
            ("read_budget_chars = 0\n", "read_budget_chars"),
            ("read_budget_window_seconds = -5\n", "read_budget_window_seconds"),
            ("backup_keep = true\n", "backup_keep"),
            ("backup_keep = 0\n", "backup_keep"),
            ("tool_timeout_seconds = nan\n", "tool_timeout_seconds"),
            ("tool_timeout_seconds = inf\n", "tool_timeout_seconds"),
            ("tool_timeout_seconds = 0\n", "tool_timeout_seconds"),
            ("importance_step = inf\n", "importance_step"),
            ("viz_port = 8765.0\n", "viz_port"),
            ("deferral_first_wait = 0\n", "deferral_first_wait"),
            ("merge_undo_depth = 0\n", "merge_undo_depth"),
        ],
    )
    def test_strict_types_and_constraints_refuse_without_leaking_values(self, user_file, line, key):
        user_file.write_text(line)

        with pytest.raises(ConfigFileError) as refused:
            load_config()

        assert key in str(refused.value)

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf"), float("-inf")])
    def test_server_config_rejects_invalid_tool_timeout(self, bad):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ServerConfig(tool_timeout_seconds=bad)
