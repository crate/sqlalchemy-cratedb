# CrateDB Python developer guide

## Setup

To start things off, bootstrap the sandbox environment:

    git clone https://github.com/crate/sqlalchemy-cratedb
    cd sqlalchemy-cratedb
    source bootstrap.sh

This command should automatically install all prerequisites for the
development sandbox and drop you into the virtualenv, ready for invoking
further commands.

## Running Tests

Verify code by running all linters and software tests:

    poe check

The test suite starts a CrateDB instance using Docker. Select the CrateDB version with a tag of the official `crate` image (default: `latest`), or `nightly` for `crate/crate:nightly`:
version using the tag of the `crate/crate` image, the default is `latest`:

    export CRATEDB_VERSION=6.4.6
    poe test

Run specific tests:

    pytest -k SqlAlchemyCompilerTest
    pytest -k test_score

    # Integration tests, written as doctests.
    pytest tests/test_documentation.py

    # Freeze or kill one of three CrateDB nodes. Deselected by default.
    pytest -m failover

Format code:

    poe format

## Pre-commit hooks

The repository ships a `.pre-commit-config.yaml` that runs the same linters
as CI (`ruff check` + `ruff format --check`) on every commit. To install:

    pip install pre-commit
    pre-commit install

After that, linting runs automatically before each `git commit`. To run it
manually across all files:

    pre-commit run --all-files


## Preparing a release

On branch `main`:

-   Add a section for the new version in the `CHANGES.md` file.
-   Commit your changes with a message like `Release x.y.z`.
-   Create a tag, and push to remote.
    This will trigger a GitHub action which releases the new version to PyPi.
    ```shell
    git tag 0.36.1
    git push --tags
    ```
-   On GitHub, designate a new release, copying in the relevant section
    from the CHANGELOG.
    https://github.com/crate/sqlalchemy-cratedb/releases

Optionally, build the package and upload to PyPI manually.
```shell
poe release
```


## Writing documentation

The docs live under the `docs` directory.

The docs are written with [ReStructuredText] and Markdown,
and will be processed with [Sphinx].

Build the docs by running:

    ./bin/sphinx

The output can then be found in the `out/html` directory.

The docs are automatically built from Git by [Read the Docs]. There is
nothing special you need to do to get the live docs to update.


[Read the Docs]: http://readthedocs.org
[ReStructuredText]: https://docutils.sourceforge.net/rst.html
[Sphinx]: https://sphinx-doc.org/
