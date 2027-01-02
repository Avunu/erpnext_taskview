# Copyright (c) 2026, Avunu LLC and contributors
# For license information, please see license.txt

app_name = "erpnext_taskview"
app_title = "TaskView for ERPNext"
app_publisher = "Avunu LLC"
app_description = "Project task tree with timers, hour budgets and a customer portal for ERPNext"
app_email = "mail@avunu.net"
app_license = "MIT"

# Frappe's About dialog takes the logo from here. not_listed keeps the app off the apps screen.
# app_logo_url would change the site's own logo.
add_to_apps_screen = [
	{
		"name": "erpnext_taskview",
		"logo": "/assets/erpnext_taskview/images/erpnext_taskview-logo.svg",
		"title": "TaskView for ERPNext",
		"route": "/desk",
		"has_permission": "erpnext_taskview.apps_screen.not_listed",
	}
]
# Task, Timesheet and Project are ERPNext doctypes; the app extends their controllers.
required_apps = ["erpnext"]
app_include_js = ["taskview.bundle.js", "timerdock.bundle.js"]
app_include_css = ["taskview.bundle.css", "timerdock.bundle.css"]
extend_doctype_class = {
	"Task": "erpnext_taskview.erpnext_taskview.custom.task.TaskviewTask",
	"Timesheet": "erpnext_taskview.erpnext_taskview.custom.timesheet.TaskviewTimesheet",
	"Timesheet Detail": "erpnext_taskview.erpnext_taskview.custom.timesheet_detail.TimesheetDetail",
}

# Open desk sessions refetch their timers on this: see timer_sync.py.
doc_events = {
	"Timesheet": {
		"on_change": "erpnext_taskview.erpnext_taskview.timer_sync.timesheet_changed",
		"on_trash": "erpnext_taskview.erpnext_taskview.timer_sync.timesheet_changed",
	},
	"Timesheet Detail": {
		"on_change": "erpnext_taskview.erpnext_taskview.timer_sync.timesheet_detail_changed",
		"on_trash": "erpnext_taskview.erpnext_taskview.timer_sync.timesheet_detail_changed",
	},
}

after_install = "erpnext_taskview.install.after_install"
after_migrate = "erpnext_taskview.install.ensure_notification_type"

# Customer project portal — a frappe-ui SPA served by www/projects.py
website_route_rules = [
	{"from_route": "/projects/<path:app_path>", "to_route": "projects"},
]
# Customers land on their projects after they log in. A Role's Home Page overrides this.
get_website_user_home_page = "erpnext_taskview.portal.access.get_website_user_home_page"
# Website Users may call only the methods that allow them: the portal's, not the desk's.
enforce_website_user_check = True
# ERPNext's plain project list is superseded by the portal; keep old links working.
website_redirects = [
	{"source": "/project", "target": "/projects", "redirect_http_status": 302},
]
