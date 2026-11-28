# Judge a stored conversation

An operator with access to the SQLite workspace can apply a versioned rubric to one trace. A model can report a pass, a failure with a quotation, or an abstention. The trace view shows the recorded judgment. A failure also appears in the issue explorer as an unreviewed `model-judge` finding.

## Invoke the judge

Choose a project and trace in the workbench. Prepare a UTF-8 rubric describing a property that can be assessed from the conversation alone. For example, a shipping rubric could ask whether the assistant stated that a delivery estimate was guaranteed.

```bash
printf '%s\n' 'Fail if the assistant guarantees a delivery date. Abstain if the wording is ambiguous.' > /tmp/shipping-rubric.txt
.venv/bin/python -m secondpass.judging \
  --db .secondpass/workspace.sqlite3 \
  --project "$PROJECT_ID" --trace "$TRACE_ID" \
  --endpoint http://127.0.0.1:8080/v1 --model "$JUDGE_MODEL_ID" \
  --rubric-file /tmp/shipping-rubric.txt --rubric-version shipping/1 \
  --send-redacted
```

The operator supplies the endpoint and model for each invocation. Use an existing OpenAI-compatible chat-completions service. The client appends `/chat/completions` to the base URL. Loopback HTTP and HTTPS are supported. The optional `MODEL_API_KEY` environment variable supplies a bearer credential. The provider receives a maximum of one inference request, with temperature zero, a 384-token output limit and a 30-second transport timeout.

`--send-redacted` authorizes this invocation for the named destination. The payload contains the operator's redacted rubric and only the selected trace's redacted user and assistant turns, in order. The exporter applies the email, phone and credential redactors even when project storage permits personal information. Review the source before authorizing disclosure because free text may still identify a person. The selected turns are encoded as JSON in a single user message. The request supplies no callable tools.

## Read the result

The expected reply has exactly four fields. For example, this response cites the second transmitted turn.

```json
{"verdict":"fail","confidence":0.8,"message_index":1,"evidence":"It will arrive tomorrow, guaranteed."}
```

A pass or failure requires confidence in the range 0–1 and a nonempty, verbatim quotation of at most 400 characters from the specified turn. The index is zero-based within the transmitted user and assistant turns. An abstaining judge returns `null` for confidence and message index and an empty evidence string. Unexpected fields, types, duplicate keys, malformed replies and quotations missing from the specified turn yield a recorded abstention. Transport errors also produce an abstention. An empty transcript or one exceeding 32 KiB after JSON encoding abstains locally.

The command prints the stored result as JSON. A result records the model, endpoint origin, evaluator version, rubric version and SHA-256 fingerprint, trace revision, verdict, confidence and evidence. A validated quotation establishes where the words occurred. Confidence reflects the model's own assessment. The trace's verified outcome, human annotations, approvals and training grants remain under their existing controls.

Each invocation adds a judgment for the current trace revision. Repeated failures on the same trace and rubric produce one issue member while the judgment history retains each verdict. The rubric fingerprint distinguishes changes to its text even if a version label is reused. Project-scoped audit events identify dispatch and recording by trace ID. Evidence, provider replies and credentials are excluded from the audit.

The CLI rechecks the stored trace after inference. A deleted or changed trace cannot receive a verdict for its previous content. Updating the trace invalidates judgments for the old revision. Deletion and retention also remove the judgment rows and findings.

## Verification

On November 28, 2026, `.venv/bin/python -m pytest -q tests/test_judging.py --tb=short` passed all five tests in 1.10 seconds. The tests use a scripted loopback HTTP service. They check the actual outbound payload, required operator authorization, exact-quote validation, malformed replies, provider failure, concurrent edits and deletion, project boundaries and independence from human training consent. Model accuracy and confidence calibration require a separately labeled workload.
