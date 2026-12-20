"""The async methods added in 0.0.12: quiet model writes, aggregate loads, route binding, the
remaining query builder and connection methods, and the relation writes that were sync only.
Run for real on SQLite through aiosqlite, except where a test says it uses the in-memory database."""

import pytest

from tests.asyncsupport import asyncBlog, fileDatabase, run  # noqa: F401  (fixtures)
from venomorm import (
    DB,
    BelongsTo,
    BelongsToMany,
    HasMany,
    HasUuids,
    Model,
    MorphMany,
    MorphTo,
    QueryException,
    Schema,
    SoftDeletes,
)

EVENTS = ["saving", "saved", "creating", "created", "updating", "updated", "deleting", "deleted",
          "trashed", "forceDeleting", "forceDeleted", "restoring", "restored"]


def makeBulletins():
    with Schema.create("bulletins") as table:
        table.id()
        table.string("title")
        table.integer("views").default(0)
        table.string("checked_at").nullable()
        table.timestamps()
        table.softDeletes()
    with Schema.create("reactions") as table:
        table.id()
        table.unsignedBigInteger("bulletin_id")
        table.integer("votes").default(0)
        table.timestamps()

    heard = []

    class Bulletin(Model, SoftDeletes):
        guarded = []
        reactions = HasMany("Reaction")

    class Reaction(Model):
        guarded = []
        bulletin = BelongsTo("Bulletin")

    for event in EVENTS:
        Bulletin._listeners.setdefault(event, []).append(lambda bulletin, event=event: heard.append(event))
    return Bulletin, Reaction, heard


@pytest.fixture
def bulletins(fileDatabase):  # noqa: F811
    return makeBulletins()


# Quiet model writes ---------------------------------------------------------------------------


def test_update_quietly_saves_without_events(bulletins):
    Bulletin, _, heard = bulletins

    async def work():
        bulletin = await Bulletin.createAsync({"title": "Draft"})
        heard.clear()
        assert await bulletin.updateQuietlyAsync({"title": "Quiet"}) is True
        assert heard == []
        assert (await Bulletin.findAsync(bulletin.id)).title == "Quiet"
        await bulletin.updateAsync({"title": "Loud"})
        assert heard == ["saving", "updating", "updated", "saved"]
    run(work())


def test_increment_and_decrement_quietly(bulletins):
    Bulletin, _, heard = bulletins

    async def work():
        bulletin = await Bulletin.createAsync({"title": "Counted"})
        heard.clear()
        assert await bulletin.incrementQuietlyAsync("views", 5) == 1
        assert await bulletin.decrementQuietlyAsync("views", 2, {"title": "Counted twice"}) == 1
        assert heard == []
        assert bulletin.views == 3 and bulletin.title == "Counted twice"
        fresh = await Bulletin.findAsync(bulletin.id)
        assert fresh.views == 3 and fresh.title == "Counted twice"
    run(work())


def test_touch_quietly(bulletins):
    Bulletin, _, heard = bulletins

    async def work():
        bulletin = await Bulletin.createAsync({"title": "Stamped"})
        await DB.table("bulletins").updateAsync({"updated_at": "2000-01-01 00:00:00", "checked_at": None})
        await bulletin.refreshAsync()
        heard.clear()
        assert await bulletin.touchQuietlyAsync() is True
        assert await bulletin.touchQuietlyAsync("checked_at") is True
        assert heard == []
        row = await DB.table("bulletins").firstAsync()
        assert row["updated_at"] != "2000-01-01 00:00:00" and row["checked_at"] is not None
    run(work())


def test_delete_restore_and_force_delete_quietly(bulletins):
    Bulletin, _, heard = bulletins

    async def work():
        bulletin = await Bulletin.createAsync({"title": "Binned"})
        heard.clear()
        assert await bulletin.deleteQuietlyAsync() is True
        assert bulletin.trashed() and await Bulletin.countAsync() == 0
        assert await bulletin.restoreQuietlyAsync() is True
        assert not bulletin.trashed() and await Bulletin.countAsync() == 1
        assert await bulletin.forceDeleteQuietlyAsync() is True
        assert bulletin.exists is False and await Bulletin.withTrashed().countAsync() == 0
        assert heard == []
        assert await bulletin.forceDeleteQuietlyAsync() is None        # already gone, as forceDelete() answers

        loud = await Bulletin.createAsync({"title": "Loud"})
        heard.clear()
        await loud.deleteAsync()
        await loud.restoreAsync()
        await loud.forceDeleteAsync()
        assert heard == ["deleting", "trashed", "deleted", "restoring", "saving", "updating", "updated", "saved",
                         "restored", "forceDeleting", "forceDeleted"]
    run(work())


