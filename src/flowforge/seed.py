"""The fictional company "Brightwater Instruments"."""

from flowforge.core.directory import Department, DepartmentId, Role, User, UserId

# Works for every user without a password of their own. It is public, so it protects nothing.
DEMO_PASSWORD = "brightwater-demo"

DEPARTMENTS = [
    Department(DepartmentId("operations"), "Operations", UserId("marcus")),
    Department(DepartmentId("engineering"), "Engineering", UserId("maya")),
    Department(DepartmentId("finance"), "Finance", UserId("fiona")),
    Department(DepartmentId("it"), "IT", UserId("ivan")),
]


def _user(user_id: str, name: str, department: str, *roles: Role) -> User:
    return User(UserId(user_id), name, DepartmentId(department), frozenset(roles))


USERS = [
    _user("alice", "Alice Morgan", "it", Role.ADMIN),
    _user("dana", "Dana Lee", "engineering", Role.EMPLOYEE),
    _user("evan", "Evan Park", "engineering", Role.EMPLOYEE),
    _user("maya", "Maya Chen", "engineering", Role.MANAGER),
    _user("fiona", "Fiona Walsh", "finance", Role.FINANCE, Role.MANAGER),
    _user("frank", "Frank Osei", "finance", Role.FINANCE),
    _user("ivan", "Ivan Petrov", "it", Role.IT, Role.MANAGER),
    _user("ines", "Ines Costa", "it", Role.IT),
    _user("olivia", "Olivia Reed", "operations", Role.EMPLOYEE),
    _user("marcus", "Marcus Hale", "operations", Role.MANAGER),
]
