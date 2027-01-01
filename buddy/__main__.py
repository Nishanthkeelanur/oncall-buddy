"""Commands for the buddy. Run them with: uv run python -m buddy <command>"""
import argparse
import sys

from buddy import evals, safety, trace
from buddy.providers import SwitchboardError
from buddy.redact import redact
from buddy.switchboard import ask


def main() -> int:
    parser = argparse.ArgumentParser(prog="buddy")
    commands = parser.add_subparsers(dest="command", required=True)
    ask_command = commands.add_parser("ask", help="ask a question through the switchboard")
    ask_command.add_argument("question")
    ask_command.add_argument("--role", default="triage", help="whose model to use (default: triage)")
    eval_command = commands.add_parser("eval", help="score the model on problems we know the answers to")
    eval_command.add_argument("--repeats", type=int, default=2, help="times to run each case (default: 2)")
    eval_command.add_argument("--case", help="run one case only, such as B01")
    eval_command.add_argument("--model", help="try another model, such as qwen2.5:14b")
    eval_command.add_argument(
        "--approach", default="single", choices=evals.APPROACHES,
        help='"single" is one prompt that does everything, "team" is triage then the investigator',
    )
    commands.add_parser("compare", help="compare every model we have scored")
    why_command = commands.add_parser("why", help="ask the model why it chose its answer to one case")
    why_command.add_argument("case", help="the case to ask about, such as B01")
    redact_command = commands.add_parser("redact", help="show what would be taken out of some text")
    redact_command.add_argument("text")
    mode_command = commands.add_parser("mode", help="show or change how much the buddy may do")
    mode_command.add_argument("mode", nargs="?", choices=safety.MODES, help='"off" is the kill switch')
    commands.add_parser("usage", help="show today's AI calls and cost, and if Langfuse is running")
    args = parser.parse_args()

    try:
        if args.command == "eval":
            evals.run(args.repeats, args.case, args.model, args.approach)
            return 0
        if args.command == "compare":
            evals.compare()
            return 0
        if args.command == "redact":
            print(redact(args.text))
            return 0
        if args.command == "why":
            evals.why(args.case)
            return 0
        if args.command == "mode":
            if args.mode:
                safety.set_mode(args.mode)
            print(f"Mode: {safety.read_settings()['mode']}")
            return 0
        if args.command == "usage":
            settings, used = safety.read_settings(), safety.usage_today()
            print(f"Mode: {settings['mode']}")
            print(f"Today: {used['calls']} AI calls for {used['incidents']} incidents")
            print(f"Cost: ${used['cost']:.4f} of ${settings['limits']['cost_per_day']:.2f}")
            print(f"Langfuse: {trace.status()}")
            return 0
        reply = ask(args.role, args.question, incident=safety.new_incident("question"))
    except SwitchboardError as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 1
    print(reply.answer)
    print(f"\n[{reply.role} | {reply.model} | {reply.seconds:.1f}s | {reply.tokens_in} tokens in, {reply.tokens_out} out]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
