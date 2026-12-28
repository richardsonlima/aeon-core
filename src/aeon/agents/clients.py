"""Minimal HTTP clients for LLM provider APIs, standard library only.

They mirror the call shape of the official SDKs (``client.chat.completions.create`` and
``client.messages.create``) and return plain dicts, so the adapters and
:class:`aeon.agents.Agent` treat them like the SDK objects. Use the official SDKs instead
whenever you can install them; these exist so the core install can reach a model with no
third-party package.

``OpenAICompatible`` speaks the Chat Completions API, which OpenAI, OpenRouter, Groq,
Together, vLLM, LM Studio and Ollama (``http://localhost:11434/v1``) all serve.
``AnthropicClient`` speaks the Anthropic Messages API.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Generator, Iterator, Mapping
from typing import Any
from urllib.parse import urlparse

__all__ = ["AnthropicClient", "EventStream", "OpenAICompatible", "ProviderError"]

DEFAULT_TIMEOUT = 120.0
OPENROUTER_URL = "https://openrouter.ai/api/v1"


class ProviderError(RuntimeError):
    """The provider answered with an error, or could not be reached.

    Attributes:
        status: HTTP status code, or ``None`` when no response arrived.
        body: The start of the response body, for diagnosis. Never holds the API key.
    """

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _check_url(url: str) -> str:
    scheme = urlparse(url).scheme
    if scheme not in ("http", "https"):
        raise ValueError(f"base_url must be http:// or https://, got {url!r}")
    return url.rstrip("/")


def _open(url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float) -> Any:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - scheme checked by _check_url
        url, data=data, method="POST", headers={"content-type": "application/json", **headers}
    )
    try:
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        detail = " ".join(body.split())[:200]
        raise ProviderError(f"{url} returned HTTP {exc.code}: {detail}", exc.code, body) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(f"could not reach {url}: {reason}") from None


class EventStream:
    """A streamed reply: iterate it for the decoded JSON of each Server-Sent Event.

    The connection is open from the moment the request returns, so an HTTP error is
    raised by ``create`` itself, not while reading. ``close()`` (or leaving a ``with``
    block) drops the connection; reading to the end closes it too.

    Raises:
        ProviderError: While iterating, when the connection fails, a chunk is not JSON,
            or the provider sends an ``error`` event.
    """

    def __init__(self, response: Any, url: str) -> None:
        self._response = response
        self._url = url
        self._events = self._read()

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return self._events

    def __next__(self) -> dict[str, Any]:
        return next(self._events)

    def __enter__(self) -> EventStream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Drop the connection."""
        self._events.close()
        self._response.close()

    def _read(self) -> Generator[dict[str, Any], None, None]:
        data: list[str] = []
        try:
            for raw in self._response:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("data:"):
                    data.append(line[5:].lstrip())
                    continue
                if line or not data:  # comments (": keep-alive"), event: and id: lines
                    continue
                text, data = "\n".join(data), []
                if text == "[DONE]":
                    return
                yield self._decode(text)
            if data and data != ["[DONE]"]:
                yield self._decode("\n".join(data))
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise ProviderError(f"stream from {self._url} broke: {reason!r}") from None
        finally:
            self._response.close()

    def _decode(self, text: str) -> dict[str, Any]:
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            raise ProviderError(
                f"{self._url} sent a chunk that is not JSON", body=text[:500]
            ) from None
        if not isinstance(value, dict):
            raise ProviderError(f"{self._url} sent a chunk that is not a JSON object")
        if value.get("type") == "error" or value.get("error"):
            err = value.get("error")
            msg = err.get("message", err) if isinstance(err, dict) else err
            status = err.get("code") if isinstance(err, dict) else None
            raise ProviderError(
                f"{self._url} stream error: {msg}",
                status if isinstance(status, int) else None,
                text[:500],
            )
        return value


