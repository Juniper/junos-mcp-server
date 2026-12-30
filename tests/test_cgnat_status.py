#!/usr/bin/env python3
"""Unit tests for the read-only get_cgnat_status tool and utils.cgnat parsers.

Fixtures are CLI outputs from an SRX4700 CGNAT reference test (Junos 24.4R2)
and the SRX4600 CGN TechPost, trimmed to a few rows.
"""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import jmcp
from jnpr.junos.exception import ConnectClosedError, RpcError, RpcTimeoutError
from tests.test_device_data import get_device
from utils import cgnat

PORT_BLOCK = """
Pool name: src-nat64-1
Port-overloading-factor:     1      Port block size: 2000
Max port blocks per host:    4      Port block active timeout:     0
Last active block recycle timeout: 120
Used/total port blocks: 0/65536
Pool name: src-pba-14
Port-overloading-factor:     1      Port block size: 500
Max port blocks per host:    4      Port block active timeout:     0
Last active block recycle timeout: 120
Used/total port blocks: 729/864
Host_IP                        External_IP                     Port_Block        Ports_Used/        Block_State/
                                                                 Range           Ports_Total        Left_Time(s)
10.14.24.7                     172.14.0.7                      32024-32523           0/500*1           Query/110
10.14.16.8                     172.14.0.8                       1524-2023            0/500*1           Query/105
10.14.0.14                     172.14.0.14                     62024-62523           1/500*1          Active/-
10.14.16.18                    172.14.0.18                      2524-3023            1/500*1          Active/-
10.14.24.18                    172.14.0.18                     58524-59023           0/500*1           Query/68
"""

PORT_BLOCK_HOST = """
Pool name: src-pba-5
Port-overloading-factor:     1      Port block size: 500
Max port blocks per host:    4      Port block active timeout:     0
Last active block recycle timeout: 120
Used/total port blocks per host: 4/4
Host_IP                        External_IP                     Port_Block        Ports_Used/        Block_State/
                                                                 Range           Ports_Total        Left_Time(s)
10.5.0.6                       172.5.0.6                       14524-15023         500/500*1          Active/-
10.5.0.6                       172.5.0.6                       27024-27523         500/500*1        Inactive/-
10.5.0.6                       172.5.0.6                       54024-54523         500/500*1        Inactive/-
10.5.0.6                       172.5.0.6                       60524-61023         500/500*1        Inactive/-
"""

DETERMINISTIC = """
Pool name: src-dnat-5
Port-overloading-factor:     1      Port block size: 2000
Used/total port blocks: 1/65536
Host_IP                        External_IP                        Port_Block              Ports_Used/
                                                                     Range                 Ports_Total
10.5.0.6                       172.5.0.0                         13024-15023               2000/2000*1
"""

POOL_ALL = """
Total pools: 1
Pool name                  : CGN-PBA-POOL
Pool id                    : 4
Routing instance           : default
Host address base          : 0.0.0.0
Port                       : [1024, 65535]
port overloading           : 1
Total addresses            : 1
Translation hits           : 1234
Address range                        Single Ports   Twin Ports
     10.150.0.1 - 10.150.0.1              12              0
Total used ports           :         12              0
"""

MONITORING = """
                  Flow session   Flow session     CP session     CP session
FPC PIC CPU Mem        current        maximum        current        maximum
  0   0   1 18          10128       44040192              0              0
"""

FLOW_SUMMARY = """
Valid sessions: 2000
Pending sessions: 0
Invalidated sessions: 3597
Sessions in other states: 0
Total sessions: 5597
"""

FLOW_STATS = """
    Current sessions: 644383
    Packets received: 2571372129
    Packets transmitted: 1536329509
    Packets forwarded/queued: 40013
    Packets copied: 945319252
    Packets dropped: 89683379
    Services-offload packets processed: 61341780228
    Fragment packets: 19782641
"""

LOG_STATS = """
Log Module Statistics
Name               Generated          Discarded
--------------------------------------------
UTM               0            0
SCREEN              1304           0
NAT              1846321            232
FLOW               8336011           0
"""

