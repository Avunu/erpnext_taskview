# Copyright (c) 2026, Avunu LLC and contributors
# For license information, please see license.txt

"""Backend API for the ERPNext Task View.

These are the main whitelisted endpoints consumed by the Vue
frontend:

``get()``
	Returns flat lists of projects and tasks.
	Accepts optional Frappe report-view filters via ``get_form_params()``.

``get_active_timers()``
	Returns all open (``to_time IS NULL``) timesheet details for the
	current user regardless of project filter.  Each row is enriched
	with ``task_subject`` and ``project_name`` so the global timer dock
	can render without additional round-trips.

``get_task_descriptions(tasks)``
	Returns the given tasks' descriptions converted to Markdown, for the
	"Copy as Markdown" button and Ctrl+C.

``get_row_detail(doctype, name)`` / ``update_row(doctype, name, values)``
	Read and save the description, dates, estimate and priority shown in
	a tree row's expandable panel.

``save_doc(payload)``
	Accepts a JSON-serialised :class:`SaveDocRequest` and routes the
	enclosed document to the appropriate handler based on its ``doctype``
	discriminator:

	- ``"Project"``  → :func:`_save_project`
	- ``"Task"``     → :func:`_save_task`
	- ``"Timesheet Detail"`` → :func:`_save_timesheet_detail`

	After every mutation the endpoint returns a fresh ``get()`` response
	so the frontend can rebuild the tree with current data.

Design principles
-----------------
- **Flat data, no tree building**: the backend returns raw doc lists;
  the Vue frontend assembles the tree and derives all UI state.
- **Field-driven actions**: timer operations (start / pause / resume /
  stop / manual log) are inferred from the fields present on the
  :class:`TimesheetDetailDoc` payload — no separate action enum.
- **Single round-trip mutations**: every ``save_doc`` call returns a
  complete snapshot, so the frontend never needs a follow-up ``get()``.
"""

import datetime
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, cast

import frappe
from erpnext.projects.doctype.project.project import Project
from erpnext.projects.doctype.task.task import Task
from erpnext.projects.doctype.timesheet.timesheet import Timesheet
from frappe import _
from frappe.core.utils import html2text
from frappe.desk.reportview import get_form_params
from frappe.query_builder import DocType, Table
from frappe.query_builder.functions import Max
from frappe.types.frappedict import _dict
from frappe.utils.data import (
	convert_utc_to_system_timezone,
	expand_relative_urls,
	flt,
	get_datetime,
	getdate,
)
from pypika.enums import Order
from pypika.terms import Case, Criterion

from .budget import compute_budgets
from .custom.timesheet_detail import TimesheetDetail
from .models import (
	ActiveTimerDoc,
	ActiveTimersResponse,
	CreatePinnedTaskResponse,
	GetResponse,
	ProjectDoc,
	RowDetail,
	SaveDocRequest,
	SaveDocResponse,
	TaskDescriptions,
	TaskDoc,
	TimesheetDetailDoc,
	UpdateRowResponse,
)

# ─────────────────────────────────────────────────────────────
#  Helpers
# ─────────────────────────────────────────────────────────────


def _naive_dt(val: datetime.datetime | str | None) -> datetime.datetime | None:
	"""Parse a datetime value into a naive datetime in the system time zone.

	Frappe stores all datetimes as naive values in the system time zone
	(System Settings), but the frontend sends ISO strings with ``Z`` (UTC)
	suffixes.  Mixing tz-aware and naive datetimes causes arithmetic errors,
	and dropping the offset without converting shifts the time by the
	zone's UTC offset.

	This helper converts any input through ``get_datetime()``, moves an
	aware value into the system time zone and then strips the ``tzinfo``,
	so the result is always a naive datetime comparable with DB-loaded
	values.  A naive input is taken as system time already.
	"""
	if val is None:
		return None
	dt = get_datetime(val)
	assert isinstance(dt, datetime.datetime)
	if dt.tzinfo is not None:
		dt = convert_utc_to_system_timezone(dt)
	return dt.replace(tzinfo=None)


_PROJECT_SORT_FIELDS = frozenset({"idx", "creation", "modified", "project_name", "status", "customer"})
_TASK_SORT_FIELDS = frozenset({"idx", "creation", "modified", "subject", "status", "priority"})


def _parse_sort(form_params: _dict) -> tuple[str, Order]:
	"""Extract (field_name, Order) from the list view's form params.

	Handles two sources:
	- ``sort_by`` / ``sort_order`` sent by our own ``getFormParams()``.
	- ``order_by`` SQL string sent by Frappe's ListView, e.g.
		``'`tabProject`.`creation` desc, `tabProject`.`name` desc'``.

	Defaults to ``("idx", Order.asc)``.
	"""
	if form_params.get("sort_by"):
		direction = Order.desc if (form_params.get("sort_order") or "asc").lower() == "desc" else Order.asc
		return str(form_params.sort_by), direction

	order_by = form_params.get("order_by")
	if order_by:
		first = order_by.split(",")[0].strip()
		if "." in first:
			first = first.split(".", 1)[1]
		parts = first.split()
		if parts:
			fieldname = parts[0].strip("`")
			direction = Order.desc if len(parts) >= 2 and parts[1].lower() == "desc" else Order.asc
			return fieldname, direction

	return "idx", Order.asc


def _filter_criterion(table: Table, filter_tuple: list) -> Criterion:
	"""Translate a single Frappe filter tuple into a PyPika criterion.

	Frappe list-view filters arrive as four-element tuples::

	[doctype, fieldname, operator, value]

	This function translates the operator string into the corresponding
	PyPika criterion.

	Supported operators: ``=``, ``!=``, ``like``, ``not like``, ``in``,
	``not in``, ``>``, ``<``, ``>=``, ``<=``, ``between``, ``is``
	(set / not set).

	Args:
		table: The PyPika table reference to resolve field names against.
		filter_tuple: A ``[doctype, field, op, value]`` list from the
			Frappe report-view params.

	Returns:
		The criterion for the filter.

	Raises:
		frappe.ValidationError: If the operator is unsupported.
	"""
	_doctype, fieldname, operator, value = filter_tuple
	field = table[fieldname]

	match operator.lower().strip():
		case "=":
			return field == value
		case "!=":
			return field != value
		case "like":
			return field.like(value)
		case "not like":
			return field.not_like(value)
		case "in":
			return field.isin(value if isinstance(value, (list, tuple, set)) else [value])
		case "not in":
			return field.notin(value if isinstance(value, (list, tuple, set)) else [value])
		case ">":
			return field > value
		case "<":
			return field < value
		case ">=":
			return field >= value
		case "<=":
			return field <= value
		case "between":
			return field.between(value[0], value[1])
		case "is":
			if value and str(value).lower() == "set":
				return field.isnotnull()
			return field.isnull()
		case _:
			frappe.throw(f"Unsupported filter operator: {operator}")
			raise AssertionError  # frappe.throw always raises


def _apply_filter(query: Any, table: Table, filter_tuple: list) -> Any:
	"""Append a single Frappe filter tuple to a PyPika query's ``WHERE`` clause.

	See :func:`_filter_criterion` for the supported operators.
	"""
	return query.where(_filter_criterion(table, filter_tuple))


_CLOSED_TASK_STATUSES = ("Completed", "Cancelled")

# The two match types the list's text boxes offer: Equals and Like.
_NAME_SEARCH_OPERATORS = frozenset({"=", "like"})


def _split_name_search(filters: list) -> tuple[list, list]:
	"""Split the Project list's filters into the name search and the rest.

	On the Project list, Task View labels the box for the title field
	(``project_name``) **Name** and matches it against task subjects as well
	as project names.  An Equals or Like filter on ``project_name`` is that
	search; any other operator stays a plain filter on the project.

	Args:
		filters: The Project list's ``[doctype, field, op, value]`` filters.

	Returns:
		The name search filters, then the other filters.
	"""
	name_search: list = []
	others: list = []
	for f in filters:
		is_name_search = f[1] == "project_name" and str(f[2]).lower().strip() in _NAME_SEARCH_OPERATORS
		(name_search if is_name_search else others).append(f)
	return name_search, others


def _task_ancestors(Tasks: Table, project_names: list[str], matching: Criterion) -> list[str]:
	"""Names of the tasks above the ``matching`` ones that do not match themselves.

	The tree is assembled from ``parent_task`` links, and a task whose parent is
	missing from the response has nowhere to attach and is dropped.  Filtering
	tasks (by subject, say) therefore has to bring along the chain of parents
	of every match, or nested matches never show.

	Args:
		Tasks: The ``Task`` table.
		project_names: The projects in the response; only their tasks are searched.
		matching: The criterion the matched tasks satisfy.

	Returns:
		The ancestors' names, every level up to the root tasks.
	"""
	if not project_names:
		return []

	matched = (
		frappe.qb.from_(Tasks)
		.select(Tasks.name, Tasks.parent_task)
		.where(Tasks.docstatus == 0)
		.where(Tasks.project.isin(project_names))
		.where(matching)
	).run(as_dict=True)

	known = {r["name"] for r in matched}  # an ancestor that matches on its own needs no fetching
	ancestors: list[str] = []
	frontier = {r["parent_task"] for r in matched if r["parent_task"]} - known
	while frontier:
		ancestors.extend(frontier)
		known |= frontier
		above = frappe.qb.from_(Tasks).select(Tasks.parent_task).where(Tasks.name.isin(list(frontier)))
		frontier = {r["parent_task"] for r in above.run(as_dict=True) if r["parent_task"]} - known
	return ancestors


