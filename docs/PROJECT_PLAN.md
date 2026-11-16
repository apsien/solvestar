# Project Plan: AI Customer Support Platform

| | |
|---|---|
| **Product (working name)** | SolveStar |
| **Customer (fictional)** | Eastwind Commerce: brands *Eastwind Outdoor* and *Eastwind Home* |
| **Document status** | Draft v0.1 |
| **Prepared by** | [Your Name] |
| **Last updated** | 2026-11-16 |

> **About this project.** This project implements a production-grade AI customer support solution, presented as a deployment for a fictional customer. All data sources (orders, customers, products, tickets, knowledge base) are synthetic or public datasets, accessed through integration adapters. When deployed for a real customer, these adapters connect to the customer's production systems (e.g. Shopify, Zendesk, internal order databases) with no change to the core system. Customer names, metrics, and figures in this document are illustrative.

---

## 1. Executive Summary

Eastwind Commerce handles a growing volume of customer support requests across chat and email for two brands. Most requests are repetitive (order status, returns, refunds, address changes, product questions), yet each one is handled manually, driving up cost and response times.

SolveStar is an AI customer support platform deployed **in Eastwind's own AWS account**. It resolves routine requests end to end, including taking actions such as refunds and address changes within policies Eastwind controls, and hands complex cases to human agents with full context. It is rolled out in **stages** (offline replay → shadow → assist → partial autonomy → production) so Eastwind can verify quality and safety on its own data before the AI is allowed to act on its own.

**Expected impact (illustrative):**

| Metric | Baseline | Target (end of rollout) |
|---|---|---|
| Requests resolved without a human | 0% | ≥ 35% of total volume |
| First response time (chat) | ~4 min | < 10 sec |
| First response time (email) | ~9 hours | < 5 min |
| Cost per resolved request | ~$6.00 | ≤ $3.50 blended |
| CSAT | 78% | ≥ 78% (no regression), target 82% |

---

## 2. Customer Context

**Eastwind Commerce** (fictional) is a mid-size e-commerce company with two brands sharing one support organization.

| Item | Current state (illustrative) |
|---|---|
| Monthly support volume | ~40,000 requests (≈ 60% chat, 40% email) |
| Support team | 35 agents, 4 supervisors, 1 support operations manager |
| Top request types | Order status (28%), returns & refunds (22%), shipping issues (14%), address/order changes (9%), product questions (12%), other (15%) |
| Systems | Order management system, customer database, helpdesk, help center articles |
| Cloud | AWS |
| Pain points | Long email backlogs, inconsistent policy application, high agent turnover, no visibility into why customers contact support |

---

## 3. Goals and Success Metrics

### 3.1 Business goals
1. Resolve routine requests automatically, accurately, and within policy.
2. Reduce cost per resolved request without lowering customer satisfaction.
3. Give agents better tools: AI-drafted replies, full context on escalations, one-click approvals.
4. Give management visibility: why customers contact support, what the AI handles, and where knowledge gaps exist.

### 3.2 Business KPIs

| KPI | Definition |
|---|---|
| Automated resolution rate | % of conversations resolved by AI with no human involvement and no reopen within 7 days |
| Escalation accuracy | % of escalations a supervisor agrees needed a human |
| Cost per resolution | (LLM + infrastructure + human time) / resolved conversations |
| First response time | Time from customer message to first meaningful reply |
| CSAT | Post-conversation survey score, AI-handled vs human-handled |
| Policy compliance | % of AI actions that comply with configured policies (target: 100%) |

### 3.3 Technical service levels (SLOs)

| SLO | Target |
|---|---|
| Chat time to first token | p95 < 1.5 s |
| Chat full response (no tool calls) | p95 < 6 s |
| Platform availability (production profile) | 99.9% monthly |
| Email processed and replied (or queued for approval) | p95 < 5 min |
| Data loss on failure (RPO) | ≤ 15 min |
| Recovery time (RTO) | ≤ 1 hour |

### 3.4 AI quality gates

