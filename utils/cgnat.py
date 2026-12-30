"""Read-only SRX CGNAT status collection and parsing.

Backs the ``get_cgnat_status`` MCP tool. The command set and the health
checks follow two references:

* the ``srx-nat`` skill (fwskillsshare): CGN/PBA verification commands and
  its troubleshooting matrix (pool/block exhaustion, max blocks per host,
  persistent NAT table pressure);
* the "SRX4600 CGN configuration break down" TechPost (SRX_CGN.docx): the
  production KPI set (log module ratios, CPU/memory/sessions/CPS, sessions
  by IP protocol, PBA blocks used %, flow/offload statistics, persistent NAT
  bindings) and the utility-MIB key names ``pba_blocks_<pool>_total`` /
  ``_used`` / ``_used_perc`` and ``session_count_<proto>``, which the
  ``kpis`` output reproduces so the numbers line up with that document.

Everything here is pure text parsing so it can be unit tested without a
device; the only device access is the ``run`` callable passed to
:func:`collect_cgnat_status`. Only fixed ``show`` commands are issued.
"""

from __future__ import annotations

import ipaddress
import math
import re
from typing import Callable, Optional

SECTIONS = (
    "nat_summary",
    "pools",
    "port_blocks",
    "deterministic",
    "persistent_nat",
    "sessions",
    "flow_statistics",
    "log_statistics",
    "ha",
)

DEFAULT_SECTIONS = tuple(s for s in SECTIONS if s != "deterministic")

SESSION_PROTOCOLS = ("tcp", "udp", "icmp", "gre", "esp")

# Lines kept by the summary form of "show security nat source port-block".
# The full listing prints one row per allocated block, which can reach
# hundreds of thousands of rows on a production CGN.
PORT_BLOCK_SUMMARY_FILTER = (
    '| match "Pool name|Port-overloading|Max port blocks|recycle|Used/total"'
)

# Thresholds as (warning, critical) percentages. The PBA values mirror a common
# pool/block alarm config (raise 80 / clear 60); the others are conservative
# starting points for CGN capacity planning.
THRESHOLDS = {
    "pba_used_perc": (80, 90),
    "sessions_used_perc": (70, 85),
    "persistent_nat_used_perc": (70, 85),
    "cpu": (70, 85),
    "memory": (75, 85),
    "query_share_perc": 20,
}

_ERROR_PREFIXES = (
    "error:",
    "connection error",
    "an error occurred",
    "syntax error",
    "unknown command",
)


class PoolBlocksError(Exception):
    """A pool's block counts could not be read; the other pools still can."""


def _is_error(text: str) -> bool:
    lowered = (text or "").strip().lower()
    return lowered.startswith(_ERROR_PREFIXES) or "\nsyntax error" in lowered


def _norm_key(key: str) -> str:
    key = key.strip().lower()
    key = re.sub(r"[^a-z0-9]+", "_", key)
    return key.strip("_")


def _num(value: str):
    """Return int/float for a numeric string, else the stripped string."""
    value = value.strip()
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    if re.fullmatch(r"-?\d+\.\d+", value):
        return float(value)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*%", value)
    if m:
        return float(m.group(1)) if "." in m.group(1) else int(m.group(1))
    return value


def _perc(used, total) -> Optional[float]:
    if not isinstance(used, (int, float)) or not isinstance(total, (int, float)):
        return None
    if total <= 0:
        return None
    return round(100.0 * used / total, 2)


def parse_kv(text: str, sum_repeated: bool = False) -> dict:
    """Parse ``Key: value`` / ``Key : value`` lines into a flat dict.

    A repeated key keeps its first value, or with ``sum_repeated`` the sum of
    its integer values. Use that for counters that multi-SPU platforms print
    once per FPC/PIC ("Flow Statistics of FPC0 PIC1:"). Some (e.g. SRX5800)
    also print the chassis totals ("Flow Statistics Summary:"); those values
    are then used as is instead of being added to the sum.
    """
    result = {}
    summary = {}
    in_summary = False
    for line in (text or "").splitlines():
        if sum_repeated and re.match(r"^\s*[A-Za-z].*:\s*$", line):  # block header
            in_summary = bool(re.search(r"\bsummary\s*:\s*$", line, re.I))
            continue
        m = re.match(r"^\s*([A-Za-z][A-Za-z0-9 /()_.\-]*?)\s*:\s*(\S.*?)\s*$", line)
        if not m:
            continue
        key = _norm_key(m.group(1))
        if not key:
            continue
        value = _num(m.group(2))
        if in_summary:
            summary[key] = value
        elif key not in result:
            result[key] = value
        elif sum_repeated and isinstance(result[key], int) and isinstance(value, int):
            result[key] += value
    result.update(summary)
    return result


