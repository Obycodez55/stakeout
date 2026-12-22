import httpx

from stakeout_shared.models.base import ProviderError, SpeechSegment, Transcription, wav_seconds

BASE_URL = "https://api.deepgram.com"
CONFIG_STATUSES = {400, 401, 402, 403, 404}
DEFAULT_LANGUAGE = "en"
MULTILINGUAL = "multi"
# Deepgram closes a connection after 5 s idle, which is also httpx's default and how often a
# stream sends a chunk, so without a shorter limit a request can go out as the connection closes.
KEEPALIVE_SECONDS = 3.0


class DeepgramAdapter:
    def __init__(self, api_key: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self._client = (
            httpx.AsyncClient(
                base_url=BASE_URL,
                headers={"Authorization": f"Token {api_key}"},
                transport=transport,
                timeout=30,
                limits=httpx.Limits(keepalive_expiry=KEEPALIVE_SECONDS),
            )
            if api_key
            else None
        )

    async def prepare(self, model: str) -> None:
        pass

    async def transcribe(self, model: str, wav: bytes, prompt: str | None) -> Transcription:
        # Deepgram has no decoding prompt; `keyterm` wants names, not the previous chunk's text.
        if self._client is None:
            raise ProviderError("no Deepgram credentials: set DEEPGRAM_API_KEY", config_error=True)
        name, _, language = model.partition("/")
        language = language or DEFAULT_LANGUAGE
        try:
            response = await self._client.post(
                "/v1/listen",
                params={
                    "model": name,
                    "language": language,
                    "smart_format": "true",
                    "mip_opt_out": "true",
                },
                content=wav,
                headers={"Content-Type": "audio/wav"},
            )
            response.raise_for_status()
            channel = response.json()["results"]["channels"][0]
            text = channel["alternatives"][0]["transcript"]
            languages = channel["alternatives"][0].get("languages") or []
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise ProviderError(
                f"HTTP {status}: {exc.response.text[:500]}",
                config_error=status in CONFIG_STATUSES,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"{type(exc).__name__}: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError(f"unreadable response: {type(exc).__name__}: {exc}") from exc
        detected = next(iter(languages), None) if language == MULTILINGUAL else language
        return Transcription(
            segments=[SpeechSegment(text)] if text else [],
            language=detected,
            audio_seconds=wav_seconds(wav),
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
