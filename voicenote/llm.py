"""大模型调用（会议摘要、教练）。只用标准库，支持两种接口：

- anthropic：Anthropic Messages API
- openai：OpenAI 兼容的 /chat/completions（填 llm_base_url 即可接 DeepSeek、Moonshot、本地 Ollama 等）
"""
import json
import time
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    """status：接口返回的 HTTP 状态码；连不上（地址不对、断网、超时）时为 None，kind 说明是哪一种"""

    def __init__(self, msg, status=None, kind=""):
        super().__init__(msg)
        self.status, self.kind = status, kind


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
                raw = r.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except ValueError:   # 地址指到了普通网页之类：回的不是 JSON
                raise LLMError(f"接口返回的不是 JSON：{raw[:120]!r}", kind="format") from None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:400]
            for v in headers.values():   # 有的网关会在报错里原样带回 API key：不能让它进日志、显示在界面上
                secret = v.split()[-1] if v else ""
                if len(secret) >= 8:
                    detail = detail.replace(secret, "***")
            last = LLMError(f"大模型接口返回 HTTP {e.code}：{detail}", status=e.code, kind="http")
            if e.code not in RETRY_STATUS:
                raise last from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            reason = getattr(e, "reason", e)
            timeout_ = isinstance(e, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(reason)
            last = LLMError(f"连接大模型失败：{reason}", kind="timeout" if timeout_ else "connect")
        if attempt < retries - 1:
            time.sleep(2 ** attempt * 2)
    raise last


def check_configured(cfg) -> None:
    if not cfg.get("llm_api_key"):
        raise LLMNotConfigured("还没有配置大模型：请在“设置”里填写 llm_api_key（也可用环境变量 ANTHROPIC_API_KEY / OPENAI_API_KEY）")
    if not cfg.get("llm_model"):
        raise LLMNotConfigured("请在“设置”里填写 llm_model")


def complete(cfg, system: str, user: str, max_tokens: int = 4096, timeout: float = 300, retries: int = 3) -> str:
    """发一次请求，返回模型的文本回复"""
    check_configured(cfg)
    provider = cfg.get("llm_provider", "anthropic")
    key, model = cfg["llm_api_key"], cfg["llm_model"]
    if provider == "anthropic":
        base = (cfg.get("llm_base_url") or "").rstrip("/")
        url = f"{base}/v1/messages" if base else ANTHROPIC_URL
        res = _post(url, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                    {"model": model, "max_tokens": max_tokens, "system": system,
                     "messages": [{"role": "user", "content": user}]}, timeout, retries)
        if not isinstance(res, dict) or not isinstance(res.get("content"), list):
            raise LLMError(f"无法解析大模型返回：{str(res)[:300]}", kind="format")
        text = "".join(b.get("text", "") for b in res["content"] if isinstance(b, dict) and b.get("type") == "text")
        if res.get("stop_reason") == "max_tokens":
            raise LLMTruncated("大模型的输出被截断了（超过 max_tokens）")
    elif provider == "openai":
        base = (cfg.get("llm_base_url") or OPENAI_BASE).rstrip("/")
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_tokens": max_tokens}   # 不传的话，输出上限由服务商默认（有的只有 4096），长一点的 JSON 会被截断
        try:
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body, timeout, retries)
        except LLMError as e:
            if "max_completion_tokens" not in str(e):   # 新一代模型要求改用这个参数名
                raise
            body["max_completion_tokens"] = body.pop("max_tokens")
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body, timeout, retries)
        try:
            text = res["choices"][0]["message"]["content"] or ""
            truncated = res["choices"][0].get("finish_reason") == "length"
        except (KeyError, IndexError, TypeError, AttributeError):
            raise LLMError(f"无法解析大模型返回：{str(res)[:300]}", kind="format") from None
        if truncated:
            raise LLMTruncated("大模型的输出被截断了（超过 max_tokens）")
    else:
        raise LLMNotConfigured(f"未知的 llm_provider：{provider}（可选：anthropic / openai）")
    if not text.strip():
        raise LLMEmpty("大模型返回了空内容")
    return text


class LLMEmpty(LLMError):
    """接口正常回复了，但没有文字（有的推理模型在输出上限很小时会这样）"""


def endpoint(cfg) -> str:
    """实际请求的地址（给界面显示用）"""
    if cfg.get("llm_provider", "anthropic") == "openai":
        return (cfg.get("llm_base_url") or OPENAI_BASE).rstrip("/") + "/chat/completions"
    base = (cfg.get("llm_base_url") or "").rstrip("/")
    return f"{base}/v1/messages" if base else ANTHROPIC_URL


def _hint(e: LLMError, cfg) -> str:
    """把常见的失败翻译成“该去改哪一项”"""
    st, text = e.status, str(e).lower()
    if isinstance(e, LLMNotConfigured):
        return str(e)
    if e.kind == "format":
        return "接口有回复，但不是大模型接口的格式：请检查「接口地址」，以及「大模型接口」选的是 anthropic 还是 openai"
    if e.kind == "timeout":
        return "等了很久没有回应：接口地址可能不对，或网络 / 代理不通"
    if e.kind == "connect":
        return "连不上接口地址：请检查「接口地址」是否写对（包括 http/https 和端口），以及网络是否通"
    if st in (401, 403):
        return "API key 不对、已失效，或没有使用这个模型的权限"
    if st == 404:
        if "model" in text:
            return "找不到这个模型：请检查「大模型名称」"
        return "找不到接口：请检查「接口地址」（OpenAI 兼容接口通常以 /v1 结尾）和「大模型接口」的类型"
    if st == 400 and "model" in text:
        return "模型名称不被接受：请检查「大模型名称」"
    if st == 429:
        return "请求太频繁或额度用完了：稍后再试，或检查账户余额"
    if st and st >= 500:
        return "服务端出错了：稍后再试"
    return ""


def ping(cfg, timeout: float = 30) -> dict:
    """测试大模型接口能不能用：发一句很短的话，看能不能拿到回复。只试一次、不重试，最多等 timeout 秒。
    返回 {"ok", "message", "hint", "status", "url", "model", "provider", "ms", "reply"}"""
    provider, model = cfg.get("llm_provider", "anthropic"), cfg.get("llm_model", "")
    out = {"provider": provider, "model": model, "url": endpoint(cfg) if provider in ("anthropic", "openai") else "",
           "ok": False, "status": None, "hint": "", "reply": ""}
    t0 = time.time()
    try:
        text = complete(cfg, "You are a connectivity check. Reply with the single word: OK", "ping",
                        max_tokens=16, timeout=timeout, retries=1)
        out.update(ok=True, reply=text.strip()[:80], message="连接正常，模型有回复")
    except (LLMTruncated, LLMEmpty) as e:   # 回复被 16 个 token 的上限截断，或推理模型没来得及输出文字：接口本身是通的
        out.update(ok=True, message=f"连接正常（{e}，测试时只给了很少的输出额度，这是正常的）")
    except LLMError as e:
        out.update(message=str(e), status=e.status, hint=_hint(e, cfg))
    out["ms"] = int((time.time() - t0) * 1000)
    return out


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
