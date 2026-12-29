"""派工记录及报告的共享脱敏。"""
import re
from ipaddress import ip_address
from unicodedata import category
from urllib.parse import unquote_plus, urlsplit

from .redact import MASK, redact

HAN = r"\u3400-\u9fff"
# Scheme 使用 ASCII 边界，中文标签及其后的连字符也可分开链接。
URL_START = rf"(?:(?ai:(?<![a-z0-9+.-]))|(?<=[{HAN}]-))(?ai:[a-z][a-z0-9+.-]{{0,15}}://)"
URL_PUNCTUATION = '|，。；：、！？（）【】“”‘’「」『』《》<>`"'
URL_BREAK = rf"\s{URL_PUNCTUATION}'"
ENCLOSURES = {
    "<": ">", "“": "”", "‘": "’", "「": "」", "『": "』", "《": "》",
    "（": "）", "【": "】", "(": ")", "[": "]", "`": "`", '"': '"', "'": "'",
}
CLOSERS = frozenset(ENCLOSURES.values())
BRACKET_OPENERS = frozenset("(（[【")
SCHEME = re.compile(URL_START)
LINK_START = re.compile(rf"{URL_START}|{re.escape(MASK)}")
HARD_BREAK = re.compile(rf"[{URL_BREAK}]")
PAIRED_BREAK = re.compile(rf"[\s{URL_PUNCTUATION}]")
QUOTED_BREAK = re.compile(r"""[\s|<>"`]""")
NOTE_SEPARATOR = re.compile(r"\s*([,，|])\s*")
SPACE = re.compile(r"\s*")
URL_AFTER_QUOTE = re.compile(r"(?ai:[a-z0-9/?&=#%+])")
BOUNDARY = "\x1f\x1e"
HAN_CHAR = re.compile(rf"[{HAN}]+")
NOTE_LEAD = re.compile(rf"[\s{HAN}]*")
PROSE_URL_SYNTAX = re.compile(rf"[.:][0-9]|\?[{HAN}\d]")
BRIDGE = re.compile(rf"[{URL_BREAK},;:(){HAN}]+")
LIST_BREAK = re.compile(r"[,;]+")
INLINE_BREAK = re.compile(r"[:()]+")
LOCAL = r"(?:localhost|(?:[a-z0-9_-]+\.)+(?:localhost|local|internal|lan|svc|intranet|home\.arpa))"
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]", re.I)
IPV6 = r"(?:[a-f0-9]{1,4}:[a-f0-9]{0,4}:|::)[a-f0-9:.]{0,43}+(?:%[a-z0-9_-]+)?"
LOCAL_ADDRESS = rf"{LOCAL}(?![a-z0-9_-]|\.[a-z0-9_-])(?::\d+)?"
V4_ADDRESS = r"(?P<ip>(?:\d{1,3}\.){3}\d{1,3})(?::\d+)?"
BRACKET_ADDRESS = rf"\[(?P<bracket>{IPV6})\](?::\d+)?"
V6_ADDRESS = rf"(?P<v6>{IPV6})(?![a-z0-9_.:]|/(?!\d))"
ADDRESS = re.compile(
    r"(?i)(?<![a-z0-9_./-])(?:[a-z]:[\\/]|~/|\\\\|/(?:users|home|root|private|var|tmp|opt|volumes|mnt|srv|etc|usr|applications)/)[^\s，。；）、]*"
    rf"|(?<![a-z0-9_.-]){LOCAL_ADDRESS}|{V4_ADDRESS}|{BRACKET_ADDRESS}|(?<![a-z0-9_./]){V6_ADDRESS}"
)
NOTE_ADDRESS = re.compile(rf"{LOCAL_ADDRESS}|{V4_ADDRESS}|{BRACKET_ADDRESS}|{V6_ADDRESS}"
                          rf"|(?P<public>{DOMAIN.pattern})(?::\d+)?", re.I)
