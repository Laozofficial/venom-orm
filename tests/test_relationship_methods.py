"""Relationships written as methods, as Laravel writes them: def books(this): return this.hasMany(Book).
They load, eager load, count, filter and create exactly as the class-attribute kind does."""

import pytest

from venomorm import Model, Schema


class Publisher(Model):
    fillable = ["name"]

    def authors(this):
        return this.hasMany(Author)

    def books(this):
        return this.hasManyThrough(Book, Author, "publisher_id", "writer_id")


class Author(Model):
    fillable = ["name", "publisher_id"]

    def publisher(this):
        return this.belongsTo(Publisher)

    def books(this):
        return this.hasMany("Book", "writer_id")

    def bestseller(this):
        return this.hasOne("Book", "writer_id").ofMany("sales", "max")

    def latestBook(this):
        return this.hasOne("Book", "writer_id").latestOfMany()

    def sticker(this):
        return this.morphOne("Sticker", "stickable")

    def remarks(this):
        return this.morphMany("Remark", "remarkable")

    def describe(this):
        """An ordinary method: not a relationship."""
        return f"{this.name} ({this.books.count()} books)"

    def bookCount(this):
        """Starts like a relationship but ends the query: an ordinary method too."""
        return this.hasMany("Book", "writer_id").count()


class Book(Model):
    fillable = ["title", "sales", "published", "writer_id"]

    def writer(this):
        return this.belongsTo(Author, "writer_id")

    def reviews(this):
        return this.hasMany("Review")

    def goodReviews(this):
        return this.hasMany("Review").where("stars", ">=", 4).orderBy("stars", "desc")

    def genres(this):
        return this.belongsToMany("Genre").withPivot("primary").withTimestamps()

    def primaryGenres(this):
        return this.belongsToMany("Genre").wherePivot("primary", True)

    def badges(this):
        return this.morphToMany("Badge", "badgeable")

    def remarks(this):
        return this.morphMany("Remark", "remarkable")


class Review(Model):
    fillable = ["stars", "book_id"]

    def book(this):
        return this.belongsTo(Book)

    def reviewer(this):
        return this.belongsTo("Author", "author_id").withDefault({"name": "Anonymous"})


class Genre(Model):
    fillable = ["name"]

    def books(this):
        return this.belongsToMany(Book)


class Remark(Model):
    fillable = ["body"]

    def remarkable(this):
        return this.morphTo()


class Sticker(Model):
    fillable = ["label"]

    def stickable(this):
        return this.morphTo()


class Badge(Model):
    fillable = ["name"]

    def books(this):
        return this.morphedByMany(Book, "badgeable")


@pytest.fixture
def shop():
    with Schema.create("publishers") as table:
        table.id()
        table.string("name")
        table.timestamps()
    with Schema.create("authors") as table:
        table.id()
        table.unsignedBigInteger("publisher_id").nullable()
        table.string("name")
        table.timestamps()
    with Schema.create("books") as table:
        table.id()
        table.unsignedBigInteger("writer_id")
        table.string("title")
        table.integer("sales").default(0)
        table.timestamps()
    with Schema.create("reviews") as table:
        table.id()
        table.unsignedBigInteger("book_id")
        table.unsignedBigInteger("author_id").nullable()
        table.integer("stars")
        table.timestamps()
    with Schema.create("genres") as table:
        table.id()
        table.string("name")
        table.timestamps()
    with Schema.create("book_genre") as table:
        table.unsignedBigInteger("book_id")
        table.unsignedBigInteger("genre_id")
        table.boolean("primary").default(False)
        table.timestamps()
    with Schema.create("remarks") as table:
        table.id()
        table.morphs("remarkable")
        table.string("body")
        table.timestamps()
    with Schema.create("stickers") as table:
        table.id()
        table.morphs("stickable")
        table.string("label")
        table.timestamps()
    with Schema.create("badges") as table:
        table.id()
        table.string("name")
        table.timestamps()
    with Schema.create("badgeables") as table:
        table.unsignedBigInteger("badge_id")
        table.morphs("badgeable")

    house = Publisher.create({"name": "Cassava"})
    ada = Author.create({"name": "Ada", "publisher_id": house.id})
    kofi = Author.create({"name": "Kofi", "publisher_id": house.id})
    first = Book.create({"title": "First", "sales": 50, "writer_id": ada.id})
    second = Book.create({"title": "Second", "sales": 900, "writer_id": ada.id})
    Book.create({"title": "Third", "sales": 10, "writer_id": kofi.id})
    for stars in (5, 2, 4):
        Review.create({"stars": stars, "book_id": first.id})
    Review.create({"stars": 1, "book_id": second.id})
    return {"house": house, "ada": ada, "kofi": kofi, "first": first, "second": second}


