# Lumen Assistant implementation guide

This guide applies to the Assistant feature. Keep it scoped to the feature when integrating with an existing repository. Preserve existing repository instructions.

1. Read [PRODUCT.md](PRODUCT.md) and [IMPLEMENTATION.md](IMPLEMENTATION.md). Use [UX.md](UX.md) for behavior and [ARCHITECTURE.md](ARCHITECTURE.md) for service boundaries.
2. Use [openapi.yaml](openapi.yaml) for HTTP and [LLM_PROTOCOL.md](LLM_PROTOCOL.md) for model actions. Keep both contracts separate. Update contracts, fixtures and tests together.
3. Keep changes additive. Reuse existing Lumen components and service conventions. Keep the existing SQL editor intact. Route assistant reads directly to PostgreSQL through the restricted executor.
4. Use synthetic data only in public code, examples and tests. Keep credentials, internal addresses, production schemas and real prompts out of the repository. Bundle frontend dependencies for offline use.
5. Work in small reviewable milestones. Run applicable build, type, contract, isolation and integration tests. Report actual results and distinguish simulated model behavior from verified on-prem behavior.

Start with one batch, one graph and one follow-up. Use the same code path for scripted and live model responses after parsing. Avoid introducing extra services or transport protocols for deferred features.
