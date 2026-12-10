"""The terraform action: tofu init/apply/plan/destroy on a copy of the module.

Each stage gets its own work directory, .build/<env>/<component>/_stages/<stage>/:

  src/        a copy of the module at components/<name>/<module>, plus
              catalog/ beside components/ so the module's relative path to
              catalog/resolver still works (for an external component too),
              and a generated _backend.tf
  tfdata/     TF_DATA_DIR (provider plugins, backend settings)
  vars.tfvars.json  the non-secret variables, mode 0600

Component code is never written to. Secret values go to tofu as TF_VAR_*
environment variables, never into a file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
from pathlib import Path

from .. import paths, proc
from .. import tofu as tofu_binary
from ..errors import DemoError
from ..secrets import Secret, contains_secret
from . import StageRun, tree_hash, write_private

_VARIABLE = re.compile(r'^\s*variable\s+"([^"]+)"', re.MULTILINE)
# What each stage's work directory was last initialized from in this process:
# "<env>/<stage id>" -> a fingerprint of the module, the catalog and the backend
# settings. A long-lived process (the TUI) copies and inits again when any of
# them changes, so an edited module or a new state block is never applied stale.
_initialized: dict[str, str] = {}
_init_lock = threading.Lock()


def forget(env_name: str, stage_id: str) -> None:
    """Makes the next prepare() copy and init the stage afresh."""
    with _init_lock:
        _initialized.pop(f"{env_name}/{stage_id}", None)


def tofu() -> str:
    """The OpenTofu binary; see suse_demo.tofu for how it is chosen or downloaded."""
    return tofu_binary.path()


def _make_writable(root: Path) -> None:
    """Adds owner write to everything under root, keeping the other mode bits."""
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [dirpath, *(os.path.join(dirpath, n) for n in dirnames + filenames)]:
            if not os.path.islink(name):
                mode = os.stat(name).st_mode
                if not mode & stat.S_IWUSR:
                    os.chmod(name, mode | stat.S_IWUSR)


def declared_variables(module: Path) -> set[str]:
    names: set[str] = set()
    for file in module.glob("*.tf"):
        names.update(_VARIABLE.findall(file.read_text()))
    return names


def content_hash(run: StageRun) -> str:
    """Module source plus the shared catalog it reads."""
    return tree_hash(run.component_dir / run.stage.spec["module"], paths.home() / "catalog")


class Terraform:
    def __init__(self, run: StageRun):
        self.run = run
        self.env = run.env
        self.stage = run.stage
        self.sensitive: set[str] = set()
        self.module_src = run.component_dir / run.stage.spec["module"]
        self.stage_dir = self.env.paths.stage(run.config.name, run.stage.name)
        self.src_root = self.stage_dir / "src"
        # components/<name>/<module>, the layout of the bundled tree whatever
        # the source, so a module's relative path to catalog/ still works.
        self.module = self.src_root / "components" / run.config.name / run.stage.spec["module"]
        self.tf_data = self.stage_dir / "tfdata"
        self.var_file = self.stage_dir / "vars.tfvars.json"

    # --- Work directory ---

    def _tf_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        environ = self.run.base_env()
        plugin_cache = paths.cache_dir() / "plugins"
        plugin_cache.mkdir(parents=True, exist_ok=True)
        environ.update(
            {
                "TF_DATA_DIR": str(self.tf_data),
                "TF_PLUGIN_CACHE_DIR": str(plugin_cache),
                "TF_IN_AUTOMATION": "1",
                "TF_INPUT": "0",
            }
        )
        environ.update(extra or {})
        return environ

    def _fingerprint(self) -> str:
        backend = self.run.backend
        settings = [backend.tf_block(), *backend.init_args(self.run.config.name, self.stage.name)]
        return hashlib.sha256("\0".join([content_hash(self.run), *settings]).encode()).hexdigest()

    def prepare(self) -> None:
        """Copies the module afresh and initializes it: once per process, and
        again whenever the module, the catalog or the backend settings change."""
        key = f"{self.env.name}/{self.stage.id}"
        fingerprint = self._fingerprint()
        with _init_lock:
            if _initialized.get(key) == fingerprint:
                return
            self.env.paths.ensure(self.stage_dir)
            if self.src_root.exists():
                _make_writable(self.src_root)
                shutil.rmtree(self.src_root)
            ignore = shutil.ignore_patterns(
                ".terraform", "*.tfstate", "*.tfstate.*", "terraform.tfvars", "*.auto.tfvars", "*.auto.tfvars.json"
            )
            shutil.copytree(self.module_src, self.module, ignore=ignore)
            shutil.copytree(paths.home() / "catalog", self.src_root / "catalog", ignore=ignore)
            # The source may be read-only (an installed package); the working
            # copy gets _backend.tf and tofu's lock file written into it.
            _make_writable(self.src_root)
            (self.module / "_backend.tf").write_text(self.run.backend.tf_block())
            binary = tofu_binary.path(note=self.run.note)
            code = proc.run(
                [
                    binary,
                    "init",
                    "-input=false",
                    "-reconfigure",
                    "-no-color",
                    *self.run.backend.init_args(self.run.config.name, self.stage.name),
                ],
                cwd=self.module,
                env=self._tf_env(),
                log=self.run.log,
            )
            if code != 0:
                raise DemoError(f"tofu init failed for {self.stage.id}; see {self.run.log.name}")
            _initialized[key] = fingerprint

    # --- Variables ---

    def variables(self, resolved: dict) -> tuple[dict, dict[str, str]]:
        """(file variables, TF_VAR_* environment) for one run."""
        declared = declared_variables(self.module_src)
        values: dict = {
            "env_name": self.env.name,
            "aws_region": self.env.region,
            "tags": self.env.tags,
        }
        unknown = [k for k in resolved if k not in declared]
        if unknown:
            raise DemoError(f"{self.stage.id}: component.yaml sets {', '.join(unknown)}, which {self.module_src} does not declare")
        values.update(resolved)
        values.update({k: v for k, v in self.run.config.terraform_vars.items() if k in declared})
        values = {k: v for k, v in values.items() if v is not None and k in declared}

        file_vars, environ = {}, {}
        for key, value in values.items():
            if contains_secret(value):
                environ[f"TF_VAR_{key}"] = value if isinstance(value, str) else json.dumps(value)
            else:
                file_vars[key] = value
        return file_vars, environ

    def _write_vars(self, resolved: dict) -> dict[str, str]:
        file_vars, environ = self.variables(resolved)
        write_private(self.var_file, json.dumps(file_vars, indent=2, default=str))
        return environ

    # --- Commands ---

    def apply(self, resolved: dict) -> dict:
        self.prepare()
        environ = self._write_vars(resolved)
        code = proc.run(
            [tofu(), "apply", "-input=false", "-auto-approve", "-no-color", f"-var-file={self.var_file}"],
            cwd=self.module,
            env=self._tf_env(environ),
            log=self.run.log,
            echo=self.run.echo,
        )
        if code != 0:
            raise DemoError(f"tofu apply failed for {self.stage.id}")
        return self.outputs()

    def plan(self, resolved: dict, out: Path | None = None) -> int:
        """tofu plan; with out, the plan is saved there for show_plan."""
        self.prepare()
        environ = self._write_vars(resolved)
        return proc.run(
            [tofu(), "plan", "-input=false", "-no-color", f"-var-file={self.var_file}", *([f"-out={out}"] if out else [])],
            cwd=self.module,
            env=self._tf_env(environ),
            log=self.run.log,
            echo=self.run.echo,
        )

    def show_plan(self, planfile: Path) -> dict:
        """A saved plan as JSON (tofu show -json)."""
        result = proc.capture([tofu(), "show", "-json", "-no-color", str(planfile)], cwd=self.module, env=self._tf_env())
        if result.returncode != 0:
            raise DemoError(f"tofu show failed for {self.stage.id}: {result.stderr.strip()}")
        return json.loads(result.stdout or "{}")

    def destroy(self, resolved: dict) -> None:
        self.prepare()
        environ = self._write_vars(resolved)
        code = proc.run(
            [tofu(), "destroy", "-input=false", "-auto-approve", "-no-color", f"-var-file={self.var_file}"],
            cwd=self.module,
            env=self._tf_env(environ),
            log=self.run.log,
            echo=self.run.echo,
        )
        if code != 0:
            raise DemoError(f"tofu destroy failed for {self.stage.id}")

    def outputs(self) -> dict:
        self.prepare()
        result = proc.capture([tofu(), "output", "-json", "-no-color"], cwd=self.module, env=self._tf_env())
        if result.returncode != 0:
            raise DemoError(f"tofu output failed for {self.stage.id}: {result.stderr.strip()}")
        raw = json.loads(result.stdout or "{}")
        # Kept for display: a sensitive output that is not a string cannot be wrapped in Secret.
        self.sensitive = {k for k, v in raw.items() if v.get("sensitive")}
        return {k: (Secret(v["value"]) if v.get("sensitive") and isinstance(v["value"], str) else v["value"]) for k, v in raw.items()}

    def resource_types(self) -> set[str]:
        """The types of the managed resources in this stage's state."""
        self.prepare()
        result = proc.capture([tofu(), "state", "pull"], cwd=self.module, env=self._tf_env())
        if result.returncode != 0:
            raise DemoError(f"cannot read state for {self.stage.id}: {result.stderr.strip()}")
        resources = json.loads(result.stdout).get("resources") or [] if result.stdout.strip() else []
        return {r["type"] for r in resources if r.get("mode") == "managed" and r.get("type")}

    def resource_count(self) -> int:
        """Resources in this stage's state; 0 when there is no state yet."""
        self.prepare()
        result = proc.capture([tofu(), "state", "pull"], cwd=self.module, env=self._tf_env())
        if result.returncode != 0:
            raise DemoError(f"cannot read state for {self.stage.id}: {result.stderr.strip()}")
        if not result.stdout.strip():
            return 0
        return len(json.loads(result.stdout).get("resources") or [])
