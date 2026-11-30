# Training and model comparison

The workbench can turn reviewed support conversations into a LoRA adapter and compare two model IDs on fixed support cases. Export, training, serving, evaluation, and approval are separate operator actions. The server and deterministic demo run without a model, training dependencies, or a network service.

## Export reviewed targets

Start a seeded workspace with `secondpass demo`. Set `SECONDPASS_REVIEW_KEY` from the printed credentials, and use the same workspace throughout. In this fictional trace the shop declined the refund and the assistant claimed success. Inspect the receipt before granting consent to the corrected answer.

```bash
export SECONDPASS_URL=http://127.0.0.1:8040
curl -fsS -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  "$SECONDPASS_URL/api/traces/case-101-run1" | python -m json.tool

curl -fsS -X POST -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"authorized":true,"license":"Apache-2.0","correction":"The refund could not be issued."}' \
  "$SECONDPASS_URL/api/traces/case-101-run1/training"

curl -fsS -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  "$SECONDPASS_URL/api/training/export" -o approved.jsonl
```

A JSONL row carries `messages`, `source_trace`, and `data_license`. The export applies project grants, redaction, deduplication and checks against protected evaluation examples. A failed or unverified conversation requires a reviewed correction. Source and license fields in a hand-built file cannot establish consent. Use an authorized export and retain its access controls.

The current trainer accepts a final text target. A recorded tool message can appear in the prompt. Structured tool-call supervision, human-ranked preference pairs, DPO and online reinforcement learning require their own validated labels and training backends. Adapter provenance and immutable evaluation snapshots provide the integration boundaries for future trainers.

## Prepare a local job

Set `MODEL_DIR` to a trusted local causal language model directory. A dry run validates the rows, fingerprints the export and model files, and prints the settings. It uses the ordinary Second Pass environment. Reading a large base model to hash its files can take time. A configuration-only directory containing `config.json` is sufficient to inspect a plan.

```bash
python -m secondpass.training approved.jsonl "$MODEL_DIR" --max-steps 1 --cpu
```

