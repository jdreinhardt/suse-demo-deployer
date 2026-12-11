"""suse-demo plan on toy Terraform components: stages after one that is not
deployed are planned against its planned outputs, and the estimate follows.

terraform_data costs nothing, so the totals here are zero; costs.py's unit
tests price real resource types."""

import json

from builders import script_component
from price_files import EC2_ROWS, price_file

from suse_demo import model, operations, prices

DB_MODULE = """
variable "vpc_id" {
  type = string
}

resource "terraform_data" "db" {
  input = var.vpc_id
}

output "db_vpc" {
  value = terraform_data.db.output
}
"""
# A module that rejects the stand-in for an unknown value, as a real one
# might when it parses an id.
STRICT_MODULE = """
variable "vpc_id" {
  type = string
  validation {
    condition     = startswith(var.vpc_id, "vpc-")
    error_message = "vpc_id must be a VPC id."
  }
}

resource "terraform_data" "strict" {
  input = var.vpc_id
}
"""


def downstream(project, name: str, module: str) -> None:
    stages = {"main": {"action": {"terraform": {"module": "terraform", "vars": {"vpc_id": "${{ components.toy-net.outputs.vpc_id }}"}}}}}
    spec = script_component(name, stages=stages, depends_on=["toy-net"])
    project.ws.component(spec, files={"terraform/main.tf": module})


def test_a_new_environment_is_planned_whole(project):
    downstream(project, "toy-db", DB_MODULE)
    project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}})
    project.demo("trust", "-e", "t1", "-y")
    out = project.demo("plan", "-e", "t1").output
    assert "toy-db.main" in out and "tofu plan (against planned outputs of toy-net.vpc)" in out
    assert "not planned" not in out
    assert "Estimated cost" in out and "Actual charges will vary" in out
    data = json.loads(project.demo("plan", "-e", "t1", "--json").output)
    assert data["ok"] is True and data["not_planned"] == {} and data["unpriced"] == [] and data["hourly"] == 0


def test_a_stage_that_rejects_the_stand_in_is_not_planned_rather_than_failed(project):
    downstream(project, "toy-strict", STRICT_MODULE)
    project.env({"toy-net": {"src": "toy-net"}, "toy-strict": {"src": "toy-strict"}})
    project.demo("trust", "-e", "t1", "-y")
    data = json.loads(project.demo("plan", "-e", "t1", "--json").output)  # exits 0
    assert data["ok"] is True
    assert data["not_planned"]["toy-strict.main"].startswith("could not be planned before toy-net.vpc is deployed")


def test_once_deployed_the_real_outputs_are_used(project):
    downstream(project, "toy-strict", STRICT_MODULE)
    project.env({"toy-net": {"src": "toy-net"}, "toy-strict": {"src": "toy-strict"}})
    project.demo("trust", "-e", "t1", "-y")
    project.demo("up", "-e", "t1", "--skip-checks", "toy-net")
    out = project.demo("plan", "-e", "t1").output
    assert "toy-strict.main" in out and "against planned outputs" not in out and "not planned" not in out


def test_prices_update_reads_what_the_components_need(project, monkeypatch, tmp_path):
    read: list[str] = []

    def fake(url):
        read.append(url)
        return price_file(EC2_ROWS if "AmazonEC2" in url else [])

    monkeypatch.setattr(prices, "fetch", fake)
    downstream(project, "toy-db", DB_MODULE)
    project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}})
    out_file = tmp_path / "prices.json"
    out = project.demo("prices", "update", "-e", "t1", "--include", "aws_kms_key", "--include", "aws_vpc", "-o", str(out_file)).output
    assert "aws_kms_key has no pricing rule yet" in out and "aws_vpc costs nothing by itself" in out
    assert "No pricing rule for aws_kms_key" in out
    # The bundled components use every source.
    assert sorted(url.split("/aws/")[1].split("/")[0] for url in read) == ["AWSELB", "AmazonEC2", "AmazonEKS", "AmazonRoute53", "AmazonVPC"]
    table = json.loads(out_file.read_text())
    assert table["sections"]["instances"]["types"]["t3.medium"][0] == 0.0416


def test_costs_prints_only_the_estimate(project):
    downstream(project, "toy-db", DB_MODULE)
    project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}})
    project.demo("trust", "-e", "t1", "-y")
    out = project.demo("plan", "-e", "t1", "--costs").output
    assert "Estimated cost" in out and "total" in out
    assert "tofu plan" not in out and "Stages and what each waits for" not in out and "terraform_data" not in out
    assert "will be created" in (project.root / ".build" / "t1" / "logs" / "toy-db.main.plan.log").read_text()


def test_costs_still_reports_a_plan_that_fails(project):
    spec = script_component("toy-broken", stages={"main": {"action": {"terraform": {"module": "terraform"}}}})
    project.ws.component(spec, files={"terraform/main.tf": 'resource "terraform_data" "x" {\n  input = var.missing\n}\n'})
    project.env({"toy-broken": {"src": "toy-broken"}})
    project.demo("trust", "-e", "t1", "-y")
    out = project.demo("plan", "-e", "t1", "--costs", expect=1).output
    assert "Plan failed, so not in the totals" in out and "toy-broken.main: see" in out and "Estimated cost" in out
    data = json.loads(project.demo("plan", "-e", "t1", "--json", expect=1).output)
    assert data["ok"] is False and list(data["failed"]) == ["toy-broken.main"]


