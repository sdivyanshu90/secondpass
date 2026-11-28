"""Collect native Agents SDK spans from a Runner using its offline ScriptedModel."""

import json
from datetime import datetime

from agents import (
    Agent,
    RunConfig,
    Runner,
    function_tool,
    set_trace_processors,
    set_tracing_disabled,
)
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import FunctionSpanData, Span
from agents.tracing.processor_interface import TracingExporter
from agents.tracing.processors import BatchTraceProcessor

from .shipment import answer_for, read_shipment, shipment_fields, submit_example, timings


@function_tool
async def shipment_status(order: str) -> str:
    """Return the fictional shop's shipment receipt as JSON."""
    return json.dumps(read_shipment(order))


def answer_from_tool(call):
    receipt = json.loads(call.input[-1]["output"])
    return [assistant_message(answer_for(receipt))]


class LocalSpans(TracingExporter):
    def __init__(self):
        self.spans = []

    def export(self, items):
        self.spans.extend(item for item in items if isinstance(item, Span))


def span_record(span, origin):
    data = span.span_data
    started = datetime.fromisoformat(span.started_at)
    ended = datetime.fromisoformat(span.ended_at)
    record = {
        "id": span.span_id,
        "parent": span.parent_id,
        "name": getattr(data, "name", None) or data.type,
        "kind": {"agent": "agent", "generation": "llm", "function": "tool"}.get(data.type, "other"),
        "status": "error" if span.error else "ok",
        **timings(origin, started, ended),
    }
    if isinstance(data, FunctionSpanData) and data.name == shipment_status.name and not span.error:
        record.update(shipment_fields(json.loads(data.input), json.loads(data.output)))
    return record


def run(order, question):
    model = ScriptedModel(
        [
            [function_call(shipment_status.name, {"order": order}, call_id="call_shipment")],
            ModelStep.respond(answer_from_tool),
        ],
        emit_traces=True,
    )
    agent = Agent(name="Shipment assistant", model=model, tools=[shipment_status])

    collector = LocalSpans()
    processor = BatchTraceProcessor(collector)
    # This standalone process routes every SDK span to the in-memory collector.
    set_trace_processors([processor])
    set_tracing_disabled(False)
    config = RunConfig(
        tracing={"include_task_and_turn_spans": False}, trace_include_sensitive_data=True
    )
    try:
        result = Runner.run_sync(agent, question, run_config=config)
        model.assert_complete()
    finally:
        processor.shutdown()

    ordered = sorted(collector.spans, key=lambda span: span.started_at)
    root = next(span for span in ordered if span.parent_id is None)
    origin = datetime.fromisoformat(root.started_at)
    return root.trace_id, result.final_output, [span_record(span, origin) for span in ordered]


if __name__ == "__main__":
    submit_example(run, agent="agents-sdk-shipment", framework="openai-agents", model="ScriptedModel")
