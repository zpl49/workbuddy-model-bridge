#!/usr/bin/env python3
"""CodeBuddy Bridge entry point.

Wraps the WorkBuddy CLI as an OpenAI-compatible provider (Responses API and
Chat Completions) for CC Switch / Codex. Backend lives in backend/, static
GUI assets in frontend/.
"""
import asyncio

from backend.main import main

if __name__ == "__main__":
    asyncio.run(main())
