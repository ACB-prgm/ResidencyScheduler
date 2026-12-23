"""Keep notification details in the app and deliver a private sign-in link by email."""
from email.message import EmailMessage
import re
import smtplib
import ssl

import streamlit as st

from residency_scheduler.db import get_connection


def settings():
	try:
		return dict(st.secrets.get("smtp", {}))
	except (FileNotFoundError, KeyError):
		return {}


def deliver(config=None):
	config = settings() if config is None else config
	if not config:
		return
	with get_connection() as conn:
		lock = " FOR UPDATE OF n SKIP LOCKED"
		if conn.dialect == "sqlite":
			conn.execute("BEGIN IMMEDIATE")
			lock = ""
		pending = conn.execute("""SELECT n.id, n.message, r.email FROM notifications n
			JOIN residents r ON r.id=n.resident_id WHERE n.email_status='pending' AND r.active=1
			AND r.email IS NOT NULL AND r.email!='' AND
			(SELECT COUNT(*) FROM residents x WHERE x.active=1 AND LOWER(TRIM(x.email))=LOWER(TRIM(r.email)))=1
			ORDER BY n.id LIMIT 30""" + lock).fetchall()
		if not pending:
			return
		try:
			with smtplib.SMTP(config["host"], int(config.get("port", 587)), timeout=8) as smtp:
				smtp.starttls(context=ssl.create_default_context())
				smtp.login(config["username"], config["password"])
				for row in pending:
					message = EmailMessage()
					message["From"] = config["sender"]
					message["To"] = row["email"]
					message["Subject"] = "Residency Scheduler · " + (
						"Approval requested" if row["message"].startswith("Review and approve") else "Schedule update")
					link = config["app_url"].rstrip("/")
					match = re.search(r" · (\d{4}-\d{2})(?: · Request #\d+)?$", row["message"])
					if match:
						link += "/schedule?month=" + match.group(1)
					message.set_content("Sign in to review your scheduling notification.\n" + link)
					try:
						smtp.send_message(message)
					except smtplib.SMTPRecipientsRefused:
						continue
					conn.execute("UPDATE notifications SET email_status='sent' WHERE id=?", (row["id"],))
		except (OSError, smtplib.SMTPException, KeyError, ValueError):
			# Commit confirmed recipients. Unsent messages are retried on the next visit.
			return
