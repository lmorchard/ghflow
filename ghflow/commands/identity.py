"""``identity``: report or export the configured agent identity."""

import json
import shlex
import sys

from ghflow_core.transport import GhError, identity_env, resolve_identity

from . import emit


def add_arguments(commands):
    ident = commands.add_parser("identity", help="Report or export the configured agent identity.")
    ident.add_argument("--export", action="store_true", help="output shell export statements")

def run(args, parser):
    try:
        identity = resolve_identity()
    except GhError as error:
        sys.stderr.write(f"{error}\n")
        return 1
    if args.export:
        try:
            env = identity_env(identity)
        except GhError as error:
            sys.stderr.write(f"{error}\n")
            return 1
        statements = ["unset GITHUB_TOKEN"]
        if "GH_TOKEN" in env:
            statements.append(f'export GH_TOKEN={shlex.quote(env["GH_TOKEN"])}')
        if "GIT_AUTHOR_NAME" in env:
            statements.append(f'export GIT_AUTHOR_NAME={shlex.quote(env["GIT_AUTHOR_NAME"])}')
        if "GIT_COMMITTER_NAME" in env:
            statements.append(f'export GIT_COMMITTER_NAME={shlex.quote(env["GIT_COMMITTER_NAME"])}')
        if "GIT_AUTHOR_EMAIL" in env:
            statements.append(f'export GIT_AUTHOR_EMAIL={shlex.quote(env["GIT_AUTHOR_EMAIL"])}')
        if "GIT_COMMITTER_EMAIL" in env:
            statements.append(f'export GIT_COMMITTER_EMAIL={shlex.quote(env["GIT_COMMITTER_EMAIL"])}')
        if "GIT_CONFIG_PARAMETERS" in env:
            statements.append(f'export GIT_CONFIG_PARAMETERS={shlex.quote(env["GIT_CONFIG_PARAMETERS"])}')
        sys.stdout.write("\n".join(statements) + ("\n" if statements else ""))
        return 0
    json.dump(identity, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if identity["ready"] else 1
