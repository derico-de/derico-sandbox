import { openAsBlob } from "node:fs";
import { stat } from "node:fs/promises";
import { basename, resolve } from "node:path";

const endpoint = "https://api.eu.mistral.ai/v1/audio/transcriptions";
const model = "voxtral-small-transcribe-3-0";
const statusKey = "sandboxsh-voxtral";

export default function (pi) {
    pi.registerCommand("transcribe", {
        description: "Upload a local audio file to Mistral Voxtral and draft its transcript",
        handler: async (args, ctx) => {
            if (!ctx.hasUI) throw new Error("/transcribe needs a Pi editor to display the transcript.");
            const filename = args.trim();
            if (!filename) {
                ctx.ui.notify("Usage: /transcribe path/to/audio.wav", "info");
                return;
            }
            const path = resolve(ctx.cwd, filename);
            const file = await stat(path).catch(() => undefined);
            if (!file?.isFile() || !file.size) {
                ctx.ui.notify("Choose a non-empty local audio file inside the sandbox.", "error");
                return;
            }
            const apiKey = await ctx.modelRegistry.getApiKeyForProvider("mistral");
            if (!apiKey) {
                ctx.ui.notify("Run /login mistral or set MISTRAL_API_KEY before transcribing.", "error");
                return;
            }

            ctx.ui.setStatus(statusKey, "Transcribing with Voxtral…");
            try {
                const body = new FormData();
                body.set("model", model);
                body.set("file", await openAsBlob(path), basename(path));
                // Keep the audio and credential on the sandbox's allowlisted EU endpoint.
                const response = await fetch(endpoint, {
                    method: "POST",
                    headers: { Authorization: `Bearer ${apiKey}` },
                    body,
                    redirect: "error",
                    signal: AbortSignal.timeout(300_000),
                });
                if (!response.ok) {
                    await response.body?.cancel();
                    const hint = response.status === 401 ? " Run /login mistral to update your API key." : "";
                    throw new Error(`Mistral returned HTTP ${response.status}.${hint}`);
                }
                const result = await response.json();
                if (typeof result?.text !== "string") throw new Error("Mistral returned no transcript field.");
                if (!result.text.trim()) {
                    ctx.ui.notify("No speech detected in the audio file.", "info");
                    return;
                }
                ctx.ui.setEditorText(result.text);
            } catch (error) {
                ctx.ui.notify(`Voxtral transcription failed: ${error.message}`, "error");
            } finally {
                ctx.ui.setStatus(statusKey, undefined);
            }
        },
    });
}
