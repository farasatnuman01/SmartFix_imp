"""SmartFix customer portal: accounts, AI repair guidance and marketplace tools."""

from datetime import date, datetime, timezone
import html
import sqlite3

import streamlit as st

from auth import authenticate, hash_password, start_session, require_role
from database import (
    create_customer,
    get_user_by_email,
    get_connection,
    list_technicians,
)
from groq_client import ask_groq


CATEGORIES = [
    ("Cars", "🚗", "Vehicle inspection, servicing and repairs"),
   # ("Bikes", "🏍️", "Motorcycle and bike maintenance"),
    ("Home appliances", "🏠", "Fridges, washing machines and more"),
    ("Plumbing", "🚰", "Leaks, taps, pipes and water systems"),
    
]
CATEGORY_NAMES = [item[0] for item in CATEGORIES]

AI_SYSTEM_PROMPT = """You are SmartFix's AI Repair Assistant, helping customers understand repair and
maintenance problems before they hire a technician.

Your responsibilities:
- Ask one or two useful follow-up questions at a time. Adapt questions to the
  customer's previous answers. Do not ask questions already answered.
- Explain plausible causes in simple language, clearly distinguishing possibilities
  from confirmed faults. Never claim that you have physically diagnosed an item.
- Give only low-risk, non-invasive checks that an ordinary customer can safely do.
- Ask for the product type, approximate age, symptoms, when the issue started,
  error codes, unusual sounds/smells, and any recent changes when relevant.
- When enough information is available, summarize the symptoms, list the most
  plausible causes, suggest safe next steps, and say when a technician is needed.
- Keep answers concise, friendly and practical.

SAFETY RULES:
- For gas leaks, smoke, fire, burning smells, sparking, exposed wiring, electric
  shock, flooding near electricity, fuel leaks, brake/steering faults, airbags,
  high-voltage batteries, refrigerant handling, or other serious hazards, advise
  the customer to stop using the item if safe, keep away, and contact emergency
  services or a qualified professional as appropriate.
- Never instruct users to open live electrical equipment, bypass safety devices,
  work on gas lines, handle refrigerants, disable vehicle safety systems, or
  perform hazardous mechanical repairs.
- Do not invent prices, warranty eligibility, technician availability or credentials.
- Do not request passwords, payment card details, or unnecessary personal data.

You are an informational assistant, not a substitute for a qualified technician."""


# -----------------------------------------------------------------------------
# Database helpers. These use the tables already created by database.py.
# -----------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _ensure_customer_tables():
    """Create customer feature tables without changing existing account records."""
    with get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS repair_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                issue_description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                technician_id INTEGER,
                FOREIGN KEY(customer_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(technician_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS warranties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                purchase_date TEXT DEFAULT '',
                warranty_end_date TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(customer_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repair_request_id INTEGER NOT NULL,
                technician_id INTEGER NOT NULL,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'requested',
                created_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(repair_request_id) REFERENCES repair_requests(id) ON DELETE CASCADE,
                FOREIGN KEY(technician_id) REFERENCES users(id)
            );
            """
        )


def _customer_rows(sql, params=()):
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _customer_one(sql, params=()):
    with get_connection() as conn:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None


def _create_repair_request(customer_id, category, description):
    with get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO repair_requests
               (customer_id, category, issue_description, status, created_at)
               VALUES (?, ?, ?, 'open', ?)""",
            (customer_id, category, description.strip(), _now_iso()),
        )
        return cursor.lastrowid


def _save_warranty(customer_id, product_name, purchase_date, warranty_end_date):
    with get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO warranties
               (customer_id, product_name, purchase_date, warranty_end_date, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                customer_id,
                product_name.strip(),
                purchase_date.isoformat() if purchase_date else "",
                warranty_end_date.isoformat() if warranty_end_date else "",
                _now_iso(),
            ),
        )
        return cursor.lastrowid


def _get_repair_history(customer_id):
    return _customer_rows(
        """SELECT id, category, issue_description, status, created_at
           FROM repair_requests WHERE customer_id = ? ORDER BY id DESC""",
        (customer_id,),
    )


def _get_warranties(customer_id):
    return _customer_rows(
        """SELECT id, product_name, purchase_date, warranty_end_date, created_at
           FROM warranties WHERE customer_id = ? ORDER BY id DESC""",
        (customer_id,),
    )


