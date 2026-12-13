"""Session pipeline: planner -> generator -> verify -> originality -> similarity -> store."""
from .session import run_session

__all__ = ["run_session"]
