import streamlit as st
import json
import os
from openai import OpenAI
from pypdf import PdfReader
from docx import Document
from pptx import Presentation

# ================= 1. 初始化配置 =================
# 尝试加载本地 .env，如果云端没有这个包，捕获异常并跳过
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# 云端优先读 st.secrets，本地回退到 os.getenv
API_KEY = st.secrets.get("API_KEY", os.getenv("API_KEY"))
BASE_URL = st.secrets.get("BASE_URL", os.getenv("BASE_URL"))
MODEL = st.secrets.get("MODEL", os.getenv("MODEL"))

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


# ================= 2. 核心逻辑 =================
def run_agent(user_input: str, msgs: list, max_steps: int = 6):
    msgs.append({"role": "user", "content": user_input})

    for step in range(max_steps):
        resp = client.chat.completions.create(
            model=MODEL, messages=msgs, tool_choice="auto"
            # 注意：去掉了 tools 参数，因为我们现在直接把文字塞给模型
        )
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
    # 在 app.py 的 sidebar 区域加入
    with st.sidebar:
        st.header("⚙️ 模型配置")
        # 如果 secrets 中已有配置，则显示提示；否则显示输入框
        if "API_KEY" in st.secrets:
            st.success("API Key 已通过 Secrets 预配置")
            api_key_input = st.secrets["API_KEY"]
            base_url_input = st.secrets.get("BASE_URL", os.getenv("BASE_URL"))
            model_input = st.secrets.get("MODEL", os.getenv("MODEL"))
        else:
            api_key_input = st.text_input("API Key", type="password", placeholder="sk-...")
            base_url_input = st.text_input("Base URL", value="https://api.deepseek.com/v1")
            model_input = st.text_input("Model", value="deepseek-chat")

        # 点击“保存配置”后，将输入值存入 session_state，以便后续使用
        if st.button("保存配置"):
            st.session_state["API_KEY"] = api_key_input
            st.session_state["BASE_URL"] = base_url_input
            st.session_state["MODEL"] = model_input
            st.success("配置已保存！")
            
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

    with st.chat_message("assistant"):
        with st.spinner("思考中..."):
            # 如果历史中第一条 user 消息极长（是刚传的课件），在 UI 上把它折叠起来，避免页面太卡
            if len(st.session_state.messages[-1]["content"]) > 500:
                st.session_state.messages[-1]["content"] = st.session_state.messages[-1]["content"][
                                                               :500] + "\n\n...[课件内容已折叠]..."

            response = run_agent(prompt, st.session_state.messages)
            st.markdown(response)