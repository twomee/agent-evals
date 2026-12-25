import re
import stat
import zipfile
from pathlib import Path

import pytest

import package_agent
from package_agent import PackagingError, collect, s3_key, write_zip


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "agent" / "__pycache__").mkdir(parents=True)
    (tmp_path / "agent" / "__init__.py").write_text("")
    (tmp_path / "agent" / "main.py").write_text("print('hi')\n")
    (tmp_path / "agent" / "__pycache__" / "main.cpython-312.pyc").write_bytes(b"\0")
    (tmp_path / "runtime_main.py").write_text("import agent\n")
    return tmp_path


class TestCollect:
    def test_lists_files_with_zip_paths_and_skips_bytecode(self, tree):
        arcs = [arc for _, arc in collect(tree, ["runtime_main.py", "agent"])]

        assert arcs == ["runtime_main.py", "agent/__init__.py", "agent/main.py"]

    def test_missing_path_fails_loudly(self, tree):
        with pytest.raises(PackagingError, match="tools"):
            collect(tree, ["tools"])


class TestWriteZip:
    def test_entry_point_is_at_the_root_with_runtime_permissions(self, tree, tmp_path):
        out = tmp_path / "out" / "agent.zip"

        write_zip(collect(tree, ["runtime_main.py", "agent"]), out)

        with zipfile.ZipFile(out) as zf:
            infos = {info.filename: info for info in zf.infolist()}
        assert "runtime_main.py" in infos
        assert stat.S_IMODE(infos["agent/main.py"].external_attr >> 16) == 0o644
        assert stat.S_IMODE(infos["agent/"].external_attr >> 16) == 0o755

    def test_same_inputs_give_the_same_hash(self, tree, tmp_path):
        entries = collect(tree, ["runtime_main.py", "agent"])

        first = write_zip(entries, tmp_path / "a.zip")
        (tree / "agent" / "main.py").touch()  # a new mtime alone must not change the zip
        second = write_zip(list(reversed(entries)), tmp_path / "b.zip")

        assert first == second

    def test_changed_code_gives_a_new_hash(self, tree, tmp_path):
        first = write_zip(collect(tree, ["agent"]), tmp_path / "a.zip")
        (tree / "agent" / "main.py").write_text("print('bye')\n")
        second = write_zip(collect(tree, ["agent"]), tmp_path / "b.zip")

        assert first != second

    def test_over_the_size_limit_fails(self, tree, tmp_path, monkeypatch):
        monkeypatch.setattr(package_agent, "MAX_ZIPPED_BYTES", 10)

        with pytest.raises(PackagingError, match="limit"):
            write_zip(collect(tree, ["agent"]), tmp_path / "a.zip")


def test_s3_key_is_named_by_content():
    assert s3_key("0123456789abcdef" + "f" * 48) == "agent/0123456789abcdef.zip"


def test_key_matches_the_template_parameter_pattern():
    # template.yaml AgentCodeKey AllowedPattern: ^agent/[0-9a-f]{16}\.zip$
    assert re.fullmatch(r"agent/[0-9a-f]{16}\.zip", s3_key("a" * 64))


def test_the_zip_contains_our_code_and_not_the_lambda_tool():
    assert "runtime_main.py" in package_agent.CODE
    assert "tools" not in package_agent.CODE


def test_failed_command_raises(monkeypatch):
    class Failed:
        returncode = 2

    monkeypatch.setattr(package_agent.subprocess, "run", lambda *a, **k: Failed())

    with pytest.raises(PackagingError, match="failed"):
        package_agent._run(["uv", "pip", "install"])


def test_missing_uv_fails_loudly(monkeypatch, tmp_path):
    monkeypatch.setattr(package_agent.shutil, "which", lambda _: None)

    with pytest.raises(PackagingError, match="uv"):
        package_agent.install_dependencies(tmp_path / "deps")


# ---------------------------------------------------------------- the hand-built agent's zip
def test_scratch_zip_has_its_own_code_and_not_the_strands_agent():
    package = package_agent.PACKAGES["scratch"]
    assert "scratch_runtime_main.py" in package.code
    assert "langgraph_agent" in package.code  # the second loop in the same zip
    assert "strands_agent" not in package.code and "tools" not in package.code
    assert package.group == "scratch"


def test_s3_key_uses_the_agents_prefix():
    assert s3_key("a" * 64, "scratch") == "scratch/aaaaaaaaaaaaaaaa.zip"


def test_git_dependencies_are_split_from_the_wheels():
    lines = [
        "# comment",
        "agent-from-scratch @ git+https://github.com/x/agent-from-scratch@abc",
        "    # via scratch",
        "httpx==0.29.0",
        "",
    ]
    wheels, source = package_agent.split_requirements(lines, ("agent-from-scratch",))
    assert wheels == ["httpx==0.29.0"]
    assert source == ["agent-from-scratch @ git+https://github.com/x/agent-from-scratch@abc"]


def test_a_source_package_missing_from_the_lock_fails_loudly():
    with pytest.raises(PackagingError, match="agent-from-scratch"):
        package_agent.split_requirements(["httpx==0.29.0"], ("agent-from-scratch",))


def test_the_zip_gets_the_locked_list_and_nothing_else(monkeypatch, tmp_path):
    commands = []

    def run(command):
        commands.append(command)
        if "export" in command:
            exported = Path(command[command.index("--output-file") + 1])
            exported.write_text("httpx==1.0\nagent-from-scratch @ git+https://x/y@abc\n")

    monkeypatch.setattr(package_agent, "_run", run)
    package_agent.install_dependencies(tmp_path / "deps", package_agent.PACKAGES["scratch"])

    export, wheels, _ = commands
    assert export[export.index("--no-emit-package") + 1] == "numpy"
    # Without it, uv brings numpy back as langchain-aws's dependency, in an unlocked version.
    assert "--no-deps" in wheels
