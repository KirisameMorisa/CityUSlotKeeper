"""SMTP notification (Gmail-friendly: SMTPS 465 default, STARTTLS 587 fallback).

Email is best-effort: SMTP failures are logged but never propagate.
"""

import smtplib
import ssl
from email.mime.text import MIMEText
from email.utils import formatdate

from csk.config import get_email_config


def send_alert(subject: str, body: str, logger) -> bool:
    """Send a transactional email. Returns True on success."""
    cfg = get_email_config()
    if cfg is None:
        logger.info("[NOTIFY] email creds not configured (run `csk login --save-email`); skipping")
        return False

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = cfg["sender"]
    msg["To"] = cfg["recipient"]
    msg["Date"] = formatdate(localtime=True)

    ctx = ssl.create_default_context()
    port = int(cfg["smtp_port"])
    host = cfg["smtp_host"]
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as s:
                s.login(cfg["sender"], cfg["password"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.ehlo()
                s.starttls(context=ctx)
                s.ehlo()
                s.login(cfg["sender"], cfg["password"])
                s.send_message(msg)
    except Exception as e:
        logger.warning(f"[NOTIFY] SMTP failed (non-fatal): {type(e).__name__}: {e}")
        return False

    logger.info(f"[NOTIFY] sent → {cfg['recipient']} subject={subject!r}")
    return True


def send_test_email(logger) -> bool:
    return send_alert(
        subject="[CSK] test email",
        body=("If you got this, SMTP credentials are configured correctly.\n"
              "CSK will notify you here on PROBE/BOOK/CANCEL failures."),
        logger=logger,
    )
