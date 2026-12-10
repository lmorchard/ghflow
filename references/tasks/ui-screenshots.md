# Capture and attach UI screenshots

When a change alters rendered UI, capture static before and after screenshots of the affected views and attach them to the pull request. When the environment cannot render a view or attach an image, report that the check was unavailable, with the reason, and continue.

This task never blocks, fails, or delays a pull request, a review, or a merge. It never invents evidence. A missing capability is a reported gap, not a defect in the change.

This is a companion task for [implement-issue](implement-issue.md) and [review-changes](review-changes.md). Read it only when the change affects rendered UI. The target repository's preview, setup, and data documentation is authoritative.

## Decide whether the change affects UI

Look for changes that a person sees in a rendered view:

- Templates, components, and view files, such as HTML, JSX, TSX, Vue, Svelte, or template engines.
- Stylesheets, design tokens, layout, icons, and theme files.
- Routes, navigation, form fields, validation messages, and user-facing strings.
- Server-rendered pages and fragments, and static site pages.

Do not run this task for changes that cannot alter a rendered view: documentation, comments, tests, lint rules, build configuration, CLI output, or back-end and data changes with no rendered surface. When a diff touches both, capture only the views that the UI change reaches. When you cannot tell whether a view renders, skip the capture and say why; do not guess.

## Choose representative views and states

Pick one to three views that the diff demonstrably changes. Name the route or view and the state in the comment that carries the images.

- Capture the changed screen at the diff's entry point, such as the page or component that now renders differently.
- Capture the states the change touches: populated, empty, loading, error, disabled, or long content. Do not capture states the change does not affect.
- Capture a second theme, locale, or viewport only when the diff changes that condition.
- Use local or test data. Use the same data, route, and viewport on both sides so that only the change differs.
- Use a fixed viewport of 1280 by 800 unless the repository documents another size. Compare like with like.

## Capture before and after

The before image shows the base commit and the after image shows the pull request head. Keep both checkouts outside the implementation worktree, for example as temporary detached worktrees at the two commits.

1. Start the repository's documented preview or development server from the base checkout. Use the documented command, port, and test data. Do not start a service the repository forbids.
2. Capture each chosen view and state as a PNG at the fixed viewport. Wait for the page to settle before the capture. Scripted browser capture is deterministic; manual capture is acceptable when the tool records the viewport.
3. Stop the server, start it from the head checkout on the same port and data, and capture the same views and states.
4. Name the pairs so that they stay together, such as `before-1.png` and `after-1.png`.
5. Write the images and the comment body into one temporary directory outside the checkout, so that relative paths resolve.

Use a browser or capture path that this environment already reaches:

- The repository's own screenshot or preview command, when it documents one.
- The Playwright command line, when it is installed: `npx playwright screenshot --viewport-size=1280,800 --wait-for-timeout=1000 URL before-1.png`.
- A Chromium DevTools Protocol endpoint, `fx4a`, or another installed headless browser.

Do not install a browser, a package, or a plugin for this task without authorization. An absent browser is a reported gap, not a reason to change the environment.

Capture static screenshots only. Video and screencast capture are out of scope.

## Attach the images to the pull request

Check that the installed GitHub CLI supports attachments by reading its help:

```sh
python3 "$GHFLOW_CLI" exec -- gh pr comment --help | grep -q -- '--attach'
```

`--attach` is available in `gh` 2.99.0 and later. Run every GitHub write under the machine identity, following [Agent identity](../shared/identity.md).

Write a comment body with a Before and After table. Each cell holds a Markdown image reference to that PNG, with a path relative to the body file:

```markdown
## Screenshots

| Before | After |
| --- | --- |
| the before image | the after image |
```

Replace each cell text with a Markdown image whose source is that PNG's path relative to the body file. The upload command rewrites each relative image reference to the uploaded asset; read its help text for the exact form.

Post the comment with both attachments:

```sh
python3 "$GHFLOW_CLI" exec -- gh pr comment PR_URL --body-file BODY.md --attach before-1.png --attach after-1.png
```

The command uploads each image and rewrites the relative references in the body to the uploaded asset. Name the view and state in the table, or add a line for each pair.

Use a pull request description edit only when the handoff asks for the table in the description. Write the existing body plus the table to the body file; the command replaces the description.

```sh
python3 "$GHFLOW_CLI" exec -- gh pr edit PR_URL --body-file BODY.md --attach before-1.png --attach after-1.png
```

When `--attach` is missing, fall back to the comment box in an authenticated browser session, and upload the files there. Without either route, report the gap and stop. Never paste image bytes, base64 data, or local file paths as evidence.

After the write, read the comment back and confirm that both images render. Read the comment and the current head with `pr-state`, and follow [GitHub writes](../shared/github-writes.md). Keep the images until the read-back succeeds, then remove the temporary directory.

## Fail safe when a capability is missing

Check each capability before you start. On the first missing one, skip the remaining capture steps and report the gap:

| Missing capability | Reason to report |
| --- | --- |
| No reachable browser or capture tool | `browser unavailable` |
| No runnable preview, missing dependencies, or an unusable data store | `preview unavailable` |
| A server that cannot start in this environment | `preview did not start: ERROR` |
| No `--attach` support and no authenticated browser session | `no attachment route` |

Write one sentence where the reader looks: the pull request comment for a builder, the review verdict or body for a reviewer. Name the missing capability and the command or error that showed it. For example: "Screenshot verification unavailable: no browser or CDP endpoint in this environment." Do not retry repeatedly with other tools, and do not describe a view as verified. A reported gap is a complete result for this task.

A headless container without a browser is the normal degraded case. It must not stop an implementation, a review, or a merge.

## Safety

- Capture local or test data only. Do not sign in to production, open admin views, or change live data or services to make a view render.
- Keep secrets, tokens, session identifiers, personal data, and private messages out of the frame. Redact or crop the region when a capture includes them.
- Do not capture a terminal or a page that shows credentials. Check each image before upload.
- Remove temporary checkouts, servers, and images afterward. Leave no process running.
- Follow the repository's rules for preview services, ports, and fixtures, and do not start a service that its documentation forbids.

## Report

For a builder, return the attached images or the unavailable reason, the views and states captured, the base and head commits, and where the images were attached. For a reviewer, compare any attached images with the diff, name the views they do not show, and record a missing capture as an evidence limit in the verdict, not as a blocking finding. A reviewer does not upload images; a review verdict has no attachment route.

Return the observation with its limits. Examples are "captured in Chromium at 1280 by 800 with test fixtures" and "not exercised: this environment has no browser".
