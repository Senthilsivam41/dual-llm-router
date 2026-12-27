"""Durable execution checkpoints and kill/resume recovery."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.config import config
from src.execution.checkpoint import save_checkpoint, workspace_hash
from src.orchestrator import DualLLMRouterOrchestrator
from src.schemas.task_spec import TaskSpec


def task_spec() -> TaskSpec:
    return TaskSpec(
        goal="Write a recoverable result file",
        target_files=["result.py"],
        acceptance_criteria=["The requested behavior is verified"],
        step_by_step_plan=["Write result.py", "Verify"],
    )


def checkpoint_path(workspace: Path) -> Path:
    return workspace / ".execution" / "checkpoint.json"


def test_accepted_plan_is_checkpointed_before_execution(tmp_path: Path):
    orchestrator = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    spec = task_spec()
    seen: dict[str, str] = {}

    def execute(**_kwargs):
        payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
        seen["boundary"] = payload["boundary"]
        seen["goal"] = payload["task_spec"]["goal"]
        return {"success": True, "verification_report": {"criteria_passed": True}}

    with (
        patch.object(orchestrator.planner, "plan", return_value=(spec, {})),
        patch.object(orchestrator.executor, "execute", side_effect=execute),
    ):
        result = orchestrator.run("Write result.py")

    assert result["status"] == "completed"
    assert seen["boundary"] == "plan_accepted"
    assert seen["goal"] == "Write a recoverable result file"


def test_resume_after_accepted_plan_does_not_replan(tmp_path: Path):
    spec = task_spec()
    first = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))

    def stop_before_tools(**_kwargs):
        raise RuntimeError("simulated process loss")

    with (
        patch.object(first.planner, "plan", return_value=(spec, {})) as plan,
        patch.object(first.executor, "execute", side_effect=stop_before_tools),
    ):
        failed = first.run("Write result.py")

    assert failed["status"] == "execution_failed"
    assert plan.call_count == 1
    assert checkpoint_path(tmp_path).exists()

    resumed = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with (
        patch.object(resumed.planner, "plan", return_value=(spec, {})) as plan_again,
        patch.object(
            resumed.executor,
            "execute",
            return_value={"success": True, "verification_report": {"criteria_passed": True}},
        ) as execute,
    ):
        result = resumed.resume()

    assert result["status"] == "completed"
    assert result["task_spec"]["goal"] == spec.goal
    assert plan_again.call_count == 0
    assert execute.call_count == 1


def test_completed_run_checkpoints_verification_finished(tmp_path: Path):
    orchestrator = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    spec = task_spec()

    with (
        patch.object(orchestrator.planner, "plan", return_value=(spec, {})),
        patch.object(
            orchestrator.executor,
            "execute",
            return_value={"success": True, "verification_report": {"criteria_passed": True}},
        ),
    ):
        result = orchestrator.run("Write result.py")

    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert result["status"] == "completed"
    assert payload["boundary"] == "verification_finished"
    assert payload["status"] == "completed"
    assert payload["task_spec"]["goal"] == spec.goal


def completion_response(payload: dict) -> SimpleNamespace:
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


def test_executor_attempt_is_checkpointed_before_verification(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "openrouter_api_key", "test-key")
    spec = task_spec()
    seen: dict[str, str] = {}

    def verify(_workspace: Path) -> dict:
        payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
        seen["boundary"] = payload["boundary"]
        seen["result_exists"] = str((tmp_path / "result.py").exists())
        return {"criteria_passed": True}

    orchestrator = DualLLMRouterOrchestrator(
        workspace_root=str(tmp_path),
        executor_model="openrouter/test-model",
        attempt_verifier=verify,
    )
    provider = Mock(
        return_value=completion_response(
            {
                "actions": [
                    {
                        "type": "apply_patch",
                        "file_path": "result.py",
                        "content": "VALUE = 1\n",
                    }
                ]
            }
        )
    )

    with (
        patch.object(orchestrator.planner, "plan", return_value=(spec, {})),
        patch("src.agents.executor.completion", provider),
    ):
        result = orchestrator.run("Write result.py")

    assert result["status"] == "completed"
    assert seen["boundary"] == "executor_attempt_finished"
    assert seen["result_exists"] == "True"
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "verification_finished"


def _write_attempt_checkpoint(workspace: Path, spec: TaskSpec) -> None:
    (workspace / "result.py").write_text("VALUE = 1\n", encoding="utf-8")
    save_checkpoint(
        workspace,
        {
            "boundary": "executor_attempt_finished",
            "status": "running",
            "user_prompt": "Write result.py",
            "issue_text": None,
            "execute_tools": True,
            "max_iterations": 1,
            "task_spec": spec.model_dump(),
            "planner_attempts": 1,
            "planner_accuracy": None,
            "planner_disagreements": [],
            "workspace_hash": workspace_hash(workspace),
            "iterations": 1,
            "attempts": [],
            "feedback": None,
            "execution_plan": {
                "actions": [
                    {
                        "type": "apply_patch",
                        "file_path": "result.py",
                        "content": "VALUE = 1\n",
                    }
                ]
            },
            "tool_results": [
                {
                    "action": {
                        "type": "apply_patch",
                        "file_path": "result.py",
                        "content": "VALUE = 1\n",
                    },
                    "result": {"success": True},
                }
            ],
            "executor_result": None,
        },
    )


def test_resume_after_executor_attempt_does_not_reapply_tools_when_hash_matches(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(config, "openrouter_api_key", "test-key")
    spec = task_spec()
    _write_attempt_checkpoint(tmp_path, spec)
    orchestrator = DualLLMRouterOrchestrator(
        workspace_root=str(tmp_path),
        executor_model="openrouter/test-model",
        attempt_verifier=lambda _workspace: {"criteria_passed": True},
    )
    provider = Mock(side_effect=AssertionError("executor model should not be called"))

    with (
        patch.object(
            orchestrator.planner,
            "plan",
            side_effect=AssertionError("planner should not be called"),
        ),
        patch("src.agents.executor.completion", provider),
        patch("src.agents.executor.apply_patch") as apply_patch,
    ):
        result = orchestrator.resume()

    assert result["status"] == "completed"
    assert apply_patch.call_count == 0
    assert provider.call_count == 0
    assert (tmp_path / "result.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_resume_reapplies_tools_when_workspace_hash_changed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "openrouter_api_key", "test-key")
    spec = task_spec()
    _write_attempt_checkpoint(tmp_path, spec)
    (tmp_path / "result.py").write_text("VALUE = 99\n", encoding="utf-8")
    orchestrator = DualLLMRouterOrchestrator(
        workspace_root=str(tmp_path),
        executor_model="openrouter/test-model",
        attempt_verifier=lambda _workspace: {"criteria_passed": True},
    )
    provider = Mock(
        return_value=completion_response(
            {
                "actions": [
                    {
                        "type": "apply_patch",
                        "file_path": "result.py",
                        "content": "VALUE = 1\n",
                    }
                ]
            }
        )
    )

    with (
        patch.object(
            orchestrator.planner,
            "plan",
            side_effect=AssertionError("planner should not be called"),
        ),
        patch("src.agents.executor.completion", provider),
    ):
        result = orchestrator.resume()

    assert result["status"] == "completed"
    assert provider.call_count == 1
    assert (tmp_path / "result.py").read_text(encoding="utf-8") == "VALUE = 1\n"


WORKER = Path(__file__).with_name("execution_recovery_worker.py")


def _run_worker(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(WORKER), str(workspace), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_kill_after_plan_accepted_can_resume_without_replanning(tmp_path: Path):
    killed = _run_worker(tmp_path, "--kill-after", "plan_accepted")
    assert killed.returncode == -signal.SIGKILL
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "plan_accepted"
    assert not (tmp_path / "result.py").exists()

    resumed = _run_worker(tmp_path, "--resume")
    assert resumed.returncode == 0, resumed.stderr
    assert (tmp_path / "planner_calls.txt").read_text(encoding="utf-8") == "1"
    assert (tmp_path / "result.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    finished = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert finished["boundary"] == "verification_finished"
    assert finished["status"] == "completed"


def test_kill_after_executor_attempt_resumes_without_reapplying_tools(tmp_path: Path):
    killed = _run_worker(tmp_path, "--kill-after", "executor_attempt_finished")
    assert killed.returncode == -signal.SIGKILL
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "executor_attempt_finished"
    assert (tmp_path / "result.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (tmp_path / "tool_applies.txt").read_text(encoding="utf-8") == "1"

    resumed = _run_worker(tmp_path, "--resume")
    assert resumed.returncode == 0, resumed.stderr
    assert (tmp_path / "planner_calls.txt").read_text(encoding="utf-8") == "1"
    assert (tmp_path / "tool_applies.txt").read_text(encoding="utf-8") == "1"
    finished = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert finished["status"] == "completed"


def test_kill_after_verification_finished_resume_is_idempotent(tmp_path: Path):
    killed = _run_worker(tmp_path, "--kill-after", "verification_finished")
    assert killed.returncode == -signal.SIGKILL
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "verification_finished"
    assert payload["status"] == "completed"

    resumed = _run_worker(tmp_path, "--resume")
    assert resumed.returncode == 0, resumed.stderr
    assert (tmp_path / "planner_calls.txt").read_text(encoding="utf-8") == "1"
    assert (tmp_path / "tool_applies.txt").read_text(encoding="utf-8") == "1"


def test_resume_continues_remaining_executor_attempts_without_replanning(tmp_path: Path):
    spec = task_spec()
    first = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    failed = {
        "success": False,
        "execution_plan": {"actions": []},
        "tool_results": [],
        "verification_report": {"criteria_passed": False, "unmatched": ["missing result"]},
    }

    with (
        patch.object(first.planner, "plan", return_value=(spec, {})) as plan,
        patch.object(
            first.executor,
            "execute",
            side_effect=[failed, RuntimeError("simulated process loss")],
        ),
    ):
        crashed = first.run("Write result.py", max_iterations=2)

    assert crashed["status"] == "execution_failed"
    assert plan.call_count == 1
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "verification_finished"
    assert payload["iterations"] == 1

    resumed = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with (
        patch.object(
            resumed.planner,
            "plan",
            side_effect=AssertionError("planner should not be called"),
        ),
        patch.object(
            resumed.executor,
            "execute",
            return_value={"success": True, "verification_report": {"criteria_passed": True}},
        ) as execute,
    ):
        result = resumed.resume()

    assert result["status"] == "completed"
    assert execute.call_count == 1
    assert execute.call_args.kwargs["feedback"] is not None
    assert "missing result" in execute.call_args.kwargs["feedback"]


def test_execute_plan_does_not_reuse_a_leftover_attempt_checkpoint(tmp_path: Path):
    spec = task_spec()
    _write_attempt_checkpoint(tmp_path, spec)
    orchestrator = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    new_spec = TaskSpec(
        goal="A different accepted plan",
        target_files=["other.py"],
        acceptance_criteria=["The requested behavior is verified"],
        step_by_step_plan=["Write other.py"],
    )

    with patch.object(
        orchestrator.executor,
        "execute",
        return_value={"success": True, "verification_report": {"criteria_passed": True}},
    ) as execute:
        result = orchestrator.execute_plan(new_spec)

    assert result["status"] == "completed"
    assert execute.call_count == 1
    assert execute.call_args.kwargs.get("prior_attempt") in (None, {})


def test_planning_failure_does_not_leave_the_previous_run_resumable(tmp_path: Path):
    spec = task_spec()
    first = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with (
        patch.object(first.planner, "plan", return_value=(spec, {})),
        patch.object(
            first.executor,
            "execute",
            return_value={"success": True, "verification_report": {"criteria_passed": True}},
        ),
    ):
        completed = first.run("Write result.py")
    assert completed["status"] == "completed"

    second = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with patch.object(second.planner, "plan", side_effect=ValueError("bad plan")):
        failed = second.run("Write something else")
    assert failed["status"] == "planning_failed"

    resumed = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    try:
        result = resumed.resume()
    except (FileNotFoundError, ValueError):
        return
    assert result["status"] != "completed"
    assert result.get("task_spec", {}).get("goal") != spec.goal


def test_completed_resume_does_not_report_success_after_workspace_change(tmp_path: Path):
    spec = task_spec()
    orchestrator = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    (tmp_path / "result.py").write_text("VALUE = 1\n", encoding="utf-8")
    with (
        patch.object(orchestrator.planner, "plan", return_value=(spec, {})),
        patch.object(
            orchestrator.executor,
            "execute",
            return_value={"success": True, "verification_report": {"criteria_passed": True}},
        ),
    ):
        result = orchestrator.run("Write result.py")
    assert result["status"] == "completed"

    (tmp_path / "result.py").write_text("VALUE = 99\n", encoding="utf-8")
    resumed = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with patch.object(
        resumed.executor,
        "execute",
        return_value={"success": False, "verification_report": {"criteria_passed": False}},
    ):
        resumed_result = resumed.resume()

    assert resumed_result["status"] != "completed"


def test_resume_after_last_in_flight_attempt_does_not_exceed_max_iterations(tmp_path: Path):
    spec = task_spec()
    first = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    failed = {
        "success": False,
        "execution_plan": {"actions": []},
        "tool_results": [],
        "verification_report": {"criteria_passed": False, "unmatched": ["missing result"]},
    }

    calls = {"count": 0}

    def execute(**kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return failed
        progress = kwargs.get("on_progress")
        if progress is not None:
            progress(
                "executor_attempt_finished",
                {"execution_plan": {"actions": []}, "tool_results": []},
            )
        raise RuntimeError("simulated process loss during verification")

    with (
        patch.object(first.planner, "plan", return_value=(spec, {})),
        patch.object(first.executor, "execute", side_effect=execute),
    ):
        crashed = first.run("Write result.py", max_iterations=2)

    assert crashed["status"] == "execution_failed"
    payload = json.loads(checkpoint_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["boundary"] == "executor_attempt_finished"

    resumed = DualLLMRouterOrchestrator(workspace_root=str(tmp_path))
    with (
        patch.object(
            resumed.planner,
            "plan",
            side_effect=AssertionError("planner should not be called"),
        ),
        patch.object(
            resumed.executor,
            "execute",
            return_value={
                "success": False,
                "verification_report": {"criteria_passed": False},
            },
        ) as execute,
    ):
        result = resumed.resume()

    assert result["status"] == "failed"
    assert execute.call_count == 1
