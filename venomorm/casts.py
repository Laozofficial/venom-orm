"""Attribute casting: Laravel's `casts = {'published': 'bool', 'meta': 'json'}`."""

from __future__ import annotations

import datetime
import decimal
import enum
import json
import re
from typing import Any, Callable

DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
# A date and time that ends in Z or an offset such as +02:00
_NAMES_A_ZONE = re.compile(r"\d:\d\d(:\d\d(\.\d+)?)?\s?(Z|[+-]\d\d:?\d\d)$", re.IGNORECASE)

# The class datetime casts and timestamps come back as. Laravel's Date::use(Carbon): a framework
# can hand out its own datetime subclass, e.g. useDateClass(Carbon.instance).
_dateFactory: Callable[[datetime.datetime], datetime.datetime] | None = None


class JsonText(str):
    """A string out of a json column that the database driver has decoded already. `'123'` stored as
    JSON must not be decoded a second time into the number 123."""

    @staticmethod
    def loads(text: str | bytes) -> Any:
        decoded = json.loads(text)
        return JsonText(decoded) if isinstance(decoded, str) else decoded


def useDateClass(factory: Callable[[datetime.datetime], datetime.datetime] | None) -> None:
    """Make every datetime attribute an instance of your own class: useDateClass(Carbon.instance).
    Pass None to go back to plain datetimes."""
    global _dateFactory
    _dateFactory = factory


def _asDateClass(value: Any) -> Any:
    if _dateFactory is not None and isinstance(value, datetime.datetime):
        return _dateFactory(value)
    return value


def castFromDatabase(value: Any, castType: Any, model: Any = None, key: str | None = None) -> Any:
    caster = resolveCaster(castType)
    if caster is not None:
        if not hasattr(caster, "get"):
            return value  # an inbound-only cast changes values on the way in only
        return caster.get(model, key, value, getattr(model, "attributes", {}) if model is not None else {})
    if value is None:
        return None
    base, _, argument = castType.partition(":")
    base = base.lower()
    if base == "encrypted":
        decrypted = decryptValue(value)
        return castFromDatabase(decrypted, argument) if argument else decrypted
    if base == "hashed":
        return value
    if base in ("int", "integer"):
        return int(value)
    if base in ("real", "float", "double"):
        return float(value)
    if base == "decimal":
        places = int(argument or 2)
        return round(decimal.Decimal(str(value)), places)
    if base == "string":
        return str(value)
    if base in ("bool", "boolean"):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "t")
        return bool(value)
    if base in ("json", "array", "dict", "list", "object", "collection"):
        if isinstance(value, (dict, list)):
            decoded = value
        elif isinstance(value, JsonText):
            return str(value)
        else:
            try:
                decoded = json.loads(value)
            except (TypeError, ValueError):
                return value
        if base == "collection":
            from venomorm.collection import Collection

            return Collection(decoded) if isinstance(decoded, (list, dict)) else decoded
        return decoded
    if base in ("datetime", "immutable_datetime", "custom_datetime"):
        return _asDateClass(toDatetime(value))
    if base in ("date", "immutable_date"):
        parsed = toDatetime(value)
        return parsed.date() if isinstance(parsed, datetime.datetime) else parsed
    if base == "timestamp":
        parsed = toDatetime(value)
        return int(parsed.timestamp()) if isinstance(parsed, datetime.datetime) else value
    return value


