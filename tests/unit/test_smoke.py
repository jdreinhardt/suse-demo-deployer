from builders import script_component


def test_workspace_builds_a_loadable_environment(workspace):
    workspace.component(script_component("toy"))
    env = workspace.load(workspace.env({"toy": {"src": "toy"}}))
    assert list(env.components) == ["toy"]
    assert env.components["toy"].definition.stages["only"].kind == "script"


def test_aws_is_unreachable(isolated):
    import boto3
    import botocore.exceptions
    import pytest

    with pytest.raises(botocore.exceptions.NoCredentialsError):
        boto3.client("sts", region_name="us-east-2").get_caller_identity()
