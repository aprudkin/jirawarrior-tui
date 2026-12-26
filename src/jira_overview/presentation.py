"""Own the overview's tables, ordering, selection, and presentation geometry."""
from __future__ import annotations

from collections.abc import Callable

from rich.style import Style
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.coordinate import Coordinate
from textual.geometry import Region
from textual.message import Message
from textual.strip import Strip
from textual.widgets import DataTable, Input, Static

from .core import Issue
from .session import ReviewItem
from .view_plan import _COLUMN_LABELS, build_plan, fit_summary_width


class IssueActivated(Message):
    """A row activation with the exact immutable issue shown at activation time."""

    def __init__(self, shown: Issue):
        super().__init__()
        self.shown = shown


class IssueTable(DataTable):
    """Table navigation; its containing presentation owns shown issues."""

    def _overview(self) -> OverviewPresentation | None:
        return next((ancestor for ancestor in self.ancestors
                     if isinstance(ancestor, OverviewPresentation)), None)

    def post_message(self, message: Message) -> bool:
        if isinstance(message, events.Blur):
            self._focus_version += 1
        if isinstance(message, DataTable.RowSelected):
            key = message.row_key.value
            shown = self.shown.get(key) if key is not None else None
            presentation = self._overview()
            if (shown is not None and presentation is not None
                    and not presentation.navigation_suspended):
                return self.post_message(IssueActivated(shown))
            return False
        return super().post_message(message)

    def __init__(self, **kwargs):
        # Keep marker colors on the cursor row without replacing its background.
        super().__init__(cursor_type="row", zebra_stripes=True,
                         cursor_foreground_priority="renderable", **kwargs)
        self.shown: dict[str, Issue] = {}
        self.paint_version = 0
        self._focus_version = 0
        self._pressed_target: tuple[int, str] | None = None

    def _get_row_style(self, row_index: int, base_style: Style) -> Style:
        style = super()._get_row_style(row_index, base_style)
        if row_index < 0:  # Header
            return style
        # Textual hit-tests MouseDown and Click separately, including cell padding.
        return style + Style.from_meta({"issue_target": (self.paint_version, self._key_at(row_index))})

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        return self.can_focus and super().check_action(action, parameters)

    async def on_key(self, event: events.Key) -> None:
        bindings = self._bindings.key_to_bindings.get(event.key)
        if not bindings:
            return
        # Run table bindings here, not after bubbling to the app: cursor
        # movement and activation callbacks must share this queue.
        event.stop()
        event.prevent_default()
        if self.app.focused is self and self.can_focus:
            for binding in bindings:
                if not binding.priority and await self.app.run_action(binding.action, self):
                    break

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._pressed_target = (event.style.meta.get("issue_target")
                                if self.can_focus and event.button == 1 else None)

    async def _on_click(self, event: events.Click) -> None:
        # Selection is not activation: only Ctrl+left-click opens an issue.
        event.stop()
        event.prevent_default()
        meta = event.style.meta
        pressed, self._pressed_target = self._pressed_target, None
        if (not self.can_focus or event.button != 1 or pressed is None
                or pressed != meta.get("issue_target")
                or "row" not in meta or "column" not in meta):
            return
        coordinate = Coordinate(meta["row"], meta["column"])
        if (pressed[0] != self.paint_version or not self.is_valid_coordinate(coordinate)
                or pressed[1] != self._key_at(coordinate.row)):
            return
        self.move_cursor(row=coordinate.row, column=coordinate.column)
        if event.ctrl:
            self.action_select_cursor()

    def on_resize(self):
        presentation = self._overview()
        if presentation is not None:
            self.call_after_refresh(presentation.fit_sprint_area)

    def _fit_summary(self, width: int) -> None:
        column = self.ordered_columns[1]
        if column.width == width:
            return
        # Textual 6.6 caches cells without their width. All rows are one line,
        # so updating the virtual width needs no row measurement or repaint of data.
        column.width = width
        self._clear_caches()
        self._update_dimensions(())
        self.refresh(layout=True)

    def _render_line(self, y: int, x1: int, x2: int, base_style: Style) -> Strip:
        line = super()._render_line(y, x1, x2, base_style)
        visible = self.scrollable_size.width
        if self.virtual_size.width <= visible or not self.columns:
            return line

        # DataTable only freezes leading columns. Crop the original last cell
        # separately so its highlight and mouse target survive horizontal scroll.
        date_width = self.ordered_columns[-1].get_render_width(self)
        start = self.virtual_size.width - date_width
        left = max(0, visible - date_width)
        if visible < date_width:
            start += self.cell_padding
        date = super()._render_line(y, start, self.virtual_size.width, base_style)
        return Strip.join((line.crop(0, left), date.crop(0, visible - left)))

    def _cursor_issue(self) -> Issue | None:
        return self.shown[self._key_at(self.cursor_row)] if self.row_count else None

    def _key_at(self, row: int) -> str:
        key = self.coordinate_to_cell_key(Coordinate(row, 0)).row_key.value
        assert key is not None  # Presentation rows always have an explicit issue ID.
        return key

    def _get_row_region(self, row_index: int) -> Region:
        # DataTable sums all preceding row heights to refresh / scroll the cursor.
        # Every overview row is one line, so its vertical offset is already known.
        if not self.is_valid_row_index(row_index):
            return Region()
        return Region(0, self.header_height + row_index, self.virtual_size.width, 1)

    def _move_issue_cursor(self, row: int) -> None:
        if self.row_count:
            self.move_cursor(row=row)  # DataTable clamps to the first / last row.

    def action_cursor_up(self):
        self._move_issue_cursor(self.cursor_row - 1)

    def action_cursor_down(self):
        self._move_issue_cursor(self.cursor_row + 1)

    def action_page_up(self):
        self._move_issue_cursor(self.cursor_row - max(1, self.size.height - 2))

    def action_page_down(self):
        self._move_issue_cursor(self.cursor_row + max(1, self.size.height - 2))

    def action_scroll_top(self):
        self._move_issue_cursor(0)

    def action_scroll_bottom(self):
        self._move_issue_cursor(self.row_count - 1)


