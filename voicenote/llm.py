"""大模型调用（会议摘要、教练）。只用标准库，支持两种接口：

- anthropic：Anthropic Messages API
- openai：OpenAI 兼容的 /chat/completions（填 llm_base_url 即可接 DeepSeek、Moonshot、本地 Ollama 等）
"""
import json
import re
import threading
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


class LLMOutOfBudget(LLMTruncated):
    """带“思考”的模型（DeepSeek 推理模型、o 系列、Claude extended thinking……）把输出额度全用在思考上了，
    没有给出（完整的）回答。把 max_tokens 调大再问才有用；把输入拆小往往没用。complete() 会自动调大"""


# 网关 / 接口用文字说明“思考把额度用完了、回复是空的”（比如 WorkBuddy：an empty reply … the whole output spent on reasoning）
_BUDGET_TEXT = re.compile(r"reasoning|thinking|empty (?:reply|response|content|answer)|answered nothing|spent on|cut at (?:its )?length", re.I)
# 接口说 max_tokens 太大了（比如 DeepSeek：the valid range of max_tokens is [1, 8192]）
_TOO_LARGE = re.compile(
    r"(?:max_tokens|max_completion_tokens|max_output_tokens)[^.;\n]{0,80}?"
    r"(?:too large|too big|too high|exceeds?|exceeded|greater than|larger than|maximum allowed|must be (?:<=|less|at most|between)|at most|\d\s*>\s*\d)"
    r"|(?:too large|exceeds?|exceeded|greater than|larger than|valid range of)[^.;\n]{0,40}?(?:max_tokens|max_completion_tokens|max_output_tokens)",
    re.I)


ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_BASE = "https://api.openai.com/v1"
RETRY_STATUS = {429, 500, 502, 503, 504, 529}
RETRY_WAIT = 2   # 重试前等多久（秒，之后每次翻倍）。测试里改成 0
SLOW_FAIL = 20   # 一次请求等了这么多秒才出错：不原样重试


USER_AGENT = None


def _ua() -> str:
    global USER_AGENT
    if USER_AGENT is None:
        from . import __version__
        USER_AGENT = f"VoiceNote/{__version__}"   # 不用默认的 Python-urllib：有的网关会对它限流、拦截或另作处理
    return USER_AGENT


def _post(url: str, headers: dict, body: dict, timeout=300, retries=3) -> dict:
    """发一次 POST。5xx / 429 / 连不上：等一会儿重试（最多 retries 次，429/503 按 Retry-After 等）。
    超时不重试：同样大的请求再等一遍多半还是超时，交给调用方把请求拆小（见 Batch）。
    报错里带上试了几次、请求多大、最后一次等了多久，方便判断是网关超时还是直接拒绝。"""
    data = json.dumps(body).encode("utf-8")
    kb = len(data) / 1024
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": _ua(), **headers})
        t0 = time.time()
        wait = RETRY_WAIT * 2 ** attempt
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            try:
                return json.loads(raw)
            except ValueError:   # 地址指到了普通网页之类：回的不是 JSON
                raise LLMError(f"接口返回的不是 JSON：{raw[:120]!r}", kind="format") from None
        except urllib.error.HTTPError as e:
            detail = _readable(e.read().decode("utf-8", "ignore"))[:400]
            for v in headers.values():   # 有的网关会在报错里原样带回 API key：不能让它进日志、显示在界面上
                secret = v.split()[-1] if v else ""
                if len(secret) >= 8:
                    detail = detail.replace(secret, "***")
            last = LLMError(f"大模型接口返回 HTTP {e.code}：{detail}{_where(attempt, kb, t0)}", status=e.code, kind="http")
            if _BUDGET_TEXT.search(detail) and not _TOO_LARGE.search(detail):
                # 思考把输出额度用完了：原样重试结果一样，交给 complete() 调大 max_tokens
                raise LLMOutOfBudget(str(last), status=e.code, kind="budget") from None
            if e.code not in RETRY_STATUS:
                raise last from None
            if time.time() - t0 > SLOW_FAIL:   # 等了很久才报 5xx：多半是网关自己超时了，同样大的请求重试也一样，交给调用方拆小
                last.attempts, last.req_kb = attempt + 1, round(kb, 1)
                raise last from None
            try:
                if RETRY_WAIT:
                    wait = max(wait, min(float(e.headers.get("Retry-After") or 0), 30))
            except (TypeError, ValueError):
                pass
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", e)
            timeout_ = isinstance(e, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(reason)
            last = LLMError(f"{'等待大模型回复超时' if timeout_ else '连接大模型失败'}：{reason}{_where(attempt, kb, t0)}",
                            kind="timeout" if timeout_ else "connect")
            if timeout_:
                raise last from None
        last.attempts, last.req_kb = attempt + 1, round(kb, 1)
        if attempt < retries - 1 and wait:
            time.sleep(wait)
    raise last


def _readable(body: str) -> str:
    """接口的报错多半是 JSON（中文还被转义成 \\uXXXX）：取出里面的说明文字，看得懂"""
    try:
        obj = json.loads(body)
    except ValueError:
        return body.strip()
    for path in (("error", "message"), ("error",), ("message",), ("detail",), ("msg",)):
        v = obj
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, str) and v.strip():
            kind = obj.get("error", {}).get("type") if isinstance(obj.get("error"), dict) else None
            return f"{v.strip()}" + (f"（{kind}）" if kind else "")
    return json.dumps(obj, ensure_ascii=False)