PERSISTENT = """
binding total : 2097152
binding in use : 2983
enode total : 67108864
enode in use : 0
"""

HA_INFO = """
Node Status: ONLINE
Local-id: 1
HA Peer Information:
  Peer Id: 2        IP address: 192.168.255.3 Interface: lo0.10
  Encrypted: NO        Conn State: UP
  Cold Sync Status: IN-PROGRESS
  Peer ICD Conn State: UP
Services Redundancy Group: 0
    Current State: ONLINE
Services Redundancy Group: 1
    Deployment Type: ROUTING
    Status: ACTIVE
    Activeness Priority: 200
    Control Plane State: READY
"""


def fake_run(outputs: dict):
    def run(command: str) -> str:
        for prefix, text in outputs.items():
            if command.startswith(prefix):
                return text
        return "error: syntax error"

    return run


ALL_OUTPUTS = {
    "show security nat source summary": "Total pools: 1\nTotal rules: 2\n",
    "show security nat source pool all": POOL_ALL,
    "show security nat source port-block host-ip": PORT_BLOCK_HOST,
    "show security nat source port-block": PORT_BLOCK,
    "show security nat source deterministic": DETERMINISTIC,
    "show security nat source persistent-nat-table summary": PERSISTENT,
    "show security monitoring": MONITORING,
    "show security flow session protocol tcp summary": "Total sessions: 536961\n",
    "show security flow session protocol udp summary": "Total sessions: 136829\n",
    "show security flow session summary": FLOW_SUMMARY,
    "show security flow statistics": FLOW_STATS,
    "show security log statistics": LOG_STATS,
    "show chassis high-availability information": HA_INFO,
}