def _get_appointments(customer_id):
    return _customer_rows(
        """SELECT a.id, a.scheduled_at, a.status,
                  r.category, r.issue_description,
                  u.full_name AS technician_name
           FROM appointments a
           JOIN repair_requests r ON r.id = a.repair_request_id
           JOIN users u ON u.id = a.technician_id
           WHERE r.customer_id = ?
           ORDER BY a.scheduled_at DESC""",
        (customer_id,),
    )


# -----------------------------------------------------------------------------
# Authentication
# -----------------------------------------------------------------------------

def render_auth():
    st.markdown("## Welcome to SmartFix")
    st.caption("Sign in to manage repairs, find professionals and get AI-guided support.")
    login_tab, signup_tab = st.tabs(["Sign in", "Create account"])

    with login_tab:
        with st.form("smartfix_customer_login"):
            email = st.text_input("Email address", placeholder="you@example.com")
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in to SmartFix", use_container_width=True)
        if submitted:
            if not email.strip() or not password:
                st.error("Enter your email address and password.")
            else:
                user = authenticate(email.strip(), password, "customer")
                if user:
                    start_session(user)
                    st.rerun()
                else:
                    st.error("Incorrect email, password or account type.")

    with signup_tab:
        with st.form("smartfix_customer_signup"):
            full_name = st.text_input("Full name", placeholder="Your full name")
            new_email = st.text_input("Email address", placeholder="you@example.com", key="customer_signup_email")
            new_password = st.text_input("Create password", type="password", key="customer_signup_password")
            confirm_password = st.text_input("Confirm password", type="password")
            consent = st.checkbox("I confirm that the information provided is accurate.")
            submitted = st.form_submit_button("Create customer account", use_container_width=True)

        if submitted:
            clean_name = full_name.strip()
            clean_email = new_email.strip().lower()
            if not clean_name or not clean_email or not new_password:
                st.error("Please complete all required fields.")
            elif "@" not in clean_email or "." not in clean_email.split("@")[-1]:
                st.error("Enter a valid email address.")
            elif len(new_password) < 8:
                st.error("Your password must contain at least 8 characters.")
            elif new_password != confirm_password:
                st.error("The passwords do not match.")
            elif not consent:
                st.error("Please confirm that your details are accurate.")
            elif get_user_by_email(clean_email):
                st.error("An account with this email already exists. Please sign in.")
            else:
                try:
                    create_customer(clean_name, clean_email, hash_password(new_password))
                    st.success("Your account has been created. Please open the Sign in tab.")
                except sqlite3.IntegrityError:
                    st.error("This email is already registered. Please sign in instead.")
                except Exception as exc:
                    st.error(f"We could not create your account: {exc}")


# -----------------------------------------------------------------------------
# Customer dashboard sections
# -----------------------------------------------------------------------------

def _navigate_customer(section):
    """Queue navigation; the radio widget state is updated at the next run start."""
    st.session_state["customer_section"] = section
    st.session_state["pending_customer_navigation"] = section


def _render_category_cards():
    st.markdown("### Explore repair categories")
    st.caption("Choose the type of service you need.")
    columns = st.columns(4)
    for index, (name, emoji, description) in enumerate(CATEGORIES):
        with columns[index % 4]:
            with st.container(border=True):
                st.markdown(f"<div style='font-size:2rem'>{emoji}</div>", unsafe_allow_html=True)
                st.markdown(f"**{name}**")
                st.caption(description)
                st.button(
                    "Select",
                    key=f"choose_category_{index}",
                    use_container_width=True,
                    on_click=lambda category=name: (
                        st.session_state.update({"selected_repair_category": category}),
                        _navigate_customer("AI Repair Assistant"),
                    ),
                )


