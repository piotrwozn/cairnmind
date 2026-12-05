"""Read-only projections and explicit reviewed writes for terminal workspace memory."""
from __future__ import annotations

import asyncio
import json

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Footer, Header, Input, Select, Static

from cairnmind.pal.terminal_safe import plain, safe_text
from cairnmind.pal.url_paths import safe_path_segment
from cairnmind.terminal import terminal_theme
from cairnmind.terminal.terminal_detail import (  # noqa: F401
    EVIDENCE_LABELS,
    conflict_parts,
    conflict_text,
    joined,
    record_parts,
    sensitivity_parts,
    task_state,
)
from cairnmind.terminal.terminal_i18n import tr_count
from cairnmind.terminal.terminal_i18n_messages import broker_error_text
from cairnmind.terminal.terminal_impact import COLUMNS, ImpactView
from cairnmind.terminal.terminal_notices import about
from cairnmind.terminal.terminal_person_act import (
    agreed,
    refused,
    reloaded,
    resolve_text,
    review_text,
    tell_saved,
)
from cairnmind.terminal.terminal_proposed import ProposedView
from cairnmind.terminal.terminal_published_import import archive_replaced, archive_text
from cairnmind.terminal.terminal_ui import (
    BACKGROUND,
    BasePanel,
    ChoiceModal,
    Field,
    FieldError,
    FormModal,
    relabel_select,
    replaces_here,
    summary_text,
)

_VIEWS = [("Records", "records"), ("Sources", "sources"), ("Plans", "plans"),
          ("Tasks", "tasks"), ("Checks", "checks"), ("Queue", "jobs"),
          ("Conflicts", "conflicts"), ("Impact", "impact"), ("Unassigned", "inbox"), ("Snapshot", "memory"),
          ("Proposed", "proposed")]
_TYPES = {"record": "records", "source": "sources", "plan": "plans", "check": "checks", "job": "jobs"}


