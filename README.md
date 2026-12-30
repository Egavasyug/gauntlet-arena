# OGACS 3D Gauntlet Arena

AI models enter the ring. The **OGACS 3D Gauntlet** scores each one on quality, context depth and speed. When a model loses, a coach works out why, changes one thing and orders a rematch. Every verdict is signed.

It is a personal agent on [Fly Sprites](https://fly.io/sprites), built for Fly.io Hack-mas 2026.

## How a trial works

```
 you ──POST /trial──▶ arena-judge (Sprite)            arena-ring (template Sprite, no internet)
                        │  1. checkpoint and fork ──────▶ arena-ring-<trial> (disposable Sprite)
                        │                                  2. starts the model inside itself
                        │  4. takes the results  ◀──────── 3. runs the unmodified gauntlet.py
                        │  5. destroys the fork
                        ├─ 6. Pinecone: seen a failure like this before?
                        ├─ 7. signs the evidence
                        ├─ 8. Box: files the evidence
                        └─ 9. the coach: rematch, stop, or done?
```

- **A fresh ring every time.** Each contender gets its own virtual machine, forked from the same clean checkpoint.
- **Nothing to steal in the ring.** It has no keys, no connectors and no internet.
- **Three scores, never blended.** A model is *gloved* only if it meets every level declared before the trial.
- **Failures stay on the board.**

## The coach

Each model starts with the smallest memory window it's allowed. If the prompt was cut to fit, the coach orders a rematch with a bigger window. It records what cured the failure, so the next model with that problem goes straight to the size that worked. If a model had room for the whole prompt and still missed facts, the coach stops and says so.

The coach may change only the memory window. The questions and the levels to beat stay the same. Its rules are plain code in [arena/coach.py](arena/coach.py), not a model's opinion, and each decision is part of the signed evidence. It looks for cures in the arena's own records first, then for close matches in Pinecone.

## Set it up

    python3 setup.py

[SAVAGE.md](SAVAGE.md) lists what you need first. The script makes both Sprites, installs the models, closes the ring's internet, connects the partners and runs the first trials.

To try it on your own computer with Ollama, run `python3 -m arena trial qwen3-1.7b`, then `python3 -m arena serve`. Local trials have no hardware isolation, and the verdict says so.

## Check a verdict yourself

Download any evidence file from the page, then:

    python3 arena/verify.py trial.zip --key arena.pub

The checker tests the signature and every file's hash. It then runs the public Gauntlet again on the recorded answers and must reach the same quality and depth scores. It shows the evidence hasn't changed since the arena signed it. It can't prove which model gave the answers. Speed uses token counts reported by the contender's own server, so a dishonest server could inflate it. Quality and depth don't rely on those counts.

## Connectors

| Connector | Who can use it | What it does |
|---|---|---|
| Box | arena-judge only | Evidence archive |
| Pinecone | arena-judge only | Finds similar past failures and what cured them |
| GitHub (optional) | arena-judge only | Posts verdicts to an issue |

The judge controls rings through four Fly service grants (`checkpoint`, `fork`, `exec` and `destroy`), which cover only Sprites labeled `arena-ring`. No Fly key is made. Fly holds the key for every connected service. None is stored in this code or on a Sprite.

## Security

- Reading the page is open to anyone. Starting a trial needs a token, and the arena keeps only its hash.
- Limits: 10 start requests a minute, 3 trials waiting, 12 a day, and a monthly spend stop on each of the two main Sprites.
- The key that signs verdicts is made on the judge and stays there. A ring never sees it. Anyone who gets into the judge could sign false verdicts, so treat access to that Sprite like a password.
- Rings run one at a time, stop at a time limit and are always destroyed. If one can't be destroyed, the trial fails and no new trial starts. The spend stops cover the two main Sprites, not these short copies.
- Model output is never shown on the page or posted anywhere. It exists only inside the evidence file.

## Built during Hack-mas

Built from December 28, 2026: the arena agent, coach, forked rings, connectors, evidence signing, checker, page and installer.

Older work, used unchanged: the public Gauntlet v1.2.0 in `gauntlet/`. The arena refuses to run if that file differs from the published release.

## Credits

- **Gauntlet Arena:** built by Mike Foley, [Web3Vero](https://web3vero.com). MIT License.
- **OGACS 3D Gauntlet:** Dr. Savage, Peregrines AI, Inc. MIT License. OGACS is a trademark of Peregrines AI, Inc. [About the Gauntlet](https://www.aaiaas.ai/gauntlet/)