ADDRESS_JOIN = re.compile(r"(?ai:[a-z0-9_]|\.[a-z0-9_])")
QUERY_AMP = re.compile(r"&(amp;)?", re.I)
AUTH_QUERY_KEYS = frozenset({
    "signature", "sig", "auth", "authorization", "auth_token", "access_token", "refresh_token", "id_token", "oauth_token",
    "token", "session_token", "security_token", "api_key", "apikey", "access_key", "client_secret", "credential",
    "accesstoken", "refreshtoken", "idtoken", "authtoken", "password", "passwd",
    "awsaccesskeyid", "googleaccessid", "ossaccesskeyid", "key_pair_id", "q_signature", "q_ak",
})
SIGNING_PREFIXES = ("x_amz_", "x_goog_", "x_oss_", "x_ms_")
SIGNING_KEYS = ("signature", "credential", "security_token")


def _quote_continues(text, brackets, i, note_cache, quotations, outer):
    """继续则返回待查的撇号偏移，当前闭合则返回 None。"""
    start = i + 1
    if LINK_START.match(text, start):
        return None
    # 紧跟 URL 字符或未配对括号时仍有歧义，沿用保密裁决。
    following = text[start:start + 1]
    if URL_AFTER_QUOTE.match(text, start) or (following in BRACKET_OPENERS and start not in brackets):
        return i
    # 成对说明及标点之后可能开始新的引文，不能借用它的开闭符。
    end = len(text)
    outside = True
    separated = False
    for pos in _top_level(brackets, start, end, include_openers=True):
        char = text[pos]
        if char == "'":
            if LINK_START.match(text, pos + 1):
                break
            if outside:
                close, url_close = _separate_quotation(text, brackets, pos, end, separated, outer, note_cache)
                if url_close is not None:
                    return url_close
                if close is not None:
                    quotations[pos] = close
                    break
            if not URL_AFTER_QUOTE.match(text, pos + 1):
                return i
        elif pos in brackets:
            if char not in BRACKET_OPENERS and LINK_START.match(text, pos + 1):
                break
        elif char in CLOSERS or QUOTED_BREAK.fullmatch(char) or SCHEME.match(text, pos):
            break
        elif _quote_address_boundary(text, brackets, pos, end, note_cache):
            break
        if pos not in brackets and char != "'":
            if category(char)[0] in "PS" and _prose_tail(char):
                separated = True
            else:
                outside = False
    return None


def _pairs(text, *, single_quotes=True):
    """记录嵌套标点的闭合偏移，包含 IPv6 和占位符的方括号。"""
    brackets = _pairs(text, single_quotes=False) if single_quotes and "'" in text else {}
    note_cache = {}
    quotations = {}
    quote_end = -1
    url_quote_end = -1
    stack = []
    pairs = {}
    for i, char in enumerate(text):
        if char == "'":
            if not single_quotes:
                continue
            # URL 内部的撇号是字面字符。只有外围引号参与配对。
            if stack and stack[-1][0] == char:
                outer = stack[-2][0] if len(stack) > 1 else None
                if i < max(quote_end, url_quote_end):
                    continue
                if stack[-1][2]:
                    continuation = _quote_continues(text, brackets, i, note_cache, quotations, outer)
                    if continuation is not None:
                        url_quote_end = continuation
                        continue
            elif i:
                previous = text[i - 1]
                starts_link = SCHEME.match(text, i + 1)
                outside_url = not stack or not stack[-1][2]
                label_boundary = (previous in CLOSERS or HARD_BREAK.fullmatch(previous) or HAN_CHAR.fullmatch(previous)
                                  or previous in ":,;=([{")
                text_boundary = previous.isspace() or category(previous)[0] in "PS"
                if not (starts_link and label_boundary or outside_url and text_boundary):
                    continue
        if stack and char == stack[-1][0]:
            _, start, _ = stack.pop()
            pairs[start] = i
        elif char in ENCLOSURES and (i >= quote_end or brackets.get(i, quote_end) < quote_end):
            encloses_url = bool(stack and stack[-1][2] or SCHEME.match(text, i + 1))
            if i in quotations:
                quote_end = quotations[i]
            stack.append((ENCLOSURES[char], i, encloses_url))
    return pairs


