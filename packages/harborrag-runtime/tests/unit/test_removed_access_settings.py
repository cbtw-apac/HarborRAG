"""The start-up guard that refuses the removed shared-tenant access variables.

Every value is synthetic, and no test expects to find one in an error.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ACCESS_MODE = "HARBORRAG_CORPUS_ACCESS_MODE"
SHARED_TENANT = "HARBORRAG_CORPUS_SHARED_TENANT_ID"
LEAKED_VALUE = "leak-7f3a"
GUIDE_POINTER = "see 'Remove the shared-tenant settings' in the 2.1.0 upgrade guide"
ONE_SET_REFUSAL = (
    f"Value error, {SHARED_TENANT} was removed in 2.1.0; tenant access now comes only from "
    f"group grants. Unset it; {GUIDE_POINTER}"
)
BOTH_SET_REFUSAL = (
    f"Value error, {ACCESS_MODE}, {SHARED_TENANT} were removed in 2.1.0; tenant access now "
    f"comes only from group grants. Unset them; {GUIDE_POINTER}"
)


@pytest.fixture(autouse=True)
def _no_ambient_harborrag_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decide each case from the variables it sets, never from the developer's shell."""
    for name in [key for key in os.environ if key.startswith("HARBORRAG_")]:
        monkeypatch.delenv(name, raising=False)


def _refusal_messages(monkeypatch: pytest.MonkeyPatch, *names: str) -> list[str]:
    """Set each variable to the synthetic value and return the refusal's messages."""
    for name in names:
        monkeypatch.setenv(name, LEAKED_VALUE)
    with pytest.raises(ValidationError) as raised:
        RuntimeSettings()
    return [error["msg"] for error in raised.value.errors(include_input=False)]


@pytest.mark.parametrize("name", [ACCESS_MODE, SHARED_TENANT])
def test_removed_access_setting_stops_start_up_naming_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A removed variable stops the settings load with an error naming it, not its value.

    The whole error is checked, its input included, because no settings field reads the
    variable any more. Only tests may print that input. It carries every other environment
    value, secrets included, so shipped code never does.

    Kills: no validator, so the setting is silently ignored; a message that echoes the value;
    a settings field that still reads the variable into the error's input.
    """
    monkeypatch.setenv(name, LEAKED_VALUE)

    with pytest.raises(ValidationError) as raised:
        RuntimeSettings()

    assert name in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)
    assert LEAKED_VALUE not in raised.value.json()


@pytest.mark.parametrize(
    "exported",
    [
        pytest.param(ACCESS_MODE.lower(), id="lowercase"),
        pytest.param("Harborrag_Corpus_Shared_Tenant_Id", id="mixed-case"),
    ],
)
def test_removed_access_setting_in_any_case_stops_start_up(
    monkeypatch: pytest.MonkeyPatch, exported: str
) -> None:
    """A removed variable stops the settings load in any case, as the settings read it.

    The error gives the variable's canonical name, not its value.

    Kills: an exact-case match, which lets a lowercase spelling start with the setting live.
    """
    monkeypatch.setenv(exported, LEAKED_VALUE)

    with pytest.raises(ValidationError) as raised:
        RuntimeSettings()

    assert exported.upper() in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)


def test_both_removed_settings_are_named_in_one_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """One error names every removed variable set, sorted, with the verb for their count.

    Kills: a refusal that names only the first variable set; one verb for both counts.
    """
    assert _refusal_messages(monkeypatch, SHARED_TENANT) == [ONE_SET_REFUSAL]
    assert _refusal_messages(monkeypatch, SHARED_TENANT, ACCESS_MODE) == [BOTH_SET_REFUSAL]


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
def test_blank_removed_setting_is_ignored(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    """A blank value, such as Compose's empty default, counts as unset when the settings load.

    Kills: a blank value counted as set, which would stop every Compose worker; a settings
    field that still reads the variable and refuses the blank value.
    """
    monkeypatch.setenv(ACCESS_MODE, blank)
    monkeypatch.setenv(SHARED_TENANT, blank)

    assert RuntimeSettings().tenant_id == "DEFAULT"


@pytest.mark.parametrize(
    ("argument", "name"),
    [("corpus_access_mode", ACCESS_MODE), ("corpus_shared_tenant_id", SHARED_TENANT)],
)
def test_removed_access_setting_passed_as_an_argument_stops_start_up(
    argument: str, name: str
) -> None:
    """A removed setting passed by code stops the settings load, naming its variable.

    Kills: a guard that reads only the environment, so the settings drop the argument
    without a word.
    """
    with pytest.raises(ValidationError) as raised:
        RuntimeSettings(**{argument: LEAKED_VALUE})

    assert [error["msg"] for error in raised.value.errors(include_input=False)] == [
        f"Value error, {name} was removed in 2.1.0; tenant access now comes only from group "
        f"grants. Unset it; {GUIDE_POINTER}"
    ]
    assert LEAKED_VALUE not in str(raised.value)


def test_an_argument_and_a_variable_are_named_in_one_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removed setting passed by code and one in the environment share one error.

    A blank argument never hides a variable that holds a value.

    Kills: one check per source, which names only the first; a blank argument that
    replaces the environment's value before the check.
    """
    monkeypatch.setenv(SHARED_TENANT, LEAKED_VALUE)

    with pytest.raises(ValidationError) as raised:
        RuntimeSettings(corpus_access_mode=LEAKED_VALUE)
    with pytest.raises(ValidationError) as masked:
        RuntimeSettings(corpus_shared_tenant_id=" ")

    assert [error["msg"] for error in raised.value.errors(include_input=False)] == [
        BOTH_SET_REFUSAL
    ]
    assert [error["msg"] for error in masked.value.errors(include_input=False)] == [ONE_SET_REFUSAL]


@pytest.mark.parametrize("blank", ["", "   ", None], ids=["empty", "spaces", "none"])
def test_blank_removed_setting_passed_as_an_argument_is_ignored(blank: str | None) -> None:
    """A blank or ``None`` argument counts as unset, as a blank variable does.

    Kills: a blank argument counted as set, which a caller cannot tell from the variable.
    """
    settings = RuntimeSettings(corpus_access_mode=blank, corpus_shared_tenant_id=blank)

    assert settings.tenant_id == "DEFAULT"


@pytest.mark.parametrize(
    "argument", [ACCESS_MODE, ACCESS_MODE.lower(), "Harborrag_Corpus_Access_Mode"]
)
def test_removed_access_setting_passed_by_its_variable_name_stops_start_up(argument: str) -> None:
    """A removed setting passed by code as its variable's name stops the settings load.

    Kills: a second ``HARBORRAG_`` put before a key that already has one, which matches no
    removed variable, so the setting is dropped without a word.
    """
    with pytest.raises(ValidationError) as raised:
        RuntimeSettings(**{argument: LEAKED_VALUE})

    assert ACCESS_MODE in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)


@pytest.mark.parametrize("line", [SHARED_TENANT, SHARED_TENANT.lower()])
def test_removed_access_setting_in_an_env_file_argument_stops_start_up(
    tmp_path: Path, line: str
) -> None:
    """A removed line in the file ``_env_file`` names stops the settings load.

    Kills: a guard that misses the prefixed keys the env file source passes on.
    """
    env_file = tmp_path / "stale.env"
    env_file.write_text(f"{line}={LEAKED_VALUE}\n", encoding="utf-8")

    with pytest.raises(ValidationError) as raised:
        RuntimeSettings(_env_file=env_file)

    assert SHARED_TENANT in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)
