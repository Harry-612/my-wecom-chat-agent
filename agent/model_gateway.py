from __future__ import annotations

"""Secret-safe TokenHub gateway.

The gateway speaks the OpenAI-compatible TokenHub API. Credentials are read
from environment variables or a restricted env file; they are never included
in exceptions, return values, or log messages.
"""

import json
import os
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = ""
DEFAULT_MODEL = "glm-5.3-flashx"
DEFAULT_VISION_MODEL = "hy-vision-2.0-instruct"
_ALLOWED_MODELS = frozenset((DEFAULT_MODEL, DEFAULT_VISION_MODEL))


class TokenHubError(RuntimeError):
    """A safe, user-facing gateway error without request secrets."""


@dataclass(frozen=True)
class TokenHubConfig:
    api_key: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    vision_model: str = DEFAULT_VISION_MODEL
    timeout: float = 60.0
    max_retries: int = 2
    enabled: bool = True
    human_review_required: bool = True
    allow_wecom_send: bool = False

    def __post_init__(self) -> None:
        if not self.api_key.strip():
            raise ValueError("TokenHub API key is not configured")
        if self.model not in _ALLOWED_MODELS or self.vision_model not in _ALLOWED_MODELS:
            raise ValueError("unsupported TokenHub model")
        if self.enabled and not self.base_url.startswith(("https://", "http://")):
            raise ValueError("TokenHub base URL must use HTTP or HTTPS")
        if self.timeout <= 0 or self.max_retries < 0:
            raise ValueError("invalid TokenHub timeout or retry count")


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TokenHubError(f"unable to read TokenHub env file: {type(exc).__name__}") from exc
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        try:
            parsed = shlex.split(raw, comments=True)
        except ValueError:
            continue
        values[key] = parsed[0] if parsed else ""
    return values


def load_tokenhub_config(credentials: Mapping[str, Any] | None = None, *, environ: Mapping[str, str] | None = None) -> TokenHubConfig:
    """Load gateway settings, with environment taking precedence over JSON."""
    env = dict(os.environ if environ is None else environ)
    file_values: dict[str, str] = {}
    env_path = env.get("TOKENHUB_ENV_FILE")
    if env_path:
        file_values = _read_env_file(Path(env_path).expanduser())
    elif Path("/etc/wecom-agent/tokenhub.env").exists():
        file_values = _read_env_file(Path("/etc/wecom-agent/tokenhub.env"))
    merged = {**file_values, **env}
    section = dict((credentials or {}).get("model_gateway") or {})

    def value(name: str, config_name: str, default: Any = "") -> Any:
        return merged.get(name, section.get(config_name, default))

    # ``api_key_env`` names the environment variable; it is not the key
    # value itself.  Keeping this lookup separate prevents an accidental
    # secret from being treated as an environment-variable name.
    key_name = str(section.get("api_key_env") or "TOKENHUB_API_KEY")
    api_key = merged.get(key_name, "")
    if not api_key and section.get("api_key"):
        api_key = str(section["api_key"])
    return TokenHubConfig(
        api_key=str(api_key),
        base_url=str(value("TOKENHUB_BASE_URL", "base_url", DEFAULT_BASE_URL)).rstrip("/"),
        model=str(value("TOKENHUB_MODEL", "model", DEFAULT_MODEL)),
        vision_model=str(value("TOKENHUB_VISION_MODEL", "vision_model", DEFAULT_VISION_MODEL)),
        timeout=float(value("TOKENHUB_TIMEOUT", "timeout", 60)),
        max_retries=int(value("TOKENHUB_MAX_RETRIES", "max_retries", 2)),
        enabled=str(value("TOKENHUB_ENABLED", "enabled", True)).lower() not in {"0", "false", "no"},
        human_review_required=bool(section.get("human_review_required", True)),
        allow_wecom_send=False,
    )


class TokenHubClient:
    def __init__(self, config: TokenHubConfig):
        self.config = config

    def _request(self, path: str, *, payload: Mapping[str, Any] | None = None, method: str = "GET") -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = Request(self.config.base_url + "/" + path.lstrip("/"), data=body, method=method)
        request.add_header("Authorization", "Bearer " + self.config.api_key)
        request.add_header("Accept", "application/json")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        attempts = self.config.max_retries if method == "GET" else 0
        for attempt in range(attempts + 1):
            try:
                with urlopen(request, timeout=self.config.timeout) as response:
                    raw = response.read()
                result = json.loads(raw.decode("utf-8"))
                if not isinstance(result, dict):
                    raise TokenHubError("TokenHub returned an invalid JSON object")
                return result
            except HTTPError as exc:
                if attempt < attempts and exc.code >= 500:
                    time.sleep(min(2 ** attempt, 4))
                    continue
                raise TokenHubError(f"TokenHub HTTP error {exc.code}") from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt < attempts:
                    time.sleep(min(2 ** attempt, 4))
                    continue
                raise TokenHubError(f"TokenHub connection failed: {type(exc).__name__}") from exc
            except (ValueError, UnicodeError) as exc:
                raise TokenHubError("TokenHub returned invalid JSON") from exc
        raise TokenHubError("TokenHub request failed")

    def list_models(self) -> list[str]:
        data = self._request("models")
        items = data.get("data", [])
        return [str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")]

    def connectivity(self) -> dict[str, Any]:
        models = self.list_models()
        return {"reachable": True, "model_count": len(models), "models": {name: name in models for name in _ALLOWED_MODELS}}

    def chat(self, messages: list[Mapping[str, Any]], *, model: str | None = None, vision: bool = False, **options: Any) -> dict[str, Any]:
        if not self.config.enabled:
            raise TokenHubError("TokenHub model processing is disabled in model_gateway")
        selected = model or (self.config.vision_model if vision else self.config.model)
        if selected not in _ALLOWED_MODELS:
            raise ValueError("unsupported TokenHub model")
        return self._request("chat/completions", method="POST", payload={"model": selected, "messages": messages, **options})
