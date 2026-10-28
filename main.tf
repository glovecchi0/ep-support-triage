# 1. Fetch current public IP of the workstation running Terraform
data "http" "my_public_ip" {
  url = "https://api4.ipify.org"
}

locals {
  current_workstation_ip_cidr = "${chomp(data.http.my_public_ip.response_body)}/32"
}

# 2. Generate automated dummy credentials to satisfy upstream validation rules
resource "random_password" "dummy_credentials" {
  length  = 16
  special = false
}

# 3. Provision official RKE2 cluster via suse-ep-toolkit
module "rke2_cluster" {
  source = "git::git@github.com:rancher/suse-ep-toolkit.git//projects/google-cloud/rke2?ref=main"

  prefix         = var.prefix
  project_id     = var.project_id
  region         = var.region
  zone           = var.zone
  instance_count = 3
  instance_type  = "e2-standard-4"
  ami_id         = "opensuse-leap-16-0-v20260629-x86-64"

  # Pass dummy values satisfying length() >= 12 checks in upstream variables.tf
  longhorn_admin_password = random_password.dummy_credentials.result
  app_collection_username = "dummy-admin"
  app_collection_password = random_password.dummy_credentials.result

  # Disable non-essential services to minimize provisioning time
  longhorn_enabled = false
  suse_ai_enabled  = false
  gpu_count        = 0
}

# 4. Strict GCP Ingress Firewall: Only allow the current Terraform executor IP
# The network created by the first server module is named: <prefix>-server-1-vpc
resource "google_compute_firewall" "allow_triage_and_webui" {
  depends_on = [module.rke2_cluster]

  name    = "${var.prefix}-allow-triage-webui"
  network = "${var.prefix}-server-1-vpc"

  allow {
    protocol = "tcp"
    ports    = ["30080", "8000"]
  }

  source_ranges = [local.current_workstation_ip_cidr]
  description   = "Restrict Open WebUI and Triage API access exclusively to the Terraform operator IP"
}

# 5. Dedicated Triage Namespace (v1)
resource "kubernetes_namespace_v1" "triage_ns" {
  depends_on = [module.rke2_cluster]
  metadata {
    name = "harvester-triage"
  }
}

# 6. Install Rancher Local Path Provisioner (Provides the "local-path" StorageClass)
resource "null_resource" "install_local_path_storage" {
  depends_on = [module.rke2_cluster]

  provisioner "local-exec" {
    command = <<-EOT
      export KUBECONFIG="${path.cwd}/${var.prefix}_kubeconfig.yml"
      kubectl apply -f https://raw.githubusercontent.com/rancher/local-path-provisioner/master/deploy/local-path-storage.yaml
      kubectl patch storageclass local-path -p '{"metadata": {"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'
    EOT
  }
}

# 7. Gemini API Key Secret (v1)
resource "kubernetes_secret_v1" "gemini_secret" {
  depends_on = [kubernetes_namespace_v1.triage_ns]
  metadata {
    name      = "gemini-credentials"
    namespace = kubernetes_namespace_v1.triage_ns.metadata[0].name
  }

  data = {
    GEMINI_API_KEY = var.gemini_api_key
  }
}

