SECTION_META_KEYS = ("type", "section_type", "kind", "genre", "genres", "genre_id", "category", "categories", "filter", "landing_page")
AUTOMATIC_SECTION_TYPES = frozenset({"POPULAR", "WATCHING", "NEWEST", "ORIGINALS", "WATCHLIST"})
VALID_OPENAPI_LANGUAGES = frozenset({"cs", "en", "ka", "de", "fr", "he", "hu", "it", "ko", "pl", "ru", "sr", "sk", "es", "uk"})

class TokenExpiredError(Exception):
    pass

class UncertainRequestError(Exception):
    pass

class DeterministicHttpError(Exception):
    pass

class _PutAlreadyApplied(Exception):
    pass