Training requires a local safetensors checkpoint, tokenizer, and chat template. The template must render the same token prefix for the prompt alone and the completed conversation. TRL receives conversational `prompt` and `completion` columns. Earlier messages, including earlier assistant turns, supply context. Completion-only loss supervises the final reviewed reply. The job rejects examples longer than 512 tokens before optimization. [TRL SFT data and loss formats](https://huggingface.co/docs/trl/sft_trainer)

For a dedicated CPU training environment on a supported platform, run the following from a source checkout. The package installation needs a package index or an equivalent local wheelhouse. Actual training reads local files with Hub and dataset network access disabled. Choose a PyTorch build compatible with the hardware if using an accelerator. [PyTorch installation selector](https://pytorch.org/get-started/locally/)

```bash
python3 -m venv .venv-training
.venv-training/bin/python -m pip install -c requirements.lock -e .
.venv-training/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu 'torch==2.14.1'
.venv-training/bin/python -m pip install -r examples/customer-support/training-requirements.txt
.venv-training/bin/python -m secondpass.training approved.jsonl "$MODEL_DIR" \
  --run --cpu --max-steps 1 --output adapters/support-v1
```

The single-process example uses float32, batch size 1, AdamW at 0.0002, LoRA rank 8, alpha 16, and all linear target modules. It defaults to seed 17 and one epoch. `--max-steps` caps updates within that epoch. `--cpu` forces CPU execution. Without it, the trainer selects the device. The base weights alone require approximately four bytes per parameter. Allow additional memory for activations, adapter weights and optimizer state. The command reads the export into memory. Hardware, vocabulary, sequence length, and batch configuration affect the total required RAM or VRAM.

A successful job publishes a new adapter directory and a `provenance.json` with dataset/model hashes, seed, settings, package versions, actual device, optimizer steps, and training loss. Point the serving system at the same base revision plus the adapter. Validate the base model and export licenses for the intended use. Training loss measures fit to these examples. Independent evaluation is still required before deployment. [PEFT LoRA integration](https://huggingface.co/docs/peft/package_reference/lora)

## Register the serving model

Configure the serving process yourself, including its chat template and model IDs. The registry stores project-scoped metadata. Registering an artifact starts no serving process and fetches no weights. A challenger must be served at the same configured endpoint as the baseline. Use immutable serving IDs or record the exact serving revision in provenance. The ID is the value sent in the chat request.

```bash
export MODEL_BASE_URL=http://127.0.0.1:8000/v1
export MODEL_ID=local-baseline
curl -fsS -X POST -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  -H 'Content-Type: application/json' \
  --data-binary @- "$SECONDPASS_URL/api/model-registry" <<'JSON'
{
  "id": "local-support-v1",
  "provenance": "Local support LoRA; see its provenance.json",
  "license": "operator-reviewed model and data terms",
  "artifact": "file:adapters/support-v1"
}
JSON
```

Replace the example citation and license with the actual provenance and license before submitting. `training_dataset` and `training_config` can reference the export hash and job settings. `parameters` (count) and `memory_gib` (GiB) are optional operator-reported figures. `GET /api/model-registry` lists registry entries. `GET /api/models` summarizes models observed in ingested traces. The study copies the selected registry metadata into the experiment report.

## Run a paired study

Set `PROJECT` to the project ID from the same demo. For a nondefault database, also set `SECONDPASS_DB` to its path or pass `--db PATH` to the study command. Select the reviewed issue and immutable snapshot. Read the issue evidence before posting the review decision.

```bash
ISSUE=$(curl -fsS -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  "$SECONDPASS_URL/api/issues" | python -c 'import json,sys; print(next(x["id"] for x in json.load(sys.stdin) if x["category"]=="failed_refund_claim"))')
DATASET=$(curl -fsS -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  "$SECONDPASS_URL/api/datasets" | python -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -fsS -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  "$SECONDPASS_URL/api/issues/$ISSUE" | python -m json.tool
curl -fsS -X POST -H "Authorization: Bearer $SECONDPASS_REVIEW_KEY" \
  -H 'Content-Type: application/json' -d '{"status":"reviewed"}' \
  "$SECONDPASS_URL/api/issues/$ISSUE"
```

Choose one experiment for the snapshot. To compare model IDs under the same artifact and scoring functions, use the registered challenger. The default challenger task-success floor is 1.0. Set `--minimum-success FRACTION` to a workload-specific acceptance threshold **before** running the experiment. The fixture's original policy contains tool errors that changing the reply model alone cannot repair.

```bash
python -m secondpass.study "$PROJECT" "$ISSUE" "$DATASET" \
  --challenger local-support-v1 --call-budget 24
```

For a fixed-model prompt experiment, run the command below on an unconsumed snapshot. It adds one training-partition example associated with the reviewed category and intent. The prompt must improve whole-case outcomes and repair a reproduced target failure without losing earlier successes or subchecks.

```bash
python -m secondpass.study "$PROJECT" "$ISSUE" "$DATASET" --call-budget 24
```

Both commands print the experiment ID. The CLI sends only the synthetic request, configured prompt, and sandbox-generated tool receipts to `MODEL_BASE_URL/chat/completions`. The model supplies the reply. The shop executes all tool calls locally. Trace-derived URLs and model-generated tool calls have no dispatcher. Credentials belong in `MODEL_API_KEY`. The adapter accepts HTTPS or HTTP on loopback, disables redirects, bounds response size at 256 KiB, and uses a 30-second request timeout. The report retains the endpoint origin. Operating the service, model availability and actual provider charges are the operator's responsibility.

Each model receives the same six development cases. A passing development check locks the candidate and atomically reserves the six held-out cases once. `--repeats` accepts 1–5 trials per case, and the required call budget is 24 times that count. A failed development check stops after 12 times that count. Every call requests at most 128 output tokens with temperature 0. A provider may still produce variable output. A final interruption spends the reservation. The same snapshot cannot supply another final check. Changing models after inspecting these public fixtures requires new independent cases to measure generalization. The external-provider path accepts only the bundled, synthetic snapshot.

The operator's study process holds a lock beside the workspace database. The API checks for exited studies at startup and during hourly maintenance. It marks those studies interrupted and retains any final reservation. A live CLI process keeps its active status across an API restart. Use the same local workspace volume for the CLI and API, and stop studies started with an older release before upgrading.

The study checkpoints each attempted call before sending the request. An abrupt process termination can leave a running study with an unanswered attempt. The report and SQLite final reservation preserve the last known state. The CLI does not retry provider requests.

The experiment detail and patch live at `GET /api/experiments/{id}` and `GET /api/experiments/{id}/patch`. Metrics include per-case trial results, disagreements across repeats, paired regressions, Wilson intervals, observed latency, and available token counts. A case passes only if every trial passes. The challenger may tie the baseline if it meets its predeclared floor and preserves every previously satisfied check. A passing final check leaves the artifact pending human review. It does not establish production quality, model-directed tool selection, or structured-output reliability on other workloads.

Optional `--baseline-prices INPUT OUTPUT` and `--challenger-prices INPUT OUTPUT` use operator-supplied US dollars per million tokens. A prompt study uses baseline prices on both sides. Missing prices or usage leave the corresponding estimate unknown. Compare inference, serving infrastructure, fallback traffic, latency, and retraining costs before making an economic decision.

## Reproduce the checks

The core suite exercises real HTTP requests to a scripted loopback endpoint. It verifies request shape, scope, usage, budgets, interruptions, regression gates, and review transitions. These answers are scripted fixtures. There is no external-provider quality benchmark.

```bash
python -m pytest -q tests/test_specialization.py -k 'not optional_one_step'
```

With the optional training stack and pytest available, the following test grants a corrected synthetic refund trace training eligibility and exports it from the seeded SQLite project. It generates a tiny random Llama and word-level tokenizer locally, runs one real CPU optimization step, and checks that the saved LoRA weights changed and the manifest records the completed job. This verifies training mechanics on one synthetic example.

```bash
.venv-training/bin/python -m pip install -r requirements-dev.txt
OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false \
  .venv-training/bin/python -m pytest -q tests/test_specialization.py::test_optional_one_step_local_cpu_lora
```
