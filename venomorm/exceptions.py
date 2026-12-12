class VenomORMError(Exception):
    """Base class for everything VenomORM raises on purpose."""


class QueryException(VenomORMError):
    """A statement failed. Carries the SQL and bindings so the message teaches."""

    def __init__(this, message: str, sql: str = "", bindings: list | tuple = ()) -> None:
        this.sql = sql
        this.bindings = list(bindings)
        detail = f"{message}\n  SQL: {sql}\n  Bindings: {this.bindings}" if sql else message
        super().__init__(detail)


class ModelNotFound(VenomORMError):
    """find() came back empty where findOrFail() was called. The HTTP layer turns this into a 404."""

    def __init__(this, model: str, ids: list | None = None) -> None:
        this.model = model
        this.ids = list(ids or [])
        shown = ", ".join(str(value) for value in this.ids)
        super().__init__(f"No query results for model [{model}]" + (f" {shown}" if shown else ""))


class MassAssignmentException(VenomORMError):
    def __init__(this, model: str, key: str) -> None:
        super().__init__(
            f"Add [{key}] to the fillable list on the {model} model to allow mass assignment, "
            f"or set guarded = []."
        )


class RelationNotFound(VenomORMError):
    def __init__(this, model: str, relation: str) -> None:
        super().__init__(f"Call to undefined relationship [{relation}] on model [{model}].")


class ConnectionNotConfigured(VenomORMError):
    def __init__(this, name: str, known: list[str]) -> None:
        hint = f" Known connections: {', '.join(known)}." if known else " No connections are configured yet."
        super().__init__(f"Database connection [{name}] not configured.{hint}")


class LazyLoadingViolationException(VenomORMError):
    """A relation was loaded lazily while Model.preventLazyLoading() is on: eager load it with with_()."""

    def __init__(this, model: str, relation: str) -> None:
        this.model = model
        this.relation = relation
        super().__init__(f"Attempted to lazy load [{relation}] on model [{model}] but lazy loading is disabled.")


class LazyLoadingInAsyncCode(VenomORMError):
    """A relationship that is not loaded was read inside async code, where loading it would block
    the event loop on a query. Eager load it, or await loadAsync() first."""

    def __init__(this, model: str, relation: str) -> None:
        this.model = model
        this.relation = relation
        super().__init__(
            f"[{relation}] on model [{model}] is not loaded, and loading it here would run a blocking query "
            f"inside async code. Eager load it with {model}.with_('{relation}') before getAsync() or firstAsync(), "
            f"or load it first with: await model.loadAsync('{relation}'). "
            f"To query it directly, await model.{relation}().getAsync().")


class AsyncNotInstalled(VenomORMError, ImportError):
    """An async query ran on a database whose async driver is not installed."""

    def __init__(this, package: str, extra: str, driver: str, cause: Exception | None = None) -> None:
        this.package = package
        this.extra = extra
        this.driver = driver
        super().__init__(
            f"Async queries on [{driver}] need the {package} package, which is not installed. In a Venom app run: "
            f"venom install:async. Otherwise: pip install venom-orm[{extra}] (or pip install {package}).")


class MissingAttributeException(VenomORMError):
    """An attribute was read that the model was not given, while Model.preventAccessingMissingAttributes() is on."""

    def __init__(this, model: str, key: str) -> None:
        this.model = model
        this.key = key
        super().__init__(f"The attribute [{key}] either does not exist or was not retrieved for model [{model}].")


class RecordsNotFoundException(VenomORMError):
    """sole() found no record."""

    def __init__(this, model: str = "") -> None:
        super().__init__(f"No query results{f' for model [{model}]' if model else ''}.")


class MultipleRecordsFoundException(VenomORMError):
    """sole() found more than one record."""

    def __init__(this, count: int) -> None:
        this.count = count
        super().__init__(f"{count} records were found.")