| Gate | Threshold (initial) |
|---|---|
| Answer correctness on golden eval set | ≥ 90% |
| Groundedness (answers supported by sources) | ≥ 95% |
| Action decisions matching human baseline (shadow) | ≥ 90% agreement on in-scope intents |
| Policy violations in evals and shadow | 0 |
| Prompt-injection / adversarial suite pass rate | ≥ 98% |

---

## 4. Scope

### 4.1 In scope
- **Channels:** web chat, email.
- **Capabilities:** intent triage, knowledge-base answers with citations, account actions (order status, returns, refunds, address changes, cancellations) through policy-checked tools, human escalation with context, human approval for high-risk actions.
- **Platform:** LLM gateway (routing, caching, fallbacks, budgets), policy engine, durable workflows, staged rollout controls, shadow mode, observability and alerting, evaluation framework.
- **User interfaces:** chat widget, agent console, admin console, business dashboards.
- **Tenancy:** tenant-ready; two brands run as separate tenants with separate knowledge, policies, and configuration.
- **Deployment:** customer-hosted on AWS via Terraform; local development via Docker Compose.
- **Language:** English.

### 4.2 Out of scope
- Billing and self-service tenant onboarding.
- Replacing the customer's helpdesk (SolveStar integrates with it).
- Outbound marketing or sales messaging.
- Payment card processing (card data is never stored or processed).

### 4.3 Stretch goals
- SMS and WhatsApp channels.
- Voice (phone) channel.
- Multi-language support.
- Kubernetes (EKS) deployment option.
- **Built-in helpdesk for small customers.** For customers without a helpdesk (support handled via shared inbox or spreadsheets), SolveStar provides a lightweight system of record: tickets, assignment, status, notes, and customer history in the agent console, implemented as a native `HelpdeskService` adapter. Targets the hosted (SaaS) offering; requires inbox connectors (Gmail, Outlook) and commerce-platform adapters (e.g. Shopify).

---

## 5. Deliverables

| # | Deliverable | Description |
|---|---|---|
| D1 | SolveStar platform | All services as versioned container images |
| D2 | Infrastructure as code | Terraform modules + environment profiles (production, staging, demo) |
| D3 | Integration adapters | Interfaces for orders, customers, products, helpdesk, email; reference implementations against the synthetic systems |
| D4 | User interfaces | Chat widget, agent console, admin console, business dashboards |
| D5 | Observability package | OpenTelemetry instrumentation, Grafana dashboards as code, alert rules, LLM tracing |
| D6 | Evaluation suite | Golden datasets, adversarial suite, eval runner, CI quality gates, reports |
| D7 | Shadow mode & rollout tooling | Dry-run execution, shadow comparison reports, per-intent rollout controls, rollback |
| D8 | Documentation | Project plan, design document, architecture decision records (ADRs), API reference, admin guide, agent guide |
| D9 | Operations package | Runbooks, incident response process, sample postmortems, backup/restore procedure |
| D10 | Security & compliance package | Threat model, data flow and PII handling description, access control matrix, security test results |
| D11 | Reliability & load test report | Load test results, failure-drill results against the production profile |
| D12 | Training & handover | Admin and agent training material, engineering knowledge-transfer sessions |
| D13 | Demo environment | Simulated customer production with traffic generator, guided 10–15 minute walkthrough, recorded video |

---

## 6. User-Visible Artifacts by Persona

### 6.1 End customers (shoppers)
- **Chat widget** embedded on brand websites: streaming replies, cited help articles, order lookups, identity verification, clear disclosure that they are talking to an AI, option to reach a human.
- **Email support:** replies to emails sent to the support address, threaded correctly.
- **Satisfaction survey** at the end of each conversation.

### 6.2 Support agents
- **Inbox** of escalated conversations with AI summary, detected intent, customer and order context, and suggested next steps.
- **Approval queue** for high-risk actions (e.g. refunds above threshold): approve, edit, or reject in one click.
- **AI-drafted replies** (assist mode) that agents can send, edit, or discard.
- **Conversation history** across chat and email for each customer.

