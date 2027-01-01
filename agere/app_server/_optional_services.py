"""Availability of optional platform integrations in this build.

A local project can never enable a platform service. Only advertise a ready
service after its implementation and user-owned configuration are present.
"""

from __future__ import annotations

from enum import StrEnum, auto
from typing import Final


class ServiceState(StrEnum):
    UNAVAILABLE = auto()
    DISABLED = auto()
    UNCONFIGURED = auto()
    READY = auto()
    DEGRADED = auto()


class Service(StrEnum):
    MARKETPLACE = auto()
    REGISTRY_SKILLS = auto()
    ACCOUNT = auto()
    MODEL_CATALOG = auto()
    SETTINGS_SYNC = auto()
    PLUGIN_SYNC = auto()
    CLOUD_PROJECTS = auto()
    REMOTE_SESSIONS = auto()
    CONNECTORS = auto()
    WEB_SEARCH = auto()
    VOICE = auto()
    FEEDBACK = auto()
    TELEMETRY = auto()


# Local project metadata already supports cloud associations. This build
# has no cloud transport. Keep those mutations closed at the RPC boundary.
def service_state(service: Service) -> ServiceState:
    if service is Service.CLOUD_PROJECTS:
        return ServiceState.DISABLED
    return ServiceState.UNAVAILABLE


def service_states() -> dict[str, ServiceState]:
    return {service.value: service_state(service) for service in Service}


_METHODS: Final = {
    "projectLinks/unlink": Service.CLOUD_PROJECTS,
    "projects/link": Service.CLOUD_PROJECTS,
    "projects/setCloud": Service.CLOUD_PROJECTS,
    "projects/retireCloud": Service.CLOUD_PROJECTS,
    "identity/read": Service.ACCOUNT,
    "account/read": Service.ACCOUNT,
    "platformCredentials/headers": Service.ACCOUNT,
    "setup/logout": Service.ACCOUNT,
    "narration/summarize": Service.VOICE,
    "telemetry/record": Service.TELEMETRY,
    "skills/catalog": Service.REGISTRY_SKILLS,
    "skills/import": Service.REGISTRY_SKILLS,
    "skills/convertLocal": Service.REGISTRY_SKILLS,
    "skills/detail": Service.REGISTRY_SKILLS,
    "skills/remove": Service.REGISTRY_SKILLS,
    "skills/setAlias": Service.REGISTRY_SKILLS,
    "skills/versions": Service.REGISTRY_SKILLS,
    "skills/updates": Service.REGISTRY_SKILLS,
    "skills/setVersion": Service.REGISTRY_SKILLS,
    "skills/setLatest": Service.REGISTRY_SKILLS,
}
_PREFIXES: Final = {
    "setup/oidc-": Service.ACCOUNT,
    "feedback/": Service.FEEDBACK,
    "voice/": Service.VOICE,
    "connectors/": Service.CONNECTORS,
    "connector_catalog/": Service.CONNECTORS,
    "agerebot/": Service.REMOTE_SESSIONS,
}


def service_for_method(method: str) -> Service | None:
    if service := _METHODS.get(method):
        return service
    return next(
        (service for prefix, service in _PREFIXES.items() if method.startswith(prefix)),
        None,
    )
