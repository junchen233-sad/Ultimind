"""原文证据：句编号、引文规范化、原文子串校验、origin 判定（v0.7 三来源）。

规则：
- 抽取前由程序把片段切成句子并编号（[S1]、[S2]…），模型输出 `evidence_ids: [1, 3]`；
- 证据来源三种：`explicit`（原文明确写出，对应命中句编号的引文）、`inferred`（由原文推断）、
  `external`（模型自带的外部学科知识）；
- `origin` 存 `source | inferred | ai | user`：explicit 命中 → source；推断 → inferred；外部/AI 补充 → ai；
- 标为 explicit/source 但没有一条命中原文的引文时降级（有推断证据 → inferred，否则 ai）并给出 warning。
"""

from __future__ import annotations

import re

from .constants import EVIDENCE_MAX_PER_OWNER, EVIDENCE_QUOTE_MAX_CHARS

_WS = re.compile(r"\s+")
# 规范化时去掉空白与标点（中英文），只保留文字、数字、下划线
_KEEP = re.compile(r"[^0-9a-z_\u4e00-\u9fff]+")
_ORIGINS = ("source", "inferred", "ai", "user")
_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])|\n+")
_SENT_MAX_CHARS = 200


def normalize_text(text: str) -> str:
    """空白 / 标点规范化：小写、全角转半角、去掉空白与标点，用于宽松子串匹配。"""
    s = str(text or "")
    try:
        s = s.replace("　", " ").lower()
    except Exception:
        s = s.lower()
    return _KEEP.sub("", s)


def clean_quote(quote) -> str:
    """引文清洗：折叠空白、去首尾空白、限制长度。"""
    text = _WS.sub(" ", str(quote or "")).strip()
    text = text.strip("「」『』\"'“”‘’")
    if len(text) > EVIDENCE_QUOTE_MAX_CHARS:
        text = text[:EVIDENCE_QUOTE_MAX_CHARS].rstrip()
    return text


def verify_quote(quote: str, source_text: str) -> bool:
    """引文是否在原文中按规范化后精确命中（子串）。"""
    q = normalize_text(quote)
    if not q:
        return False
    return q in normalize_text(source_text)


def split_sentences(text: str) -> list[str]:
    """把文本切成句子（按换行与中英文句末标点），去掉空句与纯标点句，单句过长时再按长度切。"""
    out: list[str] = []
    for raw in _SENT_SPLIT.split(str(text or "")):
        s = _WS.sub(" ", raw).strip()
        if not s:
            continue
        if not normalize_text(s):
            continue
        while len(s) > _SENT_MAX_CHARS:
            cut = s.rfind("，", 0, _SENT_MAX_CHARS)
            if cut < _SENT_MAX_CHARS // 2:
                cut = _SENT_MAX_CHARS
            out.append(s[:cut].strip())
            s = s[cut:].strip()
        if s:
            out.append(s)
    return out


def number_sentences(text: str) -> tuple[str, dict[int, str]]:
    """返回（带 [S#] 编号的文本, {编号: 原句}）。供提示词把句编号交给模型引用。"""
    sentences = split_sentences(text)
    if not sentences:
        return str(text or ""), {}
    mapping = {i + 1: s for i, s in enumerate(sentences)}
    numbered = "\n".join(f"[S{i + 1}] {s}" for i, s in enumerate(sentences))
    return numbered, mapping


def _parse_ids(raw) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (int, float)):
        raw = [raw]
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,，\s]+", raw) if x.strip()]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for item in raw:
        try:
            if isinstance(item, str):
                item = item.strip().lstrip("Ss[").rstrip("]")
            n = int(item)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out


def _find_sentence_id(quote: str, sentences: dict[int, str] | None) -> int | None:
    if not sentences:
        return None
    nq = normalize_text(quote)
    if not nq:
        return None
    for sid, sent in sentences.items():
        if nq in normalize_text(sent):
            return int(sid)
    return None


