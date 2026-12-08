"""`just agent-eval-login <harness>`: create the eval login of a native harness.

The login is tested with one short question before it is saved, outside the repository.
"""

from __future__ import annotations

import argparse
import os
import sys

from tests.evals.harnesses import LOGIN_HARNESSES
from tests.evals.harnesses.native import failed_turn
from tests.shared.transcript import StepFailed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create the eval login of a native harness.")
    parser.add_argument("harness", choices=sorted(LOGIN_HARNESSES))
    parser.add_argument(
        "--api-key", action="store_true", help="use a provider API key instead of a subscription"
    )
    parser.add_argument("--model", help="the model the login is tested with")
    args = parser.parse_args(argv)
    try:
        harness = LOGIN_HARNESSES[args.harness](environ=dict(os.environ))
        model = args.model or harness.test_model
        if model is None:
            raise StepFailed(f"Name the model to test the login with: --model for {args.harness}.")
        harness.check_model(model)
        missing = [
            item
            for item in harness.prerequisites_missing(dict(os.environ))
            if not item.startswith("no eval login")
        ]
        if missing:
            raise StepFailed("\n".join(missing))
        candidate = harness.create_login(api_key=args.api_key)
        print(f"Testing the login with {model}...")
        run, login = harness.ask(
            model=model,
            prompt="Reply with the word OK.",
            effort=harness.test_effort,
            login=candidate,
        )
        problem = failed_turn(run)
        if problem is not None:
            raise StepFailed(f"The login does not work, so nothing was saved: {problem.message}")
        harness.logins.save(harness.name, login)
    except StepFailed as failure:
        print(failure, file=sys.stderr)
        return 2
    print(f"Saved the {harness.name} eval login in {harness.logins.directory}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
