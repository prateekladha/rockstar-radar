"""P5 scanner-service controller: the per-owner scan-Job reconcile decision is pure and deterministic,
and a controller pass applies it (delete before create so a recycle frees the FYERS lock first)."""
import unittest

from server.scanner_controller import FakeJobManager, reconcile, run_controller_once


class ReconcileTest(unittest.TestCase):
    def test_new_owner_gets_created(self):
        p = reconcile(desired_owner_ids={1, 2, 3}, running_owner_ids={1, 2})
        self.assertEqual(p.to_create, [3])
        self.assertEqual(p.to_delete, [])

    def test_departed_owner_gets_deleted(self):
        p = reconcile(desired_owner_ids={1}, running_owner_ids={1, 2, 3})
        self.assertEqual(p.to_create, [])
        self.assertEqual(p.to_delete, [2, 3])

    def test_steady_state_is_noop(self):
        p = reconcile(desired_owner_ids={1, 2}, running_owner_ids={1, 2})
        self.assertTrue(p.is_noop)

    def test_token_refresh_recycles(self):
        # owner 1 still desired + running but token changed → recycle (delete AND recreate)
        p = reconcile(desired_owner_ids={1, 2}, running_owner_ids={1, 2}, token_changed={1})
        self.assertEqual(p.to_delete, [1])
        self.assertEqual(p.to_create, [1])

    def test_token_change_for_departed_owner_just_deletes(self):
        p = reconcile(desired_owner_ids=set(), running_owner_ids={5}, token_changed={5})
        self.assertEqual(p.to_delete, [5])
        self.assertEqual(p.to_create, [])


class ControllerPassTest(unittest.TestCase):
    def test_applies_plan_delete_before_create(self):
        mgr = FakeJobManager(running={1, 2})
        plan = run_controller_once(mgr, desired_fn=lambda: {2, 3}, token_changed_fn=lambda: {2})
        # 1 departed → delete; 3 new → create; 2 recycled → delete+create
        self.assertEqual(set(mgr.deleted), {1, 2})
        self.assertEqual(set(mgr.created), {2, 3})
        self.assertEqual(mgr.list_running(), {2, 3})
        self.assertFalse(plan.is_noop)

    def test_noop_when_in_sync(self):
        mgr = FakeJobManager(running={1, 2})
        plan = run_controller_once(mgr, desired_fn=lambda: {1, 2})
        self.assertTrue(plan.is_noop)
        self.assertEqual(mgr.created, [])
        self.assertEqual(mgr.deleted, [])


if __name__ == '__main__':
    unittest.main()
