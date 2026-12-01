"""HTTP contract tests use a scripted loopback server. Only the optional LoRA test executes a model."""

import asyncio
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread

import httpx
import pytest

from secondpass.api import create_app
from secondpass.db import canonical, connection
from secondpass.evaluation import decide, launch, snapshot
from secondpass.providers import judge
from secondpass.store import export_training, training_row
from secondpass.study import live_metrics, run_study
from secondpass.support import EVALUATOR_VERSION, REPLIES, RUNNER_VERSION, cases
from secondpass.training import main as training_cli
from secondpass.training import prepare, train


def scripted_reply(body):
    system, user = body["messages"]
    turn = json.loads(user["content"])
    receipts = {r["tool"]: r["output"] for r in turn["receipts"]}
    improved = (
        body["model"] == "local-small"
        or "Reference response for a similar" in system["content"]
    )
    if "SP-" not in turn["request"]:
        return REPLIES["ask"]
    if "refund_eligibility" in receipts:
        if not receipts["refund_eligibility"]["eligible"]:
            return REPLIES["ineligible"]
        if improved and not receipts["issue_refund"]["ok"]:
            return REPLIES["refund_error"]
        return REPLIES["refund_ok"]
    return REPLIES["transit" if "shipment_status" in receipts else "found"]


@pytest.fixture
def scripted_server():
    requests = []

    class ChatHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), body))
            value = server.respond(body)
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), ChatHandler) as server:
        server.requests = requests
        server.endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        server.respond = lambda body: {
            "choices": [{"message": {"content": scripted_reply(body)}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 8},
        }
        thread = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)


def reviewed_cluster(workspace):
    project = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = db.execute(
            "SELECT id FROM clusters WHERE project=? AND category='failed_refund_claim'",
            (project,),
        ).fetchone()[0]
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?",
            (project, issue),
        )
    return issue


def study_args(workspace, server):
    return {
        "path": workspace.path,
        "project": workspace.keys["project"],
        "cluster": reviewed_cluster(workspace),
        "dataset": workspace.dataset,
        "model": "local-baseline",
        "endpoint": server.endpoint,
        "token": "study-test-credential",
        "budget": 24,
    }


@pytest.mark.parametrize(
    ("field", "message"),
    [("evaluator", "older fixture scorer"), ("fixture_runner", "different fixture runner")],
)
def test_pending_live_study_requires_recorded_fixture_versions(
    workspace, scripted_server, field, message
):
    args = study_args(workspace, scripted_server)
    project = args["project"]
    experiment = run_study(**args)
    with connection(workspace.path, write=True) as db:
        row = db.execute(
            "SELECT status,report FROM experiments WHERE project=? AND id=?",
            (project, experiment),
        ).fetchone()
        assert row["status"] == "pending"
        report = json.loads(row["report"])
        if field == "fixture_runner":
            del report[field]  # Historical live reports only identify the served model.
        else:
            report[field] = "earlier-scorer"
        db.execute(
            "UPDATE experiments SET report=? WHERE project=? AND id=?",
            (canonical(report), project, experiment),
        )
        with pytest.raises(ValueError, match=message):
            decide(db, project, experiment, "approve")
        assert db.execute(
            "SELECT max(version) FROM artifacts WHERE project=?", (project,)
        ).fetchone()[0] == 1
        assert decide(db, project, experiment, "reject") == "rejected"


