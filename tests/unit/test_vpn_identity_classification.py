"""ADR 015: an OpenVPN identity probe that gives up connecting is load, not a wrong peer."""

import os
import subprocess

import pytest

from wayvia.agent import probe_runtime


class FakeProcess:
    def __init__(self, output):
        read, write = os.pipe()
        os.write(write, output)
        os.close(write)
        self.stdout = os.fdopen(read, "rb")

    def poll(self):
        return 1  # Exited before the deadline.

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 1


@pytest.fixture
def run(tmp_path, monkeypatch):
    (tmp_path / "vpn-client.conf").write_text("ca /etc/wayvia/secrets/vpn-ca.crt\n")
    started = []

    def probe(output):
        def popen(command, **kwargs):
            started.append(command)
            return FakeProcess(output)

        monkeypatch.setattr(subprocess, "Popen", popen)
        manifest = {"role": "ingress", "vpn_server_name": "wayvia-vpn-server"}
        return probe_runtime.vpn_identity({"timeout": 12}, tmp_path, manifest)

    probe.started = started
    return probe


def test_connection_given_up_early_is_a_soft_timeout(run):
    result = run(b"TCP: connect to [AF_INET]10.89.0.1:1080 failed: Connection timed out\n")
    assert result["healthy"] is False
    assert result["error"] == "VPN_IDENTITY_TIMEOUT"


def test_wrong_server_identity_is_still_rejected(run):
    result = run(b"VERIFY X509NAME ERROR: CN=other, must be wayvia-vpn-server\n")
    assert result["error"] == "VPN_IDENTITY_REJECTED"


def test_local_configuration_errors_stay_hard(run):
    assert run(b"Options error: --ca fails with 'x': No such file\n")["error"] == (
        "VPN_IDENTITY_FAILED"
    )


def test_probe_allows_a_long_rtt_carrier_to_connect(run):
    run(b"")
    command = run.started[-1]
    assert command[command.index("--connect-timeout") + 1] == "8"
    assert command[command.index("--connect-retry-max") + 1] == "2"


def test_udp_deployment_is_probed_over_the_datagram_path(tmp_path, monkeypatch):
    (tmp_path / "vpn-client.conf").write_text("proto udp\nca /etc/wayvia/secrets/vpn-ca.crt\n")
    started = []

    def popen(command, **kwargs):
        started.append(command)
        return FakeProcess(b"")

    monkeypatch.setattr(subprocess, "Popen", popen)
    manifest = {"role": "ingress", "vpn_server_name": "wayvia-vpn-server"}
    payload = {"timeout": 12, "target": "10.89.0.1", "port": 11940}
    probe_runtime.vpn_identity(payload, tmp_path, manifest, socks=("10.89.0.1", 11940))
    command = started[-1]
    assert command[command.index("--proto") + 1] == "udp"
    assert command[command.index("--remote") + 1 : command.index("--remote") + 3] == [
        "10.89.0.1",
        "11940",
    ]
    assert "--socks-proxy" not in command
