"""Relationships in async code: eager loading with getAsync(), loadAsync(), queries on relation
objects, writes through relations, and the clear error a lazy read gives inside async code."""

import asyncio

import pytest

from tests.asyncsupport import asyncBlog, fileDatabase, run  # noqa: F401  (fixtures)
from venomorm import DB, LazyLoadingInAsyncCode, Model
from venomorm.awaitable import MissingAwait


async def seed(blog):
    User, Tag = blog["User"], blog["Tag"]
    ada = await User.create({"name": "Ada Lovelace", "email": "ada@example.com"})
    bob = await User.create({"name": "Bob", "email": "bob@example.com"})
    first = await ada.posts().create({"title": "Hello", "published": True})
    second = await ada.posts().create({"title": "Second"})
    third = await bob.posts().create({"title": "Bob post", "published": True})
    await first.comments().createMany([{"body": "nice"}, {"body": "great"}])
    await third.comments().create({"body": "hm"})
    python, orm = await Tag.create({"name": "python"}), await Tag.create({"name": "orm"})
    await first.tags().attach([python.id, orm.id])
    await third.tags().attach(python)
    return ada, bob, first, second, third, python, orm


def test_eager_loading_with_get_async(asyncBlog):
    User, Post = asyncBlog["User"], asyncBlog["Post"]

    async def work():
        await seed(asyncBlog)
        users = await User.with_("posts.comments").orderBy("id").get()
        assert [len(user.posts) for user in users] == [2, 1]
        assert [comment.body for comment in users[0].posts[0].comments] == ["nice", "great"]
        posts = await Post.with_("author", "tags").orderBy("id").get()
        assert [post.author.name for post in posts] == ["Ada Lovelace", "Ada Lovelace", "Bob"]
        assert [tag.name for tag in posts[0].tags] == ["python", "orm"]
        assert posts[0].tags[0].pivot.post_id == posts[0].id
        constrained = await User.with_({"posts": lambda query: query.where("published", True)}).orderBy("id").get()
        assert [[post.title for post in user.posts] for user in constrained] == [["Hello"], ["Bob post"]]
        latest = await User.with_({"posts": lambda query: query.orderByDesc("id").limit(1)}).orderBy("id").get()
        assert [[post.title for post in user.posts] for user in latest] == [["Second"], ["Bob post"]]
        one = await Post.with_("comments").first()
        assert len(one.comments) == 2
        counted = await Post.withCount("comments").orderBy("id").get()
        assert [post.comments_count for post in counted] == [2, 0, 1]
    run(work())


def test_eager_loading_matches_the_sync_result(asyncBlog):
    User = asyncBlog["User"]
    run(lambda: seed(asyncBlog))
    synced = [user.toDict() for user in User.with_("posts.tags").orderBy("id").get()]
    awaited = [user.toDict() for user in run(lambda: User.with_("posts.tags").orderBy("id").get())]
    assert synced == awaited


