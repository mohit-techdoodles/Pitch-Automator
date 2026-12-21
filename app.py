import streamlit as st
import pandas as pd
import json
import io
from datetime import datetime, timezone
import plotly.express as px

from config import get_config, save_config, get_sequences, save_sequences, BASE_DIR
from db import (
    init_db,
    get_campaigns,
    create_campaign,
    rename_campaign,
    get_lead_stats,
    get_daily_sent_count,
    get_leads,
    get_due_leads,
    import_leads_from_rows,
    update_lead_status,
    get_recent_send_logs,
    clear_database,
    mask_db_target,
    test_database_connection,
)
from inbox_sync import test_imap_connection, sync_inbox_events
from dispatcher import (
    test_smtp_connection,
    send_test_email,
    run_pitch_dispatch,
    build_message,
)

# Set page configuration
st.set_page_config(
    page_title="Pitch Automator - Cold Outreach Engine",
    page_icon="📨",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Custom CSS for polished interface
st.markdown(
    """
    <style>
    .main-header {
        font-size: 2.1rem;
        font-weight: 700;
        color: #1E293B;
        margin-bottom: 0.2rem;
    }
    .sub-header {
        font-size: 0.95rem;
        color: #64748B;
        margin-bottom: 0.8rem;
    }
    .campaign-pill {
        display: inline-block;
        background-color: #EFF6FF;
        color: #1D4ED8;
        border: 1px solid #BFDBFE;
        border-radius: 999px;
        padding: 4px 14px;
        font-size: 0.85rem;
        font-weight: 600;
        margin-bottom: 1.2rem;
    }
    .stTabs [data-baseweb="tab-list"] {
        gap: 8px;
    }
    .stTabs [data-baseweb="tab"] {
        padding: 10px 18px;
        font-weight: 600;
        border-radius: 6px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Load configuration and initialize database
cfg = get_config()
db_path = cfg["DB_PATH"]
init_db(db_path)

campaigns = get_campaigns(db_path)
campaign_map = {c["id"]: c for c in campaigns}
campaign_ids = [c["id"] for c in campaigns]

if "active_campaign_id" not in st.session_state or st.session_state["active_campaign_id"] not in campaign_map:
    st.session_state["active_campaign_id"] = campaign_ids[0] if campaign_ids else 1

# Sidebar: Campaign Switcher, Identity & System Summary
with st.sidebar:
    st.markdown("### 📨 Pitch Automator")
    st.caption("Plain-Text Multi-Step Outreach Worker")
    st.divider()

    # Campaign Selector
    st.markdown("**🎯 Active Campaign**")
    selected_cid = st.selectbox(
        "Select Campaign",
        options=campaign_ids,
        format_func=lambda cid: f"{campaign_map[cid]['name']}",
        key="active_campaign_id",
        label_visibility="collapsed",
    )
    active_campaign = campaign_map[selected_cid]
    active_campaign_name = active_campaign["name"]

    with st.expander("➕ New / Rename Campaign"):
        new_c_name = st.text_input("New Campaign Name", placeholder="e.g., Campaign 3 (Clinics)", key="new_c_name")
        if st.button("Create Campaign", use_container_width=True):
            if new_c_name.strip():
                new_cid = create_campaign(db_path, new_c_name.strip())
                # Seed default templates for new campaign immediately
                get_sequences(db_path=db_path, campaign_id=new_cid)
                st.session_state["active_campaign_id"] = new_cid
                st.success(f"Created '{new_c_name.strip()}'!")
                st.rerun()
            else:
                st.warning("Enter a campaign name first.")

        st.markdown("---")
        rename_val = st.text_input("Rename Current Campaign", value=active_campaign_name, key=f"rename_c_{selected_cid}")
        if st.button("Save Name", use_container_width=True):
            if rename_val.strip():
                rename_campaign(db_path, selected_cid, rename_val.strip())
                st.success("Campaign renamed!")
                st.rerun()

    st.divider()

    # Global Daily Quota Monitor (shared across campaigns using same mailbox)
    daily_limit = cfg.get("DAILY_SEND_LIMIT", 40)
    sent_today = get_daily_sent_count(db_path)
    quota_left = max(0, daily_limit - sent_today)
    progress_val = min(1.0, sent_today / daily_limit) if daily_limit > 0 else 0.0

    st.markdown("**Today's Send Quota (UTC, All Campaigns)**")
    st.progress(progress_val)
    st.markdown(f"**{sent_today}** / {daily_limit} sent today (`{quota_left}` remaining)")

    st.divider()
    st.markdown("**Quick Mailbox Check**")
    sender = cfg.get("SENDER_EMAIL")
    if sender:
        st.write(f"👤 `{sender}`")
    else:
        st.warning("Sender email not configured yet.")

    col_btn1, col_btn2 = st.columns(2)
    with col_btn1:
        if st.button("Test SMTP", use_container_width=True):
            with st.spinner("Checking SMTP..."):
                ok, msg = test_smtp_connection(cfg)
                if ok:
                    st.success("SMTP OK")
                else:
                    st.error(msg)
    with col_btn2:
        if st.button("Test IMAP", use_container_width=True):
            with st.spinner("Checking IMAP..."):
                ok, msg = test_imap_connection(cfg)
                if ok:
                    st.success("IMAP OK")
                else:
                    st.error(msg)

    st.divider()
    if cfg.get("IS_CLOUD_DB"):
        st.success("☁️ **Storage:** Neon PostgreSQL (Persistent)")
    else:
        st.warning("💾 **Storage:** Local SQLite (Temporary on Cloud)")
        st.caption("Add `DATABASE_URL` in Streamlit Secrets for permanent cloud storage.")

    st.caption("RFC 5322 Plain-Text | IMAP In-Reply-To Threading")

# Load sequence templates for the active campaign
try:
    sequences = get_sequences(db_path=db_path, campaign_id=selected_cid)
except Exception:
    sequences = get_sequences()

# Main Header
st.markdown('<div class="main-header">Python Pitch Automator</div>', unsafe_allow_html=True)
st.markdown(
    '<div class="sub-header">Self-hosted cold outreach engine with automatic reply/bounce sync and deliverability guardrails.</div>',
    unsafe_allow_html=True,
)
st.markdown(f'<div class="campaign-pill">🎯 Active Campaign: {active_campaign_name}</div>', unsafe_allow_html=True)

# Tabs
tab_overview, tab_leads, tab_sequences, tab_runner, tab_logs, tab_settings = st.tabs([
    "📊 Overview",
    "📥 Lead Ingestion",
    "✉️ Pitch Sequences",
    "🚀 Outreach Runner",
    "📜 Send Logs",
    "⚙️ Settings",
])

# ==========================================
# TAB 1: OVERVIEW & METRICS
# ==========================================
with tab_overview:
    stats = get_lead_stats(db_path, campaign_id=selected_cid)

    col1, col2, col3, col4, col5, col6 = st.columns(6)
    with col1:
        st.metric("Total Leads", stats["TOTAL"])
    with col2:
        st.metric("Pending", stats["PENDING"])
    with col3:
        st.metric("In Sequence", stats["IN_SEQUENCE"])
    with col4:
        st.metric("Replied 🎉", stats["REPLIED"])
    with col5:
        st.metric("Bounced 🔴", stats["BOUNCED"])
    with col6:
        st.metric("Completed", stats["COMPLETED"])

    st.write("")
    chart_col, due_col = st.columns([1, 1])

    with chart_col:
        st.subheader(f"Lead Status Breakdown ({active_campaign_name})")
        status_data = {
            "Status": ["Pending", "In Sequence", "Replied", "Bounced", "Completed", "Unsubscribed"],
            "Count": [
                stats["PENDING"],
                stats["IN_SEQUENCE"],
                stats["REPLIED"],
                stats["BOUNCED"],
                stats["COMPLETED"],
                stats["UNSUBSCRIBED"],
            ],
        }
        df_status = pd.DataFrame(status_data)
        df_status = df_status[df_status["Count"] > 0]

        if not df_status.empty:
            color_map = {
                "Pending": "#94A3B8",
                "In Sequence": "#3B82F6",
                "Replied": "#10B981",
                "Bounced": "#EF4444",
                "Completed": "#6366F1",
                "Unsubscribed": "#F59E0B",
            }
            fig = px.pie(
                df_status,
                names="Status",
                values="Count",
                hole=0.45,
                color="Status",
                color_discrete_map=color_map,
            )
            fig.update_layout(margin=dict(t=10, b=10, l=10, r=10), height=300)
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info(f"No leads in '{active_campaign_name}' yet. Upload a CSV in the **Lead Ingestion** tab.")

    with due_col:
        st.subheader("Upcoming / Due Pitches")
        all_due_leads = get_due_leads(db_path, max_step=len(sequences), campaign_id=selected_cid)
        if all_due_leads:
            due_display = []
            for d in all_due_leads[:5]:
                next_step = d["current_step"] + 1
                due_display.append({
                    "Email": d["email"],
                    "Company": d["company"],
                    "Next Step": f"Step {next_step}",
                    "Status": d["status"],
                    "Due At": d["next_send_at"] or "Immediate",
                })
            st.dataframe(pd.DataFrame(due_display), use_container_width=True, hide_index=True)
            st.caption(f"Showing up to 5 of {len(all_due_leads)} due leads. Run them in the **Outreach Runner** tab.")
        else:
            st.success("✅ No pitches are currently pending or due right now in this campaign!")

# ==========================================
# TAB 2: LEAD INGESTION & MANAGEMENT
# ==========================================
with tab_leads:
    st.subheader(f"1. Ingest Scraped Leads into: {active_campaign_name}")
    st.markdown(
        "Upload a CSV export containing verified leads (supports standard CSVs as well as **Lead Scrapper** hotel/hospital exports). "
        "Required: an email column (`email` or `Direct Email`). Existing leads in this campaign are **never overwritten**."
    )

    uploaded_file = st.file_uploader("Upload Leads CSV", type=["csv"], key=f"csv_up_{selected_cid}")
    if uploaded_file is not None:
        try:
            raw_df = pd.read_csv(uploaded_file)
            st.write(f"Previewing `{len(raw_df)}` rows from uploaded file:")
            st.dataframe(raw_df.head(5), use_container_width=True)

            cols = [c.lower().strip() for c in raw_df.columns]
            has_email = any("email" in c or "mail" in c for c in cols)

            if not has_email:
                st.error("Uploaded CSV must have an email column (e.g. 'Direct Email', 'email', 'contact_email').")
            else:
                if any("hospital" in c for c in cols):
                    st.info("🏥 **Lead Scrapper Hospital Format Detected:** Automatically mapping Hospital/Business Name ➔ Company, `Direct Email` ➔ Email, and Website.")
                elif any("hotel" in c for c in cols):
                    st.info("🏨 **Lead Scrapper Format Detected:** Automatically mapping `Hotel Name` ➔ Company, `Direct Email` ➔ Email, and `Official Website` ➔ Website.")

                if st.button(f"📥 Import Leads into {active_campaign_name}", type="primary"):
                    records = raw_df.to_dict(orient="records")
                    inserted, ignored = import_leads_from_rows(db_path, records, campaign_id=selected_cid)
                    st.success(
                        f"🎉 Imported {inserted} new lead(s) into '{active_campaign_name}'! "
                        f"({ignored} skipped due to duplicates, unlisted, or invalid emails)"
                    )
                    st.rerun()
        except Exception as e:
            st.error(f"Error reading CSV: {e}")

    st.divider()
    st.subheader(f"2. Lead Directory — {active_campaign_name}")

    col_filter1, col_filter2, col_export = st.columns([2, 3, 2])
    with col_filter1:
        status_filter = st.selectbox(
            "Filter by Status",
            ["ALL", "PENDING", "IN_SEQUENCE", "REPLIED", "BOUNCED", "COMPLETED", "UNSUBSCRIBED"],
            key=f"status_filter_{selected_cid}",
        )
    with col_filter2:
        search_query = st.text_input(
            "Search (email, company, website)",
            placeholder="Search keyword...",
            key=f"search_{selected_cid}",
        )
    with col_export:
        st.write("")
        st.write("")
        all_leads = get_leads(db_path, status="ALL", limit=10000, campaign_id=selected_cid)
        if all_leads:
            csv_buffer = io.StringIO()
            pd.DataFrame(all_leads).to_csv(csv_buffer, index=False)
            st.download_button(
                "Export Campaign CSV",
                data=csv_buffer.getvalue(),
                file_name=f"leads_campaign_{selected_cid}.csv",
                mime="text/csv",
                use_container_width=True,
            )

    leads_data = get_leads(
        db_path, status=status_filter, search=search_query, limit=500, campaign_id=selected_cid
    )
    if leads_data:
        df_leads = pd.DataFrame(leads_data)
        display_cols = ["email", "company", "country", "website", "current_step", "status", "next_send_at", "updated_at"]
        st.dataframe(df_leads[display_cols], use_container_width=True, hide_index=True)

        st.caption("Manual override: change status of an existing lead in this campaign")
        col_ov1, col_ov2, col_ov3 = st.columns([3, 2, 2])
        with col_ov1:
            lead_to_edit = st.selectbox("Select Lead Email", [l["email"] for l in leads_data], key=f"ov_email_{selected_cid}")
        with col_ov2:
            new_st = st.selectbox(
                "New Status",
                ["UNSUBSCRIBED", "REPLIED", "PENDING", "BOUNCED", "COMPLETED"],
                key=f"ov_st_{selected_cid}",
            )
        with col_ov3:
            st.write("")
            st.write("")
            if st.button("Apply Status Override", key=f"ov_btn_{selected_cid}"):
                update_lead_status(db_path, lead_to_edit, new_st, campaign_id=selected_cid)
                st.success(f"Updated {lead_to_edit} -> {new_st}")
                st.rerun()
    else:
        st.info(f"No leads found in '{active_campaign_name}' matching current criteria.")

# ==========================================
# TAB 3: PITCH SEQUENCES & TEMPLATES
# ==========================================
with tab_sequences:
    st.subheader(f"Email Sequence Builder — {active_campaign_name}")
    st.markdown(
        "Customize and save plain-text templates specifically for this campaign. "
        "Available variables: `{company}`, `{website}`, `{country}`, `{sender_name}`, `{sender_email}`."
    )

    # Campaign-scoped session_state keys so switching campaigns never bleeds text
    for s_k, s_d in sequences.items():
        sub_key = f"sub_{selected_cid}_{s_k}"
        body_key = f"body_{selected_cid}_{s_k}"
        delay_key = f"delay_{selected_cid}_{s_k}"
        if sub_key not in st.session_state:
            st.session_state[sub_key] = s_d.get("subject", "")
        if body_key not in st.session_state:
            st.session_state[body_key] = s_d.get("body", "")
        if delay_key not in st.session_state:
            st.session_state[delay_key] = int(s_d.get("delay_days", 0))

    def persist_current_sequences():
        to_save = {}
        for s_k in sorted(sequences.keys(), key=lambda x: int(x)):
            to_save[s_k] = {
                "step": int(s_k),
                "delay_days": int(st.session_state.get(f"delay_{selected_cid}_{s_k}", 0)),
                "subject": str(st.session_state.get(f"sub_{selected_cid}_{s_k}", "")),
                "body": str(st.session_state.get(f"body_{selected_cid}_{s_k}", "")),
            }
        save_sequences(to_save, db_path=db_path, campaign_id=selected_cid)
        return to_save

    # Action bar: Prominent Save & Backup/Restore
    col_act1, col_act2, col_act3 = st.columns([2, 1, 1])
    with col_act1:
        if st.button(f"💾 Save '{active_campaign_name}' Templates", type="primary", key=f"btn_save_top_{selected_cid}"):
            persist_current_sequences()
            st.success(f"✅ Templates for '{active_campaign_name}' permanently saved to Database!")
            st.rerun()
    with col_act2:
        seq_json_str = json.dumps(sequences, indent=2)
        st.download_button(
            "📤 Export JSON Backup",
            data=seq_json_str,
            file_name=f"pitch_sequences_campaign_{selected_cid}.json",
            mime="application/json",
            use_container_width=True,
            help="Download a backup copy of this campaign's templates.",
        )
    with col_act3:
        with st.popover("📥 Restore Backup"):
            uploaded_seq = st.file_uploader("Upload JSON Backup", type=["json"], key=f"upload_seq_backup_{selected_cid}")
            if uploaded_seq is not None:
                try:
                    loaded_seq = json.load(uploaded_seq)
                    if isinstance(loaded_seq, dict):
                        save_sequences(loaded_seq, db_path=db_path, campaign_id=selected_cid)
                        for k, v in loaded_seq.items():
                            st.session_state[f"sub_{selected_cid}_{k}"] = v.get("subject", "")
                            st.session_state[f"body_{selected_cid}_{k}"] = v.get("body", "")
                            st.session_state[f"delay_{selected_cid}_{k}"] = int(v.get("delay_days", 0))
                        st.success("Templates restored!")
                        st.rerun()
                except Exception as err:
                    st.error(f"Error loading file: {err}")

    st.write("")
    step_tabs = st.tabs([f"Step {k}" for k in sorted(sequences.keys(), key=lambda x: int(x))])

    updated_sequences = {}

    is_hospital_camp = "hospital" in active_campaign_name.lower()
    sample_lead = (
        {
            "company": "City Care Hospital Pvt. Ltd.",
            "website": "https://citycarehospital.com",
            "country": "IN",
            "email": "contact@citycarehospital.com",
        }
        if is_hospital_camp
        else {
            "company": "Acme Innovations Pvt. Ltd.",
            "website": "https://acme.com",
            "country": "US",
            "email": "contact@acme.com",
        }
    )

    for idx, step_key in enumerate(sorted(sequences.keys(), key=lambda x: int(x))):
        with step_tabs[idx]:
            col_cfg1, col_cfg2 = st.columns([2, 5])
            with col_cfg1:
                delay = st.number_input(
                    f"Delay Days before Step {step_key}",
                    min_value=0,
                    max_value=30,
                    key=f"delay_{selected_cid}_{step_key}",
                    help="Days to wait after the previous email was sent (0 for initial pitch).",
                )
            with col_cfg2:
                subject = st.text_input(
                    f"Subject Line (Step {step_key})",
                    key=f"sub_{selected_cid}_{step_key}",
                )
                if "{company}" in subject:
                    st.caption("🟢 High Deliverability: Subject contains `{company}` personalization.")
                else:
                    st.warning("⚠️ Deliverability Warning: Subject is missing `{company}`. Personalizing with `{company}` prevents messages from being flagged as spam.")

            body = st.text_area(
                f"Plain-Text Body (Step {step_key})",
                height=180,
                key=f"body_{selected_cid}_{step_key}",
            )

            updated_sequences[step_key] = {
                "step": int(step_key),
                "delay_days": delay,
                "subject": subject,
                "body": body,
            }

            st.markdown("##### 👁️ Live Preview for Sample Lead:")
            preview_msg, _ = build_message(
                lead=sample_lead,
                step_num=int(step_key),
                step_config=updated_sequences[step_key],
                sender_email=cfg.get("SENDER_EMAIL") or "outreach@yourdomain.com",
                sender_name=cfg.get("SENDER_NAME") or "Alex",
            )
            preview_box = f"**Subject:** {preview_msg['Subject']}\n\n```\n{preview_msg.get_content()}\n```"
            st.markdown(preview_box)
            st.caption("💡 *Intelligent Sanitizer automatically strips raw legal suffixes (e.g. 'Pvt. Ltd.', 'Inc.', 'LLC') so emails read naturally.*")

    st.write("")
    if st.button("💾 Save All Sequence Templates", type="primary", key=f"btn_save_bottom_{selected_cid}"):
        persist_current_sequences()
        st.success(f"Sequence templates for '{active_campaign_name}' permanently saved!")
        st.rerun()

# ==========================================
# TAB 4: OUTREACH RUNNER (DISPATCH & SYNC)
# ==========================================
with tab_runner:
    st.subheader("1. Inbound Inbox Sync (IMAP)")
    st.markdown("Polls your shared inbox for replies or mailer-daemon bounce notices across all campaigns to automatically halt sequences.")

    col_sync1, col_sync2 = st.columns([1, 2])
    with col_sync1:
        if st.button("🔄 Sync Inbox Events Now", use_container_width=True):
            with st.spinner("Connecting to IMAP & scanning inbox..."):
                sync_logs = []
                res = sync_inbox_events(db_path, cfg, log_callback=lambda m: sync_logs.append(m))
                st.session_state["sync_logs"] = sync_logs
                st.session_state["sync_results"] = res
                st.rerun()

    if "sync_logs" in st.session_state:
        st.write("IMAP Sync Execution Log:")
        st.code("\n".join(st.session_state["sync_logs"]), language="text")
        if st.session_state.get("sync_results"):
            st.dataframe(pd.DataFrame(st.session_state["sync_results"]), use_container_width=True)

    st.divider()
    st.subheader(f"2. Outbound Pitch Dispatcher (SMTP) — {active_campaign_name}")

    total_leads_count = stats["TOTAL"]
    quota_avail = quota_left

    # Shared dispatch options
    col_run_opt1, col_run_opt2, col_run_opt3 = st.columns(3)
    with col_run_opt1:
        dry_run_mode = st.checkbox(
            "🧪 Dry Run (Simulate without sending)",
            value=True,
            help="Logs the outgoing pitches without actually connecting to SMTP server.",
            key=f"dry_run_{selected_cid}",
        )
    with col_run_opt2:
        max_batch = st.number_input(
            "Max leads to send in this batch",
            min_value=1,
            max_value=max(1, quota_avail),
            value=min(5, max(1, quota_avail)),
            key=f"max_batch_{selected_cid}",
        )
    with col_run_opt3:
        bypass_delay = st.checkbox(
            "⚡ Fast Mode (Skip 3-7m delay)",
            value=True,
            help="Skips the sleep window between emails (useful for testing or small initial batches).",
            key=f"bypass_delay_{selected_cid}",
        )

    st.markdown("---")
    col_disp_a, col_disp_b = st.columns(2)

    # --- A) Standard Batch Dispatch (All Due Steps) ---
    with col_disp_a:
        st.markdown("#### 🚀 Standard Campaign Dispatch")
        st.caption("Sends Step 1 to new Pending leads, plus any follow-ups whose delay days have elapsed.")

        ignore_delay_toggle = st.checkbox(
            "⚡ Send Immediately (Ignore scheduled delay days)",
            value=False,
            help="Check this to send due follow-ups without waiting for scheduled delay days.",
            key=f"ignore_delay_{selected_cid}",
        )

        due_list = get_due_leads(
            db_path, max_step=len(sequences), ignore_delay=ignore_delay_toggle, campaign_id=selected_cid
        )

        st.info(f"📋 **{len(due_list)}** lead(s) ready in '{active_campaign_name}' | ⏳ **{quota_avail}** daily quota left")

        if total_leads_count == 0:
            st.warning("⚠️ No leads imported in this campaign yet. Upload a CSV in **Lead Ingestion** first.")
        elif quota_avail <= 0:
            st.error("⛔ Daily quota reached across your shared mailbox.")
        elif len(due_list) == 0:
            st.info("ℹ️ No leads are due right now (waiting for follow-up delay).")

        is_dispatch_disabled = (quota_avail <= 0 or len(due_list) == 0)
        run_standard = st.button(
            "🚀 Start Outreach Dispatch",
            type="primary",
            disabled=is_dispatch_disabled,
            use_container_width=True,
            key=f"btn_dispatch_{selected_cid}",
        )

    # --- B) Dedicated Manual Step 2 Follow-Up Button ---
    with col_disp_b:
        st.markdown("#### 📩 Manual Step 2 Follow-Up")
        st.caption("Sends Step 2 (threaded into Step 1) to all leads in this campaign currently waiting at Step 1.")

        step2_ignore_delay = st.checkbox(
            "⚡ Ignore 3-day wait (Send Step 2 now)",
            value=True,
            help="When checked, immediately sends Step 2 to all leads that received Step 1 without waiting 3 days.",
            key=f"step2_ignore_{selected_cid}",
        )

        step2_all_waiting = get_due_leads(
            db_path, max_step=len(sequences), ignore_delay=True, campaign_id=selected_cid, step_filter=2
        )
        step2_targets = (
            step2_all_waiting
            if step2_ignore_delay
            else get_due_leads(
                db_path, max_step=len(sequences), ignore_delay=False, campaign_id=selected_cid, step_filter=2
            )
        )

        st.info(
            f"📩 **{len(step2_targets)}** lead(s) ready for Step 2 "
            f"({len(step2_all_waiting)} total at Step 1 in '{active_campaign_name}')"
        )

        if len(step2_all_waiting) == 0:
            st.caption("No leads are currently waiting at Step 1 in this campaign.")
        elif len(step2_targets) == 0:
            st.caption("Leads at Step 1 are still within their 3-day delay window. Check 'Ignore 3-day wait' above to send now.")

        is_step2_disabled = (quota_avail <= 0 or len(step2_targets) == 0)
        run_step2 = st.button(
            "📩 Send Step 2 Follow-Up Email Now",
            type="primary",
            disabled=is_step2_disabled,
            use_container_width=True,
            key=f"btn_step2_{selected_cid}",
        )

    # Execute whichever dispatch button was clicked
    if run_standard or run_step2:
        log_box = st.empty()
        logs_accum = []

        def log_stream(m: str):
            logs_accum.append(m)
            log_box.code("\n".join(logs_accum), language="text")

        with st.spinner("Processing outreach batch..."):
            # Auto-sync IMAP replies/bounces before sending manual Step 2 (if live & IMAP configured)
            if run_step2 and not dry_run_mode:
                if cfg.get("IMAP_HOST") and cfg.get("SENDER_EMAIL") and cfg.get("MAIL_APP_PASSWORD"):
                    log_stream("🔄 Auto-checking IMAP inbox for replies/bounces before sending Step 2...")
                    try:
                        sync_inbox_events(db_path, cfg, log_callback=log_stream, campaign_id=selected_cid)
                    except Exception as sync_err:
                        log_stream(f"⚠️ IMAP pre-check warning (continuing): {sync_err}")

            result = run_pitch_dispatch(
                db_path=db_path,
                config=cfg,
                sequences=sequences,
                max_to_send=int(max_batch),
                dry_run=dry_run_mode,
                sleep_between=not bypass_delay,
                ignore_delay=(step2_ignore_delay if run_step2 else ignore_delay_toggle),
                campaign_id=selected_cid,
                step_filter=(2 if run_step2 else None),
                log_callback=log_stream,
            )
            st.success(f"Batch completed for '{active_campaign_name}'! Processed: {result.get('sent', 0)} email(s).")

    st.divider()
    st.subheader("3. Single Email Deliverability Test")
    st.caption("Send a 1-off test message to verify STARTTLS, plain-text headers, and inbox placement.")

    col_test1, col_test2 = st.columns([3, 1])
    with col_test1:
        test_email_addr = st.text_input("Your Test Recipient Email", placeholder="yourname@gmail.com")
    with col_test2:
        st.write("")
        st.write("")
        if st.button("Send Test Email", use_container_width=True):
            if not test_email_addr or "@" not in test_email_addr:
                st.error("Please provide a valid recipient email.")
            else:
                with st.spinner("Sending test pitch..."):
                    ok, res = send_test_email(cfg, test_email_addr)
                    if ok:
                        st.success(res)
                    else:
                        st.error(res)

# ==========================================
# TAB 5: AUDIT SEND LOGS
# ==========================================
with tab_logs:
    st.subheader("Outreach Audit Log (`send_log`)")
    st.markdown("Every sent message is committed immediately upon SMTP acceptance across all campaigns.")

    log_scope = st.radio(
        "Log View",
        [f"Active Campaign ({active_campaign_name})", "All Campaigns"],
        horizontal=True,
        key=f"log_scope_{selected_cid}",
    )
    filter_cid = selected_cid if log_scope.startswith("Active Campaign") else None

    logs = get_recent_send_logs(db_path, limit=200, campaign_id=filter_cid)
    if logs:
        df_logs = pd.DataFrame(logs)
        st.dataframe(df_logs, use_container_width=True, hide_index=True)

        csv_logs = io.StringIO()
        df_logs.to_csv(csv_logs, index=False)
        st.download_button(
            "Download Send Logs CSV",
            data=csv_logs.getvalue(),
            file_name="outreach_send_log.csv",
            mime="text/csv",
        )
    else:
        st.info("No emails have been dispatched yet for this view. Outgoing emails will appear here automatically.")

# ==========================================
# TAB 6: SETTINGS & MAILBOX CONFIGURATION
# ==========================================
with tab_settings:
    st.subheader("Shared Mailbox & Operational Settings")
    if cfg.get("IS_CLOUD_DB"):
        st.success(
            "☁️ **Cloud Persistence Active (Neon PostgreSQL):** All settings, campaign templates, leads, and send logs "
            "saved here are stored permanently in Neon DB and survive Streamlit Cloud sleeps or restarts."
        )
    else:
        st.info(
            "💾 **Local Storage Mode:** Settings are saved to local `.env` and SQLite. "
            "To persist across Streamlit Cloud restarts, add `DATABASE_URL` in **Manage app → Settings → Secrets**."
        )
    st.caption("These SMTP/IMAP credentials and daily send limits are shared across all campaigns. Always use a **secondary warmed domain**.")

    with st.form("settings_form"):
        col_s1, col_s2 = st.columns(2)
        with col_s1:
            st.markdown("##### 📤 Outbound SMTP Settings")
            smtp_h = st.text_input("SMTP Host", value=cfg.get("SMTP_HOST", "smtp.gmail.com"))
            smtp_p = st.number_input("SMTP Port (587 STARTTLS, 465 SSL)", min_value=1, max_value=65535, value=int(cfg.get("SMTP_PORT", 587)))

        with col_s2:
            st.markdown("##### 📥 Inbound IMAP Settings")
            imap_h = st.text_input("IMAP Host", value=cfg.get("IMAP_HOST", "imap.gmail.com"))
            imap_p = st.number_input("IMAP Port (993 SSL)", min_value=1, max_value=65535, value=int(cfg.get("IMAP_PORT", 993)))

        st.markdown("##### 👤 Sender Identity & Credentials")
        col_c1, col_c2, col_c3 = st.columns([2, 2, 3])
        with col_c1:
            sender_em = st.text_input("Sender Email Address", value=cfg.get("SENDER_EMAIL", ""))
        with col_c2:
            sender_nm = st.text_input("Sender Display Name", value=cfg.get("SENDER_NAME", ""))
        with col_c3:
            app_pw = st.text_input("Mailbox App Password", value=cfg.get("MAIL_APP_PASSWORD", ""), type="password")

        st.markdown("##### 🛡️ Deliverability & Pacing Guardrails (Shared Quota)")
        col_g1, col_g2, col_g3 = st.columns(3)
        with col_g1:
            d_limit = st.number_input("Daily Send Limit (per UTC day)", min_value=1, max_value=200, value=int(cfg.get("DAILY_SEND_LIMIT", 40)), help="Shared across all campaigns. Recommended max 40-50 per warmed mailbox.")
        with col_g2:
            min_d = st.number_input("Min Delay Between Sends (seconds)", min_value=5, max_value=600, value=int(cfg.get("MIN_DELAY_SEC", 180)))
        with col_g3:
            max_d = st.number_input("Max Delay Between Sends (seconds)", min_value=10, max_value=1200, value=int(cfg.get("MAX_DELAY_SEC", 420)))

        save_btn = st.form_submit_button("💾 Save Settings Permanently", type="primary")
        if save_btn:
            new_settings = {
                "SMTP_HOST": smtp_h.strip(),
                "SMTP_PORT": int(smtp_p),
                "IMAP_HOST": imap_h.strip(),
                "IMAP_PORT": int(imap_p),
                "SENDER_EMAIL": sender_em.strip(),
                "SENDER_NAME": sender_nm.strip(),
                "MAIL_APP_PASSWORD": app_pw.strip(),
                "DAILY_SEND_LIMIT": int(d_limit),
                "MIN_DELAY_SEC": int(min_d),
                "MAX_DELAY_SEC": int(max_d),
            }
            save_config(new_settings, db_path=db_path)
            st.success("✅ Configuration saved permanently!")
            st.rerun()

    st.divider()
    st.markdown("##### 🗄️ Database Storage & Diagnostics")
    col_db1, col_db2 = st.columns([3, 1])
    with col_db1:
        st.text(f"Active Backend: {mask_db_target(db_path)}")
        st.text(f"App Directory: {BASE_DIR}")
    with col_db2:
        if st.button("Test Database", use_container_width=True):
            ok, msg = test_database_connection(db_path)
            if ok:
                st.success(msg)
            else:
                st.error(msg)

    st.divider()
    with st.expander(f"🗑️ Danger Zone: Reset / Clear '{active_campaign_name}' Leads"):
        st.warning(
            f"⚠️ Warning: This will permanently delete all leads from **{active_campaign_name}** "
            "(other campaigns, saved settings, and templates are preserved)."
        )
        col_wipe1, col_wipe2 = st.columns([2, 1])
        with col_wipe1:
            wipe_logs = st.checkbox("Also reset send history & audit logs for this campaign", value=True)
        with col_wipe2:
            st.write("")
            if st.button(f"🚨 Clear '{active_campaign_name}'", type="primary"):
                clear_database(db_path, clear_logs=wipe_logs, campaign_id=selected_cid)
                st.success(f"✅ Cleared leads for '{active_campaign_name}'!")
                st.rerun()
