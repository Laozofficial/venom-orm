"""Values keep their meaning on the way into the database, out of it, and into JSON."""

import datetime
from zoneinfo import ZoneInfo

import pytest

from venomorm import DB, Model, Schema, useNow
from venomorm.exceptions import RecordsNotFoundException

LAGOS = ZoneInfo("Africa/Lagos")


class Reading(Model):
    guarded = []
    casts = {"seen_at": "datetime", "settings": "json"}


@pytest.fixture
def readings():
    with Schema.create("readings") as table:
        table.id()
        table.string("name").nullable()
        table.dateTime("seen_at").nullable()
        table.text("settings").nullable()
        table.boolean("active").default(True)
        table.timestamps()


@pytest.fixture
def lagosApp():
    useNow(lambda: datetime.datetime(2026, 1, 1, 12, 0, tzinfo=LAGOS))
    yield
    useNow(None)


@pytest.mark.parametrize("moment", [
    datetime.datetime(2026, 1, 1, 9, 0, tzinfo=datetime.timezone.utc),
    datetime.datetime(2026, 1, 1, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5))),
    "2026-01-01T09:00:00Z",
    "2026-01-01T14:00:00+05:00",
    "2026-01-01 14:00:00.250+0500",
    datetime.datetime(2026, 1, 1, 10, 0),
    "2026-01-01 10:00:00",
])
def test_a_moment_is_stored_in_the_app_timezone_and_sent_as_utc(readings, lagosApp, moment):
    reading = Reading.create({"seen_at": moment})
    assert str(DB.table("readings").value("seen_at")) == "2026-01-01 10:00:00"
    assert reading.fresh().toDict()["seen_at"] == "2026-01-01T09:00:00.000000Z"
    assert reading.toDict()["created_at"] == "2026-01-01T11:00:00.000000Z"


def test_a_model_chooses_its_own_date_format(readings, lagosApp):
    class Plain(Reading):
        table = "readings"

        def serializeDate(this, date):
            return date.strftime("%d/%m/%Y")

    assert Plain.create({"seen_at": "2026-01-01 10:00:00"}).toDict()["seen_at"] == "01/01/2026"


@pytest.mark.parametrize("value", ["123", "true", "hello", "", '{"a": 1}', 5, None, {"a": [1]}, ["x"]])
def test_a_json_cast_gives_back_exactly_what_it_was_given(readings, value):
    Reading.create({"settings": value})
    read = Reading.first().settings
    assert read == value and type(read) is type(value)


def test_pluck_casts_as_the_attribute_does(readings):
    Reading.create({"name": "a", "seen_at": "2026-01-01 10:00:00", "active": False})
    assert Reading.pluck("seen_at").first() == Reading.value("seen_at") == datetime.datetime(2026, 1, 1, 10, 0)
    assert Reading.pluck("active", "name").all() == {"a": False}
    assert isinstance(Reading.pluck("readings.created_at").first(), datetime.datetime)


def test_union_runs_and_a_missing_row_says_so(readings):
    Reading.create({"name": "a"})
    Reading.create({"name": "b"})
    first = DB.table("readings").select("name").where("name", "a")
    second = DB.table("readings").select("name").where("name", "b")
    assert [row["name"] for row in first.union(second).orderBy("name", "desc").limit(2).get()] == ["b", "a"]
    with pytest.raises(RecordsNotFoundException):
        DB.table("readings").where("name", "nobody").firstOrFail()


def test_a_copied_model_keeps_its_json_and_a_decoded_string_is_not_decoded_again(tmp_path):
    from venomorm.casts import JsonText, castFromDatabase

    with Schema.create("settings") as table:
        table.id()
        table.text("options")

    class Setting(Model):
        fillable = ["options"]
        casts = {"options": "array"}
        timestamps = False

    for value in ({"a": [1, "2"]}, "123", ["x"]):
        original = Setting.find(Setting.create({"options": value}).id)
        copy = original.replicate()
        copy.save()
        assert Setting.find(copy.id).options == value

    # psycopg decodes a json column itself, and hands a string over as a JsonText
    decoded = JsonText.loads('"123"')
    assert castFromDatabase(decoded, "array") == "123" and type(castFromDatabase(decoded, "array")) is str
    assert JsonText.loads('{"a": 1}') == {"a": 1}
