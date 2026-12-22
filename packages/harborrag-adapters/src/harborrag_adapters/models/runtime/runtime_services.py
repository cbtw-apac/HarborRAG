from __future__ import annotations

import logging
from dataclasses import dataclass

from .budget import InMemoryBudgetPolicy, ModelBudgetPolicy, NoopBudgetPolicy
from .cache import ModelResponseCache
from .cache_redis import RedisModelCache
from .config import CacheBackend, ModelClientConfig
from .distributed_config import RoutingStateBackend, SingleFlightBackend
from .redis_client import RedisConnectionLifecycle
from .redis_config import RedisConnectionConfig
from .routing_state import RoutingStateStore
from .routing_state_memory import InMemoryRoutingStateStore
from .routing_state_redis import RedisRoutingStateStore
from .singleflight import (
    InMemorySingleFlight,
    NoopSingleFlight,
    RedisSingleFlight,
    SingleFlightCoordinator,
)

logger = logging.getLogger("harborrag.models.runtime")


@dataclass(slots=True)
class ModelRuntimeServices:
    """Group distributed runtime services while retaining explicit ownership."""

    cache: ModelResponseCache | None
    routing_state: RoutingStateStore
    singleflight: SingleFlightCoordinator
    budget: ModelBudgetPolicy
    redis: RedisConnectionLifecycle | None = None

    def close(self) -> None:
        """Close runtime services and the shared Redis lifecycle exactly once."""

        self.routing_state.close()
        self.singleflight.close()
        if self.redis is not None:
            self.redis.close()

    async def aclose(self) -> None:
        """Close runtime services asynchronously in deterministic order."""

        await self.routing_state.aclose()
        await self.singleflight.aclose()
        if self.redis is not None:
            await self.redis.aclose()


def build_runtime_services(
    config: ModelClientConfig,
    *,
    cache: ModelResponseCache | None = None,
    routing_state: RoutingStateStore | None = None,
    singleflight: SingleFlightCoordinator | None = None,
    budget: ModelBudgetPolicy | None = None,
    redis: RedisConnectionLifecycle | None = None,
) -> ModelRuntimeServices:
    """Build configured shared services without creating module-level mutable state."""

    lifecycle = redis
    redis_needed = (
        config.cache.backend is CacheBackend.REDIS
        or config.routing.state_backend is RoutingStateBackend.REDIS
        or config.singleflight.backend is SingleFlightBackend.REDIS
    )
    if redis_needed and lifecycle is None:
        if config.redis is None:
            raise ValueError("Redis-backed services require redis configuration")
        lifecycle = RedisConnectionLifecycle(config.redis)
    resolved_cache = cache
    if resolved_cache is None and config.cache.backend is CacheBackend.REDIS:
        lifecycle, redis_config = _require_redis(config, lifecycle)
        resolved_cache = RedisModelCache(
            lifecycle,
            key_prefix=redis_config.key_prefix,
        )
    resolved_routing = routing_state or _routing_state(config, lifecycle)
    resolved_singleflight = singleflight or _singleflight(config, lifecycle)
    resolved_budget = budget or _budget_policy(config, shared_redis=redis_needed)
    return ModelRuntimeServices(
        cache=resolved_cache,
        routing_state=resolved_routing,
        singleflight=resolved_singleflight,
        budget=resolved_budget,
        redis=lifecycle if redis is None else None,
    )


def _budget_policy(config: ModelClientConfig, *, shared_redis: bool) -> ModelBudgetPolicy:
    """Build the budget policy, warning when several workers would each count it alone.

    Redis-backed services mean several workers, and budgets are not shared between them.
    """
    if not config.budget.enabled:
        return NoopBudgetPolicy()
    if shared_redis:
        logger.warning(
            "Model budget windows are enforced per process: with N workers the rpm, tpm, "
            "daily and monthly limits each allow up to N times their configured value"
        )
    return InMemoryBudgetPolicy(config.budget)


def _routing_state(
    config: ModelClientConfig, lifecycle: RedisConnectionLifecycle | None
) -> RoutingStateStore:
    if config.routing.state_backend is RoutingStateBackend.MEMORY:
        return InMemoryRoutingStateStore()
    lifecycle, redis_config = _require_redis(config, lifecycle)
    return RedisRoutingStateStore(lifecycle, key_prefix=redis_config.key_prefix)


def _singleflight(
    config: ModelClientConfig, lifecycle: RedisConnectionLifecycle | None
) -> SingleFlightCoordinator:
    settings = config.singleflight
    if settings.backend is SingleFlightBackend.DISABLED:
        return NoopSingleFlight()
    if settings.backend is SingleFlightBackend.MEMORY:
        return InMemorySingleFlight(follower_timeout_seconds=settings.follower_timeout_seconds)
    lifecycle, redis_config = _require_redis(config, lifecycle)
    return RedisSingleFlight(
        lifecycle,
        key_prefix=redis_config.key_prefix,
        lock_ttl_seconds=settings.lock_ttl_seconds,
        follower_timeout_seconds=settings.follower_timeout_seconds,
        poll_interval_seconds=settings.poll_interval_seconds,
    )


def _require_redis(
    config: ModelClientConfig,
    lifecycle: RedisConnectionLifecycle | None,
) -> tuple[RedisConnectionLifecycle, RedisConnectionConfig]:
    if lifecycle is None or config.redis is None:
        raise RuntimeError("Redis-backed model runtime service is missing its Redis lifecycle")
    return lifecycle, config.redis