def castToDatabase(value: Any, castType: Any, model: Any = None, key: str | None = None) -> Any:
    caster = resolveCaster(castType)
    if caster is not None:
        if not hasattr(caster, "set"):
            return value
        return caster.set(model, key, value, getattr(model, "attributes", {}) if model is not None else {})
    if value is None:
        return None
    base, _, argument = castType.partition(":")
    base = base.lower()
    if base == "encrypted":
        stored = castToDatabase(value, argument) if argument else value
        if not isinstance(stored, str):
            stored = json.dumps(stored, default=str) if isinstance(stored, (dict, list)) else str(stored)
        return encryptValue(stored)
    if base == "hashed":
        return hashValue(value)
    if base in ("json", "array", "dict", "list", "object", "collection"):
        if hasattr(value, "all") and callable(value.all) and isinstance(value, list):
            value = value.all()  # a Collection, keyed or not
        return json.dumps(value, default=_jsonDefault)
    if base in ("bool", "boolean"):
        # stays a Python bool: each grammar's prepareBindings turns it into what its database wants.
        # Form input arrives as text, and bool("0") is True in Python, so strings read as PHP reads them.
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "t")
        return bool(value)
    if base in ("datetime", "date", "immutable_datetime", "immutable_date", "custom_datetime", "timestamp"):
        if isinstance(value, str) and _NAMES_A_ZONE.search(value.strip()):
            # '2026-01-01T10:00:00+02:00' is a moment, so it is stored as that moment in the app's timezone
            value = toDatetime(value)
        if isinstance(value, datetime.datetime):
            return inAppZone(value).strftime(DATE_FORMAT)
        if isinstance(value, datetime.date):
            return value.isoformat()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.datetime.fromtimestamp(value, appZone()).strftime(DATE_FORMAT)
        return value
    if base == "decimal":
        return str(value)
    return value


