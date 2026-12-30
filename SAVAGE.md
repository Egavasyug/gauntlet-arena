# Your part, Dr. Savage

One script builds everything in your own accounts. These four steps are yours.

**1. Accounts (about 10 minutes)**
- Fly.io: sign up, then install [flyctl](https://fly.io/docs/flyctl/install/) and run `fly auth login`.
- Box: make a **new, empty** account. Fly's Box connection can reach the whole account, so don't use one that holds files.
- Pinecone: make a free account and create one API key.

**2. Build it (about 40 minutes, mostly waiting)**

    python3 setup.py

It shows you what it will make and waits for your yes. Two Fly pages open. On one you approve Box. On the other you paste the Pinecone key. **Connect at least one, or the entry does not qualify.** Both is better: Box and Pinecone each give their own prize. Never paste a key in chat, email or the code.

**3. Read and approve**
- The arena page. The script prints its address at the end.
- `README.md` and `LICENSE`. The credit to Mike Foley, Web3Vero is already in both. Check the trademark line too.
- The form answers and the post in `SUBMISSION.md`. Change any word you like.

**4. Publish and submit**
- Put this folder in a public GitHub repo under your name.
- Post the demo from your account and tag @flydotio.
- Submit at https://fly.io/hackmas/. It closes before midnight Pacific on Friday, January 1. Aim for December 31.

**Money.** The script sets each of the two Sprites to stop at $2 a month. The short-lived ring copies bill separately and are destroyed after each trial. One match can take up to three trials.

**Stuck?** Run `python3 setup.py` again. It carries on from where it stopped.

**Remove it all.** Run `fly sprites destroy arena-judge` and `fly sprites destroy arena-ring`, then delete the four `arena-...` grants (`fly sprites grants list` shows them) and the arena's connectors in the Fly dashboard.