def _render_overview(user):
    repairs = _get_repair_history(user["id"])
    appointments = _get_appointments(user["id"])
    warranties = _get_warranties(user["id"])

    metric1, metric2, metric3 = st.columns(3)
    metric1.metric("Repair requests", len(repairs))
    metric2.metric("Warranty records", len(warranties))
    metric3.metric("Appointments", len(appointments))

    _render_category_cards()

    st.markdown("### Start with SmartFix AI")
    with st.container(border=True):
        st.write("Choose a category above, then describe the issue in a conversation. You only create a repair request if you decide to find a technician.")
        st.button(
            "Start AI repair conversation",
            type="primary",
            use_container_width=True,
            on_click=lambda: _navigate_customer("AI Repair Assistant"),
        )

    st.markdown("### Why use SmartFix?")
    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("#### 🧠 AI guidance")
        st.caption("Understand possible causes before arranging a repair.")
    with c2:
        st.markdown("#### 🛡️ Warranty awareness")
        st.caption("Keep product and warranty dates organised.")
    with c3:
        st.markdown("#### 🧰 Verified professionals")
        st.caption("Browse technician profiles reviewed by SmartFix admins.")


def _is_explicit_technician_request(text):
    text = (text or "").lower()
    phrases = (
        "call a technician", "need a technician", "send a technician",
        "book a technician", "hire a technician", "find a technician",
        "want a mechanic", "need a mechanic", "call a mechanic",
        "send someone", "need someone to repair", "professional repair",
        "i want a technician", "i need a professional", "visit my home",
    )
    return any(phrase in text for phrase in phrases)


def _is_dissatisfied(text):
    text = (text or "").lower()
    phrases = (
        "not satisfied", "not helping", "didn't help", "did not help",
        "still not working", "still doesn't work", "still does not work",
        "problem is not solved", "not solved", "same problem", "no improvement",
        "this is not working", "i tried that", "tried it but",
    )
    return any(phrase in text for phrase in phrases)


def _requires_professional_now(text, category):
    text = (text or "").lower()
    urgent_terms = (
        "brake", "brakes", "steering", "fuel leak", "petrol leak", "gas leak",
        "smoke", "fire", "burning smell", "sparking", "electric shock",
        "exposed wire", "live wire", "high voltage", "airbag", "refrigerant leak",
    )
    return any(term in text for term in urgent_terms)


def _conversation_summary(category, history):
    lines = []
    for item in history[-12:]:
        role = "Customer" if item.get("role") == "user" else "SmartFix AI"
        content = str(item.get("content", "")).strip()
        if content:
            lines.append(f"{role}: {content}")
    transcript = "\n".join(lines)
    return f"AI-assisted {category} repair request. Conversation details:\n{transcript}"[:6000]


def _escalate_to_technicians(user, category, history, reason="Customer requested professional help"):
    """Save the conversation as a repair request and open SmartFix's technician marketplace."""
    chat_key = f"smartfix_chat_{user['id']}"
    request_key = f"smartfix_request_{user['id']}"
    request_id = st.session_state.get(request_key)
    if not request_id:
        request_id = _create_repair_request(
            user["id"], category, _conversation_summary(category, history)
        )
        st.session_state[request_key] = request_id
    st.session_state["technician_filter_category"] = category
    st.session_state["technician_request_id"] = request_id
    st.session_state["technician_escalation_reason"] = reason
    # Do not mutate a widget key after its widget has been instantiated.
    # Apply the pending navigation at the start of the next dashboard run.
    st.session_state["customer_section"] = "Technicians"
    st.session_state["pending_customer_navigation"] = "Technicians"
    st.rerun()