# ---------------------------------------------------------------- port-block


_BLOCK_ROW = re.compile(
    r"^\s*(?P<host>[0-9a-fA-F:.]+)\s+(?P<ext>[0-9a-fA-F:.]+)\s+"
    r"(?P<low>\d+)-(?P<high>\d+)\s+(?P<used>\d+)/(?P<total>\d+)\*(?P<factor>\d+)"
    r"(?:\s+(?P<state>[A-Za-z]+)/(?P<left>\S+))?\s*$"
)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def parse_port_blocks(text: str) -> list[dict]:
    """Parse ``show security nat source port-block`` / ``deterministic``.

    Handles the pool header lines and, when present, the per-block rows
    (Host_IP, External_IP, Port_Block range, Ports_Used/Ports_Total and, for
    PBA, Block_State/Left_Time).
    """
    pools: list[dict] = []
    current: Optional[dict] = None
    for line in (text or "").splitlines():
        m = re.match(r"^\s*Pool name:\s*(\S+)", line)
        if m:
            current = {"pool": m.group(1), "blocks": []}
            pools.append(current)
            continue
        if current is None:
            continue
        for key, pattern in (
            ("port_overloading_factor", r"Port-overloading-factor:\s*(\d+)"),
            ("block_size", r"Port block size:\s*(\d+)"),
            ("max_blocks_per_host", r"Max port blocks per host:\s*(\d+)"),
            ("active_timeout", r"Port block active timeout:\s*(\d+)"),
            ("last_block_recycle_timeout", r"recycle timeout:\s*(\d+)"),
        ):
            mm = re.search(pattern, line)
            if mm:
                current[key] = int(mm.group(1))
        mm = re.search(r"Used/total port blocks( per host)?:\s*(\d+)/(\d+)", line)
        if mm:
            if mm.group(1):
                current["host_used_blocks"] = int(mm.group(2))
                current["host_max_blocks"] = int(mm.group(3))
            else:
                current["used_blocks"] = int(mm.group(2))
                current["total_blocks"] = int(mm.group(3))
            continue
        mm = _BLOCK_ROW.match(line)
        if mm and _is_ip(mm.group("host")) and _is_ip(mm.group("ext")):
            row = {
                "host_ip": mm.group("host"),
                "external_ip": mm.group("ext"),
                "port_low": int(mm.group("low")),
                "port_high": int(mm.group("high")),
                "ports_used": int(mm.group("used")),
                "ports_total": int(mm.group("total")),
            }
            if mm.group("state"):
                row["state"] = mm.group("state")
                left = mm.group("left")
                row["left_time"] = int(left) if left.isdigit() else None
            current["blocks"].append(row)
    for pool in pools:
        _derive_block_stats(pool)
    return pools


def _derive_block_stats(pool: dict) -> None:
    pool["used_perc"] = _perc(pool.get("used_blocks"), pool.get("total_blocks"))
    rows = pool["blocks"]
    if not rows:
        return
    per_host: dict[str, int] = {}
    per_ext: dict[str, set] = {}
    states: dict[str, int] = {}
    exhausted_hosts = set()
    for row in rows:
        per_host[row["host_ip"]] = per_host.get(row["host_ip"], 0) + 1
        per_ext.setdefault(row["external_ip"], set()).add(row["host_ip"])
        if "state" in row:
            states[row["state"]] = states.get(row["state"], 0) + 1
        if row["ports_total"] and row["ports_used"] >= row["ports_total"]:
            exhausted_hosts.add(row["host_ip"])
    max_blocks = pool.get("max_blocks_per_host")
    pool["listed_blocks"] = len(rows)
    pool["hosts"] = len(per_host)
    pool["hosts_per_external_ip_max"] = max(len(v) for v in per_ext.values())
    pool["external_ips_in_use"] = len(per_ext)
    if max_blocks:
        at_max = sorted(h for h, n in per_host.items() if n >= max_blocks)
        pool["hosts_at_max_blocks"] = len(at_max)
        pool["hosts_at_max_blocks_sample"] = at_max[:20]
    distribution: dict[str, int] = {}
    for n in per_host.values():
        distribution[str(n)] = distribution.get(str(n), 0) + 1
    pool["blocks_per_host_distribution"] = dict(sorted(distribution.items()))
    if states:
        pool["block_states"] = states
        pool["query_share_perc"] = _perc(states.get("Query", 0), len(rows))
    pool["hosts_with_full_block"] = len(exhausted_hosts)
    pool["hosts_with_full_block_sample"] = sorted(exhausted_hosts)[:20]


