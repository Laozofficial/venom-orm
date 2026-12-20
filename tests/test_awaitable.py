"""One name per call: awaited inside async code, plain everywhere else, and a forgotten await is an error."""

import asyncio

import pytest

from tests.asyncsupport import asyncBlog, fileDatabase, run  # noqa: F401  (fixtures)
from venomorm import DB
from venomorm.awaitable import MissingAwait, awaitable, inAsyncCode, missedAwaits, syncCode


def seedUsers():
    DB.table("users").insert([{"name": "Ada", "email": "ada@example.com"}, {"name": "Bob", "email": "bob@example.com"}])


def test_the_same_call_is_plain_in_sync_code_and_awaited_in_async_code(asyncBlog):
    User = asyncBlog["User"]
    seedUsers()
    assert User.where("name", "Ada").first().email == "ada@example.com"

    async def work():
        ada = await User.where("name", "Ada").first()
        return ada.email, await User.count(), [user.name for user in await User.orderBy("name").get()]

    assert run(work()) == ("ada@example.com", 2, ["Ada", "Bob"])


def test_using_a_result_that_was_not_awaited_raises(asyncBlog):
    User = asyncBlog["User"]
    seedUsers()

    async def work():
        user = User.first()
        with pytest.raises(MissingAwait, match=r"User\.first\(\) was called in async code without await"):
            user.name
        with pytest.raises(MissingAwait):
            if User.where("name", "Ada").exists():
                pass
        with pytest.raises(MissingAwait):
            for _ in User.all():
                pass

    run(work())


def test_a_dropped_call_fails_at_the_next_await(asyncBlog):
    User = asyncBlog["User"]
    seedUsers()

    async def work():
        User.where("name", "Ada").delete()          # forgot the await: nothing was deleted
        assert missedAwaits() == ["User.delete"]
        with pytest.raises(MissingAwait, match=r"User\.delete\(\) was called in async code without await"):
            await User.count()
        return await User.count()                    # reported once, then the task goes on

    assert run(work()) == 2


def test_sync_code_on_a_worker_thread_inside_async_code_stays_sync(asyncBlog):
    User = asyncBlog["User"]
    seedUsers()

    def report():
        assert not inAsyncCode()
        return User.where("name", "Bob").first().email

    async def work():
        return await asyncio.to_thread(report)

    assert run(work()) == "bob@example.com"


def test_sync_code_can_ask_for_plain_results_on_the_loop_thread(asyncBlog):
    User = asyncBlog["User"]
    seedUsers()

    async def work():
        with syncCode():
            return User.count()

    assert run(work()) == 2


def test_a_subclass_that_overrides_only_the_sync_method_has_it_awaited_on_a_worker_thread():
    @awaitable
    class Store:
        def read(this):
            return "sync base"

        async def _readAsync(this):
            return "async base"

    class Cached(Store):
        def read(this):
            assert not inAsyncCode()
            return "sync override"

    class Fast(Cached):
        async def _readAsync(this):
            return "async override"

    assert Cached().read() == "sync override"

    async def work():
        return await Store().read(), await Cached().read(), await Fast().read()

    assert asyncio.run(work()) == ("async base", "sync override", "async override")
