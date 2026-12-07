"""Preset capture for new specs (S-51 Q4, S-269): the preset of the creating session, else none.
of_session and for_new_spec never raise: an orchestrator failure gives None. The preset checks
(exists) raise the orchestrator errors for the caller to map."""

from __future__ import annotations

import logging

from agents_common.orchestrator import (
    NotFound,
    OrchestratorClient,
    OrchestratorError,
    OrchestratorUnavailable,
    Preset,
)

log = logging.getLogger(__name__)


class PresetLookup:
    def __init__(self, client: OrchestratorClient) -> None:
        self._client = client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def of_session(self, session_id: str) -> str | None:
        """The preset id of a session; None when it has none, is unknown or the orchestrator
        cannot answer."""
        try:
            session = await self._client.get_session(session_id)
        except NotFound:
            return None
        except (OrchestratorError, OrchestratorUnavailable):
            log.warning("preset of session %s unavailable", session_id, exc_info=True)
            return None
        return None if session.preset_id is None else str(session.preset_id)

    async def for_new_spec(self, session_id: str | None) -> str | None:
        """The preset a new spec records: the creating session's, else None (the project's
        default preset lives in the project settings and is read at start time)."""
        if session_id is None:
            return None
        return await self.of_session(session_id)

    async def get(self, preset_id: str) -> Preset | None:
        """The preset, or None when the orchestrator does not know it. An orchestrator failure
        raises."""
        try:
            return await self._client.get_preset(preset_id)
        except NotFound:
            return None
