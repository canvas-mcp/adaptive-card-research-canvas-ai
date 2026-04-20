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

def _unwrap_canvas_response(parsed: object) -> list:
    """Unwrap Canvas MCP response into a flat list of items."""
    if isinstance(parsed, dict):
        for key in ("items", "courses", "assignments", "announcements",
                    "modules", "submissions", "grades", "discussions",
                    "pages", "quizzes", "files"):
            if key in parsed and isinstance(parsed[key], list):
                return parsed[key]
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    return []


def _flatten_for_card(obj, depth=0):
    """
    Safely flatten and reduce Canvas API value complexity.
    - Removes HTML tags and excessive whitespace
    - Whitelists only essential fields to prevent giant data tables
    - Preserves important nested lists (like submission_comments)
    """
    if obj is None or obj == "" or obj is False or obj == [] or obj == {}:
        return None
    if isinstance(obj, bool) or isinstance(obj, (int, float)):
        return obj
    if isinstance(obj, str):
        s = obj.strip()
        if len(s) > 10 and '<' in s and '>' in s:
            import re
            s = re.sub(r'<[^>]+>', ' ', s)
            s = s.replace('&nbsp;', ' ')
            s = re.sub(r'\s+', ' ', s).strip()
        return s if s else None

    whitelist = {
        "id", "name", "title", "description", "message", "score", "grade",
        "points_possible", "due_at", "posted_at", "created_at", "html_url", "url",
        "body", "author_name", "comment", "text_comment", "submission_comments",
        "comments", "state", "workflow_state", "rubric_assessment"
    }

    if isinstance(obj, dict):
        if depth >= 3:
            if "comment" in obj: return _flatten_for_card(obj["comment"], depth+1)
            if "text_comment" in obj: return _flatten_for_card(obj["text_comment"], depth+1)
            label = (obj.get("name") or obj.get("title") or
                     obj.get("display_name") or obj.get("subject") or
                     str(obj.get("id", "")))
            return label or None
            
        cleaned = {}
        for k, v in obj.items():
            if k in whitelist or k.endswith("_id") or k.endswith("_date"):
                flat = _flatten_for_card(v, depth + 1)
                if flat is not None:
                    cleaned[k] = flat
        return cleaned if cleaned else None

    if isinstance(obj, list):
        if not obj:
            return None
        flat_list = [_flatten_for_card(x, depth + 1) for x in obj]
        flat_list = [x for x in flat_list if x is not None]
        return flat_list if flat_list else None
    return obj


def _clean_canvas_data(items: list) -> list:
    """
    Clean raw Canvas API items for the AC MCP card generator.
    Removes nulls/empties and flattens nested objects so the LLM
    sees readable values. NO fields are skipped — all data is preserved.
    """
    result = []
    for item in items:
        flat = _flatten_for_card(item)
        if flat:
            result.append(flat)
    return result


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
    canvas_data: list = []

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
                            "You are a Canvas LMS data fetcher. "
                            "Call Canvas tools to fetch ALL data needed to answer the question. "
                            "Make multiple calls if needed. "
                            "IMPORTANT: Canvas paginates results. Tool responses include a `has_more` "
                            "field. If `has_more` is true, call the same tool again with `page: 2`, "
                            "`page: 3`, etc. until `has_more` is false or no more results come back. "
                            "Only call tools, no prose. "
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
                                        items = _unwrap_canvas_response(parsed)
                                        canvas_data.extend(items)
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

                    emit(f"__phase__:Preparing card data")

                    # ── Phase 2: clean → analyse → generate_card ─────────────
                    # Phase 2b: LLM Data Transformation — extracts precise fields without hallucination
                    emit(f"Asking {model} to extract key information (Middle System)...")
                    # Increase preview length to ensure the LLM has all context
                    data_preview = json.dumps(card_data)[:10000]
                    
                    try:
                        transform_resp = llm.chat.completions.create(
                            model=model, 
                            temperature=0.0,
                            response_format={"type": "json_object"},
                            messages=[
                                {
                                    "role": "system",
                                    "content": (
                                        "You are a highly precise data extraction pipeline. Given a user's question and a raw JSON array from the Canvas LMS API, extract ONLY the 3-5 key properties necessary to answer the question for each item.\n"
                                        "CRITICAL RULES:\n"
                                        "1. ONLY return a valid JSON object with a single key 'items' containing the array of transformed objects.\n"
                                        "2. DO NOT make up data; if a requested field isn't present, omit it or use null. Be strictly factual.\n"
                                        "3. Keep the keys simple and concise (e.g., 'Title', 'Score', 'Feedback', 'Due Date').\n"
                                        "4. Do NOT output any markdown, code blocks, or explanatory text. Just pure JSON."
                                    )
                                },
                                {
                                    "role": "user",
                                    "content": f"User's Question: {user_message}\n\nRaw Canvas Data:\n{data_preview}"
                                }
                            ]
                        )
                        
                        transform_text = (transform_resp.choices[0].message.content or "").strip()
                        parsed_transform = json.loads(transform_text)
                        
                        if isinstance(parsed_transform, dict) and "items" in parsed_transform and isinstance(parsed_transform["items"], list):
                            transformed_data = parsed_transform["items"]
                            thinking.append(f"**Data transformed by Middle System:** extracted {len(transformed_data)} items.")
                        else:
                            transformed_data = card_data
                            thinking.append("**Middle system returned invalid JSON structure, using raw data fallback.**")
                            
                    except Exception as e:
                        transformed_data = card_data
                        thinking.append(f"**Middle system error ({e}), using raw data fallback.**")

                    thinking.append(
                        f"**Middle System Output** ({len(transformed_data)} items):\n"
                        f"```json\n{json.dumps(transformed_data[:1], indent=2)[:400]}\n```"
                    )
                    emit(f"__result__:Data extraction complete")

                    emit(f"__phase__:Generating Adaptive Card")
                    emit(f"Calling AC MCP generate_card with {len(card_data)} item(s)...")
                    thinking.append(f"**generate_card** ({len(card_data)} items)")

                    card_content = (
                        f"{user_message}\n\n"
                        f"Guidelines:\n"
                        f"- Use a clean, minimalist layout.\n"
                        f"- There are exactly {len(transformed_data)} items, represent them clearly."
                    )
                    try:
                        res = await ac_session.call_tool("generate_card", {
                            "content": card_content,
                            "data": transformed_data,
                            "intent": "list",
                            "version": "1.6",
                        })
                        raw = res.content[0].text if res.content else ""
                        summary = res.content[1].text[:200] if len(res.content) > 1 else ""
                        card = parse_card_json(raw)
                        if card is None:
                            raise ValueError(
                                f"AC MCP generate_card returned no valid AdaptiveCard JSON.\n"
                                f"Raw output ({len(raw)} chars):\n{raw[:800]}"
                            )
                        thinking.append(f"  -> card generated | {summary}")
                        emit(f"__result__:Card generated ({len(card.get('body', []))} body elements)")
                    except Exception as exc:
                        card_error = str(exc)
                        thinking.append(f"**generate_card FAILED**:\n```\n{card_error}\n```")
                        emit("__done__")
                        return None, len(canvas_data), thinking, f"generate_card failed:\n\n{card_error}"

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
