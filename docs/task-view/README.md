---
title: Work the task tree
description: Open Task View, switch between All Tasks, My Tasks and Pinned, add, reorder and complete tasks in the tree, edit them in the row panel, and copy tasks as Markdown.
nav_title: Task View
order: 3
updated: 2026-12-18
---

Task View is how staff plan and work through projects in the ERPNext desk. This page covers arranging projects and tasks. Timing work is in [Timers and timesheets](timers.md) and budgets are in [Hour budgets](hour-budgets.md).

## Open Task View

Task View is the default list view for both Task and Project. If you land on a plain list, open the view menu next to the page title and choose **Task View**. Choose **List** to go back.

Three buttons beside the title change what the tree shows:

- **All Tasks** shows every project with its task tree.
- **My Tasks** shows the tasks assigned to you, plus the parents above them so you can see where each one lives. A task you add in this view is assigned to you, so it does not disappear the moment it is saved.
- **Pinned** shows a flat list of the tasks you have pinned, across projects. See [Pinned tasks](#pinned-tasks).

The list's filters and sort selector apply as in any list view. Completed and Cancelled tasks are hidden unless you filter on status. Their logged hours still count toward budgets (see [Hour budgets](hour-budgets.md#how-hours-are-counted)).

On the Project list, the **Name** box searches tasks as well as projects:

- A project whose own name matches shows with all its tasks.
- A project whose name does not match shows only if one of its open tasks matches. Under it you see the matching tasks, each with the tasks above it so you can see where it lives, and nothing else.

The box matches part of a name by default; switch it to **Equals** to match a whole name. The plain **List** view still calls the box **Project Name** and searches project names only.

**New Project** or **New Task** (the page's main button, depending on which list you opened) starts the standard form. The list view's own sort selector calls the stored order **Manual**, and it is the default.

> [!NOTE]
> Dragging only works while the sort is **Manual**. Choose another sort and the tree stays readable but rows cannot be dragged.

## Work the tree

Projects are the top level and each row reads `PROJ-0001: Title`. Tasks sit under them, and any task can have subtasks.

### The row panel

Click a task or project row to open its panel directly below it. Click the row again to close it. Only one panel is open at a time, so opening another row closes the first. The buttons on a row (timer, log time, side panel and the others) do their own job and leave the panel as it is. Ctrl-click and Shift-click select rows for copying and do not open a panel. From the keyboard, move to a row with the arrow keys and press Enter or Space. If you are editing a description, opening another row asks before discarding your changes.

The panel shows the row's details on the left and its description on the right, or one above the other when the tree is narrow:

| Field          | Task                                                                    | Project                                     |
| -------------- | ----------------------------------------------------------------------- | ------------------------------------------- |
| Status         | Shown with a coloured dot                                               | Shown with a coloured dot                   |
| Priority       | Low, Medium, High or Urgent                                             |                                             |
| Customer       |                                                                         | Shown                                       |
| Expected start | The task's **Expected Start Date**                                      | The project's **Expected Start Date**       |
| Expected end   | The task's **Expected End Date**                                        | The project's **Expected End Date**         |
| Budget         | **Expected Time** in hours, with a larger budget meter                  | **Budgeted Hours**, with a larger meter     |
| Complete       |                                                                         | The project's % complete, read-only         |
| Assigned to    | Each assignee's name, with an **x** to remove them and **Add** for more |                                             |
| Description    | The task's description                                                  | The project's **Notes**, under that heading |

Each field saves as soon as you change it. Dates are whole days. ERPNext's own checks apply, so an end date before the start date, or outside the parent task's or project's dates, is refused with ERPNext's message. If you set a task's start date and Expected Time but leave its end date empty (or clear it), ERPNext fills the end date in from the start and the estimate.

The description is shown as the form shows it. Click **Edit** (or **Add description** when there is none) to change it in the desk's text editor, then **Save** or **Cancel**.

**Add** under **Assigned to** opens a list of enabled users. Type to search, use the arrow keys and Enter, or click a name. Escape closes the list.

If you can only read the task or project, the panel shows its details but nothing can be changed, assignments included.

The button at the top right of the panel opens the row in the side panel (see [Edit](#edit)), and the chevron next to it closes the panel. Escape closes it too when no field is focused and no rows are selected.

### Add

- **A task, inline.** Open a project's panel and type in **Add task…** at its foot to add a top-level task, or open a task's panel and type in **Add subtask…**. Press Enter to save and keep typing the next one. New tasks go at the end of the list. Paste several lines to add one task per line, in order. Each new task shows with a spinner below the field until it is saved. Completed tasks, and tasks with no project, have no entry. Pressing a letter key with no field focused starts typing in the open panel's entry, or else opens the highlighted project's panel and types there.
- **Many subtasks at once.** The clipboard-list button on a row asks for one title per line and adds them under that project or task.
- **A project.** The **Add project...** row at the bottom of the tree. A project added while the Project list is filtered by customer gets that customer.

### Reorder and re-parent

Drag a row to change its position, or drop it inside another task to make it a subtask. Drag a task into a different project and its subtasks move with it. Drag projects to reorder them. A task cannot be dropped at the top level, only inside a project or another task. Completed or filtered-out siblings keep their place relative to the rows you can see.

### Edit

- **Details.** Open the [row panel](#the-row-panel) to change dates, priority, budget, assignments and the description.
- **Rename.** Double-click the title, then press Enter to save or Escape to cancel.
- **Open the full form.** The panel button on a row opens the Task or Project in the desk's own side panel, the one that list and report links use. It holds every field, including the ones the row panel leaves out. With [Data Steward](https://github.com/Avunu/data_steward) installed, the panel is editable and **Save** appears in its header once you change something; without it the panel is read-only. The arrow button opens the full-page form, which has the timeline, comments and connections the panel leaves out.
- **Assign.** The **+** on a task row lists the enabled staff users. Click a name to assign, or the **x** on an assignee's avatar to remove them. The row panel does the same with full names.
- **Complete.** Tick the checkbox on a task to complete it, whatever its status: Open, Working or Pending Review. The row stays on screen, struck through, until the next refresh, so you can tick several in a row. Untick it before then to set the task back to Open.
- **Delete.** The trash button on a task row asks you to confirm and then deletes the task.

The expanded and collapsed state of the tree is remembered in your browser, per user.

## Copy tasks as Markdown

Copy a task with its subtasks as a nested Markdown checklist, to paste into a note, an issue or a message. Each task's description comes along under it.

- **One task.** Click the copy button on its row (two overlapping squares, next to the trash button). The notice confirms "Copied N task(s) to clipboard".
- **Several.** Ctrl-click (Cmd-click on a Mac) rows to add or remove them, or Shift-click to select the range of visible tasks from the last row you clicked. Then click the copy button on any selected row, or press Ctrl+C or Cmd+C. Press Escape to clear the selection.
- **A whole project.** The copy button on a project row copies all of its tasks.

The copy button on a row outside the selection copies only that row, and leaves the selection as it is.

What is copied:

- Every subtask of a copied task, at any depth, including collapsed ones. The copy holds the same tasks as the tree, so Completed and Cancelled tasks and anything your list filters hide are left out, and in **My Tasks** only your tasks and their parents are included.
- Tasks appear as checklist items, ticked if you completed them since the last refresh. Each copied task or selected row is a top-level item; a project appears as a plain line (its ID and title, as on its row) only when you copy the project itself.
- A task's description follows it as an indented paragraph, converted to Markdown. Images and links to files on the site become full URLs, so they still work where you paste them.

```markdown
- [ ] Draft the home page

  Use the layout agreed at the workshop. Keep the hero short.

  - [ ] Write the hero copy
  - [ ] Pick the photo

    Two options, one bold and one muted.
```

Ctrl+C does nothing while you are typing in a field, so click a row first.

## Pinned tasks

**Pinned** is your personal shortlist, kept in order across projects and independent of the tree. Pin a task with the pin icon on its row, and drag rows in the list to reorder them.

> [!IMPORTANT]
> Pinning a task also **assigns it to you**. Unpinning removes it from your list but leaves you assigned. The pin and its position are yours alone, but the assignment is visible to everyone.

### Quick entry

The **Add a pinned task...** field in the Pinned list is for capturing work fast. It sits at the end of the list, and moves below any row you click.

1. Type a title and press Enter. The task is created, assigned to you and pinned, and the field stays focused for the next one.
2. The new task goes where the field is: directly below the last row you clicked, or at the end of the list.
3. Paste several lines to add one task per line, in order. Escape clears the field.

A task added this way has **no project yet**. Until it has one it cannot run a timer, get subtasks or be unpinned.

### Give a task a project

Click the project chip on a pinned row (it reads **+ Project** while empty) and search the open projects by project ID, title or customer. Every word you type must match. Use the arrow keys and Enter, or click.

Choosing a project moves the task and all of its subtasks into it, at the end of that project's top-level tasks. The row then shows the project's customer. Only a top-level task can be moved this way, and you must first stop or discard every open timer on it and its subtasks, paused ones included. Time already logged on the task stays on the project it was logged to, as it does when you drag a task to another project in the tree.

## Keyboard summary

| Keys               | Where                                       | Does                                                                                                                                                      |
| ------------------ | ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Any printable key  | Anywhere in Task View with no field focused | Types into the open panel's **Add subtask…**, or opens the highlighted project's panel and types into **Add task…**. In **Pinned** it focuses quick entry |
| Enter              | Adding or renaming                          | Saves, and in **Add task…** or **Add subtask…** keeps the field ready for the next one                                                                    |
| Escape             | Renaming                                    | Cancels the edit                                                                                                                                          |
| Escape             | **Add task…** or **Add subtask…**           | Clears the field, or closes the panel when the field is empty                                                                                             |
| Escape             | With a row panel open and no field focused  | Closes the panel                                                                                                                                          |
| Enter or Space     | A focused row                               | Opens or closes its panel                                                                                                                                 |
| Ctrl or Cmd, click | A row                                       | Adds the row to the selection                                                                                                                             |
| Shift, click       | A row                                       | Selects the range of visible tasks                                                                                                                        |
| Ctrl+C or Cmd+C    | With a selection                            | Copies it as Markdown, with descriptions                                                                                                                  |
| Escape             | With a selection                            | Clears it                                                                                                                                                 |

## Next

- [Timers and timesheets](timers.md)
- [Hour budgets](hour-budgets.md)