# ----------------------------------------------------------------- pool all


def parse_source_pools(text: str) -> list[dict]:
    """Parse ``show security nat source pool all`` into one dict per pool.

    The header of each pool block is parsed as generic key/value pairs so new
    Junos fields come through unchanged; address-range rows with single and
    twin port counters are collected separately.
    """
    pools: list[dict] = []
    chunks = re.split(r"(?m)^(?=\s*Pool name\s*:)", text or "")
    for chunk in chunks:
        if not re.match(r"^\s*Pool name\s*:", chunk):
            continue
        pool = parse_kv(chunk)
        pool["pool"] = pool.pop("pool_name", None)
        ranges = []
        for line in chunk.splitlines():
            m = re.match(
                r"^\s*([0-9a-fA-F:.]+)\s*-\s*([0-9a-fA-F:.]+)\s+(\d+)\s+(\d+)\s*$",
                line,
            )
            if m and _is_ip(m.group(1)):
                ranges.append(
                    {
                        "start": m.group(1),
                        "end": m.group(2),
                        "single_ports": int(m.group(3)),
                        "twin_ports": int(m.group(4)),
                    }
                )
            m = re.match(r"^\s*Total used ports\s*:\s*(\d+)\s+(\d+)", line)
            if m:
                pool["total_used_single_ports"] = int(m.group(1))
                pool["total_used_twin_ports"] = int(m.group(2))
        if ranges:
            pool["address_ranges"] = ranges
        pool.pop("total_used_ports", None)
        # PBA pools also print "Used/total port blocks: U/T" here
        blocks = re.search(r"Used/total port blocks\s*:\s*(\d+)/(\d+)", chunk)
        if blocks:
            pool["used_blocks"] = int(blocks.group(1))
            pool["total_blocks"] = int(blocks.group(2))
            pool.pop("used_total_port_blocks", None)
        pools.append(pool)
    return pools


# --------------------------------------------------------- sessions / flow


def parse_security_monitoring(text: str) -> list[dict]:
    """Parse the FPC/PIC table of ``show security monitoring``."""
    rows = []
    for line in (text or "").splitlines():
        m = re.match(
            r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)"
            r"(?:\s+(\d+|N/A)\s+(\d+|N/A))?\s*$",
            line,
        )
        if not m:
            continue
        row = {
            "fpc": int(m.group(1)),
            "pic": int(m.group(2)),
            "cpu": int(m.group(3)),
            "memory": int(m.group(4)),
            "sessions_current": int(m.group(5)),
            "sessions_max": int(m.group(6)),
        }
        # vSRX prints N/A for the CP session columns
        if m.group(7) and m.group(7).isdigit():
            row["cp_sessions_current"] = int(m.group(7))
        if m.group(8) and m.group(8).isdigit():
            row["cp_sessions_max"] = int(m.group(8))
        row["sessions_used_perc"] = _perc(row["sessions_current"], row["sessions_max"])
        rows.append(row)
    return rows