class CgnatParserTests(unittest.TestCase):
    def test_port_block_pools_and_rows(self):
        pools = cgnat.parse_port_blocks(PORT_BLOCK)
        self.assertEqual([p["pool"] for p in pools], ["src-nat64-1", "src-pba-14"])
        pba = pools[1]
        self.assertEqual(pba["block_size"], 500)
        self.assertEqual(pba["max_blocks_per_host"], 4)
        self.assertEqual(pba["last_block_recycle_timeout"], 120)
        self.assertEqual((pba["used_blocks"], pba["total_blocks"]), (729, 864))
        self.assertEqual(pba["used_perc"], 84.38)
        self.assertEqual(pba["listed_blocks"], 5)
        self.assertEqual(pba["block_states"], {"Query": 3, "Active": 2})
        self.assertEqual(pba["query_share_perc"], 60.0)
        self.assertEqual(pba["hosts_per_external_ip_max"], 2)
        self.assertEqual(pba["blocks"][0]["left_time"], 110)
        self.assertIsNone(pba["blocks"][2]["left_time"])

    def test_port_block_host_at_max(self):
        (pool,) = cgnat.parse_port_blocks(PORT_BLOCK_HOST)
        self.assertEqual(pool["host_used_blocks"], 4)
        self.assertEqual(pool["hosts_at_max_blocks"], 1)
        self.assertEqual(pool["hosts_at_max_blocks_sample"], ["10.5.0.6"])
        self.assertEqual(pool["blocks_per_host_distribution"], {"4": 1})

    def test_deterministic_full_block(self):
        (pool,) = cgnat.parse_port_blocks(DETERMINISTIC)
        self.assertEqual(pool["blocks"][0]["ports_used"], 2000)
        self.assertNotIn("state", pool["blocks"][0])
        self.assertEqual(pool["hosts_with_full_block"], 1)

    def test_source_pool_all(self):
        (pool,) = cgnat.parse_source_pools(POOL_ALL)
        self.assertEqual(pool["pool"], "CGN-PBA-POOL")
        self.assertEqual(pool["translation_hits"], 1234)
        self.assertEqual(pool["total_addresses"], 1)
        self.assertEqual(pool["address_ranges"][0]["single_ports"], 12)
        self.assertEqual(pool["total_used_single_ports"], 12)

    def test_monitoring_and_logs(self):
        (row,) = cgnat.parse_security_monitoring(MONITORING)
        self.assertEqual(row["sessions_current"], 10128)
        self.assertEqual(row["sessions_max"], 44040192)
        logs = cgnat.parse_log_statistics(LOG_STATS)
        self.assertEqual(
            logs["NAT"],
            {"generated": 1846321, "discarded": 232, "discarded_perc": 0.01},
        )

    def test_session_summary_sums_spus(self):
        text = (
            "Flow Sessions on FPC0 PIC1:\nValid sessions: 10\nTotal sessions: 12\n\n"
            "Flow Sessions on FPC0 PIC2:\nValid sessions: 5\nTotal sessions: 6\n"
        )
        parsed = cgnat.parse_session_summary(text)
        self.assertEqual(parsed["valid_sessions"], 15)
        self.assertEqual(parsed["total_sessions"], 18)
        self.assertEqual(
            cgnat.parse_session_summary(FLOW_SUMMARY)["invalidated_sessions"], 3597
        )

    def test_flow_statistics_sum_spus(self):
        text = (
            "Flow Statistics of FPC0 PIC0:\n"
            "    Packets received: 1000\n"
            "    Services-offload packets processed: 9000\n"
            "    Fragment packets: 10\n"
            "Flow Statistics of FPC0 PIC1:\n"
            "    Packets received: 5000\n"
            "    Services-offload packets processed: 1000\n"
            "    Fragment packets: 50\n"
        )
        status = cgnat.collect_cgnat_status(
            fake_run({"show security flow statistics": text}),
            sections=["flow_statistics"],
        )
        flow = status["sections"]["flow_statistics"]
        self.assertEqual(flow["packets_received"], 6000)
        self.assertEqual(flow["services_offload_packets_processed"], 10000)
        self.assertEqual(status["kpis"]["services_offload_share_perc"], 62.5)
        self.assertEqual(status["kpis"]["fragment_share_perc"], 1.0)

    def test_flow_statistics_chassis_summary_not_added(self):
        # SRX5800 layout: one block per SPU, then the chassis totals.
        text = (
            "  Flow Statistics of FPC1 PIC0:\n"
            "    Current sessions: 0\n"
            "    Packets received: 0\n"
            "    Services-offload packets processed: 0\n\n"
            "  Flow Statistics of FPC1 PIC1:\n"
            "    Current sessions: 30\n"
            "    Packets received: 1000\n"
            "    Services-offload packets processed: 9000\n\n"
            "  Flow Statistics of FPC3 PIC0:\n"
            "    Current sessions: 20\n"
            "    Packets received: 5000\n"
            "    Services-offload packets processed: 1000\n\n"
            "  Flow Statistics Summary:\n"
            "    System total valid sessions: 48\n"
            "    Packets received: 6000\n"
            "    Services-offload packets processed: 10000\n"
        )
        self.assertEqual(
            cgnat.parse_kv(text, sum_repeated=True),
            {
                "current_sessions": 50,
                "packets_received": 6000,
                "services_offload_packets_processed": 10000,
                "system_total_valid_sessions": 48,
            },
        )

    def test_flow_statistics_single_spu_unchanged(self):
        self.assertEqual(
            cgnat.parse_kv(FLOW_STATS, sum_repeated=True), cgnat.parse_kv(FLOW_STATS)
        )

    def test_persistent_nat_sums_spus(self):
        status = cgnat.collect_cgnat_status(
            fake_run(
                {
                    "show security nat source persistent-nat-table summary": (
                        "binding total : 1000\nbinding in use : 900\n"
                        "binding total : 1000\nbinding in use : 100\n"
                    )
                }
            ),
            sections=["persistent_nat"],
        )
        kpis = status["kpis"]
        self.assertEqual(kpis["persistent_nat_bindings_total"], 2000)
        self.assertEqual(kpis["persistent_nat_bindings_in_use"], 1000)
        self.assertEqual(kpis["persistent_nat_bindings_used_perc"], 50.0)

    def test_ha(self):
        ha = cgnat.parse_ha_information(HA_INFO)
        self.assertEqual(ha["peer_conn_state"], "UP")
        self.assertEqual(ha["cold_sync_status"], "IN-PROGRESS")
        self.assertEqual(
            [(s["id"], s["state"]) for s in ha["srgs"]], [(0, "ONLINE"), (1, "ACTIVE")]
        )
        self.assertEqual(ha["srgs"][1]["activeness_priority"], 200)

    def test_summary_command_is_filtered(self):
        cmds = cgnat.build_commands(["port_blocks"])
        self.assertIn("| match", cmds["port_blocks"]["port_block"])
        cmds = cgnat.build_commands(["port_blocks"], block_detail=True)
        self.assertEqual(
            cmds["port_blocks"]["port_block"], "show security nat source port-block"
        )
        cmds = cgnat.build_commands(
            ["port_blocks", "deterministic"], host_ip="10.5.0.6"
        )
        self.assertTrue(
            cmds["deterministic"]["deterministic"].endswith("host-ip 10.5.0.6")
        )


