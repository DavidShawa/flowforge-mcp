from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import NewType

UserId = NewType("UserId", str)
DepartmentId = NewType("DepartmentId", str)


class Role(StrEnum):
    ADMIN = "admin"
    EMPLOYEE = "employee"
    MANAGER = "manager"
    FINANCE = "finance"
    IT = "it"


@dataclass(frozen=True)
class Principal:
    """Who is calling. Bound to the connection, never to a tool argument."""

    user_id: UserId
    roles: frozenset[Role]
    department_id: DepartmentId


@dataclass(frozen=True)
class User:
    id: UserId
    name: str
    department_id: DepartmentId
    roles: frozenset[Role]


@dataclass(frozen=True)
class Department:
    id: DepartmentId
    name: str
    manager_id: UserId


@dataclass(frozen=True)
class Directory:
    """In-memory snapshot of the organisation. Whoever needs one loads it in their transaction."""

    users: Mapping[UserId, User]
    departments: Mapping[DepartmentId, Department]

    def principal(self, user_id: UserId) -> Principal:
        user = self.users[user_id]
        return Principal(user.id, user.roles, user.department_id)

    def manager_of(self, user_id: UserId) -> UserId:
        return self.departments[self.users[user_id].department_id].manager_id

    def with_role(self, role: Role) -> frozenset[UserId]:
        return frozenset(user.id for user in self.users.values() if role in user.roles)