# ─────────────────────────────────────────────────────────────
#  GET — flat lists of projects, tasks, and timesheet details
# ─────────────────────────────────────────────────────────────


def _snapshot(form_params: str | dict | None = None) -> dict[str, Any]:
	"""Fetch projects and tasks as flat lists.

	Executes two PyPika queries:

	1. **Projects** — all non-cancelled projects, optionally filtered by
		``get_form_params()`` when the list-view doctype is ``"Project"``.
		There the Name box (``project_name``) also searches task subjects:
		see :func:`_split_name_search`.
	2. **Tasks** — all non-cancelled tasks belonging to the matched
		projects, ordered by nested-set ``lft`` so the tree can be
		reconstructed via a single parent-key pass.  The current user's
		pinned tasks without a project are included too; the tree skips
		them and the Pinned view lists them.

	Timer state is served separately by :func:`get_active_timers` and
	managed by the global timer store on the frontend.

	Returns:
		A :class:`GetResponse` with two flat lists.
	"""
	if not form_params:
		form_params = get_form_params()
	if isinstance(form_params, str):
		form_params = json.loads(form_params)
	if isinstance(form_params, dict):
		form_params = _dict(form_params)

	assert isinstance(form_params, _dict), "Invalid arguments"

	Projects = cast(Table, DocType("Project"))
	Tasks = cast(Table, DocType("Task"))
	TD = cast(Table, DocType("ToDo"))

	# ── Projects ──────────────────────────────────────────────
	pq = (
		frappe.qb.from_(Projects)
		.select(
			Projects.name,
			Projects.project_name,
			Projects.status,
			Projects.idx,
			Projects.customer,
			Projects.creation,
			Projects.modified,
		)
		.where(Projects.docstatus == 0)
	)

	p_sort_field, p_order = _parse_sort(form_params)
	pq = pq.orderby(
		Projects[p_sort_field] if p_sort_field in _PROJECT_SORT_FIELDS else Projects.idx,
		order=p_order,
	)
	# Stable tiebreaker so equal/zero-idx rows render deterministically and the
	# manual-order anchor in _write_interleaved_idx matches what the user saw.
	pq = pq.orderby(Projects.creation, order=Order.asc)

	project_filters = (form_params.filters or []) if form_params.doctype == "Project" else []
	name_search, project_filters = _split_name_search(project_filters)
	for f in project_filters:
		pq = _apply_filter(pq, Projects, f)

	# The Name box finds a project by its own name or by the subject of one of
	# its open tasks.  Which of the two it was decides the tasks shown under it.
	subject_match: Criterion | None = None
	if name_search:
		title_match = Criterion.all([_filter_criterion(Projects, f) for f in name_search])
		subject_match = Criterion.all(
			[_filter_criterion(Tasks, ["Task", "subject", f[2], f[3]]) for f in name_search]
		)
		projects_of_matching_tasks = (
			frappe.qb.from_(Tasks)
			.select(Tasks.project)
			.where(Tasks.docstatus == 0)
			.where(Tasks.status.notin(_CLOSED_TASK_STATUSES))
			.where(subject_match)
		)
		pq = pq.where(title_match | Projects.name.isin(projects_of_matching_tasks)).select(
			Case().when(title_match, 1).else_(0).as_("title_match")
		)

	if form_params.doctype == "Task" and form_params.filters:
		for f in form_params.filters:
			fieldname = f[1] if isinstance(f, (list, tuple)) else f.get("fieldname", "")
			if fieldname == "project":
				pq = _apply_filter(
					pq,
					Projects,
					[
						f[0] if isinstance(f, (list, tuple)) else f.get("doctype", "Project"),
						"name",
						f[2] if isinstance(f, (list, tuple)) else f.get("operator", "="),
						f[3] if isinstance(f, (list, tuple)) else f.get("value", ""),
					],
				)

	projects_raw = pq.run(as_dict=True)
	project_names = [r["name"] for r in projects_raw]
	# Without a name search every project counts as found by its name and shows whole.
	found_by_name: list[str] = []
	found_by_task: list[str] = []
	for r in projects_raw:
		(found_by_name if r.pop("title_match", 1) else found_by_task).append(r["name"])
	projects = [ProjectDoc(**r) for r in projects_raw]

	# ── Tasks ─────────────────────────────────────────────────
	# Left-join ToDo to get per-user pin state in a single query.
	# The join is scoped to the current user's open pinned ToDos.
	# Also left-join Projects for project_name and self-join Tasks for parent_task_subject.
	#
	# Besides the tasks of the matched projects, the current user's own pinned
	# tasks without a project are included: the Pinned view's quick entry
	# creates those, and they stay there until they are given a project.
	unfiled_pin = ((Tasks.project.isnull()) | (Tasks.project == "")) & TD.name.isnotnull()
	task_scope = (Tasks.project.isin(project_names) | unfiled_pin) if project_names else unfiled_pin
	ParentTask = cast(Table, Tasks.as_("parent_task_tbl"))
	tq = (
		frappe.qb.from_(Tasks)
		.left_join(TD)
		.on(
			(TD.reference_type == "Task")
			& (TD.reference_name == Tasks.name)
			& (TD.allocated_to == frappe.session.user)
			& (TD.status == "Open")
			& (TD.pin == 1)
		)
		.left_join(Projects)
		.on(Projects.name == Tasks.project)
		.left_join(ParentTask)
		.on(ParentTask.name == Tasks.parent_task)
		.select(
			Tasks.name,
			Tasks.subject,
			Tasks.project,
			Projects.project_name,
			Projects.customer,
			Tasks.parent_task,
			ParentTask.subject.as_("parent_task_subject"),
			Tasks.status,
			Tasks.is_group,
			Tasks.priority,
			Tasks.idx,
			Tasks.creation,
			Tasks.modified,
			Tasks._assign,
			TD.name.as_("todo_name"),
			TD.idx.as_("pin_idx"),
		)
		.where(Tasks.docstatus == 0)
		.where(task_scope)
	)

	t_sort_field, t_order = _parse_sort(form_params)
	tq = tq.orderby(
		Tasks[t_sort_field] if t_sort_field in _TASK_SORT_FIELDS else Tasks.lft,
		order=t_order,
	)
	# Stable tiebreaker so equal/zero-idx rows render deterministically and the
	# manual-order anchor in _write_interleaved_idx matches what the user saw.
	tq = tq.orderby(Tasks.creation, order=Order.asc)

	task_filters = (form_params.filters or []) if form_params.doctype == "Task" else []
	criteria = [_filter_criterion(Tasks, f) for f in task_filters]

	# Hide closed tasks unless the user explicitly filters by status
	has_status_filter = any(
		(f[1] if isinstance(f, (list, tuple)) else f.get("fieldname", "")) == "status" for f in task_filters
	)
	if not has_status_filter:
		criteria.append(Tasks.status.notin(_CLOSED_TASK_STATUSES))
	matching = Criterion.all(criteria)

	# A filtered task is shown under its parents, which need not match the filter
	# themselves (a subject search finds "Hosting", not the phases above it).  A
	# project filter takes whole projects, parents included, so it needs no help.
	if any(f[1] != "project" for f in task_filters) and (
		ancestors := _task_ancestors(Tasks, project_names, matching)
	):
		matching |= Tasks.name.isin(ancestors)

	# The Name box on the Project list: a project found by its own name shows all
	# its tasks, and one found by its tasks shows the matching ones under their
	# parents, as a subject filter on the Task list does.
	if subject_match is not None:
		ancestors = _task_ancestors(Tasks, found_by_task, matching & subject_match)
		shown = (subject_match | Tasks.project.isin(found_by_name)) if found_by_name else subject_match
		matching &= shown
		if ancestors:
			matching |= Tasks.name.isin(ancestors)
	tq = tq.where(matching)

	tasks = [TaskDoc(**r) for r in tq.run(as_dict=True)]

	# ── Budgets ───────────────────────────────────────────────
	# Rolled up over *all* tasks of these projects (including the hidden
	# Completed ones).  The user's own open timers are left out: the frontend
	# adds them live so the meters tick while a timer runs.
	budgets = compute_budgets(project_names, exclude_open_owner=frappe.session.user)
	for doc, budget in [
		*((p, budgets.projects.get(p.name)) for p in projects),
		*((t, budgets.tasks.get(t.name)) for t in tasks),
	]:
		if budget:
			doc.budget_hours = budget.budget_hours
			doc.logged_hours = budget.logged_hours
			doc.budget_source = budget.source

	return GetResponse(
		projects=projects,
		tasks=tasks,
	).model_dump()


