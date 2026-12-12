"""Global scopes as classes and closures, booted(), withoutEvents and the *Quietly methods,
touches, the replicating and trashed events, and observers that wait for the commit."""

import pytest

from venomorm import DB, BelongsTo, GlobalScope, HasMany, Model, Schema, SoftDeletes


@pytest.fixture
def shop():
    with Schema.create("shops") as table:
        table.id()
        table.string("name")
        table.timestamps()
    with Schema.create("products") as table:
        table.id()
        table.unsignedBigInteger("shop_id").nullable()
        table.string("name")
        table.boolean("active").default(True)
        table.integer("stock").default(0)
        table.timestamps()
        table.softDeletes()


class ActiveScope(GlobalScope):
    def apply(this, builder, model):
        builder.where("active", True)


class Shop(Model):
    fillable = ["name"]
    products = HasMany("Product")


class Product(Model, SoftDeletes):
    fillable = ["name", "active", "shop_id", "stock"]
    globalScopes = [ActiveScope]
    touches = ["shop"]
    shop = BelongsTo("Shop")
    seen: list = []

    @classmethod
    def booted(cls):
        cls.addGlobalScope("inStockOrNamed", lambda builder: builder.where("stock", ">", 0).orWhere("name", "Named"))
        cls.creating(lambda product: Product.seen.append(("creating", product.name)))


def makeProducts():
    shop = Shop.create({"name": "Corner"})
    Product.create({"name": "Kettle", "stock": 3, "shop_id": shop.id})
    Product.create({"name": "Lamp", "stock": 0, "shop_id": shop.id})
    Product.create({"name": "Named", "stock": 0, "active": False, "shop_id": shop.id})
    return shop


def test_class_and_closure_scopes_apply_to_every_query(shop):
    makeProducts()
    assert Product.pluck("name").all() == ["Kettle"]
    # the closure's orWhere stays inside its group, so the ActiveScope still holds
    assert "Named" not in Product.pluck("name").all()
    assert Product.count() == 1
    assert sorted(Product.withoutGlobalScope(ActiveScope).pluck("name").all()) == ["Kettle", "Named"]
    assert Product.withoutGlobalScopes().count() == 3
    assert Product.withoutGlobalScopesExcept(["inStockOrNamed"]).orderBy("id").pluck("name").all() == ["Kettle", "Named"]
    assert Product.hasGlobalScope(ActiveScope) and Product.hasGlobalScope("inStockOrNamed")


def test_relations_respect_global_scopes(shop):
    shop_ = makeProducts()
    assert [product.name for product in shop_.products] == ["Kettle"]
    assert Shop.has("products", ">=", 2).count() == 0


def test_booted_runs_once_and_registers_events(shop):
    Product.seen.clear()
    makeProducts()
    assert Product.seen == [("creating", "Kettle"), ("creating", "Lamp"), ("creating", "Named")]


class Audited:
    """A mixin with a boot method, as a Laravel trait has bootAudited()."""

    trail: list = []

    @classmethod
    def bootAudited(cls):
        cls.created(lambda model: Audited.trail.append((cls.__name__, model.name)))


class Branch(Model, Audited):
    table = "shops"
    fillable = ["name"]


class Depot(Model, Audited):
    table = "shops"
    fillable = ["name"]


def test_a_mixin_boots_once_for_each_model_that_uses_it(shop):
    Audited.trail.clear()
    Branch.create({"name": "North"})
    Branch.create({"name": "South"})
    Depot.create({"name": "East"})
    Shop.create({"name": "Plain"})
    assert Audited.trail == [("Branch", "North"), ("Branch", "South"), ("Depot", "East")]


def test_without_events_and_quietly(shop):
    Product.seen.clear()
    Model.withoutEvents(lambda: Product.create({"name": "Silent", "stock": 1}))
    product = Product.first()
    product.name = "Quiet"
    product.saveQuietly()
    product.updateQuietly({"stock": 9})
    assert Product.seen == []
    assert Product.first().stock == 9
    product.deleteQuietly()
    assert Product.withTrashed().first().trashed()
    product.restoreQuietly()
    assert Product.count() == 1


def test_touches_updates_the_owner(shop):
    shop_ = makeProducts()
    Shop.where("id", shop_.id).update({"updated_at": "2000-01-01 00:00:00"})
    product = Product.first()
    product.stock = 4
    product.save()
    assert Shop.find(shop_.id).updated_at != "2000-01-01 00:00:00"
    Shop.where("id", shop_.id).update({"updated_at": "2000-01-01 00:00:00"})
    Model.withoutTouching(lambda: product.update({"stock": 5}))
    assert str(Shop.find(shop_.id).updated_at).startswith("2000")


def test_replicating_and_trashed_events(shop):
    makeProducts()
    events = []
    Product.replicating(lambda product: events.append(("replicating", product.name)))
    Product.softDeleted(lambda product: events.append(("trashed", product.name)))
    product = Product.first()
    copy = product.replicate()
    assert copy.exists is False and copy.name == "Kettle"
    product.delete()
    assert events == [("replicating", "Kettle"), ("trashed", "Kettle")]


def test_after_commit_observers_wait_for_the_transaction(shop):
    calls = []

    class AuditObserver:
        afterCommit = True

        def created(this, shopModel):
            calls.append(shopModel.name)

    Shop.observe(AuditObserver)
    try:
        with DB.transaction():
            Shop.create({"name": "Inside"})
            assert calls == []
        assert calls == ["Inside"]
        try:
            with DB.transaction():
                Shop.create({"name": "Rolled back"})
                raise RuntimeError
        except RuntimeError:
            pass
        assert calls == ["Inside"]
    finally:
        Shop._listeners.clear()


def test_global_scopes_reach_forwarded_query_methods():
    from venomorm import SoftDeletes

    class Memo(Model, SoftDeletes):
        fillable = ["body"]

    with Schema.create("memos") as table:
        table.id()
        table.string("body")
        table.timestamps()
        table.softDeletes()
    kept = Memo.create({"body": "kept"})
    Memo.create({"body": "gone"}).delete()
    assert [note.body for note in Memo.lazyById(10)] == ["kept"]
    assert [note.body for note in Memo.query().cursor()] == ["kept"]
    assert Memo.where("id", ">", 0).sole().id == kept.id
    assert [memo.body for memo in Memo.cursorPaginate(5).items] == ["kept"]
    assert len(list(Memo.withTrashed().lazyById(10))) == 2


def test_model_streaming_uses_the_key_and_streams():
    import enum

    from venomorm import LazyCollection

    class Shade(enum.Enum):
        DARK = "dark"

    class Swatch(Model):
        primaryKey = "code"
        incrementing = True
        fillable = ["name", "shade"]
        casts = {"shade": Shade}

    with Schema.create("swatches") as table:
        table.increments("code")
        table.string("name")
        table.string("shade").nullable()
        table.timestamps()
    for name in ["a", "b", "c"]:
        Swatch.create({"name": name, "shade": Shade.DARK})
    assert isinstance(Swatch.query().cursor(), LazyCollection)
    assert [swatch.name for swatch in Swatch.query().cursor()] == ["a", "b", "c"]
    assert [swatch.name for swatch in Swatch.query().lazy(2)] == ["a", "b", "c"]
    assert [swatch.name for swatch in Swatch.query().lazyById(2)] == ["a", "b", "c"]
    pages = []
    Swatch.query().chunkById(2, lambda swatches: pages.append([swatch.code for swatch in swatches]))
    assert pages == [[1, 2], [3]]
    assert '"shade": "dark"' in Swatch.find(1).toJson()
