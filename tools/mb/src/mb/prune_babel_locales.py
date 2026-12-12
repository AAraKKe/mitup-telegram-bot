import argparse
import datetime as dt
from collections.abc import Iterable
from pathlib import Path

import babel
from babel import Locale
from babel.core import get_global
from babel.dates import format_date

from mitup_bot.translations import SUPPORTED_LANGUAGES

# The image builds run this file alone, in an environment without `mb`: it may import only the standard
# library, Babel and `mitup_bot.translations`.

ROOT_LOCALE = "root"


def required_locales(languages: Iterable[str]) -> set[str]:
    """The locales Babel reads to format in *languages*: each one, every locale it inherits from, and the root."""
    parent_exceptions = get_global("parent_exceptions")
    required = {ROOT_LOCALE}
    for language in languages:
        locale = language
        while locale:
            required.add(locale)
            locale = parent_exceptions.get(locale) or locale.rpartition("_")[0]
    return required


def prune_locale_data(locale_data: Path, languages: Iterable[str]):
    required = required_locales(languages)
    data_files = {data_file.stem: data_file for data_file in locale_data.glob("*.dat")}
    if missing := required - data_files.keys():
        raise FileNotFoundError(f"{locale_data} has no .dat file for the required locales {sorted(missing)}.")
    for locale in data_files.keys() - required:
        data_files[locale].unlink()


def check_language(language: str):
    """Raise unless Babel formats a date with the data of *language* itself.

    Babel reads the data files only when it formats, so a missing inherited locale does not show before that.
    """
    locale = Locale.parse(language, resolve_likely_subtags=False)
    format_date(dt.date(2026, 1, 1), format="full", locale=locale)


def main():
    """Delete the locale data no supported language needs from the installed Babel, then check that each one works."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument(
        "--in-place", action="store_true", required=True, help="confirm deleting files from this environment's Babel"
    )
    parser.parse_args()

    prune_locale_data(Path(babel.__file__).parent / "locale-data", SUPPORTED_LANGUAGES)
    for language in SUPPORTED_LANGUAGES:
        check_language(language)


if __name__ == "__main__":
    main()
