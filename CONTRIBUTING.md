# Contributing Guidelines

Thanks for contributing to ep-support-triage!

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).

New to the code? Start from [docs/getting-started.md](docs/getting-started.md), [docs/architecture.md](docs/architecture.md), and [docs/testing.md](docs/testing.md).

## Important: Issue required before any Pull Request

Before opening a Pull Request, you MUST open an issue first.

The issue is required to:
- describe the problem or feature request
- allow discussion before implementation
- avoid uncoordinated or duplicated work

Pull Requests without a related issue may be closed.

## Contributions

Contributions are not limited to code. Issues, feedback, and feature suggestions are welcome.

## Pull Request Guidelines

Each PR should address a single issue.

Keep PRs small and focused to make review easier.

For large changes, multiple logical commits are allowed.

A PR that changes the behaviour of the tool must:
- keep the test suite green (`pytest -q`);
- add or update tests for the new behaviour (see [docs/testing.md](docs/testing.md));
- update the documentation it affects (`README.md`, `docs/`).

Never include secrets or customer data: API keys, real customer support bundles, real customer ticket descriptions, or private identifiers in test cases.

## Commit Requirements (DCO / Signed-off-by)

All commits must include a Signed-off-by trailer.

Use:

```sh
git commit -s -m "meaningful commit message"
```

This ensures compliance with the Developer Certificate of Origin (DCO).

## Workflow

1. Fork the repository
2. Open an issue describing your change
3. Clone the repository
   ```sh
   git clone https://github.com/glovecchi0/ep-support-triage.git
   cd ep-support-triage
   ```

4. Add your fork remote
   ```sh
   git remote add mycopy <your-fork-url>
   ```

5. Create a feature branch
   ```sh
   git checkout -b feature-branch-name
   ```

6. Set up the development environment (Python >= 3.11, git)
   ```sh
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -e '.[dev]'
   ```

7. Make your changes

8. Run the tests (under 1 second, completely offline)
   ```sh
   pytest -q
   ```

9. Commit changes with the DCO sign-off
   ```sh
   git commit -s -m "meaningful commit message"
   ```

10. Push to your fork
    ```sh
    git push mycopy feature-branch-name
    ```

11. Open a Pull Request linked to the issue

## Review & Merge Policy

- PRs require at least one approval
- Prefer "Rebase and merge" for single-commit PRs
- Use "Create merge commit" for multi-commit PRs
- Squash commits if needed before merge
