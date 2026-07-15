"""Audited execution engine for strict asset-copilot actions."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, Iterable, List
import uuid

from domain.asset_copilot_tools import AssetCopilotTools, ToolExecutionError
from domain.tool_registry import (
    CALL_TOOL,
    PRESENT_RESULT,
    REJECT_ACTION,
    REQUEST_CLARIFICATION,
    TOOL_REGISTRY,
    normalize_action,
    validate_action,
)


class ActionEngine:
    def __init__(self, storage_manager, *, data_mode: str = "live", model: str = "deepseek-v4-pro"):
        self.storage = storage_manager
        self.data_mode = data_mode
        self.model = model
        self.tools = AssetCopilotTools(storage_manager)

    def execute(
        self,
        candidates: Iterable[Dict[str, Any]],
        *,
        user_text: str = "",
        flow: str = "",
        flow_risk: str | None = None,
        request_id: str | None = None,
        current_date: date | None = None,
        extra_context: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        request_id = request_id or f"req_{uuid.uuid4()}"
        today = current_date or date.today()
        emitted: List[Dict[str, Any]] = []
        results: Dict[str, Dict[str, Any]] = {}
        last_result_ref = ""
        context = dict(extra_context or {})
        context.update({
            "current_date": today.isoformat(),
            "request_id": request_id,
            "result_loader": self.storage.load_agent_result,
        })

        for candidate in list(candidates or []):
            original = normalize_action(candidate)
            action = validate_action(original, flow_risk=flow_risk, current_date=today)
            action["action_id"] = action.get("action_id") or f"act_{uuid.uuid4()}"
            action["arguments"] = self._resolve_result_placeholders(action.get("arguments") or {}, last_result_ref)
            transformed = action["tool_name"] != original["tool_name"] or action["action_type"] != original["action_type"]

            if action["action_type"] in {REQUEST_CLARIFICATION, REJECT_ACTION}:
                status = "NEEDS_CLARIFICATION" if action["action_type"] == REQUEST_CLARIFICATION else "REJECTED"
                public = self._record_action(
                    action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="FAILED" if transformed else "PASSED",
                    policy_validation="FAILED" if action["action_type"] == REJECT_ACTION else "PASSED",
                    execution_status=status, result_ref="", persisted_business_data=False,
                    origin_candidate=original if transformed else None,
                )
                emitted.append(public)
                continue

            if action["action_type"] == PRESENT_RESULT:
                result_ref = str(action["arguments"].get("result_ref") or "")
                execution_status = "COMPLETED" if self.storage.load_agent_result(result_ref) else "FAILED"
                emitted.append(self._record_action(
                    action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status=execution_status, result_ref=result_ref, persisted_business_data=False,
                ))
                continue

            tool_name = action["tool_name"]
            spec = TOOL_REGISTRY[tool_name]
            try:
                result = self.tools.execute(tool_name, action["arguments"], context)
                result_ref = f"result_{uuid.uuid4()}"
                result_row = {
                    "result_ref": result_ref,
                    "request_id": request_id,
                    "action_id": action["action_id"],
                    "tool_name": tool_name,
                    "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "result": result,
                }
                self.storage.save_agent_result(result_row)
                results[result_ref] = result
                last_result_ref = result_ref
                persisted = bool(result.get("persisted_business_data", False)) if isinstance(result, dict) else False
                emitted.append(self._record_action(
                    action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="COMPLETED", result_ref=result_ref,
                    persisted_business_data=persisted,
                ))
                present = {
                    "action_id": f"act_{uuid.uuid4()}",
                    "action_type": PRESENT_RESULT,
                    "tool_name": "system.present_tool_result",
                    "arguments": {"result_ref": result_ref},
                    "reason_code": "TOOL_RESULT_READY",
                }
                emitted.append(self._record_action(
                    present, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="COMPLETED", result_ref=result_ref, persisted_business_data=False,
                ))
            except ToolExecutionError as error:
                emitted.append(self._record_action(
                    action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="FAILED", result_ref="", persisted_business_data=False,
                    error_code=error.code, error_detail=error.message,
                ))
                error_action = {
                    "action_id": f"act_{uuid.uuid4()}", "action_type": PRESENT_RESULT,
                    "tool_name": "system.present_tool_error",
                    "arguments": {"error_code": error.code, "tool_name": tool_name, "detail": error.message},
                    "reason_code": error.code,
                }
                emitted.append(self._record_action(
                    error_action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="COMPLETED", result_ref="", persisted_business_data=False,
                ))
            except Exception as error:  # Defensive boundary: never ask the model to invent a fallback result.
                emitted.append(self._record_action(
                    action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="FAILED", result_ref="", persisted_business_data=False,
                    error_code="TOOL_EXECUTION_FAILED", error_detail=str(error),
                ))
                error_action = {
                    "action_id": f"act_{uuid.uuid4()}", "action_type": PRESENT_RESULT,
                    "tool_name": "system.present_tool_error",
                    "arguments": {"error_code": "TOOL_EXECUTION_FAILED", "tool_name": tool_name, "detail": str(error)},
                    "reason_code": "TOOL_EXECUTION_FAILED",
                }
                emitted.append(self._record_action(
                    error_action, request_id=request_id, user_text=user_text, flow=flow,
                    schema_validation="PASSED", policy_validation="PASSED",
                    execution_status="COMPLETED", result_ref="", persisted_business_data=False,
                ))

        if not emitted:
            empty = {
                "action_id": f"act_{uuid.uuid4()}", "action_type": REQUEST_CLARIFICATION,
                "tool_name": "system.request_clarification",
                "arguments": {"required_slots": ["user_request"], "question_code": "NO_ACTION_GENERATED"},
                "reason_code": "NO_ACTION_GENERATED",
            }
            emitted.append(self._record_action(
                empty, request_id=request_id, user_text=user_text, flow=flow,
                schema_validation="FAILED", policy_validation="PASSED",
                execution_status="NEEDS_CLARIFICATION", result_ref="", persisted_business_data=False,
            ))
        return {
            "request_id": request_id,
            "status": self._overall_status(emitted),
            "actions": emitted,
            "results": results,
        }

    @staticmethod
    def _resolve_result_placeholders(arguments: Dict[str, Any], last_result_ref: str) -> Dict[str, Any]:
        resolved: Dict[str, Any] = {}
        for key, value in arguments.items():
            if isinstance(value, str) and value in {"$last_result_ref", "$previous_result_ref"}:
                resolved[key] = last_result_ref
            else:
                resolved[key] = value
        return resolved

    @staticmethod
    def _overall_status(actions: List[Dict[str, Any]]) -> str:
        states = {str(item.get("execution_status") or "") for item in actions}
        if "FAILED" in states:
            return "FAILED"
        if "REJECTED" in states:
            return "REJECTED"
        if "NEEDS_CLARIFICATION" in states:
            return "NEEDS_CLARIFICATION"
        return "COMPLETED"

    def _record_action(
        self,
        action: Dict[str, Any],
        *,
        request_id: str,
        user_text: str,
        flow: str,
        schema_validation: str,
        policy_validation: str,
        execution_status: str,
        result_ref: str,
        persisted_business_data: bool,
        origin_candidate: Dict[str, Any] | None = None,
        error_code: str = "",
        error_detail: str = "",
    ) -> Dict[str, Any]:
        row = {
            "action_id": action["action_id"],
            "request_id": request_id,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "user_text": user_text,
            "model": self.model,
            "flow": flow,
            "action_type": action["action_type"],
            "tool_name": action["tool_name"],
            "arguments": action.get("arguments") or {},
            "reason_code": action.get("reason_code") or "",
            "schema_validation": schema_validation,
            "policy_validation": policy_validation,
            "execution_status": execution_status,
            "result_ref": result_ref,
            "data_mode": self.data_mode,
            "persisted_business_data": bool(persisted_business_data),
        }
        if origin_candidate:
            row["origin_candidate"] = origin_candidate
        if error_code:
            row["error_code"] = error_code
            row["error_detail"] = error_detail
        self.storage.save_agent_action(row)
        return row