class InspectorApp(ProposedView, ImpactView, BasePanel):
    panel_role = "inspector"
    TITLE = "Cairnmind · Memory"
    CSS = BasePanel.CSS + terminal_theme.css("""
    #inspector-main { height: 1fr; }
    #inspector-heading { height: auto; max-height: 2; padding: 0 1; }
    #inspector-view, #inspector-filter { height: 1; }
    #inspector-filter { background: $cm-bg; }
    #inspector-rows { height: 1fr; min-height: 3; }
    #inspector-details { height: 1fr; min-height: 3; padding: 1 1 0 1; }
    #inspector-details.-empty { align: center middle; }
    #inspector-details.-empty #entity-body { color: $cm-muted; text-align: center; }
    #entity-body { height: auto; }
    #entity-actions, #review-actions, #memory-actions, #conflict-actions, #impact-actions, #memory-extra {
        height: 1; padding: 0 1; }
    #entity-actions { margin-top: 1; }
    #entity-actions Button, #review-actions Button, #memory-actions Button, #memory-extra Button,
    #conflict-actions Button, #impact-actions Button { min-width: 8; }
    #entity-actions Button, #review-actions Button { width: 1fr; max-width: 14; padding: 0; }
    #review-actions { margin-top: 1; }  /* also when short: two filled rows with no gap read as one */
    #entity-open { background: $cm-select; color: $cm-strong; text-style: bold; }
    #entity-open:focus { background: $cm-accent; color: $cm-bg; }
    #entity-open:disabled { background: $cm-panel; color: $cm-dim; text-style: none; }
    #impact-bar { height: 1; padding: 0 1; }
    #impact-since-label { color: $cm-muted; width: auto; padding: 0 1 0 0; }
    #impact-since { width: 24; }
    #impact-pending { width: auto; margin-left: 2; }
    .-short #inspector-details { padding: 0 1; }
    .-short #entity-actions { margin-top: 0; }
    """)
    BINDINGS = [("r", "refresh", "Refresh"), ("escape", "back", "List"),
                ("h", "history", "History"), ("m", "memory", "Memory")]

    def __init__(self, settings, workspace_id="default", *, broker=None, workspace=None):
        super().__init__(settings, workspace_id, broker=broker, workspace=workspace)
        self.view = "records"
        self.rows = {}
        self.next_cursor = None
        self.entity = None
        self.entity_kind = None
        self.detail_data = {}
        self.plan_version = None
        self.history_owner = None
        self.source_next = None
        self.source_view = "normalized"
        self.source_content = ""
        self._entity_request = 0
        self._selected_entity_signature = None
        self.pending_import = None
        self.import_check = None  # the check result Apply shows in its dialog (#332)
        self.preview_scope = None
        self._journal_timer = None
        self.memory_status = {}
        self._memory_scope = None
        self._detail_text = ""
        self._detail_parts = None
        self._technical_details = False
        self._count_notice = None  # (count, more pages, the text shown) of the last page read
        self._entry_hint = None  # (the English hint of the open entry, the text shown)
        self._memory_body = None  # (what the Snapshot body shows: status/preview/saved/import/applied, its result)

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="inspector-main"):
            yield Static(self.t("Select a project in Projects."), id="inspector-heading", markup=False)
            yield Select([(self.t(label), value) for label, value in _VIEWS], value="records", allow_blank=False, id="inspector-view")
            yield Input(placeholder=self.t("Filter loaded page…"), id="inspector-filter")
            yield from self.compose_impact_bar()
            yield DataTable(id="inspector-rows", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="inspector-details"):
                yield Static("", id="entity-body", markup=False)
            with Horizontal(id="entity-actions"):
                yield Button(self.t("Open"), id="entity-open")
                yield Button(self.t("More"), id="entity-more")
                yield Button(self.t("List"), id="entity-back")
                yield Button(self.t("Filters"), id="entity-filters")
                yield Button(self.t("Details"), id="entity-technical")
                yield Button(self.t("Replace"), id="entity-replace", disabled=True)  # on in show_detail, for a record
            with Horizontal(id="review-actions"):
                yield Button(self.t("Confirm"), id="entity-confirm")
                yield Button(self.t("Dispute"), id="entity-dispute")
                yield Button(self.t("History"), id="entity-history")
                yield Button(self.t("Sources"), id="entity-sources")
                yield Button(self.t("Release"), id="entity-release")
            with Horizontal(id="conflict-actions"):
                yield Button(self.t("Resolve"), id="conflict-resolve")
            with Horizontal(id="impact-actions"):
                yield Button(self.t("Verdict"), id="impact-verdict")
            with Horizontal(id="memory-actions"):
                yield Button(self.t("Preview"), id="memory-preview")
                yield Button(self.t("Save"), id="memory-save", disabled=True)
                yield Button(self.t("Automatic"), id="memory-auto")
                yield Button(self.t("Import"), id="memory-import")
            with Horizontal(id="memory-extra"):
                yield Button(self.t("Apply"), id="memory-apply", disabled=True)
                yield Button(self.t("Status"), id="memory-refresh")
                yield Button(self.t("Team memory"), id="memory-published")
            yield Static("", id="panel-notice", markup=False)
        yield Footer()

    def on_mount(self):
        self.title = self.t(self.TITLE)
        self.query_one("#inspector-rows", DataTable).add_columns(*(self.t(label) for label in COLUMNS["standard"]))
        self.fit_columns()
        self.query_one("#inspector-details").display = False
        self.query_one("#review-actions").display = False
        self.query_one("#conflict-actions").display = False
        self.query_one("#impact-actions").display = False
        self.query_one("#impact-bar").display = False
        self.query_one("#memory-actions").display = False
        self.query_one("#memory-extra").display = False
        self.set_interval(.3, self._poll_workspace)
        self.start_panel()

    async def ready_panel(self):
        await self.load_page()
        self.watch_journal()

    def refresh_language(self):
        from cairnmind.terminal.terminal_i18n import localize_bindings
        localize_bindings(self, self.language)
        self.title = self.t(self.TITLE)
        relabel_select(self.query_one("#inspector-view", Select), [(self.t(label), value) for label, value in _VIEWS],
                       self.view)
        self.query_one("#inspector-filter", Input).placeholder = self.t("Filter loaded page…")
        labels = {"entity-open": "Open", "entity-more": "More", "entity-back": "List", "entity-filters": "Filters",
                  "entity-technical": "Details", "entity-confirm": "Confirm", "entity-dispute": "Dispute",
                  "entity-history": "History", "entity-sources": "Sources", "memory-preview": "Preview",
                  "memory-save": "Save", "memory-auto": "Automatic", "memory-import": self.t("Import"),
                  "memory-apply": "Apply", "memory-refresh": "Status", "memory-published": "Team memory",
                  "conflict-resolve": "Resolve", "entity-release": "Release", "entity-replace": "Replace"}
        for identifier, label in labels.items():
            self.query_one("#" + identifier, Button).label = self.t(label)
        self.refresh_impact_language()
        if self._count_notice is not None and str(self.query_one("#panel-notice", Static).render()) == self._count_notice[2]:
            self.count_notice(*self._count_notice[:2])  # the line shows the count: say it in the new language
        self.refresh_proposed_language()
        table = self.query_one("#inspector-rows", DataTable)
        if self.entity is None and table.display:
            # Kinds and states in the new language (the impact list too), on the row the person had chosen.
            row = table.cursor_row
            self.render_rows(list(self.rows.values()))
            if table.row_count:
                table.move_cursor(row=max(0, min(row, table.row_count - 1)))
        elif self.view == "memory" and self.query_one("#inspector-details").display:
            if self._memory_body is None or self._memory_body[0] == "status":
                self.refresh_page()  # the snapshot status is read again and said in the new language
            else:  # a preview or an import check stays on screen, from its kept result: Apply needs it read
                technical = self._technical_details
                self.show_memory(*self._memory_body)
                if technical:
                    self.toggle_technical()
        else:
            self.redraw_detail()  # an open entry or saved version, in the new language

    async def workspace_changed(self, value):
        scope = (value.get("project_id"), value.get("worktree"))
        context_changed = scope != self._memory_scope
        if context_changed:
            self._memory_scope = scope
            self.preview_scope = None
            self.pending_import = None
            self.query_one("#memory-save", Button).disabled = True
            self.query_one("#memory-apply", Button).disabled = True
        project = value.get("project_id")
        self.query_one("#inspector-heading", Static).update(terminal_theme.assemble([
            ("title", value.get("project_name") or project or self.t("Global memory")),
            ("muted", " · " + (value.get("worktree") or self.t("Unassigned")))]))
        selection = value.get("selected_entity")
        signature = json.dumps(selection, sort_keys=True, default=str)
        if selection and signature != self._selected_entity_signature:
            self._selected_entity_signature = signature
            entity_type = _TYPES.get(selection.get("entity_type"), selection.get("entity_type"))
            if entity_type == "inbox_group":
                self.set_view("inbox")
                await self.load_page()
            elif entity_type == "memory":
                self.set_view("memory")
                await self.load_memory()
            elif entity_type == "revision":
                await self.open_revision(selection)
            elif entity_type in {"records", "sources", "plans", "checks", "jobs", "inbox"}:
                self.set_view(entity_type)
                await self.open_entity(selection.get("id"), entity_type)
        elif not selection and (context_changed or self._selected_entity_signature not in {None, "null"}):
            self._selected_entity_signature = None
            self.entity = None
            if self.view == "impact":
                self.refresh_page()  # Git may take minutes: never inside the workspace poll
            else:
                await self.load_page()

    def set_view(self, view):
        self.view = view
        self.query_one("#inspector-view", Select).value = view
        is_memory = view == "memory"
        for selector in ("#memory-actions", "#memory-extra"):
            self.query_one(selector).display = is_memory
        self.query_one("#inspector-filter").display = not is_memory
        self.query_one("#impact-bar").display = view == "impact"
        self.query_one("#entity-actions").display = not is_memory
        if is_memory and self._count_notice is not None:
            # The snapshot view has no list: a count left on the line belongs to the list before it.
            line = self.query_one("#panel-notice", Static)
            if str(line.render()) == self._count_notice[2]:
                line.update("")
                line.display = False
            self._count_notice = None

    @on(Select.Changed, "#inspector-view")
    def view_changed(self, event):
        if event.value is Select.NULL or event.value == self.view:
            return
        self.view = str(event.value)
        self._entity_request += 1
        self.set_view(self.view)
        self.entity = None
        self.entity_kind = None
        self.history_owner = None
        self.refresh_page()

    @work(group="inspector-read", exclusive=True, exit_on_error=False)
    async def refresh_page(self, background=False):
        BACKGROUND.set(background)  # the journal's reload yields to the outcome of a person's act (#430)
        try:
            if self.view == "memory":
                await self.load_memory()
            else:
                await self.load_page()
            if background:
                self.refresh_recovered()
        except (OSError, ValueError, RuntimeError) as exc:
            self.refresh_failed(exc, "error")
        except Exception as exc:  # the worker-state handler cannot tell a background reload from a foreground read
            if not background:
                raise
            self.refresh_failed(exc, "error")

    def params(self):
        return {"project": self.workspace_data.get("project_id"), "worktree": self.workspace_data.get("worktree")}

    async def load_page(self, cursor=None):
        if self.view == "memory":
            await self.load_memory()
            return
        if self.view == "impact":
            await self.load_impact()
            return
        if self.view == "proposed":
            await self.load_proposed()
            return
        project = self.workspace_data.get("project_id")
        if not project and self.view != "inbox":
            self.notice(self.t("Choose a project. Unassigned items and import are available globally."))
            self.render_rows([])
            return
        scope, view = self._scope_version, self.view
        collection = "records" if view == "tasks" else view
        params = {} if collection == "conflicts" else {"cursor": cursor, "limit": 100}
        if collection != "inbox":
            params.update(self.params())
            if view == "tasks":
                params["kind"] = "task"
            params.update(getattr(self, "filters", {}))
        result = await self.request("GET", "/api/inspector/" + safe_path_segment(collection, "collection"), params=params)
        if scope != self._scope_version or view != self.view:
            return
        self.history_owner = None
        self.entity = None
        self.next_cursor = result.get("next_cursor")
        self.source_next = None
        self.rows = {**(self.rows if cursor else {}), **{r["id"]: r for r in result.get("items", [])}}
        self.render_rows(list(self.rows.values()))
        self.count_notice(result.get("total", len(self.rows)), bool(self.next_cursor))

    def count_notice(self, count, more):
        text = (tr_count("1 item · read only", "{count} items · read only", count, self.language)
                + (" · " + self.t("More pages available") if more else ""))
        self._count_notice = (count, more, text)
        self.view_hint(text)  # read again on every journal event: a count is never an entry of Notices

    def render_rows(self, rows):
        table = self.query_one("#inspector-rows", DataTable)
        if self.view == "impact" and not self.history_owner:
            self.render_impact_rows(rows)
        elif self.view == "proposed" and not self.history_owner:
            self.render_proposed_rows(rows)
        else:
            self.use_columns("standard")
            table.clear()
            query = self.query_one("#inspector-filter", Input).value.casefold()
            for row in rows:
                content = row.get("content", row.get("title", row.get("uri", row.get("profile_id", row.get("id", "")))))
                if query and query not in str(content).casefold():
                    continue
                state = row.get("state", task_state(row) or row.get("status", row.get("outcome", "")))
                table.add_row(self.state_cell(row.get("kind", self.view), state, row.get("confirmed_by")), plain(str(content).replace("\n", " "), limit=300),
                              plain(row.get("version", row.get("attempts", ""))), key=str(row["id"]))
            self.fit_columns()
        table.display = True
        self.query_one("#inspector-details").display = False
        self.query_one("#review-actions").display = False
        self.query_one("#conflict-actions").display = False
        self.query_one("#impact-actions").display = False
        self.query_one("#entity-more", Button).disabled = not bool(self.next_cursor)
        self.query_one("#entity-replace", Button).disabled = True  # the list has no open record

    @on(Input.Changed, "#inspector-filter")
    def filter_changed(self):
        if not self.entity:
            self.render_rows(list(self.rows.values()))

    def selected_id(self):
        table = self.query_one("#inspector-rows", DataTable)
        if table.row_count:
            return str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
        return None

    @on(DataTable.RowSelected, "#inspector-rows")
    def row_selected(self, event):
        self.open_selected(str(event.row_key.value))

    @work(group="inspector-detail", exclusive=True, exit_on_error=False)
    async def open_selected(self, identifier=None, kind=None):
        try:
            identifier = identifier or self.selected_id()
            if identifier:
                if self.history_owner:
                    row = self.rows.get(identifier)
                    self.show_detail(row or {}, kind="revision")
                else:
                    await self.open_entity(identifier, kind or self.view)
        except (OSError, ValueError, RuntimeError) as exc:
            self.notice(exc, "error")

    def show_detail(self, value, *, kind=None, text=None, parts=None, empty=False):
        """Show one entry. `parts` (see terminal_detail) style the text they spell; `text` is shown as it is."""
        self.detail_data = value
        self.query_one("#inspector-rows").display = False
        details = self.query_one("#inspector-details")
        details.display = True
        details.set_class(empty, "-empty")
        self._technical_details = False
        if text is None and parts is None:
            parts = record_parts(value, self.t)
        self._detail_parts = parts if text is None else None
        self._detail_text = (joined(parts) if self._detail_parts else text if text is not None
                             else summary_text(value, self.language))
        self.show_body()
        self.query_one("#review-actions").display = kind in {"records", "plans", "sources", "inbox"}
        self.query_one("#conflict-actions").display = kind == "conflicts"
        self.query_one("#impact-actions").display = kind == "impact"
        self.query_one("#entity-confirm", Button).disabled = kind not in {"records", "plans"}
        self.query_one("#entity-dispute", Button).disabled = kind != "records"
        self.query_one("#entity-release", Button).disabled = kind != "records"
        self.query_one("#entity-replace", Button).disabled = kind != "records"
        self.query_one("#entity-history", Button).disabled = kind not in {"records", "plans"}
        self.query_one("#entity-sources", Button).label = self.t("View") if kind in {"sources", "inbox"} else self.t("Sources")
        self.query_one("#entity-more", Button).disabled = not bool(self.source_next)

    def readable_detail(self, value, *, kind=None):
        parts = record_parts(value, self.t)
        return joined(parts) if parts else summary_text(value, self.language)

    def show_body(self):
        # The technical view is the stored structure as it is: never styled.
        if self._technical_details:
            body = plain(json.dumps(self.detail_data, ensure_ascii=False, indent=2))
        else:
            body = terminal_theme.assemble(self._detail_parts) if self._detail_parts else plain(self._detail_text)
        self.query_one("#entity-body", Static).update(body)

    def toggle_technical(self):
        self._technical_details = not self._technical_details
        self.query_one("#inspector-details").remove_class("-empty")
        self.show_body()

    async def open_entity(self, identifier, kind=None, *, source_view=None, offset=0):
        if not isinstance(identifier, str) or not identifier:
            return
        kind = kind or self.view
        if kind == "impact":
            self.open_impact(identifier)  # an entry has no detail route either: the list carries it whole
            return
        if kind == "conflicts":
            # A pair has no detail route: the list already carries both findings in full.
            pair = self.rows.get(identifier)
            if pair:
                self._entity_request += 1
                self.entity_kind, self.entity, self.history_owner, self.source_next = "conflicts", pair, None, None
                self.show_detail(pair, kind="conflicts", parts=conflict_parts(pair, self.t))
                self.entry_hint("Resolve records your decision with an audit note. No source is removed.")
            return
        collection = "records" if kind in {"tasks", "proposed"} else kind  # a record of either list, reviewed as one
        scope = self._scope_version
        self._entity_request += 1
        ticket = self._entity_request
        params = {} if collection == "inbox" else self.params()
        if collection in {"sources", "inbox"}:
            if source_view:
                self.source_view = source_view
            if collection == "inbox" and self.source_view == "normalized":
                self.source_view = "raw"
            params.update(view=self.source_view, offset=offset, limit=65536)
        col_seg = safe_path_segment(collection, "collection")
        id_seg = safe_path_segment(identifier, "identifier")
        result = await self.request("GET", f"/api/inspector/{col_seg}/{id_seg}", params=params)
        if (scope, ticket) != (self._scope_version, self._entity_request):
            return
        candidate = result.get("record", result.get("item", result.get("source", result)))
        plan_version = None
        if collection == "records" and candidate.get("metadata", {}).get("plan_ref"):
            plan_ref = safe_path_segment(candidate["metadata"]["plan_ref"], "plan_id")
            plan = await self.request("GET", "/api/inspector/plans/" + plan_ref, params=self.params())
            if (scope, ticket) != (self._scope_version, self._entity_request):
                return
            plan_version = plan.get("item", plan).get("version")
        self.entity_kind, self.entity = collection, candidate
        self.history_owner = None
        self.source_next = result.get("next_offset")
        self.plan_version = plan_version
        if collection in {"sources", "inbox"}:
            self.source_content = (self.source_content if offset else "") + result.get("text", "")
            self.show_detail(result, kind=collection, parts=self.source_parts(result))
            self.entry_hint("Literal source · choose Sources for text/raw/metadata · More loads the next part")
        else:
            self.show_detail(result, kind=collection)
            self.entry_hint("History and Sources show saved evidence. Review changes confidence only.")

    def entry_hint(self, key):
        """The hint of an open entry, kept by its English text so a language switch can say it again."""
        text = self.t(key)
        self._entry_hint = (key, text)
        self.view_hint(text)

    def source_parts(self, result):
        source = result.get("source", {})
        header = str(source.get("uri") or self.t("Sources"))
        # The class the service derived (#180), between the name and the literal text.
        marked = [("value", "\n"), *line[0]] if (line := sensitivity_parts(result, self.t)) else []
        return [("stored-lead", header), *marked, ("stored", "\n\n" + self.source_content)]

    def redraw_detail(self):
        """The open entry again in the panel's language, from what was read: nothing is requested."""
        technical, kind = self._technical_details, self.entity_kind
        if not self.query_one("#inspector-details").display or self.view == "memory":
            return
        if kind == "impact" and self.entity:
            self.open_impact(self.entity["id"])
        elif kind == "conflicts" and self.entity:
            self.show_detail(self.entity, kind=kind, parts=conflict_parts(self.entity, self.t))
        elif kind in {"sources", "inbox"} and self.entity:
            self.show_detail(self.detail_data, kind=kind, parts=self.source_parts(self.detail_data))
        elif self.history_owner or self.entity is None and self._detail_parts is not None:
            self.show_detail(self.detail_data, kind="revision")  # one saved version: never reviewed from here
        elif kind in {"records", "plans", "checks", "jobs"} and self.entity:
            self.show_detail(self.detail_data, kind=kind)
        else:
            return
        if technical:
            self.toggle_technical()
        hint = self._entry_hint
        if kind != "impact" and hint and str(self.query_one("#panel-notice", Static).render()) == hint[1]:
            self.entry_hint(hint[0])  # the line still shows the entry's hint: say it in the new language

    @work(group="inspector-review", exclusive=True, exit_on_error=False)
    async def review(self, action):
        if action == "confirm" and self.entity_kind == "plans" and self.entity:
            from cairnmind.terminal.terminal_plan_confirm import (
                confirm_plan,  # a person confirms a plan here (#214)
            )
            await confirm_plan(self)
            return
        if action == "release":
            from cairnmind.terminal.terminal_release import (
                release_record,  # a person releases a record here (#306)
            )
            await release_record(self)
            return
        if action == "replace":
            from cairnmind.terminal.terminal_replace import (
                replace_record,  # a person replaces a record with a new text (#222)
            )
            await replace_record(self)
            return
        if self.entity_kind != "records" or not self.entity:
            self.notice(self.t("Open a record first."))
            return
        record = dict(self.entity)
        scope = self._scope_version
        project_id = self.workspace_data.get("project_id")
        plan_version = self.plan_version
        if record.get("status") == "superseded":
            self.notice(self.t("A historical version cannot be reviewed."))
            return
        form = await self.push_screen_wait(FormModal(self.t("Confirm record") if action == "confirm" else self.t("Dispute record"),
            [Field("reason", self.t("Reason"), required=action == "dispute", multiline=True)],
            note=f"v{record['version']}" + (f" · plan v{self.plan_version}" if self.plan_version else "") + " · " + self.t("Review changes confidence; it does not complete a task."),
            submit=self.t("Continue")))
        if form is None:
            return
        if not await agreed(self, "Confirm this record?" if action == "confirm" else "Dispute this record?",
                            review_text(record, action, plan_version, form["reason"], self.t),
                            "Confirm review" if action == "confirm" else "Save dispute"):
            return
        if scope != self._scope_version:
            self.notice_for(about(project_id), self.t("The project changed during review. Nothing was saved."), "warn")
            return
        payload = {"project": project_id, "action": action,
                   "expected_version": record["version"], "reason": form["reason"], "worktree": self.workspace_data.get("worktree")}
        if plan_version is not None:
            payload["expected_plan_version"] = plan_version
        try:
            await self.request("POST", f"/api/inspector/records/{safe_path_segment(record['id'], 'record_id')}/review", json=payload)
        except (OSError, ValueError, RuntimeError) as exc:
            shown = scope == self._scope_version and await reloaded(lambda: self.open_entity(record["id"], "records"))
            if refused(exc):
                said = self.t("Review was not retried. The current version was reloaded." if shown
                              else "The review was not saved.")
            else:  # a 5xx or a lost connection may follow the commit (#354)
                said = self.t("The service did not confirm the review, so it may have been saved.") + (
                    " " + self.t("The current version was reloaded.") if shown else "")
            self.tell(scope, about(project_id), said + " " + broker_error_text(exc, self.t), "error")
            return
        await tell_saved(self, scope, project_id, "Review saved with an audit note.",
                         lambda: self.open_entity(record["id"], "records"))

    @work(group="inspector-review", exclusive=True, exit_on_error=False)
    async def resolve_conflict(self):
        if self.entity_kind != "conflicts" or not self.entity:
            self.notice(self.t("Open a conflict first."))
            return
        pair = dict(self.entity)
        first, second = pair["candidate"], pair["existing"]
        scope = self._scope_version
        project_id = self.workspace_data.get("project_id")
        # A fact and a decision cannot replace each other, so that pair is not offered "Keep".
        keep = [(self.t("Keep A: it replaces B and becomes confirmed"), "keep-first"),
                (self.t("Keep B: it replaces A and becomes confirmed"), "keep-second")] if pair.get("can_supersede", True) else []
        options = [*keep, (self.t("Both are valid in different scopes"), "different_scopes"),
                   (self.t("False alarm: they do not contradict"), "dismiss")]
        choice = await self.push_screen_wait(ChoiceModal(self.t("Resolve conflict"), options))
        if choice is None:
            return
        action = "supersede" if choice.startswith("keep-") else choice
        form = await self.push_screen_wait(FormModal(self.t("Resolve conflict"),
            [Field("reason", self.t("Describe the two scopes") if action == "different_scopes" else self.t("Reason"),
                   required=action == "different_scopes", multiline=True)],
            note=f"A v{first['version']} · B v{second['version']} · "
                 + self.t("The decision is saved with an audit note; every source is kept."),
            submit=self.t("Continue")))
        if form is None:
            return
        label = next(text for text, value in options if value == choice)
        if not await agreed(self, "Save this decision?", resolve_text(pair, label, action, form["reason"], self.t),
                            "Save decision"):
            return
        if scope != self._scope_version:
            self.notice_for(about(project_id), self.t("The project changed during review. Nothing was saved."), "warn")
            return
        payload = {"project": project_id, "record_id": first["id"], "other_id": second["id"], "action": action,
                   "expected_version": first["version"], "other_expected_version": second["version"],
                   "reason": form["reason"], "worktree": self.workspace_data.get("worktree")}
        if action == "supersede":
            payload["keep"] = first["id"] if choice == "keep-first" else second["id"]
        try:
            await self.request("POST", "/api/inspector/conflicts/resolve", json=payload)
        except (OSError, ValueError, RuntimeError) as exc:
            shown = scope == self._scope_version and await reloaded(self.load_page)
            if refused(exc):
                said = self.t("The decision was not saved. The current list was reloaded." if shown
                              else "The decision was not saved.")
            else:  # a 5xx or a lost connection may follow the commit (#354)
                said = self.t("The service did not confirm the decision, so it may have been saved.") + (
                    " " + self.t("The current list was reloaded.") if shown else "")
            self.tell(scope, about(project_id), said + " " + broker_error_text(exc, self.t), "error")
            return
        await tell_saved(self, scope, project_id, "Decision saved with an audit note.", self.load_page)

    @work(group="inspector-history", exclusive=True, exit_on_error=False)
    async def action_history(self, cursor=None):
        if not self.entity or self.entity_kind not in {"records", "plans"}:
            self.notice(self.t("Open a record or plan to see its history."))
            return
        owner = self.entity["id"]
        kind = self.entity_kind
        result = await self.request(
            "GET",
            f"/api/inspector/{safe_path_segment(kind, 'collection')}/{safe_path_segment(owner, 'owner_id')}/revisions",
            params={**self.params(), "cursor": cursor, "limit": 100},
        )
        self.rows = {**(self.rows if cursor else {}), **{r["id"]: r for r in result.get("items", [])}}
        self.next_cursor = result.get("next_cursor")
        self.render_rows(list(self.rows.values()))
        self.history_owner = (kind, owner)
        self.view_hint(self.t("History is read-only. Enter opens the exact saved version."))

    async def open_revision(self, selection):
        owner_type = selection.get("owner_type", "record")
        owner = selection.get("owner_id")
        if not owner:
            self.notice(self.t("This version has no owner identity."))
            return
        path = "records" if owner_type == "record" else "plans"
        owner_seg = safe_path_segment(owner, "owner_id")
        cursor = None
        scope = self._scope_version
        while True:
            result = await self.request("GET", f"/api/inspector/{path}/{owner_seg}/revisions", params={**self.params(), "cursor": cursor, "limit": 100})
            if scope != self._scope_version:
                return
            row = next((r for r in result.get("items", []) if r.get("id") == selection.get("id") or r.get("version") == selection.get("revision")), None)
            if row:
                self.entity = None
                self.show_detail(row, kind="revision")
                return
            cursor = result.get("next_cursor")
            if not cursor:
                self.notice(self.t("The chosen version was not found."))
                return

    @work(group="inspector-source-choice", exclusive=True, exit_on_error=False)
    async def choose_source(self):
        if self.entity and self.entity_kind in {"sources", "inbox"}:
            choices = [(self.t("Text"), "normalized"), (self.t("Raw record"), "raw"), (self.t("Metadata"), "metadata")]
            if self.entity_kind == "inbox":
                choices = choices[1:]
            value = await self.push_screen_wait(ChoiceModal(self.t("Source view"), choices))
            if value:
                await self.open_entity(self.entity["id"], self.entity_kind, source_view=value)
        elif self.entity:
            sources = self.entity.get("source_ids", [])
            if not sources:
                self.notice(self.t("No direct sources for this item."))
                return
            value = await self.push_screen_wait(ChoiceModal(self.t("Record sources"), [(s, s) for s in sources]))
            if value:
                await self.open_entity(value, "sources")

    @work(group="inspector-filters", exclusive=True, exit_on_error=False)
    async def edit_filters(self):
        value = await self.push_screen_wait(FormModal(self.t("List filters"), [Field("kind", self.t("Type (for example fact, task, extract)")),
            Field("status", self.t("Confidence (proposed / confirmed / disputed / superseded)")), Field("state", "Task or queue state")]))
        if value is not None:
            self.filters = {k: v for k, v in value.items() if v}
            await self.load_page()

    async def load_memory(self):
        self.set_view("memory")
        if not self.workspace_data.get("project_id"):
            self.memory_status = {}
            self.show_memory("status", None)
            return
        scope = self._scope_version
        result = await self.request("GET", "/api/memory/status", params=self.params())
        if scope != self._scope_version:
            return
        self.memory_status = result
        self.show_memory("status", result)
        self.query_one("#memory-save", Button).disabled = self.preview_scope != (self.workspace_data.get("project_id"), self.workspace_data.get("worktree"))

    def show_memory(self, shown, result):
        """The Snapshot body: the status, a preview, a saved snapshot, an import check or an applied import."""
        self._memory_body = (shown, result)
        if shown == "status" and result is None:
            self.show_detail({}, text=self.t("No project selected. Import is available with an explicit destination folder."), empty=True)
        elif shown == "status":
            self.show_detail(result, text=self.t("Snapshots contain complete conversations and sources. Review before sharing.") + "\n\n" +
                             str(result.get("path") or "") + "\n" + summary_text(result, self.language))
        elif shown == "import":
            self.show_detail(result, text=self.t("Import checked. Review the details, then choose Apply.") + "\n" + archive_text(result, self.language))
        else:
            self.show_detail(result)

    @work(group="inspector-memory", exclusive=True, exit_on_error=False)
    async def memory_operation(self, action):
        scope, params = self._scope_version, {}
        try:
            params = self.params()
            if action in {"preview", "save"}:
                if not params["project"]:
                    raise ValueError(self.t("Choose a project to save."))
                if action == "save" and self.preview_scope != (params["project"], params["worktree"]):
                    raise ValueError(self.t("Review the current project's preview first."))
                result = await self.request("POST", "/api/memory/" + ("snapshot" if action == "save" else "preview"), json=params)
                if scope != self._scope_version:
                    if action == "save":  # the snapshot is written all the same (#354)
                        self.notice_for(about(params["project"], None, params["worktree"]), self.t("Snapshot saved."))
                    return
                self.preview_scope = (params["project"], params["worktree"])
                self.query_one("#memory-save", Button).disabled = False
                self.show_memory(action if action == "preview" else "saved", result)
                self.notice(self.t("Preview ready. Saving and publishing to Git remain explicit actions.") if action == "preview" else self.t("Snapshot saved."))
            elif action == "auto":
                if not params["project"]:
                    raise ValueError(self.t("Choose a project for automatic snapshots."))
                auto = self.memory_status.get("auto") or {}
                async def save_auto(values):
                    if scope != self._scope_version:
                        raise FieldError("enabled", self.t("The project changed. Close this form and open it again."))
                    enabled = values["enabled"].casefold()
                    if enabled not in {"tak", "nie", "yes", "no", "true", "false"}:
                        raise FieldError("enabled", self.t("Enter yes or no."))
                    try:
                        interval = int(values["interval"])
                        if not 1 <= interval <= 10080:
                            raise ValueError
                    except ValueError:
                        raise FieldError("interval", self.t("Enter a whole number from 1 to 10080.")) from None
                    await self.request("PATCH", "/api/memory/settings", json={**params,
                        "enabled": enabled in {"tak", "yes", "true"}, "interval_minutes": interval})
                enabled_value = ("tak" if auto.get("enabled") else "nie") if self.language == "pl" else ("yes" if auto.get("enabled") else "no")
                value = await self.push_screen_wait(FormModal(self.t("Automatic snapshot"), [
                    Field("enabled", self.t("Enabled: yes / no"), enabled_value, True),
                    Field("interval", self.t("Interval in minutes"), str(auto.get("interval_minutes", 15)), True)],
                    note=self.t("A snapshot includes conversations and sources. Automatic snapshots stay local; they do not commit or upload."),
                    on_submit=save_auto))
                if value:
                    await self.load_memory()
            elif action == "import":
                from cairnmind.terminal.terminal_published_import import folder_error, full_path

                checked = {}
                async def check_import(values):
                    if scope != self._scope_version:
                        raise FieldError("root", self.t("The project changed. Close this form and open it again."))
                    payload = {"path": full_path(values["path"]), "root": full_path(values["root"])}
                    if values["name"]:
                        payload["name"] = values["name"]
                    checked["result"] = await self.request("POST", "/api/memory/import", json={**payload, "dry_run": True})
                    checked["payload"] = payload
                value = await self.push_screen_wait(FormModal(self.t("Check memory import"), [
                    Field("path", self.t("Snapshot folder or manifest.json"), required=True, validator=folder_error),
                    Field("root", self.t("Destination folder"), self.workspace_data.get("worktree") or "", True,
                          validator=folder_error, folder=True),
                    Field("name", self.t("Local name (optional)"))],
                    note=self.t("Import does not start models or clients. It preserves history; checks from another computer remain historical."),
                    submit=self.t("Check import"), on_submit=check_import))
                if value and scope == self._scope_version:
                    payload, result = checked["payload"], checked["result"]
                    # One check: the dialog shows its list and the import carries the same list (#332, #333).
                    self.pending_import = {**payload, "replace_confirmed": replaces_here(result),
                                         "expected_replaced": archive_replaced(result)}
                    self.import_check = result
                    self.query_one("#memory-apply", Button).disabled = False
                    self.show_memory("import", result)
            elif action == "apply":
                if not self.pending_import or self.import_check is None:
                    raise ValueError(self.t("Check the import with its source and destination folders first."))
                pending = self.pending_import
                # The check the person read is the consent dialog's text; only its Import memory sends (#332).
                if not await agreed(self, "Import this project memory?", archive_text(self.import_check, self.language),
                                    "Import memory"):
                    return
                if self.pending_import is not pending:  # memory or the project changed while the dialog was open
                    raise ValueError(self.t("Check the import with its source and destination folders first."))
                payload = dict(pending)
                result = await self.request("POST", "/api/memory/import", json={**payload, "dry_run": False})
                self.pending_import = None
                self.query_one("#memory-apply", Button).disabled = True
                project = result.get("project")
                if project:
                    from cairnmind.terminal.workspace import refresh_workspace
                    await asyncio.to_thread(self.workspace.select_project, project, payload["root"], intent="inspect")
                    await asyncio.to_thread(refresh_workspace, self.settings, self.workspace_id)
                    # Read the new scope before the notice, so the notice belongs to it and stays on the line (#161).
                    await self._poll_workspace()
                self.show_memory("applied", result)
                self.notice(self.t("Memory imported. No client was started automatically."))
            elif action == "published":
                from cairnmind.terminal.terminal_published_import import (
                    import_published,  # team memory (#304)
                )
                await import_published(self)
            else:
                await self.load_memory()
        except (OSError, ValueError, RuntimeError) as exc:
            if action == "save" and params.get("project") and scope != self._scope_version:  # told on its own project (#354)
                self.notice_for(about(params["project"], None, params["worktree"]), exc, "error")
            else:
                self.notice(exc, "error")

    @work(group="inspector-journal", exclusive=True, exit_on_error=False)
    async def watch_journal(self):
        BACKGROUND.set(True)
        try:
            async for event in self.broker.events():
                data = event.get("data") or {}
                if data.get("project_id") in {None, self.workspace_data.get("project_id")}:
                    if data.get("entity_type") in {"record", "plan", "source", "reset"}:
                        self.preview_scope = None
                        self.pending_import = None
                        self.query_one("#memory-save", Button).disabled = True
                        self.query_one("#memory-apply", Button).disabled = True
                    if self._journal_timer:
                        self._journal_timer.stop()
                    self._journal_timer = self.set_timer(.2, self.refresh_if_list)
        except (OSError, ValueError, RuntimeError) as exc:
            self.notice(self.t("Memory updates") + ": " + safe_text(exc), "error")

    def refresh_if_list(self):
        # The impact list runs Git over the worktree and changes with files the journal does not report: r reads it.
        if not self.entity and not self.history_owner and self.view not in {"memory", "impact"}:
            self.refresh_page(background=True)

    @on(Button.Pressed)
    def button_pressed(self, event):
        button = event.button.id
        if button == "entity-open":
            self.open_selected()
        elif button == "entity-more":
            self.more()
        elif button == "entity-back":
            self.action_back()
        elif button == "entity-filters" and self.view == "proposed":
            self.edit_proposed_days()  # the days of the Proposed list (#189)
        elif button == "entity-filters":
            self.edit_filters()
        elif button == "entity-technical":
            self.toggle_technical()
        elif button == "entity-confirm":
            self.review("confirm")
        elif button == "entity-dispute":
            self.review("dispute")
        elif button == "entity-release":
            self.review("release")
        elif button == "entity-replace":
            self.review("replace")
        elif button == "conflict-resolve":
            self.resolve_conflict()
        elif button == "impact-verdict":
            self.record_impact_verdict()
        elif button == "entity-history":
            self.action_history()
        elif button == "entity-sources":
            self.choose_source()
        elif button and button.startswith("memory-"):
            self.memory_operation(button.removeprefix("memory-"))

    @work(group="inspector-more", exclusive=True, exit_on_error=False)
    async def more(self):
        try:
            if self.entity_kind in {"sources", "inbox"} and self.entity and self.source_next is not None:
                await self.open_entity(self.entity["id"], self.entity_kind, offset=self.source_next)
            elif self.history_owner and self.next_cursor:
                self.action_history(self.next_cursor)
            elif self.next_cursor:
                await self.load_page(self.next_cursor)
        except (OSError, ValueError, RuntimeError) as exc:
            self.notice(exc, "error")

    @work(group="inspector-read", exclusive=True, exit_on_error=False)
    async def reload_conflict(self, identifier):
        """A pair has no detail route, so refreshing it means reading the list again."""
        try:
            await self.load_page()
            if identifier in self.rows:
                await self.open_entity(identifier, "conflicts")
            else:
                self.notice(self.t("This conflict is no longer pending."))
        except (OSError, ValueError, RuntimeError) as exc:
            self.notice(exc, "error")

    def action_refresh(self):
        if self.entity and self.entity_kind == "conflicts":
            self.reload_conflict(self.entity["id"])
        elif self.entity and self.entity_kind == "impact":
            self.reload_impact(self.entity["id"])
        elif self.entity:
            self.open_selected(self.entity["id"], self.entity_kind)
        else:
            self.refresh_page()

    def action_back(self):
        self.entity = None
        self.entity_kind = None
        self.history_owner = None
        self.refresh_page()

    def action_memory(self):
        self.entity = None
        self.entity_kind = None
        self.history_owner = None
        self.set_view("records")
        self.refresh_page()

    def action_snapshot(self):
        self.set_view("memory")
        self.refresh_page()