class CgnatCollectTests(unittest.TestCase):
    def test_collect_all_kpis_and_findings(self):
        status = cgnat.collect_cgnat_status(fake_run(ALL_OUTPUTS))
        kpis = status["kpis"]
        # utility-MIB style keys from SRX_CGN.docx
        self.assertEqual(kpis["pba_blocks_src-pba-14_used"], 729)
        self.assertEqual(kpis["pba_blocks_src-pba-14_total"], 864)
        self.assertEqual(kpis["pba_blocks_used"], 729)
        self.assertEqual(kpis["pba_blocks_total"], 66400)
        # rounded up like pba-umib.py
        self.assertEqual(kpis["pba_blocks_src-pba-14_used_perc"], 85)
        self.assertEqual(kpis["pba_blocks_used_perc"], 2)
        self.assertEqual(kpis["session_count_tcp"], 536961)
        self.assertEqual(kpis["session_count_udp"], 136829)
        self.assertNotIn("session_count_gre", kpis)
        self.assertEqual(kpis["persistent_nat_bindings_in_use"], 2983)
        self.assertEqual(kpis["services_offload_share_perc"], 95.98)
        self.assertEqual(kpis["log_nat_discarded"], 232)
        self.assertEqual(kpis["nat_translation_hits_total"], 1234)
        checks = {f["check"]: f["severity"] for f in status["findings"]}
        self.assertEqual(checks["pba_pool_utilization"], "warning")
        self.assertEqual(checks["pba_query_state_share"], "info")
        self.assertEqual(checks["nat_log_discards"], "warning")
        self.assertEqual(checks["mnha_cold_sync_status"], "critical")
        self.assertEqual(status["findings"][0]["severity"], "critical")
        # GRE / ESP / ICMP summaries failed but the sessions section survives
        self.assertIn("sessions", status["sections"])
        self.assertIn("protocol_gre", status["errors"]["sessions"])

    def test_rpc_pool_blocks_override_text(self):
        calls = []

        def pool_blocks(name):
            calls.append(name)
            if name == "src-nat64-1":
                raise cgnat.PoolBlocksError("rpc failed")
            return (100, 1000)

        status = cgnat.collect_cgnat_status(
            fake_run(ALL_OUTPUTS), sections=["port_blocks"], pool_blocks=pool_blocks
        )
        self.assertEqual(calls, ["src-nat64-1", "src-pba-14"])
        kpis = status["kpis"]
        self.assertEqual(kpis["pba_blocks_src-pba-14_used"], 100)
        self.assertEqual(kpis["pba_blocks_src-pba-14_used_perc"], 10)
        # failed RPC keeps the text numbers for that pool
        self.assertEqual(kpis["pba_blocks_src-nat64-1_total"], 65536)
        self.assertIn("src-nat64-1", status["errors"]["pool_blocks_rpc"])

    def _utilization(self, status):
        return [
            (f["severity"], f["message"].split(":")[0])
            for f in status["findings"]
            if f["check"] == "pba_pool_utilization"
        ]

    def test_full_pool_found_from_pool_all_only(self):
        full = POOL_ALL.replace(
            "Address range ",
            "Used/total port blocks     : 2000/2016\nAddress range ",
            1,
        )
        for sections in (["pools"], ["pools", "port_blocks"]):
            with self.subTest(sections=sections):  # port-block fails in the second
                status = cgnat.collect_cgnat_status(
                    fake_run({"show security nat source pool all": full}),
                    sections=sections,
                )
                self.assertEqual(
                    status["kpis"]["pba_blocks_CGN-PBA-POOL_used_perc"], 100
                )
                self.assertEqual(
                    self._utilization(status), [("critical", "Pool CGN-PBA-POOL")]
                )

    def test_pool_finding_follows_rpc_counts(self):
        # The text says 729/864 (warning) for src-pba-14 and 0 for src-nat64-1.
        counts = {"src-nat64-1": (950, 1000), "src-pba-14": (1, 1000)}
        status = cgnat.collect_cgnat_status(
            fake_run(ALL_OUTPUTS), sections=["port_blocks"], pool_blocks=counts.get
        )
        self.assertEqual(self._utilization(status), [("critical", "Pool src-nat64-1")])

    def test_failed_section_is_reported_not_parsed(self):
        outputs = dict(ALL_OUTPUTS)
        outputs["show chassis high-availability information"] = (
            "error: High Availability is not configured"
        )
        status = cgnat.collect_cgnat_status(fake_run(outputs), sections=["ha"])
        self.assertNotIn("ha", status["sections"])
        self.assertIn("ha", status["errors"])
        self.assertEqual(status["findings"], [])

    def test_row_trim(self):
        status = cgnat.collect_cgnat_status(
            fake_run(ALL_OUTPUTS),
            sections=["port_blocks"],
            block_detail=True,
            max_rows=2,
        )
        pool = status["sections"]["port_blocks"]["pools"][1]
        self.assertEqual(len(pool["blocks"]), 2)
        self.assertTrue(pool["blocks_truncated"])
        self.assertEqual(pool["listed_blocks"], 5)


class CgnatHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._original_devices = jmcp.devices.copy()
        jmcp.connection_pool.close_all(shutdown=False)
        jmcp.devices = {"srx1": get_device("router1")}

    def tearDown(self):
        jmcp.devices = self._original_devices
        jmcp.connection_pool.close_all(shutdown=False)

    @patch("jmcp.Device")
    async def test_handler_runs_only_show_commands(self, mock_device_class):
        device = MagicMock()
        reply = MagicMock()
        reply.findtext.side_effect = lambda path: {
            ".//source-pool-blk-used": "7",
            ".//source-pool-blk-total": "264192",
        }[path]
        device.rpc.retrieve_source_nat_pool_information.return_value = reply
        run = fake_run(ALL_OUTPUTS)
        device.cli.side_effect = lambda command, warning=False: run(command)
        mock_device_class.return_value = device

        result = await jmcp.handle_get_cgnat_status(
            {"router_name": "srx1", "host_ip": "10.5.0.6"}, context=MagicMock()
        )
        payload = json.loads(result[0].text)
        self.assertEqual(payload["router_name"], "srx1")
        self.assertEqual(payload["kpis"]["pba_blocks_src-pba-5_used"], 7)
        device.rpc.retrieve_source_nat_pool_information.assert_called_with(
            normalize=True, pool_name="src-pba-5"
        )
        sent = [c.args[0] for c in device.cli.call_args_list]
        self.assertTrue(sent)
        self.assertTrue(all(c.startswith("show ") for c in sent))
        self.assertIn("show security nat source port-block host-ip 10.5.0.6", sent)

    def _device(self, cli_error=None, rpc_error=None):
        device = MagicMock()
        run = fake_run(ALL_OUTPUTS)

        def fail(error):
            if isinstance(error, ConnectClosedError):
                device.connected = False  # as PyEZ does
            raise error

        def cli(command, warning=False):
            return fail(cli_error) if cli_error else run(command)

        def rpc(**kwargs):
            return fail(rpc_error)

        device.cli.side_effect = cli
        device.rpc.retrieve_source_nat_pool_information.side_effect = rpc
        return device

    async def _status_text(self):
        result = await jmcp.handle_get_cgnat_status(
            {"router_name": "srx1"}, context=MagicMock()
        )
        self.assertEqual(len(result), 1)
        return result

    @patch("jmcp.Device")
    async def test_dead_session_stops_and_is_evicted(self, mock_device_class):
        def errors():
            dev = MagicMock()
            return RpcTimeoutError(dev, "cmd", 360), ConnectClosedError(dev)

        for where in ("cli", "rpc"):
            for error in errors():
                with self.subTest(where=where, error=type(error).__name__):
                    jmcp.connection_pool.close_all(shutdown=False)
                    dead = self._device(**{f"{where}_error": error})
                    healthy = self._device(rpc_error=RpcError())
                    mock_device_class.side_effect = [dead, healthy]

                    result = await self._status_text()
                    self.assertTrue(jmcp._is_error_content(result), result[0].text)
                    failing = (
                        dead.cli
                        if where == "cli"
                        else dead.rpc.retrieve_source_nat_pool_information
                    )
                    self.assertEqual(failing.call_count, 1)
                    dead.close.assert_called()

                    # The next call opens a fresh session.
                    json.loads((await self._status_text())[0].text)
                    healthy.cli.assert_called()

    @patch("jmcp.Device")
    async def test_unsupported_command_does_not_hide_the_rest(self, mock_device_class):
        device = self._device(rpc_error=RpcError())
        run = fake_run(ALL_OUTPUTS)

        def cli(command, warning=False):
            if command == "show security log statistics":
                raise RpcError()
            return run(command)

        device.cli.side_effect = cli
        mock_device_class.return_value = device
        payload = json.loads((await self._status_text())[0].text)
        self.assertIn("log_statistics", payload["errors"])
        self.assertIn("src-pba-14", payload["errors"]["pool_blocks_rpc"])
        self.assertIn("ha", payload["sections"])
        self.assertEqual(payload["kpis"]["pba_blocks_src-pba-14_used"], 729)

    async def test_handler_validates_input(self):
        ctx = MagicMock()
        bad = [
            {"router_name": "missing"},
            {"router_name": "srx1", "host_ip": "10.0.0.1; request system reboot"},
            {"router_name": "srx1", "sections": ["pools", "bogus"]},
            {"router_name": "srx1", "sections": ["deterministic"]},
        ]
        for args in bad:
            text = (await jmcp.handle_get_cgnat_status(args, context=ctx))[0].text
            self.assertTrue(
                text.startswith("Error") or "not found" in text, msg=f"{args}: {text}"
            )