def test_reading_an_unloaded_relationship_in_async_code_says_what_to_do(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        await seed(asyncBlog)
        ada = await User.first()
        with pytest.raises(LazyLoadingInAsyncCode) as failure:
            ada.posts
        message = str(failure.value)
        assert "with_('posts')" in message and "await model.load('posts')" in message and "posts().get()" in message
        with pytest.raises(LazyLoadingInAsyncCode):
            ada.getAttribute("posts")
        created = await User.create({"name": "Cy", "email": "cy@example.com"})
        with pytest.raises(LazyLoadingInAsyncCode):
            created.posts
        return ada
    ada = run(work())
    # outside the event loop the same model loads lazily, as it always did
    assert [post.title for post in ada.posts] == ["Hello", "Second"]


def test_load_async_and_load_missing_async(asyncBlog):
    User, Post = asyncBlog["User"], asyncBlog["Post"]

    async def work():
        await seed(asyncBlog)
        ada = await User.first()
        assert await ada.load("posts.comments", "posts.tags") is ada
        assert [post.title for post in ada.posts] == ["Hello", "Second"]
        assert [comment.body for comment in ada.posts[0].comments] == ["nice", "great"]
        assert [tag.name for tag in ada.posts[0].tags] == ["python", "orm"]
        before = ada.posts
        await ada.loadMissing("posts")
        assert ada.posts is before                       # already loaded: no new query
        posts = await Post.orderBy("id").get()
        await posts.load("author")
        assert [post.author.name for post in posts] == ["Ada Lovelace", "Ada Lovelace", "Bob"]
        await posts.loadMissing("author", "comments")
        assert [len(post.comments) for post in posts] == [2, 0, 1]
        await posts.loadCount("tags")
        assert [post.tags_count for post in posts] == [2, 0, 1]
        await ada.loadCount("posts")
        assert ada.posts_count == 2
    run(work())


def test_queries_on_relation_objects(asyncBlog):
    User, Post = asyncBlog["User"], asyncBlog["Post"]

    async def work():
        ada, bob, first, *_ = await seed(asyncBlog)
        assert [post.title for post in await ada.posts().get()] == ["Hello", "Second"]
        assert await ada.posts().count() == 2
        assert (await ada.posts().where("published", True).first()).title == "Hello"
        assert await ada.posts().where("published", True).exists() is True
        assert [tag.name for tag in await first.tags().get()] == ["python", "orm"]
        assert (await first.tags().get())[0].pivot.tag_id == 1
        assert (await first.author().getResults()).name == "Ada Lovelace"
        assert [comment.body for comment in await first.comments().getResults()] == ["nice", "great"]
        assert len(await first.tags().getResults()) == 2
        assert list(await ada.posts().pluck("title")) == ["Hello", "Second"]
        page = await ada.posts().paginate(1)
        assert page.total() == 2
        assert await Post.whereHas("comments").count() == 2
        assert await User.has("posts", ">=", 2).count() == 1
    run(work())


def test_writes_through_relations(asyncBlog):
    Comment, Tag = asyncBlog["Comment"], asyncBlog["Tag"]

    async def work():
        ada, bob, first, second, third, python, orm = await seed(asyncBlog)
        loose = Comment({"body": "moved"})
        await second.comments().save(loose)
        assert loose.post_id == second.id and loose.exists
        await second.comments().saveMany([Comment({"body": "a"}), Comment({"body": "b"})])
        assert await second.comments().count() == 3
        found = await second.comments().firstOrCreate({"body": "a"})
        assert found.exists and await second.comments().count() == 3
        await second.comments().updateOrCreate({"body": "a"}, {"body": "a!"})
        assert await second.comments().where("body", "a!").exists()

        assert await first.tags().detach(orm.id) == 1
        assert [tag.name for tag in await first.tags().get()] == ["python"]
        changes = await first.tags().sync([orm.id])
        assert changes["attached"] == [orm.id] and changes["detached"] == [python.id]
        await first.tags().syncWithoutDetaching([python.id])
        assert await first.tags().count() == 2
        toggled = await first.tags().toggle([python.id])
        assert toggled == {"attached": [], "detached": [python.id]}
        await first.tags().updateExistingPivot(orm.id, {"updated_at": "2001-01-01 00:00:00"})
        assert (await DB.table("post_tag").where("tag_id", orm.id).first())["updated_at"] == "2001-01-01 00:00:00"
        rust = await first.tags().create({"name": "rust"})
        assert rust.exists and await first.tags().count() == 2
        go = Tag({"name": "go"})
        await first.tags().save(go)
        assert go.exists and await first.tags().count() == 3
        assert await first.tags().detach() == 3
    run(work())


def test_through_and_polymorphic_relations(fileDatabase):  # noqa: F811
    from venomorm import HasManyThrough, MorphMany, MorphTo, Schema

    with Schema.create("countries") as table:
        table.id()
        table.string("name")
    with Schema.create("citizens") as table:
        table.id()
        table.unsignedBigInteger("country_id")
        table.string("name")
    with Schema.create("essays") as table:
        table.id()
        table.unsignedBigInteger("citizen_id")
        table.string("title")
    with Schema.create("remarks") as table:
        table.id()
        table.string("body")
        table.unsignedBigInteger("remarkable_id")
        table.string("remarkable_type")

    class Country(Model):
        guarded = []
        timestamps = False
        essays = HasManyThrough("Essay", "Citizen")

    class Citizen(Model):
        guarded = []
        timestamps = False
        remarks = MorphMany("Remark", "remarkable")

    class Essay(Model):
        guarded = []
        timestamps = False
        remarks = MorphMany("Remark", "remarkable")

    class Remark(Model):
        guarded = []
        timestamps = False
        remarkable = MorphTo()

    async def work():
        land = await Country.create({"name": "Land"})
        ada = await Citizen.create({"country_id": land.id, "name": "Ada"})
        essay = await Essay.create({"citizen_id": ada.id, "title": "On engines"})
        await essay.remarks().create({"body": "on the essay"})
        await ada.remarks().create({"body": "on Ada"})

        countries = await Country.with_("essays").get()
        assert [item.title for item in countries[0].essays] == ["On engines"]
        assert "through_key" not in countries[0].essays[0].attributes
        assert [item.title for item in await land.essays().get()] == ["On engines"]

        remarks = await Remark.with_("remarkable").orderBy("id").get()
        assert [type(remark.remarkable).__name__ for remark in remarks] == ["Essay", "Citizen"]
        first = await Remark.first()
        assert (await first.remarkable().getResults()).title == "On engines"
    run(work())


def test_concurrent_requests_load_their_own_relations(asyncBlog):
    User = asyncBlog["User"]

    async def work():
        await seed(asyncBlog)

        async def request(userId):
            user = await User.with_("posts").find(userId)
            return user.name, [post.title for post in user.posts]
        return await asyncio.gather(*[request(userId) for userId in (1, 2, 1, 2)])
    assert run(work()) == [("Ada Lovelace", ["Hello", "Second"]), ("Bob", ["Bob post"])] * 2


def test_sync_lazy_loading_is_unchanged(asyncBlog):
    User = asyncBlog["User"]
    run(lambda: seed(asyncBlog))
    ada = User.first()
    assert [post.title for post in ada.posts] == ["Hello", "Second"]

    async def inside():
        # inside async code the same call has to be awaited, and forgetting it says so
        with pytest.raises(MissingAwait, match=r"await User\.first"):
            User.first().posts
        return [post.title for post in (await User.with_("posts").first()).posts]
    assert run(inside()) == ["Hello", "Second"]