def _render_ai_assistant(user):
    st.subheader("🧠 SmartFix AI Repair Assistant")
    st.write("Describe the issue in your own words. SmartFix AI will ask relevant questions and suggest safe next steps.")

    current_category = st.session_state.get("selected_repair_category", CATEGORY_NAMES[0])
    if current_category not in CATEGORY_NAMES:
        current_category = CATEGORY_NAMES[0]
    selected_category = st.selectbox(
        "What needs repair?", CATEGORY_NAMES,
        index=CATEGORY_NAMES.index(current_category), key="ai_category",
    )
    st.session_state["selected_repair_category"] = selected_category

    chat_key = f"smartfix_chat_{user['id']}"
    request_key = f"smartfix_request_{user['id']}"
    if chat_key not in st.session_state:
        st.session_state[chat_key] = []
    chat_history = st.session_state[chat_key]

    top_left, top_right = st.columns([3, 1])
    with top_left:
        st.caption("AI guidance is informational. It cannot confirm a physical fault.")
    with top_right:
        if st.button("Start new chat", use_container_width=True):
            st.session_state[chat_key] = []
            st.session_state.pop(request_key, None)
            st.rerun()

    for message in chat_history:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

    if not chat_history:
        with st.chat_message("assistant"):
            st.markdown(
                f"Hello {user['full_name'].split()[0]}! What issue are you experiencing with your **{selected_category.lower()}**? "
                "Tell me what happened, when it started, and any unusual sounds, smells or warning signs."
            )

    prompt = st.chat_input("Describe the problem or answer the assistant's question...")
    if prompt:
        clean_prompt = prompt.strip()
        chat_history.append({"role": "user", "content": clean_prompt})
        st.session_state[chat_key] = chat_history

        # Explicit requests, dissatisfaction and safety-critical symptoms go to our marketplace.
        if _is_explicit_technician_request(clean_prompt):
            escalation_reason = "Customer asked for a technician"
        elif _is_dissatisfied(clean_prompt):
            escalation_reason = "Customer was not satisfied with AI troubleshooting"
        elif _requires_professional_now(clean_prompt, selected_category):
            escalation_reason = "Safety-critical symptom requires professional inspection"
        else:
            escalation_reason = None

        if escalation_reason:
            chat_history.append({
                "role": "assistant",
                "content": "I understand. For this issue, professional assistance is the safer next step. I'll show you verified SmartFix technicians for this service category.",
            })
            st.session_state[chat_key] = chat_history
            _escalate_to_technicians(user, selected_category, chat_history, escalation_reason)

        messages = [{
            "role": "system",
            "content": AI_SYSTEM_PROMPT + f"\n\nSelected service category: {selected_category}.",
        }]
        messages.extend(chat_history[-14:])
        try:
            with st.chat_message("user"):
                st.markdown(clean_prompt)
            with st.chat_message("assistant"):
                with st.spinner("SmartFix AI is thinking..."):
                    answer = ask_groq(messages, temperature=0.25, max_tokens=750)
                if not answer or not answer.strip():
                    raise RuntimeError("The AI returned an empty response. Please try again.")
                st.markdown(answer)
            chat_history.append({"role": "assistant", "content": answer.strip()})
            st.session_state[chat_key] = chat_history
            if _is_dissatisfied(clean_prompt):
                st.session_state["offer_technician_escalation"] = True
        except Exception as exc:
            chat_history.pop()
            st.session_state[chat_key] = chat_history
            st.error(
                "The AI assistant could not respond. Check your Groq API key and model in Streamlit secrets. "
                f"Details: {exc}"
            )

    user_turns = sum(1 for item in chat_history if item.get("role") == "user")
    st.divider()
    if user_turns >= 3 or st.session_state.get("offer_technician_escalation"):
        st.markdown("### Would you like a professional to take a look?")
        st.caption("If the suggestions have not resolved the issue, you can browse SmartFix technicians whose profiles have been verified by our admin team.")
        left, right = st.columns(2)
        with left:
            if st.button("Yes, find a verified technician", type="primary", use_container_width=True):
                _escalate_to_technicians(user, selected_category, chat_history, "Customer chose professional assistance")
        with right:
            if st.button("Continue with AI", use_container_width=True):
                st.session_state["offer_technician_escalation"] = False
                st.rerun()
    else:
        if st.button("Find a verified technician instead", use_container_width=True):
            _escalate_to_technicians(user, selected_category, chat_history, "Customer chose professional assistance")

    st.info("Your repair request is saved automatically when you choose to find a technician. You do not need to fill in a separate request form first.")


def _render_repair_history(user):
    st.subheader("🧾 Repair history")
    records = _get_repair_history(user["id"])
    if not records:
        st.info("You have not created any repair requests yet. Start from the Overview or AI Repair Assistant tab.")
        return

    for record in records:
        with st.container(border=True):
            top_left, top_right = st.columns([3, 1])
            with top_left:
                st.markdown(f"**Request #{record['id']} · {record['category']}**")
                st.write(record["issue_description"])
                st.caption(f"Created: {record['created_at']}")
            with top_right:
                status = (record.get("status") or "open").replace("_", " ").title()
                st.metric("Status", status)


