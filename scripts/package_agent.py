"""Build the AgentCore Runtime code zip: our code plus its dependencies, for Linux arm64.

Run from the repo root:  uv run python scripts/package_agent.py
It writes build/agent.zip and prints the S3 key to upload it to.

Why build for Linux arm64 on purpose: the Runtime runs on Graviton (arm64) Linux, not on this
laptop. Wheels with compiled code (pydantic-core, for example) must match that platform, so uv
is told the target platform instead of using the one it runs on.
"""

import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
BUILD_DIR = REPO_ROOT / "build"

# Must match the Runtime's Runtime property in template.yaml (PYTHON_3_12).
PYTHON_VERSION = "3.12"
PLATFORM = "aarch64-manylinux2014"

# Our code that goes in the zip. tools/ is the get_order Lambda: it does not belong here.
CODE = ["runtime_main.py", "agent", "common"]

MAX_ZIPPED_BYTES = 250 * 1024 * 1024  # AgentCore limit for a code zip

# A fixed timestamp makes the zip byte-for-byte repeatable: same inputs, same hash, same S3 key.
FIXED_DATE = (1980, 1, 1, 0, 0, 0)
FILE_MODE = 0o100644  # the Runtime needs 644 for files...
DIR_MODE = 0o040755  # ...and 755 for directories


class PackagingError(RuntimeError):
    """The zip can't be built as asked."""


def is_packaged(path: Path) -> bool:
    """Bytecode caches are rebuilt on the Runtime; shipping them only adds noise to the hash."""
    return "__pycache__" not in path.parts and path.suffix not in {".pyc", ".pyo"}


def collect(root: Path, names: list[str]) -> list[tuple[Path, str]]:
    """List (file on disk, path inside the zip) for each named file or folder under root."""
    entries = []
    for name in names:
        path = root / name
        if not path.exists():
            raise PackagingError(f"{path} does not exist")
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        entries += [(f, f.relative_to(root).as_posix()) for f in files if is_packaged(f)]
    return entries


def write_zip(entries: list[tuple[Path, str]], out: Path) -> str:
    """Write a repeatable zip with explicit permissions. Returns its sha256."""
    entries = sorted(entries, key=lambda entry: entry[1])
    dirs = sorted({parent for _, arc in entries for parent in _parents(arc)})
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for directory in dirs:
            info = zipfile.ZipInfo(directory + "/", date_time=FIXED_DATE)
            info.external_attr = DIR_MODE << 16
            zf.writestr(info, b"")
        for path, arc in entries:
            info = zipfile.ZipInfo(arc, date_time=FIXED_DATE)
            info.external_attr = FILE_MODE << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())
    size = out.stat().st_size
    if size > MAX_ZIPPED_BYTES:
        raise PackagingError(f"zip is {size} bytes, over the {MAX_ZIPPED_BYTES} byte limit")
    return hashlib.sha256(out.read_bytes()).hexdigest()


def _parents(arc: str) -> list[str]:
    parts = arc.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def s3_key(sha256: str) -> str:
    """Name the object by its content, so a code change is a new key and CloudFormation sees it."""
    return f"agent/{sha256[:16]}.zip"


def install_dependencies(target: Path) -> None:
    """Install the locked `agent` dependency group into target, as Linux arm64 wheels only."""
    uv = shutil.which("uv")
    if uv is None:
        raise PackagingError("uv is not on PATH")
    requirements = target.parent / "requirements-agent.txt"
    # The lock file is the source of truth: the zip gets exactly the versions the tests ran with.
    _run(
        [uv, "export", "--locked", "--only-group", "agent", "--no-hashes", "--no-emit-project"]
        + ["--output-file", str(requirements)]
    )
    _run(
        [uv, "pip", "install", "--target", str(target), "--requirement", str(requirements)]
        + ["--python-platform", PLATFORM, "--python-version", PYTHON_VERSION]
        # Never build from source here: a C extension compiled for x86_64 would crash on arm64.
        + ["--only-binary", ":all:"]
    )


def _run(command: list[str]) -> None:
    result = subprocess.run(command, cwd=REPO_ROOT, check=False)  # noqa: S603 - fixed argv, no shell
    if result.returncode != 0:
        raise PackagingError(f"command failed ({result.returncode}): {' '.join(command[:3])} ...")


def main() -> int:
    deps_dir = BUILD_DIR / "agent-deps"
    shutil.rmtree(deps_dir, ignore_errors=True)
    install_dependencies(deps_dir)
    entries = collect(deps_dir, sorted(p.name for p in deps_dir.iterdir()))
    entries += collect(SRC_DIR, CODE)
    out = BUILD_DIR / "agent.zip"
    sha256 = write_zip(entries, out)
    print(f"built {out.relative_to(REPO_ROOT)} ({out.stat().st_size // 1024} KiB)")
    print(f"s3 key: {s3_key(sha256)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PackagingError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
