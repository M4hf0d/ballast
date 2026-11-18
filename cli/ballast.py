#!/usr/bin/env python3
"""ballast: a thin CLI over pg_autoctl and pgBackRest (spec section 10).

POC scope: the `lab` profile, where the three hosts are Docker Compose services (db1, db2,
witness) and every command runs through `docker compose exec`. The `prod` profile is
validated but not provisioned: the Ansible roles are a later phase.

This module doubles as the chaos-suite harness: tests import `Lab` from here so the
commands an operator types and the code the tests exercise are the same code.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAB_DIR = ROOT / "lab"
COMPOSE_FILE = LAB_DIR / "docker-compose.yml"
ENV_FILE = LAB_DIR / ".env"
DEFAULT_INVENTORY = ROOT / "examples" / "inventory.lab.yml"
COMPAT_FILE = ROOT / "compatibility.json"

PGDATA = "/var/lib/ballast/pgdata"
SCRATCH = "/var/lib/ballast/scratch"
SCRATCH_PORT = 5499
RESTORE_REPORT = "/var/lib/ballast/restore-test.json"
LAB_DATA_NODES = ("db1", "db2")
LAB_WITNESS = "witness"
LAB_SUBNET = "10.77.0.0/24"
PRIMARY_GOALS = {"single", "primary", "wait_primary", "join_primary", "apply_settings"}
CHANNEL_REQUIRED = {"email": "to", "telegram": "chat_id", "whatsapp": "to", "webhook": "url"}
CHANNEL_SECRETS = {"email": "ballast_smtp_password", "telegram": "ballast_telegram_bot_token",
                   "whatsapp": "ballast_whatsapp_token", "webhook": None}

# Lab-only alert timings. Production keeps the spec defaults (30 s, 10 min, 2 min, 60 s, 60 s).
LAB_TIMINGS = {
    "unreachable_after": 30,
    "repeat_interval": 120,
    "sync_degraded_after": 20,
    "monitor_down_after": 30,
    "heartbeat_interval": 10,
}

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(errors="replace")
    except AttributeError:
        pass


class BallastError(Exception):
    pass


def info(msg=""):
    print(msg, flush=True)


def step(msg):
    print(f"==> {msg}", flush=True)


# =========================================================================== inventory


def load_yaml(path):
    import yaml  # PyYAML; imported lazily so `ballast --help` works without it

    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


class Inventory:
    def __init__(self, data: dict, path: Path | None = None):
        self.path = path
        root = (data or {}).get("all", {}) or {}
        self.vars = root.get("vars", {}) or {}
        children = root.get("children", {}) or {}
        self.data_hosts = ((children.get("ballast_data") or {}).get("hosts") or {})
        self.witness_hosts = ((children.get("ballast_witness") or {}).get("hosts") or {})

    @classmethod
    def load(cls, path):
        path = Path(path)
        return cls(load_yaml(path), path)

    def get(self, key, default=None):
        return self.vars.get(key, default)

    @property
    def profile(self):
        return self.get("ballast_profile", "prod")

    @property
    def failover_mode(self):
        return self.get("ballast_failover_mode", "manual")

    @property
    def protection_mode(self):
        return self.get("ballast_protection_mode", "availability")

    @property
    def notify(self):
        return self.get("ballast_notify") or []

    def priority(self, host):
        return int((self.data_hosts.get(host) or {}).get("ballast_candidate_priority", 50))

    def desired_priority(self, host, failover_mode=None):
        return 0 if (failover_mode or self.failover_mode) == "manual" else self.priority(host)


def load_compat():
    with open(COMPAT_FILE, encoding="utf-8") as f:
        return json.load(f)


def resolve_pg_version(value, compat):
    if value in (None, "latest"):
        return compat["latest"]
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BallastError(f"ballast_pg_version must be 'latest' or a major number, got {value!r}")


def validate(inv: Inventory, vault: dict | None = None, vault_encrypted=False, compat=None):
    """Spec section 10, Validation. Returns (errors, warnings); runs before touching any host."""
    compat = compat or load_compat()
    errors, warnings = [], []

    if inv.profile not in ("prod", "lab"):
        errors.append(f"ballast_profile must be prod or lab, got {inv.profile!r}")
    if inv.protection_mode == "protection":
        errors.append("ballast_protection_mode 'protection' (Data Guard Maximum Protection) is not supported in v1: "
                      "with a single standby, writes would block indefinitely when it is lost")
    elif inv.protection_mode not in ("availability", "performance"):
        errors.append(f"ballast_protection_mode must be availability or performance, got {inv.protection_mode!r}")
    if inv.failover_mode not in ("manual", "auto"):
        errors.append(f"ballast_failover_mode must be manual or auto, got {inv.failover_mode!r}")

    n_data, n_witness = len(inv.data_hosts), len(inv.witness_hosts)
    if n_data + n_witness < 3:
        errors.append(f"fewer than three nodes: {n_data} data node(s) and {n_witness} witness")
    elif n_data != 2 or n_witness != 1:
        errors.append(f"v1 topology is exactly 2 data nodes and 1 witness, got {n_data} and {n_witness}")

    def addr(hostvars):
        return str((hostvars or {}).get("ansible_host", "")).strip()

    seen = {}
    for name, hv in inv.data_hosts.items():
        a = addr(hv)
        if not a:
            errors.append(f"data node {name} has no ansible_host")
        elif a in seen:
            errors.append(f"data nodes {seen[a]} and {name} share the address {a}")
        else:
            seen[a] = name
        prio = (hv or {}).get("ballast_candidate_priority", 50)
        if not isinstance(prio, int) or not 0 <= prio <= 100:
            errors.append(f"{name}: ballast_candidate_priority must be an integer 0..100, got {prio!r}")
    for name, hv in inv.witness_hosts.items():
        a = addr(hv)
        if a and a in seen:
            errors.append(f"witness {name} is co-located with data node {seen[a]} (same address {a}); "
                          "the witness must sit in a different failure domain")

    versions = {}
    try:
        default_v = resolve_pg_version(inv.get("ballast_pg_version", "latest"), compat)
        for name, hv in inv.data_hosts.items():
            versions[name] = resolve_pg_version((hv or {}).get("ballast_pg_version", inv.get("ballast_pg_version", "latest")), compat)
    except BallastError as exc:
        errors.append(str(exc))
        default_v = None
    if len(set(versions.values())) > 1:
        errors.append("mismatched PostgreSQL versions across data nodes: "
                      + ", ".join(f"{k}={v}" for k, v in sorted(versions.items())))
    for v in set(versions.values()) | ({default_v} if default_v else set()):
        if v not in compat["supported"]:
            errors.append(f"PostgreSQL {v} is outside the compatibility matrix {compat['supported']}")

    channels = inv.notify
    for i, ch in enumerate(channels):
        kind = (ch or {}).get("type")
        if kind not in CHANNEL_REQUIRED:
            errors.append(f"ballast_notify[{i}]: unknown channel type {kind!r}")
        elif not ch.get(CHANNEL_REQUIRED[kind]):
            errors.append(f"ballast_notify[{i}] ({kind}) needs '{CHANNEL_REQUIRED[kind]}'")
    if inv.failover_mode == "manual" and not channels:
        errors.append("manual failover mode with no notification channel: a lost primary would go unnoticed")
    if not inv.get("ballast_heartbeat_url"):
        warnings.append("no ballast_heartbeat_url: a cut-off witness would be silent (no dead-man's switch)")

    if inv.profile == "lab":
        if set(inv.data_hosts) != set(LAB_DATA_NODES) or set(inv.witness_hosts) != {LAB_WITNESS}:
            errors.append("lab profile maps hosts to the Compose services db1, db2 and witness; rename the hosts")
    if inv.profile == "prod":
        required = ["ballast_repo_cipher_pass", "ballast_app_password"]
        for ch in channels:
            sec = CHANNEL_SECRETS.get((ch or {}).get("type"))
            if sec and sec not in required:
                required.append(sec)
        if vault_encrypted:
            warnings.append("vault is ansible-vault encrypted; secret presence is checked by Ansible at apply time")
        elif vault is None:
            errors.append("prod profile requires a vault file (--vault) holding: " + ", ".join(required))
        else:
            missing = [k for k in required if not vault.get(k)]
            if missing:
                errors.append("missing vault secrets for prod profile: " + ", ".join(missing))
        if inv.get("ballast_actions_enabled"):
            warnings.append("ballast_actions_enabled: the TOTP promote page is not implemented in this POC")
    return errors, warnings


# =========================================================================== lab target


def lsn_to_int(lsn):
    if not lsn:
        return 0
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) + int(lo, 16)


def node_down(n):
    return n["health"] == 0 or not n["pg_running"] or float(n["report_age"] or 0) > 10


NODES_SQL = """
select coalesce(json_agg(t order by t.nodeid), '[]') from (
  select nodeid, nodename, nodehost, nodeport, goalstate::text as goal, reportedstate::text as reported,
         health, reportedpgisrunning as pg_running, candidatepriority as priority,
         replicationquorum as quorum, reportedlsn::text as lsn, reportedtli as tli,
         round(extract(epoch from now() - reporttime)::numeric, 1) as report_age
    from pgautofailover.node where formationid = 'default' and groupid = 0) t
