"""权威密钥脱敏规则。日志、报告和错误摘要在落库或返回前都经过 redact()。"""
import re

MASK = "[已遮盖]"

# 整段匹配即密钥：自带固定特征的令牌、Bearer 凭证、URL 里的 用户:密码@
SECRET = re.compile(
    r"sk-[\w-]{16,}|gh[pousr]_\w{20,}|AKIA[0-9A-Z]{16}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]+"
    r"|(?i:(?<=bearer )[\w.\-+/=~]{12,})"
    # 用户名可以为空（redis://:密码@主机）；有用户名且冒号后像端口（数字+/?# 或 JSON 收尾引号）时不算密码，
    # 避免误伤 http://host:8080/a@b 和 {"url":"http://host:80","mail":"a@b"}
    r"|(?<=://)[^/\s:@\[\]\"']*:(?:(?<=://:)|(?!\d{1,5}(?:[/?#]|[\"'][,}\]])))"
    r"(?:[^/\s@]+(?:@[^/\s@\"']*)*(?=@)"
    r"|[^\s@\"'<>]{1,512}(?:@[^/\s@\"'<>]*)*(?=@))"  # 密码里含 /
)

_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)

_BASIC = re.compile(r"(?i)(authorization(?:\\?[\"'])?[ \t]*[:=][ \t]*\[?(?:\\?[\"'])?(?:basic|token)[ \t]+)[\w.\-+/=~]+")

# Cookie / Set-Cookie 头：只遮盖各项的值，保留名称和 Path 等属性
_PAIR = r"[^=;,\s\"'\[\]{}]+(?:=(?:\"[^\"\n]*\"|[^;,\s\"']*))?"
_COOKIE = re.compile(
    r"(?i)(?<![\w-])((?:set-)?cookie(?:\\?[\"'])?[ \t]*:[ \t]*\[?(?:\\?[\"'])?)"
    rf"({_PAIR}(?:[ \t]*[;,][ \t]*{_PAIR})*)"
)
_COOKIE_VALUE = re.compile(r"([^=;,\s]+)=(\"[^\"\n]*\"|[^;,\s\"']+)")
_COOKIE_ATTRS = {"path", "domain", "expires", "max-age", "samesite", "priority"}

# 键值写法：名称以敏感词结尾（DB_PASSWORD、client_secret、x-api-key……），支持 = : => 和 JSON/YAML 引号
_KEY_VALUE = re.compile(
    r"(?i)(?P<head>(?P<key>password|passwd|secret[_-]?access[_-]?key|secret[_-]?key|private[_-]?key|api[_-]?key"
    r"|secret|token)(?:\\?[\"'])?[ \t]*(?:=>|:=|=|:)(?![=:])[ \t]*)"
    r"(?:(?P<eq>\\\")(?P<ev>(?:(?!\\\")[^\n])+)(?=\\\")"
    r"|(?P<dq>\")(?P<dv>(?:\\.|[^\"\\\n])+)(?=\")"
    r"|(?P<sq>')(?P<sv>(?:\\.|[^'\\\n])+)(?=')"
    r"|(?P<open>\\?[\"'])?(?P<bare>[^\s&\"']+))"
)
# 不是密钥的值：空值占位，以及后面另有规则处理的认证方案名
_NOT_SECRET = {"", "null", "none", "nil", "true", "false", "undefined", "<nil>", "bearer", "basic"}


def _mask_cookie(m: re.Match) -> str:
    pairs = _COOKIE_VALUE.sub(
        lambda p: p[0] if p[1].lower() in _COOKIE_ATTRS else f"{p[1]}={MASK}", m[2])
    return m[1] + pairs


def _mask_value(m: re.Match) -> str:
    quoted = next((m[g] for g in ("ev", "dv", "sv") if m[g] is not None), None)
    if quoted is not None:
        if quoted.lower() in _NOT_SECRET or quoted.startswith(MASK):
            return m[0]
        return m["head"] + (m["eq"] or m["dq"] or m["sq"]) + MASK
    bare = m["bare"]
    value = bare.rstrip(",;)]}>")
    # 口令再短也遮盖；其余名称要求 6 位以上，避免把 "token: 200" 之类当成密钥
    short = 1 if m["key"].lower() in ("password", "passwd") else 6
    if (bare.startswith(MASK) or len(value) < short or value.lower() in _NOT_SECRET
            or not value.strip("{}[]()<>|*,;-")):
        return m[0]
    return m["head"] + (m["open"] or "") + MASK + bare[len(value):]


def redact(text: str) -> str:
    text = _PEM.sub(MASK, text)
    text = _COOKIE.sub(_mask_cookie, text)
    text = _KEY_VALUE.sub(_mask_value, text)  # 先于 SECRET：整个值遮盖，不留下令牌前后的残段
    text = SECRET.sub(MASK, text)
    return _BASIC.sub(rf"\g<1>{MASK}", text)
