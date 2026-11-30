"""merge the audit fix and the evaluation chain

Revision ID: f6b2d8e4a917
Revises: c5e8a2d7b941, e3a9c5d1b784
Create Date: 2026-11-30 08:00:00.000000

Both c5e8a2d7b941 (egress_calls.query_sha256, from the 2026-11 audit fixes, already applied on Tret
Cloud) and c5d1a8f3e726 (the first evaluation-engine revision after b3f8c2a6d914) revise b3f8c2a6d914.
This revision joins the two branches so `alembic upgrade head` has one head again. A database on
either branch applies the other branch's revisions, then this one. No schema change.
"""

revision = 'f6b2d8e4a917'
down_revision = ('c5e8a2d7b941', 'e3a9c5d1b784')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
