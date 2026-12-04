"""The file AgentCore Runtime runs (EntryPoint). It sits at the root of the code zip.

Why a separate file: the Runtime runs a script by path, and Python puts that script's folder on
sys.path. Running agent/main.py directly would put agent/ there, and `import agent` would fail.
From the zip root, the `agent` and `common` packages import normally.
"""

from agent.main import serve

if __name__ == "__main__":
    serve()
