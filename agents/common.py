"""Shared configuration helpers and the Claude API wrapper (same wrapper as job-scout-agent)."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parent.parent


def coerce(value: Any, schema: dict) -> Any:
    """Repair a common model slip: a nested array or object sent as a JSON string. Applied recursively."""
    kind = schema.get("type")
    if kind in ("array", "object") and isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        if (kind == "array" and isinstance(parsed, list)) or (kind == "object" and isinstance(parsed, dict)):
            value = parsed
    if kind == "array" and isinstance(value, list):
        return [coerce(v, schema.get("items", {})) for v in value]
    if kind == "object" and isinstance(value, dict):
        props = schema.get("properties", {})
        return {k: coerce(v, props.get(k, {})) for k, v in value.items()}
    if kind == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def schema_errors(value: Any, schema: dict, limit: int = 5) -> list[str]:
    """Readable schema violations, at most `limit`."""
    from jsonschema import Draft202012Validator
    out = []
    for err in sorted(Draft202012Validator(schema).iter_errors(value), key=lambda e: list(e.path)):
        where = "/".join(str(p) for p in err.path) or "(root)"
        out.append(f"{where}: {err.message[:200]}")
        if len(out) >= limit:
            break
    return out
log = logging.getLogger("venture-scout")


def load_yaml(rel: str) -> dict:
    with open(ROOT / rel, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_config() -> dict:
    return load_yaml("config.yaml")


def load_sources() -> dict:
    return load_yaml("sources.yaml")


def load_founder() -> dict:
    return load_yaml("profile/founder.yaml")


def env(name: str, required: bool = True) -> str | None:
    value = os.environ.get(name)
    if required and not value:
        raise RuntimeError(f"Missing environment variable {name}")
    return value


class LLM:
    """Thin wrapper over the Claude Messages API that always returns structured JSON.

    Structured output is obtained by forcing a single tool call whose input_schema is the
    desired JSON schema. Pass `fake` (a callable) in tests to avoid network calls.
    """

    def __init__(self, fake: Callable[..., dict] | None = None, client: Any = None):
        self.fake = fake
        self.client = client
        self._auto_only: set[str] = set()   # models that reject a forced tool_choice
        self.usage: dict[str, dict[str, int]] = {}   # per model: tokens and web searches, for the cost line
        if fake is None and client is None:
            import anthropic
            self.client = anthropic.Anthropic(api_key=env("ANTHROPIC_API_KEY"))

    def _track(self, model: str, resp: Any) -> None:
        u = getattr(resp, "usage", None)
        if u is None:
            return
        t = self.usage.setdefault(model, {"calls": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0,
                                          "web_searches": 0})
        t["calls"] += 1
        t["input"] += getattr(u, "input_tokens", 0) or 0
        t["output"] += getattr(u, "output_tokens", 0) or 0
        t["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        t["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        stu = getattr(u, "server_tool_use", None)
        t["web_searches"] += (getattr(stu, "web_search_requests", 0) or 0) if stu else 0

    def cost(self, pricing: dict) -> dict:
        """Cost of this run from the tracked usage. pricing: USD per million tokens per model, plus
        web_search_usd_per_1000 and usd_to_aud."""
        per_model, usd = {}, 0.0
        for model, t in self.usage.items():
            p = pricing.get("models", {}).get(model, {"input": 0, "output": 0})
            c = (t["input"] * p["input"] + t["output"] * p["output"] + t["cache_write"] * p["input"] * 1.25
                 + t["cache_read"] * p["input"] * 0.1) / 1e6 + t["web_searches"] * pricing.get("web_search_usd_per_1000", 10) / 1000
            per_model[model] = {**t, "usd": round(c, 4)}
            usd += c
        return {"usd": round(usd, 3), "aud": round(usd * pricing.get("usd_to_aud", 1.0), 3), "per_model": per_model}

    @staticmethod
    def _rejects_forced_tool(exc: Exception) -> bool:
        return getattr(exc, "status_code", None) == 400 and "tool_choice" in str(exc)

    def structured(self, *, model: str, system: str, user: str, schema: dict, name: str,
                   max_tokens: int = 4000, server_tools: list | None = None) -> dict:
        if self.fake is not None:
            return self.fake(name=name, system=system, user=user, schema=schema)

        result_tool = {"name": name, "description": "Return the final result.", "input_schema": schema}
        tools = list(server_tools or []) + [result_tool]
        system = f"{system}\n\nAlways finish by calling the {name} tool exactly once with your final answer."
        messages = [{"role": "user", "content": user}]
        forced, auto = {"type": "tool", "name": name}, {"type": "auto"}
        choice = forced if (not server_tools and model not in self._auto_only) else auto
        seen: list = []   # every assistant block, for the salvage call
        for attempt in range(8):  # server tools (web search) may pause; continue a few times
            try:
                resp = self._call(model=model, max_tokens=max_tokens, system=system, tools=tools,
                                  tool_choice=choice, messages=messages)
            except Exception as exc:
                # Some models (for example with built-in extended thinking) only accept tool_choice auto.
                if choice is forced and self._rejects_forced_tool(exc):
                    self._auto_only.add(model)
                    choice = auto
                    continue
                raise
            self._track(model, resp)
            seen.extend(resp.content)
            missing: list[str] = []
            own = [b for b in resp.content if getattr(b, "type", "") == "tool_use" and b.name == name]
            for block in own:
                result = coerce(dict(block.input), schema)
                missing = schema_errors(result, schema)
                if not missing and resp.stop_reason != "max_tokens":
                    return result
            log.warning("%s attempt %d: stop=%s blocks=%s missing=%s", name, attempt + 1, resp.stop_reason,
                        [getattr(b, "type", "?") for b in resp.content], missing)
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "pause_turn":
                continue
            truncated = resp.stop_reason == "max_tokens"
            if truncated:
                max_tokens = min(max_tokens * 2, 32000)
            ask = (f"Your answer was cut off by the length limit. Call {name} again, complete, with fewer and "
                   f"shorter entries." if truncated else
                   f"Invalid result: {'; '.join(missing)}. Call {name} again with the complete result. Every list "
                   f"must be a real JSON array of objects, never a string." if missing
                   else f"Now call the {name} tool with your final answer. Do not search again.")
            if own:   # a tool call must be answered before the next user turn
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": own[-1].id, "is_error": True, "content": ask}]})
            else:
                messages.append({"role": "user", "content": ask})
            choice = forced if model not in self._auto_only else auto
        if server_tools:
            return self._salvage(model=model, system=system, user=user, schema=schema, name=name, blocks=seen)
        raise RuntimeError(f"Model did not return {name}")

    def _call(self, **kw):
        """Stream the request (the SDK requires it for long, high max_tokens calls) and return the final message.
        Clients without streaming (test doubles) fall back to a plain create."""
        stream = getattr(self.client.messages, "stream", None)
        if stream is None:
            return self.client.messages.create(**kw)
        with stream(**kw) as s:
            return s.get_final_message()

    def _salvage(self, *, model: str, system: str, user: str, schema: dict, name: str, blocks: list) -> dict:
        """Last resort after web search rounds that never produced the result: a fresh call without server
        tools, given the search hits (title, url, age) and any text the model wrote along the way."""
        hits, notes = [], []
        for b in blocks:
            kind = getattr(b, "type", "")
            if kind == "web_search_tool_result" and isinstance(getattr(b, "content", None), list):
                hits += [{"title": getattr(r, "title", ""), "url": getattr(r, "url", ""),
                          "age": getattr(r, "page_age", "") or ""} for r in b.content]
            elif kind == "text" and getattr(b, "text", "").strip():
                notes.append(b.text.strip())
        uniq = list({h["url"]: h for h in hits if h["url"]}.values())
        log.warning("%s: salvaging from %d search results", name, len(uniq))
        if not uniq:
            raise RuntimeError(f"Model did not return {name}")
        prompt = (f"{user}\n\nThe web searches are already done. Build the answer only from these results and "
                  f"notes; do not invent anything that is not in them.\n\nSEARCH RESULTS\n{dumps(uniq[:80])}\n\n"
                  f"NOTES WRITTEN DURING THE SEARCH\n" + "\n\n".join(notes)[-12000:])
        return self.structured(model=model, system=system, user=prompt, schema=schema, name=name,
                               max_tokens=16000)


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)
