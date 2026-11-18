"""Failure-mode matrix (spec section 11). One test per scenario ID.

Smoke subset (every PR): F01, F02, F03, F07. Full set adds the rest.
"""
import re
import time

import ballast


def other(node):
    return "db2" if node == "db1" else "db1"


def finish_probe(s, rec):
    s.lab.probe_stop(s.run_id)
    res = s.lab.probe_check(s.run_id)
    rec.update(acked=res["acked"], missing=res["missing_count"], max_write_gap_s=res["max_gap_s"])
    return res


def test_f01_primary_process_crash(scenario, record):
    """kill -9 postmaster: pg_autoctl restarts it; no failover; writes resume < 30 s, same primary."""
    s = scenario
    s.mode("auto")
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    s.kill_postmaster(p)
    acked = s.lab.probe_acked(s.run_id)
    s.lab.wait_for(lambda: s.lab.probe_acked(s.run_id) > acked + 50, 60, what="writes to resume")
    time.sleep(3)
    res = finish_probe(s, record)
    record["primary_after"] = s.lab.primary()["nodename"]
    assert res["missing_count"] == 0
    assert record["primary_after"] == p, "no failover expected"
    assert res["max_gap_s"] < 30


def test_f02_primary_host_lost_auto(scenario, record):
    """docker kill primary (auto mode): monitor promotes the standby; writes < 60 s; 0 rows lost."""
    s = scenario
    s.mode("auto")
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    t0 = time.monotonic()
    s.lab.kill(p)
    s.lab.wait_for(lambda: (lambda n: n and n["nodename"] == other(p) and n["reported"] in ("primary", "wait_primary"))(
        s.lab.primary()), 180, what="standby promotion")
    record["promotion_s"] = round(time.monotonic() - t0, 1)
    acked = s.lab.probe_acked(s.run_id)
    s.lab.wait_for(lambda: s.lab.probe_acked(s.run_id) > acked + 50, 60, what="writes to resume")
    res = finish_probe(s, record)
    assert res["missing_count"] == 0, f"acknowledged rows lost: {res['missing_sample']}"
    assert res["max_gap_s"] < 60


def test_f03_standby_host_lost(scenario, record):
    """docker kill standby: primary enters wait_primary, sync dropped; writes never block > 5 s;
    BallastSyncDegraded fires."""
    s = scenario
    s.mode("auto")
    p, sb = s.lab.primary()["nodename"], s.lab.standby()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    t0 = time.monotonic()
    s.lab.kill(sb)
    s.lab.wait_for(lambda: next(n for n in s.lab.nodes() if n["nodename"] == p)["reported"] == "wait_primary",
                   120, what="wait_primary")
    record["wait_primary_after_s"] = round(time.monotonic() - t0, 1)
    record["sync_degraded_alert_s"] = round(s.wait_message("BallastSyncDegraded", timeout=120)
                                            + record["wait_primary_after_s"], 1)
    res = finish_probe(s, record)
    assert res["missing_count"] == 0
    assert res["max_gap_s"] <= 5, (f"writes blocked {res['max_gap_s']} s waiting for the dead sync standby "
                                   f"(monitor needed {record['wait_primary_after_s']} s to drop sync)")


def test_f04_witness_lost(scenario, record):
    """docker kill witness: no role change, failover disabled; writes continue; BallastMonitorDown fires."""
    s = scenario
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    s.lab.kill(ballast.LAB_WITNESS)
    record["monitor_down_alert_s"] = round(s.wait_message("BallastMonitorDown", timeout=120), 1)
    res = finish_probe(s, record)
    s.lab.start(ballast.LAB_WITNESS)
    s.lab.wait_stable(timeout=180, quiet=True)
    record["primary_after"] = s.lab.primary()["nodename"]
    assert res["missing_count"] == 0
    assert res["max_gap_s"] < 2, "writes must not stall when only the witness is lost"
    assert record["primary_after"] == p


def test_f06_primary_standby_link_cut(scenario, record):
    """iptables drop db1<->db2, monitor reachable: primary stays, sync dropped, no promotion."""
    s = scenario
    s.mode("auto")
    p, sb = s.lab.primary()["nodename"], s.lab.standby()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    ip = {"db1": "10.77.0.11", "db2": "10.77.0.12"}
    s.lab.partition(p, only=[ip[sb]])
    time.sleep(60)
    nodes = {n["nodename"]: n for n in s.lab.nodes()}
    record["states_during_cut"] = {k: f"{v['reported']}/{v['goal']}" for k, v in nodes.items()}
    s.lab.heal_partition(p)
    res = finish_probe(s, record)
    assert nodes[p]["goal"] in ballast.PRIMARY_GOALS, "primary must keep its role"
    assert res["missing_count"] == 0
    acked_rate = res["acked"] / 60
    assert acked_rate > 20, "writes must continue during the cut"


def test_f07_planned_switchover(scenario, record):
    """ballast switchover: roles swap; write gap < 10 s; 0 rows lost."""
    s = scenario
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    t0 = time.monotonic()
    assert ballast.main(["switchover"]) == 0
    record["switchover_cmd_s"] = round(time.monotonic() - t0, 1)
    time.sleep(3)
    res = finish_probe(s, record)
    record["primary_after"] = s.lab.primary()["nodename"]
    assert record["primary_after"] == other(p)
    assert res["missing_count"] == 0
    assert res["max_gap_s"] < 10