def _where(attempt: int, kb: float, t0: float) -> str:
    return f"（试了 {attempt + 1} 次；请求 {kb:.0f} KB；最后一次 {time.time() - t0:.1f} 秒后出错）"


def transient(e) -> bool:
    """这次失败是不是“网关 / 服务暂时出问题”：拆小再试、跳过这一块是有意义的。key 不对、模型名错之类不算"""
    return (isinstance(e, LLMError) and not isinstance(e, LLMNotConfigured)
            and (e.status in RETRY_STATUS or e.kind in ("timeout", "connect")))


class Batch:
    """一份转写稿要分很多块问大模型。某一块失败时，不让整份白做：

    - 回复不是合法 JSON / 被截断：把这一块拆成两半再问，直到只剩一句；
    - 网关 / 服务暂时出错（5xx、429、超时、连不上）：拆成两半再问，最多拆 max_depth 层（请求更小、回复更快，
      不容易被网关超时卡住；只有某几句会触发上游出错时，也能把它们隔离出来，其余照做）；还不行就跳过这一小块，
      记进 failed，接着做后面的；
    - 网关看起来整个不可用时停下，后面的块不再去问、直接记为没做，免得干等：连续 max_streak 块被跳过、
      中间一次都没成功，或者失败的请求累计已经等了 max_fail_secs 秒；
    - key 不对、模型名错之类：直接抛出（拆小也没用）。
    做完调用 finish()：一块都没成功就抛出最后的错误；否则返回没做成的那些块里的元素，由调用方告诉用户。

    run_all() 同时问好几块（见 concurrency）：带思考的模型每块要几十秒，一块一块地问，一小时的会议要十几分钟。"""

    def __init__(self, max_depth=3, max_streak=3, max_fail_secs=180, on_error=None):
        self.max_depth, self.max_streak, self.max_fail_secs, self.on_error = max_depth, max_streak, max_fail_secs, on_error
        self.ok, self.streak, self.fail_secs, self.failed, self.last, self.stopped = 0, 0, 0.0, [], None, False
        self._lock = threading.Lock()   # run_all 并发时，多个线程会同时更新上面这些计数

    def run(self, fn, chunk: list, depth: int = 0) -> list:
        """fn(块) 问一次大模型。返回 [(实际问的那一块, 结果), …]（拆开问时有好几对）"""
        with self._lock:
            if self.stopped:
                self.failed.extend(chunk)
                return []
        t0 = time.time()
        try:
            res = fn(chunk)
        except LLMOutOfBudget:
            # 思考把额度用完、调到上限也不够：拆小没用（每拆一次又要白等一轮思考），整份停下，告诉用户怎么改
            with self._lock:
                self.stopped = True
            raise
        except LLMBadReply as e:
            if len(chunk) >= 2:
                mid = len(chunk) // 2
                return self.run(fn, chunk[:mid], depth + 1) + self.run(fn, chunk[mid:], depth + 1)
            self._skip(chunk, e)
            return []
        except LLMError as e:
            if not transient(e):
                raise
            with self._lock:
                self.fail_secs += time.time() - t0
                over = self.fail_secs > self.max_fail_secs
            if over:
                self._stop(chunk, e, f"出错的请求累计已等了 {self.fail_secs:.0f} 秒")
                return []
            if len(chunk) >= 2 and depth < self.max_depth:
                mid = len(chunk) // 2
                return self.run(fn, chunk[:mid], depth + 1) + self.run(fn, chunk[mid:], depth + 1)
            self._skip(chunk, e)
            with self._lock:
                self.streak += 1
                streak = self.streak
            if streak >= self.max_streak:
                self._stop([], e, f"连续 {streak} 块都失败")
            return []
        with self._lock:
            self.ok += 1
            self.streak = 0
        return [(chunk, res)]

    def run_all(self, fn, chunks: list, concurrency: int = 1, done=None) -> list:
        """问完所有块，返回 [(块, 结果), …]（按块的顺序）。
        先单独问第一块：带思考的模型如果要调大输出额度，第一块就调好了，后面并发的请求直接用够用的额度，
        不会几块同时白白失败一轮。之后最多 concurrency 块同时问。done(已完成块数, 总块数) 每做完一块调用一次。"""
        if not chunks:
            return []
        total = len(chunks)
        results = [None] * total
        finished = [0]
        lock = threading.Lock()

        def one(k):
            results[k] = self.run(fn, chunks[k])
            with lock:
                finished[0] += 1
                n = finished[0]
            if done:
                done(n, total)

        one(0)
        rest = list(range(1, total))
        if concurrency <= 1 or len(rest) <= 1:
            for k in rest:
                one(k)
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(concurrency, len(rest)), thread_name_prefix="voicenote-llm") as ex:
                for f in [ex.submit(one, k) for k in rest]:
                    f.result()   # 有不能处理的错误（key 不对等）就在这里抛出
        return [pair for r in results for pair in (r or [])]

    def _skip(self, chunk, e):
        with self._lock:
            self.failed.extend(chunk)
            self.last = e
        if self.on_error and chunk:
            self.on_error(chunk, e)

    def _stop(self, chunk, e, why):
        with self._lock:
            already = self.stopped
            self.stopped = True
        if not already:
            self._skip(chunk, type(e)(f"大模型接口看起来不可用（{why}），后面的不再尝试。最后一次：{e}", status=e.status, kind=e.kind))
        else:
            self._skip(chunk, e)

    def finish(self) -> list:
        """全部做完后调用。一块都没成功就抛出最后的错误；否则返回没做成的那些块里的元素"""
        if self.failed and self.ok == 0:
            raise self.last
        return list(self.failed)


