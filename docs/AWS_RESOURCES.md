# SolveStar: AWS Resources

| | |
|---|---|
| **Status** | Living document, updated when the Terraform changes |
| **Last updated** | 2026-11-24 (item 4.9, site analytics) |
| **Related** | [System Design](DESIGN.md) §21 (deployment), [ADR-013](adr/013-customer-hosted-aws-terraform-profiles.md) (profiles), [Implementation Plan](IMPLEMENTATION_PLAN.md) 4.4 and 4.5, the code in `infra/terraform/`, the commands in the [README](../README.md) (AWS) |

What SolveStar runs on AWS: every resource it creates, what each is for, how the environments differ, what they cost, and where to see them.

## The basics

**The AWS account.** Everything lives in one AWS account. It was created as an AWS *project* (AWS's newer sign-up), named "Building Momentum".

**The region.** The project works in **US East (Ohio), `us-east-2`**. Two things are global or elsewhere by AWS's rules: CloudFront (global) and the certificates CloudFront uses (`us-east-1`). Route 53 is global too.

**Environments.** An environment is one complete, separate copy of SolveStar on AWS: its own network, database, Redis, services, addresses, and secrets. Nothing is shared between environments, and each can be created and destroyed on its own. There are three:

| Environment | What it's for | Its web address | Usually |
|---|---|---|---|
| **demo** | Showing SolveStar: the demo storefronts with the chat widget, the console with demo users, email | https://app.solvestar.appliedaieng.com (https://solvestar.appliedaieng.com and the old https://demo.solvestar.appliedaieng.com redirect to it) | Created when needed (or kept running for a portfolio link) |
| **staging** | Checking a release before production: CI's Deploy workflow puts a commit here and smoke-tests it | https://staging.solvestar.appliedaieng.com | Created for a release, destroyed after |
| **production** | The production architecture (high availability), for promotions, load tests, and failure drills; in a customer deployment, the customer's live system | https://production.solvestar.appliedaieng.com | Created for tests, destroyed after |

All three hold demo data (the simulated store, the demo users); none serves real customers yet.

**Profiles.** An environment's settings come from its **profile**, a small file in `infra/terraform/environments/`: `demo.tfvars`, `staging.tfvars`, `production.tfvars`. All three environments are built from the same Terraform code; the profile decides sizes, how many copies of each service, whether services sit behind NAT gateways, whether the database has a standby, and the addresses (ADR-013). "Profile" and "environment" share names: the `demo` profile builds the `demo` environment.

**Shared resources.** A few things serve every environment and outlive them: the images, the model API keys, GitHub's access, the DNS zone, the site analytics' secret and exports, Terraform's state. They're created once for the account and kept when environments are destroyed.

**How resources are created.** All with Terraform, from two parts of `infra/terraform/` (each with its own state in the state bucket):
- `shared/`: the shared resources (`make aws-shared`).
- `env/` with `modules/`: one environment, given a profile (`make aws-up PROFILE=<env>`, or GitHub's Deploy to staging and Promote to production workflows). `make aws-down PROFILE=<env>`, or the Destroy workflow, removes it.

The only exception is the state bucket itself (`make aws-bootstrap`, a script), since Terraform keeps its state there.

Every resource is tagged `Project=solvestar`; an environment's are also tagged `Environment=<env>`.

## Shared resources (once for the account)

| Resource | Name | What it's for | Cost |
|---|---|---|---|
| S3 bucket | `solvestar-tfstate-<account ID>` | Terraform's state: what exists for `shared` and for each environment. Versioned, encrypted, never public. Made by `make aws-bootstrap` | Pennies |
| ECR repositories (6) | `solvestar-api`, `solvestar-gateway`, `solvestar-worker`, `solvestar-eastwind`, `solvestar-web`, `solvestar-observability` | The container images of SolveStar's five services and the observability task's configuration, tagged with their git commit (a tag can't be overwritten, so a commit's tag always means its code), scanned for vulnerabilities on push. CI pushes them from `main`, for x86 and ARM | ~$0.20/month |
| ECR lifecycle policies (6) | one per repository | Keep the last 10 images, delete older ones | Free |
| Secrets Manager secret | `solvestar/shared/api-keys` | The Anthropic and Voyage API keys, copied from `.env` by `make aws-api-keys`; every environment's gateway reads them. Never in Terraform's state or GitHub | $0.40/month |
| IAM OIDC provider | `token.actions.githubusercontent.com` | Lets GitHub Actions swap its own short-lived token for AWS credentials: no AWS keys stored in GitHub | Free |
| IAM role + policy | `solvestar-github-push` (policy `push-images`) | Used by CI on `main` only: may push images to the six repositories, nothing else | Free |
| IAM role + 2 policies | `solvestar-github-deploy` (AWS's `PowerUserAccess`, and `environment-roles`) | Used by the Deploy, Promote, and Destroy workflows, in the GitHub environments `staging` and `production` only: may build environments, and create IAM roles only named `solvestar-<env>-*` (never widen itself) | Free |
| Route 53 hosted zone | `solvestar.appliedaieng.com` | The DNS for all SolveStar addresses. The domain `appliedaieng.com` stays at Namecheap; four NS records there for the host `solvestar` hand this subdomain to AWS | $0.50/month |
| S3 bucket + its lifecycle rule and public access block | `solvestar-exports-<account ID>` | The site analytics' counts while environments are down (4.9): `make aws-down` exports each environment's Umami database to `umami/<env>.dump`, and `make aws-up` restores it. One export per environment, replaced each time, deleted 90 days after the last. Encrypted, never public | Pennies |
| Secrets Manager secret | `solvestar/shared/analytics` | Umami's admin password (user `admin`), the secret it signs and hashes with, and the slug of its read-only share link: the same in every environment and across exports, so a restored Umami still takes them. Generated by Terraform (3 generated values) | $0.40/month |

## Resources in each environment

The same set in each environment, from the same code. Names use `<env>` for `demo`, `staging`, or `production`, and `<zone>` for one of the two availability zones (separate data centres in the region) the environment spreads across: `us-east-2a` and `us-east-2b` (the region's first two). For example, the demo's subnets are `solvestar-demo-public-us-east-2a`, `solvestar-demo-public-us-east-2b`, `solvestar-demo-private-us-east-2a`, and `solvestar-demo-private-us-east-2b`. An environment with its domain is **169** Terraform resources (production: **173**, with its NAT gateways). About 130 of them are things in AWS; the rest are Terraform's own (generated passwords, links to managed policies, a validation step).

| Group | Resource | Count | Name | What it's for |
|---|---|---|---|---|
| **Network** | VPC | 1 | `solvestar-<env>` (addresses 10.40.0.0/16) | The environment's private network |
| | Subnets | 4 | `solvestar-<env>-public-<zone>`, `…-private-<zone>`, in two availability zones (separate data centres) | Public: the load balancer, and the services in demo and staging. Private: the database and Redis, and the services in production |
| | Internet gateway | 1 | `solvestar-<env>` | The network's connection to the internet |
| | Route tables + their subnet links | 3 + 4 | `…-public`, `…-private-<zone>` | Public subnets reach the internet directly; private ones only through NAT (production) |
| | NAT gateways + Elastic IPs | production only: 2 + 2 | `solvestar-production-<zone>` | Let the private services reach the internet (the model APIs, image pulls) without being reachable from it |
| **Firewall** (security groups) | | 3 | `…-alb`, `…-services`, `…-data` | The load balancer accepts only CloudFront; the services only the load balancer and each other; the database and Redis only the services |
| **Database** | RDS PostgreSQL 17 + subnet group | 1 + 1 | `solvestar-<env>` | SolveStar's data, the simulated store's, Temporal's, and the site analytics' (Umami's `umami` database, created by `make aws-up`); encrypted, TLS required, automatic backups |
| **Redis** | ElastiCache + subnet group | 1 + 1 | `solvestar-<env>` | Caches, rate limits, chat turn locks; encrypted |
| **Containers** (ECS on Fargate) | Cluster + its capacity providers | 1 + 1 | `solvestar-<env>` | Where the services run, without servers to manage (Fargate; Fargate Spot in demo) |
| | Services | 9 | `api`, `worker`, `gateway`, `eastwind`, `web`, `temporal`, `keycloak`, `mailpit`, `observability` | Each keeps its containers running and replaces failed ones; deploys roll out gradually and roll back on failure |
| | Task definitions | 9 + 2 | `solvestar-<env>-<service>`; `solvestar-<env>-analytics-export`, `-analytics-restore` | Each service's image, CPU and memory, settings, and which secrets it gets. The two analytics tasks run only during `make aws-down` and `make aws-up`: they export Umami's database to the shared exports bucket and restore it (Postgres's image for `pg_dump` and `pg_restore`, the gateway's for the bucket) |
| | Private DNS namespace + names | 1 + 9 | `<env>.solvestar.internal`; `gateway.<env>.solvestar.internal`, … | How the services find each other inside the network (Cloud Map) |
| | Log groups | 10 | `/solvestar/<env>/<service>`, `/solvestar/<env>/analytics` | Each service's logs, and the analytics export's and restore's, in CloudWatch |
| **Permissions** (IAM) | Roles | 20 | `solvestar-<env>-<service>-execution`, `solvestar-<env>-<service>-task`, and `solvestar-<env>-analytics-execution`, `-analytics-task` | Execution role: lets ECS pull the image and read that service's secrets. Task role: what the service's own code may do in AWS (the gateway's: calling Claude on Bedrock; the analytics tasks': reading and writing that environment's export only) |
| | Role policies + managed-policy links | 12 + 10 | `read-secrets`, `task`; AWS's `AmazonECSTaskExecutionRolePolicy` | The permissions themselves |
| **Secrets** | Secrets Manager secrets + their values | 10 + 10 | `solvestar/<env>/db`, `gateway-key`, `pii-key`, `email-webhook`, `eastwind-mcp`, `console`, `keycloak`, `demo-users`, `mailpit`, `grafana` | Generated for each environment: database password and URLs, service keys, the PII encryption key, the simulated store's MCP token (4.8), the console's secrets, Keycloak's realm and admin password, the demo users' and Mailpit's passwords, Grafana's admin password and Keycloak client secret. Deleted at once with the environment |
| | Generated values | 11 (12 on the demo: `ada`'s own password) | (Terraform only) | The random passwords and keys above; exist only in Terraform's state |
| **Load balancer** | Application Load Balancer + listener | 1 + 1 | `solvestar-<env>`, port 80 | Receives CloudFront's requests and sends each to its service by host name |
| | Target groups | 6 | `solvestar-<env>-web`, `-api`, `-keycloak`, `-mailpit`, `-grafana`, `-umami` | The services' containers behind each address, with health checks |
| | Routing rules | 7 (demo 8) | | Web, api, sign-in, and analytics addresses to their services; Keycloak's admin pages blocked; Mailpit's inbox at `<api address>/mailpit`; Grafana at `<api address>/grafana`; in the demo, the redirect names to the web address |
| **Public addresses** | CloudFront distributions | 4 | web, api, sign-in, analytics | HTTPS for visitors; nothing cached (the pages and api are dynamic); chat's replies stream through |
| | ACM certificate + its validation | 1 + 1 | the environment's four names (and the demo's two redirect names), in `us-east-1` | The HTTPS certificate; issued and renewed by AWS, free |
| | Route 53 records | 12 (demo 18) | 4 for the certificate's validation, 8 for the names (an IPv4 and an IPv6 record each); in the demo, 2 more for validation and 4 for the redirect names | Point the names at CloudFront |

The services, for reference: `api` (chat and console endpoints), `worker` (Temporal workflows: approvals, email conversations, ingestion), `gateway` (the only one that calls the models), `eastwind` (the simulated store's systems), `web` (storefronts, chat widget, console), `temporal` (the workflow server), `keycloak` (console sign-in), `mailpit` (catches outgoing email until SES sends it: 4.5 part B), `observability` (one task: the OpenTelemetry collector, Prometheus with the alert rules, Alertmanager, Loki, Tempo, and Grafana with the dashboards, whose data lasts while the environment runs; and Umami, the site analytics, whose data is in the database and kept across environments by its export).

## How the environments differ

From each profile (`infra/terraform/environments/<env>.tfvars`):

| | demo | staging | production |
|---|---|---|---|
| Addresses (web; api; sign-in; and analytics.<web address> for each) | `app.solvestar.appliedaieng.com`; `api.app…`; `auth.app…` | `staging.solvestar.appliedaieng.com`; `api.staging…`; `auth.staging…` | `production.solvestar.appliedaieng.com`; `api.production…`; `auth.production…` |
| Where the services run | Public subnets, each with a public IP (cheaper: no NAT) | as demo | Private subnets, behind NAT gateways |
| Fargate | **Spot** (about 70% cheaper; AWS can reclaim a container, which ECS replaces within a minute or two) | Regular | Regular |
| Copies of each service | 1 | 1 | 2 of api, gateway, and web; 1 of the others |
| Database | `db.t4g.micro`, one zone, 1 day of backups | as demo | `db.t4g.small`, standby in a second zone, 1 day of backups (7 is the target: a follow-up) |
| Redis | `cache.t4g.micro`, one node | as demo | `cache.t4g.small`, a replica in the second zone with failover |
| Logs kept | 3 days | 7 days | 30 days |
| Created by | `make aws-up PROFILE=demo` | the **Deploy to staging** workflow, or `make aws-up PROFILE=staging` | the **Promote to production** workflow (only the commit staging runs), or `make aws-up PROFILE=production` |
| Resources | 176 | 169 | 177 |
| Cost while up | ~$0.16/hour (~$3.90/day) | ~$0.28/hour (~$6.70/day) | ~$0.47/hour (~$11.30/day) |

Costs while up come mostly from the load balancer (~$0.03/hour), public IPv4 addresses ($0.005/hour each: the containers' in demo and staging), the containers, the database and Redis, and in production the NAT gateways (~$0.09/hour). Umami (the site analytics) adds about $0.01 an hour to each, for the observability task's extra memory. When an environment is destroyed it costs nothing; the shared resources cost about $1.50 a month. These are estimates from AWS's list prices; the real figures are in Cost Explorer a day later.

## Where to see them

**SolveStar itself** (while an environment is up; demo shown, staging and production alike with their addresses):

| | Address |
|---|---|
| Demo storefronts (chat widget) | https://app.solvestar.appliedaieng.com/demo/outdoor, https://app.solvestar.appliedaieng.com/demo/home |
| Console | https://app.solvestar.appliedaieng.com/console (users `olivia`, `hiro`, `sam` with the published password, `try-solvestar` in `demo.tfvars`, shown on the tour and the home page; `ada` with her own: `aws secretsmanager get-secret-value --profile solvestar --region us-east-2 --secret-id solvestar/demo/demo-users --query SecretString --output text`, `admin_password`) |
| API health | https://api.app.solvestar.appliedaieng.com/healthz (shows the deployed commit) |
| Outgoing email (Mailpit) | https://api.app.solvestar.appliedaieng.com/mailpit/ (user `mailpit`; the published password) |
| Dashboards, traces, logs, alerts (Grafana) | https://api.app.solvestar.appliedaieng.com/grafana/ (sign in as `sam` with the published password, or `ada` with her own) |
| Site analytics (Umami): visitors, pages, countries, referrers, labelled links (`?utm_source=`), the chat widget's use | https://analytics.app.solvestar.appliedaieng.com (user `admin`; the password: `aws secretsmanager get-secret-value --profile solvestar --region us-east-2 --secret-id solvestar/shared/analytics --query SecretString --output text`, `admin_password`). A read-only view to share: https://analytics.app.solvestar.appliedaieng.com/share/ followed by that secret's `share_id` |

**In the AWS console** (sign in first at https://console.aws.amazon.com; these links open the right region and redirect to your session. If AWS has moved a page, type the service's name in the console's search bar instead):

| What | Link |
|---|---|
| All of an environment's resources (Tag Editor: tag `Environment` = `demo`, resource types "All supported") | https://us-east-2.console.aws.amazon.com/resource-groups/tag-editor/find-resources?region=us-east-2 |
| Containers: clusters, services, running tasks, their logs | https://us-east-2.console.aws.amazon.com/ecs/v2/clusters?region=us-east-2 |
| Network (VPCs, subnets, security groups, NAT gateways) | https://us-east-2.console.aws.amazon.com/vpcconsole/home?region=us-east-2 |
| Database | https://us-east-2.console.aws.amazon.com/rds/home?region=us-east-2#databases: |
| Redis | https://us-east-2.console.aws.amazon.com/elasticache/home?region=us-east-2 |
| Load balancers and target health | https://us-east-2.console.aws.amazon.com/ec2/home?region=us-east-2#LoadBalancers: |
| CloudFront distributions (global) | https://console.aws.amazon.com/cloudfront/v4/home |
| CloudFront's reports: viewers by country, popular pages, top referrers, per distribution (while the environment is up; they go with it, so Umami is the record) | https://console.aws.amazon.com/cloudfront/v4/home, then **Reports and analytics** in the menu |
| The site analytics' exports | https://us-east-2.console.aws.amazon.com/s3/buckets?region=us-east-2 (the `solvestar-exports-` bucket) |
| Certificates (`us-east-1`) | https://us-east-1.console.aws.amazon.com/acm/home?region=us-east-1#/certificates/list |
| DNS zone and records (global) | https://console.aws.amazon.com/route53/v2/hostedzones |
| Secrets | https://us-east-2.console.aws.amazon.com/secretsmanager/listsecrets?region=us-east-2 |
| Logs | https://us-east-2.console.aws.amazon.com/cloudwatch/home?region=us-east-2#logsV2:log-groups |
| Images | https://us-east-2.console.aws.amazon.com/ecr/private-registry/repositories?region=us-east-2 |
| Terraform's state bucket | https://us-east-2.console.aws.amazon.com/s3/buckets?region=us-east-2 |
| Costs | https://us-east-1.console.aws.amazon.com/costmanagement/home#/cost-explorer |

**From the command line** (after `aws login --profile solvestar --region us-east-2`):
- `make aws-status PROFILE=<env>`: the environment's addresses and whether each service is running.
- Then `terraform -chdir=infra/terraform/env state list`: every Terraform resource of that environment.
- `make aws-smoke PROFILE=<env>`: checks it works.

**On GitHub:** the workflows that build and deploy, at GitHub Actions (CI, Deploy to staging, Promote to production, Destroy).

**The DNS delegation** at Namecheap: Domain List → `appliedaieng.com` → Manage → Advanced DNS: the four NS records for `solvestar`.
