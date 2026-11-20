"""The chat widget's look per tenant (item 2.6): a brand colour for its header and buttons,
and a logo. Set by the store's admins in the console; empty means the widget's defaults."""

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_db.models import AuditEvent, Tenant


@dataclass(frozen=True)
class Theme:
    color: str | None = None  # "#rrggbb"
    logo_url: str | None = None


async def get_theme(sessions: async_sessionmaker[AsyncSession], tenant_id: str) -> Theme:
    query = select(Tenant.widget_color, Tenant.widget_logo_url).where(Tenant.id == tenant_id)
    async with sessions() as session:
        row = (await session.execute(query)).first()
    return Theme(*row) if row else Theme()


async def set_theme(
    sessions: async_sessionmaker[AsyncSession], tenant_id: str, theme: Theme, by: str
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(widget_color=theme.color, widget_logo_url=theme.logo_url)
        )
        session.add(
            AuditEvent(
                tenant_id=tenant_id,
                actor=by,
                event="widget.theme_updated",
                subject="widget",
                details={"color": theme.color, "logo_url": theme.logo_url},
            )
        )
