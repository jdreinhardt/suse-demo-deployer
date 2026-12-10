"""The hosts `suse-demo outputs` lists, read from what a component's `hosts:` refers to.

Each entry is either an Ansible inventory (YAML text, as the inventory_yaml
outputs are) or a map keyed by host name. Both are read for the same few
fields, so any component can take part without a special output shape.
"""

from __future__ import annotations

import ipaddress
import shlex
from typing import Any

import yaml

from .errors import DemoError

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


# --- suse-demo ssh -------------------------------------------------------------------


def pick(rows: list[dict], wanted: str) -> dict:
    """The row wanted names: a host name, an FQDN, or the start of one host
    name. Raises DemoError naming the choices when it is none or several."""
    for key in ("host", "fqdn"):
        exact = [row for row in rows if row.get(key) == wanted]
        if len(exact) == 1:
            return exact[0]
    starting = [row for row in rows if str(row["host"]).startswith(wanted)]
    if len(starting) == 1:
        return starting[0]
    names = ", ".join(str(row["host"]) for row in (starting or rows))
    if starting:
        raise DemoError(f"{wanted!r} could be any of {names}: give more of the name")
    raise DemoError(f"no host {wanted!r}; the hosts are {names}" if rows else "no hosts: nothing that lists hosts is deployed")


def ssh_command(
    target: dict, rows: list[dict], key: str, known_hosts: str, user: str | None = None, command: tuple[str, ...] = ()
) -> list[str]:
    """The ssh command line for target, a row of rows (each with its component).

    A host with a public IP is reached directly. One with only a private IP is
    reached through a host of the same component that has a public IP: the
    component's own security groups are what let that host in (MLM's clients
    accept only the MLM server). Host keys are kept per environment, in
    known_hosts, rather than in ~/.ssh, since a rebuilt demo gets new keys."""
    options = [
        "-i", key, "-o", "IdentitiesOnly=yes",
        "-o", f"UserKnownHostsFile={known_hosts}", "-o", "StrictHostKeyChecking=accept-new",
    ]  # fmt: skip
    login = user or target.get("user")
    if not login:
        raise DemoError(f"{target['host']} does not say which user to log in as: give --user")
    if target.get("public_ip"):
        return ["ssh", *options, f"{login}@{target['public_ip']}", *command]
    if not target.get("private_ip"):
        raise DemoError(f"{target['host']} has no IP address in the outputs yet")
    jumps = [r for r in rows if r.get("component") == target.get("component") and r.get("public_ip") and r is not target]
    if not jumps:
        raise DemoError(f"{target['host']} has only a private IP, and no host of {target.get('component')} has a public one to go through")
    jump = jumps[0]
    jump_login = jump.get("user") or login
    proxy = shlex.join(["ssh", *options, "-W", "%h:%p", f"{jump_login}@{jump['public_ip']}"])
    return ["ssh", *options, "-o", f"ProxyCommand={proxy}", f"{login}@{target['private_ip']}", *command]
