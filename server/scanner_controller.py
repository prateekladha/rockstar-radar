"""Scanner-service controller (Scanner Architecture v2 — P5).

The k8s-native evolution of `scanners._supervise_scanners`: instead of starting per-owner scan
SUBPROCESSES, it reconciles **one Kubernetes Job per connected broker-owner** — create a Job when an
owner has a live broker today, delete it when they no longer do, restart it on the daily token refresh.

The reconcile *decision* is a pure function (`reconcile`, fully unit-tested). The actual Job create/
delete calls sit behind a thin `JobManager` interface so the k8s client is an isolated, swappable shell
(a `FakeJobManager` drives the tests; `KubeJobManager` — the real kubernetes-client adapter — is wired +
verified on the cluster during rollout, not blind). OFF until rolled out.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True)
class ReconcilePlan:
    to_create: list[int]   # owner ids needing a scan Job started
    to_delete: list[int]   # owner ids whose scan Job should be removed

    @property
    def is_noop(self) -> bool:
        return not self.to_create and not self.to_delete


def reconcile(desired_owner_ids: set[int], running_owner_ids: set[int],
              *, token_changed: set[int] | None = None) -> ReconcilePlan:
    """Pure decision: given the owners who SHOULD have a scan Job (a live broker today) and the owners
    whose Job is currently running, return what to create and delete. An owner whose broker token was
    refreshed (`token_changed`) is recycled — delete + recreate — so the Job picks up the new token.
    Deterministic and side-effect-free."""
    changed = token_changed or set()
    to_create = sorted((desired_owner_ids - running_owner_ids) | (changed & desired_owner_ids & running_owner_ids))
    to_delete = sorted((running_owner_ids - desired_owner_ids) | (changed & running_owner_ids))
    return ReconcilePlan(to_create=to_create, to_delete=to_delete)


class JobManager(Protocol):
    """The thin, swappable shell around the k8s Jobs API."""
    def list_running(self) -> set[int]: ...
    def create_scan_job(self, owner_id: int) -> None: ...
    def delete_scan_job(self, owner_id: int) -> None: ...


class FakeJobManager:
    """In-memory JobManager for tests (and local dry-runs)."""
    def __init__(self, running: set[int] | None = None):
        self.running: set[int] = set(running or ())
        self.created: list[int] = []
        self.deleted: list[int] = []

    def list_running(self) -> set[int]:
        return set(self.running)

    def create_scan_job(self, owner_id: int) -> None:
        self.created.append(owner_id)
        self.running.add(owner_id)

    def delete_scan_job(self, owner_id: int) -> None:
        self.deleted.append(owner_id)
        self.running.discard(owner_id)


def run_controller_once(manager: JobManager, desired_fn: Callable[[], set[int]],
                        token_changed_fn: Callable[[], set[int]] | None = None) -> ReconcilePlan:
    """One reconcile pass (a CronJob or the controller loop calls this). Deletes before create so a
    recycle frees the old Job's FYERS lock before the new one claims it. Returns the plan it applied."""
    desired = set(desired_fn())
    running = set(manager.list_running())
    changed = set(token_changed_fn()) if token_changed_fn else set()
    plan = reconcile(desired, running, token_changed=changed)
    for owner_id in plan.to_delete:
        manager.delete_scan_job(owner_id)
    for owner_id in plan.to_create:
        manager.create_scan_job(owner_id)
    return plan


# --------------------------------------------------------------------------------------------------
# NEEDS CLUSTER VERIFICATION — the real k8s adapter. The reconcile logic above is pure + unit-tested;
# this shell issues the actual Jobs API calls and must be exercised on the cluster during the P5 rollout
# (it is NOT wired or enabled until then). Kept minimal and isolated so verification is contained.
# --------------------------------------------------------------------------------------------------
_JOB_LABEL = 'rockstar.io/scan-owner'


class KubeJobManager:
    """JobManager backed by the Kubernetes batch API. One Job per owner, labelled with the owner id so
    list/delete are label-selected. The Job runs the existing per-owner scanner (`launch.py run`) as a
    pod; the owner's broker token is read from the DB at Job start (as the subprocess does today)."""

    def __init__(self, namespace: str, image: str):
        # Imported here so the module loads without the kubernetes client installed (tests never hit this).
        from kubernetes import client, config  # noqa: F401  (verified on the cluster)
        try:
            config.load_incluster_config()
        except Exception:
            config.load_kube_config()
        self.batch = client.BatchV1Api()
        self.ns = namespace
        self.image = image

    def list_running(self) -> set[int]:
        jobs = self.batch.list_namespaced_job(self.ns, label_selector=_JOB_LABEL).items
        out: set[int] = set()
        for j in jobs:
            v = (j.metadata.labels or {}).get(_JOB_LABEL)
            if v and v.isdigit():
                out.add(int(v))
        return out

    def create_scan_job(self, owner_id: int) -> None:
        # TODO(rollout): build the V1Job spec — image=self.image, command runs the per-owner scan,
        # emptyDir tick buffer, RADAR_TICK_CAPTURE=1, owner id in env, restartPolicy OnFailure,
        # label _JOB_LABEL=owner_id, ttlSecondsAfterFinished for session-end auto-clean.
        raise NotImplementedError('KubeJobManager.create_scan_job — build V1Job during P5 cluster rollout')

    def delete_scan_job(self, owner_id: int) -> None:
        from kubernetes import client
        self.batch.delete_namespaced_job(
            name=f'scan-u{owner_id}', namespace=self.ns,
            body=client.V1DeleteOptions(propagation_policy='Background'))
