"""Participant billing migration and sealed core compatibility."""
from contextlib import closing
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import sponsors
from ops.postgres_core import install_participants, transfer
from ops.postgres_core.schema import read_schema
from tests import FIXTURES


class ParticipantMigrationTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.executescript((FIXTURES / 'core-staging-schema.sql').read_text(encoding='utf-8'))

    def test_matches_sqlite_and_reinstall_keeps_later_approvals_paid(self):
        self.db.executescript("""
            INSERT INTO sponsor_logos(id,owner,name,submitted,kind,state,participant_duplicate) VALUES
            (1,'a','A',1,'participant','approved',0), (2,'a','B',1,'participant','approved',1),
            (3,'b','C',1,'sponsor','approved',0), (4,'c','D',1,'participant','pending',0),
            (5,'d','E',1,'sponsor','pending',0), (6,'e','F',1,'participant','rejected',0);
        """)
        with closing(sqlite3.connect(':memory:')) as expected:
            self.db.backup(expected)
            sponsors.install_access(expected)
            with patch.object(transfer, 'pg_has_participants', return_value=(False, False)):
                transfer.add_participant_tables(self.db, 'core')
            query = 'SELECT * FROM sponsor_logos ORDER BY id'
            self.assertEqual(self.db.execute(query).fetchall(), expected.execute(query).fetchall())
        self.db.execute("UPDATE sponsor_logos SET state='approved' WHERE id=4")
        self.db.execute("UPDATE sponsor_logos SET state='pending' WHERE id=5")
        with patch.object(transfer, 'pg_has_participants', return_value=(True, True)):
            transfer.add_participant_tables(self.db, 'core')
        self.assertEqual(self.db.execute('SELECT state,access_type FROM sponsor_logos WHERE id>=4 ORDER BY id').fetchall(),
                         [('approved', 'subscription'), ('pending', 'subscription'), ('rejected', 'subscription')])

    def test_sealed_schema_accepts_only_reviewed_extension(self):
        sponsors.install_access(self.db)
        _, tables = read_schema(self.db)
        self.assertIn('access_type', next(t.columns for t in tables if t.name == 'sponsor_logos'))
        self.db.execute('DROP INDEX participant_payment_latest')
        with self.assertRaisesRegex(ValueError, 'Unsupported Goldbach schema'):
            read_schema(self.db)

    def test_access_column_cannot_change_default_or_add_other_fields(self):
        sponsors.install_access(self.db)
        self.db.execute('ALTER TABLE sponsor_logos ADD COLUMN unexpected TEXT')
        with self.assertRaisesRegex(ValueError, 'Unsupported Goldbach schema'):
            read_schema(self.db)

    def test_refuses_ambiguous_active_core(self):
        owner = Mock()
        owner.execute.return_value.fetchall.return_value = [('core_' + x * 32,) for x in 'ab']
        for writable in (True, False):
            owner.execute.return_value.fetchone.return_value = (writable,)
            with self.assertRaisesRegex(ValueError, 'single active core'):
                install_participants._active_schema(owner)

    def test_live_install_checks_authority_after_lock_and_grants_only_crud(self):
        from unittest.mock import MagicMock
        owner = MagicMock()
        web = SimpleNamespace(info=SimpleNamespace(user='test_web'))
        owner.execute.return_value.fetchall.return_value = [('core_' + 'a' * 32,)]
        with patch.object(transfer, 'add_participant_tables', return_value=transfer.participants_layout()[1]) as add:
            owner.execute.return_value.fetchone.side_effect = [(True,), (True,), (False,)]
            with self.assertRaisesRegex(ValueError, 'retired'):
                install_participants.install(web, owner)
            add.assert_not_called()
            owner.execute.return_value.fetchone.side_effect = [(True,), (True,), (True,)]
            install_participants.install(web, owner)
        statements = [c.args[0] for c in owner.execute.call_args_list]
        for table in transfer.sqlite_schema.PARTICIPANT_TABLES:
            self.assertIn(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{table}" TO "test_web"', statements)
            self.assertTrue(any(f'ON "{table}" FOR EACH STATEMENT EXECUTE FUNCTION core_writer_fence()' in sql
                                for sql in statements))
