"""Email a workshop print as a PDF, from the print page itself.

Every print page (templates/print_base.html) carries an Email button. It posts
the page's own route here; the page is rendered again on the server, exactly as
the user sees it, turned into a PDF and sent through the site's default
outgoing Email Account.

The HTML is never taken from the browser: only the route (checked against the
print pages below) and the signatures chosen in the page's chooser come back,
and each signature must be an image data URL or a file on this site.

PDF engine: headless Chrome when the server has it (same engine as the
browser's own Print, so the PDF matches the printed page, grid layout and
all), otherwise Frappe's wkhtmltopdf.
"""

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import parse_qsl, urlsplit

import frappe
from bs4 import BeautifulSoup
from frappe import _
from frappe.utils import escape_html, get_url, validate_email_address

# Print route -> {query parameter: doctype it names}. The doctype is used for
# the default recipient and to log the email on that document's timeline.
PRINT_ROUTES = {
	"a3-workshop/workshop-print": {
		"jobcard": "Workshop Job Card",
		"invoice": "Sales Invoice",
		"receipt": "Payment Entry",
		"statement": "Customer",
		"workorder": "Work Order",
		"dayplan": None,
		"complaints": None,
		"calls": None,
	},
	"a3-workshop/vehicle-history-print": {
		"handover": "Driver Vehicle Handover",
		"vehicle": "Vehicle",
		"driver": "Driver",
		"customer": "Customer",
	},
	"a3-workshop/tool-declaration": {
		"custody": "Tool Custody",
		"technician": "Employee",
	},
}

# Modes the print pages render when there is nothing to print.
EMPTY_MODES = ("", "none", "cancelled")

TITLE_SUFFIX = " | Service Center CRM"
MAX_SIGNATURE_BYTES = 6 * 1024 * 1024
DATA_IMAGE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$")
SLOT_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


# ------------------------------------------------------------------ endpoints


@frappe.whitelist(methods=["POST"])
def get_email_defaults(route):
	"""Suggested recipient for the print at `route` (the customer, employee…)."""
	_check_access()
	path, query = _parse_route(route)
	doctype, name = _reference(path, query)
	return {
		"recipients": _default_recipient(doctype, name) or "",
		"reference_doctype": doctype,
		"reference_name": name,
	}


@frappe.whitelist(methods=["POST"])
def send_print(route, recipients, subject=None, message=None, cc=None, signatures=None):
	"""Render the print at `route` to PDF and email it.

	`signatures` is {slot id: image src} for the marks chosen in the page's
	signature chooser, so the emailed copy carries the same signatures as the
	one on screen.
	"""
	_check_access()
	path, query = _parse_route(route)
	to = _emails(recipients, _("To"))
	if not to:
		frappe.throw(_("Enter at least one recipient email address."))
	cc_list = _emails(cc, _("CC"))

	html, title = _render(path, query)
	html = _prepare_html(html, _signature_map(signatures))
	pdf = _to_pdf(html)

	doctype, name = _reference(path, query)
	subject = (subject or "").strip() or title
	body = _message_html(message, title)
	fname = _filename(title)

	queue = frappe.sendmail(
		recipients=to,
		cc=cc_list,
		subject=subject,
		message=body,
		attachments=[{"fname": fname, "fcontent": pdf}],
		reference_doctype=doctype if name else None,
		reference_name=name,
		now=True,
	)

	# now=True sends inside this request; a failed send is recorded on the queue
	# rather than raised, so read it back and tell the user.
	if queue:
		queue.reload()
		if queue.status == "Error":
			frappe.throw(
				_("The email could not be sent: {0}").format(
					escape_html(_last_line(queue.error) or _("check the outgoing Email Account"))
				),
				title=_("Email not sent"),
			)

	if doctype and name:
		_log_on_timeline(doctype, name, subject, body, to, cc_list, fname, pdf)

	return {"sent_to": to, "cc": cc_list, "attachment": fname}


# ------------------------------------------------------------------- helpers


def _check_access():
	user = frappe.session.user
	if user == "Guest" or frappe.get_cached_value("User", user, "user_type") != "System User":
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def _parse_route(route):
	parts = urlsplit((route or "").strip())
	path = parts.path.strip("/")
	if path not in PRINT_ROUTES:
		frappe.throw(_("This page cannot be emailed."))
	query = dict(parse_qsl(parts.query, keep_blank_values=True))
	return path, query


