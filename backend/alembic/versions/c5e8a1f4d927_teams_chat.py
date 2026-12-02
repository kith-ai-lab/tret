"""teams chat

Revision ID: c5e8a1f4d927
Revises: b7d3f9a2c641
Create Date: 2026-12-03 09:00:00.000000

The conversational Teams bot (tret/teams/chat.py): which workspace and chat
session a person's one-to-one bot chat is attached to, the run being relayed, and
the Teams message it answers.
"""
from alembic import op
import sqlalchemy as sa

revision = 'c5e8a1f4d927'
down_revision = 'b7d3f9a2c641'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Batch mode: SQLite cannot ADD a column with a foreign key constraint; on
    # PostgreSQL this is a plain ALTER TABLE.
    with op.batch_alter_table('teams_conversations') as batch:
        batch.add_column(
            sa.Column('workspace_id', sa.UUID(), sa.ForeignKey('workspaces.id', ondelete='SET NULL', name='fk_teams_conversations_workspace_id'), nullable=True)
        )
        batch.add_column(
            sa.Column(
                'chat_conversation_id', sa.UUID(), sa.ForeignKey('conversations.id', ondelete='SET NULL', name='fk_teams_conversations_chat_conversation_id'), nullable=True
            )
        )
        batch.add_column(sa.Column('active_run_id', sa.Text(), nullable=True))
        batch.add_column(sa.Column('reply_to_id', sa.Text(), nullable=True))


def downgrade() -> None:
    # Batch mode: SQLite cannot drop a column that carries a foreign key; on
    # PostgreSQL this is a plain ALTER TABLE.
    with op.batch_alter_table('teams_conversations') as batch:
        batch.drop_column('reply_to_id')
        batch.drop_column('active_run_id')
        batch.drop_column('chat_conversation_id')
        batch.drop_column('workspace_id')
