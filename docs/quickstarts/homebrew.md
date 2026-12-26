# Homebrew quickstart

The repository contains a Homebrew formula at
`Formula/gramps-web-mcp.rb`. It installs the `gramps-mcp`,
`gramps-mcp-doctor`, and `gramps-mcp-tool-docs` commands into a Python
virtualenv managed by Homebrew.

> The public tap is `brent-holden/homebrew-gramps-web-mcp`. The formula's stable
> URL points at the PyPI sdist for the released version.

## Prerequisites

- macOS or Linux with [Homebrew](https://brew.sh/).
- A Gramps Web URL and credentials.
- Xcode command-line tools on macOS if a source build needs them.

## 1. Install from the tap

```bash
brew tap brent-holden/gramps-web-mcp
brew trust brent-holden/gramps-web-mcp   # one-time on Homebrew with tap trust
brew install gramps-web-mcp
```

`brew trust` is a one-time Homebrew security step for third-party taps. It is
stored in `~/.homebrew/trust.json`; you only need it again if you untap and
later tap again. Use `brew trust --formula
brent-holden/gramps-web-mcp/gramps-web-mcp` if you prefer to trust only this
formula.

Homebrew installs the formula's Python and native dependencies. The formula
currently uses `python@3.15` and excludes `certifi`, `cryptography`,
`pydantic`, and `rpds-py` from the Python resources so they come from
Homebrew.

## Install from a checkout (development)

To test local formula changes instead of the published tap:

```bash
git clone https://github.com/brent-holden/gramps-web-mcp.git
cd gramps-mcp
brew tap brent-holden/gramps-web-mcp "$PWD"
brew trust brent-holden/gramps-web-mcp   # one-time on Homebrew with tap trust
brew install --build-from-source brent-holden/gramps-web-mcp/gramps-web-mcp
```

Verify the commands:

```bash
gramps-mcp --help
gramps-mcp-doctor --help
gramps-mcp-tool-docs --help
```

### Verify the formula end to end

On a Homebrew host, `scripts/verify-homebrew.sh` runs the same tap, fetch,
build/install, and `brew test` sequence used for release validation. It taps
this checkout by default and never creates a repository:

```bash
./scripts/verify-homebrew.sh
```

If `brew` is not installed, the wrapper exits with a clear message. It reuses
an existing tap only when the source matches, and fails rather than verifying
a different source than requested.

To verify the published tap instead of a checkout, use `--tap-url` and
`--trust`. If the checkout tap is already present, uninstall the formula first
if needed (`brew untap` refuses while it is installed), then replace the tap
and verify:

```bash
brew uninstall brent-holden/gramps-web-mcp/gramps-web-mcp  # if installed
brew untap brent-holden/gramps-web-mcp
./scripts/verify-homebrew.sh \
  --trust \
  --tap-url https://github.com/brent-holden/homebrew-gramps-web-mcp
```

`--retap` performs the untap/tap replacement, but only after the formula is
uninstalled.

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

The server reads `~/.config/gramps-mcp/gramps.env` by default. Set
`GRAMPS_MCP_CONFIG` to use a different path.

## 3. Register with an MCP client

Use the Homebrew-managed executable, typically:

```text
$(brew --prefix)/bin/gramps-mcp
```

For Claude Code:

```bash
claude mcp add --scope user gramps -- "$(brew --prefix)/bin/gramps-mcp"
```

For Claude Desktop, set `command` in `claude_desktop_config.json` to the same
path and point `GRAMPS_MCP_CONFIG` at the env file. See the
[Claude Desktop quickstart](claude-desktop.md).

## 4. Verify

```bash
gramps-mcp-doctor
claude mcp get gramps   # when using Claude Code
```

## Upgrade and maintenance

After updating the checkout or tapping a newer formula:

```bash
brew update
brew upgrade brent-holden/gramps-web-mcp/gramps-web-mcp
```

A plain `brew tap brent-holden/gramps-web-mcp` uses the published tap, and the
install/upgrade commands work unchanged. On Homebrew versions with tap trust,
run `brew trust brent-holden/gramps-web-mcp` once after tapping. Maintainers
refresh the formula's PyPI URL, SHA, and Python resources during the release
process; see
[RELEASING.md](https://github.com/brent-holden/gramps-web-mcp/blob/main/RELEASING.md#5-homebrew-refresh-after-pypi-publish).
The external tap-creation, publication, and verification steps are in
[RELEASING.md §11](https://github.com/brent-holden/gramps-web-mcp/blob/main/RELEASING.md#11-homebrew-tap-naming-and-external-runbook).
The in-repo formula remains the fallback source of truth.

## Next steps

- [Privacy mode](../privacy.md) and
  [write safety](../write-safety.md).
- [Troubleshooting](../troubleshooting.md) for formula, Python, and
  connection issues.