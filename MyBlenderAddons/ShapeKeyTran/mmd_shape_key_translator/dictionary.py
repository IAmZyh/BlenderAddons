"""Look up a shape-key name by its normalized spelling."""

from unicodedata import normalize

from .project_terms import PROJECT_TERMS
from .public_terms import PUBLIC_TERMS


LANGUAGES = (
    ("ZH", "中文", "使用简体中文表情名称"),
    ("JA", "日语", "使用日语 MMD 表情名称"),
    ("KO", "韩语", "使用韩语表情名称"),
    ("EN", "英语", "使用英语表情名称"),
)
LANGUAGE_INDEX = {code: index for index, (code, _, _) in enumerate(LANGUAGES)}


def normalized_name(name):
    # NFKC folds full-width Latin letters/digits and half-width katakana.
    return " ".join(normalize("NFKC", name).casefold().split())


def build_index():
    project_by_japanese = {
        normalized_name(row[1]): row[:4] for row in PROJECT_TERMS
    }
    rows = [
        (project_by_japanese.get(normalized_name(row[1]), row[:4]), row)
        for row in PROJECT_TERMS + PUBLIC_TERMS
    ]
    index = {}
    for translations, row in rows:
        for name in row[:4]:
            index.setdefault(normalized_name(name), translations)
    for translations, row in rows:
        for name in row[4]:
            index.setdefault(normalized_name(name), translations)
    return index


NAME_INDEX = build_index()


def custom_index(rows):
    """Merge rows with a single matching built-in expression, if there is one."""
    explicit = {}
    overrides = {}
    for row in rows:
        names = {normalized_name(value): value for value in row if value}
        builtins = {NAME_INDEX[key] for key in names if key in NAME_INDEX}
        translations = row
        if len(builtins) == 1:
            builtin = next(iter(builtins))
            if builtin in overrides:
                raise ValueError(f"「{builtin[0]}」已有自定义词条，请编辑原词条")
            translations = tuple(value or original for value, original in zip(row, builtin))
            overrides[builtin] = translations
        for key, name in names.items():
            if key in explicit:
                raise ValueError(f"自定义词库已包含「{name}」")
            explicit[key] = translations

    index = {name: overrides[translations] for name, translations in NAME_INDEX.items()
             if translations in overrides}
    index.update(explicit)
    return index


def translated_name(name, language, custom=None):
    key = normalized_name(name)
    translations = custom.get(key) if custom is not None else None
    if translations is None:
        translations = NAME_INDEX.get(key)
    return (translations[LANGUAGE_INDEX[language]] or None) if translations else None
