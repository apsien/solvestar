"""Versioned prompt files: config/prompts/<name>/<version>.md (DESIGN.md §5.4).

A prompt file is fixed text with $placeholders filled from the tenant's configuration, so
a rendered prompt changes only with a new prompt version or tenant configuration, and
stays in the prompt cache. To change a prompt, add a new version file and point
PROMPT_VERSIONS at it; every ai_decisions row records the version its call used.
"""

from dataclasses import dataclass
from pathlib import Path
from string import Template

from solvestar_api.tenants.config import TenantConfig

PROMPT_VERSIONS = {"triage": "v1", "resolution": "v2", "handoff_summary": "v1"}


@dataclass(frozen=True)
class Prompt:
    version: str  # e.g. "resolution/v1"
    text: str


def load_prompt(prompts_dir: Path, name: str, tenant: TenantConfig) -> Prompt:
    version = PROMPT_VERSIONS[name]
    template = Template((prompts_dir / name / f"{version}.md").read_text())
    text = template.substitute(
        brand_name=tenant.name,
        brand_description=tenant.brand.description if tenant.brand else "a range of products",
    )
    return Prompt(version=f"{name}/{version}", text=text.strip())