def _render_warranty(user):
    st.subheader("🛡️ Warranty records")
    st.warning(
        "Before using an independent repair service, check the manufacturer's warranty terms and authorised-service requirements. "
        "SmartFix does not determine warranty eligibility in this version."
    )
    with st.form(f"add_warranty_{user['id']}"):
        product_name = st.text_input("Product name", placeholder="e.g. Samsung refrigerator")
        today = date.today()
        purchase_date = st.date_input("Purchase date", value=today, max_value=today)
        warranty_end_date = st.date_input("Warranty expiry date", value=today)
        submitted = st.form_submit_button("Save warranty record", use_container_width=True)
    if submitted:
        if not product_name.strip():
            st.error("Enter a product name.")
        elif warranty_end_date < purchase_date:
            st.error("The warranty expiry date cannot be earlier than the purchase date.")
        else:
            try:
                _save_warranty(user["id"], product_name, purchase_date, warranty_end_date)
                st.success("Warranty record saved.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save warranty record: {exc}")

    records = _get_warranties(user["id"])
    st.markdown("### Your saved products")
    if not records:
        st.info("No warranty records yet. Add a product above to keep its dates organised.")
        return

    today = date.today()
    for record in records:
        expiry = record.get("warranty_end_date") or ""
        try:
            expiry_date = date.fromisoformat(expiry)
            if expiry_date < today:
                status = "Expiry date passed"
            else:
                status = "Expiry date not yet reached"
        except ValueError:
            status = "Date not available"
        with st.container(border=True):
            st.markdown(f"**{record['product_name']}**")
            st.write(f"Purchase date: {record.get('purchase_date') or 'Not provided'}")
            st.write(f"Warranty expiry: {expiry or 'Not provided'}")
            st.caption(f"Date-based reminder only — not confirmation of warranty coverage. {status}.")


def _category_matches(technician_categories, selected_category):
    stored = (technician_categories or "").lower()
    aliases = {
        "bikes": ("bikes", "motorcycle", "motorcycles"),
        "home appliances": ("home appliances", "washing machines", "refrigerators", "appliances"),
        "air conditioning": ("air conditioning", "air conditioner", "ac"),
        "generators & pumps": ("generators", "pumps", "generator"),
    }
    terms = aliases.get(selected_category.lower(), (selected_category.lower(),))
    return any(term in stored for term in terms)


def _render_technicians(user):
    st.subheader("🧰 SmartFix verified technician marketplace")
    st.write("Browse service providers who have been approved by the SmartFix admin team. These are SmartFix profiles, not a general list of local businesses.")

    selected_category = st.session_state.get(
        "technician_filter_category", st.session_state.get("selected_repair_category", CATEGORY_NAMES[0])
    )
    if selected_category not in CATEGORY_NAMES:
        selected_category = CATEGORY_NAMES[0]
    st.markdown(f"**Service requested:** {selected_category}")
    reason = st.session_state.get("technician_escalation_reason")
    if reason:
        st.success("Your AI conversation has been saved as a repair request. Now choose a verified SmartFix technician.")

    technicians = list_technicians("verified")
    if not technicians:
        st.info("There are no admin-verified SmartFix technicians yet. Please check again after technicians have been approved.")
        return

    cities = sorted({str(tech.get("city", "")).strip() for tech in technicians if tech.get("city")})
    c1, c2 = st.columns(2)
    with c1:
        category_filter = st.selectbox(
            "Service expertise", CATEGORY_NAMES,
            index=CATEGORY_NAMES.index(selected_category), key="marketplace_category_filter",
        )
    with c2:
        city_filter = st.selectbox("Technician city", ["All cities"] + cities, key="marketplace_city_filter")

    filtered = [tech for tech in technicians if _category_matches(tech.get("categories"), category_filter)]
    if city_filter != "All cities":
        filtered = [tech for tech in filtered if tech.get("city") == city_filter]

    st.caption(f"{len(filtered)} verified SmartFix technician(s) match your filters.")
    if not filtered:
        st.warning("No verified SmartFix technicians currently match this category and city. You can change the filters or check back later.")
        return

    for tech in filtered:
        with st.container(border=True):
            details, action = st.columns([3, 1])
            with details:
                st.markdown(f"**{html.escape(str(tech['full_name']))}**  ·  <span style='color:#12877f'>✓ SmartFix verified</span>", unsafe_allow_html=True)
                st.write(f"**Expertise:** {tech.get('categories') or 'Not specified'}")
                st.write(f"**Location:** {tech.get('city') or 'Not specified'} — {tech.get('service_area') or 'Area not specified'}")
                st.write(f"**Experience:** {tech.get('experience_years', 0)} year(s)")
                st.caption(tech.get("bio") or "SmartFix registered service provider")
            with action:
                st.metric("Visit fee", f"PKR {float(tech.get('visit_fee') or 0):,.0f}")
                if st.button("Select technician", key=f"select_smartfix_tech_{tech['id']}", type="primary", use_container_width=True):
                    st.session_state["selected_smartfix_technician"] = tech["id"]
                    st.session_state["selected_smartfix_technician_name"] = tech["full_name"]
                    st.rerun()

    selected_id = st.session_state.get("selected_smartfix_technician")
    selected_tech = next((tech for tech in filtered if tech["id"] == selected_id), None)
    if selected_tech:
        st.divider()
        st.markdown("### Your selected technician")
        st.success(f"You selected {selected_tech['full_name']}.")
        st.write(f"**Phone:** {selected_tech.get('phone') or 'Not provided'}")
        st.write(f"**Service area:** {selected_tech.get('service_area') or 'Not specified'}")
        st.caption("Contact details are shown from the technician's SmartFix profile. Confirm the final quotation and appointment directly before any repair work begins. Appointment booking will be connected in the next development step.")


