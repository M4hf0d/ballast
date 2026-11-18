"""Chaos-suite harness (spec section 11). Runs against the Compose lab brought up by `ballast up`.

Each test starts from a healed cluster (one healthy primary, one streaming secondary, no
partitions), runs the probe writer at 50 writes/s, injects one failure, and checks the
spec's pass criterion. Measurements are recorded to results.json *before* asserting, so a
failing criterion still leaves the measured number behind.
"""
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cli"))

import ballast  # noqa: E402

RESULTS = Path(__file__).with_name("results.json")
CHANNELS = {"telegram", "email", "whatsapp"}


@pytest.fixture(scope="session")
def lab():
    if not ballast.ENV_FILE.exists():
        pytest.exit("lab/.env missing: run `ballast up` first", returncode=2)
    return ballast.Lab()


@pytest.fixture(scope="session")
def inventory():
    return ballast.Inventory.load(ballast.DEFAULT_INVENTORY)


@pytest.fixture
def record(request):
    data = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    entry = {"measured_at": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime())}
    data[request.node.name] = entry
    yield entry
    data = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    data[request.node.name] = entry
    RESULTS.write_text(json.dumps(data, indent=2, sort_keys=True))
    print(f"\n[{request.node.name}] {json.dumps(entry)}")


class Scenario:
    def __init__(self, lab, inventory, name):
        self.lab, self.inventory, self.name = lab, inventory, name
        self.run_id = f"{name}-{int(time.time())}"

    def mode(self, failover_mode):
        prios = {h: self.inventory.desired_priority(h, failover_mode) for h in ballast.LAB_DATA_NODES}
        self.lab.converge_modes(prios, True)
        self.lab.wait_stable(timeout=120, quiet=True)

    def messages(self, name, status="firing"):
        return [m for m in self.lab.sink_messages()
                if m["alert"]["name"] == name and m["alert"]["status"] == status]

    def wait_message(self, name, status="firing", timeout=120, channels=CHANNELS):
        """Wait until `name` was delivered on every channel; return seconds waited."""
        t0 = time.monotonic()
        self.lab.wait_for(lambda: {m["channel_type"] for m in self.messages(name, status)} >= channels,
                          timeout, interval=1, what=f"{name} {status} on {sorted(channels)}")
        return time.monotonic() - t0

    def kill_postmaster(self, node):
        self.lab.sh(node, f"kill -9 $(head -1 {ballast.PGDATA}/postmaster.pid)")


@pytest.fixture
def scenario(lab, inventory, request):
    lab.heal()
    lab.sink_clear()
    s = Scenario(lab, inventory, request.node.name.split("_")[1].upper())
    yield s
    lab.probe_stop(s.run_id)
    for svc in (ballast.LAB_WITNESS, *ballast.LAB_DATA_NODES):
        lab.heal_partition(svc)
