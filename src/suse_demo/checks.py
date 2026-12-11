"""Checks `suse-demo validate` runs beyond the schema: local setup, then AWS."""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from . import aws, backend, schema, tofu
from . import permissions as permissions_mod
from .actions.terraform import declared_variables
from .errors import DemoError
from .model import Environment
from .secrets import SecretResolver


@dataclass
class Finding:
    level: str  # ok | warn | error
    message: str


def _tofu_finding() -> Finding:
    """Which OpenTofu runs, without downloading it."""
    try:
        found, skipped = tofu.find_local()
    except DemoError as exc:
        return Finding("error", str(exc))
    if found:
        return Finding("ok", found.describe())
    if tofu.platform_key() not in tofu.CHECKSUMS:
        return Finding("error", f"OpenTofu: none found, and no build is pinned for this platform; install {tofu.SUPPORTED}")
    reason = f"{skipped}; " if skipped else "no tofu on PATH; "
    return Finding("ok", f"OpenTofu: {reason}{tofu.PINNED} will be downloaded on first use, checked against its pinned checksum")


def sources(env: Environment, env_name: str) -> list[Finding]:
    """Where each external component comes from, and whether it is trusted to run."""
    from . import trust

    found: list[Finding] = []
    for name, config in env.enabled().items():
        if collections := config.definition.collections:
            found.append(Finding("ok", f"{name} installs Ansible collections: {trust.collections_text(collections)}"))
            loose = [c["name"] for c in collections if not _pinned(c)]
            if loose:
                found.append(
                    Finding(
                        "warn",
                        f"{name}: requirements.yml does not pin an exact version of {', '.join(loose)}; "
                        "machines that install it at different times can get different code",
                    )
                )
        source = config.source
        if not source.spec.external:
            continue
        what = f"{name} {config.definition.version} from {source.describe()}"
        if config.version_constraint:
            what += f" (wants {config.version_constraint})"
        if trust.is_trusted(config):
            found.append(Finding("ok", f"{what}, trusted"))
        else:
            found.append(Finding("error", f"{what} is not trusted yet: review it, then 'suse-demo trust -e {env_name}'"))
    return found


def _pinned(collection: dict) -> bool:
    """An exact version (1.2.3 or ==1.2.3), or for a git or URL source a ref; not a range."""
    version = (collection.get("version") or "").strip()
    if not version or version == "*":
        return False
    if collection.get("type") in ("git", "url", "file", "dir"):
        return True
    return not any(op in version for op in ("<", ">", "!", "~", ",", "*"))


def secrets_needed(env: Environment, only: set[str] | None = None) -> set[str]:
    """Secrets the enabled components declare (or just those in only). A secret
    in the file that only a disabled component uses is not checked."""
    return {name for config in _chosen(env, only).values() for name in config.definition.secrets}


def local(env: Environment, secrets: set[str] | None = None, key: bool = True) -> list[Finding]:
    """Local problems. With secrets, only those secrets are checked; without,
    those the enabled components need. key False leaves out the SSH key, for
    a teardown, which runs no playbook."""
    found: list[Finding] = []
    for problem in backend.problems(env):
        found.append(Finding("error", problem))

    for config in env.enabled().values():
        if not config.terraform_vars:
            continue
        declared: set[str] = set()
        for stage in config.definition.terraform_stages():
            declared |= declared_variables(config.definition.path / stage.spec["module"])
        for name in config.terraform_vars:
            if name not in declared:
                found.append(
                    Finding("error", f"components.{config.name}.terraform_vars.{name}: no terraform stage of {config.name} declares it")
                )

    if secrets is None:
        secrets = secrets_needed(env)
    refs_to_check = {k: v for k, v in env.secret_refs.items() if k in secrets}
    for problem in SecretResolver(refs_to_check).problems():
        found.append(Finding("error", problem))

    found.append(_tofu_finding())

    if not key:
        return found
    private_key = Path(env.aws["private_key"]).expanduser()
    if not private_key.is_file():
        found.append(Finding("error", f"aws.private_key: {private_key} does not exist"))
    elif private_key.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        found.append(Finding("error", f"aws.private_key: {private_key} is readable by others; ssh refuses it (chmod 600)"))
    return found


