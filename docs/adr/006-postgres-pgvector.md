# ADR-006: Postgres + pgvector for vector search

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Retrieval needs vector similarity search over knowledge-base chunks, combined with keyword search and filtering by tenant, KB version, and metadata. Expected size is thousands to hundreds of thousands of chunks per tenant. The system already depends on Postgres for relational data.

## Decision
Use **Postgres with the pgvector extension** for embeddings (HNSW indexes) and **Postgres full-text search** for keyword retrieval, combined with reciprocal rank fusion.

## Alternatives considered
- **Pinecone (managed):** strong at scale, but data leaves the customer's environment and adds a vendor for customer IT to approve.
- **Qdrant / Weaviate / Milvus (self-hosted):** capable, but another stateful system to run, back up, and secure; data duplicated between two stores.
- **OpenSearch / Elasticsearch:** strong hybrid search, but heavy to operate for this scale.

## Consequences
- **+** No extra infrastructure; available on RDS, Cloud SQL, and Azure managed Postgres.
- **+** Tenant and metadata filters in plain SQL; joins with documents and versions in one query.
- **+** One backup, security, and access-control model for all data.
- **+** Atomic KB version switches inside one database.
- **−** Lower ceiling than dedicated engines at very large scale or very high query volume.
- **−** Vector workload shares resources with transactional workload (mitigated by sizing; a read replica is an option).

## Revisit when
- A tenant exceeds tens of millions of vectors, or retrieval latency/throughput targets can't be met with tuning and read replicas.
