import streamlit as st
import json
import os
from dotenv import load_dotenv
from openai import OpenAI
from pypdf import PdfReader
from docx import Document
from pptx import Presentation

# 1. 配置与初始化
from dotenv import load_dotenv
load_dotenv()  # 本地运行时，依然读取 .env

# 智能读取：先尝试从 Streamlit 云端 Secrets 读，如果读不到，再去读本地环境变量
API_KEY = st.secrets.get("API_KEY", os.getenv("API_KEY"))
BASE_URL = st.secrets.get("BASE_URL", os.getenv("BASE_URL"))
MODEL = st.secrets.get("MODEL", os.getenv("MODEL"))

client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


# --- 工具函数（跟原来一样） ---
def read_local_file(file_path: str) -> str:
    if not os.path.exists(file_path):
        return f"错误：找不到文件 {file_path}"
    ext = file_path.lower().split(".")[-1]
    text_content = ""
    try:
        if ext in ["txt", "md"]:
            with open(file_path, "r", encoding="utf-8") as f:
                text_content = f.read()
        elif ext == "pdf":
            reader = PdfReader(file_path)
            for page in reader.pages:
                text = page.extract_text()
                if text: text_content += text + "\n"
        elif ext == "docx":
            doc = Document(file_path)
            for para in doc.paragraphs:
                text_content += para.text + "\n"
        elif ext == "pptx":
            prs = Presentation(file_path)
            for i, slide in enumerate(prs.slides):
                text_content += f"\n--- 第 {i + 1} 页 ---\n"
                for shape in slide.shapes:
                    if hasattr(shape, "text"): text_content += shape.text + "\n"
        else:
            return f"错误：暂不支持 {ext} 格式。"

        if not text_content.strip():
            return "警告：文件里没有文本（可能是纯图片）。"
        if len(text_content) > 15000:
            return text_content[:15000] + "\n...(内容过长，已截断)..."
        return text_content
    except Exception as e:
        return f"读取文件出错：{str(e)}"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_local_file",
            "description": "读取本地课件文件并提取文字。当用户要求'看课件'、'复习资料'时，必须调用此工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "文件路径，例如：docs/资料.pdf"}
                },
                "required": ["file_path"],
            },
        },
    }
]
TOOL_MAP = {"read_local_file": read_local_file}


# --- Agent 核心逻辑（稍微调整，方便网页调用） ---
def run_agent(user_input: str, msgs: list, max_steps: int = 6):
    msgs.append({"role": "user", "content": user_input})

    for step in range(max_steps):
        resp = client.chat.completions.create(
            model=MODEL, messages=msgs, tools=TOOLS, tool_choice="auto"
        )
        msg = resp.choices[0].message

        if not msg.tool_calls:
            msgs.append({"role": "assistant", "content": msg.content})
            return msg.content

        msgs.append(msg)

        for tc in msg.tool_calls:
            name = tc.function.name
            args = json.loads(tc.function.arguments)
            func = TOOL_MAP.get(name)

            if func is None:
                result = f"错误：不存在名为 {name} 的工具"
            else:
                try:
                    result = func(**args)
                except Exception as e:
                    result = f"工具执行出错：{e}"

            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": str(result)})
            # 在网页上提示正在调用工具
            st.toast(f"🔧 正在调用工具: {name} ...")

    return "达到最大步数仍未完成，已中止。"


# ==========================================
# 👇 网页 UI 部分 👇
# ==========================================
st.set_page_config(page_title="我的复习助教", page_icon="🤖")
st.title("🤖 课件复习助教")

# 侧边栏：文件上传
with st.sidebar:
    st.header("上传课件")
    uploaded_file = st.file_uploader("支持 PDF, DOCX, PPTX", type=["pdf", "docx", "pptx"])
    if uploaded_file is not None:
        # 将上传的文件保存到本地 docs 文件夹
        os.makedirs("docs", exist_ok=True)
        save_path = os.path.join("docs", uploaded_file.name)
        with open(save_path, "wb") as f:
            f.write(uploaded_file.getbuffer())
        st.success(f"已保存至: {save_path}")

# 初始化对话记忆
if "messages" not in st.session_state:
    st.session_state.messages = [
        {"role": "system",
         "content": "你是一个专业的复习助教。你有能力读取本地的课件文件。当用户要求复习时，先调用 read_local_file 读取内容，然后提炼核心考点询问用户是否开始测验。绝不能编造课件内容。如果用户刚刚上传了文件，路径通常在 docs/文件名。"}
    ]

# 渲染历史对话
for msg in st.session_state.messages:
    if msg["role"] in ["user", "assistant"]:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

# 接收用户输入
if prompt := st.chat_input("想复习什么？直接告诉我路径或让我读刚传的文件..."):
    # 显示用户消息
    with st.chat_message("user"):
        st.markdown(prompt)

    # 调用 Agent 并显示回答
    with st.chat_message("assistant"):
        with st.spinner("思考中..."):
            response = run_agent(prompt, st.session_state.messages)
            st.markdown(response)