def normalize_evidence(raw, source_text: str | None = None, sentences: dict[int, str] | None = None,
                       evidence_ids=None) -> list[dict]:
    """把模型 / 用户给的 evidence 规整为 [{quote, verified, source, sentence_ids}]（去重、限长、最多 3 条）。

    - evidence_ids：程序已编号的原文句号，命中即视为 explicit 证据；
    - raw：可含 {quote, source(explicit|inferred|external)}；
    - source_text 不为 None 时按原文子串校验 verified；为 None 时保留传入的 verified（默认 0）。
    """
    items: list[dict] = []
    seen: set[str] = set()

    def add(quote, verified: int, src: str, sids: list[int]) -> None:
        q = clean_quote(quote)
        if not q:
            return
        key = normalize_text(q)
        if not key or key in seen:
            return
        seen.add(key)
        items.append({"quote": q, "verified": 1 if verified else 0, "source": src, "sentence_ids": sids})
        return len(items) >= EVIDENCE_MAX_PER_OWNER

    for sid in _parse_ids(evidence_ids):
        if sentences and sid in sentences:
            if add(sentences[sid][:EVIDENCE_QUOTE_MAX_CHARS], 1, "explicit", [sid]):
                return items
        elif source_text is None:
            continue

    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return items
    for item in raw:
        if isinstance(item, dict):
            quote = item.get("quote")
            verified = item.get("verified")
            src = str(item.get("source") or "").strip().lower()
        else:
            quote = item
            verified = None
            src = ""
        q = clean_quote(quote)
        if not q:
            continue
        sids: list[int] = []
        if source_text is not None:
            ok = 1 if verify_quote(q, source_text) else 0
        else:
            ok = 1 if verified in (1, True, "1", "true") else 0
        found_sid = _find_sentence_id(q, sentences)
        if found_sid is not None:
            ok = 1
            sids = [found_sid]
        if src not in ("explicit", "inferred", "external"):
            src = "explicit" if ok else "external"
        if src == "explicit" and not ok:
            # 声称原文依据但没有命中：按外部补充处理，不丢证据
            src = "external"
        if add(q, ok, src, sids):
            break
    return items


def resolve_origin(raw_origin, evidence: list[dict], *, default: str = "ai") -> tuple[str, list[str]]:
    """判定 origin 并返回 (origin, warnings)。origin 取值：source / inferred / ai / user。"""
    warnings: list[str] = []
    origin = str(raw_origin or "").strip().lower()
    ev_list = evidence or []
    has_verified = any(int(e.get("verified") or 0) == 1 for e in ev_list)
    has_inferred = any(str(e.get("source") or "") == "inferred" for e in ev_list)
    if origin == "user":
        return "user", warnings
    if origin in ("source", "explicit"):
        if has_verified:
            return "source", warnings
        warnings.append("模型标注为原文依据，但引文未在原文中命中，已按推断 / AI 补充处理。")
        return ("inferred" if has_inferred else "ai"), warnings
    if origin == "inferred":
        return "inferred", warnings
    if origin in ("ai", "external"):
        return "ai", warnings
    # 未给出 origin：有已验证引文 → source；有推断证据 → inferred；否则默认
    if has_verified:
        return "source", warnings
    if has_inferred:
        return "inferred", warnings
    return (default if default in _ORIGINS else "ai"), warnings


def attach_evidence(item: dict, source_text: str | None, warnings: list[str], *, label: str = "",
                    sentences: dict[int, str] | None = None) -> dict:
    """就地给 concept / relation 条目附加 evidence 与 origin，并把降级提示写进 warnings。"""
    evidence = normalize_evidence(
        item.get("evidence"), source_text, sentences=sentences, evidence_ids=item.get("evidence_ids")
    )
    origin, notes = resolve_origin(item.get("origin"), evidence, default="ai")
    item["evidence"] = evidence
    item["origin"] = origin
    for note in notes:
        warnings.append(f"{label}{note}" if label else note)
    return item
