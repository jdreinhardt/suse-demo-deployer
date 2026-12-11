"""suse-demo sweep: finding what is still tagged demo:env=<name>, and deleting it in order."""

import json

import boto3
import pytest
from botocore.exceptions import ClientError
from builders import script_component

from suse_demo import aws, sweep

REGION = "us-east-2"
ACCOUNT = "123456789012"


def ec2():
    return boto3.client("ec2", region_name=REGION)


def tags(kind: str, env_name: str = "t1") -> list[dict]:
    return [{"ResourceType": kind, "Tags": [{"Key": "demo:env", "Value": env_name}]}]


def any_ami() -> str:
    return ec2().describe_images(Owners=["amazon"])["Images"][0]["ImageId"]


def network(env_name: str = "t1") -> dict:
    """What a demo leaves when its state is lost: a VPC with an instance in it, and the rest."""
    c = ec2()
    vpc = c.create_vpc(CidrBlock="10.0.0.0/16", TagSpecifications=tags("vpc", env_name))["Vpc"]["VpcId"]
    subnet = c.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24", TagSpecifications=tags("subnet", env_name))["Subnet"]["SubnetId"]
    igw = c.create_internet_gateway(TagSpecifications=tags("internet-gateway", env_name))["InternetGateway"]["InternetGatewayId"]
    c.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc)
    table = c.create_route_table(VpcId=vpc, TagSpecifications=tags("route-table", env_name))["RouteTable"]["RouteTableId"]
    c.associate_route_table(RouteTableId=table, SubnetId=subnet)
    web = c.create_security_group(GroupName="web", Description="web", VpcId=vpc, TagSpecifications=tags("security-group", env_name))[
        "GroupId"
    ]
    db = c.create_security_group(GroupName="db", Description="db", VpcId=vpc, TagSpecifications=tags("security-group", env_name))["GroupId"]
    # Each group refers to the other: neither can go while the other's rule stands.
    c.authorize_security_group_ingress(
        GroupId=db, IpPermissions=[{"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "UserIdGroupPairs": [{"GroupId": web}]}]
    )
    c.authorize_security_group_ingress(
        GroupId=web, IpPermissions=[{"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "UserIdGroupPairs": [{"GroupId": db}]}]
    )
    instance = c.run_instances(
        ImageId=any_ami(), MinCount=1, MaxCount=1, SubnetId=subnet, SecurityGroupIds=[web], TagSpecifications=tags("instance", env_name)
    )["Instances"][0]["InstanceId"]
    nat = c.create_nat_gateway(
        SubnetId=subnet, AllocationId=c.allocate_address(Domain="vpc")["AllocationId"], TagSpecifications=tags("natgateway", env_name)
    )["NatGateway"]["NatGatewayId"]
    volume = c.create_volume(AvailabilityZone=f"{REGION}a", Size=1, TagSpecifications=tags("volume", env_name))["VolumeId"]
    eni = c.create_network_interface(SubnetId=subnet, Groups=[db], TagSpecifications=tags("network-interface", env_name))[
        "NetworkInterface"
    ]["NetworkInterfaceId"]
    return {
        "vpc": vpc,
        "subnet": subnet,
        "igw": igw,
        "table": table,
        "web": web,
        "db": db,
        "instance": instance,
        "nat": nat,
        "volume": volume,
        "eni": eni,
    }


@pytest.fixture
def env_file(project):
    project.ws.component(script_component("app"))
    project.env({"app": {"src": "app"}})
    return project


def test_listing_names_what_is_left(env_file):
    network()
    result = env_file.demo("sweep", "-e", "t1")
    assert "10 resources still tagged demo:env=t1 in us-east-2 (2 security-group, " in result.output
    assert "'suse-demo sweep -e t1 --delete' deletes them, after asking." in result.output


def test_nothing_left(env_file):
    network("other")
    assert "Nothing tagged demo:env=t1 in us-east-2." in env_file.demo("sweep", "-e", "t1").output


def test_delete_removes_everything_tagged_and_nothing_else(env_file):
    mine, theirs = network(), network("other")
    untagged = ec2().create_vpc(CidrBlock="10.9.0.0/16")["Vpc"]["VpcId"]
    result = env_file.demo("sweep", "-e", "t1", "--delete", "-y")
    assert "Deleted 10 of 10." in result.output, result.output
    vpcs = {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}
    assert mine["vpc"] not in vpcs and {theirs["vpc"], untagged} <= vpcs
    assert any(v["IsDefault"] for v in ec2().describe_vpcs()["Vpcs"])
    state = ec2().describe_instances(InstanceIds=[theirs["instance"]])["Reservations"][0]["Instances"][0]["State"]["Name"]
    assert state == "running"
    assert "Nothing tagged demo:env=t1" in env_file.demo("sweep", "-e", "t1").output


def test_delete_goes_in_dependency_order(env_file):
    network()
    lines = [line.strip() for line in env_file.demo("sweep", "-e", "t1", "--delete", "-y").output.splitlines()]
    deleted = [line.split()[1] for line in lines if line.startswith("deleted ")]
    order = ["instance", "natgateway", "network-interface", "volume", "security-group", "route-table", "internet-gateway", "subnet", "vpc"]
    assert sorted(dict.fromkeys(deleted), key=order.index) == list(dict.fromkeys(deleted))
    assert deleted[-1] == "vpc"


def test_delete_asks_first(env_file):
    found = network()
    declined = env_file.demo("sweep", "-e", "t1", "--delete", stdin="n\n", expect=1)
    assert f"Delete these 10 resources from account {ACCOUNT} (us-east-2)? This cannot be undone." in declined.output
    assert found["vpc"] in {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}


def test_delete_warns_when_status_still_lists_components(env_file):
    network()
    env_file.trusted_up()
    result = env_file.demo("sweep", "-e", "t1", "--delete", "-y")
    assert "Status still lists app as deployed. 'suse-demo down -e t1' is the clean way" in result.output


def test_delete_waits_for_a_run_in_progress(env_file):
    network()
    lock = env_file.build() / "lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"host": "elsewhere", "pid": 1, "command": "up", "since": "now"}))
    refused = env_file.demo("sweep", "-e", "t1", "--delete", "-y", expect=1)
    assert "environment is locked by 'up' on elsewhere" in refused.output


def test_a_vpcs_own_defaults_are_left_for_the_vpc(env_file):
    """Tagging a VPC's default security group or main route table is easy to do; neither can be deleted on its own."""
    c = ec2()
    vpc = c.create_vpc(CidrBlock="10.0.0.0/16", TagSpecifications=tags("vpc"))["Vpc"]["VpcId"]
    default_group = c.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc]}, {"Name": "group-name", "Values": ["default"]}]
    )["SecurityGroups"][0]["GroupId"]
    main_table = c.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc]}, {"Name": "association.main", "Values": ["true"]}])[
        "RouteTables"
    ][0]["RouteTableId"]
    c.create_tags(Resources=[default_group, main_table], Tags=[{"Key": "demo:env", "Value": "t1"}])
    result = env_file.demo("sweep", "-e", "t1", "--delete", "-y")
    assert f"left security-group {default_group}: a VPC's default security group; it goes with the VPC" in result.output
    assert f"left route-table {main_table}: the VPC's main route table; it goes with the VPC" in result.output
    assert vpc not in {v["VpcId"] for v in c.describe_vpcs()["Vpcs"]}


