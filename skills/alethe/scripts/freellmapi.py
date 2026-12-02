"""FreeLLMAPI proposal worker for Alethe's custom CLI adapter."""

import argparse
import json
import os
import sys
import errno
import socket
import sqlite3
from contextlib import closing
from datetime import date
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_OUTPUT = 2048
EXCLUDED_MODEL_WORDS = ("ocr", "embed", "tts", "whisper", "image", "vision")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def config_paths(env: Mapping[str, str], platform: str = sys.platform) -> List[Path]:
    paths = []
    if env.get("ALETHE_FREELLMAPI_CONFIG"):
        paths.append(Path(env["ALETHE_FREELLMAPI_CONFIG"]))
    home = Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())
    if platform == "win32":
        root = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
    elif platform == "darwin":
        root = home / "Library" / "Application Support"
    else:
        root = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else home / ".config"
    paths.append(root / "FreeLLMAPI" / "config.json")
    return paths


def db_path_for(config: Path) -> Path:
    return config.parent / "freeapi.db"


def http_status(url: str, timeout: float = 3) -> Optional[int]:
    try:
        opener = build_opener(ProxyHandler({}), NoRedirects())
        with opener.open(url, timeout=timeout) as response:
            return response.status
    except HTTPError as error:
        status = error.code
        error.close()
        return status
    except (OSError, HTTPException, ValueError):
        return None


def detect(env: Mapping[str, str], paths: Optional[Sequence[Path]] = None,
           probe: Callable[[str], Optional[int]] = http_status) -> Dict[str, Any]:
    base_url = env.get("FREELLMAPI_BASE_URL", "").strip() or None
    installed = False
    db_path = None
    for config in config_paths(env) if paths is None else paths:
        config = Path(config)
        try:
            if not config.is_file():
                continue
            installed = True
            candidate_db = db_path_for(config)
            if db_path is None and candidate_db.is_file():
                db_path = str(candidate_db)
            data = json.loads(config.read_text(encoding="utf-8"))
            port = data.get("port") if isinstance(data, dict) else None
            if type(port) is not int or not 1 <= port <= 65535:
                continue
            base_url = base_url or f"http://127.0.0.1:{port}/v1"
            db_path = str(candidate_db) if candidate_db.is_file() else None
            break
        except (OSError, ValueError):
            continue
    running = False
    if base_url:
        try:
            completion_url(base_url)
            running = probe(base_url.rstrip("/") + "/models") in (200, 401)
        except (OSError, HTTPException, ValueError):
            pass
    return {"installed": installed, "running": running, "baseUrl": base_url,
            "hasKey": bool(env.get("FREELLMAPI_API_KEY", "").strip()), "dbPath": db_path}


def catalog(db_path: Path) -> List[Dict[str, Any]]:
    try:
        # as_uri escapes spaces, '?' and '#' in app paths; mode=ro never creates a DB.
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=0)) as db:
            rows = db.execute("SELECT model_id, platform, intelligence_rank, context_window, tpd_limit "
                              "FROM models WHERE enabled = 1").fetchall()
        return [dict(zip(("model", "platform", "rank", "context", "tpd"), row)) for row in rows]
    except (OSError, ValueError, sqlite3.Error):
        return []


def tokens_today(db_path: Path, today: str) -> Dict[str, int]:
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=0)) as db:
            rows = db.execute("SELECT model_id, SUM(tokens) FROM rate_limit_usage "
                              "WHERE kind = 'tokens' AND substr(created_at, 1, ?) = ? GROUP BY model_id",
                              (len(today), today)).fetchall()
        return {model: int(tokens) for model, tokens in rows}
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {}