def test_quiet_writes_mute_only_their_own_call(bulletins):
    Bulletin, _, heard = bulletins

    async def work():
        bulletin = await Bulletin.createAsync({"title": "Once"})
        await bulletin.updateQuietlyAsync({"title": "Twice"})
        heard.clear()
        await bulletin.updateAsync({"title": "Thrice"})
        return list(heard)
    assert run(work()) == ["saving", "updating", "updated", "saved"]


# Touches ------------------------------------------------------------------------------------------


def test_without_touching_async_leaves_the_owner_alone(fileDatabase):  # noqa: F811
    with Schema.create("topics") as table:
        table.id()
        table.string("title")
        table.timestamps()
    with Schema.create("answers") as table:
        table.id()
        table.unsignedBigInteger("topic_id")
        table.string("body")
        table.timestamps()

    class Topic(Model):
        guarded = []

    class Answer(Model):
        guarded = []
        touches = ["topic"]
        topic = BelongsTo("Topic")

    async def work():
        topic = await Topic.createAsync({"title": "Async"})
        await DB.table("topics").updateAsync({"updated_at": "2000-01-01 00:00:00"})

        async def answer():
            return await Answer.createAsync({"topic_id": topic.id, "body": "quiet"})
        created = await Model.withoutTouchingAsync(answer)
        assert created.exists
        untouched = await DB.table("topics").valueAsync("updated_at")
        await Model.withoutTouchingOnAsync([Topic], lambda: Answer.createAsync({"topic_id": topic.id, "body": "also quiet"}))
        stillUntouched = await DB.table("topics").valueAsync("updated_at")
        assert not Model.isIgnoringTouch(Topic)
        await Answer.createAsync({"topic_id": topic.id, "body": "loud"})
        touched = await DB.table("topics").valueAsync("updated_at")
        return untouched, stillUntouched, touched
    untouched, stillUntouched, touched = run(work())
    assert untouched == stillUntouched == "2000-01-01 00:00:00"
    assert touched != "2000-01-01 00:00:00"


# Aggregates on models and collections ---------------------------------------------------------------


def seedReactions(Bulletin, Reaction):
    async def seed():
        voted = await Bulletin.createAsync({"title": "Voted"})
        quiet = await Bulletin.createAsync({"title": "Quiet"})
        for votes in (2, 5, 8):
            await Reaction.createAsync({"bulletin_id": voted.id, "votes": votes})
        return voted, quiet
    return seed()


def test_model_load_aggregates(bulletins):
    Bulletin, Reaction, _ = bulletins

    async def work():
        voted, quiet = await seedReactions(Bulletin, Reaction)
        assert await voted.loadSumAsync("reactions", "votes") is voted
        await voted.loadAvgAsync("reactions", "votes")
        await voted.loadMinAsync("reactions", "votes")
        await voted.loadMaxAsync("reactions", "votes")
        await voted.loadExistsAsync("reactions")
        await voted.loadAggregateAsync("reactions", "votes", "count")
        assert voted.reactions_sum_votes == 15 and voted.reactions_avg_votes == 5
        assert voted.reactions_min_votes == 2 and voted.reactions_max_votes == 8
        assert voted.reactions_exists is True and voted.reactions_count_votes == 3
        await quiet.loadSumAsync("reactions", "votes")
        await quiet.loadExistsAsync("reactions")
        assert quiet.reactions_sum_votes is None and quiet.reactions_exists is False
        assert quiet.isClean()
    run(work())


def test_model_load_aggregate_with_a_constraint(bulletins):
    Bulletin, Reaction, _ = bulletins

    async def work():
        voted, _ = await seedReactions(Bulletin, Reaction)
        await voted.loadSumAsync({"reactions": lambda query: query.where("votes", ">", 3)}, "votes")
        return voted.reactions_sum_votes
    assert run(work()) == 13