"""


class Lab:
    """Runs commands against the Compose lab. Each data node is a 'host'."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.sink_url = f"http://127.0.0.1:{self._env().get('BALLAST_SINK_PORT', '18080')}"

    # ---- plumbing
    @staticmethod
    def _env():
        return parse_env_file(ENV_FILE) if ENV_FILE.exists() else {}

    def compose(self, *args, check=True, capture=True, timeout=None, input=None):
        cmd = ["docker", "compose", "-f", str(COMPOSE_FILE), *args]
        if self.verbose:
            info("$ " + " ".join(cmd))
        proc = subprocess.run(cmd, input=input, capture_output=capture, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
        if check and proc.returncode != 0:
            raise BallastError(f"command failed ({proc.returncode}): {' '.join(args)}\n{(proc.stderr or '').strip()}"
                               f"\n{(proc.stdout or '').strip()}")
        return proc

    def exec(self, service, *cmd, user=None, check=True, input=None, timeout=120, detach=False):
        args = ["exec", "-T"]
        if user:
            args += ["-u", user]
        if detach:
            args.append("-d")
        return self.compose(*args, service, *cmd, check=check, input=input, timeout=timeout)

    def sh(self, service, script, **kw):
        return self.exec(service, "bash", "-c", script, **kw)

    def psql(self, service, sql, db="postgres", host="/var/run/postgresql", port=5432, check=True, timeout=60):
        proc = self.exec(service, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", host, "-p", str(port), "-d", db,
                         "-f", "-", input=sql, check=check, timeout=timeout)
        return proc.stdout.strip()

    def running_services(self):
        out = self.compose("ps", "--status", "running", "--services", check=False).stdout
        return set(out.split())

    # ---- cluster state
    def nodes(self):
        return json.loads(self.psql(LAB_WITNESS, NODES_SQL, db="pg_auto_failover") or "[]")

    @staticmethod
    def primary_of(nodes):
        cands = [n for n in nodes if n["goal"] in PRIMARY_GOALS]
        return cands[0] if len(cands) == 1 else None

    def primary(self):
        return self.primary_of(self.nodes())

    def standby(self):
        p = self.primary()
        others = [n for n in self.nodes() if not p or n["nodename"] != p["nodename"]]
        return others[0] if others else None

    @staticmethod
    def is_stable(nodes):
        p = [n for n in nodes if n["reported"] == n["goal"] == "primary" and n["health"] == 1]
        s = [n for n in nodes if n["reported"] == n["goal"] == "secondary" and n["health"] == 1]
        return len(p) == 1 and len(s) == 1

    def wait_stable(self, timeout=300, quiet=False):
        """Wait for one healthy primary and one healthy streaming secondary."""
        deadline = time.monotonic() + timeout
        joining_since, last_nudge, last_line = None, 0.0, None
        while time.monotonic() < deadline:
            try:
                nodes = self.nodes()
            except BallastError:
                time.sleep(2)
                continue
            if self.is_stable(nodes):
                return nodes
            line = ", ".join(f"{n['nodename']}={n['reported']}/{n['goal']}" for n in nodes)
            if line != last_line and not quiet:
                info(f"    {line or 'no nodes registered yet'}")
                last_line = line
            # pg_autoctl's pg_basebackup asks for a spread checkpoint; on an idle primary that is a
            # multi-minute wait. Request an immediate checkpoint on the primary while a node clones.
            cloning = [n for n in nodes if n["reported"] in ("wait_standby", "catchingup") and n["lsn"] in ("0/0", None)]
            if cloning:
                joining_since = joining_since or time.monotonic()
                p = self.primary_of(nodes)
                if p and time.monotonic() - joining_since > 5 and time.monotonic() - last_nudge > 20:
                    self.psql(p["nodename"], "checkpoint", check=False)
                    last_nudge = time.monotonic()
            else:
                joining_since = None
            time.sleep(1)
        raise BallastError(f"cluster not stable after {timeout}s: {last_line}")

    def wait_for(self, predicate, timeout, interval=1.0, what="condition"):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = predicate()
                if last:
                    return last
            except BallastError:
                pass
            time.sleep(interval)
        raise BallastError(f"timed out after {timeout}s waiting for {what}")

    # ---- converge
    def set_node_property(self, node, prop, value):
        self.exec(node, "pg_autoctl", "set", "node", prop, "--pgdata", PGDATA, str(value), timeout=180)

    def converge_modes(self, priorities: dict, replication_quorum: bool):
        nodes = {n["nodename"]: n for n in self.nodes()}
        for name, prio in priorities.items():
            if name in nodes and nodes[name]["priority"] != prio:
                step(f"{name}: candidate-priority {nodes[name]['priority']} -> {prio}")
                self.set_node_property(name, "candidate-priority", prio)
            if name in nodes and nodes[name]["quorum"] != replication_quorum:
                step(f"{name}: replication-quorum -> {str(replication_quorum).lower()}")
                self.set_node_property(name, "replication-quorum", str(replication_quorum).lower())

    def apply_monitor_settings(self, settings: dict):
        if not settings:
            return
        current = dict(line.split("|", 1) for line in self.psql(
            LAB_WITNESS, "select name, setting from pg_settings where name like 'pgautofailover.%'").splitlines())
        changed = False
        for key, value in settings.items():
            name = key if key.startswith("pgautofailover.") else f"pgautofailover.{key}"
            if current.get(name) != str(value):
                step(f"monitor: {name} = {value}")
                self.psql(LAB_WITNESS, f"alter system set {name} = '{int(value)}'")
                changed = True
        if changed:
            self.psql(LAB_WITNESS, "select pg_reload_conf()")

    # ---- probe writer
    def probe_start(self, run_id, rate=50):
        self.exec("probe", "python3", "/opt/ballast/bin/ballast-probe", "run", "--run-id", run_id,
                  "--rate", str(rate), detach=True)
        self.wait_for(lambda: self.probe_acked(run_id) > 0, 60, what="first probe write")

    def probe_acked(self, run_id):
        out = self.sh("probe", f"wc -l < /var/lib/ballast-probe/{run_id}.acks 2>/dev/null || echo 0", check=False).stdout
        return int((out.strip() or "0").split()[0])

    def probe_stop(self, run_id):
        self.sh("probe", f"kill -TERM $(cat /var/lib/ballast-probe/{run_id}.pid) 2>/dev/null; sleep 1", check=False)

    def probe_check(self, run_id, timeout=120):
        out = self.exec("probe", "python3", "/opt/ballast/bin/ballast-probe", "check", "--run-id", run_id,
                        "--timeout", str(timeout), check=False, timeout=timeout + 30).stdout
        return json.loads(out.strip().splitlines()[-1])

    # ---- sink (lab notification channels + heartbeat receiver)
    def _sink(self, path, method="GET"):
        req = urllib.request.Request(self.sink_url + path, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read() or b"null")

    def sink_messages(self):
        return self._sink("/messages")

    def sink_heartbeats(self):
        return self._sink("/heartbeats")

    def sink_clear(self):
        return self._sink("/messages", "DELETE")

    # ---- chaos primitives
    def kill(self, service):
        self.compose("kill", "-s", "SIGKILL", service)

    def start(self, *services):
        self.compose("start", *services)

    def partition(self, service, peers_cidr=LAB_SUBNET, only=None):
        """Drop traffic between `service` and the cluster subnet (or only the given peer IPs)."""
        targets = only or [peers_cidr]
        rules = ["iptables -N BALLAST_CHAOS 2>/dev/null || true",
                 "iptables -C INPUT -j BALLAST_CHAOS 2>/dev/null || iptables -I INPUT -j BALLAST_CHAOS",
                 "iptables -C OUTPUT -j BALLAST_CHAOS 2>/dev/null || iptables -I OUTPUT -j BALLAST_CHAOS"]
        for t in targets:
            rules += [f"iptables -A BALLAST_CHAOS -s {t} -j DROP", f"iptables -A BALLAST_CHAOS -d {t} -j DROP"]
        self.sh(service, " && ".join(rules), user="root")

    def heal_partition(self, service):
        self.sh(service, "iptables -F BALLAST_CHAOS 2>/dev/null || true", user="root", check=False)

    def heal(self, timeout=420):
        """Bring every service back and wait for a stable primary + secondary."""
        running = self.running_services()
        stopped = [s for s in (LAB_WITNESS, *LAB_DATA_NODES, "probe", "sink") if s not in running]
        if LAB_WITNESS in stopped:
            self.start(LAB_WITNESS)
            stopped.remove(LAB_WITNESS)
            self.wait_for(lambda: self.nodes() is not None, 60, what="monitor")
        if stopped:
            self.start(*stopped)
        for s in (LAB_WITNESS, *LAB_DATA_NODES):
            self.heal_partition(s)
        return self.wait_stable(timeout=timeout, quiet=True)


def parse_env_file(path):
    env = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v
    return env


# =========================================================================== commands


def inventory_from(args):
    path = Path(args.inventory or os.environ.get("BALLAST_INVENTORY") or DEFAULT_INVENTORY)
    if not path.exists():
        raise BallastError(f"inventory not found: {path}")
    return Inventory.load(path)


def load_vault(path):
    if not path:
        return None, False
    text = Path(path).read_text(encoding="utf-8")
    if text.startswith("$ANSIBLE_VAULT"):
        return None, True
    import yaml

    return (yaml.safe_load(text) or {}), False


def cmd_validate(args):
    inv = inventory_from(args)
    vault, encrypted = load_vault(args.vault)
    errors, warnings = validate(inv, vault, encrypted)
    for w in warnings:
        info(f"warning: {w}")
    for e in errors:
        info(f"error: {e}")
    if errors:
        info(f"{inv.path}: {len(errors)} error(s); nothing was changed")
        return 1
    info(f"{inv.path}: valid ({inv.profile} profile, {inv.protection_mode} protection, {inv.failover_mode} failover)")
    return 0


def render_lab_env(inv: Inventory):
    existing = parse_env_file(ENV_FILE) if ENV_FILE.exists() else {}
    cipher = existing.get("BALLAST_REPO_CIPHER_PASS") or secrets.token_urlsafe(32)
    app_pw = existing.get("BALLAST_APP_PASSWORD") or secrets.token_urlsafe(24)
    timings = {**LAB_TIMINGS, **(inv.get("ballast_lab_timings") or {})}
    cluster = inv.get("ballast_cluster_name", "ballast")
    dsn = ("host=db1,db2 port=5432,5432 dbname=ballast user=ballast_app "
           f"password={app_pw} target_session_attrs=read-write sslmode=require connect_timeout=2 "
           "keepalives_idle=2 keepalives_interval=1 keepalives_count=2 tcp_user_timeout=5000 "
           "application_name=ballast-probe")
    lines = [
        f"# Generated by `ballast up` from {inv.path.name}. Holds lab secrets: do not commit.",
        f"BALLAST_CLUSTER_NAME={cluster}",
        f"BALLAST_PROFILE={inv.profile}",
        # Nodes are always *created* with their inventory priority: the monitor never makes a
        # priority-0 node the first primary, so manual mode (all zeros) is converged afterwards.
        f"BALLAST_DB1_PRIORITY={inv.priority('db1')}",
        f"BALLAST_DB2_PRIORITY={inv.priority('db2')}",
        f"BALLAST_REPLICATION_QUORUM={'false' if inv.protection_mode == 'performance' else 'true'}",
        f"BALLAST_NOTIFY_JSON={json.dumps(inv.notify, separators=(',', ':'))}",
        "BALLAST_LAB_SINK=http://sink:8080",
        f"BALLAST_HEARTBEAT_URL=http://sink:8080/ping/{cluster}",
        f"BALLAST_HEARTBEAT_INTERVAL={timings['heartbeat_interval']}",
        f"BALLAST_UNREACHABLE_AFTER={timings['unreachable_after']}",
        f"BALLAST_REPEAT_INTERVAL={timings['repeat_interval']}",
        f"BALLAST_SYNC_DEGRADED_AFTER={timings['sync_degraded_after']}",
        f"BALLAST_MONITOR_DOWN_AFTER={timings['monitor_down_after']}",
        f"BALLAST_SINK_PORT={existing.get('BALLAST_SINK_PORT', '18080')}",
        f"BALLAST_REPO_CIPHER_PASS={cipher}",
        f"BALLAST_APP_PASSWORD={app_pw}",
        f"BALLAST_APP_DSN={dsn}",
    ]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return parse_env_file(ENV_FILE)


APP_SQL = """
do $$ begin
  if not exists (select from pg_roles where rolname = 'ballast_app') then create role ballast_app login; end if;
end $$;
alter role ballast_app password '{password}';
create table if not exists ballast_probe (
  run text not null, id bigint not null, ts timestamptz not null default now(),
  served_by inet default inet_server_addr(), primary key (run, id));
grant select, insert on ballast_probe to ballast_app;
"""


def init_app_db(lab: Lab, env):
    p = lab.primary()
    # Password goes through stdin, never on a command line (spec section 9, Secrets).
    lab.psql(p["nodename"], APP_SQL.format(password=env["BALLAST_APP_PASSWORD"].replace("'", "''")), db="ballast")


def pgbackrest_info(lab: Lab):
    out = lab.exec(LAB_WITNESS, "pgbackrest", "--stanza=ballast", "--output=json", "info", check=False).stdout
    try:
        data = json.loads(out)
        return data[0] if data else {}
    except json.JSONDecodeError:
        return {}


def init_backups(lab: Lab):
    p = lab.primary()["nodename"]
    step(f"pgBackRest stanza-create + check on {p}")
    lab.exec(p, "pgbackrest", "--stanza=ballast", "stanza-create", timeout=300)
    lab.exec(p, "pgbackrest", "--stanza=ballast", "check", timeout=300)
    if not pgbackrest_info(lab).get("backup"):
        step(f"first full backup from {p}")
        lab.exec(p, "pgbackrest", "--stanza=ballast", "--type=full", "backup", timeout=900)


def cmd_up(args):
    t0 = time.monotonic()
    inv = inventory_from(args)
    vault, encrypted = load_vault(args.vault)
    errors, warnings = validate(inv, vault, encrypted)
    for w in warnings:
        info(f"warning: {w}")
    if errors:
        for e in errors:
            info(f"error: {e}")
        info("validation failed; nothing was changed")
        return 1
    if inv.profile != "lab":
        info("prod profile validated. Provisioning real hosts (Ansible roles) is not part of this POC.")
        return 2
    lab = Lab(args.verbose)
    step("rendering lab/.env from inventory")
    env = render_lab_env(inv)
    step("docker compose up")
    lab.compose("up", "-d", "--build", capture=False, timeout=1800)
    step("waiting for one primary and one streaming secondary")
    lab.wait_stable(timeout=900)
    lab.apply_monitor_settings(inv.get("ballast_monitor_settings") or {})
    step(f"failover mode {inv.failover_mode}, protection mode {inv.protection_mode}")
    lab.converge_modes({h: inv.desired_priority(h) for h in LAB_DATA_NODES}, inv.protection_mode != "performance")
    lab.wait_stable(timeout=120, quiet=True)
    step("application role and probe table")
    init_app_db(lab, env)
    init_backups(lab)
    step("ballast notify test")
    notify_test(lab)
    info()
    cmd_status(argparse.Namespace(json=False, verbose=args.verbose), lab=lab)
    info(f"\ncluster converged in {time.monotonic() - t0:.0f}s")
    return 0


def cmd_down(args):
    lab = Lab(args.verbose)
    lab.compose("down", *(["-v"] if args.volumes else []), capture=False)
    return 0


def failover_mode_of(nodes):
    return "manual" if nodes and all(n["priority"] == 0 for n in nodes) else "auto"


def collect_status(lab: Lab):
    nodes = lab.nodes()
    p = lab.primary_of(nodes)
    status = {"nodes": nodes, "primary": p["nodename"] if p else None,
              "failover_mode": failover_mode_of(nodes),
              "protection_mode": "availability" if all(n["quorum"] for n in nodes) else "performance"}
    if p and not node_down(p):
        sql = """
        select json_build_object(
          'replication', (select coalesce(json_agg(json_build_object(
              'standby', application_name, 'state', state, 'sync_state', sync_state,
              'transport_lag_bytes', pg_wal_lsn_diff(sent_lsn, write_lsn),
              'apply_lag_bytes', pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn),
              'replay_lag', replay_lag::text)), '[]') from pg_stat_replication),
          'slots', (select coalesce(json_agg(json_build_object('slot', slot_name, 'active', active,
              'wal_status', wal_status, 'safe_wal_size', safe_wal_size)), '[]') from pg_replication_slots),
          'archiver', (select row_to_json(a) from (select archived_count, failed_count, last_archived_wal,
              last_archived_time, last_failed_wal, last_failed_time from pg_stat_archiver) a),
          'sync_standby_names', current_setting('synchronous_standby_names'))
        """
        try:
            status.update(json.loads(lab.psql(p["nodename"], sql)))
        except BallastError as exc:
            status["primary_error"] = str(exc).splitlines()[0]
    backups = pgbackrest_info(lab).get("backup") or []
    if backups:
        last = backups[-1]
        status["last_backup"] = {"label": last["label"], "type": last["type"],
                                 "stop": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(last["timestamp"]["stop"]))}
    rt = lab.exec(LAB_WITNESS, "cat", RESTORE_REPORT, check=False).stdout.strip()
    if rt:
        status["last_restore_test"] = json.loads(rt)
    return status


