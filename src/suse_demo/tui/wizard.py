"""The wizard: makes a new environment file or edits one, a step at a time.

Every component page is built from that component's inputs (forms.py), so a
new component appears here with no code written for it. Secrets go in the
file as references (env:NAME, op://..., file:path), never values; a value
typed here is kept in a file of its own, and the reference names it. An edit
changes only the lines it must (envfile.py); the review shows the diff, and
the file is validated before it is written.
"""

from __future__ import annotations

import copy
import difflib
import inspect
import os
import re
from contextlib import contextmanager
from pathlib import Path

import yaml
from rich.markup import escape
from rich.syntax import Syntax
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.suggester import SuggestFromList
from textual.widgets import Button, ContentSwitcher, Header, Input, Label, OptionList, Select, SelectionList, Static
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from .. import checks, forms, lookups, paths, schema, sources
from .. import secrets as secrets_mod
from ..envfile import EnvFile
from ..errors import DemoError, ValidationError
from ..model import Component, load_catalog, load_component, load_environment, ttl_setting
from ..operations import ICONS
from . import bridge
from .fields import Form, KeyValues

HEADER = "An environment: everything one deployment needs, in one file.\nWritten by 'suse-demo new'; edit it here or with 'suse-demo edit'.\n\n  suse-demo validate -e {name}\n  suse-demo up -e {name}"
STEP_TITLES = {"basics": "Basics", "network": "Network and state", "components": "Components", "secrets": "Secrets", "review": "Review"}


def is_value(text: str) -> bool:
    """Whether a secret's text is the value itself rather than a reference:
    it does not start with env:, op: or file:, nor could it still become one
    as it is typed."""
    if re.match(r"^(env|op|file):", text):
        return False
    return not any(prefix.startswith(text) for prefix in ("env:", "op://", "file:"))


def bundled_components(broken: dict[str, str] | None = None) -> dict[str, Component]:
    """The bundled components that load; those that do not go in broken, with why."""
    found = {}
    for file in sorted(paths.components_dir().glob("*/component.yaml")):
        try:
            found[file.parent.name] = load_component(file.parent.name)
        except DemoError as exc:
            if broken is not None:
                problems = exc.problems if isinstance(exc, ValidationError) else [str(exc)]
                broken[file.parent.name] = "; ".join(problems)
    return found


def with_dependencies(chosen: set[str], definitions: dict[str, Component]) -> set[str]:
    wanted = set(chosen)
    queue = list(chosen)
    while queue:
        name = queue.pop()
        for dep in definitions[name].depends_on if name in definitions else []:
            if dep not in wanted:
                wanted.add(dep)
                queue.append(dep)
    return wanted


def in_dependency_order(names: list[str], definitions: dict[str, Component]) -> list[str]:
    """names with each one's dependencies before it, otherwise as given. A
    component whose inputs suggest_from another comes after that one too, so
    its page offers what the other's page set."""
    ordered: list[str] = []
    visiting: set[str] = set()

    def visit(name: str) -> None:
        if name in ordered or name not in names or name in visiting:
            return
        visiting.add(name)
        definition = definitions.get(name)
        for dep in [*definition.depends_on, *sorted(forms.suggest_sources(definition.inputs))] if definition else []:
            visit(dep)
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


def fetch_external(source: str, sha256: str | None, base_dir: Path) -> Component:
    """The component a source holds, fetched into the cache as up would fetch
    it; its name is the one in its component.yaml. Nothing is recorded: the
    environment's lock is written when it is next loaded."""
    spec = sources.parse("new", source, sha256, base_dir)
    if not spec.external:
        raise DemoError("expected path:<folder>, git::<url>, file:<archive> or https://<archive>")
    resolved = sources.resolve("new", spec, sources.Lock(Path(os.devnull)), "use", [], base_dir)
    raw = yaml.safe_load((resolved.folder / "component.yaml").read_text()) or {}
    name = raw.get("name") if isinstance(raw, dict) else None
    if not isinstance(name, str) or not name:
        raise DemoError(f"{resolved.describe()}: its component.yaml has no name")
    return load_component(name, resolved.folder)


def _hint(found: list[str] | None, what: str) -> str:
    if found is None:
        return f"[dim]{what}: AWS did not answer, so type it.[/dim]"
    if not found:
        return f"[dim]{what}: none found.[/dim]"
    shown = ", ".join(found[:8]) + (f" and {len(found) - 8} more" if len(found) > 8 else "")
    return f"[dim]{what}: {escape(shown)} (type to complete)[/dim]"