if __name__ == "__main__":
    unittest.main()


VSRX_SESSION_SUMMARY = """
Unicast-sessions: 12
Multicast-sessions: 0
Services-offload-sessions: 0
Failed-sessions: 0
Sessions-in-drop-flow: 0
Sessions-in-use: 14
  Valid sessions: 12
  Pending sessions: 0
  Invalidated sessions: 2
  Sessions in other states: 0
Maximum-sessions: 524288
"""

VSRX_MONITORING = """
                  Flow session   Flow session     CP session     CP session
FPC PIC CPU Mem        current        maximum        current        maximum
  0   0   0  72             14         524288            N/A            N/A
"""

VSRX_POOL_ALL = """
Total pools: 2
Pool name                  : CGN-PBA-POOL
Pool id                    : 4
Routing instance           : default
Host address base          : 0.0.0.0
Port                       : [1024, 65535]
port overloading           : 1
Address assignment         : paired
Total addresses            : 1
Translation hits           : 65
Port block size            : 32
Max port blocks per host   : 4
Used/total port blocks     : 3/2016
Address range                        Single Ports   Twin Ports
     10.150.0.1 - 10.150.0.1              0              0
Total used ports           :         0              0

Pool name                  : CGN-DET-POOL
Pool id                    : 5
Translation hits           : 66
Port block size            : 100
Total addresses            : 1
"""