def rank_logical(logical: Sequence[Mapping[str, Any]],
                 db_models: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Attach upstream ranks and the quota source without changing API routing IDs."""
    def normalized(name):
        name = name.lower()
        if name.endswith(":free"):
            name = name[:-5]
        return name.rsplit("/", 1)[-1]

    ranked = []
    for model in logical:
        candidate = dict(model, rank=10**6, tpd=0)
        name = normalized(model["model"])
        matches = []
        for row in db_models:
            if not isinstance(row.get("model"), str):
                continue
            db_name = normalized(row["model"])
            if db_name == name or db_name.startswith((name + "-", name + ":")):
                try:
                    matches.append((int(row["rank"]), row))
                except (KeyError, ValueError, TypeError, OverflowError):
                    continue
        if matches:
            rank, best = min(matches, key=lambda item: item[0])
            candidate.update(rank=rank, tpd=best.get("tpd", 0), usage_model=best["model"])
        ranked.append(candidate)
    return ranked


def choose_models(input_tokens: int, max_output: int, models: Sequence[Mapping[str, Any]],
                  used_today: Mapping[str, int], limit: int = 3) -> List[Dict[str, Any]]:
    candidates = []
    for model in models:
        name = model.get("model")
        if not isinstance(name, str) or not name.strip():
            continue
        lower = name.lower()
        if (lower in {"auto", "fusion", "kilo-auto", "free-router"}
                or lower.startswith(("claude-", "gpt-4"))
                or any(word in lower for word in EXCLUDED_MODEL_WORDS)):
            continue
        try:
            context = int(model["context"])
            rank = int(model["rank"])
            tpd = int(model.get("tpd") or 0)
            used = int(used_today.get(model.get("usage_model", name), 0))
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if context < 2 * (input_tokens + max_output) or (tpd > 0 and used >= tpd):
            continue
        candidate = dict(model)
        candidate.update(context=context, rank=rank, tpd=tpd)
        candidates.append((rank, used, candidate))
    return [item[2] for item in sorted(candidates, key=lambda item: item[:2])[:max(0, limit)]]


def choose_model(input_tokens: int, max_output: int, models: Sequence[Mapping[str, Any]],
                 used_today: Mapping[str, int]) -> Optional[Dict[str, Any]]:
    candidates = choose_models(input_tokens, max_output, models, used_today, limit=1)
    return candidates[0] if candidates else None


def logical_models(base_url: str, key: str, timeout: float = 5) -> List[dict]:
    """Return available logical IDs with a context window verified by the API."""
    return [{"model": row["model"], "context": row["context"]}
            for row in http_catalog(base_url, key, timeout)]


def http_catalog(base_url, key, timeout=5):
    """Read available API models; retain catalog fields for existing callers."""
    try:
        completion_url(base_url)
        request = Request(base_url.rstrip("/") + "/models?available=true",
                          headers={"Authorization": "Bearer " + key})
        opener = build_opener(ProxyHandler({}), NoRedirects())
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            return []
        data = json.loads(body)
        rows = data.get("data", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            return []
        models = []
        for row in rows:
            if not isinstance(row, dict) or row.get("available") is not True:
                continue
            name = row.get("id")
            context = row.get("context_window")
            if type(context) is not int:
                context = row.get("context_length")
            if not isinstance(name, str) or not name.strip() or type(context) is not int:
                continue
            models.append({"model": name, "platform": row.get("platform"),
                 "rank": row.get("intelligence_rank", row.get("rank", sys.maxsize)),
                 "context": context, "tpd": row.get("tpd_limit", row.get("tpd", 0))})
        return models
    except HTTPError as error:
        error.close()
        return []
    except (OSError, HTTPException, ValueError, TypeError):
        return []


def plan_choice(detected, key, input_tokens, max_output, today) -> Optional[dict]:
    """Prefer logical models for a future plan-time provider integration."""
    db = Path(detected["dbPath"]) if detected.get("dbPath") else None
    models = catalog(db) if db is not None else []
    used = tokens_today(db, today) if db is not None else {}
    logical = logical_models(detected["baseUrl"], key) if detected.get("baseUrl") else []
    return choose_model(input_tokens, max_output, rank_logical(logical, models) if logical else models, used)


TIMEOUT_ERRNOS = {errno.ETIMEDOUT, 10060}


def is_timeout(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (TimeoutError, socket.timeout)):
            return True
        if isinstance(error, OSError) and (error.errno in TIMEOUT_ERRNOS or getattr(error, "winerror", None) == 10060):
            return True
        if "timed out" in str(error).lower():
            return True
        error = error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else (
            error.__cause__ or error.__context__)
    return False


def completion_url(base_url):
    parsed = urlsplit(base_url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname
        or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.rstrip("/").endswith("/v1")
    ):
        raise ValueError("Set a FreeLLMAPI /v1 base URL using HTTPS or loopback HTTP.")
    return parsed._replace(path=parsed.path.rstrip("/") + "/chat/completions").geturl()


def proposal_event(data):
    choice = data["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError("FreeLLMAPI returned an incomplete proposal.")
    content = choice["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("FreeLLMAPI returned an empty proposal.")
    event = {"type": "result", "result": content}
    usage = data.get("usage")
    if isinstance(usage, dict):
        counts = {"input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens")}
        if all(type(count) is int and count >= 0 for count in counts.values()):
            event["usage"] = counts
            details = usage.get("prompt_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            if type(cached) is int and 0 <= cached <= counts["input_tokens"]:
                counts["cached_input_tokens"] = cached
    return event


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-context", action="store_true", required=True)
    parser.add_argument("--input-tokens", type=int, required=True, help="Estimated input for the full request.")
    parser.add_argument("--context-tokens", type=int, help="Context window verified for the configured model.")
    parser.add_argument("--max-output-tokens", type=int, default=DEFAULT_MAX_OUTPUT)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    if min(args.input_tokens, args.max_output_tokens, args.timeout) < 1 or (
            args.context_tokens is not None and args.context_tokens < 1):
        parser.error("Token limits and timeout must be positive.")
    if args.context_tokens is not None and args.input_tokens + args.max_output_tokens > args.context_tokens:
        parser.error("Estimated input and requested output exceed the configured model context.")

    key = os.environ.get("FREELLMAPI_API_KEY", "").strip()
    model = os.environ.get("FREELLMAPI_MODEL", "").strip()
    base_url = os.environ.get("FREELLMAPI_BASE_URL", "").strip()
    if not key:
        parser.error("Set FREELLMAPI_API_KEY, FREELLMAPI_MODEL and FREELLMAPI_BASE_URL.")
    candidates = [{"model": model, "context": args.context_tokens}]
    needs_catalog = not model or args.context_tokens is None
    if needs_catalog or not base_url:
        detected = detect(os.environ)
        base_url = base_url or detected["baseUrl"]
    if needs_catalog:
        db_path = Path(detected["dbPath"]) if detected["dbPath"] else None
        models = catalog(db_path) if db_path is not None else []
        used = tokens_today(db_path, date.today().isoformat()) if db_path is not None else {}
        logical = logical_models(base_url, key) if base_url and (not model or not models) else []
        if logical and not model:
            models = rank_logical(logical, models)
        elif not models:
            models = rank_logical(logical, [])
        eligible = [item for item in models if item["model"] == model] if model else models
        candidates = choose_models(args.input_tokens, args.max_output_tokens, eligible, used,
                                   limit=1 if model else 3)
        if not candidates:
            contexts = []
            for item in eligible:
                try:
                    contexts.append(int(item["context"]))
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
            print("No FreeLLMAPI model fits this brief "
                  f"(estimated input: {args.input_tokens} tokens; "
                  f"largest available context: {max(contexts, default=0)} tokens)", file=sys.stderr)
            return 1
        model = candidates[0]["model"]
    if not base_url:
        parser.error("Set FREELLMAPI_BASE_URL or open the FreeLLMAPI app with a configured port.")
    if model.lower() in {"auto", "fusion"} or model.lower().startswith(("auto:", "fusion:")):
        parser.error("Select an explicit model with a verified context window.")
    try:
        url = completion_url(base_url)
    except ValueError:
        parser.error("Set a FreeLLMAPI /v1 base URL using HTTPS or loopback HTTP.")

    task = sys.stdin.buffer.read().decode("utf-8")
    if not task.strip():
        parser.error("Provide the approved brief through stdin.")
    for index, candidate in enumerate(candidates):
        request = Request(
            url,
            data=json.dumps({
                "model": candidate["model"],
                "messages": [{"role": "user", "content": task}],
                "stream": False,
                "max_tokens": args.max_output_tokens,
            }).encode("utf-8"),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        try:
            opener = build_opener(ProxyHandler({}), NoRedirects())
            with opener.open(request, timeout=args.timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("FreeLLMAPI response exceeded the size limit.")
            event = proposal_event(json.loads(body))
            break
        except HTTPError as error:
            code = error.code
            error.close()
            if code in {503, 429, 502, 504, 500} and index + 1 < len(candidates):
                continue
            print(f"FreeLLMAPI HTTP {code}", file=sys.stderr)
            return 1
        except (OSError, HTTPException) as error:
            # A hung model is as unavailable as a 503: try the next candidate.
            if is_timeout(error) and index + 1 < len(candidates):
                continue
            # Windows may surface read timeouts as URLError or WinError 10060.
            print("FreeLLMAPI request timed out" if is_timeout(error)
                  else "FreeLLMAPI connection failed", file=sys.stderr)
            return 1
        except (ValueError, KeyError, IndexError, TypeError):
            print("FreeLLMAPI returned an invalid, incomplete or oversized proposal", file=sys.stderr)
            return 1

    print(json.dumps(event))
    return 0


if __name__ == "__main__":
    sys.exit(main())