class Wizard(Screen[Path | None]):
    BINDINGS = [Binding("ctrl+n", "next", "Next"), Binding("ctrl+b", "back", "Back"), Binding("escape", "cancel", "Cancel")]

    def __init__(self, envs: Path, path: str | None = None, new_name: str | None = None):
        super().__init__()
        self.envs = envs
        self.path = Path(path) if path else None
        self.file = EnvFile.load(self.path) if self.path else None
        self.raw: dict = copy.deepcopy(self.file.data) if self.file else self._skeleton(new_name)
        self.catalog = load_catalog()
        self.broken: dict[str, str] = {}  # bundled components that do not load, and why
        self.definitions: dict[str, Component] = bundled_components(self.broken)
        self.external_notes: dict[str, str] = {}
        if self.path:
            self._load_externals()
        self.chosen: list[str] = []
        self.forms: dict[str, list[forms.Field]] = {}
        self.steps: list[str] = ["basics", "network", "components", "secrets", "review"]
        self.backend_shown = (self.raw.get("state") or {}).get("backend", "s3")  # so a change of it can reset the TTL teardown
        self.step = 0
        self.preview = ""
        self.order: list[str] = []  # components in the order the list shows them
        self.key_paths: dict[str, str | None] = {}
        self.needed_secrets: list[str] = []
        self.values: dict[str, str] = {}  # secret values typed in, kept in files on Write; never in self.raw
        self.moving = False
        self.passed: set[str] = set()  # steps whose Next went through, ticked in the sidebar

    @staticmethod
    def _skeleton(name: str | None) -> dict:
        return {
            "name": name or "",
            "aws": {"region": "us-east-2", "keypair": "", "private_key": ""},
            "state": {"backend": "s3", "config": {"bucket": ""}},
            "network": {"domain": "", "admin_cidrs": []},
            "components": {"networking": {}},
        }

    def _load_externals(self) -> None:
        """Definitions of the file's external components, from what is already fetched."""
        for name, entry in (self.raw.get("components") or {}).items():
            if (entry or {}).get("source"):
                self.definitions.pop(name, None)
        try:
            env = load_environment(self.path, check=False)
        except Exception as exc:  # noqa: BLE001 - external components then keep their entries as written
            for name, entry in (self.raw.get("components") or {}).items():
                if (entry or {}).get("source"):
                    self.external_notes[name] = f"Not loaded ({exc}); its entry is kept as written."
            return
        for name, config in env.components.items():
            if config.source.spec.external:
                self.definitions[name] = config.definition

    # --- Layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        aws = self.raw.get("aws") or {}
        network = self.raw.get("network") or {}
        state = self.raw.get("state") or {}
        ttl = self.raw.get("ttl")
        ttl_entry = {} if ttl is None else {"after": ttl} if isinstance(ttl, str) else dict(ttl)
        yield Header()
        with Horizontal(id="wizard-body"):
            yield OptionList(id="step-nav", compact=True)
            with Vertical(id="wizard-main"):
                yield Static("", id="step-title")
                with ContentSwitcher(initial="step-basics", id="steps"):
                    with VerticalScroll(id="step-basics"):
                        with Vertical(classes="field"):
                            yield Label("[b]Name[/b] [red]*[/red]  [dim]lowercase, 11 characters at most; it prefixes AWS names[/dim]")
                            yield Input(self.raw.get("name", ""), id="name", disabled=self.path is not None, compact=True)
                        with Vertical(classes="field"):
                            yield Label("[b]AWS profile[/b]  [dim]blank for your default credentials[/dim]")
                            yield Input(aws.get("profile", ""), id="profile", placeholder="(default)", compact=True)
                            yield Static("", id="profile-hint", classes="hint")
                        with Vertical(classes="field"):
                            yield Label("[b]Region[/b] [red]*[/red]")
                            yield Input(aws.get("region", ""), id="region", compact=True)
                            yield Static("", id="region-hint", classes="hint")
                        with Vertical(classes="field"):
                            yield Label("[b]Key pair[/b] [red]*[/red]  [dim]an EC2 key pair in that region[/dim]")
                            yield Input(aws.get("keypair", ""), id="keypair", compact=True)
                            yield Static("", id="keypair-hint", classes="hint")
                        with Vertical(classes="field"):
                            yield Label("[b]Private key[/b] [red]*[/red]  [dim]that key pair's private key, mode 0600[/dim]")
                            yield Input(aws.get("private_key", ""), id="private_key", placeholder="~/.ssh/<key pair>.pem", compact=True)
                        with Vertical(classes="field"):
                            yield Label("[b]Tags[/b]  [dim]added to every AWS resource[/dim]")
                            yield KeyValues(self.raw.get("tags"), what="tag", id="tags")
                        yield Label("", id="basics-error", classes="error")
                    with VerticalScroll(id="step-network"):
                        with Vertical(classes="field"):
                            yield Label("[b]Private DNS domain[/b] [red]*[/red]  [dim]a private Route 53 zone, such as demo.internal[/dim]")
                            yield Input(network.get("domain", ""), id="domain", compact=True)
                        with Vertical(classes="field"):
                            yield Label(
                                "[b]Admin addresses[/b] [red]*[/red]  [dim]CIDRs that may SSH in and reach the UIs, comma-separated[/dim]"
                            )
                            with Horizontal(classes="row"):
                                yield Input(", ".join(network.get("admin_cidrs") or []), id="admin_cidrs", compact=True)
                                yield Button("Add my address", id="my-ip", compact=True)
                        with Vertical(classes="field"):
                            yield Label("[b]State[/b]  [dim]s3 to share it between machines; local for a quick try on one[/dim]")
                            yield Select(
                                [("s3", "s3"), ("local", "local")],
                                value=state.get("backend", "s3"),
                                allow_blank=False,
                                id="backend",
                                compact=True,
                            )
                        with Vertical(classes="field", id="bucket-field"):
                            yield Label("[b]State bucket[/b]  [dim]created, versioned and private, on first up[/dim]")
                            yield Input((state.get("config") or {}).get("bucket", ""), id="bucket", compact=True)
                            yield Static("", id="bucket-hint", classes="hint")
                        with Vertical(classes="field"):
                            yield Label("[b]Lifetime (TTL)[/b]  [dim]blank for no limit[/dim]")
                            yield Static(
                                "How long it runs after up before it is destroyed: 30m, 8h, 2d or 1d12h. "
                                "'suse-demo ttl extend' gives it longer.",
                                classes="description",
                            )
                            yield Input(str(ttl_entry.get("after", "")), id="ttl", placeholder="no limit", compact=True)
                        with Vertical(classes="field", id="ttl-teardown-field"):
                            yield Label("[b]TTL teardown[/b]  [dim]who destroys it at expiry[/dim]")
                            yield Static(
                                "aws: a build in your account runs down by itself, with nobody at a laptop; it needs s3 state. "
                                "local: 'suse-demo ttl down' does it, run by you or a scheduler of your own.",
                                classes="description",
                            )
                            yield Select(
                                [("aws", "aws"), ("local", "local")],
                                value=ttl_entry.get("teardown") or self._default_teardown(state.get("backend", "s3")),
                                allow_blank=False,
                                id="ttl-teardown",
                                compact=True,
                            )
                        yield Label("", id="network-error", classes="error")
                    with VerticalScroll(id="step-components"):
                        yield Static("Tick what to deploy. What a component needs is ticked with it.", classes="description")
                        yield SelectionList(id="component-list", compact=True)
                        yield Label("", id="components-error", classes="error")
                        with Vertical(classes="field", id="external-field"):
                            yield Label(
                                "[b]Add an external component[/b]  [dim]by its source; its name comes from its component.yaml[/dim]"
                            )
                            with Horizontal(classes="row"):
                                yield Input(
                                    id="ext-source", placeholder="path:../folder, git::https://…//sub?ref=v1, or an archive", compact=True
                                )
                                yield Button("Add", id="ext-add", compact=True)
                            yield Input(
                                id="ext-sha256", placeholder="the archive's sha256 ('suse-demo component pack' prints it)", compact=True
                            )
                            yield Static("", id="ext-status", classes="hint")
                    with VerticalScroll(id="step-secrets"):
                        yield Static(
                            "Where each secret is read from when it is needed: env:NAME, op://vault/item/field, or file:path (mode 0600). Or paste the value itself: it is hidden, kept in a file of its own (mode 0600) when you Write, and the environment file names only that file.",
                            classes="description",
                        )
                        yield Vertical(id="secret-fields")
                        yield Label("", id="secrets-error", classes="error")
                    with VerticalScroll(id="step-review"):
                        yield Static("", id="review-check")
                        with Horizontal(classes="bar", id="review-actions"):
                            yield Button(
                                "Check with AWS",
                                id="check-aws",
                                compact=True,
                                tooltip="What 'suse-demo validate' checks: credentials, permissions, key pair, quotas, images. Reads only.",
                            )
                        yield Static("", id="review-aws")
                        yield Static("", id="review-text")
        with Horizontal(id="wizard-buttons", classes="bar"):
            yield Button("Keys", id="keys", compact=True, tooltip="Keyboard shortcuts (?)")
            yield Static(classes="spacer")
            yield Button("Back", id="back", compact=True)
            yield Button("Next", id="next", variant="primary", compact=True)
            yield Button("Write", id="write", variant="success", disabled=True, compact=True)
            yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        self.title = "suse-demo · " + (f"edit {self.path.name}" if self.path else "new environment")
        components = self.raw.get("components") or {}
        options = []
        self.order = list(dict.fromkeys([*components, *self.definitions, *sorted(self.broken)]))
        for name in self.order:
            entry = components.get(name) or {}
            ticked = name in components and entry.get("enabled", True) is not False
            options.append(Selection(self._option_prompt(name), name, ticked, id=name))
        if self.broken:
            self.notify(f"Not loading: {', '.join(sorted(self.broken))}. The components step says why.", severity="warning", timeout=10)
        self.query_one("#component-list", SelectionList).add_options(options)
        self.query_one("#ext-sha256").display = False
        self._show_step()
        self.lookup_profiles()
        self.lookup_region_things(self.query_one("#profile", Input).value or None, self.query_one("#region", Input).value)
        self._bucket_visible()
        self._ttl_visible()

    def _option_prompt(self, name: str) -> str:
        entry = (self.raw.get("components") or {}).get(name) or {}
        definition = self.definitions.get(name)
        source = f" ({entry['source']})" if entry.get("source") else ""
        if definition is None and name in self.broken and not entry.get("source"):
            # Shown, not hidden: without its definition it gets no page, and its entry stays as written.
            note = f"[red]does not load, so it has no page: {escape(self.broken[name])}[/red]"
        else:
            note = f"[dim]{escape(definition.description if definition else self.external_notes.get(name, 'external component'))}[/dim]"
        return f"[b]{escape(name)}[/b]{escape(source)} {note}"

    # --- External components --------------------------------------------------------

    def action_add_external(self) -> None:
        source = self.query_one("#ext-source", Input).value.strip()
        sha256 = self.query_one("#ext-sha256", Input).value.strip() or None
        if not source:
            self.query_one("#ext-status", Static).update("[red]Give a source first.[/red]")
            return
        self.query_one("#ext-add", Button).disabled = True
        self.query_one("#ext-status", Static).update(f"Fetching {escape(source)}…")
        self.add_external(source, sha256)

    @work(thread=True, exclusive=True, group="external")
    def add_external(self, source: str, sha256: str | None) -> None:
        base_dir = (self.path.parent if self.path else self.envs).resolve()
        try:
            definition = fetch_external(source, sha256, base_dir)
        except DemoError as exc:
            message = "; ".join(exc.problems) if isinstance(exc, ValidationError) else str(exc)
            bridge.deliver(self, self._external_done, None, source, sha256, re.sub(r"components\.new(\.source)?:\s*", "", message))
            return
        except Exception as exc:  # noqa: BLE001 - a fetch that breaks is said, not raised
            bridge.deliver(self, self._external_done, None, source, sha256, f"{type(exc).__name__}: {exc}")
            return
        bridge.deliver(self, self._external_done, definition, source, sha256, "")

    def _external_done(self, definition: Component | None, source: str, sha256: str | None, problem: str) -> None:
        self.query_one("#ext-add", Button).disabled = False
        status = self.query_one("#ext-status", Static)
        if definition is None:
            status.update(f"[red]{escape(problem)}[/red]")
            return
        name = definition.name
        components = self.raw.get("components") or {}
        entry = {k: v for k, v in (components.get(name) or {}).items() if k != "sha256"}
        entry["source"] = source
        if sha256:
            entry["sha256"] = sha256
        self.raw["components"] = {**components, name: entry}
        self.definitions[name] = definition
        self.broken.pop(name, None)
        selection = self.query_one("#component-list", SelectionList)
        if name in self.order:
            selection.replace_option_prompt(name, self._option_prompt(name))
        else:
            self.order.append(name)
            selection.add_option(Selection(self._option_prompt(name), name, False, id=name))
        selection.select(name)  # and, through the change it makes, what it needs
        self.query_one("#ext-source", Input).value = ""
        self.query_one("#ext-sha256", Input).value = ""
        trust = f"'suse-demo trust -e {self.raw.get('name') or 'NAME'}'"
        status.update(
            f"[green]Added {escape(name)} {escape(definition.version)}.[/green] [dim]It runs only once trusted: Up shows its code to review, or run {escape(trust)}.[/dim]"
        )

    # --- Lookups ----------------------------------------------------------------------

    @work(thread=True, group="lookup")
    def lookup_profiles(self) -> None:
        found = lookups.profiles()
        bridge.deliver(self, self._suggest, "profile", found, "profiles")

    @work(thread=True, exclusive=True, group="lookup-region")
    def lookup_region_things(self, profile: str | None, region: str) -> None:
        found = lookups.regions(profile)
        bridge.deliver(self, self._suggest, "region", found, "regions")
        pairs = lookups.key_pairs(profile, region) if region else None
        self.key_paths = {name: path for name, path in pairs or []}
        bridge.deliver(self, self._suggest, "keypair", [n for n, _ in pairs] if pairs is not None else None, f"key pairs in {region}")
        buckets = lookups.state_buckets(profile)
        bridge.deliver(self, self._suggest, "bucket", buckets, "state buckets")

    def _suggest(self, field: str, found: list[str] | None, what: str) -> None:
        self.query_one(f"#{field}", Input).suggester = SuggestFromList(found or [], case_sensitive=False)
        self.query_one(f"#{field}-hint", Static).update(_hint(found, what))

    @work(thread=True, group="lookup")
    def lookup_ip(self) -> None:
        address = lookups.public_ip()
        bridge.deliver(self, self._add_ip, address)

    def _add_ip(self, address: str | None) -> None:
        if not address:
            self.notify("Could not find this machine's public address; type it.", severity="warning")
            return
        box = self.query_one("#admin_cidrs", Input)
        cidrs = [c.strip() for c in box.value.split(",") if c.strip()]
        if f"{address}/32" not in cidrs:
            cidrs.append(f"{address}/32")
        box.value = ", ".join(cidrs)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("ext-source", "ext-sha256"):
            self.action_add_external()
        elif event.input.id in ("profile", "region"):
            self.lookup_region_things(self.query_one("#profile", Input).value or None, self.query_one("#region", Input).value)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "backend":
            self._bucket_visible()
            if event.value != self.backend_shown:  # a change, not the select settling on the file's own
                self.backend_shown = event.value
                # Teardown follows the backend: a build in AWS cannot read state kept here.
                self.query_one("#ttl-teardown", Select).value = self._default_teardown(str(event.value))

    def _bucket_visible(self) -> None:
        shown = self.query_one("#backend", Select).value == "s3"
        self.query_one("#bucket-field").display = shown

    def _ttl_visible(self) -> None:
        self.query_one("#ttl-teardown-field").display = bool(self.query_one("#ttl", Input).value.strip())

    @staticmethod
    def _default_teardown(backend: str) -> str:
        return "aws" if backend == "s3" else "local"

    def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        selection = event.selection_list
        if selection.id != "component-list":  # a pick list on a component page
            return
        chosen = set(selection.selected)
        wanted = with_dependencies(chosen, self.definitions)
        added = sorted(wanted - chosen)
        for name in added:
            selection.select(name)
        if added:
            self.notify(f"Also ticked what they need: {', '.join(added)}")
        self._show_step()  # the sidebar and the step count follow what is ticked

    # --- Steps --------------------------------------------------------------------

    def _show_step(self) -> None:
        current = self.steps[self.step]
        title = STEP_TITLES.get(current) or f"Component: {current.removeprefix('c-')}"
        known = self._nav_steps()
        self.query_one("#step-title", Static).update(f"[b]{escape(title)}[/b]  [dim]step {known.index(current) + 1} of {len(known)}[/dim]")
        self._show_nav(known)
        self.query_one("#steps", ContentSwitcher).current = f"step-{current}"
        self.query_one("#back", Button).disabled = self.step == 0
        self.query_one("#next", Button).display = current != "review"
        self.query_one("#write", Button).disabled = current != "review"

    def _nav_steps(self) -> list[str]:
        """Every step, as far as it is known. Until the components step is
        passed, its pages are the ones what is ticked now would give."""
        if self.step > self.steps.index("components"):
            return self.steps
        ticked = set(self.query_one("#component-list", SelectionList).selected)
        pages = []
        for name in in_dependency_order([n for n in self.order if n in ticked], self.definitions):
            definition = self.definitions.get(name)
            if definition and forms.visible(forms.fields_for(definition.inputs, self.catalog), ticked):
                pages.append(f"c-{name}")
        return ["basics", "network", "components", *pages, "secrets", "review"]

    def _show_nav(self, known: list[str] | None = None) -> None:
        nav = self.query_one("#step-nav", OptionList)
        current = self.steps[self.step]
        options = []
        for step in known or self._nav_steps():
            title = STEP_TITLES.get(step) or step.removeprefix("c-")
            indent = "  " if step.startswith("c-") else ""
            if step == current:
                prompt = f"{indent}[b]▸ {escape(title)}[/b]"
            elif step in self.passed:
                prompt = f"{indent}[green]✓[/green] {escape(title)}"
            else:
                prompt = f"{indent}[dim]·[/dim] {escape(title)}"
            options.append(Option(prompt, id=step))
        nav.set_options(options)
        nav.highlighted = next((i for i, o in enumerate(options) if o.id == current), None)

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "step-nav" and event.option.id:
            event.stop()
            await self.go_to(event.option.id)

    async def go_to(self, step: str) -> None:
        """Back to any step; forward through Next, so each step in between is
        checked (and the pages after the components step built) on the way. It
        stops at the first step with a problem."""
        if step in self.steps and self.steps.index(step) <= self.step:
            self.step = self.steps.index(step)
            self._show_step()
            return
        while self.steps[self.step] != step and self.steps[self.step] != "review":
            before = self.step
            await self.action_next()
            if self.step == before:
                break

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "next": self.action_next,
            "back": self.action_back,
            "cancel": self.action_cancel,
            "write": self.action_write,
            "my-ip": self.lookup_ip,
            "check-aws": self.action_check_aws,
            "ext-add": self.action_add_external,
            "keys": self.app.action_keys,
        }
        if event.button.id in handlers:
            event.stop()
            result = handlers[event.button.id]()
            if inspect.isawaitable(result):
                await result

    def action_back(self) -> None:
        if self.step > 0:
            self.step -= 1
            self._show_step()

    async def action_next(self) -> None:
        current = self.steps[self.step]
        if current == "review" or self.moving:
            return
        collect = getattr(self, f"_collect_{current}", None) or (lambda: self._collect_component(current.removeprefix("c-")))
        if not collect():
            return
        self.passed.add(current)
        self.moving = True  # building a step awaits; a second Next meanwhile is dropped
        try:
            if current == "components" or current.startswith("c-"):
                await self._build_component_steps()  # a later page may offer what this one set
            if self.steps[self.step + 1] == "secrets":
                await self._build_secrets()
            if self.steps[self.step + 1] == "review":
                self._build_review()
            self.step += 1
            self._show_step()
        finally:
            self.moving = False

    def action_cancel(self) -> None:
        self.dismiss(None)

    # --- Collecting each step ----------------------------------------------------------

    def _collect_basics(self) -> bool:
        value = lambda wid: self.query_one(f"#{wid}", Input).value.strip()  # noqa: E731
        problems = []
        name = value("name")
        if not re.match(schema.ENV_NAME_PATTERN, name):
            problems.append("name: lowercase letters, digits and hyphens, starting with a letter, 11 characters at most")
        elif not self.path and (self.envs / f"{name}.yaml").exists():
            problems.append(f"name: {self.envs / (name + '.yaml')} already exists; edit it instead")
        for wid, label in (("region", "region"), ("keypair", "key pair"), ("private_key", "private key")):
            if not value(wid):
                problems.append(f"{label}: needed")
        box = self.query_one("#tags", KeyValues)
        problems += [f"tags: {p}" for p in box.problems()]
        tags = box.value
        self.query_one("#basics-error", Label).update(escape("\n".join(problems)))
        if problems:
            return False
        self.raw["name"] = name
        aws = dict(self.raw.get("aws") or {})  # keys the page does not show are kept
        aws.update({"region": value("region"), "keypair": value("keypair"), "private_key": value("private_key")})
        if value("profile"):
            aws["profile"] = value("profile")
        else:
            aws.pop("profile", None)
        self.raw["aws"] = aws
        if tags:
            self.raw["tags"] = tags
        else:
            self.raw.pop("tags", None)
        return True

    def _collect_network(self) -> bool:
        problems = []
        domain = self.query_one("#domain", Input).value.strip()
        cidrs = [c.strip() for c in self.query_one("#admin_cidrs", Input).value.split(",") if c.strip()]
        if not domain:
            problems.append("domain: needed")
        if not cidrs:
            problems.append("admin addresses: at least one, such as 203.0.113.4/32")
        problems += [f"{c}: not a CIDR such as 203.0.113.4/32" for c in cidrs if not re.match(schema.CIDR_PATTERN, c)]
        backend = self.query_one("#backend", Select).value
        bucket = self.query_one("#bucket", Input).value.strip()
        if backend == "s3" and not bucket:
            problems.append("state bucket: needed for the s3 backend")
        ttl = self._ttl_value(str(backend), problems)
        self.query_one("#network-error", Label).update(escape("\n".join(problems)))
        if problems:
            return False
        network = dict(self.raw.get("network") or {})
        network.update({"domain": domain, "admin_cidrs": cidrs})
        self.raw["network"] = network
        old = self.raw.get("state") or {}
        if backend == "s3":
            config = dict(old.get("config") or {}) if old.get("backend", "s3") == "s3" else {}
            config["bucket"] = bucket
            self.raw["state"] = {**old, "backend": "s3", "config": config}
        else:
            self.raw["state"] = {"backend": "local"}
        if ttl is None:
            self.raw.pop("ttl", None)
        else:
            self.raw["ttl"] = ttl
        return True

    def _ttl_value(self, backend: str, problems: list[str]) -> str | dict | None:
        """The ttl key to write, checked as validate checks it: the short form
        when the teardown is the backend's default, and the file's own form
        when it says the same thing, so an edit leaves it alone."""
        after = self.query_one("#ttl", Input).value.strip()
        if not after:
            return None
        teardown = str(self.query_one("#ttl-teardown", Select).value)
        value: str | dict = after if teardown == self._default_teardown(backend) else {"after": after, "teardown": teardown}
        old = self.raw.get("ttl")
        # What the wizard has no field for (warn, notify) is kept as the file has it.
        kept = {k: v for k, v in old.items() if k not in ("after", "teardown")} if isinstance(old, dict) else {}
        if kept:
            value = {**({"after": value} if isinstance(value, str) else value), **kept}
        found: list[str] = []
        if ttl_setting({"ttl": value, "state": {"backend": backend}}, found) is None:
            problems.extend(found)
            return None
        if old is not None and ttl_setting({"ttl": old, "state": {"backend": backend}}, []) == ttl_setting(
            {"ttl": value, "state": {"backend": backend}}, []
        ):
            return old
        return value

    def _collect_components(self) -> bool:
        chosen = list(self.query_one("#component-list", SelectionList).selected)
        if not chosen:
            self.query_one("#components-error", Label).update("Tick at least one component.")
            return False
        self.query_one("#components-error", Label).update("")
        self.chosen = in_dependency_order([n for n in self.order if n in chosen], self.definitions)
        components = dict(self.raw.get("components") or {})
        for name in list(components):
            if name not in chosen:
                if self.path:  # an edit keeps the settings, switched off
                    components[name] = {**(components[name] or {}), "enabled": False}
                else:
                    del components[name]
        for name in self.chosen:
            entry = dict(components.get(name) or {})
            entry.pop("enabled", None)
            components[name] = entry
        self.raw["components"] = components
        return True

    async def _build_component_steps(self) -> None:
        """A page per chosen component with inputs to ask for. A page already
        built is kept (with what was typed on it) unless what it asks for
        changed: an input marked only_with a component that is now in or out."""
        switcher = self.query_one("#steps", ContentSwitcher)
        wanted: dict[str, list[forms.Field]] = {}
        for name in self.chosen:
            definition = self.definitions.get(name)
            fields = (
                forms.visible(forms.fields_for(definition.inputs, self.catalog, folder=definition.path), self.chosen) if definition else []
            )
            for f in forms.each_field(fields):
                if f.suggest_from:
                    f.offered = self._offered(f.suggest_from)
            if fields:
                wanted[name] = fields
        for pane in list(self.query(".component-step")):
            name = (pane.id or "").removeprefix("step-c-")
            if name not in wanted or self._signature(self.forms.get(name, [])) != self._signature(wanted[name]):
                await pane.remove()  # gone before a new one with its id is mounted
        for name, fields in wanted.items():
            if self.query(f"#step-c-{name}"):
                continue
            self.forms[name] = fields
            entry = (self.raw.get("components") or {}).get(name) or {}
            pane = VerticalScroll(
                Static(escape(self.definitions[name].description), classes="description"),
                Form(fields, forms.values_from_entry(fields, entry), id=f"form-{name}"),
                id=f"step-c-{name}",
                classes="component-step",
            )
            pane.display = False  # the switcher shows it when its step comes
            await switcher.mount(pane, before=self.query_one("#step-secrets"))
        self.steps = ["basics", "network", "components", *(f"c-{n}" for n in wanted), "secrets", "review"]

    @staticmethod
    def _signature(fields: list[forms.Field]) -> tuple:
        """What a page asks and offers: when it changes, the page is built again."""
        return forms.shape(fields), tuple(tuple(f.offered or ()) for f in forms.each_field(fields))

    def _offered(self, refs: list[str]) -> list[str]:
        """The names suggest_from refs come to: each chosen component's input,
        as this wizard holds it, or its default. A map gives its keys, a list
        its items, a string itself."""
        names: list[str] = []
        for ref in refs:
            component, _, path = ref.partition(".")
            definition = self.definitions.get(component)
            if component not in self.chosen or definition is None:
                continue
            value = (self.raw.get("components") or {}).get(component) or {}
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if value is None:
                value = (definition.inputs.get(path) or {}).get("default")
            items = list(value) if isinstance(value, (dict, list)) else [value] if isinstance(value, str) and value else []
            names += [str(i) for i in items if str(i) not in names]
        return names

    def _collect_component(self, name: str) -> bool:
        form = self.query_one(f"#form-{name}", Form)
        fields = self.forms[name]
        written = (self.file.data.get("components") or {}).get(name) if self.file else None
        written = written if isinstance(written, dict) else None
        inputs = forms.entry_from_values(fields, form.value, written=written)
        found = forms.problems(inputs, self.definitions[name].inputs, name, set(self.catalog))
        form.show_problems(found)
        if found:
            return False
        components = self.raw.setdefault("components", {})
        components[name] = forms.merge_entry(components.get(name), inputs, fields)
        return True

    async def _build_secrets(self) -> None:
        box = self.query_one("#secret-fields", Vertical)
        typed = {s: self.query_one(f"#secret-{s}", Input).value.strip() for s in self.needed_secrets if self.query(f"#secret-{s}")}
        await box.remove_children()  # gone before the new ones, which reuse their ids, are mounted
        existing = {**(self.raw.get("secrets") or {}), **{k: v for k, v in typed.items() if v}}
        needed: dict[str, tuple[str, list[str]]] = {}
        for name in self.chosen:
            definition = self.definitions.get(name)
            for secret, spec in (definition.secrets if definition else {}).items():
                description, users = needed.get(secret, ((spec or {}).get("description", ""), []))
                needed[secret] = (description, [*users, name])
        if not needed:
            box.mount(Static("None of the chosen components needs a secret.", classes="description"))
        for secret, (description, users) in needed.items():
            ref = existing.get(secret) or f"env:{secret.upper()}"
            box.mount(
                Vertical(
                    Label(f"[b]{escape(secret)}[/b]  [dim]{escape(description)} (for {escape(', '.join(users))})[/dim]"),
                    Input(ref, id=f"secret-{secret}", classes="secret", password=is_value(ref), compact=True),
                    Static(self._secret_status(secret, ref), id=f"secret-status-{secret}", classes="hint"),
                    classes="field",
                )
            )
        self.needed_secrets = list(needed)

    def _secret_file(self, secret: str) -> str:
        """Where a value typed for secret is kept, as the file: reference names it."""
        return secrets_mod.file_ref(self.raw.get("name") or "env", secret)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "ttl":
            self._ttl_visible()
        elif event.input.id == "ext-source":  # only a remote archive needs its checksum
            self.query_one("#ext-sha256").display = event.value.strip().startswith(("https://", "http://"))
        elif event.input.id == "keypair":
            key = self.query_one("#private_key", Input)
            if not key.value and self.key_paths.get(event.value):
                key.value = self.key_paths[event.value]
        elif (event.input.id or "").startswith("secret-"):
            secret = event.input.id.removeprefix("secret-")
            value = event.value.strip()
            event.input.password = is_value(value)  # a value is hidden as it is typed or pasted
            if self.query(f"#secret-status-{secret}"):
                self.query_one(f"#secret-status-{secret}", Static).update(self._secret_status(secret, value))

    def _secret_status(self, secret: str, ref: str) -> str:
        if not ref:
            return "[red]needed: a reference, or the value itself[/red]"
        if is_value(ref):
            return f"[cyan]the value itself: on Write it is kept in {escape(self._secret_file(secret)[5:])} (mode 0600), and the file names only that path[/cyan]"
        if ref.startswith("env:"):
            return (
                "[green]set in this shell[/green]"
                if os.environ.get(ref[4:])
                else "[yellow]not set in this shell; set it before up[/yellow]"
            )
        if ref.startswith("file:"):
            path = Path(ref[5:]).expanduser()
            if not path.is_file():
                return "[yellow]no such file yet[/yellow]"
            return (
                "[green]file found[/green]"
                if (path.stat().st_mode & 0o077) == 0
                else "[yellow]file found, but its mode lets others read it; chmod 600[/yellow]"
            )
        if ref.startswith("op://"):
            return "[dim]read with the 1Password CLI (op) when needed[/dim]"
        return "[red]use env:NAME, op://vault/item/field or file:path[/red]"

    def _collect_secrets(self) -> bool:
        """Each secret's reference. Text that is not one (no env:, op: or file:
        in front) is the value itself: held here until Write keeps it in a file,
        with the file's reference in the environment file meanwhile."""
        secrets = dict(self.raw.get("secrets") or {})
        bad = []
        self.values = {}
        for secret in self.needed_secrets:
            ref = self.query_one(f"#secret-{secret}", Input).value.strip()
            self.query_one(f"#secret-status-{secret}", Static).update(self._secret_status(secret, ref))
            if ref and is_value(ref):
                self.values[secret] = ref
                ref = self._secret_file(secret)
            elif not re.match(schema.SECRET_REF_PATTERN, ref):
                bad.append(secret)
            secrets[secret] = ref
        self.query_one("#secrets-error", Label).update(escape(f"Not a reference: {', '.join(bad)}") if bad else "")
        if bad:
            return False
        if secrets:
            self.raw["secrets"] = secrets
        return True

    # --- Review and write ------------------------------------------------------------

    def target(self) -> dict:
        """The file's data in the order a person would write it."""
        order = ["name", "aws", "state", "tags", "ttl", "network", "secrets", "components"]
        data = {k: self.raw[k] for k in order if k in self.raw}
        data.update({k: v for k, v in self.raw.items() if k not in data})
        return data

    def _text(self) -> str:
        data = self.target()
        if self.file:
            edited = EnvFile(self.file.text, self.path)
            edited.update(data)
            return edited.text
        comments = {
            ("components", n): self.definitions[n].description
            for n in data.get("components", {})
            if n in self.definitions and self.definitions[n].description
        }
        return EnvFile.new(data, HEADER.format(name=data["name"]), comments).text

    def _build_review(self) -> None:
        try:
            self.preview = self._text()
        except DemoError as exc:
            self.query_one("#review-check", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        if self.file:
            diff = "".join(
                difflib.unified_diff(self.file.text.splitlines(True), self.preview.splitlines(True), str(self.path), str(self.path))
            )
            shown = Syntax(diff or "No changes.", "diff")
        else:
            shown = Syntax(self.preview, "yaml", line_numbers=True)
        self.query_one("#review-text", Static).update(shown)
        self.query_one("#review-check", Static).update("Checking the file…")
        self.query_one("#review-aws", Static).display = False  # an earlier AWS check was of other text
        self.check(self.preview)

    @contextmanager
    def _probe(self, text: str):
        """The text as a file beside where it will go, so relative paths and
        the environment's .build folder resolve as they will; gone afterwards."""
        probe = (self.path.parent if self.path else self.envs) / f".{self.raw['name']}.wizard-check.yaml"
        try:
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text(text)
            yield probe
        finally:
            probe.unlink(missing_ok=True)

    @staticmethod
    def _problems(exc: DemoError) -> str:
        if isinstance(exc, ValidationError):
            return "[red]" + escape("\n".join(f"✖ {p}" for p in exc.problems)) + "[/red]"
        return f"[red]✖ {escape(str(exc))}[/red]"

    @work(thread=True, exclusive=True, group="check")
    def check(self, text: str) -> None:
        try:
            with self._probe(text) as probe:
                load_environment(probe, check=True)
            result = "[green]✔ schema, references and stage graph check out.[/green] [dim]Check with AWS for the rest of what 'suse-demo validate' checks.[/dim]"
        except DemoError as exc:
            result = self._problems(exc)
        bridge.deliver(self, self.query_one("#review-check", Static).update, result)

    def action_check_aws(self) -> None:
        if self.steps[self.step] != "review" or not self.preview:
            return
        self.query_one("#check-aws", Button).disabled = True
        shown = self.query_one("#review-aws", Static)
        shown.update("Checking with AWS…")
        shown.display = True
        self.check_aws(self.preview)

    @work(thread=True, exclusive=True, group="check-aws")
    def check_aws(self, text: str) -> None:
        """suse-demo validate's checks, on the text as it would be written. Pasted
        secrets are not written yet, so those are left out."""
        try:
            with self._probe(text) as probe:
                env = load_environment(probe, check=True, shared=True)
                needed = checks.secrets_needed(env) - set(self.values)
                findings = checks.sources(env, env.name) + checks.local(env, needed) + checks.remote(env)
            lines = [f"{ICONS[f.level]} {escape(f.message)}" for f in findings]
            if self.values:
                lines.append(
                    f"[dim]Pasted secrets ({escape(', '.join(sorted(self.values)))}) are kept when you Write, and checked from then on.[/dim]"
                )
            errors = sum(f.level == "error" for f in findings)
            heading = (
                f"[red]{errors} problem{'s' * (errors != 1)} to fix before up.[/red]"
                if errors
                else "[green]Ready for up, as far as AWS can tell.[/green]"
            )
            result = "\n".join([heading, *lines])
        except DemoError as exc:
            result = self._problems(exc)
        except Exception as exc:  # noqa: BLE001 - a check that breaks is said, not raised
            result = f"[red]✖ the AWS check failed: {escape(type(exc).__name__)}: {escape(str(exc))}[/red]"
        bridge.deliver(self, self._show_aws, result)

    def _show_aws(self, result: str) -> None:
        self.query_one("#review-aws", Static).update(result)
        self.query_one("#check-aws", Button).disabled = False

    def action_write(self) -> None:
        if self.steps[self.step] != "review" or not self.preview:
            return
        destination = self.path or self.envs / f"{self.raw['name']}.yaml"
        if not self.path and destination.exists():
            self.notify(f"{destination} already exists", severity="error")
            return
        try:
            written = EnvFile(self.preview, destination)
            for secret, value in self.values.items():  # first, so the file never names a value that is not there
                secrets_mod.store_in_file(self.raw["name"], secret, value)
            destination.parent.mkdir(parents=True, exist_ok=True)
            written.write(destination, expect=yaml.safe_load(self.preview))
        except OSError as exc:
            self.notify(f"Could not write {exc.filename}: {exc.strerror}", severity="error")
            return
        except DemoError as exc:
            self.notify(str(exc), severity="error")
            return
        self.values = {}
        self.dismiss(destination)