def plan_quietly(path, components=(), **kwargs):
    import io

    from rich.console import Console

    from suse_demo import operations
    from suse_demo.model import load_environment

    quiet = Console(file=io.StringIO())
    return operations.plan_costs(
        operations.Reporter(quiet, quiet, lambda q: True), load_environment(path), list(components), echo=False, **kwargs
    )


def test_stages_that_do_not_wait_for_each_other_are_planned_together(project):
    downstream(project, "toy-db", DB_MODULE)
    downstream(project, "toy-db2", DB_MODULE)
    path = project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}, "toy-db2": {"src": "toy-db2"}})
    project.demo("trust", "-e", "t1", "-y")
    seen: list[tuple[list[str], int, int]] = []
    report = plan_quietly(path, on_progress=lambda *a: seen.append(a))
    assert report.ok
    assert seen[0] == (["toy-net.vpc"], 0, 3)
    assert (["toy-db.main", "toy-db2.main"], 1, 3) in seen  # both at once, after the stage they wait for
    assert seen[-1] == ([], 3, 3)
    assert [(p.component, p.stage) for p in report.planned.plans] == [("toy-net", "vpc"), ("toy-db", "main"), ("toy-db2", "main")]
    one_at_a_time: list[tuple[list[str], int, int]] = []
    assert plan_quietly(path, parallel=1, on_progress=lambda *a: one_at_a_time.append(a)).ok
    assert all(len(running) <= 1 for running, _, _ in one_at_a_time)


def test_a_stopped_plan_says_so_and_saves_nothing(project):
    from suse_demo import proc

    path = project.env({"toy-net": {"src": "toy-net"}})
    project.demo("trust", "-e", "t1", "-y")
    proc.CANCEL.set()
    try:
        report = plan_quietly(path)
    finally:
        proc.CANCEL.clear()
    assert report.planned.cancelled and not report.ok
    assert not (project.root / ".build" / "t1" / "estimate.json").exists()


def test_the_whole_environment_s_estimate_is_saved_and_listed(project):
    downstream(project, "toy-db", DB_MODULE)
    path = project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}})
    project.demo("trust", "-e", "t1", "-y")
    saved = project.root / ".build" / "t1" / "estimate.json"
    project.demo("plan", "-e", "t1", "--costs", "toy-net")
    assert not saved.exists()  # only part of it: not the environment's cost
    project.demo("plan", "-e", "t1", "--costs")
    data = json.loads(saved.read_text())
    assert data["ok"] is True and data["hourly"] == 0 and data["saved"] and data["file_sha256"]
    assert set(data["code"]) == {"toy-net", "toy-db"} and data["prices_sha256"]
    out = project.demo("list").output
    assert "est. cost" in out and "$0.0000/h" in out and "$0.0000/h*" not in out and "changed since" not in out
    assert "it is what it would cost" in out  # not deployed, so the cost is dim and explained
    path.write_text(path.read_text() + "\n# changed\n")
    out = project.demo("list").output
    assert "$0.0000/h*" in out and "a component's code or the prices have changed since this estimate" in out


def test_a_saved_estimate_says_what_has_changed_since(project):
    downstream(project, "toy-db", DB_MODULE)
    path = project.env({"toy-net": {"src": "toy-net"}, "toy-db": {"src": "toy-db"}})
    project.demo("trust", "-e", "t1", "-y")
    project.demo("plan", "-e", "t1", "--costs")
    env = lambda: model.load_environment(path, check=False)  # noqa: E731 - each look reads the files afresh
    table = prices.load()
    data = operations.saved_estimate(env(), table)
    assert data["stale"] == [] and operations.stale_text(data) == ""
    (project.root / "src" / "toy-db" / "terraform" / "main.tf").write_text(DB_MODULE + "\n# changed\n")
    data = operations.saved_estimate(env(), table)
    assert data["stale"] == ["toy-db's code"] and operations.stale_text(data) == "toy-db's code has changed since"
    cheaper = {**table, "sections": {**table.get("sections", {}), "nat_gateway": {"hour": 0.001, "gb": 0.001}}}
    path.write_text(path.read_text() + "\n# changed\n")
    data = operations.saved_estimate(env(), cheaper)
    assert operations.stale_text(data) == "the file, toy-db's code and the prices have changed since"


def test_an_estimate_from_before_code_and_prices_were_kept_checks_only_the_file(project):
    path = project.env()
    project.demo("trust", "-e", "t1", "-y")
    project.demo("plan", "-e", "t1", "--costs")
    saved = project.root / ".build" / "t1" / "estimate.json"
    data = json.loads(saved.read_text())
    del data["code"], data["prices_sha256"]
    saved.write_text(json.dumps(data))
    (project.root / "src" / "toy-net" / "component.yaml").write_text(
        (project.root / "src" / "toy-net" / "component.yaml").read_text() + "\n"
    )
    assert operations.saved_estimate(model.load_environment(path, check=False), {"sections": {}})["stale"] == []
