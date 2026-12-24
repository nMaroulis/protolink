# Contributing to Protolink

First off, thank you for your interest in contributing to Protolink!

This document describes how to set up a development environment, coding standards and the preferred contribution workflow.

---

## Getting Started

### Prerequisites

- Python 3.11+ (as advertised in the project badges)
- [uv](https://github.com/astral-sh/uv) **recommended** or `pip`
- Git

### Clone the repository

```bash
git clone https://github.com/nMaroulis/protolink.git
cd protolink
```

### Install dependencies

Install the locked development environment:

```bash
uv sync --locked
source .venv/bin/activate
```

This installs editable ProtoLink, test integrations, Ruff, ty and pre-commit. Model-provider SDKs,
local llama.cpp bindings and notebooks are opt-in: for example, `uv sync --locked --extra openai`.
Focused groups are available with `uv sync --locked --no-default-groups --group test`
(or `lint`, `typing`, `build`).

To exercise the real hosted-provider SDKs and tokenizer as well, use
`uv sync --locked --no-default-groups --group sdk-test`. The SDK tests intercept requests locally;
they do not require provider credentials or send requests to hosted services.

For an existing pip workflow:

```bash
python -m pip install -e ".[test,mcp,telemetry]"
```

The published `test`, `build` and full `dev` extras remain supported for compatibility.
Use the dependency groups for new contributor workflows.

Commit `uv.lock` changes alongside dependency changes. Run `uv lock` after editing requirements;
use `uv lock --upgrade` for an intentional refresh. Runtime requirements remain flexible for library users.
CI tests the lock, including hosted-provider SDKs, on Python 3.11, 3.13 and 3.14 and separately resolves
the minimum direct and latest dependencies to detect compatibility problems. Dependency minimums should
reflect tested API requirements.

---

## Development Workflow

The preferred way to contribute is via the **standard GitHub fork-and-pull-request** workflow.

1. **Fork the repository** on GitHub

   - Go to the main Protolink repository.
   - Click **Fork** to create your own copy under your GitHub account.

2. **Clone your fork** locally

   ```bash
   git clone https://github.com/<your-username>/protolink.git
   cd protolink
   ```

   Optionally, add the original repo as `upstream` so you can sync later:

   ```bash
   git remote add upstream https://github.com/nMaroulis/protolink.git
   ```

3. **Create a feature branch** for your change

   ```bash
   git checkout -b feature/my-change
   ```

4. **Make your changes** in the codebase and/or documentation.

5. **Run formatting and linting**:

   ```bash
   # Format code
   ruff format .

   # Lint and auto-fix
   ruff check . --fix
   ```

6. **Run the test suite**:

   ```bash
   pytest -v tests
   ```

7. (Optional) **Preview documentation changes**:

   ```bash
   cd docs
   npm install
   npm run start
   # open http://localhost:3000/protolink/
   ```

8. **Commit with a clear message** and push to *your fork*:

   ```bash
   git add .
   git commit -m "Short, descriptive message"
   git push origin feature/my-change
   ```

9. **Open a Pull Request** from your fork to `main` on the upstream repository and briefly describe:

   - What change you are making
   - Why it is needed
   - Any breaking changes or migration steps

---

## Code Style

Protolink uses **Ruff** for linting and formatting.

- Prefer running `ruff format .` before committing.
- Use `ruff check . --fix` to automatically address common issues.
- Keep functions and modules focused and small where it makes sense.

If `ruff` reports issues you are unsure how to fix, feel free to ask in the Pull Request.

This project follows **PEP 604**. Please use the `X | Y` union type syntax (e.g. `str | None`) rather than `typing.Union` or `typing.Optional`.

---

## Type Checking

Protolink uses **ty** for type checking. Run type checks with:

```bash
uv run --locked ty check protolink
```

### Upgrading Ruff and ty

Exact pins keep local checks, CI and the published `test` extra consistent.
To upgrade, edit both copies of each pin in `pyproject.toml` (the `test` extra
and the `lint` or `typing` group). Update the Ruff hook's `rev` in
`.pre-commit-config.yaml` to the matching `vX.Y.Z` tag. A lockfile refresh
alone cannot move past an exact pin.

```bash
uv lock --upgrade-package ruff --upgrade-package ty
uv sync --locked --inexact
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync ty check protolink
```

---

## Tests

- All new features should include tests when possible.
- Bug fixes should include a regression test demonstrating the issue.
- Existing tests must pass before a PR is merged.

Run tests with:

```bash
uv sync --locked --no-default-groups --group test
uv run --no-sync pytest tests
```

The test group includes `pytest-asyncio`; installing `pytest` alone is not enough
to run the async tests. Pytest checks for that plugin before collecting tests.
It also includes MCP, YAML and telemetry integrations. Langfuse compatibility tests use the real SDK
with an in-memory exporter; no account or network export is required.

If your change requires additional test fixtures or helper utilities, place them in the appropriate `tests/` module.

---

## Infer-loop Benchmark

Changes to `protolink/llms/prompts/`, infer-loop parsing, action selection, retry behavior, tools or agent delegation
should include a controlled before-and-after benchmark run. The benchmark is repository tooling under `benchmarks/`,
outside the installable `protolink` package.

Run a fast check while developing:

```bash
python -m benchmarks.infer_loop \
  --provider ollama \
  --model <model> \
  --suite smoke
```

For a reviewable comparison, record a baseline before the change and run the same core suite afterward:

```bash
python -m benchmarks.infer_loop \
  --provider ollama \
  --model <model> \
  --suite core \
  --seed 1337 \
  --repetitions 2 \
  --run-name infer-before

python -m benchmarks.infer_loop \
  --provider ollama \
  --model <model> \
  --suite core \
  --seed 1337 \
  --repetitions 2 \
  --run-name infer-after \
  --baseline benchmark_results/infer-before/summary.json
```

Keep the provider, exact model build, model parameters, action mode, suite selection, seed, attempts, repetitions,
warm-up, hardware and host load as consistent as practical. In the pull request, report the strict score before and
after, fixed or regressed cases, strict-first-attempt median and p95 latency, paired timing delta and the
cache-sensitive repeat signal. Timing is diagnostic and does not replace correctness.

See the [infer-loop benchmark documentation](https://nmaroulis.github.io/protolink/docs/infer-loop-benchmark/) and
the repository's [`benchmarks/infer_loop/README.md`](benchmarks/infer_loop/README.md) for scoring, artifacts, timing
semantics, filters and limitations. Generated `benchmark_results/` artifacts are ignored by Git; attach or summarize
the relevant results in the pull request instead of committing them.

---

## Documentation

- User-facing changes should be reflected in the docs under `docs/`.
- The README should stay focused on a high-level overview and quick start.
- Detailed guides and reference material belong in the Docusaurus documentation.

To build/preview the docs locally:

```bash
cd docs
npm install
npm run start
npm run build
```

Documentation deployment is handled by the GitHub Pages workflow after pushes to `main`.

---

## Reporting Issues & Feature Requests

If you encounter a bug or have an idea for an enhancement:

1. Search existing issues to avoid duplicates.
2. Open a new issue with:
   - Clear description of the problem or feature
   - Steps to reproduce (for bugs)
   - Expected vs actual behavior
   - Environment details (Python version, OS, etc.)

---

## Code of Conduct

Please be respectful and constructive in all interactions.

By participating in this project you agree to follow our community guidelines and to keep discussions inclusive and professional.

---

Thank you again for contributing to Protolink!