def cmd_status(args, lab=None):
    lab = lab or Lab(args.verbose)
    s = collect_status(lab)
    if args.json:
        print(json.dumps(s, indent=2, default=str))
        return 0
    info(f"failover mode: {s['failover_mode']}    protection mode: {s['protection_mode']}    "
         f"primary: {s['primary'] or 'NONE'}")
    info(f"{'node':6} {'reported':14} {'assigned':14} {'health':7} {'prio':5} {'quorum':7} {'tli:lsn':16} report")
    for n in s["nodes"]:
        health = {1: "ok", 0: "BAD", -1: "unknown"}.get(n["health"], n["health"])
        info(f"{n['nodename']:6} {n['reported']:14} {n['goal']:14} {health:7} {n['priority']:<5} "
             f"{str(n['quorum']).lower():7} {str(n['tli']) + ':' + str(n['lsn']):16} {n['report_age']}s ago")
    for r in s.get("replication", []):
        info(f"replication -> {r['standby']}: {r['state']}/{r['sync_state']}, transport lag {r['transport_lag_bytes']} B, "
             f"apply lag {r['apply_lag_bytes']} B, replay_lag {r['replay_lag']}")
    if "sync_standby_names" in s:
        info(f"synchronous_standby_names: {s['sync_standby_names']!r}")
    for sl in s.get("slots", []):
        info(f"slot {sl['slot']}: active={sl['active']} wal_status={sl['wal_status']}")
    a = s.get("archiver")
    if a:
        info(f"archiver: {a['archived_count']} archived, {a['failed_count']} failed, last {a['last_archived_wal']} "
             f"at {a['last_archived_time']}")
    lb = s.get("last_backup")
    info(f"last backup: {lb['label']} ({lb['type']}) finished {lb['stop']}" if lb else "last backup: none")
    rt = s.get("last_restore_test")
    info(f"last restore test: {'PASS' if rt['ok'] else 'FAIL'} at {rt['finished_at']} (target {rt['target_time']})"
         if rt else "last restore test: none")
    return 0


