"""命令行回执与正文文件读入。"""
import json
import sys
from pathlib import Path

import typer


def out(data: dict, code: int = 0, *, keep_empty: bool = False):
    slim = data if keep_empty else {k: v for k, v in data.items() if v not in (None, [], "", {})}
    print(json.dumps(slim, ensure_ascii=False, separators=(",", ":")))
    raise typer.Exit(code)


_stdin_read = False


def text_from(name: str, path: str) -> str:
    """读出文件或标准输入（-）的全文，一字不改。读不出、不是 UTF-8 或为空时拒绝，不发出请求。"""
    global _stdin_read
    if path == "-" and _stdin_read:
        out({"error": f"{name} 读取失败：标准输入只能用一次"}, 2)
    _stdin_read |= path == "-"
    try:
        body = sys.stdin.buffer.read() if path == "-" else Path(path).expanduser().read_bytes()
        content = body.decode()
    except FileNotFoundError:
        out({"error": f"{name} 指定的文件不存在：{path}"}, 2)
    except UnicodeDecodeError:
        out({"error": f"{name} 的内容不是 UTF-8 文本：{path}"}, 2)
    except OSError as e:
        out({"error": f"{name} 读取失败：{path}（{e.strerror}）"}, 2)
    if not content.strip():
        out({"error": f"{name} 的内容为空：{path}"}, 2)
    return content


def text_or_file(name: str, text: str | None, path: str | None) -> str | None:
    """同一项的文字参数和文件参数二选一。"""
    if path is None:
        return text
    if text is not None:
        out({"error": f"--{name} 和 --{name}-file 只能给一个"}, 2)
    return text_from(f"--{name}-file", path)