def parse_session_summary(text: str) -> dict:
    """Parse ``show security flow session ... summary``.

    Multi-SPU platforms print one block per FPC/PIC ("Flow Sessions on FPC0
    PIC1:"), so each ``<state> sessions: N`` line is summed across blocks.
    """
    totals: dict = {}
    for m in re.finditer(r"(?m)^\s*([A-Za-z ]+?) sessions:\s*(\d+)\s*$", text or ""):
        key = _norm_key(m.group(1)) + "_sessions"
        totals[key] = totals.get(key, 0) + int(m.group(2))
    # vSRX / branch format: "Sessions-in-use: N", "Maximum-sessions: N",
    # "Unicast-sessions: N" ... and no "Total sessions" line.
    for m in re.finditer(
        r"(?m)^\s*(Sessions-in-use|Maximum-sessions|Unicast-sessions|"
        r"Multicast-sessions|Services-offload-sessions|Failed-sessions|"
        r"Sessions-in-drop-flow):\s*(\d+)\s*$",
        text or "",
    ):
        key = _norm_key(m.group(1))
        totals[key] = totals.get(key, 0) + int(m.group(2))
    if "total_sessions" not in totals and "sessions_in_use" in totals:
        totals["total_sessions"] = totals["sessions_in_use"]
    return totals


def parse_nat_summary(text: str) -> dict:
    """Parse ``show security nat source summary``.

    Returns the header counters, one row per pool from the pool table and
    one entry per rule (name, rule set, action, from / to context).
    """
    text = text or ""
    result: dict = {}
    for key, pattern in (
        (
            "total_port_usage",
            r"Total port number usage for port translation pool:\s*(\d+)",
        ),
        ("max_port_number", r"Maximum port number for port translation pool:\s*(\d+)"),
        ("total_pools", r"Total pools:\s*(\d+)"),
        ("total_rules", r"Total rules:\s*(\d+)"),
    ):
        m = re.search(pattern, text)
        if m:
            result[key] = int(m.group(1))
    pools = []
    for m in re.finditer(
        r"(?m)^(\S+)\s+([0-9a-fA-F:.]+-[0-9a-fA-F:.]+)\s+(\S+)\s+(yes|no)\s+(\d+)\s*$",
        text,
    ):
        pools.append(
            {
                "pool": m.group(1),
                "address_range": m.group(2),
                "routing_instance": m.group(3),
                "pat": m.group(4) == "yes",
                "total_addresses": int(m.group(5)),
            }
        )
    result["pools"] = pools
    rules = []
    for chunk in re.split(r"(?m)^(?=\s*Rule name\s*:)", text):
        m = re.match(r"\s*Rule name\s*:\s*(\S+)", chunk)
        if not m:
            continue
        rule = {"rule": m.group(1)}
        for key, pattern in (
            ("rule_set", r"Rule set\s*:\s*(\S+)"),
            ("action", r"Action\s*:\s*(\S+)"),
        ):
            mm = re.search(pattern, chunk)
            if mm:
                rule[key] = mm.group(1)
        mm = re.search(r"From\s*:\s*(.+?)\s+To\s*:\s*(.+?)\s*$", chunk, re.M)
        if mm:
            rule["from"] = mm.group(1).strip()
            rule["to"] = mm.group(2).strip()
        rules.append(rule)
    result["rules"] = rules
    return result


def parse_log_statistics(text: str) -> dict:
    """Parse ``show security log statistics`` (Name / Generated / Discarded)."""
    modules = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Z][A-Z0-9_\-]*)\s+(\d+)\s+(\d+)\s*$", line)
        if m:
            generated, discarded = int(m.group(2)), int(m.group(3))
            modules[m.group(1)] = {
                "generated": generated,
                "discarded": discarded,
                "discarded_perc": _perc(discarded, generated),
            }
    return modules


def parse_ha_information(text: str) -> dict:
    """Parse ``show chassis high-availability information`` (MNHA)."""
    head, *srg_chunks = re.split(r"(?m)^\s*Services Redundancy Group:\s*", text or "")
    info = {}
    for key, pattern in (
        ("node_status", r"Node Status:\s*(\S+)"),
        ("local_id", r"Local-id:\s*(\d+)"),
        ("peer_id", r"Peer Id:\s*(\d+)"),
        ("peer_conn_state", r"Conn State:\s*(\S+)"),
        ("cold_sync_status", r"Cold Sync Status:\s*(\S+)"),
        ("peer_icd_conn_state", r"Peer ICD Conn State:\s*(\S+)"),
        ("encrypted", r"Encrypted:\s*(\S+)"),
    ):
        m = re.search(pattern, head)
        if m:
            value = m.group(1)
            info[key] = int(value) if value.isdigit() else value
    srgs = []
    for chunk in srg_chunks:
        m = re.match(r"(\d+)", chunk)
        if not m:
            continue
        srg = {"id": int(m.group(1))}
        for key, pattern in (
            ("state", r"(?:Current State|Status):\s*(\S+)"),
            ("deployment_type", r"Deployment Type:\s*(\S+)"),
            ("activeness_priority", r"Activeness Priority:\s*(\d+)"),
            ("control_plane_state", r"Control Plane State:\s*(\S+)"),
        ):
            mm = re.search(pattern, chunk)
            if mm:
                value = mm.group(1)
                srg[key] = int(value) if value.isdigit() else value
        srgs.append(srg)
    info["srgs"] = srgs
    return info