def cmd_switchover(args):
    lab = Lab(args.verbose)
    nodes = lab.nodes()
    if not lab.is_stable(nodes):
        raise BallastError("switchover needs a healthy primary and a healthy secondary; see `ballast status`")
    old = lab.primary_of(nodes)["nodename"]
    t0 = time.monotonic()
    lab.exec(LAB_WITNESS, "pg_autoctl", "perform", "switchover", "--pgdata", PGDATA, "--formation", "default",
             "--group", "0", timeout=300)
    nodes = lab.wait_for(lambda: (lambda ns: ns if lab.is_stable(ns) and lab.primary_of(ns)["nodename"] != old else None)(lab.nodes()),
                         180, what="new primary")
    new = lab.primary_of(nodes)["nodename"]
    info(f"switchover complete in {time.monotonic() - t0:.1f}s: primary {old} -> {new}; {old} is now a standby")
    return 0


def timeline_start(lab: Lab, node):
    sql = """
    with t as (select ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::int as tli)
    select tli || '|' || coalesce((select split_part(x.l, E'\\t', 2) from regexp_split_to_table(
             pg_read_file(format('pg_wal/%s.history', lpad(upper(to_hex(tli)), 8, '0'))), E'\\n')
             with ordinality as x(l, n) where x.l ~ '^[0-9]' order by x.n desc limit 1), '') from t
    """
    out = lab.psql(node, sql, check=False)
    tli, _, lsn = out.partition("|")
    return tli, lsn


