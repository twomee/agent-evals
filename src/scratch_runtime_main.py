"""The file the hand-built agent's AgentCore Runtime runs (EntryPoint). At the root of its zip.

Same reason as runtime_main.py: run from the zip root, so `scratch_agent` and `common` import
as packages.
"""

from scratch_agent.main import serve

if __name__ == "__main__":
    serve()
