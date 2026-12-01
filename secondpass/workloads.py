"""The local fixture runners and the artifacts each is allowed to change."""

from unicodedata import normalize

AGENTS = {"support": "support-fixture", "booking": "booking-fixture"}
ENTITY_FIELDS = {"support": "order", "booking": "room"}
ARTIFACT_PATHS = {
    "support": "examples/customer-support/agent.json",
    "booking": "examples/room-booking/agent.json",
}


def case_workload(row):
    """Original support snapshots have no workload field and retain their content hashes."""
    name = row.get("workload", "support") if isinstance(row, dict) else None
    if not isinstance(name, str) or name not in AGENTS:
        raise ValueError("Unknown fixture workload")
    return name


def fixtures(workload):
    if workload == "support":
        from . import support

        return support
    if workload == "booking":
        from . import booking

        return booking
    raise ValueError("Unknown fixture workload")


def mentioned_entities(text, workload):
    text = normalize("NFKC", text).upper()
    module = fixtures(workload)
    pattern = module.ROOM_MENTION if workload == "booking" else module.ORDER_ID
    return pattern.findall(text)


def case_entities(row, workload):
    """Keep both the fixture resource and recognizable input references in one partition."""
    entity = row["world"][ENTITY_FIELDS[workload]]
    if workload == "booking":
        entity = fixtures(workload).room_key(entity)
        if entity is None:
            raise ValueError("Invalid booking room identifier")
    return {entity, *mentioned_entities(entity, workload), *mentioned_entities(row["input"], workload)}
