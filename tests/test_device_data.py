#!/usr/bin/env python3
"""Shared JSON-backed device fixtures for unit tests."""

import json
from copy import deepcopy
from pathlib import Path

_DEVICES_FILE = Path(__file__).resolve().parent / "test_devices.json"


def _load_devices() -> dict:
    with _DEVICES_FILE.open("r", encoding="utf-8") as file_handle:
        return json.load(file_handle)


_DEVICES = _load_devices()


def get_device(name: str) -> dict:
    """Return a defensive copy of a device fixture by name."""
    if name not in _DEVICES:
        raise KeyError(f"Unknown test device fixture: {name}")
    return deepcopy(_DEVICES[name])


def failure_text(call, *args, **kwargs) -> str:
    """Return the text of the ToolError that the call must raise."""
    from jmcp import ToolError

    try:
        call(*args, **kwargs)
    except ToolError as e:
        return str(e)
    raise AssertionError("the call was expected to fail")


# Set-format (`| display inheritance | display set`) configuration fixtures
# for the candidate blocklist check, which reads the committed and candidate
# databases from the device after a load.
COMMITTED_SET_CONFIG = (
    "set system host-name old\n"
    'set system root-authentication encrypted-password "$6$committed"\n'
    "set system login user regress class super-user\n"
)
CANDIDATE_SET_CONFIG = COMMITTED_SET_CONFIG.replace("host-name old", "host-name foo")


def set_config_reply(text: str):
    """Build the <configuration-set> element PyEZ returns for format=set."""
    from lxml import etree

    element = etree.Element("configuration-set")
    element.text = text
    return element


def mock_candidate_config(
    device,
    committed: str = COMMITTED_SET_CONFIG,
    candidate: str = CANDIDATE_SET_CONFIG,
    committed_groups: str = "",
    candidate_groups: str = "",
):
    """Make a mock device answer the blocklist check's set-format config fetches.

    committed/candidate are the inherited (`| display inheritance | display
    set`) views of the two databases; *_groups are the as-written `groups`
    hierarchies (`show configuration groups | display set`).
    """
    inherited = {"committed": committed, "candidate": candidate}
    groups = {"committed": committed_groups, "candidate": candidate_groups}

    def _get_config(filter_xml=None, options=None, **kwargs):
        options = options or {}
        if options.get("format") != "set":
            raise AssertionError(f"unexpected get_config options: {options}")
        if options.get("inherit") == "inherit":
            if filter_xml is not None:
                raise AssertionError(f"unexpected inherited filter: {filter_xml}")
            return set_config_reply(inherited[options["database"]])
        if filter_xml != "groups":
            raise AssertionError(f"unexpected plain fetch: {filter_xml} {options}")
        return set_config_reply(groups[options["database"]])

    device.rpc.get_config.side_effect = _get_config
    return device