def test_the_default_vpc_is_never_deleted(env_file):
    default = next(v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"] if v["IsDefault"])
    ec2().create_tags(Resources=[default], Tags=[{"Key": "demo:env", "Value": "t1"}])
    result = env_file.demo("sweep", "-e", "t1", "--delete", "-y")
    assert f"left vpc {default}: the account's default VPC is never deleted" in result.output
    assert default in {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}


def test_kinds_sweep_cannot_delete_are_named(env_file, clients):
    class Tagging:
        def get_paginator(self, name):
            return self

        def paginate(self, **kwargs):
            yield {"ResourceTagMappingList": [{"ResourceARN": f"arn:aws:sqs:{REGION}:{ACCOUNT}:t1-queue"}]}

    clients.add("resourcegroupstaggingapi", Tagging())
    result = env_file.demo("sweep", "-e", "t1", "--delete", "-y", expect=1)
    assert "Not deleted by sweep (remove by hand): sqs/t1-queue" in result.output


# --- Kinds moto's tagging API does not list, through the Sweeper itself -------------------------------


def run(resources: list[str]) -> sweep.Sweeper:
    said: list[str] = []
    sweeper = sweep.Sweeper(boto3.Session(region_name=REGION), said.append)
    sweeper.run([sweep.parse(a) for a in resources])
    sweeper.said = said
    return sweeper


def test_an_associated_elastic_ip_is_released(env_file):
    found = network()
    allocation = ec2().allocate_address(Domain="vpc")["AllocationId"]
    ec2().associate_address(AllocationId=allocation, InstanceId=found["instance"])
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:elastic-ip/{allocation}"])
    assert not sweeper.failed
    assert allocation not in {a["AllocationId"] for a in ec2().describe_addresses()["Addresses"]}


def test_a_launch_template(env_file):
    template = ec2().create_launch_template(LaunchTemplateName="t1-nodes", LaunchTemplateData={})["LaunchTemplate"]["LaunchTemplateId"]
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:launch-template/{template}"])
    assert not sweeper.failed and len(sweeper.deleted) == 1
    assert ec2().describe_launch_templates()["LaunchTemplates"] == []


class Endpoints:
    """DeleteVpcEndpoints reports a refusal in its response, not as an error.
    (moto cannot filter endpoints by id, which waiting for them needs.)"""

    def __init__(self, refusals):
        self.refusals = refusals
        self.deletes = 0

    def delete_vpc_endpoints(self, VpcEndpointIds):
        self.deletes += 1
        if self.deletes <= self.refusals:
            return {"Unsuccessful": [{"ResourceId": VpcEndpointIds[0], "Error": {"Code": "DependencyViolation", "Message": "in use"}}]}
        return {"Unsuccessful": []}

    def describe_vpc_endpoints(self, Filters):
        return {"VpcEndpoints": [{"VpcEndpointId": Filters[0]["Values"][0], "State": "deleted"}]}


def test_a_vpc_endpoint_refused_in_the_response_is_retried(env_file, clients):
    fake = clients.add("ec2", Endpoints(refusals=2))
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc-endpoint/vpce-1"])
    assert fake.deletes == 3 and not sweeper.failed
    assert "  waiting for 1 VPC endpoint(s) to go" in sweeper.said


def test_a_role_goes_with_its_policies_and_profiles(env_file):
    iam = boto3.client("iam")
    document = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "*"}]})
    iam.create_role(RoleName="t1-node", Path="/demo/", AssumeRolePolicyDocument="{}")
    policy = iam.create_policy(PolicyName="t1-extra", PolicyDocument=document)["Policy"]["Arn"]
    iam.attach_role_policy(RoleName="t1-node", PolicyArn=policy)
    iam.put_role_policy(RoleName="t1-node", PolicyName="inline", PolicyDocument=document)
    iam.create_instance_profile(InstanceProfileName="t1-node")
    iam.add_role_to_instance_profile(InstanceProfileName="t1-node", RoleName="t1-node")
    iam.create_instance_profile(InstanceProfileName="t1-other")
    iam.add_role_to_instance_profile(InstanceProfileName="t1-other", RoleName="t1-node")
    sweeper = run([f"arn:aws:iam::{ACCOUNT}:role/demo/t1-node", f"arn:aws:iam::{ACCOUNT}:instance-profile/t1-node"])
    assert not sweeper.failed, sweeper.failed
    assert [r["RoleName"] for r in iam.list_roles()["Roles"]] == []
    assert [p["InstanceProfileName"] for p in iam.list_instance_profiles()["InstanceProfiles"]] == ["t1-other"]
    assert iam.get_policy(PolicyArn=policy)  # a managed policy is detached, not deleted


