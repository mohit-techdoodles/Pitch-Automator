import os
import json
from pathlib import Path
from typing import Optional, Dict, Any
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
SEQUENCES_PATH = BASE_DIR / "sequences.json"

# Load .env if present
load_dotenv(dotenv_path=ENV_PATH)

SETTING_KEYS = [
    "SMTP_HOST",
    "SMTP_PORT",
    "IMAP_HOST",
    "IMAP_PORT",
    "SENDER_EMAIL",
    "SENDER_NAME",
    "MAIL_APP_PASSWORD",
    "DAILY_SEND_LIMIT",
    "MIN_DELAY_SEC",
    "MAX_DELAY_SEC",
]

DEFAULT_SEQUENCES = {
    "1": {
        "step": 1,
        "delay_days": 0,
        "subject": "Quick idea for {company}",
        "body": (
            "Hi {company} team,\n\n"
            "I was looking at {website} and noticed an opportunity where our product "
            "could streamline your workflow.\n\n"
            "Would you be open to a brief 2-minute overview?\n\n"
            "Best,\n{sender_name}\n\n"
            "If this is not relevant, reply 'stop' and I will not follow up."
        ),
    },
    "2": {
        "step": 2,
        "delay_days": 3,
        "subject": "Re: Quick idea for {company}",
        "body": (
            "Hi {company} team,\n\n"
            "Following up on my note below in case it got buried. Happy to share a short summary "
            "if this is on your radar.\n\n"
            "Best,\n{sender_name}"
        ),
    },
    "3": {
        "step": 3,
        "delay_days": 5,
        "subject": "Re: Quick idea for {company}",
        "body": (
            "Hi {company} team,\n\n"
            "I will close the loop here so I do not crowd your inbox. Feel free to reach back out "
            "if this ever becomes a priority down the road.\n\n"
            "Best,\n{sender_name}"
        ),
    },
}


def _get_st_secret(key: str) -> Optional[str]:
    """Safely read a key from Streamlit secrets without failing in CLI/non-Streamlit runs."""
    try:
        import streamlit as st
        if hasattr(st, "secrets") and key in st.secrets:
            val = st.secrets[key]
            return str(val).strip() if val is not None else None
    except Exception:
        pass
    return None


def get_database_url() -> Optional[str]:
    """Resolve Neon/PostgreSQL DATABASE_URL from Streamlit secrets or environment variables."""
    for key in ("DATABASE_URL", "NEON_DATABASE_URL"):
        secret_val = _get_st_secret(key)
        if secret_val:
            return secret_val
        env_val = os.getenv(key)
        if env_val and env_val.strip():
            return env_val.strip()
    return None


def get_db_target() -> str:
    """Return active database target: Neon PostgreSQL URI if configured, else local SQLite path."""
    db_url = get_database_url()
    if db_url:
        return db_url
    return str(BASE_DIR / os.getenv("OUTREACH_DB", "outreach.db"))


def _safe_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except Exception:
        return default