class VsrxFormatTests(unittest.TestCase):
    """vSRX 24.4R2 output shapes seen on the SRX03/SRX07 lab pair."""

    def test_session_summary_without_total_line(self):
        parsed = cgnat.parse_session_summary(VSRX_SESSION_SUMMARY)
        self.assertEqual(parsed["total_sessions"], 14)
        self.assertEqual(parsed["valid_sessions"], 12)
        self.assertEqual(parsed["invalidated_sessions"], 2)
        self.assertEqual(parsed["maximum_sessions"], 524288)

    def test_monitoring_with_na_cp_columns(self):
        (row,) = cgnat.parse_security_monitoring(VSRX_MONITORING)
        self.assertEqual(row["memory"], 72)
        self.assertEqual(row["sessions_current"], 14)
        self.assertEqual(row["sessions_max"], 524288)
        self.assertNotIn("cp_sessions_current", row)

    def test_pool_all_blocks_feed_kpis(self):
        pools = cgnat.parse_source_pools(VSRX_POOL_ALL)
        pba = pools[0]
        self.assertEqual((pba["used_blocks"], pba["total_blocks"]), (3, 2016))
        self.assertNotIn("used_blocks", pools[1])
        kpis = cgnat.derive_kpis({"pools": {"pools": pools}})
        self.assertEqual(kpis["pba_blocks_CGN-PBA-POOL_total"], 2016)
        self.assertEqual(kpis["pba_blocks_CGN-PBA-POOL_used_perc"], 1)
        self.assertNotIn("pba_blocks_CGN-DET-POOL_total", kpis)


# Verbatim from SRX03 (vSRX 24.4R2), get_cgnat_status include_raw, 2026-12-11
LIVE_NAT_SUMMARY = (
    "\nTotal port number usage for port translation pool: 129012\n"
    "Maximum port number for port translation pool: 50331648\n"
    "Total pools: 2\n"
    "Pool                 Address                  Routing              PAT  Total\n"
    "Name                 Range                    Instance                  Address\n"
    "CGN-PBA-POOL         10.150.0.1-10.150.0.1    default              yes  1    \n"
    "CGN-DET-POOL         10.150.1.1-10.150.1.1    default              yes  1    \n"
    "\nTotal rules: 2\n"
    "Rule name : CGN-PBA\n"
    "    Rule set  : CGN-KALI\n"
    "    Action    : CGN-PBA-POOL\n"
    "    From      : untrust               To : trust               \n"
    "Rule name : CGN-DET\n"
    "    Rule set  : CGN-KALI\n"
    "    Action    : CGN-DET-POOL\n"
    "    From      : untrust               To : trust               \n"
)

LIVE_LOG_STATS = (
    "\nLog Module Statistics\nName               Generated       Discarded\n"
    "--------------------------------------------\n"
    "NAT                10              0\n"
    "FLOW               10578           0\n"
    "STATEFUL-HA-OPEN   0               0\n"
    "\nLog stream Statistics\nName               send            Fail\n"
    "--------------------------------------------\n"
    "192.168.100.10     10575           0\n"
)


class LiveSrx03Tests(unittest.TestCase):
    def test_nat_summary_lists_every_rule(self):
        parsed = cgnat.parse_nat_summary(LIVE_NAT_SUMMARY)
        self.assertEqual(parsed["total_rules"], 2)
        self.assertEqual(parsed["total_pools"], 2)
        self.assertEqual([r["rule"] for r in parsed["rules"]], ["CGN-PBA", "CGN-DET"])
        self.assertEqual(parsed["rules"][1]["action"], "CGN-DET-POOL")
        self.assertEqual(
            (parsed["rules"][0]["from"], parsed["rules"][0]["to"]), ("untrust", "trust")
        )
        self.assertEqual(
            [p["pool"] for p in parsed["pools"]], ["CGN-PBA-POOL", "CGN-DET-POOL"]
        )
        self.assertTrue(parsed["pools"][0]["pat"])

    def test_log_modules_with_hyphen_and_stream_rows(self):
        modules = cgnat.parse_log_statistics(LIVE_LOG_STATS)
        self.assertIn("STATEFUL-HA-OPEN", modules)
        self.assertEqual(modules["FLOW"]["generated"], 10578)
        # the stream table row is not a module
        self.assertNotIn("192.168.100.10", modules)
