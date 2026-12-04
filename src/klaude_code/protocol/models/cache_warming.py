from typing import Literal

from pydantic import BaseModel

type CacheWarmingMode = Literal["off", "streaming", "always"]
type CacheWarmingPhase = Literal["streaming", "idle"]


class CacheWarmingStatus(BaseModel):
    mode: CacheWarmingMode
    state: Literal["inactive", "scheduled", "refreshing"]
    phase: CacheWarmingPhase | None = None
    reason: str | None = None
    next_warm_in_s: float | None = None
    expected_savings: float | None = None
