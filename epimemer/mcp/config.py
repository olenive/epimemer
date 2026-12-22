"""Server configuration and provider factory functions.

ServerConfig reads from environment variables (EPIMEMER_ prefix) and from two
settings files: the user's own, for any setting but credentials, and a
project's, for the few settings that say where a graph lives.
Factory functions create storage and embedding providers based on the config.
"""

import math
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import UnionType
from typing import Annotated, Literal, Union, get_args, get_origin

from pydantic import (
    BaseModel,
    Field,
    PositiveInt,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo

from epimemer.core.advisories import WarningPolicy
from epimemer.embeddings.protocol import EmbeddingProvider
from epimemer.storage.protocol import (
    DEFAULT_DEFERRAL_CAP,
    DEFAULT_DEFERRAL_FIRST_WAIT,
    DEFAULT_MERGE_CYCLE_LIMIT,
    DEFAULT_MERGE_UNDO_DEPTH,
    MAX_DEFERRAL_CAP,
    DeferralSettings,
    MergeSettings,
    StorageBackend,
    validate_graph_name,
)

# Recording retrieval is on by default. Defined here rather than inline on the
# field so `tools.search` can share the constant instead of keeping a second
# copy that can drift out of step with the config.
DEFAULT_RECORD_RETRIEVAL = True

# How much of the gap to its bound one `judge_importance` call closes: to 1.0
# when raising, to 0.0 when lowering. Shared with `tools.judge_importance` for
# the same reason as the flag above.
DEFAULT_IMPORTANCE_STEP = 0.25


class ServerConfig(BaseModel):
    """Configuration for the Epimemer MCP server."""

    storage_backend: Literal["memory", "surrealdb", "sqlite", "postgres"] = "memory"
    surrealdb_url: str = "ws://localhost:8000/rpc"
    surrealdb_user: str = "root"
    surrealdb_pass: str = "root"
    surrealdb_namespace: str = "epimemer"
    # The graph a SurrealDB server lands on when nothing names one.
    # **Deliberately a name nobody would give a real graph**: a default that is
    # also a real graph's name lets a server started without `EPIMEMER_GRAPH`
    # write into somebody's actual data and look like it had worked. A default
    # that lands somewhere empty is wrong in a way you notice.
    surrealdb_database: str = "default"
    # `EPIMEMER_GRAPH`: the graph to open, on any backend. On SurrealDB it
    # overrides `surrealdb_database`; elsewhere the default is `default`.
    # Empty means *unset*, not a graph named "". Set it per server: the active
    # graph is process state, so `use_graph` lasts only as long as the process
    # and a client reconnect lands back on whatever this resolves to.
    graph: str = ""
    # The directory the sqlite backend keeps its graphs in, one `<graph>.sqlite`
    # file each, created on first use. A tilde is expanded. Under the user's
    # home rather than the working directory because an MCP client chooses the
    # working directory, and a graph that lands wherever the client happened to
    # start the server is a graph nobody can find again.
    sqlite_dir: str = "~/.epimemer/graphs"
    # The database the postgres backend keeps its graphs in, one schema per
    # graph: anything libpq accepts, a URL or `key=value` pairs, so `sslmode`,
    # a connection timeout and a password file work without Epimemer knowing
    # about them. Empty by default and refused when the backend is selected,
    # because a server's database has no local place to default to.
    postgres_dsn: str = ""
    # The project's settings file this configuration was read from, empty
    # when there was none. Carried so the server's log and a refusal can name
    # it.
    settings_file: str = ""
    # The user's own settings file, on the same terms.
    user_settings_file: str = ""

    embedding_provider: Literal["sentence-transformers", "mock"] = "sentence-transformers"
    embedding_model_id: str = "all-MiniLM-L6-v2"
    embedding_dimension: int = 384

    segmentation_strategy: Literal["paragraph", "semantic"] = "paragraph"

    reflect_threshold: int = 10

    # How many reflect rounds a `never_retrieved` nominee deferred for the first
    # time waits before it is offered again, and the longest any later wait
    # grows to: each deferral doubles the wait, up to the cap. Process defaults
    # on the reflect threshold's pattern, which a graph overrides with
    # `configure_deferral`.
    deferral_first_wait: int = DEFAULT_DEFERRAL_FIRST_WAIT
    deferral_cap: int = DEFAULT_DEFERRAL_CAP

    # How far back along a chain of merges a graph keeps what a reversal needs,
    # and how many merge-and-reverse cycles a node may have behind it before
    # the next merge refuses. Process defaults on the reflect threshold's
    # pattern, which a graph overrides with `configure_merge`.
    merge_undo_depth: int = DEFAULT_MERGE_UNDO_DEPTH
    merge_cycle_limit: int = DEFAULT_MERGE_CYCLE_LIMIT

    # Stores into a graph before the response suggests backing it up, on the
    # reflect threshold's pattern: process default here, per-graph override on
    # the backend, one pure `resolve_backup_threshold`. Higher than the reflect
    # threshold because the two answer different questions — reflect is
    # housekeeping a graph wants often, and a backup is an act with a
    # destination and a cost.
    backup_threshold: int = 50

    # Where `backup_graph` writes: a local path, a `gs://` URL or an `s3://`
    # URL. **The tool takes no path of its own**, and this is why: an agent
    # acting on a backup prompt should not be choosing where a graph goes.
    # `None` means no destination is configured, and the tool refuses naming
    # this variable rather than inventing somewhere to write.
    backup_destination: str | None = None

    # How many dated bundles per graph to leave in `backup_destination` after a
    # backup writes. `None` keeps everything, and that is the default because
    # deleting a backup has to be asked for: a retention policy nobody set
    # should never be the reason a bundle is gone.
    #
    # A process setting like the destination it governs, so there is no
    # per-graph override and no MCP tool to set it. Retention is a property of
    # the folder or bucket, which one server fills for every graph it opens, and
    # an agent that could raise the count could also lower it to 1.
    backup_keep: int | None = None

    tool_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    read_budget_chars: PositiveInt = 500_000
    read_budget_window_seconds: PositiveInt = 3600

    # Agent ids the user admits to every graph this server opens
    # (REVIEW_MODE.md §2.3). This is the approval channel for clients
    # that cannot elicit **and** for the embedded backend, where the
    # `epimemer agents confirm` CLI cannot help: a second `mem://` connection is
    # a separate store, so the CLI would write approvals into a
    # store this process will never read. Empty means every claim_agent is
    # refused until a user answers an elicitation — which is the right default,
    # since an agent that could admit its own id would be asserting its own
    # identity (§2.2).
    approved_agents: list[str] = []

    # The process default for *must a write name a judge?* (REVIEW_MODE.md
    # §3.3.1). Off, because blank means **unknown** and for many graphs it
    # genuinely does not matter who judged; a user who wants every write tied to
    # an agent or a person turns it on here or per graph.
    #
    # Not an MCP tool, and that is the whole reason it lives in config: a gate
    # the agent can open is decoration. Turning it on without approving an id
    # first refuses every write, which is why the refusal says so.
    require_judge: bool = False

    # The client conversation this server serves, one of the four parts of the
    # seat a judge is confirmed in (REVIEW_MODE.md §2.6). None means the client
    # did not say, and a claim then asks the user every time a new server
    # process starts.
    client_session_id: str | None = None

    # Where a client hook records which model is behind each conversation,
    # one small file per session id, written by `epimemer client-state
    # record`. The server cannot see the model, so this directory is how it
    # learns it. A leading `~` is expanded where the file is read.
    client_state_dir: str = "~/.epimemer/client-state"

    # Whether `search` stamps `retrieved_at` on what it returns. Costs one
    # write per returned node; turning it off makes `never_retrieved` blind, so
    # archival nomination stops being able to tell used nodes from stale ones.
    record_retrieval: bool = DEFAULT_RECORD_RETRIEVAL

    # Asymptotic step applied by the `judge_importance` tool. Nothing lowers
    # importance on a clock — a judgment ages, it does not erode.
    importance_step: float = DEFAULT_IMPORTANCE_STEP

    # The process default for what to do about advisories, which a graph
    # overrides with `configure_warnings`. **No environment variable**, and that
    # is a decision rather than an omission: `by_kind` is a map, an env var is
    # one string, and a hand-rolled parser for it would be a second syntax for a
    # setting the tool already expresses properly. A deployment that wants a
    # different default constructs `ServerConfig` with one.
    warning_policy: WarningPolicy = WarningPolicy()

    log_level: str = "INFO"
    # `{graph}` in the path stands for the graph the server opens, so one line
    # in the user's settings file gives every project its own log. Read it
    # through `resolve_log_file`.
    log_file: str | None = None

    viz_enabled: bool = True
    viz_host: str = "127.0.0.1"
    viz_port: int = 8765
    viz_autospawn: bool = True

    @field_validator("approved_agents", mode="before")
    @classmethod
    def _split_ids(cls, value):
        """Accept a comma-separated string, because an env var is one string.

        Whitespace around an id is the user's formatting, not part of the id —
        an id that differs from the approved one by a space refuses every claim
        and gives no clue why.
        """
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("backup_keep")
    @classmethod
    def _at_least_one(cls, value):
        """Zero would delete every backup the moment one was written.

        Refused at load rather than clamped, because `EPIMEMER_BACKUP_KEEP=0`
        is a user who meant something Epimemer cannot do. Leaving the variable
        unset is how you keep everything.
        """
        if value is not None and value < 1:
            raise ValueError(
                f"EPIMEMER_BACKUP_KEEP must be at least 1, got {value}. "
                f"Unset it to keep every backup."
            )
        return value

    @model_validator(mode="after")
    def _deferral_waits_make_sense(self):
        """A first wait of zero is no wait, a cap below it caps nothing, and a
        cap past `MAX_DEFERRAL_CAP` amounts to never reviewing the node again.

        Refused at load, on `backup_keep`'s terms: the user meant something the
        doubling rule cannot do, and clamping it would hide that.
        """
        if self.deferral_first_wait < 1:
            raise ValueError(
                f"EPIMEMER_DEFERRAL_FIRST_WAIT must be at least 1 reflect round, "
                f"got {self.deferral_first_wait}."
            )
        if self.deferral_cap < self.deferral_first_wait:
            raise ValueError(
                f"EPIMEMER_DEFERRAL_CAP ({self.deferral_cap}) must be at least "
                f"EPIMEMER_DEFERRAL_FIRST_WAIT ({self.deferral_first_wait}): the cap "
                f"is the longest a wait may grow to, so it cannot be shorter than "
                f"the first one."
            )
        if self.deferral_cap > MAX_DEFERRAL_CAP:
            raise ValueError(
                f"EPIMEMER_DEFERRAL_CAP must be at most {MAX_DEFERRAL_CAP} reflect "
                f"rounds, got {self.deferral_cap}: a deferral promises the node is "
                f"reviewed again, and a longer cap amounts to never."
            )
        return self

    @model_validator(mode="after")
    def _merge_settings_make_sense(self):
        """The same floors `configure_merge` enforces on a graph's override.

        Refused at load, on `backup_keep`'s terms: the user meant something a
        merge cannot do, and clamping it would hide that.
        """
        if self.merge_undo_depth < 1:
            raise ValueError(
                f"EPIMEMER_MERGE_UNDO_DEPTH must be at least 1, got "
                f"{self.merge_undo_depth}: the merge being made is level 1, so a "
                f"lower bound would capture what a reversal needs and discard it "
                f"in the same call."
            )
        if self.merge_cycle_limit < 1:
            raise ValueError(
                f"EPIMEMER_MERGE_CYCLE_LIMIT must be at least 1, got "
                f"{self.merge_cycle_limit}: zero refuses every merge of a node that "
                f"has ever been un-merged, including the first ordinary correction."
            )
        return self


def deferral_defaults(config: ServerConfig) -> DeferralSettings:
    """The process defaults a graph's deferral overrides fall back to."""
    return DeferralSettings(first_wait=config.deferral_first_wait, cap=config.deferral_cap)


def merge_defaults(config: ServerConfig) -> MergeSettings:
    """The process defaults a graph's merge overrides fall back to."""
    return MergeSettings(undo_depth=config.merge_undo_depth, cycle_limit=config.merge_cycle_limit)


# The environment variable each setting is read from.
ENV_VARIABLES = {
    "storage_backend": "EPIMEMER_STORAGE_BACKEND",
    "surrealdb_url": "EPIMEMER_SURREALDB_URL",
    "surrealdb_user": "EPIMEMER_SURREALDB_USER",
    "surrealdb_pass": "EPIMEMER_SURREALDB_PASS",
    "surrealdb_namespace": "EPIMEMER_SURREALDB_NAMESPACE",
    "surrealdb_database": "EPIMEMER_SURREALDB_DATABASE",
    "sqlite_dir": "EPIMEMER_SQLITE_DIR",
    "postgres_dsn": "EPIMEMER_POSTGRES_DSN",
    "graph": "EPIMEMER_GRAPH",
    "embedding_provider": "EPIMEMER_EMBEDDING_PROVIDER",
    "embedding_model_id": "EPIMEMER_EMBEDDING_MODEL_ID",
    "embedding_dimension": "EPIMEMER_EMBEDDING_DIMENSION",
    "segmentation_strategy": "EPIMEMER_SEGMENTATION_STRATEGY",
    "reflect_threshold": "EPIMEMER_REFLECT_THRESHOLD",
    "deferral_first_wait": "EPIMEMER_DEFERRAL_FIRST_WAIT",
    "deferral_cap": "EPIMEMER_DEFERRAL_CAP",
    "merge_undo_depth": "EPIMEMER_MERGE_UNDO_DEPTH",
    "merge_cycle_limit": "EPIMEMER_MERGE_CYCLE_LIMIT",
    "backup_threshold": "EPIMEMER_BACKUP_THRESHOLD",
    "backup_destination": "EPIMEMER_BACKUP_DESTINATION",
    "backup_keep": "EPIMEMER_BACKUP_KEEP",
    "approved_agents": "EPIMEMER_APPROVED_AGENTS",
    "require_judge": "EPIMEMER_REQUIRE_JUDGE",
    "record_retrieval": "EPIMEMER_RECORD_RETRIEVAL",
    "importance_step": "EPIMEMER_IMPORTANCE_STEP",
    "tool_timeout_seconds": "EPIMEMER_TOOL_TIMEOUT_SECONDS",
    "read_budget_chars": "EPIMEMER_READ_BUDGET_CHARS",
    "read_budget_window_seconds": "EPIMEMER_READ_BUDGET_WINDOW_SECONDS",
    "log_level": "EPIMEMER_LOG_LEVEL",
    "log_file": "EPIMEMER_LOG_FILE",
    "viz_enabled": "EPIMEMER_VIZ_ENABLED",
    "viz_host": "EPIMEMER_VIZ_HOST",
    "viz_port": "EPIMEMER_VIZ_PORT",
    "viz_autospawn": "EPIMEMER_VIZ_AUTOSPAWN",
    "client_state_dir": "EPIMEMER_CLIENT_STATE_DIR",
}

SETTINGS_FILE_NAME = "epimemer.toml"

# The user's own settings file, under their home directory.
USER_SETTINGS_FILE = ".epimemer/config.toml"

# What a project's settings file may name: where the graph lives, and nothing
# else. The file is found in whatever directory a command starts in, which may
# be one somebody else wrote, so credentials, approved judges and policy stay
# where only the person running the server can put them.
PROJECT_FILE_SETTINGS = (
    "storage_backend",
    "surrealdb_url",
    "surrealdb_namespace",
    "sqlite_dir",
    "graph",
)

# Read from the environment alone. A settings file gets copied, synced and
# pasted into a question, and a password should be in none of those.
ENVIRONMENT_ONLY = ("surrealdb_user", "surrealdb_pass", "postgres_dsn")

# What the user's own settings file may name: everything else. Only the user
# writes under their home directory, so what a project's file is refused is
# safe here.
USER_FILE_SETTINGS = tuple(name for name in ENV_VARIABLES if name not in ENVIRONMENT_ONLY)


class ConfigFileError(ValueError):
    """A settings file that cannot be used, with every reason in the message."""


def settings_file_path(environ: Mapping[str, str], directory: Path) -> Path | None:
    """The project's settings file to read: the one `EPIMEMER_CONFIG` names,
    else `epimemer.toml` in `directory`, else none.

    A named file that is missing is refused. A server that quietly fell back
    to its defaults would open the in-memory store and look like it worked.
    """
    named = environ.get("EPIMEMER_CONFIG")
    if named:
        path = Path(named).expanduser()
        if not path.is_file():
            raise ConfigFileError(f"EPIMEMER_CONFIG names {named!r}, which is not a file.")
        return path
    path = directory / SETTINGS_FILE_NAME
    return path if path.is_file() else None


def user_settings_file_path(environ: Mapping[str, str], home: Path) -> Path | None:
    """The user's settings file to read: the one `EPIMEMER_USER_CONFIG` names,
    else `.epimemer/config.toml` under `home`, else none.

    A named file that is missing is refused, as a project's is.
    """
    named = environ.get("EPIMEMER_USER_CONFIG")
    if named:
        path = Path(named).expanduser()
        if not path.is_file():
            raise ConfigFileError(f"EPIMEMER_USER_CONFIG names {named!r}, which is not a file.")
        return path
    path = home / USER_SETTINGS_FILE
    return path if path.is_file() else None


def _expected(annotation, metadata: tuple = ()) -> str:
    """What a value of this type looks like in a settings file, in words."""
    origin = get_origin(annotation)
    present = [part for part in get_args(annotation) if part is not type(None)]
    if origin is Literal:
        return "one of " + ", ".join(f'"{choice}"' for choice in present)
    if origin in (Union, UnionType):
        return _expected(present[0], metadata)
    if origin is list:
        return "a list of names in quotes"
    positive = any(getattr(meta, "gt", None) == 0 for meta in metadata)
    if annotation is int and positive:
        return "a positive whole number"
    if annotation is float and positive:
        return "a positive number"
    return {
        str: "text in quotes",
        bool: "true or false",
        int: "a whole number",
        float: "a number",
    }[annotation]


def _field_type(field: FieldInfo):
    """The field's annotation together with any Pydantic constraint metadata."""
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]
    return field.annotation


