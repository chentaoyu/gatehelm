"""长说明的字数上限。上限内一字不差地保存，超过就拒绝，不悄悄截断。"""
from .config import Refused

RULING = 2000  # ap amend --note
REASON = 500  # ap amend --reason
FINDING = 1000  # ap review --finding，每条
REVIEW_NOTE = 1000  # ap review --note
SUMMARY = 2000  # ap submit --summary


def check(*items: tuple[str, str, int]) -> None:
    """每项是（参数名，正文，上限）。须在任何写入之前调用，拒绝时不留下改动。"""
    over = [f"{name} 上限 {limit} 字，实际 {len(text)} 字" for name, text, limit in items if len(text) > limit]
    if over:
        raise Refused(f"内容过长，没有保存：{'；'.join(over)}", next="精简后重新提交")
