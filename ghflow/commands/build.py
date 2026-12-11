"""``build`` commands: finish, publish, and complete."""

from ghflow_core import build, worktree
from ghflow_core.board import board_set_status
from ghflow_core.gate import run_gate
from ghflow_core.handoff import InputPathError, assert_agent_input_path, notes_root
from ghflow_core.pr import pr_create
from ghflow_core.transport import checkout_repo, parse_issue

from . import emit


def add_arguments(commands):
    build_parser = commands.add_parser("build", help="Task builder operations.")
    build_commands = build_parser.add_subparsers(dest="build_command", required=True)
    build_finish_cmd = build_commands.add_parser("finish", help="Verify local gates (make check) and commit changes under machine identity.")
    build_finish_cmd.add_argument("--message", "-m", help="commit message (default: auto-derived from branch)")
    build_finish_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_finish_cmd.add_argument("--no-gate", action="store_true", help="bypass local gate check")
    build_finish_cmd.add_argument("--no-clean-drift", action="store_false", dest="clean_drift", default=True, help="do not revert gate-induced diffs in pre-existing files")
    build_publish_cmd = build_commands.add_parser("publish", help="Push branch, create or reuse PR, and set board In review.")
    build_publish_cmd.add_argument("issue", nargs="?", help="issue URL or number")
    build_publish_cmd.add_argument("--repo", help="OWNER/NAME when not inside a git checkout with GitHub origin")
    build_publish_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_publish_cmd.add_argument("--draft", action="store_true", help="create PR as draft")
    build_publish_cmd.add_argument("--title", help="custom PR title")
    build_publish_cmd.add_argument("--body", help="custom PR body")
    build_publish_cmd.add_argument("--body-file", metavar="FILE", help="UTF-8 file with custom PR body")
    build_publish_cmd.add_argument("--owner", help="board owner")
    build_publish_cmd.add_argument("--project", type=int, help="board project number")

    build_complete_cmd = build_commands.add_parser("complete", help="Run gate, commit, push, and publish in order, stopping at the first failure.")
    build_complete_cmd.add_argument("--message", "-m", help="commit message (default: auto-derived from branch)")
    build_complete_cmd.add_argument("--title", help="custom PR title (default: auto-derived from issue or branch)")
    build_complete_cmd.add_argument("--body", help="custom PR body")
    build_complete_cmd.add_argument("--body-file", metavar="FILE", help="UTF-8 file with custom PR body")
    build_complete_cmd.add_argument("--path", help="worktree path (default: current directory)")
    build_complete_cmd.add_argument("--gate", dest="gate_command", action="append", metavar="CMD",
                                    help="gate command to execute; repeat to run a sequence in order (default: make check)")
    build_complete_cmd.add_argument("--no-gate", action="store_true", help="bypass local gate check")


def run(args, parser):
    build_deps = dict(
        primary_checkout=worktree.primary_checkout,
        checkout_repo=checkout_repo,
        parse_issue=parse_issue,
        assert_agent_input_path=assert_agent_input_path,
        input_path_error=InputPathError,
        notes_root=notes_root,
        pr_create=pr_create,
        board_set_status=board_set_status,
    )
    if args.build_command == "finish":
        result, status = build.build_finish(message=args.message, cwd=args.path, no_gate=args.no_gate,
                                            clean_drift=args.clean_drift, gate_fn=run_gate,
                                            primary_checkout=worktree.primary_checkout)
    elif args.build_command == "publish":
        result, status = build.build_publish(issue=args.issue, cwd=args.path, repo=args.repo, draft=args.draft,
                                             title=args.title, body=args.body, body_file=args.body_file,
                                             owner=args.owner, project=args.project, **build_deps)
    else:
        result, status = build.build_complete(message=args.message, cwd=args.path, no_gate=args.no_gate,
                                              gate_command=args.gate_command, title=args.title,
                                              body=args.body, body_file=args.body_file,
                                              gate_fn=run_gate, **build_deps)
    return emit(result, status)