def test_scripted_http_model_study_registry_quality_gates_and_review(
    service, scripted_server
):
    client = service.client
    args = study_args(service, scripted_server)
    candidate = {
        "id": "local-small",
        "provenance": "Locally trained fixture model",
        "license": "Apache-2.0",
        "artifact": "file:models/support",
        "training_dataset": "synthetic-reviewed",
        "training_config": "LoRA rank 8",
        "parameters": 30000,
        "memory_gib": 0.01,
    }
    for invalid in (
        {"artifact": "https://reader:private@models.example/adapter"},
        {"artifact": "https://models.example/adapter?signature=private"},
        {"artifact": "https://models.example/adapter#private"},
        {"provenance": "   "},
    ):
        assert (
            client.post("/api/model-registry", json=candidate | invalid).status_code
            == 422
        )
    other = {"Authorization": "Bearer " + service.other["review"]}
    assert client.post("/api/model-registry", headers=other, json=candidate).is_success
    with pytest.raises(ValueError, match="Register the challenger"):
        run_study(**args, challenger="local-small")
    assert scripted_server.requests == []
    assert client.get("/api/model-registry").json() == []
    assert client.post("/api/model-registry", json=candidate).json() == {
        "id": "local-small"
    }
    assert client.post("/api/model-registry", json=candidate).status_code == 409
    registry = client.get("/api/model-registry").json()
    assert len(registry) == 1
    assert all(registry[0][k] == v for k, v in candidate.items())
    with pytest.raises(ValueError, match="24 inference calls"):
        run_study(**(args | {"budget": 23}), challenger="local-small")
    assert scripted_server.requests == []

    # The initial floor requires 100% success. A text model alone cannot repair the fixture's bad tool policy.
    failed = run_study(**args, challenger="local-small")
    rejected = client.get("/api/experiments/" + failed).json()
    assert rejected["status"] == "failed"
    assert rejected["report"]["completed_calls"] == 12
    assert "final" not in rejected["report"]
    dev_inputs = {c["input"] for c in cases() if c["partition"] == "dev"}
    assert {
        json.loads(r[2]["messages"][1]["content"])["request"]
        for r in scripted_server.requests
    } == dev_inputs

    identifier = run_study(
        **(args | {"budget": 48}),
        challenger="local-small",
        minimum_success=0.5,
        repeats=2,
        baseline_prices=(1, 2),
        challenger_prices=(0.5, 1),
    )
    experiment_url = "/api/experiments/" + identifier
    experiment = client.get(experiment_url).json()
    assert experiment["status"] == "pending"
    report = experiment["report"]
    assert (
        report["completed_calls"]
        == report["attempted_calls"]
        == report["planned_calls"]
        == 48
    )
    assert report["mode"] == "live-model fixture replay"
    assert report["final"]["oracle"] == "shared-development-scorer"
    assert report["final"]["independent_oracle"] is False
    assert report["evaluator"] == EVALUATOR_VERSION
    assert report["fixture_runner"] == RUNNER_VERSION
    assert report["training_cases"] == []
    assert report["models"]["candidate"]["parameters"] == 30000
    assert report["models"]["baseline"] == {"id": "local-baseline", "registered": False}
    assert report["endpoint_origin"] == scripted_server.endpoint.removesuffix("/v1")
    assert "study-test-credential" not in canonical(report)
    for stage in ("development", "final"):
        results = report[stage]
        assert results["baseline_pass"] == 2 and results["candidate_pass"] == 3
        assert (
            results["n"] == 6 and results["regressions"] == 0 and results["passes_gate"]
        )
        assert set(results["check_regressions"].values()) == {0}
        assert results["inference_cost_usd"] is None
        assert results["baseline_usage"]["input_tokens"] == 480
        assert results["baseline_usage"]["output_tokens"] == 96
        assert results["baseline_usage"]["estimated_cost_usd"] == pytest.approx(
            0.000672
        )
        assert results["candidate_usage"]["estimated_cost_usd"] == pytest.approx(
            0.000336
        )
        assert all(len(row["trials"]) == 2 for row in report[stage + "_candidate"])
        assert results["candidate_usage"]["mean_latency_ms"] > 0
    assert all(
        r[:2] == ("/v1/chat/completions", "Bearer study-test-credential")
        for r in scripted_server.requests
    )
    assert all(
        set(r[2]) == {"messages", "model", "max_tokens", "temperature"}
        for r in scripted_server.requests
    )
    assert all(
        set(json.loads(r[2]["messages"][1]["content"])) == {"request", "receipts"}
        for r in scripted_server.requests
    )
    assert client.get(experiment_url, headers=other).status_code == 404
    assert "local-small" in client.get(experiment_url + "/patch").text
    assert (
        client.post(experiment_url, json={"action": "approve"}).json()["status"]
        == "approved"
    )
    with pytest.raises(ValueError, match="already consumed"):
        run_study(**args, challenger="local-small")
    assert len(scripted_server.requests) == 60


def test_live_study_rejects_an_overlapping_holdout_before_provider_calls(
    workspace, scripted_server
):
    args = study_args(workspace, scripted_server)
    project, issue = args["project"], args["cluster"]
    with connection(workspace.path, write=True) as db:
        rows = cases()
        rows[-1]["review_note"] = "Reviewed again for a fixture experiment"
        alternate = snapshot(db, project, rows)
        assert alternate != args["dataset"]
        fixture_experiment = launch(db, project, issue, alternate, 100)
        assert decide(db, project, fixture_experiment, "final") == "pending"

    with pytest.raises(ValueError, match="overlap a previous final check"):
        run_study(**args)
    assert scripted_server.requests == []
    with connection(workspace.path) as db:
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1


