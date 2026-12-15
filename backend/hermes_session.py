"""Two-phase Hermes resume, run by the managed Hermes Python interpreter."""

import asyncio
import json
import sys
from argparse import Namespace


async def run_attached(args, *, receive_prompt):
    from hermes_cli.gateway_chat import check_resume_policy
    from hermes_cli.gateway_chat_view import GatewayChatView
    from hermes_cli.gateway_client import connect_gateway
    from hermes_cli.stream_json import StreamJsonEmitter

    async with connect_gateway() as client:
        snapshot = await client.rpc("session.resume", session_id=args.resume, omit_messages=True)
        check_resume_policy(args, snapshot)
        emitter = StreamJsonEmitter(model=args.model)
        view = GatewayChatView(client, snapshot, quiet=True, emitter=emitter, resumed=True)
        emitter.bind_session(view.session_id)
        # Bind and submit on this same attachment. A preflight lookup from a
        # separate client can race a title change or a compression successor.
        # The logical owner can survive a reset. The gateway returns the
        # physical target's stored message count without loading its transcript.
        count = snapshot.get("message_count")
        has_history = type(count) is int and count > 0 or bool(snapshot.get("messages"))
        prompt = receive_prompt(view.session_id, has_history)
        if not prompt:
            return 1
        return await view.run(prompt, oneshot=True)


def read_prompt(session_id, has_history):
    print(json.dumps({"type": "agora.session", "session_id": session_id, "has_history": has_history}), flush=True)
    return sys.stdin.read()


if __name__ == "__main__":
    session, model, reasoning, cwd = sys.argv[1:]
    args = Namespace(resume=session, model=model, reasoning=reasoning, in_dir=cwd,
                     provider="google-ai-ultra", yolo=True, accept_hooks=True)
    sys.exit(asyncio.run(run_attached(args, receive_prompt=read_prompt)))
