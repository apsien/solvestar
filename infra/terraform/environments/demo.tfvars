# Demo: the cheapest that still runs the production architecture (Project Plan §15.4): one of
# each service on Fargate Spot (ARM), a single-zone database and Redis, no NAT gateways.
# Created on demand and destroyed after (make aws-up / aws-down PROFILE=demo).
# Its redirect names leave out solvestar.appliedaieng.com: that is the project page, on GitHub
# Pages (4.13).
environment              = "demo"
region                   = "us-east-2"
use_nat_gateway          = false
multi_az                 = false
fargate_spot             = true
cpu_architecture         = "ARM64"
replicas                 = 1
max_replicas             = 1
db_instance_class        = "db.t4g.micro"
db_backup_retention_days = 1
redis_node_type          = "cache.t4g.micro"
log_retention_days       = 3
domain                   = "app.solvestar.appliedaieng.com"
redirect_names           = ["demo.solvestar.appliedaieng.com"]
public_password          = "try-solvestar" # published on the site (4.11): staff sign-ins but ada's, and the inbox
