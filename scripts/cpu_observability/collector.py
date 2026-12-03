#!/usr/bin/env python3
"""Bounded, read-only CPU observation; never changes workload or CPU policy."""
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

SCHEMA_VERSION = 1
MAX_PROCESSES = 8192
MAX_CGROUPS = 128
MAX_CGROUP_DEPTH = 16
MAX_RECORD_BYTES = 1024 * 1024
CPU_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
CGROUP_STAT_FIELDS = ("usage_usec", "user_usec", "system_usec", "nr_periods", "nr_throttled", "throttled_usec", "nr_bursts", "burst_usec")
OWN_LOG_RE = re.compile(r"^(samples|events)-(\d{4}-\d{2}-\d{2})(?:-(\d{4}))?\.jsonl$")
KNOWN_CGROUPS = (
    "/", "/system.slice", "/go100.slice", "/go100.slice/go100-research.slice",
    "/system.slice/go100-background.service", "/system.slice/pgbouncer.service",
    "/system.slice/postgresql@16-main.service", "/system.slice/cron.service",
    "/system.slice/aads-pipeline-runner.service", "/go100-observability.slice",
    "/go100-observability.slice/go100-cpu-observer.service",
    "/system.slice/go100-cpu-observer.service", "/system.slice/aads-cpu-observer.service",
)
JOB_ALLOWLIST = {
    "go100_background_runner.py": "background_runner",
    "collect_stock_price_snapshot.py": "price_snapshot_collector",
    "collect_kiwoom_stock_price_snapshot.py": "price_snapshot_collector",
    "collect_kiwoom_strength.py": "strength_collector",
    "collect_kis_strength.py": "strength_collector",
    "go100_cpu_guard.py": "cpu_guard",
    "cpu_guard.py": "cpu_guard",
    "collect_momentum.py": "momentum_collector",
    "collect_momentum_data.py": "momentum_collector",
    "materialize_mtf_bars.py": "mtf_materializer",
    "intraday_minute_gap_heal.py": "minute_gap_heal",
    "pytest": "test_runner", "py.test": "test_runner", "codex": "coding_agent",
}


def _finite(value):
    return math.isfinite(float(value))


def process_family(comm):
    """Return only a fixed enum. Raw comm is never included in returned data."""
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", comm):
        return "python"
    return {"postgres": "postgresql", "pgbouncer": "pgbouncer", "cron": "cron",
            "sshd": "ssh", "ssh": "ssh", "bash": "shell", "dash": "shell",
            "sh": "shell", "node": "node", "codex": "coding_agent",
            "systemd": "systemd", "uvicorn": "python"}.get(comm, "other")


def classify_argv(raw):
    """In-memory classification only. Never returns argv or argument values."""
    for arg in raw.split(b"\0")[:8]:
        if not arg or arg.startswith(b"-"):
            continue
        name = arg.rsplit(b"/", 1)[-1]
        try:
            name = name.decode("ascii")
        except UnicodeDecodeError:
            continue
        if name in JOB_ALLOWLIST:
            return JOB_ALLOWLIST[name]
    return "unknown"


def parse_proc_stat(text):
    left, right = text.find("("), text.rfind(")")
    if left < 1 or right <= left:
        raise ValueError("invalid process stat")
    fields = text[right + 1:].split()
    if len(fields) < 20:
        raise ValueError("short process stat")
    pid, ppid = int(text[:left].strip()), int(fields[1])
    ticks, start = int(fields[11]) + int(fields[12]), int(fields[19])
    if pid <= 0 or ppid < 0 or ticks < 0 or start < 0:
        raise ValueError("negative process counter")
    return {"pid": pid, "ppid": ppid, "start_ticks": start,
            "cpu_ticks": ticks, "process_family": process_family(text[left + 1:right])}


def parse_cpu_stat(text):
    lines = text.splitlines()
    aggregate = next((line.split() for line in lines if line.startswith("cpu ")), None)
    if aggregate is None or len(aggregate) < 9:
        raise ValueError("missing CPU counters")
    # Guest counters are already included in user/nice; never add them again.
    ticks = [int(value) for value in aggregate[1:9]]
    cpus = sum(bool(re.match(r"^cpu\d+\s", line)) for line in lines)
    if cpus <= 0 or any(value < 0 for value in ticks):
        raise ValueError("invalid CPU counters")
    return {"ticks": ticks, "logical_cpus": cpus}


