# Build in Public #4 · Aegis-Fraud

The model scored a cash-out at 25.43%. The blocking threshold was 45%. Why did Aegis-Fraud stop the transfer?

The receiving account had just collected funds from three sources. The proposed withdrawal completed a three-hop chain. Two graph rules fired, and the analyst can now download the five settled transfers behind that decision in a JSON investigation file.

I also went back to a performance target I missed in Phase 3. With eight concurrent clients, P99 latency was 42.065 ms. My target was under 25 ms.

I indexed recent account activity in memory, grouped concurrent writes into durable SQLite commits and moved TreeSHAP for approvals to case export. Blocks still include an immediate explanation.

In the latest local TCP benchmark, eight clients reached 598.63 requests per second with a P99 of 17.874 ms. Earlier pilots varied, so I published the workload and measurements alongside the code.

I also fixed a flaw in the simulator. A mule can only forward money that actually arrived. Then I added structured deposits and legitimate group collections.

On 12,570 synthetic test cases, the updated engine detected 144 of 170 structured payments. Overall precision reached 89.80% and recall reached 80.53%. One trade-off matters. On the same cases, smishing detection fell from 57 to 50 out of 84.

Try the multi-hop scenario in /ui. Select the blocked cash-out and download the evidence.

https://github.com/shriquiana-glitch/aegis-fraud

#BuildInPublic #FraudDetection #FinancialML #ExplainableAI #Python
