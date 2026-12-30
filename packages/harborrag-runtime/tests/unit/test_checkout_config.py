"""Host processes read a checkout's Compose env files the way Compose does."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_runtime.config.checkout import (
    checkout_control_db_override,
    checkout_control_db_url,
    checkout_environment_name,
    checkout_local_source_dir,
    checkout_object_store_credentials,
    control_db_url_from_compose,
    missing_control_db_values,
    read_compose_env_file,
)

pytestmark = pytest.mark.unit


def test_quoted_values_are_unquoted_like_compose(tmp_path: Path) -> None:
    """Quoted values are unquoted as Compose does, and quoted again in the URL."""
    path = tmp_path / ".env"
    path.write_text(
        "POSTGRES_USER=owner\n"
        'POSTGRES_PASSWORD="it\'s a p@ss/word"\n'
        "POSTGRES_DB='harbor'\n"
        "# comment\n"
        "POSTGRES_PORT=5433\n",
        encoding="utf-8",
    )

    values = read_compose_env_file(path)

    assert values["POSTGRES_PASSWORD"] == "it's a p@ss/word"
    assert values["POSTGRES_DB"] == "harbor"
    assert control_db_url_from_compose(values) == (
        "postgresql+asyncpg://owner:it%27s%20a%20p%40ss%2Fword@localhost:5433/harbor"
    )


def test_missing_values_are_named() -> None:
    """Missing database values are listed, and the URL builder names them."""
    assert missing_control_db_values({"POSTGRES_USER": "u"}) == ["POSTGRES_PASSWORD", "POSTGRES_DB"]
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD, POSTGRES_DB"):
        control_db_url_from_compose({"POSTGRES_USER": "u"})


def test_reader_credentials_can_be_selected() -> None:
    """The URL can embed another credential pair than the owner's."""
    values = {"POSTGRES_DB": "harbor", "R_USER": "reader", "R_PASS": "pw"}

    url = control_db_url_from_compose(values, user_name="R_USER", password_name="R_PASS")

    assert url == "postgresql+asyncpg://reader:pw@localhost:5432/harbor"


def test_checkout_helpers_return_none_without_the_files(tmp_path: Path) -> None:
    """Without the env files the helpers return None, and with them their values."""
    assert checkout_control_db_url(tmp_path) is None
    assert checkout_environment_name(tmp_path) is None

    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text(
        "POSTGRES_USER=o\nPOSTGRES_PASSWORD=p\nPOSTGRES_DB=d\n", encoding="utf-8"
    )
    (tmp_path / "env/.env.api").write_text("HARBORRAG_ENV=prod\n", encoding="utf-8")

    assert checkout_control_db_url(tmp_path) == "postgresql+asyncpg://o:p@localhost:5432/d"
    assert checkout_environment_name(tmp_path) == "prod"


def test_object_store_credentials_take_only_the_rustfs_pair(tmp_path: Path) -> None:
    """Only the RustFS pair is mapped, and the PostgreSQL password is left alone."""
    path = tmp_path / ".env.database"
    path.write_text("RUSTFS_ROOT_USER=u\nRUSTFS_ROOT_PASSWORD='p w'\nPOSTGRES_PASSWORD=x\n")

    assert checkout_object_store_credentials(path) == {
        "HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID": "u",
        "HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY": "p w",
    }


def test_object_store_credentials_are_empty_when_missing_or_partial(tmp_path: Path) -> None:
    """A missing file, one with half the pair, or one with only 2.0's names maps nothing."""
    partial = tmp_path / "partial.env"
    partial.write_text("RUSTFS_ROOT_USER=u\n")
    old_names = tmp_path / "old.env"
    old_names.write_text("MINIO_ROOT_USER=u\nMINIO_ROOT_PASSWORD=p\n")

    assert checkout_object_store_credentials(tmp_path / "absent.env") == {}
    assert checkout_object_store_credentials(partial) == {}
    assert checkout_object_store_credentials(old_names) == {}


_URL_LINE = (
    'HARBORRAG_CONTROL_DB_URL="postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}'
    '@127.0.0.1:${POSTGRES_PORT:-5432}/${POSTGRES_DB}"\n'
)


