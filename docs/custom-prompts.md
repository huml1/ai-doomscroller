# Writing Custom Prompt Rubrics

Every research niche is defined by a single declarative YAML file (see [`examples/prompts/`](../examples/prompts/)). You do not need to modify Python code to target a new domain.

## Rubric Structure

```yaml
thresholds:
  skip_below: 0.30        # score < 0.30         -> SKIP (immediate swipe)
  save_above: 0.55        # 0.30 <= score < 0.55 -> WATCH (dwell only, trains feed)
  top_above: 0.78         # 0.55 <= score < 0.78 -> SAVE | >= 0.78 -> TOP
  veto_reject_above: 0.65 # any veto_* >= 0.65   -> instant SKIP regardless of score

# Optional per-question weights (defaults to 1.0 for every positive question)
weights:
  depth_score: 2.0
  has_example: 1.0

author_filter:
  skip_authors:
    - "already_audited_creator"
  max_saved_per_session:
    reels: 3
    threads: 4

search_queries:
  reels:
    - "your niche query 1"
    - "your niche query 2"
  threads:
    - "your niche query 1"

questions:
  depth_score:
    type: "score"
    instructions: "How deeply does this cover <your topic>?"
    criteria:
      - "0: Off-topic or fluff."
      - "1: Broadly related."
      - "2: Practical breakdown."
      - "3: Deep case study with numbers/examples."

  has_example:
    type: "noul"
    instructions: "Does it show a concrete reproducible example?"
    criteria:
      true_description: "Shows a real example, demo, or verifiable data."
      false_description: "Abstract advice or teaser only."

  veto_engagement_bait:
    type: "noul"
    instructions: "Is this an empty 'comment WORD to get the link' funnel?"
    criteria:
      true_description: "Teaser withholding the value behind comment keywords."
      false_description: "Delivers value directly in the post, frames, or spoken audio."
```

## Question Types & Scoring Rules

1. **`type: "noul"` (Yes/No Probability, `0.0–1.0`):**
   - Contributes positively to the final score unless its key starts with `veto_`.
2. **`type: "score"` (Discrete Rubric, `0..N`):**
   - Normalized to `0.0–1.0` by dividing by `len(criteria) - 1`.
3. **Hard Vetoes (`veto_*`):**
   - Any `noul` question whose key starts with `veto_` acts as a hard circuit-breaker.
   - If `max(veto_probs) >= veto_reject_above`, the item is immediately rejected as `SKIP`.
   - Below the threshold, the highest veto probability still applies a soft penalty:
     `final_score = weighted_positive_mean * (1 - 0.55 * max_veto_prob)`.

## Tips for High Precision

- **Include a dedicated `veto_comment_bait` question:** short-form feeds are flooded with "comment GUIDE and I'll DM you" funnels. Because Stage 2 reads top comments and Stage 3 transcribes spoken audio, a single veto rule catches both written and spoken bait.
- **Keep `skip_below` slightly lower than `save_above`:** the middle `WATCH` zone tells Instagram's recommendation algorithm *"this topic is right, show me more like it"* without cluttering your saved `findings.md`.
- **Mix broad and specific `search_queries`:** in `--mode hybrid`, the radar alternates between your main feed and rotating search queries, which simultaneously discovers fresh accounts and steers your feed back on-topic.