# --------------------------------------------------------------- collection


def build_commands(
    sections, host_ip: Optional[str] = None, block_detail: bool = False
) -> dict:
    """Return {section: {name: command}} for the requested sections."""
    commands: dict[str, dict[str, str]] = {}
    for section in sections:
        if section == "nat_summary":
            commands[section] = {"summary": "show security nat source summary"}
        elif section == "pools":
            commands[section] = {"pool_all": "show security nat source pool all"}
        elif section == "port_blocks":
            if host_ip:
                cmd = f"show security nat source port-block host-ip {host_ip}"
            elif block_detail:
                cmd = "show security nat source port-block"
            else:
                cmd = f"show security nat source port-block {PORT_BLOCK_SUMMARY_FILTER}"
            commands[section] = {"port_block": cmd}
        elif section == "deterministic":
            cmd = "show security nat source deterministic"
            if host_ip:
                cmd += f" host-ip {host_ip}"
            commands[section] = {"deterministic": cmd}
        elif section == "persistent_nat":
            commands[section] = {
                "summary": "show security nat source persistent-nat-table summary"
            }
        elif section == "sessions":
            cmds = {
                "monitoring": "show security monitoring",
                "summary": "show security flow session summary",
            }
            for proto in SESSION_PROTOCOLS:
                cmds[f"protocol_{proto}"] = (
                    f"show security flow session protocol {proto} summary"
                )
            commands[section] = cmds
        elif section == "flow_statistics":
            commands[section] = {"statistics": "show security flow statistics"}
        elif section == "log_statistics":
            commands[section] = {"statistics": "show security log statistics"}
        elif section == "ha":
            commands[section] = {
                "information": "show chassis high-availability information"
            }
    return commands


def _parse_section(section: str, outputs: dict) -> dict:
    if section == "nat_summary":
        return parse_nat_summary(outputs["summary"])
    if section == "pools":
        return {"pools": parse_source_pools(outputs["pool_all"])}
    if section == "port_blocks":
        return {"pools": parse_port_blocks(outputs["port_block"])}
    if section == "deterministic":
        return {"pools": parse_port_blocks(outputs["deterministic"])}
    if section == "persistent_nat":
        return parse_kv(outputs["summary"], sum_repeated=True)
    if section == "sessions":
        parsed = {
            "monitoring": parse_security_monitoring(outputs.get("monitoring", "")),
            "summary": parse_session_summary(outputs.get("summary", "")),
            "by_protocol": {},
        }
        for proto in SESSION_PROTOCOLS:
            text = outputs.get(f"protocol_{proto}")
            if text is None or _is_error(text):
                continue
            parsed["by_protocol"][proto] = parse_session_summary(text).get(
                "total_sessions"
            )
        return parsed
    if section == "flow_statistics":
        return parse_kv(outputs["statistics"], sum_repeated=True)
    if section == "log_statistics":
        return {"modules": parse_log_statistics(outputs["statistics"])}
    if section == "ha":
        return parse_ha_information(outputs["information"])
    return {}


