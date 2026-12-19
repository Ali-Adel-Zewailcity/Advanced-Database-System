import pytest

from coredb import Database, QueryError, QueryOptions, func


def test_orm_literals_models_queries_and_mutations(dbfile):
    with Database(dbfile) as db:
        db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, label TEXT)")
        db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users (id), amount INTEGER) LAYOUT dsm")
        users, orders = db.model("users"), db.model("orders")
        attack = "'); DELETE FROM users; --"
        assert users.insert(id=1, label=attack) == 1
        users.insert(id=2, label="other")
        orders.insert(id=1, user_id=1, amount=10)
        orders.insert(id=2, user_id=1, amount=20)
        orders.insert(id=3, user_id=2, amount=4)
        assert users.get(label=attack) == {"id": 1, "label": attack}
        assert users.get(label=attack).id == 1
        assert users.get(label="missing") is None
        query = (users.select(users.c.label.as_("customer"), func("SUM", orders.c.amount).as_("total"))
                 .join(orders, users.c.id == orders.c.user_id)
                 .where(orders.c.amount >= 5).group_by(users.c.label)
                 .having(func("SUM", orders.c.amount) >= 20)
                 .order_by(func("SUM", orders.c.amount).desc()))
        assert query.all(QueryOptions(batch_size=1)) == [{"customer": attack, "total": 30}]
        assert query.explain(analyze=True).executed
        assert users.select(users.c.id).where(users.c.id.in_(orders.select(orders.c.user_id))).order_by(users.c.id).all() == [
            {"id": 1}, {"id": 2}]
        assert users.select(users.c.id).where(orders.select(orders.c.id).where(orders.c.user_id == users.c.id).exists()).all() == [
            {"id": 1}, {"id": 2}]
        assert users.select(users.c.id).where(users.c.id == 1).union(
            users.select(users.c.id).where(users.c.id == 2)).order_by(users.c.id.asc()).all() == [
            {"id": 1}, {"id": 2}]
        assert orders.update(orders.c.id == 1, amount=orders.c.amount + 2) == 1
        assert orders.get(id=1)["amount"] == 12
        assert orders.delete((orders.c.amount < 10) | (orders.c.id == 2)) == 2
        assert orders.all() == [{"id": 1, "user_id": 1, "amount": 12}]
        with pytest.raises(QueryError):
            bool(users.c.id == 1)
