# ADR-013: Customer-hosted AWS deployment with Terraform profiles

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Enterprise customers often require that customer data stay in their own cloud account, and many run on AWS. The same system must also run as a cost-effective demo and on developer laptops. Production needs high availability; the demo needs low cost.

## Decision
- **Primary deployment model:** customer-hosted in the customer's AWS account. A vendor-hosted SaaS model is supported by the same architecture as an alternative.
- **AWS services:** ECS Fargate, RDS PostgreSQL (pgvector), ElastiCache Redis, SES, ALB, Secrets Manager, KMS; Temporal and the observability stack on ECS; LLMs via the Anthropic API and/or Amazon Bedrock.
- **Infrastructure as code:** Terraform modules with **environment profiles** (`production`, `staging`, `demo`) expressed as variables: `multi_az`, `use_nat_gateway`, `fargate_spot`, `cpu_architecture`, `observability_mode`, `scheduled_shutdown`, sizes, and replica counts.
- **Day-one requirements** so profiles stay cheap to add: variable-driven modules, multi-architecture images (x86 + ARM), graceful shutdown and idempotent workers, configurable telemetry endpoints.
- **Local development:** Docker Compose with the same images.

## Alternatives considered
- **Vendor-hosted SaaS only:** simpler to operate; excludes customers with strict data requirements.
- **Kubernetes (EKS) as default:** more portable and common at large enterprises, but more operational overhead; kept as a stretch option.
- **Separate Terraform per environment:** drift between demo and production; profiles keep one codebase.
- **Single EC2 instance for the demo:** cheapest, but diverges from the production architecture.

## Consequences
- **+** Customer data stays in the customer's account; easier security approval.
- **+** One infrastructure codebase; demo and production differ only in variables.
- **+** Production-profile environments can be created on demand for load tests and drills, then destroyed.
- **−** AWS-specific modules; other clouds need new modules (application code unaffected).
- **−** Customers' DevOps teams share operational responsibility.

## Revisit when
- Customers on GCP or Azure, or a Kubernetes-standard customer, require first-class support.
