"""Controller prompts unit tests (split from test_run_queue.py)."""

from tests.ghflow_runner import support as _support
from tests.ghflow_runner.support import *  # noqa: F401,F403

setUpModule = _support.setUpModule
tearDownModule = _support.tearDownModule


class ComposePromptTests(unittest.TestCase):
    """Tests for prompt composition."""

    def test_strips_yaml_frontmatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            (skill_dir / "SKILL.md").write_text("---\nname: ghflow\n---\n# ghflow\nSkill content.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.")
            self.assertFalse(prompt.startswith("---"))
            self.assertIn("# ghflow\nSkill content.", prompt)
            self.assertIn(f"Base directory for this skill: {skill_dir}", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_step_composes_focused_worker_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.", step="implement-issue")
            self.assertIn("# ghflow-build-slim: implement-issue", prompt)
            self.assertIn("Local-model single session", prompt)
            self.assertIn("implement-issue.md", prompt)
            self.assertIn("export GHFLOW_CLI=", prompt)
            self.assertIn("tags brief", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_decompose_issue_inlines_the_decompose_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "decompose-parent-issue.md").write_text(
                "# Decompose\nWrite a coverage map.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.",
                                              step="decompose-issue")
            self.assertIn("# Decompose", prompt)
            self.assertIn("Write a coverage map.", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_prepare_project_facts_inlines_its_task_procedure(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "prepare-project-facts.md").write_text(
                "# Prepare the project facts\nRefresh `.ghflow/project.md`.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.",
                                              step="prepare-project-facts")
            self.assertIn("# Prepare the project facts", prompt)
            self.assertIn("Refresh `.ghflow/project.md`.", prompt)
            self.assertIn("Follow the handoff.", prompt)

    def test_step_inlines_slim_skill_body_when_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)
            slim_dir = skill_dir / "skills" / "build-slim"
            slim_dir.mkdir(parents=True)
            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement", encoding="utf-8")
            (slim_dir / "SKILL.md").write_text("---\nname: ghflow-build-slim\n---\n# Slim Builder\nDo work in ABSOLUTE_SKILL_DIRECTORY.\n", encoding="utf-8")
            prompt = runner_prompts.compose_prompt(skill_dir, "Follow the handoff.", step="implement-issue")
            self.assertIn("# Slim Builder", prompt)
            self.assertIn(f"Do work in {skill_dir}.", prompt)
            self.assertFalse(prompt.startswith("---"))
            self.assertIn("Operative rules are inlined above.", prompt)

    def test_compose_prompt_matches_the_pre_extraction_output(self):
        """Every composition branch keeps its complete pre-extraction string."""
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp)

            def check(name, handoff="Follow the handoff.", **kwargs):
                self.assertEqual(
                    runner_prompts.compose_prompt(skill_dir, handoff, **kwargs),
                    golden(name, SKILL_DIR=str(skill_dir)))

            (skill_dir / "SKILL.md").write_text(
                "---\nname: ghflow\ndescription: x\n---\n# ghflow\nSkill content.\n",
                encoding="utf-8")
            check("no_step")
            check("unknown_step", step="define-issue")
            check("implement_missing_slim", step="implement-issue")

            tasks_dir = skill_dir / "references" / "tasks"
            tasks_dir.mkdir(parents=True)
            (tasks_dir / "implement-issue.md").write_text("# Implement\n", encoding="utf-8")
            check("implement_task_only", step="implement-issue")

            slim_dir = skill_dir / "skills" / "build-slim"
            slim_dir.mkdir(parents=True)
            (slim_dir / "SKILL.md").write_text(
                "---\nname: ghflow-build-slim\n---\n# Slim Builder\n"
                "Do work in ABSOLUTE_SKILL_DIRECTORY.\n", encoding="utf-8")
            check("implement_slim", step="implement-issue")

            (tasks_dir / "prepare-project-facts.md").write_text(
                "# Prepare the project facts\nRefresh `.ghflow/project.md`.\n", encoding="utf-8")
            check("facts", step="prepare-project-facts")

            review_dir = skill_dir / "skills" / "review-slim"
            review_dir.mkdir(parents=True)
            (review_dir / "SKILL.md").write_text(
                "---\nname: ghflow-review-slim\n---\n"
                "## 1. Tool setup\nexport GHFLOW_CLI=\"ABSOLUTE_SKILL_DIRECTORY/bin/ghflow\"\n\n"
                "## 3. What to examine\nCheck requirements.\n\n"
                "## 4. Post the review verdict\nUse `review verdict`.\n", encoding="utf-8")
            check("remote_review", handoff="Handoff", step="review-changes", remote=True)
            check("remote_implement_compose", handoff="Handoff", step="implement-issue", remote=True)


class PublishFailureDirectiveTests(unittest.TestCase):
    """The retry directive for a publishing step that published nothing (#509)."""

    def test_names_the_failure_and_asks_for_an_edit(self):
        text = runner_prompts.publish_failure_directive(
            None, "address-pr-review failed to publish (no worktree to publish); "
                   "PR head still 83b4381")
        self.assertIn("The previous session ended without publishing a change: "
                      "address-pr-review failed to publish (no worktree to publish); "
                      "PR head still 83b4381.", text)
        self.assertIn("Do not wait for events, reviews, or checks to arrive; "
                      "start by making the first edit now.", text)

    def test_appends_the_failing_check_evidence(self):
        text = runner_prompts.publish_failure_directive(
            "", "repair-conflict produced no commit; PR head still abc1234",
            evidence="Failing checks: lint.\nTypeError: boom")
        self.assertIn("Fix these failing checks:\nFailing checks: lint.\nTypeError: boom", text)

    def test_keeps_an_existing_extra_text(self):
        text = runner_prompts.publish_failure_directive(
            "Base directive.", "implement-issue produced no commit; PR head still abc1234")
        self.assertTrue(text.startswith("Base directive."))
        self.assertIn("without publishing a change", text)


class ReasoningLoopDirectiveTests(unittest.TestCase):
    """The retry directive for a session that stalled in a reasoning loop (#578)."""

    def test_names_the_stall_and_the_smaller_budget(self):
        text = runner_prompts.reasoning_loop_directive(None, max_turns=75)
        self.assertIn("stalled in a reasoning loop", text)
        self.assertIn("75 turns", text)
        self.assertIn("Start by making the first edit", text)

    def test_names_the_previous_actions_so_work_is_not_repeated(self):
        text = runner_prompts.reasoning_loop_directive(
            "", actions=["edit: src/a.py", "shell: make check"])
        self.assertIn("must not repeat", text.lower())
        self.assertIn("- edit: src/a.py", text)
        self.assertIn("- shell: make check", text)

    def test_keeps_an_existing_extra_text(self):
        text = runner_prompts.reasoning_loop_directive("Base directive.", max_turns=75)
        self.assertTrue(text.startswith("Base directive."))
