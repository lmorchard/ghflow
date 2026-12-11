"""``tags``: Universal Ctags symbol indexing, search, and outlines."""

from ghflow_core import tags

from . import emit


def add_arguments(commands):
    tags_parser = commands.add_parser("tags", help="Universal Ctags symbol indexing, definition search, and outlines.")
    tags_commands = tags_parser.add_subparsers(dest="tags_command", required=True)
    tags_gen = tags_commands.add_parser("generate", help="Generate or refresh tags for git-tracked source files.")
    tags_gen.add_argument("--repo", help="repository root (default current directory)")
    tags_gen.add_argument("--out", help="output tags file path (default .git/tags)")
    tags_gen.add_argument("--languages", help="comma-separated languages to index (e.g. Python,JavaScript,TypeScript)")
    tags_find = tags_commands.add_parser("find", help="Find definitions matching a symbol name.")
    tags_find.add_argument("symbol", help="symbol name to look up")
    tags_find.add_argument("--repo", help="repository root (default current directory)")
    tags_find.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_find.add_argument("--kind", help="filter by symbol kind (function, class, method, variable, etc.)")
    tags_find.add_argument("--prefix", action="store_true", help="prefix match instead of exact match")
    tags_find.add_argument("--refs", action="store_true", help="include bounded, code-only reference locations")
    tags_find.add_argument("--ref-limit", type=int, default=5, help="maximum references to return (default 5)")
    tags_find.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")
    tags_outline = tags_commands.add_parser("outline", help="List symbol definitions in a file as compact line ranges.")
    tags_outline.add_argument("file", help="path to source file")
    tags_outline.add_argument("--repo", help="repository root (default current directory)")
    tags_outline.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_outline.add_argument("--kinds", help="comma-separated kinds to include, or 'all' (default function, func, method, member, class, struct, interface, enum, constructor, macro, subroutine)")
    tags_outline.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")
    tags_brief = tags_commands.add_parser("brief", help="Return compact definitions and file outlines for one or more symbols.")
    tags_brief.add_argument("symbols", nargs="+", help="symbol names to look up")
    tags_brief.add_argument("--repo", help="repository root (default current directory)")
    tags_brief.add_argument("--tags-file", help="tags file path (default .git/tags)")
    tags_brief.add_argument("--kinds", help="comma-separated outline kinds to include, or 'all' (default function, func, method, member, class, struct, interface, enum, constructor, macro, subroutine)")
    tags_brief.add_argument("--refs", action="store_true", help="include bounded, code-only reference locations")
    tags_brief.add_argument("--ref-limit", type=int, default=5, help="maximum references per symbol (default 5)")
    tags_brief.add_argument("--json", action="store_true", help="print the detailed JSON result instead of compact lines")

def run(args, parser):
    if args.tags_command == "generate":
        languages = [l.strip() for l in args.languages.split(",")] if args.languages else None
        result, status = tags.generate_tags(repo_root=args.repo, out_path=args.out, languages=languages)
    elif args.tags_command == "find":
        result, status = tags.find_tags(args.symbol, repo_root=args.repo, tags_file=args.tags_file,
                                        exact=not args.prefix, kind=args.kind)
        if status == 0 and args.refs:
            result["references"] = tags.find_references(args.symbol, repo_root=args.repo,
                                                        limit=args.ref_limit)
        text_output = None if args.json else tags.format_find_text(result)
        return emit(result, status, text_output)
    elif args.tags_command == "outline":
        result, status = tags.outline_file(args.file, repo_root=args.repo, tags_file=args.tags_file)
        text_output = None if args.json else tags.format_outline_text(result, tags.parse_kinds(args.kinds))
        return emit(result, status, text_output)
    else:
        result, status = tags.brief(args.symbols, repo_root=args.repo, tags_file=args.tags_file,
                                    refs=args.refs, ref_limit=args.ref_limit)
        text_output = None if args.json else tags.format_brief_text(result, tags.parse_kinds(args.kinds))
        return emit(result, status, text_output)
    return emit(result, status)
