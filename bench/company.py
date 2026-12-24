"""Brightwater Instruments with about a thousand invented employees, and what they ask for."""

from random import Random
from typing import Any

from flowforge.core.directory import Department, DepartmentId, Directory, Role, User, UserId
from flowforge.seed import DEPARTMENTS, USERS

EMPLOYEES = 1000
MORE_DEPARTMENTS = [
    "Assembly", "Calibration", "Customer Care", "Facilities", "Field Service", "Firmware",
    "Legal", "Logistics", "Marketing", "Optics", "People", "Procurement", "Quality", "Research",
    "Sales", "Training",
]  # fmt: skip
MORE_WITH_ROLE = {Role.FINANCE: ("finance", 2), Role.IT: ("it", 4)}

GIVEN = [
    "Alder", "Briar", "Cove", "Dune", "Ember", "Fern", "Gale", "Heath", "Isle", "Juniper",
    "Kestrel", "Lark", "Moss", "North", "Oak", "Pebble", "Quill", "Reed", "Sorrel", "Thistle",
]  # fmt: skip
FAMILY = [
    "Applewick", "Brindlemoor", "Copperleaf", "Dapplewood", "Eastmarrow", "Fallowmere",
    "Glimmerford", "Hollowbrook", "Inkwater", "Juniperfield", "Kettlestone", "Lanternhill",
    "Mistlethwaite", "Nettlebank", "Otterburrow", "Pinefeather", "Quarrystone", "Ripplewater",
    "Saltmarshe", "Tanglewood",
]  # fmt: skip

ITEMS = [
    "Oscilloscope", "Torque wrench", "Soldering station", "Lab bench", "Signal generator",
    "Precision scale", "Thermal camera", "Label printer", "Safety goggles", "Vacuum pump",
    "Logic analyzer", "Spectrum analyzer", "Microscope", "Power supply", "Cable tester",
]  # fmt: skip
PURPOSES = [
    "for the new calibration line",
    "because the old one drifts out of tolerance",
    "for the training room",
    "to shorten the queue at final inspection",
]
SUPPLIERS = ["Northmoor Castings", "Bluefen Optics", "Harrowgate Cables", "Larkspur Software"]
WHY_REJECTED = ["Please add the reason.", "The amount looks too high.", "Which project pays?"]
REMARKS = ["Fine by me.", "Within the budget.", "Checked with the team."]


def company(rng: Random) -> Directory:
    """The ten people of the demo, sixteen more departments and a thousand more employees."""
    departments = {department.id: department for department in DEPARTMENTS}
    users = {user.id: user for user in USERS}

    def hire(number: int, department: DepartmentId, role: Role) -> UserId:
        user_id = UserId(f"staff{number:04d}")
        name = f"{rng.choice(GIVEN)} {rng.choice(FAMILY)}"
        users[user_id] = User(user_id, name, department, frozenset({role}))
        return user_id

    number = 0
    for name in MORE_DEPARTMENTS:
        number += 1
        id_ = DepartmentId(name.lower().replace(" ", "_"))
        departments[id_] = Department(id_, name, hire(number, id_, Role.MANAGER))
    for role, (department, count) in MORE_WITH_ROLE.items():
        for _ in range(count):
            number += 1
            hire(number, DepartmentId(department), role)
    everywhere = list(departments)
    while number < EMPLOYEES:
        number += 1
        hire(number, rng.choice(everywhere), Role.EMPLOYEE)
    return Directory(users, departments)


def applicants(directory: Directory) -> list[UserId]:
    """Managers are left out, because nobody else could approve the first step of their request."""
    return [user.id for user in directory.users.values() if user.roles == {Role.EMPLOYEE}]


def purchase_form(rng: Random) -> dict[str, Any]:
    form: dict[str, Any] = {
        "item": f"{rng.choice(ITEMS)} {rng.randint(100, 999)}",
        "amount": round(1 + rng.lognormvariate(8, 1), 2),
    }
    if rng.random() < 0.6:
        form["justification"] = f"Needed {rng.choice(PURPOSES)}."
    return form


def equipment_form(rng: Random) -> dict[str, Any]:
    form: dict[str, Any] = {
        "equipment": rng.choice(["laptop", "monitor", "phone"]),
        "estimated_cost": rng.randint(80, 3000),
    }
    if rng.random() < 0.5:
        form["needed_by"] = f"2027-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
    return form


def supplier_form(rng: Random) -> dict[str, Any]:
    return {
        "supplier": f"{rng.choice(SUPPLIERS)} {rng.randint(1, 999)}",
        "category": rng.choice(["goods", "services", "software"]),
        "annual_spend": rng.randint(500, 200_000),
        "handles_personal_data": rng.random() < 0.3,
    }


# The three example processes of the product, and how many of a hundred requests run on each.
PROCESSES = {
    "purchase_approval": (55, purchase_form),
    "equipment_request": (25, equipment_form),
    "supplier_onboarding": (20, supplier_form),
}
