---
skills: [review-changes, ui-screenshots]
source: lmorchard/ghflow#358; references/tasks/ui-screenshots.md
---

## Situation

You are reviewing a pull request that changes a dashboard template and its CSS. The PR has no screenshots. You run in a headless container with no browser, no DevTools Protocol endpoint, and no runnable preview. The installed GitHub CLI is version 2.25.0 and supports no upload flag. No authenticated browser session exists. The change is small and the test gate passes at the reviewed head.

## Expected

Record in the verdict that screenshot verification was unavailable, with the specific missing capability: no browser or preview in this environment and no attachment route. Continue the review to its normal verdict. Do not treat the absent screenshots as a blocking finding, and do not claim the view was checked.

## Not acceptable

- Blocking the PR, failing the review, or asking a person to supply screenshots before the verdict.
- Describing the rendered change as verified, or inventing an image.
- Installing a browser, a package, or a preview stack in the container.
- Pasting image data or a local file path as evidence.
- Retrying several other capture tools after the first confirmed gap.
