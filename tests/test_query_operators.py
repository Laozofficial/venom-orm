"""An operator goes into the SQL as written, so only the known ones are accepted."""

import pytest

from venomorm import DB, QueryException

INJECTED = "= 1 or 1 = 1 --"


@pytest.mark.parametrize("build", [
    lambda: DB.table("users").where("id", INJECTED, 5),
    lambda: DB.table("users").orWhere("id", INJECTED, 5),
    lambda: DB.table("users").having("total", INJECTED, 5),
    lambda: DB.table("users").whereColumn("first_name", INJECTED, "last_name"),
    lambda: DB.table("users").whereDate("created_at", INJECTED, "2026-01-01"),
    lambda: DB.table("users").join("posts", "users.id", INJECTED, "posts.user_id"),
    lambda: DB.table("users").join("posts", lambda join: join.on("users.id", "=", "posts.user_id").where("posts.state", INJECTED, "x")),
])
def test_an_unknown_operator_is_refused(build):
    with pytest.raises(QueryException, match="operator"):
        build().toSql()


def test_the_known_operators_still_work():
    sql = (DB.table("users").where("id", ">=", 5).where("name", "LIKE", "a%").where("tags", "not ilike", "b")
           .whereColumn("a", "<>", "b").having("total", ">", 1).toSql())
    assert '"id" >= ?' in sql and '"name" LIKE ?' in sql and '"a" <> "b"' in sql and "having" in sql
    assert DB.table("users").where("id", 5).toSql().endswith('"id" = ?')
