"""Resuming a long Codex conversation, against a stand-in app-server process."""

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from cptr.utils.agents import codex
from cptr.utils.agents.attachments import PreparedAgentAttachments

# Speaks enough of the protocol; MODE says how it answers thread/resume, LOG records requests.
FAKE_APP_SERVER = textwrap.dedent(
    """
    import json, os, sys

    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        request = json.loads(line)
        method, params = request.get("method"), request.get("params") or {}
        with open(os.environ["LOG"], "a") as log:
            log.write(line)
        if "id" not in request:
            continue
        if method == "thread/resume" and os.environ["MODE"] == "refuses":
            send({"id": request["id"], "error": {"code": -1, "message": "no such thread"}})
        elif method == "thread/resume":
            history = "x" * 5000 if os.environ["MODE"] == "huge" else ""
            send({"id": request["id"], "result": {"thread": {"id": "old", "history": history}}})
        elif method == "thread/start":
            send({"id": request["id"], "result": {"thread": {"id": "new"}}})
        elif method == "turn/start":
            send({"id": request["id"], "result": {"turn": {"id": "turn-1"}}})
            send({"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}})
        else:
            send({"id": request["id"], "result": {}})
    """
)
PARAMS = {"cwd": "."}
RESUME = {"thread_id": "old"}


class CodexResumeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        # The client runs `<command> app-server`: with Python as the command, that is this file.
        with open(os.path.join(self.directory, "app-server"), "w") as script:
            script.write(FAKE_APP_SERVER)
        self.log = os.path.join(self.directory, "requests.jsonl")

    async def client(self, mode):
        env = dict(os.environ, MODE=mode, LOG=self.log)
        client = codex.CodexAppServer(sys.executable, self.directory, env)
        self.addAsyncCleanup(client.close)
        await client.start()
        return client

    def requests(self, method):
        with open(self.log) as log:
            return [r["params"] for r in map(json.loads, log) if r.get("method") == method]

    async def test_resume_asks_codex_to_leave_the_history_out(self):
        client = await self.client("ok")
        self.assertEqual(await codex._open_thread(client, PARAMS, RESUME), ("old", True))
        self.assertIs(self.requests("thread/resume")[0]["excludeTurns"], True)
        self.assertEqual(self.requests("thread/start"), [])

    async def test_a_reply_too_big_to_read_fails_instead_of_waiting_for_ever(self):
        with mock.patch.object(codex, "CODEX_MAX_WIRE_MESSAGE_CHARS", 1000):
            client = await self.client("huge")
            with self.assertRaisesRegex(codex.CodexTransportError, "oversized"):
                await asyncio.wait_for(codex._open_thread(client, PARAMS, RESUME), 10)
            # No new thread behind the user's back, and nothing else waits on a dead pipe.
            with self.assertRaises(codex.CodexTransportError):
                await asyncio.wait_for(client.request("turn/interrupt", {}), 2)
        self.assertEqual(self.requests("thread/start"), [])

    async def test_a_refused_resume_starts_a_new_thread(self):
        client = await self.client("refuses")
        self.assertEqual(await codex._open_thread(client, PARAMS, RESUME), ("new", False))

    async def run_turn(self, mode):
        history = [
            {"role": "user", "content": "the secret word is PINEAPPLE"},
            {"role": "assistant", "content": "noted"},
            {"role": "user", "content": "what was it?"},
        ]
        with mock.patch.dict(os.environ, {"MODE": mode, "LOG": self.log}):
            return [
                event
                async for event in codex.run_codex_agent(
                    profile={"id": "codex", "command": sys.executable},
                    model="default",
                    workspace=self.directory,
                    messages=history,
                    system_prompt="",
                    chat_params={},
                    resume_state=RESUME,
                    attachments=PreparedAgentAttachments(files=[], images=[], prompt_suffix=""),
                )
            ]

    def sent_text(self):
        return self.requests("turn/start")[0]["input"][0]["text"]

    async def test_a_resumed_turn_sends_only_the_new_message(self):
        events = await self.run_turn("ok")
        self.assertEqual(type(events[-1]).__name__, "AgentDone")
        self.assertEqual(self.sent_text(), "what was it?")

    async def test_a_new_thread_gets_the_history_and_says_so(self):
        events = await self.run_turn("refuses")
        self.assertIn("PINEAPPLE", self.sent_text())
        self.assertIn("could not resume", events[0].arguments["title"])
        self.assertEqual(events[-1].resume_state["thread_id"], "new")


if __name__ == "__main__":
    unittest.main()
