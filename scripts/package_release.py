"""Build the complete source release and its SHA-256 checksum."""

import argparse
import ast
import gzip
import hashlib
import io
import re
import tarfile
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RELEASE_FILES = (
    ".dockerignore",
    ".env.example",
    ".github/workflows/ci.yml",
    ".gitignore",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "Dockerfile",
    "LICENSE",
    "NOTICE",
    "README.md",
    "SECURITY.md",
    "docker-compose.yml",
    "pyproject.toml",
    "requirements-dev.txt",
    "requirements.lock",
    "scripts/package_release.py",
    "scripts/matched_participant.py",
    "benchmarks/matched/refunds.py",
    "benchmarks/matched/booking.py",
    "secondpass/fixtures/baseline.json",
    "secondpass/fixtures/booking-baseline.json",
    "secondpass/fixtures/booking-cases.json",
    "secondpass/fixtures/cases.json",
)
SOURCE_PATTERNS = (
    "docs/*.md",
    "docs/*/*.md",
    "docs/console.png",
    "examples/*.py",
    "examples/*/*.py",
    "examples/*/README.md",
    "examples/*/requirements*.txt",
    "examples/*/*-requirements.txt",
    "examples/*/agent.json",
    "scripts/benchmark_*.py",
    "secondpass/*.py",
    "secondpass/migrations/[0-9]*.sql",
    "secondpass/static/*.css",
    "secondpass/static/*.html",
    "secondpass/static/*.js",
    "tests/conftest.py",
    "tests/test_*.py",
    "tests/*/test_*.py",
)


def release_files():
    paths = {ROOT / filename for filename in RELEASE_FILES}
    for pattern in SOURCE_PATTERNS:
        for path in ROOT.glob(pattern):
            if all(not part.startswith(".") for part in path.relative_to(ROOT).parts):
                paths.add(path)
    for path in sorted(paths):
        relative = path.relative_to(ROOT)
        if any(
            (ROOT / parent).is_symlink() for parent in (relative, *relative.parents)
        ):
            raise ValueError(f"Release inputs must be regular files: {relative}")
        if not path.is_file() or any(
            ord(c) < 32 or c == "\\" for c in relative.as_posix()
        ):
            raise ValueError(f"Invalid or missing release input: {relative}")
        yield relative.as_posix(), path.read_bytes()


def add_bytes(archive, name, data):
    member = tarfile.TarInfo(name)
    member.mode = 0o644
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


def build(output_dir):
    inputs = dict(release_files())
    assignments = [
        statement.value
        for statement in ast.parse(inputs["secondpass/__init__.py"]).body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in statement.targets
        )
    ]
    version = None
    if len(assignments) == 1 and isinstance(assignments[0], ast.Constant):
        version = assignments[0].value
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9][\w.!+-]*", version, re.ASCII
    ):
        raise ValueError("Expected a literal package version for the release filename")
    prefix = f"secondpass-{version}"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        bundle = Path(temporary) / f"{prefix}-source.tar.gz"
        checksums = []
        with bundle.open("wb") as target:
            with gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as gz:
                with tarfile.open(mode="w|", fileobj=gz) as archive:
                    for name, data in inputs.items():
                        add_bytes(archive, f"{prefix}/{name}", data)
                        checksums.append(
                            f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                        )
                    add_bytes(
                        archive,
                        f"{prefix}/MANIFEST.sha256",
                        "".join(checksums).encode(),
                    )
        with bundle.open("rb") as source:
            checksum = hashlib.file_digest(source, "sha256").hexdigest()
        sidecar = bundle.with_name(bundle.name + ".sha256")
        sidecar.write_text(f"{checksum}  {bundle.name}\n", encoding="ascii")
        bundle.replace(output_dir / bundle.name)
        sidecar.replace(output_dir / sidecar.name)
    return output_dir / bundle.name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()
    try:
        print(build(args.output_dir))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Release build failed: {exc}\n")