@frappe.whitelist()
@frappe.read_only()
def get(form_params: str | dict | None = None) -> dict[str, Any]:
	"""Fetch projects and tasks as flat lists: :func:`_snapshot`, read from a replica when one is set.

	The mutating endpoints return :func:`_snapshot` directly instead, so that
	their snapshot is read in the same transaction as the write, on the primary.
	"""
	return _snapshot(form_params)


# ─────────────────────────────────────────────────────────────
#  GET_ACTIVE_TIMERS — all open timers for the current user
# ─────────────────────────────────────────────────────────────


@frappe.whitelist()
@frappe.read_only()
def get_active_timers() -> dict[str, Any]:
	"""Fetch all open timesheet details for the current user.

	Unlike :func:`get`, this endpoint is not filtered by the list-view's
	project selection — it returns **every** open timer (``to_time IS NULL``)
	owned by the current session user.  Each row is enriched with
	``task_subject`` and ``project_name`` so the floating timer dock can
	display them without additional round-trips.

	Returns:
		An :class:`ActiveTimersResponse` containing enriched timer rows.
	"""
	TD = cast(Table, DocType("Timesheet Detail"))
	Tasks = cast(Table, DocType("Task"))
	Projects = cast(Table, DocType("Project"))

	rows = (
		frappe.qb.from_(TD)
		.left_join(Tasks)
		.on(TD.task == Tasks.name)
		.left_join(Projects)
		.on(TD.project == Projects.name)
		.select(
			TD.name,
			TD.parent,
			TD.project,
			TD.task,
			Tasks.subject.as_("task_subject"),
			Projects.project_name,
			Projects.customer,
			TD.from_time,
			TD.to_time,
			TD.hours,
			TD.paused,
			TD.start_time,
			TD.paused_time_in_seconds,
			TD.description,
		)
		.where(TD.owner == frappe.session.user)
		.where(TD.to_time.isnull())
		.run(as_dict=True)
	)

	timers = [ActiveTimerDoc(**r) for r in rows]
	return ActiveTimersResponse(timers=timers).model_dump()


# ─────────────────────────────────────────────────────────────
#  GET_TASK_DESCRIPTIONS — descriptions as Markdown, for copying
# ─────────────────────────────────────────────────────────────


def _description_to_markdown(html: str | None) -> str:
	"""Convert a Text Editor description to Markdown, or ``""`` if it is empty.

	Relative URLs (``/files/...`` images and links) are made absolute first,
	so they still resolve once the Markdown is pasted somewhere else.  Line
	wrapping is off: the copy is pasted into editors that wrap for themselves.
	"""
	if not html:
		return ""
	markdown = html2text(expand_relative_urls(html), wrap=False)
	return re.sub(r"\n{3,}", "\n\n", markdown).strip()


@frappe.whitelist()
@frappe.read_only()
def get_task_descriptions(tasks: str | list[str]) -> dict[str, Any]:
	"""Fetch the descriptions of the given tasks as Markdown.

	Used by "Copy as Markdown": the tree already holds each task's subject
	and status, so only the descriptions are fetched, when a copy is made.
	Tasks the user may not read are left out, as are empty descriptions.

	Args:
		tasks: Task names, as a list or a JSON-encoded list.

	Returns:
		A :class:`TaskDescriptions` keyed by task name.
	"""
	names = frappe.parse_json(tasks) if isinstance(tasks, str) else tasks
	if not names:
		return TaskDescriptions().model_dump()

	rows = frappe.get_list("Task", filters={"name": ["in", names]}, fields=["name", "description"], limit=0)
	descriptions = {r.name: md for r in rows if (md := _description_to_markdown(r.description))}
	return TaskDescriptions(descriptions=descriptions).model_dump()


# ─────────────────────────────────────────────────────────────
#  ROW PANEL — details shown and edited in a tree row's expandable panel
# ─────────────────────────────────────────────────────────────

RowDoctype = Literal["Task", "Project"]

# Panel key → doc field, per doctype.  ``update_row`` accepts these keys only.
_ROW_FIELDS: dict[str, dict[str, str]] = {
	"Task": {
		"description": "description",
		"start_date": "exp_start_date",
		"end_date": "exp_end_date",
		"expected_hours": "expected_time",
		"priority": "priority",
	},
	"Project": {
		"description": "notes",
		"start_date": "expected_start_date",
		"end_date": "expected_end_date",
		"expected_hours": "budgeted_hours",
	},
}
_ROW_PROGRESS_FIELD = {"Task": "progress", "Project": "percent_complete"}
_ROW_DATE_KEYS = frozenset({"start_date", "end_date"})


def _check_row_doctype(doctype: str) -> RowDoctype:
	if doctype not in _ROW_FIELDS:
		frappe.throw(_("Only Tasks and Projects have a row panel, not {0}.").format(doctype))
	return cast(RowDoctype, doctype)


def _iso_date(value: datetime.date | str | None) -> str | None:
	date = getdate(value) if value else None
	return date.isoformat() if date else None


def _row_detail(doctype: RowDoctype, name: str) -> RowDetail:
	fields = _ROW_FIELDS[doctype]
	progress_field = _ROW_PROGRESS_FIELD[doctype]
	row = frappe.db.get_value(doctype, name, [*fields.values(), progress_field], as_dict=True)
	if not row:
		raise frappe.DoesNotExistError(_("{0} {1} not found").format(_(doctype), name))
	expected = row.get(fields["expected_hours"])
	progress = row.get(progress_field)
	return RowDetail(
		doctype=doctype,
		name=name,
		description=row.get(fields["description"]) or None,
		start_date=_iso_date(row.get(fields["start_date"])),
		end_date=_iso_date(row.get(fields["end_date"])),
		expected_hours=None if expected is None else flt(expected),
		priority=row.get("priority") if doctype == "Task" else None,
		progress=None if progress is None else flt(progress),
		can_write=bool(frappe.has_permission(doctype, "write", name)),
	)


@frappe.whitelist()
@frappe.read_only()
def get_row_detail(doctype: str, name: str) -> dict[str, Any]:
	"""Fetch what a tree row's expandable panel shows for a Task or Project.

	Fetched lazily, when the panel opens: the tree itself carries no
	descriptions or dates.

	Args:
		doctype: ``"Task"`` or ``"Project"``.
		name: The doc's name.

	Returns:
		A :class:`RowDetail`.

	Raises:
		frappe.ValidationError: For any other doctype.
		frappe.PermissionError: If the user may not read the doc.
	"""
	row_doctype = _check_row_doctype(doctype)
	frappe.has_permission(row_doctype, "read", name, throw=True)
	return _row_detail(row_doctype, name).model_dump()


def _row_value(doctype: RowDoctype, key: str, value: Any) -> Any:
	"""Convert one panel value to what its doc field stores; empty clears the field."""
	if value is None or value == "":
		return None
	if key in _ROW_DATE_KEYS:
		day = getdate(value)
		# Task's expected dates are Datetime fields: a panel date is midnight.
		return get_datetime(day) if doctype == "Task" else day
	if key == "expected_hours":
		return flt(value)
	return value


@frappe.whitelist(methods=["POST"])
def update_row(
	doctype: str, name: str, values: str | dict, form_params: str | dict | None = None
) -> dict[str, Any]:
	"""Save fields edited in a tree row's expandable panel.

	The doc is saved through its controller, so ERPNext's validation runs
	(an expected start after the expected end is refused, for one).

	Args:
		doctype: ``"Task"`` or ``"Project"``.
		name: The doc's name.
		values: Panel keys and their new values, as a dict or JSON: any of
			``description``, ``start_date``, ``end_date`` (``"YYYY-MM-DD"``),
			``expected_hours`` and, for Tasks, ``priority``.  An empty string
			or ``null`` clears the field, except where ERPNext derives it on
			save: a Task with an expected start and expected hours but no end
			gets end = start + hours, so clearing that end date brings the
			derived one back (the returned detail shows it).
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		An :class:`UpdateRowResponse`: a fresh snapshot, so budget meters
		reflect a changed estimate, and the saved row's :class:`RowDetail`.

	Raises:
		frappe.ValidationError: For another doctype or a key the panel does
			not edit.
		frappe.PermissionError: If the user may not write the doc.
	"""
	row_doctype = _check_row_doctype(doctype)
	changes = frappe.parse_json(values) if isinstance(values, str) else values
	if not isinstance(changes, dict):
		frappe.throw(_("Row values must be an object."))
	fields = _ROW_FIELDS[row_doctype]
	if unknown := sorted(set(changes) - set(fields)):
		frappe.throw(_("A {0} row panel cannot change: {1}").format(_(row_doctype), ", ".join(unknown)))

	doc = frappe.get_doc(row_doctype, name)
	doc.check_permission("write")
	doc.update({fields[key]: _row_value(row_doctype, key, value) for key, value in changes.items()})
	doc.save()
	return UpdateRowResponse(**_snapshot(form_params), detail=_row_detail(row_doctype, name)).model_dump()


