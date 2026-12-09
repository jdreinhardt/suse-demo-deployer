"""The script action: any executable, under the contract in docs/DESIGN.md.

Environment: SUSE_DEMO_ENV, SUSE_DEMO_COMPONENT, SUSE_DEMO_STAGE, SUSE_DEMO_INPUTS,
SUSE_DEMO_STAGE_OUTPUTS, SUSE_DEMO_OUTPUTS, SUSE_DEMO_WORK_DIR, AWS_REGION, AWS_PROFILE.
The working directory is the component's folder. Exit 0 is success. A JSON
object written to $SUSE_DEMO_OUTPUTS becomes the stage's outputs.
"""

from __future__ import annotations

import json
import os

from .. import proc
from ..errors import DemoError
from ..secrets import redact
from . import StageRun, tree_hash, write_private


def content_hash(run: StageRun) -> str:
    return tree_hash((run.component_dir / run.stage.spec["run"]).parent)


def run_script(run: StageRun, spec: dict) -> dict:
    work = run.work_dir
    inputs_file = work / f".inputs-{run.stage.name}.json"
    earlier_file = work / f".stage-outputs-{run.stage.name}.json"
    outputs_file = work / f".outputs-{run.stage.name}.json"
    write_private(inputs_file, json.dumps(run.config.inputs, default=str))
    write_private(earlier_file, json.dumps(redact(run.earlier_outputs()), default=str))
    outputs_file.unlink(missing_ok=True)

    script = run.component_dir / spec["run"]
    if not os.access(script, os.X_OK):
        raise DemoError(f"{script} is not executable (chmod +x)")
    environ = run.base_env()
    environ.update(
        {
            "SUSE_DEMO_ENV": run.env.name,
            "SUSE_DEMO_COMPONENT": run.config.name,
            "SUSE_DEMO_STAGE": run.stage.name,
            "SUSE_DEMO_INPUTS": str(inputs_file),
            "SUSE_DEMO_STAGE_OUTPUTS": str(earlier_file),
            "SUSE_DEMO_OUTPUTS": str(outputs_file),
            "SUSE_DEMO_WORK_DIR": str(work),
        }
    )
    args = [str(script), *(str(a) for a in spec.get("args") or [])]
    code = proc.run(args, cwd=run.component_dir, env=environ, log=run.log, echo=run.echo)
    if code != 0:
        raise DemoError(f"{spec['run']} exited {code}")
    if outputs_file.exists():
        try:
            outputs = json.loads(outputs_file.read_text() or "{}")
        except json.JSONDecodeError as exc:
            raise DemoError(f"{spec['run']} wrote invalid JSON to SUSE_DEMO_OUTPUTS: {exc}") from None
        if not isinstance(outputs, dict):
            raise DemoError(f"{spec['run']} must write a JSON object to SUSE_DEMO_OUTPUTS")
        return outputs
    return {}