### 6.3 Support supervisors and managers
- **Business dashboards:** volume by intent and channel, automated resolution rate, escalation reasons, CSAT (AI vs human), cost per resolution, trends.
- **Shadow comparison report:** AI decisions vs human decisions, disagreement review.
- **Quality review:** sampled conversations with scores and the ability to flag issues.
- **Content gaps report:** questions the knowledge base could not answer.

### 6.4 Administrators
- **Knowledge base management:** sources, ingestion status, document versions.
- **Policy configuration:** refund limits, approval thresholds, allowed actions per intent.
- **Rollout controls:** stage per intent (shadow / assist / canary % / production), instant rollback.
- **Configuration:** brand voice, escalation rules, business hours, budgets.
- **User and role management** through the customer's identity provider (single sign-on).

### 6.5 Engineering and operations
- **Grafana dashboards:** latency, errors, throughput, LLM cost, cache hit rates, fallback rates, workflow health.
- **LLM traces** (Langfuse): every model call with inputs, outputs, tokens, cost, and latency (PII masked).
- **Alerts** routed to the customer's on-call tooling.
- **Eval reports** attached to every change.
- **Audit log** of every AI and human action.

---

## 7. Deployment Model and Environments

### 7.1 Deployment model
SolveStar is **deployed into the customer's AWS account** and operated jointly during rollout. Customer data stays in the customer's environment. LLM access can go through the Anthropic API or through **Claude on Amazon Bedrock** in the customer's account, depending on the customer's data policies. A SaaS (vendor-hosted) model is supported by the same architecture as an alternative.

### 7.2 Environments

| Environment | Where | Purpose | Data |
|---|---|---|---|
| Local development | Developer machines (Docker Compose) | Build and test | Synthetic |
| Demo | Vendor AWS account (cost-reduced profile) | Sales and portfolio demos | Synthetic, with simulated live traffic |
| Customer staging / UAT | Customer AWS account | Integration testing, user acceptance testing | Customer test data or masked copies |
| Customer production | Customer AWS account (production profile) | Live operation, shadow through full rollout | Live customer data |

### 7.3 What changes per customer deployment
Onboarding a customer is **configuration, content, and adapters, with no changes to core code**:

| Layer | Examples | Effort |
|---|---|---|
| Infrastructure config | Database, Redis, Temporal endpoints, secrets, LLM provider, identity provider | Terraform variables and config |
| Tenant config | Policies, enabled actions, model routing, budgets, rollout stage, brand voice | Configuration files |
| Content | Help articles, policy documents, past resolved tickets | Data ingestion |
| Evals | Golden set built from the customer's historical tickets | Data preparation + review with support team |
| Adapters | Order, customer, and helpdesk integrations | Isolated, tested code |

---

## 8. Phases and Milestones (Customer Engagement)

| Phase | Duration (indicative) | Key activities | Exit criteria |
|---|---|---|---|
| **0. Discovery** | 2 weeks | Workshops with support ops, IT, engineering; map systems to adapter interfaces; collect policies and KB; agree KPIs and baselines | Signed-off scope, integration map, KPI baseline |
| **1. Setup & integration** | 3 weeks | Deploy to customer staging; build and test adapters; configure SSO; ingest KB; build customer golden eval set | Adapters pass contract tests; staging environment healthy |
| **2. Offline evaluation** | 1 week | Replay historical tickets; tune prompts, retrieval, policies | AI quality gates (§3.4) met on historical data |
| **3. UAT** | 1–2 weeks | Support team and admins test all user-facing flows; security review | UAT sign-off; security review passed |
| **4. Shadow pilot** | 2–3 weeks | Production deployment with read-only access; AI decisions recorded, not executed | Shadow agreement ≥ target; zero policy violations; sponsor sign-off |
| **5. Assist** | 2 weeks | AI drafts and proposes actions; agents approve | Approval-without-edit rate ≥ target; handle time reduced |
| **6. Partial autonomy** | 2 weeks | Low-risk intents autonomous on a canary % of traffic, expanded gradually | KPIs and SLOs hold; no severity-1 incidents |
| **7. Production rollout** | 1–2 weeks | All in-scope intents at agreed autonomy levels | Go-live sign-off |
| **8. Hypercare** | 4 weeks | Close monitoring, daily reviews, fast fixes | Stable KPIs; handover complete |

