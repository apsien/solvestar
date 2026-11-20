"""A tenant's policy for the agent's actions, as edited by its admins (DESIGN.md §8).

The policy in use is the higher version of two: the tenant's policy.yaml, and the latest
version saved in the console (the `policies` table). So the file is the starting version,
a save in the console takes over from it, and a file with a higher version (changed in
the repository) takes over again.

A save is YAML in the policy file's format, based on the version the admin opened: if
another version was saved since, it's refused (StalePolicy), so nobody overwrites a change
they haven't seen. The new version is the next number; the source's `version:` line is set
to it. The executor and the agent's prompt read the policy in use for each turn.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import AuditEvent, PolicyVersion
from solvestar_policy.rules import Policy


class StalePolicy(Exception):
    def __init__(self, current: int):
        super().__init__(f"The policy changed since you opened it: it's now version {current}")
        self.current = current


class InvalidPolicy(ValueError):
    pass


@dataclass(frozen=True)
class PolicySource:
    version: int
    source: str
    saved_by: str | None  # None: the tenant's policy.yaml
    saved_at: datetime | None


class Policies:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        tenants: dict[str, TenantConfig],
        tenants_dir: Path,
    ):
        self._sessions = sessions
        self._tenants = tenants
        self._tenants_dir = tenants_dir

    async def current(self, tenant_id: str) -> Policy:
        saved = await self._latest(tenant_id)
        file = self._tenants[tenant_id].policy
        if saved is None or saved.version <= file.version:
            return file
        return parse(saved.source, saved.version)

    async def source(self, tenant_id: str) -> PolicySource:
        """The policy in use, as written."""
        saved = await self._latest(tenant_id)
        file = self._tenants[tenant_id].policy
        if saved is None or saved.version <= file.version:
            text = (self._tenants_dir / tenant_id / "policy.yaml").read_text()
            return PolicySource(file.version, text, None, None)
        return PolicySource(saved.version, saved.source, saved.created_by, saved.created_at)

    async def history(self, tenant_id: str) -> list[PolicyVersion]:
        """The versions saved in the console, newest first."""
        query = (
            select(PolicyVersion)
            .where(PolicyVersion.tenant_id == tenant_id)
            .order_by(PolicyVersion.version.desc())
        )
        async with self._sessions() as session:
            return list(await session.scalars(query))

    async def save(self, tenant_id: str, source: str, based_on: int, by: str) -> Policy:
        """Raises StalePolicy if `based_on` isn't the version in use, InvalidPolicy if the
        source isn't a valid policy."""
        current = await self.current(tenant_id)
        if based_on != current.version:
            raise StalePolicy(current.version)
        version = current.version + 1
        # Browsers send a text box's lines ending in \r\n; stored as the files are.
        source = _with_version(source.replace("\r\n", "\n"), version)
        policy = parse(source, version)
        try:
            async with self._sessions.begin() as session:
                session.add(
                    PolicyVersion(
                        id=uuid.uuid4(),
                        tenant_id=tenant_id,
                        version=version,
                        source=source,
                        created_by=by,
                    )
                )
                session.add(
                    AuditEvent(
                        tenant_id=tenant_id,
                        actor=by,
                        event="policy.updated",
                        subject="policy",
                        details={"version": version, "based_on": based_on},
                    )
                )
        except IntegrityError:  # someone else saved this version first
            raise StalePolicy(version) from None
        return policy

    async def _latest(self, tenant_id: str) -> PolicyVersion | None:
        query = (
            select(PolicyVersion)
            .where(PolicyVersion.tenant_id == tenant_id)
            .order_by(PolicyVersion.version.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)


def parse(source: str, version: int) -> Policy:
    """Raises InvalidPolicy with what's wrong."""
    try:
        data: Any = yaml.safe_load(source)
    except yaml.YAMLError as exc:
        raise InvalidPolicy(f"Not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise InvalidPolicy("Expected the policy's version, rules, and defaults")
    try:
        return Policy.model_validate({**data, "version": version})
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'policy'}: {error['msg']}"
            for error in exc.errors()
        )
        raise InvalidPolicy(problems) from exc


def _with_version(source: str, version: int) -> str:
    line = f"version: {version}"
    if re.search(r"^version:.*$", source, flags=re.MULTILINE):
        return re.sub(r"^version:.*$", line, source, count=1, flags=re.MULTILINE)
    return f"{line}\n{source}"