def test_methods_are_recognised_and_ordinary_methods_are_left_alone():
    assert set(Author._relationDeclarations) == {"publisher", "books", "bestseller", "latestBook", "sticker", "remarks"}
    assert "describe" not in Author._relationDeclarations
    assert "bookCount" not in Author._relationDeclarations


def test_reading_the_property_loads_and_calling_it_gives_the_query(shop):
    ada = Author.find(shop["ada"].id)
    assert [book.title for book in ada.books] == ["First", "Second"]
    assert ada.relationLoaded("books")
    assert ada.books().where("sales", ">", 100).count() == 1
    assert ada.describe() == "Ada (2 books)"
    assert ada.bookCount() == 2
    assert ada.publisher.name == "Cassava"


def test_a_model_with_loaded_relationships_can_be_pickled(shop):
    import pickle

    ada = Author.find(shop["ada"].id)
    assert ada.publisher.name == "Cassava" and len(ada.books) == 2
    copy = pickle.loads(pickle.dumps(ada))
    assert copy.name == "Ada" and copy.exists
    assert copy.publisher.name == "Cassava"
    assert [book.title for book in copy.books] == ["First", "Second"]
    # the original still knows where its values came from
    assert ada.books().count() == 2


def test_belongs_to_takes_its_key_from_the_method_name_or_the_argument(shop):
    book = Book.find(shop["first"].id)
    assert book.writer.name == "Ada"
    review = Review.first()
    assert review.book.title == "First"
    assert review.reviewer.name == "Anonymous"


def test_constraints_inside_the_method_apply_to_lazy_eager_count_and_has(shop):
    first = Book.find(shop["first"].id)
    assert [review.stars for review in first.goodReviews] == [5, 4]

    books = Book.with_("goodReviews").orderBy("id").get()
    assert [review.stars for review in books[0].goodReviews] == [5, 4]
    assert list(books[1].goodReviews) == []

    counted = Book.withCount("goodReviews", "reviews").orderBy("id").get()
    assert [book.good_reviews_count for book in counted] == [2, 0, 0]
    assert [book.reviews_count for book in counted] == [3, 1, 0]

    assert [book.title for book in Book.has("goodReviews").get()] == ["First"]
    assert sorted(book.title for book in Book.whereHas("reviews", lambda query: query.where("stars", 1)).get()) == ["Second"]
    assert [book.title for book in Book.doesntHave("reviews").get()] == ["Third"]


def test_one_of_many_and_has_many_through(shop):
    ada = Author.find(shop["ada"].id)
    assert ada.bestseller.title == "Second"
    assert ada.latestBook.title == "Second"
    authors = Author.with_("bestseller").orderBy("id").get()
    assert [author.bestseller.title for author in authors] == ["Second", "Third"]
    assert sorted(book.title for book in shop["house"].books) == ["First", "Second", "Third"]
    assert Publisher.withCount("books").first().books_count == 3


def test_many_to_many_with_pivot_columns_and_pivot_conditions(shop):
    first = Book.find(shop["first"].id)
    fiction = Genre.create({"name": "Fiction"})
    poetry = Genre.create({"name": "Poetry"})
    first.genres().attach(fiction.id, {"primary": True})
    first.genres().attach(poetry.id)
    genres = Book.find(first.id).genres
    assert sorted(genre.name for genre in genres) == ["Fiction", "Poetry"]
    assert {genre.name: bool(genre.pivot.primary) for genre in genres} == {"Fiction": True, "Poetry": False}
    assert genres[0].pivot.created_at is not None
    assert [genre.name for genre in Book.find(first.id).primaryGenres] == ["Fiction"]
    assert [genre.name for genre in Book.with_("primaryGenres").find(first.id).primaryGenres] == ["Fiction"]
    assert [book.title for book in fiction.books] == ["First"]


