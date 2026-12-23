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
    in
    {
      packages = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          py = pkgs.python3Packages;

          # nixpkgs currently ships mcp 2.3.0, but this project requires
          # mcp>=2.4,<3. Pin the PyPI wheels until nixpkgs catches up.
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

          gramps = py.buildPythonApplication {
            pname = "gramps-web-mcp";
            version = pyproject.project.version;

            src = nixpkgs.lib.cleanSourceWith {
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

            pyproject = true;
            build-system = [ py.setuptools ];
            propagatedBuildInputs = [
              mcp
              py.httpx
              py.pydantic
              py.python-dotenv
            ];

            doCheck = false;
            pythonImportsCheck = [ "gramps_mcp" ];

            meta = {
              description = "Model Context Protocol server for Gramps Web";
              homepage = "https://github.com/brent-holden/gramps-mcp";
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

      checks = forAllSystems (system: {
        default = self.packages.${system}.default;
      });
    };
}
