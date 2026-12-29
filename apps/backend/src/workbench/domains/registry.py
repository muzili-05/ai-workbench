"""Pluggable domain profile registry decoupling core chat/RAG from vertical domains."""

from __future__ import annotations

from dataclasses import dataclass, field


def _empty_str_dict() -> dict[str, str]:
    return {}


@dataclass(frozen=True, slots=True)
class DomainProfile:
    """Declarative policy profile for a workbench domain (core, aiops, resume, etc.)."""

    domain_id: str
    display_name: str
    system_policy: str
    default_knowledge_types: tuple[str, ...] = ("document",)
    recommended_skill_names: tuple[str, ...] = ()
    metadata: dict[str, str] = field(default_factory=_empty_str_dict)


CORE_DOMAIN_PROFILE = DomainProfile(
    domain_id="core",
    display_name="通用工作台",
    system_policy=(
        "你是 AI Workbench 的专业助手。仅在需要时调用工具，回答必须忠实于工具返回与知识库引用，"
        "严禁编造未验证的事实、工具输出或来源。除专业术语外，默认使用简体中文清晰作答。"
    ),
    default_knowledge_types=("document", "note", "reference"),
)


class DomainRegistry:
    """Registry of active pluggable domains; prevents vertical leakage into platform core."""

    def __init__(self, *, enabled_domains: tuple[str, ...] = ("core",)) -> None:
        self._profiles: dict[str, DomainProfile] = {
            CORE_DOMAIN_PROFILE.domain_id: CORE_DOMAIN_PROFILE
        }
        self._enabled = set(enabled_domains) | {"core"}

    def register(self, profile: DomainProfile, *, enable: bool = False) -> None:
        self._profiles[profile.domain_id] = profile
        if enable:
            self._enabled.add(profile.domain_id)

    def get(self, domain_id: str | None) -> DomainProfile:
        if domain_id and domain_id in self._profiles and domain_id in self._enabled:
            return self._profiles[domain_id]
        return CORE_DOMAIN_PROFILE

    def list_enabled(self) -> list[DomainProfile]:
        return [
            profile
            for domain_id, profile in self._profiles.items()
            if domain_id in self._enabled
        ]

    def is_enabled(self, domain_id: str) -> bool:
        return domain_id in self._enabled and domain_id in self._profiles
