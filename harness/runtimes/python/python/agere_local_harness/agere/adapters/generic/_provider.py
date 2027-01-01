"""Provider view passed to generic adapters.

The view carries the subset built from ``LocalRuntimeAdapterConfig`` that
provider adapters need.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json


@dataclass(frozen=True, slots=True)
class ProviderView:
    name: str
    api_base: str
    api_style: str = "openai"
    reasoning_field_name: str = "reasoning_content"
    emits_finish_reason: bool = True
    # Whether the provider takes images in a tool message, as content parts.
    # Off by default: the Chat Completions spec allows only text there.
    tool_result_images: bool = False
    project_id: str = ""
    region: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)

    def replay_scope(self) -> str:
        """Bind private history to the provider and its wire destination."""
        # A named provider can be repointed. Vertex derives the host and path
        # from region and project. Never persist URLs (possibly containing
        # credentials), headers or API keys in conversation metadata.
        identity = (
            self.name,
            self.api_style,
            self.api_base.rstrip("/"),
            self.project_id,
            self.region,
        )
        return sha256(json.dumps(identity).encode()).hexdigest()


__all__ = ["ProviderView"]