# ── Project ───────────────────────────────────────────────────


def _reorder_projects(project_name: str, new_idx: int) -> None:
	"""Rebuild contiguous ``idx`` values for all projects after a move.

	Uses the same strategy as :func:`_reorder_siblings`:
	projects below ``new_idx`` stay put, those at or above shift up,
	and unindexed projects get appended.  The result is a dense
	1-based sequence.

	Args:
		project_name: The Frappe name of the project being repositioned.
		new_idx: The 1-based target position.
	"""
	Projects = cast(Table, DocType("Project"))

	siblings = (
		frappe.qb.from_(Projects).select(Projects.name, Projects.idx).where(Projects.docstatus == 0)
	).run(as_dict=True)

	below: list[dict] = []
	at_or_above: list[dict] = []
	unindexed: list[dict] = []

	for s in siblings:
		if s.name == project_name:
			continue
		if not s.idx:
			unindexed.append(s)
		elif s.idx < new_idx:
			below.append(s)
		else:
			at_or_above.append(s)

	below.sort(key=lambda s: s["idx"])
	at_or_above.sort(key=lambda s: s["idx"])

	final_order: list[str] = [
		*(s["name"] for s in below),
		project_name,
		*(s["name"] for s in at_or_above),
		*(s["name"] for s in unindexed),
	]

	for idx, name in enumerate(final_order, start=1):
		frappe.db.set_value("Project", name, "idx", idx)


@dataclass(frozen=True, slots=True)
class _SiblingRow:
	"""One row of a sibling group used to rebuild manual ordering.

	Mirrors the three columns selected for a reorder.  ``idx`` is ``0``/``None``
	for rows never positioned via a drag; ``creation`` is the deterministic
	tiebreaker that makes the reconstructed order match what the user saw.
	"""

	name: str
	idx: int | None
	creation: datetime.datetime


def _write_interleaved_idx(
	doctype: Literal["Task", "Project"],
	rows: list[_SiblingRow],
	ordered_visible_names: list[str],
) -> None:
	"""Write dense 1-based ``idx`` from an explicit visible order.

	``rows`` is the *full* sibling group (each dict carrying ``name``, ``idx``,
	``creation``).  ``ordered_visible_names`` is the subset the frontend can
	see, in the desired order.  Hidden rows (present in ``rows`` but not named)
	are re-anchored immediately after the visible row they currently follow, so
	completed / filtered siblings keep their position relative to visible ones.

	The current order is reconstructed exactly as :func:`get` sorts — ``idx``
	ascending (``0``/``NULL`` first) then ``creation`` — so the anchor matches
	what the user saw on screen.  The result is a dense, gap-free sequence with
	the visible rows in the requested order.

	Args:
		doctype: ``"Task"`` or ``"Project"``.
		rows: Full sibling group as :class:`_SiblingRow` objects.
		ordered_visible_names: Visible names in the desired display order.
	"""
	rows = sorted(rows, key=lambda r: (r.idx or 0, r.creation))
	in_group = {r.name for r in rows}
	visible_set = set(ordered_visible_names)

	# Attach each hidden row to its nearest visible predecessor.
	leading_hidden: list[str] = []
	attach: dict[str, list[str]] = {}
	last_visible: str | None = None
	for r in rows:
		if r.name in visible_set:
			last_visible = r.name
		elif last_visible is None:
			leading_hidden.append(r.name)
		else:
			attach.setdefault(last_visible, []).append(r.name)

	final: list[str] = list(leading_hidden)
	for name in ordered_visible_names:
		if name not in in_group:  # drop stale names (e.g. concurrent reparent)
			continue
		final.append(name)
		final.extend(attach.get(name, []))

	for idx, name in enumerate(final, start=1):
		frappe.db.set_value(doctype, name, "idx", idx)


def _apply_project_order(ordered_visible_names: list[str]) -> None:
	"""Persist an explicit project ordering captured by the frontend.

	Writes a dense, gap-free 1-based ``idx`` from the exact order the user
	sees, rather than reconstructing it from stored ``idx`` values.  Projects
	form a single global group, so the only "hidden" rows are projects the
	current filters excluded; those are interleaved after the visible project
	they currently follow so nothing is lost or reshuffled.

	Args:
		ordered_visible_names: Project names in the desired display order.
	"""
	Projects = cast(Table, DocType("Project"))

	rows = [
		_SiblingRow(**r)
		for r in (
			frappe.qb.from_(Projects)
			.select(Projects.name, Projects.idx, Projects.creation)
			.where(Projects.docstatus == 0)
		).run(as_dict=True)
	]
	_write_interleaved_idx("Project", rows, ordered_visible_names)


def _save_project(doc: ProjectDoc, form_params: _dict | None, sibling_order: list[str] | None = None) -> None:
	"""Insert or update a Project.

	Insert/update is determined by the presence of ``doc.name``:

	- **Has name** → update ``project_name`` and ``status`` via
		``frappe.db.set_value``.
	- **No name** → insert a new Project document.

	Args:
		doc: Validated :class:`ProjectDoc` from the request payload.
	"""
	if doc.name:
		# Written with set_value, which checks no permission on its own.
		frappe.has_permission("Project", "write", doc.name, throw=True)
		frappe.db.set_value(
			"Project",
			doc.name,
			{
				"project_name": doc.project_name,
				"status": doc.status,
			},
		)
		if sibling_order:
			_apply_project_order(sibling_order)
		elif doc.idx is not None:
			_reorder_projects(doc.name, doc.idx)
	else:
		customer = None
		if form_params and form_params.get("doctype") == "Project":
			for f in form_params.get("filters") or []:
				# filter tuple: [doctype, fieldname, op, value]
				if isinstance(f, (list, tuple)) and len(f) >= 4 and f[1] == "customer":
					customer = f[3]
					break
		frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": doc.project_name,
				"status": doc.status,
				"customer": customer,
			}
		).insert()


def _check_task_write(*tasks: str | None) -> None:
	"""Refuse unless the user may write every one of ``tasks``.

	The Task route of :func:`save_doc` writes with ``frappe.db.set_value``,
	which checks no permission, so it checks Task write here first.
	"""
	for task in tasks:
		if task:
			frappe.has_permission("Task", "write", task, throw=True)


def _update_children_project(children: list[TaskDoc], project: str) -> None:
	"""Bulk-update the ``project`` field on descendant tasks.

	Called after a drag-reparent when the dragged task moved to a
	different project.  Each child with a valid ``name`` gets its
	``project`` field set to the new value.

	Args:
		children: Flat list of descendant :class:`TaskDoc` models.
		project: The new project name to assign.
	"""
	for child in children:
		if child.name:
			frappe.db.set_value("Task", child.name, {"project": project})


def _reorder_siblings(
	task_name: str,
	parent_task: str | None,
	project: str,
	new_idx: int,
) -> None:
	"""Rebuild contiguous ``idx`` values for all siblings after a move.

	Strategy:
	1. Place the moved task at ``new_idx``.
	2. All other siblings with a valid (non-zero, non-null) ``idx``
		**below** ``new_idx`` are left at their current positions.
	3. All other siblings with ``idx >= new_idx`` are shifted up by one
		to make room, then compacted to remove gaps.
	4. Siblings with ``idx`` of ``0`` or ``NULL`` are assigned
		incrementing values above the current maximum.

	The end result is a dense, gap-free 1-based sequence for the entire
	sibling set.

	Args:
		task_name: The Frappe name of the task being repositioned.
		parent_task: The (new) parent task name, or ``None`` for project-root tasks.
		project: The project the task belongs to.
		new_idx: The 1-based target sibling position.
	"""
	Tasks = cast(Table, DocType("Task"))

	# Build the base sibling filter
	base_q = frappe.qb.from_(Tasks).where(Tasks.project == project).where(Tasks.docstatus == 0)
	if parent_task:
		base_q = base_q.where(Tasks.parent_task == parent_task)
	else:
		base_q = base_q.where((Tasks.parent_task.isnull()) | (Tasks.parent_task == ""))

	# Fetch all siblings: name, idx
	siblings = (base_q.select(Tasks.name, Tasks.idx)).run(as_dict=True)

	# Split into: the moved task, indexed siblings, unindexed siblings
	below: list[dict] = []  # idx < new_idx, keep as-is
	at_or_above: list[dict] = []  # idx >= new_idx, need shifting
	unindexed: list[dict] = []  # idx is 0 or NULL

	for s in siblings:
		if s.name == task_name:
			continue
		if not s.idx:
			unindexed.append(s)
		elif s.idx < new_idx:
			below.append(s)
		else:
			at_or_above.append(s)

	# Sort each group by current idx for stable ordering
	below.sort(key=lambda s: s["idx"])
	at_or_above.sort(key=lambda s: s["idx"])

	# Build the final ordering: below + moved task + at_or_above + unindexed
	final_order: list[str] = [
		*(s["name"] for s in below),
		task_name,
		*(s["name"] for s in at_or_above),
		*(s["name"] for s in unindexed),
	]

	# Write contiguous 1-based idx values
	for idx, name in enumerate(final_order, start=1):
		frappe.db.set_value("Task", name, "idx", idx)


