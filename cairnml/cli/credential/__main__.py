"""cairnml credential: the credentials you can use for repositories: your own GitHub Apps and tokens, and the company's. A credential
belongs to you and is never shared with a project; you assign it to a repository with cairnml repository assign.

    cairnml credential list
    cairnml credential add-token --host H [--path P] --username U     (admin; the token is read from standard input)
"""

import getpass
import sys
from argparse import ArgumentParser, Namespace

from ...datasets import DatasetError
from ...datasets.credentials import add_company_token, list_credentials


def _scope(row: dict) -> str:
    return "company" if row.get("scope") == "company" else "yours"


def list_main() -> int:
    """Lists the credentials. The arguments were parsed by main, which chose this subcommand."""
    try:
        rows = list_credentials()
    except DatasetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print("No credentials are available to you. Add one in the web app under Settings > Access.")
        return 0
    headers = ("ID", "TYPE", "NAME", "SCOPE", "OWNER", "VALID FOR", "STATE")
    table = [
        (
            r.get("id", ""),
            r.get("type", ""),
            r.get("name", ""),
            _scope(r),
            r.get("owner", ""),
            r.get("valid_for", ""),
            r.get("state", ""),
        )
        for r in rows
    ]
    widths = [max(len(str(line[i])) for line in [headers, *table]) for i in range(len(headers))]
    for line in [headers, *table]:
        print("  ".join(str(value).ljust(width) for value, width in zip(line, widths)).rstrip())
    return 0


def _read_secret() -> str:
    """The token, from standard input: a prompt without echo on a terminal, the piped text otherwise. Never an argument,
    so it does not show in the process list or the shell history."""
    if sys.stdin.isatty():
        return getpass.getpass("Token (not shown): ").strip()
    return sys.stdin.read().strip()


def add_token_main(args: Namespace) -> int:
    """Creates a company Git token credential (the admin only). The secret is read from standard input and is never printed."""
    secret = _read_secret()
    if not secret:
        print("error: no token was given on standard input", file=sys.stderr)
        return 1
    try:
        add_company_token(args.host, args.username, secret, path=args.path)
    except DatasetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    where = f"{args.host}/{args.path.strip('/')}" if args.path else args.host
    print(
        f"Stored the Git token for {where} (user {args.username}) as a company credential. Every user may now assign it:"
        " cairnml credential list shows its id, cairnml repository assign <repository> <id> assigns it."
    )
    return 0


def main() -> int:
    parser = ArgumentParser(prog="cairnml credential", description="the credentials you can use for repositories")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "list",
        help="list the credentials you can use, with their ids",
        description="list the credentials you can use, with the id that cairnml repository assign takes",
    )
    add = sub.add_parser(
        "add-token",
        help="create a company Git token credential (admin)",
        description="create a company Git token credential for a host that has no GitHub App: the admin only. The token is "
        "read from standard input (never given as an argument), stored encrypted and never shown again. Host and path only "
        "label what it is for: it is used on a repository only when a user assigns it to that repository.",
    )
    add.add_argument("--host", required=True, help="the host the token is for, for example git.example.org")
    add.add_argument("--path", help="a path prefix on the host, as a label (for example an organisation)")
    add.add_argument("--username", required=True, help="the user name sent with the token (x-access-token for GitHub)")
    args = parser.parse_args()
    if args.command == "list":
        return list_main()
    if args.command == "add-token":
        return add_token_main(args)
    return 2
