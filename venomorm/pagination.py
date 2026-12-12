"""Paginators with Laravel's JSON shape.

A LengthAwarePaginator serialises to the same keys Laravel's does, so a frontend
written against a Laravel API reads a Venom one unchanged.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import decimal
import json
import math
from typing import Any, Callable, Generic, Iterable, Iterator, Self, TypeVar
from urllib.parse import urlencode

from venomorm.collection import Collection

_pageResolver: Callable[[str], Any] | None = None
_pathResolver: Callable[[], str] | None = None
_queryStringResolver: Callable[[], dict[str, Any]] | None = None

ItemT = TypeVar("ItemT")


class Paginator(Generic[ItemT]):
    """Simple pagination: knows whether there is a next page, not how many pages exist.
    Paginator[Post] is a page of posts, for type hints."""

    def __init__(this, items: Iterable[ItemT], perPage: int, currentPage: int = 1, pageName: str = "page", path: str | None = None) -> None:
        this.perPage = int(perPage)
        this.currentPage_ = max(1, int(currentPage))
        this.pageName = pageName
        this.path = path if path is not None else Paginator.resolveCurrentPath()
        this.query: dict[str, Any] = {}
        this.hasMorePages_ = len(items) > this.perPage
        this.items: Collection[ItemT] = Collection(list(items)[: this.perPage])

    # Resolvers, as Laravel has them: a framework tells the paginator which page and path the request is on.

    @staticmethod
    def currentPageResolver(resolver: Callable[[str], Any] | None) -> None:
        global _pageResolver
        _pageResolver = resolver

    @staticmethod
    def currentPathResolver(resolver: Callable[[], str] | None) -> None:
        global _pathResolver
        _pathResolver = resolver

    @staticmethod
    def queryStringResolver(resolver: Callable[[], dict[str, Any]] | None) -> None:
        global _queryStringResolver
        _queryStringResolver = resolver

    @staticmethod
    def resolveCurrentPage(pageName: str = "page", default: int = 1) -> int:
        if _pageResolver is None:
            return default
        value = _pageResolver(pageName)
        try:
            page = int(value)
        except (TypeError, ValueError):
            return default
        return page if page >= 1 else default

    @staticmethod
    def resolveCurrentPath(default: str = "/") -> str:
        return _pathResolver() if _pathResolver is not None else default

    @staticmethod
    def resolveQueryString() -> dict[str, Any]:
        return dict(_queryStringResolver()) if _queryStringResolver is not None else {}

    def withQueryString(this) -> Self:
        """Keep the request's other query parameters in every page link."""
        this.query.update({key: value for key, value in Paginator.resolveQueryString().items() if key != this.pageName})
        return this

    def __iter__(this) -> Iterator[ItemT]:
        return iter(this.items)

    def __len__(this) -> int:
        return len(this.items)

    def __getitem__(this, index: int) -> ItemT:
        return this.items[index]

    def count(this) -> int:
        return len(this.items)

    def isEmpty(this) -> bool:
        return len(this.items) == 0

    def isNotEmpty(this) -> bool:
        return len(this.items) > 0

    def hasMorePages(this) -> bool:
        return this.hasMorePages_

    def hasPages(this) -> bool:
        return this.currentPage_ != 1 or this.hasMorePages()

    def currentPage(this) -> int:
        return this.currentPage_

    def onFirstPage(this) -> bool:
        return this.currentPage_ <= 1

    def firstItem(this) -> int | None:
        return None if not this.items else (this.currentPage_ - 1) * this.perPage + 1

    def lastItem(this) -> int | None:
        first = this.firstItem()
        return None if first is None else first + len(this.items) - 1

    def withPath(this, path: str) -> Self:
        this.path = path
        return this

    def appends(this, key: str | dict, value: Any = None) -> Self:
        if isinstance(key, dict):
            this.query.update(key)
        else:
            this.query[key] = value
        return this

    def url(this, page: int) -> str:
        if page < 1:
            page = 1
        params = {**this.query, this.pageName: page}
        return f"{this.path}?{urlencode(params)}"

    def previousPageUrl(this) -> str | None:
        return this.url(this.currentPage_ - 1) if this.currentPage_ > 1 else None

    def nextPageUrl(this) -> str | None:
        return this.url(this.currentPage_ + 1) if this.hasMorePages() else None

    def getCollection(this) -> Collection[ItemT]:
        return this.items

    def through(this, callback) -> "Paginator":
        this.items = this.items.map(callback)
        return this

    def toDict(this) -> dict[str, Any]:
        return {
            "current_page": this.currentPage_,
            "data": this.items.toDict(),
            "first_page_url": this.url(1),
            "from": this.firstItem(),
            "next_page_url": this.nextPageUrl(),
            "path": this.path,
            "per_page": this.perPage,
            "prev_page_url": this.previousPageUrl(),
            "to": this.lastItem(),
        }

    def toArray(this) -> dict[str, Any]:
        return this.toDict()

    def toResponse(this):
        from starlette.responses import (
            JSONResponse,  # Venom installs starlette; standalone users never hit this.
        )

        return JSONResponse(this.toDict())


