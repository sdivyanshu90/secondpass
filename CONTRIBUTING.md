# Contributing to Second Pass

A focused change should give a reviewer an observable result they can reproduce. For a detector, include a labeled failure, a success and a case where the available evidence is insufficient. For a storage change, exercise the migration against a database created by the previous schema.

## Development environment

The runtime supports Python 3.11 or newer. Use Python 3.12 or newer for the pinned development tools, including Playwright's event library. The runtime lock was exercised on Linux with Python 3.14. The test environment adds the official OpenTelemetry exporter, HTTP client, pytest and Playwright. From a checkout, run the following commands in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt -e .
python -m pip check
python -m playwright install --with-deps chromium
python -m pytest -q -ra
```

The browser installer can require administrator access for system libraries on Linux. Once the dependencies and browser are installed, the core suite runs locally. It starts HTTP services on temporary loopback ports and creates temporary SQLite workspaces. For a focused run, pass a test file or test name to pytest. Record the complete suite result before handing off a change. The release guide describes wheel, container and archive checks. [Release guide](docs/release.md)

Four framework cases use a separate Python 3.14 environment with pinned LangGraph and OpenAI Agents SDK packages. Run these commands from the checkout while the core environment is active.

```sh
framework_env=$(mktemp -d)
python -m venv "$framework_env"
"$framework_env/bin/python" -m pip install -r examples/frameworks/requirements.txt
"$framework_env/bin/python" -m pip check
SECONDPASS_FRAMEWORK_PYTHON="$framework_env/bin/python" python -m pytest -q -ra tests/test_frameworks.py
```

## Changes and review

1. Read the architecture decisions. Use fictional or explicitly redistributable examples in tests and reports. [Decisions](docs/adr/)
2. Make the smallest change that addresses the behavior. Keep ingestion atomic and project scoped. Exercise the same detector, runner and score functions through the user-facing path. Record changes to public interfaces or storage in the relevant documentation.
3. Keep optimization examples separate from held-out evaluations. Preserve human control over approval, deployment and training eligibility. Test with the fictional shop or an isolated fixture when an operation has side effects.
4. Describe the user-visible change, environment, commands run, actual results and remaining limits in the pull request. Update the engineering status for release-relevant verification. Check that diffs, logs and attachments contain only data intended for public review.

Contributions are offered under the repository's Apache-2.0 license unless explicitly identified otherwise. Preserve applicable notices when adding dependencies or redistributing code. Follow the community conduct policy and use the private reporting instructions for security issues. [License](LICENSE) · [Notices](NOTICE) · [Code of conduct](CODE_OF_CONDUCT.md) · [Security](SECURITY.md)