def toDatetime(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day)
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(value)
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 19 and text[10] == " " and DATE_FORMAT == "%Y-%m-%d %H:%M:%S":
            # The stored layout, by far the common case: read without the slower layout search
            try:
                return datetime.datetime.fromisoformat(text)
            except ValueError:
                pass
        for layout in (DATE_FORMAT, "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
            try:
                if _NAMES_A_ZONE.search(text):
                    break
                return datetime.datetime.strptime(text[:26] if "." in text else text[:19] if len(text) > 19 and "T" not in text[19:] else text, layout)
            except ValueError:
                continue
        try:
            return datetime.datetime.fromisoformat(text)
        except ValueError:
            return value
    return value


_clock: Callable[[], datetime.datetime] | None = None


def useNow(clock: Callable[[], datetime.datetime] | None) -> None:
    """Where timestamps come from. A framework passes its own clock, so created_at follows the
    app's timezone and frozen test time (Carbon::setTestNow). None goes back to the local clock."""
    global _clock
    _clock = clock


def now() -> datetime.datetime:
    current = _clock() if _clock is not None else datetime.datetime.now()
    # Stored without a zone, the way Laravel writes `Y-m-d H:i:s`
    return current.replace(microsecond=0, tzinfo=None)


def appZone() -> datetime.tzinfo | None:
    """The timezone stored dates are in: the clock's (useNow), or None for the machine's own."""
    return _clock().tzinfo if _clock is not None else None


def inAppZone(value: datetime.datetime) -> datetime.datetime:
    """The same moment, as the app's timezone writes it. A date without a zone is in that timezone already."""
    return value if value.tzinfo is None else value.astimezone(appZone())


def serializeDate(value: datetime.datetime) -> str:
    """A moment as JSON carries it, in UTC as in Laravel: 2026-12-28T08:46:55.000000Z."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=appZone())  # still None without a clock: the machine's own timezone
    return value.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _jsonDefault(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if hasattr(value, "toDict"):
        return value.toDict()
    return str(value)


# Encrypted and hashed casts ---------------------------------------------------

_encrypter: Any = None
_hasher: Any = None


def useEncrypter(encrypter: Any) -> None:
    """What the `encrypted` casts use. Anything with encryptString/decryptString (Venom's Crypt)
    or encrypt/decrypt (cryptography's Fernet) works: useEncrypter(Fernet(key))."""
    global _encrypter
    _encrypter = encrypter


class Pbkdf2Hasher:
    """The hashed cast's hasher when none is set: salted PBKDF2-SHA256 from the standard library,
    stored as pbkdf2_sha256$iterations$salt$hash. Check a value with Pbkdf2Hasher().check(plain, hashed)."""

    prefix = "pbkdf2_sha256$"

    def __init__(this, iterations: int = 600_000) -> None:
        this.iterations = iterations

    def make(this, value: str) -> str:
        import base64
        import hashlib
        import secrets

        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", str(value).encode(), salt.encode(), this.iterations)
        return f"{this.prefix}{this.iterations}${salt}${base64.b64encode(digest).decode()}"

    def isHashed(this, value: Any) -> bool:
        return isinstance(value, str) and value.startswith(this.prefix) and value.count("$") == 3

    def check(this, value: str, hashed: str) -> bool:
        import base64
        import hashlib
        import hmac

        if not this.isHashed(hashed):
            return False
        _, iterations, salt, expected = hashed.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", str(value).encode(), salt.encode(), int(iterations))
        return hmac.compare_digest(base64.b64encode(digest).decode(), expected)


def useHasher(hasher: Any) -> None:
    """What the `hashed` cast uses: anything with make(value) and, ideally, isHashed(value)
    (Venom's Hash). Standalone, pass e.g. an object wrapping bcrypt or argon2."""
    global _hasher
    _hasher = hasher


def encryptValue(value: str) -> str:
    if _encrypter is None:
        raise RuntimeError("The encrypted cast needs an encrypter. Call venomorm.casts.useEncrypter(...) first, "
                           "for example with cryptography's Fernet(key). A Venom app sets this up for you.")
    if hasattr(_encrypter, "encryptString"):
        return _encrypter.encryptString(value)
    encrypted = _encrypter.encrypt(value.encode() if _wantsBytes(_encrypter) else value)
    return encrypted.decode() if isinstance(encrypted, bytes) else encrypted


def decryptValue(value: Any) -> str:
    if _encrypter is None:
        raise RuntimeError("The encrypted cast needs an encrypter. Call venomorm.casts.useEncrypter(...) first.")
    if hasattr(_encrypter, "decryptString"):
        return _encrypter.decryptString(value)
    decrypted = _encrypter.decrypt(value.encode() if isinstance(value, str) and _wantsBytes(_encrypter) else value)
    return decrypted.decode() if isinstance(decrypted, bytes) else decrypted


def _wantsBytes(encrypter: Any) -> bool:
    return type(encrypter).__name__ in ("Fernet", "MultiFernet") or getattr(encrypter, "usesBytes", False)


def hashValue(value: Any) -> Any:
    if value is None:
        return None
    hasher = _hasher if _hasher is not None else Pbkdf2Hasher()
    if hasattr(hasher, "isHashed") and hasher.isHashed(value):
        return value
    return hasher.make(value)


# Class based casts --------------------------------------------------------------

class CastsAttributes:
    """Laravel's CastsAttributes: a value object cast.

        class AddressCast(CastsAttributes):
            def get(this, model, key, value, attributes):
                return Address(attributes['address_line_one'], attributes['address_line_two'])

            def set(this, model, key, value, attributes):
                return {'address_line_one': value.lineOne, 'address_line_two': value.lineTwo}

    set() may return one value for the column, or a dict of several columns."""

    withoutObjectCaching = False

    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        return value

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        return value


class CastsInboundAttributes:
    """A cast that only changes values on the way into the database (hashing, normalising)."""

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        return value


class EnumCast(CastsAttributes):
    """casts = {'status': OrderStatus}: stored as the enum's value, read back as the member."""

    withoutObjectCaching = True

    def __init__(this, enumClass: type[enum.Enum]) -> None:
        this.enumClass = enumClass

    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None or isinstance(value, this.enumClass):
            return value
        try:
            return this.enumClass(value)
        except ValueError:
            # MySQL hands back '1' for an int-backed enum stored in a string column, and the like
            for member in this.enumClass:
                if str(member.value) == str(value):
                    return member
            raise

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None:
            return None
        if isinstance(value, this.enumClass):
            return value.value
        return this.enumClass(value).value


class AsArrayObject(CastsAttributes):
    """A JSON column read as a dict you can change in place; the change is saved:
    casts = {'options': AsArrayObject}; user.options['theme'] = 'dark'; user.save()."""

    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None:
            return None
        decoded = value if isinstance(value, (dict, list)) else json.loads(value)
        return ArrayObject(decoded) if isinstance(decoded, dict) else decoded

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None:
            return None
        return json.dumps(dict(value) if isinstance(value, dict) else value, default=_jsonDefault)


class ArrayObject(dict):
    """The dict AsArrayObject hands out."""

    def toArray(this) -> dict:
        return dict(this)

    def toDict(this) -> dict:
        return dict(this)


class AsCollection(CastsAttributes):
    """A JSON column read as a Collection you can change in place; the change is saved.
    AsCollection.of(Option) maps every item into Option(item)."""

    def __init__(this, itemClass: Any = None) -> None:
        this.itemClass = itemClass

    @classmethod
    def of(cls, itemClass: Any) -> "AsCollection":
        return cls(itemClass)

    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        from venomorm.collection import Collection

        if value is None:
            return None
        decoded = value if isinstance(value, (dict, list)) else json.loads(value)
        if this.itemClass is not None and isinstance(decoded, list):
            decoded = [this.itemClass(item) for item in decoded]
        return Collection(decoded)

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None:
            return None
        if hasattr(value, "all") and isinstance(value, list):
            value = value.all()
        return json.dumps(value, default=_jsonDefault)


class AsEnumCollection(CastsAttributes):
    """A JSON list of enum values read as a Collection of members: AsEnumCollection.of(Role)."""

    def __init__(this, enumClass: type[enum.Enum]) -> None:
        this.enumClass = enumClass

    @classmethod
    def of(cls, enumClass: type[enum.Enum]) -> "AsEnumCollection":
        return cls(enumClass)

    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        from venomorm.collection import Collection

        if value is None:
            return None
        decoded = value if isinstance(value, list) else json.loads(value)
        return Collection([EnumCast(this.enumClass).get(model, key, item, attributes) for item in decoded])

    def set(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        if value is None:
            return None
        return json.dumps([item.value if isinstance(item, enum.Enum) else this.enumClass(item).value for item in value])


class AsEnumArrayObject(AsEnumCollection):
    def get(this, model: Any, key: str, value: Any, attributes: dict) -> Any:
        found = super().get(model, key, value, attributes)
        return None if found is None else list(found)


def resolveCaster(castType: Any) -> Any:
    """The object behind a non-string cast, or None for the built-in string casts.
    An Enum class, a CastsAttributes class or instance, or a Castable with castUsing()."""
    if castType is None or isinstance(castType, str):
        return None
    if isinstance(castType, type):
        if issubclass(castType, enum.Enum):
            return _cached(castType, lambda: EnumCast(castType))
        if hasattr(castType, "castUsing"):
            return _cached(castType, lambda: castType.castUsing([]))
        return _cached(castType, castType)
    if isinstance(castType, tuple) and castType and isinstance(castType[0], type):
        # (Castable, arguments...) like Laravel's Castable::class.':argument'
        castable, *arguments = castType
        if hasattr(castable, "castUsing"):
            return castable.castUsing(arguments)
        return castable(*arguments)
    return castType


_casterInstances: dict[Any, Any] = {}


def _cached(key: Any, factory: Callable[[], Any]) -> Any:
    if key not in _casterInstances:
        _casterInstances[key] = factory()
    return _casterInstances[key]


def cachesObject(castType: Any, value: Any) -> bool:
    """Whether a cast result is kept on the model so in-place changes are saved, as Laravel caches
    objects from class casts (not enums, not plain values)."""
    caster = resolveCaster(castType)
    if caster is None or getattr(caster, "withoutObjectCaching", False):
        return False
    return value is not None and not isinstance(value, (str, int, float, bool, bytes, enum.Enum, decimal.Decimal,
                                                         datetime.date))