class LengthAwarePaginator(Paginator[ItemT]):
    def __init__(this, items: Iterable[ItemT], total: int, perPage: int, currentPage: int = 1, pageName: str = "page", path: str | None = None) -> None:
        this.total_ = int(total)
        super().__init__(items, perPage, currentPage, pageName, path)
        this.items = Collection(list(items))
        this.lastPage_ = max(1, math.ceil(this.total_ / this.perPage)) if this.perPage else 1
        this.hasMorePages_ = this.currentPage_ < this.lastPage_

    def total(this) -> int:
        return this.total_

    def lastPage(this) -> int:
        return this.lastPage_

    def lastPageUrl(this) -> str:
        return this.url(this.lastPage_)

    def getUrlRange(this, start: int, end: int) -> dict[int, str]:
        return {page: this.url(page) for page in range(start, end + 1)}

    def links(this, onEachSide: int = 3) -> list[dict[str, Any]]:
        """Laravel's links array: previous, a window of pages, next."""
        pages = []
        window = range(max(1, this.currentPage_ - onEachSide), min(this.lastPage_, this.currentPage_ + onEachSide) + 1)
        pages.append({"url": this.previousPageUrl(), "label": "&laquo; Previous", "active": False})
        if window.start > 1:
            pages.append({"url": this.url(1), "label": "1", "active": this.currentPage_ == 1})
            if window.start > 2:
                pages.append({"url": None, "label": "...", "active": False})
        for page in window:
            pages.append({"url": this.url(page), "label": str(page), "active": page == this.currentPage_})
        if window.stop <= this.lastPage_:
            if window.stop < this.lastPage_:
                pages.append({"url": None, "label": "...", "active": False})
            pages.append({"url": this.url(this.lastPage_), "label": str(this.lastPage_), "active": this.currentPage_ == this.lastPage_})
        pages.append({"url": this.nextPageUrl(), "label": "Next &raquo;", "active": False})
        return pages

    def toDict(this) -> dict[str, Any]:
        return {
            "current_page": this.currentPage_,
            "data": this.items.toDict(),
            "first_page_url": this.url(1),
            "from": this.firstItem(),
            "last_page": this.lastPage_,
            "last_page_url": this.lastPageUrl(),
            "links": this.links(),
            "next_page_url": this.nextPageUrl(),
            "path": this.path,
            "per_page": this.perPage,
            "prev_page_url": this.previousPageUrl(),
            "to": this.lastItem(),
            "total": this.total_,
        }


_cursorResolver: Callable[[str], Any] | None = None