def _fits(field: FieldInfo, value: object) -> bool:
    """Whether a value from a settings file can be this setting."""
    if isinstance(value, float) and not math.isfinite(value):
        return False
    # A list setting also reads one comma-separated string, as its variable does.
    if get_origin(field.annotation) is list and isinstance(value, str):
        return True
    try:
        TypeAdapter(_field_type(field)).validate_python(value, strict=True)
    except ValidationError:
        return False
    return True


def read_settings_file(path: Path, allowed: tuple[str, ...]) -> dict:
    """The settings `path` names, refused whole if any line of it is wrong.

    `allowed` is what this file may name: `PROJECT_FILE_SETTINGS` or
    `USER_FILE_SETTINGS`. The message names keys and never values: a password
    put here by mistake should not travel on into a log.
    """
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as unreadable:
        raise ConfigFileError(f"{path} could not be read: {unreadable}") from unreadable
    problems = []
    for key, value in data.items():
        if key in allowed:
            field = ServerConfig.model_fields[key]
            if not _fits(field, value):
                problems.append(
                    f"`{key}` must be {_expected(field.annotation, tuple(field.metadata))}"
                )
        elif key in USER_FILE_SETTINGS:
            problems.append(
                f"`{key}` is not read from a project's settings file; set it in "
                f"~/{USER_SETTINGS_FILE}, or set {ENV_VARIABLES[key]} in the environment"
            )
        elif key in ENV_VARIABLES:
            problems.append(
                f"`{key}` is not read from a settings file; set {ENV_VARIABLES[key]} "
                f"in the environment"
            )
        else:
            problems.append(f"`{key}` is not a setting")
    if not problems:
        try:
            ServerConfig(**data)
        except ValidationError as invalid:
            seen: set[str] = set()
            for err in invalid.errors():
                loc = err.get("loc") or ()
                if loc:
                    issue = f"`{loc[0]}` has an invalid value"
                else:
                    keys = ", ".join(f"`{key}`" for key in sorted(data))
                    issue = f"invalid setting values for {keys}"
                if issue not in seen:
                    seen.add(issue)
                    problems.append(issue)
    if problems:
        holds = (
            f"A project's settings file says where the graph lives, with these "
            f"keys: {', '.join(PROJECT_FILE_SETTINGS)}."
            if allowed == PROJECT_FILE_SETTINGS
            else "The user's settings file holds any setting except credentials."
        )
        raise ConfigFileError(f"{path} cannot be used: {'; '.join(problems)}. {holds}")
    return data


