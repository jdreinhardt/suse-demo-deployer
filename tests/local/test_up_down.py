def test_up_then_rerun_then_down(project):
    project.env()
    first = project.trusted_up()
    assert first.ran() == ["toy-net.vpc", "toy-app.prepare", "toy-app.configure"]
    assert project.states() == {"toy-net.vpc": "done", "toy-app.prepare": "done", "toy-app.configure": "done", "toy-app.check": "skipped"}
    assert (project.build() / "toy-app" / "message.txt").read_text() == "hello\n"
    assert project.runs() == ["toy-app.prepare 10.0.0.0/16"]

    again = project.demo("up", "-e", "t1", "--skip-checks")
    assert again.ran() == []
    assert "Up to date, skipped:" in again.output

    project.demo("down", "-e", "t1", "-y")
    assert project.states() == {}
    assert project.runs()[-1] == "toy-app.cleanup cleanup"
    assert not (project.build() / "toy-app" / "message.txt").exists()


def test_a_failure_resumes_at_the_failed_stage(project):
    project.env()
    project.fail_flag.touch()
    failed = project.trusted_up(expect=1)
    assert "Failed." in failed.output and "toy failure requested" in failed.output
    assert "Not started: toy-app.configure" in failed.output
    assert project.states() == {"toy-net.vpc": "done", "toy-app.prepare": "failed"}
    assert "exited 3" in project.status()["toy-app.prepare"]["error"]

    project.fail_flag.unlink()
    resumed = project.demo("up", "-e", "t1", "--skip-checks")
    assert resumed.ran() == ["toy-app.prepare", "toy-app.configure"]
    assert project.states()["toy-app.prepare"] == "done"


def test_an_unexpected_error_fails_the_stage_rather_than_leaving_it_running(project, monkeypatch):
    from suse_demo.actions import script as script_action

    def broken(run, spec):
        raise OSError("disk full")

    monkeypatch.setattr(script_action, "run_script", broken)
    project.env()
    failed = project.trusted_up(expect=1)
    assert "unexpected error: OSError: disk full" in failed.output
    assert project.states() == {"toy-net.vpc": "done", "toy-app.prepare": "failed"}
    assert project.status()["toy-app.prepare"]["error"] == "OSError: disk full"
    assert "Traceback" in (project.build() / "logs" / "toy-app.prepare.log").read_text()


def test_status_lists_every_stage(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    before = project.demo("status", "-e", "t1").output
    assert "toy-net.vpc" in before and "pending" in before
    project.demo("up", "-e", "t1", "--skip-checks")
    after = project.demo("status", "-e", "t1").output
    assert after.count("done") == 3 and "skipped" in after


def test_outputs(project):
    project.env()
    project.trusted_up()
    text = project.demo("outputs", "-e", "t1").output
    assert "Seen CIDR" in text and "10.0.0.0/16" in text
    assert "Message file" in text and "hello" in text
    assert "toy" in text and "127.0.0.1" in text  # the host table
    data = __import__("json").loads(project.demo("outputs", "-e", "t1", "--json").output)
    vpc = data["toy-net"]["outputs"]["vpc"]
    assert vpc["cidr"] == "10.0.0.0/16" and "token_length" not in vpc
    assert data["toy-net"]["show"]["VPC"].startswith("vpc-")


def test_up_one_component_brings_only_what_it_needs(project):
    project.env()
    assert project.trusted_up("toy-net").ran() == ["toy-net.vpc"]
    assert set(project.states()) == {"toy-net.vpc"}


def test_down_a_dependency_needs_cascade(project):
    project.env()
    project.trusted_up()
    refused = project.demo("down", "-e", "t1", "toy-net", "-y", expect=1)
    assert "toy-app depends on toy-net and is deployed. Take it down first, or add --cascade." in refused.output
    project.demo("down", "-e", "t1", "toy-net", "--cascade", "-y")
    assert project.states() == {}


def test_down_one_component_keeps_its_dependencies(project):
    project.env()
    project.trusted_up()
    project.demo("down", "-e", "t1", "toy-app", "-y")
    assert project.states() == {"toy-net.vpc": "done"}


def test_down_asks_first(project):
    project.env()
    project.trusted_up()
    answer = project.demo("down", "-e", "t1", stdin="n\n", expect=1)
    assert "Destroy toy-app, toy-net in t1 (us-east-2)?" in answer.output
    assert project.states()["toy-net.vpc"] == "done"


def test_down_destroys_the_terraform_resources(project):
    project.env()
    project.trusted_up()
    state = project.build() / "state" / "toy-net" / "vpc.tfstate"
    assert '"terraform_data"' in state.read_text()
    down = project.demo("down", "-e", "t1", "-y")
    assert "destroying 1 resources" in down.output
    assert '"terraform_data"' not in state.read_text()
    again = project.demo("down", "-e", "t1", "-y")
    assert "nothing deployed" in again.output


def test_parallel_must_be_at_least_one(project):
    project.env()
    refused = project.demo("up", "-e", "t1", "--parallel", "0", expect=2)
    assert "--parallel" in refused.output and "0 is not in the range x>=1" in refused.output
