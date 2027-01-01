"""Commands for the buddy. Run them with: uv run python -m buddy <command>"""
import argparse
import sys

from buddy.providers import SwitchboardError
from buddy.switchboard import ask


def main() -> int:
    parser = argparse.ArgumentParser(prog="buddy")
    commands = parser.add_subparsers(dest="command", required=True)
    ask_command = commands.add_parser("ask", help="ask a question through the switchboard")
    ask_command.add_argument("question")
    ask_command.add_argument("--role", default="triage", help="whose model to use (default: triage)")
    args = parser.parse_args()

    try:
        reply = ask(args.role, args.question)
    except SwitchboardError as error:
        print(f"No answer: {error}", file=sys.stderr)
        return 1
    print(reply.answer)
    print(f"\n[{reply.role} | {reply.model} | {reply.seconds:.1f}s | {reply.tokens_in} tokens in, {reply.tokens_out} out]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
