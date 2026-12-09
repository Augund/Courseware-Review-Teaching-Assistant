import webview
import subprocess
import time
import threading


# 启动 Streamlit 后台
def start_streamlit():
    subprocess.Popen([".venv\\Scripts\\streamlit", "run", "app.py", "--server.headless=true"])


if __name__ == "__main__":
    # 1. 在后台启动服务
    threading.Thread(target=start_streamlit, daemon=True).start()

    # 2. 等两秒让服务启动
    time.sleep(2)

    # 3. 创建一个桌面窗口，直接加载网页
    window = webview.create_window(
        title="我的私人复习助教",
        url="http://localhost:8501",
        width=1000,
        height=800
    )
    # 启动窗口
    webview.start()