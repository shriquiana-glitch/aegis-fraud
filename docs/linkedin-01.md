# Build in Public · 01

Three more fraud attempts caught. Nine more legitimate transfers blocked.

That was the trade-off when I added velocity and graph rules to LightGBM in the first version of Aegis-Fraud.

I built a synthetic stream of 61,256 bank and QR transfer attempts. I trained on the first 28 days, tuned the decision threshold on the next four and tested on the final eight.

On 12,250 held-out attempts, the hybrid engine caught 131 of 171 fraud cases. Each decision includes the rules that fired and the strongest model signals in plain English.

The hardest scenario was smishing. The victim can authorize the payment on their usual device. My engine missed 34 of 84 such attempts.

The local API reached 18.94 ms at p99 over 1,000 sequential requests. Nine took at least 25 ms. These are synthetic results on one machine.

My next experiment will ask how early a graph can flag a scam ring, especially before the second victim pays.

How would you weigh three additional detections against nine extra false positives?

#BuildInPublic #FraudDetection #FinancialML #Python #ExplainableAI
