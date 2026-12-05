import os
import subprocess
import sys
import pytest
from aidford_mcp.command_transport import script_command


@pytest.mark.parametrize("shell", ["python", "bash"])
def test_source_roundtrip(tmp_path, shell):
    if shell == "bash" and os.name == "nt":
        pytest.skip("native bash availability is host dependent")
    value = "quotes: " + chr(34) + chr(39) + " / " + chr(92) + " $HOME {x}"
    if shell == "python":
        source = "print(" + repr(value) + ")" + chr(13) + chr(10)
    else:
        import shlex
        source = "printf '%s' " + shlex.quote(value) + chr(13) + chr(10)
    with script_command(shell, source, tmp_path) as argv:
        assert source not in argv
        script = argv[-1]
        assert os.path.isfile(script)
        result = subprocess.run(argv, capture_output=True, check=True)
        assert result.stdout.decode().strip() == value
    assert not os.path.exists(script)


def test_large_python_source(tmp_path):
    source = "# " + "x"*70000 + chr(10) + "print(42)"
    with script_command("python", source, tmp_path) as argv:
        assert subprocess.check_output(argv).strip() == b"42"

def test_python_repo_import_and_argv(tmp_path):
    (tmp_path / "localmod.py").write_text("value = 42")
    with script_command("python", "import localmod, sys; print(localmod.value); print(sys.argv)", tmp_path) as argv:
        result = subprocess.check_output(argv, cwd=tmp_path).decode()
        assert "42" in result
        assert "['-c']" in result