def pinned_amis(env: Environment, only: set[str] | None = None) -> list[str]:
    amis: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, str):
            match = re.match(schema.IMAGE_PATTERN, value)
            if match and match.group(3):
                amis.add(match.group(3))
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    for config in _chosen(env, only).values():
        walk(config.inputs)
        walk(config.terraform_vars)
    return sorted(amis)


ARCH_ALIASES = {"x86_64": "x86_64", "amd64": "x86_64", "amd": "x86_64", "arm64": "arm64", "aarch64": "arm64", "arm": "arm64"}


@dataclass(frozen=True)
class ImageUse:
    component: str
    image: str  # catalog key
    arch: str | None  # from the :arch suffix
    instance_type: str | None  # beside the image, when the env gives one


def unpinned_images(env: Environment, only: set[str] | None = None) -> list[ImageUse]:
    """Catalog images the env uses without an @ami pin: given in its inputs, or an input's default."""
    uses: list[ImageUse] = []

    def add(component: str, value: str, instance_type) -> None:
        match = re.match(schema.IMAGE_PATTERN, value)
        if match and match.group(1) in env.catalog and not match.group(3):
            arch = ARCH_ALIASES.get(match.group(2) or "")
            uses.append(ImageUse(component, match.group(1), arch, instance_type if isinstance(instance_type, str) else None))

    def walk(component: str, value, parent: dict | None) -> None:
        if isinstance(value, str):
            add(component, value, (parent or {}).get("instance_type"))
        elif isinstance(value, dict):
            for v in value.values():
                walk(component, v, value)
        elif isinstance(value, list):
            for v in value:
                walk(component, v, None)

    for name, config in _chosen(env, only).items():
        walk(name, config.inputs, None)
        for key, spec in config.definition.inputs.items():
            if not isinstance(spec, dict) or spec.get("type") != "image" or "default" not in spec:
                continue
            *path, leaf = key.split(".")
            holder = config.inputs
            for step in path:
                holder = holder.get(step) if isinstance(holder, dict) else None
            if not isinstance(holder, dict) or leaf not in holder:
                add(name, spec["default"], (holder or {}).get("instance_type") if isinstance(holder, dict) else None)
    return uses


def _image_findings(env: Environment, only: set[str] | None = None) -> list[Finding]:
    """Each unpinned image's SSM parameter exists in the region, and for a
    private image the AMI it points at is visible. A public SUSE or AWS
    parameter exists in every commercial region; a private one exists only
    where someone built the image (harvester-on-aws `make ami`)."""
    uses = unpinned_images(env, only)
    if not uses:
        return []
    sess = aws.session(env)
    arch_of: dict[str, str | None] = {}
    types = sorted({u.instance_type for u in uses if u.instance_type and not u.arch})
    if types:
        ec2 = sess.client("ec2")
        for instance_type in types:
            try:
                info = ec2.describe_instance_types(InstanceTypes=[instance_type])["InstanceTypes"]
                archs = info[0]["ProcessorInfo"]["SupportedArchitectures"] if info else []
                arch_of[instance_type] = next((ARCH_ALIASES[a] for a in archs if a in ARCH_ALIASES), None)
            except ClientError:
                arch_of[instance_type] = None

    found: list[Finding] = []
    wanted: dict[tuple[str, str], set[str]] = {}  # (image, arch) -> components
    for use in uses:
        arch = use.arch or arch_of.get(use.instance_type or "") or "x86_64"
        wanted.setdefault((use.image, arch), set()).add(use.component)

    names: dict[tuple[str, str], str] = {}
    for (image, arch), components in sorted(wanted.items()):
        parameter = env.catalog[image].get("sources", {}).get("aws", {}).get("ssm_parameters", {}).get(arch)
        if parameter:
            names[(image, arch)] = parameter
        else:
            found.append(Finding("error", f"image {image} has no {arch} build in the catalog (used by {', '.join(sorted(components))})"))
    if not names:
        return found

    ssm = sess.client("ssm")
    values: dict[str, str] = {}
    unique = sorted(set(names.values()))
    for start in range(0, len(unique), 10):
        response = ssm.get_parameters(Names=unique[start : start + 10])
        values.update({p["Name"]: p["Value"] for p in response["Parameters"]})

    private_amis = {
        values[parameter]
        for (image, _arch), parameter in names.items()
        if parameter in values and env.catalog[image].get("sources", {}).get("aws", {}).get("private")
    }
    visible = aws.describe_amis(env, sorted(private_amis)) if private_amis else {}

    for (image, arch), parameter in sorted(names.items()):
        users = ", ".join(sorted(wanted[(image, arch)]))
        private = env.catalog[image].get("sources", {}).get("aws", {}).get("private")
        if parameter not in values:
            hint = " Build it there (harvester-on-aws `make ami`) or pin an AMI with @ami-…." if private else ""
            found.append(
                Finding("error", f"image {image} ({arch}) for {users}: SSM parameter {parameter} does not exist in {env.region}.{hint}")
            )
        elif private and values[parameter] not in visible:
            found.append(
                Finding(
                    "error",
                    f"image {image} ({arch}) for {users}: {parameter} points at {values[parameter]}, which this account cannot see in {env.region}",
                )
            )
        else:
            name = visible.get(values[parameter], {}).get("Name")
            found.append(Finding("ok", f"image {image} ({arch}): {values[parameter]}{f' ({name})' if name else ''}"))
    return found