def test_a_hosted_zone_goes_with_its_records(env_file):
    route53 = boto3.client("route53")
    zone = route53.create_hosted_zone(Name="t1.test.demo", CallerReference="t1")["HostedZone"]["Id"].split("/")[-1]
    route53.change_resource_record_sets(
        HostedZoneId=zone,
        ChangeBatch={
            "Changes": [
                {
                    "Action": "CREATE",
                    "ResourceRecordSet": {"Name": "web.t1.test.demo", "Type": "A", "TTL": 60, "ResourceRecords": [{"Value": "192.0.2.1"}]},
                }
            ]
        },
    )
    sweeper = run([f"arn:aws:route53:::hostedzone/{zone}"])
    assert not sweeper.failed, sweeper.failed
    assert route53.list_hosted_zones()["HostedZones"] == []


def test_something_already_gone_counts_as_deleted(env_file):
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-0123456789abcdef0", f"arn:aws:iam::{ACCOUNT}:role/t1-gone"])
    assert not sweeper.failed and len(sweeper.deleted) == 2
    assert any("was already gone" in line for line in sweeper.said)


# --- Retrying, and the tagging API's lag ----------------------------------------------------------------


class Flaky:
    """An EC2 client whose delete_subnet is refused while something depends on it."""

    def __init__(self, refusals: int):
        self.refusals = refusals
        self.calls = 0

    def delete_subnet(self, SubnetId):
        self.calls += 1
        if self.calls <= self.refusals:
            raise ClientError({"Error": {"Code": "DependencyViolation", "Message": "in use"}}, "DeleteSubnet")


