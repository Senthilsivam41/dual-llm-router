"""Subprocess worker for kill/resume execution recovery tests."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import src.orchestrator as orchestrator_module
from src.agents.executor import apply_patch
from src.config import config
from src.orchestrator import DualLLMRouterOrchestrator
from src.schemas.task_spec import TaskSpec


def _count_file(path: Path) -> int:
    if not path.exists():
        return 0
    return int(path.read_text(encoding="utf-8"))


def _increment(path: Path) -> None:
    path.write_text(str(_count_file(path) + 1), encoding="utf-8")


def _task_spec() -> TaskSpec:
    return TaskSpec(
        goal="Write a recoverable result file",
        target_files=["result.py"],
        acceptance_criteria=["The requested behavior is verified"],
        step_by_step_plan=["Write result.py", "Verify"],
    )


def _completion_response() -> SimpleNamespace:
    payload = {
        "actions": [
            {
                "type": "apply_patch",
                "file_path": "result.py",
                "content": "VALUE = 1\n",
            }
        ]
    }
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(payload)),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(prompt_tokens=4, completion_tokens=4),
    )
    response._hidden_params = {}
    return response


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace")
    parser.add_argument("--kill-after", default="")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    workspace = Path(args.workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    config.openrouter_api_key = "test-key"

    def verify(root: Path) -> dict:
        target = root / "result.py"
        passed = target.exists() and target.read_text(encoding="utf-8") == "VALUE = 1\n"
        return {"criteria_passed": passed}

    orchestrator = DualLLMRouterOrchestrator(
        workspace_root=str(workspace),
        executor_model="openrouter/test-model",
        attempt_verifier=verify,
    )

    original_save = orchestrator_module.save_checkpoint

    def saving(root, record):
        path = original_save(root, record)
        if args.kill_after and record.get("boundary") == args.kill_after:
            os.kill(os.getpid(), signal.SIGKILL)
        return path

    def plan(**_kwargs):
        _increment(workspace / "planner_calls.txt")
        return _task_spec(), {}

    def counting_patch(*patch_args, **patch_kwargs):
        _increment(workspace / "tool_applies.txt")
        return apply_patch(*patch_args, **patch_kwargs)

    with (
        patch.object(orchestrator.planner, "plan", side_effect=plan),
        patch("src.orchestrator.save_checkpoint", side_effect=saving),
        patch("src.agents.executor.completion", return_value=_completion_response()),
        patch("src.agents.executor.apply_patch", side_effect=counting_patch),
    ):
        result = orchestrator.resume() if args.resume else orchestrator.run("Write result.py")

    print(json.dumps({"status": result.get("status")}))
    return 0 if result.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
