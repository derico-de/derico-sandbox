import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import registerVoxtral from "../guest/sandboxsh-voxtral.js";

async function setup(t, apiKey = "test-key") {
    const cwd = await mkdtemp(join(tmpdir(), "sandboxsh-voxtral-"));
    t.after(() => rm(cwd, { recursive: true, force: true }));
    const audio = "meeting notes.wav";
    await writeFile(join(cwd, audio), "test audio");
    const commands = new Map();
    const notices = [];
    const editor = [];
    const status = [];
    registerVoxtral({ registerCommand: (name, command) => commands.set(name, command) });
    const ctx = {
        cwd,
        hasUI: true,
        modelRegistry: {
            getApiKeyForProvider: async (provider) => {
                assert.equal(provider, "mistral");
                return apiKey;
            },
        },
        ui: {
            notify: (...args) => notices.push(args),
            setEditorText: (text) => editor.push(text),
            setStatus: (...args) => status.push(args),
        },
    };
    return { transcribe: (path = audio) => commands.get("transcribe").handler(path, ctx), notices, editor, status };
}

test("uploads only the requested file to Mistral EU and prefills the prompt", async (t) => {
    const { transcribe, editor, status, notices } = await setup(t);
    const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ text: "Meeting notes." }));
    await transcribe();
    assert.equal(fetch.mock.callCount(), 1);
    const [url, options] = fetch.mock.calls[0].arguments;
    assert.equal(url, "https://api.eu.mistral.ai/v1/audio/transcriptions");
    assert.equal(options.method, "POST");
    assert.equal(options.redirect, "error");
    assert.equal(options.headers.Authorization, "Bearer test-key");
    assert.equal(options.body.get("model"), "voxtral-small-transcribe-3-0");
    const file = options.body.get("file");
    assert.equal(file.name, "meeting notes.wav");
    assert.equal(await file.text(), "test audio");
    assert.deepEqual(editor, ["Meeting notes."]);
    assert.deepEqual(notices, []);
    assert.ok(status[0][1]);
    assert.equal(status.at(-1)[1], undefined);
});

test("requires a local file and Mistral credentials before uploading", async (t) => {
    const { transcribe, editor, notices } = await setup(t, null);
    const fetch = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected upload"));
    await transcribe("");
    await transcribe("missing.wav");
    await transcribe(".");
    await transcribe();
    assert.equal(fetch.mock.callCount(), 0);
    assert.deepEqual(editor, []);
    assert.match(notices[0][0], /Usage: \/transcribe/);
    assert.match(notices[1][0], /audio file/);
    assert.match(notices[2][0], /audio file/);
    assert.match(notices[3][0], /\/login mistral/);
});

test("reports rejection without exposing the response body or changing the editor", async (t) => {
    const { transcribe, editor, notices, status } = await setup(t);
    t.mock.method(globalThis, "fetch", async () => new Response("private error details", { status: 401 }));
    await transcribe();
    assert.deepEqual(editor, []);
    assert.match(notices[0][0], /HTTP 401.*\/login mistral/);
    assert.doesNotMatch(notices[0][0], /private error details/);
    assert.equal(notices[0][1], "error");
    assert.equal(status.at(-1)[1], undefined);
});

test("does not replace the editor when Mistral detects no speech", async (t) => {
    const { transcribe, editor, notices } = await setup(t);
    t.mock.method(globalThis, "fetch", async () => Response.json({ text: " " }));
    await transcribe();
    assert.deepEqual(editor, []);
    assert.match(notices[0][0], /No speech/);
});