# 8. Harvester Triage Backend (FastAPI + LangGraph + SBK Simulator) (v1)
resource "kubernetes_deployment_v1" "triage_backend" {
  depends_on = [kubernetes_secret_v1.gemini_secret]
  metadata {
    name      = "harvester-triage-backend"
    namespace = kubernetes_namespace_v1.triage_ns.metadata[0].name
  }

  spec {
    replicas = 1
    selector {
      match_labels = {
        app = "harvester-triage-backend"
      }
    }

    template {
      metadata {
        labels = {
          app = "harvester-triage-backend"
        }
      }

      spec {
        volume {
          name = "shared-workspace"
          empty_dir {
            size_limit = "30Gi"
          }
        }

        # Main Engine Container
        container {
          name  = "triage-engine"
          image = "python:3.11-slim"
          command = ["/bin/bash", "-c"]
          args = [
            <<-EOT
            set -e
            apt-get update && apt-get install -y curl unzip git procps
            curl -LO "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl"
            install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl
            rm kubectl

            pip install --no-cache-dir fastapi uvicorn pydantic langgraph langchain-google-genai langchain-core

            cat <<'PYEOF' > /app_server.py
import os, time
from fastapi import FastAPI, Request
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import HumanMessage, SystemMessage

app = FastAPI()
llm = ChatGoogleGenerativeAI(model="gemini-2.5-flash", google_api_key=os.getenv("GEMINI_API_KEY"))

@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": "harvester-triage-agent", "object": "model", "owned_by": "suse-triage"}]}

@app.post("/v1/chat/completions")
async def chat_completions(req: Request):
    body = await req.json()
    messages = body.get("messages", [])
    user_prompt = messages[-1]["content"] if messages else "No prompt received."
    system_instruction = "You are a SUSE Harvester Senior Support Engineer. Analyze the customer support bundle, examine cluster logs, and draft an RCA with email reply."
    response = llm.invoke([SystemMessage(content=system_instruction), HumanMessage(content=user_prompt)])
    return {
        "id": f"chatcmpl-{int(time.time())}", "object": "chat.completion", "created": int(time.time()),
        "model": "harvester-triage-agent",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": response.content}, "finish_reason": "stop"}]
    }
PYEOF
            uvicorn app_server:app --host 0.0.0.0 --port 8000
            EOT
          ]

          port {
            container_port = 8000
          }

          env {
            name = "GEMINI_API_KEY"
            value_from {
              secret_key_ref {
                name = kubernetes_secret_v1.gemini_secret.metadata[0].name
                key  = "GEMINI_API_KEY"
              }
            }
          }

          volume_mount {
            name       = "shared-workspace"
            mount_path = "/workspace"
          }
        }

        # Sidecar Simulator Container
        container {
          name  = "support-bundle-simulator"
          image = "golang:alpine"
          command = ["/bin/sh", "-c"]
          args = [
            <<-EOT
            set -e
            apk add --no-cache git bash
            export GOTOOLCHAIN=auto
            if [ ! -f /workspace/support-bundle-kit ]; then
              git clone https://github.com/rancher/support-bundle-kit.git /opt/sbk
              cd /opt/sbk
              go build -o /usr/local/bin/support-bundle-kit ./cmd/...
              cp /usr/local/bin/support-bundle-kit /workspace/support-bundle-kit
            fi
            sleep infinity
            EOT
          ]

          volume_mount {
            name       = "shared-workspace"
            mount_path = "/workspace"
          }
        }
      }
    }
  }
}

# 9. Internal Service routing (v1)
resource "kubernetes_service_v1" "triage_service" {
  depends_on = [kubernetes_namespace_v1.triage_ns]
  metadata {
    name      = "harvester-triage-service"
    namespace = kubernetes_namespace_v1.triage_ns.metadata[0].name
  }

  spec {
    selector = {
      app = "harvester-triage-backend"
    }
    type = "ClusterIP"
    port {
      port        = 8000
      target_port = 8000
    }
  }
}

# 10. Open WebUI Helm Release
resource "helm_release" "open_webui" {
  depends_on = [
    kubernetes_namespace_v1.triage_ns,
    kubernetes_service_v1.triage_service,
    null_resource.install_local_path_storage
  ]

  name             = "open-webui"
  repository       = "https://helm.openwebui.com/"
  chart            = "open-webui"
  namespace        = kubernetes_namespace_v1.triage_ns.metadata[0].name
  create_namespace = false

  timeout       = 900
  wait          = false
  force_update  = true
  recreate_pods = true

  values = [
    yamlencode({
      service = {
        type     = "NodePort"
        nodePort = 30080
      }
      persistence = {
        enabled      = true
        storageClass = "local-path"
      }
      ollama = {
        enabled = false
      }
      pipelines = {
        enabled = false
      }
      openaiBaseApiUrl = "http://harvester-triage-service.harvester-triage.svc.cluster.local:8000/v1"
      openaiApiKey     = "sk-placeholder"
    })
  ]
}
