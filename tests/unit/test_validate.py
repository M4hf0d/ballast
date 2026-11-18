"""Inventory validation rules (spec section 10, Validation). No Docker needed."""
import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cli"))
import ballast  # noqa: E402

BASE = ballast.load_yaml(ROOT / "examples" / "inventory.yml")
VAULT = ballast.load_yaml(ROOT / "examples" / "vault.example.yml")


def check(mutate=None, vault=VAULT):
    data = copy.deepcopy(BASE)
    if mutate:
        mutate(data)
    return ballast.validate(ballast.Inventory(data), vault)


def v(data):
    return data["all"]["vars"]


def hosts(data, group):
    return data["all"]["children"][group]["hosts"]


def test_example_is_valid():
    errors, _ = check()
    assert errors == []


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: hosts(d, "ballast_data").pop("db2"), "fewer than three nodes"),
    (lambda d: hosts(d, "ballast_witness")["witness"].update(ansible_host="10.0.0.11"), "co-located"),
    (lambda d: hosts(d, "ballast_data")["db2"].update(ballast_pg_version=17), "mismatched PostgreSQL versions"),
    (lambda d: v(d).update(ballast_pg_version=19), "outside the compatibility matrix"),
    (lambda d: v(d).update(ballast_notify=[]), "no notification channel"),
    (lambda d: v(d).update(ballast_protection_mode="protection"), "not supported in v1"),
    (lambda d: v(d).update(ballast_failover_mode="sometimes"), "manual or auto"),
    (lambda d: v(d).update(ballast_notify=[{"type": "pager"}]), "unknown channel type"),
])
def test_rejected(mutate, needle):
    errors, _ = check(mutate)
    assert any(needle in e for e in errors), errors


def test_prod_needs_vault_secrets():
    errors, _ = check(vault={"ballast_repo_cipher_pass": "x"})
    assert any("ballast_app_password" in e and "ballast_telegram_bot_token" in e for e in errors), errors


def test_auto_mode_without_channels_is_allowed():
    errors, warnings = check(lambda d: v(d).update(ballast_failover_mode="auto", ballast_notify=[]))
    assert errors == []