def _reference(path, query):
	for param, doctype in PRINT_ROUTES[path].items():
		value = (query.get(param) or "").strip()
		if value:
			if doctype and frappe.db.exists(doctype, value):
				return doctype, value
			return None, None
	return None, None


def _default_recipient(doctype, name):
	if not (doctype and name):
		return None

	def customer_email(customer):
		if not customer:
			return None
		return frappe.db.get_value("Customer", customer, "email_id")

	if doctype == "Customer":
		return customer_email(name)
	if doctype == "Sales Invoice":
		row = frappe.db.get_value(doctype, name, ["contact_email", "customer"], as_dict=True)
		return row.contact_email or customer_email(row.customer)
	if doctype == "Payment Entry":
		row = frappe.db.get_value(
			doctype, name, ["contact_email", "party_type", "party"], as_dict=True
		)
		return row.contact_email or (customer_email(row.party) if row.party_type == "Customer" else None)
	if doctype == "Workshop Job Card":
		return customer_email(frappe.db.get_value(doctype, name, "customer"))
	if doctype == "Employee":
		row = frappe.db.get_value(
			doctype, name, ["prefered_email", "company_email", "personal_email"], as_dict=True
		)
		return row.prefered_email or row.company_email or row.personal_email
	if doctype == "Tool Custody":
		meta = frappe.get_meta(doctype)
		field = next((f for f in ("technician", "employee") if meta.has_field(f)), None)
		if field:
			return _default_recipient("Employee", frappe.db.get_value(doctype, name, field))
	return None


def _emails(value, label):
	if not value:
		return []
	if isinstance(value, str):
		items = re.split(r"[,;\s]+", value)
	else:
		items = list(value)
	out = []
	for item in items:
		item = (item or "").strip()
		if not item:
			continue
		if not validate_email_address(item):
			frappe.throw(_("{0}: {1} is not a valid email address.").format(label, escape_html(item)))
		if item not in out:
			out.append(item)
	return out


def _signature_map(signatures):
	if not signatures:
		return {}
	if isinstance(signatures, str):
		try:
			signatures = json.loads(signatures)
		except ValueError:
			return {}
	if not isinstance(signatures, dict):
		return {}
	out = {}
	for slot, src in signatures.items():
		if not (isinstance(slot, str) and SLOT_ID.match(slot) and isinstance(src, str) and src):
			continue
		if src.startswith("data:"):
			if len(src) > MAX_SIGNATURE_BYTES * 4 // 3 + 100 or not DATA_IMAGE.match(src):
				continue
			out[slot] = src
		else:
			inlined = _inline_src(src)
			if inlined:
				out[slot] = inlined
	return out


def _render(path, query):
	"""The print page's HTML, rendered for the session user, and its title."""
	from frappe.website.serve import get_response

	saved_form_dict = frappe.local.form_dict
	try:
		frappe.local.form_dict = frappe._dict(query)
		response = get_response("/" + path)
	finally:
		frappe.local.form_dict = saved_form_dict

	if response.status_code != 200:
		frappe.throw(_("The print could not be prepared."))
	html = response.get_data(as_text=True)
	soup = BeautifulSoup(html, "html.parser")
	mode = (soup.body.get("data-print-mode") if soup.body else "") or ""
	if mode in EMPTY_MODES:
		frappe.throw(_("There is no document on this page to email."))
	title = (soup.title.get_text() if soup.title else "").strip()
	if title.endswith(TITLE_SUFFIX):
		title = title[: -len(TITLE_SUFFIX)]
	return html, title or _("Document")


def _prepare_html(html, signatures):
	"""Strip the screen-only parts, apply signatures, inline local images."""
	soup = BeautifulSoup(html, "html.parser")
	for el in soup.select(".print-toolbar, #sigpanel, #sigpad, #emaildlg, script"):
		el.decompose()

	for slot, src in signatures.items():
		for mark in soup.select(f'[data-sig-mark="{slot}"]'):
			mark.clear()
			mark.append(soup.new_tag("img", src=src, alt=""))

	for img in soup.find_all("img"):
		src = img.get("src") or ""
		if src and not src.startswith("data:"):
			inlined = _inline_src(src)
			if inlined:
				img["src"] = inlined

	head = soup.head or soup
	head.insert(0, soup.new_tag("base", href=get_url().rstrip("/") + "/"))
	return str(soup)


