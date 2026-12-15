import json
import os
from dotenv import load_dotenv
from openai import OpenAI

# 1. Load configuration
load_dotenv()
client = OpenAI(
    api_key=os.getenv("API_KEY"),
    base_url=os.getenv("BASE_URL")
)
MODEL = os.getenv("MODEL")

# 2. Import parsing libraries
from pypdf import PdfReader
from docx import Document
from pptx import Presentation


# 3. Define the tool function (read file)
def read_local_file(file_path: str) -> str:
    """
    Read a local course file (supports PDF, DOCX, PPTX, TXT) and return its plain text content.
    """
    if not os.path.exists(file_path):
        return f"Error: File not found: {file_path}. Please check whether the path is correct."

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
                text_content += f"\n--- Slide {i + 1} ---\n"
                for shape in slide.shapes:
                    if hasattr(shape, "text"):
                        text_content += shape.text + "\n"
        else:
            return f"Error: File format .{ext} is not supported yet."

        if not text_content.strip():
            return "Warning: The file was read successfully, but it contains no text (it may be a scanned image-only file)."

        if len(text_content) > 15000:
            return text_content[:15000] + "\n...(Content too long, truncated)..."
        return text_content

    except Exception as e:
        return f"Error while reading file {file_path}: {str(e)}"


# 4. Define the tool schema
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_local_file",
            "description": "Read a local course file on the computer and extract its text. When the user asks to 'look at course materials' or 'review materials', this tool must be called.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The local path of the file, for example: docs/chapter1.pdf"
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


# 5. Core Agent Loop logic
def run_agent(user_input: str, msgs: list, max_steps: int = 6) -> str:
    # Add the user's new input to the history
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
            # Let the Agent remember what it just said
            msgs.append({"role": "assistant", "content": msg.content})
            return msg.content

        msgs.append(msg)

        for tc in msg.tool_calls:
            name = tc.function.name
            args = json.loads(tc.function.arguments)
            func = TOOL_MAP.get(name)

            if func is None:
                result = f"Error: There is no tool named {name}"
            else:
                try:
                    result = func(**args)
                except Exception as e:
                    result = f"Tool execution error: {e}"

            msgs.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": str(result),
            })
            print(f"  [step {step}] called {name}({args})")

    return "Reached the maximum number of steps without completing the task. Aborted."


if __name__ == "__main__":
    #
    msgs = [
        {
            "role": "system",  # Create a system role
            "content": "You are a professional review teaching assistant. You can read local course files. When the user asks for review, first call read_local_file to read the content, then extract the core exam points and ask the user whether to start a quiz. Never fabricate course content."
        }
    ]
    print("🤖 Review Assistant is online! (Enter 'quit'/'q' or 'exit' to exit)")
    print("-" * 50)

    # Keep asking questions
    while True:
        user_input = input("\nUser: ")

        # Convert all user input to lowercase
        if user_input.lower() in ['quit', 'exit', 'q']:
            print("Bye")
            break
        if not user_input.strip():
            continue
        print("Assistant: Thinking")
        try:
            answer = run_agent(user_input, msgs)
            print(f"Assistant: {answer}")
        except Exception as e:
            print(f"Assistant crashed, error log: {e}")

    # Please replace the path here with a file that actually exists in your docs folder!
    print(run_agent("Please look at docs/SWE202 Tutorial Topic 9.pdf and tell me what it covers, and list the key exam points.", msgs))