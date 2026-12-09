from collections.abc import Sequence
from typing import Any

import anthropic
from anthropic.types import MessageParam

from stakeout_shared.models.base import Completion, Message, ProviderError, Usage

CONFIG_ERRORS = (
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    anthropic.BadRequestError,
    anthropic.NotFoundError,
    anthropic.CredentialsError,
)


def _param(message: Message) -> MessageParam:
    if message["role"] == "user":
        return {"role": "user", "content": message["content"]}
    return {"role": "assistant", "content": message["content"]}


class AnthropicAdapter:
    def __init__(self, api_key: str | None) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0)

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        params: dict[str, Any] = {}
        if system is not None:
            params["system"] = system
        if schema is not None:
            params["output_config"] = {
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
            }
        chat = [_param(message) for message in messages]
        try:
            response = await self._client.messages.create(
                model=model,
                max_tokens=max_tokens,
                messages=chat,
                **params,
            )
        except CONFIG_ERRORS as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}", config_error=True) from exc
        except anthropic.AnthropicError as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc
        except TypeError as exc:
            # The SDK reports missing credentials as a TypeError when the request is built.
            if "authentication method" not in str(exc):
                raise
            raise ProviderError(f"no Anthropic credentials: {exc}", config_error=True) from exc

        cached = response.usage.cache_read_input_tokens or 0
        usage = Usage(
            input_tokens=response.usage.input_tokens
            + cached
            + (response.usage.cache_creation_input_tokens or 0),
            output_tokens=response.usage.output_tokens,
            cached_input_tokens=cached,
        )
        if response.stop_reason not in ("end_turn", "stop_sequence"):
            raise ProviderError(f"stop_reason {response.stop_reason}", usage=usage)
        text = "".join(block.text for block in response.content if block.type == "text")
        return Completion(text, usage)

    async def aclose(self) -> None:
        await self._client.close()
