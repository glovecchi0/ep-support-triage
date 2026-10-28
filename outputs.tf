output "open_webui_url" {
  description = "Open WebUI access endpoint"
  value       = "http://${module.rke2_cluster.first_server_public_ip}:30080"
}

output "kubeconfig_path" {
  description = "Path to exported kubeconfig"
  value       = "${path.cwd}/${var.prefix}_kubeconfig.yml"
}