def test_scripted_http_prompt_study_locks_before_final_and_preserves_interrupted_check(
    workspace, scripted_server
):
    args = study_args(workspace, scripted_server)
    normal = scripted_server.respond

    def fail_during_final(body):
        if len(scripted_server.requests) == 13:
            with connection(workspace.path) as db:
                lock = db.execute(
                    "SELECT status,report FROM experiments WHERE project=?",
                    (args["project"],),
                ).fetchone()
                assert (
                    lock["status"] == "final-running"
                    and json.loads(lock["report"])["development"]["passes_gate"]
                )
                assert (
                    db.execute("SELECT count(*) FROM final_checks").fetchone()[0] == 1
                )
            return {"choices": []}
        return normal(body)

    scripted_server.respond = fail_during_final
    with pytest.raises(ValueError, match="chat completion"):
        run_study(**args)
    with connection(workspace.path) as db:
        row = db.execute(
            "SELECT status,report FROM experiments WHERE project=?", (args["project"],)
        ).fetchone()
    assert row["status"] == "interrupted"
    report = json.loads(row["report"])
    assert report["training_cases"] == ["case-101"]
    assert len(report["development_candidate"]) == 6
    assert report["attempted_calls"] == 13 and report["completed_calls"] == 12
    assert report["development"]["candidate_usage"]["estimated_cost_usd"] is None
    assert "final" not in report
    with pytest.raises(ValueError, match="already consumed"):
        run_study(**args)
    assert len(scripted_server.requests) == 13


@pytest.mark.parametrize(("request_number", "phase"), [(1, "running"), (13, "final-running")])
def test_study_startup_preserves_live_cli_and_recovers_killed_cli(
    workspace, scripted_server, request_number, phase
):
    args = study_args(workspace, scripted_server)
    called = Event()
    respond = Event()
    original = scripted_server.respond

    def pause_request(body):
        if len(scripted_server.requests) == request_number:
            called.set()
            respond.wait(15)
        return original(body)

    scripted_server.respond = pause_request
    child = subprocess.Popen(
        [
            sys.executable, "-m", "secondpass.study",
            args["project"], args["cluster"], args["dataset"],
            "--db", str(workspace.path), "--call-budget", "24",
        ],
        env=os.environ | {
            "MODEL_BASE_URL": args["endpoint"], "MODEL_ID": args["model"], "MODEL_API_KEY": "",
        },
    )
    headers = {"Authorization": "Bearer " + workspace.keys["review"]}

    async def after_startup(*paths):
        app = create_app(workspace.path)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://workbench", headers=headers,
        ) as client:
            return [(await client.get(path)).raise_for_status().json() for path in paths]

    try:
        assert called.wait(8)
        ((study,),) = asyncio.run(after_startup("/api/experiments"))
        assert study["status"] == phase
        child.kill()
        child.wait(timeout=5)
    finally:
        respond.set()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)

    for _ in range(2):
        result, datasets = asyncio.run(
            after_startup("/api/experiments/" + study["id"], "/api/datasets")
        )
        assert result["status"] == "interrupted"
        assert result["report"]["interruption"] == "process_exit"
        assert result["report"]["attempted_calls"] == request_number
        assert result["report"]["history"][-1]["status"] == "interrupted"
        (dataset,) = datasets
        assert bool(dataset["final_unavailable_reason"]) == (phase == "final-running")
    with connection(workspace.path) as db:
        assert db.execute(
            "SELECT count(*) FROM audit WHERE project=? AND action='study.interrupted'",
            (args["project"],),
        ).fetchone()[0] == 1


def test_provider_validates_configuration_before_persistence_and_minimizes_transcript(
    workspace, scripted_server, monkeypatch
):
    args = study_args(workspace, scripted_server)
    with pytest.raises(ValueError, match="without credentials"):
        run_study(**(args | {"endpoint": scripted_server.endpoint + "?key=private"}))
    assert not scripted_server.requests
    with connection(workspace.path) as db:
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 0
    scripted_server.respond = lambda _: {
        "choices": [{"message": {"content": "uncertain"}}]
    }
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("no_proxy", "")
    result = judge(
        scripted_server.endpoint,
        "rubric-model",
        "Return a label",
        [
            {
                "role": "user",
                "content": "Write to user@example.com",
                "api_key": "private-value",
            }
        ],
    )
    assert result["verdict"] == "abstain"
    sent = canonical(scripted_server.requests[0][2])
    assert (
        "private-value" not in sent
        and "user@example.com" not in sent
        and "[email]" in sent
    )