def parse_psi(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        row = {}
        for token in parts[1:]:
            key, sep, value = token.partition("=")
            if not sep or key not in ("avg10", "avg60", "avg300", "total"):
                continue
            number = int(value) if key == "total" else float(value)
            if not _finite(number) or number < 0 or (key != "total" and number > 100):
                raise ValueError("invalid pressure counter")
            row[key] = number
        if set(row) == {"avg10", "avg60", "avg300", "total"}:
            result[parts[0]] = row
    return result


def calculate_cpu_delta(previous, current, elapsed_s, clock_ticks=100):
    result = {"valid": False, "invalid_reasons": [], "logical_cpus": current["logical_cpus"],
              "tick_delta": None, "total_ticks": None, "expected_ticks": None, "tick_ratio": None,
              "execution_pct": None, "idle_pct": None, "iowait_pct": None, "steal_pct": None,
              "counter_execution_pct": None, "physical_capacity_verified": False,
              "capacity_basis": "kernel_logical_cpu_counters"}
    if previous is None:
        result["invalid_reasons"].append("warmup")
        return result
    reasons = result["invalid_reasons"]
    if not _finite(elapsed_s) or elapsed_s <= 0 or clock_ticks <= 0:
        reasons.append("invalid_interval")
        return result
    if previous["logical_cpus"] != current["logical_cpus"]:
        reasons.append("logical_cpu_count_changed")
    if previous.get("boot_id") != current.get("boot_id"):
        reasons.append("boot_id_changed")
    delta = [right - left for left, right in zip(previous["ticks"], current["ticks"])]
    if len(delta) != 8:
        reasons.append("invalid_counter_shape")
        return result
    result["tick_delta"] = dict(zip(CPU_FIELDS, delta))
    total = sum(delta)
    expected = elapsed_s * current["logical_cpus"] * clock_ticks
    result["total_ticks"], result["expected_ticks"] = total, round(expected, 6)
    if any(value < 0 for value in delta):
        reasons.append("negative_counter_delta")
    if total <= 0 or expected <= 0:
        reasons.append("invalid_tick_denominator")
    else:
        ratio = total / expected
        result["tick_ratio"] = round(ratio, 6)
        if not any(value < 0 for value in delta):
            result["counter_execution_pct"] = round(100 * sum(delta[i] for i in (0, 1, 2, 5, 6)) / total, 4)
        if not 0.90 <= ratio <= 1.10:
            reasons.append("tick_denominator_mismatch")
    if not reasons:
        result["valid"] = True
        result["execution_pct"] = round(100 * sum(delta[i] for i in (0, 1, 2, 5, 6)) / total, 4)
        for key, index in (("idle_pct", 3), ("iowait_pct", 4), ("steal_pct", 7)):
            result[key] = round(100 * delta[index] / total, 4)
    return result


def calculate_process_delta(previous, current, elapsed_s, logical_cpus, host_valid=True, clock_ticks=100):
    row = {"valid": False, "invalid_reason": None, "cpu_tick_delta": None,
           "observed_interval_s": None, "cpu_one_logical_pct": None, "cpu_host_pct": None}
    if previous is None:
        row["invalid_reason"] = "new_process_or_warmup"
    elif (previous["pid"], previous["start_ticks"]) != (current["pid"], current["start_ticks"]):
        row["invalid_reason"] = "process_identity_changed"
    elif not _finite(elapsed_s) or elapsed_s <= 0 or logical_cpus <= 0 or clock_ticks <= 0:
        row["invalid_reason"] = "invalid_interval"
    elif current["cpu_ticks"] < previous["cpu_ticks"]:
        row["invalid_reason"] = "negative_counter_delta"
    else:
        delta = current["cpu_ticks"] - previous["cpu_ticks"]
        pct = 100 * delta / (clock_ticks * elapsed_s)
        row.update(valid=True, cpu_tick_delta=delta, observed_interval_s=round(elapsed_s, 6),
                   cpu_one_logical_pct=round(pct, 4),
                   cpu_host_pct=round(pct / logical_cpus, 4) if host_valid else None)
    return row


def parse_cpu_max(text):
    quota, period = text.split()
    period = int(period)
    value = None if quota == "max" else int(quota)
    if period <= 0 or (value is not None and value <= 0):
        raise ValueError("invalid quota")
    return {"quota_us": value, "period_us": period,
            "quota_cores": None if value is None else value / period}


def parse_cgroup_stat(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in CGROUP_STAT_FIELDS:
            value = int(parts[1])
            if value < 0:
                raise ValueError("negative cgroup counter")
            result[parts[0]] = value
    return result


def parse_v1_cpu_max(quota_text, period_text):
    quota, period = int(quota_text.strip()), int(period_text.strip())
    if period <= 0 or (quota != -1 and quota <= 0):
        raise ValueError("invalid v1 quota")
    return {"quota_us": None if quota == -1 else quota, "period_us": period,
            "quota_cores": None if quota == -1 else quota / period}


def parse_v1_cgroup_stat(text, usage_ns=None):
    """Normalize v1 ns counters into the same microsecond schema as v2."""
    raw = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("nr_periods", "nr_throttled", "throttled_time"):
            value = int(parts[1])
            if value < 0:
                raise ValueError("negative v1 counter")
            raw[parts[0]] = value
    result = {key: raw[key] for key in ("nr_periods", "nr_throttled") if key in raw}
    if "throttled_time" in raw:
        result["throttled_usec"] = raw["throttled_time"] // 1000
    if usage_ns is not None:
        value = int(str(usage_ns).strip())
        if value < 0:
            raise ValueError("negative v1 accounting counter")
        result["usage_usec"] = value // 1000
    return result


def parse_cgroup_membership(text):
    cpu, cpuacct = None, None
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3 or not cgroup_ancestors(parts[2]):
            continue
        if parts[0] == "0" and parts[1] == "":
            return {"version": 2, "cpu_path": parts[2], "cpuacct_path": parts[2]}
        controllers = set(parts[1].split(","))
        if "cpu" in controllers:
            cpu = parts[2]
        if "cpuacct" in controllers:
            cpuacct = parts[2]
    if cpu is not None or cpuacct is not None:
        return {"version": 1, "cpu_path": cpu, "cpuacct_path": cpuacct}
    return {"version": None, "cpu_path": None, "cpuacct_path": None}


def calculate_cgroup_delta(previous, current, elapsed_s, logical_cpus, host_valid=True):
    result = {"delta_valid": False, "delta_invalid_reason": None, "cpu_stat_delta": None,
              "cpu_one_logical_pct": None, "cpu_host_pct": None, "throttled_period_ratio": None}
    if previous is None:
        result["delta_invalid_reason"] = "warmup_or_new_cgroup"
    elif (previous["inode"], previous["device"]) != (current["inode"], current["device"]):
        result["delta_invalid_reason"] = "cgroup_identity_changed"
    elif previous.get("cpuacct_identity") != current.get("cpuacct_identity"):
        result["delta_invalid_reason"] = "accounting_cgroup_identity_changed"
    elif not _finite(elapsed_s) or elapsed_s <= 0:
        result["delta_invalid_reason"] = "invalid_interval"
    else:
        keys = set(previous["cpu_stat"]).intersection(current["cpu_stat"])
        delta = {key: current["cpu_stat"][key] - previous["cpu_stat"][key] for key in keys}
        if any(value < 0 for value in delta.values()):
            result["delta_invalid_reason"] = "negative_counter_delta"
        elif "usage_usec" not in delta and not {"nr_periods", "nr_throttled"}.issubset(delta):
            result["delta_invalid_reason"] = "missing_counter_scope"
        else:
            result["delta_valid"] = True
            result["cpu_stat_delta"] = delta
            if "usage_usec" in delta:
                pct = 100 * delta["usage_usec"] / (elapsed_s * 1_000_000)
                result["cpu_one_logical_pct"] = round(pct, 4)
                result["cpu_host_pct"] = round(pct / logical_cpus, 4) if host_valid and logical_cpus > 0 else None
            periods, throttled = delta.get("nr_periods", 0), delta.get("nr_throttled", 0)
            if periods > 0 and 0 <= throttled <= periods:
                result["throttled_period_ratio"] = round(throttled / periods, 6)
    return result


def cgroup_ancestors(path):
    if not path.startswith("/") or ".." in path.split("/") or any(ord(c) < 32 for c in path) or len(path) > 512:
        return []
    current = path.rstrip("/") or "/"
    paths = []
    while len(paths) < MAX_CGROUP_DEPTH:
        paths.append(current)
        if current == "/":
            break
        current = current.rpartition("/")[0] or "/"
    if paths[-1] != "/":
        paths.append("/")
    return paths


class EventDetector:
    """Observation events only; no automatic workload or policy action."""
    def __init__(self, sustain=3, cooldown_s=300):
        self.sustain = sustain
        self.cooldown_s = cooldown_s
        self.states = {}

    def update(self, sample):
        observations = {}
        cpu = sample["cpu"]
        observations["high_cpu"] = (cpu.get("execution_pct") if cpu.get("valid") else None, 85.0, 75.0, "high_cpu", None)
        pressure = sample.get("psi", {}).get("cpu", {}).get("some", {}).get("avg60")
        observations["cpu_pressure"] = (pressure, 20.0, 10.0, "cpu_pressure", None)
        for group in sample.get("cgroups", []):
            observations["cgroup_throttling:" + group["path"]] = (group.get("throttled_period_ratio"), 0.5, 0.25, "cgroup_throttling", group["path"])
        # Bound state to the current bounded group set plus the two host keys.
        for missing in set(self.states) - set(observations):
            del self.states[missing]
        events = []
        now = sample["monotonic_s"]
        for key, (value, high, low, name, group_path) in observations.items():
            state = self.states.setdefault(key, {"active": False, "high_count": 0, "low_count": 0, "last_event": None})
            if value is None or not _finite(value):
                state["high_count"] = state["low_count"] = 0
                continue
            state["high_count"] = state["high_count"] + 1 if value >= high else 0
            state["low_count"] = state["low_count"] + 1 if value < low else 0
            transition = None
            if not state["active"] and state["high_count"] >= self.sustain:
                state["active"] = True
                transition = "activated"
            elif state["active"] and state["low_count"] >= self.sustain:
                state["active"] = False
                transition = "cleared"
            elif state["active"] and value >= high and state["last_event"] is not None and now - state["last_event"] >= self.cooldown_s:
                transition = "ongoing"
            if transition:
                state["last_event"] = now
                event = {"schema_version": SCHEMA_VERSION, "type": "event", "timestamp_utc": sample["timestamp_utc"],
                         "monotonic_s": now, "event": name, "key": key, "transition": transition,
                         "consecutive_samples": state["low_count"] if transition == "cleared" else state["high_count"],
                         "evidence": {"value": value, "activate_at": high, "clear_below": low,
                                      "cpu_denominator_valid": bool(cpu.get("valid"))}, "automatic_action": False}
                if group_path is not None:
                    event["cgroup_path"] = group_path
                events.append(event)
        return events


class Collector:
    def __init__(self, proc_root="/proc", cgroup_root="/sys/fs/cgroup", clock=time.monotonic,
                 wall_clock=lambda: dt.datetime.now(dt.timezone.utc), clock_ticks=None,
                 max_processes=MAX_PROCESSES, max_cgroups=MAX_CGROUPS):
        self.proc_root, self.cgroup_root = Path(proc_root), Path(cgroup_root)
        self.clock, self.wall_clock = clock, wall_clock
        self.clock_ticks = clock_ticks if clock_ticks is not None else os.sysconf("SC_CLK_TCK")
        self.max_processes, self.max_cgroups = max_processes, max_cgroups
        combined = [self.cgroup_root / name for name in ("cpu,cpuacct", "cpuacct,cpu")]
        self.cpu_mount = next((path for path in [self.cgroup_root / "cpu"] + combined if path.is_dir()), None)
        self.cpuacct_mount = next((path for path in [self.cgroup_root / "cpuacct"] + combined if path.is_dir()), None)
        if (self.cgroup_root / "cgroup.controllers").exists() or (self.cgroup_root / "cpu.max").exists():
            self.cgroup_version = 2
        elif self.cpu_mount is not None or self.cpuacct_mount is not None:
            self.cgroup_version = 1
        elif (self.cgroup_root / "cpu.cfs_quota_us").exists():
            self.cgroup_version = 1
            self.cpu_mount = self.cpuacct_mount = self.cgroup_root
        else:
            self.cgroup_version = None
        self.accounting_scope_mismatches = set()
        self.previous_host = None
        self.previous_processes = {}
        self.previous_cgroups = {}
        self.events = EventDetector()
        self.sequence = 0
        self.previous_write = {"elapsed_s": None, "process_time_s": None}
        hostname = os.uname().nodename
        self.host_identity = {"hostname": hostname if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", hostname) else None,
                              "hostname_sha256": hashlib.sha256(hostname.encode()).hexdigest(), "machine_id_sha256": None}
        try:
            raw_id = self._read(Path("/etc/machine-id"), 128).strip()
            if re.fullmatch(r"[a-fA-F0-9]{32}", raw_id):
                self.host_identity["machine_id_sha256"] = hashlib.sha256(raw_id.encode()).hexdigest()
        except OSError:
            pass

    @staticmethod
    def _read(path, limit=65536):
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", errors="replace")

    def _optional_psi(self, path):
        try:
            return parse_psi(self._read(path, 4096))
        except (OSError, ValueError):
            return {}

    def _host(self):
        host = parse_cpu_stat(self._read(self.proc_root / "stat"))
        host["monotonic_s"] = self.clock()
        try:
            value = self._read(self.proc_root / "sys/kernel/random/boot_id", 128).strip()
            host["boot_id"] = value if re.fullmatch(r"[a-fA-F0-9-]{36}", value) else None
        except OSError:
            host["boot_id"] = None
        return host

    def _processes(self, deadline):
        rows, errors, examined, truncated = {}, 0, 0, False
        with os.scandir(self.proc_root) as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                if examined >= self.max_processes or self.clock() > deadline:
                    truncated = True
                    break
                examined += 1
                try:
                    row = parse_proc_stat(self._read(Path(entry.path) / "stat", 4096))
                    if row["pid"] != int(entry.name):
                        raise ValueError("process path identity mismatch")
                    row["monotonic_s"] = self.clock()
                    rows[(row["pid"], row["start_ticks"])] = row
                except (OSError, ValueError, IndexError):
                    errors += 1
        return rows, {"processes_examined": examined, "process_stat_errors": errors, "process_scan_truncated": truncated}

    def _cgroup_membership(self, pid):
        try:
            result = parse_cgroup_membership(self._read(self.proc_root / str(pid) / "cgroup", 4096))
            if self.cgroup_version is None:
                self.cgroup_version = result["version"]
            return result
        except OSError:
            return {"version": None, "cpu_path": None, "cpuacct_path": None}

    def _cgroup_path(self, pid):
        return self._cgroup_membership(pid)["cpu_path"]

    def _attribute(self, row, current_processes, sample_start):
        result = {key: row[key] for key in ("pid", "start_ticks", "ppid", "process_family")}
        result["sample_offset_s"] = round(row["monotonic_s"] - sample_start, 6)
        parent = next((p for p in current_processes.values() if p["pid"] == row["ppid"]), None)
        result["parent_start_ticks"] = parent["start_ticks"] if parent else None
        result.update(job_kind="unknown", argv_sha256=None, cgroup_path=None, ancestor_cgroup_paths=[], attribution_valid=False)
        result["service_unit"] = None
        path = self.proc_root / str(row["pid"])
        try:
            check = parse_proc_stat(self._read(path / "stat", 4096))
            if check["start_ticks"] != row["start_ticks"]:
                return result
            try:
                with open(path / "cmdline", "rb") as handle:
                    raw = handle.read(8193)
                result["job_kind"] = "cpu_observability" if row["pid"] == os.getpid() else classify_argv(raw[:8192])
                result["argv_sha256"] = hashlib.sha256(raw[:8192]).hexdigest() if raw else None
                result["argv_hash_truncated"] = len(raw) > 8192
            except OSError:
                pass
            membership = self._cgroup_membership(row["pid"])
            group = membership["cpu_path"]
            after = parse_proc_stat(self._read(path / "stat", 4096))
            if after["start_ticks"] != row["start_ticks"]:
                result.update(job_kind="unknown", argv_sha256=None)
                return result
            result["cgroup_path"] = group
            result["cgroup_version"] = membership["version"]
            result["cpuacct_cgroup_path"] = membership["cpuacct_path"]
            if membership["version"] == 1 and group != membership["cpuacct_path"]:
                self.accounting_scope_mismatches.update(cgroup_ancestors(group) if group else [])
            result["ancestor_cgroup_paths"] = cgroup_ancestors(group) if group else []
            result["service_unit"] = next((part for path_part in result["ancestor_cgroup_paths"]
                for part in [path_part.rsplit("/", 1)[-1]] if part.endswith(".service")
                and re.fullmatch(r"[A-Za-z0-9_@.\\:-]{1,200}", part)), None)
            result["attribution_valid"] = True
        except (OSError, ValueError, IndexError):
            pass
        return result

    def _group(self, group_path):
        if self.cgroup_version == 1:
            return self._group_v1(group_path)
        path = self.cgroup_root / group_path.lstrip("/")
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid cgroup path")
        counters = parse_cgroup_stat(self._read(path / "cpu.stat", 4096))
        quota = None
        try:
            quota = parse_cpu_max(self._read(path / "cpu.max", 256))
        except (OSError, ValueError):
            pass
        return {"path": group_path, "version": 2, "inode": info.st_ino, "device": info.st_dev,
                "cpu_stat": counters, "cpu_max": quota, "monotonic_s": self.clock(),
                "psi": self._optional_psi(path / "cpu.pressure"),
                "psi_supported": True,
                "scope_note": "Counters include descendants; shared ancestor quota is not an exclusive job allocation."}

    def _group_v1(self, group_path):
        if self.cpu_mount is None:
            raise OSError(2, "CPU controller mount unavailable")
        path = self.cpu_mount / group_path.lstrip("/")
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid v1 cgroup path")
        quota = parse_v1_cpu_max(self._read(path / "cpu.cfs_quota_us", 128), self._read(path / "cpu.cfs_period_us", 128))
        stat_text = self._read(path / "cpu.stat", 4096)
        usage_ns, accounting_identity = None, None
        scope_matches = group_path not in self.accounting_scope_mismatches
        if self.cpuacct_mount is not None and scope_matches:
            account_path = self.cpuacct_mount / group_path.lstrip("/")
            try:
                account_info = account_path.stat()
                accounting_identity = [account_info.st_dev, account_info.st_ino]
                usage_ns = self._read(account_path / "cpuacct.usage", 128)
            except OSError:
                pass
        counters = parse_v1_cgroup_stat(stat_text, usage_ns)
        return {"path": group_path, "version": 1, "inode": info.st_ino, "device": info.st_dev,
                "cpu_stat": counters, "cpu_max": quota, "monotonic_s": self.clock(),
                "psi": {}, "psi_supported": False, "cpuacct_identity": accounting_identity,
                "usage_scope_matches_quota": scope_matches and usage_ns is not None,
                "controller_membership_equivalence_verified": accounting_identity == [info.st_dev, info.st_ino],
                "accounting_available": usage_ns is not None,
                "scope_note": "CPU quota/throttle is the CPU hierarchy; accounting requires the corresponding cpuacct scope. Ancestor quotas are shared; group PSI is unsupported on v1."}

    def _memory(self):
        allowed = {"MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree", "Cached", "Buffers", "Dirty", "Writeback"}
        result = {}
        try:
            for line in self._read(self.proc_root / "meminfo").splitlines():
                name, sep, values = line.partition(":")
                if sep and name in allowed:
                    parts = values.split()
                    number = int(parts[0])
                    if number >= 0 and len(parts) > 1 and parts[1] == "kB":
                        result[name + "_bytes"] = number * 1024
        except (OSError, ValueError, IndexError):
            pass
        return result

    def _load(self):
        try:
            values = self._read(self.proc_root / "loadavg", 256).split()
            loads = [float(value) for value in values[:3]]
            running, total = map(int, values[3].split("/"))
            if len(loads) == 3 and all(_finite(value) and value >= 0 for value in loads) and 0 <= running <= total:
                return {"one_min": loads[0], "five_min": loads[1], "fifteen_min": loads[2], "runnable": running, "entities": total}
        except (OSError, ValueError, IndexError):
            pass
        return {}

    def sample(self, interval_s=10, scheduled_time=None):
        start, own_cpu_start = self.clock(), time.process_time()
        timestamp = self.wall_clock()
        host = self._host()
        elapsed = host["monotonic_s"] - self.previous_host["monotonic_s"] if self.previous_host else None
        cpu = calculate_cpu_delta(self.previous_host, host, elapsed, self.clock_ticks)
        # Limit process scan duration; report truncation, never hide it.
        processes, scan_info = self._processes(start + min(2.0, max(0.1, interval_s * 0.4)))
        process_scan_finished = self.clock()
        candidates = []
        new_count, invalid_count = 0, 0
        for identity, row in processes.items():
            previous = self.previous_processes.get(identity)
            span = row["monotonic_s"] - previous["monotonic_s"] if previous else None
            delta = calculate_process_delta(previous, row, span, host["logical_cpus"], cpu["valid"], self.clock_ticks)
            if not delta["valid"]:
                new_count += previous is None
                invalid_count += previous is not None
                continue
            candidates.append((delta["cpu_one_logical_pct"], row, delta))
        candidates.sort(key=lambda value: (-value[0], value[1]["pid"]))
        top = []
        self.accounting_scope_mismatches = set()
        for _, row, delta in candidates[:20]:
            item = self._attribute(row, processes, start)
            item.update(delta)
            top.append(item)
        group_paths = []
        # Top-process ancestors first so configured known groups cannot crowd them out.
        own_group = self._cgroup_path(os.getpid())
        own_membership = self._cgroup_membership(os.getpid())
        if own_membership["version"] == 1 and own_group != own_membership["cpuacct_path"]:
            self.accounting_scope_mismatches.update(cgroup_ancestors(own_group) if own_group else [])
        for group in ([p for row in top for p in row["ancestor_cgroup_paths"]]
                      + (cgroup_ancestors(own_group) if own_group else []) + list(KNOWN_CGROUPS)):
            if group not in group_paths:
                group_paths.append(group)
        groups, current_groups, group_errors = [], {}, 0
        for path in group_paths[:self.max_cgroups]:
            try:
                row = self._group(path)
                previous = self.previous_cgroups.get(path)
                span = row["monotonic_s"] - previous["monotonic_s"] if previous else None
                delta = calculate_cgroup_delta(previous, row, span, host["logical_cpus"], cpu["valid"])
                current_groups[path] = row
                emitted = dict(row)
                emitted.update(delta)
                groups.append(emitted)
            except (OSError, ValueError, IndexError):
                group_errors += 1
        groups_by_path = {group["path"]: group for group in groups}
        for row in top:
            limits = [{"path": path, "quota_cores": groups_by_path[path]["cpu_max"]["quota_cores"],
                       "scope": "direct_cgroup" if path == row["cgroup_path"] else "shared_ancestor"}
                      for path in row["ancestor_cgroup_paths"] if path in groups_by_path and groups_by_path[path]["cpu_max"] is not None]
            row["observed_cpu_limits"] = limits
            row["cpu_quota_is_pid_allocation"] = False
            row["ancestor_metadata_complete"] = bool(row["cgroup_path"]) and len(row["cgroup_path"].strip("/").split("/")) < MAX_CGROUP_DEPTH and all(path in groups_by_path for path in row["ancestor_cgroup_paths"])
        pressure = {name: self._optional_psi(self.proc_root / "pressure" / name) for name in ("cpu", "memory", "io")}
        load, memory = self._load(), self._memory()
        own_rows = [row for row in processes.values() if row["pid"] == os.getpid()]
        own_delta, own_start_ticks = None, None
        if own_rows:
            own_row = own_rows[0]
            own_start_ticks = own_row["start_ticks"]
            previous = self.previous_processes.get((own_row["pid"], own_row["start_ticks"]))
            own_delta = calculate_process_delta(previous, own_row,
                own_row["monotonic_s"] - previous["monotonic_s"] if previous else None,
                host["logical_cpus"], cpu["valid"], self.clock_ticks)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=dt.timezone.utc)
        finish = self.clock()
        self.sequence += 1
        sample = {"schema_version": SCHEMA_VERSION, "type": "sample", "sequence": self.sequence,
                  "timestamp_utc": timestamp.astimezone(dt.timezone.utc).isoformat(), "monotonic_s": host["monotonic_s"],
                  "host": dict(self.host_identity),
                  "boot_id": host["boot_id"], "interval_s": interval_s,
                  "observed_interval_s": round(elapsed, 6) if elapsed is not None else None,
                  "drift_s": round(start - scheduled_time, 6) if scheduled_time is not None else 0.0,
                  "cpu": cpu, "psi": pressure,
                  "load": load, "memory": memory, "top_processes": top, "cgroups": groups,
                  "cgroup_version": self.cgroup_version,
                  "cgroup_support": {"mode": "v" + str(self.cgroup_version) if self.cgroup_version else "unavailable",
                                     "v1_supported": True, "group_psi_supported": self.cgroup_version == 2,
                                     "cpu_max_available": any(group["cpu_max"] is not None for group in groups),
                                     "cpuacct_scope_mismatch_paths": sorted(self.accounting_scope_mismatches)},
                  "collector": {"pid": os.getpid(), "start_ticks": own_start_ticks, "cgroup_path": own_group,
                                "self_cpu_delta": own_delta, "clock_ticks_per_second": self.clock_ticks,
                                "scan_s": round(process_scan_finished - start, 6), "collection_span_s": round(finish - start, 6),
                                "process_time_s": round(time.process_time() - own_cpu_start, 6),
                                "previous_write": self.previous_write, "new_or_warmup_processes": new_count,
                                "invalid_process_deltas": invalid_count, "cgroup_read_errors": group_errors,
                                "cgroups_considered": len(group_paths), "cgroups_truncated": len(group_paths) > self.max_cgroups,
                                "max_processes": self.max_processes, "max_cgroups": self.max_cgroups, **scan_info},
                  "events": [], "automatic_action": False}
        sample["events"] = self.events.update(sample)
        sample["collector"]["collection_span_s"] = round(self.clock() - start, 6)
        sample["collector"]["process_time_s"] = round(time.process_time() - own_cpu_start, 6)
        self.previous_host, self.previous_processes, self.previous_cgroups = host, processes, current_groups
        return sample


def ensure_private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError("unowned directory")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def _owned_regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise PermissionError("unowned or nonregular file")
    return info


@contextlib.contextmanager
def acquire_singleton(state_dir):
    directory = ensure_private_dir(state_dir)
    path = directory / "collector.lock"
    _owned_regular(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise PermissionError("invalid lock file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, (str(os.getpid()) + "\n").encode())
        yield fd
    finally:
        os.close(fd)


class BoundedLogStore:
    def __init__(self, log_dir, state_dir, max_bytes=512 * 1024 * 1024,
                 segment_bytes=16 * 1024 * 1024, retention_days=7):
        if max_bytes <= 0 or segment_bytes <= 0 or retention_days < 1:
            raise ValueError("invalid retention bounds")
        self.log_dir, self.state_dir = ensure_private_dir(log_dir), ensure_private_dir(state_dir)
        self.max_bytes, self.segment_bytes = max_bytes, min(segment_bytes, max_bytes)
        self.retention_days = retention_days

    def _files(self):
        rows = []
        for path in self.log_dir.iterdir():
            match = OWN_LOG_RE.fullmatch(path.name)
            if not match:
                continue
            try:
                date = dt.date.fromisoformat(match.group(2))
                info = _owned_regular(path)
                if info is not None:
                    rows.append((date, int(match.group(3) or 0), match.group(1), path, info.st_size))
            except (OSError, ValueError):
                continue
        return sorted(rows, key=lambda row: (row[0], row[1], row[2]))

    def prune(self, today=None, incoming_bytes=0):
        today = today or dt.datetime.now(dt.timezone.utc).date()
        cutoff = today - dt.timedelta(days=self.retention_days - 1)
        rows = self._files()
        removed = 0
        # A singleton append creates no live temp before pruning. Remove only
        # strict owned atomic-latest remnants from an interrupted prior writer.
        for path in self.state_dir.iterdir():
            if not re.fullmatch(r"\.latest-\d+-[a-f0-9]{32}\.tmp", path.name):
                continue
            try:
                if _owned_regular(path) is not None:
                    path.unlink()
            except (OSError, ValueError):
                pass
        for row in rows:
            if row[0] < cutoff:
                row[3].unlink()
                removed += 1
        rows = self._files()
        latest_info = _owned_regular(self.state_dir / "latest.json")
        latest_size = latest_info.st_size if latest_info else 0
        total = sum(row[4] for row in rows) + latest_size
        while rows and total + incoming_bytes > self.max_bytes:
            row = rows.pop(0)
            row[3].unlink()
            total -= row[4]
            removed += 1
        if total + incoming_bytes > self.max_bytes:
            raise OSError(28, "collector storage budget exhausted")
        return {"files_removed": removed, "retained_bytes": total}

    @staticmethod
    def _encode(record):
        encoded = (json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode()
        if len(encoded) > MAX_RECORD_BYTES:
            raise ValueError("record exceeds bound")
        return encoded

    def _segment(self, kind, today, size):
        matching = [row for row in self._files() if row[0] == today and row[2] == kind]
        number = matching[-1][1] if matching else 0
        if matching and matching[-1][4] + size > self.segment_bytes:
            number += 1
        if number > 9999:
            raise OSError(28, "collector segment bound exceeded")
        suffix = "" if number == 0 else "-" + str(number).zfill(4)
        return self.log_dir / (kind + "-" + today.isoformat() + suffix + ".jsonl")

    def _append_payload(self, path, payload):
        _owned_regular(path)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        start = os.fstat(fd).st_size
        owned_verified = False
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise PermissionError("invalid append file")
            owned_verified = True
            os.fchmod(fd, 0o600)
            offset = 0
            while offset < len(payload):
                written = os.write(fd, payload[offset:])
                if written <= 0:
                    raise OSError(5, "short collector write")
                offset += written
            os.fsync(fd)
        except BaseException:
            try:
                if owned_verified:
                    os.ftruncate(fd, start)
            except OSError:
                pass
            raise
        finally:
            os.close(fd)

    def atomic_latest(self, record):
        target = self.state_dir / "latest.json"
        _owned_regular(target)
        payload = self._encode(record)
        temporary = self.state_dir / (".latest-" + str(os.getpid()) + "-" + uuid.uuid4().hex + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink()

    def append(self, sample, events=None):
        events = sample.get("events", []) if events is None else events
        today = dt.datetime.fromisoformat(sample["timestamp_utc"]).astimezone(dt.timezone.utc).date()
        sample_bytes = self._encode(sample)
        event_bytes = [self._encode(event) for event in events]
        incoming = 2 * len(sample_bytes) + sum(map(len, event_bytes))
        if incoming > self.max_bytes:
            raise OSError(28, "collector record exceeds storage budget")
        self.prune(today, incoming)
        self._append_payload(self._segment("samples", today, len(sample_bytes)), sample_bytes)
        for payload in event_bytes:
            self._append_payload(self._segment("events", today, len(payload)), payload)
        self.atomic_latest(sample)
        return self.prune(today)


class ExponentialBackoff:
    def __init__(self, initial_s=10, maximum_s=60):
        self.initial_s, self.maximum_s = initial_s, maximum_s
        self.current = initial_s

    def failure(self):
        value = min(self.current, self.maximum_s)
        self.current = min(self.maximum_s, max(self.initial_s, self.current * 2))
        return value

    def success(self):
        self.current = self.initial_s


def brief_error(component, error):
    # Never emit exception strings: they may include private paths or arguments.
    print("cpu-observability " + component + " " + type(error).__name__ + " errno=" + str(getattr(error, "errno", None)), file=sys.stderr, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=10.0)
    parser.add_argument("--log-dir", default="/var/log/go100/cpu-observability")
    parser.add_argument("--state-dir", default="/var/lib/go100/cpu-observability")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--samples", type=int)
    args = parser.parse_args(argv)
    if not _finite(args.interval) or not 0.1 <= args.interval <= 3600:
        parser.error("interval must be between 0.1 and 3600 seconds")
    if args.samples is not None and not 1 <= args.samples <= 10000:
        parser.error("samples must be between 1 and 10000")
    os.umask(0o077)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    maximum = 1 if args.once else args.samples
    try:
        with acquire_singleton(args.state_dir):
            collector = Collector()
            store = BoundedLogStore(args.log_dir, args.state_dir)
            backoff = ExponentialBackoff(initial_s=max(1.0, args.interval))
            scheduled, attempts, failures = time.monotonic(), 0, 0
            while not stop.is_set() and (maximum is None or attempts < maximum):
                delay = scheduled - time.monotonic()
                if delay > 0 and stop.wait(min(delay, 60)):
                    break
                if time.monotonic() < scheduled:
                    continue
                attempts += 1
                detector_state = copy.deepcopy(collector.events.states)
                try:
                    sample = collector.sample(args.interval, scheduled)
                    write_start, cpu_start = time.monotonic(), time.process_time()
                    store.append(sample)
                    collector.previous_write = {"elapsed_s": round(time.monotonic() - write_start, 6), "process_time_s": round(time.process_time() - cpu_start, 6)}
                    backoff.success()
                    scheduled += args.interval
                    if scheduled < time.monotonic():
                        # No catch-up storm after delayed scans or suspended VM.
                        scheduled = time.monotonic() + args.interval
                except (OSError, ValueError, RuntimeError) as error:
                    failures += 1
                    collector.events.states = detector_state
                    brief_error("sample_or_write_failed", error)
                    scheduled = time.monotonic() + backoff.failure()
            return 1 if failures else 0
    except BlockingIOError:
        print("cpu-observability already_running", file=sys.stderr, flush=True)
        return 0
    except (OSError, ValueError) as error:
        brief_error("startup_failed", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