Indicative total: **~4–5 months** from kickoff to end of hypercare. Rollout stages advance **per intent**, so different request types can be at different stages.

### 8.1 Staged autonomy rollout

| Stage | Reads | Writes / actions | Customer impact |
|---|---|---|---|
| Offline replay | Historical data | None | None |
| Shadow | Live data (read-only credentials) | Shadow store only; actions are dry-run and recorded | None |
| Assist | Live data | AI proposes; human approves each reply and action | Faster agents |
| Partial autonomy | Live data | Autonomous for selected low-risk intents on a canary % | Small and controlled |
| Production | Live data | Autonomous within policy; human approval kept for high-risk actions | Full |

Any intent can be rolled back to an earlier stage immediately via configuration.

---

## 9. Customer Team Involvement

**R** = Responsible, **A** = Accountable, **C** = Consulted, **I** = Informed

| Activity | Exec sponsor | Support ops | IT / Security | DevOps / Platform | Engineering | Legal / Compliance | Data / Analytics | Vendor team |
|---|---|---|---|---|---|---|---|---|
| Scope and KPIs | A | R | C | I | C | C | C | R |
| Policies and KB content | I | A/R | I | I | I | C | I | C |
| AWS account, networking, access | I | I | A | R | C | I | I | C |
| Credentials (read-only, then write) | I | I | A/R | R | C | I | I | C |
| SSO integration | I | I | A | R | C | I | I | R |
| Adapter integration | I | I | C | C | A/R | I | I | R |
| Security review / threat model | I | I | A/R | C | C | C | I | R |
| Privacy and data handling review | I | C | C | I | I | A/R | C | R |
| Golden eval set review | I | A/R | I | I | I | I | C | R |
| UAT | I | A/R | C | C | C | I | I | R |
| Stage promotion decisions | A | R | C | C | I | C | C | R |
| Monitoring and on-call | I | I | C | A/R | C | I | I | R (during hypercare) |
| KPI reporting | I | A | I | I | I | I | R | R |

---

## 10. Customer Prerequisites

The customer provides:
1. AWS account (or accounts for staging and production) with permissions for the deployment role.
2. Network access to required internal systems (order, customer, helpdesk APIs).
3. API credentials: **read-only first**, write credentials only after shadow sign-off.
4. Identity provider configuration for single sign-on (OIDC).
5. LLM access: Anthropic API key or Amazon Bedrock access in their account.
6. Email domain and DNS changes for the support address.
7. Knowledge base content, policy documents, and a sample of historical tickets (anonymized where required).
8. Named contacts for each team in §9 and time from support agents for UAT and reviews.

---

## 11. Testing and Acceptance

| Test type | What it covers | When |
|---|---|---|
| Unit tests | Policy engine, gateway routing and fallbacks, adapters, PII masking | Every change (CI) |
| Integration tests | Service-to-service flows, workflows, database | Every change (CI) |
| Adapter contract tests | Each adapter meets the interface contract | Every change; again against customer systems |
| End-to-end UI tests | Chat, console, admin flows (Playwright) | Every change (CI) |
| AI evals | Correctness, groundedness, retrieval quality, action decisions | Subset on every change; full suite before release |
| Adversarial / red-team suite | Prompt injection, data exfiltration, policy bypass, abusive users | Before release |
| Cross-tenant isolation tests | No data leakage between brands | Every change (CI) |
| Load tests | Throughput and latency against SLOs | Before go-live; after major changes |
| Failure drills | Container loss, database failover, LLM provider outage, bad deploy rollback | Before go-live; periodically |
| Security review | Threat model, configuration review, dependency and secret scanning | Phase 3 |
| UAT | Real users, real workflows | Phase 3 |
| Shadow evaluation | AI vs human decisions on live traffic | Phase 4 |

**Acceptance:** each phase closes with written sign-off from the accountable customer owner (§9) against the exit criteria in §8.

---

## 12. Security, Privacy, and Compliance

### 12.1 Access and identity
- Console login via the customer's identity provider (OIDC SSO). Roles: agent, supervisor, admin.
- Least-privilege credentials for every integration; write access granted per rollout stage.
- All secrets in AWS Secrets Manager; secret scanning in CI.

