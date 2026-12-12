"""OpenAI chat completions <-> Amazon Bedrock Converse / ConverseStream mapping.

Pure functions, no I/O: :func:`openai_to_converse` builds the Converse body,
:func:`converse_to_openai` maps a Converse response back, and
:class:`ConverseStreamMapper` turns decoded ConverseStream events into OpenAI
``chat.completion.chunk`` SSE lines (text, tool-call and reasoning deltas).

Images must already be data URIs (the adapter runs image_inliner first);
remote URLs that could not be inlined are dropped with a text note.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "guardrail_intervened": "content_filter",
    "content_filtered": "content_filter",
}

_IMAGE_FORMATS = {"png": "png", "jpeg": "jpeg", "jpg": "jpeg", "gif": "gif", "webp": "webp"}
_REASONING_BUDGET = {"minimal": 1024, "low": 1024, "medium": 4096, "high": 16384, "xhigh": 32768}


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text"))
    return str(content)


def _image_block(url: str) -> Optional[Dict[str, Any]]:
    if not url.startswith("data:") or ";base64," not in url:
        return None
    meta, b64 = url[5:].split(";base64,", 1)
    fmt = _IMAGE_FORMATS.get(meta.split("/")[-1].lower())
    if not fmt:
        return None
    return {"image": {"format": fmt, "source": {"bytes": b64}}}


def _content_blocks(content: Any) -> List[Dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    blocks: List[Dict[str, Any]] = []
    for part in content if isinstance(content, list) else [content]:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("text", "input_text") and part.get("text"):
            blocks.append({"text": part["text"]})
        elif ptype == "image_url":
            img = part.get("image_url")
            url = img.get("url", "") if isinstance(img, dict) else str(img or "")
            block = _image_block(url)
            blocks.append(block if block else {"text": f"[image not inlined: {url[:80]}]"})
    return blocks


def _tool_result_content(content: Any) -> List[Dict[str, Any]]:
    text = _text_of(content)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            return [{"json": parsed if isinstance(parsed, dict) else {"result": parsed}}]
    except (ValueError, TypeError):
        pass
    return [{"text": text or "(empty)"}]


def _append(messages: List[Dict[str, Any]], role: str, blocks: List[Dict[str, Any]]) -> None:
    """Bedrock wants alternating roles: merge consecutive same-role turns."""
    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": list(blocks)})


def openai_to_converse(body: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Return ``(model_id, converse_body)`` for an OpenAI chat completions body."""
    model = str(body.get("model") or "")
    system: List[Dict[str, Any]] = []
    messages: List[Dict[str, Any]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            text = _text_of(msg.get("content"))
            if text:
                system.append({"text": text})
        elif role == "user":
            _append(messages, "user", _content_blocks(msg.get("content")))
        elif role == "assistant":
            blocks: List[Dict[str, Any]] = []
            reasoning = msg.get("reasoning_content")
            signature = msg.get("reasoning_signature")
            if reasoning and signature:
                blocks.append({"reasoningContent": {"reasoningText": {"text": reasoning, "signature": signature}}})
            blocks.extend(_content_blocks(msg.get("content")))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args = fn.get("arguments") or "{}"
                try:
                    parsed = json.loads(args) if isinstance(args, str) else args
                except ValueError:
                    parsed = {"_raw": args}
                blocks.append({"toolUse": {"toolUseId": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                                           "name": fn.get("name", ""), "input": parsed if isinstance(parsed, dict) else {"value": parsed}}})
            _append(messages, "assistant", blocks)
        elif role == "tool":
            _append(messages, "user", [{"toolResult": {"toolUseId": msg.get("tool_call_id", ""),
                                                       "content": _tool_result_content(msg.get("content")),
                                                       "status": "success"}}])

    out: Dict[str, Any] = {"messages": messages}
    if system:
        out["system"] = system

    inf: Dict[str, Any] = {}
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens")
    if max_tokens:
        inf["maxTokens"] = int(max_tokens)
    if body.get("temperature") is not None:
        inf["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        inf["topP"] = body["top_p"]
    stop = body.get("stop")
    if stop:
        inf["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)
    if inf:
        out["inferenceConfig"] = inf

    extra: Dict[str, Any] = {}
    if body.get("top_k") is not None:
        extra["top_k"] = body["top_k"]
    thinking = body.get("thinking")
    effort = body.get("reasoning_effort")
    if isinstance(thinking, dict):
        extra["thinking"] = thinking
    elif effort and "anthropic." in model and str(effort).lower() in _REASONING_BUDGET:
        extra["thinking"] = {"type": "enabled", "budget_tokens": _REASONING_BUDGET[str(effort).lower()]}
    elif effort and model.startswith("openai.") and str(effort).lower() != "none":
        extra["reasoning_effort"] = str(effort).lower()
    if extra:
        out["additionalModelRequestFields"] = extra

    tools = body.get("tools") or []
    choice = body.get("tool_choice")
    if tools and choice != "none":
        specs = []
        for t in tools:
            fn = t.get("function") if isinstance(t, dict) else None
            if not fn:
                continue
            specs.append({"toolSpec": {"name": fn.get("name", ""),
                                       "description": fn.get("description") or fn.get("name", ""),
                                       "inputSchema": {"json": fn.get("parameters") or {"type": "object", "properties": {}}}}})
        if specs:
            cfg: Dict[str, Any] = {"tools": specs}
            if choice == "required":
                cfg["toolChoice"] = {"any": {}}
            elif isinstance(choice, dict) and (choice.get("function") or {}).get("name"):
                cfg["toolChoice"] = {"tool": {"name": choice["function"]["name"]}}
            elif choice == "auto":
                cfg["toolChoice"] = {"auto": {}}
            out["toolConfig"] = cfg
    return model, out


def _usage(u: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    u = u or {}
    inp, outp = int(u.get("inputTokens") or 0), int(u.get("outputTokens") or 0)
    usage: Dict[str, Any] = {"prompt_tokens": inp, "completion_tokens": outp,
                             "total_tokens": int(u.get("totalTokens") or inp + outp)}
    cached = u.get("cacheReadInputTokens")
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": int(cached)}
    return usage


def converse_to_openai(resp: Dict[str, Any], model: str, created: Optional[int] = None) -> Dict[str, Any]:
    msg = ((resp.get("output") or {}).get("message") or {})
    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    signature = None
    tool_calls: List[Dict[str, Any]] = []
    for block in msg.get("content") or []:
        if "text" in block:
            text_parts.append(block["text"])
        elif "toolUse" in block:
            tu = block["toolUse"]
            tool_calls.append({"id": tu.get("toolUseId"), "type": "function",
                               "function": {"name": tu.get("name", ""),
                                            "arguments": json.dumps(tu.get("input") or {}, separators=(",", ":"))}})
        elif "reasoningContent" in block:
            rt = (block["reasoningContent"] or {}).get("reasoningText") or {}
            if rt.get("text"):
                reasoning_parts.append(rt["text"])
            signature = rt.get("signature") or signature
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) if text_parts or not tool_calls else None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
        if signature:
            message["reasoning_signature"] = signature
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": STOP_REASONS.get(resp.get("stopReason", ""), "stop")}],
        "usage": _usage(resp.get("usage")),
    }


def sse(obj: Any) -> bytes:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode("utf-8")


DONE = b"data: [DONE]\n\n"


class ConverseStreamMapper:
    """Stateful ConverseStream event -> OpenAI SSE chunk mapper."""

    def __init__(self, model: str, include_usage: bool = True) -> None:
        self.model = model
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self.created = int(time.time())
        self.include_usage = include_usage
        self._tool_index: Dict[int, int] = {}
        self.finished = False

    def _chunk(self, delta: Dict[str, Any], finish: Optional[str] = None) -> bytes:
        return sse({"id": self.id, "object": "chat.completion.chunk", "created": self.created,
                    "model": self.model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    def error(self, message: str, etype: str = "upstream_error") -> bytes:
        return sse({"error": {"message": message, "type": etype}})

    def map(self, event_type: str, payload: Dict[str, Any]) -> List[bytes]:
        out: List[bytes] = []
        if event_type == "messageStart":
            out.append(self._chunk({"role": payload.get("role", "assistant"), "content": ""}))
        elif event_type == "contentBlockStart":
            start = payload.get("start") or {}
            tu = start.get("toolUse")
            if tu:
                idx = self._tool_index.setdefault(int(payload.get("contentBlockIndex", 0)), len(self._tool_index))
                out.append(self._chunk({"tool_calls": [{"index": idx, "id": tu.get("toolUseId"), "type": "function",
                                                        "function": {"name": tu.get("name", ""), "arguments": ""}}]}))
        elif event_type == "contentBlockDelta":
            delta = payload.get("delta") or {}
            if "text" in delta:
                out.append(self._chunk({"content": delta["text"]}))
            elif "toolUse" in delta:
                block = int(payload.get("contentBlockIndex", 0))
                idx = self._tool_index.setdefault(block, len(self._tool_index))
                out.append(self._chunk({"tool_calls": [{"index": idx, "function": {"arguments": (delta["toolUse"] or {}).get("input", "")}}]}))
            elif "reasoningContent" in delta:
                rc = delta["reasoningContent"] or {}
                if rc.get("text"):
                    out.append(self._chunk({"reasoning_content": rc["text"]}))
                elif rc.get("signature"):
                    out.append(self._chunk({"reasoning_signature": rc["signature"]}))
        elif event_type == "messageStop":
            self.finished = True
            out.append(self._chunk({}, STOP_REASONS.get(payload.get("stopReason", ""), "stop")))
        elif event_type == "metadata":
            if self.include_usage and payload.get("usage"):
                out.append(sse({"id": self.id, "object": "chat.completion.chunk", "created": self.created,
                                "model": self.model, "choices": [], "usage": _usage(payload.get("usage"))}))
        return out


def openai_error(status: int, message: str, etype: str = "upstream_error") -> Dict[str, Any]:
    return {"error": {"message": message, "type": etype, "code": status}}


def embeddings_request(model: str, texts: List[str], body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """InvokeModel bodies for an embeddings call: one per text for Titan, one batch for Cohere."""
    if model.startswith("cohere.") or ".cohere." in model:
        req: Dict[str, Any] = {"texts": texts, "input_type": body.get("input_type") or "search_document"}
        return [req]
    reqs = []
    for t in texts:
        req = {"inputText": t}
        if body.get("dimensions") and "v2" in model:
            req["dimensions"] = int(body["dimensions"])
        reqs.append(req)
    return reqs


def embeddings_response(model: str, results: List[Dict[str, Any]]) -> Dict[str, Any]:
    vectors: List[List[float]] = []
    tokens = 0
    for r in results:
        if "embedding" in r:
            vectors.append(r["embedding"])
            tokens += int(r.get("inputTextTokenCount") or 0)
        else:
            emb = r.get("embeddings")
            if isinstance(emb, dict):
                emb = emb.get("float") or []
            vectors.extend(emb or [])
    return {"object": "list", "model": model,
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