def cmd_promote(args):
    lab = Lab(args.verbose)
    if args.force:
        if not args.i_have_fenced_the_old_primary:
            raise BallastError("refusing: `promote --force` bypasses the monitor's split-brain protection. Fence the "
                               "old primary (power off / cut its network) and pass --i-have-fenced-the-old-primary")
        raise BallastError("promote --force (witness lost) is not implemented in this POC; see README, Not built")
    nodes = lab.nodes()
    target = next((n for n in nodes if n["nodename"] == args.node), None)
    if not target:
        raise BallastError(f"unknown node {args.node}; nodes: {', '.join(n['nodename'] for n in nodes)}")
    if target["goal"] in PRIMARY_GOALS:
        info(f"{args.node} is already the primary")
        return 0
    if node_down(target):
        raise BallastError(f"{args.node} is not healthy (state {target['reported']}); refusing to promote it")
    old = lab.primary_of(nodes)
    if old and not node_down(old):
        info(f"note: primary {old['nodename']} is healthy; this is a planned switchover to {args.node}")
    elif old:
        p_lsn, s_lsn = lsn_to_int(old["lsn"]), lsn_to_int(target["lsn"])
        info(f"primary {old['nodename']} is down; {args.node} is {max(p_lsn - s_lsn, 0)} bytes behind its last "
             f"reported LSN")
    t0 = time.monotonic()
    # Same monitor call `pg_autoctl perform promotion` makes, so the state machine and its split-brain
    # protection still apply. We do our own wait: pg_autoctl's client-side wait expects the old primary to
    # report "demoted", which a dead primary never does, so it exits 12 after ~90 s even though the
    # promotion succeeded (found by chaos test F17).
    name = args.node.replace("'", "''")
    lab.psql(LAB_WITNESS, f"select pgautofailover.perform_promotion('default', '{name}')", db="pg_auto_failover")
    lab.wait_for(lambda: next((n for n in lab.nodes() if n["nodename"] == args.node
                               and n["reported"] in ("primary", "wait_primary")), None),
                 240, what=f"{args.node} to become primary")
    tli, lsn = timeline_start(lab, args.node)
    info(f"{args.node} is the new primary (timeline {tli}, started from LSN {lsn or 'unknown'}), "
         f"{time.monotonic() - t0:.1f}s after the promote command")
    return 0


