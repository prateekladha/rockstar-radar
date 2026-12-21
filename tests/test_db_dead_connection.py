"""A pooled connection the database dropped is replaced silently, never shown to the user as an error (2026-12-21)."""
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from server.db import _dead_connection_is_replaced


class DeadConnectionTest(unittest.TestCase):
    def engine(self, fixed):
        eng = create_engine('sqlite://', poolclass=QueuePool, pool_pre_ping=True)
        dead, opened = [], []
        real = eng.dialect.do_ping

        def ping(conn):
            if conn in dead:
                raise BrokenPipeError(32, 'Broken pipe')          # what python-oracledb raises
            return real(conn)
        eng.dialect.do_ping = ping
        if fixed:
            _dead_connection_is_replaced(eng)
        from sqlalchemy import event
        event.listen(eng, 'connect', lambda c, r: opened.append(c))
        self.addCleanup(eng.dispose)
        with eng.connect() as c:
            c.execute(text('select 1'))
        dead.append(opened[0])
        return eng, opened

    def test_without_the_fix_the_request_fails(self):
        eng, _ = self.engine(False)
        with self.assertRaises(BrokenPipeError):
            eng.connect()

    def test_a_dropped_connection_is_replaced_and_the_request_goes_on(self):
        eng, opened = self.engine(True)
        with eng.connect() as c:
            self.assertEqual(c.execute(text('select 1')).scalar(), 1)
        self.assertEqual(len(opened), 2)


if __name__ == '__main__':
    unittest.main()
