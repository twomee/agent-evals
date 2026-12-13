"""The file AgentCore Runtime runs (EntryPoint). It sits at the root of the code zip.

Why a separate file: the Runtime runs a script by path, and Python puts that script's folder on
sys.path. Running strands_agent/main.py directly would put strands_agent/ there, and the
package import would fail. From the zip root, `strands_agent` and `common` import normally.
"""

from strands_agent.main import serve

if __name__ == "__main__":
    serve()
