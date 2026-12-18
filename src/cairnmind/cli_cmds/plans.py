"""CLI commands for tasks, plans, checks, and stage routing."""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer

from cairnmind.cli_cmds import io as _io
from cairnmind.cli_cmds.cli_arguments import (
    GroupArg,
    PlanIdArg,
    ProfileArg,
    ProjectArg,
    StateArg,
    TaskIdArg,
    TitleArg,
)
from cairnmind.cli_cmds.io import initialized


def register(apps: dict[str, typer.Typer]) -> None:
    tasks_app = apps["tasks_app"]
    plans_app = apps["plans_app"]
    checks_app = apps["checks_app"]
    stage_app = apps["stage_app"]

    @tasks_app.command("list")
    def task_list(
        ctx: typer.Context,
        project: ProjectArg,
        worktree: Path | None = None,
        plan: Annotated[
            str | None,
            typer.Option("--plan", help="Filter tasks belonging to a plan ID."),
        ] = None,
        state: Annotated[
            str | None,
            typer.Option(
                "--state",
                help="Filter tasks by state: todo, in_progress, needs_test, needs_review, done, or blocked.",
            ),
        ] = None,
    ):
        if state is not None:
            from cairnmind.store import TASK_STATES
            if state not in TASK_STATES:
                raise typer.BadParameter(
                    f"Invalid --state; choose one of: {', '.join(sorted(TASK_STATES))}.",
                    param_hint="--state",
                )
        from cairnmind.memory.verification import verification_status
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            tasks = [r for r in store.list_records(pid) if r["kind"] == "task"]
            if scope is not None:
                from cairnmind.terminal.inspector import Inspector
                inspector = Inspector(store)
                parsed = inspector._scope(pid, scope)
                tasks = [task for task in tasks if inspector._matches(parsed, task)]
            if plan is not None or state is not None:
                filtered = []
                for task in tasks:
                    raw_meta = task.get("metadata")
                    meta = raw_meta if isinstance(raw_meta, dict) else {}
                    if plan is not None and meta.get("plan_ref") != plan and meta.get("plan_id") != plan:
                        continue
                    if state is not None and meta.get("state", "todo") != state:
                        continue
                    filtered.append(task)
                tasks = filtered
            return pid, [{**task, "verification": verification_status(store, task, scope)} for task in tasks]

        _io.output(store.read_consistently(read, _io.READ_KINDS["task list"]))

    @tasks_app.command("add")
    @initialized
    def task_add(ctx: typer.Context, project: ProjectArg, title: TitleArg, plan: str | None = None, step: int = 1,
                 criterion: Annotated[list[str] | None, typer.Option("--criterion")] = None,
                 depends_on: Annotated[list[str] | None, typer.Option("--depends-on")] = None,
                 requires_test: bool = False, requires_review: bool = False, worktree: Path | None = None):
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        metadata = {"state": "todo", "plan_id": plan, "step_index": step,
                    "acceptance_criteria": criterion or [], "depends_on": depends_on or [],
                    "requires_test": requires_test, "requires_review": requires_review}
        text = json.dumps({"title": title, **metadata}, ensure_ascii=False)
        from cairnmind.memory import confirmation
        # The command line confirms nothing (#214): the task is stored as proposed, and the command says so.
        with _io.actor_write(store, ctx.obj, pid, worktree) as scope:
            from cairnmind.memory.secret_mask import (
                note_metadata,  # indexed with its known secrets replaced (#182)
            )
            src = store.snapshot(pid, f"manual://task/{uuid.uuid4()}", text, "manual",
                                 note_metadata(store.settings, text, {"role": "user"}))
            record: dict[str, Any] = {"kind": "task", "content": title, "status": "proposed", "metadata": metadata}
            if scope is not None:
                record["worktree"] = scope
            result = store.remember(pid, record, [src["id"]])
        typer.echo(confirmation.CLI_TASK_PROPOSED, err=True)
        _io.output(result)

    @tasks_app.command("update")
    @initialized
    def task_update(ctx: typer.Context, project: ProjectArg, task_id: TaskIdArg, state: StateArg,
                    evidence: Path | None = None, test_passed: bool = False,
                    review_passed: bool = False, acceptance_passed: bool = False,
                    version: int | None = None, worktree: Path | None = None,
                    plan_version: int | None = None,
                    check_run: Annotated[list[str] | None, typer.Option("--check-run")] = None):
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        scope = _io.actor_scope(store, pid, worktree)
        task = next((r for r in store.list_records(pid) if r["id"] == task_id and r["kind"] == "task"), None)
        if task is not None and scope is not None:
            from cairnmind.terminal.inspector import Inspector
            inspector = Inspector(store)
            if not inspector._matches(inspector._scope(pid, scope), task):
                task = None
        if task is None:
            raise ValueError("Task does not exist in this project")  # as the store says a missing row (#244)
        sources = task["source_ids"]
        if isinstance(sources, str):
            sources = json.loads(sources)
        metadata: dict[str, Any] = {"state": state}
        if check_run:
            metadata["check_run_ids"] = check_run
        evidence_text = None
        if test_passed or review_passed or acceptance_passed:
            if evidence is None:
                raise typer.BadParameter("Verification requires --evidence FILE with the check result")
            evidence_text = evidence.read_text(encoding="utf-8")
            if not evidence_text.strip():
                _io.refuse("The evidence file must contain a non-empty check result")
        from cairnmind.memory.verification import completion_preflight_for_record
        with _io.actor_write(
            store,
            ctx.obj,
            pid,
            worktree,
            before_tx=lambda pre_scope: completion_preflight_for_record(
                store,
                pid,
                {"id": task_id, "metadata": metadata, "worktree": pre_scope if pre_scope is not None else scope},
                pre_scope if pre_scope is not None else scope,
            ),
        ) as scope:
            if evidence_text is not None and evidence is not None:
                from cairnmind.memory.secret_mask import note_metadata

                try:
                    ev_meta = note_metadata(
                        store.settings,
                        evidence_text,
                        {"path": str(evidence.resolve()), "role": "user", "reported": True},
                    )
                except ValueError as exc:
                    _io.refuse(str(exc), 1)
                src = store.snapshot(pid, f"verification://{uuid.uuid4()}", evidence_text, "verification", ev_meta)
                sources = [*sources, src["id"]]
                for key, passed in (("test", test_passed), ("review", review_passed), ("acceptance", acceptance_passed)):
                    if passed:
                        metadata[f"{key}_passed"] = True
                        metadata[f"{key}_source_ids"] = [src["id"]]
            record = {"id": task_id, "kind": "task", "content": task["content"], "status": task["status"],
                      "metadata": metadata, "worktree": scope,
                      "expected_version": version if version is not None else task["version"]}
            plan_ref = task.get("metadata", {}).get("plan_ref")
            if plan_ref:
                from cairnmind.memory.plans import PlanManager
                current_plan = PlanManager(store).get(pid, plan_ref)["plan"]
                record["expected_plan_version"] = plan_version if plan_version is not None else current_plan["version"]
            result = store.remember(pid, record, sources)
        _io.output(result)

    @plans_app.command("save")
    @initialized
    def plan_save(ctx: typer.Context,
                  project: Annotated[str, typer.Argument(metavar="PROJECT", help="The project's name, id or folder.")],
                  input_json: Annotated[Path, typer.Argument(
                      metavar="INPUT_JSON", help="A JSON file with plan and steps; the format is in docs/WORKFLOW.md.")],
                  idempotency_key: Annotated[str, typer.Option(
                      "--idempotency-key", help="Any text naming this save. The same key with the same file returns "
                                                "the earlier result instead of saving twice; with another file it is "
                                                "refused.")],
                  expected_version: Annotated[int | None, typer.Option(
                      help="The plan version you edited; the save is refused if it changed since.")] = None,
                  task_versions: Annotated[Path | None, typer.Option(
                      help="A JSON file mapping task ids to the versions you saw.")] = None,
                  worktree: Annotated[Path | None, typer.Option(help="The registered worktree the plan is for.")] = None,
                  activate: Annotated[bool, typer.Option(help="Make the saved plan the active one.")] = False):
        """Save a new version of a plan from a JSON file; --activate makes it the active plan."""
        from cairnmind.memory.plans import PlanManager
        document = _io._json_file(input_json)
        if not isinstance(document, dict):
            _io.refuse("The file must contain an object with the fields plan and steps")
        versions = (_io._json_file(task_versions) if task_versions
                    else document.get("task_versions"))
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        from cairnmind.memory.verification import completion_preflight_for_plan
        # A save is never a person's act (#214): the store refuses one that changes or removes a step a person
        # confirmed, with the step named.
        plan_doc = document.get("plan")
        plan_id = plan_doc.get("id") if isinstance(plan_doc, dict) else None
        with _io.actor_write(
            store,
            ctx.obj,
            pid,
            worktree,
            before_tx=lambda pre_scope: completion_preflight_for_plan(
                store,
                pid,
                document.get("steps", []),
                pre_scope if pre_scope is not None else _io.actor_scope(store, pid, worktree),
                plan_id=plan_id,
            ),
        ) as scope:
            result = PlanManager(store).save(pid, document.get("plan", {}), document.get("steps", []),
                idempotency_key, expected_version if expected_version is not None else document.get("expected_version"),
                versions, scope, activate)
        _io.output(result)

    @plans_app.command("list")
    def plan_list(ctx: typer.Context, project: ProjectArg):
        from cairnmind.memory.plans import PlanManager
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            _io.actor_scope(store, pid)
            return pid, PlanManager(store).list(pid)

        _io.output(store.read_consistently(read, _io.READ_KINDS["plan list"]))

    @plans_app.command("show")
    def plan_show(ctx: typer.Context, project: ProjectArg, plan_id: PlanIdArg):
        from cairnmind.memory.plans import PlanManager
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            _io.actor_scope(store, pid)
            return pid, PlanManager(store).get(pid, plan_id)

        _io.output(store.read_consistently(read, _io.READ_KINDS["plan show"]))

    @plans_app.command("next")
    def plan_next(ctx: typer.Context, project: ProjectArg, plan_id: str | None = None, worktree: Path | None = None):
        from cairnmind.memory.plans import PlanManager
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            result = PlanManager(store).next_task(pid, plan_id, scope)
            if result.get("task"):
                from cairnmind.memory.scope import drift_warning
                from cairnmind.memory.verification import verification_status
                result["verification"] = verification_status(store, result["task"], scope)
                warning = drift_warning(result["verification"].get("scope_drift"))
                if warning:
                    result["warnings"] = [warning]
            return pid, result

        _io.output(store.read_consistently(read, _io.READ_KINDS["plan next"]))

    @plans_app.command("activate")
    @initialized
    def plan_activate(ctx: typer.Context, project: ProjectArg, plan_id: PlanIdArg, worktree: Path | None = None):
        from cairnmind.memory.plans import PlanManager
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        with _io.actor_write(store, ctx.obj, pid, worktree) as scope:
            result = PlanManager(store).activate(pid, plan_id, scope)
        _io.output(result)

    @plans_app.command("adopt")
    @initialized
    def plan_adopt(ctx: typer.Context, project: ProjectArg, group: GroupArg,
                   idempotency_key: Annotated[str, typer.Option("--idempotency-key")],
                   title: str | None = None, worktree: Path | None = None, activate: bool = False):
        from cairnmind.memory.plans import PlanManager
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        # Adoption gives each task a plan key: a task a person confirmed is refused here; the person adopts that group
        # in the workspace (#214, #305).
        with _io.actor_write(store, ctx.obj, pid, worktree) as scope:
            result = PlanManager(store).adopt_legacy(pid, group, plan={"title": title} if title else None,
                idempotency_key=idempotency_key, worktree=scope, activate=activate)
        _io.output(result)

    @plans_app.command("contract")
    def plan_contract(ctx: typer.Context, project: ProjectArg,
                      plan_id: Annotated[str | None, typer.Option("--plan-id", help="The plan; the active one if omitted.")] = None,
                      worktree: Path | None = None,
                      write: Annotated[str | None, typer.Option(
                          "--write", metavar="CODE",
                          help="Add the proposed check profiles; CODE is printed with the diff they were shown in.")] = None,
                      as_json: Annotated[bool, typer.Option("--json", help="Print the contract as JSON.")] = False):
        """Show each acceptance criterion of a plan with the check that proves it. Runs no command."""
        from cairnmind.memory.contract import build_contract, write_contract
        if write:
            if _io.session_value("SESSION_ID"):
                raise typer.BadParameter("A model session cannot write checks.toml; a person runs this command.")
            # Writing the profile file prepares the store as every writing command does.
            ctx.obj = _io.initialize_settings(ctx)
        store = _io.store_for(ctx.obj) if write else _io.store_for_read(ctx.obj)

        def run_contract():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            return pid, (write_contract(store, pid, write, plan_id, scope) if write
                         else build_contract(store, pid, plan_id, scope))

        # Repeated only for a read-only store, never for --write: Store(path) runs it once.
        result = store.read_consistently(run_contract, _io.READ_KINDS["plan contract"])
        if as_json:
            _io.output(result)
        else:
            typer.echo(result["text"])

    @checks_app.command("init")
    def check_init(
        ctx: typer.Context,
        project: Annotated[
            str | None,
            typer.Argument(
                metavar="[PROJECT]",
                help="Registered project name or ID; defaults to the current directory.",
            ),
        ] = None,
        write: Annotated[
            bool, typer.Option("--write", help="Write .cairnmind/checks.toml (dry-run by default).")
        ] = False,
        force: Annotated[
            bool, typer.Option("--force", help="Overwrite an existing .cairnmind/checks.toml.")
        ] = False,
        worktree: Annotated[
            Path | None,
            typer.Option("--worktree", help="Target directory, or registered worktree when PROJECT is given."),
        ] = None,
        as_json: Annotated[bool, typer.Option("--json", help="Print the check init result as JSON.")] = False,
    ):
        """Detect portable check profiles and optionally write .cairnmind/checks.toml. Dry-run by default."""
        if write and _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot write checks.toml; a person runs this command.")
        from cairnmind.memory.check_init import init_checks, render_init_checks
        from cairnmind.pal.path_spelling import canonical_disk_path

        if project is not None:
            from cairnmind.memory.git_worktree import _root
            store = _io.store_for_read(ctx.obj)

            def read() -> tuple[str, Path]:
                pid = _io.resolve_project(store, project)["id"]
                scope = _io.actor_scope(store, pid, worktree)
                return pid, _root(store, pid, scope)

            try:
                target_root = store.read_consistently(read, _io._RESOLVE)
            except ValueError as exc:
                _io.refuse(str(exc), 2)
        elif worktree is not None:
            target_root = canonical_disk_path(worktree)
        else:
            target_root = canonical_disk_path(Path.cwd())

        try:
            result = init_checks(target_root, write=write, force=force)
        except ValueError as exc:
            _io.refuse(str(exc), 2)
        if as_json:
            _io.output(result)
        else:
            typer.echo(render_init_checks(result))

    @checks_app.command("profiles")
    def check_profiles(ctx: typer.Context, project: ProjectArg, worktree: Path | None = None):
        from cairnmind.memory.verification import load_profiles
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            return pid, load_profiles(store, pid, _io.actor_scope(store, pid, worktree))

        _io.output(store.read_consistently(read, _io.READ_KINDS["check profiles"]))

    @checks_app.command("scope")
    def check_scope(
        ctx: typer.Context,
        project: ProjectArg,
        profile: Annotated[str | None, typer.Option("--profile", help="Check profile name (includes its extra_inputs).")] = None,
        worktree: Path | None = None,
        files: Annotated[bool, typer.Option("--files", help="List included relative paths (bounded by --limit).")] = False,
        limit: Annotated[int, typer.Option("--limit", min=1, max=10000, help="Maximum files listed with --files.")] = 100,
        path: Annotated[str | None, typer.Option("--path", help="Explain why a single path is included or excluded.")] = None,
        as_json: Annotated[bool, typer.Option("--json", help="Print the scope report as JSON.")] = False,
    ):
        """Show which files a check profile hashes, without running checks or mutating state."""
        if path is not None and (not path or "\0" in path):
            raise typer.BadParameter("path must be a non-empty string without NUL bytes", param_hint="--path")
        from cairnmind.memory.verification_scope import inspect_check_scope, render_check_scope
        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            return pid, inspect_check_scope(
                store,
                pid,
                profile_id=profile,
                worktree=scope,
                include_files=files,
                limit=limit,
                inspect_path=path,
            )

        result = store.read_consistently(read, _io.READ_KINDS["check scope"])
        if as_json:
            _io.output(result)
        else:
            typer.echo(render_check_scope(result))

    @checks_app.command("compare")
    def check_compare(
        ctx: typer.Context,
        project: ProjectArg,
        task: Annotated[str | None, typer.Option("--task", help="Filter runs by task ID.")] = None,
        profile: Annotated[str | None, typer.Option("--profile", help="Filter runs by check profile name.")] = None,
        worktree: Annotated[
            Path | None, typer.Option("--worktree", help="Registered worktree path to scope the comparison.")
        ] = None,
        snapshot: Annotated[
            Path | None,
            typer.Option("--snapshot", help="Compare against a portable snapshot folder instead of imported runs."),
        ] = None,
        exported_run: Annotated[
            str | None, typer.Option("--exported-run", help="Explicit exported or snapshot check run ID to compare.")
        ] = None,
        local_run: Annotated[
            str | None, typer.Option("--local-run", help="Explicit local_runner check run ID to pair against.")
        ] = None,
        limit: Annotated[
            int, typer.Option("--limit", min=1, max=200, help="Maximum exported check runs to compare.")
        ] = 50,
        strict: Annotated[
            bool,
            typer.Option("--strict", help="Exit 1 if any compared run is mismatch, unknown, or missing_local."),
        ] = False,
        as_json: Annotated[bool, typer.Option("--json", help="Print the comparison report as JSON.")] = False,
    ):
        """Compare exported or snapshot check runs against independent local_runner reruns. Read-only."""
        from cairnmind.memory.check_compare import compare_checks, render_check_comparison

        selected_snapshot: str | None = None
        expected_snapshot_id: str | None = None
        try:
            session_active = bool(_io.session_value("SESSION_ID"))
            if snapshot is not None:
                # Preserve symlink components for the package validator to reject them.
                selected_snapshot = str(snapshot.expanduser().absolute())
                if session_active:
                    # A coding session may read only its own project's memory; the service decides.
                    inspected = _io.request(
                        ctx.obj, "POST", "/memory/inspect", start_service=False, json={"path": selected_snapshot}
                    )
                    raw_snap_id = inspected.get("snapshot_id") if isinstance(inspected, dict) else None
                    if not isinstance(raw_snap_id, str) or not raw_snap_id:
                        _io.refuse("Service returned no snapshot_id when authorizing snapshot")
                    expected_snapshot_id = raw_snap_id
        except ValueError as exc:
            _io.refuse(str(exc))

        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            return pid, compare_checks(
                store,
                pid,
                worktree=scope,
                task_id=task,
                profile_id=profile,
                snapshot=selected_snapshot,
                exported_run_id=exported_run,
                local_run_id=local_run,
                limit=limit,
                expected_snapshot_id=expected_snapshot_id,
                expected_snapshot_project_id=pid if (session_active and selected_snapshot is not None) else None,
            )

        try:
            result = store.read_consistently(read, _io.READ_KINDS["check compare"])
        except ValueError as exc:
            _io.refuse(str(exc))
        if as_json:
            _io.output(result)
        else:
            typer.echo(render_check_comparison(result))
        summary = result["summary"]
        if strict and (summary["mismatch"] > 0 or summary["missing_local"] > 0 or summary["unknown"] > 0):
            raise typer.Exit(1)

    @checks_app.command("show")
    def check_show(
        ctx: typer.Context,
        project: ProjectArg,
        run_id: Annotated[
            str,
            typer.Argument(metavar="RUN_ID", help="The check run's id, as `check list` prints it."),
        ],
        output: Annotated[
            bool,
            typer.Option("--output", help="Include bounded stdout and stderr text."),
        ] = False,
        tail: Annotated[
            int | None,
            typer.Option(
                "--tail",
                min=1,
                max=5000,
                help="Show only the last N lines per stream (requires --output).",
            ),
        ] = None,
        worktree: Path | None = None,
        as_json: Annotated[bool, typer.Option("--json", help="Print the check run as JSON.")] = False,
    ):
        """Show details (and optional bounded output) for one recorded check run. Read-only."""
        if tail is not None and not output:
            raise typer.BadParameter("--tail requires --output", param_hint="--tail")
        from cairnmind.memory.check_show import render_check_run, show_check_run

        store = _io.store_for_read(ctx.obj)

        def read():
            pid = _io.resolve_project(store, project)["id"]
            scope = _io.actor_scope(store, pid, worktree)
            return pid, show_check_run(
                store,
                pid,
                run_id,
                worktree=scope,
                include_output=output,
                tail=tail,
            )

        try:
            result = store.read_consistently(read, _io.READ_KINDS["check show"])
        except ValueError as exc:
            _io.refuse(str(exc), 2)
        if as_json:
            _io.output(result)
        else:
            typer.echo(render_check_run(result))

    @checks_app.command("run")
    @initialized
    def check_run(ctx: typer.Context, project: ProjectArg, profile: ProfileArg,
                  task: Annotated[str, typer.Option("--task")], worktree: Path | None = None):
        from cairnmind.memory.verification import run_check
        from cairnmind.memory.verification_diagnostics import format_check_failure_hints
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        with _io.actor_write(store, ctx.obj, pid, worktree) as scope:
            pass  # Validate receipt first; do not hold the database lock while executing a program.
        result = run_check(store, ctx.obj, pid, profile, task, scope)
        _io.output(result)
        if not result.get("passed"):
            for line in format_check_failure_hints(result, project=project):
                typer.echo(line, err=True)
            raise typer.Exit(1)

    @stage_app.command("next")
    @initialized
    def stage_next(ctx: typer.Context, project: ProjectArg, plan_id: str | None = None, worktree: Path | None = None,
                   as_json: Annotated[bool, typer.Option("--json", help="Print the decision as JSON.")] = False):
        """Show the next plan step's stage and what is mapped to it. Changes no task and starts nothing."""
        from cairnmind.agents.api_runtime import cli_stage_readiness
        from cairnmind.memory.plans import PlanManager
        from cairnmind.memory.verification import declared_check_names
        from cairnmind.pal.terminal_safe import safe_text
        from cairnmind.terminal.cockpit_state import CockpitState
        from cairnmind.terminal.stages import (
            FROM_WORKSPACE,
            check_declared,
            describe,
            next_command,
            project_routing,
            resolve_stage,
        )
        store = _io.store_for(ctx.obj)
        selected = _io.resolve_project(store, project)
        scope = _io.actor_scope(store, selected["id"], worktree)
        plans = PlanManager(store)
        stages, slots, profiles = project_routing(CockpitState(ctx.obj).load(), selected["id"])
        decision = resolve_stage(plans.next_task(selected["id"], plan_id, scope), stages, slots, profiles,
                                 readiness=cli_stage_readiness(ctx.obj))
        decision = check_declared(decision, declared_check_names(scope or selected["root"]))
        active = decision["plan"] if plan_id is None else plans.next_task(selected["id"], None, scope)["plan"]
        decision["command"], decision["command_reason"] = next_command(
            decision, _io._project_handle(store, selected), scope or str(Path(selected["root"]).resolve()),
            slots=slots, profiles=profiles, active_plan_id=(active or {}).get("id"))
        if decision["command"]:
            # The printed command acts on this installation, not on the default one (#244).
            decision["command"][1:1] = _io._data_dir_arguments(ctx.obj.data_dir)
        if as_json:
            _io.output(decision)
            return
        typer.echo(safe_text(describe(decision)))
        if decision["command"]:
            from cairnmind.pal.process_control import format_command
            typer.echo("Next: " + safe_text(format_command(decision["command"])))
        elif decision["command_reason"]:
            typer.echo(FROM_WORKSPACE)
        from cairnmind.terminal.workspace_stage import MAP_HINT, MAP_PROBLEMS
        if decision.get("problem") in MAP_PROBLEMS:
            typer.echo(MAP_HINT)  # the remedy the workspace gives for the same decision

    @checks_app.command("list")
    @initialized
    def check_list(
        ctx: typer.Context,
        project: ProjectArg,
        task: Annotated[str | None, typer.Option("--task")] = None,
        worktree: Path | None = None,
        origin: Annotated[
            str,
            typer.Option("--origin", help="Filter by origin: all, local_runner, or portable_import."),
        ] = "all",
        limit: Annotated[
            int,
            typer.Option("--limit", min=1, max=1000, help="Maximum check runs to return (default 100)."),
        ] = 100,
    ):
        if origin not in {"all", "local_runner", "portable_import"}:
            raise typer.BadParameter(
                "Invalid --origin; choose one of: all, local_runner, portable_import.",
                param_hint="--origin",
            )
        from cairnmind.memory.verification import recover_interrupted_runs, verification_status
        store = _io.store_for(ctx.obj)
        pid = _io.resolve_project(store, project)["id"]
        scope = _io.actor_scope(store, pid, worktree)
        recover_interrupted_runs(store, ctx.obj)
        from cairnmind.storage.storage_query import asc, db_find, db_find_one, desc
        check_where: dict[str, Any] = {"project_id": pid}
        if task:
            check_where["task_id"] = task
        if origin != "all":
            check_where["origin"] = origin
        if scope is not None:
            from cairnmind.memory.check_compare import run_matches_worktree
            from cairnmind.memory.memory_paths import memory_bindings
            rows = db_find(
                store,
                "check_runs",
                check_where,
                order_by=[desc("ended_at"), asc("id")],
            )
            bindings = memory_bindings(store, pid)
            matched = [row for row in rows if run_matches_worktree(row, scope, bindings)]
        else:
            matched = db_find(
                store,
                "check_runs",
                check_where,
                order_by=[desc("ended_at"), asc("id")],
                limit=limit + 1,
            )
        truncated = len(matched) > limit
        shown = matched[:limit]
        result: dict[str, Any] = {
            "checks": [{key: value for key, value in row.items() if not key.startswith("@")} for row in shown]
        }
        if truncated:
            result["truncated"] = True
        if task:
            record = db_find_one(store, "records", {"id": task, "project_id": pid, "kind": "task"})
            if record is not None and scope is not None:
                from cairnmind.terminal.inspector import Inspector
                inspector = Inspector(store)
                if not inspector._matches(inspector._scope(pid, scope), record):
                    record = None
            if not record:
                raise ValueError("Task does not exist in this project")  # as the store says a missing row (#244)
            result["verification"] = verification_status(store, record, scope)
        _io.output(result)
