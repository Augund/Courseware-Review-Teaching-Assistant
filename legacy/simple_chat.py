import json
import os

import streamlit as st
from openai import OpenAI
from pypdf import PdfReader
from docx import Document
from pptx import Presentation

st.set_page_config(page_title="我的复习助教", page_icon="🤖")

# ================= 1. 配置解析（优先级：界面 > secrets > .env > 空） =================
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
    """安全读取 secrets / 环境变量；没有 secrets 文件也不抛异常。"""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass  # 本地无 .streamlit/secrets.toml 时 st.secrets 会抛异常，直接跳过
    return os.getenv(name, default)


def get_cfg(name: str) -> str:
    """界面填过的值优先；没填则回退 secrets/env；都没有则返回空串。"""
    return st.session_state.get(name) or secret_or_env(name, DEFAULTS.get(name, ""))


@st.cache_resource(show_spinner=False)
def get_client(api_key: str, base_url: str) -> OpenAI:
    """参数一变缓存就失效，自动换一个新 client，无需手动清理。"""
    return OpenAI(api_key=api_key, base_url=base_url or None)


API_KEY, BASE_URL, MODEL = get_cfg("API_KEY"), get_cfg("BASE_URL"), get_cfg("MODEL")
is_ready = bool(API_KEY and MODEL)
client = get_client(API_KEY, BASE_URL) if is_ready else None


# ================= 2. 核心逻辑 =================
def run_agent(user_input: str, msgs: list, client, model: str, max_steps: int = 6):
    msgs.append({"role": "user", "content": user_input})

    for step in range(max_steps):
        resp = client.chat.completions.create(model=model, messages=msgs)
        msg = resp.choices[0].message

        if not msg.tool_calls:
            msgs.append({"role": "assistant", "content": msg.content})
            return msg.content

    return "思考步数超限，已中止。"


# ================= 3. 网页 UI 配置 =================
st.set_page_config(page_title="我的复习助教", page_icon="🤖")
st.title("🤖 课件复习助教")

# 初始化对话记忆
if "messages" not in st.session_state:
    st.session_state.messages = [
        {"role": "system",
         "content": "你是一个专业的复习助教。根据用户提供的课件内容，提炼核心考点并出题测验。绝不能编造课件内容。"}
    ]

with st.sidebar:
    st.header("⚙️ 模型配置")
    use_secrets = st.toggle("使用 Secrets / .env 默认值", value=not is_ready)

    def prefilled(name: str) -> str:
        return secret_or_env(name, DEFAULTS.get(name, "")) if use_secrets else ""

    api_key_input = st.text_input(
        "API Key",
        value="" if use_secrets else st.session_state.get("API_KEY", ""),
        type="password",
        placeholder=secret_or_env("API_KEY", "")[:6] + "..." if use_secrets else "sk-...",
        help="只存在当前浏览器会话的 session_state 中，刷新或新开标签页需重新填写。",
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
    if col1.button("保存配置", use_container_width=True):
        st.session_state["API_KEY"] = api_key_input or (
            secret_or_env("API_KEY") if use_secrets else ""
        )
        st.session_state["BASE_URL"] = base_url_input
        st.session_state["MODEL"] = model_input
        st.success("配置已保存！")
        st.rerun()

    if col2.button("清空配置", use_container_width=True):
        for k in ("API_KEY", "BASE_URL", "MODEL"):
            st.session_state.pop(k, None)
        st.rerun()

    if is_ready:
        st.caption(f"✅ 当前模型：`{MODEL}`")
    else:
        st.warning("请填写 API Key 和 Model 后再开始对话。")

    st.header("上传课件")
    uploaded_file = st.file_uploader("支持 PDF, DOCX, PPTX", type=["pdf", "docx", "pptx"])

    if uploaded_file is not None:
        # 🚨 云端防坑：不保存文件，直接在内存中提取文字！
        with st.spinner("正在解析文件..."):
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
                        text_content += f"\n--- 第 {i + 1} 页 ---\n"
                        for shape in slide.shapes:
                            if hasattr(shape, "text"): text_content += shape.text + "\n"

                # 把提取的文字存入 session_state
                st.session_state.file_text = text_content
                st.success(f"解析成功！包含 {len(text_content)} 个字符。")

                # 自动把课件发给了模型
                if not is_ready:
                    st.info("课件已解析，填写模型配置后即可开始复习。")
                if st.button("开始复习该文件"):
                    prompt = f"这是我刚上传的课件，请帮我提炼核心考点并出一道题：\n\n{st.session_state.file_text[:10000]}"  # 防止太长截断一下
                    st.session_state.messages.append({"role": "user", "content": prompt})
                    st.rerun()

            except Exception as e:
                st.error(f"解析失败: {e}")

# 渲染历史对话
for msg in st.session_state.messages:
    if msg["role"] in ["user", "assistant"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

# 接收用户输入
if prompt := st.chat_input("想复习什么？直接提问..."):
    with st.chat_message("user"):
        st.markdown(prompt)
    if not is_ready or client is None:
        st.warning("老表 你忘记填API KEY 和 Model ID了")
    with st.chat_message("assistant"):
        with st.spinner("思考中..."):
            # 如果历史中第一条 user 消息极长（是刚传的课件），在 UI 上把它折叠起来，避免页面太卡
            if len(st.session_state.messages[-1]["content"]) > 500:
                st.session_state.messages[-1]["content"] = st.session_state.messages[-1]["content"][
                                                               :500] + "\n\n...[课件内容已折叠]..."

            response = run_agent(prompt, st.session_state.messages, client, MODEL)
            st.markdown(response)