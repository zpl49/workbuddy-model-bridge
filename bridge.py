#!/usr/bin/env python3
"""WorkBuddy Model Bridge entry point.

Exposes a WorkBuddy account quota as an OpenAI-compatible model provider
(Responses API and Chat Completions) for CC Switch / Codex. WorkBuddy is used
only as the model engine; the agent loop and tools stay in Codex. Backend code
lives in backend/, static GUI assets in frontend/.
"""
import asyncio

from backend.main import main

if __name__ == "__main__":
    asyncio.run(main())