def test_control_db_override_interpolates_the_file(tmp_path: Path) -> None:
    """The control database line takes its references from the same file."""
    path = tmp_path / ".env.database"
    path.write_text("POSTGRES_USER=o\nPOSTGRES_PASSWORD=p\nPOSTGRES_DB=d\n" + _URL_LINE)

    assert checkout_control_db_override(path, {}) == "postgresql+asyncpg://o:p@127.0.0.1:5432/d"


def test_control_db_override_prefers_the_environment_like_compose(tmp_path: Path) -> None:
    """An exported value outranks the file's, as Compose resolves references."""
    path = tmp_path / ".env.database"
    path.write_text("POSTGRES_USER=o\nPOSTGRES_PASSWORD=p\nPOSTGRES_DB=d\n" + _URL_LINE)

    url = checkout_control_db_override(path, {"POSTGRES_PORT": "5433", "POSTGRES_DB": "x"})

    assert url == "postgresql+asyncpg://o:p@127.0.0.1:5433/x"


def test_control_db_override_is_none_without_the_line(tmp_path: Path) -> None:
    """A file without the line, or no file, points nothing at the stack's database."""
    path = tmp_path / ".env.database"
    path.write_text("POSTGRES_USER=o\nPOSTGRES_PASSWORD=p\nPOSTGRES_DB=d\n")

    assert checkout_control_db_override(path, {}) is None
    assert checkout_control_db_override(tmp_path / "absent.env", {}) is None


def test_control_db_override_names_unresolved_references_without_values(tmp_path: Path) -> None:
    """An unresolved reference is named, and no value of the file is echoed."""
    path = tmp_path / ".env.database"
    path.write_text("POSTGRES_PASSWORD=hunter2\n" + _URL_LINE)

    with pytest.raises(ValueError, match="POSTGRES_USER, POSTGRES_DB") as raised:
        checkout_control_db_override(path, {})

    assert "hunter2" not in str(raised.value)


@pytest.mark.parametrize(
    ("lines", "override", "expected"),
    [
        pytest.param(None, None, None, id="no-file"),
        pytest.param("OTHER=1\n", None, None, id="no-line"),
        pytest.param("LOCAL_SOURCE_PATH=\n", None, None, id="blank"),
        pytest.param("LOCAL_SOURCE_PATH=./a\nLOCAL_SOURCE_PATH=./b/c\n", None, "b/c", id="last"),
        pytest.param("LOCAL_SOURCE_PATH=/srv/sources\n", None, "/srv/sources", id="absolute"),
        pytest.param("LOCAL_SOURCE_PATH=other\n", "env/alt.env", "other", id="override"),
    ],
)
def test_local_source_dir_is_read_as_the_dev_script_reads_it(
    tmp_path: Path, lines: str | None, override: str | None, expected: str | None
) -> None:
    """The connector file's last line wins, and without one no folder is mounted.

    Mutants killed: the CLI writes the canary files to another folder than the one the
    workers mount, so their runs find no files; an export used, which the script ignores.
    """
    (tmp_path / "env").mkdir()
    environ = {"LOCAL_SOURCE_PATH": "exported"}
    if override is not None:
        environ["CONNECTOR_ENV_FILE"] = override
        (tmp_path / "env/.env.connector").write_text("LOCAL_SOURCE_PATH=no\n", encoding="utf-8")
    if lines is not None:
        (tmp_path / (override or "env/.env.connector")).write_text(lines, encoding="utf-8")

    found = checkout_local_source_dir(tmp_path, environ)

    assert found == (None if expected is None else tmp_path / expected)


def test_local_source_dir_refuses_a_named_connector_file_that_is_missing(tmp_path: Path) -> None:
    """A mistyped ``CONNECTOR_ENV_FILE`` is an error, as it is for the dev script.

    A blank variable names no file, so it means ``env/.env.connector``.
    Mutant killed: the missing file read as an empty one, so the reset asks for a value
    the operator has already set.
    """
    with pytest.raises(ValueError, match="does not exist: .*env/typo.env"):
        checkout_local_source_dir(tmp_path, {"CONNECTOR_ENV_FILE": "env/typo.env"})

    assert checkout_local_source_dir(tmp_path, {"CONNECTOR_ENV_FILE": " "}) is None
