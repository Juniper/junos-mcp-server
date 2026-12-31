###
# Copyright (c) 1999-2025, Juniper Networks Inc.
#
#  All rights reserved.
#
#  License: Apache 2.0
#
#  THIS SOFTWARE IS PROVIDED BY Juniper Networks Inc. ''AS IS'' AND ANY
#  EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
#  WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
#  DISCLAIMED. IN NO EVENT SHALL Juniper Networks Inc. BE LIABLE FOR ANY
#  DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
#  (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
#  LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
#  ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
#  (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
#  SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
###

from __future__ import annotations as _annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import sys
import threading
import time
from contextlib import contextmanager
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Generic, Literal

import anyio
import mcp.types as types
import yaml
from jinja2 import StrictUndefined, TemplateError
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment
from jnpr.junos import Device
from jnpr.junos.exception import (
    ConnectError,
    ConfigLoadError,
    CommitError,
    LockError,
    RpcError,
    RpcTimeoutError,
)
from jnpr.junos.utils.config import Config
from lxml import etree
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.session import ServerSessionT
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.context import LifespanContextT, RequestContext, RequestT
from pydantic import BaseModel, Field
from pydantic.networks import AnyUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount
from utils.config import (
    prepare_connection_params,
    validate_all_devices,
)
from utils.token_file import DEFAULT_TOKENS_FILE
from utils import cgnat

# Setup logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
log = logging.getLogger("jmcp-server")

# Global variable for devices (parsed from JSON file)
devices = {}

# Junos MCP Server
JUNOS_MCP = "jmcp-server"


class ConnectionPool:
    """Thread-safe SSH connection pool for Junos devices.

    Reuses SSH sessions across tool calls instead of opening a new connection
    for every command. Idle connections are closed after a configurable timeout
    (default 300s, configurable via JMCP_POOL_IDLE_TIMEOUT env var).
    """

    def __init__(self, idle_timeout: int | None = None):
        self._connections: dict[str, dict] = {}
        self._pool_lock = threading.Lock()
        if idle_timeout is None:
            self._idle_timeout = 300
            env_val = os.getenv("JMCP_POOL_IDLE_TIMEOUT")
            if env_val is not None:
                try:
                    self._idle_timeout = int(env_val)
                except ValueError:
                    log.warning(
                        "Invalid JMCP_POOL_IDLE_TIMEOUT environment variable "
                        "value: %s. Using default idle timeout.",
                        env_val,
                    )
        else:
            self._idle_timeout = idle_timeout
        self._running = True
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop, daemon=True, name="pool-cleanup"
        )
        self._cleanup_thread.start()
        log.info("Connection pool initialized (idle_timeout=%ds)", self._idle_timeout)

    @contextmanager
    def get_connection(self, router_name: str, timeout: int = 360):
        """Get a pooled device connection. Creates or reuses as needed.

        Args:
            router_name: Name of the router (must exist in devices dict)
            timeout: Command timeout to set on the device

        Yields:
            An open jnpr.junos.Device instance

        Raises:
            ValueError: If connection params are invalid
            ConnectError: If SSH connection fails

        Note:
            Handlers reach the pool via anyio.to_thread.run_sync, which shares
            anyio's process-wide default thread limiter (40 tokens). A batch
            over >40 routers, or 40+ concurrent same-router calls, will queue at
            that ceiling; the per-router lock below also serializes same-router
            work.
        """
        entry = self._get_or_create_entry(router_name)
        entry["lock"].acquire()
        try:
            device = entry["device"]
            if device is None or not device.connected:
                if device is not None:
                    try:
                        device.close()
                    except Exception:
                        pass
                    entry["device"] = None
                device_info = devices[router_name]
                connect_params = prepare_connection_params(device_info, router_name)
                device = Device(**connect_params)
                try:
                    device.open()
                except Exception:
                    # open() may have partially established the transport before
                    # raising; close the local device so we don't leak it (it was
                    # never stored in entry["device"], so the except block below
                    # would not see it).
                    try:
                        device.close()
                    except Exception:
                        pass
                    raise
                entry["device"] = device
                log.info("Pool: opened new connection to %s", router_name)
            else:
                log.debug("Pool: reusing connection to %s", router_name)

            device.timeout = timeout
            yield device
        except Exception as exc:
            # Invalidate the pooled connection if it is no longer usable: either
            # the transport dropped (not connected), or an RPC timed out.
            # RpcTimeoutError leaves device.connected True but the session is no
            # longer reliable; pre-pooling, every call opened a fresh session so
            # a timeout never poisoned later calls — evict to preserve that.
            dev = entry["device"]
            if dev is not None and (
                not dev.connected or isinstance(exc, RpcTimeoutError)
            ):
                try:
                    dev.close()
                except Exception:
                    pass
                entry["device"] = None
            raise
        finally:
            # Refresh last_used on every borrow — success OR failure. Otherwise a
            # connection whose operation raised while still connected keeps
            # last_used at 0.0, and the idle-cleanup loop (which requires
            # last_used > 0) would never reap it.
            entry["last_used"] = time.time()
            entry["lock"].release()

    def _get_or_create_entry(self, router_name: str) -> dict:
        with self._pool_lock:
            if router_name not in self._connections:
                self._connections[router_name] = {
                    "device": None,
                    "lock": threading.Lock(),
                    "last_used": 0.0,
                }
            return self._connections[router_name]

    def _cleanup_loop(self):
        while self._running:
            time.sleep(60)
            self._cleanup_idle()

    def _cleanup_idle(self):
        now = time.time()
        # Collect idle candidates under the global lock, then close OUTSIDE it.
        # Holding _pool_lock across a blocking device.close() (a black-holed
        # device can stall on TCP/SSH timeout) would freeze every router's
        # borrow, since get_connection() needs the same lock. Mirrors close_all.
        candidates = []
        with self._pool_lock:
            for router_name, entry in self._connections.items():
                if (
                    entry["device"] is not None
                    and entry["last_used"] > 0
                    and (now - entry["last_used"]) > self._idle_timeout
                ):
                    candidates.append((router_name, entry))
        for router_name, entry in candidates:
            # Non-blocking: skip entries currently in use this cycle.
            if not entry["lock"].acquire(blocking=False):
                continue
            try:
                # Re-check under the lock: the entry may have been used or closed
                # between collection and acquiring the lock.
                if (
                    entry["device"] is not None
                    and entry["last_used"] > 0
                    and (now - entry["last_used"]) > self._idle_timeout
                ):
                    try:
                        entry["device"].close()
                    except Exception as e:
                        log.debug(
                            "Pool: error closing idle connection to %s: %s",
                            router_name,
                            e,
                        )
                    entry["device"] = None
                    log.info(
                        "Pool: closed idle connection to %s (idle %.0fs)",
                        router_name,
                        now - entry["last_used"],
                    )
            finally:
                entry["lock"].release()

    def close_all(self, shutdown: bool = True):
        """Close all pooled connections.

        Args:
            shutdown: If True (default), also stop the idle-cleanup thread —
                use on server shutdown. If False, drop all connections but
                keep the pool operational (cleanup thread keeps running) —
                use on device reload, where configs changed but the pool
                must keep serving.
        """
        if shutdown:
            self._running = False
        # Snapshot entries under the global lock, then close each under its own
        # per-router lock (outside the global lock, so a slow close can't block
        # unrelated routers). Do NOT clear _connections: clearing would detach an
        # entry that an in-flight get_connection() borrow already holds, leaving
        # the connection it is about to open untracked and never reaped. Leaving
        # device=None entries behind is cheap and keeps every connection
        # reapable.
        with self._pool_lock:
            entries = list(self._connections.items())
        for router_name, entry in entries:
            if shutdown:
                # Shutdown: don't wait on an in-flight op (the process is exiting
                # and the OS reclaims sockets) — skip busy entries so SIGTERM
                # during a long command doesn't hang teardown.
                if not entry["lock"].acquire(blocking=False):
                    continue
            else:
                # Reload: wait for in-flight ops so we don't sever a live RPC.
                entry["lock"].acquire()
            try:
                if entry["device"] is not None:
                    try:
                        entry["device"].close()
                    except Exception as e:
                        log.debug(
                            "Pool: error closing connection to %s: %s",
                            router_name,
                            e,
                        )
                    entry["device"] = None
            finally:
                entry["lock"].release()
        log.info("Connection pool: all connections closed")


# Global connection pool instance
connection_pool = ConnectionPool()


