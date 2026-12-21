"""Add only the paper extension to a live core, under the regular writer lock."""
from . import transfer, workspace
from deploy.web import paper_schema


def install(web, owner):
    with owner.transaction():
        owner.execute("SET LOCAL lock_timeout='4s'")
        # Do not infer the target from the first namespace in a shared cluster.
        rows = owner.execute("""SELECT nspname FROM pg_namespace
                                WHERE nspname ~ '^core_[a-f0-9]{32}$'""").fetchall()
        active = []
        for (name,) in rows:
            transfer.select_schema(owner, name)
            if owner.execute("SELECT writable FROM core_authority WHERE singleton").fetchone() == (True,):
                active.append(name)
        if len(active) != 1:
            raise ValueError("Expected a single active core")
        schema = active[0]
        transfer.select_schema(owner, schema)
        owner.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (schema,))
        generation, = owner.execute("SELECT generation FROM core_authority WHERE singleton AND writable FOR UPDATE").fetchone()
        if owner.execute("SELECT count(*) FROM site_admins WHERE slot='initial'").fetchone() != (1,):
            raise ValueError("Initial site administrator is missing")
        if not transfer.pg_has_papers(owner, schema, transfer.papers_layout()[1]):
            transfer.migrate_papers(owner, schema, web.info.user, generation=generation)
        paper_schema.seed(owner, postgres=True)
        return owner.execute("SELECT count(*) FROM site_papers").fetchone()[0]


if __name__ == "__main__":
    with workspace.operator_connections("production") as connections:
        print("Papers:", install(*connections))
