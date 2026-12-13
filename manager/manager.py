"""Start the desktop console or a Task Scheduler worker."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from video_manager.config import Config


def show_startup_error(exc):
    """Report the failure category without displaying configuration contents."""
    if isinstance(exc, (ValueError, TypeError, AttributeError, KeyError, OverflowError)):
        message = "配置读取失败。请检查 manager.json 的格式、端口和路径，或与 manager.example.json 对照。"
    elif isinstance(exc, ImportError):
        message = "无法加载桌面组件。请使用含 Tkinter 的 Python 3.11 或更高版本，并检查安装依赖。"
    elif isinstance(exc, OSError):
        message = "无法读取本地文件。请检查配置路径及文件权限。"
    else:
        message = "启动失败。请在终端运行 manager.py --smoke-test 并检查 Python 和 Tkinter。"
    text = f"{message}（{type(exc).__name__}）"
    if sys.stderr is not None:
        print(text, file=sys.stderr)
    elif sys.platform == "win32":
        # A missing Tk installation must not prevent the error dialog.
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "VidInspect MCP Manager", 0x10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "manager.json")
    parser.add_argument("--run", choices=("mcp", "tunnel"))
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args()
    if args.run:
        config = Config.load(args.config)
        from video_manager.supervisor import supervise

        return supervise(config, args.run)

    try:
        config = Config.load(args.config)
        from video_manager.gui import launch
        launch(config, smoke_test=args.smoke_test)
    except Exception as exc:
        show_startup_error(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
