"""Install participant subscriptions on the only writable production core."""
import re

from . import transfer, workspace
from .schema import ident


def _active_schema(owner):
    rows = owner.execute("""SELECT nspname FROM pg_catalog.pg_namespace
                            WHERE nspname ~ '^core_[a-f0-9]{32}$'""").fetchall()
    active = []
    for (name,) in rows:
        transfer.select_schema(owner, name)
        if owner.execute('SELECT writable FROM core_authority WHERE singleton').fetchone() == (True,):
            active.append(name)
    if len(active) != 1:
        raise ValueError('Expected a single active core')
    return active[0]


def install(web, owner):
    role = web.info.user
    if not re.fullmatch(r'[a-z][a-z_0-9]{0,62}', role):
        raise ValueError('Invalid application role')
    with owner.transaction():
        owner.execute("SET LOCAL lock_timeout='4s'")
        schema = _active_schema(owner)
        transfer.select_schema(owner, schema)
        owner.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (schema,))
        if owner.execute('SELECT nspowner = (current_user::regrole)::oid FROM pg_namespace WHERE nspname=%s',
                         (schema,)).fetchone() != (True,):
            raise ValueError('Participant migration requires the core schema owner')
        if owner.execute('SELECT writable FROM core_authority WHERE singleton FOR UPDATE').fetchone() != (True,):
            raise ValueError('Core retired during migration')
        # The existing sponsor_logos fence advances generation for both historical updates.
        # Never reset it or disable the trigger, even during the initial installation.
        for table in transfer.add_participant_tables(owner, schema):
            transfer.fence_table(owner, table.name)
            owner.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON {ident(table.name)} TO {ident(role)}')
        return dict(owner.execute('SELECT access_type,count(*) FROM sponsor_logos GROUP BY access_type'))


if __name__ == '__main__':
    with workspace.operator_connections('production') as connections:
        print('Logo access counts:', install(*connections))
