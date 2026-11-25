output "urls" {
  description = "The public addresses: the web app (storefronts, console), the api, sign-in, site analytics."
  value       = module.ingress.urls
}

# What make aws-up needs to run one-off tasks (migrations, seeding) with a service's
# task definition and network.
output "cluster" {
  value = aws_ecs_cluster.this.name
}

output "task_definitions" {
  value = {
    api      = module.api.task_definition_arn
    eastwind = module.eastwind.task_definition_arn
  }
}

# The site analytics' export and restore (analytics.tf), and SolveStar's website in Umami.
output "analytics_tasks" {
  value = { for name, task in aws_ecs_task_definition.analytics : name => task.arn }
}

output "analytics_website_id" {
  value = local.analytics_website_id
}

output "task_network" {
  value = {
    subnets          = module.network.service_subnet_ids
    security_groups  = [aws_security_group.services.id]
    assign_public_ip = module.network.services_need_public_ip ? "ENABLED" : "DISABLED"
  }
}

output "target_groups" {
  description = "The load balancer's target groups, which make aws-up waits on until healthy."
  value       = values(module.ingress.target_group_arns)
}

output "services" {
  value = ["api", "worker", "gateway", "eastwind", "web", "temporal", "keycloak", "mailpit", "observability"]
}
