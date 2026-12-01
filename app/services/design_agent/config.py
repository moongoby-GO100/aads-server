"""Environment-only limits, loaded explicitly rather than at import time."""
import os
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    max_llm_calls: int = 15
    daily_usd_cap: Decimal = Decimal('2.0')

    pilot_scopes: frozenset[tuple[str, str]] = frozenset()

    def allows(self, tenant_id, project_key):
        return (str(tenant_id), project_key) in self.pilot_scopes

    def projects_for(self, tenant_id):
        return sorted(project for tenant, project in self.pilot_scopes
                      if tenant == str(tenant_id))

    def __post_init__(self):
        if not 0 <= self.max_llm_calls <= 15:
            raise ValueError('LLM call limit must be between 0 and 15')
        if not self.daily_usd_cap.is_finite() or self.daily_usd_cap < 0:
            raise ValueError('Invalid daily cap')

    @classmethod
    def from_env(cls):
        scopes = set()
        for item in os.getenv('DESIGN_AGENT_PILOT_SCOPES', '').split(','):
            if not item.strip():
                continue
            parts = item.strip().split(':')
            if len(parts) != 2 or not all(part.strip() for part in parts):
                raise ValueError('Invalid DESIGN_AGENT_PILOT_SCOPES')
            scopes.add(tuple(part.strip() for part in parts))
        return cls(
            os.getenv('DESIGN_AGENT_ENABLED', 'false').lower() == 'true',
            min(15, max(0, int(os.getenv('DESIGN_AGENT_MAX_LLM_CALLS_PER_RUN', '15')))),
            Decimal(os.getenv('DESIGN_AGENT_DAILY_USD_CAP', '2.0')),
            frozenset(scopes),
        )
