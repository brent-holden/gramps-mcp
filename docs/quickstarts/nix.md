# Nix quickstart

The repository is a Nix flake that builds the `gramps-web-mcp` package for
Linux and macOS on x86_64 and aarch64. The flake pins `mcp` and `mcp-types`
2.4.1 wheels because nixpkgs may still ship an older MCP SDK.

## Prerequisites

- Nix with flakes enabled (`nix-command` and `flakes`).
- A Gramps Web URL and credentials.

If flakes are not enabled globally, prefix commands with:

```bash
nix --extra-experimental-features 'nix-command flakes'
```

## 1. Build and run

From the repository root:

```bash
nix build .#gramps-web-mcp
./result/bin/gramps-mcp --help
./result/bin/gramps-mcp-doctor --help
```

Run without creating a `result` symlink:

```bash
nix run .#gramps-web-mcp -- --help
```

Or install into your profile:

```bash
nix profile install .#gramps-web-mcp
gramps-mcp --help
```

The flake's `apps.default` entry runs `gramps-mcp`, and `checks` builds the
package.

## 2. Configure credentials

```bash
install -d -m 700 ~/.config/gramps-mcp
${EDITOR:-nano} ~/.config/gramps-mcp/gramps.env
chmod 600 ~/.config/gramps-mcp/gramps.env
```

```dotenv
GRAMPS_API_URL=https://gramps.example.com
GRAMPS_USERNAME=your-username
GRAMPS_PASSWORD=your-password
```

The server reads this file by default; set `GRAMPS_MCP_CONFIG` to override
it. Do not place credentials in the Nix store or in a flake output.

## 3. Register with an MCP client

Use the absolute path to the profile or build output:

```text
/home/you/.nix-profile/bin/gramps-mcp
```

For Claude Code:

```bash
claude mcp add --scope user gramps -- "$HOME/.nix-profile/bin/gramps-mcp"
```

For Claude Desktop, set `command` to that path and `GRAMPS_MCP_CONFIG` to the
env file. See the [Claude Desktop quickstart](claude-desktop.md).

## 4. Verify

```bash
gramps-mcp-doctor
nix flake check
```

The committed `flake.lock` pins nixpkgs. Use
`nix flake check --no-update-lock-file` and
`nix build --no-update-lock-file .#gramps-web-mcp` for reproducible
verification, or run `./scripts/nix-verify.sh` from the repository root. The
wrapper uses a native `nix` when available and otherwise falls back to the
pinned `docker.io/nixos/nix:2.28.3` image through podman or docker.

## Notes

- The package version comes from `pyproject.toml`.
- `doCheck` is disabled for the application build; use the repository's
  Python test suite for behavioral verification.
- The flake filters `.env`, `.venv`, `.git`, caches, and build artifacts out
  of the source tree.

## Next steps

- [Privacy mode](../privacy.md) and
  [write safety](../write-safety.md).
- [Troubleshooting](../troubleshooting.md) for Nix build and runtime issues.