def review_cfg(cfg) -> dict:
    """AI 核对 / 转写后自动整理用的配置：「AI 核对用的模型」填了就用它（这是机械的活，不带思考的快模型更合适），
    没填就和摘要用同一个模型"""
    m = (cfg.get("llm_review_model") or "").strip()
    return {**cfg, "llm_model": m} if m else cfg


def concurrency(cfg) -> int:
    """同时向大模型发几个请求（设置里的 llm_concurrency，默认 4）"""
    try:
        return max(1, min(int(cfg.get("llm_concurrency") or 4), 16))
    except (TypeError, ValueError):
        return 4


def check_configured(cfg) -> None:
    if not cfg.get("llm_api_key"):
        raise LLMNotConfigured("还没有配置大模型：请在“设置”里填写 llm_api_key（也可用环境变量 ANTHROPIC_API_KEY / OPENAI_API_KEY）")
    if not cfg.get("llm_model"):
        raise LLMNotConfigured("请在“设置”里填写 llm_model")


_BUDGET = {}             # (接口, 地址, 模型) → 已经知道够用的 max_tokens（推理模型往往要比 4096 大得多）
_BUDGET_LOCK = threading.Lock()
_BUDGET_LOADED = [False]
BUDGET_FILE = "llm_budget.json"   # 在配置目录里：重启程序后不用再白白失败一次才调大


def _budget_path():
    from . import config as C
    return C.CONFIG_PATH.parent / BUDGET_FILE