def _chosen(env: Environment, only: set[str] | None):
    """The enabled components, or just those in only (the ones up is about to run)."""
    return {n: c for n, c in env.enabled().items() if only is None or n in only}


SHOWN = 8  # refused actions listed per component before "and N more"


def _ttl_record(env: Environment) -> dict | None:
    """The TTL record in the state backend, or this machine's copy of it when
    the backend cannot be read: what decides the TTL's permissions."""
    if env.backend != "s3":
        return None
    try:
        return backend.Backend(env).store().load_ttl()
    except Exception:  # noqa: BLE001 - the copy is the best left; the check itself reports AWS trouble
        return backend.cached_ttl(env.paths.ttl)


def permissions(env: Environment, caller_arn: str, only: set[str] | None = None, principal: str | None = None) -> list[Finding]:
    """Whether the caller (or principal, an IAM user or role ARN) may run the AWS
    actions the chosen components and the tool need, by the IAM policy simulator."""
    try:
        principal = principal or aws.policy_principal(env, caller_arn)
    except DemoError as exc:
        return [Finding("warn", f"IAM permissions not checked: {exc}")]
    except (ClientError, BotoCoreError) as exc:
        return [Finding("warn", f"IAM permissions not checked: could not read the caller's role ({exc})")]
    if principal is None:
        return [Finding("ok", "IAM: the root user may run every action")]
    label = principal.rsplit("/", 1)[-1]

    record = _ttl_record(env)
    needs = permissions_mod.needed(
        env,
        set(_chosen(env, only)),
        account=caller_arn.split(":")[4],
        ttl=permissions_mod.ttl_in_aws(env, record),
        webhook=permissions_mod.webhook_in_aws(env, record),
    )

    refused: dict[str, str] = {}
    try:
        for actions, resource in needs.groups():
            refused.update(aws.simulate(env, principal, actions, [resource] if resource else None))
    except (ClientError, BotoCoreError) as exc:
        reason = (
            "it may not call iam:SimulatePrincipalPolicy"
            if isinstance(exc, ClientError) and aws.error_code(exc) == "AccessDenied"
            else str(exc)
        )
        return [Finding("warn", f"IAM permissions not checked for {label}: {reason}")]

    if not refused:
        return [Finding("ok", f"IAM: {label} may run the {len(needs.owners)} AWS actions this environment needs")]
    found = []
    by_owner: dict[str, dict[str, list[str]]] = {}  # owner -> reason -> actions
    for action in sorted(refused):
        for owner in needs.owners[action]:
            by_owner.setdefault(owner, {}).setdefault(refused[action], []).append(action)
    for owner in sorted(by_owner, key=lambda o: (o.startswith("the "), o)):
        parts = []
        for why, actions in sorted(by_owner[owner].items()):
            more = f" and {len(actions) - SHOWN} more" if len(actions) > SHOWN else ""
            parts.append(f"{why}: {', '.join(actions[:SHOWN])}{more}")
        total = sum(len(a) for a in by_owner[owner].values())
        found.append(Finding("error", f"IAM: {label} lacks {total} of the actions {owner} needs. {'; '.join(parts)}"))
    if any(why == "not granted" for why in refused.values()):
        found.append(
            Finding(
                "warn",
                "IAM: the check asks about any resource, except IAM roles (<env>-*) and the state bucket; a policy "
                "that grants an action only on particular resources shows as not granted. If so, start with --skip-checks",
            )
        )
    return found


