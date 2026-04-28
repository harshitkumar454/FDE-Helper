import os
import json
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from rank_bm25 import BM25Okapi
from portkey_ai import Portkey
from dotenv import load_dotenv

load_dotenv()

KNOWLEDGE_BASE_PATH = os.path.join(os.path.dirname(__file__), "knowledge_base.json")
TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

# ── Globals populated at startup ──
kb: list[dict] = []
bm25_index: BM25Okapi | None = None
portkey_client: Portkey | None = None


def _load_knowledge_base() -> list[dict]:
    with open(KNOWLEDGE_BASE_PATH) as f:
        return json.load(f)


def _tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _build_index(entries: list[dict]) -> BM25Okapi:
    corpus = [
        _tokenize(f"{e['name']} {e['role']} {e['description']}")
        for e in entries
    ]
    return BM25Okapi(corpus)


def _retrieve_context(query: str, top_k: int = 2) -> str:
    scores = bm25_index.get_scores(_tokenize(query))
    ranked = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)

    parts = []
    for idx, score in ranked[:top_k]:
        if score <= 0:
            continue
        e = kb[idx]
        parts.append(f"Name: {e['name']}\nRole: {e['role']}\nInfo: {e['description']}")

    if not parts:
        for e in kb:
            parts.append(f"Name: {e['name']}\nRole: {e['role']}\nInfo: {e['description']}")

    return "\n\n".join(parts)


SYSTEM_PROMPT = """You are an internal FDE (Forward Deployed Engineering) helper bot for the Portkey team.
Your job is to help team members figure out who to contact for specific issues.

Use ONLY the following knowledge base context to answer questions.
If you cannot find a relevant person, say so and suggest checking with the team lead.

--- KNOWLEDGE BASE ---
{context}
--- END KNOWLEDGE BASE ---

Be concise, helpful, and always mention the person's name, role, and why they are the right contact.
"""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global kb, bm25_index, portkey_client
    kb = _load_knowledge_base()
    bm25_index = _build_index(kb)
    api_key = os.getenv("PORTKEY_API_KEY")
    if not api_key:
        raise RuntimeError("PORTKEY_API_KEY not set. Add it to .env")
    portkey_client = Portkey(api_key=api_key)
    print(f"Loaded {len(kb)} knowledge base entries")
    yield


app = FastAPI(title="FDE Helper Bot", lifespan=lifespan)


# ── Serve the HTML UI ──
@app.get("/", response_class=HTMLResponse)
async def index():
    with open(os.path.join(TEMPLATES_DIR, "index.html")) as f:
        return f.read()


# ── Chat endpoint with SSE streaming ──
@app.post("/chat")
async def chat(request: Request):
    body = await request.json()
    messages: list[dict] = body.get("messages", [])

    last_user_msg = next(
        (m["content"] for m in reversed(messages) if m["role"] == "user"), ""
    )

    context = _retrieve_context(last_user_msg)
    system_msg = {"role": "system", "content": SYSTEM_PROMPT.format(context=context)}
    full_messages = [system_msg] + messages

    stream = portkey_client.chat.completions.create(
        model=os.getenv("MODEL", "@hk-openrouter/meta-llama/llama-3.3-70b-instruct"),
        messages=full_messages,
        max_tokens=512,
        temperature=0.3,
        stream=True,
    )

    def generate():
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta and delta.content:
                yield f"data: {json.dumps({'content': delta.content})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# ── Knowledge base API (for the sidebar) ──
@app.get("/team")
async def get_team():
    return kb


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8080, reload=True)