def load_config() -> ServerConfig:
    """Load server config from the two settings files and EPIMEMER_
    environment variables.

    A variable wins over the project's file, which wins over the user's. Read
    once, when the process starts, and passed on as a value.
    """
    overrides: dict = {}
    user_file = user_settings_file_path(os.environ, Path.home())
    if user_file is not None:
        overrides.update(read_settings_file(user_file, USER_FILE_SETTINGS))
        overrides["user_settings_file"] = str(user_file)
    settings_file = settings_file_path(os.environ, Path.cwd())
    if settings_file is not None:
        overrides.update(read_settings_file(settings_file, PROJECT_FILE_SETTINGS))
        overrides["settings_file"] = str(settings_file)

    for field_name, env_var in ENV_VARIABLES.items():
        value = os.environ.get(env_var)
        if value is not None:
            overrides[field_name] = value

    # Claude Code puts its conversation id into the environment of every stdio
    # server it spawns, and the id survives a `/mcp` reconnect, so reading it
    # here lets a reconnect keep its seat without any configuration. The
    # Epimemer name comes first so another client, or a user, can supply the
    # id explicitly.
    session_id = os.environ.get("EPIMEMER_CLIENT_SESSION_ID") or os.environ.get(
        "CLAUDE_CODE_SESSION_ID"
    )
    if session_id:
        overrides["client_session_id"] = session_id

    return ServerConfig(**overrides)


