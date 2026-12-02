"""external identities

Revision ID: a4e7c1b9d352
Revises: f6b2d8e4a917
Create Date: 2026-12-01 16:00:00.000000

`external_identities`: a sign-in identity at an external provider (today only the
Microsoft Entra account a Teams tab user signs in with) linked to one tret user.
"""
from alembic import op
import sqlalchemy as sa

revision = 'a4e7c1b9d352'
down_revision = 'f6b2d8e4a917'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'external_identities',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('subject', sa.Text(), nullable=False),
        sa.Column('label', sa.Text(), nullable=True),
        sa.Column('linked_cv', sa.Text(), nullable=False),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'tenant_id', 'subject', name='uq_external_identities_subject'),
        sa.UniqueConstraint('user_id', 'provider', name='uq_external_identities_user_provider'),
    )


def downgrade() -> None:
    op.drop_table('external_identities')