### 12.2 Customer identity verification

| Request | Verification |
|---|---|
| General questions | None |
| Order status | Order number + email on the order |
| Account actions (refund, address change, cancellation) | Above + one-time code sent to the email on file |
| Logged-in shoppers | Signed identity token from the brand's website |
| Email channel | Sender matches account (with anti-spoofing checks); one-time code for high-risk actions |

Attempts are rate-limited, locked out after repeated failures, and logged.

### 12.3 PII handling

| Where | Treatment |
|---|---|
| Highly sensitive data (card numbers, government IDs, passwords) | Masked on arrival; never stored or sent to the LLM |
| LLM requests | Minimum necessary data; placeholders where details aren't needed |
| Database | Encrypted at rest; field-level encryption for sensitive fields; role-based access |
| Logs, traces, dashboards | Always masked |
| Eval datasets and analytics | Anonymized or aggregated |
| Retention | Configurable automatic deletion or anonymization; data deletion requests supported |

### 12.4 AI safety and transparency
- Customers are told they are talking to an AI and can ask for a human.
- All actions pass through a policy engine; high-risk actions require human approval.
- Prompt-injection and data-exfiltration defenses, tested by the adversarial suite.
- Full audit trail of AI decisions, actions, and the policy that allowed them.
- Prompt and model changes are versioned, reviewed, and gated by evals.

---

## 13. Training and Handover

| Audience | Format | Content |
|---|---|---|
| Support agents | 2-hour session + guide | Console, approvals, assist mode, giving feedback |
| Supervisors / support ops | Half-day session + guide | Dashboards, shadow reports, quality review, rollout decisions |
| Administrators | Half-day session + guide | KB management, policies, configuration, rollout controls |
| DevOps / engineering | 2–3 knowledge-transfer sessions | Architecture, deployment, observability, runbooks, adapters, eval pipeline |

---

## 14. Post-Go-Live Support

| Item | Commitment (illustrative) |
|---|---|
| Hypercare | 4 weeks of daily monitoring and reviews |
| Severity 1 (service down, wrong actions) | Response within 1 hour, 24/7 |
| Severity 2 (degraded quality or performance) | Response within 4 business hours |
| Severity 3 (minor issues, questions) | Response within 2 business days |
| Model and prompt updates | Evaluated against the customer's eval set before rollout, with rollback |
| Continuous improvement | Monthly review of KPIs, content gaps, and failed conversations, which feed new eval cases |

---

## 15. Cost Model (Illustrative)

### 15.1 Infrastructure (production profile, customer AWS account)
Multi-AZ, redundant services, self-hosted observability: **~$570/month** at list prices (estimate, to be validated).

### 15.2 LLM usage
At ~40,000 conversations/month and ~$0.03–0.08 per conversation (fast model for triage, stronger model for resolution, prompt caching): **~$1,200–3,200/month**.

### 15.3 Value
If 35% of 40,000 requests are resolved automatically at a $6.00 baseline cost: **~$84,000/month** in avoided handling cost, against roughly $2,000–4,000/month in run costs. The project plan's KPIs are designed to verify this during the shadow and assist stages before full rollout.

### 15.4 Demo environment
A cost-reduced profile (Spot, ARM, single AZ, managed observability free tiers, scheduled shutdown) of the same Terraform code. Production-profile runs are done on demand for load tests, failure drills, and live demos.

---

## 16. Risks, Assumptions, Dependencies

### 16.1 Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| AI gives wrong answers or takes wrong actions | Medium | High | Staged rollout, policy engine, approvals, eval gates, instant rollback |
| Prompt injection or abuse | Medium | High | Input/output guardrails, tool permissions, adversarial testing |
| Integration delays with customer systems | High | Medium | Adapter interfaces defined early; synthetic adapters let work continue |
| LLM provider outage or rate limits | Low | High | Gateway fallbacks across providers/platforms; escalate to human |
| Cost overruns | Medium | Medium | Per-tenant budgets, caching, model routing, cost alerts |
| Low agent adoption | Medium | Medium | Agents involved in UAT; assist stage builds trust |
| PII exposure | Low | High | Masking at every layer, encryption, access controls, audits |
| Knowledge base is outdated or incomplete | High | Medium | Content gaps report; KB owners in support ops |

