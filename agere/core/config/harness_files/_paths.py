from __future__ import annotations

from agere.core.paths import AGENTS_HOME, AGERE_HOME, GlobalPath

GLOBAL_TOOLS_DIR = GlobalPath(lambda: AGERE_HOME.path / "tools")
GLOBAL_SKILLS_DIR = GlobalPath(lambda: AGERE_HOME.path / "skills")
GLOBAL_PLUGINS_DIR = GlobalPath(lambda: AGERE_HOME.path / "plugins")
GLOBAL_REGISTRY_SKILLS_CACHE_DIR = GlobalPath(
    lambda: AGERE_HOME.path / "skills-registry-cache"
)
GLOBAL_AGENTS_DIR = GlobalPath(lambda: AGERE_HOME.path / "agents")
GLOBAL_PROMPTS_DIR = GlobalPath(lambda: AGERE_HOME.path / "prompts")
GLOBAL_AGENTS_SKILLS_DIR = GlobalPath(lambda: AGENTS_HOME.path / "skills")
