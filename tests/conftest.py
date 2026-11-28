import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from secondpass.cli import seed
from secondpass.db import connection, create_project, migrate


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "state.db"
    migrate(path)
    keys = create_project(path, "Parcel Support")
    other = create_project(path, "Other Project")
    with connection(path, write=True) as db:
        dataset = seed(db, keys["project"])
    return SimpleNamespace(path=path, keys=keys, other=other, dataset=dataset)


@pytest.fixture
def service(workspace):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "secondpass",
            "--db",
            str(workspace.path),
            "serve",
            "--port",
            str(port),
        ]
    )
    url = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=url, timeout=5, trust_env=False) as c:
            for _ in range(150):
                try:
                    if c.get("/healthz").status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                if proc.poll() is not None:
                    pytest.fail("Local service exited during startup")
                time.sleep(0.05)
            else:
                pytest.fail("Service did not start")
            c.headers["Authorization"] = "Bearer " + workspace.keys["review"]
            yield SimpleNamespace(**vars(workspace), url=url, client=c)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
