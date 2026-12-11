"""``discussion`` commands and their GraphQL notebook helpers."""

from ghflow_core.discussion import discussion_post, discussion_read, format_discussion_read
from ghflow_core.transport import checkout_repo, resolve_identity_or_none

from . import emit


def add_arguments(commands):
    discussion_group = commands.add_parser("discussion", help="Discussion notebook reads and writes.")
    discussion_commands = discussion_group.add_subparsers(dest="discussion_command", required=True)
    disc_post = discussion_commands.add_parser("post", help="Append a note to a titled discussion in a category, creating it once, and read the write back.")
    disc_post.add_argument("--repo", help="OWNER/NAME; defaults to the current checkout")
    disc_post.add_argument("--category", required=True, help="discussion category slug, such as lab-notebook")
    disc_post.add_argument("--title", required=True, help="exact discussion title to find or create")
    disc_post.add_argument("--body-file", required=True, metavar="FILE", help="UTF-8 file with the note body")
    disc_read = discussion_commands.add_parser("read", help="Read a titled discussion and its comments without writing.")
    disc_read.add_argument("--repo", help="OWNER/NAME; defaults to the current checkout")
    disc_read.add_argument("--category", help="discussion category slug, such as lab-notebook")
    disc_read.add_argument("--title", help="exact discussion title to read")
    disc_read.add_argument("--url", help="discussion URL, or discussion number with --repo")
    disc_read.add_argument("--json", action="store_true", help="print structured JSON instead of a readable digest")


def run(args, parser):
    repo = args.repo or checkout_repo()
    if not repo:
        parser.error("Give --repo OWNER/NAME, or run inside a checkout.")
    text_output = None
    if args.discussion_command == "post":
        result, status = discussion_post(repo, args.category, args.title, args.body_file,
                                         identity=resolve_identity_or_none())
    else:
        result, status = discussion_read(repo, category=args.category, title=args.title,
                                         url=args.url)
        if not args.json:
            text_output = (format_discussion_read(result) if result.get("discussion")
                           else result.get("reason") or "No discussion found.")
    return emit(result, status, text_output)
