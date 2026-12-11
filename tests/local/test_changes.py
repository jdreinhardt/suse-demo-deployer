"""What up runs again after a change, and the stage options that shape a run."""

import http.server
import threading

import pytest
import yaml
from builders import script_component


def up(project, *args, expect=0):
    return project.demo("up", "-e", "t1", "--skip-checks", *args, expect=expect)


@pytest.fixture
def deployed(project):
    project.env()
    project.trusted_up()
    return project


def set_inputs(project, **entries):
    path = project.root / "envs" / "t1.yaml"
    raw = yaml.safe_load(path.read_text())
    for name, values in entries.items():
        raw["components"][name].update(values)
    path.write_text(yaml.safe_dump(raw))


# --- Change detection ---------------------------------------------------------------


def test_an_input_reruns_the_stages_that_use_it(deployed):
    set_inputs(deployed, **{"toy-app": {"message": "changed"}})
    # configure passes the message to its playbook. prepare is a script, and a
    # script sees every input through SUSE_DEMO_INPUTS, so any input re-runs it.
    assert up(deployed).ran() == ["toy-app.prepare", "toy-app.configure"]
    assert (deployed.build() / "toy-app" / "message.txt").read_text() == "changed\n"


def test_an_upstream_change_reruns_what_follows(deployed):
    set_inputs(deployed, **{"toy-net": {"cidr": "10.1.0.0/16"}})
    assert up(deployed).ran() == ["toy-net.vpc", "toy-app.prepare", "toy-app.configure"]
    assert deployed.runs()[-1] == "toy-app.prepare 10.1.0.0/16"


def test_a_playbook_change_reruns_its_stage(deployed):
    deployed.edit("toy-app/ansible/site.yml", lambda t: t + "# edited\n")
    assert up(deployed).ran() == ["toy-app.configure"]


def add_role(project, name: str) -> None:
    tasks = project.root / "src" / "toy-app" / "ansible" / "roles" / name / "tasks" / "main.yml"
    tasks.parent.mkdir(parents=True)
    tasks.write_text(f"- name: Say {name}\n  ansible.builtin.debug:\n    msg: {name}\n")


def test_a_role_only_another_playbook_uses_changes_nothing(deployed):
    # The stage hashes what its playbook uses, not the whole ansible/ folder.
    add_role(deployed, "other")
    (deployed.root / "src" / "toy-app" / "ansible" / "other.yml").write_text("- hosts: all\n  roles: [other]\n")
    assert up(deployed).ran() == []
    deployed.edit("toy-app/ansible/roles/other/tasks/main.yml", lambda t: t + "# edited\n")
    assert up(deployed).ran() == []


def test_a_role_the_playbook_uses_reruns_its_stage(deployed):
    add_role(deployed, "greet")
    deployed.edit("toy-app/ansible/site.yml", lambda t: t.replace("  gather_facts: false\n", "  gather_facts: false\n  roles: [greet]\n"))
    assert up(deployed).ran() == ["toy-app.configure"]
    deployed.edit("toy-app/ansible/roles/greet/tasks/main.yml", lambda t: t + "# edited\n")
    assert up(deployed).ran() == ["toy-app.configure"]


def test_a_stage_hashed_the_old_way_stays_current(project, monkeypatch):
    # Stages done before playbooks were hashed by what they use stored the
    # hash of the whole folder. That still counts, and is replaced.
    from suse_demo.actions import ansible as ansible_action

    hashes = ansible_action.content_hashes
    monkeypatch.setattr(ansible_action, "content_hashes", lambda run: hashes(run)[-1:])
    project.env()
    project.trusted_up()
    old = project.status()["toy-app.configure"]["hash"]
    monkeypatch.setattr(ansible_action, "content_hashes", hashes)
    assert up(project).ran() == []
    assert project.status()["toy-app.configure"]["hash"] != old
    assert up(project).ran() == []


def test_a_module_change_reruns_its_stage_and_what_follows(deployed):
    deployed.edit("toy-net/terraform/main.tf", lambda t: t + "# edited\n")
    assert up(deployed).ran() == ["toy-net.vpc", "toy-app.prepare", "toy-app.configure"]


def test_a_module_change_is_applied_in_the_same_process(deployed):
    # The TUI is one process across runs: the stage's copy of the module must
    # be refreshed when the module changes, not kept from the first run.
    deployed.edit("toy-net/terraform/main.tf", lambda t: t + 'output "edited" {\n  value = "yes"\n}\n')
    assert up(deployed).ran()[0] == "toy-net.vpc"
    data = __import__("json").loads(deployed.demo("outputs", "-e", "t1", "--json").output)
    assert data["toy-net"]["outputs"]["vpc"]["edited"] == "yes"


def test_an_unrelated_file_changes_nothing(deployed):
    (deployed.root / "src" / "toy-app" / "NOTES.md").write_text("notes")
    assert up(deployed).ran() == []


