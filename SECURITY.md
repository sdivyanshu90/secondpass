# Security and privacy

## Deployment and credentials

Second Pass is a single-host workbench for a trusted host operator. The CLI and Compose port binding default to loopback. If other machines need access, terminate TLS at a trusted reverse proxy, restrict the service port and protect the workspace volume and backups. The database, its write-ahead log and exported files contain readable application data. The host operator controls disk encryption, filesystem permissions and backup retention. Anyone with write access to the workspace database can administer every project and change the local audit history. Compliance evidence requires an independently controlled audit destination.

Each project issues a high-entropy ingestion key and a separate owner review key. The workspace stores SHA-256 digests. Ingestion keys can submit native traces and OTLP spans. The original owner review key retains full project access, including configuration, ingestion, erasure and model registration. Issue individual reviewer keys for people who review findings, run evaluations, approve candidates or manage training grants. Individual keys identify a reviewer in the project and cannot change project settings, ingest or erase traces, or register models. They can read project telemetry and export approved training data. The server derives the annotation author and audit actor from the individual key. The owner key still represents its holders collectively. The console keeps its active credential in page memory.

Rotate a key from the workspace host with `secondpass rotate-key PROJECT_ID ingest` or `secondpass rotate-key PROJECT_ID review`. Rotation invalidates previous keys in that scope. Capture the replacement from the private terminal where the command ran. Treat the output from `init`, `demo` and `demo --seed-only` as secret too.

```sh
secondpass issue-reviewer PROJECT_ID "Reviewer name"
secondpass reviewers PROJECT_ID
secondpass revoke-reviewer PROJECT_ID REVIEWER_ID
```

The issue command prints the credential once. Listing shows IDs, names and revocation timestamps. Revocation preserves historical attribution and invalidates that individual key. The CLI on the workspace host manages reviewer keys.

Each authenticated API write rechecks the presented credential after acquiring the SQLite write lock. Rotation or revocation that commits first cancels the pending write. New named annotations retain their stable reviewer ID alongside the display name. Trace detail returns the 25 most recent annotations, including separate entries when people share a display name. Historical annotations and owner-supplied author labels have no verified individual ID.

## Collection and redaction

Choose the content to record at the agent boundary. Prefer opaque trace, user, session and conversation identifiers. Record observable actions, tool receipts, final replies and independent outcome signals. Keep private reasoning, documents outside the scope of the task and unused request headers out of the payload.

The native schema allowlists telemetry fields. Within those fields, message text and structured tool inputs and outputs can still contain sensitive material. The server recursively masks recognized credential fields, common credential strings, private-key blocks, URLs with embedded credentials, sensitive name/value pairs and named private-reasoning fields before storing a trace or deriving detector evidence. Project PII masking defaults on and recognizes email and phone patterns. Sensitive identifiers become deterministic pseudonyms to preserve parent and session links. These patterns can miss account numbers, private names, custom secrets, encoded text and domain-specific identifiers. Pseudonyms can still be correlated. Changing the PII setting affects future ingests. Existing records and copies retain the settings used when they were written.

The OTLP/HTTP receiver accepts uncompressed JSON and binary protobuf. It stages only mapped attributes and uses redacted values when reconciling spans from different requests. Mapped OpenInference tool objects can arrive as JSON strings. Opaque byte attributes, unrecognized attributes, span events and links are discarded. The service authenticates protected API and OTLP requests before it reads the body, then enforces the 512 KiB cap. Native requests allow 64 traces, each with up to 256 spans. OTLP admits up to 256 spans per request and per assembled trace, with a 512 KiB aggregate limit on normalized span bodies. A conflicting ID or malformed retained field rolls back the batch. The service uses an in-process per-peer request limit. Proxy placement affects which peers share that limit. [OTLP wire conventions](https://opentelemetry.io/docs/specs/otlp/)

## Retention and erasure

Trace retention defaults to 30 days, measured from receipt. The service prunes expired records at startup, hourly and after a project settings update. A host operator can run `secondpass prune` between those checks. A project reviewer can delete one trace through the console or `DELETE /api/traces/{id}`.

Both paths remove the trace, staged OTLP spans, findings, annotations, model judgments and training grant within one project transaction. Copied findings for the erased trace are removed from experiment reports, and trace-specific audit subjects are cleared. Cluster IDs used by reviews, schedules or experiments can survive after their last finding is removed. Their empty cluster descriptors are cleared. An experiment's independently supplied fixture cases, candidate, diff and measurements have their own lifecycle. Imported datasets and artifacts may separately contain text the operator supplied.

A host operator can delete all project records, including immutable snapshots, artifacts, experiments and credentials, with `secondpass delete-project PROJECT_ID --confirm PROJECT_ID`. Stop operator-run jobs for that project first. Application deletion is logical erasure. Handle database backups, filesystem snapshots, previously downloaded JSONL or patches, trained adapters, provider logs and repository copies at their respective storage locations.

## Training decisions

Training eligibility starts with an explicit reviewer decision. The reviewer must inspect the target, explicitly authorize training and supply its data license or use authorization. An unchanged assistant answer requires a successful reported outcome, no stored human or deterministic failure finding and no negative feedback. A failed or unverified trace needs a distinct reviewed correction. Inferred model judgments remain visible during review. Their verdicts alone cannot grant or revoke training eligibility. The reviewer is responsible for the validity of the outcome source, correction and permission.

Consent and export both check every user turn and the trace, session and conversation identifiers against protected development and test cases in the project's stored dataset snapshots. Matching case IDs, groups or normalized input text, including PII-masked text, exclude the example. For each reference agent or integration using its named tools, the check also covers protected order or room identifiers anywhere in stored trace text and in the reviewed target. It normalizes case and Unicode width when matching those identifiers. New snapshots check existing grants for the same overlaps. Input matching is lexical. Related requests with different wording can require human review. Exports redact message content and identifying provenance even if project PII masking is off. Duplicate prompt contexts with conflicting approved targets are withheld until the grants are reconciled. The local trainer uses earlier messages as context and supervises the final approved target. Apply the same completion-only loss mask if you import the messages into another trainer.

Changing an assembled trace or adding a human annotation invalidates its existing grant. A reviewer can remove a grant without deleting the trace using `DELETE /api/traces/{id}/training`. Revocation affects future exports. The trace ID and data-license fields in a downloaded JSONL file are provenance labels. Anyone able to modify the file can change them.

## External execution

The local demo, failure detectors, fixture runner and regression gates operate offline. The fixture runner uses a fresh fictional shop for each case. Historical tool addresses and commands have no execution path in that runner. The console displays telemetry as text. Store and review imported prompts, traces, documents and any model-produced verdicts as untrusted data.

A separately invoked live-model study sends the selected prompt, bundled synthetic support request and fictional tool receipts to the configured chat-completions endpoint. The separate `python -m secondpass.judging` command requires a selected project, trace, endpoint, model, versioned rubric and `--send-redacted`. It sends the configured rubric and the selected trace's user and assistant messages with PII masking enabled even for projects storing unmasked PII. The provider receives this text and determines its own retention. The provider credential travels in the authorization header. Choose the endpoint, permitted data and budget before running either path.

The optional GitHub command sends the approved configuration change, repository identifiers and review metadata to the explicitly selected repository. Keep the repository-scoped token with the operator process. A draft PR, downloaded patch and approved local artifact each require a separate operator or repository decision to deploy.

## Reporting

Report security concerns privately to the operator responsible for the affected deployment or through the repository's private vulnerability reporting channel when available. Include the release or commit, affected interface and a redacted account of the behavior. Keep credentials, production transcripts, database files and customer identifiers out of public issues.
