from venomorm import MassPrunable, Model, Prunable, Schema, SoftDeletes


def makeTable():
    with Schema.create("flights") as table:
        table.id()
        table.string("name")
        table.boolean("stale").default(False)
        table.timestamps()
        table.softDeletes()


class Flight(Model, SoftDeletes, Prunable):
    guarded = []
    pruned: list = []

    def prunable(this):
        return Flight.where("stale", True)

    def pruning(this):
        Flight.pruned.append(this.name)


class Booking(Model, MassPrunable):
    guarded = []
    table = "flights"

    def prunable(this):
        return Booking.where("stale", True)


def test_prunable_deletes_model_by_model_and_force_deletes_soft_deleted_rows():
    makeTable()
    for number in range(5):
        Flight.create({"name": f"f{number}", "stale": number < 3})
    assert Flight.pruneAll(chunkSize=2) == 3
    assert sorted(Flight.pruned) == ["f0", "f1", "f2"]
    assert Flight.withTrashed().count() == 2


def test_mass_prunable_deletes_in_chunks_without_events():
    makeTable()
    for number in range(5):
        Booking.create({"name": f"b{number}", "stale": number % 2 == 0})
    assert Booking.pruneAll(chunkSize=2) == 3
    assert Booking.count() == 2