def remote(env: Environment, only: set[str] | None = None, principal: str | None = None) -> list[Finding]:
    """AWS checks. With only, quotas, images and permissions cover just those
    components. principal checks another IAM user's or role's permissions."""
    found: list[Finding] = []
    try:
        who = aws.identity(env)
    except DemoError as exc:
        return [Finding("error", str(exc))]
    found.append(Finding("ok", f"AWS account {who['Account']} as {who['Arn'].rsplit('/', 1)[-1]}"))
    found.extend(permissions(env, who["Arn"], only, principal))

    try:
        if aws.keypair_exists(env):
            found.append(Finding("ok", f"key pair {env.aws['keypair']} exists in {env.region}"))
        else:
            found.append(Finding("error", f"aws.keypair: {env.aws['keypair']} does not exist in {env.region}"))
    except (ClientError, BotoCoreError) as exc:
        found.append(Finding("warn", f"could not check the key pair: {exc}"))

    needed: dict[str, int] = {}
    for config in _chosen(env, only).values():
        for key, count in config.definition.quotas.items():
            needed[key] = needed.get(key, 0) + count
    if needed:
        try:
            usage = aws.quota_usage(env)
            for key, count in needed.items():
                if key not in usage:
                    continue
                limit, others, ours = usage[key]
                label = aws.QUOTA_CODES[key][2]
                free = limit - others
                if count > free:
                    found.append(
                        Finding("error", f"{label}: this environment needs {count}, but only {free} of {limit} are free in {env.region}")
                    )
                else:
                    found.append(Finding("ok", f"{label}: needs {count}, {free} of {limit} free"))
        except (ClientError, BotoCoreError) as exc:
            found.append(Finding("warn", f"could not check quotas: {exc}"))

    amis = pinned_amis(env, only)
    if amis:
        try:
            visible = aws.describe_amis(env, amis)
            for ami in amis:
                if ami in visible:
                    found.append(Finding("ok", f"pinned {ami} ({visible[ami].get('Name', '')})"))
                else:
                    found.append(Finding("error", f"pinned {ami} does not exist in {env.region}, or is not shared with this account"))
        except (ClientError, BotoCoreError) as exc:
            found.append(Finding("warn", f"could not check pinned AMIs: {exc}"))

    try:
        found.extend(_image_findings(env, only))
    except (ClientError, BotoCoreError) as exc:
        found.append(Finding("warn", f"could not check images: {exc}"))

    if env.backend == "s3":
        bucket = env.state["config"]["bucket"]
        try:
            aws.session(env).client("s3").head_bucket(Bucket=bucket)
            found.append(Finding("ok", f"state bucket {bucket}"))
        except ClientError as exc:
            if aws.error_code(exc) in ("404", "NoSuchBucket", "NotFound"):
                found.append(Finding("ok", f"state bucket {bucket} will be created on first 'suse-demo up'"))
            else:
                found.append(Finding("error", f"state bucket {bucket} is not accessible ({aws.error_code(exc)})"))
    return found
