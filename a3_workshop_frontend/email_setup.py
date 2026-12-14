"""Outgoing email for Redlines Garage: Microsoft 365 sign-in (OAuth) for garage@redlines.ae.

Idempotent. Runs on `bench migrate` (patch setup_garage_email), or by hand:

    bench --site <site> execute a3_workshop_frontend.email_setup.setup

The client secret is read from env M365_CLIENT_SECRET or site_config m365_client_secret;
when absent it is left unchanged (enter it in Connected App "Redlines ERP Email" instead).

Then add the printed Redirect URI in Entra > App registrations > Redlines ERP Email >
Authentication, and in Email Account "Garage" click "Authorize API Access", signing in
as garage@redlines.ae (not admin). Tokens are stored on that sign-in.
"""

import os

import frappe

TENANT_ID = "a13d6d3a-0eeb-414a-bba2-7898ae48d8cf"
CLIENT_ID = "825d3cd4-ded9-480e-b207-14a8e618c02f"
APP_NAME = "redlines-erp-email"
MAILBOX = "garage@redlines.ae"
SCOPES = ("https://outlook.office.com/SMTP.Send", "offline_access", "openid", "email")


def setup():
	# Runs before anyone has signed in, so skip the "authorize first" check on save.
	frappe.flags.in_patch = True
	app = _connected_app()
	_garage_account(app.name)
	frappe.db.commit()
	print(f"Site URL     : {frappe.utils.get_url()}")
	print(f"Redirect URI : {frappe.db.get_value('Connected App', app.name, 'redirect_uri')}")
	print("Next: add the Redirect URI in Entra, then Email Account 'Garage' > Authorize API Access")


def _connected_app():
	base = f"https://login.microsoftonline.com/{TENANT_ID}"
	name = frappe.db.get_value("Connected App", {"client_id": CLIENT_ID})
	app = frappe.get_doc("Connected App", name) if name else frappe.new_doc("Connected App")
	app.update({
		"provider_name": "Redlines ERP Email",
		"client_id": CLIENT_ID,
		"authorization_uri": f"{base}/oauth2/v2.0/authorize",
		"token_uri": f"{base}/oauth2/v2.0/token",
	})
	secret = os.environ.get("M365_CLIENT_SECRET") or frappe.conf.get("m365_client_secret")
	if secret:
		app.client_secret = secret
	app.set("scopes", [])
	for scope in SCOPES:
		app.append("scopes", {"scope": scope})
	if name:
		app.save(ignore_permissions=True)
	else:
		# A fixed name, so the Redirect URI is known before the app is first run.
		app.insert(set_name=APP_NAME, ignore_permissions=True)
	return app


def _garage_account(app_name):
	name = frappe.db.get_value("Email Account", {"email_id": MAILBOX})
	account = frappe.get_doc("Email Account", name) if name else frappe.new_doc("Email Account")
	if not name:
		account.email_account_name = "Garage"
	account.update({
		"email_id": MAILBOX,
		"enable_outgoing": 1,
		"default_outgoing": 1,
		"enable_incoming": 0,
		"auth_method": "OAuth",
		"connected_app": app_name,
		"connected_user": "Administrator",
		"awaiting_password": 0,
		"password": None,
		"smtp_server": "smtp.office365.com",
		"smtp_port": "587",
		"use_tls": 1,
		"use_ssl_for_outgoing": 0,
		"always_use_account_email_id_as_sender": 1,
		"always_use_account_name_as_sender_name": 1,
		"append_emails_to_sent_folder": 0,
	})
	account.save(ignore_permissions=True)