def test_challenger_quality_parity_preserves_subchecks_and_unknown_usage():
    trial = {
        "input_tokens": None,
        "output_tokens": None,
        "estimated_cost_usd": None,
        "latency_ms": 2,
    }
    passing = {
        "case": "first",
        "passed": True,
        "checks": {"answer": True, "tool_sequence": True},
        "latency_ms": 2,
        "trials": [trial],
    }
    failing = passing | {
        "case": "second",
        "passed": False,
        "checks": {"answer": False, "tool_sequence": True},
    }
    baseline = [passing, failing]
    parity = live_metrics(baseline, [failing, passing], "model-comparison", 0.5, None)
    assert parity["passes_gate"] and not parity["gate_reasons"]
    assert parity["candidate_usage"]["input_tokens"] is None
    regression = failing | {"checks": {"answer": False, "tool_sequence": False}}
    loss = live_metrics(baseline, [regression, passing], "model-comparison", 0.5, None)
    assert not loss["passes_gate"] and loss["check_regressions"]["tool_sequence"] == 1


def test_study_refuses_historical_split_conflict_before_provider_call(
    workspace, scripted_server
):
    args = study_args(workspace, scripted_server)
    historical = cases()
    historical[0]["partition"] = "test"
    with connection(workspace.path, write=True) as db:
        db.execute(
            "INSERT INTO datasets(project,id,created,body) VALUES(?,?,?,?)",
            (args["project"], "older-snapshot", 1, canonical(historical)),
        )
    with pytest.raises(ValueError, match="different partition"):
        run_study(**args)
    assert scripted_server.requests == []


def write_export(path):
    record = {
        "messages": [
            {"role": "user", "content": "Where is my order?"},
            {"role": "assistant", "content": "An unreviewed prior reply."},
            {"role": "user", "content": "Check user@example.com."},
            {"role": "assistant", "content": "The reviewed final answer."},
        ],
        "source_trace": "reviewed-case",
        "data_license": "test-fixture",
    }
    path.write_text(canonical(record) + "\n")
    return record


def test_preparation_hashes_model_and_export_and_only_supervises_reviewed_completion(
    tmp_path, capsys
):
    dataset, model = tmp_path / "data.jsonl", tmp_path / "base"
    model.mkdir()
    (model / "config.json").write_text("{}")
    record = write_export(dataset)
    rows, plan = prepare(dataset, model, max_steps=10, cpu=True)
    assert rows == [
        {
            "prompt": record["messages"][:2]
            + [{"role": "user", "content": "Check [email]."}],
            "completion": record["messages"][-1:],
        }
    ]
    assert plan["completion_only_loss"] and plan["epochs"] == plan["max_steps"] == 1
    assert "messages" not in rows[0] and plan["data_licenses"] == ["test-fixture"]
    assert sorted(plan["base_files"]) == ["config.json"]
    training_cli([str(dataset), str(model)])
    assert (
        json.loads(capsys.readouterr().out)["dataset_sha256"] == plan["dataset_sha256"]
    )
    (model / "config.json").write_text('{"model_type":"llama"}')
    assert prepare(dataset, model)[1]["base_model_sha256"] != plan["base_model_sha256"]
    dataset.write_text((canonical(record) + "\n") * 2)
    with pytest.raises(ValueError, match="Duplicate"):
        prepare(dataset, model)
    dataset.write_text(canonical(record | {"data_license": " "}))
    with pytest.raises(ValueError, match="provenance"):
        prepare(dataset, model)


