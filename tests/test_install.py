"""install.ps1, the installer of the focus app on the PC: its plan (never -Apply here) in a scratch state folder."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("powershell") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(SHELL is None, reason="no PowerShell on this machine")


def plan(tmp_path, *args):
    env = {**os.environ, "FOCUS_CONNECTOR_HOME": str(tmp_path)}
    return subprocess.run([SHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "install.ps1"), *args],
                          capture_output=True, text=True, env=env, timeout=120, check=False)


def steps(out: str) -> list[str]:
    return re.findall(r"^\[(?:done|todo)\] (\S+)", out, flags=re.MULTILINE)


def test_the_local_plan_names_its_steps_and_changes_nothing(tmp_path):
    run = plan(tmp_path)
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith("profile: local")
    assert steps(run.stdout) == ["python", "package", "path"]
    assert list(tmp_path.iterdir()) == []


def test_a_connector_installed_off_the_path_names_its_folder(tmp_path):
    """pip may put focus-connector.exe in the user's Scripts folder, which the PATH lacks: the plan names it."""
    python = shutil.which("python")
    if python is None:
        pytest.skip("no python on the PATH")
    probe = "import os, sysconfig; print(sysconfig.get_path('scripts')); print(sysconfig.get_path('scripts', os.name + '_user'))"
    dirs = subprocess.run([python, "-c", probe], capture_output=True, text=True, check=True, timeout=60).stdout.splitlines()
    installed = [d for d in dirs if (Path(d) / "focus-connector.exe").exists()]
    if not installed:
        pytest.skip("focus-connector.exe is not in this Python's Scripts folders")
    folder = installed[0]
    off = [p for p in os.environ.get("PATH", "").split(os.pathsep)
           if p and not (Path(p) / "focus-connector.exe").exists()]
    env = {**os.environ, "FOCUS_CONNECTOR_HOME": str(tmp_path), "PATH": os.pathsep.join(off)}
    run = subprocess.run([SHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "install.ps1")],
                         capture_output=True, text=True, env=env, timeout=120, check=False)
    assert run.returncode == 0, run.stderr
    assert re.search(r"^\[done\] package", run.stdout, flags=re.MULTILINE)
    assert re.search(r"^\[todo\] path", run.stdout, flags=re.MULTILINE)
    assert f"add {folder} to your user PATH" in run.stdout


def test_a_command_installed_from_another_clone_is_still_to_install(tmp_path):
    """The package step is done for the checkout Python loads, and still to do in a second clone."""
    python = shutil.which("python")
    if python is None or shutil.which("focus-connector") is None:
        pytest.skip("focus-connector is not on the PATH")
    probe = "import importlib.util as u; s = u.find_spec('focus_connector'); print(s.origin if s else '')"
    loaded = subprocess.run([python, "-c", probe], capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    if not loaded or not Path(loaded).resolve().is_relative_to(ROOT / "src"):
        pytest.skip("Python does not load this checkout")
    clone, state = tmp_path / "clone", tmp_path / "state"
    shutil.copytree(ROOT / "src" / "focus_connector", clone / "src" / "focus_connector")
    state.mkdir()
    shutil.copy(ROOT / "install.ps1", clone)
    env = {**os.environ, "FOCUS_CONNECTOR_HOME": str(state)}
    for folder, said in ((ROOT, "done"), (clone, "todo")):
        run = subprocess.run([SHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(folder / "install.ps1")],
                             capture_output=True, text=True, env=env, cwd=folder / "src", timeout=120, check=False)
        assert run.returncode == 0, run.stderr
        assert re.search(rf"^\[{said}\] package", run.stdout, flags=re.MULTILINE), run.stdout


def test_the_network_plan_goes_to_the_entry_and_writes_nothing(tmp_path):
    run = plan(tmp_path, "-Profile", "network", "-Origin", "https://focus.entry.example.test")
    assert run.returncode == 0, run.stderr
    assert "profile: local -> network" in run.stdout
    assert steps(run.stdout)[-4:] == ["serve", "profile", "restart", "entry"]
    assert "-Profile network -Origin https://focus.entry.example.test -Apply" in run.stdout
    assert not (tmp_path / "profile.json").exists()


@pytest.mark.parametrize("args", [["-Profile", "network"], ["-Profile", "network", "-Origin", "http://focus.example.test"]])
def test_a_network_profile_needs_an_https_origin(tmp_path, args):
    run = plan(tmp_path, *args)
    assert run.returncode != 0 and "Origin" in (run.stderr + run.stdout)


def test_a_saved_network_profile_is_kept_and_local_undoes_it(tmp_path):
    (tmp_path / "profile.json").write_text('{"v": 1, "profile": "network", "origin": "https://focus.entry.example.test", '
                                           '"via": "pc.tailnet.test:8765"}', encoding="utf-8")
    kept = plan(tmp_path)
    assert kept.returncode == 0 and kept.stdout.startswith("profile: network")
    back = plan(tmp_path, "-Profile", "local")
    assert back.returncode == 0 and "profile: network -> local" in back.stdout
    assert steps(back.stdout)[-3:] == ["profile", "serve", "restart"]
