import { readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

// Codex-derived guidance is bundled locally: no network access or skill invocation.
const PROFILE = readFileSync(new URL("./gpt-system-prompt.md", import.meta.url), "utf8").trim();
const MARKER = "<!-- pi-gpt-codex-operating-profile -->";

function isGpt(model) {
    const id = model?.id ?? "";
    const name = model?.name ?? "";
    return /(?:^|[/:])(?:gpt(?=[-\d])|chatgpt(?=[-\d])|codex(?:[-\d]|$))/i.test(id)
        || /^(?:gpt(?=[\s-]|\d)|chatgpt(?=[\s-]|$)|codex(?:[\s-]|$))/i.test(name);
}

export default function (pi) {
    pi.registerCommand("gpt-compaction", {
        description: "Enable auto-compaction with a 160k GPT context threshold",
        handler: async (_args, ctx) => {
            const agentDir = process.env.PI_CODING_AGENT_DIR || join(homedir(), ".pi", "agent");
            const path = join(agentDir, "settings.json");
            let settings;
            try {
                settings = JSON.parse(readFileSync(path, "utf8"));
            } catch (error) {
                if (error.code !== "ENOENT") throw error;
                settings = {};
            }
            const compaction = settings.compaction ??= {};
            compaction.enabled = true;
            const overrides = compaction.modelOverrides ??= {};
            for (const model of ctx.modelRegistry.getAll()) {
                if (!isGpt(model) || !Number.isSafeInteger(model.contextWindow)
                    || model.contextWindow <= 0) continue;
                const key = `${model.provider}/${model.id}`;
                overrides[key] = {
                    ...overrides[key],
                    // Small models retain at least Pi's default safety reserve.
                    reserveTokens: Math.max(16384, model.contextWindow - 160000),
                };
            }
            // Follow existing dotfiles symlinks rather than replacing them.
            writeFileSync(path, `${JSON.stringify(settings, null, 2)}\n`, { mode: 0o600 });
            if (ctx.hasUI) ctx.ui.notify("GPT auto-compaction configured at 160k. Run /reload.", "info");
        },
    });

    const update = (ctx, model = ctx.model) => {
        if (!ctx.hasUI) return;
        ctx.ui.setStatus("gpt-system", isGpt(model) ? "GPT-SYSTEM: Codex profile" : undefined);
    };

    pi.on("session_start", (_event, ctx) => update(ctx));
    pi.on("session_switch", (_event, ctx) => update(ctx));
    pi.on("model_select", (event, ctx) => update(ctx, event.model));
    pi.on("before_agent_start", (event, ctx) => {
        update(ctx);
        if (!isGpt(ctx.model) || event.systemPrompt.includes(MARKER)) return;
        return { systemPrompt: `${event.systemPrompt}\n\n${MARKER}\n${PROFILE}` };
    });
}
