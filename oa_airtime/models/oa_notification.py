import logging

_logger = logging.getLogger(__name__)


def send_oa_notification(env, template_xmlid, record, force_send=True):
    """Best-effort transactional email via a `mail.template` — looked up by xmlid so a deployment can
    freely edit/disable a template without any code change. Never raises: a missing/broken template or a
    down mail server must never block the business transaction that triggered it. Pass
    force_send=False from inside a lock (e.g. the wallet row lock): the email is queued and goes out
    with the mail cron after commit — and never goes out at all if the transaction rolls back."""
    template = env.ref(template_xmlid, raise_if_not_found=False)
    if not template:
        return
    try:
        template.sudo().send_mail(record.id, force_send=force_send)
    except Exception:  # noqa: BLE001 - notifications must never break the caller's transaction
        _logger.exception("Failed to send notification email using template %s", template_xmlid)