def opening_graph(config: ServerConfig) -> str:
    """The graph a server started with this configuration opens.

    `EPIMEMER_GRAPH` first, then `EPIMEMER_SURREALDB_DATABASE` on SurrealDB,
    then `default`. An empty graph means unset, never a graph named "". The
    default is deliberately a name nobody would give a real graph, so a server
    started without one lands somewhere visibly empty.
    """
    if config.graph != "":
        return config.graph
    return config.surrealdb_database if config.storage_backend == "surrealdb" else "default"


def resolve_log_file(config: ServerConfig) -> str | None:
    """Where this server logs, or None for no file.

    `{graph}` becomes the graph the server opens and a leading `~` the user's
    home, since a settings file has no shell to expand either. A graph name
    the backend would refuse is left unreplaced: it must not shape a path, and
    the refusal that follows then has a log to land in.
    """
    if not config.log_file:
        return None
    path = config.log_file
    graph = opening_graph(config)
    try:
        validate_graph_name(graph)
    except ValueError:
        pass
    else:
        path = path.replace("{graph}", graph)
    return os.path.expanduser(path)


def resolve_backup_destination(config: ServerConfig) -> str | None:
    """Where `backup_graph` writes, with a leading `~` expanded.

    A destination set in a settings file, or in a client's JSON, passes
    through no shell, and unexpanded it would name a directory called `~`
    under the working directory. A URL never starts with one, so it is
    returned as it is.
    """
    if not config.backup_destination:
        return None
    return os.path.expanduser(config.backup_destination)


