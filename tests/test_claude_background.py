"""One reply can span several CLI turns when Claude leaves work in the background."""

import os
import unittest
from typing import ClassVar
from unittest import mock

import claude_agent_sdk as sdk

from cptr.utils.agents import claude_code
from cptr.utils.agents.attachments import PreparedAgentAttachments

TASK = {"kind": "task-notification"}


def result(origin=None, error=False, text="", tokens=1):
    return sdk.ResultMessage(
        subtype="error_during_execution" if error else "success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=error,
        num_turns=1,
        session_id="session-1",
        result=text,
        usage={"input_tokens": tokens, "output_tokens": tokens},
        origin=origin,
    )


def delta(text, parent=None):
    event = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": text},
    }
    return sdk.StreamEvent(uuid="u", session_id="session-1", event=event, parent_tool_use_id=parent)


def assistant(*blocks, parent=None):
    return sdk.AssistantMessage(content=list(blocks), model="m", parent_tool_use_id=parent)


class FakeClient:
    """Plays one scripted stream per message sent."""

    scripts: ClassVar[list] = []
    options = None

    def __init__(self, options):
        FakeClient.options = options

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def query(self, prompt, session_id="default"):
        pass

    async def receive_response(self):
        for message in FakeClient.scripts.pop(0):
            yield message


class ClaudeBackgroundResultsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = mock.patch.object(sdk, "ClaudeSDKClient", FakeClient)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(claude_code._claude_clients.clear)

    async def run_turn(self, *messages):
        FakeClient.scripts = [list(messages)]
        events = [
            event
            async for event in claude_code.run_claude_code_agent(
                profile={"id": "claude-code", "command": "claude"},
                model="default",
                workspace=os.getcwd(),
                messages=[{"role": "user", "content": "hi"}],
                system_prompt="",
                chat_params={},
                resume_state=None,
                attachments=PreparedAgentAttachments(files=[], images=[], prompt_suffix=""),
            )
        ]
        return events

    @staticmethod
    def text(events):
        return "".join(e.text for e in events if type(e).__name__ == "AgentTextDelta")

    async def test_asks_the_sdk_to_wait_for_background_agents(self):
        await self.run_turn(delta("ok"), result())
        self.assertTrue(FakeClient.options.wait_for_background_agents)

    async def test_reads_past_a_leftover_result_to_the_answer(self):
        events = await self.run_turn(
            delta("The command finished."),
            result(origin=TASK),
            delta("SECOND"),
            result(tokens=7),
        )
        self.assertEqual(self.text(events), "The command finished.\n\nSECOND")
        done = events[-1]
        self.assertEqual(type(done).__name__, "AgentDone")
        self.assertEqual(done.usage["total_tokens"], 14)

    async def test_includes_what_a_background_agent_reports_after_the_answer(self):
        events = await self.run_turn(
            delta("STARTED"), result(), delta("It said PINEAPPLE."), result(origin=TASK)
        )
        self.assertEqual(self.text(events), "STARTED\n\nIt said PINEAPPLE.")

    async def test_a_subagents_words_stay_out_of_the_reply_but_its_tools_show(self):
        events = await self.run_turn(
            delta("inside the subagent", parent="tool-1"),
            assistant(
                sdk.TextBlock("more from the subagent"),
                sdk.ToolUseBlock(id="t2", name="Bash", input={"command": "ls"}),
                parent="tool-1",
            ),
            assistant(sdk.TextBlock("The answer.")),
            result(),
        )
        self.assertEqual(self.text(events), "The answer.")
        tools = [e for e in events if type(e).__name__ == "AgentToolUpdate"]
        self.assertEqual([t.call_id for t in tools], ["t2"])

    async def test_each_turn_without_partial_text_still_shows(self):
        events = await self.run_turn(
            delta("First."), result(origin=TASK), assistant(sdk.TextBlock("Second.")), result()
        )
        self.assertEqual(self.text(events), "First.\n\nSecond.")

    async def test_a_failed_background_turn_does_not_fail_the_answer(self):
        events = await self.run_turn(
            result(origin=TASK, error=True, text="boom"), delta("fine"), result()
        )
        self.assertEqual(self.text(events), "fine")
        self.assertEqual(type(events[-1]).__name__, "AgentDone")

    def assert_failed(self, events, reason):
        self.assertEqual(type(events[-1]).__name__, "AgentError")
        self.assertIn(reason, events[-1].message)
        self.assertNotIn("AgentDone", [type(e).__name__ for e in events])

    async def test_the_answers_own_error_fails_the_message(self):
        events = await self.run_turn(result(error=True, text="OAuth session expired"))
        self.assert_failed(events, "OAuth session expired")

    async def test_a_background_error_with_no_answer_fails_the_message(self):
        events = await self.run_turn(result(origin=TASK, error=True, text="boom"))
        self.assert_failed(events, "boom")


if __name__ == "__main__":
    unittest.main()
