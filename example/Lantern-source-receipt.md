# Follow the seed packet correction to its source

The Lantern Seed Library example contains two fictional conversations. The packet correction has record ID `lantern:packet-label-order`. Its citation points to Mira’s message in `lantern:packet-workshop`.

> Put the common name first on each seed packet. The botanical name goes underneath.

The other conversation concerns where to hang the swap calendar. It has its own record ID, conversation ID and cited message. Run `python example/run.py --all` (or `wary example --all`) to read both handoffs.

Run `python example/run.py --receipt` to display the source of each record. The verifier checks the conversation, message, speaker, client and exact text. To inspect the fields, open the [fictional source messages](Lantern-source-receipt.json) beside the [handoff records](lantern-example.json).