def get_config() -> Dict[str, Any]:
    """
    Retrieve configuration settings with layered priority:
    Defaults -> .env / environment -> Streamlit st.secrets -> Cloud/Local DB app_settings.
    """
    load_dotenv(dotenv_path=ENV_PATH, override=True)
    db_target = get_db_target()

    raw: Dict[str, str] = {
        "SMTP_HOST": os.getenv("SMTP_HOST", "smtp.gmail.com"),
        "SMTP_PORT": os.getenv("SMTP_PORT", "587"),
        "IMAP_HOST": os.getenv("IMAP_HOST", "imap.gmail.com"),
        "IMAP_PORT": os.getenv("IMAP_PORT", "993"),
        "SENDER_EMAIL": os.getenv("SENDER_EMAIL", ""),
        "SENDER_NAME": os.getenv("SENDER_NAME", ""),
        "MAIL_APP_PASSWORD": os.getenv("MAIL_APP_PASSWORD", ""),
        "DAILY_SEND_LIMIT": os.getenv("DAILY_SEND_LIMIT", "40"),
        "MIN_DELAY_SEC": os.getenv("MIN_DELAY_SEC", "180"),
        "MAX_DELAY_SEC": os.getenv("MAX_DELAY_SEC", "420"),
    }

    # Layer: Streamlit Secrets (survives cloud restarts/sleeps)
    for key in SETTING_KEYS:
        secret_val = _get_st_secret(key)
        if secret_val is not None and secret_val != "":
            raw[key] = secret_val

    # Layer: Persisted Database Settings (Neon PostgreSQL or local SQLite)
    try:
        from db import get_db_settings, is_postgres
        if is_postgres(db_target) or Path(db_target).exists():
            db_settings = get_db_settings(db_target)
            for key in SETTING_KEYS:
                if key in db_settings and db_settings[key] != "":
                    raw[key] = db_settings[key]
    except Exception:
        pass

    from db import is_postgres
    return {
        "SMTP_HOST": raw["SMTP_HOST"],
        "SMTP_PORT": _safe_int(raw["SMTP_PORT"], 587),
        "IMAP_HOST": raw["IMAP_HOST"],
        "IMAP_PORT": _safe_int(raw["IMAP_PORT"], 993),
        "SENDER_EMAIL": raw["SENDER_EMAIL"],
        "SENDER_NAME": raw["SENDER_NAME"],
        "MAIL_APP_PASSWORD": raw["MAIL_APP_PASSWORD"],
        "DAILY_SEND_LIMIT": _safe_int(raw["DAILY_SEND_LIMIT"], 40),
        "MIN_DELAY_SEC": _safe_int(raw["MIN_DELAY_SEC"], 180),
        "MAX_DELAY_SEC": _safe_int(raw["MAX_DELAY_SEC"], 420),
        "DB_PATH": db_target,
        "IS_CLOUD_DB": is_postgres(db_target),
        "CSV_PATH": str(BASE_DIR / os.getenv("LEADS_CSV", "scraped_leads.csv")),
    }


def save_config(new_values: dict, db_path: Optional[str] = None):
    """Persist settings to Database (Neon/SQLite) and local .env file."""
    db_target = db_path or get_db_target()

    # 1. Save to Database (permanent across Streamlit Cloud sleeps/restarts when using Neon)
    from db import save_db_settings
    save_db_settings(db_target, new_values)

    # 2. Also mirror to local .env when running locally (ignore errors on read-only containers)
    try:
        current = {}
        if ENV_PATH.exists():
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        current[k.strip()] = v.strip().strip("'\"")

        current.update({k: str(v) for k, v in new_values.items()})

        with open(ENV_PATH, "w", encoding="utf-8") as f:
            f.write("# Pitch Automator Environment Configuration\n")
            for k, v in current.items():
                f.write(f'{k}="{v}"\n')

        load_dotenv(dotenv_path=ENV_PATH, override=True)
    except Exception:
        pass


def get_sequences(db_path: Optional[str] = None, *args, **kwargs) -> Dict[str, Any]:
    """Load sequences with priority: Database -> sequences.json -> DEFAULT_SEQUENCES."""
    active_db = db_path or get_db_target()

    # 1. Try loading from Database (Neon PostgreSQL or local SQLite)
    try:
        from db import get_db_sequences, is_postgres
        if is_postgres(active_db) or Path(active_db).exists():
            db_seqs = get_db_sequences(active_db)
            if db_seqs and len(db_seqs) > 0:
                return db_seqs
    except Exception:
        pass

    # 2. Try loading from sequences.json and seed database
    if SEQUENCES_PATH.exists():
        try:
            with open(SEQUENCES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data and isinstance(data, dict):
                    try:
                        from db import save_db_sequences
                        save_db_sequences(active_db, data)
                    except Exception:
                        pass
                    return data
        except Exception:
            pass

    # 3. Fallback to default sequences and persist
    save_sequences(DEFAULT_SEQUENCES, db_path=active_db)
    return DEFAULT_SEQUENCES


def save_sequences(sequences: Dict[str, Any], db_path: Optional[str] = None, *args, **kwargs):
    """Save updated sequence templates to Database (Neon/SQLite) and sequences.json."""
    active_db = db_path or get_db_target()

    # 1. Save to Database (permanent across Streamlit Cloud sleeps/restarts when using Neon)
    from db import save_db_sequences
    save_db_sequences(active_db, sequences)

    # 2. Mirror to local sequences.json (ignore errors on read-only containers)
    try:
        with open(SEQUENCES_PATH, "w", encoding="utf-8") as f:
            json.dump(sequences, f, indent=2)
    except Exception:
        pass
