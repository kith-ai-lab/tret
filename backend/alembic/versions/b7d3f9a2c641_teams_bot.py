"""teams bot

Revision ID: b7d3f9a2c641
Revises: a4e7c1b9d352
Create Date: 2026-12-02 09:00:00.000000

Teams notifications and approval cards (tret/teams/): `teams_conversations` (the
one-to-one bot chat per Microsoft account), `teams_cards` (cards posted, so they
can be updated), `external_identities.notify_prefs` (per-person switches) and
`approvals.channel` (null = decided in the app, "teams" = from a card).
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'b7d3f9a2c641'
down_revision = 'a4e7c1b9d352'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'teams_conversations',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('tenant_id', sa.Text(), nullable=False),
        sa.Column('user_object_id', sa.Text(), nullable=False),
        sa.Column('teams_user_id', sa.Text(), nullable=True),
        sa.Column('conversation_id', sa.Text(), nullable=False),
        sa.Column('service_url', sa.Text(), nullable=False),
        sa.Column('conversation_type', sa.Text(), nullable=False),
        sa.Column('installed', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column('updated_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'tenant_id', 'user_object_id', 'conversation_type', name='uq_teams_conversations_identity'
        ),
    )
    op.create_table(
        'teams_cards',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('ref_id', sa.Text(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('teams_conversation_id', sa.UUID(), nullable=False),
        sa.Column('activity_id', sa.Text(), nullable=True),
        sa.Column('state', sa.Text(), nullable=False),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column('updated_at', sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['teams_conversation_id'], ['teams_conversations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('kind', 'ref_id', 'user_id', name='uq_teams_cards_ref_user'),
    )
    op.create_index('ix_teams_cards_kind_ref', 'teams_cards', ['kind', 'ref_id'])
    op.add_column(
        'external_identities',
        sa.Column(
            'notify_prefs',
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'),
            nullable=True,
        ),
    )
    op.add_column('approvals', sa.Column('channel', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('approvals', 'channel')
    op.drop_column('external_identities', 'notify_prefs')
    op.drop_index('ix_teams_cards_kind_ref', table_name='teams_cards')
    op.drop_table('teams_cards')
    op.drop_table('teams_conversations')