def collect_cgnat_status(
    run: Callable[[str], str],
    sections=DEFAULT_SECTIONS,
    host_ip: Optional[str] = None,
    block_detail: bool = False,
    include_raw: bool = False,
    max_rows: int = 50,
    pool_blocks: Optional[Callable[[str], Optional[tuple]]] = None,
) -> dict:
    """Run the CGNAT show commands through ``run`` and return parsed status.

    ``run`` takes a CLI command and returns its text output (or an error
    string). Sections that fail are reported under ``errors`` and skipped;
    the rest still return. An exception from ``run`` aborts the collection.

    ``pool_blocks``, when given, takes a pool name and returns
    ``(used_blocks, total_blocks)`` from the ``retrieve-source-nat-pool-
    information`` RPC (``source-pool-blk-used`` / ``source-pool-blk-total``),
    the same source the srx-pba-utility-mib script (pba-umib.py) reads. Those
    values then back the ``pba_blocks_*`` KPIs. A :class:`PoolBlocksError`
    is reported for that pool only; any other exception aborts the collection.
    """
    commands = build_commands(sections, host_ip=host_ip, block_detail=block_detail)
    result: dict = {"sections": {}, "errors": {}, "commands": {}}
    for section, cmds in commands.items():
        outputs = {}
        failed = {}
        for name, command in cmds.items():
            text = run(command)
            text = text if isinstance(text, str) else str(text)
            result["commands"].setdefault(section, []).append(command)
            if _is_error(text):
                failed[name] = text.strip().splitlines()[0][:300] if text else "error"
            else:
                outputs[name] = text
        if failed:
            result["errors"][section] = failed
        # Skip a section only when every one of its commands failed; e.g. the
        # per-protocol session counts can fail without hiding the rest.
        if not outputs:
            continue
        parsed = _parse_section(section, outputs)
        if include_raw:
            parsed["raw"] = outputs
        result["sections"][section] = parsed

    if pool_blocks is not None:
        _collect_pool_blocks(result, pool_blocks)
    _trim_rows(result, max_rows)
    result["kpis"] = derive_kpis(result["sections"])
    result["findings"] = evaluate_findings(result["sections"], result["kpis"])
    if not result["errors"]:
        del result["errors"]
    return result


def _collect_pool_blocks(result: dict, pool_blocks: Callable) -> None:
    sections = result["sections"]
    names = [p["pool"] for p in sections.get("port_blocks", {}).get("pools", [])]
    if not names:
        names = [
            p["pool"]
            for p in sections.get("pools", {}).get("pools", [])
            if p.get("pool")
        ]
    blocks = {}
    for name in names:
        try:
            value = pool_blocks(name)
        except PoolBlocksError as e:  # report, keep the text-derived numbers
            result["errors"].setdefault("pool_blocks_rpc", {})[name] = str(e)[:300]
            continue
        if value is None:
            continue
        used, total = value
        blocks[name] = {"used_blocks": used, "total_blocks": total}
    if blocks:
        sections["pool_blocks_rpc"] = blocks


def _trim_rows(result: dict, max_rows: int) -> None:
    for section in ("port_blocks", "deterministic"):
        for pool in result["sections"].get(section, {}).get("pools", []):
            rows = pool.get("blocks", [])
            if len(rows) > max_rows:
                pool["blocks"] = rows[:max_rows]
                pool["blocks_truncated"] = True


# ---------------------------------------------------------------- KPIs


def _merge_pool_blocks(sections: dict) -> dict[str, tuple]:
    """Return {pool: (used_blocks, total_blocks)} from every source.

    The RPC values (as pba-umib.py reads them) win over the port-block text,
    which wins over ``pool all``.
    """
    blocks: dict[str, tuple] = {}
    for pool in sections.get("port_blocks", {}).get("pools", []):
        if pool.get("used_blocks") is not None and pool.get("total_blocks"):
            blocks[pool["pool"]] = (pool["used_blocks"], pool["total_blocks"])
    for pool in sections.get("pools", {}).get("pools", []):
        if pool.get("pool") and pool.get("total_blocks") and pool["pool"] not in blocks:
            blocks[pool["pool"]] = (pool["used_blocks"], pool["total_blocks"])
    for name, value in sections.get("pool_blocks_rpc", {}).items():
        if value.get("total_blocks"):
            blocks[name] = (value["used_blocks"], value["total_blocks"])
    return blocks


