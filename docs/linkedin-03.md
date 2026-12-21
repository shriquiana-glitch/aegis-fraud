# Build in Public #3 · Launching Aegis-Fraud

Four victims. Two mule accounts. One attempted cash-out.

I built Aegis-Fraud so an analyst can follow that chain, select a transfer and see exactly what triggered a block.

The investigation console is now part of the project. It runs directly in FastAPI and uses the same LightGBM model, NetworkX graph and decision rules as the scoring API. Its simulations have their own SQLite ledger.

One design decision changed my results. I stopped treating blocked attempts as money received. Only confirmed settlements now create graph edges.

On 12,250 synthetic test attempts, the updated engine caught 59 of 84 smishing transfers, up from 50. False positives fell from 37 to 20. Overall recall also fell, from 76.61% to 74.85%.

I tested the latency target under concurrent traffic too. Four local clients reached 267.62 requests per second with a P99 of 21.00 ms. At eight clients, P99 rose to 42.07 ms, above my 25 ms target.

Those limits are documented alongside the code, the reproducible benchmark and the tests.

If you clone the project, try the multi-hop scenario. Select a settled transfer, retry it and inspect why the next payment was blocked.

https://github.com/shriquiana-glitch/aegis-fraud

#BuildInPublic #FraudDetection #FinancialML #ExplainableAI #Python