def _top_level(pairs, start, end, *, include_openers=False):
    while start < end:
        close = pairs.get(start, end)
        if close >= end or include_openers:
            yield start
        if close < end:
            start = close + 1
        else:
            start += 1


def _quote_address_boundary(text, pairs, i, end, note_cache):
    if separator := NOTE_SEPARATOR.match(text, i, end):
        follower = separator.end()
        return (LINK_START.match(text, NOTE_LEAD.match(text, follower, end).end(), end)
                or _notes_have_address(text, pairs, follower, end, note_cache))


def _separate_quotation(text, pairs, quote, end, separated, outer, note_cache):
    closing = _quotation_end(text, pairs, quote, end, separated, outer)
    if closing is None:
        return None, None
    close, has_text, same_word = closing
    # 紧贴的标点只提供候选分界。同一词段还有闭合符时，先保护整个敏感区间。
    if separated and same_word:
        through = close
        for i in _top_level(pairs, close + 1, end, include_openers=True):
            if i <= through:
                continue
            char = text[i]
            if char == "'":
                if LINK_START.match(text, i + 1, end):
                    break
                previous = text[i - 1]
                if previous not in CLOSERS and category(previous)[0] in "PS":
                    following = _quotation_end(text, pairs, i, end, True, outer)
                    if following is not None:
                        if not following[2]:
                            break
                        through = following[0]
                        continue
                if not URL_AFTER_QUOTE.match(text, i + 1):
                    return None, i
            elif i in pairs:
                if char not in BRACKET_OPENERS and LINK_START.match(text, i + 1, end):
                    break
            elif (char in CLOSERS or QUOTED_BREAK.fullmatch(char) or LINK_START.match(text, i, end)
                  or _quote_address_boundary(text, pairs, i, end, note_cache)):
                break
    if separated or has_text or _quotation_end(text, pairs, close, end, True, outer) is None:
        return close, None
    return None, None


def _quotation_end(text, pairs, quote, end, separated, outer):
    start = SPACE.match(text, quote + 1, end).end()
    if start == end or re.search(r"[\r\n]", text[quote + 1:start]):
        return None
    delimited = separated or start > quote + 1
    url_list_tail = False
    has_content = has_text = False
    crosses_outer = False
    same_word = start == quote + 1
    literal_opener = None
    for i in _top_level(pairs, start, end, include_openers=True):
        char = text[i]
        if i in pairs and pairs[i] < end:
            if delimited and outer and literal_opener is None:
                # 原始索引可能把引文里的字面开符配到外侧。先尝试正常闭合，保留此处备选。
                mark = text.find("'", i + 1, pairs[i])
                if mark >= 0 and (mark == i + 1 or text[mark + 1].isspace() or text[mark + 1] in CLOSERS):
                    literal_opener = mark, has_text, same_word and not QUOTED_BREAK.search(text, i + 1, mark)
            # 配对内的内容不影响顶层词法，但引文并非空白。
            has_content = True
            continue
        if char == "'":
            if not has_content:
                break
            after = text[i + 1:i + 2]
            if not after or after.isspace() or category(after)[0] in "PS":
                closes = True
            else:
                if text[i - 1].isascii() and text[i - 1].isalpha() and after.isascii() and after.isalpha():
                    continue
                closes = separated or not after.isascii() and after.isalpha()
            # 只夹着括号的两个撇号仍可能都属于 URL，尤其当中间延续分号列表时。
            if crosses_outer and closes:
                if text[i - 1].isspace() and after and not after.isspace() and after not in CLOSERS:
                    break
                if not _enclosure_continues(text, pairs, i, end, outer):
                    break
            if closes and (delimited or not url_list_tail):
                return i, has_text, same_word
            break
        elif char == outer:
            if not delimited:
                break
            crosses_outer = True
        elif char in "\r\n" or char == "|" and (crosses_outer or not (has_text or delimited)):
            break
        has_content |= not char.isspace()
        has_text |= char.isalnum()
        same_word &= not QUOTED_BREAK.fullmatch(char)
        delimited = delimited or char.isspace() or bool(LINK_START.match(text, i, end))
        url_list_tail |= char == ";"
    if literal_opener is not None and _enclosure_continues(text, pairs, literal_opener[0], end, outer):
        return literal_opener