def test_optional_one_step_local_cpu_lora(tmp_path, monkeypatch, workspace):
    """One real optimizer step on random local weights using an explicitly approved fixture export."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_DATASETS_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    pytest.importorskip(
        "trl",
        reason="Optional training stack from examples/customer-support/training-requirements.txt",
    )
    import torch
    from safetensors.torch import load_file
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import LlamaConfig, LlamaForCausalLM, PreTrainedTokenizerFast

    torch.manual_seed(17)
    base, output, dataset = (
        tmp_path / "model",
        tmp_path / "adapter",
        tmp_path / "approved.jsonl",
    )
    vocab = {
        s: i
        for i, s in enumerate(
            [
                "<pad>",
                "<unk>",
                "<eos>",
                "user",
                "assistant",
                "The",
                "refund",
                "could",
                "issued",
                ".",
            ]
        )
    }
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    processor = PreTrainedTokenizerFast(
        tokenizer_object=tokenizer,
        unk_token="<unk>",
        eos_token="<eos>",
        pad_token="<pad>",
    )
    processor.chat_template = (
        "{% for m in messages %}{{ m.role }} {{ m.content }} <eos> {% endfor %}"
        "{% if add_generation_prompt %}assistant {% endif %}"
    )
    processor.save_pretrained(base)
    LlamaForCausalLM(
        LlamaConfig(
            vocab_size=len(vocab),
            hidden_size=16,
            intermediate_size=32,
            num_hidden_layers=1,
            num_attention_heads=2,
            num_key_value_heads=2,
            max_position_embeddings=512,
            bos_token_id=None,
            eos_token_id=2,
            pad_token_id=0,
        )
    ).save_pretrained(base)
    project = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        training_row(
            db, project, "case-101-run1", REPLIES["refund_error"], "Apache-2.0"
        )
        approved = export_training(db, project)
    assert (
        len(approved) == 1
        and approved[0]["messages"][-1]["content"] == REPLIES["refund_error"]
    )
    dataset.write_text(canonical(approved[0]) + "\n")
    training_cli(
        [
            str(dataset),
            str(base),
            "--run",
            "--cpu",
            "--max-steps",
            "1",
            "--output",
            str(output),
        ]
    )
    metadata = json.loads((output / "provenance.json").read_text())
    assert metadata["state"] == "completed" and metadata["optimizer_steps"] == 1
    assert metadata["completion_only_loss"] and metadata["device_used"] == "cpu"
    assert metadata["data_licenses"] == ["Apache-2.0"]
    assert metadata["trainable_parameters"] > 0 and metadata["training_loss"] > 0
    assert (
        json.loads((output / "adapter_config.json").read_text())["r"]
        == metadata["rank"]
    )
    weights = load_file(output / "adapter_model.safetensors")
    assert any(
        torch.count_nonzero(v).item() > 0 for k, v in weights.items() if "lora_B" in k
    )
    oversize = write_export(dataset)
    oversize["messages"][-1]["content"] = "reviewed " * 513
    dataset.write_text(canonical(oversize))
    rows, plan = prepare(dataset, base, cpu=True)
    with pytest.raises(ValueError, match="new output directory"):
        train(rows, plan, output)
    with pytest.raises(ValueError, match="512-token limit"):
        train(rows, plan, tmp_path / "oversize")
    assert not (tmp_path / "oversize").exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_live_study_preserves_concurrent_trace_erasure(workspace, monkeypatch, interrupted):
    from secondpass.store import delete_traces

    project = workspace.keys["project"]
    remaining = None

    def completion(endpoint, model, messages, **kwargs):
        nonlocal remaining
        with connection(workspace.path, write=True) as db:
            row = db.execute(
                "SELECT report FROM experiments WHERE project=?", (project,)
            ).fetchone()
            evidence = json.loads(row["report"])["evidence"]
            if remaining is None:
                erased = evidence[0]["trace"]
                remaining = [item for item in evidence if item["trace"] != erased]
                assert remaining
                assert delete_traces(db, project, trace_id=erased) == 1
            else:
                # The previous request returned after deletion. Its subsequent checkpoint
                # must retain exactly the source findings still owned by the project.
                assert evidence == remaining
        if interrupted:
            raise RuntimeError("Provider stopped")
        return scripted_reply({"model": model, "messages": messages}), {}

    monkeypatch.setattr("secondpass.providers._completion", completion)
    args = {
        "path": workspace.path,
        "project": project,
        "cluster": reviewed_cluster(workspace),
        "dataset": workspace.dataset,
        "model": "local-baseline",
        "endpoint": "http://127.0.0.1/v1",
        "token": None,
        "budget": 24,
    }
    if interrupted:
        with pytest.raises(RuntimeError, match="Provider stopped"):
            run_study(**args)
    else:
        run_study(**args)
    with connection(workspace.path) as db:
        row = db.execute(
            "SELECT report,status FROM experiments WHERE project=?", (project,)
        ).fetchone()
        assert json.loads(row["report"])["evidence"] == remaining
        assert row["status"] == ("interrupted" if interrupted else "pending")