def _inline_src(src):
	"""A data URL for an image on this site, or None.

	Assets and public files are read from disk; private files go through
	Frappe's own helper, which checks the user may read them.
	"""
	parts = urlsplit(src)
	if parts.scheme or parts.netloc:
		site = urlsplit(get_url())
		if parts.netloc != site.netloc:
			return None
	path = parts.path

	if path.startswith("/private/files/"):
		from frappe.utils.pdf import _get_base64_image

		return _get_base64_image(src)

	# abspath, not realpath: each app's assets folder is a symlink into the app,
	# so containment is checked on the normalised path (which removes any "..").
	if path.startswith("/assets/"):
		root = os.path.abspath(os.path.join(frappe.local.sites_path, "assets"))
		full = os.path.abspath(os.path.join(root, path[len("/assets/") :]))
	elif path.startswith("/files/"):
		root = os.path.abspath(frappe.get_site_path("public", "files"))
		full = os.path.abspath(os.path.join(root, path[len("/files/") :]))
	else:
		return None

	mime = mimetypes.guess_type(full)[0]
	if not (full.startswith(root + os.sep) and mime and mime.startswith("image/") and os.path.isfile(full)):
		return None
	with open(full, "rb") as f:
		return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"


def _chrome():
	configured = frappe.conf.get("print_email_chrome_path")
	if configured:
		return configured
	for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
		found = shutil.which(name)
		if found:
			return found
	return None


def _to_pdf(html):
	chrome = _chrome()
	if chrome:
		try:
			return _chrome_pdf(chrome, html)
		except Exception:
			frappe.log_error(title="Print email: Chrome PDF failed, using wkhtmltopdf")

	from frappe.utils.pdf import get_pdf

	return get_pdf(html, options={"margin-top": "0mm", "margin-bottom": "0mm",
		"margin-left": "0mm", "margin-right": "0mm", "page-size": "A4"})


def _chrome_pdf(chrome, html):
	with tempfile.TemporaryDirectory(prefix="print-email-") as tmp:
		src = os.path.join(tmp, "page.html")
		out = os.path.join(tmp, "page.pdf")
		with open(src, "w", encoding="utf-8") as f:
			f.write(html)
		subprocess.run(
			[
				chrome,
				"--headless=new",
				"--disable-gpu",
				"--no-sandbox",
				"--disable-dev-shm-usage",
				"--hide-scrollbars",
				"--no-first-run",
				"--no-pdf-header-footer",
				"--run-all-compositor-stages-before-draw",
				"--virtual-time-budget=10000",
				f"--user-data-dir={os.path.join(tmp, 'profile')}",
				f"--print-to-pdf={out}",
				"file://" + src,
			],
			check=True,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			timeout=90,
		)
		with open(out, "rb") as f:
			pdf = f.read()
	if not pdf.startswith(b"%PDF"):
		raise ValueError("Chrome did not produce a PDF")
	return pdf


def _message_html(message, title):
	text = (message or "").strip()
	if not text:
		text = _("Dear Customer,\n\nPlease find attached {0}.\n\nRegards").format(title)
	return "<div>" + escape_html(text).replace("\n", "<br>") + "</div>"


def _filename(title):
	name = re.sub(r"[^\w\s.-]+", "", title).strip()
	name = re.sub(r"\s+", " ", name)[:120] or "document"
	return f"{name}.pdf"


def _last_line(text):
	lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
	return lines[-1][:300] if lines else ""


def _log_on_timeline(doctype, name, subject, body, to, cc, fname, pdf):
	"""A sent Communication on the document, with the PDF, so Desk shows it."""
	try:
		from frappe.utils.file_manager import save_file

		comm = frappe.get_doc({
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Sent",
			"email_status": "Open",
			"subject": subject,
			"content": body,
			"sender": frappe.session.user,
			"recipients": ", ".join(to),
			"cc": ", ".join(cc) or None,
			"reference_doctype": doctype,
			"reference_name": name,
			"has_attachment": 1,
		}).insert(ignore_permissions=True)
		save_file(fname, pdf, "Communication", comm.name, is_private=1)
	except Exception:
		# The email has gone; a missing timeline entry is not worth failing on.
		frappe.log_error(title="Print email: could not log on timeline")