def test_polymorphic_methods(shop):
    ada = Author.find(shop["ada"].id)
    first = Book.find(shop["first"].id)
    ada.remarks().create({"body": "Prolific"})
    first.remarks().create({"body": "A classic"})
    ada.sticker().create({"label": "Featured"})
    assert [remark.body for remark in ada.remarks] == ["Prolific"]
    owners = {type(remark.remarkable).__name__ for remark in Remark.with_("remarkable").get()}
    assert owners == {"Author", "Book"}
    assert Sticker.first().stickable.name == "Ada"
    assert ada.sticker.label == "Featured"

    badge = Badge.create({"name": "Award"})
    first.badges().attach(badge.id)
    assert [item.name for item in Book.find(first.id).badges] == ["Award"]
    assert [book.title for book in badge.books] == ["First"]


def test_creating_through_a_method_relationship(shop):
    kofi = Author.find(shop["kofi"].id)
    book = kofi.books().create({"title": "Fourth"})
    assert book.writer_id == kofi.id
    review = book.reviews().create({"stars": 3})
    assert review.book_id == book.id
    assert Author.find(kofi.id).books.count() == 2


def test_attribute_and_method_relationships_load_together(shop):
    from tests.blog import Post

    assert "comments" in Post._relationDeclarations
    authors = Author.with_("books.reviews", "publisher").orderBy("id").get()
    assert [len(book.reviews) for book in authors[0].books] == [3, 1]
    assert authors[1].publisher.name == "Cassava"


def test_a_method_returning_something_else_says_so():
    class Odd(Model):
        def thing(this):
            if this.getKey() is None:
                return 42
            return this.hasMany("Book")

    with pytest.raises(TypeError, match="looks like a relationship"):
        Odd().relation("thing")



def test_calling_a_relationship_does_not_load_it_first(shop):
    from venomorm import DB

    ada = Author.find(shop["ada"].id)
    connection = DB.connection()
    connection.enableQueryLog()
    relation = ada.books()
    assert connection.getQueryLog() == []
    assert relation.where("sales", ">", 100).count() == 1
    assert len(connection.getQueryLog()) == 1
    assert not ada.relationLoaded("books")


def test_a_to_one_relationship_can_be_called_when_nothing_is_related_yet(shop):
    kofi = Author.find(shop["kofi"].id)
    assert kofi.sticker is None
    kofi.sticker().create({"label": "New"})
    assert Author.find(kofi.id).sticker.label == "New"


def test_attribute_relationships_are_called_without_loading_too(shop):
    from tests.blog import Post, User

    with Schema.create("users") as table:
        table.id()
        table.string("name")
        table.string("email")
        table.timestamps()
    with Schema.create("posts") as table:
        table.id()
        table.unsignedBigInteger("user_id").nullable()
        table.string("title")
        table.text("body").nullable()
        table.boolean("published").default(False)
        table.text("meta").nullable()
        table.integer("views").default(0)
        table.timestamps()
        table.softDeletes()
    user = User.create({"name": "Ada", "email": "ada@example.com"})
    user.posts().create({"title": "Hello"})
    assert [post.title for post in user.posts] == ["Hello"]
    post = Post.first()
    assert post.author().first().name == "Ada"
    assert Post.first().author.name == "Ada"


def test_fillable_and_guarded_together_work_as_in_laravel():
    from venomorm import MassAssignmentException

    class Draft(Model):
        table = "drafts_missing"
        fillable = ["title", "body"]
        guarded = ["id", "is_admin"]

    draft = Draft({"title": "x", "body": "y", "is_admin": True, "views": 3})
    assert draft.attributes == {"title": "x", "body": "y"}

    class OnlyGuarded(Model):
        table = "only_guarded_missing"
        guarded = ["is_admin"]

    assert OnlyGuarded({"title": "x", "is_admin": True}).attributes == {"title": "x"}

    Model.preventSilentlyDiscardingAttributes()
    try:
        with pytest.raises(MassAssignmentException):
            Draft({"title": "x", "is_admin": True})
    finally:
        Model.preventSilentlyDiscardingAttributes(False)

    assert Model.unguarded(lambda: Draft({"is_admin": True}).attributes) == {"is_admin": True}
    assert not Model.isUnguarded()
