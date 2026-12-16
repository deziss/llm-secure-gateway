"""Project-wide rate limits on the owner (project) table

Revision ID: 031_owner_rate_limits
Revises: 030_model_options_scrape_counts
Create Date: 2026-12-16

Rate limiting used to exist only per API key. These three columns give a project
a shared ceiling: rate_limit_rpm, rate_limit_tpm and max_concurrency count every
request the project's keys make together, so a project cannot exceed them by
spreading load across keys. NULL inherits the gateway default
(DEFAULT_RATE_LIMIT_*, previously a hardcoded 60 RPM), 0 is unlimited.

No data change: existing projects get NULL and behave exactly as before, and
existing API keys keep their stored limits (their old default 60 stays in the
row, so nothing tightens on upgrade).

Guarded like 026-030: columns are added only if missing and dropped only if present.
"""

from alembic import op
import sqlalchemy as sa

revision = "031_owner_rate_limits"
down_revision = "030_model_options_scrape_counts"
branch_labels = None
depends_on = None

_TABLE = "owner"
_COLUMNS = ("rate_limit_rpm", "rate_limit_tpm", "max_concurrency")


def _columns() -> set:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return set()
    return {c["name"] for c in insp.get_columns(_TABLE)}


def upgrade() -> None:
    cols = _columns()
    if not cols:
        return
    for name in _COLUMNS:
        if name not in cols:
            op.add_column(_TABLE, sa.Column(name, sa.Integer(), nullable=True))


def downgrade() -> None:
    present = [n for n in _COLUMNS if n in _columns()]
    if present:
        with op.batch_alter_table(_TABLE) as batch:
            for name in present:
                batch.drop_column(name)
