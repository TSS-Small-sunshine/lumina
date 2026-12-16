"""中文优先切块：按句子边界攒块，块间留重叠（RAG 召回质量的第一道闸）。

为什么要自己切，不按固定长度硬切：

* 中文没有空格，硬切会把「第七章 / 第三节」这类标题和正文切散，检索命中了也读不懂；
* 讲义、PPT 导出稿里天然有 ``。！？；`` 与换行，按句子边界切出来的块语义完整，
  引用给用户看时也更像人话；
* 相邻块留 ``overlap`` 字重叠：一句话被切在两块时，至少有一块能拿到完整上下文。

算法（单趟贪心，O(n)）：

1. :func:`normalize_text` 统一换行、压掉行首尾空白与连续空行（PPT/PDF 抽出的大段空白很常见）；
2. 按 ``。！？；!?;…`` 与换行切成**句子单元**（标点留在句尾）；
3. 单元顺序攒进缓冲区，超 ``size`` 就落一块，新块以**上一块尾部 ``overlap`` 字**开头；
4. 单个单元本身超长（比如没有标点的长段落）→ 硬切成长 ``size`` 的片，片间同样留重叠。

不变量：每块长度 ≤ ``size``；块序与正文顺序一致；末尾不留纯空白块。
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_OVERLAP",
    "chunk_text",
    "normalize_text",
]

#: 默认块长（字）。500 字≈中文讲义一屏，检索粒度与上下文长度比较平衡。
DEFAULT_CHUNK_SIZE: Final = 500
#: 默认块间重叠（字）。80 字≈两三句话，够兜住「一句话被切断」的情况。
DEFAULT_OVERLAP: Final = 80

#: 句子边界：中英文句末标点 + 省略号 + 换行（换行属于 PPT/讲义里的天然分段）。
_SENTENCE_END: Final = "。！？；!?;…\n"
#: 句末标点之后切一刀（``(?<=...)`` 是零宽断言，标点留在前一句）。
_SENTENCE_SPLIT: Final = re.compile("(?<=[" + re.escape(_SENTENCE_END) + "])")


def normalize_text(text: str) -> str:
    """统一换行、去行首尾空白、压掉连续空行（≥3 个换行压成 2 个）。

    Args:
        text: 原始文本（可含 ``\r\n``、全角空格、制表符）。

    Returns:
        规整后的文本；空输入返回空串（调用方据此决定「没有正文」）。
    """
    if not text:
        return ""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    unified = unified.replace("\u3000", " ").replace("\xa0", " ").replace("\t", " ")
    lines = [line.strip() for line in unified.split("\n")]
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def _split_units(text: str) -> list[str]:
    """把正文切成句子单元（标点留在句尾），丢掉纯空白单元。

    Args:
        text: 已 :func:`normalize_text` 的正文。

    Returns:
        句子单元列表，按正文顺序；不含空串。
    """
    units = [piece for piece in _SENTENCE_SPLIT.split(text) if piece]
    return [piece for piece in units if piece.strip()]


def _tail(text: str, length: int) -> str:
    """取尾部 ``length`` 个字符（``length <= 0`` 返回空串）。

    Args:
        text: 上一块正文。
        length: 想重叠的字数。

    Returns:
        重叠文本；不足则整块返回，避免短板升级成长度异常。
    """
    return text[-length:] if length > 0 else ""


def chunk_text(
    text: str,
    *,
    size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> list[str]:
    """把正文切成若干检索块（中文优先按句子边界）。

    Args:
        text: 正文（任意长度，可含中英文标点混排）。
        size: 每块最大字数，必须 > 0。
        overlap: 相邻块重叠字数，必须满足 ``0 <= overlap < size``。

    Returns:
        块文本列表（按正文顺序）；没有正文返回空列表。

    Raises:
        ValueError: ``size`` / ``overlap`` 不合法（宁可早失败，也不要切出零长度块）。
    """
    if size < 1:
        raise ValueError(f"size 必须为正整数：{size}")
    if overlap < 0 or overlap >= size:
        raise ValueError(f"overlap 必须满足 0 <= overlap < size：size={size} overlap={overlap}")
    normalized = normalize_text(text)
    if not normalized:
        return []
    chunks: list[str] = []
    buffer = ""
    for unit in _split_units(normalized):
        if len(unit) > size:
            # 超长单元（无标点的长段落）：先落掉缓冲，再按 size 硬切，片间留重叠。
            if buffer:
                chunks.append(buffer)
                buffer = ""
            step = size - overlap
            start = 0
            while len(unit) - start > size:
                chunks.append(unit[start : start + size])
                start += step
            buffer = unit[start:]
            continue
        if not buffer:
            buffer = unit
            continue
        if len(buffer) + len(unit) <= size:
            buffer += unit
            continue
        chunks.append(buffer)
        # 重叠量还要给新单元留位置，否则这一块会超过 size。
        keep = min(overlap, max(size - len(unit), 0))
        buffer = _tail(buffer, keep) + unit
    if buffer.strip():
        chunks.append(buffer)
    # 不做「相邻块去重」：正文里本来就可能重复同一句话（口诀、表格行），
    # 去掉就等于丢资料；而本算法的落块位置保证相邻块不会整块相同。
    return chunks

