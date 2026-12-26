# agent-evals

An AI support agent on AWS (three versions of it), and the eval gate that checks every deploy.
The project is finished and deployed. Before you work on it, read `docs/picking-up-again.md`, then
`STATUS.md`. The reason for a design is in `DECISIONS.md`.

- Issue first, then a branch named after it (`49-langgraph-agent`), a PR, green CI, squash merge. Never
  commit to `main`.
- Merge only when the user says so: a merge that changes more than docs deploys to AWS and costs money.
- Deploying by hand, and deleting AWS resources, are the user's to do. Give them the command.
- The repo is public: no secrets, account ids or personal details in files, commits, issues or PRs.
- Traces and logs hold no conversation text and no raw user ids.
- Check every IAM policy you write with `aws accessanalyzer validate-policy`.
- A design choice gets a line in `DECISIONS.md`: since X, I chose Y, cost Z.

Checks: `uv run pytest --cov`, `uv run ruff check .`, `uv run ruff format --check .`,
`sam validate --lint --region eu-central-1`.
