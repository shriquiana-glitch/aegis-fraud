# Build in Public #2 · Aegis-Fraud

My fraud detector caught 100% of simulated mule transfers. Then I found a flaw in how I was counting money.

The first version added every payment attempt to its graph. Even when the engine blocked a transfer, the recipient looked as if they had received the funds.

I separated scoring from settlement. Now only confirmed payments create graph edges. The engine looks for three-hop chains, multiple senders converging on one account and rapid splits across several destinations.

I also added behavioral signals for smishing, where a victim may use their usual phone. Has this person ever paid the recipient? How old is the account? How quickly would this payment drain the available balance?

On the same 12,250 synthetic test attempts, I saw three changes after adding the new context.

- Smishing detections rose from 50 to 59 out of 84.
- False positives fell from 37 to 20.
- Overall recall fell from 76.61% to 74.85%.

The biggest change was mule detection. Of 32 forwarding attempts, only two still had settled credits from at least three sources. The engine blocked both and caught 21 of the 32 attempts overall.

I also tested 24 concurrent retries across two API instances sharing SQLite. The result was one decision, one debit and one credit.

Local scoring reached 13.21 ms at p99 over 1,000 sequential requests. Six took at least 25 ms.

The next metric I want to measure is how much money actually reaches the end of a scam chain.

#BuildInPublic #FraudDetection #FinancialML #Python #FinTech