### 16.2 Assumptions
- Customer systems expose APIs (or can provide them) for orders, customers, and helpdesk.
- Customer can provide historical tickets for evaluation.
- English-only for initial rollout.
- Customer approves use of Claude via the Anthropic API or Amazon Bedrock.

### 16.3 Dependencies
- Timely credentials and network access from IT / DevOps.
- Availability of support staff for eval review, UAT, and shadow review.
- Legal / compliance review of data handling and AI disclosure.

---

## 17. Governance

| Forum | Frequency | Participants | Purpose |
|---|---|---|---|
| Working session | 2× weekly | Vendor team, customer project leads | Progress, blockers, decisions |
| Status report | Weekly | All stakeholders | Progress vs plan, risks, KPIs |
| Steering committee | Bi-weekly | Exec sponsor, team leads | Stage promotions, scope, escalations |
| Change requests | As needed | Sponsor + vendor lead | Scope or timeline changes, assessed for impact before approval |

---

## 18. Timeline

```
Month:        1         2         3         4         5
Discovery     ██
Setup/integ.    ██████
Offline eval          ██
UAT                     ███
Shadow                     ██████
Assist                           ████
Partial auto.                        ████
Rollout                                  ███
Hypercare                                   ████████
```

---

## Appendix A: Product Build Phases (Vendor Side)

The platform itself is built in these phases before customer deployment. Each phase ends with working software, tests, eval results, and documentation.

| Phase | Scope |
|---|---|
| 1 | Chat channel, core agent, RAG with citations, LLM gateway (routing, caching, fallbacks), eval framework, synthetic data and adapters, local Docker Compose |
| 2 | Account actions, policy engine, human approvals and durable workflows (Temporal), tenant-ready configuration (two brands), agent console |
| 3 | Email channel (inbound and outbound, threading, idempotency) |
| 4 | Observability and alerting, SLOs, business dashboards, AWS deployment via Terraform, load tests |
| 5 | Release safety (eval gates in CI, canary/shadow, feature flags), shadow mode and rollout controls, traffic simulator, incident drills, runbooks, demo environment and walkthrough |
| Stretch | SMS / WhatsApp, voice, multi-language, Kubernetes option, built-in helpdesk for small customers |

## Appendix B: Key Technology Choices

Details and rationale are in the design document and ADRs.

| Area | Choice |
|---|---|
| Backend | Python, FastAPI |
| Frontend | TypeScript, Next.js, shadcn/ui, Tailwind CSS |
| LLMs | Claude via the Anthropic API or Amazon Bedrock (fast model for triage and evaluation, stronger model for resolution) |
| Agent orchestration | Plain SDK; no agent framework |
| LLM gateway | In-house service: routing, caching, fallbacks, budgets, metering |
| Data | PostgreSQL with pgvector, Redis |
| Retrieval | Hybrid search (vector + keyword), reranking, contextual chunk enrichment; pluggable embedding provider |
| Workflows | Temporal (long-running workflows only) |
| Observability | OpenTelemetry, Prometheus, Grafana, Loki, Tempo, Langfuse |
| Identity | OIDC: Keycloak (local), AWS Cognito (demo), customer IdP (production) |
| Infrastructure | AWS (ECS Fargate, RDS, ElastiCache, SES, ALB), Terraform with environment profiles |
| PII detection | Microsoft Presidio + pattern checks |

## Appendix C: Data Sources (Synthetic / Public)

| Source | Use | License check |
|---|---|---|
| ABCD (Action-Based Conversations Dataset) | Conversations with policies and labeled agent actions; shadow-mode baseline | Pending |
| Bitext customer support dataset | Intent coverage, triage evaluation | Pending |
| Customer Support on Twitter | Real-world, messy customer language for robustness tests | Pending |
| Generated synthetic data | Orders, customers, products, KB articles, adversarial tickets | N/A |