def _enclosure_continues(text, pairs, quote, end, outer):
    # 先确认引文自身闭合，再确认外围闭符仍在同一段中。
    through = quote
    for i in _top_level(pairs, quote + 1, end):
        if i <= through:
            continue
        char = text[i]
        if char == outer:
            return True
        if char == "'":
            closing = _quotation_end(text, pairs, i, end, True, None)
            if closing is not None:
                through = closing[0]
                continue
        if char in CLOSERS or char in "'|\r\n":
            break
    return False


def _credential_spans(text, pairs, start, end):
    # 只在查询参数所在的层级识别分隔符。分号必须引入完整的键值。
    key_start = value_start = semicolon = None
    in_query = False
    for i in _top_level(pairs, start, end):
        char = text[i]
        if char == "#":
            break
        if not in_query:
            if char == "?":
                in_query = True
                key_start = i + 1
            continue
        if key_start is not None and i < key_start:
            continue
        if char == ";":
            semicolon, key_start = i, i + 1
        elif char == "&" or char == "=" and key_start is not None:
            stop = i if char == "&" else semicolon if key_start < i else None
            if stop is not None and value_start is not None:
                yield value_start, stop
                value_start = None
            semicolon = None
            if char == "&":
                key_start = QUERY_AMP.match(text, i, end).end()
            else:
                key = unquote_plus(text[key_start:i]).lower().replace("-", "_")
                if key in AUTH_QUERY_KEYS or key.startswith(SIGNING_PREFIXES) and key.endswith(SIGNING_KEYS):
                    value_start = i + 1
                key_start = None
    else:
        i = end
    if value_start is not None:
        yield value_start, i


def _trim_url_tail(text, start, end, closers, punctuation):
    while end > start and text[end - 1] in punctuation and end - 1 not in closers:
        end -= 1
    return end


def _query_credentials(text, pairs, closers, start, end, exact):
    parts = []
    pos = start
    for left, right in _credential_spans(text, pairs, start, end):
        if left == right:
            continue
        if not exact and right == end:
            trimmed = _trim_url_tail(text, left, right, closers, ".,;:)")
            right = trimmed if trimmed > left else right
        parts.extend((text[pos:left], MASK))
        pos = right
    return "".join(parts) + text[pos:end]


def _public_url(value):
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".")
        _ = url.port  # urlsplit 直到读取端口时才检查格式和范围
        if not host or url.scheme == "file" or url.username is not None or re.fullmatch(LOCAL, host, re.I):
            return False
        return bool(DOMAIN.fullmatch(host)) or ip_address(host).is_global
    except ValueError:
        return False


def _address_host(match):
    host = match["ip"] or match["bracket"] or match["v6"]
    # 裸地址末尾的句号、单个冒号可能是标点，IPv6 结尾的双冒号属于地址。
    candidate = host.rstrip(".") if host else ""
    if match["v6"] and (not candidate.endswith("::") or candidate.endswith(":::")):
        candidate = candidate.removesuffix(":")
    return host, candidate


def _valid_address(text, match, end):
    host, candidate = _address_host(match)
    if match["ip"] and match.start() and ADDRESS_JOIN.fullmatch(text[match.start() - 1]):
        return False
    # 已匹配的地址可以紧接冒号正文，域名内部的点和字母数字仍属于地址词。
    if ADDRESS_JOIN.match(text, match.end(), end):
        return False
    if not host:
        return True
    try:
        ip_address(candidate)
    except ValueError:
        return False
    return True


def _address(match):
    if match.re is NOTE_ADDRESS and match["public"]:
        return match[0]
    host, candidate = _address_host(match)
    if not host:
        return MASK
    try:
        return match[0] if ip_address(candidate).is_global else MASK + host[len(candidate):]
    except ValueError:
        return match[0]  # 形似地址的时间等普通文本


def _literal_apostrophe(text, pairs, i, end):
    following = i + 1
    return (following < end and i not in pairs
            and (pairs.get(following, end) < end or not HARD_BREAK.fullmatch(text[following])))


