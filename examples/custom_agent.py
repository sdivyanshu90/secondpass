"""Instrument a local order lookup, capturing only an explicit set of fields."""

import os
from secondpass.sdk import Client, Recording

inventory = {"sample": "in stock"}
turn = Recording("catalog-agent", "tutorial", version="v1")
with turn.span("catalog.turn", "agent"):
    with turn.span("inventory_lookup", "tool", inputs={"sku": "sample"}) as span:
        span["output"] = inventory["sample"]

trace = turn.finish(
    messages=[
        {"role": "user", "content": "Is the sample in stock?"},
        {"role": "assistant", "content": span["output"]},
    ],
    intent="inventory",
)
client = Client(
    os.getenv("SECONDPASS_URL", "http://127.0.0.1:8040"),
    os.environ["SECONDPASS_INGEST_KEY"],
)
print(client.send(trace))