def create_storage(config: ServerConfig) -> StorageBackend:
    """Create a storage backend from config, landing on the configured graph.

    **This is the only thing that decides which graph a server opens.** The
    active graph is process state — `use_graph` switches it and nothing persists
    the switch — so a client reconnect starts a fresh process and comes back
    here. A session that spent an hour in one graph reopens in whatever this
    resolves to, which is intended and is why the tools report `active_graph`.
    """
    if config.storage_backend == "surrealdb":
        from epimemer.storage.surrealdb_adapter import SurrealDBStorage

        return SurrealDBStorage(
            url=config.surrealdb_url,
            user=config.surrealdb_user,
            password=config.surrealdb_pass,
            namespace=config.surrealdb_namespace,
            database=opening_graph(config),
        )
    elif config.storage_backend == "sqlite":
        from epimemer.storage.sqlite_adapter import SQLiteStorage

        return SQLiteStorage(config.sqlite_dir, database=opening_graph(config))
    elif config.storage_backend == "postgres":
        if not config.postgres_dsn:
            raise RuntimeError(
                "EPIMEMER_STORAGE_BACKEND is 'postgres' but EPIMEMER_POSTGRES_DSN is not "
                "set. Set it to the database the graphs live in, for example "
                "postgresql://epimemer:secret@db.example.org:5432/epimemer."
            )
        # An optional extra, because the driver is compiled. Refusing here names
        # the extra; the alternative is an ImportError naming a package the user
        # never asked for.
        try:
            from epimemer.storage.postgres_adapter import PostgresStorage
        except ImportError as missing:
            raise RuntimeError(
                "EPIMEMER_STORAGE_BACKEND is 'postgres' but its driver, psycopg, is not "
                "installed. It is an optional extra: install 'epimemer[postgres]', or set "
                "EPIMEMER_STORAGE_BACKEND to another backend."
            ) from missing

        return PostgresStorage(config.postgres_dsn, database=opening_graph(config))
    else:
        from epimemer.storage.memory import InMemoryStorage

        return InMemoryStorage(database=opening_graph(config))


def create_embedding_provider(config: ServerConfig) -> EmbeddingProvider:
    """Create an embedding provider from config."""
    if config.embedding_provider == "sentence-transformers":
        # An optional extra, because it brings PyTorch with it. Refusing here
        # names the extra; the alternative is an ImportError from three
        # modules down that names a package the user never asked for.
        try:
            from epimemer.embeddings.sentence_transformers import (
                SentenceTransformersProvider,
            )
        except ImportError as missing:
            raise RuntimeError(
                "EPIMEMER_EMBEDDING_PROVIDER is 'sentence-transformers' but that "
                "package is not installed. It is an optional extra: install "
                "'epimemer[sentence-transformers]', or set "
                "EPIMEMER_EMBEDDING_PROVIDER to another provider."
            ) from missing
        return SentenceTransformersProvider(model_name=config.embedding_model_id)
    else:
        from epimemer.embeddings.mock import MockEmbeddingProvider

        return MockEmbeddingProvider(
            model_id=config.embedding_model_id,
            dimension=config.embedding_dimension,
        )