def test_collection_load_aggregates(bulletins):
    Bulletin, Reaction, _ = bulletins

    async def work():
        await seedReactions(Bulletin, Reaction)
        found = await Bulletin.orderBy("id").getAsync()
        assert await found.loadSumAsync("reactions", "votes") is found
        await found.loadAvgAsync("reactions", "votes")
        await found.loadMinAsync("reactions", "votes")
        await found.loadMaxAsync("reactions", "votes")
        await found.loadExistsAsync("reactions")
        assert [bulletin.reactions_sum_votes for bulletin in found] == [15, None]
        assert [bulletin.reactions_avg_votes for bulletin in found] == [5, None]
        assert [bulletin.reactions_min_votes for bulletin in found] == [2, None]
        assert [bulletin.reactions_max_votes for bulletin in found] == [8, None]
        assert [bulletin.reactions_exists for bulletin in found] == [True, False]
        sync = Bulletin.orderBy("id").get().loadSum("reactions", "votes").loadExists("reactions")
        assert [(bulletin.reactions_sum_votes, bulletin.reactions_exists) for bulletin in sync] == [(15, True), (None, False)]
    run(work())


def test_collection_fresh(bulletins):
    Bulletin, Reaction, _ = bulletins

    async def work():
        voted, quiet = await seedReactions(Bulletin, Reaction)
        third = await Bulletin.createAsync({"title": "Third"})
        held = await Bulletin.orderByDesc("id").getAsync()
        await DB.table("bulletins").where("id", voted.id).updateAsync({"title": "Renamed"})
        await quiet.deleteAsync()
        fresh = await held.freshAsync()
        assert [bulletin.title for bulletin in fresh] == ["Third", "Renamed"]
        assert [bulletin.title for bulletin in held] == ["Third", "Quiet", "Voted"]     # the old ones are untouched
        withReactions = await held.freshAsync("reactions")
        assert withReactions[1].relationLoaded("reactions") and len(withReactions[1].reactions) == 3
        assert [bulletin.id for bulletin in held.fresh()] == [third.id, voted.id]
        assert list(await type(held)([]).freshAsync()) == []
    run(work())


# Route binding ---------------------------------------------------------------------------------------