class Context(BaseModel, Generic[ServerSessionT, LifespanContextT, RequestT]):
    """Context object providing access to MCP capabilities.

    This provides a cleaner interface to MCP's RequestContext functionality.
    It gets injected into tool and resource functions that request it via type hints.

    To use context in a tool function, add a parameter with the Context type annotation:

    ```python
    @server.tool()
    def my_tool(x: int, ctx: Context) -> str:
        # Log messages to the client
        ctx.info(f"Processing {x}")
        ctx.debug("Debug info")
        ctx.warning("Warning message")
        ctx.error("Error message")

        # Report progress
        ctx.report_progress(50, 100)

        # Access resources
        data = ctx.read_resource("resource://data")

        # Get request info
        request_id = ctx.request_id
        client_id = ctx.client_id

        return str(x)
    ```

    The context parameter name can be anything as long as it's annotated with Context.
    The context is optional - tools that don't need it can omit the parameter.
    """

    _request_context: RequestContext[ServerSessionT, LifespanContextT, RequestT] | None
    _fastmcp: Server | None

    def __init__(
        self,
        *,
        request_context: (
            RequestContext[ServerSessionT, LifespanContextT, RequestT] | None
        ) = None,
        fastmcp: Server | None = None,
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self._request_context = request_context
        self._fastmcp = fastmcp

    @property
    def fastmcp(self) -> Server:
        """Access to the FastMCP server."""
        if self._fastmcp is None:
            raise ValueError("Context is not available outside of a request")
        return self._fastmcp

    @property
    def request_context(
        self,
    ) -> RequestContext[ServerSessionT, LifespanContextT, RequestT]:
        """Access to the underlying request context."""
        if self._request_context is None:
            raise ValueError("Context is not available outside of a request")
        return self._request_context

    async def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        """Report progress for the current operation.

        Args:
            progress: Current progress value e.g. 24
            total: Optional total value e.g. 100
            message: Optional message e.g. Starting render...
        """
        progress_token = (
            self.request_context.meta.progressToken
            if self.request_context.meta
            else None
        )

        if progress_token is None:
            return

        await self.request_context.session.send_progress_notification(
            progress_token=progress_token,
            progress=progress,
            total=total,
            message=message,
        )

    async def read_resource(self, uri: str | AnyUrl) -> Iterable[ReadResourceContents]:
        """Read a resource by URI.

        Args:
            uri: Resource URI to read

        Returns:
            The resource content as either text or bytes
        """
        assert (
            self._fastmcp is not None
        ), "Context is not available outside of a request"
        return await self._fastmcp.read_resource(uri)

    async def log(
        self,
        level: Literal["debug", "info", "warning", "error"],
        message: str,
        *,
        logger_name: str | None = None,
    ) -> None:
        """Send a log message to the client.

        Args:
            level: Log level (debug, info, warning, error)
            message: Log message
            logger_name: Optional logger name
            **extra: Additional structured data to include
        """
        await self.request_context.session.send_log_message(
            level=level,
            data=message,
            logger=logger_name,
            related_request_id=self.request_id,
        )

    @property
    def client_id(self) -> str | None:
        """Get the client ID if available."""
        return (
            getattr(self.request_context.meta, "client_id", None)
            if self.request_context.meta
            else None
        )

    @property
    def request_id(self) -> str:
        """Get the unique ID for this request."""
        return str(self.request_context.request_id)

    @property
    def session(self):
        """Access to the underlying session for advanced usage."""
        return self.request_context.session

    # Convenience methods for common log levels
    async def debug(self, message: str, **extra: Any) -> None:
        """Send a debug log message."""
        await self.log("debug", message, **extra)

    async def info(self, message: str, **extra: Any) -> None:
        """Send an info log message."""
        await self.log("info", message, **extra)

    async def warning(self, message: str, **extra: Any) -> None:
        """Send a warning log message."""
        await self.log("warning", message, **extra)

    async def error(self, message: str, **extra: Any) -> None:
        """Send an error log message."""
        await self.log("error", message, **extra)


def _run_junos_cli_command(
    router_name: str, command: str, timeout: int = 360, output_format: str = "text"
) -> str:
    """Internal helper to run a Junos CLI command using the connection pool."""
    log.debug(
        "Executing command %s on router %s with timeout %ss (internal)",
        command,
        router_name,
        timeout,
    )
    try:
        with connection_pool.get_connection(router_name, timeout) as junos_device:
            if output_format not in ("text", "xml", "json"):
                raise ValueError(f"Unsupported output format: {output_format}")
            op = junos_device.cli(command, format=output_format, warning=False)
            if output_format == "xml":
                if not isinstance(op, etree._Element):
                    raise ValueError("Device did not return an XML response.")
                parent = op.getparent()
                if parent is not None and len(parent) > 1:
                    op = parent
                return etree.tostring(op, encoding="unicode", pretty_print=True)
            if output_format == "json":
                if not isinstance(op, (dict, list)):
                    raise ValueError("Device did not return a JSON object or array.")
                return json.dumps(op, ensure_ascii=False, indent=2)
            return op
    except ValueError as ve:
        return f"Error: {ve}"
    except ConnectError as ce:
        return f"Connection error to {router_name}: {ce}"
    except Exception as e:
        return f"An error occurred: {e}"


def _run_junos_pfe_command(
    router_name: str, target: str, command: str, timeout: int = 360
):
    """
    Internal helper to connect and run a Junos PFE command.
    Returns:
        dict: {target: result_text} on success
        str: error message on failure
    """
    log.debug(
        "Executing command %s on router %s with timeout %ss (internal)",
        command,
        router_name,
        timeout,
    )
    try:
        with connection_pool.get_connection(router_name, timeout) as junos_device:
            op = junos_device.rpc.request_pfe_execute(target=target, command=command)
            result_text = op.text if hasattr(op, "text") else str(op)
            return {target: result_text}
    except ValueError as ve:
        return f"Error: {ve}"
    except ConnectError as ce:
        return f"Connection error to {router_name}: {ce}"
    except Exception as e:
        return f"An error occurred: {e}"


def get_timeout_with_fallback(arguments_timeout: int = None) -> int:
    """Get timeout value with fallback priority: arguments -> ENV -> default (360)"""
    if arguments_timeout is not None:
        return arguments_timeout

    env_timeout = os.getenv("JUNOS_TIMEOUT")
    if env_timeout is not None:
        try:
            return int(env_timeout)
        except ValueError:
            log.warning(
                "Invalid JUNOS_TIMEOUT environment variable value: %s. "
                "Using default timeout.",
                env_timeout,
            )

    return 360


def _split_blocklist_pattern_tokens(pattern: str) -> list[str]:
    """Split a pattern without breaking regex character classes containing spaces."""
    tokens: list[str] = []
    current: list[str] = []
    in_char_class = False
    escaped = False

    for char in pattern:
        if escaped:
            current.append(char)
            escaped = False
            continue

        if char == "\\":
            current.append(char)
            escaped = True
            continue

        if char == "[":
            in_char_class = True
        elif char == "]" and in_char_class:
            in_char_class = False

        if char.isspace() and not in_char_class:
            if current:
                tokens.append("".join(current))
                current = []
            continue

        current.append(char)

    if current:
        tokens.append("".join(current))

    return tokens


def _matches_blocklist_tokens(value: str, pattern: str) -> bool:
    """Match a blocked prefix, including abbreviated literal Junos keywords."""
    value_tokens = value.split()
    pattern_tokens = _split_blocklist_pattern_tokens(pattern)
    if len(value_tokens) < len(pattern_tokens):
        return False

    regex_metacharacters = frozenset(".^$*+?{}[]\\|()")
    for value_token, pattern_token in zip(value_tokens, pattern_tokens):
        if regex_metacharacters.isdisjoint(pattern_token):
            if not pattern_token.startswith(value_token):
                return False
        elif not re.fullmatch(pattern_token, value_token):
            return False

    return True


def _read_blocklist_patterns(
    block_file: str,
) -> tuple[Path, list[str] | None, str | None]:
    """Resolve block_file and read its non-comment patterns.

    Returns (resolved path, patterns, error). On a missing or unreadable file
    patterns is None and error holds the refusal message: callers fail closed.
    """
    block_file_path = Path(block_file)
    if not block_file_path.is_absolute() and not block_file_path.exists():
        block_file_path = Path(__file__).resolve().parent / block_file

    if not block_file_path.exists():
        return (
            block_file_path,
            None,
            f"Error: blocklist file '{block_file_path}' not found. "
            "Refusing to apply configuration.",
        )

    try:
        with open(block_file_path, "r", encoding="utf-8") as f:
            patterns = [
                line.strip()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except OSError as e:
        return (
            block_file_path,
            None,
            f"Error: unable to read blocklist file '{block_file_path}': {e}",
        )
    return block_file_path, patterns, None


def _first_blocked_config_line(
    config_lines: list[str],
    patterns: list[str],
    block_file_path: Path,
    what: str,
) -> tuple[bool, str | None]:
    """Match normalized config lines against blocklist patterns, first hit wins."""
    for pattern in patterns:
        for config_line in config_lines:
            try:
                matches = _matches_blocklist_tokens(config_line, pattern)
            except re.error as e:
                return (
                    True,
                    f"Error: invalid regex in '{block_file_path}': '{pattern}' ({e})",
                )

            if matches:
                return True, (
                    f"Blocked configuration rejected: {what} '{config_line}' "
                    f"matches blocked pattern '{pattern}'"
                )

    return False, None


def check_config_blocklist(
    config_text: str, block_file: str = "block.cfg"
) -> tuple[bool, str | None]:
    """Return whether the submitted config should be blocked based on tokenized regex patterns.

    This is the cheap pre-check on the text the client sent, before any device
    is touched. It only understands one `set` statement per line, so it is not
    the guardrail: a change expressed as text/xml, under `edit`, via a group,
    or as a combined `set ... class ... authentication ...` line passes it.
    check_candidate_blocklist, run against the device's candidate after the
    load, catches those.
    """
    if not config_text:
        return False, None

    block_file_path, blocked_patterns, error = _read_blocklist_patterns(block_file)
    if error:
        return True, error

    config_lines = [
        " ".join(line.split()) for line in config_text.splitlines() if line.strip()
    ]
    return _first_blocked_config_line(
        config_lines, blocked_patterns, block_file_path, "line"
    )


def _config_set_lines(
    dev: Device,
    database: str,
    inherit: bool = True,
    filter_xml: str | None = None,
) -> list[str]:
    """One configuration database as `| display set` lines.

    With inherit=True (`| display inheritance`) Junos expands apply-groups
    into the target hierarchies and drops the `groups`/`apply-groups`
    statements themselves, so the lines describe what the device will
    actually run. filter_xml narrows the fetch to one hierarchy, e.g.
    "groups". Verified on an MX240 running Junos 23.4R2 (the reply is a
    <configuration-set> text element).
    """
    options = {"database": database, "format": "set"}
    if inherit:
        options["inherit"] = "inherit"
    reply = dev.rpc.get_config(filter_xml=filter_xml, options=options)
    if not isinstance(reply, etree._Element):
        raise ValueError(f"unexpected {database} configuration reply: {reply!r}")
    node = (
        reply
        if reply.tag == "configuration-set"
        else reply.find(".//configuration-set")
    )
    if node is None:
        raise ValueError(f"{database} configuration reply has no <configuration-set>")
    return [
        " ".join(line.split())
        for line in (node.text or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


# How a statement present in the committed config but gone from the candidate
# reads as a change: a removed `set` is a `delete`, and so on.
_REMOVAL_VERBS = {
    "set": "delete",
    "deactivate": "activate",
    "activate": "deactivate",
    "protect": "unprotect",
    "unprotect": "protect",
}


def _set_lines_diff(before: list[str], after: list[str]) -> list[str]:
    """Statements added in `after` plus, verb-flipped, those dropped from `before`."""
    before_set, after_set = set(before), set(after)
    changes = [line for line in after if line not in before_set]
    for line in before:
        if line in after_set:
            continue
        verb, _, rest = line.partition(" ")
        changes.append(f"{_REMOVAL_VERBS.get(verb, verb)} {rest}".strip())
    return changes


def _candidate_change_lines(dev: Device) -> list[str]:
    """Set-format statements the candidate adds to or removes from the committed config.

    Two views are diffed, so the result is independent of how the change was
    submitted (set/text/xml, `edit` context, apply-groups):

    * both databases with group inheritance resolved, which is what the
      device would run;
    * the `groups` hierarchy of both databases as written, with the
      `groups <name>` prefix stripped. The inherited view drops group bodies
      and hides an inherited statement that a directly configured one
      overrides, so a blocked statement planted in an applied group would
      otherwise sit dormant, pass, and take effect whenever the direct
      statement is removed.
    """
    changes = _set_lines_diff(
        _config_set_lines(dev, "committed"), _config_set_lines(dev, "candidate")
    )
    group_changes = _set_lines_diff(
        _config_set_lines(dev, "committed", inherit=False, filter_xml="groups"),
        _config_set_lines(dev, "candidate", inherit=False, filter_xml="groups"),
    )
    for line in group_changes:
        tokens = line.split()
        # "<verb> groups <name> <statement...>" -> "<verb> <statement...>"
        if len(tokens) >= 4 and tokens[1] == "groups":
            changes.append(" ".join([tokens[0], *tokens[3:]]))
    return list(dict.fromkeys(changes))


def check_candidate_blocklist(
    dev: Device, block_file: str = "block.cfg"
) -> tuple[bool, str | None]:
    """Check the loaded candidate's effective changes against block.cfg.

    Call after a load and before any commit check or commit, while the
    configuration is locked. Fails closed if the blocklist or the device's
    configuration cannot be read; an RpcTimeoutError propagates so the caller
    drops the session as it would for any other timeout. With no patterns
    configured the device is not queried.
    """
    block_file_path, patterns, error = _read_blocklist_patterns(block_file)
    if error:
        return True, error
    if not patterns:
        return False, None

    try:
        changes = _candidate_change_lines(dev)
    except RpcTimeoutError:
        raise
    except Exception as e:
        return True, (
            "Error: could not read the candidate configuration to check it "
            f"against '{block_file_path}' ({e}). Refusing to commit."
        )

    return _first_blocked_config_line(
        changes, patterns, block_file_path, "resulting candidate change"
    )


def check_command_blocklist(
    command: str, block_file: str = "block.cmd"
) -> tuple[bool, str | None]:
    """Return whether the submitted operational command should be blocked.

    Each non-comment line in block.cmd is treated as a regex prefix pattern. If the
    normalized command starts with any pattern, command execution is rejected.
    """
    if not command:
        return False, None

    block_file_path = Path(block_file)
    if not block_file_path.is_absolute() and not block_file_path.exists():
        block_file_path = Path(__file__).resolve().parent / block_file

    if not block_file_path.exists():
        return (
            True,
            f"Error: blocklist file '{block_file_path}' not found. Refusing to execute command.",
        )

    try:
        with open(block_file_path, "r", encoding="utf-8") as f:
            blocked_patterns = [
                line.strip()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except OSError as e:
        return True, f"Error: unable to read blocklist file '{block_file_path}': {e}"

    normalized_command = " ".join(command.split())

    for pattern in blocked_patterns:
        try:
            if re.match(pattern, normalized_command) or _matches_blocklist_tokens(
                normalized_command, pattern
            ):
                return True, (
                    f"Blocked command rejected: command '{normalized_command}' "
                    f"matches blocked pattern '{pattern}'"
                )
        except re.error as e:
            return (
                True,
                f"Error: invalid regex in '{block_file_path}': '{pattern}' ({e})",
            )

    return False, None


# Pipe stages permitted in read-only mode: only the ones the device applies to
# a NETCONF <command>. Text filters (match, except, count, find, last, ...) and
# no-more are CLI features the device silently ignores over NETCONF, so they
# are rejected rather than returning unfiltered output. Stages that write files
# (save, tee, append) or loop (refresh) are rejected as well.
READ_ONLY_PIPE_STAGES = frozenset({"compare", "display"})


def _split_cli_pipeline(command: str) -> list[str] | None:
    """Split a CLI command on '|' outside double quotes.

    Returns None when a double quote is left unbalanced.
    """
    segments: list[str] = []
    current: list[str] = []
    in_quotes = False
    for char in command:
        if char == '"':
            in_quotes = not in_quotes
        if char == "|" and not in_quotes:
            segments.append("".join(current))
            current = []
            continue
        current.append(char)
    if in_quotes:
        return None
    segments.append("".join(current))
    return [" ".join(segment.split()) for segment in segments]


def _matches_allowlist_tokens(value: str, pattern: str) -> bool:
    """Match an allowed prefix pattern against full Junos keywords.

    Unlike the blocklist, literal tokens must match exactly: an abbreviation
    such as 'sh' could expand to a different command on the device. A final
    '$' token ends the pattern: the command may not have further tokens.
    """
    value_tokens = value.split()
    pattern_tokens = _split_blocklist_pattern_tokens(pattern)
    exact = bool(pattern_tokens) and pattern_tokens[-1] == "$"
    if exact:
        pattern_tokens = pattern_tokens[:-1]
        if len(value_tokens) != len(pattern_tokens):
            return False
    if len(value_tokens) < len(pattern_tokens):
        return False

    regex_metacharacters = frozenset(".^$*+?{}[]\\|()")
    for value_token, pattern_token in zip(value_tokens, pattern_tokens):
        if regex_metacharacters.isdisjoint(pattern_token):
            if value_token != pattern_token:
                return False
        elif not re.fullmatch(pattern_token, value_token):
            return False

    return True


def check_command_allowlist(
    command: str, allow_file: str = "allow.cmd"
) -> tuple[bool, str | None]:
    """Return whether an operational command is rejected in read-only mode.

    The command (before any pipe) must start with a pattern from allow.cmd,
    using full keywords, and every pipe stage must start with a keyword from
    READ_ONLY_PIPE_STAGES. Fails closed: a missing or unreadable allowlist,
    an empty command or an unbalanced quote rejects the command.
    """
    allow_file_path = Path(allow_file)
    if not allow_file_path.is_absolute() and not allow_file_path.exists():
        allow_file_path = Path(__file__).resolve().parent / allow_file

    if not allow_file_path.exists():
        return (
            True,
            f"Error: allowlist file '{allow_file_path}' not found. "
            "Refusing to execute command in read-only mode.",
        )

    try:
        with open(allow_file_path, "r", encoding="utf-8") as f:
            allowed_patterns = [
                line.strip()
                for line in f
                if line.strip() and not line.strip().startswith("#")
            ]
    except OSError as e:
        return True, f"Error: unable to read allowlist file '{allow_file_path}': {e}"

    segments = _split_cli_pipeline(command or "")
    if segments is None:
        return True, "Command rejected in read-only mode: unbalanced double quote."

    base_command, pipe_stages = segments[0], segments[1:]
    if not base_command:
        return True, "Command rejected in read-only mode: empty command."

    for stage in pipe_stages:
        keyword = stage.split()[0] if stage else ""
        if keyword not in READ_ONLY_PIPE_STAGES:
            return True, (
                f"Command rejected in read-only mode: pipe stage '| {stage}' "
                "is not allowed. Allowed pipe stages: "
                + ", ".join(sorted(READ_ONLY_PIPE_STAGES))
                + ". Text filters such as match, count or last are ignored by "
                "the device over NETCONF; narrow the output with command "
                "arguments instead (e.g. 'show interfaces terse et-*')."
            )

    for pattern in allowed_patterns:
        try:
            if _matches_allowlist_tokens(base_command, pattern):
                return False, None
        except re.error as e:
            return (
                True,
                f"Error: invalid regex in '{allow_file_path}': '{pattern}' ({e})",
            )

    return True, (
        f"Command rejected in read-only mode: '{base_command}' matches no "
        f"pattern in '{allow_file_path.name}'. Use full keywords, not "
        "abbreviations."
    )


def validate_token_from_file(
    token: str, token_file: str | Path = DEFAULT_TOKENS_FILE
) -> bool:
    """Validate a token against the configured token file."""
    try:
        if not os.path.exists(token_file):
            return False

        with open(token_file, "r", encoding="utf-8") as f:
            tokens = json.load(f)

        presented_token = token.encode("utf-8")
        token_is_valid = False
        for token_data in tokens.values():
            stored_token = token_data.get("token")
            if isinstance(stored_token, str):
                token_is_valid |= secrets.compare_digest(
                    stored_token.encode("utf-8"), presented_token
                )

        return token_is_valid
    except (json.JSONDecodeError, OSError, AttributeError):
        return False


class BearerTokenMiddleware(BaseHTTPMiddleware):
    """Middleware to check Bearer token authentication for streamable-http"""

    def __init__(
        self,
        app,
        auth_enabled: bool = True,
        token_file: str | Path = DEFAULT_TOKENS_FILE,
    ):
        super().__init__(app)
        self.auth_enabled = auth_enabled
        self.token_file = Path(token_file).resolve()

    async def dispatch(self, request: Request, call_next):
        # Log all incoming requests
        client_host = request.client.host if request.client else "unknown"
        log.info(
            "Incoming request: %s %s from %s",
            request.method,
            request.url.path,
            client_host,
        )

        # Try to read request body for debugging
        if request.method == "POST":
            try:
                body = await request.body()
                if body:
                    import json

                    try:
                        parsed_body = json.loads(body.decode())
                        log.info("Request body: %s", parsed_body)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        log.info("Raw request body: %s...", body[:200])
            except Exception as e:
                log.warning("Could not read request body: %s", e)

        # Skip auth if disabled (for stdio transport)
        if not self.auth_enabled:
            return await call_next(request)

        auth_header = request.headers.get("authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            log.warning(
                "Missing or invalid auth header for %s %s",
                request.method,
                request.url.path,
            )
            return JSONResponse(
                {"error": "Missing or invalid Authorization header"}, status_code=401
            )

        token = auth_header[7:]  # Remove "Bearer " prefix

        if not validate_token_from_file(token, self.token_file):
            log.warning(
                "Invalid token attempt from %s",
                request.client.host if request.client else "unknown",
            )
            return JSONResponse({"error": "Invalid token"}, status_code=401)

        log.debug("Token validation successful")
        return await call_next(request)


async def handle_execute_junos_command(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for execute_junos_command tool"""
    start_time = time.time()
    start_timestamp = datetime.now(timezone.utc).isoformat()
    router_name = arguments.get("router_name", "")
    command = arguments.get("command", "")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))
    output_format = arguments.get("format", "text")

    is_blocked, blocked_message = check_command_blocklist(command)
    if is_blocked:
        result = blocked_message
    elif router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:
        log.debug(
            "Executing command %s on router %s with timeout %ss",
            command,
            router_name,
            timeout,
        )
        result = await anyio.to_thread.run_sync(
            _run_junos_cli_command, router_name, command, timeout, output_format
        )

    if output_format != "text" and (
        is_blocked
        or router_name not in devices
        or result.startswith(("Error:", "Connection error", "An error occurred"))
    ):
        raise ValueError(result)

    end_time = time.time()
    end_timestamp = datetime.now(timezone.utc).isoformat()
    execution_duration = round(end_time - start_time, 3)
    content_block = types.TextContent(
        type="text",
        text=result,
        annotations={
            "router_name": router_name,
            "command": command,
            "metadata": {
                "execution_duration": execution_duration,
                "start_time": start_timestamp,
                "end_time": end_timestamp,
            },
        },
    )
    log.debug("content block: %s", content_block)
    return [content_block]


async def handle_execute_junos_command_batch(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """
    Handler for execute_junos_command_batch tool.

    Executes the same command on multiple routers in parallel.

    This function demonstrates async/await parallel execution patterns. The "magic" of parallelism
    comes from three key concepts:

    1. ASYNC/AWAIT: Allows cooperative multitasking - while one router is waiting for network I/O,
       other routers can be contacted simultaneously

     2. THREAD POOL: PyEZ's Device.cli() is synchronous (blocking), so we use
         anyio.to_thread.run_sync()
       to run it in a background thread without blocking the async event loop

     3. ASYNCIO.GATHER: Launches multiple async operations simultaneously and
         waits for all to complete

    Real-world analogy: Instead of calling 3 restaurants sequentially and waiting on hold for each
    (serial execution = 3 × 2 minutes = 6 minutes), you have 3 friends call simultaneously
    (parallel execution = max(2, 2, 2) = 2 minutes total).
    """
    import asyncio

    batch_start_time = time.time()
    # Dedupe while preserving order: with the connection pool, repeated routers
    # share one per-router lock and would run serially (and waste worker
    # threads) instead of in parallel.
    router_names = list(dict.fromkeys(arguments.get("router_names", [])))
    command = arguments.get("command", "")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))
    output_format = arguments.get("format", "text")

    # ============================================================================
    # STEP 1: Input Validation
    # ============================================================================
    # Fail fast if inputs are invalid - no point starting parallel execution
    # if we know it will fail

    if not router_names:
        return [
            types.TextContent(
                type="text",
                text="Error: router_names list is required and cannot be empty",
            )
        ]

    if not command:
        return [types.TextContent(type="text", text="Error: command is required")]

    is_blocked, blocked_message = check_command_blocklist(command)
    if is_blocked:
        return [types.TextContent(type="text", text=blocked_message)]

    # Validate all routers exist before executing - prevents partial failures
    invalid_routers = [r for r in router_names if r not in devices]
    if invalid_routers:
        return [
            types.TextContent(
                type="text",
                text=(
                    "Error: The following routers not found in device mapping: "
                    f"{', '.join(invalid_routers)}"
                ),
            )
        ]

    log.info(
        "Executing batch command on %s routers in parallel: %s",
        len(router_names),
        command,
    )
    await context.info(
        f"Executing command on {len(router_names)} routers in parallel..."
    )

    # ============================================================================
    # STEP 2: Define Per-Router Async Function
    # ============================================================================
    # This nested async function will be called once per router, and all calls
    # will run in parallel thanks to asyncio.gather() below

    async def execute_on_router(router_name: str) -> dict:
        """
        Execute command on a single router and return structured result.

        This is an ASYNC function, which means it can yield control to the event loop
        while waiting for I/O operations (like network connections to routers).

        KEY INSIGHT: Each call to this function represents one "parallel task".
        When we create 3 tasks, they all run concurrently.
        """
        start_time = time.time()
        start_timestamp = datetime.now(timezone.utc).isoformat()

        try:
            # ----------------------------------------------------------------
            # THE MAGIC: anyio.to_thread.run_sync()
            # ----------------------------------------------------------------
            # Problem: _run_junos_cli_command() is SYNCHRONOUS (blocking)
            # - It uses PyEZ's Device.cli() which blocks the thread while waiting
            # - If we called it directly, it would block the async event loop
            # - This would make everything serial again (defeating parallelism)
            #
            # Solution: anyio.to_thread.run_sync()
            # - Runs the blocking function in a background thread pool
            # - The async event loop remains free to handle other tasks
            # - Multiple threads can run simultaneously (one per router)
            #
            # Result: True parallel execution!
            # - While router1's thread waits for SSH response, router2's thread
            #   can be establishing its connection, and router3's thread can be
            #   sending its command, etc.
            #
            # Think of it like: Each router gets its own phone line (thread),
            # and all phone calls happen at the same time instead of one after another.

            result = await anyio.to_thread.run_sync(
                _run_junos_cli_command,  # The synchronous function to run
                router_name,  # Arguments to pass to it
                command,
                timeout,
                output_format,
            )

            # Determine if this was a success or error based on result content
            # (the _run_junos_cli_command returns error messages as strings)
            is_error = (
                result.startswith("Connection error")
                or result.startswith("An error occurred")
                or result.startswith("Error:")
            )
            status = "failed" if is_error else "success"

        except Exception as e:
            # Catch any unexpected exceptions (shouldn't happen normally)
            result = f"Exception during execution: {str(e)}"
            status = "failed"

        end_time = time.time()
        end_timestamp = datetime.now(timezone.utc).isoformat()
        execution_duration = round(end_time - start_time, 3)

        # Return structured data for this single router
        return {
            "router_name": router_name,
            "status": status,
            "output": result,
            "execution_duration": execution_duration,
            "start_time": start_timestamp,
            "end_time": end_timestamp,
        }

    # ============================================================================
    # STEP 3: Launch All Tasks in Parallel with asyncio.gather()
    # ============================================================================
    # This is where the REAL MAGIC happens!
    #
    # asyncio.gather() explanation:
    # -----------------------------
    # 1. List comprehension creates N async tasks (one per router):
    #    [execute_on_router("router1"), execute_on_router("router2"), ...]
    #
    # 2. The * (splat) operator unpacks them as individual arguments:
    #    asyncio.gather(task1, task2, task3, ...)
    #
    # 3. gather() schedules ALL tasks to run CONCURRENTLY on the event loop:
    #    - All tasks start approximately at the same time
    #    - While one task waits for I/O, others continue executing
    #    - The event loop switches between tasks as they yield control (at await points)
    #
    # 4. await gather() waits for ALL tasks to complete and returns results in order:
    #    results = [result1, result2, result3, ...]
    #
    # Timeline visualization (3 routers, each takes ~1.2 seconds):
    #
    # SERIAL EXECUTION (without gather):
    # Router1: [===========]
    # Router2:              [===========]
    # Router3:                           [===========]
    # Total:   |----------------------------------|  (~3.6 seconds)
    #
    # PARALLEL EXECUTION (with gather):
    # Router1: [===========]
    # Router2: [===========]
    # Router3: [===========]
    # Total:   |-----------|                         (~1.2 seconds)
    #
    # Key: Each router runs in its own thread, so they all complete in the time
    # it takes for the slowest one to finish!

    results = await asyncio.gather(
        *[execute_on_router(router_name) for router_name in router_names],
        return_exceptions=False,  # If any task raises an exception, propagate it immediately
    )

    batch_end_time = time.time()
    batch_duration = round(batch_end_time - batch_start_time, 3)

    # ============================================================================
    # STEP 4: Process and Format Results
    # ============================================================================
    # At this point, ALL routers have completed (or failed), and we have all results

    # Calculate summary statistics
    successful_count = sum(1 for r in results if r["status"] == "success")
    failed_count = len(results) - successful_count

    # Build structured response with summary + individual results
    response_data = {
        "summary": {
            "command": command,
            "total_routers": len(router_names),
            "successful": successful_count,
            "failed": failed_count,
            "total_duration": batch_duration,
        },
        "results": results,  # This contains all per-router results in order
    }

    # Format as pretty JSON for LLM consumption
    # The LLM can easily parse this and identify which output came from which router
    formatted_output = json.dumps(response_data, indent=2)

    log.info(
        "Batch command execution completed: %s successful, %s failed, %ss total",
        successful_count,
        failed_count,
        batch_duration,
    )
    await context.info(
        f"Batch execution complete: {successful_count}/{len(router_names)} successful"
    )

    # Return as MCP TextContent with annotations for structured metadata
    content_block = types.TextContent(
        type="text",
        text=formatted_output,
        annotations={
            "command": command,
            "router_names": router_names,
            "batch_metadata": {
                "total_routers": len(router_names),
                "successful": successful_count,
                "failed": failed_count,
                "total_duration": batch_duration,
            },
        },
    )

    return [content_block]


async def handle_get_junos_config(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for get_junos_config tool"""
    router_name = arguments.get("router_name", "")

    if router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:
        log.debug("Getting configuration from router %s", router_name)
        result = await anyio.to_thread.run_sync(
            _run_junos_cli_command,
            router_name,
            "show configuration | display inheritance no-comments | display set | no-more",
        )

    content_block = types.TextContent(
        type="text", text=result, annotations={"router_name": router_name}
    )
    log.debug("content block: %s", content_block)

    return [content_block]


async def handle_junos_config_diff(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for junos_config_diff tool"""
    router_name = arguments.get("router_name", "")
    version = arguments.get("version", 1)

    if router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:
        log.debug(
            "Getting configuration diff from router %s for version %s",
            router_name,
            version,
        )
        result = await anyio.to_thread.run_sync(
            _run_junos_cli_command,
            router_name,
            f"show configuration | compare rollback {version}",
        )

    content_block = types.TextContent(
        type="text",
        text=result,
        annotations={"router_name": router_name, "config_diff_version": version},
    )
    log.debug("content block: %s", content_block)

    return [content_block]


def _detect_config_format(rendered_config: str) -> str:
    """Classify a rendered configuration as 'set', 'xml', or 'text'.

    XML is detected from a leading '<'. Otherwise the config is 'set' only if
    every non-blank, non-comment line is a set/delete/deactivate/activate
    command; anything else means stanza ('text') format.
    """
    if rendered_config.lstrip().startswith("<"):
        return "xml"
    for line in rendered_config.strip().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not re.match(r"^(set|delete|deactivate|activate)\s", stripped):
            return "text"
    return "set"


# Junos accepts `commit confirmed 1..65535` (minutes).
CONFIRM_TIMEOUT_MIN = 1
CONFIRM_TIMEOUT_MAX = 65535


def _parse_confirm_timeout(value) -> int | None:
    """Validate an optional confirm_timeout_mins argument.

    Returns None when the caller did not ask for a confirmed commit, otherwise
    the timeout in minutes. Raises ValueError for anything Junos would reject,
    so a typo never silently degrades into a plain (non-reverting) commit.
    """
    if value is None:
        return None
    # bool is an int subclass; True would otherwise become a 1-minute window.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"confirm_timeout_mins must be an integer, got {value!r}")
    if not CONFIRM_TIMEOUT_MIN <= value <= CONFIRM_TIMEOUT_MAX:
        raise ValueError(
            f"confirm_timeout_mins must be between {CONFIRM_TIMEOUT_MIN} and "
            f"{CONFIRM_TIMEOUT_MAX}, got {value}"
        )
    return value


def _parse_ignore_warnings(value) -> list[str] | None:
    """Validate an optional ignore_warnings argument for load_and_commit_config.

    Returns None when no warnings should be ignored, otherwise a list of
    patterns for PyEZ's ``ignore_warning``. PyEZ runs each one as a
    case-insensitive regex search on the warning text of the load RPC, so
    entries are stripped and escaped here to match as literal text: regex
    wildcards have no effect and an entry can never be an invalid regex.
    Errors and any other warning still fail the load. A blanket ``True`` and
    entries without a letter or digit (``.``, ``.*``) are not accepted.
    """
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ValueError(
            f"ignore_warnings must be a non-empty list of strings, got {value!r}"
        )
    patterns = []
    for item in value:
        if not isinstance(item, str) or not any(c.isalnum() for c in item):
            raise ValueError(
                "ignore_warnings entries must be strings containing warning "
                f"text, got {item!r}"
            )
        patterns.append(re.escape(item.strip()))
    return patterns


DIFF_FORMATS = ("text", "xml")


def _parse_diff_format(value) -> str:
    """Validate an optional diff_format argument.

    Returns "text" (the default, `show | compare`) or "xml". Raises ValueError
    for anything else.
    """
    if value is None:
        return "text"
    if not isinstance(value, str) or value.lower() not in DIFF_FORMATS:
        raise ValueError(
            f"diff_format must be one of {', '.join(DIFF_FORMATS)}, got {value!r}"
        )
    return value.lower()


def _candidate_diff_xml(dev: Device) -> str:
    """The candidate's changes against the active configuration, as Junos XML.

    The same comparison as `show | compare`, asked for as XML: every changed
    element carries its full hierarchy and an `operation` attribute (create or
    delete), or `inactive`, so a client can tell what a change touches without
    parsing the indented text patch. Raises ValueError when the device answers
    with something else than a <configuration> element.
    """
    reply = dev.rpc.get_configuration(
        {"compare": "rollback", "rollback": "0", "format": "xml"}
    )
    if not isinstance(reply, etree._Element) or reply.tag != "configuration":
        raise ValueError("the device did not return an XML diff of the candidate")
    return etree.tostring(reply, pretty_print=True, encoding="unicode").strip()


def _confirmed_commit_note(router_name: str, confirm_timeout: int | None) -> str:
    """Reminder appended to a successful commit result when it must be confirmed."""
    if confirm_timeout is None:
        return ""
    return (
        f"\n\n⏳ Commit is pending confirmation: {router_name} will automatically "
        f"roll back in {confirm_timeout} minute(s) unless confirm_commit is called "
        "for it."
    )


# Oldest release verified to mark a pending commit with <commit-confirmed>.
# Not necessarily the first one: older releases get the time-window check in
# _commit_confirmed_pending, which is safe whether or not they have the marker.
PENDING_MARKER_VERSION = (24, 4)
CONFIRMED_COMMENT_RE = re.compile(r"commit confirmed, rollback in (\d+)\s*min")
# The automatic rollback is itself a commit: its history entry appears some time
# after the timer ends (up to 54 s on a small vSRX 20.4R3.8, longer where commits
# are slow), so the commit counts as pending until this much later.
ROLLBACK_GRACE_SECS = 300


def _has_pending_marker(version: str | None) -> bool:
    """Whether this Junos version is known to emit <commit-confirmed>."""
    match = re.match(r"(\d+)\.(\d+)", version or "")
    return match is not None and (
        (int(match[1]), int(match[2])) >= PENDING_MARKER_VERSION
    )


def _epoch_seconds(date_time) -> int | None:
    """The `seconds` attribute of a Junos <date-time>, namespaced or not."""
    if date_time is None:
        return None
    for name, value in date_time.attrib.items():
        if name.rpartition("}")[2] == "seconds" and value.strip().isdecimal():
            return int(value)
    return None


def _commit_confirmed_pending(dev: Device) -> bool:
    """Return True when the device's latest commit is an unconfirmed `commit confirmed`.

    Junos marks it with <commit-confirmed>rollback pending</commit-confirmed>
    on commit-history entry 0, whether or not a commit comment was given (the
    comment goes in <log>). Verified on vSRX 24.4R2.21.

    Older releases do not emit <commit-confirmed> (seen on vSRX 20.4R3.8). All
    they show is <comment>commit confirmed, rollback in N mins</comment>,
    which also stays on entry 0 when a commit check confirmed the commit, as
    that adds no history entry. So there the comment counts as pending only
    until N minutes (plus a grace period) after the commit, by the device's
    own clock. Once that has passed without a rollback entry, the commit was
    confirmed. Inside the window the two cases look the same, and the answer
    is the safe one: pending. The same goes for a time that cannot be read.
    """
    reply = dev.rpc.get_commit_information()
    latest = reply.find("commit-history")
    if latest is None:
        return False
    marker = latest.findtext("commit-confirmed") or ""
    if marker.strip() == "rollback pending":
        return True

    match = CONFIRMED_COMMENT_RE.match((latest.findtext("comment") or "").strip())
    if match is None or _has_pending_marker(dev.facts["version"]):
        return False

    committed = _epoch_seconds(latest.find("date-time"))
    uptime = dev.rpc.get_system_uptime_information()
    now = _epoch_seconds(uptime.find(".//current-time/date-time"))
    if committed is None or now is None:
        log.warning("Cannot read commit or device time; assuming a pending commit")
        return True
    return now < committed + int(match[1]) * 60 + ROLLBACK_GRACE_SECS


def _pending_commit_refusal(router_name: str) -> str:
    """Why a load/check/commit was refused while a commit confirmed is pending.

    On Junos, a `commit check` or `commit` issued inside the confirm window
    confirms the pending commit and cancels its automatic rollback, so even a
    dry run is not side-effect-free then.
    """
    return (
        f"a commit confirmed is pending on {router_name}. A commit check or "
        "commit now would confirm it and cancel its automatic rollback, so "
        "nothing was loaded or committed. Call confirm_commit once that change "
        "is verified, or let it roll back, then retry."
    )


def _confirm_timeout_warning(router_name: str) -> str:
    """Extra guidance when a commit confirmed RPC timed out."""
    return (
        f" The commit RPC timed out, so the commit confirmed may still have "
        f"landed on {router_name} with its rollback timer running: check "
        "`show system commit` (a pending entry shows `rollback pending`) and "
        "call confirm_commit if the change is there and verified."
    )


def _dry_run_commit_check(
    rtr_name: str, cu: Config, diff: str, msgs: list[tuple[str, str]]
) -> str:
    """Commit-check then roll back, appending progress messages to msgs.

    Called with the exclusive Config context still open. A rollback failure
    propagates to the caller's eviction path — the candidate database would
    otherwise keep the uncommitted changes for the next borrower of the
    pooled session.
    """
    msgs.append(("info", f"Performing commit check on {rtr_name}..."))
    try:
        if cu.commit_check() is True:
            msgs.append(("info", f"{rtr_name}: Dry-run commit check passed"))
            entry = f"🔍 {rtr_name}: Configuration check successful. Changes:\n\n{diff}"
        else:
            result_msg = "Commit check failed - configuration has errors"
            msgs.append(("error", f"{rtr_name}: {result_msg}"))
            entry = f"❌ {rtr_name}: {result_msg}"
    except Exception as check_error:
        msgs.append(("error", f"{rtr_name}: Commit check error: {check_error}"))
        entry = f"❌ {rtr_name}: Commit check error: {check_error}"

    msgs.append(("info", f"{rtr_name}: Rolling back changes (dry-run mode)"))
    cu.rollback()
    if cu.diff():
        msgs.append(
            (
                "error",
                f"{rtr_name}: Rollback verification failed - "
                "unexpected changes remain",
            )
        )
    else:
        msgs.append(
            (
                "info",
                f"{rtr_name}: Rollback verified successfully - no pending changes",
            )
        )
    return entry


def _apply_rendered_config_sync(
    rtr_name: str,
    rendered_config: str,
    config_format: str,
    dry_run: bool,
    commit_comment: str,
    timeout: int,
    confirm_timeout: int | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Blocking per-router device work, run via anyio.to_thread.run_sync.

    Returns (application-result entry, [(context log level, message), ...]);
    the async caller replays the messages after the thread returns.
    """
    msgs: list[tuple[str, str]] = []
    with connection_pool.get_connection(rtr_name, timeout) as dev:
        msgs.append(("info", f"Connected to {rtr_name}"))
        try:
            with Config(dev, mode="exclusive") as cu:
                # Checked under the lock and before loading: the commit check
                # below (dry run or not) would confirm a pending commit.
                if _commit_confirmed_pending(dev):
                    refusal = _pending_commit_refusal(rtr_name)
                    msgs.append(("error", f"{rtr_name}: {refusal}"))
                    return f"❌ {rtr_name}: {refusal}", msgs

                msgs.append(
                    (
                        "info",
                        f"Loading configuration on {rtr_name} "
                        f"(format={config_format})...",
                    )
                )
                # "statement not found" is Junos warning a delete targeted a
                # statement that is already absent — escalating it (PyEZ turns
                # load warnings into ConfigLoadError) would make re-running a
                # delete template fail instead of reporting "no changes".
                cu.load(
                    rendered_config,
                    format=config_format,
                    ignore_warning=["statement not found"],
                )

                diff = cu.diff()
                if not diff:
                    msgs.append(
                        ("info", f"{rtr_name}: No configuration changes detected")
                    )
                    return f"ℹ️  {rtr_name}: No configuration changes detected", msgs

                # The pre-check on the rendered text only sees `set` lines;
                # this one sees what the device would actually commit.
                is_blocked, blocked_message = check_candidate_blocklist(dev)
                if is_blocked:
                    msgs.append(("error", f"{rtr_name}: {blocked_message}"))
                    cu.rollback()
                    return f"❌ {rtr_name}: {blocked_message}", msgs

                if dry_run:
                    return _dry_run_commit_check(rtr_name, cu, diff, msgs), msgs

                msgs.append(("info", f"Performing commit check on {rtr_name}..."))
                # PyEZ returns True, raises, or (an ncclient corner case) a
                # truthy error dict, so anything but True is a failure.
                if cu.commit_check() is not True:
                    result_msg = "Commit check failed - configuration has errors"
                    msgs.append(("error", f"{rtr_name}: {result_msg}"))
                    cu.rollback()
                    return f"❌ {rtr_name}: {result_msg}", msgs

                msgs.append(("info", f"Committing configuration on {rtr_name}..."))
                # PyEZ only sends `confirmed` when confirm is truthy.
                cu.commit(
                    comment=commit_comment, confirm=confirm_timeout, timeout=timeout
                )
                msgs.append(
                    ("info", f"{rtr_name}: Configuration committed successfully")
                )
                return (
                    f"✅ {rtr_name}: Configuration committed successfully. "
                    f"Changes:\n\n{diff}"
                    + _confirmed_commit_note(rtr_name, confirm_timeout),
                    msgs,
                )

        except (ConfigLoadError, CommitError, LockError) as e:
            # Config.__exit__ released the exclusive lock before this
            # propagated (a failed unlock raises UnlockError, which is none
            # of these), so the session is clean and stays pooled.
            msgs.append(("error", f"{rtr_name}: Configuration error: {e}"))
            return f"❌ {rtr_name}: Configuration error: {e}", msgs
        except Exception:
            # Anything else (an RpcTimeoutError mid-commit, UnlockError from
            # Config.__exit__, a failed dry-run rollback) may leave the
            # session holding the exclusive config lock or a dirty candidate
            # database. Drop the transport so the pool evicts it instead of
            # handing a poisoned session to the next borrower; mirrors
            # _load_and_commit_sync.
            try:
                dev.close()
            except Exception:
                pass
            raise


async def handle_render_and_apply_j2_template(
    arguments: dict, context
) -> list[types.ContentBlock]:
    """
    Handler for render_and_apply_j2_template tool

    Renders a Jinja2 template with YAML variables and optionally applies the
    result to one or more routers (in parallel when several are targeted).

    Args:
        arguments: Dictionary containing:
            - template_content: Jinja2 template content as string
            - vars_content: YAML variables content as string (must parse to a
              mapping; variables missing from it fail the render instead of
              silently rendering empty)
            - router_name: Single router name to apply config to (optional)
            - router_names: List of router names (optional; merged and
              deduplicated with router_name)
            - apply_config: Boolean to apply or just render (default: False)
            - dry_run: Boolean to commit-check and roll back instead of
              committing (default: False)
            - commit_comment: Optional commit comment
            - config_format: Override format detection ('set', 'text', 'xml').
              Auto-detected if omitted.
            - timeout: Per-device timeout in seconds
              (argument -> JUNOS_TIMEOUT env -> 360 default)
        context: MCP Context object

    Returns:
        List of TextContent blocks with results
    """
    import asyncio

    template_content = arguments.get("template_content", "")
    vars_content = arguments.get("vars_content", "")
    router_name = arguments.get("router_name", "")
    router_names = arguments.get("router_names") or []
    apply_config = arguments.get("apply_config", False)
    dry_run = arguments.get("dry_run", False)
    commit_comment = arguments.get(
        "commit_comment", "Configuration applied via Jinja2 template"
    )
    config_format_override = arguments.get("config_format", None)
    timeout = get_timeout_with_fallback(arguments.get("timeout"))

    def _error(message: str) -> list[types.ContentBlock]:
        return [types.TextContent(type="text", text=message)]

    try:
        confirm_timeout = _parse_confirm_timeout(arguments.get("confirm_timeout_mins"))
    except ValueError as ve:
        return _error(f"❌ Error: {ve}")

    if not template_content:
        return _error("❌ Error: template_content is required")

    if not vars_content:
        return _error("❌ Error: vars_content is required")

    if config_format_override and config_format_override not in ("set", "text", "xml"):
        return _error(
            f"❌ Error: invalid config_format '{config_format_override}'. "
            "Must be 'set', 'text', or 'xml'."
        )

    # Merge the single- and multi-router spellings, dropping duplicates while
    # preserving order: a repeated name would just serialize on its per-router
    # pool lock and commit the same change twice.
    targets = [router_name] if router_name else []
    targets += [r for r in router_names if r not in targets]

    try:
        await context.info("Parsing variables from YAML content...")
        variables = yaml.safe_load(vars_content)
    except yaml.YAMLError as e:
        return _error(f"❌ Error parsing YAML content: {e}")

    if not variables:
        return _error("❌ Error: Variables content is empty or invalid")

    if not isinstance(variables, dict):
        return _error(
            "❌ Error: vars_content must be a YAML mapping of variable names "
            f"to values, got {type(variables).__name__}"
        )

    await context.debug(f"Loaded variables: {variables}")

    try:
        await context.info("Rendering Jinja2 template...")
        # template_content is caller-controlled input, not an operator-authored
        # file, so it must be rendered in Jinja2's sandbox. A plain Environment
        # lets a template walk ''.__class__.__mro__ / cycler.__init__.__globals__
        # to os/subprocess/open and run code or read devices.json on the server
        # (SSTI -> RCE). The sandbox refuses unsafe attribute access with
        # SecurityError; variables come from yaml.safe_load, so they are plain
        # data and need nothing the sandbox forbids.
        env = SandboxedEnvironment(
            trim_blocks=True,
            lstrip_blocks=True,
            autoescape=False,
            undefined=StrictUndefined,
        )
        rendered_config = env.from_string(template_content).render(variables)
        await context.debug(f"Rendered configuration:\n{rendered_config}")
    except SecurityError as e:
        log.warning("Rejected unsafe Jinja2 template: %s", e)
        return _error(
            "❌ Error: template rejected by the Jinja2 sandbox. Templates may only "
            f"use plain variables, filters, loops and conditionals: {e}"
        )
    except TemplateError as e:
        # StrictUndefined turns a variable missing from vars_content into an
        # UndefinedError here, instead of silently rendering an empty string
        # into the device configuration.
        return _error(f"❌ Error rendering template: {e}")

    if not rendered_config.strip():
        return _error("❌ Error: rendered configuration is empty")

    if not apply_config:
        result_text = (
            "✅ Template rendered successfully!\n\n"
            "**Rendered Configuration:**\n"
            "```\n" + rendered_config + "\n```\n\n"
            "To apply this configuration to devices, set apply_config=true and provide "
            "router_name or router_names.\n"
        )
        return [
            types.TextContent(
                type="text",
                text=result_text,
                annotations={
                    "rendered_config": rendered_config,
                    "variables": str(variables),
                },
            )
        ]

    if not targets:
        return _error(
            "❌ Error: router_name or router_names must be provided "
            "when apply_config=true"
        )

    # Validate every target before touching any device: applying to a subset
    # because of one typo would leave the fleet half-configured.
    unknown_routers = [r for r in targets if r not in devices]
    if unknown_routers:
        return _error(
            "❌ Error: The following routers not found in device mapping: "
            + ", ".join(unknown_routers)
            + ". No configuration was applied."
        )

    is_blocked, blocked_message = check_config_blocklist(rendered_config)
    if is_blocked:
        return _error(blocked_message)

    # Format detection depends only on the rendered config — do it once for
    # all routers.
    if config_format_override:
        config_format = config_format_override
        await context.info(f"Using explicit config format: {config_format}")
    else:
        config_format = _detect_config_format(rendered_config)
        await context.info(f"Auto-detected config format: {config_format}")

    await context.info(
        f"{'Checking' if dry_run else 'Applying'} configuration on "
        f"{len(targets)} router(s) in parallel..."
    )

    async def _apply_on_router(rtr_name: str) -> tuple[str, list[tuple[str, str]]]:
        """Run one router's blocking work off the event loop, never raising:
        each router reports its own success/failure entry so one failure
        cannot cancel the siblings mid-commit."""
        try:
            return await anyio.to_thread.run_sync(
                _apply_rendered_config_sync,
                rtr_name,
                rendered_config,
                config_format,
                dry_run,
                commit_comment,
                timeout,
                confirm_timeout,
            )
        except ValueError as ve:
            return f"❌ {rtr_name}: {ve}", [("error", f"{rtr_name}: {ve}")]
        except ConnectError as e:
            error_msg = f"Connection failed: {e}"
            return f"❌ {rtr_name}: {error_msg}", [
                ("error", f"{rtr_name}: {error_msg}")
            ]
        except Exception as e:
            error_msg = f"Failed to apply configuration: {e}."
            if confirm_timeout and not dry_run and isinstance(e, RpcTimeoutError):
                error_msg += _confirm_timeout_warning(rtr_name)
            return f"❌ {rtr_name}: {error_msg}", [
                ("error", f"{rtr_name}: {error_msg}")
            ]

    outcomes = await asyncio.gather(*(_apply_on_router(r) for r in targets))

    application_results = []
    for entry, msgs in outcomes:
        for level, message in msgs:
            if level == "error":
                await context.error(message)
            else:
                await context.info(message)
        application_results.append(entry)

    summary = "\n".join(application_results)

    mode_prefix = "🔍 DRY RUN - " if dry_run else ""
    mode_name = "preview" if dry_run else "application"

    final_text = (
        mode_prefix + "Configuration " + mode_name + " complete!\n\n"
        "**Routers:** " + ", ".join(targets) + "\n\n"
        "**Rendered Configuration:**\n"
        "```\n" + rendered_config + "\n```\n\n"
        "**Results:**\n" + summary + "\n"
    )

    return [
        types.TextContent(
            type="text",
            text=final_text,
            annotations={
                "router_names": targets,
                "rendered_config": rendered_config,
                "dry_run": dry_run,
                "confirm_timeout_mins": confirm_timeout,
                "variables": str(variables),
            },
        )
    ]


async def handle_gather_device_facts(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for gather_device_facts tool"""
    router_name = arguments.get("router_name", "")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))

    if router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:
        log.debug("Getting facts from router %s with timeout %ss", router_name, timeout)

        def _gather_facts_sync() -> str:
            with connection_pool.get_connection(router_name, timeout) as junos_device:
                junos_device.facts_refresh()
                facts_dict = dict(junos_device.facts)

                def json_serializer(obj):
                    if hasattr(obj, "_asdict"):
                        return obj._asdict()
                    elif hasattr(obj, "__dict__"):
                        return obj.__dict__
                    else:
                        return str(obj)

                return json.dumps(facts_dict, indent=2, default=json_serializer)

        try:
            result = await anyio.to_thread.run_sync(_gather_facts_sync)
        except ValueError as ve:
            result = f"Error: {ve}"
        except ConnectError as ce:
            result = f"Connection error to {router_name}: {ce}"
        except Exception as e:
            result = f"An error occurred: {e}"

    content_block = types.TextContent(
        type="text", text=result, annotations={"router_name": router_name}
    )
    log.debug("content block: %s", content_block)

    return [content_block]


async def handle_get_router_list(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for get_router_list tool"""
    log.debug("Getting list of routers")

    # Build structured device information, excluding sensitive data
    router_info = {}
    for router_name, device_config in devices.items():
        # Create a deep copy of device config to avoid modifying original
        import copy

        filtered_config = copy.deepcopy(device_config)

        # Exclude ssh_config (jump host/proxy configuration)
        if "ssh_config" in filtered_config:
            del filtered_config["ssh_config"]

        # Exclude sensitive auth credentials but keep auth type
        if "auth" in filtered_config:
            # Remove password if present
            if "password" in filtered_config["auth"]:
                del filtered_config["auth"]["password"]
            # Remove private key path if present
            if "private_key_path" in filtered_config["auth"]:
                del filtered_config["auth"]["private_key_path"]

        router_info[router_name] = filtered_config

    # Format as pretty JSON
    result = json.dumps(router_info, indent=2)

    content_block = types.TextContent(type="text", text=result)

    log.debug("content block: %s", content_block)
    return [content_block]


async def handle_execute_pfe_command(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for execute_pfe_command tool"""
    start_time = time.time()
    start_timestamp = datetime.now(timezone.utc).isoformat()
    router_name = arguments.get("router_name", "")
    target = arguments.get("target", "")
    command = arguments.get("command", "")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))

    is_blocked, blocked_message = check_command_blocklist(command)
    if is_blocked:
        result_text = blocked_message
    elif not isinstance(devices, dict):
        result_text = (
            "Error: Devices mapping is not a dictionary. "
            "Check devices.json format and loading logic."
        )
    elif router_name not in devices:
        result_text = f"Router {router_name} not found in the device mapping."
    else:
        log.debug(
            "Executing command %s on router %s with timeout %ss",
            command,
            router_name,
            timeout,
        )
        result = await anyio.to_thread.run_sync(
            _run_junos_pfe_command, router_name, target, command, timeout
        )
        if isinstance(result, dict):
            # Normal case: RPC succeeded, result is a dict keyed by target
            result_text = result.get(target, str(result))
        elif isinstance(result, str):
            # Error case: result is a string error message
            result_text = result
        else:
            # Unexpected type: convert to string and log warning
            log.warning(
                "Unexpected result type from _run_junos_pfe_command: %s",
                type(result),
            )
            result_text = str(result)

    end_time = time.time()
    end_timestamp = datetime.now(timezone.utc).isoformat()
    execution_duration = round(end_time - start_time, 3)
    content_block = types.TextContent(
        type="text",
        text=result_text,
        annotations={
            "router_name": router_name,
            "target": target,
            "command": command,
            "metadata": {
                "execution_duration": execution_duration,
                "start_time": start_timestamp,
                "end_time": end_timestamp,
            },
        },
    )
    log.debug("content block: %s", content_block)
    return [content_block]


async def handle_load_and_commit_config(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for load_and_commit_config tool"""
    router_name = arguments.get("router_name", "")
    config_text = arguments.get("config_text", arguments.get("config", ""))
    config_format = arguments.get("config_format", "set")
    commit_comment = arguments.get("commit_comment", "Configuration loaded via MCP")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))
    dry_run = bool(arguments.get("dry_run", False))
    try:
        confirm_timeout = _parse_confirm_timeout(arguments.get("confirm_timeout_mins"))
        ignore_warnings = _parse_ignore_warnings(arguments.get("ignore_warnings"))
        arg_error = None
    except ValueError as ve:
        confirm_timeout = None
        ignore_warnings = None
        arg_error = f"Error: {ve}"
    try:
        diff_format = _parse_diff_format(arguments.get("diff_format"))
    except ValueError as ve:
        diff_format = "text"
        arg_error = arg_error or f"Error: {ve}"

    is_blocked, blocked_message = check_config_blocklist(config_text)
    if arg_error:
        result = arg_error
    elif is_blocked:
        result = blocked_message
    elif router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:
        log.debug(
            "Loading and committing config on router %s with format %s",
            router_name,
            config_format,
        )

        def _load_and_commit_sync() -> str:
            with connection_pool.get_connection(router_name, timeout) as junos_device:
                config_util = Config(junos_device)
                try:
                    config_util.lock()
                except Exception as e:
                    return f"Failed to lock configuration: {e}"

                try:
                    # Checked under the lock and before loading: the commit
                    # check below (dry run or not) would confirm a pending
                    # commit.
                    if _commit_confirmed_pending(junos_device):
                        config_util.unlock()
                        return f"Error: {_pending_commit_refusal(router_name)}"

                    fmt = config_format.lower()
                    if fmt in ("set", "text", "xml"):
                        load_kwargs = {"format": fmt}
                        if ignore_warnings:
                            load_kwargs["ignore_warning"] = ignore_warnings
                        config_util.load(config_text, **load_kwargs)
                    else:
                        config_util.unlock()
                        return (
                            f"Error: Unsupported config format "
                            f"'{config_format}'. Use 'set', 'text', or 'xml'"
                        )

                    diff = config_util.diff()
                    if not diff:
                        config_util.unlock()
                        return "No configuration changes detected"

                    # The pre-check on config_text only sees `set` lines; this
                    # one sees what the device would actually commit.
                    is_blocked, blocked_message = check_candidate_blocklist(
                        junos_device
                    )
                    if is_blocked:
                        config_util.rollback()
                        config_util.unlock()
                        return (
                            f"{blocked_message}. Nothing was committed and the "
                            "candidate was rolled back."
                        )

                    if diff_format == "xml":
                        # Read before the commit check and the commit, while
                        # the candidate still holds the change. A failure is
                        # handled below: the candidate is rolled back and
                        # nothing is committed.
                        try:
                            diff = _candidate_diff_xml(junos_device)
                        except RpcTimeoutError:
                            raise
                        except Exception as e:
                            raise RuntimeError(
                                f"could not read the XML diff ({e}); nothing "
                                "was committed"
                            ) from e

                    # Validate before committing. PyEZ returns True, raises
                    # CommitError, or (an ncclient corner case) a truthy error
                    # dict, so anything but True is a failure.
                    try:
                        check_result = config_util.commit_check()
                    except CommitError as ce:
                        check_result = str(ce)
                    if check_result is not True:
                        config_util.rollback()
                        config_util.unlock()
                        check_error = check_result or "configuration has errors"
                        return (
                            f"Failed commit check on {router_name}: "
                            f"{check_error}. Nothing was committed and the "
                            "candidate was rolled back."
                        )
                    if dry_run:
                        config_util.rollback()
                        config_util.unlock()
                        return (
                            f"Dry run: commit check passed on {router_name}. "
                            "Nothing was committed and the candidate was rolled "
                            f"back. Changes:\n{diff}"
                        )

                    # PyEZ only sends `confirmed` when confirm is truthy.
                    config_util.commit(
                        comment=commit_comment,
                        confirm=confirm_timeout,
                        timeout=timeout,
                    )
                    config_util.unlock()
                    done = (
                        "Configuration successfully loaded and "
                        f"committed on {router_name}."
                    )
                    note = _confirmed_commit_note(router_name, confirm_timeout)
                    if diff_format == "xml" and note:
                        # Keep the XML last, so that everything after
                        # "Changes:" parses as one document.
                        return f"{done}{note}\n\nChanges:\n{diff}"
                    return f"{done} Changes:\n{diff}{note}"
                except Exception as e:
                    try:
                        config_util.rollback()
                        config_util.unlock()
                    except Exception:
                        # Cleanup failed for ANY reason (e.g. unlock() raising
                        # UnlockError, or rollback() a bare RpcError — neither a
                        # subclass of the previously-allowlisted types): this
                        # session may still hold the config lock. Drop the
                        # transport so the pool evicts it (via the
                        # `not device.connected` check in get_connection) instead
                        # of returning a locked session that fails every later
                        # commit with "database is locked". Classifying the
                        # failure is the outer `except Exception as e`'s job.
                        try:
                            junos_device.close()
                        except Exception:
                            pass
                    message = f"Failed to load/commit configuration: {e}."
                    if isinstance(e, RpcTimeoutError):
                        # The pool only evicts on a timeout that propagates;
                        # this one is handled here, so drop the session.
                        try:
                            junos_device.close()
                        except Exception:
                            pass
                        if confirm_timeout and not dry_run:
                            message += _confirm_timeout_warning(router_name)
                    return message

        try:
            result = await anyio.to_thread.run_sync(_load_and_commit_sync)
        except ValueError as ve:
            result = f"Error: {ve}"
        except ConnectError as ce:
            result = f"Connection error to {router_name}: {ce}"
        except Exception as e:
            result = f"An error occurred: {e}"

    content_block = types.TextContent(
        type="text",
        text=result,
        annotations={
            "router_name": router_name,
            "config_text": config_text,
            "config_format": config_format,
            "commit_comment": commit_comment,
            "dry_run": dry_run,
            "confirm_timeout_mins": confirm_timeout,
            "diff_format": diff_format,
        },
    )

    return [content_block]


async def handle_confirm_commit(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for confirm_commit tool.

    Confirms a pending `commit confirmed` by issuing a plain commit, which
    stops the automatic rollback. Refuses when no commit confirmed is pending
    (it may already have rolled back), and when the candidate holds
    uncommitted changes, so confirming can never commit someone else's edits.
    """
    router_name = arguments.get("router_name", "")
    commit_comment = arguments.get(
        "commit_comment", "Confirming commit confirmed via MCP"
    )
    timeout = get_timeout_with_fallback(arguments.get("timeout"))

    if router_name not in devices:
        result = f"Router {router_name} not found in the device mapping."
    else:

        def _confirm_sync() -> str:
            with connection_pool.get_connection(router_name, timeout) as junos_device:
                config_util = Config(junos_device)
                try:
                    config_util.lock()
                except Exception as e:
                    return f"Failed to lock configuration: {e}"

                try:
                    if not _commit_confirmed_pending(junos_device):
                        config_util.unlock()
                        return (
                            f"Error: No pending commit confirmed on "
                            f"{router_name}; nothing to confirm. If one was "
                            "made, it may already have rolled back "
                            "automatically: check `show system commit`."
                        )
                    uncommitted = config_util.diff()
                    if uncommitted:
                        config_util.unlock()
                        return (
                            f"Failed to confirm commit on {router_name}: the "
                            "candidate configuration has uncommitted changes. "
                            "Nothing was committed; review them first:\n"
                            f"{uncommitted}"
                        )
                    config_util.commit(comment=commit_comment, timeout=timeout)
                    config_util.unlock()
                    return (
                        f"Pending commit on {router_name} confirmed; automatic "
                        "rollback cancelled."
                    )
                except Exception as e:
                    try:
                        config_util.unlock()
                    except Exception:
                        # Same reasoning as _load_and_commit_sync: never hand
                        # a possibly-locked session back to the pool.
                        try:
                            junos_device.close()
                        except Exception:
                            pass
                    if isinstance(e, RpcTimeoutError):
                        # The pool only evicts on a timeout that propagates;
                        # this one is handled here, so drop the session.
                        try:
                            junos_device.close()
                        except Exception:
                            pass
                        return (
                            f"Failed to confirm commit on {router_name}: {e}. "
                            "The confirm may or may not have reached the "
                            "device: check `show system commit` (a pending "
                            "entry shows `rollback pending`) before retrying."
                        )
                    return f"Failed to confirm commit on {router_name}: {e}"

        try:
            result = await anyio.to_thread.run_sync(_confirm_sync)
        except ValueError as ve:
            result = f"Error: {ve}"
        except ConnectError as ce:
            result = f"Connection error to {router_name}: {ce}"
        except Exception as e:
            result = f"An error occurred: {e}"

    return [
        types.TextContent(
            type="text",
            text=result,
            annotations={"router_name": router_name},
        )
    ]


def _collect_cgnat_status(router_name: str, timeout: int, options: dict) -> dict:
    """Run the fixed CGNAT show commands over one pooled connection.

    Only an RpcError (e.g. a command this platform does not support) is
    tolerated and reported per command. A timeout or a lost connection
    propagates, so the remaining commands are not sent over a dead session and
    the pool evicts it. RpcTimeoutError subclasses RpcError, hence the
    explicit re-raise.
    """
    with connection_pool.get_connection(router_name, timeout) as junos_device:

        def run(command: str) -> str:
            try:
                return junos_device.cli(command, warning=False)
            except RpcTimeoutError:
                raise
            except RpcError as e:  # unsupported here must not hide the rest
                return f"Error: {e}"

        def pool_blocks(pool_name: str):
            # Same RPC and fields as JNPRAutomate/srx-pba-utility-mib pba-umib.py
            try:
                reply = junos_device.rpc.retrieve_source_nat_pool_information(
                    normalize=True, pool_name=pool_name
                )
            except RpcTimeoutError:
                raise
            except RpcError as e:
                raise cgnat.PoolBlocksError(str(e)) from e
            used = reply.findtext(".//source-pool-blk-used")
            total = reply.findtext(".//source-pool-blk-total")
            if used is None or total is None:
                return None
            try:
                return int(used), int(total)
            except ValueError as e:
                raise cgnat.PoolBlocksError(str(e)) from e

        return cgnat.collect_cgnat_status(run, pool_blocks=pool_blocks, **options)


async def handle_get_cgnat_status(
    arguments: dict, context: Context
) -> list[types.ContentBlock]:
    """Handler for get_cgnat_status tool (read-only SRX CGNAT health)."""
    start_time = time.time()
    router_name = arguments.get("router_name", "")
    timeout = get_timeout_with_fallback(arguments.get("timeout"))
    sections = arguments.get("sections") or list(cgnat.DEFAULT_SECTIONS)
    host_ip = arguments.get("host_ip")

    def text(message: str) -> list[types.ContentBlock]:
        return [types.TextContent(type="text", text=message)]

    if router_name not in devices:
        return text(f"Router {router_name} not found in the device mapping.")
    if not isinstance(sections, list) or not all(s in cgnat.SECTIONS for s in sections):
        return text(
            "Error: sections must be a list drawn from: " + ", ".join(cgnat.SECTIONS)
        )
    if host_ip is not None:
        try:
            host_ip = str(ipaddress.ip_address(str(host_ip).strip()))
        except ValueError:
            return text(f"Error: host_ip '{host_ip}' is not a valid IP address.")
    if "deterministic" in sections and not host_ip:
        return text(
            "Error: the deterministic section lists every host, so it needs host_ip."
        )
    try:
        max_rows = int(arguments.get("max_rows", 50))
    except (TypeError, ValueError):
        return text("Error: max_rows must be an integer.")

    options = {
        "sections": sections,
        "host_ip": host_ip,
        "block_detail": bool(arguments.get("block_detail", False)),
        "include_raw": bool(arguments.get("include_raw", False)),
        "max_rows": max(0, max_rows),
    }
    try:
        status = await anyio.to_thread.run_sync(
            _collect_cgnat_status, router_name, timeout, options
        )
    except ValueError as ve:
        return text(f"Error: {ve}")
    except ConnectError as ce:
        return text(f"Connection error to {router_name}: {ce}")
    except Exception as e:
        return text(f"An error occurred: {e}")

    status = {
        "router_name": router_name,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "execution_duration": round(time.time() - start_time, 3),
        **status,
    }
    return text(json.dumps(status, indent=2))


def _is_error_content(content_blocks: list[types.ContentBlock]) -> bool:
    """Best-effort detection of tool-level failures from text responses."""
    error_prefixes = (
        "error:",
        "failed",
        "connection error",
        "an error occurred",
        "❌",
        "blocked configuration rejected",
        "blocked command rejected",
        "unknown tool",
    )

    for content in content_blocks:
        if isinstance(content, types.TextContent):
            message = content.text.strip().lower()
            if message.startswith(error_prefixes):
                return True

    return False


# Tool registry mapping tool names to their handler functions
# To add a new tool:
# 1. Create an async handler function:
#    async def handle_my_new_tool(arguments: dict) -> list[types.ContentBlock]
# 2. Add it to this registry: "my_new_tool": handle_my_new_tool
# 3. Add the tool definition to list_tools() method
TOOL_HANDLERS = {
    "execute_junos_command": handle_execute_junos_command,
    "execute_junos_command_batch": handle_execute_junos_command_batch,
    "get_junos_config": handle_get_junos_config,
    "junos_config_diff": handle_junos_config_diff,
    "render_and_apply_j2_template": handle_render_and_apply_j2_template,
    "gather_device_facts": handle_gather_device_facts,
    "get_router_list": handle_get_router_list,
    "load_and_commit_config": handle_load_and_commit_config,
    "confirm_commit": handle_confirm_commit,
    "execute_junos_pfe_command": handle_execute_pfe_command,
    "get_cgnat_status": handle_get_cgnat_status,
}

# Tools that change device state (configuration commits, commit confirmation)
# or reach the PFE shell. --read-only removes them from tools/list and refuses
# calls to them. This is defense in depth only: execute_junos_command can still
# run disruptive operational commands, so the device-side login class of the
# SSH user must enforce read-only access.
WRITE_TOOLS = frozenset(
    {
        "load_and_commit_config",
        "render_and_apply_j2_template",
        "confirm_commit",
        "execute_junos_pfe_command",
    }
)

# Tools taking a free-form operational command. In read-only mode their
# command must pass check_command_allowlist (allow.cmd) in addition to the
# handler's own blocklist check.
READ_ONLY_COMMAND_TOOLS = frozenset(
    {"execute_junos_command", "execute_junos_command_batch"}
)


def create_mcp_server(read_only: bool = False) -> Server:
    """Create and configure the MCP server.

    With read_only=True, the tools in WRITE_TOOLS are neither advertised nor
    callable.
    """
    app = Server(JUNOS_MCP, version="1.1.0")

    @app.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        """Handle tool calls using the tool registry."""
        if read_only and name in WRITE_TOOLS:
            log.warning("Refused call to %s: server is in read-only mode", name)
            return [
                types.TextContent(
                    type="text",
                    text=f"Error: tool '{name}' is disabled because the server "
                    "runs in read-only mode.",
                )
            ]
        if read_only and name in READ_ONLY_COMMAND_TOOLS:
            is_rejected, message = check_command_allowlist(
                (arguments or {}).get("command", "")
            )
            if is_rejected:
                log.warning("Refused %s: %s", name, message)
                return [types.TextContent(type="text", text=message)]
        handler = TOOL_HANDLERS.get(name)
        if handler:
            try:
                request_context = app.request_context
                log.info(
                    f"Got request_context: {type(request_context)}, session: {type(request_context.session) if request_context else None}"
                )
            except LookupError as e:
                log.warning(f"LookupError getting request_context: {e}")
                request_context = None

            context = Context(request_context=request_context, fastmcp=app)
            log.info(
                f"Created context with request_context: {request_context is not None}"
            )

            content_blocks = await handler(arguments, context=context)
            return content_blocks

        return [types.TextContent(type="text", text=f"Unknown tool: {name}")]

    @app.list_resources()
    async def list_resources() -> list[types.Resource]:
        """List available resources - none for this server"""
        return []

    @app.list_prompts()
    async def list_prompts() -> list[types.Prompt]:
        """List available prompts - none for this server"""
        return []

    @app.list_tools()
    async def list_tools() -> list[types.Tool]:
        """List available tools (without WRITE_TOOLS in read-only mode)"""
        tools = _all_tools()
        if read_only:
            tools = [tool for tool in tools if tool.name not in WRITE_TOOLS]
        return tools

    def _all_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="execute_junos_command",
                description="Execute a Junos command on the router",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "command": {
                            "type": "string",
                            "description": "The command to execute on the router",
                        },
                        "format": {
                            "type": "string",
                            "enum": ["text", "xml", "json"],
                            "default": "text",
                            "description": (
                                "Output format. 'text' is the CLI output, 'xml' and "
                                "'json' return the device's structured response."
                            ),
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Command timeout in seconds",
                            "default": 360,
                        },
                    },
                    "required": ["router_name", "command"],
                },
            ),
            types.Tool(
                name="execute_junos_pfe_command",
                description="Execute a Junos PFE (Packet Forwarding Engine) command on the router",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "target": {
                            "type": "string",
                            "description": "The PFE target (e.g., fpc0, fpc1, etc.)",
                        },
                        "command": {
                            "type": "string",
                            "description": "The command to execute on the router",
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Command timeout in seconds",
                            "default": 360,
                        },
                    },
                    "required": ["router_name", "command", "target"],
                },
            ),
            types.Tool(
                name="execute_junos_command_batch",
                description=(
                    "Execute the same Junos command on multiple routers in "
                    "parallel. Returns structured JSON output with per-router "
                    "results, timing, and success/failure status."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of router names to execute the command on",
                        },
                        "command": {
                            "type": "string",
                            "description": "The command to execute on all routers",
                        },
                        "format": {
                            "type": "string",
                            "enum": ["text", "xml", "json"],
                            "default": "text",
                            "description": (
                                "Output format. 'text' is the CLI output, 'xml' and "
                                "'json' return the device's structured response."
                            ),
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Command timeout in seconds per router",
                            "default": 360,
                        },
                    },
                    "required": ["router_names", "command"],
                },
            ),
            types.Tool(
                name="get_junos_config",
                description="Get the configuration of the router",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        }
                    },
                    "required": ["router_name"],
                },
            ),
            types.Tool(
                name="junos_config_diff",
                description="Get the configuration diff against a rollback version",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "version": {
                            "type": "integer",
                            "description": "Rollback version to compare against (1-49)",
                            "default": 1,
                        },
                    },
                    "required": ["router_name"],
                },
            ),
            types.Tool(
                name="render_and_apply_j2_template",
                description=(
                    "Render a Jinja2 template with YAML variables and optionally apply it "
                    "to one or more Junos routers. "
                    "When apply_config=false (default), the template is only rendered locally "
                    "— no device connection is made. "
                    "When apply_config=true, the tool connects to the device(s) and loads the "
                    "rendered configuration. "
                    "Combine apply_config=true with dry_run=true to perform a commit check "
                    "on the device and display the diff without committing — changes are "
                    "automatically rolled back after the check. "
                    "Applying (dry run or not) is refused on any router with a pending "
                    "'commit confirmed', because a commit check would confirm it; call "
                    "confirm_commit first or let it roll back. "
                    "Use router_name for a single device or router_names (list) for multiple "
                    "devices; at least one must be provided when apply_config=true, and "
                    "every name is validated before any device is touched. "
                    "Multiple routers are configured in parallel. "
                    "Template variables missing from vars_content fail the render instead "
                    "of silently rendering as empty strings."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": (
                                "Name of a single router to apply the configuration to. "
                                "Required when apply_config=true and router_names is not provided."
                            ),
                        },
                        "router_names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "JSON array of router name strings to apply the configuration to "
                                "in parallel, e.g. ['pe1', 'pe2', 'pe3']. "
                                "Each element must exactly match a name in the device mapping. "
                                "Use this instead of router_name when targeting multiple devices. "
                                "Required when apply_config=true and router_name is not provided."
                            ),
                        },
                        "template_content": {
                            "type": "string",
                            "description": (
                                "Jinja2 template content as a string. Rendered in a "
                                "sandboxed environment: plain variables, filters, loops "
                                "and conditionals only; attribute access to Python "
                                "internals is rejected."
                            ),
                        },
                        "vars_content": {
                            "type": "string",
                            "description": "YAML-formatted variables to render into the template.",
                        },
                        "apply_config": {
                            "type": "boolean",
                            "description": (
                                "If false (default), only render the template locally without "
                                "connecting to any device. If true, connect to the device(s) "
                                "and load the rendered configuration."
                            ),
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": (
                                "Only effective when apply_config=true. If true, perform a "
                                "commit check on the device and show the diff without committing. "
                                "Changes are automatically rolled back after the check. "
                                "If false (default), commit the configuration. "
                                "Refused while a 'commit confirmed' is pending on the "
                                "router, because the commit check would confirm it."
                            ),
                        },
                        "commit_comment": {
                            "type": "string",
                            "description": "Commit comment recorded in the device commit log.",
                            "default": "Configuration applied via Jinja2 template",
                        },
                        "config_format": {
                            "type": "string",
                            "description": (
                                "Configuration format: 'set' (flat set commands), "
                                "'text' (stanza/hierarchical), or 'xml'. "
                                "If omitted, auto-detected from the rendered template content: "
                                "a leading '<' → 'xml', lines starting with "
                                "set/delete/deactivate/activate → 'set', otherwise → 'text'."
                            ),
                            "enum": ["set", "text", "xml"],
                        },
                        "timeout": {
                            "type": "integer",
                            "description": (
                                "Per-device timeout in seconds applied to the connection "
                                "and the commit RPC. Falls back to the JUNOS_TIMEOUT "
                                "environment variable, then 360."
                            ),
                            "default": 360,
                        },
                        "confirm_timeout_mins": {
                            "type": "integer",
                            "minimum": CONFIRM_TIMEOUT_MIN,
                            "maximum": CONFIRM_TIMEOUT_MAX,
                            "description": (
                                "Commit with 'commit confirmed N': each device "
                                "automatically rolls back after N minutes unless "
                                "confirm_commit is called for it. Ignored when "
                                "dry_run=true. Omit for a plain commit."
                            ),
                        },
                    },
                    "required": ["template_content", "vars_content"],
                },
            ),
            types.Tool(
                name="gather_device_facts",
                description="Gather Junos device facts from the router",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Connection timeout in seconds",
                            "default": 360,
                        },
                    },
                    "required": ["router_name"],
                },
            ),
            types.Tool(
                name="get_router_list",
                description="Get list of available Junos routers",
                inputSchema={"type": "object", "properties": {}, "required": []},
            ),
            types.Tool(
                name="load_and_commit_config",
                description=(
                    "Load and commit configuration on a Junos router. A commit "
                    "check always runs first; if it fails, nothing is committed "
                    "and the candidate is rolled back. Set dry_run=true to only "
                    "run the check and show the diff. Set confirm_timeout_mins to "
                    "use 'commit confirmed', then call confirm_commit before the "
                    "timer expires or the device rolls back automatically. "
                    "Refused (dry run included) while a 'commit confirmed' is "
                    "pending on the router, because a commit check or commit "
                    "would confirm it."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "config_text": {
                            "type": "string",
                            "description": "The configuration text to load",
                        },
                        "config_format": {
                            "type": "string",
                            "description": "Format: set, text, or xml",
                            "default": "set",
                        },
                        "commit_comment": {
                            "type": "string",
                            "description": "Commit comment",
                            "default": "Configuration loaded via MCP",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": (
                                "If true, load the configuration, run a commit "
                                "check and return the diff, then roll back "
                                "without committing. Refused while a 'commit "
                                "confirmed' is pending on the router, because the "
                                "commit check would confirm it."
                            ),
                            "default": False,
                        },
                        "confirm_timeout_mins": {
                            "type": "integer",
                            "minimum": CONFIRM_TIMEOUT_MIN,
                            "maximum": CONFIRM_TIMEOUT_MAX,
                            "description": (
                                "Commit with 'commit confirmed N': the device "
                                "automatically rolls back after N minutes unless "
                                "confirm_commit is called. Ignored when "
                                "dry_run=true. Omit for a plain commit."
                            ),
                        },
                        "ignore_warnings": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                            "minItems": 1,
                            "description": (
                                "Warning texts to tolerate when loading, each "
                                "matched literally (case-insensitive substring, "
                                "no wildcards or regex) against the Junos "
                                "warning (e.g. 'block size is recommended'). "
                                "Any other warning or any error "
                                "still fails the load. Omit to fail on every "
                                "warning."
                            ),
                        },
                        "diff_format": {
                            "type": "string",
                            "enum": list(DIFF_FORMATS),
                            "description": (
                                "How the changes are returned. 'text' is the "
                                "output of 'show | compare'. 'xml' is the same "
                                "comparison as Junos XML, where each changed "
                                "element carries its full hierarchy and an "
                                "operation attribute; use it when a program "
                                "reads the changes."
                            ),
                            "default": "text",
                        },
                        "timeout": {
                            "type": "integer",
                            "description": (
                                "Timeout in seconds for the connection and commit "
                                "RPC. Falls back to the JUNOS_TIMEOUT environment "
                                "variable, then 360."
                            ),
                            "default": 360,
                        },
                    },
                    "required": ["router_name", "config_text"],
                },
            ),
            types.Tool(
                name="confirm_commit",
                description=(
                    "Confirm a pending 'commit confirmed' on a Junos router, "
                    "cancelling its automatic rollback. Returns an error if no "
                    "commit confirmed is pending (for example, it already rolled "
                    "back). Refuses if the candidate configuration has uncommitted "
                    "changes, so it never commits anything new."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the router",
                        },
                        "commit_comment": {
                            "type": "string",
                            "description": "Commit comment",
                            "default": "Confirming commit confirmed via MCP",
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Timeout in seconds",
                            "default": 360,
                        },
                    },
                    "required": ["router_name"],
                },
            ),
            types.Tool(
                name="get_cgnat_status",
                description=(
                    "Read-only SRX CGNAT health check. Runs a fixed set of "
                    "'show security nat source ...', session, flow, log and MNHA "
                    "commands and returns parsed JSON: per-pool PBA block use, "
                    "hosts at max blocks, block states, persistent NAT bindings, "
                    "session table use and sessions by protocol, offload share, "
                    "NAT log discards and MNHA state, plus KPIs named like the "
                    "SRX PBA utility MIB (pba_blocks_<pool>_used_perc, "
                    "session_count_<proto>) and findings with severity. "
                    "Never changes configuration."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "router_name": {
                            "type": "string",
                            "description": "The name of the SRX",
                        },
                        "sections": {
                            "type": "array",
                            "items": {"type": "string", "enum": list(cgnat.SECTIONS)},
                            "description": (
                                "Sections to collect. Default: all except "
                                "'deterministic', which needs host_ip."
                            ),
                        },
                        "host_ip": {
                            "type": "string",
                            "description": (
                                "Subscriber (internal) IP: limits port-block and "
                                "deterministic output to this host"
                            ),
                        },
                        "block_detail": {
                            "type": "boolean",
                            "description": (
                                "List every allocated port block (needed for hosts "
                                "at max blocks and block states). Off by default "
                                "because large CGNs hold hundreds of thousands of "
                                "blocks."
                            ),
                            "default": False,
                        },
                        "max_rows": {
                            "type": "integer",
                            "description": "Block rows returned per pool (statistics use all rows)",
                            "default": 50,
                        },
                        "include_raw": {
                            "type": "boolean",
                            "description": "Also return the raw CLI text of each command",
                            "default": False,
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Command timeout in seconds",
                            "default": 360,
                        },
                    },
                    "required": ["router_name"],
                },
            ),
        ]

    return app


def main():
    # Create the parser
    parser = argparse.ArgumentParser(description="Junos MCP Server")

    # Add the arguments
    parser.add_argument(
        "-f",
        "--device-mapping",
        default="devices.json",
        type=str,
        help="the name of the JSON file containing the device mapping",
    )
    parser.add_argument(
        "-H", "--host", default="127.0.0.1", type=str, help="Junos MCP Server host"
    )
    parser.add_argument(
        "-t",
        "--transport",
        default="streamable-http",
        type=str,
        help="Junos MCP Server transport",
    )
    parser.add_argument(
        "-p", "--port", default=30030, type=int, help="Junos MCP Server port"
    )
    parser.add_argument(
        "--tokens-file",
        default=str(DEFAULT_TOKENS_FILE),
        help="path to the token file (default: alongside jmcp.py)",
    )
    parser.add_argument(
        "--allow-unauthenticated-http",
        action="store_true",
        default=False,
        help=(
            "Allow streamable-http to start without token authentication. "
            "Only permitted when the listener is bound to a loopback address "
            "(127.0.0.1, ::1, or localhost). Intended for local development "
            "only - DO NOT use in production."
        ),
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=False,
        help=(
            "Disable the tools that change device state or reach the PFE "
            "shell: " + ", ".join(sorted(WRITE_TOOLS)) + ". Also give the "
            "SSH user a read-only Junos login class. execute_junos_command "
            "and execute_junos_command_batch stay available, restricted to "
            "the commands in allow.cmd."
        ),
    )

    # Parse the arguments
    args = parser.parse_args()
    token_file = Path(args.tokens_file).expanduser().resolve()
    global devices

    # Determine whether token authentication is enabled for non-stdio
    # transports. The server fails closed: if streamable-http is requested
    # without a valid, non-empty token file, startup is refused unless the
    # operator explicitly opts in with --allow-unauthenticated-http (and even
    # then only on a loopback bind).
    auth_enabled = False
    if args.transport == "stdio":
        log.info("stdio transport - no authentication required")
    else:
        tokens_loaded = False
        token_error = None
        if token_file.exists():
            try:
                with open(token_file, "r", encoding="utf-8") as f:
                    tokens = json.load(f)
                if tokens:
                    tokens_loaded = True
                else:
                    token_error = f"token file '{token_file}' is empty"
            except json.JSONDecodeError as e:
                token_error = f"token file '{token_file}' is not valid JSON: {e}"
            except OSError as e:
                token_error = f"token file '{token_file}' could not be read: {e}"
        else:
            token_error = f"token file '{token_file}' not found"

        if tokens_loaded:
            auth_enabled = True
            log.info("Token-based authentication enabled")
            log.info("Clients must send 'Authorization: Bearer <token>' header")
            log.info("Use jmcp_token_manager.py to manage tokens")
        else:
            loopback_hosts = {"127.0.0.1", "::1", "localhost"}
            if not args.allow_unauthenticated_http:
                log.error(
                    "Refusing to start %s transport without authentication: %s",
                    args.transport,
                    token_error,
                )
                log.error(
                    "Generate a token with: "
                    "python jmcp_token_manager.py generate --id <token-id>"
                )
                log.error(
                    "Or, for local development on loopback only, re-run with "
                    "--allow-unauthenticated-http"
                )
                sys.exit(1)
            if args.host not in loopback_hosts:
                log.error(
                    "--allow-unauthenticated-http is only permitted when "
                    "binding to a loopback address (127.0.0.1, ::1, "
                    "localhost); refusing to bind to %s without "
                    "authentication",
                    args.host,
                )
                sys.exit(1)
            log.warning(
                "*** Streamable HTTP authentication is DISABLED "
                "(--allow-unauthenticated-http). %s. Server is open to any "
                "client that can reach %s:%s and can commit configuration "
                "to mapped devices. Use only for local development. ***",
                token_error,
                args.host,
                args.port,
            )

    try:
        with open(args.device_mapping, "r") as f:
            devices = json.load(f)
            # Validate all device configurations
            validate_all_devices(devices)
            log.info("Successfully loaded and validated %s device(s)", len(devices))
    except FileNotFoundError:
        print(f"File {args.device_mapping} not found.")
        devices = {}
        raise
    except json.JSONDecodeError:
        print(f"File {args.device_mapping} is not a valid JSON file.")
        devices = {}
        raise
    except ValueError as e:
        print(f"Device configuration validation failed: {e}")
        sys.exit(1)

    # Set up signal handler for clean shutdown
    def signal_handler(sig, frame):
        print("\nShutting down MCP server...")
        connection_pool.close_all()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Create MCP server
    if args.read_only:
        log.info("Read-only mode: disabled tools %s", ", ".join(sorted(WRITE_TOOLS)))
    mcp_server = create_mcp_server(read_only=args.read_only)

    # Run with the specified transport
    try:
        if args.transport == "stdio":

            async def run_stdio():
                async with stdio_server() as (read_stream, write_stream):
                    await mcp_server.run(
                        read_stream,
                        write_stream,
                        mcp_server.create_initialization_options(),
                    )

            anyio.run(run_stdio)
        elif args.transport == "streamable-http":
            # For streamable-http, create Starlette app with session manager
            async def run_streamable_http():
                session_manager = StreamableHTTPSessionManager(
                    app=mcp_server,
                    event_store=None,  # No persistence
                )

                # ASGI handler
                async def handle_streamable_http(scope, receive, send):
                    await session_manager.handle_request(scope, receive, send)

                # Create middleware stack
                middleware = []
                if auth_enabled:
                    middleware.append(
                        Middleware(
                            BearerTokenMiddleware,
                            auth_enabled=True,
                            token_file=token_file,
                        )
                    )

                # Create Starlette app
                async def lifespan(app):
                    async with session_manager.run():
                        log.info(
                            "Streamable HTTP server started on http://%s:%s",
                            args.host,
                            args.port,
                        )
                        yield
                        log.info("Server shutting down...")

                starlette_app = Starlette(
                    routes=[Mount("/mcp", app=handle_streamable_http)],
                    middleware=middleware,
                    lifespan=lifespan,
                )

                # Run with uvicorn
                import uvicorn

                config = uvicorn.Config(
                    starlette_app, host=args.host, port=args.port, log_level="info"
                )
                server = uvicorn.Server(config)
                await server.serve()

            anyio.run(run_streamable_http)
        else:
            log.error("Unsupported transport: %s", args.transport)
            sys.exit(1)

    except KeyboardInterrupt:
        print("\nServer stopped by user")
        sys.exit(0)


if __name__ == "__main__":
    main()
