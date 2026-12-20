"""Models in async code: the same casts, timestamps, mass assignment, events, scopes and soft
deletes as the sync methods, with each query awaited. Run for real on SQLite through aiosqlite."""

import pytest

from tests.asyncsupport import asyncBlog, fileDatabase, run  # noqa: F401  (fixtures)
from venomorm import DB, Model, ModelNotFound, SoftDeletes


def test_create_save_and_find(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        ada = await User.createAsync({"name": "Ada Lovelace", "email": "ada@example.com", "is_admin": True})
        assert ada.exists and ada.wasRecentlyCreated and ada.id == 1
        assert "is_admin" not in ada.attributes              # mass assignment: same rules as create()
        assert ada.created_at is not None and ada.updated_at is not None
        ada.name = "Ada King"
        assert await ada.saveAsync() is True
        assert ada.isClean() and ada.getChanges().keys() >= {"name"}
        found = await User.findAsync(1)
        assert found.name == "Ada King" and found.initials == "AK"
        assert await User.findAsync(99) is None
        assert [user.name for user in await User.findAsync([1])] == ["Ada King"]
        assert (await User.findOrFailAsync(1)).email == "ada@example.com"
        with pytest.raises(ModelNotFound):
            await User.findOrFailAsync(99)
        with pytest.raises(ModelNotFound):
            await User.findOrFailAsync([1, 2])
        assert [user.name for user in await User.allAsync()] == ["Ada King"]
        assert await User.where("name", "Ada King").countAsync() == 1
        assert (await User.query().firstOrFailAsync()).id == 1
        with pytest.raises(ModelNotFound):
            await User.where("name", "nobody").firstOrFailAsync()
        assert await User.where("name", "nobody").firstOrAsync(lambda: "fallback") == "fallback"

        async def later():
            return "async fallback"
        assert await User.query().findOrAsync(99, later) == "async fallback"
        assert (await User.firstWhereAsync("email", "ada@example.com")).id == 1
        assert [user.id for user in await User.findManyAsync([1, 5])] == [1]
        assert await User.query().valueAsync("email") == "ada@example.com"
        assert list(await User.query().pluckAsync("name")) == ["Ada King"]
    run(work())


def test_casts_round_trip(asyncBlog):
    Post = asyncBlog["Post"]

    async def work():
        post = await Post.createAsync({"title": "Casts", "published": True, "meta": {"tags": ["a", "b"]}})
        fresh = await Post.findAsync(post.id)
        assert fresh.published is True and fresh.meta == {"tags": ["a", "b"]}
        assert isinstance(fresh.created_at, type(post.created_at))
        sync = Post.find(post.id)
        assert sync.toDict() == fresh.toDict()
    run(work())


def test_first_or_create_update_or_create_and_first_or_new(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        ada = await User.firstOrCreateAsync({"email": "ada@example.com"}, {"name": "Ada"})
        again = await User.firstOrCreateAsync({"email": "ada@example.com"}, {"name": "Someone else"})
        assert ada.id == again.id and again.name == "Ada"
        updated = await User.updateOrCreateAsync({"email": "ada@example.com"}, {"name": "Ada L"})
        assert updated.id == ada.id and (await User.findAsync(ada.id)).name == "Ada L"
        created = await User.updateOrCreateAsync({"email": "bob@example.com"}, {"name": "Bob"})
        assert created.wasRecentlyCreated
        fresh = await User.query().firstOrNewAsync({"email": "cy@example.com"}, {"name": "Cy"})
        assert not fresh.exists and fresh.name == "Cy"
        forced = await User.query().forceCreateAsync({"name": "Dee", "email": "dee@example.com"})
        assert forced.exists
        assert await User.countAsync() == 3
    run(work())


def test_update_delete_increment_and_refresh(asyncBlog):
    User, Post = asyncBlog["User"], asyncBlog["Post"]

    async def work():
        ada = await User.createAsync({"name": "Ada", "email": "ada@example.com"})
        assert await ada.updateAsync({"name": "Ada L"}) is True
        post = await Post.createAsync({"title": "Counted", "user_id": ada.id})
        await post.incrementAsync("views", 5)
        await post.decrementAsync("views")
        assert post.views == 4 and (await Post.findAsync(post.id)).views == 4

        await DB.table("users").where("id", ada.id).updateAsync({"name": "Changed elsewhere"})
        assert (await ada.freshAsync()).name == "Changed elsewhere"
        assert ada.name == "Ada L"
        await ada.refreshAsync()
        assert ada.name == "Changed elsewhere"

        stamped = ada.updated_at
        await User.where("id", ada.id).updateAsync({"name": "Mass"})
        row = await DB.table("users").where("id", ada.id).firstAsync()
        assert row["name"] == "Mass" and row["updated_at"] is not None and stamped is not None
        await ada.touchAsync()

        assert await ada.deleteAsync() is True
        assert ada.exists is False and await User.findAsync(ada.id) is None
        assert await ada.deleteAsync() is None              # already gone, as delete() answers
        bob = await User.createAsync({"name": "Bob", "email": "bob@example.com"})
        cy = await User.createAsync({"name": "Cy", "email": "cy@example.com"})
        assert await User.destroyAsync([bob.id, cy.id]) == 2
        await User.createAsync({"name": "Dee", "email": "dee@example.com"})
        assert await User.where("name", "Dee").deleteAsync() == 1
    run(work())


def test_soft_deletes(asyncBlog):
    Post = asyncBlog["Post"]

    async def work():
        kept = await Post.createAsync({"title": "Kept"})
        binned = await Post.createAsync({"title": "Binned"})
        assert await binned.deleteAsync() is True
        assert binned.trashed() and binned.exists
        assert [post.title for post in await Post.allAsync()] == ["Kept"]
        assert await Post.withTrashed().countAsync() == 2
        assert [post.title for post in await Post.onlyTrashed().getAsync()] == ["Binned"]
        assert await binned.restoreAsync() is True
        assert await Post.countAsync() == 2
        await Post.where("title", "Kept").deleteAsync()            # the query form soft deletes too
        assert await Post.countAsync() == 1 and await Post.withTrashed().countAsync() == 2
        assert await Post.onlyTrashed().restoreAsync() == 1
        assert await kept.forceDeleteAsync() is True
        assert await Post.withTrashed().countAsync() == 1
        await Post.where("title", "Binned").forceDeleteAsync()
        assert await Post.withTrashed().countAsync() == 0
    run(work())


def test_scopes_apply_to_async_queries(asyncBlog):
    User, Post = asyncBlog["User"], asyncBlog["Post"]

    async def work():
        ada = await User.createAsync({"name": "Ada", "email": "ada@example.com"})
        await Post.createAsync({"title": "Live", "published": True, "user_id": ada.id})
        await Post.createAsync({"title": "Draft", "published": False, "user_id": ada.id})
        assert [post.title for post in await Post.live().getAsync()] == ["Live"]
        assert await Post.byAuthor(ada).countAsync() == 2
        Post.addGlobalScope("titled", lambda query: query.where("title", "!=", "Draft"))
        try:
            assert await Post.countAsync() == 1
            assert await Post.withoutGlobalScope("titled").countAsync() == 2
        finally:
            Post._globalScopes.pop("titled")
    run(work())


def test_sync_and_async_listeners_and_hooks_run_in_order(fileDatabase):  # noqa: F811
    from venomorm import Schema

    with Schema.create("notes") as table:
        table.id()
        table.string("body")
        table.timestamps()

    order = []

    class Note(Model):
        guarded = []

        def onCreating(this):
            order.append("hook creating")

        async def onCreated(this):
            order.append("async hook created")

    Note.saving(lambda note: order.append("sync saving"))

    async def asyncSaving(note):
        order.append("async saving")
    Note.saving(asyncSaving)
    Note.retrieved(lambda note: order.append("retrieved"))

    async def work():
        await Note.createAsync({"body": "hello"})
        assert order == ["sync saving", "async saving", "hook creating", "async hook created"]
        order.clear()
        await Note.firstAsync()
        assert order == ["retrieved"]
    run(work())


def test_an_async_listener_can_cancel_a_save(fileDatabase):  # noqa: F811
    from venomorm import Schema

    with Schema.create("notes") as table:
        table.id()
        table.string("body")
        table.timestamps()

    class Note(Model):
        guarded = []

    async def refuseEmpty(note):
        if not note.body:
            return False
        return None
    Note.creating(refuseEmpty)

    async def refuseDeleting(note):
        return False
    Note.deleting(refuseDeleting)

    async def work():
        empty = Note({"body": ""})
        assert await empty.saveAsync() is False and not empty.exists
        kept = await Note.createAsync({"body": "kept"})
        assert await kept.deleteAsync() is False
        assert await Note.countAsync() == 1
    run(work())


def test_observers_with_async_methods_and_after_commit(fileDatabase):  # noqa: F811
    from venomorm import Schema

    with Schema.create("orders") as table:
        table.id()
        table.string("status")
        table.timestamps()

    seen = []

    class Order(Model):
        guarded = []

    class OrderObserver:
        async def created(this, order):
            seen.append(("created", order.status))

        def updated(this, order):
            seen.append(("updated", order.status))

    class ReceiptObserver:
        afterCommit = True

        async def created(this, order):
            seen.append(("receipt", order.id))

    Order.observe(OrderObserver)
    Order.observe(ReceiptObserver)

    async def work():
        async with DB.transactionAsync():
            order = await Order.createAsync({"status": "new"})
            assert seen == [("created", "new")]          # the receipt waits for the commit
        assert seen == [("created", "new"), ("receipt", order.id)]
        order.status = "paid"
        await order.saveAsync()
        assert seen[-1] == ("updated", "paid")
        seen.clear()
        with pytest.raises(RuntimeError):
            async with DB.transactionAsync():
                await Order.createAsync({"status": "lost"})
                raise RuntimeError("roll back")
        assert seen == [("created", "lost")]             # no receipt for a rolled back order
        assert await Order.countAsync() == 1
    run(work())


def test_events_can_be_muted_in_async_code(fileDatabase):  # noqa: F811
    from venomorm import Schema

    with Schema.create("notes") as table:
        table.id()
        table.string("body")
        table.timestamps()

    heard = []

    class Note(Model):
        guarded = []

    Note.created(lambda note: heard.append(note.body))

    async def work():
        await Note.make({"body": "quiet"}).saveQuietlyAsync()
        await Model.withoutEventsAsync(lambda: Note.createAsync({"body": "also quiet"}))
        await Note.createAsync({"body": "loud"})
        note = await Note.firstAsync()
        await note.deleteQuietlyAsync()
        assert await Note.countAsync() == 2
    run(work())
    assert heard == ["loud"]


def test_model_pagination_chunks_and_iteration(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        for number in range(1, 8):
            await User.createAsync({"name": f"User {number}", "email": f"u{number}@example.com"})
        page = await User.query().paginateAsync(3, page=3)
        assert page.total() == 7 and [user.name for user in page] == ["User 7"]
        assert isinstance(page.items[0], User)
        assert (await User.query().simplePaginateAsync(5)).hasMorePages()
        cursorPage = await User.query().cursorPaginateAsync(4)
        assert [user.id for user in cursorPage] == [1, 2, 3, 4]
        assert [user.id for user in await User.query().cursorPaginateAsync(4, cursor=cursorPage.nextCursor())] == [5, 6, 7]

        chunks = []
        await User.query().chunkAsync(3, lambda users: chunks.append([user.id for user in users]))
        assert chunks == [[1, 2, 3], [4, 5, 6], [7]]
        byId = []
        await User.query().chunkByIdAsync(4, lambda users: byId.append(len(users)))
        assert byId == [4, 3]
        names = []
        await User.query().eachAsync(lambda user: names.append(user.name), 2)
        assert len(names) == 7
        ids = []
        await User.query().eachByIdAsync(lambda user: ids.append(user.id), 3)
        assert ids == list(range(1, 8))
        assert [user.id async for user in User.query().lazyAsync(2)] == list(range(1, 8))
        assert [user.id async for user in User.query().lazyByIdAsync(3)] == list(range(1, 8))
        assert [user.id async for user in User.query().lazyByIdDescAsync(3)] == list(range(7, 0, -1))
        found = [user async for user in User.where("id", "<", 3).cursorAsync()]
        assert [user.name for user in found] == ["User 1", "User 2"] and isinstance(found[0], User)
        assert await User.query().sumAsync("id") == 28
        assert await User.query().maxAsync("id") == 7 and await User.query().minAsync("id") == 1
        assert await User.query().avgAsync("id") == 4
        assert await User.where("id", 99).existsAsync() is False
        assert await User.where("id", 99).doesntExistAsync() is True
    run(work())


def test_touches_update_the_owner(fileDatabase):  # noqa: F811
    from venomorm import BelongsTo, HasMany, Schema

    with Schema.create("threads") as table:
        table.id()
        table.string("title")
        table.timestamps()
    with Schema.create("replies") as table:
        table.id()
        table.unsignedBigInteger("thread_id")
        table.string("body")
        table.timestamps()

    class Thread(Model):
        guarded = []
        replies = HasMany("Reply")

    class Reply(Model):
        guarded = []
        touches = ["thread"]
        thread = BelongsTo("Thread")

    async def work():
        thread = await Thread.createAsync({"title": "Async"})
        await DB.table("threads").updateAsync({"updated_at": "2000-01-01 00:00:00"})
        await Reply.createAsync({"thread_id": thread.id, "body": "first"})
        return await DB.table("threads").valueAsync("updated_at")
    assert run(work()) != "2000-01-01 00:00:00"


def test_unique_id_models(fileDatabase):  # noqa: F811
    from venomorm import HasUuids, Schema

    with Schema.create("tokens") as table:
        table.uuid("id").primary()
        table.string("name")
        table.timestamps()

    class Token(Model, HasUuids):
        guarded = []

    async def work():
        token = await Token.createAsync({"name": "api"})
        assert isinstance(token.id, str) and len(token.id) == 36
        return (await Token.findAsync(token.id)).name
    assert run(work()) == "api"


def test_sync_save_and_events_are_unchanged(asyncBlog):
    User = asyncBlog["User"]
    order = []
    User.creating(lambda user: order.append("creating"))
    try:
        ada = User.create({"name": "Ada", "email": "ada@example.com"})
        assert order == ["creating"] and ada.exists
        assert "_loadedAsync" not in ada.__dict__
        assert run(User.findAsync(ada.id)).name == "Ada"
        assert User.find(ada.id).name == "Ada"
    finally:
        User._listeners["creating"].pop()


def test_soft_deleting_model_without_timestamps(fileDatabase):  # noqa: F811
    from venomorm import Schema

    with Schema.create("files") as table:
        table.id()
        table.string("name")
        table.softDeletes()

    class File(Model, SoftDeletes):
        guarded = []
        timestamps = False

    async def work():
        file = await File.createAsync({"name": "a.txt"})
        await file.deleteAsync()
        assert await File.countAsync() == 0
        await File.withTrashed().where("id", file.id).restoreAsync()
        return await File.countAsync()
    assert run(work()) == 1
