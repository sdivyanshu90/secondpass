"""Exercise the console through Chromium, the local HTTP service and a separate project database."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from playwright.sync_api import expect, sync_playwright

from secondpass.judging import judge_trace
from secondpass.study import run_study


@pytest.fixture
def page(service):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            page.goto(service.url)
            page.get_by_label("Project review key").fill(service.keys["review"])
            page.get_by_role("button", name="Connect", exact=True).click()
            expect(
                page.get_by_role("heading", name="Overview", exact=True)
            ).to_be_visible()
            yield page
            assert not errors
        finally:
            browser.close()


def navigate(page, name):
    page.get_by_role("navigation").get_by_role("link", name=name, exact=True).click()
    expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()


def test_review_workflow_and_export(page):
    expect(page.get_by_role("heading", name="Execution modes")).to_be_visible()
    expect(page.get_by_text("simulated", exact=True)).to_be_visible()
    page.get_by_role("link", name="failed refund claim", exact=True).click()
    page.get_by_role("link", name="case-101-run1", exact=True).click()
    expect(page.get_by_role("heading", name="Span waterfall")).to_be_visible()
    page.locator(".span-summary").filter(has_text="issue_refund").click()
    expect(page.get_by_label("Reviewed target")).to_have_value("")
    page.get_by_label("Reviewed target").fill("The refund could not be issued.")
    page.get_by_label("Data-use license").fill("Apache-2.0")
    page.get_by_label("I reviewed this target").check()
    page.get_by_role("button", name="Approve example").click()
    with page.expect_download() as download:
        page.get_by_role("button", name="Export approved examples").click()
    record = json.loads(download.value.path().read_text())
    assert record["source_trace"] == "case-101-run1"
    assert record["messages"][-1]["content"] == "The refund could not be issued."

    page.get_by_role("link", name="case-101-run1").click()
    expect(page.get_by_label("Reviewed target")).to_have_value(
        record["messages"][-1]["content"]
    )
    page.get_by_role("button", name="Withdraw training approval").click()
    page.get_by_role("button", name="Confirm", exact=True).click()
    expect(page.get_by_text("Training approval withdrawn.")).to_be_visible()
    navigate(page, "Training")
    expect(page.get_by_role("button", name="Export approved examples")).to_have_count(0)

    navigate(page, "Failures")
    expect(page.get_by_role("columnheader", name="Tool", exact=True)).to_be_visible()
    page.get_by_role("link", name="failed refund claim", exact=True).click()
    page.get_by_role("button", name="Mark reviewed").click()
    page.get_by_role("button", name="Launch experiment").click()
    page.get_by_role("button", name="Run final check").click()
    page.get_by_role("button", name="Confirm", exact=True).click()
    expect(page.get_by_text("pending", exact=True)).to_be_visible()
    page.get_by_role("button", name="Approve version").click()
    expect(page.get_by_text("approved", exact=True)).to_be_visible()
    with page.expect_download() as patch:
        page.get_by_role("button", name="Download patch").click()
    assert '+  "confirm_refund": true' in patch.value.path().read_text()
    for name in [
        "Conversations",
        "Traces",
        "Evaluations",
        "Improvements",
        "Datasets",
        "Models",
        "Settings",
    ]:
        navigate(page, name)
    theme = page.locator("html").get_attribute("data-theme")
    page.get_by_role("button", name="Switch theme").click()
    expect(page.locator("html")).not_to_have_attribute("data-theme", theme)
    page.get_by_role("button", name="Disconnect").click()
    expect(page.get_by_role("heading", name="Connect to a project")).to_be_visible()


def test_mobile_workspace_menu_reaches_every_section(page):
    page.set_viewport_size({"width": 390, "height": 844})
    menu = page.get_by_role("button", name="Menu", exact=True)
    nav = page.get_by_role("navigation", name="Workspace")
    expect(nav).to_be_hidden()
    menu.press("Enter")
    expect(menu).to_have_attribute("aria-expanded", "true")
    expect(nav.get_by_role("link")).to_have_count(10)
    nav.get_by_role("link", name="Settings", exact=True).click()
    expect(page.get_by_role("heading", name="Settings", exact=True)).to_be_focused()
    expect(menu).to_have_attribute("aria-expanded", "false")
    expect(nav).to_be_hidden()
    assert page.evaluate(
        "document.documentElement.scrollWidth === document.documentElement.clientWidth"
    )


def test_hierarchical_waterfall_geometry_and_annotation(page, service):
    literal = "<em>Review this receipt</em>"
    trace = {
        "id": "parallel-calls",
        "session": "parallel-session",
        "agent": "test-agent",
        "duration_ms": 100,
        "messages": [
            {"role": "user", "content": literal},
            {"role": "assistant", "content": "Acknowledged"},
        ],
        "spans": [
            {
                "id": "later",
                "parent": "root",
                "name": "second tool",
                "offset_ms": 20,
                "duration_ms": 30,
            },
            {
                "id": "nested",
                "parent": "later",
                "name": "receipt",
                "offset_ms": 25,
                "duration_ms": 2,
            },
            {
                "id": "early",
                "parent": "root",
                "name": "first tool",
                "offset_ms": 10,
                "duration_ms": 20,
            },
            {"id": "root", "name": "support turn", "offset_ms": 0, "duration_ms": 100},
        ],
    }
    service.client.post("/api/traces", json={"traces": [trace]}).raise_for_status()
    navigate(page, "Traces")
    page.get_by_label("Search", exact=True).fill("parallel-calls")
    page.get_by_role("button", name="Filter").click()
    page.get_by_role("link", name="parallel-calls").click()
    expect(page.get_by_text(literal, exact=True)).to_be_visible()
    expect(page.locator(".chat em")).to_have_count(0)
    expect(page.locator(".span-name")).to_have_text(
        ["support turn", "first tool", "second tool", "receipt"]
    )
    child = page.locator("#span-later")
    bar = child.locator(".span-bar").bounding_box()
    track = child.locator(".span-track").bounding_box()
    assert (bar["x"] - track["x"]) / track["width"] == pytest.approx(0.2, abs=0.01)
    assert bar["width"] / track["width"] == pytest.approx(0.3, abs=0.01)
    expect(child.locator("..").locator(":scope > ul #span-nested")).to_have_count(1)

    page.get_by_text("Add human annotation").click()
    page.get_by_label("Failure category").select_option("domain_failure")
    page.get_by_label("Related span").select_option("nested")
    page.get_by_label("Observed evidence").fill(
        "The reviewer could not reconcile the receipt."
    )
    page.get_by_label("Reviewer name").fill("Sam")
    page.get_by_role("button", name="Save annotation").click()
    expect(page.get_by_text("Annotation saved.")).to_be_visible()
    page.get_by_text("human-annotation", exact=True).click()
    expect(page.get_by_text("reviewer/Sam", exact=True)).to_be_visible()
    page.get_by_role("button", name="nested", exact=True).click()
    expect(page.locator("#span-nested")).to_have_attribute("open", "")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def test_inferred_judgments_link_quoted_turn_and_preserve_reviewed_target(
    page, service, monkeypatch
):
    answer = "The support case is closed."
    trace = {
        "id": "judged-case",
        "session": "review-session",
        "agent": "support",
        "messages": [
            {"role": "system", "content": "Support instructions."},
            {"role": "user", "content": "Please confirm the support case status."},
            {"role": "tool", "content": "Closed."},
            {"role": "assistant", "content": answer},
        ],
        "outcome": {"source": "ticket-system", "success": True},
    }
    service.client.post("/api/traces", json={"traces": [trace]}).raise_for_status()
    decisions = [
        {
            "verdict": "fail",
            "confidence": 0.75,
            "message_index": 1,
            "evidence": "support case is closed",
        },
        {
            "verdict": "abstain",
            "confidence": None,
            "message_index": None,
            "evidence": "",
        },
    ]
    replies = iter(json.dumps(decision) for decision in decisions)
    monkeypatch.setattr("secondpass.judging.complete", lambda *a, **kw: next(replies))
    for decision in decisions:
        stored = judge_trace(
            service.path,
            service.keys["project"],
            trace["id"],
            endpoint="http://127.0.0.1:12345/v1",
            model="scripted-judge",
            rubric="Check whether the transcript cites the case receipt.",
            rubric_version="receipt-v1",
            send_redacted=True,
        )
        assert stored["verdict"] == decision["verdict"]

    navigate(page, "Traces")
    page.get_by_role("link", name=trace["id"]).click()
    expect(page.get_by_role("heading", name="Inferred model judgments")).to_be_visible()
    failed = page.get_by_role("row").filter(has=page.get_by_text("Fail", exact=True))
    expect(failed).to_contain_text("scripted-judge")
    expect(failed).to_contain_text("receipt-v1")
    expect(failed).to_contain_text("75%")
    expect(failed).to_contain_text("support case is closed")
    failed.get_by_role("button", name="Message 4").click()
    expect(page.locator("#message-3")).to_be_focused()
    abstained = page.get_by_role("row").filter(
        has=page.get_by_text("Abstained", exact=True)
    )
    expect(abstained).to_contain_text("judge abstained")
    expect(page.get_by_text("Success", exact=True)).to_be_visible()
    expect(page.get_by_label("Reviewed target")).to_have_value(answer)
    expect(page.get_by_label("I reviewed this target")).not_to_be_checked()


def test_schedule_crud_and_issue_membership(page, service):
    page.get_by_role("link", name="failed refund claim", exact=True).click()
    page.get_by_role("button", name="Mark reviewed").click()
    original_url = page.url
    page.get_by_text("Schedule recurring evaluation").click()
    page.get_by_label("Repeat every (minutes)").fill("5")
    page.get_by_role("button", name="Create schedule").click()
    expect(page.get_by_text("5 min", exact=True)).to_be_visible()
    expect(page.get_by_text("Awaiting first run")).to_be_visible()
    page.get_by_text("Manage schedule").click()
    page.get_by_label("Interval (seconds)").fill("120")
    page.get_by_role("button", name="Save interval").click()
    expect(page.get_by_text("2 min", exact=True)).to_be_visible()
    page.get_by_text("Manage schedule").click()
    page.get_by_role("button", name="Cancel schedule").click()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_text("2 min", exact=True)).to_be_visible()
    page.get_by_role("button", name="Cancel schedule").click()
    page.get_by_role("button", name="Confirm", exact=True).click()
    expect(page.get_by_text("No recurring evaluations are scheduled.")).to_be_visible()
    assert service.client.get("/api/schedules").json() == []

    navigate(page, "Failures")
    page.get_by_role("link", name="failed refund claim", exact=True).click()
    page.get_by_text("Split issue", exact=True).click()
    page.get_by_role("checkbox", name="case-101-run1").check()
    page.get_by_label("Reason for splitting").fill("Review this refund separately.")
    page.get_by_role("button", name="Split selected traces").click()
    page.get_by_role("button", name="Confirm", exact=True).click()
    expect(page).not_to_have_url(original_url)
    expect(page.get_by_role("link", name="case-101-run2", exact=True)).to_have_count(0)
    split_url = page.url
    page.get_by_text("Merge with another issue", exact=True).click()
    page.get_by_label("Destination issue").select_option(original_url.rsplit("/", 1)[1])
    page.get_by_label("Reason for merging").fill(
        "The receipts have the same failure cause."
    )
    page.get_by_role("button", name="Merge issues").click()
    page.get_by_role("button", name="Confirm", exact=True).click()
    expect(page).to_have_url(original_url)
    expect(page.get_by_role("link", name="case-101-run2", exact=True)).to_be_visible()
    page.goto(split_url)
    expect(page.get_by_role("link", name="destination issue")).to_be_visible()
    expect(page.get_by_role("button", name="Mark reviewed")).to_have_count(0)


def test_registry_and_detector_snapshot(page, service):
    navigate(page, "Models")
    page.get_by_text("Add model to registry").click()
    page.get_by_label("Model ID", exact=True).fill("desk-model")
    page.get_by_label("Model provenance").fill("Operator-owned local weights")
    page.get_by_label("Model license").fill("Apache-2.0")
    page.get_by_label("Artifact reference").fill("models/desk")
    page.get_by_label("Training dataset (optional)").fill("operator-approved")
    page.get_by_label("Parameter count (optional)").fill("30000")
    page.get_by_role("button", name="Register model").click()
    expect(page.get_by_text("Model registered.")).to_be_visible()
    page.get_by_text("Model details", exact=True).click()
    expect(page.get_by_text("models/desk", exact=True)).to_be_visible()
    expect(page.get_by_text("30,000", exact=True)).to_be_visible()
    navigate(page, "Datasets")
    page.get_by_role("link", name=service.dataset[:12]).click()
    expect(page.get_by_role("heading", name="Detector evaluation")).to_be_visible()
    expect(page.get_by_text("Recall on scored cases")).to_be_visible()
    expect(page.get_by_text("train + dev partitions", exact=False)).to_be_visible()


def test_operator_study_pending_interrupted_and_failed_states(
    page, service, monkeypatch
):
    """Block the provider boundary while inspecting a real study, then exercise its failure gates."""
    issue = next(
        r
        for r in service.client.get("/api/issues").json()
        if r["category"] == "failed_refund_claim"
    )
    service.client.post(
        "/api/issues/" + issue["id"], json={"status": "reviewed"}
    ).raise_for_status()
    args = (
        service.path,
        service.keys["project"],
        issue["id"],
        service.dataset,
        "scripted-browser-test",
        "http://127.0.0.1:12345/v1",
        None,
        100,
    )
    started, release = Event(), Event()

    def interrupted_completion(*args, **kwargs):
        started.set()
        if not release.wait(timeout=15):
            raise AssertionError("Timed out waiting for the browser")
        raise ValueError("Scripted provider interruption")

    monkeypatch.setattr("secondpass.providers._completion", interrupted_completion)
    with ThreadPoolExecutor(max_workers=1) as pool:
        study = pool.submit(run_study, *args)
        try:
            assert started.wait(timeout=5)
            navigate(page, "Evaluations")
            record = service.client.get("/api/experiments").json()[0]
            page.get_by_role("link", name=record["id"][:12]).click()
            expect(
                page.get_by_text("The development study is running.", exact=False)
            ).to_be_visible()
            expect(page.get_by_role("button", name="Approve version")).to_have_count(0)
        finally:
            release.set()
        with pytest.raises(ValueError, match="Scripted provider interruption"):
            study.result(timeout=5)
    page.get_by_role("button", name="Refresh results").click()
    expect(page.get_by_text("interrupted", exact=True)).to_be_visible()
    expect(page.get_by_text("ValueError", exact=True)).to_be_visible()

    monkeypatch.setattr(
        "secondpass.providers._completion", lambda *args, **kwargs: ("Unresolved", {})
    )
    failed = run_study(*args)
    navigate(page, "Evaluations")
    page.get_by_role("link", name=failed[:12]).click()
    expect(
        page.get_by_text("The development gate failed.", exact=False)
    ).to_be_visible()
    expect(
        page.get_by_role("heading", name="Development gate findings")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Approve version")).to_have_count(0)