class Cursor:
    """Where a cursor page starts: the order-by values of one row, and which way to read from it.

    Encoded the way Laravel encodes it (URL-safe base64 of compact JSON with a
    `_pointsToNextItems` flag), so a cursor from a Laravel API works here and the reverse."""

    def __init__(this, parameters: dict[str, Any], pointsToNextItems: bool = True) -> None:
        this.parameters = dict(parameters)
        this.pointsToNextItems_ = bool(pointsToNextItems)

    def parameter(this, name: str) -> Any:
        if name not in this.parameters:
            raise KeyError(f"Unable to find parameter [{name}] in pagination item.")
        return this.parameters[name]

    def parameterNames(this) -> list[str]:
        return list(this.parameters)

    def pointsToNextItems(this) -> bool:
        return this.pointsToNextItems_

    def pointsToPreviousItems(this) -> bool:
        return not this.pointsToNextItems_

    def toDict(this) -> dict[str, Any]:
        return {**this.parameters, "_pointsToNextItems": this.pointsToNextItems_}

    def toArray(this) -> dict[str, Any]:
        return this.toDict()

    def encode(this) -> str:
        # PHP's json_encode writes no spaces and escapes "/" as "\/"; matching it keeps cursors identical.
        encodedJson = json.dumps(this.toDict(), separators=(",", ":")).replace("/", "\\/")
        encoded = base64.b64encode(encodedJson.encode("utf-8")).decode("ascii")
        return encoded.replace("+", "-").replace("/", "_").replace("=", "")

    @classmethod
    def fromEncoded(cls, encodedString: Any) -> "Cursor | None":
        """None for anything that is not a valid cursor, so a tampered URL reads as the first page."""
        if not isinstance(encodedString, str) or not encodedString:
            return None
        text = encodedString.replace("-", "+").replace("_", "/")
        text += "=" * (-len(text) % 4)
        try:
            parameters = json.loads(base64.b64decode(text).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, binascii.Error):
            return None
        if not isinstance(parameters, dict) or "_pointsToNextItems" not in parameters:
            return None
        pointsToNextItems = parameters.pop("_pointsToNextItems")
        return cls(parameters, bool(pointsToNextItems))

    def __eq__(this, other: Any) -> bool:
        return isinstance(other, Cursor) and other.toDict() == this.toDict()

    def __repr__(this) -> str:
        return f"Cursor({this.parameters!r}, pointsToNextItems={this.pointsToNextItems_})"


