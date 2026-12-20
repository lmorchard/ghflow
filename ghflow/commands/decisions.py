"""``decisions``: durable, identified decision records for one issue.

``record`` appends one record to ``.ghflow/decisions/<issue-number>.jsonl`` in
the repository and ``show`` reads them back. The handoff renders the record file
under ``Confirmed decisions:`` as id-tagged summaries.
"""

from datetime import date as _date

from ghflow_core import decisions

from . import emit


def add_arguments(commands):
    decisions_cmd = commands.add_parser(
        "decisions",
        help="Record and read the durable decision record for one issue; writes "
             ".ghflow/decisions/<issue-number>.jsonl in the repository.")
    subs = decisions_cmd.add_subparsers(dest="decisions_command", required=True)

    record_cmd = subs.add_parser(
        "record", help="Append one decision record for an issue, or supersede an earlier record.")
    record_cmd.add_argument("issue", help="issue URL or number")
    record_cmd.add_argument("--question", required=True, help="the choice that was open")
    record_cmd.add_argument("--answer", required=True, help="the decision taken")
    record_cmd.add_argument("--alternative", action="append", default=[], metavar="TEXT",
                            help="an option the decision weighed; repeat for each")
    record_cmd.add_argument("--evidence", action="append", default=[], metavar="TEXT",
                            help="a source for the answer; repeat for each")
    record_cmd.add_argument("--tradeoff", default="", help="what the decision costs or gives up")
    record_cmd.add_argument("--assumed", required=True, help="the premise that must stay true")
    record_cmd.add_argument("--decided-by", default="agent", choices=list(decisions.DECIDED_BY),
                            help="who answered: user, agent, or runner (default agent)")
    record_cmd.add_argument("--status", default="accepted", choices=list(decisions.STATUSES),
                            help="record status (default accepted)")
    record_cmd.add_argument("--supersedes", metavar="D-N",
                            help="the earlier record this one replaces")
    record_cmd.add_argument("--date", help="record date as YYYY-MM-DD (default today)")
    record_cmd.add_argument("--root", metavar="DIR",
                            help="repository root holding .ghflow (default: the checkout root)")

    show_cmd = subs.add_parser(
        "show", help="Print the durable records for one issue as JSON; never writes.")
    show_cmd.add_argument("issue", help="issue URL or number")
    show_cmd.add_argument("--root", metavar="DIR",
                          help="repository root holding .ghflow (default: the checkout root)")


def run(args, parser):
    if args.decisions_command == "show":
        return _show(args)
    return _record(args)


def _show(args):
    try:
        path = decisions.record_path(args.issue, args.root)
    except decisions.DecisionError as error:
        return emit({"errors": [{"part": "issue", "error": str(error)}]}, 1)
    records = decisions.load_records(path)
    return emit({"issue": decisions.issue_number(args.issue), "path": str(path),
                 "count": len(records), "records": records}, 0)


def _record(args):
    on = None
    if args.date:
        try:
            on = _date.fromisoformat(args.date)
        except ValueError:
            return emit({"errors": [{"part": "date",
                                     "error": f"--date must be YYYY-MM-DD; got {args.date!r}."}]}, 1)
    try:
        entry = decisions.record(
            args.issue, args.question, args.answer, alternatives=args.alternative,
            evidence=args.evidence, tradeoff=args.tradeoff, assumed=args.assumed,
            decided_by=args.decided_by, status=args.status, supersedes=args.supersedes,
            on=on, root=args.root)
        path = decisions.record_path(args.issue, args.root)
    except decisions.DecisionError as error:
        return emit({"errors": [{"part": "decision", "error": str(error)}]}, 1)
    return emit({"id": entry["id"], "path": str(path), "record": entry}, 0)