def _prose_tail(tail):
    return all(
        char not in "/\\&#=%@+" and (HAN_CHAR.fullmatch(char) or char.isspace() or category(char)[0] in "NPS")
        for char in tail
    )


def _connector_start(text, start, end, pairs, hard_break):
    separator = None
    for i in _top_level(pairs, start, end):
        char = text[i]
        if char in ",;" and HAN_CHAR.match(text, i + 1, end):
            separator = i
        elif hard_break.fullmatch(char) and not (char == "'" and _literal_apostrophe(text, pairs, i, end)):
            # 有独立正文的两道分隔符不能用来分解前一个链接里的分号。
            if char == "|" and HAN_CHAR.search(text, i + 1, end):
                return i
            if separator is not None and not _prose_tail(text[i + 1:end]):
                return None
            end = i
            break
    if separator is not None:
        head = HAN_CHAR.match(text, separator + 1, end)
        # 尾部编号和标点可随正文保留。键值、路径及片段分隔符仍按 URL 处理。
        if not PROSE_URL_SYNTAX.search(text, head.end(), end) and _prose_tail(text[head.end():end]):
            return separator


def _bridge_start(text, start, end, pairs, hard_break):
    prose_start = _connector_start(text, start, end, pairs, hard_break)
    if prose_start is not None and prose_start < end:
        return prose_start
    bridge = BRIDGE.match(text[start:end][::-1])
    if not bridge:
        return end
    start = end - bridge.end()
    hard = hard_break.search(text, start, end)
    limit = hard.start() if hard else end
    if list_breaks := list(LIST_BREAK.finditer(text, start, limit)):
        return list_breaks[-1].start()
    if hard:
        return hard.start()
    punct = list(INLINE_BREAK.finditer(text, start, end))
    if punct:
        return punct[-1].start()
    # 没有明确标点时才推断汉字连接文字。
    if text[start - 1] in "=/?#&":
        return end
    if text[start - 1] == "[":
        return end - len("以及") if text.endswith("以及", start, end) else end
    return start


def _note_has_address(text, start, end):
    return (LINK_START.search(text, start, end)
            or any(_address(match) != match[0] for match in ADDRESS.finditer(text, start, end)))


def _note_address(text, start, end, joined_ordinal):
    # 说明探测已确定原文起点。仅在这里允许忽略区间外的编号点号。
    match = ADDRESS.match(text, start, end) or NOTE_ADDRESS.match(text, start, end)
    # 十进制数字和单点可以是地址的一部分。方括号和 IPv6 自身的冒号能确定独立起点。
    if (not match or joined_ordinal and not (match["bracket"] or match["v6"])
            or not _valid_address(text, match, end)):
        return None
    if match.re is NOTE_ADDRESS and match["public"] and text[match.end():match.end() + 1] == ":":
        # 编号后的 IPv6 可能与形似主机和端口的前缀重叠。已有完整地址时采用完整区间。
        label = text.rfind(".", start, match.end("public")) + 1
        ipv6 = NOTE_ADDRESS.match(text, label, end)
        if ipv6 and ipv6["v6"] and _valid_address(text, ipv6, end):
            return ipv6
    return match


def _notes_have_address(text, pairs, start, end, cache):
    checked = []
    found = False
    while start < end and text[start] in "(（" and (close := pairs.get(start, end)) < end:
        key = (start, end)
        if key in cache:
            found = cache[key]
            break
        checked.append(key)
        if _note_has_address(text, start + 1, close):
            found = True
            break
        start = close + 1
        # 尾符和编号可跟在说明后。先辨认独立地址，再消耗它们可能共有的首字符。
        ordinal_dot = -1
        while start < end:
            follower = NOTE_LEAD.match(text, start, end).end()
            found = (bool(LINK_START.match(text, follower, end)
                          or follower in pairs and LINK_START.match(text, follower + 1, end))
                     or _note_address(text, follower, end, follower == ordinal_dot + 1))
            if found:
                break
            char = text[start]
            if not char.isspace() and (char in ENCLOSURES or char in CLOSERS
                                      or category(char)[0] not in "NPS" or not _prose_tail(char)):
                break
            start += 1
            if char.isspace():
                start = SPACE.match(text, start, end).end()
            elif char.isdecimal():
                while start < end and text[start].isdecimal():
                    start += 1
                # 单点紧贴数字可能仍属于同一个地址词，连续点和方括号有独立边界。
                if text[start:start + 1] == ".":
                    ordinal_dot = start
        if found:
            break
    # 多个顶层逗号可以指向同一段连续说明，按原文窗口复用扫描结果。
    cache.update(dict.fromkeys(checked, found))
    return found