def test_terraform_vars_reach_the_module(deployed):
    set_inputs(deployed, **{"toy-net": {"terraform_vars": {"extra": "set"}}})
    assert up(deployed).ran()[0] == "toy-net.vpc"
    data = __import__("json").loads(deployed.demo("outputs", "-e", "t1", "--json").output)
    assert data["toy-net"]["outputs"]["vpc"]["extra"] == "set"


def test_an_undeclared_terraform_var_is_refused(project):
    project.env({"toy-net": {"src": "toy-net", "terraform_vars": {"nope": 1}}})
    project.demo("trust", "-e", "t1", "-y")
    refused = up(project, expect=1)
    assert "terraform_vars.nope: no terraform stage of toy-net declares it" in refused.output


# --- when, retry and until ---------------------------------------------------------------


class Server:
    """Answers each GET with the next status in a list, then the last one forever."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.hits = 0
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                status = server.statuses[min(server.hits, len(server.statuses) - 1)]
                server.hits += 1
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    made = []

    def make(*statuses):
        made.append(Server(statuses))
        return made[-1]

    yield make
    for each in made:
        each.close()


def test_when_runs_the_stage_once_its_input_is_set(deployed, server):
    site = server(200)
    set_inputs(deployed, **{"toy-app": {"url": site.url}})
    assert up(deployed).ran() == ["toy-app.prepare", "toy-app.configure", "toy-app.check"]
    assert deployed.states()["toy-app.check"] == "done" and site.hits == 1


def test_retry_waits_until_the_check_passes(deployed, server):
    site = server(503, 503, 200)
    set_inputs(deployed, **{"toy-app": {"url": site.url}})
    result = up(deployed)
    assert "toy-app.check not ready yet" in result.output
    assert site.hits == 3 and deployed.states()["toy-app.check"] == "done"


def test_retry_gives_up_at_the_timeout(deployed, server):
    site = server(500)
    set_inputs(deployed, **{"toy-app": {"url": site.url}})
    failed = up(deployed, expect=1)
    assert "not ready after" in failed.output and "returned 500, expected [200]" in failed.output
    assert 3 <= site.hits <= 5
    assert deployed.states()["toy-app.check"] == "failed"


def test_until_stops_after_a_stage_and_what_it_needs(project):
    project.env()
    assert project.trusted_up("--until", "toy-app.prepare").ran() == ["toy-net.vpc", "toy-app.prepare"]
    assert "toy-app.configure" not in project.states()


def test_until_an_unknown_stage(project):
    project.env()
    project.demo("trust", "-e", "t1", "-y")
    assert "--until toy-app.nope: no such stage" in up(project, "--until", "toy-app.nope", expect=1).output


def test_a_disabled_component_cannot_be_brought_up(project):
    project.env({"toy-net": {"src": "toy-net", "enabled": False}, "toy-app": {"src": "toy-app"}})
    project.demo("trust", "-e", "t1", "-y", expect=None)
    result = up(project, expect=1)
    assert "depends on toy-net, which is disabled" in result.output


# --- Parallel stages ----------------------------------------------------------------------

# Each stage marks that it started and waits for the other's mark, so both
# finish only when they run at the same time.
BARRIER = """#!/bin/sh
touch "$SUSE_DEMO_WORK_DIR/started-$1"
for _ in $(seq 1 40); do
  [ -e "$SUSE_DEMO_WORK_DIR/started-$2" ] && exit 0
  sleep 0.1
done
echo "the other stage never started" >&2
exit 1
"""


@pytest.fixture
def pair(project):
    stage = lambda me, other: {"action": {"script": {"run": "barrier.sh", "args": [me, other]}}}  # noqa: E731
    project.ws.component(script_component("pair", {"a": stage("a", "b"), "b": stage("b", "a")}), {"barrier.sh": BARRIER})
    project.env({"pair": {"src": "pair"}})
    project.demo("trust", "-e", "t1", "-y")
    return project


def test_independent_stages_run_at_the_same_time(pair):
    up(pair)
    assert pair.states() == {"pair.a": "done", "pair.b": "done"}


def test_parallel_1_runs_one_stage_at_a_time(pair):
    failed = up(pair, "--parallel", "1", expect=1)
    assert "the other stage never started" in failed.output


# --- destroy steps ------------------------------------------------------------------------


def test_a_best_effort_destroy_step_may_fail(project):
    project.env()
    project.trusted_up()
    data = project.component_yaml("toy-app")
    data["destroy"]["cleanup"]["best_effort"] = True
    project.write_component_yaml("toy-app", data)
    project.demo("trust", "-e", "t1", "-y")
    project.fail_flag.touch()
    result = project.demo("down", "-e", "t1", "-y")
    assert "toy-app.cleanup" in result.output and "failed, continuing" in result.output
    assert project.states() == {}


def test_a_failing_destroy_step_stops_the_teardown(project):
    project.env()
    project.trusted_up()
    project.fail_flag.touch()
    project.demo("down", "-e", "t1", "-y", expect=1)
    assert project.states()["toy-net.vpc"] == "done"
