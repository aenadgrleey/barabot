"""Agent mode: the bot answers plain messages with a model that uses the MCP connector's tools.

A user writes "find me a 2-room flat in Novi Sad under 600€ in @nsbaraholka"
or "what am I subscribed to?" and the bot does it. Commands and the /addsub
draft keep their messages; the agent takes the text nothing else takes.

    agent.py       `Agent`: one turn, a small tool-calling loop over a
                   `ToolModel` (model.py), with the user's recent
                   conversation (history.py), spend and events
    model.py       the model interface; OpenRouterModel implements it
    history.py     the last messages per user, a day at most
    proposals.py   changes waiting for the user's Confirm

The tools are the connector's own, called in-process as the user
(barabot/domains/mcp/local.py), and the connector's INSTRUCTIONS are part
of the agent's prompt: one definition serves a user's own agent over /mcp
and this one. A tool that is not read-only is never run by the loop; the
bot shows the call and runs it on Confirm (barabot/domains/bot/agent.py).

The bot is one surface of the agent, the CLI (`python -m barabot agent
ask`) the other: it prints the same turn instead of sending it.
"""
