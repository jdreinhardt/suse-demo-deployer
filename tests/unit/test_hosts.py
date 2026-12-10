import yaml

from suse_demo import hosts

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
