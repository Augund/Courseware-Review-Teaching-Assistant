import json
import os

import streamlit as st
from openai import OpenAI
from pypdf import PdfReader
from docx import Document
from pptx import Presentation

st.set_page_config(page_title="My Study Assistant", page_icon="🤖")

# ================= 1. Configuration parsing (priority: UI > secrets > .env > empty) =================
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

DEFAULTS = {
    "API_KEY": "",
    "BASE_URL": "https://api.deepseek.com/v1",
    "MODEL": "deepseek-chat",
}


def secret_or_env(name: str, default: str = ""):
    """Safely read secrets / environment variables; do not raise when there is no secrets file."""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass  # Without a local .streamlit/secrets.toml, st.secrets raises; skip directly
    return os.getenv(name, default)


def get_cfg(name: str) -> str:
    """Prefer the value entered in the UI; otherwise fall back to secrets/env; if neither, return an empty string."""
    return st.session_state.get(name) or secret_or_env(name, DEFAULTS.get(name, ""))


@st.cache_resource(show_spinner=False)
def get_client(api_key: str, base_url: str) -> OpenAI:
    """Changing a parameter invalidates the cache and automatically creates a new client; no manual cleanup needed."""
    return OpenAI(api_key=api_key, base_url=base_url or None)


API_KEY, BASE_URL, MODEL = get_cfg("API_KEY"), get_cfg("BASE_URL"), get_cfg("MODEL")
is_ready = bool(API_KEY and MODEL)
client = get_client(API_KEY, BASE_URL) if is_ready else None


# ================= 2. Core logic =================
def run_agent(user_input: str, msgs: list, client, model: str, max_steps: int = 6):
    msgs.append({"role": "user", "content": user_input})

    for step in range(max_steps):
        resp = client.chat.completions.create(model=model, messages=msgs)
        msg = resp.choices[0].message

        if not msg.tool_calls:
            msgs.append({"role": "assistant", "content": msg.content})
            return msg.content

    return "Aborted: too many thinking steps."


# ================= 3. Web UI configuration =================
st.set_page_config(page_title="My Study Assistant", page_icon="🤖")
st.title("🤖 Courseware Study Assistant")

# Initialize conversation memory
if "messages" not in st.session_state:
    st.session_state.messages = [
        {"role": "system",
         "content": "You are a professional study assistant. Based on the courseware the user provides, extract the core exam points and create quiz questions. Never invent courseware content."}
    ]

with st.sidebar:
    st.header("⚙️ Model configuration")
    use_secrets = st.toggle("Use Secrets / .env defaults", value=not is_ready)

    def prefilled(name: str) -> str:
        return secret_or_env(name, DEFAULTS.get(name, "")) if use_secrets else ""

    api_key_input = st.text_input(
        "API Key",
        value="" if use_secrets else st.session_state.get("API_KEY", ""),
        type="password",
        placeholder=secret_or_env("API_KEY", "")[:6] + "..." if use_secrets else "sk-...",
        help="Only kept in the current browser session's session_state; enter it again after a refresh or in a new tab.",
    )
    base_url_input = st.text_input(
        "Base URL",
        value=st.session_state.get("BASE_URL") or prefilled("BASE_URL"),
    )
    model_input = st.text_input(
        "Model",
        value=st.session_state.get("MODEL") or prefilled("MODEL"),
    )

    col1, col2 = st.columns(2)
    if col1.button("Save configuration", use_container_width=True):
        st.session_state["API_KEY"] = api_key_input or (
            secret_or_env("API_KEY") if use_secrets else ""
        )
        st.session_state["BASE_URL"] = base_url_input
        st.session_state["MODEL"] = model_input
        st.success("Configuration saved!")
        st.rerun()

    if col2.button("Clear configuration", use_container_width=True):
        for k in ("API_KEY", "BASE_URL", "MODEL"):
            st.session_state.pop(k, None)
        st.rerun()

    if is_ready:
        st.caption(f"✅ Current model: `{MODEL}`")
    else:
        st.warning("Please fill in the API Key and Model before starting the conversation.")

    st.header("Upload courseware")
    uploaded_file = st.file_uploader("Supports PDF, DOCX, PPTX", type=["pdf", "docx", "pptx"])

    if uploaded_file is not None:
        # 🚨 Cloud pitfall guard: do not save the file; extract text directly in memory!
        with st.spinner("Parsing file..."):
            ext = uploaded_file.name.split(".")[-1].lower()
            text_content = ""
            try:
                if ext == "pdf":
                    reader = PdfReader(uploaded_file)
                    for page in reader.pages:
                        if page.extract_text(): text_content += page.extract_text() + "\n"
                elif ext == "docx":
                    doc = Document(uploaded_file)
                    for para in doc.paragraphs: text_content += para.text + "\n"
                elif ext == "pptx":
                    prs = Presentation(uploaded_file)
                    for i, slide in enumerate(prs.slides):
                        text_content += f"\n--- Page {i + 1} ---\n"
                        for shape in slide.shapes:
                            if hasattr(shape, "text"): text_content += shape.text + "\n"

                # Store the extracted text in session_state
                st.session_state.file_text = text_content
                st.success(f"Parsed successfully! Contains {len(text_content)} characters.")

                # Automatically send the courseware to the model
                if not is_ready:
                    st.info("Courseware parsed; fill in the model configuration to start studying.")
                if st.button("Start studying this file"):
                    prompt = f"This is the courseware I just uploaded; please extract the core exam points and create one question:\n\n{st.session_state.file_text[:10000]}"  # Truncated to avoid being too long
                    st.session_state.messages.append({"role": "user", "content": prompt})
                    st.rerun()

            except Exception as e:
                st.error(f"Parsing failed: {e}")

# Render conversation history
for msg in st.session_state.messages:
    if msg["role"] in ["user", "assistant"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

# Receive user input
if prompt := st.chat_input("What do you want to study? Ask away..."):
    with st.chat_message("user"):
        st.markdown(prompt)
    if not is_ready or client is None:
        st.warning("Hey, you forgot to fill in the API Key and Model ID")
    with st.chat_message("assistant"):
        with st.spinner("Thinking..."):
            # If the first user message in history is very long (newly uploaded courseware), collapse it in the UI to keep the page responsive
            if len(st.session_state.messages[-1]["content"]) > 500:
                st.session_state.messages[-1]["content"] = st.session_state.messages[-1]["content"][
                                                               :500] + "\n\n...[Courseware content collapsed]..."

            response = run_agent(prompt, st.session_state.messages, client, MODEL)
            st.markdown(response)