class SummaryFilterInput(Input):
    """Keep an explicit exit available while all printable shortcuts are text."""

    BINDINGS = [Binding("ctrl+c", "app.quit", show=False, priority=True)]

    def check_consume_key(self, key: str, character: str | None) -> bool:
        # Keep the panel actions in the Footer. Input still handles printable
        # key events before these non-priority app bindings can run.
        return key not in {"t", "s"} and super().check_consume_key(key, character)


class OverviewPresentation(Vertical):
    """Render successful review items and own mode, selection, and focus policy."""

    _AREA_TITLES = (("sprint", "Текущий спринт"), ("other", "Остальные мои задачи"),
                    ("epic", "Эпики"))
    BINDINGS = [Binding("/", "focus_filter", "Фильтр", priority=True),
                Binding("tab", "switch_area", "Область", priority=True),
                Binding("shift+tab", "switch_area", show=False, priority=True),
                Binding("escape", "clear_filter", "Очистить фильтр", show=False)]
    DEFAULT_CSS = """
    OverviewPresentation { height: 1fr; }
    #summary-filter { display: none; height: 3; }
    #areas { height: 1fr; }
    .area { height: 1fr; min-height: 4; }
    #sprint-area { height: 3; min-height: 0; margin-bottom: 1; }
    #epic-area { display: none; }
    .heading { height: auto; max-height: 3; text-style: bold; }
    IssueTable { height: 1fr; }
    """

    def __init__(self, *, fit_header: Callable[[], None] | None = None, **kwargs):
        super().__init__(**kwargs)
        self._fit_header = fit_header
        self.epic_mode = False
        self._items: tuple[ReviewItem, ...] | None = None
        self._natural_widths: tuple[int, ...] = ()
        self._suspended = False
        self._filter_query = ""
        self._filter_table: IssueTable | None = None
        self._filter_selection: Issue | None = None

    def compose(self) -> ComposeResult:
        yield SummaryFilterInput(placeholder="Название · Enter — к задачам · Esc — очистить",
                                 id="summary-filter", select_on_focus=False)
        with Vertical(id="areas"):
            for area, title in self._AREA_TITLES:
                with Vertical(id=area + "-area", classes="area"):
                    yield Static(title + " — загрузка…", id=area + "-heading",
                                 classes="heading", markup=False)
                    yield IssueTable(id=area)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        if action in {"focus_filter", "switch_area"}:
            return not self._suspended and isinstance(self.app.focused, IssueTable)
        if action == "clear_filter":
            return not self._suspended and self.query_one("#summary-filter", Input).display
        return not self._suspended

    def action_switch_area(self) -> None:
        # Both directions lead to the other table, or stay in the sole epic
        # table. Commit focus before a batched A/Enter captures its target.
        for table in self._visible_tables():
            if table is not self.app.focused:
                self.screen.set_focus(table)
                return

    def action_focus_filter(self) -> None:
        editor = self.query_one("#summary-filter", Input)
        focused = self.app.focused
        if isinstance(focused, IssueTable):
            self._filter_table = focused
            self._filter_selection = focused._cursor_issue()
        editor.display = True
        # The next character can arrive in the same terminal read as "/".
        # Widget.focus() defers this and would let "a" reach the sprint action.
        self.screen.set_focus(editor)
        self.call_after_refresh(self.fit_sprint_area)

    @on(Input.Changed, "#summary-filter")
    def filter_changed(self, event: Input.Changed) -> None:
        # Typing or clearing can supersede a queued change before it bubbles here.
        if event.value == event.input.value and event.value != self._filter_query:
            self._filter_query = event.value
            self._paint(follow_focus=True)

    @on(Input.Submitted, "#summary-filter")
    def finish_filter(self, event: Input.Submitted) -> None:
        event.stop()
        if not self._suspended:
            self._focus_tasks(self._filter_selection, self._filter_table)

    def action_clear_filter(self) -> None:
        editor = self.query_one("#summary-filter", Input)
        focused = self.app.focused
        if isinstance(focused, IssueTable):
            selected, preferred = focused._cursor_issue(), focused
        else:
            selected, preferred = self._filter_selection, self._filter_table
        editor.value = ""
        editor.display = False
        if self._filter_query:
            self._filter_query = ""
            self._paint()
        self._focus_tasks(selected, preferred)

    @property
    def selected_issue(self) -> Issue | None:
        """The immutable shown row under the cursor, only while tables own focus."""
        table = self.app.focused
        if self._suspended or not isinstance(table, IssueTable):
            return None
        return table._cursor_issue()

    @property
    def navigation_suspended(self) -> bool:
        return self._suspended

    def show_initial_failure(self) -> None:
        """No snapshot yet, not a successful overview with zero issues."""
        for area, title in self._AREA_TITLES:
            self.query_one(f"#{area}-heading", Static).update(title + " — нет данных")

    def present(self, items: tuple[ReviewItem, ...]) -> None:
        """Show this successful snapshot; an empty tuple is a successful empty view."""
        if not self.is_mounted:
            self._items = items
            return
        if self._items == items:
            return
        self._items = items
        self._paint(follow_focus=True)

    def toggle_epics(self) -> None:
        if self._suspended:
            return
        selected = self.selected_issue
        self.epic_mode = not self.epic_mode
        for area in ("sprint", "other", "epic"):
            self.query_one(f"#{area}-area").display = (area == "epic") == self.epic_mode
        self._paint()
        self._focus_tasks(selected)

    def suspend_navigation(self) -> None:
        if self._suspended:
            return
        self._suspend_focus = self.app.focused
        self._suspend_selected = self.selected_issue
        self._suspended = True
        for table in self.query(IssueTable):
            table.can_focus = False
            table._pressed_target = None
        self.query_one("#summary-filter", Input).can_focus = False

    def resume_navigation(self) -> None:
        if not self._suspended:
            return
        self._suspended = False
        selected, target = self._suspend_selected, self._suspend_focus
        for table in self.query(IssueTable):
            table.can_focus = True
        self.query_one("#summary-filter", Input).can_focus = True
        if isinstance(target, IssueTable):
            self._focus_tasks(selected, target)
        elif target is not None:
            target.focus()
            self.call_after_refresh(self.fit_sprint_area)
        self._suspend_selected = None
        self._suspend_focus = None

    def _visible_tables(self) -> list[IssueTable]:
        return ([self.query_one("#epic", IssueTable)] if self.epic_mode else
                [self.query_one("#sprint", IssueTable), self.query_one("#other", IssueTable)])

    @staticmethod
    def _matches(table: IssueTable, selected: Issue) -> bool:
        row = table.shown.get(selected.id)
        return row is not None and row.tracked == selected.tracked

    def _restore_selection(self, tables: list[IssueTable], selected: Issue | None,
                           preferred: IssueTable | None) -> IssueTable | None:
        if selected is None:
            return None
        preferred = preferred if preferred in tables else None
        if preferred is not None and self._matches(preferred, selected):
            target = preferred
        else:
            target = next((table for table in tables if self._matches(table, selected)), None)
        if target is None:
            if preferred is not None and selected.id in preferred.shown:
                target = preferred
            else:
                target = next((table for table in tables if selected.id in table.shown), None)
        if target is not None:
            target.move_cursor(row=target.get_row_index(selected.id))
        return target

    def _focus_tasks(self, selected: Issue | None, preferred: IssueTable | None = None) -> None:
        tables = self._visible_tables()
        target = self._restore_selection(tables, selected, preferred)
        if target is None:
            target = (preferred if preferred is not None and preferred in tables
                      and preferred.row_count else
                      next((table for table in tables if table.row_count), tables[0]))
        target.focus()
        self.call_after_refresh(self.fit_sprint_area)

    def on_mount(self) -> None:
        for table in self.query(IssueTable):
            table.add_columns(*_COLUMN_LABELS)
            self.watch(table, "show_vertical_scrollbar", self.on_resize, init=False)
            self.watch(table, "show_horizontal_scrollbar", self.on_resize, init=False)
        self.query_one("#sprint", IssueTable).focus()
        if self._items is not None:
            self._paint()

    def on_resize(self) -> None:
        self.call_after_refresh(self.fit_sprint_area)

    @staticmethod
    def _table_minimum_height(table: IssueTable) -> int:
        return table.header_height + min(1, table.row_count) + table.scrollbar_size_horizontal

    @property
    def minimum_height(self) -> int:
        editor = self.query_one("#summary-filter", Input)
        filter_height = editor.outer_size.height if editor.display else 0
        tables = self._visible_tables()
        if self.epic_mode:
            return filter_height + 3 + self._table_minimum_height(tables[0])
        sprint, other = tables
        # One heading per area and one blank line between areas. The other
        # area also has a CSS minimum of four lines.
        return (filter_height + 2 + self._table_minimum_height(sprint)
                + max(4, 1 + self._table_minimum_height(other)))

    def _summary_width(self, tables: list[IssueTable]) -> int:
        # Align the pinned date even when just one area scrolls vertically.
        gutter = "stable" if any(t.show_vertical_scrollbar for t in tables) else "auto"
        for table in tables:
            table.styles.scrollbar_gutter = gutter
        available = min(t.scrollable_size.width - 2 * t.cell_padding * len(self._natural_widths)
                        for t in tables)
        return fit_summary_width(self._natural_widths, available)

    def fit_sprint_area(self) -> None:
        if not self.is_running:
            return
        if self._natural_widths:
            tables = self._visible_tables()
            width = self._summary_width(tables)
            for table in tables:
                table._fit_summary(width)
        if self._fit_header is not None:
            self._fit_header()
        if self.epic_mode:
            return
        size = self.query_one("#areas", Vertical).size
        if not size.width:
            return
        sprint, other = self._visible_tables()
        sprint_heading = self.query_one("#sprint-heading", Static)
        other_heading = self.query_one("#other-heading", Static)
        viewport = self.screen.size
        # Measure the natural wrapped heights, not the heights capped on the
        # previous fit, so headings can grow again when space becomes available.
        sprint_natural = min(3, sprint_heading.get_content_height(size, viewport, size.width))
        other_natural = min(3, other_heading.get_content_height(size, viewport, size.width))
        available = max(0, size.height - 1)  # Keep the gap between the areas.
        sprint_min = self._table_minimum_height(sprint)
        other_min = self._table_minimum_height(other)
        other_minimum = max(4, other_min + other_natural)
        sprint_lines = min(sprint_natural, max(1, available - sprint_min - other_minimum))
        other_lines = min(other_natural, max(1, available - sprint_min - sprint_lines - other_min))
        sprint_heading.styles.max_height = sprint_lines if sprint_lines < sprint_natural else None
        other_heading.styles.max_height = other_lines if other_lines < other_natural else None
        # Prefer half the space for a long sprint, with space for at least one
        # row in each nonempty area before allocating any extra sprint rows.
        self.query_one("#sprint-area", Vertical).styles.height = min(
            sprint_lines + sprint.header_height + sprint.row_count + sprint.scrollbar_size_horizontal,
            max(available // 2, sprint_lines + sprint_min),
            max(0, available - max(4, other_lines + other_min)))

    def _paint(self, *, follow_focus: bool = False) -> None:
        if self._items is None:
            return
        focused = self.app.focused
        preferred = (focused if follow_focus and not self._suspended
                     and isinstance(focused, IssueTable) else None)
        selected = preferred._cursor_issue() if preferred is not None else None
        plan = build_plan(self._items, epic_mode=self.epic_mode, query=self._filter_query)
        self._natural_widths = plan.column_widths
        # Avoid flashing the full-width table on every filter edit or refresh.
        widths = list(plan.column_widths)
        widths[1] = self._summary_width(self._visible_tables())
        for table in self.query(IssueTable):
            table.paint_version += 1  # Invalidate queued clicks, even on a now-hidden table.
        for planned in plan.tables:
            table = self.query_one("#" + planned.area, IssueTable)
            old_row = table.cursor_row
            old_issue = table._cursor_issue()
            table.clear(columns=True)
            for label, width in zip(_COLUMN_LABELS, widths, strict=True):
                table.add_column(label, width=width)
            table.shown = {issue.id: issue for issue, _ in planned.rows}
            self.query_one(f"#{planned.area}-heading", Static).update(planned.heading)
            for issue, cells in planned.rows:
                table.add_row(*cells, key=issue.id)
            if old_issue is not None and old_issue.id in table.shown:
                table.move_cursor(row=table.get_row_index(old_issue.id))
            elif table.row_count:
                table.move_cursor(row=old_row)
        if preferred is not None and selected is not None and not self._matches(preferred, selected):
            target = self._restore_selection(self._visible_tables(), selected, preferred)
            if target is not None and target is not preferred:
                # Preserve the order of focus requests queued before this refresh.
                target.focus()
        self.call_after_refresh(self.fit_sprint_area)
