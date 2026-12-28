"""任务验证的变更清单。唯一持久副本在检出步骤里，工作目录清理后仍可追溯。"""
import json
import os
import tempfile
from pathlib import Path

from .redact import redact


def provide(manifest: dict, out: Path) -> dict[str, str]:
    """每次执行都从已固化的计划导出独立只读副本，重试和并行步骤不共用可替换的文件。"""
    with tempfile.NamedTemporaryFile(dir=out, prefix="changes-", suffix=".json", delete=False) as stream:
        stream.write(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        stream.flush()
        os.fchmod(stream.fileno(), 0o400)
    return {"AP_BASE_COMMIT": manifest["base"], "AP_COMMIT": manifest["commit"], "AP_CHANGE_MANIFEST": stream.name}


def summary(manifest: dict) -> dict:
    """回执只展示摘要，完整路径留在步骤和命令清单里。"""
    return {"base": manifest["base"], "candidate": manifest["commit"], "file_count": len(manifest["files"]),
            "profile": redact(manifest["profile"]), "profile_reason": redact(manifest["profile_reason"])}
