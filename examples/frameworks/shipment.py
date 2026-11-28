"""Shared fictional shipment and SecondPass submission for the framework examples."""

import argparse
import json
import os
from importlib.metadata import version

from secondpass.sdk import Client
from secondpass.support import REPLIES, Shop


def read_shipment(order: str) -> dict:
    """Look up an order in the fictional shop's shipment manifest."""
    shop = Shop({"order": "SP-100", "age_days": 5, "gateway_down": False})
    return shop.call("shipment_status", order)


def answer_for(receipt):
    return REPLIES["transit" if receipt["ok"] else "unknown"]


def shipment_fields(arguments, receipt):
    return {
        "input": {"order": arguments["order"]},
        "output": receipt,
        "status": "ok" if receipt["ok"] else "error",
    }


def timings(origin, started, ended):
    return {
        "offset_ms": (started - origin).total_seconds() * 1000,
        "duration_ms": (ended - started).total_seconds() * 1000,
    }


def submit_example(run, *, agent, framework, model):
    parser = argparse.ArgumentParser(
        description=f"Trace a fictional shipment query with {framework}."
    )
    parser.add_argument(
        "--order",
        choices=("SP-100", "SP-404"),
        default="SP-100",
        help="SP-100 exists in the local manifest. SP-404 is unknown.",
    )
    order = parser.parse_args().order
    key = os.getenv("SECONDPASS_INGEST_KEY")
    if not key:
        parser.error("Set SECONDPASS_INGEST_KEY to the local project's ingest key.")

    question = f"Where is order {order}?"
    trace_id, answer, spans = run(order, question)
    root = next(span for span in spans if span["parent"] is None)
    trace = {
        "id": trace_id,
        "session": trace_id,
        "conversation": trace_id,
        "agent": agent,
        "version": f"{framework}/{version(framework)}",
        "model": model,
        "intent": "shipment",
        "mode": "simulated",
        "duration_ms": root["duration_ms"],
        "messages": [
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer},
        ],
        "spans": spans,
    }
    client = Client(os.getenv("SECONDPASS_URL", "http://127.0.0.1:8040"), key)
    receipt = client.send(trace)
    output = {"agent": agent, "submitted_trace_id": trace_id, "answer": answer, **receipt}
    print(json.dumps(output))
