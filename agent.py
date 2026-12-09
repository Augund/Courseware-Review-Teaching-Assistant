import json
import os
from dotenv import load_dotenv
from openai import OpenAI

# 1. 加载配置
load_dotenv()
client = OpenAI(
    api_key=os.getenv("API_KEY"),
    base_url=os.getenv("BASE_URL")
)
MODEL = os.getenv("MODEL")

# 2. 导入解析库
from pypdf import PdfReader
from docx import Document
from pptx import Presentation


# 3. 定义工具函数（读文件）
def read_local_file(file_path: str) -> str:
    """
    读取本地课件文件（支持 PDF, DOCX, PPTX, TXT），并返回其中的纯文本内容。
    """
    if not os.path.exists(file_path):
        return f"错误：找不到文件 {file_path}，请检查路径是否正确。"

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
                if text:
                    text_content += text + "\n"
        elif ext == "docx":
            doc = Document(file_path)
            for para in doc.paragraphs:
                text_content += para.text + "\n"
        elif ext == "pptx":
            prs = Presentation(file_path)
            for i, slide in enumerate(prs.slides):
                text_content += f"\n--- 第 {i + 1} 页 ---\n"
                for shape in slide.shapes:
                    if hasattr(shape, "text"):
                        text_content += shape.text + "\n"
        else:
            return f"错误：暂不支持 {ext} 格式的文件。"

        if not text_content.strip():
            return "警告：文件读取成功，但里面没有文本（可能是纯图片扫描件）。"

        if len(text_content) > 15000:
            return text_content[:15000] + "\n...(内容过长，已截断)..."
        return text_content

    except Exception as e:
        return f"读取文件 {file_path} 时出错：{str(e)}"


# 4. 定义工具的 Schema
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_local_file",
            "description": "读取本地计算机上的课件文件并提取文字。当用户要求'看课件'、'复习资料'时，必须调用此工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "文件的本地路径，例如：docs/第一章.pdf"
                    }
                },
                "required": ["file_path"],
            },
        },
    }
]

TOOL_MAP = {
    "read_local_file": read_local_file
}


# 5. Agent Loop 核心逻辑
def run_agent(user_input: str, msgs: list, max_steps: int = 6) -> str:
    # 把用户的新输入加入历史
    msgs.append({"role": "user", "content": user_input})

    for step in range(max_steps):
        resp = client.chat.completions.create(
            model=MODEL,
            messages=msgs,
            tools=TOOLS,
            tool_choice="auto",
        )
        msg = resp.choices[0].message

        if not msg.tool_calls:
            # 让 Agent 记住自己刚才说了什么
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

            msgs.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": str(result),
            })
            print(f"  [step {step}] 调用 {name}({args})")

    return "达到最大步数仍未完成，已中止。"


if __name__ == "__main__":
    #
    msgs = [
        {"role": "system",#创建角色为system
         "content": "你是一个专业的复习助教。你有能力读取本地的课件文件。当用户要求复习时，先调用 read_local_file 读取内容，然后提炼核心考点询问用户是否开始测验。绝不能编造课件内容。"}
    ]
    print("🤖 复习助教已上线！（输入 'quit'/'q' 或 'exit' 退出）")
    print("-" * 50)

    #持续提问
    while True:
            user_input=input("\n 靓仔: ")

            #user所有输入都转成小写字母
            if user_input.lower() in ['quit', 'exit', 'q']:
                print("拜拜")
                break
            if not user_input.strip():
                continue
            print("助教: 思考中")
            try:
                answer=run_agent(user_input, msgs)
                print(f"助教: {answer}")
            except Exception as e:
                print(f"助教已倒下, error log: {e}")
    # 请把这里的路径换成你 docs 文件夹里真实存在的文件名！
    print(run_agent("帮我看看 docs/SWE202 Tutorial Topic 9.pdf 里讲了什么，列出考点"))