# ACIT Gateway

ACIT Gateway is a test-mode agentic commerce prototype built for the Razorpay AI Buildathon. It checks an Agent's ES256 signature, User-approved Mandate, Merchant Catalog and Guardrails before creating a Razorpay test order.

After installing the wheel, run `python -m src.demo` in a fresh virtual environment. The demo uses a temporary database and simulates the external order response and payment notification. It exercises signed checkout, refusal, duplicate handling and audit verification without credentials. The first dependency installation needs network access.

The [repository guide](../README.md) covers the local API, Docker and the optional Razorpay test order. See the [API contract](SPEC.md), [component diagram](ARCHITECTURE.md), [glossary](CONTEXT.md), [project brief](PRD.md) and [design decisions](adr/).

Use test credentials only. Order creation and payment confirmation are separate events.
