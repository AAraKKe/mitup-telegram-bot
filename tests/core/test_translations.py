from pathlib import Path

import pytest
from babel.messages.pofile import read_po

from mitup_bot.translations import TranslationEngine, locale_for_language_code


@pytest.mark.parametrize(
    ("language_code", "expected_locale"),
    [
        ("en", "en"),
        ("es", "es_ES"),
        ("es-MX", "es_ES"),
        ("es-mx", "es_ES"),
        ("pt-BR", "pt_BR"),
        ("pt-br", "pt_BR"),
        ("de", "de_DE"),
        ("it", "it_IT"),
        ("gl", "gl_ES"),
        ("fr", "en"),
        (None, "en"),
    ],
)
def test_locale_for_language_code_maps_to_supported_locale_or_fallback(language_code: str | None, expected_locale: str):
    assert locale_for_language_code(language_code) == expected_locale


@pytest.mark.parametrize("catalog", sorted(TranslationEngine.LOCALES_DIR.glob("*.po")), ids=lambda path: path.stem)
def test_every_catalog_parses_without_a_dropped_entry(catalog: Path):
    """A malformed line, such as `msgstr"..."` with no space, is dropped with only a warning when the
    catalog compiles, and readers of that language get the English text."""
    with catalog.open("rb") as source:
        read_po(source, abort_invalid=True)
