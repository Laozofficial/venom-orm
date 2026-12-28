"""A collection made from a dict keeps its keys through every method that keeps, drops, orders or changes items."""

import copy
import pickle

import pytest

from venomorm import Collection, Model
from venomorm.model import RelatedCollection


class Parent(Model):
    guarded = []


def prices():
    return Collection({"pear": 2, "apple": 3, "plum": 1})


def test_keys_survive_the_methods_that_build_a_new_collection():
    assert prices().map(lambda price: price * 2).all() == {"pear": 4, "apple": 6, "plum": 2}
    assert prices().filter(lambda price: price > 1).all() == {"pear": 2, "apple": 3}
    assert prices().reject(lambda price: price > 1).all() == {"plum": 1}
    assert list(prices().sortBy(lambda price: price).all().items()) == [("plum", 1), ("pear", 2), ("apple", 3)]
    assert list(prices().reverse().all()) == ["plum", "apple", "pear"]
    assert prices().take(1).all() == {"pear": 2}
    assert prices().take(-1).all() == {"plum": 1}
    assert prices().skip(2).all() == {"plum": 1}
    assert [chunk.all() for chunk in prices().chunk(2)] == [{"pear": 2, "apple": 3}, {"plum": 1}]
    assert [part.all() for part in prices().partition(lambda price: price > 2)] == [{"apple": 3}, {"pear": 2, "plum": 1}]
    assert prices().only(["apple"]).all() == {"apple": 3}
    assert prices().values().all() == [2, 3, 1]
    assert Collection(prices()).all() == prices().all()


def test_group_names_survive_a_map():
    rows = Collection([{"team": "a", "points": 5}, {"team": "b", "points": 1}, {"team": "a", "points": 7}])
    assert rows.groupBy("team").map(lambda group: group.sum("points")).all() == {"a": 12, "b": 1}
    assert rows.only(["team"]).all() == [{"team": "a"}, {"team": "b"}, {"team": "a"}]


def test_merge_replaces_named_keys_and_concat_replaces_nothing():
    assert prices().merge({"apple": 9, "fig": 4}).all() == {"pear": 2, "apple": 9, "plum": 1, "fig": 4}
    assert prices().merge([8]).all() == {"pear": 2, "apple": 3, "plum": 1, 0: 8}
    assert prices().concat({"apple": 9}).all() == {"pear": 2, "apple": 3, "plum": 1, 0: 9}
    assert Collection([1]).merge([2]).all() == [1, 2]


def test_adding_and_removing_items_keeps_keys_and_items_together():
    assert Collection({"a": 1}).push(3).push(4).all() == {"a": 1, 0: 3, 1: 4}
    assert Collection({"a": 1, 0: "x"}).prepend("first").all() == {0: "first", "a": 1, 1: "x"}
    changed = prices()
    changed["fig"] = 7
    changed["pear"] = 0
    del changed["plum"]
    assert changed.pop("apple") == 3
    assert changed.all() == {"pear": 0, "fig": 7}
    assert changed.pop() == 7
    changed.remove(0)
    assert changed.all() == {}
    with pytest.raises(KeyError):
        changed.pop("missing")
    ordered = prices()
    ordered.sort()
    assert list(ordered.all()) == ["plum", "pear", "apple"]


def test_a_plain_collection_is_still_a_list():
    numbers = Collection([3, 1, 2])
    numbers.append(4)
    numbers += [5]
    numbers.insert(0, 0)
    numbers[1] = 30
    del numbers[2]
    numbers.sort()
    assert numbers == [0, 2, 4, 5, 30] and numbers.pop() == 30 and numbers.pop(0) == 0
    assert isinstance(numbers, Collection) and numbers.all() == [2, 4, 5]


@pytest.mark.parametrize("duplicate", [copy.copy, copy.deepcopy, lambda value: pickle.loads(pickle.dumps(value))])
def test_copies_and_pickles_keep_the_keys(duplicate):
    assert duplicate(prices()).all() == {"pear": 2, "apple": 3, "plum": 1}
    assert duplicate(Collection([1, 2])).all() == [1, 2]
    duplicate(prices()).push(1)


def test_a_loaded_relationship_becomes_a_plain_collection_when_copied_or_pickled():
    parent = Parent({"name": "Ada"})
    parent.id = 1
    children = RelatedCollection([1, 2], None, parent, "children")
    for duplicate in (copy.copy(children), copy.deepcopy(children), pickle.loads(pickle.dumps(children))):
        assert type(duplicate) is Collection and list(duplicate) == [1, 2]
