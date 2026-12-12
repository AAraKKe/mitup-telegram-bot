import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import babel
import pytest
from babel import UnknownLocaleError

from mb import prune_babel_locales
from mitup_bot.translations import SUPPORTED_LANGUAGES

UNSUPPORTED_LOCALES = {"fr", "fr_FR", "es_MX"}


def locale_names(babel_package: Path) -> set[str]:
    return {data_file.stem for data_file in (babel_package / "locale-data").glob("*.dat")}


@pytest.fixture
def dummy_babel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder of empty data files that the script takes for the installed Babel, so no real file is at risk."""
    package = tmp_path / "babel"
    locale_data = package / "locale-data"
    locale_data.mkdir(parents=True)
    for locale in prune_babel_locales.required_locales(SUPPORTED_LANGUAGES) | UNSUPPORTED_LOCALES:
        (locale_data / f"{locale}.dat").touch()
    (locale_data / "LICENSE.unicode").touch()
    monkeypatch.setattr(babel, "__file__", str(package / "__init__.py"))
    return package


@pytest.fixture
def babel_copy(tmp_path: Path) -> Path:
    """A disposable working Babel holding the data of the supported languages and of a few others."""
    copied_locales = prune_babel_locales.required_locales(SUPPORTED_LANGUAGES) | UNSUPPORTED_LOCALES

    def skipped_files(directory: str, names: list[str]) -> list[str]:
        if Path(directory).name != "locale-data":
            return []
        return [name for name in names if Path(name).stem not in copied_locales]

    package = shutil.copytree(Path(babel.__file__).parent, tmp_path / "babel", ignore=skipped_files)
    assert locale_names(package) == copied_locales, "the installed Babel lacks locale data this test needs"
    return package


def run_python(babel_package: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run Python on *babel_package*, in its own process because Babel caches the locale data it reads."""
    return subprocess.run(
        [sys.executable, *arguments],
        env={**os.environ, "PYTHONPATH": str(babel_package.parent)},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        pytest.param("en", {"root", "en"}, id="base-language"),
        pytest.param("es_ES", {"root", "es", "es_ES"}, id="language-with-territory"),
        pytest.param("es_MX", {"root", "es", "es_419", "es_MX"}, id="inherits-from-another-territory"),
    ],
)
def test_required_locales_follow_the_inheritance_of_each_language(language: str, expected: set[str]):
    assert prune_babel_locales.required_locales([language]) == expected


def test_prune_deletes_only_the_data_files_no_language_needs(tmp_path: Path):
    for name in ("root.dat", "es.dat", "es_ES.dat", "es_MX.dat", "fr.dat", "LICENSE.unicode"):
        (tmp_path / name).touch()

    prune_babel_locales.prune_locale_data(tmp_path, ["es_ES"])

    assert {path.name for path in tmp_path.iterdir()} == {"root.dat", "es.dat", "es_ES.dat", "LICENSE.unicode"}


@pytest.mark.parametrize(
    ("present_files", "missing_locales"),
    [
        pytest.param(["root.dat", "es_ES.dat", "fr.dat"], "['es']", id="one-required-file-missing"),
        pytest.param([], "['es', 'es_ES', 'root']", id="empty-folder"),
    ],
)
def test_prune_refuses_a_folder_without_every_required_locale(
    tmp_path: Path, present_files: list[str], missing_locales: str
):
    for name in present_files:
        (tmp_path / name).touch()

    with pytest.raises(FileNotFoundError, match=re.escape(missing_locales)):
        prune_babel_locales.prune_locale_data(tmp_path, ["es_ES"])

    assert {path.name for path in tmp_path.iterdir()} == set(present_files)


def test_prune_refuses_a_folder_that_does_not_exist(tmp_path: Path):
    with pytest.raises(FileNotFoundError, match="required locales"):
        prune_babel_locales.prune_locale_data(tmp_path / "locale-data", ["es_ES"])


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_check_accepts_every_supported_language(language: str):
    prune_babel_locales.check_language(language)


def test_check_rejects_a_locale_babel_does_not_have():
    with pytest.raises(UnknownLocaleError):
        prune_babel_locales.check_language("xx_XX")


@pytest.mark.parametrize(
    ("arguments", "exit_code"),
    [pytest.param([], 2, id="bare"), pytest.param(["--help"], 0, id="help")],
)
def test_nothing_is_deleted_without_the_flag(
    dummy_babel: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    exit_code: int,
):
    files_before = set(dummy_babel.rglob("*"))
    monkeypatch.setattr(sys, "argv", ["prune_babel_locales", *arguments])

    with pytest.raises(SystemExit) as exit_info:
        prune_babel_locales.main()

    assert exit_info.value.code == exit_code
    output = capsys.readouterr()
    assert "--in-place" in output.out + output.err
    assert set(dummy_babel.rglob("*")) == files_before


def test_the_flag_prunes_the_installed_babel_and_checks_every_language(
    dummy_babel: Path, monkeypatch: pytest.MonkeyPatch
):
    checked_languages: list[str] = []
    monkeypatch.setattr(prune_babel_locales, "check_language", checked_languages.append)
    monkeypatch.setattr(sys, "argv", ["prune_babel_locales", "--in-place"])

    prune_babel_locales.main()

    assert locale_names(dummy_babel) == prune_babel_locales.required_locales(SUPPORTED_LANGUAGES)
    assert checked_languages == SUPPORTED_LANGUAGES


def test_a_pruned_babel_still_formats_every_supported_language(babel_copy: Path, tmp_path: Path):
    script_folder = tmp_path / "image-build"
    script_folder.mkdir()
    script = script_folder / "prune_babel_locales.py"
    shutil.copy(prune_babel_locales.__file__, script)

    completed = run_python(babel_copy, str(script), "--in-place")

    assert completed.returncode == 0, completed.stderr
    assert locale_names(babel_copy) == prune_babel_locales.required_locales(SUPPORTED_LANGUAGES)


def test_check_rejects_a_language_whose_inherited_locale_is_missing(babel_copy: Path):
    (babel_copy / "locale-data" / "gl.dat").unlink()

    completed = run_python(
        babel_copy, "-c", "from mb import prune_babel_locales; prune_babel_locales.check_language('gl_ES')"
    )

    assert completed.returncode != 0
    assert "FileNotFoundError" in completed.stderr
    assert "gl.dat" in completed.stderr
