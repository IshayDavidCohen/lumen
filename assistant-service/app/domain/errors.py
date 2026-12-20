"""Domain errors. Their messages are safe to show to the user (or, for SqlFailed, the model)."""


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


class SqlFailed(Exception):
    """The database refused or aborted the query. The message is shown to the model."""


class ScopeError(Exception):
    """The ETL metadata cannot be mapped unambiguously. The message is safe to show."""


class ProviderError(Exception):
    """The model could not be reached or answered with an error. The message is safe to show."""


class Unavailable(Exception):
    """The database is down or unreachable, or the connection broke (possibly
    mid-commit, so the outcome of the last write is unknown). Transient."""
