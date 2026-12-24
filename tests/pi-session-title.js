// Run with Pi's extension loader so the test uses its actual layout and width helpers.
import assert from "node:assert/strict";
import { ScrollView, TuiAltScreen, TuiMainScreen, visibleWidth, VStack } from "@earendil-works/pi-tui";
import register from "../guest/session-summary.js";

function setup(tui) {
    const handlers = new Map();
    const branch = [];
    const calls = [];
    const usage = [];
    let widget;
    register({
        on: (event, handler) => handlers.set(event, handler),
        appendEntry: (customType, data) => branch.push({ type: "custom", customType, data }),
        appendUsage: record => usage.push(record),
    });
    const ctx = {
        mode: "tui",
        sessionManager: { getBranch: () => branch, getSessionName: () => ctx.name },
        ui: {
            theme: { style: text => text },
            setWidget(_key, factory) {
                widget?.dispose();
                widget = factory?.(tui);
            },
        },
        model: { id: "local-test" },
        modelRegistry: {
            hasConfiguredAuth: () => true,
            complete: (_model, input, options) => new Promise(resolve => {
                calls.push({ input, options, reply: text => resolve({
                    stopReason: "stop", content: text, usage: { totalTokens: 10 },
                }) });
            }),
        },
    };
    const emit = (event, data = {}) => handlers.get(event)(data, ctx);
    const prompt = content => emit("message_end", { message: { role: "user", content } });
    return { ctx, branch, calls, emit, prompt, usage };
}

function terminal(rows) {
    return { columns: 32, rows, write() {}, start() {}, stop() {}, hideCursor() {}, showCursor() {} };
}

function fullscreen() {
    const tui = new TuiAltScreen(terminal(5));
    const lines = Array.from({ length: 20 }, (_, i) => `row ${i}`);
    const transcript = new ScrollView({ render: () => lines, invalidate() {} }, { primary: true, follow: "end" });
    const root = new VStack([{ component: transcript, grow: 1, basis: 0 }]);
    tui.setLayoutRoot(root);
    const { branch, emit } = setup(tui);
    branch.push({ type: "custom", customType: "session-summary", data: { summary: "Saved title" } });
    tui.start();
    try {
        emit("session_start");
        tui.renderNow();
        assert.match(tui.getScreenLines()[0], /Saved title/);
        assert.match(tui.getScreenLines()[1], /row 16/);
        tui.scrollToTop();
        tui.renderNow();
        assert.match(tui.getScreenLines()[0], /Saved title/);
        assert.match(tui.getScreenLines()[1], /row 0/);
        emit("session_shutdown");
        assert.equal(tui.getMountedRoots()[0], root);
    } finally {
        tui.stop({ preserveScreen: true });
    }
}

async function regular() {
    const tui = new TuiMainScreen(terminal(3));
    const lines = ["first", "second", "third", "last"];
    tui.addChild({ render: () => lines, invalidate() {} });
    const original = tui.render;
    const { ctx, emit, prompt, branch, calls, usage } = setup(tui);
    const title = (width = 28) => tui.render(width).at(-3).trim();
    ctx.mode = "rpc";
    emit("session_start");
    assert.equal(tui.render, original);
    ctx.mode = "tui";
    emit("session_start");
    assert.equal(title(), "New session");
    prompt("Old request");
    prompt([{ type: "image" }, { type: "text", text: "Fix\n\x1b[31m東京\x1b[0m logins" }]);
    assert.equal(title(), "Fix 東京 logins");
    assert.ok(visibleWidth(title(8)) <= 8);
    assert.ok(calls[0].options.signal.aborted);
    calls[1].reply("Repair login");
    calls[0].reply("Stale title");
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(title(), "Repair login");
    assert.equal(branch.length, 1);
    assert.equal(usage.length, 1);
    prompt("yes");
    assert.equal(title(), "Repair login");
    prompt('<skill name="review" location="/private">\nInstructions\n</skill>\n\nCheck CLI');
    const input = JSON.parse(calls[2].input.messages[0].content);
    assert.deepEqual(input, { previous: "Repair login", request: "review Check CLI" });
    branch.splice(0, 1, { type: "message", message: { role: "user", content: "Another branch" } });
    emit("session_tree");
    assert.ok(calls[2].options.signal.aborted);
    assert.equal(title(), "Another branch");
    ctx.name = "Manual name";
    emit("session_info_changed");
    prompt("Different request");
    assert.equal(title(), "Manual name");
    assert.equal(calls.length, 3);
    assert.deepEqual(tui.render(28).filter(line => !line.includes("Manual name")), lines);
    ctx.name = undefined;
    emit("session_info_changed");
    ctx.modelRegistry.hasConfiguredAuth = () => false;
    prompt("Local fallback");
    assert.equal(title(), "Local fallback");
    assert.equal(calls.length, 3);
    emit("session_shutdown");
    assert.equal(tui.render, original);
    tui.stop({ preserveScreen: true });
}

export default function (pi) {
    pi.registerCommand("check-title", {
        async handler() {
            fullscreen();
            await regular();
            console.log("Session title checks passed");
        },
    });
}