def _note_boundary(text, pairs, link_start, start, i, end):
    if text[i] in "，；。、：":
        follower = NOTE_LEAD.match(text, i + 1, end).end()
        match = ADDRESS.match(text, follower, end)
        if text.startswith(MASK, follower, end) or match and _address(match) != match[0]:
            return True
        if follower < end and text[follower] in "(（" and (close := pairs.get(follower, end)) < end:
            return bool(_note_has_address(text, follower + 1, close)
                        or _public_url(text[link_start:i]) and next(_credential_spans(text, pairs, start, i), None) is None)
        return False
    close = pairs.get(i, end)
    if text[i] not in "(（" or close >= end or text[i - 1] in "=?#&":
        return False
    has_address = _note_has_address(text, i + 1, close)
    if (has_address and re.search(r"\s", text[i + 1:close])
            and (close + 1 == end or HARD_BREAK.fullmatch(text[close + 1]))):
        return True
    # 紧贴的括号没有明确分隔时，保留单个敏感 URL 的原区间。
    return (_public_url(text[link_start:i]) and next(_credential_spans(text, pairs, start, i), None) is None
            and (has_address or HAN_CHAR.match(text, i + 1) or not _public_url(text[link_start:close + 1])))


def _note_start(text, pairs, link_start, start, i, end, hard_break, note_cache):
    separated = False
    if separator := NOTE_SEPARATOR.match(text, i, end):
        follower = separator.end()
        notes = _notes_have_address(text, pairs, follower, end, note_cache)
        # 逗号和独立说明共同确定了前项终点，不能倒推到前项的参数或路径内。
        if notes and separator[1] in ",，":
            return i
        if separator[1] != ",":
            separated = (notes or text[i].isspace()
                         or LINK_START.match(text, NOTE_LEAD.match(text, follower, end).end(), end))
    if not separated and not _note_boundary(text, pairs, link_start, start, i, end):
        return None
    # 未闭合的外围符号不能证明外部说明从前面的分号开始。
    opener = link_start - 1
    if text[opener:link_start] in ENCLOSURES and opener not in pairs:
        return i
    if hard_break.fullmatch(text[i]) and i not in pairs:
        boundary = _connector_start(text, start, i, pairs, hard_break)
        if boundary is not None:
            return boundary
    return i


def _url_limit(text, pairs, link_start, start, parent, note_cache):
    close = pairs.get(link_start - 1)
    if close is not None:
        for i in _top_level(pairs, start, close, include_openers=True):
            if (note := _note_start(text, pairs, link_start, start, i, close, PAIRED_BREAK, note_cache)) is not None:
                return note, "note"
            if i not in pairs and (QUOTED_BREAK.fullmatch(text[i]) or SCHEME.match(text, i, close)):
                break
        else:
            return close, "enclosed"
    limit = pairs.get(parent, len(text))
    for i in _top_level(pairs, start, limit, include_openers=True):
        if text[i] == "'" and (close is not None and i < close or _literal_apostrophe(text, pairs, i, limit)):
            continue
        if (note := _note_start(text, pairs, link_start, start, i, limit, HARD_BREAK, note_cache)) is not None:
            return note, "note"
        if i not in pairs and HARD_BREAK.fullmatch(text[i]):
            return i, None
    return limit, None


def _link_anchors(text, pairs):
    groups = iter(sorted(pairs.items()))
    group = next(groups, None)
    enclosing = []
    for match in LINK_START.finditer(text):
        pos = match.start()
        while group and group[0] < pos:
            enclosing.append(group)
            group = next(groups, None)
        while enclosing and enclosing[-1][1] < pos:
            enclosing.pop()
        yield match, enclosing[-1][0] if enclosing else -1


