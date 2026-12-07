import httpx
import pytest
from agents_common.fake_orchestrator import FakeOrchestrator
from agents_common.orchestrator import OrchestratorClient

from agents_taskboard.presets import PresetLookup

SID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def fake() -> FakeOrchestrator:
    return FakeOrchestrator()


@pytest.fixture
async def lookup(fake: FakeOrchestrator):
    client = OrchestratorClient(
        "http://orch.test", fake.token, transport=httpx.ASGITransport(app=fake.app)
    )
    lk = PresetLookup(client)
    yield lk
    await lk.aclose()


def add_session(fake: FakeOrchestrator, preset: str | None) -> None:
    fake.sessions[SID] = {"id": SID, "slug": "mx-1", "preset_id": preset, "project": "default"}


async def test_of_session_returns_preset_id(fake, lookup):
    ref = fake.add_preset("p")
    add_session(fake, str(ref.id))
    assert await lookup.of_session(SID) == str(ref.id)


async def test_of_session_unknown_is_none(lookup):
    assert await lookup.of_session(SID) is None


async def test_for_new_spec_is_the_creating_sessions_preset_only(fake, lookup):
    own = fake.add_preset("own")
    fake.add_preset("def", is_default=True)
    add_session(fake, str(own.id))
    assert await lookup.for_new_spec(SID) == str(own.id)
    assert await lookup.for_new_spec(None) is None
    add_session(fake, None)
    assert await lookup.for_new_spec(SID) is None


async def test_orchestrator_down_gives_none(fake, lookup):
    add_session(fake, str(fake.add_preset("p").id))
    fake.fail_next("get_session", 503)
    assert await lookup.of_session(SID) is None
