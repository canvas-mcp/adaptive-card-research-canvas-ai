"""
Canvas Adaptive Cards Chat
==========================
Phase 1 — LLM uses Canvas MCP tools to collect student data
Phase 2 — Python calls AC MCP: generate_card (LLM, intent=list) → validate → optimize
UI shows progress between phases via st.progress().
"""

import base64, csv, json, os, re, asyncio, shutil, uuid, queue, threading, time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=True)

import streamlit as st
from openai import OpenAI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# ── Setup ─────────────────────────────────────────────────────────────────────
NPX_PATH = shutil.which("npx") or "/opt/homebrew/bin/npx" or "/usr/local/bin/npx"
_NODE_BIN = str(Path(NPX_PATH).parent) if NPX_PATH else ""
_SUBPROCESS_ENV = {
    **{k: v for k, v in os.environ.items() if isinstance(v, str)},
    "PATH": os.environ.get("PATH", "") + f":{_NODE_BIN}:/opt/homebrew/bin:/usr/local/bin",
}
_in_docker = Path("/.dockerenv").exists()
FEEDBACK_CSV = Path(__file__).parent / "feedback_log.csv"
_default_ollama = "http://host.docker.internal:11434/v1" if _in_docker else "http://100.67.21.126:8080/api/chat"
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", _default_ollama)
DEFAULT_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:31b")

# ── Page ──────────────────────────────────────────────────────────────────────
st.set_page_config(page_title="Canvas Assistant", layout="wide", initial_sidebar_state="expanded")

