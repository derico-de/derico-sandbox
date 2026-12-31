import { execFile } from "node:child_process";
import { promisify } from "node:util";

const run = promisify(execFile);
const checker = "/opt/sandboxsh/comments/inline-comments.py";

async function check(ctx, hook_event_name, tool) {
    const task = run(checker, [], { cwd: ctx.cwd, timeout: 30000, signal: ctx.signal });
    task.child.stdin.on("error", () => {});
    task.child.stdin.end(JSON.stringify({
        hook_event_name,
        cwd: ctx.cwd,
        session_id: `pi:${ctx.sessionManager.getSessionId()}`,
        tool_name: tool?.toolName,
        tool_use_id: tool?.toolCallId,
        tool_input: tool?.input,
    }));
    try {
        await task;
    } catch (error) {
        const reason = error.stderr?.trim() || `sandboxsh: inline comment check failed: ${error.message}`;
        if (tool || error.code === 2) return reason;
        if (ctx.hasUI) ctx.ui.notify(reason, "warning");
        return null;
    }
}

export default function (pi) {
    pi.on("tool_call", async (event, ctx) => {
        if (event.toolName === "bash") {
            await check(ctx, "PreToolUse", event);
            return;
        }
        if (event.toolName !== "write" && event.toolName !== "edit") return;
        const reason = await check(ctx, "PreToolUse", event);
        if (reason) return { block: true, reason };
    });

    pi.on("tool_result", async (event, ctx) => {
        if (event.toolName === "bash") await check(ctx, "PostToolUse", event);
    });

    let pending = false;
    pi.on("before_agent_start", async (_event, ctx) => {
        pending = (await check(ctx, "UserPromptSubmit")) === undefined;
    });
    pi.on("agent_before_settle", async (event, ctx) => {
        if (!pending) return;
        pending = false;
        const reason = await check(ctx, "Stop");
        if (!reason) return;
        return {
            entries: [...event.entries, {
                type: "custom_message",
                customType: "sandboxsh-inline-comments",
                content: reason,
                display: true,
            }],
            continue: true,
        };
    });
}
