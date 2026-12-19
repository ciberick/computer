"""The effort levels of each Codex model reach the model picker."""

import unittest
from typing import ClassVar
from unittest import mock

from cptr.utils.agents import codex, detection


def row(model, *efforts, **extra):
    return {
        "model": model,
        "supportedReasoningEfforts": [{"reasoningEffort": e, "description": ""} for e in efforts],
        **extra,
    }


class FakeAppServer:
    rows: ClassVar[list] = []
    fail = False

    def __init__(self, *args):
        self.stderr_tail = []

    async def start(self):
        if FakeAppServer.fail:
            raise RuntimeError("no app-server")

    async def request(self, method, params):
        return {"result": {"data": FakeAppServer.rows, "nextCursor": None}}

    async def close(self):
        pass


class CodexEffortsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = mock.patch.object(codex, "CodexAppServer", FakeAppServer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(detection._codex_models_cache.clear)
        self.addCleanup(detection._codex_details_cache.clear)
        FakeAppServer.fail = False

    async def detect(self):
        async def probe(argv, *args, **kwargs):
            return 0, "codex-cli 0.179.0"

        with (
            mock.patch.object(detection, "_run_probe", probe),
            mock.patch.object(detection, "_resolve_command", lambda command: command),
        ):
            return await detection.detect_profile(
                {"id": "codex", "agent": "codex", "command": "codex"}
            )

    async def test_reports_the_levels_of_each_model(self):
        FakeAppServer.rows = [
            row("gpt-6.3-astra", "low", "max", "ultra", "persistent"),
            row("gpt-6-luna", "low", "max"),
            {"model": "an-older-row"},
        ]
        found = await self.detect()
        self.assertEqual(found.models, ["gpt-6.3-astra", "gpt-6-luna", "an-older-row"])
        self.assertEqual(
            found.model_details["gpt-6.3-astra"]["effort_levels"],
            ["low", "max", "ultra", "persistent"],
        )
        self.assertEqual(found.model_details["gpt-6-luna"]["effort_levels"], ["low", "max"])
        # Says nothing about efforts: the app keeps its own list for it.
        self.assertNotIn("an-older-row", found.model_details)

    async def test_the_cached_list_keeps_its_levels_when_a_probe_fails(self):
        FakeAppServer.rows = [row("gpt-6-sol", "low", "ultra")]
        await self.detect()
        FakeAppServer.fail = True
        found = await self.detect()
        self.assertEqual(found.status, "ready")
        self.assertEqual(found.model_details["gpt-6-sol"]["effort_levels"], ["low", "ultra"])


if __name__ == "__main__":
    unittest.main()
