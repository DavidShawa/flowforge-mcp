"""Which requests the answer to a call showed.

The audit log has the filters of a search, but not where a page began and how long it was. It does
have the size of the answer. So this makes every page again that the agent could have asked for, and
takes those of the same size. That only works while nothing has changed since, which is so in every
task that ends in an answer.
"""

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterator, Mapping
from typing import Any

from pydantic_core import to_json

from flowforge import usecases
from flowforge.calls import ToolResult
from flowforge.core.directory import Principal
from flowforge.resources import REQUEST_TIMELINE, USER_INBOX
from flowforge.store import AuditEntry, Tx
from flowforge.usecases.deciding import MAX_PENDING, PendingApprovals
from flowforge.usecases.reading import MAX_FOUND

# The value of `after` that continues a page, and the request, for each item.
Page = list[tuple[str, str]]


class Showed:
    """Give it the calls of one agent, oldest first."""

    def __init__(self, tx: Tx, principal: Principal) -> None:
        self._tx, self._principal = tx, principal
        # Where the agent could continue each list: at its top, or after the end of a page it got.
        self._places: defaultdict[Hashable, set[str | None]] = defaultdict(lambda: {None})

    def requests(self, entry: AuditEntry, result_bytes: int) -> frozenset[str]:
        if entry.outcome != "ok":
            return frozenset()
        detail = entry.detail or {}
        uri = detail.get("resource")
        match entry.tool:
            case "get_instance":
                id_ = str(entry.target_id)
                # The timeline tells who did what, but not what the request is for.
                is_timeline = uri == REQUEST_TIMELINE.format(instance_id=id_)
                return frozenset() if is_timeline else frozenset({id_})
            case "list_pending_approvals" if uri is not None:
                return self._inbox(uri)
            case "list_pending_approvals":
                return self._list(entry.tool, self._waiting, MAX_PENDING, result_bytes)
            case "search_requests":
                filters: Mapping[str, Any] = detail["filters"]

                def found(after: str | None, limit: int) -> tuple[Any, Page]:
                    data = usecases.search_requests(
                        self._tx, self._principal, **filters, after=after, limit=limit
                    ).data
                    return data, [(one.instance_id, one.instance_id) for one in data.requests]

                key = (entry.tool, *sorted(filters.items()))
                return self._list(key, found, MAX_FOUND, result_bytes)
        return frozenset()

    def _waiting(self, after: str | None, limit: int) -> tuple[Any, Page]:
        data = usecases.list_pending_approvals(
            self._tx, self._principal, after=after, limit=limit
        ).data
        return data, _page(data)

    def _inbox(self, uri: str) -> frozenset[str]:
        user_id = self._principal.user_id
        if uri != USER_INBOX.format(user_id=user_id):
            return frozenset()
        page = _page(usecases.get_inbox(self._tx, self._principal, user_id).data)
        return self._got("list_pending_approvals", page)

    def _list(
        self,
        key: Hashable,
        make: Callable[[str | None, int], tuple[Any, Page]],
        most: int,
        result_bytes: int,
    ) -> frozenset[str]:
        def fitting() -> Iterator[Page]:
            for after in self._places[key]:
                for limit in range(1, most + 1):
                    data, page = make(after, limit)
                    envelope = ToolResult(ok=True, data=data)
                    if len(to_json(envelope, fallback=str)) == result_bytes:
                        yield page
                    if len(page) < limit:
                        break  # a higher limit shows no more

        # Two pages of one size are rare. Then the agent gets the benefit of the doubt.
        return frozenset().union(*[self._got(key, page) for page in list(fitting())])

    def _got(self, key: Hashable, page: Page) -> frozenset[str]:
        if page:
            self._places[key].add(page[-1][0])
        return frozenset(request for _, request in page)


def _page(data: PendingApprovals) -> Page:
    return [(item.task_id, item.instance_id) for item in data.items]