class CursorPaginator(Generic[ItemT]):
    """Laravel's cursor paginator: pages by "rows after this one" instead of an offset, so deep
    pages stay fast and rows added meanwhile never shift a page. It knows no page numbers or total."""

    def __init__(this, items: Iterable[ItemT], perPage: int, cursor: Cursor | None = None, cursorName: str = "cursor",
                 parameters: list[str] | None = None, path: str | None = None) -> None:
        this.perPage = int(perPage)
        this.cursor_ = cursor
        this.cursorName = cursorName
        this.parameters = list(parameters or [])
        this.path = path if path is not None else Paginator.resolveCurrentPath()
        this.query: dict[str, Any] = {}
        this.fragment: str | None = None
        allItems = list(items)
        this.hasMore = len(allItems) > this.perPage
        allItems = allItems[: this.perPage]
        if cursor is not None and cursor.pointsToPreviousItems():
            allItems.reverse()
        this.items: Collection[ItemT] = Collection(allItems)

    # Resolving the request's cursor ---------------------------------------------

    @staticmethod
    def currentCursorResolver(resolver: Callable[[str], Any] | None) -> None:
        """How to read the cursor from the request. Without one, the page resolver is asked for the cursor name."""
        global _cursorResolver
        _cursorResolver = resolver

    @staticmethod
    def resolveCurrentCursor(cursorName: str = "cursor", default: Cursor | None = None) -> Cursor | None:
        resolver = _cursorResolver or _pageResolver
        if resolver is None:
            return default
        value = resolver(cursorName)
        if isinstance(value, Cursor):
            return value
        return Cursor.fromEncoded(value) or default

    # Cursors --------------------------------------------------------------------

    def cursor(this) -> Cursor | None:
        return this.cursor_

    def getCursorName(this) -> str:
        return this.cursorName

    def nextCursor(this) -> Cursor | None:
        if (this.cursor_ is None and not this.hasMore) or (
                this.cursor_ is not None and this.cursor_.pointsToNextItems() and not this.hasMore):
            return None
        if not this.items:
            return None
        return this.getCursorForItem(this.items[-1], True)

    def previousCursor(this) -> Cursor | None:
        if this.cursor_ is None or (this.cursor_.pointsToPreviousItems() and not this.hasMore):
            return None
        if not this.items:
            return None
        return this.getCursorForItem(this.items[0], False)

    def getCursorForItem(this, item: Any, isNext: bool = True) -> Cursor:
        return Cursor(this.getParametersForItem(item), isNext)

    def getParametersForItem(this, item: Any) -> dict[str, Any]:
        """The item's value for each order-by column, falling back to the name after the table prefix."""
        values = {}
        for name in this.parameters:
            if not name:
                continue
            shortName = name.rsplit(".", 1)[-1]
            value = _readItem(item, name)
            if value is None:
                value = _readItem(item, shortName)
            values[name] = _primitive(value)
        return values

    # URLs -----------------------------------------------------------------------

    def url(this, cursor: Cursor | None) -> str:
        parameters = {} if cursor is None else {this.cursorName: cursor.encode()}
        if this.query:
            parameters = {**this.query, **parameters}
        separator = "&" if "?" in this.path else "?"
        fragment = f"#{this.fragment}" if this.fragment else ""
        return f"{this.path}{separator}{urlencode(parameters)}{fragment}"

    def nextPageUrl(this) -> str | None:
        nextCursor = this.nextCursor()
        return None if nextCursor is None else this.url(nextCursor)

    def previousPageUrl(this) -> str | None:
        previousCursor = this.previousCursor()
        return None if previousCursor is None else this.url(previousCursor)

    def withPath(this, path: str) -> Self:
        this.path = path
        return this

    def setPath(this, path: str) -> Self:
        return this.withPath(path)

    def appends(this, key: str | dict, value: Any = None) -> Self:
        if isinstance(key, dict):
            this.query.update({name: item for name, item in key.items() if name != this.cursorName})
        elif key != this.cursorName:
            this.query[key] = value
        return this

    def withQueryString(this) -> Self:
        return this.appends(Paginator.resolveQueryString())

    def withFragment(this, fragment: str | None) -> Self:
        this.fragment = fragment
        return this

    # State ----------------------------------------------------------------------

    def hasMorePages(this) -> bool:
        return ((this.cursor_ is None and this.hasMore)
                or (this.cursor_ is not None and this.cursor_.pointsToNextItems() and this.hasMore)
                or (this.cursor_ is not None and this.cursor_.pointsToPreviousItems()))

    def hasPages(this) -> bool:
        return not this.onFirstPage() or this.hasMorePages()

    def onFirstPage(this) -> bool:
        return this.cursor_ is None or (this.cursor_.pointsToPreviousItems() and not this.hasMore)

    def onLastPage(this) -> bool:
        return not this.hasMorePages()

    def getCollection(this) -> Collection[ItemT]:
        return this.items

    def through(this, callback: Callable[[Any], Any]) -> "CursorPaginator":
        this.items = this.items.map(callback)
        return this

    def count(this) -> int:
        return len(this.items)

    def isEmpty(this) -> bool:
        return len(this.items) == 0

    def isNotEmpty(this) -> bool:
        return len(this.items) > 0

    def __iter__(this) -> Iterator[ItemT]:
        return iter(this.items)

    def __len__(this) -> int:
        return len(this.items)

    def __getitem__(this, index: int) -> ItemT:
        return this.items[index]

    def toDict(this) -> dict[str, Any]:
        nextCursor = this.nextCursor()
        previousCursor = this.previousCursor()
        return {
            "data": this.items.toDict(),
            "path": this.path,
            "per_page": this.perPage,
            "next_cursor": nextCursor.encode() if nextCursor else None,
            "next_page_url": this.url(nextCursor) if nextCursor else None,
            "prev_cursor": previousCursor.encode() if previousCursor else None,
            "prev_page_url": this.url(previousCursor) if previousCursor else None,
        }

    def toArray(this) -> dict[str, Any]:
        return this.toDict()

    def toJson(this, **options: Any) -> str:
        from venomorm.casts import _jsonDefault

        return json.dumps(this.toDict(), default=_jsonDefault, **options)

    def toResponse(this):
        from starlette.responses import JSONResponse

        return JSONResponse(this.toDict())


def _readItem(item: Any, key: str) -> Any:
    if isinstance(item, dict):
        return item.get(key)
    getter = getattr(item, "getAttribute", None)
    if callable(getter):
        return getter(key)
    return getattr(item, key, None)


def _primitive(value: Any) -> Any:
    """Cursor values go into JSON, so dates and decimals become the strings the database compares with."""
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if hasattr(value, "value") and type(value).__module__ != "builtins" and hasattr(type(value), "__members__"):
        return value.value
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise ValueError("Only primitive values, dates and enums can be used as cursor parameters.")
    return value
