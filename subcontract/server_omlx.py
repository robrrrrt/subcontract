"""oMLX adapter, used when an endpoint sets server = "omlx" and server_admin = true.

oMLX (https://github.com/jundot/omlx) exposes its settings over HTTP. With the server's main API key (sub keys
are refused by the admin API) subcontract reads, and never changes:
- the scheduler's max concurrent requests, which caps and seeds the adaptive request limit;
- the model's own sampling settings (temperature, top_p, top_k), applied where the endpoint sets none;
- the model's context window, load state, idle unload (TTL) and the memory left beyond loaded models;
and it loads the model before a job, so a cold load doesn't count against the worker's time.
suggestions() turns what it read into advice for `ready`; changing oMLX's settings is left to its owner.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SAMPLING_KEYS = ("temperature", "top_p", "top_k")
GB = 1 << 30


def memory_guard(body):
    """Recognize oMLX's prefill refusal without copying arbitrary error bodies into job metadata."""
    if b"omlx prefill memory guard rejected" not in body.lower():
        return None
    message = "oMLX prefill memory guard rejected the prompt"
    sizes = re.search(rb"require ~?([\d.]+ GB).*?prefill limit is ([\d.]+ GB)", body, re.I)
    if sizes:
        message += f" (peak {sizes[1].decode()}, limit {sizes[2].decode()})"
    return message


def _call(ep, path, timeout, method="GET"):
    req = urllib.request.Request(ep["base_url"] + path, method=method, data=b"" if method == "POST" else None,
                                 headers={"Authorization": "Bearer " + ep["api_key"]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _model_entry(listing, model):
    return next((m for m in listing.get("models", []) if m.get("id") == model), None)


def server_info(ep, model, timeout):
    """What oMLX says about itself and the model. Returns {"error": ...} if the admin API refuses the key."""
    try:
        status = _call(ep, "/v1/models/status", timeout)
        admin = _call(ep, "/admin/api/global-settings", timeout)
        models = _call(ep, "/admin/api/models", timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"error": "the oMLX admin API refused the key; server_admin needs oMLX's main API key"}
        return {"error": f"oMLX admin API returned HTTP {e.code}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"error": f"oMLX admin API unavailable: {getattr(e, 'reason', e)}"}
    entry = _model_entry(status, model) or {}
    settings = (_model_entry(models, model) or {}).get("settings") or {}
    ceiling, used = status.get("final_ceiling"), status.get("current_model_memory")
    size = entry.get("resident_estimated_size") or entry.get("estimated_size") or 0
    loaded = bool(entry.get("loaded"))
    free = ceiling - used - (0 if loaded else size) if ceiling and used is not None else None
    per_gb = status.get("load_seconds_per_gb_estimate")
    return {
        "max_requests": (admin.get("scheduler") or {}).get("max_concurrent_requests"),
        "model_loaded": loaded,
        "model_pinned": bool(entry.get("pinned")),
        "model_ttl_seconds": settings.get("ttl_seconds"),
        "model_context_window": entry.get("max_context_window"),
        "model_sampling": {k: settings[k] for k in SAMPLING_KEYS if settings.get(k) not in (None, 0)},
        "force_sampling": bool(settings.get("force_sampling")),
        "memory_ceiling_gb": round(ceiling / GB, 1) if ceiling else None,
        "model_size_gb": round(size / GB, 1) if size else None,
        "memory_available_gb": round((ceiling - used) / GB, 1) if free is not None else None,
        "fits_beside_loaded": free >= 0 if free is not None and size and not loaded else None,
        "memory_free_gb": round(free / GB, 1) if free is not None else None,
        "load_estimate_seconds": round(size / GB * per_gb) if per_gb and size and not loaded else 0,
    }


def preload(ep, model, timeout):
    """Load the model now (oMLX would on the first request); returns the seconds it took."""
    t0 = time.time()
    try:
        _call(ep, f"/v1/models/{urllib.parse.quote(model, safe='')}/load", timeout, method="POST")
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode(errors="replace")
        raise RuntimeError(f"oMLX could not load {model} (HTTP {e.code}): {detail}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"oMLX did not finish loading {model}: {getattr(e, 'reason', e)}")
    return round(time.time() - t0, 1)


def suggestions(cfg, ep, info):
    """Advice on oMLX settings, from server_info(); subcontract changes none of them."""
    out = []
    server = info.get("max_requests")
    jobs = cfg["max_concurrent"]
    if server and jobs > server:
        out.append(f"oMLX runs at most {server} requests at once (Max Concurrent Requests) and max_concurrent is "
                   f"{jobs}: jobs beyond {server} wait their turn in the gateway. Raise the oMLX setting if memory "
                   f"allows, or lower max_concurrent.")
    elif server and server > jobs and jobs < 8:
        out.append(f"oMLX allows {server} requests at once but max_concurrent is {jobs}: raise max_concurrent "
                   f"(up to {min(server, 8)}) to run more jobs in parallel.")
    window = info.get("model_context_window")
    if window and window < cfg["context_tokens"]:
        out.append(f"The model's context window in oMLX is {window} tokens, below context_tokens "
                   f"{cfg['context_tokens']}: workers compact at 80% of {window}. Raise it in the model's oMLX "
                   f"settings if memory allows.")
    if info.get("force_sampling") and ep.get("sampling"):
        out.append(f"oMLX forces the model's own sampling, so this endpoint's {', '.join(ep['sampling'])} "
                   f"are ignored: turn off Force Sampling in oMLX, or set the values there.")
    ttl = info.get("model_ttl_seconds")
    if ttl and not info.get("model_pinned"):
        out.append(f"oMLX unloads the model after {ttl} s idle: pin it or raise its TTL to avoid reloads "
                   f"between jobs.")
    free = info.get("memory_free_gb")
    if free is not None and free >= 0 and info.get("fits_beside_loaded") is not False:
        parallel = min(jobs, server or jobs)
        if free < 2 * parallel:
            out.append(f"Only {free} GB of oMLX's memory ceiling is left beyond the loaded models for "
                       f"{parallel} parallel contexts: lower context_tokens or max_concurrent, unload other "
                       f"models, or raise the GPU memory limit.")
    return out
