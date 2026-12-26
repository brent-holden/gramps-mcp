variable "region" {
  type        = string
  description = "Nomad region."
  default     = "global"
}

variable "namespace" {
  type        = string
  description = "Nomad namespace."
  default     = "default"
}

variable "datacenters" {
  type        = list(string)
  description = "Eligible Nomad datacenters."
  default     = ["dc1"]
}

variable "node_name" {
  type        = string
  description = "Node that owns the gramps-mcp-config host volume. Empty matches any node."
  default     = ""
}

variable "http_port" {
  type        = number
  description = "Host port for the streamable HTTP MCP endpoint."
  default     = 8000
}

variable "image" {
  type        = string
  description = "Gramps MCP image. Pin a release in production."
  default     = "ghcr.io/brent-holden/gramps-web-mcp:0.7.0"
}

variable "config_volume" {
  type        = string
  description = "Host volume for the persistent audit log and downloads."
  default     = "gramps-mcp-config"
}

variable "api_url" {
  type        = string
  description = "Gramps Web base URL, without /api."
  default     = "http://grampsweb.service.consul:5001"
}

variable "toolsets" {
  type        = string
  description = "Comma-delimited tool categories."
  default     = "all"
}

variable "enable_writes" {
  type        = bool
  description = "Enable write tools. Requires an editor/owner Gramps user."
  default     = false
}

variable "enable_admin" {
  type        = bool
  description = "Enable administrative tools. Requires enable_writes."
  default     = false
}

variable "log_level" {
  type        = string
  description = "Server log level."
  default     = "INFO"
}

job "gramps-mcp" {
  type        = "service"
  region      = var.region
  namespace   = var.namespace
  datacenters = var.datacenters

  constraint {
    attribute = "${attr.unique.hostname}"
    operator  = var.node_name == "" ? "regexp" : "="
    value     = var.node_name == "" ? ".*" : var.node_name
  }

  update {
    max_parallel      = 1
    min_healthy_time  = "15s"
    healthy_deadline  = "5m"
    progress_deadline = "10m"
    auto_revert       = true
  }

  group "gramps-mcp" {
    count = 1

    restart {
      attempts = 3
      interval = "30m"
      delay    = "15s"
      mode     = "delay"
    }

    network {
      mode = "host"

      port "http" {
        static = var.http_port
      }
    }

    volume "config" {
      type            = "host"
      source          = var.config_volume
      access_mode     = "single-node-multi-writer"
      attachment_mode = "file-system"
    }

    task "init-config" {
      driver = "podman"

      lifecycle {
        hook = "prestart"
      }

      config {
        image   = "docker.io/library/busybox:1.37"
        command = "sh"
        args = [
          "-c",
          "set -eu; install -d -m 0700 -o 10001 -g 10001 /config; install -d -m 0700 -o 10001 -g 10001 /config/downloads; install -d -m 0700 -o 10001 -g 10001 /config/journal"
        ]
      }

      volume_mount {
        volume      = "config"
        destination = "/config"
      }

      resources {
        cpu    = 100
        memory = 64
      }
    }

    task "server" {
      driver = "podman"
      user   = "10001:10001"

      kill_timeout   = "30s"
      shutdown_delay = "10s"

      config {
        image        = var.image
        force_pull   = false
        ports        = ["http"]
        network_mode = "host"
        args = [
          "--transport", "streamable-http",
          "--host", "0.0.0.0",
          "--port", "${var.http_port}",
        ]
      }

      env {
        GRAMPS_API_URL           = var.api_url
        GRAMPS_MCP_ENABLE_WRITES = var.enable_writes ? "true" : "false"
        GRAMPS_MCP_ENABLE_ADMIN  = var.enable_admin ? "true" : "false"
        GRAMPS_MCP_TOOLSETS      = var.toolsets
        GRAMPS_MCP_AUDIT_LOG     = "/config/audit.log"
        GRAMPS_MCP_DOWNLOAD_DIR  = "/config/downloads"
        GRAMPS_MCP_JOURNAL_DIR   = "/config/journal"
        GRAMPS_MCP_LOG_LEVEL     = var.log_level
      }

      # Render secrets directly into the task environment. The destination is
      # relative to the task directory, so the file is
      # $NOMAD_SECRETS_DIR/gramps.env. env=true parses the rendered dotenv
      # file, and change_mode=restart makes rotation restart the server.
      # toJSON quotes/escapes values so whitespace, '#', quotes, backslashes,
      # and newlines cannot truncate or inject entries.
      template {
        destination = "secrets/gramps.env"
        perms       = "0600"
        env         = true
        change_mode = "restart"
        data        = <<EOF
{{ with nomadVar "nomad/jobs/gramps-mcp" }}
GRAMPS_USERNAME={{ .username | toJSON }}
GRAMPS_PASSWORD={{ .password | toJSON }}
GRAMPS_ACCESS_TOKEN={{ .access_token | toJSON }}
GRAMPS_REFRESH_TOKEN={{ .refresh_token | toJSON }}
GRAMPS_MCP_HTTP_TOKEN={{ .http_token | toJSON }}
{{ end }}
EOF
      }

      volume_mount {
        volume      = "config"
        destination = "/config"
      }

      resources {
        cpu    = 500
        memory = 512
      }

      service {
        name     = "gramps-mcp"
        port     = "http"
        provider = "consul"
        address  = "${attr.unique.network.ip-address}"

        check {
          type     = "http"
          path     = "/health"
          interval = "30s"
          timeout  = "5s"

          check_restart {
            limit = 3
            grace = "30s"
          }
        }
      }
    }
  }
}
