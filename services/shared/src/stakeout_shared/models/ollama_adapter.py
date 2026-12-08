from collections.abc import Sequence
from typing import Any

import httpx
import ollama

from stakeout_shared.models.base import Completion, Message, ProviderError, Usage


class OllamaAdapter:
    def __init__(self) -> None:
        self._client = ollama.AsyncClient()

    async def complete(
        self,
        model: str,
        system: str | None,
        messages: Sequence[Message],
        schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> Completion:
        chat: list[dict[str, str]] = [{"role": "system", "content": system}] if system else []
        chat += [{"role": message["role"], "content": message["content"]} for message in messages]
        try:
            response = await self._client.chat(
                model=model, messages=chat, format=schema, options={"num_predict": max_tokens}
            )
        except ollama.ResponseError as exc:
            config_error = 400 <= exc.status_code < 500 and exc.status_code != 429
            raise ProviderError(
                f"ollama {exc.status_code}: {exc.error}", config_error=config_error
            ) from exc
        except (ConnectionError, httpx.HTTPError) as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc

        usage = Usage(
            input_tokens=response.prompt_eval_count or 0,
            output_tokens=response.eval_count or 0,
        )
        if response.done_reason not in (None, "stop"):
            raise ProviderError(f"done_reason {response.done_reason}", usage=usage)
        return Completion(response.message.content or "", usage)

    async def aclose(self) -> None:
        await self._client.close()  # type: ignore[no-untyped-call]