def cmd_backup(args):
    lab = Lab(args.verbose)
    p = lab.primary()
    if not p:
        raise BallastError("no primary; cannot take a backup")
    t0 = time.monotonic()
    lab.exec(p["nodename"], "pgbackrest", "--stanza=ballast", f"--type={args.type}", "backup", timeout=1800)
    last = (pgbackrest_info(lab).get("backup") or [{}])[-1]
    info(f"{args.type} backup {last.get('label')} from {p['nodename']} in {time.monotonic() - t0:.1f}s")
    return 0


def scratch_psql(lab, sql, db="ballast", check=True):
    return lab.psql(LAB_WITNESS, sql, db=db, host="/tmp", port=SCRATCH_PORT, check=check)


def discard_scratch(lab):
    lab.sh(LAB_WITNESS, f"pg_ctl -D {SCRATCH} -m immediate stop >/dev/null 2>&1; rm -rf {SCRATCH}", check=False)


def cmd_restore(args):
    """PITR into a scratch instance on the witness, never over the running cluster (spec section 7)."""
    lab = Lab(args.verbose)
    if args.discard:
        discard_scratch(lab)
        info("scratch instance discarded")
        return 0
    if not args.target_time:
        raise BallastError("--target-time is required (e.g. '2026-11-17 14:03:00+00')")
    t0 = time.monotonic()
    discard_scratch(lab)
    step(f"pgbackrest restore --type=time --target='{args.target_time}' into {SCRATCH} on the witness")
    lab.exec(LAB_WITNESS, "pgbackrest", "--stanza=ballast", f"--pg1-path={SCRATCH}", "--type=time",
             f"--target={args.target_time}", "--target-action=promote", "--archive-mode=off", "restore", timeout=1800)
    opts = (f"-c port={SCRATCH_PORT} -c listen_addresses='' -c unix_socket_directories=/tmp -c ssl=off "
            "-c archive_mode=off -c synchronous_standby_names='' -c cluster_name=ballast-scratch "
            "-c logging_collector=off -c max_slot_wal_keep_size=-1")
    lab.exec(LAB_WITNESS, "pg_ctl", "-D", SCRATCH, "-w", "-t", "600", "-l", "/var/lib/ballast/scratch.log",
             "-o", opts, "start", timeout=700)
    lab.wait_for(lambda: scratch_psql(lab, "select not pg_is_in_recovery()", db="postgres", check=False) == "t",
                 300, what="scratch instance to finish recovery")
    amcheck = lab.exec(LAB_WITNESS, "pg_amcheck", "-h", "/tmp", "-p", str(SCRATCH_PORT), "-d", "ballast",
                       "--install-missing", check=False, timeout=900)
    tables = scratch_psql(lab, "select coalesce(string_agg(relname, ',' order by relname), '') "
                               "from pg_stat_user_tables")
    probe_rows = scratch_psql(lab, "select count(*) from ballast_probe", check=False)
    report = {
        "ok": amcheck.returncode == 0,
        "target_time": args.target_time,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime()),
        "duration_s": round(time.monotonic() - t0, 1),
        "pg_amcheck_rc": amcheck.returncode,
        "tables": [t for t in tables.split(",") if t],
        "probe_rows": int(probe_rows) if probe_rows.isdigit() else None,
        "kept_running": bool(args.keep),
    }
    lab.exec(LAB_WITNESS, "bash", "-c", f"cat > {RESTORE_REPORT}", input=json.dumps(report))
    if not args.keep:
        discard_scratch(lab)
    if args.json:
        print(json.dumps(report))
    else:
        info(f"restore {'PASS' if report['ok'] else 'FAIL'} in {report['duration_s']}s: tables {report['tables']}, "
             f"{report['probe_rows']} probe rows, pg_amcheck rc={report['pg_amcheck_rc']}")
        if args.keep:
            info(f"scratch instance running on the witness: psql -h /tmp -p {SCRATCH_PORT} -d ballast "
                 "(discard with `ballast restore --discard`)")
    return 0 if report["ok"] else 1


