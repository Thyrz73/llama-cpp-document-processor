# Contributing

Bug reports, fixes and improvements are welcome. This guide describes the workflow; the [architecture guide](docs/architecture.md) explains how the code is organized and where to make common changes.

## Workflow

1. For a large change, open an [issue](https://github.com/Thyrz73/llama-cpp-document-processor/issues) first to agree on the approach.
2. Branch from `develop`, and open the pull request against `develop`.
3. Set up the tools as described in the README's [Development](README.md#development) section, then run every check before pushing:

   ```bash
   .venv/bin/ruff format --check .
   .venv/bin/ruff check .
   .venv/bin/mypy
   .venv/bin/python -m coverage run -m unittest discover -s tests
   .venv/bin/python -m coverage report
   node --test tests/test_polling.js
   ```

   Frontend tests use Node 22’s built-in `node:test` runner and `node:assert/strict`; no dependency installation is needed. The suites run sequentially because real interface modules share state and browser globals. Each scenario gets a fresh simulated DOM, explicitly settled requests, manually controlled timers and automatic cleanup of globals. Filter scenarios with `node --test --test-name-pattern="visibility" tests/test_polling.js`.

   Check JS, HTML and CSS formatting with the locked development tool:

   ```bash
   npm ci --ignore-scripts
   npm run format:check
   ```

   Apply formatting with `npm run format`; `npm test` is an alias for the Node test command above. Prettier 3.6.2 is the only npm dependency, pinned exactly in `package.json` and integrity-locked in `package-lock.json`. It provides one formatter for JS, HTML and CSS without a build step or browser dependency. CI uses `npm ci`; no command downloads an unpinned formatter. The scripts target source JS, CSS and HTML plus the test helpers and tooling configuration; generated assets and translation catalogs are outside their scope.

   `.prettierrc.json` uses strict HTML whitespace sensitivity to preserve spacing around inline elements. Review template changes carefully: keep Jinja expressions and literal textarea/pre content intact, and run the Python template/report tests after formatting templates. To update the formatter deliberately, run `npm install --save-dev --save-exact prettier@<version>` and commit both npm manifests with the formatting changes and checks.

   Apply Python formatting locally with `.venv/bin/ruff format .`. Ruff checks import sorting (`I`), bug-prone constructs (`B`), Python 3.12 modernization (`UP`) and simplifications (`SIM`), in addition to the core rules. Keep any rule exceptions local and explain why they preserve existing behavior.

   Use Python 3.12 and install the locked tools with `.venv/bin/python -m pip install --require-hashes -r requirements-dev.txt` (Ruff 0.17.3, MyPy 2.4.1 and Coverage 7.17.2).

   Coverage uses the settings in `pyproject.toml`: statements and branches in `app.py` and `document_processor`, including worker/reader threads. Tests, support doubles and benchmark scripts are outside the measured application. Separate test subprocesses still run but their coverage is not merged. Before consolidating fixtures, the 353-test Python 3.12.16 suite at `41ca1c5` measured **96.23% combined coverage** (2,994/3,087 statements, **96.99%**; 756/810 branches, **93.33%**). The initial CI minimum is **96%**, the integer floor of that measured baseline. Keep the same scope when comparing results; coverage measures execution, not correctness.

   The commands above start a fresh measurement and enforce the minimum, exactly as CI does. Inspect uncovered lines with `coverage report`, or generate ignored local reports:

   ```bash
   .venv/bin/python -m coverage html
   .venv/bin/python -m coverage xml
   ```

   `htmlcov/`, `.coverage*` and `coverage.xml` stay local. A plain `.venv/bin/python -m unittest discover -s tests` remains useful for a quick run; it does not refresh coverage.

   MyPy applies stronger checks only to the modules listed in `pyproject.toml`. See the [dictionary contracts](docs/type-contracts.md) for required/optional fields and the remaining dynamic boundaries. After the normal `.venv/bin/mypy` check, verify the selected modules in full strict mode:

   ```bash
   .venv/bin/mypy --strict --follow-imports=silent \
     -m document_processor.contracts -m document_processor.config \
     -m document_processor.prompts -m document_processor.environment \
     -m document_processor.settings
   ```

   CI runs the same checks, and also checks syntax, an offline benchmark plan, Compose and Docker packaging.
4. Add or update tests for the behavior you change, and update the documentation in the same pull request.

## Shared Python test doubles

`tests/support.py` supplies only a word-count/identity mixin, a chat delta constructor and a finite SSE response. It imports no application code and owns no mutable model state. `FakeModel` in `test_v2.py` and `WordModel` in `test_reliability.py` keep their identities, call records, failure controls and completion text next to their assertions; each suite resets its own controls. Live and metric tests share the SSE response while encoding tests retain their real Requests adapter, UTF-8 bodies and byte fragmentation. Test discovery names remain unchanged. Run a focused suite with `.venv/bin/python -m unittest discover -s tests -p test_live.py`.

## Report publication changes

Use the [terminal-state sequence](docs/architecture.md#successful-report-completion) when changing saving, worker failure handling or startup recovery. Check who owns the attempt before and after the durable intent commit, and keep the saving step, attempt and job success in one transaction. Run `.venv/bin/python -m unittest discover -s tests -p test_report_publication.py` for the fault cases and see the [release restore check](docs/releasing.md#save-the-current-image-and-complete-state) for deployment verification.

## Commits

- Make one logical change per commit; every commit should pass the checks.
- Write the subject in the [Conventional Commits](https://www.conventionalcommits.org/) style: `feat:`, `fix:`, `perf:`, `refactor:`, `test:`, `docs:`, `build:`, `ci:` or `chore:`, then a short summary. Use the body to explain what changed and why.
- Keep formatting separate from content: reformat in a commit of its own, then list that commit in [.git-blame-ignore-revs](.git-blame-ignore-revs) so that `git blame` skips it.
- Write code, comments and commit messages in English. Interface text goes in both languages of `static/translations.json`.

## Updating dependencies

Dependencies are declared with version ranges in `requirements.in` (runtime) and `requirements-dev.in` (tools). The installed `requirements.txt` and `requirements-dev.txt` files are hash-locked for Linux and Python 3.12; never edit them by hand. After changing a `.in` file, regenerate both locks with pip-tools, runtime first:

```bash
.venv/bin/python -m pip install pip-tools
.venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url -o requirements.txt requirements.in
.venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url -o requirements-dev.txt requirements-dev.in
```

`tests/test_dependencies.py` checks that both locks agree. The Docker base image is pinned by digest. [Dependabot](.github/dependabot.yml) proposes weekly updates for Python packages, the base image and GitHub Actions on `develop`.

## Private data

Never commit secrets, private configuration, PDFs, reports or job data. Keep personal notes and test documents in `local/`, which Git ignores. Bug reports should include the revision and the relevant logs, but no secrets or document content.