def _apply_sibling_order(
	project: str,
	parent_task: str | None,
	ordered_visible_names: list[str],
) -> None:
	"""Persist an explicit sibling ordering captured by the frontend.

	The authoritative order is the list of visible node names the user sees
	after a drag, not a value reconstructed from stored ``idx``.  The full
	sibling group (same ``project`` + ``parent_task``) is fetched so hidden
	siblings — Completed/Cancelled tasks, or tasks filtered out by the
	"My Tasks" view — are re-anchored after the visible row they currently
	follow rather than lost.  See :func:`_write_interleaved_idx`.

	Args:
		project: The project the sibling group belongs to.
		parent_task: The (new) parent task name, or ``None`` for project-root tasks.
		ordered_visible_names: Visible task names in the desired display order.
	"""
	Tasks = cast(Table, DocType("Task"))

	base_q = (
		frappe.qb.from_(Tasks)
		.select(Tasks.name, Tasks.idx, Tasks.creation)
		.where(Tasks.project == project)
		.where(Tasks.docstatus == 0)
	)
	if parent_task:
		base_q = base_q.where(Tasks.parent_task == parent_task)
	else:
		base_q = base_q.where((Tasks.parent_task.isnull()) | (Tasks.parent_task == ""))

	rows = [_SiblingRow(**r) for r in base_q.run(as_dict=True)]
	_write_interleaved_idx("Task", rows, ordered_visible_names)


# ── Task ──────────────────────────────────────────────────────


def _assign_to_current_user(task: str) -> None:
	"""Self-assign a Task to the current user via Frappe's ToDo mechanism.

	Used when a task is created from the "My Tasks" view so it satisfies the
	assigned-to-me filter immediately instead of vanishing on the next rebuild.
	Uses ``frappe.desk.form.assign_to.add`` so the Task's ``_assign`` field is
	maintained consistently with the assign/unassign endpoints.

	Args:
		task: The Frappe name of the freshly-inserted Task.
	"""
	from frappe.desk.form.assign_to import add as assign_add

	assign_add(
		{
			"doctype": "Task",
			"name": task,
			"assign_to": json.dumps([frappe.session.user]),
		}
	)


def _save_task(
	doc: TaskDoc,
	children: list[TaskDoc] | None = None,
	sibling_order: list[str] | None = None,
	assign_to_me: bool = False,
) -> None:
	"""Insert or update a Task, with optional descendant reparenting.

	Insert/update is determined by the presence of ``doc.name``.

	When ``children`` is provided (typically during a drag operation) the
	``project`` field on every descendant is bulk-updated via
	:func:`_update_children_project`.

	Side effects:
		- If the Task has a ``parent_task``, that parent's ``is_group``
			flag is set to ``1``.
		- Descendant tasks have their ``project`` field updated when
			``children`` is provided and the project has changed.

	Args:
		doc: Validated :class:`TaskDoc` from the request payload.
		children: Flat list of descendant tasks whose ``project`` field
			should be updated.  ``None`` for non-drag operations.
	"""
	if doc.name:
		_check_task_write(doc.name, doc.parent_task, *(child.name for child in children or []))
		if doc.project:
			frappe.has_permission("Project", "read", doc.project, throw=True)
		update_fields: dict[str, Any] = {}
		for field in ("subject", "project", "status", "is_group", "priority"):
			val = getattr(doc, field)
			if val is not None:
				update_fields[field] = val

		# parent_task must always be written when present — None means "clear it"
		# (moving a task to project-root level).  The default is also None, but
		# drag operations always supply idx, so we use that as the sentinel.
		if doc.idx is not None or children is not None:
			update_fields["parent_task"] = doc.parent_task  # may be None — that's intentional

		# If reparenting to a task parent, ensure new parent has is_group=1
		if doc.parent_task:
			frappe.db.set_value("Task", doc.parent_task, {"is_group": 1})

		# If project changed, update descendant tasks
		if children and doc.project:
			_update_children_project(children, doc.project)

		frappe.db.set_value("Task", doc.name, update_fields)

		# Reorder siblings when a drag operation supplies a target position.
		# Prefer the explicit visible order the frontend captured; fall back to
		# idx-based reconstruction only when no order list was sent.
		if doc.project and sibling_order:
			_apply_sibling_order(doc.project, doc.parent_task, sibling_order)
		elif doc.idx is not None and doc.project:
			_reorder_siblings(doc.name, doc.parent_task, doc.project, doc.idx)
	else:
		new_doc: dict[str, Any] = {
			"doctype": "Task",
			"subject": doc.subject,
			"project": doc.project,
			"status": doc.status,
			"priority": doc.priority,
		}
		if doc.parent_task:
			_check_task_write(doc.parent_task)
			new_doc["parent_task"] = doc.parent_task
			frappe.db.set_value("Task", doc.parent_task, "is_group", 1)
		if doc.idx:
			new_doc["idx"] = doc.idx
		inserted = frappe.get_doc(new_doc).insert()
		assert inserted.name, "Task was not named on insert"
		if assign_to_me:
			_assign_to_current_user(inserted.name)


def _pause_running_timers(*, exclude_task: str | None = None) -> None:
	"""Pause all non-paused open timers for the current user.

	Ensures at most one timer is running at any time.  Called before
	starting or resuming a timer so the backend is the single authority
	for the one-running-timer invariant.

	Args:
		exclude_task: If given, skip the timer on this task (the one about
			to be started/resumed).
	"""
	TD = cast(Table, DocType("Timesheet Detail"))
	TS = cast(Table, DocType("Timesheet"))

	running = (
		frappe.qb.from_(TD)
		.join(TS)
		.on(TD.parent == TS.name)
		.select(TD.name, TD.start_time, TD.paused_time_in_seconds)
		.where(TS.owner == frappe.session.user)
		.where(TD.to_time.isnull())
		.where(TD.paused == 0)
	).run(as_dict=True)

	now = get_datetime()
	assert isinstance(now, datetime.datetime)

	for row in running:
		if exclude_task:
			# Look up the task for this detail to check exclusion
			task_name = frappe.db.get_value("Timesheet Detail", row.name, "task")
			if task_name == exclude_task:
				continue
		detail = cast(TimesheetDetail, frappe.get_doc("Timesheet Detail", row.name))
		start_time = _naive_dt(detail.start_time)
		if start_time:
			detail.paused_time_in_seconds = int(
				(detail.paused_time_in_seconds or 0) + (now - start_time).total_seconds()
			)
		detail.paused = True
		detail.save(ignore_permissions=True)


def _find_existing_timesheet(employee: str | None, project: str) -> str | None:
	"""Find a draft Timesheet to append new time logs to.

	If any app registers a ``taskview_find_timesheet`` hook, the **last**
	registered callable is invoked and its return value is used (standard
	Frappe last-wins convention).  This lets downstream apps enforce
	policies such as "one timesheet per calendar month per project".

	When no hook is registered the default behaviour is to return any
	draft Timesheet that matches the *employee + project* pair.

	Hook signature::
		my_find_timesheet(employee: str, project: str) -> str | None: ...

	Args:
		employee: The Employee document name.
		project: The Frappe Project name.

	Returns:
		The Timesheet ``name`` to reuse, or ``None`` to create a new one.
	"""
	hooks = frappe.get_hooks("taskview_find_timesheet")
	if hooks:
		# The dotted path comes from an installed app's hooks.py, never from the request.
		# nosemgrep: frappe-codeinjection-eval
		return frappe.call(hooks[-1], employee=employee, project=project)

	result = frappe.db.exists("Timesheet", {"employee": employee, "docstatus": 0, "parent_project": project})
	return str(result) if result else None