def _render_appointments(user):
    st.subheader("📅 Your appointments")
    records = _get_appointments(user["id"])
    if not records:
        st.info("You do not have any appointments yet. Appointment booking will become available when the booking workflow is connected.")
        return
    for appointment in records:
        with st.container(border=True):
            st.markdown(f"**Appointment #{appointment['id']} · {appointment['category']}**")
            st.write(f"Technician: {appointment['technician_name']}")
            st.write(f"Scheduled: {appointment['scheduled_at']}")
            st.caption(f"Status: {(appointment.get('status') or 'requested').replace('_', ' ').title()}")
            st.write(appointment["issue_description"])


def _render_profile(user):
    st.subheader("👤 Your SmartFix profile")
    st.write(f"**Full name:** {user['full_name']}")
    st.write(f"**Email:** {user['email']}")
    st.caption("Your account details are currently read-only. Profile editing can be added in a later update.")


# -----------------------------------------------------------------------------
# Main dashboard
# -----------------------------------------------------------------------------

def render_dashboard(user):
    require_role(user, "customer")
    _ensure_customer_tables()

    # Widget state must be assigned before st.radio is created in this run.
    pending_section = st.session_state.pop("pending_customer_navigation", None)
    if pending_section:
        st.session_state["customer_navigation"] = pending_section
        st.session_state["customer_section"] = pending_section

    first_name = user.get("full_name", "Customer").split()[0]

    st.markdown(
        f"""<div class="dashboard-welcome">
        <div class="welcome-eyebrow">SMARTFIX CUSTOMER WORKSPACE</div>
        <h1>Hello, {html.escape(first_name)} 👋</h1>
        <p>What needs fixing today? Find help, understand your repair and stay in control.</p>
        </div>""",
        unsafe_allow_html=True,
    )

    section_names = [
        "Overview",
        "AI Repair Assistant",
        "Repair History",
        "Warranty",
        "Technicians",
        "Appointments",
        "Profile",
    ]
    default_section = st.session_state.get("customer_section", "Overview")
    if default_section not in section_names:
        default_section = "Overview"

    selected_section = st.radio(
        "Customer navigation",
        section_names,
        index=section_names.index(default_section),
        horizontal=True,
        label_visibility="collapsed",
        key="customer_navigation",
    )
    st.session_state["customer_section"] = selected_section
    st.divider()

    if selected_section == "Overview":
        _render_overview(user)
    elif selected_section == "AI Repair Assistant":
        _render_ai_assistant(user)
    elif selected_section == "Repair History":
        _render_repair_history(user)
    elif selected_section == "Warranty":
        _render_warranty(user)
    elif selected_section == "Technicians":
        _render_technicians(user)
    elif selected_section == "Appointments":
        _render_appointments(user)
    elif selected_section == "Profile":
        _render_profile(user)