def test_a_delete_refused_for_a_dependency_is_retried(env_file, clients):
    flaky = clients.add("ec2", Flaky(refusals=3))
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-1"])
    assert flaky.calls == 4 and not sweeper.failed
    assert sum("DependencyViolation, waiting for its dependants to go" in line for line in sweeper.said) == 1


def test_retrying_gives_up_in_the_end(env_file, clients, monkeypatch):
    monkeypatch.setattr(sweep, "RETRY_FOR", 0)
    clients.add("ec2", Flaky(refusals=1000))
    sweeper = run([f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-1"])
    assert [r.id for r, _ in sweeper.failed] == ["subnet-1"]


def test_resources_ec2_says_are_gone_are_not_listed(workspace, clients):
    """The tagging API lists deleted resources for up to an hour."""
    live = ec2().create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    terminated = ec2().run_instances(ImageId=any_ami(), MinCount=1, MaxCount=1)["Instances"][0]["InstanceId"]
    ec2().terminate_instances(InstanceIds=[terminated])
    listed = [
        f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/{live}",
        f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/vpc-0123456789abcdef0",  # deleted
        f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/{terminated}",
        f"arn:aws:ec2:{REGION}:{ACCOUNT}:launch-template/lt-0123",  # a kind EC2 is not asked about
        f"arn:aws:sqs:{REGION}:{ACCOUNT}:t1-queue",
    ]

    class Tagging:
        def __init__(self, arns):
            self.arns = arns

        def get_paginator(self, name):
            return self

        def paginate(self, **kwargs):
            assert kwargs["TagFilters"] == [{"Key": "demo:env", "Values": ["t1"]}]
            yield {"ResourceTagMappingList": [{"ResourceARN": a} for a in self.arns]}

    clients.add("resourcegroupstaggingapi", Tagging(listed), REGION)
    global_arns = [f"arn:aws:iam::{ACCOUNT}:role/t1-node", f"arn:aws:ec2:us-east-1:{ACCOUNT}:vpc/vpc-1"]
    clients.add("resourcegroupstaggingapi", Tagging(global_arns), "us-east-1")
    workspace.component(script_component("app"))
    env = workspace.load(workspace.env({"app": {"src": "app"}}), check=False)
    assert aws.tagged_resources(env) == [listed[0], listed[3], listed[4], global_arns[0]]


async def test_the_tui_lists_then_deletes_after_asking(env_file):
    """Sweep from the environment screen: the listing goes to the log, the
    question to a dialog (Delete, in red), and declining deletes nothing."""
    import asyncio
    from pathlib import Path

    from textual.widgets import Button

    from suse_demo.tui.app import DemoApp
    from suse_demo.tui.modals import Confirm

    async def until(pilot, condition, timeout: float = 30) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            assert asyncio.get_running_loop().time() < deadline, "timed out"
            await pilot.pause(0.1)

    async def sweep_and_answer(answer: str) -> str:
        app = DemoApp(start="environment", env_name="t1", envs=Path("envs"))
        async with app.run_test(size=(160, 50)) as pilot:
            screen = app.screen
            await until(pilot, lambda: screen.env is not None)
            screen.query_one("#sweep", Button).press()
            await until(pilot, lambda: isinstance(app.screen, Confirm) and app.screen.is_mounted)
            assert app.screen.query_one("#yes", Button).label.plain == "Delete"
            assert "Delete these 10 resources" in app.screen.question
            app.screen.query_one(f"#{answer}", Button).press()
            await until(pilot, lambda: screen.running is None)
            return "\n".join(screen.transcript)

    found = network()
    declined = await sweep_and_answer("no")
    assert "10 resources still tagged demo:env=t1" in declined and "Nothing deleted." in declined, declined
    assert found["vpc"] in {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}
    deleted = await sweep_and_answer("yes")
    assert "Deleted 10 of 10." in deleted, deleted
    assert found["vpc"] not in {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}


def test_without_an_env_every_file_is_looked_at(env_file):
    env_file.env({"app": {"src": "app"}}, name="t2")
    env_file.env({"app": {"src": "app"}}, name="t3")
    network("t2")
    out = env_file.demo("sweep").output
    assert "Nothing tagged demo:env=t1 in us-east-2." in out and "Nothing tagged demo:env=t3 in us-east-2." in out
    assert "10 resources still tagged demo:env=t2 in us-east-2" in out
    assert "deletes what is listed, after asking. Left: t2." in out


def test_without_an_env_delete_is_refused(env_file):
    network()
    result = env_file.demo("sweep", "--delete", "-y", expect=2)
    assert "--delete needs -e ENV" in result.output
    assert "10 resources still tagged demo:env=t1" in env_file.demo("sweep").output


def test_a_file_that_does_not_load_is_named_and_the_rest_still_looked_at(env_file):
    (env_file.root / "envs" / "broken.yaml").write_text("name: [\n")
    result = env_file.demo("sweep", expect=1)
    assert "broken.yaml does not load" in result.output and "Nothing tagged demo:env=t1" in result.output


# --- Orphans: tagged for an environment no file names --------------------------------


def test_orphans_are_what_no_file_names(env_file):
    network("gone")
    network("t1")
    out = env_file.demo("sweep", "--orphans").output
    assert f"gone in account {ACCOUNT}, {REGION}: 10 resources" in out
    assert "t1 in account" not in out
    assert "'suse-demo sweep --orphans --delete' deletes them" in out


def test_no_orphans_says_where_it_looked(env_file):
    network("t1")
    out = env_file.demo("sweep", "--orphans").output
    assert f"No orphans: everything tagged demo:env in account {ACCOUNT}: {REGION} belongs to a file in envs/." in out


def test_an_orphan_shows_the_tags_that_say_whose_it_is(env_file):
    ec2().create_vpc(
        CidrBlock="10.0.0.0/16",
        TagSpecifications=[{"ResourceType": "vpc", "Tags": [{"Key": "demo:env", "Value": "bobs"}, {"Key": "Owner", "Value": "bob"}]}],
    )
    out = env_file.demo("sweep", "--orphans").output
    assert "bobs in account" in out and "tags: Owner=bob" in out


def test_an_environment_left_in_a_region_its_file_no_longer_names_is_an_orphan(env_file):
    west = boto3.client("ec2", region_name="us-west-2")
    vpc = west.create_vpc(CidrBlock="10.0.0.0/16", TagSpecifications=tags("vpc"))["Vpc"]["VpcId"]
    assert "No orphans" in env_file.demo("sweep", "--orphans").output  # not looked at: no file uses us-west-2
    out = env_file.demo("sweep", "--orphans", "--region", "us-west-2").output
    assert f"t1 in account {ACCOUNT}, us-west-2: 1 resources (1 vpc)" in out and vpc in out


def test_deleting_orphans_asks_about_each_and_leaves_the_rest(env_file):
    gone, other, mine = network("gone"), network("other"), network("t1")
    result = env_file.demo("sweep", "--orphans", "--delete", stdin="y\nn\n", expect=1)  # yes to gone, no to other
    assert "Delete these 10 resources tagged demo:env=gone" in result.output and "gone: deleted 10 of 10." in result.output
    vpcs = {v["VpcId"] for v in ec2().describe_vpcs()["Vpcs"]}
    assert gone["vpc"] not in vpcs and {other["vpc"], mine["vpc"]} <= vpcs


def test_orphans_take_neither_an_env_nor_yes(env_file):
    assert "takes no -e" in env_file.demo("sweep", "--orphans", "-e", "t1", expect=2).output
    assert "-y is not taken" in env_file.demo("sweep", "--orphans", "--delete", "-y", expect=2).output
    assert "--region goes with --orphans" in env_file.demo("sweep", "--region", "us-west-2", expect=2).output


class TaggedEverywhere:
    """The tagging API in us-east-1 as AWS has it, listing IAM roles and
    Route 53 zones by their tags, which moto's does not."""

    def __init__(self, mappings: dict[str, dict[str, str]]):
        self.mappings = mappings

    def get_paginator(self, name):
        return self

    def paginate(self, **kwargs):
        rows = [{"ResourceARN": arn, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]} for arn, tags in self.mappings.items()]
        yield {"ResourceTagMappingList": rows}


def test_an_orphan_s_roles_and_zones_join_its_resources(env_file, clients):
    network("gone")
    role = f"arn:aws:iam::{ACCOUNT}:role/gone-ttl-teardown"
    mine = f"arn:aws:iam::{ACCOUNT}:role/t1-ttl-teardown"
    zone = "arn:aws:route53:::hostedzone/Z0LEFT"
    clients.add(
        "resourcegroupstaggingapi",
        TaggedEverywhere({role: {"demo:env": "gone"}, mine: {"demo:env": "t1"}, zone: {"demo:env": "elsewhere", "Owner": "bob"}}),
        "us-east-1",
    )
    out = env_file.demo("sweep", "--orphans").output
    assert f"gone in account {ACCOUNT}, {REGION}: 11 resources" in out and role in out  # with its VPC and the rest
    assert f"elsewhere in account {ACCOUNT}, global: 1 resources (1 hostedzone)" in out and "tags: Owner=bob" in out
    assert mine not in out  # t1 has a file


def test_an_account_that_cannot_be_asked_is_named_and_the_rest_looked_at(env_file):
    env_file.env(
        {"app": {"src": "app"}},
        name="t2",
        aws={"region": REGION, "keypair": "k", "private_key": "~/.ssh/k.pem", "profile": "no-such-profile"},
    )
    network("gone")
    result = env_file.demo("sweep", "--orphans", expect=1)
    assert "no-such-profile: could not ask AWS (ProfileNotFound" in result.output
    assert "gone in account" in result.output