def test_f08_old_primary_rejoins(scenario, record):
    """After F02, docker start the old primary: pg_rewind, rejoins as standby, streaming < 5 min."""
    s = scenario
    s.mode("auto")
    p = s.lab.primary()["nodename"]
    s.lab.kill(p)
    s.lab.wait_for(lambda: (lambda n: n and n["nodename"] == other(p))(s.lab.primary()), 180, what="failover")
    s.lab.psql(other(p), "checkpoint")  # diverge a little so rewind has work to do
    t0 = time.monotonic()
    s.lab.start(p)
    s.lab.wait_stable(timeout=300, quiet=True)
    record["rejoin_s"] = round(time.monotonic() - t0, 1)
    logs = s.lab.compose("logs", "--no-color", "--since", "6m", p).stdout
    record["used_pg_rewind"] = "pg_rewind" in logs
    record["checksums"] = s.lab.psql(p, "show data_checksums")
    assert s.lab.standby()["nodename"] == p
    assert record["rejoin_s"] < 300
    assert record["checksums"] == "on"


def test_f14_logical_error_pitr(scenario, record):
    """DROP TABLE replicates; PITR to T-1 s restores it in a scratch instance on the witness."""
    s = scenario
    p = s.lab.primary()["nodename"]
    s.lab.psql(p, "drop table if exists precious; create table precious as select g as id from generate_series(1, 1000) g",
               db="ballast")
    time.sleep(2)
    t_before = s.lab.psql(p, "select (now() - interval '1 second')::text")
    time.sleep(2)
    s.lab.psql(p, "drop table precious", db="ballast")
    seg = s.lab.psql(p, "select pg_walfile_name(pg_current_wal_lsn())")
    s.lab.psql(p, "select pg_switch_wal()")
    s.lab.wait_for(lambda: s.lab.psql(p, "select coalesce(last_archived_wal, '') from pg_stat_archiver") >= seg,
                   120, what="WAL archived")
    t0 = time.monotonic()
    rc = ballast.main(["restore", "--target-time", t_before, "--keep"])
    record["restore_s"] = round(time.monotonic() - t0, 1)
    try:
        rows = ballast.scratch_psql(s.lab, "select count(*) from precious", check=False)
    finally:
        ballast.main(["restore", "--discard"])
    record["rows_recovered"] = rows
    assert rc == 0, "restore or pg_amcheck failed"
    assert rows == "1000"


def test_f17_primary_lost_manual_mode(scenario, record):
    """docker kill primary (manual mode): notification on all channels < 90 s; no promotion without
    the command; writes < 60 s after `ballast promote`; 0 rows lost."""
    s = scenario
    s.mode("manual")
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    t0 = time.monotonic()
    s.lab.kill(p)
    record["notified_all_channels_s"] = round(s.wait_message("BallastPrimaryUnreachable", timeout=150), 1)
    msg = s.messages("BallastPrimaryUnreachable")[0]
    record["message"] = msg["text"]
    # Hold for 90 s after the kill: nothing may promote on its own.
    while time.monotonic() - t0 < 90:
        time.sleep(5)
    record["promoted_on_its_own"] = any(n["nodename"] == other(p) and n["goal"] in ballast.PRIMARY_GOALS
                                       for n in s.lab.nodes())
    t1 = time.monotonic()
    assert ballast.main(["promote", other(p)]) == 0
    acked = s.lab.probe_acked(s.run_id)
    s.lab.wait_for(lambda: s.lab.probe_acked(s.run_id) > acked, 120, interval=0.5, what="writes after promote")
    record["writes_after_promote_s"] = round(time.monotonic() - t1, 1)
    record["failover_message_s"] = round(s.wait_message("BallastFailoverOccurred", timeout=60), 1)
    res = finish_probe(s, record)
    assert record["notified_all_channels_s"] < 90
    assert f"ballast promote {other(p)}" in record["message"]
    assert not record["promoted_on_its_own"]
    assert record["writes_after_promote_s"] < 60
    assert res["missing_count"] == 0


def test_f18_network_blip_manual_mode(scenario, record):
    """30 s iptables drop on the primary (manual mode): alert then resolved; no role change;
    writes resume without operator action; self-demotion behaviour recorded."""
    s = scenario
    s.mode("manual")
    p = s.lab.primary()["nodename"]
    s.lab.probe_start(s.run_id)
    time.sleep(3)
    s.lab.partition(p)
    time.sleep(30)
    states = []
    s.lab.heal_partition(p)
    t_heal = time.monotonic()
    acked = s.lab.probe_acked(s.run_id)
    try:
        s.lab.wait_for(lambda: s.lab.probe_acked(s.run_id) > acked + 50, 120, what="writes to resume on their own")
        record["writes_resumed_after_heal_s"] = round(time.monotonic() - t_heal, 1)
    except ballast.BallastError:
        record["writes_resumed_after_heal_s"] = None
    for _ in range(20):
        states.append({n["nodename"]: f"{n['reported']}/{n['goal']}" for n in s.lab.nodes()})
        if s.lab.is_stable(s.lab.nodes()):
            break
        time.sleep(3)
    record["states_after_heal"] = states[-1]
    logs = s.lab.compose("logs", "--no-color", "--since", "3m", p).stdout
    # The keeper logs "we're not in a network partition, continuing" while it still sees a walsender.
    record["self_demoted"] = bool(re.search(r"(?<!not )in a network partition", logs))
    record["alert_fired"] = bool(s.messages("BallastPrimaryUnreachable"))
    record["alert_resolved"] = bool(s.messages("BallastPrimaryUnreachable", "resolved"))
    res = finish_probe(s, record)
    assert s.lab.primary()["nodename"] == p, "no role change expected"
    assert record["writes_resumed_after_heal_s"] is not None
    assert res["missing_count"] == 0
    if record["alert_fired"]:
        assert record["alert_resolved"], "a fired alert must be followed by a resolved message"
