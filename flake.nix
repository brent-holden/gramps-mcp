{
  description = "Gramps Web MCP server";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
      pyproject = builtins.fromTOML (builtins.readFile ./pyproject.toml);
      source = nixpkgs.lib.cleanSourceWith {
        src = ./.;
        filter = path: _type:
          let
            base = baseNameOf path;
          in
          !(builtins.elem base [
            ".git"
            ".venv"
            ".claude"
            ".direnv"
            ".env"
            "build"
            "dist"
            "result"
            ".mypy_cache"
            ".pytest_cache"
            ".ruff_cache"
            "__pycache__"
          ])
          && !(nixpkgs.lib.hasSuffix ".egg-info" base);
      };

      # nixpkgs currently ships mcp 2.3.0, but this project requires
      # mcp>=2.4,<3. Pin the PyPI wheels until nixpkgs catches up.
      mkPython = pkgs:
        let
          py = pkgs.python3Packages;
          mcpTypes = py.buildPythonPackage {
            pname = "mcp-types";
            version = "2.4.1";
            format = "wheel";
            src = pkgs.fetchurl {
              url = "https://files.pythonhosted.org/packages/ed/d4/f2a4bf200fc0511a73e198e621ff197f4a851df90f4b9bc1d4afa5beb6ae/mcp_types-2.4.1-py3-none-any.whl";
              sha256 = "7de6ba58ee5448a5609e7b78781c84bea90d6dbf624eaee0f62ff1adc8be8f3a";
            };
            propagatedBuildInputs = [
              py.pydantic
              py.typing-extensions
            ];
            doCheck = false;
          };
          mcp = py.buildPythonPackage {
            pname = "mcp";
            version = "2.4.1";
            format = "wheel";
            src = pkgs.fetchurl {
              url = "https://files.pythonhosted.org/packages/d5/76/065b985741857b145f8b3bec92548f39ae1781d52f58e21c583c5a34ca46/mcp-2.4.1-py3-none-any.whl";
              sha256 = "172d0b4eca9ec477363d66482792d4f94fffed40d63983403bf4ed9d179f0681";
            };
            propagatedBuildInputs = [
              py.anyio
              py.httpx2
              py.jsonschema
              mcpTypes
              py.opentelemetry-api
              py.pydantic
              py.pyjwt
              py.python-multipart
              py.sse-starlette
              py.starlette
              py.typing-extensions
              py.typing-inspection
              py.uvicorn
            ] ++ py.pyjwt.optional-dependencies.crypto;
            doCheck = false;
          };
        in
        {
          inherit py mcpTypes mcp;
        };
    in
    {
      packages = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          inherit (mkPython pkgs) py mcp;

          gramps = py.buildPythonApplication {
            pname = "gramps-web-mcp";
            version = pyproject.project.version;

            src = source;

            pyproject = true;
            build-system = [ py.setuptools ];
            propagatedBuildInputs = [
              mcp
              py.httpx
              py.pydantic
              py.python-dotenv
              py.pyjwt
              py.cryptography
            ];

            doCheck = false;
            pythonImportsCheck = [ "gramps_mcp" ];

            meta = {
              description = "Model Context Protocol server for Gramps Web";
              homepage = "https://github.com/brent-holden/gramps-web-mcp";
              license = pkgs.lib.licenses.agpl3Plus;
              mainProgram = "gramps-mcp";
              platforms = pkgs.lib.platforms.unix;
            };
          };
        in
        {
          default = gramps;
          gramps-web-mcp = gramps;
        });

      apps = forAllSystems (system: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/gramps-mcp";
        };
      });

      checks = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          inherit (mkPython pkgs) py mcp;
          gramps = self.packages.${system}.default;
          toolDocsPython = py.python.withPackages (ps: [
            mcp
            ps.httpx
            ps.pydantic
            ps.python-dotenv
            ps.pyjwt
            ps.cryptography
          ]);
        in
        {
          default = gramps;

          # Console-script smoke tests for the two user-facing entry points
          # plus the tool-docs generator.
          smoke = pkgs.runCommand "gramps-web-mcp-smoke" { } ''
            mkdir -p $out
            ${gramps}/bin/gramps-mcp --help > $out/gramps-mcp-help.txt
            ${gramps}/bin/gramps-mcp-doctor --help > $out/gramps-mcp-doctor-help.txt
            ${gramps}/bin/gramps-mcp-tool-docs --help > $out/gramps-mcp-tool-docs-help.txt
          '';

          # Smoke-test the tool-docs generator end to end. Generation is checked
          # rather than compared with the checked-in docs because Python
          # 3.13+ strips docstring indentation, so its output intentionally
          # differs from docs generated on the CI's Python 3.11/3.12.
          tool-docs = pkgs.runCommand "gramps-web-mcp-tool-docs-smoke"
            {
              nativeBuildInputs = [ toolDocsPython ];
            }
            ''
              cp -r ${source} "$TMP/tool-docs-src"
              chmod -R u+w "$TMP/tool-docs-src"
              cd "$TMP/tool-docs-src"
              PYTHONPATH="$TMP/tool-docs-src/src" python -m gramps_mcp.tool_docs
              PYTHONPATH="$TMP/tool-docs-src/src" python - <<'PY' > "$out"
              import json
              import os
              from pathlib import Path

              root = Path(os.environ["TMP"]) / "tool-docs-src"
              manifest = json.loads(
                  (root / "src/gramps_mcp/tool_manifest.json").read_text()
              )
              assert manifest["tools"], "generated manifest has no tools"
              for relative in (
                  "src/gramps_mcp/tool_manifest.json",
                  "docs/tool-catalog.json",
                  "docs/tool-reference.md",
                  "docs/client-profiles.md",
              ):
                  path = root / relative
                  assert path.is_file() and path.stat().st_size > 0, relative
              print(f"tool-docs generated {len(manifest['tools'])} tools")
              PY
            '';
        });
    };
}
