"""suse-demo plan on toy Terraform components: stages after one that is not
deployed are planned against its planned outputs, and the estimate follows.

terraform_data costs nothing, so the totals here are zero; costs.py's unit
tests price real resource types."""

import json

from builders import script_component
from price_files import EC2_ROWS, price_file

from suse_demo import prices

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
