"""Opt-in Ollama model settings, load state and preloading."""
import http.client
import json
import time
import urllib.request


def _call(ep, path, timeout, data=None):
    req = urllib.request.Request(ep["base_url"] + path, data=json.dumps(data).encode() if data else None,
                                 headers={"Authorization": "Bearer " + ep["api_key"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.load(response)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Ollama {path} failed: {exc}") from exc
    if not isinstance(result, dict) or result.get("error"):
        raise RuntimeError(f"Ollama {path} returned an error or invalid response")
    return result


def server_info(ep, model, timeout):
    try:
        running = _call(ep, "/api/ps", timeout)["models"]
        details = _call(ep, "/api/show", timeout, {"model": model})
        loaded = next((m for m in running if model in (m.get("name"), m.get("model"))), None)
        params = {}
        for line in (details.get("parameters") or "").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0] in ("temperature", "top_p", "top_k", "num_ctx"):
                key, value = fields
                params[key] = int(value) if key in ("top_k", "num_ctx") else float(value)
        metadata = details.get("model_info") or {}
        architecture = metadata.get("general.architecture")
        configured = params.pop("num_ctx", None)
        context = (loaded or {}).get("context_length") or configured or metadata.get(f"{architecture}.context_length")
        if context is not None and (type(context) is not int or context <= 0):
            raise ValueError("invalid context length")
        return {"model_loaded": loaded is not None, "model_context_window": context,
                "model_sampling": params, "force_sampling": False, "max_requests": None,
                "load_estimate_seconds": 0, "size_vram": (loaded or {}).get("size_vram")}
    except (RuntimeError, KeyError, ValueError, TypeError, AttributeError) as exc:
        return {"error": f"Cannot read Ollama model settings: {exc}"}


def preload(ep, model, timeout):
    start = time.monotonic()
    result = _call(ep, "/api/generate", timeout, {"model": model, "stream": False})
    if not result.get("done"):
        raise RuntimeError("Ollama did not confirm the model load")
    return round(time.monotonic() - start, 1)


def suggestions(cfg, ep, info):
    context = info["model_context_window"]
    if context and context < cfg["context_tokens"]:
        return [f"Ollama reports a {context}-token window. Increase the server context or lower context_tokens."]
    return []