def _url_spans(text, pairs, note_cache=None):
    anchors = list(_link_anchors(text, pairs))
    if note_cache is None:
        note_cache = {}
    skip_until = 0
    for index, (anchor, parent) in enumerate(anchors):
        start = anchor.start()
        if start < skip_until or anchor[0] == MASK:
            continue
        end, boundary_kind = _url_limit(text, pairs, start, anchor.end(), parent, note_cache)
        # 圈定的单链接到闭合符为止，说明的明确边界之前仍可能已有独立链接。
        if boundary_kind != "enclosed":
            opener = ENCLOSURES.get(text[start - 1:start])
            hard_break = PAIRED_BREAK if start - 1 in pairs else HARD_BREAK
            following = text[end:end + 1]
            uncertain = opener and (start - 1 not in pairs or following in CLOSERS and following != opener)
            previous = anchor
            for next_index in range(index + 1, len(anchors)):
                later, parent = anchors[next_index]
                target = later.start()
                if start < parent < end:
                    continue
                if target >= end and (boundary_kind == "note" or previous.end() >= end):
                    break
                boundary = _bridge_start(text, previous.end(), target, pairs, hard_break)
                is_url = later[0] != MASK
                follows_mask = previous[0] == MASK and previous.end() == target
                separated = boundary < target or is_url and HAN_CHAR.fullmatch(text[target - 1])
                if start < boundary <= end and (separated or follows_mask):
                    if not uncertain or is_url and target <= end:
                        end = target if uncertain else boundary
                        break
                if target >= end:
                    break
                previous = later
        yield start, end, boundary_kind == "enclosed"
        skip_until = end


def _address_url(text, start, end, closers, exact):
    cut = end if exact else _trim_url_tail(text, start, end, closers, ".:,;()")
    # Markdown 的闭合方括号与 URL 中配对的方括号分开。
    if not exact and text[cut - 1] == "]" and "[" not in text[start:cut]:
        cut = _trim_url_tail(text, start, cut, closers, "]")
    value = text[start:end]
    if _public_url(text[start:cut]):
        return value
    return MASK if value.endswith("://") else MASK + text[cut:end]


def _clean_pass(text):
    pairs = _pairs(text)
    closers = set(pairs.values())
    # 通用规则仍能看到完整的引号值和多行密钥；临时分界约束裸键值的作用范围。
    boundary = BOUNDARY
    while boundary in text:
        boundary = "\x1f" + boundary
    parts = []
    start = 0
    note_cache = {}
    spans = list(_url_spans(text, pairs, note_cache))
    for left, right, exact in spans:
        parts.extend((text[start:left], _query_credentials(text, pairs, closers, left, right, exact)))
        if right < len(text) and (exact or not text[right].isspace()):
            parts.append(boundary)
        start = right
    parts.append(text[start:])
    cleaned = redact("".join(parts)).replace(boundary, "")

    # 通用规则可移除原有的分界或露出新链接。按同一规则重新确定结果中的偏移。
    if cleaned != text:
        text = cleaned
        pairs = _pairs(text)
        closers = set(pairs.values())
        note_cache = {}
        spans = _url_spans(text, pairs, note_cache)
    spans = [(left, right, _address_url(text, left, right, closers, exact))
             for left, right, exact in spans]
    # 复用说明扫描认出的精确区间，避开外部点号和已归属 URL 的内容。
    spans.extend((m.start(), m.end(), _address(m)) for m in set(note_cache.values()) if isinstance(m, re.Match))
    parts = []
    start = 0
    for left, right, value in sorted(spans):
        if left < start:
            continue
        parts.extend((ADDRESS.sub(_address, text[start:left]), value))
        start = right
    parts.append(ADDRESS.sub(_address, text[start:]))
    return "".join(parts)


def _clean_text(text):
    # 通用规则可能先遮盖裸值，让原本粘在值里的 scheme 显露出来。每轮只替换原文为占位。
    while (cleaned := _clean_pass(text)) != text:
        text = cleaned
    return text


def _clean(value):
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return value