def _current_employee() -> str | None:
	"""The Employee whose **User ID** is the current user, if any."""
	return cast(str | None, frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name"))


def _check_timer_access(project: str | None, task: str | None, *, task_in_project: bool = False) -> None:
	"""Refuse a timer or time log on a task the user may not work on.

	Timesheet rows are written with ``ignore_permissions`` (the row is a
	child of the Timesheet and carries the timer's state), so the permission
	that matters is checked here first: the user must be able to read the
	Project and write the Task.  These are the permissions the desk Task View
	already needs to show and change the task.

	With ``task_in_project`` (a new row, or a stopped timer moved to another
	task) the Task must also belong to the Project.  The two permissions are
	checked separately, so without this a user could book time on a Project
	they may only read through a Task of another Project (or of none) that
	they may write.  A row saved on its own skips ERPNext's Timesheet
	validation, which would otherwise catch this.  An existing row keeps its
	own pair, since a task can move to another project after time is logged.
	"""
	if not project:
		frappe.throw(_("Choose a project for this task before logging time"))
	if not task:
		frappe.throw(_("Choose a task to log time on"))
	frappe.has_permission("Project", "read", project, throw=True)
	frappe.has_permission("Task", "write", task, throw=True)
	if task_in_project and frappe.db.get_value("Task", task, "project") != project:
		frappe.throw(_("Task {0} does not belong to Project {1}").format(task, project))


def _check_timesheet_access(timesheet: Timesheet, employee: str | None = None) -> None:
	"""Refuse a write to a Timesheet the user may not change.

	A Timesheet for the user's own Employee, or one the user created, is
	always theirs to add to: ERPNext gives the Employee role create and write
	on Timesheet for this, and the app creates the user's draft Timesheet for
	them.  Any other Timesheet (one a ``taskview_find_timesheet`` hook chose,
	or another person's timer) needs ERPNext's own create or write permission
	on it, user permissions included.
	"""
	if timesheet.docstatus != 0:
		# ERPNext refuses most changes to a submitted Timesheet on its own, but
		# deleting a row (or the whole Timesheet) of a cancelled one is not.
		frappe.throw(_("Timesheet {0} is not a draft").format(timesheet.name))
	if employee and timesheet.employee == employee:
		return
	if not timesheet.is_new() and timesheet.owner == frappe.session.user:
		return
	ptype = "create" if timesheet.is_new() else "write"
	frappe.has_permission("Timesheet", ptype, doc=timesheet, throw=True)


def _get_or_create_timesheet_detail(
	project: str, task: str, description: str = "", reuse_open: bool = True
) -> TimesheetDetail:
	"""Find an open Timesheet Detail or create a new one.

	Looks for an existing row with ``to_time IS NULL`` for the given
	project/task combination owned by the current user.  If none exists,
	appends a new row to the current user's draft Timesheet (creating the
	Timesheet itself if necessary).

	Args:
		project: The Frappe Project name.
		task: The Frappe Task name.
		description: Optional initial description for the new row.
		reuse_open: Return the user's open (timer) row for the task when
			there is one.  A manual log passes ``False`` so that it never
			takes over a running or paused timer.

	Returns:
		A :class:`TimesheetDetail` document ready for field assignment
		and ``save()``.
	"""
	# Scope lookup to current user's timesheets only
	TD = cast(Table, DocType("Timesheet Detail"))
	TS = cast(Table, DocType("Timesheet"))
	existing = (
		(
			frappe.qb.from_(TD)
			.join(TS)
			.on(TD.parent == TS.name)
			.select(TD.name)
			.where(TS.owner == frappe.session.user)
			.where(TD.project == project)
			.where(TD.task == task)
			.where(TD.to_time.isnull())
			.limit(1)
		).run(pluck="name")
		if reuse_open
		else []
	)
	employee_name = _current_employee()

	if existing:
		detail = cast(TimesheetDetail, frappe.get_doc("Timesheet Detail", existing[0]))
		_check_timesheet_access(cast(Timesheet, frappe.get_doc("Timesheet", detail.parent)), employee_name)
		return detail

	existing_timesheet = _find_existing_timesheet(employee_name, project)

	if existing_timesheet:
		timesheet = cast(Timesheet, frappe.get_doc("Timesheet", str(existing_timesheet)))
	else:
		timesheet = cast(Timesheet, frappe.new_doc("Timesheet"))
		timesheet.doctype = "Timesheet"
		timesheet.employee = employee_name
		timesheet.parent_project = project
		timesheet.customer = cast(str | None, frappe.db.get_value("Project", project, "customer"))

	_check_timesheet_access(timesheet, employee_name)

	timesheet.append(
		"time_logs",
		{
			"project": project,
			"task": task,
			"description": description,
		},
	)

	if existing_timesheet:
		timesheet.save(ignore_permissions=True)
	else:
		timesheet.insert(ignore_permissions=True)

	last_log = timesheet.time_logs[-1]
	assert last_log.name, "Timesheet Detail was not created"
	return cast(TimesheetDetail, frappe.get_doc("Timesheet Detail", last_log.name))


# ── Timesheet Detail ─────────────────────────────────────────


def _complete_task(detail: TimesheetDetail) -> str | None:
	"""Mark a stopped or manually logged row complete, and complete its task.

	A task with subtasks that are not Completed stays open: the row is
	logged without ``completed`` and the returned notice says why.  The task
	is completed with ``Task.save()``, which checks the user's Task write
	permission again and runs ERPNext's validation; a validation error is
	returned as a notice in the same way.
	"""
	if not detail.task:
		return None
	open_subtasks = frappe.db.count("Task", {"parent_task": detail.task, "status": ["!=", "Completed"]})
	if open_subtasks:
		return f"This task has {open_subtasks} open subtask(s) and cannot be marked as Completed."
	task = cast(Task, frappe.get_doc("Task", detail.task))
	if task.status == "Completed":
		detail.completed = 1
		return None
	task.status = "Completed"
	# Save the Task itself, so that its write permission and ERPNext's
	# validation apply (dependencies, completion date, progress, closing the
	# assignments).  If validation refuses, the time is still logged and the
	# notice says why the task stayed open.
	frappe.db.savepoint("taskview_complete_task")
	try:
		task.save()
	except frappe.ValidationError as e:
		frappe.db.rollback(save_point="taskview_complete_task")
		frappe.clear_last_message()
		return _("The time is logged, but the task could not be marked as Completed: {0}").format(str(e))
	detail.completed = 1
	return None


def _save_timesheet_detail(doc: TimesheetDetailDoc) -> dict[str, str | None]:
	"""Handle all timer operations by inspecting the doc fields.

	Instead of an explicit action enum, the backend derives the intended
	operation from the combination of fields present on the incoming
	:class:`TimesheetDetailDoc`:

	+-----------------------+--------------------------------------------+
	| Fields present        | Action                                     |
	+=======================+============================================+
	| No ``name``,          | **Manual time log** — set ``from_time``,   |
	| ``from_time`` +       | ``to_time``, compute ``hours``.            |
	| ``to_time``           |                                            |
	+-----------------------+--------------------------------------------+
	| No ``name``           | **Start** new timer — set ``from_time``    |
	|                       | and ``start_time`` to now.                 |
	+-----------------------+--------------------------------------------+
	| ``name`` + ``to_time``| **Stop** — compute final ``hours`` and     |
	|                       | ``to_time``; a ``from_time`` moves the     |
	|                       | start.                                     |
	+-----------------------+--------------------------------------------+
	| ``name`` +            | **Pause** — accumulate elapsed seconds     |
	| ``paused == 1``       | into ``paused_time_in_seconds``.           |
	+-----------------------+--------------------------------------------+
	| ``name`` +            | **Resume** — reset ``start_time`` to now   |
	| ``paused == 0``       | and clear ``paused``.                      |
	+-----------------------+--------------------------------------------+

	Args:
		doc: Validated :class:`TimesheetDetailDoc` from the payload.

	Side effects:
		Creates or mutates a Timesheet Detail row and its parent
		Timesheet via ``frappe.get_doc`` / ``frappe.new_doc``.
	"""
	now = get_datetime()
	assert isinstance(now, datetime.datetime)

	if not doc.name:
		# New timesheet detail — either start timer or log manual entry.
		# Timesheets are kept per project, so a task needs one first.
		_check_timer_access(doc.project, doc.task, task_in_project=True)
		manual = bool(doc.from_time and doc.to_time)
		notice: str | None = None
		if manual:
			# Check the times before a row is added to the Timesheet.
			from_time = _naive_dt(doc.from_time)
			to_time = _naive_dt(doc.to_time)
			assert from_time is not None and to_time is not None
			hours = doc.hours if doc.hours > 0 else (to_time - from_time).total_seconds() / 3600
			if hours <= 0:
				frappe.throw(_("Enter the hours to log"))
		# A manual log is always a new row: it must not take over an open timer.
		detail = _get_or_create_timesheet_detail(
			doc.project, doc.task, doc.description, reuse_open=not manual
		)

		if manual:
			# Manual time log — user provided both times.
			# Use the submitted hours as the authoritative duration and
			# derive to_time = from_time + hours so the stored time range
			# is always consistent with what the user confirmed.
			detail.from_time = from_time
			detail.hours = hours
			detail.to_time = from_time + datetime.timedelta(hours=hours)
			if doc.activity_type:
				detail.activity_type = doc.activity_type
			detail.is_billable = bool(doc.is_billable)
			if doc.is_billable and doc.billing_hours > 0:
				detail.billing_hours = doc.billing_hours
			if doc.completed:
				notice = _complete_task(detail)
		else:
			# Start new timer — auto-pause any other running timer first
			_pause_running_timers(exclude_task=doc.task)
			detail.from_time = now
			detail.start_time = now
			detail.paused = False

		detail.save(ignore_permissions=True)

		# Force-write billing_hours after save to survive any validation resets
		if manual and doc.is_billable and doc.billing_hours > 0:
			detail.db_set("billing_hours", doc.billing_hours, update_modified=False)

		return {
			"alert": f"Logged {detail.hours:.2f} hrs" if manual else None,
			"notice": notice,
		}

	# Existing detail — load and apply state transition
	detail = cast(TimesheetDetail, frappe.get_doc("Timesheet Detail", doc.name))
	if detail.parenttype != "Timesheet" or not detail.parent:
		frappe.throw(_("Timesheet Detail {0} is not part of a Timesheet").format(doc.name))
	_check_timesheet_access(cast(Timesheet, frappe.get_doc("Timesheet", detail.parent)), _current_employee())
	_check_timer_access(detail.project, detail.task)

	if doc.delete:
		# Discard — remove the detail row and clean up empty parent
		parent_name = detail.parent
		detail.delete(ignore_permissions=True)
		if parent_name:
			parent_ts = frappe.get_doc("Timesheet", parent_name)
			if not parent_ts.get("time_logs"):
				parent_ts.delete(ignore_permissions=True)
		return {
			"alert": f"Deleted timer for task {detail.task}",
			"notice": None,
		}

	if doc.update_description:
		# Description-only update — persist without state transition
		detail.description = doc.description
		detail.save(ignore_permissions=True)
		return {"alert": None, "notice": None}

	if doc.to_time:
		# Stop — use user-confirmed hours if provided, otherwise compute from elapsed time.
		# to_time is always derived as from_time + hours so the stored time
		# range is consistent with the confirmed duration.

		# Allow reassigning the task on stop
		if doc.task and doc.task != detail.task:
			_check_timer_access(detail.project, doc.task, task_in_project=True)
			detail.task = doc.task

		# The dialog may move the start; otherwise it is when the timer started.
		from_time = _naive_dt(doc.from_time or detail.from_time)
		assert from_time is not None
		detail.from_time = from_time

		if doc.hours > 0:
			# User overrode the hours in the dialog — honour it directly
			total_seconds = doc.hours * 3600
		else:
			start_time = _naive_dt(detail.start_time)
			assert start_time is not None, "start_time not set or invalid"
			total_seconds = (now - start_time).total_seconds() + (detail.paused_time_in_seconds or 0)

		detail.hours = total_seconds / 3600
		detail.to_time = from_time + datetime.timedelta(seconds=total_seconds)
		detail.description = doc.description or detail.description
		if doc.activity_type:
			detail.activity_type = doc.activity_type
		detail.is_billable = bool(doc.is_billable)
		if detail.is_billable and doc.billing_hours > 0:
			detail.billing_hours = doc.billing_hours

		notice = _complete_task(detail) if doc.completed else None

		detail.save(ignore_permissions=True)

		return {"alert": f"Logged {detail.hours:.2f} hrs", "notice": notice}

	elif doc.paused:
		# Pause — accumulate elapsed time
		start_time = _naive_dt(detail.start_time)
		assert start_time is not None, "start_time not set or invalid"
		detail.paused_time_in_seconds = int(
			(detail.paused_time_in_seconds or 0) + (now - start_time).total_seconds()
		)
		detail.paused = True

	else:
		# Resume — auto-pause any other running timer, then reset start_time
		_pause_running_timers(exclude_task=detail.task)
		detail.start_time = now
		detail.paused = False

	detail.save(ignore_permissions=True)
	return {"alert": None, "notice": None}


# ─────────────────────────────────────────────────────────────
#  SAVE — single endpoint, routes by doctype
# ─────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def save_doc(payload: str, form_params: str | dict | None = None) -> dict[str, Any]:
	"""Save a document (Project, Task, or Timesheet Detail).

	Accepts a JSON string conforming to :class:`SaveDocRequest`::

	{"doc": {"doctype": "...", ...}, "children": [...]}

	The ``doctype`` field on ``doc`` determines which handler is called:

	- ``"Project"``          → :func:`_save_project`
	- ``"Task"``             → :func:`_save_task`
	- ``"Timesheet Detail"`` → :func:`_save_timesheet_detail`

	The mutation and the fresh :func:`_snapshot` returned with it share the
	request's transaction, which frappe commits when the POST succeeds, so the
	frontend can rebuild its tree without a second call.

	Args:
		payload: JSON-serialised :class:`SaveDocRequest`.
		form_params: Optional JSON-serialised dict of list-view form
			params (doctype, filters, etc.) so the returned snapshot
			applies the user's current filters.

	Returns:
		A fresh :class:`GetResponse` reflecting the post-mutation state.
	"""
	req = SaveDocRequest(**json.loads(payload))
	if isinstance(form_params, str):
		form_params = json.loads(form_params)
	if isinstance(form_params, dict):
		form_params = _dict(form_params)

	assert isinstance(form_params, _dict) or form_params is None, "Invalid form_params"

	status: dict[str, str | None] = {"alert": None, "notice": None}
	match req.doc.doctype:
		case "Project":
			_save_project(req.doc, form_params, req.sibling_order)
		case "Task":
			_save_task(req.doc, req.children, req.sibling_order, req.assign_to_me)
		case "Timesheet Detail":
			status = _save_timesheet_detail(req.doc)

	return SaveDocResponse(**_snapshot(form_params), **status).model_dump()


# ─────────────────────────────────────────────────────────────
#  BULK CREATE — quick-entry of multiple tasks at once
# ─────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def bulk_create_tasks(payload: str, form_params: str | None = None) -> dict[str, Any]:
	"""Create multiple tasks at once from a list of subjects.

	Accepts a JSON string::

	{"subjects": ["Task A", "Task B"], "project": "PROJ-001", "parent_task": "TASK-001"}

	Each non-empty subject becomes a new Task under the given project
	and optional parent_task.  If a parent_task is provided its
	``is_group`` flag is set to ``1``.

	Args:
		payload: JSON string with ``subjects``, ``project``, optional
			``parent_task``, and optional ``assign_to_me`` (self-assign each new
			task to the current user — sent from the "My Tasks" view).

	Returns:
		A fresh :class:`GetResponse` reflecting the post-mutation state.
	"""
	data = json.loads(payload)
	subjects: list[str] = data.get("subjects", [])
	project: str = data.get("project", "")
	parent_task: str | None = data.get("parent_task") or None
	assign_to_me: bool = bool(data.get("assign_to_me"))

	if not subjects or not project:
		frappe.throw(_("subjects and project are required"))

	if parent_task:
		_check_task_write(parent_task)
		frappe.db.set_value("Task", parent_task, {"is_group": 1})

	for subject in subjects:
		subject = subject.strip()
		if not subject:
			continue
		new_doc: dict[str, Any] = {
			"doctype": "Task",
			"subject": subject,
			"project": project,
			"status": "Open",
			"priority": "Medium",
		}
		if parent_task:
			new_doc["parent_task"] = parent_task
		inserted = frappe.get_doc(new_doc).insert()
		assert inserted.name, "Task was not named on insert"
		if assign_to_me:
			_assign_to_current_user(inserted.name)

	return _snapshot(form_params)


# ─────────────────────────────────────────────────────────────
#  DELETE TASK
# ─────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def delete_task(task: str, form_params: str | None = None) -> dict[str, Any]:
	"""Delete a Task, cleaning up depends_on references first.

	ERPNext's Task.populate_depends_on() automatically adds child tasks
	to their parent's ``depends_on`` table.  We must remove those
	references before deletion to avoid LinkExistsError.

	Args:
		task: Task document name, e.g. ``"TASK-00042"``.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	if isinstance(form_params, str):
		form_params = json.loads(form_params)

	# Remove this task from any parent's depends_on table
	TaskDependsOn = DocType("Task Depends On")
	links = (
		frappe.qb.from_(TaskDependsOn)
		.select(TaskDependsOn.name, TaskDependsOn.parent)
		.where(TaskDependsOn.task == task)
	).run(as_dict=True)

	for link in links:
		frappe.delete_doc("Task Depends On", link.name, ignore_permissions=True)

	frappe.delete_doc("Task", task)
	return _snapshot(form_params)


# ─────────────────────────────────────────────────────────────
#  ASSIGN / UNASSIGN — manage task assignments via ToDo
# ─────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def assign_task(task: str, user: str, form_params: str | None = None) -> dict[str, Any]:
	"""Assign a user to a Task via Frappe's ToDo mechanism.

	Uses ``frappe.desk.form.assign_to.add`` which creates a ToDo and
	updates the Task's ``_assign`` field.

	Args:
		task: Task document name.
		user: Email of the user to assign.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	from frappe.desk.form.assign_to import add as assign_add

	assign_add(
		{
			"doctype": "Task",
			"name": task,
			"assign_to": json.dumps([user]),
		}
	)
	return _snapshot(form_params)


@frappe.whitelist(methods=["POST"])
def unassign_task(task: str, user: str, form_params: str | None = None) -> dict[str, Any]:
	"""Remove a user's assignment from a Task.

	Uses ``frappe.desk.form.assign_to.remove`` which cancels the ToDo
	and updates the Task's ``_assign`` field.

	Args:
		task: Task document name.
		user: Email of the user to unassign.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	from frappe.desk.form.assign_to import remove as assign_remove

	assign_remove("Task", task, user)
	return _snapshot(form_params)


# ─────────────────────────────────────────────────────────────
#  PIN / UNPIN — manage pinned tasks via ToDo with pin=1
# ─────────────────────────────────────────────────────────────


def _pin_for_current_user(task: str) -> str:
	"""Pin a Task for the current user and return the pinned ToDo's name.

	Pinning implies self-assignment: the user's open ToDo for the task is
	reused, or one is created through ``assign_to.add`` so the Task's
	``_assign`` field stays consistent.  Its position in the pinned list is
	set separately by :func:`_place_pin`.

	Args:
		task: Task document name.

	Returns:
		The name of the user's open ToDo for the task, now with ``pin=1``.
	"""
	user = frappe.session.user
	filters = {"reference_type": "Task", "reference_name": task, "allocated_to": user, "status": "Open"}

	todo = frappe.db.get_value("ToDo", filters, "name")
	if not todo:
		_assign_to_current_user(task)
		todo = frappe.db.get_value("ToDo", filters, "name")
	if not todo:
		frappe.throw(_("Could not pin task {0}").format(task))

	frappe.db.set_value("ToDo", str(todo), "pin", 1)
	return str(todo)


def _place_pin(todo_name: str, after: str | None = None) -> None:
	"""Move a pinned ToDo within the current user's pinned list.

	Places ``todo_name`` directly after the ToDo named ``after``, or at the
	end of the list when ``after`` is ``None`` or no longer pinned, then
	renumbers the whole list as a dense 1-based ``idx``.  Only rows whose
	``idx`` changes are written.

	Args:
		todo_name: The pinned ToDo to place.
		after: The pinned ToDo it should follow, or ``None`` for the end.
	"""
	rows = frappe.get_all(
		"ToDo",
		filters={
			"reference_type": "Task",
			"allocated_to": frappe.session.user,
			"status": "Open",
			"pin": 1,
		},
		fields=["name", "idx"],
		order_by="idx asc, creation asc",
	)
	current_idx = {r.name: r.idx for r in rows}
	order = [r.name for r in rows if r.name != todo_name]
	position = order.index(after) + 1 if after in order else len(order)
	order.insert(position, todo_name)

	for idx, name in enumerate(order, start=1):
		if current_idx.get(name) != idx:
			frappe.db.set_value("ToDo", name, "idx", idx, update_modified=False)


@frappe.whitelist(methods=["POST"])
def pin_task(task: str, form_params: str | None = None) -> dict[str, Any]:
	"""Pin a task for the current user.

	Creates (or reuses) a ToDo with ``pin=1`` for the current user (see
	:func:`_pin_for_current_user`) and moves it to the bottom of the user's
	pinned list.

	Args:
		task: Task document name.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	_place_pin(_pin_for_current_user(task))
	return _snapshot(form_params)


@frappe.whitelist(methods=["POST"])
def create_pinned_task(
	subject: str, after: str | None = None, form_params: str | None = None
) -> dict[str, Any]:
	"""Create a Task from the Pinned view's quick entry.

	The task has no project yet; it is self-assigned to the current user,
	pinned, and placed in the user's pinned list directly after ``after``.
	It is given a project later with :func:`set_task_project`.

	Args:
		subject: The task title.
		after: Name of the pinned ToDo the new task should follow, or ``None``
			to add it at the end of the list.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A :class:`CreatePinnedTaskResponse`: a fresh :class:`GetResponse` plus
		the new task's name and its pinned ToDo.
	"""
	subject = (subject or "").strip()
	if not subject:
		frappe.throw(_("A task needs a subject"))

	task = frappe.get_doc(
		{"doctype": "Task", "subject": subject, "status": "Open", "priority": "Medium"}
	).insert()
	assert task.name, "Task was not named on insert"
	todo = _pin_for_current_user(task.name)
	_place_pin(todo, after)

	return CreatePinnedTaskResponse(**_snapshot(form_params), task=task.name, todo_name=todo).model_dump()


def _descendant_tasks(task: str) -> list[str]:
	"""Names of all subtasks of ``task``, at any depth.

	Walks ``parent_task`` links rather than the nested set, like
	``budget.py`` does, because ``lft``/``rgt`` are not reliable on existing
	data.  A seen-set guards against ``parent_task`` cycles.
	"""
	seen = {task}
	found: list[str] = []
	frontier = [task]
	while frontier:
		children = frappe.get_all("Task", filters={"parent_task": ["in", frontier]}, pluck="name")
		frontier = [c for c in children if c not in seen]
		seen.update(frontier)
		found.extend(frontier)
	return found


@frappe.whitelist(methods=["POST"])
def set_task_project(task: str, project: str, form_params: str | None = None) -> dict[str, Any]:
	"""Move a top-level Task, with all of its subtasks, to a project.

	Used by the project picker in the Pinned view, mainly to give quick-entry
	tasks their project (and through it, their customer).  The task goes to
	the bottom of the project's top-level tasks.  Time already logged on the
	task stays on its previous project, as it does when a task is dragged to
	another project in the tree.

	Args:
		task: Task document name.  Must not have a parent task.
		project: The Project to move it to.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	doc = cast(Task, frappe.get_doc("Task", task))
	if doc.parent_task:
		frappe.throw(_("Only a top-level task can be moved to another project here"))
	if not frappe.db.exists("Project", project):
		frappe.throw(_("Project {0} not found").format(project))

	old_project = doc.project
	if old_project == project:
		return _snapshot(form_params)

	descendants = _descendant_tasks(task)
	if frappe.db.exists(
		"Timesheet Detail", {"task": ["in", [task, *descendants]], "to_time": ["is", "not set"]}
	):
		frappe.throw(_("Stop the running timers on this task before moving it to another project"))

	Tasks = cast(Table, DocType("Task"))
	max_idx = (
		frappe.qb.from_(Tasks)
		.select(Max(Tasks.idx))
		.where(Tasks.project == project)
		.where((Tasks.parent_task.isnull()) | (Tasks.parent_task == ""))
	).run()[0][0]

	# Subtasks move first: ERPNext refuses to save a task into a project its
	# children are not in.  Their company follows the project, as the
	# parent's does through ``fetch_from``.
	company = frappe.db.get_value("Project", project, "company")
	for name in descendants:
		frappe.db.set_value("Task", name, {"project": project, "company": company})

	doc.project = project
	doc.idx = int(max_idx or 0) + 1
	doc.save()

	if old_project:
		cast(Project, frappe.get_doc("Project", old_project)).update_project()

	return _snapshot(form_params)


@frappe.whitelist(methods=["POST"])
def unpin_task(task: str, form_params: str | None = None) -> dict[str, Any]:
	"""Unpin a task for the current user.

	Sets ``pin=0`` on the user's open ToDo for this task.  Does **not**
	remove the assignment — the user remains assigned.

	A task without a project can't be unpinned: TaskView shows such tasks
	only in the Pinned view, so unpinning would hide it.

	Args:
		task: Task document name.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	if not frappe.db.get_value("Task", task, "project"):
		frappe.throw(_("Choose a project for this task before unpinning it"))

	user = frappe.session.user
	existing = frappe.db.get_value(
		"ToDo",
		{"reference_type": "Task", "reference_name": task, "allocated_to": user, "status": "Open", "pin": 1},
		"name",
	)
	if existing:
		frappe.db.set_value("ToDo", str(existing), "pin", 0)

	return _snapshot(form_params)


@frappe.whitelist(methods=["POST"])
def reorder_pinned_tasks(order: str, form_params: str | None = None) -> dict[str, Any]:
	"""Update the sort order of pinned tasks for the current user.

	Accepts a JSON array of ToDo names in the desired order.  Each
	ToDo's ``idx`` field is set to its position in the array (1-based).

	Args:
		order: JSON array of ToDo document names, e.g. ``'["TD-001","TD-002"]'``.
		form_params: Optional list-view form params forwarded to ``get()``.

	Returns:
		A fresh :class:`GetResponse`.
	"""
	user = frappe.session.user
	todo_names: list[str] = json.loads(order)

	for idx, todo_name in enumerate(todo_names, start=1):
		# Verify ownership before updating
		owner = frappe.db.get_value("ToDo", todo_name, "allocated_to")
		if owner == user:
			frappe.db.set_value("ToDo", todo_name, {"idx": idx})

	return _snapshot(form_params)