def test_resolve_route_binding(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        ada = await User.createAsync({"name": "Ada", "email": "ada@example.com"})
        assert (await User.resolveRouteBindingAsync(ada.id)).name == "Ada"
        assert (await User.resolveRouteBindingAsync(str(ada.id))).id == ada.id
        assert (await User.resolveRouteBindingAsync("ada@example.com", "email")).id == ada.id
        assert await User.resolveRouteBindingAsync(99) is None
        assert await User.resolveRouteBindingAsync("nobody@example.com", "email") is None
        assert User.resolveRouteBinding("ada@example.com", "email").id == ada.id
    run(work())


def test_resolve_route_binding_refuses_a_malformed_uuid(fileDatabase):  # noqa: F811
    with Schema.create("vouchers") as table:
        table.uuid("id").primary()
        table.string("name")
        table.timestamps()

    class Voucher(Model, HasUuids):
        guarded = []

    async def work():
        voucher = await Voucher.createAsync({"name": "api"})
        DB.enableQueryLog()
        DB.flushQueryLog()
        assert await Voucher.resolveRouteBindingAsync("not-a-uuid") is None
        assert DB.getQueryLog() == []                  # answered without asking the database
        assert (await Voucher.resolveRouteBindingAsync(voucher.id)).name == "api"
    run(work())


# The query builder --------------------------------------------------------------------------------


def makePeople():
    with Schema.create("people") as table:
        table.id()
        table.string("name")
        table.string("email").unique()
        table.integer("age")
    with Schema.create("archive") as table:
        table.id()
        table.string("name")
        table.string("email").unique()
    DB.table("people").insert([
        {"name": "Ada", "email": "ada@example.com", "age": 36},
        {"name": "Bob", "email": "bob@example.com", "age": 41},
        {"name": "Cy", "email": "cy@example.com", "age": 29},
        {"name": "Dee", "email": "dee@example.com", "age": 52},
        {"name": "Eve", "email": "eve@example.com", "age": 33},
    ])


@pytest.fixture
def people(fileDatabase):  # noqa: F811
    makePeople()


def test_implode(people):
    async def work():
        assert await DB.table("people").orderBy("id").implodeAsync("name", ", ") == "Ada, Bob, Cy, Dee, Eve"
        assert await DB.table("people").where("age", ">", 40).orderBy("id").implodeAsync("age") == "4152"
        assert await DB.table("people").where("age", ">", 99).implodeAsync("name", ", ") == ""
    run(work())


def test_explain(people):
    async def work():
        query = DB.table("people").where("email", "ada@example.com")
        plan = await query.explainAsync()
        assert plan and "detail" in plan[0]
        assert list(plan) == list(DB.table("people").where("email", "ada@example.com").explain())
    run(work())


def test_chunk_by_id_desc(people):
    async def work():
        pages = []
        assert await DB.table("people").chunkByIdDescAsync(2, lambda rows, page: pages.append(
            (page, [row["id"] for row in rows]))) is True
        assert pages == [(1, [5, 4]), (2, [3, 2]), (3, [1])]

        stopped = []

        async def stopAfterOne(rows):
            stopped.append([row["name"] for row in rows])
            return False
        assert await DB.table("people").where("age", "<", 50).chunkByIdDescAsync(2, stopAfterOne) is False
        assert stopped == [["Eve", "Cy"]]

        aliased = []
        await DB.table("people").select("id as person_id", "name").chunkByIdDescAsync(
            3, lambda rows: aliased.append([row["person_id"] for row in rows]), "id", "person_id")
        assert aliased == [[5, 4, 3], [2, 1]]

        with pytest.raises(QueryException, match="person_id"):
            await DB.table("people").select("name").chunkByIdDescAsync(2, lambda rows: None, "id", "person_id")
    run(work())


def test_ordered_chunk_by_id_and_chunk_by_id_agree(people):
    async def work():
        upward, downward = [], []
        await DB.table("people").orderedChunkByIdAsync(2, lambda rows: upward.append([row["id"] for row in rows]))
        await DB.table("people").orderedChunkByIdAsync(2, lambda rows: downward.append([row["id"] for row in rows]),
                                                       descending=True)
        plain = []
        await DB.table("people").chunkByIdAsync(2, lambda rows: plain.append([row["id"] for row in rows]))
        return upward, downward, plain
    upward, downward, plain = run(work())
    assert upward == plain == [[1, 2], [3, 4], [5]]
    assert downward == [[5, 4], [3, 2], [1]]


def test_model_chunk_by_id_desc_hydrates_and_keeps_scopes(bulletins):
    Bulletin, Reaction, _ = bulletins

    async def work():
        for title in ("One", "Two", "Three", "Four"):
            await Bulletin.createAsync({"title": title})
        gone = await Bulletin.where("title", "Two").firstAsync()
        await gone.deleteAsync()                    # soft deleted, so the global scope leaves it out
        pages = []
        await Bulletin.query().chunkByIdDescAsync(2, lambda models: pages.append([model.title for model in models]))
        assert pages == [["Four", "Three"], ["One"]]
        assert all(isinstance(model, Bulletin) for model in await Bulletin.allAsync())
        everything = []
        await Bulletin.withTrashed().chunkByIdDescAsync(3, lambda models: everything.append(len(models)))
        assert everything == [3, 1]
    run(work())


def test_insert_or_ignore_using(people):
    async def work():
        await DB.table("archive").insertAsync({"name": "Ada (kept)", "email": "ada@example.com"})
        copied = await DB.table("archive").insertOrIgnoreUsingAsync(
            ["name", "email"], DB.table("people").select("name", "email").where("age", "<", 40))
        assert copied == 2                           # Cy and Eve; Ada is already there
        names = await DB.table("archive").orderBy("id").pluckAsync("name")
        assert list(names) == ["Ada (kept)", "Cy", "Eve"]
        again = await DB.table("archive").insertOrIgnoreUsingAsync(
            ["name", "email"], lambda query: query.from_("people").select("name", "email"))
        assert again == 2 and await DB.table("archive").countAsync() == 5
    run(work())


def test_update_from_raises_off_postgres(people):
    async def work():
        with pytest.raises(QueryException, match="updateFrom"):
            await DB.table("people").join("archive", "archive.email", "=", "people.email").updateFromAsync({"age": 1})
        assert await DB.table("people").sumAsync("age") == 191
    run(work())


# The connection and the DB facade -------------------------------------------------------------------------


def test_unprepared_runs_several_statements(fileDatabase):  # noqa: F811
    async def work():
        DB.enableQueryLog()
        assert await DB.unpreparedAsync("""
            create table notes (id integer primary key, body text);
            insert into notes (body) values ('first; with a semicolon');
            insert into notes (body) values ('100% sure');
        """) is True
        rows = await DB.table("notes").orderBy("id").pluckAsync("body")
        assert list(rows) == ["first; with a semicolon", "100% sure"]
        logged = DB.getQueryLog()
        assert "create table notes" in logged[0]["query"] and logged[0]["bindings"] == []
        assert await DB.connection().unpreparedAsync("delete from notes where body like '100%'") is True
        assert await DB.table("notes").countAsync() == 1
    run(work())


def test_unprepared_errors_carry_the_sql(fileDatabase):  # noqa: F811
    async def work():
        with pytest.raises(QueryException, match="no such table") as caught:
            await DB.unpreparedAsync("insert into missing (id) values (1)")
        assert caught.value.sql == "insert into missing (id) values (1)"
        # the connection went back to the pool and still works
        assert await DB.scalarAsync("select 1") == 1
    run(work())


def test_unprepared_on_the_in_memory_database():
    """In-memory SQLite runs async queries on the sync connection, through a thread."""
    DB.configure({"default": "sqlite", "connections": {"sqlite": {"driver": "sqlite", "database": ":memory:"}}})

    async def work():
        await DB.unpreparedAsync("create table notes (id integer primary key, body text); "
                                 "insert into notes (body) values ('a'); insert into notes (body) values ('b');")
        return await DB.table("notes").countAsync()
    assert run(work()) == 2
    assert DB.table("notes").count() == 2             # the very same database the sync side reads


def test_affecting_statement(people):
    async def work():
        changed = await DB.affectingStatementAsync("update people set age = age + 1 where age > ?", [35])
        assert changed == 3
        assert await DB.connection().affectingStatementAsync("delete from people where name = ?", ["Nobody"]) == 0
        assert await DB.table("people").where("name", "Dee").valueAsync("age") == 53
        assert DB.affectingStatement("update people set age = ? where name = ?", [1, "Cy"]) == 1
        assert DB.connection().affectingStatement("delete from people where age = ?", [1]) == 1
    run(work())


# Relations --------------------------------------------------------------------------------------------------


def makeDuties():
    with Schema.create("crews") as table:
        table.id()
        table.string("name")
    with Schema.create("duties") as table:
        table.id()
        table.string("name")
    with Schema.create("crew_duty") as table:
        table.unsignedBigInteger("crew_id")
        table.unsignedBigInteger("duty_id")
        table.boolean("active").default(False)
        table.string("granted_by").nullable()

    class Crew(Model):
        guarded = []
        timestamps = False
        duties = BelongsToMany("Duty").withPivot("active", "granted_by")

    class Duty(Model):
        guarded = []
        timestamps = False

    return Crew, Duty


def test_sync_with_pivot_values(fileDatabase):  # noqa: F811
    Crew, Duty = makeDuties()

    async def work():
        ada = await Crew.createAsync({"name": "Ada"})
        for name in ("reader", "writer", "admin"):
            await Duty.createAsync({"name": name})
        first = await ada.duties().syncWithPivotValuesAsync([1, 2], {"active": True, "granted_by": "setup"})
        assert first == {"attached": [1, 2], "detached": [], "updated": []}
        second = await ada.duties().syncWithPivotValuesAsync([2, 3], {"active": False, "granted_by": "review"})
        assert second == {"attached": [3], "detached": [1], "updated": [2]}
        rows = await DB.table("crew_duty").orderBy("duty_id").getAsync()
        assert [(row["duty_id"], bool(row["active"]), row["granted_by"]) for row in rows] == \
            [(2, False, "review"), (3, False, "review")]
        kept = await ada.duties().syncWithPivotValuesAsync([1], {"active": True}, detaching=False)
        assert kept == {"attached": [1], "detached": [], "updated": []}
        duties = await ada.duties().orderBy("duties.id").getAsync()
        assert [(duty.name, bool(duty.pivot.active)) for duty in duties] == [("reader", True), ("writer", False), ("admin", False)]
    run(work())


def makeAnnotations():
    with Schema.create("realms") as table:
        table.id()
        table.string("name")
    with Schema.create("residents") as table:
        table.id()
        table.unsignedBigInteger("realm_id")
        table.string("name")
    with Schema.create("pamphlets") as table:
        table.id()
        table.unsignedBigInteger("resident_id")
        table.string("title")
    with Schema.create("annotations") as table:
        table.id()
        table.string("body")
        table.unsignedBigInteger("annotatable_id").nullable()
        table.string("annotatable_type").nullable()

    class Realm(Model):
        guarded = []
        timestamps = False

    class Resident(Model):
        guarded = []
        timestamps = False
        realm = BelongsTo("Realm")
        annotations = MorphMany("Annotation", "annotatable")

    class Pamphlet(Model):
        guarded = []
        timestamps = False
        resident = BelongsTo("Resident")
        annotations = MorphMany("Annotation", "annotatable")

    class Annotation(Model):
        guarded = []
        timestamps = False
        annotatable = MorphTo()

    return Realm, Resident, Pamphlet, Annotation


def test_morph_many_save_sets_the_type(fileDatabase):  # noqa: F811
    _, Resident, Pamphlet, Annotation = makeAnnotations()

    async def work():
        ada = await Resident.createAsync({"realm_id": 1, "name": "Ada"})
        pamphlet = await Pamphlet.createAsync({"resident_id": ada.id, "title": "On engines"})
        saved = await pamphlet.annotations().saveAsync(Annotation({"body": "saved through the pamphlet"}))
        assert saved.exists and saved.annotatable_type == Pamphlet.getMorphClass() and saved.annotatable_id == pamphlet.id
        many = await ada.annotations().saveManyAsync([Annotation({"body": "one"}), Annotation({"body": "two"})])
        assert [annotation.annotatable_type for annotation in many] == [Resident.getMorphClass()] * 2
        assert [annotation.body for annotation in await pamphlet.annotations().getAsync()] == ["saved through the pamphlet"]
        assert [annotation.body for annotation in await ada.annotations().getAsync()] == ["one", "two"]
        row = await DB.table("annotations").where("id", saved.id).firstAsync()
        assert row["annotatable_type"] == Pamphlet.getMorphClass()
    run(work())


def test_load_morph(fileDatabase):  # noqa: F811
    Realm, Resident, Pamphlet, Annotation = makeAnnotations()

    async def work():
        land = await Realm.createAsync({"name": "Land"})
        ada = await Resident.createAsync({"realm_id": land.id, "name": "Ada"})
        pamphlet = await Pamphlet.createAsync({"resident_id": ada.id, "title": "On engines"})
        await pamphlet.annotations().createAsync({"body": "on the pamphlet"})
        await ada.annotations().createAsync({"body": "on Ada"})
        await Annotation.createAsync({"body": "on nothing"})

        annotations = await Annotation.orderBy("id").getAsync()
        assert not annotations[0].relationLoaded("annotatable")
        assert await annotations.loadMorphAsync("annotatable", {Pamphlet: "resident", "Resident": ["realm"]}) is annotations
        onPamphlet, onAda, onNothing = annotations
        assert onPamphlet.annotatable.relationLoaded("resident") and onPamphlet.annotatable.resident.name == "Ada"
        assert onAda.annotatable.relationLoaded("realm") and onAda.annotatable.realm.name == "Land"
        assert onNothing.annotatable is None

        eager = await Annotation.with_("annotatable").orderBy("id").getAsync()
        await eager.loadMorphAsync("annotatable", {Pamphlet: ["resident"]})
        assert eager[0].annotatable.resident.name == "Ada"
        assert not eager[1].annotatable.relationLoaded("realm")
    run(work())


# Notifications ------------------------------------------------------------------------------------


def test_database_notification_mark_as_read_and_unread(fileDatabase):  # noqa: F811
    from venomorm.venom import DatabaseNotification

    with Schema.create("notifications") as table:
        table.string("id").primary()
        table.string("type")
        table.text("data")
        table.string("read_at").nullable()
        table.timestamps()

    async def work():
        await DatabaseNotification.createAsync({"id": "n1", "type": "Welcome", "data": {"hello": "world"}})
        notification = await DatabaseNotification.findAsync("n1")
        assert notification.unread()
        await notification.markAsReadAsync()
        assert notification.read() and (await DatabaseNotification.findAsync("n1")).read()
        stamped = await DB.table("notifications").valueAsync("read_at")
        await notification.markAsReadAsync()          # already read: left as it is
        assert await DB.table("notifications").valueAsync("read_at") == stamped
        await notification.markAsUnreadAsync()
        assert (await DatabaseNotification.findAsync("n1")).unread()
    run(work())