def post_json(
    url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float
) -> dict[str, Any]:
    """POST ``payload`` as JSON and decode the JSON reply.

    Raises:
        ProviderError: On an HTTP error status, a network error or a non-JSON reply.
    """
    try:
        with _open(url, payload, headers, timeout) as resp:
            raw = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(f"could not reach {url}: {reason}") from None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProviderError(
            f"{url} did not return JSON", body=raw[:500].decode("utf-8", "replace")
        ) from None
    if not isinstance(value, dict):
        raise ProviderError(f"{url} returned JSON that is not an object")
    return value


class _Endpoint:
    def __init__(self, url: str, headers: dict[str, str], timeout: float) -> None:
        self._url = url
        self._headers = headers
        self._timeout = timeout

    def create(self, **request: Any) -> Any:
        """Send one request. Keyword arguments are the API's request fields.

        Returns the decoded reply, or with ``stream=True`` an :class:`EventStream`.
        """
        body = {k: v for k, v in request.items() if v is not None}
        if body.get("stream"):
            headers = {**self._headers, "accept": "text/event-stream"}
            return EventStream(_open(self._url, body, headers, self._timeout), self._url)
        return post_json(self._url, body, self._headers, self._timeout)


class _Chat:
    def __init__(self, completions: _Endpoint) -> None:
        self.completions = completions


class OpenAICompatible:
    """Client for any Chat Completions endpoint.

    Args:
        base_url: The API root, for example ``https://api.openai.com/v1``,
            ``https://openrouter.ai/api/v1`` or ``http://localhost:11434/v1``.
        api_key: Bearer token. Defaults to ``$OPENAI_API_KEY``; local servers such as
            Ollama need none.
        timeout: Seconds per request.
        headers: Extra headers, for example OpenRouter's ``HTTP-Referer``.

    Example:
        >>> client = OpenAICompatible("http://localhost:11434/v1")  # doctest: +SKIP
        >>> client.chat.completions.create(model="qwen2.5:3b", messages=[...])  # doctest: +SKIP
    """

    def __init__(
        self,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.base_url = _check_url(base_url)
        key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY")
        hdrs = dict(headers or {})
        if key:
            hdrs["authorization"] = f"Bearer {key}"
        self.chat = _Chat(_Endpoint(f"{self.base_url}/chat/completions", hdrs, timeout))

    @classmethod
    def openrouter(
        cls, api_key: str | None = None, *, timeout: float = DEFAULT_TIMEOUT
    ) -> OpenAICompatible:
        """A client for OpenRouter. The key defaults to ``$OPENROUTER_API_KEY``.

        Raises:
            ValueError: When no API key is given or set in the environment.
        """
        key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ValueError("no API key: pass api_key or set OPENROUTER_API_KEY")
        return cls(OPENROUTER_URL, key, timeout=timeout, headers={"x-title": "aeon-core"})

    def __repr__(self) -> str:
        return f"OpenAICompatible({self.base_url!r})"


class AnthropicClient:
    """Client for the Anthropic Messages API.

    Args:
        api_key: Defaults to ``$ANTHROPIC_API_KEY``.
        base_url: The API root.
        version: Value of the ``anthropic-version`` header.
        timeout: Seconds per request.
        headers: Extra headers. Gateways that serve the Messages API with bearer auth,
            such as OpenRouter (``base_url="https://openrouter.ai/api"``), need
            ``{"authorization": f"Bearer {key}"}``.

    Raises:
        ValueError: When no API key is given or set in the environment.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = "https://api.anthropic.com",
        version: str = "2023-06-01",
        timeout: float = DEFAULT_TIMEOUT,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise ValueError("no API key: pass api_key or set ANTHROPIC_API_KEY")
        self.base_url = _check_url(base_url)
        hdrs = {"x-api-key": key, "anthropic-version": version, **(headers or {})}
        self.messages = _Endpoint(f"{self.base_url}/v1/messages", hdrs, timeout)

    def __repr__(self) -> str:
        return f"AnthropicClient({self.base_url!r})"
