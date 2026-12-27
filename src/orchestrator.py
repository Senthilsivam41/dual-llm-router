from pathlib import Path
from time import perf_counter
from typing import Any, Callable, Dict, Optional

from .agents import PlannerAgent, ExecutorAgent
from .agents.planner import build_planner_user_message
from .execution.checkpoint import (
    clear_checkpoint,
    load_checkpoint,
    save_checkpoint,
    workspace_hash,
)
from .schemas.task_spec import TaskSpec
from .utils.metrics import MetricsLogger
from .verification.cross_check import (
    planner_accuracy,
    planner_disagreements,
    validate_report_checks,
)
from .verification.feedback import build_executor_feedback
from .workspace_seed import write_seed_files

_PLANNER_ATTEMPTS = 2


class DualLLMRouterOrchestrator:
    def __init__(
        self,
        planner_model: Optional[str] = None,
        executor_model: Optional[str] = None,
        workspace_root: str = ".",
        planner_system_prompt: Optional[str] = None,
        *,
        executor_system_prompt: Optional[str] = None,
        attempt_verifier: Callable[[Path], Dict[str, Any]] | None = None,
        task_context: str = "",
    ):
        planner_kwargs: Dict[str, Any] = {}
        if planner_model:
            planner_kwargs["model_name"] = planner_model
        if planner_system_prompt:
            planner_kwargs["system_prompt"] = planner_system_prompt
        self.planner = PlannerAgent(**planner_kwargs)
        self.executor = ExecutorAgent(
            workspace_root=workspace_root,
            **({"model_name": executor_model} if executor_model else {}),
            system_prompt=executor_system_prompt,
            attempt_verifier=attempt_verifier,
            task_context=task_context,
        )
        self.metrics_logger = MetricsLogger()

    def run(
        self,
        user_prompt: str,
        execute_tools: bool = True,
        max_iterations: int = 1,
        issue_text: Optional[str] = None,
        seed_files: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Runs Planner node -> Executor node pipeline sequentially."""
        if max_iterations < 1:
            raise ValueError("max_iterations must be at least 1")
        metrics_logger = MetricsLogger()
        self.metrics_logger = metrics_logger
        workspace = Path(self.executor.workspace_root)
        workspace.mkdir(parents=True, exist_ok=True)
        if seed_files:
            write_seed_files(workspace, seed_files)

        clear_checkpoint(self.executor.workspace_root)
        planned = self.plan_task(user_prompt, issue_text=issue_text, metrics_logger=metrics_logger)
        if planned.get("status") == "planning_failed":
            save_checkpoint(
                self.executor.workspace_root,
                {
                    "boundary": "planning_failed",
                    "status": "planning_failed",
                    "user_prompt": user_prompt,
                    "task_spec": None,
                    "error": planned.get("error"),
                },
            )
            return planned
        self._checkpoint_plan(
            user_prompt=user_prompt,
            issue_text=issue_text,
            execute_tools=execute_tools,
            max_iterations=max_iterations,
            planned=planned,
        )
        result = self.execute_plan(
            planned["task_spec_model"],
            execute_tools=execute_tools,
            max_iterations=max_iterations,
            metrics_logger=metrics_logger,
        )
        return {**result, **{k: v for k, v in planned.items() if k.startswith("planner_")}}

    def resume(self) -> Dict[str, Any]:
        """Continue a run from the last durable execution checkpoint."""
        record = load_checkpoint(self.executor.workspace_root)
        if record.get("boundary") == "planning_failed" or not record.get("task_spec"):
            raise ValueError("No resumable execution checkpoint")
        metrics_logger = MetricsLogger()
        self.metrics_logger = metrics_logger
        current_hash = workspace_hash(self.executor.workspace_root)
        if (
            record.get("boundary") == "verification_finished"
            and record.get("status") == "completed"
            and record.get("workspace_hash") == current_hash
        ):
            executor_result = dict(record.get("executor_result") or {})
            executor_result.setdefault("attempts", record.get("attempts") or [])
            return {
                "status": "completed",
                "task_spec": record["task_spec"],
                "executor_result": executor_result,
                "iterations": record.get("iterations") or 1,
                "metrics": record.get("metrics") or metrics_logger.summary(),
                "planner_attempts": record.get("planner_attempts"),
                "planner_accuracy": record.get("planner_accuracy"),
                "planner_disagreements": record.get("planner_disagreements") or [],
            }
        task_spec = TaskSpec.model_validate(record["task_spec"])
        max_iterations = int(record.get("max_iterations") or 1)
        completed_iterations = int(record.get("iterations") or 0)
        prior_attempt = None
        start_iteration = 1
        if (
            record.get("boundary") == "verification_finished"
            and record.get("status") == "completed"
        ):
            start_iteration = 1
        elif record.get("boundary") == "executor_attempt_finished":
            start_iteration = max(completed_iterations, 1)
            if record.get("workspace_hash") == current_hash:
                prior_attempt = {
                    "execution_plan": record.get("execution_plan") or {},
                    "tool_results": record.get("tool_results") or [],
                }
        elif record.get("boundary") == "verification_finished":
            start_iteration = completed_iterations + 1
        if start_iteration > max_iterations:
            executor_result = dict(record.get("executor_result") or {})
            executor_result.setdefault("attempts", record.get("attempts") or [])
            return {
                "status": "failed",
                "task_spec": record["task_spec"],
                "executor_result": executor_result,
                "iterations": completed_iterations,
                "metrics": metrics_logger.summary(),
                "planner_attempts": record.get("planner_attempts"),
                "planner_accuracy": record.get("planner_accuracy"),
                "planner_disagreements": record.get("planner_disagreements") or [],
            }
        result = self.execute_plan(
            task_spec,
            execute_tools=bool(record.get("execute_tools", True)),
            max_iterations=max_iterations,
            metrics_logger=metrics_logger,
            initial_feedback=record.get("feedback"),
            resume_attempt=True,
            start_iteration=start_iteration,
            prior_attempt=prior_attempt,
        )
        planner_fields = {
            key: record[key]
            for key in ("planner_attempts", "planner_accuracy", "planner_disagreements")
            if key in record
        }
        return {**result, **planner_fields}

    def execute_plan(
        self,
        task_spec: TaskSpec,
        *,
        execute_tools: bool = True,
        max_iterations: int = 1,
        metrics_logger: MetricsLogger | None = None,
        initial_feedback: str | None = None,
        feedback_builder: Callable[[str, Dict[str, Any]], str] = build_executor_feedback,
        resume_attempt: bool = False,
        start_iteration: int = 1,
        prior_attempt: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """Execute an accepted plan, optionally continuing a previous attempt."""
        if max_iterations < 1:
            raise ValueError("max_iterations must be at least 1")
        if start_iteration < 1:
            raise ValueError("start_iteration must be at least 1")
        metrics_logger = metrics_logger or MetricsLogger()
        workspace = self.executor.workspace_root
        executor_result: Dict[str, Any] = {}
        feedback = initial_feedback
        attempts = []
        iterations = 0
        if not resume_attempt:
            prior_attempt = None
        for iterations in range(start_iteration, max_iterations + 1):
            self._current_iteration = iterations
            start = perf_counter()
            try:
                executor_result = self.executor.execute(
                    task_spec=task_spec,
                    metrics_logger=metrics_logger,
                    execute_tools=execute_tools,
                    feedback=feedback,
                    on_progress=self._checkpoint_progress,
                    prior_attempt=prior_attempt,
                )
                prior_attempt = None
            except Exception as exc:
                failure = {
                    "status": "execution_failed",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "task_spec": task_spec.model_dump(),
                    "executor_result": None,
                    "iterations": iterations,
                    "metrics": metrics_logger.summary(),
                }
                if self.executor.attempt_verifier is not None:
                    failure["attempts"] = attempts + [{
                        "attempt": iterations,
                        "error_type": type(exc).__name__,
                        "wall_seconds": perf_counter() - start,
                    }]
                return failure
            report = executor_result.get("verification_report") or {}
            attempts.append(
                {
                    "attempt": iterations,
                    "success": bool(executor_result.get("success")),
                    "cost_usd": executor_result.get("cost_usd"),
                    "unmatched": report.get("unmatched") or [],
                    "pytest_output": str((report.get("pytest") or {}).get("output") or "")[:2000],
                }
            )
            if self.executor.attempt_verifier is not None:
                attempts[-1].update(
                    wall_seconds=perf_counter() - start,
                    verification=report,
                    feedback=feedback,
                )
            succeeded = bool(executor_result.get("success", False))
            next_feedback = feedback
            if not succeeded and iterations < max_iterations:
                next_feedback = feedback_builder(str(workspace), report)
            executor_result["attempts"] = attempts
            self._merge_checkpoint(
                {
                    "boundary": "verification_finished",
                    "status": "completed" if succeeded else (
                        "failed" if iterations >= max_iterations else "running"
                    ),
                    "iterations": iterations,
                    "attempts": attempts,
                    "feedback": next_feedback,
                    "execution_plan": executor_result.get("execution_plan"),
                    "tool_results": executor_result.get("tool_results") or [],
                    "executor_result": executor_result,
                    "workspace_hash": workspace_hash(workspace),
                    "execute_tools": execute_tools,
                    "max_iterations": max_iterations,
                    "task_spec": task_spec.model_dump(),
                    "metrics": metrics_logger.summary(),
                }
            )
            if succeeded:
                break
            feedback = next_feedback

        executor_result["attempts"] = attempts
        status = "completed" if executor_result.get("success", False) else "failed"
        return {
            "status": status,
            "task_spec": task_spec.model_dump(),
            "executor_result": executor_result,
            "iterations": iterations,
            "metrics": metrics_logger.summary(),
        }

    def plan_task(
        self,
        user_prompt: str,
        *,
        issue_text: Optional[str] = None,
        metrics_logger: MetricsLogger | None = None,
        validate_plan: Callable[[TaskSpec], str | None] | None = None,
    ) -> Dict[str, Any]:
        metrics_logger = metrics_logger or MetricsLogger()
        last_error: Optional[str] = None
        task_spec: Optional[TaskSpec] = None
        for attempt in range(1, _PLANNER_ATTEMPTS + 1):
            message = build_planner_user_message(
                user_prompt,
                self.executor.workspace_root,
                issue_text=issue_text,
                rejection=last_error,
            )
            try:
                task_spec, _meta = self.planner.plan(
                    user_prompt=message,
                    metrics_logger=metrics_logger,
                )
            except ValueError as exc:
                last_error = str(exc)
                if attempt == _PLANNER_ATTEMPTS:
                    return self._planning_failed(last_error, metrics_logger, attempt)
                continue
            except Exception as exc:
                return {
                    **self._planning_failed(str(exc), metrics_logger, attempt),
                    "error_type": type(exc).__name__,
                }

            check_error = validate_report_checks(task_spec, issue_text) if issue_text is not None else None
            if not check_error and validate_plan is not None:
                check_error = validate_plan(task_spec)
            if check_error:
                last_error = check_error
                if attempt == _PLANNER_ATTEMPTS:
                    return self._planning_failed(check_error, metrics_logger, attempt)
                continue
            accuracy = planner_accuracy(task_spec.checks)
            return {
                "task_spec_model": task_spec,
                "planner_attempts": attempt,
                "planner_accuracy": accuracy,
                "planner_disagreements": planner_disagreements(task_spec.checks),
            }

        return self._planning_failed(
            last_error or "planning failed",
            metrics_logger,
            _PLANNER_ATTEMPTS,
        )

    def _checkpoint_progress(self, boundary: str, payload: Dict[str, Any]) -> None:
        self._merge_checkpoint(
            {
                "boundary": boundary,
                "status": "running",
                "iterations": getattr(self, "_current_iteration", 0),
                "execution_plan": payload.get("execution_plan"),
                "tool_results": payload.get("tool_results") or [],
                "workspace_hash": workspace_hash(self.executor.workspace_root),
            }
        )

    def _merge_checkpoint(self, updates: Dict[str, Any]) -> None:
        path_root = self.executor.workspace_root
        try:
            record = load_checkpoint(path_root)
        except FileNotFoundError:
            record = {"schema_version": 1}
        record.update(updates)
        save_checkpoint(path_root, record)

    def _checkpoint_plan(
        self,
        *,
        user_prompt: str,
        issue_text: Optional[str],
        execute_tools: bool,
        max_iterations: int,
        planned: Dict[str, Any],
    ) -> None:
        task_spec: TaskSpec = planned["task_spec_model"]
        save_checkpoint(
            self.executor.workspace_root,
            {
                "boundary": "plan_accepted",
                "status": "running",
                "user_prompt": user_prompt,
                "issue_text": issue_text,
                "execute_tools": execute_tools,
                "max_iterations": max_iterations,
                "task_spec": task_spec.model_dump(),
                "planner_attempts": planned.get("planner_attempts"),
                "planner_accuracy": planned.get("planner_accuracy"),
                "planner_disagreements": planned.get("planner_disagreements") or [],
                "workspace_hash": workspace_hash(self.executor.workspace_root),
                "iterations": 0,
                "attempts": [],
                "feedback": None,
                "execution_plan": None,
                "tool_results": [],
                "executor_result": None,
            },
        )

    def _planning_failed(
        self,
        error: str,
        metrics_logger: MetricsLogger,
        attempts: int,
    ) -> Dict[str, Any]:
        return {
            "status": "planning_failed",
            "error": error,
            "task_spec": None,
            "executor_result": None,
            "iterations": 0,
            "planner_attempts": attempts,
            "planner_accuracy": None,
            "planner_disagreements": [],
            "metrics": metrics_logger.summary(),
        }
