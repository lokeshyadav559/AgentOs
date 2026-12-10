from __future__ import annotations
"""The inbox tool server: ask or message the operator."""
from agentos.mcp.context import STR, McpServer, McpTool, create_mcp_server, schema


def create_inbox_mcp_server() -> McpServer:
    async def inbox_send(rt, args):
        msg = await rt.services.inbox.send(
            from_="agent", agent_id=rt.manifest.agent.id, session_id=rt.session_id,
            task_id=rt.manifest.task.id if rt.manifest.task else None,
            goal_id=rt.manifest.goal.id if rt.manifest.goal else None,
            body=args["body"],
        )
        await rt.on_inbox_note(msg)
        return {"ok": True, "messageId": msg["id"]}

    async def inbox_ask(rt, args):
        rt.expect_answer()
        msg = await rt.services.inbox.send(
            from_="agent", agent_id=rt.manifest.agent.id, session_id=rt.session_id,
            task_id=rt.manifest.task.id if rt.manifest.task else None,
            goal_id=rt.manifest.goal.id if rt.manifest.goal else None,
            kind="multiple-choice", body=args["body"], choices=args["choices"],
        )
        await rt.on_inbox_question(msg)
        # Block the tool call until the human replies (or the session is
        # destroyed) so every runner resumes the same way.
        answer = await rt.wait_for_answer()
        if answer is None:  # session cancelled/destroyed while waiting
            return {"ok": False, "messageId": msg["id"], "cancelled": True}
        await rt.on_inbox_answered()
        return {"ok": True, "messageId": msg["id"], "answer": answer}

    async def inbox_read(rt, args):
        msgs = await rt.services.inbox.open_for_session(rt.session_id)
        return {"messages": msgs}

    return create_mcp_server("inbox", [
        McpTool("inbox.send", "Send a message to the human (fire-and-forget).", inbox_send,
                schema(("body",), body=STR)),
        McpTool("inbox.ask", "Ask the human a multiple-choice question; blocks until they answer.",
                inbox_ask,
                schema(("body", "choices"), body=STR, choices={"type": "array", "items": STR})),
        McpTool("inbox.read", "Read open messages in this session's thread.", inbox_read),
    ])