def notify_test(lab: Lab):
    before = len(lab.sink_messages())
    lab.exec(LAB_WITNESS, "python3", "/opt/ballast/bin/ballast-notifier", "--mode", "witness", "--test",
             "--node", LAB_WITNESS)
    got = [m["channel_type"] for m in lab.sink_messages()[before:] if m["alert"]["name"] == "BallastNotifyTest"]
    configured = [c["type"] for c in json.loads(lab._env().get("BALLAST_NOTIFY_JSON", "[]"))]
    for c in configured:
        info(f"    {c:9} {'delivered' if c in got else 'NOT DELIVERED'}")
    if sorted(got) != sorted(configured):
        raise BallastError("notify test: not every channel received the test message")


def cmd_notify(args):
    notify_test(Lab(args.verbose))
    return 0


AUDIT_SQL = """
select json_build_object(
  'ssl', current_setting('ssl'),
  'ssl_min_protocol_version', current_setting('ssl_min_protocol_version'),
  'password_encryption', current_setting('password_encryption'),
  'data_checksums', current_setting('data_checksums'),
  'archive_mode', current_setting('archive_mode'),
  'archive_command', current_setting('archive_command'),
  'max_slot_wal_keep_size', current_setting('max_slot_wal_keep_size'),
  'hba', (select json_agg(json_build_object('type', type, 'db', database, 'user', user_name,
            'address', address, 'netmask', netmask, 'method', auth_method)) from pg_hba_file_rules))
"""


