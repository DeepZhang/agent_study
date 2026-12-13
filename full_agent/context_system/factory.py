from .manager import ContextManager
from .policy import ContextPolicy
from .snapshot_store import InMemorySnapshotStore
from .token_counter import ConservativeTokenCounter
from copy import deepcopy


def create_context_service(*, counter=None, policy=None, snapshots=None,
                           compression_sources=None, summarizer=None, calibrator=None):
    return ContextManager(counter if counter is not None else ConservativeTokenCounter(),
        deepcopy(policy) if policy is not None else ContextPolicy(),
        snapshots if snapshots is not None else InMemorySnapshotStore(),
        compression_sources=compression_sources, summarizer=summarizer, calibrator=calibrator)
