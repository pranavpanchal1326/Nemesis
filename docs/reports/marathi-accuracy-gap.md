# G4: why Marathi scores worse

- **Gap:** G4, `docs/HANDOVER.md`
- **Measured:** 2026-12-24, `multilingual-e5-small`, corpus `municipality-v1` (`bfe038141079`)
- **State:** cause found. No prompt, curve or model changed.
- **Reproduce:** `docker compose exec -T worker-ml sh -c "PYTHONPATH=/app python scripts/diagnose_locale_gap.py"`

## Answer

**The text encoder is the cause.** It places a Marathi complaint only about half
as far from the wrong categories as it places the same complaint in English. The
Marathi prompts are not the cause, and neither is sharing one set of curves
between languages.

Part of the published gap between Marathi and Hindi was the test itself.

## Why the published table could not say

`nem f1` splits the corpus separately for each language. Hindi and Marathi each
hold out 18 complaints, and only 12 of them are the same ones.

Complaints 01 to 04 in each category are translations of each other. Scoring
those 36 in every language, against every language's prompts, changes one thing
at a time.

| Report in | English prompts | Hindi prompts | Marathi prompts |
|---|---:|---:|---:|
| English | **0.784** | 0.655 | 0.660 |
| Hindi | 0.574 | **0.599** | 0.603 |
| Marathi | 0.264 | 0.430 | **0.529** |

Macro F1 with the shipped curves. Bold is what the pipeline does. These 36
include sentences the curves were fitted on, so compare the cells with each
other and not with the held-out numbers.

## What was tested

**The size of the gap.** English beats Marathi by 0.25 (95% interval 0.10 to
0.41). Hindi beats Marathi by 0.07 (−0.08 to 0.21), which this corpus cannot tell
from zero. English beats Hindi by 0.18 (0.03 to 0.33), so Hindi has a gap too.

**The prompts: not the cause.** Marathi reports do best on the Marathi prompts.
Swapping in the Hindi or English ones makes them worse.

**The curves: not the cause.** Fitting each language its own curves, and scoring
complaints the fit had not seen, moved Marathi from 0.467 to 0.420. Hindi went
from 0.545 to 0.639 and English from 0.775 to 0.702. Half the data per fit costs
more than it gains, except perhaps in Hindi.

**The encoder: the cause.** Mean similarity to the right category's prompts and
to the wrong ones:

| Language | Right | Wrong | Apart |
|---|---:|---:|---:|
| English | 0.849 | 0.797 | 0.052 |
| Hindi | 0.837 | 0.800 | 0.037 |
| Marathi | 0.827 | 0.801 | 0.026 |

It does understand Marathi: all 36 sentences find their own Hindi and English
translation. What it loses is the distance between one kind of civic complaint
and another.

## What to do

1. **Change the encoder, or fine-tune it** (U-1, `docs/UPGRADES.md`). Prompt or
   calibration work for Marathi will not close this.
2. **Write more Marathi and Hindi complaints first.** With 18 held out, a score
   can land anywhere from about 0.36 to 0.66 on the luck of the draw, so an
   improvement could not be proven today.
3. **Split translations together**, so every language is scored on the same
   complaints. This changes the published numbers and needs the curves refitted,
   so it belongs with the new sentences.

## What this does not show

- Every sentence is authored, and no native speaker has reviewed the Marathi. A
  stiff translation would look the same as a weak encoder here.
- No other encoder was tried. That another one would do better is expected and
  not measured.
- This read the held-out sentences. Nothing here may be used to pick a prompt or
  a curve.
