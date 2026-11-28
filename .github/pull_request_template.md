## What and why

<!-- What does this change do, and which problem or issue does it address? -->

## How it was verified

- [ ] `uv run ruff check src tests scripts hatch_build.py`
- [ ] `uv run pytest -m "not arcade and not tmux"`
- [ ] Full suite, or CI
- [ ] Evaluations (`cairnmind eval run` / `cairnmind eval memory`), if the knowledge agent, retrieval or extraction changed

## Contracts

<!-- Required together with the `contract-change` label whenever this PR modifies `docs/STABLE_CONTRACT.md` or `tests/fixtures/contracts/**` (#248). Explain any change to the stable 1.x contract or safety contracts in docs/STABLE_CONTRACT.md, docs/CONTRACTS.md or docs/MEMORY_CONTRACTS.md. -->

## Not verified

<!-- Anything you could not test. -->
