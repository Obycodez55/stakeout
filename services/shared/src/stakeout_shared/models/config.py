import tomllib
from dataclasses import dataclass
from decimal import Decimal
from importlib.resources import files
from typing import NamedTuple

from pydantic import BaseModel, Field, model_validator

from stakeout_shared.models.base import Usage

MTOK = Decimal(1_000_000)
SECONDS_PER_MINUTE = Decimal(60)


class ModelConfigError(Exception):
    pass


class ModelRef(NamedTuple):
    provider: str
    model: str

    @classmethod
    def parse(cls, spec: str) -> "ModelRef":
        provider, _, model = spec.strip().partition(":")
        if not provider or not model:
            raise ModelConfigError(f"{spec!r} isn't provider:model")
        return cls(provider, model)

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


class Price(BaseModel):
    input_per_mtok: Decimal | None = Field(default=None, ge=0)
    output_per_mtok: Decimal | None = Field(default=None, ge=0)
    cached_input_per_mtok: Decimal | None = Field(default=None, ge=0)
    audio_per_minute: Decimal | None = Field(default=None, ge=0)
    min_billed_audio_seconds: Decimal = Field(default=Decimal(0), ge=0)
    keyterms_per_minute: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _priced(self) -> "Price":
        tokens = (self.input_per_mtok, self.output_per_mtok)
        if None in tokens and tokens != (None, None):
            raise ValueError("token prices need both input_per_mtok and output_per_mtok")
        if tokens == (None, None) and self.audio_per_minute is None:
            raise ValueError("a price needs token prices or audio_per_minute")
        return self


class RoleConfig(BaseModel):
    timeout_seconds: float = Field(gt=0)


class ModelsFile(BaseModel):
    profiles: dict[str, dict[str, list[str]]]
    roles: dict[str, RoleConfig]
    prices: dict[str, Price] = Field(default_factory=dict)

    def price(self, ref: ModelRef) -> Price | None:
        return self.prices.get(str(ref)) or self.prices.get(ref.provider)


@dataclass(frozen=True)
class RoleChain:
    role: str
    models: tuple[ModelRef, ...]
    timeout_seconds: float


def load_models_file(text: str | None = None) -> ModelsFile:
    if text is None:
        text = files("stakeout_shared.models").joinpath("models.toml").read_text()
    return ModelsFile.model_validate(tomllib.loads(text))


def resolve_roles(
    models_file: ModelsFile, profile: str, overrides: dict[str, str], roles: list[str]
) -> dict[str, RoleChain]:
    if profile not in models_file.profiles:
        known = ", ".join(sorted(models_file.profiles))
        raise ModelConfigError(f"MODELS__PROFILE={profile!r} isn't a profile ({known})")
    specs = models_file.profiles[profile]
    for role in overrides:
        if role not in specs:
            raise ModelConfigError(f"MODELS__ROLES__{role.upper()} names an unknown role")
    chains = {}
    for role in roles:
        if role not in specs or role not in models_file.roles:
            raise ModelConfigError(f"role {role!r} isn't configured in profile {profile!r}")
        listed = overrides[role].split(",") if role in overrides else specs[role]
        refs = tuple(ModelRef.parse(spec) for spec in listed if spec.strip())
        if not refs:
            raise ModelConfigError(f"role {role!r} has no models")
        chains[role] = RoleChain(role, refs, models_file.roles[role].timeout_seconds)
    return chains


def cost_usd(price: Price | None, usage: Usage) -> Decimal | None:
    if price is None:
        return None
    total = Decimal(0)
    if usage.input_tokens or usage.output_tokens or usage.cached_input_tokens:
        if price.input_per_mtok is None or price.output_per_mtok is None:
            return None
        if usage.cached_input_tokens and price.cached_input_per_mtok is None:
            return None
        uncached = usage.input_tokens - usage.cached_input_tokens
        total += (
            uncached * price.input_per_mtok
            + usage.cached_input_tokens * (price.cached_input_per_mtok or Decimal(0))
            + usage.output_tokens * price.output_per_mtok
        ) / MTOK
    if usage.audio_seconds:
        if price.audio_per_minute is None:
            return None
        billed = max(Decimal(str(usage.audio_seconds)), price.min_billed_audio_seconds)
        total += billed * price.audio_per_minute / SECONDS_PER_MINUTE
    if usage.keyterm_seconds:
        if price.keyterms_per_minute is None:
            return None
        total += (
            Decimal(str(usage.keyterm_seconds)) * price.keyterms_per_minute / SECONDS_PER_MINUTE
        )
    return total
