"""Execute synthetic customer requests and send traces through the public HTTP SDK."""

import argparse
import json
import os
from pathlib import Path
from uuid import uuid4

from secondpass.providers import live_turn
from secondpass.sdk import Client
from secondpass.support import cases, run, score

parser = argparse.ArgumentParser()
parser.add_argument(
    "--live",
    action="store_true",
    help="Send one synthetic case to the configured model",
)
parser.add_argument(
    "--config", type=Path, default=Path(__file__).with_name("agent.json")
)
parser.add_argument(
    "--version",
    default="working-tree",
    help="Version to attach to the resulting traces",
)
args = parser.parse_args()
config = json.loads(args.config.read_text())
client = Client(
    os.getenv("SECONDPASS_URL", "http://127.0.0.1:8040"),
    os.environ["SECONDPASS_INGEST_KEY"],
)
rows = [r for r in cases() if r["partition"] == "train"]
for case in rows[:1] if args.live else rows:
    if args.live:
        t = live_turn(
            case,
            config,
            os.environ["MODEL_BASE_URL"],
            os.environ["MODEL_ID"],
            os.getenv("MODEL_API_KEY"),
        )
    else:
        t = run(case, config)
    t["id"] = uuid4().hex
    t["version"] = args.version
    t["outcome"] = {
        "source": "fictional-shop-oracle",
        "success": score(t, case)["passed"],
        "detail": "Exact reply, tool order and refund effect checks.",
    }
    print(client.send(t))
