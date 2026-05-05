"""
Quick smoke-test: verify Ollama responds and generates a non-Table Adaptive Card.
Run: python test_pipeline.py
"""
import json, os, sys
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env", override=False)  # CLI env vars take precedence

from openai import OpenAI

base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
for s in ("/api/chat", "/v1"):
    if base_url.endswith(s):
        base_url = base_url[: -len(s)]
        break
base_url += "/v1"

model = os.getenv("OLLAMA_MODEL", "gemma4:31b")
print(f"Model : {model}")
print(f"URL   : {base_url}")

llm = OpenAI(base_url=base_url, api_key="ollama")

# Sample Canvas data — announcements
sample_data = {
    "announcements": [
        {"id": 1, "title": "Sprint 5 feedback", "author": "Patrick IJntema",
         "posted_at": "2026-03-24", "message": "Good progress but prototype needed.",
         "html_url": "https://fhict.instructure.com/courses/15811/discussion_topics/1"},
        {"id": 2, "title": "Week 8 reminder", "author": "Tutor Bot",
         "posted_at": "2026-03-20", "message": "Submit competence doc by Friday.",
         "html_url": "https://fhict.instructure.com/courses/15811/discussion_topics/2"},
    ]
}

card_content = (
    "Show me the latest announcements\n\n"
    "PRIMARY data to feature in the card: 'announcements' (2 items). "
    "Show ALL their items.\n"
    "LAYOUT RULES (mandatory):\n"
    "- NEVER use the Table element. It produces unusable squished columns.\n"
    "- For a list of items: use a separate Container per item, each with a ColumnSet or FactSet inside.\n"
    "- For key-value data: use FactSet.\n"
    "- Choose the layout that makes the data most readable, NOT the most compact.\n"
    "- For every html_url field in the data: add an ActionSet with Action.OpenUrl (label: 'Open in Canvas'). NEVER show a URL as plain text."
)

card_prompt = (
    "You are an Adaptive Cards 1.5 JSON expert.\n"
    "Output ONLY the raw JSON object — no markdown fences, no explanation.\n\n"
    f"TASK:\n{card_content}\n\n"
    f"DATA:\n{json.dumps(sample_data, separators=(',', ':'))}\n\n"
    "Output the AdaptiveCard JSON now (start with { end with })."
)

print("\n--- Calling Ollama (this may take a while)... ---")
try:
    resp = llm.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": card_prompt}],
        temperature=0.1,
        timeout=120,
    )
    raw = resp.choices[0].message.content or ""
    print(f"Raw output ({len(raw)} chars):\n{raw[:400]}\n...")

    # Parse
    first, last = raw.find("{"), raw.rfind("}")
    card = json.loads(raw[first:last+1]) if first != -1 and last > first else None

    if card is None or card.get("type") != "AdaptiveCard":
        print("FAIL — no valid AdaptiveCard JSON in response")
        sys.exit(1)

    body_types = [el.get("type") for el in card.get("body", [])]
    print(f"Body elements: {body_types}")

    if "Table" in body_types:
        print("FAIL — card still uses Table element")
        sys.exit(1)

    # Check for Action.OpenUrl (links to Canvas)
    card_str = json.dumps(card)
    has_links = "Action.OpenUrl" in card_str
    print(f"Has Action.OpenUrl links: {has_links}")
    if not has_links:
        print("WARN — no Action.OpenUrl found (html_url fields may be missing from card)")

    print("PASS — AdaptiveCard with no Table element")
    print(f"Version: {card.get('version')}  Body length: {len(card.get('body', []))}")
    print("\nFull card JSON:")
    print(json.dumps(card, indent=2))

except Exception as e:
    print(f"ERROR: {e}")
    sys.exit(1)
