"""A tiny stand-in for a pymongo AsyncCollection, for the MongoStore tests.

It interprets only what MongoStore sends: equality, `$lte` and `$gt` in
filters, `$set` and `$unset` in updates, and an upsert that raises
DuplicateKeyError when the `_id` already exists. Anything else raises
NotImplementedError rather than guessing.

It checks the store's Python branching and its exact filters. It does not
prove anything about MongoDB itself: not that a real upsert is atomic under a
race, not the TTL index, not the wire protocol, not BSON's millisecond
datetime truncation. Set PAYINBOX_TEST_MONGO_URL to run the same suite
against a real server.
"""

from types import SimpleNamespace

from pymongo.errors import DuplicateKeyError

_COMPARE = {
    "$lte": lambda value, bound: value <= bound,
    "$gt": lambda value, bound: value > bound,
}


def _matches(document, filter):
    for field, condition in filter.items():
        if field not in document:
            return False
        if not isinstance(condition, dict):
            if document[field] != condition:
                return False
            continue
        for operator, bound in condition.items():
            if operator not in _COMPARE:
                raise NotImplementedError(operator)
            if not _COMPARE[operator](document[field], bound):
                return False
    return True


class FakeCollection:
    def __init__(self):
        self.documents = {}
        self.indexes = []

    def _find(self, filter):
        document = self.documents.get(filter["_id"])
        if document is not None and _matches(document, filter):
            return document
        return None

    async def create_index(self, keys, **options):
        self.indexes.append((keys, options))

    async def find_one(self, filter):
        document = self._find(filter)
        return None if document is None else dict(document)

    async def update_one(self, filter, update, upsert=False):
        if set(update) - {"$set", "$unset"}:
            raise NotImplementedError(sorted(update))
        document = self._find(filter)
        if document is None:
            if not upsert:
                return SimpleNamespace(matched_count=0)
            # The filter did not match, but the _id is taken: the insert half
            # of the upsert hits the unique _id index.
            if filter["_id"] in self.documents:
                raise DuplicateKeyError("E11000 duplicate key error")
            document = self.documents[filter["_id"]] = {"_id": filter["_id"]}
            matched = 0
        else:
            matched = 1
        document.update(update.get("$set", {}))
        for field in update.get("$unset", {}):
            document.pop(field, None)
        return SimpleNamespace(matched_count=matched)

    async def delete_one(self, filter):
        document = self._find(filter)
        if document is None:
            return SimpleNamespace(deleted_count=0)
        del self.documents[document["_id"]]
        return SimpleNamespace(deleted_count=1)
