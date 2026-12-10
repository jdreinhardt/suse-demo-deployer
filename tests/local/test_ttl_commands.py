"""suse-demo ttl and the TTL in up, down, list and status, on the toy components."""

import json
from datetime import UTC, datetime, timedelta


def record(project, env: str = "t1") -> dict | None:
    path = project.build(env) / "ttl.json"
    return json.loads(path.read_text()) if path.exists() else None


def expires(project, env: str = "t1") -> datetime:
    return datetime.fromisoformat(record(project, env)["expires"].replace("Z", "+00:00"))


def expire_now(project, env: str = "t1") -> None:
    """Moves the expiry into the past, as time passing would."""
    data = record(project, env)
    data["expires"] = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (project.build(env) / "ttl.json").write_text(json.dumps(data))


def test_the_first_up_applies_the_ttl_and_later_ones_keep_it(project):
    project.env(ttl="8h")
    out = project.trusted_up().output
    assert "ttl: t1 expires" in out and "'suse-demo ttl down -e t1'" in out
    first = expires(project)
    assert timedelta(hours=7, minutes=58) < first - datetime.now(UTC) <= timedelta(hours=8)

    project.env(ttl="12h")
    out = project.demo("up", "-e", "t1", "--skip-checks").output
    assert "the file says ttl: 12h" in out
    assert expires(project) == first  # the file is not applied again


def test_a_ttl_added_after_deploy_applies_on_the_next_up(project):
    project.env()
    project.trusted_up()
    assert record(project) is None
    project.env(ttl="2d")
    project.demo("up", "-e", "t1", "--skip-checks")
    assert record(project)["after"] == "2d"


def test_extend_and_clear(project):
    project.env(ttl="8h")
    project.trusted_up()
    first = expires(project)
    assert "now expires" in project.demo("ttl", "extend", "-e", "t1", "4h").output
    assert expires(project) == first + timedelta(hours=4)

    assert "no longer expires" in project.demo("ttl", "clear", "-e", "t1").output
    assert record(project)["cleared"]
    out = project.demo("up", "-e", "t1", "--skip-checks").output
    assert "is not applied: the TTL was cleared" in out and record(project)["cleared"]

    project.env()  # ttl: taken out of the file: the cleared record goes
    project.demo("up", "-e", "t1", "--skip-checks")
    assert record(project) is None
    project.env(ttl="1h")  # and putting it back applies it again
    project.demo("up", "-e", "t1", "--skip-checks")
    assert record(project)["after"] == "1h" and "cleared" not in record(project)


def test_extend_without_a_ttl_says_how_to_get_one(project):
    project.env()
    project.trusted_up()
    out = project.demo("ttl", "extend", "-e", "t1", "4h", expect=1).output
    assert "t1 has no TTL to extend. Add ttl:" in out
    assert "t1 has no TTL." in project.demo("ttl", "clear", "-e", "t1").output
    assert "is not a duration" in project.demo("ttl", "extend", "-e", "t1", "soon", expect=1).output


def test_ttl_down_destroys_only_what_has_expired(project):
    project.env(ttl="8h")
    project.env(name="t2", ttl="8h")
    project.trusted_up()
    project.trusted_up(env="t2")
    assert "Nothing to do: no environment in envs/ has expired" in project.demo("ttl", "down", "-y").output

    expire_now(project)
    out = project.demo("ttl", "down", "-y").output
    assert "t1 expired" in out and "t1: destroyed" in out and "t2" not in out
    assert project.states() == {} and record(project) is None  # a full down forgets the TTL
    assert project.states("t2")["toy-net.vpc"] == "done"


def test_ttl_down_for_one_environment(project):
    project.env(ttl="8h")
    project.trusted_up()
    assert "Nothing to do: t1 has no TTL that has run out" in project.demo("ttl", "down", "-e", "t1", "-y").output
    expire_now(project)
    assert "t1: destroyed" in project.demo("ttl", "down", "-e", "t1", "-y").output


def test_a_partial_down_keeps_the_ttl_and_a_full_one_forgets_it(project):
    project.env(ttl="8h")
    project.trusted_up()
    project.demo("down", "-e", "t1", "toy-app", "-y")
    assert record(project) is not None
    project.demo("down", "-e", "t1", "-y")
    assert record(project) is None


def test_list_status_show_and_validate_say_it(project):
    project.env(ttl="8h")
    project.env(name="t2")
    listed = project.demo("list").output
    assert "ttl" in listed and "8h from up" in listed
    project.trusted_up()

    assert "TTL expires" in project.demo("status", "-e", "t1").output
    shown = project.demo("ttl", "show").output
    assert "t1" in shown and "8h" in shown and "local" in shown
    one = project.demo("ttl", "show", "-e", "t1").output
    assert "TTL expires" in one and "Set from ttl: 8h (teardown: local)" in one
    assert "t2 has no TTL." in project.demo("ttl", "show", "-e", "t2").output
    assert "in 7h" in project.demo("list").output

    checked = project.demo("validate", "-e", "t1", "--offline").output
    assert "ttl: 8h (teardown: local)" in checked
