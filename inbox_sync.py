import imaplib
import email
from email.header import decode_header
from typing import Dict, Any, List, Tuple, Optional
from db import get_active_in_sequence_leads, update_lead_status


def test_imap_connection(config: Dict[str, Any]) -> Tuple[bool, str]:
    """Test IMAP connection and credentials."""
    host = config.get("IMAP_HOST")
    port = int(config.get("IMAP_PORT", 993))
    user = config.get("SENDER_EMAIL")
    password = config.get("MAIL_APP_PASSWORD")

    if not host or not user or not password:
        return False, "Missing IMAP Host, Sender Email, or Mail App Password."

    try:
        with imaplib.IMAP4_SSL(host, port) as imap:
            imap.login(user, password)
            status, _ = imap.select("INBOX", readonly=True)
            if status == "OK":
                return True, f"Successfully connected to {host}:{port} and authenticated as {user}."
            return False, f"Connected to IMAP, but failed to select INBOX (status: {status})."
    except Exception as e:
        return False, f"IMAP Connection failed: {str(e)}"


def _clean_msg_id(raw_id: str) -> str:
    """Normalize message id for IMAP searching."""
    if not raw_id:
        return ""
    return raw_id.strip("<> \t\n\r")


def _is_unsubscribe_reply(text_content: str) -> bool:
    """Check if prospect reply is an opt-out request."""
    lowered = text_content.lower()
    keywords = ["stop", "unsubscribe", "remove me", "not interested", "opt out", "please remove"]
    return any(k in lowered for k in keywords)


def sync_inbox_events(
    db_path: str, config: Dict[str, Any], log_callback=None, campaign_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """
    Poll IMAP inbox for bounces and replies for active leads.
    Matches incoming replies by In-Reply-To header or sender address.
    Detects bounce notices from mailer-daemon / postmaster.
    """
    def log(msg: str):
        if log_callback:
            log_callback(msg)

    results: List[Dict[str, str]] = []

    host = config.get("IMAP_HOST")
    port = int(config.get("IMAP_PORT", 993))
    user = config.get("SENDER_EMAIL")
    password = config.get("MAIL_APP_PASSWORD")

    if not host or not user or not password:
        log("⚠️ IMAP credentials not configured. Skipping inbox sync.")
        return results

    active = get_active_in_sequence_leads(db_path, campaign_id=campaign_id)

    if not active:
        log("ℹ️ No leads currently in 'IN_SEQUENCE' awaiting reply checks.")
        return results

    log(f"🔄 Connecting to IMAP {host}:{port} to check events for {len(active)} active lead(s)...")
    with imaplib.IMAP4_SSL(host, port) as imap:
        imap.login(user, password)
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            log(f"❌ Failed to select INBOX: {status}")
            return results

        for row in active:
            lead_email = row["email"]
            lead_cid = row.get("campaign_id")
            msg_id = row["last_message_id"] or ""
            clean_id = _clean_msg_id(msg_id)

            # 1. Check for non-delivery bounce reports mentioning the lead address
            bounce_queries = [
                f'(FROM "mailer-daemon" BODY "{lead_email}")',
                f'(FROM "postmaster" BODY "{lead_email}")',
            ]
            is_bounced = False
            for b_q in bounce_queries:
                try:
                    b_status, b_data = imap.search(None, b_q)
                    if b_status == "OK" and b_data[0].split():
                        is_bounced = True
                        break
                except Exception:
                    pass

            if is_bounced:
                update_lead_status(db_path, lead_email, "BOUNCED", campaign_id=lead_cid)
                log(f"🔴 Bounce detected for {lead_email} (Campaign {lead_cid}). Marked as BOUNCED.")
                results.append({"campaign_id": lead_cid, "email": lead_email, "type": "BOUNCED", "detail": "NDR Bounce detected"})
                continue

            # 2. Check for direct replies referencing our Message-ID or from the lead's address
            has_replied = False
            matched_msg_nums = []

            if clean_id:
                try:
                    r_status, r_data = imap.search(None, f'HEADER In-Reply-To "{clean_id}"')
                    if r_status == "OK" and r_data[0].split():
                        has_replied = True
                        matched_msg_nums = r_data[0].split()
                except Exception:
                    pass

            if not has_replied:
                try:
                    r_status, r_data = imap.search(None, f'FROM "{lead_email}"')
                    if r_status == "OK" and r_data[0].split():
                        has_replied = True
                        matched_msg_nums = r_data[0].split()
                except Exception:
                    pass

            if has_replied:
                new_status = "REPLIED"
                opt_out_detected = False

                if matched_msg_nums:
                    try:
                        latest_num = matched_msg_nums[-1]
                        fetch_status, msg_parts = imap.fetch(latest_num, "(RFC822.TEXT)")
                        if fetch_status == "OK" and msg_parts:
                            for part in msg_parts:
                                if isinstance(part, tuple) and len(part) > 1:
                                    body_text = part[1].decode(errors="ignore")
                                    if _is_unsubscribe_reply(body_text):
                                        opt_out_detected = True
                                        break
                    except Exception:
                        pass

                if opt_out_detected:
                    new_status = "UNSUBSCRIBED"
                    log(f"⛔ Opt-out request detected from {lead_email} (Campaign {lead_cid}). Marked as UNSUBSCRIBED.")
                else:
                    log(f"🟢 Direct reply detected from {lead_email} (Campaign {lead_cid})! Sequence halted & marked as REPLIED.")

                update_lead_status(db_path, lead_email, new_status, campaign_id=lead_cid)
                results.append({"campaign_id": lead_cid, "email": lead_email, "type": new_status, "detail": "Incoming email matched"})

    return results