def _load_budget() -> None:
    if _BUDGET_LOADED[0]:
        return
    _BUDGET_LOADED[0] = True
    try:
        for row in json.loads(_budget_path().read_text(encoding="utf-8")):
            _BUDGET.setdefault(tuple(row["key"]), int(row["max_tokens"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass


def _save_budget() -> None:
    try:
        p = _budget_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps([{"key": list(k), "max_tokens": v} for k, v in _BUDGET.items()], ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _budget_key(cfg) -> tuple:
    return (cfg.get("llm_provider", "anthropic"), (cfg.get("llm_base_url") or "").rstrip("/"), cfg.get("llm_model", ""))


def _reported_limit(text: str):
    """网关报错里说的“这次请求的上限”（比如 “the request's limit was 4096 tokens”）"""
    m = re.search(r"limit (?:was|is|of)\s*(\d{2,7})\s*tokens", text, re.I)
    return int(m.group(1)) if m else None


def _cap(cfg) -> int:
    try:
        return max(256, int(cfg.get("llm_max_output_tokens") or 32768))
    except (TypeError, ValueError):
        return 32768


def complete(cfg, system: str, user: str, max_tokens: int = 4096, timeout: float = 300, retries: int = 3,
             escalate: bool = True, grow_on_truncate: bool = False) -> str:
    """发一次请求，返回模型的文本回复。

    带“思考”的模型可能把 max_tokens 全用在思考上、没有回答（LLMOutOfBudget）。这时自动把 max_tokens 调大
    （×4，最多到 llm_max_output_tokens，默认 32768）再问；接口说“max_tokens 太大”时，退到它说的上限再试。
    这个模型够用的额度会记住，后面的请求直接用，不再浪费一次。escalate=False 时不调（测试连接用）。
    grow_on_truncate=True：普通的“回答太长被截断”也这样调大（摘要、教练要一次输出整份 JSON，没法拆小再问）。
    不传时，普通截断直接抛 LLMTruncated，由调用方把输入拆小（整理口语、核对就是这样做的）。"""
    check_configured(cfg)
    key = _budget_key(cfg)
    cap = _cap(cfg)
    with _BUDGET_LOCK:
        _load_budget()
        budget = max(max_tokens, _BUDGET.get(key, 0)) if escalate else max_tokens
    budget = min(budget, max(cap, max_tokens))
    tried_down = False
    while True:
        try:
            return _complete_once(cfg, system, user, budget, timeout, retries)
        except LLMTruncated as e:
            thinking = isinstance(e, LLMOutOfBudget)
            if not escalate or not (thinking or grow_on_truncate):
                raise
            said = _reported_limit(str(e))
            if thinking and said and said < budget:
                # 网关说“这次的上限是 4096”，可我们发的是更大的：网关没理会 max_tokens，调大没用
                raise LLMOutOfBudget(
                    f"网关没有按我们发的 max_tokens={budget}，而是按它自己的 {said} 个 token 截断，模型在思考上就用完了。"
                    f"请在网关（比如 WorkBuddy）那边调大输出上限，或在「设置」里给「AI 核对用的模型」填一个不带思考的模型，"
                    f"或在「附加请求参数」里关掉思考。接口原话：{e}", status=e.status, kind="budget") from e
            if budget >= cap:
                raise LLMOutOfBudget(
                    (f"大模型把 {budget} 个 token 的输出额度都用在了思考上，没有给出完整回答" if thinking
                     else f"回答超过了 {budget} 个 token，被截断了")
                    + f"（已经自动调到上限）。可以在「设置」里调大「最大输出额度」（现在是 {cap}），"
                    f"或换一个不带思考 / 思考少一些的模型。接口原话：{e}", status=e.status, kind="budget") from e
            new = min(budget * (4 if thinking else 2), cap)
            why = "被思考用完了" if thinking else "不够（回答被截断）"
            _note(cfg, f"{key[2]}：{budget} 个 token 的输出额度{why}，自动调到 {new} 再试", new)
            budget = new
        except LLMError as e:
            if budget <= max_tokens or tried_down or not _TOO_LARGE.search(str(e)):
                raise
            # 调大之后，接口说 max_tokens 超出范围：退到它说的最大值（找不到数字就退回上一档）
            nums = [int(n) for n in re.findall(r"\d{3,7}", str(e)) if max_tokens < int(n) < budget]
            tried_down = True
            new = max(nums) if nums else max(max_tokens, budget // 4)
            _note(cfg, f"{key[2]}：接口不接受 max_tokens={budget}，改用 {new}", new)
            cap = budget = new


def _note(cfg, msg: str, budget: int) -> None:
    """调整输出额度时记住新的额度（这个模型后面的请求直接用），并记一笔日志"""
    with _BUDGET_LOCK:
        _load_budget()
        _BUDGET[_budget_key(cfg)] = budget
        _save_budget()
    try:
        from . import activity
        activity.log(cfg, "大模型输出额度", msg)
    except Exception:
        pass


_PROTECTED = {"model", "messages", "system", "max_tokens", "max_completion_tokens", "stream"}


def extra_body(cfg) -> dict:
    """设置里的「附加请求参数」（JSON 对象），原样加进每个请求，比如关掉思考：
    {"thinking": {"type": "disabled"}}、{"enable_thinking": false}、{"reasoning_effort": "low"}（看服务商支持哪种）。
    model / messages / max_tokens 这些由程序决定，不能覆盖"""
    raw = cfg.get("llm_extra_body")
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise LLMNotConfigured("「附加请求参数」不是合法的 JSON") from None
    if not isinstance(raw, dict):
        raise LLMNotConfigured("「附加请求参数」必须是 JSON 对象，比如 {\"thinking\": {\"type\": \"disabled\"}}")
    return {k: v for k, v in raw.items() if k not in _PROTECTED}


def _complete_once(cfg, system: str, user: str, max_tokens: int, timeout: float, retries: int) -> str:
    provider = cfg.get("llm_provider", "anthropic")
    extra = extra_body(cfg)
    key, model = cfg["llm_api_key"], cfg["llm_model"]
    if provider == "anthropic":
        base = (cfg.get("llm_base_url") or "").rstrip("/")
        url = f"{base}/v1/messages" if base else ANTHROPIC_URL
        res = _post(url, {"x-api-key": key, "anthropic-version": "2023-06-01"},
                    {**extra, "model": model, "max_tokens": max_tokens, "system": system,
                     "messages": [{"role": "user", "content": user}]}, timeout, retries)
        if not isinstance(res, dict) or not isinstance(res.get("content"), list):
            raise LLMError(f"无法解析大模型返回：{str(res)[:300]}", kind="format")
        blocks = [b for b in res["content"] if isinstance(b, dict)]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        thought = any(b.get("type") in ("thinking", "redacted_thinking") for b in blocks)
        if res.get("stop_reason") == "max_tokens":
            if thought or not text.strip():
                raise LLMOutOfBudget(f"输出达到 max_tokens={max_tokens}，{'大部分用在了思考上' if thought else '没有回答'}", kind="budget")
            raise LLMTruncated("大模型的输出被截断了（超过 max_tokens）")
    elif provider == "openai":
        base = (cfg.get("llm_base_url") or OPENAI_BASE).rstrip("/")
        body = {**extra, "model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_tokens": max_tokens}   # 不传的话，输出上限由服务商默认（有的只有 4096），长一点的 JSON 会被截断
        try:
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body, timeout, retries)
        except LLMError as e:
            if "max_completion_tokens" not in str(e) or isinstance(e, LLMOutOfBudget):   # 新一代模型要求改用这个参数名
                raise
            body["max_completion_tokens"] = body.pop("max_tokens")
            res = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body, timeout, retries)
        try:
            choice = res["choices"][0]
            msg = choice["message"]
            text = msg.get("content") or ""
            truncated = choice.get("finish_reason") == "length"
        except (KeyError, IndexError, TypeError, AttributeError):
            raise LLMError(f"无法解析大模型返回：{str(res)[:300]}", kind="format") from None
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
        thought = bool(msg.get("reasoning_content") or msg.get("reasoning") or (details.get("reasoning_tokens") or 0) > 0)
        if truncated:
            if thought or not text.strip():
                raise LLMOutOfBudget(f"输出达到 max_tokens={max_tokens}，{'大部分用在了思考上' if thought else '没有回答'}", kind="budget")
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
                        max_tokens=16, timeout=timeout, retries=1, escalate=False)
        out.update(ok=True, reply=text.strip()[:80], message="连接正常，模型有回复")
    except LLMOutOfBudget:   # 带思考的模型：16 个 token 全用在思考上了。接口本身是通的
        out.update(ok=True, message="连接正常。这是带“思考”的模型：测试只给了 16 个 token，全用在思考上，所以没有文字回复。"
                                    "真正使用时，额度不够会自动调大（最多到 llm_max_output_tokens）")
    except (LLMTruncated, LLMEmpty) as e:   # 回复被 16 个 token 的上限截断：接口本身是通的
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


def complete_json(cfg, system: str, user: str, max_tokens: int = 4096, grow_on_truncate: bool = False):
    """要求模型返回 JSON；解析失败时带着错误再问一次"""
    text = complete(cfg, system, user, max_tokens, grow_on_truncate=grow_on_truncate)   # 被截断：见 complete()
    try:
        return extract_json(text)
    except LLMBadReply as first:
        text = complete(cfg, system, user + f"\n\n上一次的回复无法解析（{first}）。只输出一个合法的 JSON 对象，不要任何其他文字。",
                        max_tokens, grow_on_truncate=grow_on_truncate)
        return extract_json(text)