# ── Sidebar ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("## Configuration")
    canvas_token = st.text_input(
        "Canvas API Token", value=os.getenv("CANVAS_API_TOKEN", ""), type="password",
        help="Canvas > Account > Settings > New Access Token",
    )
    canvas_domain = st.text_input(
        "Canvas Domain", value=os.getenv("CANVAS_DOMAIN", "").split("#")[0].strip(),
        help="e.g. fhict.instructure.com",
    )
    st.markdown("---")
    st.markdown("### Model")
    ollama_model = st.text_input("Ollama model", value=DEFAULT_MODEL)
    ollama_url   = st.text_input("Ollama base URL", value=OLLAMA_BASE_URL)
    st.markdown("---")
    show_raw_card = st.toggle("Show raw card JSON", value=True)
    show_thinking = st.toggle("Show model thinking", value=True)
    st.markdown("---")
    st.markdown("### Examples")
    for ex in [
        "What are my current grades?",
        "Do I have upcoming assignments this week?",
        "Show me the latest announcements",
        "What courses am I enrolled in?",
        "What modules do I need to complete?",
    ]:
        if st.button(ex, use_container_width=True):
            st.session_state["prefill"] = ex
    st.markdown("---")
    st.markdown("### Feedback")
    if FEEDBACK_CSV.exists():
        with open(FEEDBACK_CSV, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        pos = sum(1 for r in rows if r.get("rating") == "positive")
        st.metric("Total", len(rows))
        c1, c2 = st.columns(2)
        c1.metric("Positive", pos)
        c2.metric("Negative", len(rows) - pos)
        with open(FEEDBACK_CSV, "rb") as f:
            st.download_button("Download CSV", f, file_name="feedback_log.csv",
                               mime="text/csv", use_container_width=True)
    else:
        st.caption("No feedback yet.")

# ── Helpers ───────────────────────────────────────────────────────────────────

def log_feedback(message_id, user_question, rating, explanation, card_json):
    headers = ["timestamp", "message_id", "user_question", "rating", "explanation", "card_json"]
    exists = FEEDBACK_CSV.exists()
    with open(FEEDBACK_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=headers)
        if not exists:
            w.writeheader()
        w.writerow({
            "timestamp": datetime.now().isoformat(),
            "message_id": message_id, "user_question": user_question,
            "rating": rating, "explanation": explanation,
            "card_json": json.dumps(card_json) if card_json else "",
        })


def render_adaptive_card(card_json, height=600):
    if not card_json.get("body") and not card_json.get("actions"):
        st.warning("The generated card has no body content.")
        return
    card_str = json.dumps(card_json)
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"/>
<script src="https://unpkg.com/adaptivecards/dist/adaptivecards.min.js"></script>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: #fff; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; padding: 12px; }}
  #c {{ max-width: 100%; }}
</style></head><body><div id="c"></div>
<script>
try {{
  var ac = new AdaptiveCards.AdaptiveCard();
  ac.parse({card_str});
  var rendered = ac.render();
  if (rendered) document.getElementById("c").appendChild(rendered);
  else document.getElementById("c").innerHTML = '<p style="color:#666;padding:12px">No content.</p>';
}} catch(e) {{
  document.getElementById("c").innerHTML =
    '<p style="color:#c00;padding:12px;font-family:monospace">Render error: ' + e.message + '</p>';
}}
</script></body></html>"""
    encoded = base64.b64encode(html.encode()).decode()
    st.iframe(src=f"data:text/html;charset=utf-8;base64,{encoded}", height=height)


def parse_card_json(text):
    """Extract first valid AdaptiveCard JSON from text."""
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL):
        try:
            d = json.loads(m.group(1))
            if d.get("type") == "AdaptiveCard":
                return d
        except json.JSONDecodeError:
            pass
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        try:
            d = json.loads(text[first:last + 1])
            if d.get("type") == "AdaptiveCard":
                return d
        except json.JSONDecodeError:
            pass
    return None


def mcp_tool_to_openai(tool):
    schema = dict(tool.inputSchema or {"type": "object", "properties": {}})
    schema.pop("$schema", None)
    schema.pop("additionalProperties", None)
    return {"type": "function", "function": {
        "name": tool.name,
        "description": (tool.description or "")[:512],
        "parameters": schema,
    }}


def show_feedback_widget(message_id, user_question, card_json):
    fb_key = f"feedback_{message_id}"
    submitted_key = f"submitted_{message_id}"
    if st.session_state.get(submitted_key):
        stored = st.session_state[fb_key]
        label = "Positive" if stored["rating"] == "positive" else "Negative"
        st.caption(f"Feedback: {label} — thank you")
        return
    st.caption("Was this card helpful?")
    c_yes, c_no, _ = st.columns([1, 1, 6])
    if c_yes.button("Yes", key=f"yes_{message_id}", use_container_width=True):
        st.session_state[fb_key] = {"rating": "positive", "explanation": ""}
        st.rerun()
    if c_no.button("No", key=f"no_{message_id}", use_container_width=True):
        st.session_state[fb_key] = {"rating": "negative", "explanation": ""}
        st.rerun()
    if fb_key in st.session_state:
        explanation = st.text_area("Optional — why?", key=f"explain_{message_id}", height=70)
        if st.button("Submit", key=f"submit_{message_id}"):
            st.session_state[fb_key]["explanation"] = explanation
            log_feedback(message_id, user_question,
                         st.session_state[fb_key]["rating"], explanation, card_json)
            st.session_state[submitted_key] = True
            st.rerun()


# ── Pipeline ──────────────────────────────────────────────────────────────────

# Internal Canvas API fields that are never useful to a student.
# Using a denylist (not a whitelist) so any non-listed field is always preserved.
_CANVAS_INTERNAL_FIELDS = {
    # Technical identifiers
    "uuid", "sis_course_id", "sis_section_id", "sis_user_id", "sis_import_id",
    "integration_id", "lti_context_id", "lti_1p3_opt_out",
    # Internal account/term references
    "account_id", "root_account_id", "enrollment_term_id",
    # Storage / quota (not useful to students)
    "storage_quota_mb", "storage_quota_used_mb",
    # Visibility & syllabus settings
    "is_public", "is_public_to_auth_users", "public_syllabus",
    "public_syllabus_to_auth", "public_description",
    "overridden_course_visibility",
    # Grading internals
    "apply_assignment_group_weights", "grading_standard_id",
    "hide_final_grades", "grading_periods",
    # Course configuration flags (not student-facing)
    "default_view", "restrict_enrollments_to_course_dates",
    "blueprint", "blueprint_restrictions",
    "blueprint_restrictions_apply_to_locked_types",
    "template", "course_format", "homeroom_course",
    # Calendar ICS object
    "calendar",
    # Locale / cosmetics
    "locale", "course_color", "friendly_name",
    # Passback / LIS
    "passback_status", "lis_course_offering_sourcedid",
    # Misc
    "created_at_tz", "updated_at",
}


def _strip_canvas_internals(obj):
    """Recursively remove internal Canvas API fields from dicts."""
    if isinstance(obj, dict):
        return {
            k: _strip_canvas_internals(v)
            for k, v in obj.items()
            if k not in _CANVAS_INTERNAL_FIELDS
        }
    if isinstance(obj, list):
        return [_strip_canvas_internals(x) for x in obj]
    return obj


def _unwrap_canvas_response(parsed: object) -> list:
    """Unwrap Canvas MCP response into a flat list of items.
    Returns empty list for error responses so they never pollute canvas_data."""
    if isinstance(parsed, dict):
        # Error responses — never treat as data items.
        # Canvas MCP wraps errors as {"status":"error","code":"canvas_api_error",...}
        # so check both the legacy "error" key and the MCP structured error shape.
        if "error" in parsed or "errors" in parsed or parsed.get("status") == "error":
            return []
        for key in ("items", "courses", "assignments", "announcements",
                    "modules", "submissions", "grades", "discussions",
                    "pages", "quizzes", "files"):
            if key in parsed and isinstance(parsed[key], list):
                return parsed[key]
        return [parsed]
    if isinstance(parsed, list):
        # Filter out any individual error objects in the list
        return [x for x in parsed if not (isinstance(x, dict) and ("error" in x or "errors" in x))]
    return []



def _result_for_llm(items: list, fn_name: str) -> str:
    """
    Return the full tool result JSON to the LLM, capped at 8000 chars so it
    fits safely in the model's context window without losing items or fields.
    The LLM needs the real data to decide whether to fetch more or stop.
    """
    if not items:
        return f"0 items from {fn_name}: []"
    result = json.dumps(items)
    header = f"{len(items)} item(s) from {fn_name}:\n"
    cap = 8000 - len(header)
    if len(result) > cap:
        result = result[:cap] + "\n... (truncated, full data stored separately)"
    return header + result


async def run_pipeline(user_message, canvas_api_token, canvas_domain_val, model, base_url,
                       status_q: "queue.Queue | None" = None):
    """
    Single pipeline — Canvas MCP + AC MCP started once.
    status_q receives plain-text status strings as work progresses (for live UI updates).
    """
    def emit(msg: str):
        if status_q is not None:
            status_q.put(msg)
    NODE_PATH = shutil.which("node", path=_SUBPROCESS_ENV["PATH"]) or "node"

    # URL normalisation
    _openai_url = base_url.rstrip("/")
    for _s in ("/api/chat", "/v1"):
        if _openai_url.endswith(_s):
            _openai_url = _openai_url[: -len(_s)]
            break
    _openai_url += "/v1"

    _ac_ollama = base_url.rstrip("/")
    for _s in ("/api/chat", "/v1"):
        if _ac_ollama.endswith(_s):
            _ac_ollama = _ac_ollama[: -len(_s)]
            break
    if not _in_docker:
        _ac_ollama = _ac_ollama.replace("host.docker.internal", "localhost")

    canvas_server = StdioServerParameters(
        command=NODE_PATH, args=["canvas-mcp-server/build/index.js"],
        env={**_SUBPROCESS_ENV,
             "CANVAS_API_TOKEN": canvas_api_token,
             "CANVAS_DOMAIN": canvas_domain_val},
    )
    ac_env = {**_SUBPROCESS_ENV}
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"):
        if k in os.environ:
            ac_env[k] = os.environ[k]
    if _ac_ollama:
        ac_env["OLLAMA_BASE_URL"] = _ac_ollama
    if "OLLAMA_MODEL" in os.environ:
        ac_env["OLLAMA_MODEL"] = os.environ["OLLAMA_MODEL"]
    ac_server = StdioServerParameters(
        command=NODE_PATH,
        args=[str(Path(__file__).parent / "adaptive-cards-mcp/packages/core/dist/server.js")],
        env=ac_env,
    )

    llm = OpenAI(base_url=_openai_url, api_key="ollama")
    thinking: list[str] = []
    canvas_data: list = []          # flat list for total-count tracking
    canvas_data_by_tool: dict = {}  # grouped by tool name for card generation

    emit("__phase__:Connecting to MCP servers")
    emit("Starting Canvas MCP and Adaptive Cards MCP...")
    async with stdio_client(canvas_server) as (cr, cw):
        async with ClientSession(cr, cw) as canvas_session:
            await canvas_session.initialize()
            async with stdio_client(ac_server) as (ar, aw):
                async with ClientSession(ar, aw) as ac_session:
                    await ac_session.initialize()
                    emit("__phase__:Fetching Canvas data")
                    emit(f"Asking {model} which Canvas tools to call...")

                    # ── Phase 1: LLM fetches Canvas data ─────────────────────
                    canvas_tools = await canvas_session.list_tools()
                    canvas_names = {t.name for t in canvas_tools.tools}
                    llm_tools = [mcp_tool_to_openai(t) for t in canvas_tools.tools]

                    messages = [
                        {"role": "system", "content": (
                            "You are a Canvas LMS data fetcher. Your only job is to call Canvas tools "
                            "and collect ALL data needed to answer the student's question. Never respond with prose.\n\n"
                            "PAGINATION RULES (critical):\n"
                            "- Always include per_page: 100 in every tool call that accepts it, to maximise records per request.\n"
                            "- After each call, check the `has_more` field in the response. If true, call the same tool again with page: 2, page: 3, etc. until has_more is false or the response returns 0 items.\n"
                            "- Never stop after the first page if has_more is true.\n\n"
                            "DATA COLLECTION RULES:\n"
                            "- If the question is about a specific course name or code, first call canvas_list_courses to find its numeric ID, then use that ID for subsequent calls.\n"
                            "- For announcements: call canvas_list_announcements for each relevant course ID.\n"
                            "- For grades/assignments: call the relevant tool per course as needed.\n"
                            "- Collect data from as many sources as needed to fully answer the question.\n\n"
                            f"Canvas domain: {canvas_domain_val}"
                        )},
                        {"role": "user", "content": user_message},
                    ]

                    for _turn in range(12):
                        response = llm.chat.completions.create(
                            model=model, messages=messages, tools=llm_tools,
                            tool_choice="auto", temperature=0.1,
                        )
                        msg    = response.choices[0].message
                        finish = response.choices[0].finish_reason
                        if finish != "tool_calls" or not msg.tool_calls:
                            break
                        messages.append(msg)

                        for tc in msg.tool_calls:
                            fn_name = tc.function.name
                            try:
                                fn_args = json.loads(tc.function.arguments or "{}")
                            except json.JSONDecodeError:
                                fn_args = {}

                            # Show exact API call name + args in the UI
                            args_short = json.dumps(fn_args)[:80] if fn_args else "{}"
                            emit(f"__tool__:{fn_name}|{args_short}")
                            thinking.append(f"**{fn_name}** `{json.dumps(fn_args)[:200]}`")
                            llm_result = "Tool not available."

                            if fn_name in canvas_names:
                                try:
                                    res = await canvas_session.call_tool(fn_name, fn_args)
                                    raw_text = res.content[0].text if res.content else "{}"
                                    try:
                                        parsed = json.loads(raw_text)
                                        # Check for Canvas API error response before unwrapping
                                        if isinstance(parsed, dict) and (
                                            "error" in parsed or "errors" in parsed
                                            or parsed.get("status") == "error"
                                        ):
                                            err_msg = (parsed.get("error") or parsed.get("message")
                                                       or str(parsed.get("errors", "")))
                                            llm_result = f"Canvas API error from {fn_name}: {err_msg}"
                                            thinking.append(f"  -> Canvas error (skipped): {err_msg[:200]}")
                                        else:
                                            items = _unwrap_canvas_response(parsed)
                                            canvas_data.extend(items)
                                            if fn_name not in canvas_data_by_tool:
                                                canvas_data_by_tool[fn_name] = []
                                            canvas_data_by_tool[fn_name].extend(items)
                                            llm_result = _result_for_llm(items, fn_name)
                                            emit(f"__result__:{len(items)} record(s) returned  —  {len(canvas_data)} total so far")
                                            thinking.append(f"  -> {len(items)} items (total: {len(canvas_data)})")
                                    except json.JSONDecodeError:
                                        llm_result = raw_text[:300]
                                        thinking.append(f"  -> raw: {raw_text[:200]}")
                                except Exception as exc:
                                    llm_result = f"Error: {exc}"
                                    thinking.append(f"  -> error: {exc}")

                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": llm_result})

                    thinking.append(f"**Canvas data: {len(canvas_data)} items collected**")

                    emit(f"__phase__:Generating Adaptive Card")

                    # ── Phase 2: raw data → generate_card ────────────────────
                    # Rename tool keys to clean semantic names so the AC MCP LLM
                    # understands what each group of data represents.
                    _KEY_MAP = {
                        "canvas_list_courses":          "courses",
                        "canvas_get_course":            "course_detail",
                        "canvas_list_announcements":    "announcements",
                        "canvas_list_assignments":      "assignments",
                        "canvas_get_upcoming_assignments": "upcoming_assignments",
                        "canvas_get_submission":        "submission",
                        "canvas_list_modules":          "modules",
                        "canvas_get_grades":            "grades",
                        "canvas_get_user_profile":      "user_profile",
                        "canvas_get_dashboard_cards":   "dashboard_cards",
                        "canvas_list_discussions":      "discussions",
                    }
                    card_data = {
                        _KEY_MAP.get(tool, tool): _strip_canvas_internals(items)
                        for tool, items in canvas_data_by_tool.items()
                        if items  # skip empty groups
                    }
                    total_items = len(canvas_data)

                    # When Canvas returned nothing, generate an informative "no data" card
                    # instead of letting the AC MCP receive empty data and produce a blank card.
                    if not card_data:
                        emit("__result__:Canvas returned no data — generating answer card")
                        card_data = {"result": [{"question": user_message, "answer": "no_results"}]}
                        card_content = (
                            f"The student asked: \"{user_message}\"\n\n"
                            "Canvas was checked and returned zero results, which means the answer to the question is simply 'no' or 'none'.\n\n"
                            "Generate a card that DIRECTLY ANSWERS the student's question in plain language. "
                            "Examples of good answers:\n"
                            "- 'No, you don't have any upcoming assignments this week.'\n"
                            "- 'There are no recent announcements in your courses.'\n"
                            "- 'You have no pending submissions right now.'\n\n"
                            "Be direct, friendly, and specific to the question asked. "
                            "Do NOT say 'no data found' or 'Canvas returned no results' — just answer the question naturally.\n\n"
                            "LAYOUT RULES (mandatory): NEVER use the Table element. Use a simple Container with TextBlock elements."
                        )
                        thinking.append("**No Canvas data** — generating direct answer card")

                    else:
                        # Reorder card_data so primary sections appear FIRST in the JSON.
                        # The AC MCP slices at a char limit — primary data must survive truncation.
                        q_lower = user_message.lower()
                        _RELEVANCE = {
                            "announcements":        ["announcement", "news", "update", "notice"],
                            "assignments":          ["assignment", "task", "homework", "work"],
                            "upcoming_assignments": ["upcoming", "due", "deadline", "soon"],
                            "grades":               ["grade", "score", "mark", "result", "gpa"],
                            "submission":           ["submission", "submit", "submitted", "hand in", "file", "attachment", "upload"],
                            "courses":              ["course", "class", "enrol", "enroll"],
                            "modules":              ["module", "section", "unit", "week"],
                            "discussions":          ["discussion", "forum", "thread", "post"],
                            "user_profile":         ["profile", "account", "me", "my info"],
                            "dashboard_cards":      ["dashboard", "overview", "summary"],
                        }
                        data_keys = list(card_data.keys())
                        primary = [k for k in data_keys if any(kw in q_lower for kw in _RELEVANCE.get(k, [k]))]
                        if not primary:
                            primary = data_keys

                        # Only pass primary data to the card generator — secondary data was
                        # fetched for context but must never appear in the card unsolicited.
                        card_data = {k: card_data[k] for k in primary}

                        primary_detail = ", ".join(
                            f"'{k}' ({len(card_data[k])} items)" for k in primary
                        )
                        card_content = (
                            f"{user_message}\n\n"
                            f"Show ONLY this data: {primary_detail}. "
                            f"Show ALL items from every section listed above — nothing else.\n"
                            f"Do NOT add sections, headings, or data not listed above.\n\n"
                            f"LAYOUT RULES (mandatory):\n"
                            f"- NEVER use the Table element. It produces unusable squished columns.\n"
                            f"- For a list of items: use a separate Container per item, each with a ColumnSet or FactSet inside.\n"
                            f"- For key-value data: use FactSet.\n"
                            f"- For metrics/stats: use ColumnSet with TextBlock values.\n"
                            f"- Choose the layout that makes the data most readable, NOT the most compact.\n"
                            f"- For every html_url field in the data: add an ActionSet with Action.OpenUrl (label: 'Open in Canvas', 'View Assignment', 'Submit', etc. — pick the most specific label). NEVER show a URL as plain text."
                        )

                    sections_summary = {k: len(v) for k, v in card_data.items()}
                    emit(f"Generating card with {model} — {total_items} record(s) in sections: {sections_summary}...")
                    thinking.append(f"**Card generation (Ollama)** — sections: {sections_summary}")

                    # AC MCP generate_card without Anthropic/OpenAI key is fully deterministic:
                    # it always picks Table for list-like data and ignores any layout instructions.
                    # We generate through Ollama so the layout rules in card_content are obeyed,
                    # then use AC MCP only for validate + optimize (which are always deterministic).
                    data_json = json.dumps(card_data, separators=(",", ":"), ensure_ascii=False)
                    card_prompt = (
                        "You are an Adaptive Cards 1.5 JSON expert.\n"
                        "Output ONLY the raw JSON object — no markdown fences, no explanation.\n\n"
                        f"TASK:\n{card_content}\n\n"
                        f"DATA:\n{data_json}\n\n"
                        "Output the AdaptiveCard JSON now (start with { end with })."
                    )

                    try:
                        cr = llm.chat.completions.create(
                            model=model,
                            messages=[{"role": "user", "content": card_prompt}],
                            temperature=0.1,
                        )
                        raw = cr.choices[0].message.content or ""
                        card = parse_card_json(raw)
                        if card is None:
                            raise ValueError(
                                f"Ollama returned no valid AdaptiveCard JSON.\n"
                                f"Raw ({len(raw)} chars):\n{raw[:600]}"
                            )
                        thinking.append(f"  -> card generated ({len(card.get('body', []))} body elements)")
                        emit(f"__result__:Card generated ({len(card.get('body', []))} body elements)")
                    except Exception as exc:
                        card_error = str(exc)
                        thinking.append(f"**Card generation FAILED**:\n```\n{card_error}\n```")
                        emit("__done__")
                        return None, len(canvas_data), thinking, f"Card generation failed:\n\n{card_error}"


                    # Phase 2c: validate
                    emit(f"__phase__:Validating & optimizing")
                    emit("Validating card schema...")
                    try:
                        v_res = await ac_session.call_tool("validate_card", {"card": card})
                        v_raw = v_res.content[0].text if v_res.content else "{}"
                        v = json.loads(v_raw)
                        errs  = sum(1 for e in v.get("errors", []) if e.get("severity") == "error")
                        warns = sum(1 for e in v.get("errors", []) if e.get("severity") == "warning")
                        stats = v.get("stats", {})
                        acc   = v.get("accessibility", {}).get("score", "?")
                        thinking.append(
                            f"**Validation**: valid={v.get('valid')} errors={errs} warnings={warns} | "
                            f"Accessibility: {acc}/100 | Elements: {stats.get('elementCount','?')} | "
                            f"Nesting: {stats.get('nestingDepth','?')}"
                        )
                        emit(f"__result__:valid={v.get('valid')}  errors={errs}  warnings={warns}  accessibility={acc}/100")
                    except Exception as exc:
                        thinking.append(f"validate_card error (non-fatal): {exc}")

                    # Phase 2d: optimize
                    emit("Optimizing card for accessibility and readability...")
                    try:
                        o_res = await ac_session.call_tool("optimize_card", {
                            "card": card,
                            "goals": ["accessibility", "readability", "modern"],
                        })
                        o_raw = o_res.content[0].text if o_res.content else ""
                        opt = parse_card_json(o_raw)
                        if opt and opt.get("body"):
                            card = opt
                            thinking.append("optimize_card: applied (adds wrap/altText/separators, no data removed)")
                            emit("__result__:Optimization applied")
                        else:
                            thinking.append("optimize_card: no changes (card unchanged)")
                    except Exception as exc:
                        thinking.append(f"optimize_card error (non-fatal): {exc}")

                    emit("__done__")
                    return card, len(canvas_data), thinking, None


# ── Session ───────────────────────────────────────────────────────────────────
if "messages" not in st.session_state:
    st.session_state.messages = []

# ── Header ────────────────────────────────────────────────────────────────────
st.markdown("# Canvas Assistant")
st.markdown("Ask about your grades, assignments, announcements, or courses.")
st.markdown("---")

# ── History ───────────────────────────────────────────────────────────────────
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        if msg["content"]:
            st.markdown(msg["content"])
        if msg.get("thinking") and show_thinking:
            with st.expander("Model thinking"):
                st.markdown("\n\n".join(msg["thinking"]))
        if msg.get("card"):
            n_items = msg.get("n_items", 1)
            if n_items > 0:
                st.caption(f"Card generated via AC MCP — {n_items} Canvas records")
            bl = len(msg["card"].get("body", []))
            render_adaptive_card(msg["card"], height=max(min(80 + bl * 160, 2400), 350))
            if show_raw_card:
                with st.expander("Raw card JSON"):
                    st.json(msg["card"])
            show_feedback_widget(msg["id"], msg.get("question", ""), msg["card"])

# ── Input ─────────────────────────────────────────────────────────────────────
prefill = st.session_state.pop("prefill", None)
prompt  = st.chat_input("Ask about your grades, assignments, announcements…") or prefill

if prompt:
    missing = [n for n, v in [("Canvas API Token", canvas_token), ("Canvas Domain", canvas_domain)] if not v]
    if missing:
        st.error(f"Please fill in the sidebar: {', '.join(missing)}")
        st.stop()

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        status_placeholder = st.empty()
        result_box: list = []   # [card_json, n_items, thinking] or [Exception]
        status_q: queue.Queue = queue.Queue()

        def _run():
            try:
                result = asyncio.run(
                    run_pipeline(prompt, canvas_token, canvas_domain,
                                 ollama_model, ollama_url, status_q)
                )
                result_box.append(result)
            except Exception as exc:
                result_box.append(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()

        # Poll the queue and render a structured live status block
        current_phase = "Starting..."
        tool_calls: list[str] = []   # ["fn_name | args → N records", ...]
        detail_lines: list[str] = [] # plain info lines within current phase

        with st.status("**Starting...**", expanded=True) as status_container:
            status_placeholder = st.empty()

            def _render_status():
                status_container.update(label=f"**{current_phase}**")
                parts = []
                if tool_calls:
                    parts.append(f"*(Made {len(tool_calls)} Canvas API calls...)*")
                    for tc_line in tool_calls[-3:]:
                        parts.append(f"- {tc_line}")
                    parts.append("")
                if detail_lines:
                    for dl in detail_lines[-2:]:
                        parts.append(f"*{dl}*")
                status_placeholder.markdown("\n".join(parts))

            while thread.is_alive() or not status_q.empty():
                try:
                    msg = status_q.get(timeout=0.1)
                    if msg == "__done__":
                        break
                    if msg.startswith("__phase__:"):
                        current_phase = msg[len("__phase__:"):]
                    elif msg.startswith("__tool__:"):
                        payload = msg[len("__tool__:"):]
                        fn, _, args = payload.partition("|")
                        tool_calls.append(f"`{fn.strip()}` — args: `{args.strip()}`")
                    elif msg.startswith("__result__:"):
                        result_text = msg[len("__result__:"):]
                        if tool_calls and current_phase == "Fetching Canvas data":
                            tool_calls[-1] += f"  →  {result_text}"
                        else:
                            detail_lines.append(result_text)
                    else:
                        detail_lines.append(msg)
                    _render_status()
                except queue.Empty:
                    pass
            thread.join()
            status_container.update(label="**Task Completed**", state="complete", expanded=False)

        if not result_box:
            st.error("Pipeline returned no result.")
            st.stop()
        if isinstance(result_box[0], Exception):
            exc = result_box[0]
            st.error(f"Error: {exc}")
            import io, traceback as tb
            buf = io.StringIO()
            tb.print_exception(type(exc), exc, exc.__traceback__, file=buf)
            st.session_state.messages.append({"role": "assistant", "content": f"Error: {exc}"})
            st.rerun()

        card_json, n_items, thinking, pipeline_error = result_box[0]

        if card_json and card_json.get("body"):
            mid = str(uuid.uuid4())
            st.session_state.messages.append({
                "role": "assistant", "content": "", "card": card_json,
                "id": mid, "question": prompt, "thinking": thinking, "n_items": n_items
            })
            st.rerun()
        else:
            st.session_state.messages.append({
                "role": "assistant",
                "content": f"Card generation failed:\n\n```\n{pipeline_error}\n```",
                "thinking": thinking,
            })
            st.rerun()