def cmd_audit(args):
    lab = Lab(args.verbose)
    profile = lab._env().get("BALLAST_PROFILE", "lab")
    results = []

    def check(name, ok, detail="", lab_relaxed=False):
        level = "PASS" if ok else ("WARN" if lab_relaxed and profile == "lab" else "FAIL")
        results.append((level, name, detail))

    for node in LAB_DATA_NODES:
        try:
            a = json.loads(lab.psql(node, AUDIT_SQL))
        except BallastError as exc:
            check(f"{node}: reachable", False, str(exc).splitlines()[0])
            continue
        check(f"{node}: ssl on", a["ssl"] == "on")
        check(f"{node}: ssl_min_protocol_version TLSv1.3", a["ssl_min_protocol_version"] == "TLSv1.3",
              a["ssl_min_protocol_version"])
        check(f"{node}: password_encryption scram-sha-256", a["password_encryption"] == "scram-sha-256")
        check(f"{node}: data checksums", a["data_checksums"] == "on")
        check(f"{node}: WAL archiving to pgBackRest", a["archive_mode"] in ("on", "always")
              and "pgbackrest" in a["archive_command"], a["archive_command"])
        check(f"{node}: max_slot_wal_keep_size capped", a["max_slot_wal_keep_size"] not in ("-1", ""),
              a["max_slot_wal_keep_size"])
        for r in a["hba"] or []:
            if r["type"] in ("host", "hostssl", "hostnossl"):
                wide = r["address"] in ("all", "0.0.0.0", "::", "samenet") or (r["netmask"] in ("0.0.0.0", "::"))
                check(f"{node}: pg_hba {r['type']} {','.join(r['user'])} not open to the world", not wide,
                      f"{r['address']}/{r['netmask']}")
                check(f"{node}: pg_hba {','.join(r['user'])} not trust", r["method"] != "trust",
                      f"{r['type']} {r['address']} {r['method']}", lab_relaxed=True)
                check(f"{node}: pg_hba {','.join(r['user'])} requires TLS", r["type"] == "hostssl", r["type"])
            if r["type"] == "local" and r["method"] == "trust":
                check(f"{node}: local trust", False, "local all all trust", lab_relaxed=True)
    repo = lab.exec(LAB_WITNESS, "pgbackrest", "--stanza=ballast", "--output=json", "info", check=False).stdout
    try:
        cipher = json.loads(repo)[0]["repo"][0].get("cipher")
    except (json.JSONDecodeError, IndexError, KeyError):
        cipher = None
    check("backup repo 1 encrypted", cipher not in (None, "none"), str(cipher))
    worst = "PASS"
    for level, name, detail in results:
        info(f"{level:4}  {name}" + (f"  ({detail})" if detail and level != "PASS" else ""))
        if level == "FAIL":
            worst = "FAIL"
    info(f"\naudit ({profile} profile): {sum(1 for r in results if r[0] == 'FAIL')} fail, "
         f"{sum(1 for r in results if r[0] == 'WARN')} warn, {sum(1 for r in results if r[0] == 'PASS')} pass")
    return 1 if worst == "FAIL" else 0


SCENARIOS = {"smoke": "F01 or F02 or F03 or F07"}


def cmd_chaos(args):
    lab_env = Lab._env()
    if lab_env.get("BALLAST_PROFILE", "lab") != "lab":
        raise BallastError("chaos scenarios run against the lab profile only")
    expr = SCENARIOS.get(args.scenario, args.scenario if args.scenario != "all" else "")
    cmd = [sys.executable, "-m", "pytest", str(ROOT / "tests" / "chaos"), "-v", "-s", "-rA"]
    if expr:
        cmd += ["-k", expr]
    return subprocess.call(cmd, cwd=ROOT)


def cmd_lab_mode(args):
    inv = inventory_from(args)
    lab = Lab(args.verbose)
    lab.converge_modes({h: inv.desired_priority(h, args.mode) for h in LAB_DATA_NODES},
                       inv.protection_mode != "performance")
    lab.wait_stable(timeout=120, quiet=True)
    info(f"failover mode is now {failover_mode_of(lab.nodes())}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog="ballast", description=__doc__.splitlines()[0])
    ap.add_argument("-i", "--inventory", help=f"inventory file (default {DEFAULT_INVENTORY.relative_to(ROOT)})")
    ap.add_argument("--vault", help="vault file (YAML; ansible-vault encrypted files are accepted unchecked)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate", help="validate the inventory without touching any host").set_defaults(fn=cmd_validate)
    sub.add_parser("up", help="provision or converge the cluster (idempotent)").set_defaults(fn=cmd_up)
    p = sub.add_parser("down", help="stop the lab (lab profile only)")
    p.add_argument("--volumes", action="store_true", help="also delete data volumes")
    p.set_defaults(fn=cmd_down)
    p = sub.add_parser("status", help="monitor state, roles, lag, last backup, last restore test")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)
    sub.add_parser("switchover", help="planned role swap").set_defaults(fn=cmd_switchover)
    p = sub.add_parser("promote", help="promote a standby (manual failover)")
    p.add_argument("node")
    p.add_argument("--force", action="store_true", help="witness lost: promote without the monitor")
    p.add_argument("--i-have-fenced-the-old-primary", action="store_true")
    p.set_defaults(fn=cmd_promote)
    p = sub.add_parser("backup", help="on-demand backup from the primary")
    p.add_argument("type", nargs="?", default="diff", choices=["full", "diff", "incr"])
    p.set_defaults(fn=cmd_backup)
    p = sub.add_parser("restore", help="PITR into a scratch instance on the witness")
    p.add_argument("--target-time")
    p.add_argument("--keep", action="store_true", help="leave the scratch instance running for inspection")
    p.add_argument("--discard", action="store_true", help="stop and delete the scratch instance")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_restore)
    p = sub.add_parser("notify", help="notification commands")
    p.add_argument("action", choices=["test"])
    p.set_defaults(fn=cmd_notify)
    sub.add_parser("audit", help="security and configuration drift report").set_defaults(fn=cmd_audit)
    p = sub.add_parser("chaos", help="run a failure scenario (lab only): F01..F20, smoke, all")
    p.add_argument("scenario")
    p.set_defaults(fn=cmd_chaos)
    p = sub.add_parser("lab", help="lab-only helpers")
    lsub = p.add_subparsers(dest="lab_cmd", required=True)
    m = lsub.add_parser("mode", help="switch failover mode at runtime (lab override of the inventory)")
    m.add_argument("mode", choices=["manual", "auto"])
    m.set_defaults(fn=cmd_lab_mode)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except BallastError as exc:
        print(f"ballast: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
