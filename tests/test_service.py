"""`agentmesh service`: launchd and systemd files, driven through a fake service manager, so
nothing on the machine running the tests is registered or started."""

import plistlib
import subprocess

import pytest

from agentmesh import service
from agentmesh.client import MeshError
from agentmesh.config import load_settings


class FakeManager:
    """Records every launchctl/systemctl call; 'loading' the service makes the node 'answer'."""

    def __init__(self, fail: str = ""):
        self.calls: list[list[str]] = []
        self.running = False
        self.fail = fail

    def run(self, argv):
        self.calls.append(argv)
        code = 1 if self.fail and self.fail in argv else 0
        if not code and ("bootstrap" in argv or "enable" in argv):
            self.running = True
        if "bootout" in argv or "disable" in argv:
            self.running = False
        if "print" in argv or "is-enabled" in argv:
            code = 0 if self.running else 1
        return subprocess.CompletedProcess(argv, code, "", "boom" if code else "")

    def is_running(self, _settings):
        return self.running


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.setattr(service.Path, "home", classmethod(lambda _cls: tmp_path / "home"))  # also on Windows
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path / "node"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(service.os, "getuid", lambda: 501, raising=False)
    return tmp_path


@pytest.mark.parametrize("system", ["darwin", "linux"])
def test_install_status_uninstall(machine, system):
    fake, s = FakeManager(), load_settings()
    m = service.install(s, fake.is_running, run=fake.run, system=system, timeout=2)
    assert m.path.exists() and m.path.is_relative_to(machine / "home")
    assert service.status(run=fake.run, system=system) == (True, True)
    with pytest.raises(MeshError, match="already installed"):
        service.install(s, fake.is_running, run=fake.run, system=system)

    assert service.uninstall(run=fake.run, system=system) is True
    assert not m.path.exists() and not fake.running
    assert service.status(run=fake.run, system=system) == (False, False)
    assert service.uninstall(run=fake.run, system=system) is False


def test_launchd_agent_runs_this_node_as_the_user(machine):
    fake = FakeManager()
    m = service.install(load_settings(), fake.is_running, run=fake.run, system="darwin", timeout=2)
    plist = plistlib.loads(m.path.read_bytes())  # valid plist, special characters escaped
    assert plist["Label"] == service.LABEL
    assert plist["ProgramArguments"][1:] == ["-m", "agentmesh.cli", "serve"]
    assert plist["EnvironmentVariables"]["AGENTMESH_HOME"] == str(machine / "node")
    assert plist["KeepAlive"] == {"SuccessfulExit": False}  # restart after a crash, not a clean stop
    assert plist["StandardOutPath"] == str(machine / "node" / "serve.log")
    assert fake.calls[0] == ["launchctl", "bootstrap", "gui/501", str(m.path)]  # the user's session: no root


def test_systemd_unit_is_a_user_unit(machine):
    fake = FakeManager()
    m = service.install(load_settings(), fake.is_running, run=fake.run, system="linux", timeout=2)
    unit = m.path.read_text()
    assert m.path == machine / "home" / ".config" / "systemd" / "user" / "agentmesh.service"
    assert '-m" "agentmesh.cli" "serve"' in unit
    assert (
        "Environment=" + service._systemd_quote(f"AGENTMESH_HOME={machine / 'node'}") in unit
    )  # escaped as systemd wants
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
    assert all(call[:2] == ["systemctl", "--user"] for call in fake.calls)


def test_a_failed_load_leaves_nothing_behind(machine):
    fake = FakeManager(fail="bootstrap")
    with pytest.raises(MeshError, match="boom"):
        service.install(load_settings(), fake.is_running, run=fake.run, system="darwin", timeout=2)
    assert not service.manager("darwin").path.exists()


def test_a_node_that_never_answers_shows_its_log(machine):
    fake = FakeManager()
    fake.is_running = lambda _s: False
    (machine / "node").mkdir(exist_ok=True)
    (machine / "node" / "serve.log").write_text("Traceback: port 7777 is in use")
    with pytest.raises(MeshError, match="port 7777 is in use"):
        service.install(load_settings(), fake.is_running, run=fake.run, system="linux", timeout=0.5)


def test_refuses_while_the_node_already_runs(machine):
    fake = FakeManager()
    fake.running = True
    with pytest.raises(MeshError, match="already running"):
        service.install(load_settings(), fake.is_running, run=fake.run, system="darwin")
    assert not service.manager("darwin").path.exists()


def test_other_platforms_say_so(machine):
    with pytest.raises(MeshError, match="supported on this platform"):
        service.manager("win32")
    assert service.installed("win32") is False
