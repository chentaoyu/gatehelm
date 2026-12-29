"""审查快照的事实核对。只用平台已采集的映射，字段契约见 review_eligibility。

身份依据来自现有路由、兜底、轻模型和停用目录。先核对有序的前缀、家族、型号线、版本与日期，
再使用基础身份归并拼写。可识别的版本及日期硬错误使整个目录补采。异常拼写的格式线索
不能证明身份，仍保留其可能影响的型号线和别名。
省略版本的短名须在包含这些线索的快照中唯一。有独立依据的缩写须与其完整型号一致。
规范会话跨记录出现身份、实采或独立性矛盾时标记会话证据冲突且不附带可信关系，避免阻断合格异族，
但禁止据此推导同族回退或高风险裁决。
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from .models import FALLBACK_CATALOG, SMALL_RE
from .review_policy import FAMILIES
from .routing import CATALOG, DISABLED_MODELS, SMALL_MODELS

type Record = Mapping[str, Any]

KNOWN_MODELS: frozenset[str] = frozenset(
    {
        *DISABLED_MODELS,
        *SMALL_MODELS,
        *(model for tiers in FALLBACK_CATALOG.values() for _, model, _ in tiers.values()),
        *(model for tiers in CATALOG.values() for _, model, _ in tiers.values()),
    }
)
SESSION_CONFLICTS: frozenset[str] = frozenset({"session_identity_conflict", "session_independence_conflict"})
_FAMILY_WORDS = {word: family for family, words in FAMILIES.items() for word in words if word.isalpha()}
_TOOLS = frozenset(tool for tiers in CATALOG.values() for tool, _, _ in tiers.values())
_VENDORS = frozenset({"anthropic", "openai", "google", "xai"})
_FAMILY_MARKERS = frozenset(FAMILIES) | {"chatgpt"}
_PREFIX_WORDS = _TOOLS | _VENDORS | _FAMILY_MARKERS
_PREFIX_PATTERN = "|".join(sorted(_PREFIX_WORDS))
_NUMBERED_PREFIX = re.compile(rf"(?:{_PREFIX_PATTERN})[0-9]+")
_PART_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_ISO_DATE = r"[0-9]{4}-[0-9]+-[0-9]+"
_COMPACT_DATE = r"[0-9]{8}"
_DATE_STAMP = re.compile(rf"(?:^|(?<=-))(?:{_COMPACT_DATE}|{_ISO_DATE})(?=-|$)")
_MARKED_ISO_DATE = re.compile(rf"{_ISO_DATE}(?=[a-z-]|$)")
_TRAILING_COMPACT_DATE = re.compile(rf"-({_COMPACT_DATE})$")
_TRAILING_ISO_DATE = re.compile(rf"-({_ISO_DATE})$")
_MODEL_TOKEN = re.compile(r"([a-z]*)([0-9]*)")
_VERSION_NUMBER = re.compile(r"(v*)([0-9]+)")
_FORMAT_TOKEN = re.compile(r"[a-z]+|[0-9]+")
_VERSION_AFTER_MARKERS = re.compile(r"(?:-v+)*-?[0-9]")
_VERSION = r"[0-9]+(?:-[0-9]+)*"
_LINE_FIRST = re.compile(rf"([a-z]+)(?:-v-?|-?)({_VERSION})")
_VERSION_FIRST = re.compile(rf"(?:v-?)?({_VERSION})-([a-z]+)")
_EXTRA_PREFIX = re.compile(rf"(?:[a-z]+-)+(?:{_LINE_FIRST.pattern}|{_VERSION_FIRST.pattern})")


@dataclass(frozen=True)
class ModelIdentity:
    family: str
    line: str
    version: tuple[int, ...]

    def compact_key(self) -> tuple[str, str, str]:
        # 连写的数字缺少版本边界，不能用来证明两个模型不同。
        return self.family, self.line, "".join(map(str, self.version))


@dataclass(frozen=True)
class ModelName:
    key: str
    identity: ModelIdentity
    dated: bool
    version_first: bool = False


def text(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def timestamp(value: Any) -> bool:
    return type(value) is int and value >= 0


class Incomplete(ValueError):
    """事实缺失或矛盾，不能据此认定没有合格异族。"""


class NameSyntaxError(Incomplete):
    """单条拼写的词位或命名空间证据不足，与目录结构错误分开处理。"""


class CatalogNameError(Incomplete):
    """补采目录中明确引用的异常拼写。"""


def _norm(part: str) -> str:
    return re.sub(r"[-_.\s]+", "-", part)


def _without_date(key: str, version_start: int | None = None) -> str:
    # 先找末尾完整日期，避免前一段四位版本参与匹配。
    suffix = _TRAILING_COMPACT_DATE.search(key) or _TRAILING_ISO_DATE.search(key)
    body = key[:suffix.start()] if suffix else key
    # 已识别的版本起点及其后的版本标记可划出未分隔的日期。
    if _DATE_STAMP.search(body) or (version_start is not None and _date_in_version(body[version_start:])):
        raise Incomplete("date_stamp_ambiguous")
    if suffix:
        try:
            date.fromisoformat(suffix[1])
        except ValueError as exc:
            raise Incomplete("alias_invalid") from exc
    return body


def _date_in_version(version: str) -> bool:
    if _DATE_STAMP.match(version):
        return True
    for marker in _MARKED_DATE_START.finditer(version):
        # 标记划出的 ISO 日期保留完整的日数字，后接字母也不改变其起点。
        digits = version[marker.end():]
        if _DATE_STAMP.match(digits) or _MARKED_ISO_DATE.match(digits):
            return True
    return False


def _check_numbers(body: str, version_span: slice | None = None) -> None:
    """保留格式错误的诊断，版本只从后续完整匹配取得。"""
    parts = ((body, False),)
    if version_span is not None:
        start, end, _ = version_span.indices(len(body))
        parts = ((body[:start], False), (body[start:end], True), (body[end:], False))
    tokens: list[tuple[str, str]] = []
    for part, in_version in parts:
        for token in filter(None, part.split("-")):
            # 已知版本位先读数字，再识别紧贴数字的完整标记词。未知尾词不参与身份判定。
            if in_version:
                if number := _VERSION_NUMBER.match(token):
                    tokens.append(number.groups())
                    if suffix := _VERSION_WORD_MARKER.match(token, number.end()):
                        tokens.append((suffix[1], ""))
                else:
                    marker = _VERSION_WORD_MARKER.match(token)
                    tokens.append((marker[1] if marker else "", ""))
            else:
                match = _MODEL_TOKEN.fullmatch(token)
                if match and (
                    version_span is None or not match[1].strip("v") or _VERSION_WORD_MARKER.fullmatch(match[1])
                ):
                    tokens.append(match.groups())
                else:
                    tokens.append(("", ""))
    marked = has_number = False
    for pos, (word, digits) in enumerate(tokens):
        if word and not word.strip("v"):
            next_word, next_digits = tokens[pos + 1] if pos + 1 < len(tokens) else ("", "")
            next_number = not next_word and next_digits
            if word != "v" or marked or has_number or not (digits or next_number):
                raise Incomplete("version_marker_invalid")
            marked = True
        elif version_span is not None and digits and word.endswith("v"):
            raise Incomplete("version_marker_invalid")
        if digits:
            if len(digits) > 4 or (len(digits) > 1 and digits.startswith("0")):
                raise Incomplete("alias_invalid")
            has_number = True


def _name_parts(name: str) -> tuple[str, ...]:
    return tuple(_norm(part.strip()) for part in re.split(r"[/:]", name.casefold()))


def _name_stem(parts: tuple[str, ...]) -> tuple[str, str, str]:
    if any(not _PART_RE.fullmatch(part) for part in parts):
        raise NameSyntaxError("alias_invalid")
    key = parts[-1]
    words = "-".join(parts).split("-")
    pos = 0
    # 同名工具必须占据第一个明确的命名空间。正文中的同名词只占家族位。
    tools = _TOOLS if len(parts) > 1 and parts[0] == words[0] else _TOOLS - _FAMILY_MARKERS
    for slot in (tools, _VENDORS, _FAMILY_MARKERS):
        if pos < len(words) and words[pos] in slot:
            pos += 1
    stem_words = words[pos:]
    if not stem_words or len(stem_words) > len(key.split("-")) or _PREFIX_WORDS.intersection(stem_words):
        raise NameSyntaxError("alias_conflict" if len(parts) > 1 else "canonical_model_unknown")
    if any(_NUMBERED_PREFIX.match(word) for word in stem_words):
        raise NameSyntaxError("canonical_model_unknown")
    families = {_FAMILY_WORDS[word] for word in words[:pos] if word in _FAMILY_WORDS}
    if len(families) > 1:
        raise NameSyntaxError("alias_conflict")
    return key, next(iter(families), ""), "-".join(stem_words)


def _checked_stem(base: str, misplaced_marker: bool = False, version_span: slice | None = None) -> str:
    version_start = version_span.indices(len(base))[0] if version_span is not None else None
    stem = _without_date(base, version_start)
    if misplaced_marker:
        raise Incomplete("version_marker_invalid")
    _check_numbers(stem, version_span)
    return stem


def _parse_stem(key: str, family: str, base: str, checked: str | None = None) -> ModelName:
    stem = _checked_stem(base) if checked is None else checked
    dated = stem != base
    if match := _LINE_FIRST.fullmatch(stem):
        line, numbers = match.groups()
        return ModelName(key, ModelIdentity(family, line, tuple(map(int, numbers.split("-")))), dated)
    if match := _VERSION_FIRST.fullmatch(stem):
        numbers, line = match.groups()
        return ModelName(key, ModelIdentity(family, line, tuple(map(int, numbers.split("-")))), dated, True)
    return ModelName(key, ModelIdentity(family, stem, ()), dated)


_BUILTIN_NAMES = {model: _parse_stem(*_name_stem(_name_parts(model))) for model in KNOWN_MODELS}
_KNOWN = frozenset(name.identity for name in _BUILTIN_NAMES.values())
# 每条型号线只接受现有目录中的版本位置。无版本线保留带后置版本的语法供冲突核对。
_KNOWN_LAYOUTS = frozenset(
    (name.identity.family, name.identity.line, name.version_first) for name in _BUILTIN_NAMES.values()
)
_DISABLED = frozenset(_BUILTIN_NAMES[model].identity for model in DISABLED_MODELS)
_SMALL = frozenset(_BUILTIN_NAMES[model].identity for model in SMALL_MODELS)
_DISABLED_LINES = frozenset((model.family, model.line) for model in _DISABLED)
_VERIFIED_SHORT = {"g4n": _BUILTIN_NAMES["gemini-4-neon"].identity}
_MODEL_LINES = frozenset(line for _, line, _ in _KNOWN_LAYOUTS)
_UNVERSIONED_LINES = frozenset(model.line for model in _KNOWN if not model.version)
_TRAILING_VERSION_LINES = frozenset(line for _, line, first in _KNOWN_LAYOUTS if not first)
_LEADING_VERSION_LINES = frozenset(line for _, line, first in _KNOWN_LAYOUTS if first)
_LEADING_LINE_WORD = re.compile(rf"(?<=-)v*({'|'.join(sorted(_LEADING_VERSION_LINES))})(?=-|$)")
_TRAILING_LINE_PATTERN = "|".join(sorted(_TRAILING_VERSION_LINES))
_VERSION_WORD_MARKER = re.compile(rf"(?:{_TRAILING_LINE_PATTERN})?(v+)(?![a-z])")
_MARKED_DATE_START = re.compile(rf"(?:^|(?<=-))[0-9]*{_VERSION_WORD_MARKER.pattern}-?(?=[0-9])")


@dataclass(frozen=True)
class _NameFormat:
    stem: str
    extra_digits: bool
    misplaced_marker: bool
    version_span: slice | None = None

    def check(self) -> str:
        return _checked_stem(self.stem, self.misplaced_marker, self.version_span)


def _name_format(part: str, namespace_family: str) -> _NameFormat | None:
    """先定位已知型号线及版本范围，保留原词位供格式校验。"""
    end = prefix_end = 0
    family = ""
    in_prefix = True
    digits = marker = unknown = False
    for token in _FORMAT_TOKEN.finditer(part):
        start = token.start()
        gap = part[end:start]
        if gap not in ("", "-"):
            return None
        end = token.end()
        word = token[0]
        if in_prefix and word in _PREFIX_WORDS and (not start or gap == "-"):
            prefix_end = end
            family = _FAMILY_WORDS.get(word, family)
            continue
        if word.isdigit():
            digits = True
            # 附在前缀词上的数字不占真实前置版本位。
            if in_prefix and prefix_end and start == prefix_end:
                prefix_end = end
            else:
                in_prefix = False
            continue
        # 首个非前缀词锁定前缀边界。后续同形词也保留在原版本范围。
        in_prefix = False
        if not word.strip("v"):
            marker = True
        else:
            line_boundary = not unknown or part[start - 1:start] == "-"
            front = part[prefix_end:start]
            front_has_version = any(_VERSION_NUMBER.match(slot) for slot in front.split("-"))
            trailing = word.rstrip("v")
            glued_marker = trailing != word
            trailing_layout = trailing in _TRAILING_VERSION_LINES and line_boundary and (
                not glued_marker or _VERSION_AFTER_MARKERS.match(part, end)
            )
            line = word.lstrip("v")
            layout_family = family or namespace_family
            if front_has_version and layout_family and (trailing_layout or line in _LEADING_VERSION_LINES):
                # 独立的同族型号确定原始版本范围。夹入的其他型号词不能改变它。
                for slot in _LEADING_LINE_WORD.finditer(part, start):
                    if not _PART_RE.fullmatch(part[start:slot.end()]):
                        break
                    if (layout_family, slot[1], True) in _KNOWN_LAYOUTS:
                        stem_start = start - len(front.lstrip("-"))
                        return _NameFormat(
                            part[stem_start:], False, False, slice(slot.start(1) - stem_start),
                        )
            if trailing_layout:
                if front_has_version and not layout_family and _LEADING_LINE_WORD.search(part, end):
                    unknown = True
                    continue
                return _NameFormat(
                    part[start:], digits and not unknown,
                    marker or glued_marker, slice(len(trailing), None),
                )
            # 越过不透明词时，型号线仍须有独立边界，且前面存在真实版本位。
            if line in _LEADING_VERSION_LINES and line_boundary:
                if unknown:
                    leading = front_has_version and _LEADING_LINE_WORD.match(part, start) is not None
                else:
                    leading = line == word or any(char.isdigit() for char in front)
                if leading:
                    stem = front.lstrip("-") + part[start:]
                    version_end = len(front.lstrip("-")) + len(word) - len(line)
                    return _NameFormat(stem, False, False, slice(version_end))
            # 保留原有的隔离，未识别的型号词不能提供新的身份依据。
            if (
                digits and not marker
                and re.fullmatch(r"(?:[0-9]+-)+", front.removeprefix("-"))
                and _LINE_FIRST.fullmatch(part[start:])
            ):
                return _NameFormat(part[start:], True, False)
            unknown = True
    return None


def _read_name(name: str) -> ModelName:
    parts = _name_parts(name)
    # 损坏的命名空间尾段不能遮蔽前一段已经明确的版本或日期错误。
    namespace_family = ""
    for part in parts[:-1]:
        if layout := _name_format(part, namespace_family):
            layout.check()
        if part in _PREFIX_WORDS:
            namespace_family = _FAMILY_WORDS.get(part, namespace_family)
    layout = _name_format(parts[-1], namespace_family)
    checked = layout.check() if layout else None
    key, family, base = _name_stem(parts)
    if layout and layout.extra_digits:
        raise NameSyntaxError("canonical_model_unknown")
    return _parse_stem(key, family, base, checked if layout and layout.stem == base else None)


def _possible_lines(parts: tuple[str, ...]) -> set[str]:
    """保留各段的型号线线索，只用于限制短名资格。"""
    return set(re.findall(r"[a-z]+", "-".join(parts))) & _MODEL_LINES


def _bounded_scope(parts: tuple[str, ...]) -> bool:
    """只有型号结构完整留在末段时，才可排除其他型号线受影响。"""
    if any(word and word not in _PREFIX_WORDS for part in parts[:-1] for word in part.split("-")):
        return False
    words = parts[-1].split("-")
    start = next((i for i, word in enumerate(words) if word not in _PREFIX_WORDS), len(words))
    stem = "-".join(words[start:])
    if match := _LINE_FIRST.fullmatch(stem):
        return match[1] in _MODEL_LINES
    if match := _VERSION_FIRST.fullmatch(stem):
        return match[2] in _MODEL_LINES
    return stem in _UNVERSIONED_LINES


def _catalog_name(name: str) -> ModelName:
    parsed = _read_name(name)
    if len(_name_parts(name)) > 1 and _EXTRA_PREFIX.fullmatch(parsed.identity.line):
        raise NameSyntaxError("canonical_model_unknown")
    return parsed


def _is_small(model: ModelIdentity) -> bool:
    return model in _SMALL or bool(SMALL_RE.fullmatch(model.line))


def _extends_disabled(model: ModelIdentity) -> bool:
    """停用型号附加未经证实的版本段，不能获得另一份能力资格。"""
    for disabled in _DISABLED:
        if model == disabled or (model.family, model.line) != (disabled.family, disabled.line):
            continue
        steps = min(len(model.version), len(disabled.version))
        disabled_digits = disabled.compact_key()[2]
        if any("".join(map(str, model.version[:end])) == disabled_digits for end in range(1, steps + 1)):
            return True
    return False


def _same_model(name: ModelName, model: ModelIdentity) -> bool:
    seen = name.identity
    return (
        seen.family in ("", model.family)
        and (seen.line, seen.version) == (model.line, model.version)
        and (not seen.version or (model.family, model.line, name.version_first) in _KNOWN_LAYOUTS)
    )


def _short_for(name: ModelName, model: ModelIdentity) -> bool:
    seen = name.identity
    if seen.family not in ("", model.family) or seen.version or name.dated:
        return False
    if seen.line in _VERIFIED_SHORT:
        return _VERIFIED_SHORT[seen.line] == model
    return (
        seen.line == model.line
        and ModelIdentity(model.family, seen.line, ()) not in _KNOWN
        and ((model.family, model.line) not in _DISABLED_LINES or model in _DISABLED)
    )


@dataclass(frozen=True)
class ModelIndex:
    names: dict[str, ModelIdentity]
    canonical: dict[ModelIdentity, str]
    damaged_names: dict[tuple[str, ...], str]
    uncertain_lines: set[str | None]
    uncertain_aliases: set[str]

    @property
    def catalog_issue(self) -> str | None:
        return next(iter(self.damaged_names.values()), None)

    def resolve(self, name: str) -> ModelIdentity:
        if issue := self.damaged_names.get(_name_parts(name)):
            raise CatalogNameError(issue)
        parsed = _read_name(name)
        if (target := self.names.get(parsed.key)) is not None:
            if _same_model(parsed, target):
                return target
            if _short_for(parsed, target):
                if parsed.identity.line in _VERIFIED_SHORT:
                    return target
                if (
                    None not in self.uncertain_lines
                    and target.line not in self.uncertain_lines
                    and parsed.key not in self.uncertain_aliases
                    and not any(
                        other != target and other.line == target.line and parsed.identity.family in ("", other.family)
                        for other in self.canonical
                    )
                ):
                    return target
            raise Incomplete("identity_conflict")
        matches = {model for model in (*_KNOWN, *self.canonical) if _same_model(parsed, model)}
        if len(matches) == 1:
            model = next(iter(matches))
            if model in self.canonical:
                return model
        raise Incomplete("model_unknown")


def index_models(catalog: Record) -> ModelIndex:
    """先核对整个目录的身份，再建别名索引，避免目录顺序影响判定。"""
    if not isinstance(catalog, Mapping) or not catalog:
        raise Incomplete("catalog_missing")
    canonical: dict[ModelIdentity, str] = {}
    damaged_names: dict[tuple[str, ...], str] = {}
    uncertain_lines: set[str | None] = set()
    uncertain_aliases: set[str] = set()

    def quarantine(name: str, issue: str) -> None:
        parts = _name_parts(name)
        damaged_names.setdefault(parts, issue)
        uncertain_lines.update(_possible_lines(parts))
        if not _bounded_scope(parts):
            uncertain_lines.add(None)

    compact: dict[tuple[str, str, str], set[tuple[int, ...]]] = {}
    by_line: dict[tuple[str, str], set[ModelIdentity]] = {}
    catalog_models: dict[str, ModelIdentity | None] = {}
    for known in _KNOWN:
        compact.setdefault(known.compact_key(), set()).add(known.version)
    if any(not text(model) or not isinstance(aliases, list) for model, aliases in catalog.items()):
        raise Incomplete("catalog_invalid")
    if any(not text(alias) for aliases in catalog.values() for alias in aliases):
        raise Incomplete("alias_invalid")
    for model in sorted(catalog):
        try:
            parsed = _catalog_name(model)
        except NameSyntaxError as exc:
            quarantine(model, str(exc))
            catalog_models[model] = None
            continue
        identity = parsed.identity
        line = identity.family, identity.line
        if (*line, parsed.version_first) not in _KNOWN_LAYOUTS or (not identity.version and identity not in _KNOWN):
            raise Incomplete("canonical_model_unknown")
        versions = compact.setdefault(identity.compact_key(), set())
        if identity in canonical or versions - {identity.version}:
            raise Incomplete("catalog_identity_conflict")
        versions.add(identity.version)
        if _extends_disabled(identity):
            raise Incomplete("canonical_model_unknown")
        canonical[identity] = model
        catalog_models[model] = identity
        by_line.setdefault(line, set()).add(identity)

    for identities in by_line.values():
        if any(not model.version for model in identities) and identities - _KNOWN:
            raise Incomplete("catalog_identity_conflict")

    names: dict[str, ModelIdentity] = {}
    for model, identity in catalog_models.items():
        if identity is not None and names.setdefault(_name_parts(model)[-1], identity) != identity:
            raise Incomplete("alias_conflict")
        for name in sorted(catalog[model]):
            try:
                parsed = _catalog_name(name)
            except NameSyntaxError as exc:
                issue = "alias_conflict" if str(exc) == "canonical_model_unknown" else str(exc)
                quarantine(name, issue)
                if identity is not None:
                    uncertain_lines.add(identity.line)
                continue
            if identity is None:
                uncertain_aliases.add(parsed.key)
                uncertain_lines.update(_possible_lines(_name_parts(name)))
                continue
            if not (_same_model(parsed, identity) or _short_for(parsed, identity)):
                raise Incomplete("alias_conflict")
            if names.setdefault(parsed.key, identity) != identity:
                raise Incomplete("alias_conflict")
    return ModelIndex(names, canonical, damaged_names, uncertain_lines, uncertain_aliases)


def identity(row: Record, index: ModelIndex, *, actual: bool = False) -> tuple[ModelIdentity, str]:
    """核对目录、登记、实际采集和可选的声明家族。会话必须为平台规范 ID。"""
    if row.get("trusted") is not True or not text(row.get("session")) or row.get("conflict", False) is not False:
        raise Incomplete("identity_unverified")
    names = [row.get("model")]
    if actual or "actual_model" in row:
        names.append(row.get("actual_model"))
    resolved: set[ModelIdentity] = set()
    unresolved = []
    for name in names:
        if not text(name):
            raise Incomplete("model_unknown")
        try:
            resolved.add(index.resolve(name))
        except CatalogNameError:
            raise
        except Incomplete as exc:
            if str(exc) != "model_unknown":
                raise Incomplete("identity_conflict") from exc
            unresolved.append(name)
    if len(resolved) > 1:
        raise Incomplete("identity_conflict")
    if not resolved:
        raise Incomplete("model_unknown")
    model = next(iter(resolved))
    if row.get("family", model.family) != model.family or any(
        not (_same_model(parsed, model) or _short_for(parsed, model))
        for parsed in map(_read_name, unresolved)
    ):
        raise Incomplete("identity_conflict")
    if unresolved:
        raise Incomplete("model_unknown")
    return model, row["session"]


@dataclass(frozen=True)
class Builders:
    models: frozenset[ModelIdentity]
    families: frozenset[str]
    sessions: frozenset[str]


def participants(ctx: Record, index: ModelIndex) -> Builders:
    rows = ctx.get("builders")
    if not isinstance(rows, list):
        raise Incomplete("builders_missing")
    people = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("kind") not in ("build", "fix"):
            raise Incomplete("builder_kind_unknown")
        if row.get("started") is False:
            continue
        if row.get("started") is not True:
            raise Incomplete("builder_start_unknown")
        people.append(identity(row, index, actual=True))
    if ctx["phase"] == "predict":
        planned = ctx.get("planned_builder")
        if not isinstance(planned, Mapping):
            raise Incomplete("planned_builder_missing")
        people.append(identity(planned, index))
    if not people:
        raise Incomplete("builders_missing")
    models, sessions = zip(*people, strict=True)
    return Builders(frozenset(models), frozenset(model.family for model in models), frozenset(sessions))


def _current(snapshot: Record, now: int) -> bool:
    start, end = snapshot.get("observed_ms"), snapshot.get("expires_ms")
    return timestamp(start) and timestamp(end) and start <= now < end


def check_snapshot(snapshot: Record, now: int) -> None:
    if not isinstance(snapshot, Mapping) or snapshot.get("trusted") is not True:
        raise Incomplete("snapshot_unverified")
    if not _current(snapshot, now):
        raise Incomplete("snapshot_not_current")
    if snapshot.get("conflict", False) is not False or snapshot.get("error"):
        raise Incomplete("snapshot_conflict")
    if not isinstance(snapshot.get("pools"), Mapping) or not isinstance(snapshot.get("candidates"), list):
        raise Incomplete("snapshot_invalid")


def _availability(row: Record, pools: Record, now: int) -> str:
    pool = pools.get(row["pool"])
    if not isinstance(pool, Mapping) or pool.get("conflict", False) is not False or pool.get("error"):
        return "quota_unknown"
    if ("observed_ms" in pool or "expires_ms" in pool) and not _current(pool, now):
        return "quota_unknown"
    if type(pool.get("available")) is not bool or type(row.get("available")) is not bool:
        return "availability_unknown"
    if not row["available"]:
        return "model_unavailable"
    return "" if pool["available"] else "pool_unavailable"


def _relation(model: ModelIdentity, builders: Builders) -> str:
    if model.family not in builders.families:
        return "cross_family"
    return "same_model" if model in builders.models else "same_family"


def _session_audit(rows: list[Record], index: ModelIndex) -> dict[str, list[str]]:
    """按规范会话聚合跨记录身份、实采与独立性，选择前拦截同会话矛盾且不保留可信关系。"""
    grouped: dict[str, list[tuple[tuple[ModelIdentity, str] | None, str | None, bool | None]]] = {}
    for row in rows:
        session = row.get("session")
        if not text(session):
            continue
        try:
            ident: tuple[ModelIdentity, str] | None = identity(row, index)
            err: str | None = None
        except CatalogNameError:
            ident, err = None, "identity_conflict"
        except Incomplete as exc:
            ident, err = None, str(exc)
        indep = row.get("independent") if type(row.get("independent")) is bool else None
        grouped.setdefault(session, []).append((ident, err, indep))

    audit: dict[str, list[str]] = {}
    for session, entries in grouped.items():
        if len(entries) < 2:
            continue
        ok_idents = [ident for ident, _, _ in entries if ident is not None]
        errors = [err for _, err, _ in entries if err is not None]
        models = {ident[0] for ident in ok_idents}
        indeps = {indep for _, _, indep in entries}
        reasons: list[str] = []
        id_bad = len(models) > 1 or (bool(errors) and (bool(ok_idents) or "identity_conflict" in errors))
        if id_bad:
            reasons.append("session_identity_conflict")
        if {True, False} <= indeps:
            reasons.append("session_independence_conflict")
        elif not id_bad and ok_idents and None in indeps:
            reasons.append("qualification_unknown")
        if reasons:
            audit[session] = reasons
    return audit


def inspect_candidates(ctx: Record, index: ModelIndex, builders: Builders) -> list[dict]:
    """保留原始优先级与每项排除理由。unknown 异族与会话证据冲突均不能为同族兜底作证。"""
    snapshot = ctx["snapshot"]
    rows = snapshot["candidates"]
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping) or not text(row.get("id")) or not text(row.get("pool")):
            raise Incomplete("candidate_invalid")
        if row["id"] in seen:
            raise Incomplete("duplicate_candidate")
        seen.add(row["id"])
    audit = _session_audit(rows, index)
    results = []
    for row in rows:
        item = {"id": row["id"], "pool": row["pool"]}
        results.append(item)
        session_reasons = audit.get(row["session"]) if text(row.get("session")) else None
        if session_reasons is not None:
            item.update(status="unknown", reasons=list(session_reasons))
            continue
        try:
            model, session = identity(row, index)
        except Incomplete as exc:
            item.update(status="unknown", reasons=[str(exc)])
            continue
        relation = _relation(model, builders)
        item.update(model=index.canonical[model], family=model.family, relation=relation)
        roles = row.get("roles")
        if (
            not isinstance(roles, list)
            or not all(text(role) for role in roles)
            or any(type(row.get(key)) is not bool for key in ("independent", "capable"))
        ):
            item.update(status="unknown", reasons=["qualification_unknown"])
            continue
        reasons = []
        if session in builders.sessions or not row["independent"]:
            reasons.append("not_independent")
        if "qa" not in roles or ctx["role"] not in roles:
            reasons.append("role_mismatch")
        if not row["capable"] or model in _DISABLED:
            reasons.append("not_capable")
        if ctx["risk"] != "low" and _is_small(model):
            reasons.append("small_model")
        if relation == "same_model" and (len(builders.models) > 1 or ctx["risk"] != "low"):
            reasons.append("participating_model")
        if reasons:
            item.update(status="excluded", reasons=reasons)
        elif why := _availability(row, snapshot["pools"], ctx["now_ms"]):
            item.update(status="unknown" if why.endswith("_unknown") else "excluded", reasons=[why])
        else:
            item.update(status="ready", reasons=[])
    return results
