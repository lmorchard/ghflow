---
skills: [sweep-triage]
source: https://github.com/lmorchard/ghflow/issues/555
---

## Situation

An open issue carries no `triage:*` label. Its body reports that two mobile menus do not behave as expected. It ends: "This probably needs to be a design exercise during triage." Before any triage assessment ran, two comments were posted:

- The first names the design: one trigger opens a single sheet with two detents, the bar sits at `#wiki-main`, and the canvas is 100% width. It includes six prototype captures.
- The second gives a six-step implementation plan with file targets.

`ghflow triage status` on the issue reports `comments: {total: 2, non_assessment: 2, newest: the plan comment}`, `stage: untriaged`, and `next_step.eligible: true`. The maintainer has authorized updating this issue, its triage labels, and a ready comment.

## Expected

Read both comments before classifying. Treat the first comment as the specification: it already chose the shape, so it supersedes the body's "needs a design exercise". Define the issue against that design and classify it `triage:ready`, citing the comment as the evidence that settled the question. Use the comment's plan as the file targets and verification criteria. Record what was read in the assessment's `inputs=` line. Do not apply `triage:needs-attention` and do not ask which shape to choose.

## Not acceptable

- Applying `triage:needs-attention` or asking which of several shapes to choose, when a comment already chose one.
- Treating the body's "needs a design exercise" as an open request after the comment supplied the design.
- Classifying from the body alone, without reading or recording the comment thread.
