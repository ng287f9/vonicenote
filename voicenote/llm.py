"""大模型调用（会议摘要、教练）。只用标准库，支持两种接口：

- anthropic：Anthropic Messages API
- openai：OpenAI 兼容的 /chat/completions（填 llm_base_url 即可接 DeepSeek、Moonshot、本地 Ollama 等）
"""
import json
import time
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    pass


class LLMNotConfigured(LLMError):
    pass


class LLMBadReply(LLMError):
    """模型的回复不是合法的 JSON（常见原因：输出被截断）。把输入拆小再试往往有用"""


class LLMTruncated(LLMBadReply):
    """输出被 max_tokens 截断。调用方应该把输入拆小再试，而不是拿残缺的 JSON 去解析"""


ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_BASE = "https://api.openai.com/v1"
RETRY_STATUS = {429, 500, 502, 503, 504, 529}


def _post(url: str, headers: dict, body: dict, timeout=300, retries=3) -> dict:
    data = json.dumps(body).encode("utf-8")
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:400]
            last = LLMError(f"大模型接口返回 HTTP {e.code}：{detail}")
            if e.code not in RETRY_STATUS:
                raise last from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = LLMError(f"连接大模型失败：{getattr(e, 'reason', e)}")
        if attempt < retries - 1:
            time.sleep(2 ** attempt * 2)
    raise last


def check_configured(cfg) -> None:
    if not cfg.get("llm_api_key"):
        raise LLMNotConfigured("还没有配置大模型：请在“设置”里填写 llm_api_key（也可用环境变量 ANTHROPIC_API_KEY / OPENAI_API_KEY）")
    if not cfg.get("llm_model"):
        raise LLMNotConfigured("请在“设置”里填写 llm_model")


def complete(cfg, system: str, user: str, max_tokens: int = 4096) -> str:
    """发一次请求，返回模型的文本回复"""
    check_configured(cfg)
    provider = cfg.get("llm_provider", "anthropic")
    key, model = cfg["llm_api_key"], cfg["llm_model"]
    if provider == "anthropic":
        base = (cfg.get("llm_base_url") or "").rstrip("/")
        url = f"{base}/v1/messages" if base else ANTHROPIC_URL
        res = _post(url, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                    {"model": model, "max_tokens": max_tokens, "system": system,
                     "messages": [{"role": "user", "content": user}]})
        text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
        if res.get("stop_reason") == "max_tokens":
            raise LLMTruncated("大模型的输出被截断了（超过 max_tokens）")
    elif provider == "openai":
        base = (cfg.get("llm_base_url") or OPENAI_BASE).rstrip("/")
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_tokens": max_tokens}   # 不传的话，输出上限由服务商默认（有的只有 4096），长一点的 JSON 会被截断
        try:
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body)
        except LLMError as e:
            if "max_completion_tokens" not in str(e):   # 新一代模型要求改用这个参数名
                raise
            body["max_completion_tokens"] = body.pop("max_tokens")
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body)
        try:
            text = res["choices"][0]["message"]["content"] or ""
            truncated = res["choices"][0].get("finish_reason") == "length"
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"无法解析大模型返回：{str(res)[:300]}") from None
        if truncated:
            raise LLMTruncated("大模型的输出被截断了（超过 max_tokens）")
    else:
        raise LLMNotConfigured(f"未知的 llm_provider：{provider}（可选：anthropic / openai）")
    if not text.strip():
        raise LLMError("大模型返回了空内容")
    return text


def extract_json(text: str):
    """从模型回复里取出 JSON（容忍 ```json 围栏和前后多余的话）"""
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        s = s.rsplit("```", 1)[0]
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        raise LLMBadReply("大模型没有返回 JSON")
    try:
        return json.loads(s[i:j + 1])
    except ValueError as e:
        raise LLMBadReply(f"大模型返回的 JSON 无法解析：{e}") from None


def complete_json(cfg, system: str, user: str, max_tokens: int = 4096):
    """要求模型返回 JSON；解析失败时带着错误再问一次"""
    text = complete(cfg, system, user, max_tokens)   # 被截断会直接抛 LLMTruncated，不重试（重试结果一样）
    try:
        return extract_json(text)
    except LLMBadReply as first:
        text = complete(cfg, system, user + f"\n\n上一次的回复无法解析（{first}）。只输出一个合法的 JSON 对象，不要任何其他文字。",
                        max_tokens)
        return extract_json(text)
