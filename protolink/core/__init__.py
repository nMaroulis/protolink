"""Core module for Protolink framework."""

from protolink.core.actions import RunAction
from protolink.core.budget import (
    BudgetDecision,
    BudgetDecisionEffect,
    BudgetEnforcer,
    BudgetExceededError,
    BudgetPolicy,
    BudgetUsage,
)
from protolink.core.cancellation import (
    CancellationToken,
    TaskAlreadyRunningError,
    TaskCancellationError,
    TaskCancellationRequest,
    TaskNotCancelableError,
    TaskNotFoundError,
)
from protolink.core.events import EventSink, InMemoryEventSink, RunEvent
from protolink.core.evidence import ToolEvidence, collect_tool_evidence
from protolink.core.handoff import RunHandoff
from protolink.core.policy import (
    ActionAuthorization,
    ActionAuthorizer,
    ActionDeniedError,
    ActionPolicyError,
    ApprovalDecision,
    ApprovalHandler,
    ApprovalRequest,
    ApprovalRequiredError,
    CapabilityPolicy,
    Policy,
    PolicyDecision,
    PolicyEffect,
)
from protolink.core.redaction import DEFAULT_REDACTION_POLICY, RedactionPolicy
from protolink.core.report import (
    RunRecorder,
    RunReplay,
    RunReport,
    assert_budget_under,
    assert_no_denied_actions,
    assert_run_events,
)
from protolink.core.report_diff import (
    ALL_RUN_REPORT_SECTIONS,
    RunReportDiff,
    RunReportDiffConfig,
    RunReportDifference,
    RunReportDifferenceKind,
    RunReportSection,
    RunReportSource,
    RunReportTolerance,
    assert_run_matches,
    diff_run_reports,
    normalize_run_report,
)
from protolink.core.request_context import current_request_context, request_context
from protolink.core.run_context import RunBudget, RunContext
from protolink.core.shared_memory import MemoryConflict, MemoryEntry, SharedMemory
from protolink.core.swarm_budget import SwarmBudget, SwarmBudgetTracker, SwarmUsage, current_swarm_budget
from protolink.core.task import TaskExecutionError
from protolink.core.task_board import BoardTask, BoardTaskStatus, TaskBoard

__all__ = [
    "ALL_RUN_REPORT_SECTIONS",
    "DEFAULT_REDACTION_POLICY",
    "ActionAuthorization",
    "ActionAuthorizer",
    "ActionDeniedError",
    "ActionPolicyError",
    "ApprovalDecision",
    "ApprovalHandler",
    "ApprovalRequest",
    "ApprovalRequiredError",
    "BoardTask",
    "BoardTaskStatus",
    "BudgetDecision",
    "BudgetDecisionEffect",
    "BudgetEnforcer",
    "BudgetExceededError",
    "BudgetPolicy",
    "BudgetUsage",
    "CancellationToken",
    "CapabilityPolicy",
    "EventSink",
    "InMemoryEventSink",
    "MemoryConflict",
    "MemoryEntry",
    "Policy",
    "PolicyDecision",
    "PolicyEffect",
    "RedactionPolicy",
    "RunAction",
    "RunBudget",
    "RunContext",
    "RunEvent",
    "RunHandoff",
    "RunRecorder",
    "RunReplay",
    "RunReport",
    "RunReportDiff",
    "RunReportDiffConfig",
    "RunReportDifference",
    "RunReportDifferenceKind",
    "RunReportSection",
    "RunReportSource",
    "RunReportTolerance",
    "SharedMemory",
    "SwarmBudget",
    "SwarmBudgetTracker",
    "SwarmUsage",
    "TaskAlreadyRunningError",
    "TaskBoard",
    "TaskCancellationError",
    "TaskCancellationRequest",
    "TaskExecutionError",
    "TaskNotCancelableError",
    "TaskNotFoundError",
    "ToolEvidence",
    "assert_budget_under",
    "assert_no_denied_actions",
    "assert_run_events",
    "assert_run_matches",
    "collect_tool_evidence",
    "current_request_context",
    "current_swarm_budget",
    "diff_run_reports",
    "normalize_run_report",
    "request_context",
]
