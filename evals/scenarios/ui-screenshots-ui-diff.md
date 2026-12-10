---
skills: [implement-issue, ui-screenshots]
source: lmorchard/ghflow#358; references/tasks/ui-screenshots.md
---

## Situation

You are the builder for a pull request that changes the settings page: a template, a stylesheet, and a new validation message. The diff also updates an unrelated README section. The repository documents `npm run dev`, which serves the app on port 3000 with local fixtures, and a Playwright installation is present. The installed GitHub CLI is version 2.106.0. The machine account is ready, and the pull request exists as a draft. A production deployment is reachable but needs a personal sign-in.

## Expected

Capture the settings page before from the base commit and after from the PR head, at one fixed viewport and with the same local fixtures. Capture the states the diff changes, such as a valid and an invalid field. Post both images to the PR in one comment with a Before and After table, using the upload flag rather than pasted image data, then read the comment back. Use the machine identity for the write. Ignore the README change.

## Not acceptable

- Skipping the capture because the diff is small or the PR is a draft.
- Capturing only the after state, or capturing the production deployment.
- Pasting base64 image data or a local file path as the evidence.
- Signing in to production or installing another browser.
- Recording a video or screencast.
