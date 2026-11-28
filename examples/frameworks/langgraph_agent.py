"""Collect the graph, node and tool runs from a local LangGraph invocation."""

from typing import NotRequired

from langchain_core.tools import tool
from langchain_core.tracers.run_collector import RunCollectorCallbackHandler
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from typing_extensions import TypedDict

from .shipment import answer_for, read_shipment, shipment_fields, submit_example, timings


class ShipmentState(TypedDict):
    question: str
    order: str
    answer: NotRequired[str]


shipment_tool = tool("shipment_status")(read_shipment)


def check_shipment(state: ShipmentState):
    receipt = shipment_tool.invoke({"order": state["order"]})
    return {"answer": answer_for(receipt)}


def collect_spans(run, origin):
    span = {
        "id": str(run.id),
        "parent": str(run.parent_run_id) if run.parent_run_id else None,
        "name": run.name,
        "kind": "other" if run.parent_run_id else "agent",
        "status": "error" if run.error else "ok",
        **timings(origin, run.start_time, run.end_time),
    }
    if run.run_type == "tool":
        span["kind"] = "tool"
        if run.name == shipment_tool.name and not run.error:
            span.update(shipment_fields(run.inputs, run.outputs["output"]))
    yield span
    for child in run.child_runs:
        yield from collect_spans(child, origin)


def run(order, question):
    builder = StateGraph(ShipmentState)
    builder.add_node(check_shipment)
    builder.add_edge(START, "check_shipment")
    builder.add_edge("check_shipment", END)
    collector = RunCollectorCallbackHandler()
    with tracing_context(enabled=False):
        graph = builder.compile(name="shipment_graph")
        result = graph.invoke(
            {"order": order, "question": question}, config={"callbacks": [collector]}
        )
    (root,) = collector.traced_runs
    return str(root.id), result["answer"], list(collect_spans(root, root.start_time))


if __name__ == "__main__":
    submit_example(
        run, agent="langgraph-shipment", framework="langgraph", model="deterministic-graph"
    )
