# Tool-Use Debug

When a model/tool call fails:
1. Capture request_id/job id, model, prompt, allowed tools, and final status.
2. Check events: tool_started/tool_result/model_step/error.
3. Confirm the tool schema was actually exposed to the model.
4. Distinguish: model did not call tool, called wrong args, tool failed, or verifier failed.
5. Never resubmit side-effecting actions on ambiguous POST; reconcile by job id.
6. Fix the smallest cause, rerun one case, record evidence.
