"""Build an AgentCore Runtime code zip: our code plus its dependencies, for Linux arm64.

Run from the repo root:
    uv run python scripts/package_agent.py                  # Strands agent -> build/agent.zip
    uv run python scripts/package_agent.py --agent scratch  # hand-built -> build/scratch.zip
It prints the S3 key to upload the zip to.

Why build for Linux arm64 on purpose: the Runtime runs on Graviton (arm64) Linux, not on this
laptop. Wheels with compiled code (pydantic-core, for example) must match that platform, so uv
is told the target platform instead of using the one it runs on.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
BUILD_DIR = REPO_ROOT / "build"

# Must match the Runtime's Runtime property in template.yaml (PYTHON_3_12).
PYTHON_VERSION = "3.12"
PLATFORM = "aarch64-manylinux2014"

# Our code that goes in the zip. tools/ is the get_order Lambda: it does not belong here.
CODE = ["runtime_main.py", "strands_agent", "common"]
# One zip for two Runtimes: the hand-built loop and the LangGraph one share everything but the loop.
SCRATCH_CODE = ["scratch_runtime_main.py", "scratch_agent", "langgraph_agent", "common"]


@dataclass(frozen=True)
class AgentPackage:
    group: str  # the dependency group in pyproject.toml whose locked versions go in the zip
    code: list[str]  # our files and packages under src/
    name: str  # the zip's name and its S3 key prefix (the template's AllowedPattern checks it)
    # Git dependencies have no wheel on PyPI, so they come as source. Pure-Python only: built
    # here into a platform-independent wheel, installed without their dependencies (those are
    # already in the locked list, installed as arm64 wheels).
    from_source: tuple[str, ...] = ()
    # Locked, but left out of the zip, because our code never imports them.
    left_out: tuple[str, ...] = ()


PACKAGES = {
    "support": AgentPackage("agent", CODE, "agent"),
    "scratch": AgentPackage(
        "scratch",
        SCRATCH_CODE,
        "scratch",
        from_source=("agent-from-scratch",),
        # langchain-aws needs it only for embeddings. It has no wheel for PLATFORM, the one AWS
        # documents, so with it the zip can't be built.
        left_out=("numpy",),
    ),
}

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


def s3_key(sha256: str, prefix: str = "agent") -> str:
    """Name the object by its content, so a code change is a new key and CloudFormation sees it."""
    return f"{prefix}/{sha256[:16]}.zip"


def split_requirements(
    lines: list[str], from_source: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """Exported requirement lines -> (wheels only, built from source). Comments are dropped."""
    wheels, source = [], []
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        name = text.split("@")[0].split("==")[0].split(";")[0].strip().lower()
        (source if name in from_source else wheels).append(text)
    missing = set(from_source) - {r.split("@")[0].strip().lower() for r in source}
    if missing:
        raise PackagingError(f"not in the locked requirements: {', '.join(sorted(missing))}")
    return wheels, source


def install_dependencies(target: Path, package: AgentPackage = PACKAGES["support"]) -> None:
    """Install the package's locked dependency group into target, for Linux arm64."""
    uv = shutil.which("uv")
    if uv is None:
        raise PackagingError("uv is not on PATH")
    exported = target.parent / f"requirements-{package.name}.txt"
    # The lock file is the source of truth: the zip gets exactly the versions the tests ran with.
    _run(
        [uv, "export", "--locked", "--only-group", package.group, "--no-hashes"]
        + ["--no-emit-project", "--output-file", str(exported)]
        + [arg for name in package.left_out for arg in ("--no-emit-package", name)]
    )
    wheels, source = split_requirements(exported.read_text().splitlines(), package.from_source)
    platform = ["--python-platform", PLATFORM, "--python-version", PYTHON_VERSION]
    wheel_file = target.parent / f"requirements-{package.name}-wheels.txt"
    wheel_file.write_text("\n".join(wheels) + "\n")
    _run(
        [uv, "pip", "install", "--target", str(target), "--requirement", str(wheel_file)]
        + platform
        # Never build from source here: a C extension compiled for x86_64 would crash on arm64.
        + ["--only-binary", ":all:"]
        # The list is complete, so nothing may be added to it: without this, uv brings back what
        # was left out, in a version nobody locked.
        + ["--no-deps"]
    )
    for requirement in source:
        # Pure Python, so the wheel built here runs anywhere. --no-deps: they're already in.
        _run([uv, "pip", "install", "--target", str(target), "--no-deps", requirement] + platform)


def _run(command: list[str]) -> None:
    result = subprocess.run(command, cwd=REPO_ROOT, check=False)  # noqa: S603 - fixed argv, no shell
    if result.returncode != 0:
        raise PackagingError(f"command failed ({result.returncode}): {' '.join(command[:3])} ...")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="package_agent")
    parser.add_argument("--agent", choices=sorted(PACKAGES), default="support")
    package = PACKAGES[parser.parse_args(argv).agent]

    deps_dir = BUILD_DIR / f"{package.name}-deps"
    shutil.rmtree(deps_dir, ignore_errors=True)
    install_dependencies(deps_dir, package)
    entries = collect(deps_dir, sorted(p.name for p in deps_dir.iterdir()))
    entries += collect(SRC_DIR, package.code)
    out = BUILD_DIR / f"{package.name}.zip"
    sha256 = write_zip(entries, out)
    print(f"built {out.relative_to(REPO_ROOT)} ({out.stat().st_size // 1024} KiB)")
    print(f"s3 key: {s3_key(sha256, package.name)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PackagingError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
