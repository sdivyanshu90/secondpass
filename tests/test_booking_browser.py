"""Run the room-booking demo through the same console, HTTP API and final gate as support."""

import json
import subprocess
import sys

from playwright.sync_api import expect, sync_playwright

from secondpass import __version__, booking
from secondpass.db import connection
from secondpass.evaluation import snapshot
from secondpass.workloads import ARTIFACT_PATHS


def test_booking_review_uses_compatible_snapshots_and_downloads_approved_patch(service):
    demo = subprocess.run(
        [
            sys.executable,
            "-m",
            "secondpass",
            "--db",
            str(service.path),
            "demo",
            "--workload",
            "booking",
            "--seed-only",
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    keys = json.loads(demo.stdout)
    headers = {"Authorization": "Bearer " + keys["review"]}
    client = service.client
    assert client.get("/openapi.json").json()["info"]["version"] == __version__
    assert client.get("/api/project", headers=headers).json()["workload"] == "booking"
    assert client.get("/api/project").json()["workload"] == "support"

    (seeded,) = client.get("/api/datasets", headers=headers).json()
    assert seeded["workload"] == "booking"
    # Both snapshots belong to this project; only the full one can train on a declined booking.
    subset = [
        case
        for case in booking.cases()
        if not (
            case["partition"] == "train" and case.get("label") == "failed_booking_claim"
        )
    ]
    with connection(service.path, write=True) as db:
        other_snapshot = snapshot(db, keys["project"], subset)
    assert {s["id"] for s in client.get("/api/datasets", headers=headers).json()} == {
        seeded["id"],
        other_snapshot,
    }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(service.url)
            page.get_by_label("Project review key").fill(keys["review"])
            page.get_by_role("button", name="Connect", exact=True).click()
            expect(page.locator(".heading p")).to_contain_text("booking workload")
            nav = page.get_by_role("navigation")
            nav.get_by_role("link", name="Failures").click()
            page.get_by_role("link", name="failed booking claim", exact=True).click()
            issue_url = page.url
            issue_id = issue_url.rsplit("/", 1)[1]
            issue = client.get("/api/issues/" + issue_id, headers=headers).json()
            assert issue["agent"] == "booking-fixture"
            assert issue["evaluation"]["workload"] == "booking"
            assert [s["id"] for s in issue["evaluation"]["snapshots"]] == [seeded["id"]]

            source = issue["findings"][0]["trace"]
            page.get_by_role("link", name=source, exact=True).click()
            expect(page.get_by_role("heading", name="Span waterfall")).to_be_visible()
            expect(
                page.locator(".span-name").filter(has_text="reserve_room")
            ).to_be_visible()
            page.go_back()
            page.get_by_role("button", name="Mark reviewed").click()
            choices = page.get_by_label("Dataset snapshot").locator("option")
            expect(choices).to_have_count(1)
            expect(choices).to_have_attribute("value", seeded["id"])
            expect(choices).to_contain_text("booking")
            page.get_by_text("Schedule recurring evaluation").click()
            expect(page.get_by_label("Scheduled snapshot")).to_have_value(seeded["id"])
            page.get_by_text("Schedule recurring evaluation").click()
            # A support snapshot ID copied from the other account cannot be replayed here.
            cross_project = client.post(
                "/api/experiments",
                headers=headers,
                json={"cluster": issue_id, "dataset": service.dataset},
            )
            assert cross_project.status_code in (400, 404)
            page.get_by_label("Execution budget", exact=True).fill("1000")
            page.get_by_role("button", name="Launch experiment").click()
            expect(page.get_by_text("locked", exact=True)).to_be_visible()
            expect(page.locator(".heading p")).to_contain_text("booking workload")
            page.get_by_role("button", name="Run final check").click()
            page.get_by_role("button", name="Confirm", exact=True).click()
            expect(page.get_by_text("pending", exact=True)).to_be_visible()
            page.get_by_role("button", name="Approve version").click()
            expect(page.get_by_text("approved", exact=True)).to_be_visible()
            with page.expect_download() as download:
                page.get_by_role("button", name="Download patch").click()
            patch = download.value.path().read_text()
            assert "+++ b/" + ARTIFACT_PATHS["booking"] in patch
            assert '+  "confirm_booking": true' in patch
            experiment_id = page.url.rsplit("/", 1)[1]
            saved = client.get(
                "/api/experiments/" + experiment_id, headers=headers
            ).json()
            report = saved["report"]
            assert saved["status"] == "approved" and report["workload"] == "booking"
            assert (
                report["final"]["passes_gate"] and report["final"]["regressions"] == 0
            )
            assert report["final"]["candidate_pass"] > report["final"]["baseline_pass"]
            assert client.get("/api/experiments/" + experiment_id).status_code == 404
            assert (
                client.get("/api/experiments", headers=headers).json()[0]["workload"]
                == "booking"
            )

            nav.get_by_role("link", name="Datasets").click()
            expect(page.get_by_role("columnheader", name="Workload")).to_be_visible()
            page.get_by_role("link", name=seeded["id"][:12]).click()
            expect(
                page.get_by_role("heading", name="Detector evaluation")
            ).to_be_visible()
            expect(page.get_by_text("booking workload", exact=False)).to_be_visible()
            expect(page.get_by_text("failed booking claim", exact=True)).to_be_visible()
            # A different snapshot ID cannot reopen the same held-out room and session identities.
            overlapping = [
                case
                for case in booking.cases()
                if not (
                    case["partition"] == "train"
                    and case.get("label") == "unrequested_booking"
                )
            ]
            with connection(service.path, write=True) as db:
                overlapping_id = snapshot(db, keys["project"], overlapping)
            metadata = {
                s["id"]: s for s in client.get("/api/datasets", headers=headers).json()
            }
            assert (
                metadata[seeded["id"]]["final_unavailable_reason"]
                == "Final partition already consumed"
            )
            assert "overlap" in metadata[overlapping_id]["final_unavailable_reason"]
            page.goto(issue_url)
            expect(page.get_by_role("button", name="Launch experiment")).to_have_count(
                0
            )
            expect(page.get_by_text("No booking snapshot", exact=False)).to_be_visible()
        finally:
            browser.close()
