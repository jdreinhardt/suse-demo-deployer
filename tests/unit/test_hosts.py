import shlex

import pytest
import yaml

from suse_demo import hosts
from suse_demo.errors import DemoError

INVENTORY = yaml.safe_dump(
    {
        "all": {
            "children": {
                "rancher_server": {
                    "hosts": {"rancher": {"ansible_host": "3.14.1.2", "ansible_user": "ec2-user", "private_ip": "10.0.20.5"}}
                },
                "nodes": {
                    "children": {"rke2": {"hosts": {"n1": {"ansible_host": "10.0.20.6", "ssh_user": "suse"}}}},
                    "hosts": {"n0": None},
                },
            }
        }
    }
)


def test_an_inventory_supplies_its_own_groups():
    rows = {r["host"]: r for r in hosts.collect(INVENTORY, "label")}
    assert rows["rancher"] == {
        "host": "rancher", "group": "rancher_server", "public_ip": "3.14.1.2", "private_ip": "10.0.20.5", "fqdn": None, "user": "ec2-user",
    }  # fmt: skip
    # A private ansible_host is the private address; ssh_user wins over ansible_user.
    assert (rows["n1"]["group"], rows["n1"]["private_ip"], rows["n1"]["public_ip"], rows["n1"]["user"]) == (
        "rke2",
        "10.0.20.6",
        None,
        "suse",
    )
    assert rows["n0"]["group"] == "nodes"


def test_an_inventory_without_all():
    rows = hosts.collect(yaml.safe_dump({"hosts": {"h": {"ansible_host": "web.example.com"}}}), "x")
    assert rows == [{"host": "h", "group": None, "public_ip": "web.example.com", "private_ip": None, "fqdn": None, "user": None}]


def test_a_map_is_grouped_under_its_label():
    rows = hosts.collect({"c1": {"fqdn": "c1.test.demo", "private_ip": "10.0.10.4"}, "c2": None}, "clients")
    assert [(r["host"], r["group"], r["fqdn"]) for r in rows] == [("c1", "clients", "c1.test.demo"), ("c2", "clients", None)]


def test_anything_else_is_no_hosts():
    assert hosts.collect(None, "x") == [] and hosts.collect(["a"], "x") == [] and hosts.collect("", "x") == []


# --- suse-demo ssh -------------------------------------------------------------------

SERVER = {
    "host": "mlm",
    "component": "mlm",
    "public_ip": "3.14.1.2",
    "private_ip": "10.0.1.5",
    "fqdn": "mlm.demo.internal",
    "user": "ec2-user",
}
CLIENT = {"host": "client-sles", "component": "mlm", "public_ip": None, "private_ip": "10.0.2.7", "fqdn": None, "user": "ec2-user"}
NODE = {"host": "rancher", "component": "rancher", "public_ip": "3.14.1.9", "private_ip": "10.0.3.4", "fqdn": None, "user": "suse"}
ROWS = [SERVER, CLIENT, NODE]
KEY_OPTIONS = ["-i", "/k.pem", "-o", "IdentitiesOnly=yes", "-o", "UserKnownHostsFile=/kh", "-o", "StrictHostKeyChecking=accept-new"]


@pytest.mark.parametrize(("wanted", "host"), [("mlm", "mlm"), ("mlm.demo.internal", "mlm"), ("client", "client-sles"), ("ran", "rancher")])
def test_a_host_is_named_by_name_fqdn_or_the_start_of_its_name(wanted, host):
    assert hosts.pick(ROWS, wanted)["host"] == host


def test_an_unclear_or_unknown_name_lists_the_choices():
    rows = [*ROWS, {**NODE, "host": "rancher-2"}]
    with pytest.raises(DemoError, match="could be any of rancher, rancher-2"):
        hosts.pick(rows, "ranch")
    with pytest.raises(DemoError, match="no host 'web'; the hosts are mlm, client-sles, rancher"):
        hosts.pick(ROWS, "web")
    with pytest.raises(DemoError, match="nothing that lists hosts is deployed"):
        hosts.pick([], "web")


def test_a_public_host_is_reached_directly():
    argv = hosts.ssh_command(NODE, ROWS, "/k.pem", "/kh", command=("uptime",))
    assert argv == ["ssh", *KEY_OPTIONS, "suse@3.14.1.9", "uptime"]
    assert hosts.ssh_command(NODE, ROWS, "/k.pem", "/kh", user="root")[-1] == "root@3.14.1.9"


def test_a_private_host_is_reached_through_its_components_public_one():
    argv = hosts.ssh_command(CLIENT, ROWS, "/k.pem", "/kh")
    assert argv[-1] == "ec2-user@10.0.2.7"
    proxy = argv[argv.index("-o", len(KEY_OPTIONS) + 1) + 1]
    assert proxy.startswith("ProxyCommand=")
    assert shlex.split(proxy.removeprefix("ProxyCommand=")) == ["ssh", *KEY_OPTIONS, "-W", "%h:%p", "ec2-user@3.14.1.2"]


def test_a_private_host_with_nothing_to_go_through_says_so():
    with pytest.raises(DemoError, match="no host of mlm has a public one"):
        hosts.ssh_command(CLIENT, [CLIENT, NODE], "/k.pem", "/kh")  # rancher's host is no way into mlm's subnet
    with pytest.raises(DemoError, match="give --user"):
        hosts.ssh_command({**NODE, "user": None}, ROWS, "/k.pem", "/kh")