def derive_kpis(sections: dict) -> dict:
    """Flatten the parsed sections into the KPI names used by SRX_CGN.docx.

    PBA and session keys reuse the utility-MIB names from the TechPost
    (``pba_blocks_<pool>_total`` etc., ``session_count_<proto>``) so a
    dashboard or report built on that document can use either source.
    """
    kpis: dict = {}
    # Percentages are rounded up to whole numbers exactly like pba-umib.py, so
    # dashboards can mix both sources.
    blocks = _merge_pool_blocks(sections)
    for pool in sections.get("port_blocks", {}).get("pools", []):
        if "hosts_at_max_blocks" in pool:
            kpis[f"pba_hosts_at_max_{pool['pool']}"] = pool["hosts_at_max_blocks"]
    total_used = total_blocks = 0
    for name, (used, total) in blocks.items():
        kpis[f"pba_blocks_{name}_total"] = total
        kpis[f"pba_blocks_{name}_used"] = used
        kpis[f"pba_blocks_{name}_used_perc"] = math.ceil(100 * used / total)
        total_used += used
        total_blocks += total
    if total_blocks:
        kpis["pba_blocks_total"] = total_blocks
        kpis["pba_blocks_used"] = total_used
        kpis["pba_blocks_used_perc"] = math.ceil(100 * total_used / total_blocks)

    sessions = sections.get("sessions", {})
    for proto, count in sessions.get("by_protocol", {}).items():
        if count is not None:
            kpis[f"session_count_{proto}"] = count
    monitoring = sessions.get("monitoring", [])
    if monitoring:
        current = sum(r["sessions_current"] for r in monitoring)
        maximum = sum(r["sessions_max"] for r in monitoring)
        kpis["sessions_current"] = current
        kpis["sessions_max"] = maximum
        kpis["sessions_used_perc"] = _perc(current, maximum)
        kpis["spu_cpu_max"] = max(r["cpu"] for r in monitoring)
        kpis["spu_memory_max"] = max(r["memory"] for r in monitoring)
    summary = sessions.get("summary", {})
    for key in ("valid_sessions", "invalidated_sessions", "total_sessions"):
        if isinstance(summary.get(key), int):
            kpis[key] = summary[key]

    persistent = sections.get("persistent_nat", {})
    if "binding_in_use" in persistent:
        kpis["persistent_nat_bindings_in_use"] = persistent["binding_in_use"]
        kpis["persistent_nat_bindings_total"] = persistent.get("binding_total")
        kpis["persistent_nat_bindings_used_perc"] = _perc(
            persistent["binding_in_use"], persistent.get("binding_total")
        )

    flow = sections.get("flow_statistics", {})
    offload = flow.get("services_offload_packets_processed")
    received = flow.get("packets_received")
    if isinstance(offload, int) and isinstance(received, int):
        kpis["services_offload_share_perc"] = _perc(offload, offload + received)
    if isinstance(flow.get("fragment_packets"), int) and isinstance(received, int):
        kpis["fragment_share_perc"] = _perc(flow["fragment_packets"], received)

    for module, stats in sections.get("log_statistics", {}).get("modules", {}).items():
        kpis[f"log_{module.lower()}_generated"] = stats["generated"]
        kpis[f"log_{module.lower()}_discarded"] = stats["discarded"]

    pools = sections.get("pools", {}).get("pools", [])
    hits = [p.get("translation_hits") for p in pools]
    if hits and all(isinstance(h, int) for h in hits):
        kpis["nat_translation_hits_total"] = sum(hits)
    return kpis


# ------------------------------------------------------------- findings


def _finding(severity: str, check: str, message: str, reference: str) -> dict:
    return {
        "severity": severity,
        "check": check,
        "message": message,
        "reference": reference,
    }


def _level(value, thresholds) -> Optional[str]:
    if not isinstance(value, (int, float)):
        return None
    warn, crit = thresholds
    if value >= crit:
        return "critical"
    if value >= warn:
        return "warning"
    return None


