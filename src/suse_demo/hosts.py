"""The hosts `suse-demo outputs` lists, read from what a component's `hosts:` refers to.

Each entry is either an Ansible inventory (YAML text, as the inventory_yaml
outputs are) or a map keyed by host name. Both are read for the same few
fields, so any component can take part without a special output shape.
"""

from __future__ import annotations

import ipaddress
from typing import Any

import yaml

COLUMNS = ("host", "group", "public_ip", "private_ip", "fqdn", "user")


def _is_private(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_private
    except ValueError:
        return False  # a name, not an address


def _row(name: str, attrs: dict, group: str | None) -> dict:
    attrs = attrs if isinstance(attrs, dict) else {}
    public = attrs.get("public_ip")
    private = attrs.get("private_ip")
    target = attrs.get("ansible_host")
    if isinstance(target, str) and target:
        if _is_private(target):
            private = private or target
        else:
            public = public or target
    return {
        "host": name,
        "group": group,
        "public_ip": public,
        "private_ip": private,
        "fqdn": attrs.get("fqdn"),
        "user": attrs.get("ssh_user") or attrs.get("ansible_user"),
    }


def _walk(node: Any, group: str | None, rows: dict[str, dict]) -> None:
    if not isinstance(node, dict):
        return
    for name, attrs in (node.get("hosts") or {}).items():
        rows.setdefault(name, _row(name, attrs or {}, group))
    for child, sub in (node.get("children") or {}).items():
        _walk(sub, child, rows)


def collect(value: Any, label: str) -> list[dict]:
    """Rows for one hosts: entry. An inventory supplies its own groups; a map is grouped under label."""
    rows: dict[str, dict] = {}
    if isinstance(value, str):
        inventory = yaml.safe_load(value) or {}
        _walk(inventory.get("all", inventory), None, rows)
    elif isinstance(value, dict):
        for name, attrs in value.items():
            rows[name] = _row(name, attrs, label)
    return list(rows.values())
