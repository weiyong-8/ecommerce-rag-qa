"""大模型接入: DeepSeek(OpenAI 兼容接口,可配置切换其他兼容服务)

未配置有效 Key 时自动降级为本地演示模型:
- 基于关键词相关性筛选片段,无关问题回答"未收录"
- 只摘录关键句,避免整段资料堆砌
- 按小字符块 + 延迟输出,实现真正的打字机流式效果
"""
import asyncio
import logging
import re

from app.config import settings

logger = logging.getLogger(__name__)

# 中文停用字(仅用于演示模型的相关性判断)
_STOP = set(
    "的了是在和与及或有一个不没这那我你他她它们个把被让从对为以之而于也都很就都要请什么怎么多少吗呢啊吧请问下呀哦嗯"
)


def _valid_api_key(key: str) -> bool:
    """排除空值、占位符及含非 ASCII 字符的无效 Key(会导致 HTTP 头编码失败)"""
    if not key or not key.isascii():
        return False
    return "请填入" not in key and "your" not in key.lower()


def _ngrams(text: str) -> set[str]:
    """提取中文字符 bigram(去停用字),用于演示模型的相关性判断"""
    chars = [c for c in re.findall(r"[\u4e00-\u9fff]", text) if c not in _STOP]
    return set("".join(pair) for pair in zip(chars, chars[1:]))


class _DemoChunk:
    """与 langchain chunk 兼容的最小对象,chat_service 只读取 .content"""

    def __init__(self, content: str):
        self.content = content


class _DemoChatModel:
    """本地演示模型: 相关性筛选 + 精简摘录 + 打字机流式输出"""

    async def astream(self, messages):
        prompt = ""
        question = ""
        for m in messages:
            content = getattr(m, "content", "")
            if "【用户问题】" in content:
                prompt = content
                question = content.split("【用户问题】", 1)[1].strip()
                break

        # 解析带编号的参考片段
        body = ""
        if "【参考片段】\n" in prompt:
            body = prompt.split("【参考片段】\n", 1)[1].split("【用户问题】", 1)[0]
        parts: list[tuple[str, str]] = []
        for block in re.split(r"\n\n(?=\[\d+\])", body.strip()):
            m = re.match(r"\[(\d+)\]", block)
            if m:
                parts.append((m.group(1), block.strip()))

        # 无实质中文内容(如 "1111"/"asdf") → 直接判定未收录
        q_grams = _ngrams(question)
        if not q_grams:
            async for chunk in self._stream("知识库中暂未收录相关信息,建议联系人工客服。"):
                yield chunk
            return

        # 相关性打分: 在多数片段都出现的词视为通用词并降权
        doc_freq: dict[str, int] = {}
        for _, text in parts:
            for gram in _ngrams(text):
                doc_freq[gram] = doc_freq.get(gram, 0) + 1

        def weight(gram: str) -> float:
            return 0.25 if doc_freq.get(gram, 0) > len(parts) / 2 else 1.0

        scored = []
        for num, text in parts:
            hits = [g for g in q_grams if g in _ngrams(text)]
            scored.append((sum(weight(g) for g in hits), num, text))
        scored.sort(key=lambda item: -item[0])

        top = [item for item in scored if item[0] > 0][:2]
        if not top:
            async for chunk in self._stream("知识库中暂未收录相关信息,建议联系人工客服。"):
                yield chunk
            return

        # 精简回答: 每个片段只摘录正文前 100 字,不再整段堆砌
        lines = ["根据知识库内容,为您找到以下信息:"]
        for _, num, text in top:
            content_lines = [
                line.strip()
                for line in text.split("\n")
                if line.strip() and not line.startswith("[")
            ]
            excerpt = " ".join(content_lines)
            if len(excerpt) > 100:
                excerpt = excerpt[:100] + "…"
            lines.append(f"\n{excerpt} [{num}]")
        lines.append("\n(演示模式: 配置有效 DEEPSEEK_API_KEY 后可获得模型生成的自然回答)")

        async for chunk in self._stream("".join(lines)):
            yield chunk

    @staticmethod
    async def _stream(text: str):
        """按 3 字符小块 + 30ms 延迟输出,模拟 LLM 打字机流式效果"""
        for i in range(0, len(text), 3):
            yield _DemoChunk(text[i : i + 3])
            await asyncio.sleep(0.03)


def get_chat_model(streaming: bool = True):
    """返回支持流式的 ChatOpenAI 实例;Key 无效时返回本地演示模型"""
    if not _valid_api_key(settings.deepseek_api_key):
        logger.warning("DEEPSEEK_API_KEY 未配置或为占位符,当前使用本地演示模型(基于检索片段作答)")
        return _DemoChatModel()

    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=settings.llm_model,
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        temperature=0.3,
        streaming=streaming,
        timeout=60,
    )
