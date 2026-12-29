import threading

from .journal import Journal
from .recovery import ReconciliationRequired
from .workspaces import WorkspaceManager


class Lifecycle:
    def __init__(
        self, client, journal: Journal, checkpoint, *, stop=None, workspace_manager=None
    ):
        self.client, self.journal = client, journal
        self.checkpoint, self.stop = checkpoint, stop or threading.Event()
        self.intake_readiness_error = ""
        self.workspaces = workspace_manager or WorkspaceManager(
            journal.directory / "workspaces"
        )

    def native_engine(self):
        if not hasattr(self, "_native_engine"):
            from .native_lifecycle import NativeLifecycle

            self._native_engine = NativeLifecycle(self)
        return self._native_engine

    def ready(
        self,
        configuration,
        state=None,
        *,
        dispatch_checkpoint=lambda **_: False,
        selection=None,
    ):
        if state is None:
            return False
        try:
            engine = self.native_engine()
            scope = {} if selection is None else {"selection": selection}
            return engine.ready(
                configuration, state, dispatch_checkpoint=dispatch_checkpoint, **scope
            )
        except (ImportError, OSError, ValueError) as exc:
            state["native_readiness_error"] = str(exc)[:500]
            self.journal.save(state)
            return False

    def candidate_mode(self):
        from viberr_executor.client import ExecutorUnavailable

        try:
            engine = self.native_engine()
            engine.preflight.select_candidate_mode(engine.executor.capabilities())
            self.intake_readiness_error = engine.preflight.intake_readiness_error
            return engine.preflight.manual_only
        except (ExecutorUnavailable, ImportError, OSError, ValueError):
            return None

    def claim_ready(self):
        return self.native_engine().preflight.claim_ready()

    def settle_preflight(self, configuration, state, *, dispatch_checkpoint, **scope):
        data = state["native_preflight"]
        if any(entry.get("pending") for entry in data.get("accounts", {}).values()):
            self.native_engine().preflight.settle_pending(
                data,
                state,
                configuration,
                dispatch_checkpoint=dispatch_checkpoint,
                **scope,
            )

    def suspend_owned(self, state, *, ownership_lost=False):
        from .native_resources import suspend_owned

        suspend_owned(self.journal, state, ownership_lost=ownership_lost)

    def step(self, state):
        if self.stop.is_set():
            return "wait"
        run = state["run"]["run"]
        if run.get("configuration_snapshot", {}).get("execution_kind") != "native":
            raise ReconciliationRequired("Only native task execution is supported.")
        try:
            engine = self.native_engine()
        except (ImportError, OSError, ValueError):
            raise ReconciliationRequired(
                "Native task dispatch requires a configured isolated executor."
            ) from None
        return engine.step(state)
