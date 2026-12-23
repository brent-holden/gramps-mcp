# Releasing

1. Update the version in `pyproject.toml`, `src/gramps_mcp/__init__.py`, and
   `mcpb/manifest.json` (semantic versioning: patch for fixes, minor for
   features, major for breaking changes).
2. If tools were added, removed, or renamed, regenerate the regression
   fixtures:
   ```bash
   .venv/bin/python - <<'PY'
   from pathlib import Path
   import anyio
   from gramps_mcp.server import build_server

   read = sorted(
       tool.name
       for tool in anyio.run(build_server(enable_writes=False).list_tools)
   )
   write = sorted(
       tool.name
       for tool in anyio.run(
           build_server(enable_writes=True, enable_admin=True).list_tools
       )
       if tool.name not in set(read)
   )
   Path("tests/fixtures/read_tools.txt").write_text("\n".join(read) + "\n")
   Path("tests/fixtures/write_tools.txt").write_text("\n".join(write) + "\n")
   PY
   ```
3. Run the checks:
   ```bash
   ruff check src tests
   mypy src/gramps_mcp --ignore-missing-imports
   pytest -q
   ./scripts/integration-test.sh
   python -m build
   ./scripts/build-mcpb.sh
   ```
4. Commit, merge to `main`, and create a GitHub release tagged `vX.Y.Z`.

The release workflow then:

- publishes the `gramps-web-mcp` distribution to PyPI using trusted publishing;
- pushes `ghcr.io/brent-holden/gramps-mcp:X.Y.Z` and `latest`;
- attaches the `.mcpb` bundle to the GitHub release.

## One-time PyPI setup

The PyPI distribution name is `gramps-web-mcp` (the `gramps-mcp` name belongs
to another project). Configure a trusted publisher for this repository:

- PyPI project: `gramps-web-mcp`
- Owner: `brent-holden`
- Repository: `gramps-mcp`
- Workflow: `release.yml`
- Environment: leave blank unless the workflow is changed to use one

Until that publisher exists, the PyPI job will fail; the container and MCPB
jobs are independent.