def evaluate_findings(sections: dict, kpis: dict) -> list[dict]:
    """Apply the srx-nat skill / SRX_CGN.docx checks to the parsed status."""
    findings: list[dict] = []
    skill = "srx-nat skill, troubleshooting matrix"
    techpost = "SRX_CGN.docx"

    # Same merged counts and percentage as the pba_blocks_* KPIs, so a finding
    # and its KPI always agree.
    for name, (used, total) in _merge_pool_blocks(sections).items():
        used_perc = kpis.get(f"pba_blocks_{name}_used_perc")
        level = _level(used_perc, THRESHOLDS["pba_used_perc"])
        if level:
            findings.append(
                _finding(
                    level,
                    "pba_pool_utilization",
                    f"Pool {name}: {used}/{total} port blocks in use "
                    f"({used_perc}%). Add public IPs or tune block size / max "
                    "blocks / recycle timeout.",
                    skill,
                )
            )

    for pool in sections.get("port_blocks", {}).get("pools", []):
        name = pool["pool"]
        if pool.get("hosts_at_max_blocks"):
            findings.append(
                _finding(
                    "warning",
                    "pba_hosts_at_max_blocks",
                    f"Pool {name}: {pool['hosts_at_max_blocks']} host(s) hold all "
                    f"{pool.get('max_blocks_per_host')} blocks and cannot open "
                    "sessions on a new block (e.g. "
                    f"{', '.join(pool['hosts_at_max_blocks_sample'][:5])}).",
                    skill,
                )
            )
        share = pool.get("query_share_perc")
        if isinstance(share, (int, float)) and share > THRESHOLDS["query_share_perc"]:
            findings.append(
                _finding(
                    "info",
                    "pba_query_state_share",
                    f"Pool {name}: {share}% of listed blocks are in Query state. "
                    "Align the persistent NAT inactivity timeout with "
                    "last-block-recycle-timeout.",
                    techpost,
                )
            )
        if pool.get("block_size") and not pool.get("last_block_recycle_timeout"):
            if pool.get("max_blocks_per_host"):
                findings.append(
                    _finding(
                        "warning",
                        "pba_recycle_timeout",
                        f"Pool {name}: last-block-recycle-timeout is 0 or unset; the "
                        "last block can stay allocated indefinitely.",
                        techpost,
                    )
                )

    for pool in sections.get("deterministic", {}).get("pools", []):
        if pool.get("hosts_with_full_block"):
            findings.append(
                _finding(
                    "critical",
                    "deterministic_host_out_of_ports",
                    f"Deterministic pool {pool['pool']}: "
                    f"{pool['hosts_with_full_block']} host(s) use every port of "
                    f"their block (e.g. "
                    f"{', '.join(pool['hosts_with_full_block_sample'][:5])}).",
                    skill,
                )
            )

    level = _level(kpis.get("sessions_used_perc"), THRESHOLDS["sessions_used_perc"])
    if level:
        findings.append(
            _finding(
                level,
                "session_table",
                f"Session table at {kpis['sessions_used_perc']}% "
                f"({kpis['sessions_current']}/{kpis['sessions_max']}).",
                techpost,
            )
        )
    for key, check, label in (
        ("spu_cpu_max", "cpu", "Data-plane CPU"),
        ("spu_memory_max", "memory", "Data-plane memory"),
    ):
        level = _level(kpis.get(key), THRESHOLDS[check])
        if level:
            findings.append(
                _finding(level, check, f"{label} at {kpis[key]}%.", techpost)
            )

    level = _level(
        kpis.get("persistent_nat_bindings_used_perc"),
        THRESHOLDS["persistent_nat_used_perc"],
    )
    if level:
        findings.append(
            _finding(
                level,
                "persistent_nat_table",
                "Persistent NAT bindings at "
                f"{kpis['persistent_nat_bindings_used_perc']}%. Restrict persistent "
                "NAT to the applications that need it and consider block-ext-session.",
                skill,
            )
        )

    nat_log = sections.get("log_statistics", {}).get("modules", {}).get("NAT")
    if nat_log and nat_log["discarded"] > 0:
        findings.append(
            _finding(
                "warning",
                "nat_log_discards",
                f"{nat_log['discarded']} NAT logs discarded of {nat_log['generated']} "
                f"({nat_log['discarded_perc']}%). PBA logs are the subscriber "
                "traceability record; check the stream collector and log rate.",
                techpost,
            )
        )

    ha = sections.get("ha")
    if ha:
        for key, good in (
            ("peer_conn_state", "UP"),
            ("peer_icd_conn_state", "UP"),
            ("cold_sync_status", "COMPLETE"),
        ):
            if key in ha and ha[key] != good:
                findings.append(
                    _finding(
                        "critical",
                        f"mnha_{key}",
                        f"MNHA {key.replace('_', ' ')} is {ha[key]} (expected {good}).",
                        skill,
                    )
                )
        for srg in ha.get("srgs", []):
            state = srg.get("state")
            if state and state not in ("ACTIVE", "BACKUP", "ONLINE"):
                findings.append(
                    _finding(
                        "critical",
                        "mnha_srg_state",
                        f"SRG{srg['id']} state is {state}.",
                        skill,
                    )
                )

    order = {"critical": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order[f["severity"]])
    return findings
